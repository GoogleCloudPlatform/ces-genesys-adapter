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
import json
from typing import Any

import websockets
from websockets.asyncio import server as ws_server

_TIMEOUT_S = 5.0

# A CES script receives the connection index and the connection, and plays
# the server side of the scenario.
CesScript = Callable[[int, "FakeCesConnection"], Awaitable[None]]


class FakeCesConnection:
    """Server side of one CES WebSocket connection."""

    def __init__(self, connection: ws_server.ServerConnection):
        self.connection = connection
        self.received: list[dict[str, Any]] = []
        self.closed = asyncio.Event()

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
                await asyncio.sleep(0.01)

    async def read_forever(self) -> None:
        try:
            async for raw in self.connection:
                self.received.append(json.loads(raw))
        except websockets.exceptions.ConnectionClosed:
            pass
        finally:
            self.closed.set()


class FakeCesServer:
    """A localhost WebSocket server that plays a CES script."""

    def __init__(self, script: CesScript, reject_first: int = 0):
        self._script = script
        self._reject_remaining = reject_first
        self.rejected = 0
        self.connections: list[FakeCesConnection] = []
        self._server = None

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
        if self._reject_remaining <= 0:
            return None
        self._reject_remaining -= 1
        self.rejected += 1
        return connection.respond(503, "Service Unavailable\n")

    async def _handle(self, connection: ws_server.ServerConnection) -> None:
        ces = FakeCesConnection(connection)
        index = len(self.connections)
        self.connections.append(ces)
        reader = asyncio.create_task(ces.read_forever())
        await self._script(index, ces)
        await reader
