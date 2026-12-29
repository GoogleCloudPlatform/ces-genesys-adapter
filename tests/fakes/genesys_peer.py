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

"""In-memory fake for the Genesys AudioHook WebSocket peer."""

import asyncio
import json
from typing import Any

import websockets
from websockets import protocol


class FakeGenesysSocket:
    """In-memory stand-in for the Genesys AudioHook WebSocket."""

    def __init__(self):
        self.state = protocol.State.OPEN
        self.sent: list[str | bytes] = []
        self._inbound: asyncio.Queue[str | bytes | None] = asyncio.Queue()

    def __aiter__(self):
        return self

    async def __anext__(self) -> str | bytes:
        message = await self._inbound.get()
        if message is None:
            raise StopAsyncIteration
        return message

    async def send(self, data: str | bytes) -> None:
        if self.state != protocol.State.OPEN:
            raise websockets.exceptions.ConnectionClosedOK(None, None)
        self.sent.append(data)

    def push(self, message: dict[str, Any] | bytes | None) -> None:
        """Queues a message from Genesys; None ends the connection."""
        if isinstance(message, dict):
            message = json.dumps(message)
        self._inbound.put_nowait(message)

    def end(self) -> None:
        """Closes the socket the way Genesys does after `disconnect`."""
        self.state = protocol.State.CLOSED
        self.push(None)

    def messages(self, message_type: str | None = None) -> list[dict]:
        """Returns the JSON messages sent to Genesys, optionally filtered."""
        parsed = [json.loads(m) for m in self.sent if isinstance(m, str)]
        if message_type is None:
            return parsed
        return [m for m in parsed if m.get("type") == message_type]

    def audio_bytes(self) -> int:
        """Returns the number of audio bytes sent to Genesys."""
        return sum(len(m) for m in self.sent if isinstance(m, bytes))
