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

"""PCMU audio constants, bounded ordered input buffer, and paced replay."""

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable, Iterable
import dataclasses
import time
from typing import Literal

SAMPLE_RATE_HZ = 8000
SILENCE_BYTE = b"\xff"
SILENCE_FRAME_20MS = SILENCE_BYTE * 160
ROLLING_BUFFER_CAP_BYTES = 80_000
FLUSH_CHUNK_BYTES = 800
FLUSH_PACE_FACTOR = 2.0


@dataclasses.dataclass(frozen=True)
class InputItem:
    """One arrival-ordered caller audio or DTMF entry.

    Invariants:
      - `kind` is `"audio"` or `"dtmf"`.
      - When `kind == "audio"`, `data` is non-empty `bytes`.
      - When `kind == "dtmf"`, `data` is a non-empty `str`.
    """

    kind: Literal["audio", "dtmf"]
    data: bytes | str

    def __post_init__(self) -> None:
        """Enforces kind/payload type invariants; raises `ValueError`."""
        if self.kind == "audio" and isinstance(self.data, bytes) and self.data:
            return
        if self.kind == "dtmf" and isinstance(self.data, str) and self.data:
            return
        raise ValueError(f"Invalid InputItem payload for kind={self.kind!r}")


class OrderedInputBuffer:
    """Bounded FIFO buffer of byte-weighted PCMU audio and zero-byte DTMF.

    Invariants:
      - `cap_bytes > 0`.
      - `0 <= buffered_bytes <= cap_bytes` after every operation.
      - `buffered_bytes` equals the exact sum of audio item lengths in `_items`.
      - No empty audio item (`b""`) is stored in `_items`.
      - `dropped_bytes >= 0` tracks evicted audio bytes since last take/clear.
      - Surviving audio bytes and DTMF digits preserve strict arrival order.
    """

    def __init__(self, cap_bytes: int = ROLLING_BUFFER_CAP_BYTES) -> None:
        """Initializes empty buffer capped at `cap_bytes`; ValueError if<=0."""
        if cap_bytes <= 0:
            raise ValueError("cap_bytes must be positive")
        self._cap_bytes = cap_bytes
        self._items: deque[InputItem] = deque()
        self._buffered_bytes = 0
        self._dropped_bytes = 0

    def append_audio(self, chunk: bytes) -> int:
        """Appends PCMU bytes, evicting oldest FIFO items; returns evicted.

        Contract: in=bytes; out=evicted audio bytes; state=_items,
        _buffered_bytes, _dropped_bytes; effects=none; idempotency=non-idemp;
        errors=none.
        """
        if not chunk:
            return 0
        if len(chunk) >= self._cap_bytes:
            return self._replace_with_tail(chunk)
        evicted = self._evict_to_fit(len(chunk))
        self._items.append(InputItem("audio", chunk))
        self._buffered_bytes += len(chunk)
        return evicted

    def _replace_with_tail(self, chunk: bytes) -> int:
        """Evicts all prior items and keeps the newest `cap_bytes` of chunk."""
        dropped = self._buffered_bytes + (len(chunk) - self._cap_bytes)
        self._items.clear()
        self._items.append(InputItem("audio", chunk[-self._cap_bytes :]))
        self._buffered_bytes = self._cap_bytes
        self._dropped_bytes += dropped
        return dropped

    def _evict_to_fit(self, incoming_bytes: int) -> int:
        """Evicts oldest FIFO items until `incoming_bytes` fits within cap."""
        overflow = self._buffered_bytes + incoming_bytes - self._cap_bytes
        if overflow <= 0:
            return 0
        evicted = 0
        while overflow > 0 and self._items:
            step = self._evict_head_up_to(overflow)
            evicted += step
            overflow -= step
        self._dropped_bytes += evicted
        return evicted

    def _evict_head_up_to(self, limit: int) -> int:
        """Evicts head DTMF (0 B) or up to `limit` bytes from head audio."""
        if self._items[0].kind == "dtmf":
            self._items.popleft()
            return 0
        return len(self._take_head_audio(limit))

    def append_dtmf(self, digit: str) -> None:
        """Appends one zero-byte DTMF item in arrival order.

        Contract: in=non-empty digit str; out=None; state=_items; effects=none;
        idempotency=non-idemp; errors=ValueError.
        """
        self._items.append(InputItem("dtmf", digit))

    @property
    def buffered_bytes(self) -> int:
        """Returns currently buffered audio byte count (read-only, no err)."""
        return self._buffered_bytes

    @property
    def dropped_bytes(self) -> int:
        """Returns evicted audio bytes since last take (read-only)."""
        return self._dropped_bytes

    @property
    def is_empty(self) -> bool:
        """Returns True when no audio or DTMF items are buffered (read-only)."""
        return not self._items

    def take_dropped_bytes(self) -> int:
        """Returns and resets cumulative dropped audio bytes.

        Contract: in=none; out=int>=0; state=_dropped_bytes; effects=none;
        idempotency=non-idemp; errors=none.
        """
        dropped = self._dropped_bytes
        self._dropped_bytes = 0
        return dropped

    def pop_next_chunk(
        self, max_audio_bytes: int = FLUSH_CHUNK_BYTES
    ) -> InputItem | None:
        """Pops head DTMF or up to `max_audio_bytes` coalesced head audio.

        Contract: in=max_audio_bytes>0; out=InputItem|None; state=_items,
        _buffered_bytes; effects=none; idempotency=non-idemp;
        errors=ValueError.
        """
        if max_audio_bytes <= 0:
            raise ValueError("max_audio_bytes must be positive")
        if not self._items:
            return None
        if self._items[0].kind == "dtmf":
            return self._items.popleft()
        return self._pop_audio_chunk(max_audio_bytes)

    def _pop_audio_chunk(self, limit: int) -> InputItem:
        """Coalesces consecutive head audio items up to `limit` bytes."""
        parts: list[bytes] = []
        remaining = limit
        while remaining > 0 and self._items and self._items[0].kind == "audio":
            piece = self._take_head_audio(remaining)
            parts.append(piece)
            remaining -= len(piece)
        return InputItem("audio", b"".join(parts))

    def _take_head_audio(self, limit: int) -> bytes:
        """Removes up to `limit` bytes from the head audio item."""
        audio = self._items.popleft().data
        assert isinstance(audio, bytes)
        if len(audio) <= limit:
            self._buffered_bytes -= len(audio)
            return audio
        self._items.appendleft(InputItem("audio", audio[limit:]))
        self._buffered_bytes -= limit
        return audio[:limit]

    def discard_prefix(self, audio_bytes: int, dtmf_count: int) -> None:
        """Consumes already-sent audio bytes and DTMF count from buffer head.

        Contract: in=audio_bytes>=0, dtmf_count>=0; out=None; state=_items,
        _buffered_bytes; effects=none; idempotency=non-idemp;
        errors=ValueError.
        """
        if audio_bytes < 0 or dtmf_count < 0:
            raise ValueError("Prefix counts must be non-negative")
        rem_audio = audio_bytes
        rem_dtmf = dtmf_count
        while self._items and (rem_audio > 0 or rem_dtmf > 0):
            rem_audio, rem_dtmf, consumed = self._discard_head_prefix(
                rem_audio, rem_dtmf
            )
            if not consumed:
                break

    def _discard_head_prefix(
        self, rem_audio: int, rem_dtmf: int
    ) -> tuple[int, int, bool]:
        """Discards one head DTMF or up to `rem_audio` bytes from head audio."""
        if self._items[0].kind == "dtmf":
            if rem_dtmf <= 0:
                return rem_audio, rem_dtmf, False
            self._items.popleft()
            return rem_audio, rem_dtmf - 1, True
        if rem_audio <= 0:
            return rem_audio, rem_dtmf, False
        taken = len(self._take_head_audio(rem_audio))
        return rem_audio - taken, rem_dtmf, True

    def peek_items(self) -> list[InputItem]:
        """Returns a non-destructive snapshot of queued items in order.

        Contract: in=none; out=list[InputItem]; state=read-only; effects=none;
        idempotency=idempotent; errors=none.
        """
        return list(self._items)

    def clear(self) -> None:
        """Clears all queued items and resets byte counters.

        Contract: in=none; out=None; state=_items, _buffered_bytes,
        _dropped_bytes; effects=none; idempotency=idempotent; errors=none.
        """
        self._items.clear()
        self._buffered_bytes = 0
        self._dropped_bytes = 0


@dataclasses.dataclass(frozen=True)
class ReplayConfig:
    """Clock and pacing settings for `pace_replay`.

    Invariants:
      - `pace_factor > 0`.
    """

    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    pace_factor: float = FLUSH_PACE_FACTOR

    def __post_init__(self) -> None:
        """Enforces positive `pace_factor`; raises `ValueError`."""
        if self.pace_factor <= 0:
            raise ValueError("pace_factor must be positive")


@dataclasses.dataclass
class _ReplayTracker:
    """Private pacing cursor across a single `pace_replay` invocation."""

    origin: float
    config: ReplayConfig
    sent_bytes: int = 0


async def _replay_audio_bytes(
    data: bytes,
    send_audio: Callable[[bytes], Awaitable[None]],
    tracker: _ReplayTracker,
) -> None:
    """Sends `data` in <= `FLUSH_CHUNK_BYTES` chunks paced by `tracker`."""
    rate = SAMPLE_RATE_HZ * tracker.config.pace_factor
    for offset in range(0, len(data), FLUSH_CHUNK_BYTES):
        chunk = data[offset : offset + FLUSH_CHUNK_BYTES]
        await send_audio(chunk)
        tracker.sent_bytes += len(chunk)
        now = tracker.config.clock()
        # A late send moves the pacing origin, so later chunks don't burst.
        tracker.origin = max(tracker.origin, now - tracker.sent_bytes / rate)
        delay = tracker.origin + tracker.sent_bytes / rate - now
        if delay > 0:
            await tracker.config.sleep(delay)


async def pace_replay(
    items: Iterable[InputItem],
    send_audio: Callable[[bytes], Awaitable[None]],
    send_dtmf: Callable[[str], Awaitable[None]],
    *,
    config: ReplayConfig | None = None,
) -> int:
    """Replays items in <= 100 ms chunks at `config.pace_factor`x; returns B.

    Contract: in=items, send_audio, send_dtmf, config; out=sent audio bytes;
    state=none; effects=send_audio/send_dtmf/config.sleep calls in order;
    idempotency=non-idemp; errors=propagates sender errors and CancelledError.
    """
    cfg = config or ReplayConfig()
    tracker = _ReplayTracker(origin=cfg.clock(), config=cfg)
    for item in items:
        if item.kind == "dtmf":
            assert isinstance(item.data, str)
            await send_dtmf(item.data)
        else:
            assert isinstance(item.data, bytes)
            await _replay_audio_bytes(item.data, send_audio, tracker)
    return tracker.sent_bytes
