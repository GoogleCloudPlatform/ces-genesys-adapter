# Copyright 2025 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Loopback fake server for the CES BidiRunSession WebSocket endpoint."""

import asyncio
import base64
from collections.abc import Awaitable, Callable
import dataclasses
import json
from typing import Any

import websockets
from websockets import protocol
from websockets.asyncio import server as ws_server

_TIMEOUT_S = 5.0
_HTTP = {"http_429": 429}
_CES_MODES = {"http_429": frozenset({"before_effect"})}

# A CES script receives the connection index and the connection, and plays
# the server side of the scenario.
CesScript = Callable[[int, "FakeCesConnection"], Awaitable[None]]


@dataclasses.dataclass
class _CesFault:
    kind: str
    fired: bool = False


class FakeCesConnection:
    """Server side of one CES WebSocket connection."""

    def __init__(self, connection: ws_server.ServerConnection):
        self.connection = connection
        self.received: list[dict[str, Any]] = []
        self.closed = asyncio.Event()
        self._arrived = asyncio.Event()

    async def send(self, message: dict[str, Any]) -> None:
        await self.connection.send(json.dumps(message))

    async def send_audio(self, size: int) -> None:
        audio = base64.b64encode(b"\x7f" * size).decode()
        await self.send({"sessionOutput": {"audio": audio}})

    async def wait_for(self, predicate: Callable[[dict], bool]) -> dict:
        """Waits until a received message matches the predicate."""
        async with asyncio.timeout(_TIMEOUT_S):
            while True:
                for message in self.received:
                    if predicate(message):
                        return message
                self._arrived.clear()
                await self._arrived.wait()

    async def read_forever(self) -> None:
        try:
            async for raw in self.connection:
                self.received.append(json.loads(raw))
                self._arrived.set()
        except websockets.exceptions.ConnectionClosed:
            pass
        finally:
            self.closed.set()
            self._arrived.set()


class FakeCesServer:
    """A localhost WebSocket server that plays a CES script."""

    def __init__(self, script: CesScript, reject_first: int = 0):
        self._script = script
        self._reject_remaining = reject_first
        self.rejected = 0
        self.connections: list[FakeCesConnection] = []
        self._server = None
        self._faults: list[_CesFault] = []

    @property
    def base_url(self) -> str:
        port = self._server.sockets[0].getsockname()[1]
        return f"ws://127.0.0.1:{port}/ws/BidiRunSession/locations/"

    async def __aenter__(self) -> "FakeCesServer":
        self._server = await ws_server.serve(
            self._handle, "127.0.0.1", 0, process_request=self._process_request
        )
        return self

    async def __aexit__(self, *exc_info) -> None:
        self._server.close()
        await self._server.wait_closed()

    def _process_request(self, connection, request):
        del request  # Unused.
        if self._reject_remaining > 0:
            self._reject_remaining -= 1
            self.rejected += 1
            return connection.respond(503, "Service Unavailable\n")
        fault = next((f for f in self._faults if not f.fired), None)
        if fault is None:
            return None
        fault.fired = True
        self.rejected += 1
        code = _HTTP[fault.kind]
        return connection.respond(code, f"HTTP {code}\n")

    async def _handle(self, connection: ws_server.ServerConnection) -> None:
        ces = FakeCesConnection(connection)
        index = len(self.connections)
        self.connections.append(ces)
        reader = asyncio.create_task(ces.read_forever())
        await self._script(index, ces)
        await reader

    def arm_fault(
        self, kind: str, mode: str = "before_effect"
    ) -> "FakeCesServer":
        """Arms one CES transport fault (`http_429`)."""
        allowed = _CES_MODES.get(kind)
        if allowed is None or mode not in allowed:
            raise ValueError(f"Invalid CES fault: {kind!r} ({mode!r})")
        self._faults.append(_CesFault(kind))
        return self

    @property
    def unfired_fault_count(self) -> int:
        """Returns count of armed CES server faults not yet triggered."""
        return sum(1 for fault in self._faults if not fault.fired)

    def assert_all_faults_fired(self) -> None:
        """Fails teardown if any armed CES server fault never fired."""
        unfired = [f.kind for f in self._faults if not f.fired]
        if unfired:
            raise AssertionError(f"Unfired CES server faults: {unfired}")

    @property
    def open_socket_count(self) -> int:
        """Returns count of currently open CES server connections."""
        return sum(1 for c in self.connections if not c.closed.is_set())


class FakeCesAuthClient:
    """Leaf fake `AuthClient` counting token lookups without network RPCs."""

    token_calls = 0

    async def get_project_id(self) -> str:
        return "p1"

    async def get_token(self) -> str:
        self.token_calls += 1
        return "fake-token"


class RefusingCesConnect:
    """Leaf fake `WebSocketConnect` counting dials and failing if invoked."""

    calls = 0

    async def __call__(self, uri: str, **kwargs: Any) -> Any:
        del uri, kwargs
        self.calls += 1
        raise AssertionError("connect must not be called")


class _FakeTransportHandle:
    """Minimal TCP transport stand-in recording synchronous `abort()` calls."""

    aborted = False

    def abort(self) -> None:
        self.aborted = True


class FakeCesTransport:
    """In-memory `CesTransport` leaf fake with programmable send/recv/close."""

    def __init__(
        self,
        *,
        on_send: Callable[[str | bytes], Awaitable[None]] | None = None,
        on_recv: Callable[[], Awaitable[str | bytes]] | None = None,
        on_close: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self.state = protocol.State.OPEN
        self.transport = _FakeTransportHandle()
        self.sent: list[str | bytes] = []
        self._on_send = on_send
        self._on_recv = on_recv
        self._on_close = on_close

    async def send(self, message: str | bytes) -> None:
        self.sent.append(message)
        if self._on_send is not None:
            await self._on_send(message)

    async def recv(self) -> str | bytes:
        if self._on_recv is not None:
            return await self._on_recv()
        await asyncio.Event().wait()
        return ""

    async def close(self) -> None:
        self.state = protocol.State.CLOSED
        if self._on_close is not None:
            await self._on_close()
