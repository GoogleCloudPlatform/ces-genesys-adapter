# Copyright 2026 Google LLC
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

"""Leaf Starlette/FastAPI WebSocket fake for endpoint and adapter tests."""

import asyncio
from collections.abc import Callable, Mapping
import dataclasses
import json
from typing import Any

from fastapi.websockets import WebSocketState


@dataclasses.dataclass(frozen=True)
class _FakeUrl:
    """Minimal URL object exposing `.path` for signature verification."""

    path: str = "/api/v1/audiohook"


@dataclasses.dataclass(frozen=True)
class StarletteWSConfig:
    """Configuration options for `FakeStarletteWebSocket`."""

    app: Any = None
    headers: Mapping[str, str] = dataclasses.field(default_factory=dict)
    on_accept: Callable[[], None] | None = None
    client_state: WebSocketState = WebSocketState.CONNECTING
    stall_all: bool = False
    stall_on_frame: str | None = None


class FakeStarletteWebSocket:
    """Leaf FastAPI/Starlette WebSocket fake shared across endpoint tests."""

    def __init__(self, config: StarletteWSConfig | None = None) -> None:
        self._cfg = config or StarletteWSConfig()
        self.app, self.headers = self._cfg.app, dict(self._cfg.headers)
        self.url, self.client = _FakeUrl(), ("127.0.0.1", 50002)
        self.client_state = self._cfg.client_state
        self.accepted, self.send_calls = False, 0
        self.closed: list[tuple[int, str]] = []
        self.sent_frames: list[dict[str, Any]] = []
        self.stall_started, self._stall_gate = asyncio.Event(), asyncio.Event()
        self._inbound: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._events: dict[str, asyncio.Event] = {}

    def push_text(self, frame: dict[str, Any]) -> None:
        """Enqueues one inbound AudioHook text frame."""
        self._inbound.put_nowait(
            {"type": "websocket.receive", "text": json.dumps(frame)}
        )

    def push_disconnect(self, code: int = 1000) -> None:
        """Enqueues a peer close frame without altering `client_state`."""
        self._inbound.put_nowait({"type": "websocket.disconnect", "code": code})

    def disconnect_inbound(self) -> None:
        """Ends the inbound receive loop cleanly and releases stalled sends."""
        self.client_state = WebSocketState.DISCONNECTED
        self._stall_gate.set()
        self.push_disconnect(1000)

    def release_stall(self) -> None:
        """Unblocks any stalled `send_text` or `send_bytes` call."""
        self._stall_gate.set()

    async def accept(self) -> None:
        """Records upgrade acceptance and runs optional post-accept hook."""
        self.accepted = True
        self.client_state = WebSocketState.CONNECTED
        if self._cfg.on_accept is not None:
            self._cfg.on_accept()

    async def receive(self) -> dict[str, Any]:
        """Returns the next queued ASGI WebSocket message."""
        return await self._inbound.get()

    async def _await_stall(self) -> None:
        self.stall_started.set()
        await self._stall_gate.wait()

    async def send_text(self, data: str) -> None:
        """Captures outbound JSON frames and stalls when configured."""
        self.send_calls += 1
        if self._cfg.stall_all:
            await self._await_stall()
            return
        frame = json.loads(data)
        self.sent_frames.append(frame)
        frame_type = frame.get("type", "")
        self._events.setdefault(frame_type, asyncio.Event()).set()
        if frame_type == self._cfg.stall_on_frame:
            await self._await_stall()

    async def send_bytes(self, data: bytes) -> None:
        """Accepts outbound binary audio and stalls when `stall_all` is set."""
        del data
        self.send_calls += 1
        if self._cfg.stall_all:
            await self._await_stall()

    async def close(self, code: int = 1000, reason: str = "") -> None:
        """Records socket close code/reason and marks state disconnected."""
        self.closed.append((code, reason))
        self.client_state = WebSocketState.DISCONNECTED

    async def wait_frame(self, frame_type: str) -> dict[str, Any]:
        """Waits for the first outbound AudioHook frame of `frame_type`."""
        event = self._events.setdefault(frame_type, asyncio.Event())
        await asyncio.wait_for(event.wait(), timeout=2.0)
        return next(f for f in self.sent_frames if f.get("type") == frame_type)
