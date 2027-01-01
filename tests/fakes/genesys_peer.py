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
from collections.abc import Callable
import dataclasses
import json
from typing import Any

import websockets
from websockets import protocol

_INBOUND = {"duplicate_open": '{"version":"2","type":"open","seq":2}'}
_PEER_MODES = {
    "drop_during_open": frozenset({"before_effect", "after_effect"}),
    "drop_during_disconnect": frozenset({"before_effect", "after_effect"}),
    "duplicate_open": frozenset({"after_effect"}),
}
_REPLY_KEYS = frozenset({"clientseq", "id", "seq", "type", "version"})
_REQ_PARAM = {"opened": "media", "event": "entities", "disconnect": "reason"}
_DISC_KEYS = frozenset({"info", "outputVariables", "reason"})
_DISC_REASONS = frozenset({"completed", "error", "unauthorized"})
_REPLY_TYPES = frozenset({"closed", "disconnect", "event", "opened", "pong"})


def _check_reply(frame: dict[str, Any]) -> None:
    if _REPLY_KEYS - set(frame) or frame.get("version") != "2":
        raise AssertionError(f"Invalid AudioHook v2 envelope: {frame}")
    req, p = _REQ_PARAM.get(frame["type"]), frame.get("parameters")
    if req and (not isinstance(p, dict) or req not in p):
        raise AssertionError(f"Missing {req!r} in parameters: {frame}")
    if frame["type"] == "disconnect" and (
        set(p) - _DISC_KEYS or p["reason"] not in _DISC_REASONS
    ):
        raise AssertionError(f"Invalid disconnect parameters: {p}")


def _check_data(frame: dict[str, Any]) -> None:
    p = frame.get("payload")
    if "seq" not in frame or not isinstance(p, dict):
        raise AssertionError(f"Invalid data frame: {frame}")
    if p.get("type") != "errorReport":
        return
    b = p.get("payload")
    bad = not isinstance(b, dict) or bool({"source", "details"} & set(b))
    if bad or {"errorType", "errorMessage"} - set(b):
        raise AssertionError(f"Invalid errorReport payload: {b}")


@dataclasses.dataclass
class _PeerFault:
    kind: str
    mode: str
    after_frames: int = 0
    fired: bool = False


class FakeGenesysSocket:
    """In-memory stand-in for the Genesys AudioHook WebSocket."""

    def __init__(self):
        self.state = protocol.State.OPEN
        self.sent: list[str | bytes] = []
        self.send_timeouts: list[tuple[str | None, float | None]] = []
        self.closed_codes: list[tuple[int, str]] = []
        self.violations: list[str] = []
        self._inbound: asyncio.Queue[str | bytes | BaseException | None] = (
            asyncio.Queue()
        )
        self._faults: list[_PeerFault] = []
        self._recv_count = 0

    def __aiter__(self):
        return self

    async def __anext__(self) -> str | bytes:
        n = self._recv_count
        f = self._pop(lambda x: x.kind in _INBOUND and n >= x.after_frames)
        if f:
            return _INBOUND[f.kind]
        message = await self._inbound.get()
        if isinstance(message, BaseException):
            raise message
        if message is None:
            raise StopAsyncIteration
        self._recv_count += 1
        return message

    async def send(
        self, data: str | bytes, *, timeout_s: float | None = None
    ) -> None:
        t = self._validate_text(data)
        self.send_timeouts.append((t or "audio", timeout_s))
        f = self._pop(
            lambda x: (x.kind == "drop_during_open" and t == "opened")
            or (x.kind == "drop_during_disconnect" and t == "disconnect")
        )
        if f:
            if f.mode == "after_effect":
                self._append_if_open(data)
            self.state = protocol.State.CLOSED
            raise websockets.exceptions.ConnectionClosedError(None, None)
        self._append_if_open(data)

    def push(self, message: dict[str, Any] | bytes | None) -> None:
        """Queues a message from Genesys; None ends the connection."""
        if isinstance(message, dict):
            message = json.dumps(message)
        self._inbound.put_nowait(message)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        """Closes the fake socket and records the close code and reason."""
        self.closed_codes.append((code, reason))
        self.end()

    def end(self) -> None:
        """Closes the socket the way Genesys does after `disconnect`."""
        self.state = protocol.State.CLOSED
        self.push(None)

    def drop(self, err: websockets.exceptions.ConnectionClosed) -> None:
        """Drops the socket with `err` on the next receive."""
        self.state = protocol.State.CLOSED
        self._inbound.put_nowait(err)

    def messages(self, message_type: str | None = None) -> list[dict]:
        """Returns the JSON messages sent to Genesys, optionally filtered."""
        parsed = [json.loads(m) for m in self.sent if isinstance(m, str)]
        if message_type is None:
            return parsed
        return [m for m in parsed if m.get("type") == message_type]

    def audio_bytes(self) -> int:
        """Returns the number of audio bytes sent to Genesys."""
        return sum(len(m) for m in self.sent if isinstance(m, bytes))

    def arm_fault(
        self, kind: str, mode: str | None = None, *, after_frames: int = 1
    ):
        """Arms one peer fault (`drop_during_open`, `duplicate_open`)."""
        m = mode or ("after_effect" if kind in _INBOUND else "before_effect")
        if m not in _PEER_MODES.get(kind, ()):
            raise ValueError(f"Invalid Genesys fault: {kind!r} ({m!r})")
        n = after_frames if m == "after_effect" else 0
        self._faults.append(_PeerFault(kind, m, n))
        return self

    @property
    def unfired_fault_count(self) -> int:
        """Returns count of armed peer faults not yet triggered."""
        return sum(1 for fault in self._faults if not fault.fired)

    def validate_outbound_frame(self, frame: dict[str, Any]) -> None:
        """Validates outbound AudioHook v2 frame keys against wire contract."""
        t = frame.get("type")
        if t == "data":
            _check_data(frame)
        elif t in _REPLY_TYPES:
            _check_reply(frame)
        else:
            raise AssertionError(f"Unknown outbound AudioHook type: {frame}")

    def assert_no_violations(self) -> None:
        """Fails if any outbound frame violated the AudioHook wire contract."""
        if self.violations:
            raise AssertionError(f"Wire violations: {self.violations}")

    def assert_all_faults_fired(self) -> None:
        """Fails teardown if any armed peer fault was never triggered."""
        unfired = [f.kind for f in self._faults if not f.fired]
        if unfired:
            raise AssertionError(f"Unfired Genesys peer faults: {unfired}")

    def _validate_text(self, data: str | bytes) -> str | None:
        if not isinstance(data, str):
            return None
        frame = json.loads(data)
        try:
            self.validate_outbound_frame(frame)
        except AssertionError as exc:
            self.violations.append(str(exc))
            raise
        return frame.get("type")

    def _append_if_open(self, data: str | bytes) -> None:
        if self.state != protocol.State.OPEN:
            raise websockets.exceptions.ConnectionClosedOK(None, None)
        self.sent.append(data)

    def _pop(self, pred: Callable[[_PeerFault], bool]) -> _PeerFault | None:
        fault = next((f for f in self._faults if not f.fired and pred(f)), None)
        if fault:
            fault.fired = True
        return fault
