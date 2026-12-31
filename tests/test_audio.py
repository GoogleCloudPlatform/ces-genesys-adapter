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

"""Unit tests for OrderedInputBuffer."""

from collections.abc import Callable

import pytest

from src import audio
from tests.fakes import harness

_Item = audio.InputItem


def _make_buffer(
    *,
    items: tuple[tuple[str, bytes | str], ...],
    cap_bytes: int = audio.ROLLING_BUFFER_CAP_BYTES,
) -> audio.OrderedInputBuffer:
    buf = audio.OrderedInputBuffer(cap_bytes=cap_bytes)
    for kind, data in items:
        if kind == "audio":
            assert isinstance(data, bytes)
            buf.append_audio(data)
        else:
            assert isinstance(data, str)
            buf.append_dtmf(data)
    return buf


def _drain_buffer(
    buf: audio.OrderedInputBuffer,
    *,
    max_audio_bytes: int = audio.FLUSH_CHUNK_BYTES,
) -> dict[str, object]:
    before, dropped = buf.buffered_bytes, buf.dropped_bytes
    popped = list(
        iter(lambda: buf.pop_next_chunk(max_audio_bytes=max_audio_bytes), None)
    )
    return {
        "before_bytes": before,
        "dropped_bytes": dropped,
        "items": popped,
        "after_bytes": buf.buffered_bytes,
        "is_empty": buf.is_empty,
    }


def _append_and_measure(
    buf: audio.OrderedInputBuffer, *, chunk: bytes
) -> dict[str, object]:
    evicted = buf.append_audio(chunk)
    dropped_before = buf.dropped_bytes
    taken = buf.take_dropped_bytes()
    return {
        "evicted": evicted,
        "buffered_bytes": buf.buffered_bytes,
        "dropped_before": dropped_before,
        "taken": taken,
        "dropped_after": buf.dropped_bytes,
        "items": buf.peek_items(),
    }


def _discard_and_measure(
    buf: audio.OrderedInputBuffer, *, audio_bytes: int, dtmf_count: int
) -> dict[str, object]:
    buf.discard_prefix(audio_bytes, dtmf_count)
    return {"items": buf.peek_items(), "buffered_bytes": buf.buffered_bytes}


def test_ordered_input_buffer_preserves_order_up_to_80000_bytes():
    """Interleaved audio up to 80,000 B and DTMF pop in exact arrival order."""
    buf = _make_buffer(
        items=(
            ("audio", b""),
            ("audio", b"\x11" * 40_000),
            ("dtmf", "1"),
            ("audio", b"\x22" * 40_000),
            ("dtmf", "#"),
        )
    )
    result = _drain_buffer(buf, max_audio_bytes=40_000)
    harness.verify_contract_terms(
        result,
        expected={
            "before_bytes": 80_000,
            "dropped_bytes": 0,
            "items": [
                _Item("audio", b"\x11" * 40_000),
                _Item("dtmf", "1"),
                _Item("audio", b"\x22" * 40_000),
                _Item("dtmf", "#"),
            ],
            "after_bytes": 0,
            "is_empty": True,
        },
    )


def test_ordered_input_buffer_evicts_fifo_and_dtmf_past_80000_bytes():
    """Exceeding 80,000 B evicts oldest leading items FIFO and tracks bytes."""
    buf = _make_buffer(
        items=(
            ("audio", b"\x33" * 100),
            ("dtmf", "*"),
            ("audio", b"\x44" * 79_900),
        )
    )
    result = _append_and_measure(buf, chunk=b"\x55" * 160)
    harness.verify_contract_terms(
        result,
        expected={
            "evicted": 160,
            "buffered_bytes": 80_000,
            "dropped_before": 160,
            "taken": 160,
            "dropped_after": 0,
            "items": [
                _Item("audio", b"\x44" * 79_840),
                _Item("audio", b"\x55" * 160),
            ],
        },
    )


def test_ordered_input_buffer_oversized_single_chunk_keeps_newest_cap_tail():
    """Single chunk past cap evicts prior items and oldest chunk prefix."""
    buf = _make_buffer(items=(("audio", b"\xaa" * 320), ("dtmf", "9")))
    result = _append_and_measure(
        buf, chunk=(b"\xbb" * 500) + (b"\xcc" * 80_000)
    )
    harness.verify_contract_terms(
        result,
        expected={
            "evicted": 820,
            "buffered_bytes": 80_000,
            "dropped_before": 820,
            "taken": 820,
            "dropped_after": 0,
            "items": [_Item("audio", b"\xcc" * 80_000)],
        },
    )


_FIVE_FRAMES = tuple(("audio", bytes([i]) * 160) for i in range(1, 6))
_FIVE_FRAMES_BYTES = b"".join(bytes([i]) * 160 for i in range(1, 6))


def test_ordered_input_buffer_coalesces_small_frames_without_crossing_dtmf():
    """pop_next_chunk coalesces 20 ms frames up to 800 B, stopping at DTMF."""
    buf = _make_buffer(
        items=_FIVE_FRAMES + (("dtmf", "5"), ("audio", b"\x06" * 160))
    )
    result = _drain_buffer(buf, max_audio_bytes=audio.FLUSH_CHUNK_BYTES)
    harness.verify_contract_terms(
        result,
        expected={
            "before_bytes": 960,
            "dropped_bytes": 0,
            "items": [
                _Item("audio", _FIVE_FRAMES_BYTES),
                _Item("dtmf", "5"),
                _Item("audio", b"\x06" * 160),
            ],
            "after_bytes": 0,
            "is_empty": True,
        },
    )


_INVALID_BUFFER_CALLS: list[Callable[[], object]] = [
    lambda: audio.OrderedInputBuffer(0),
    lambda: audio.OrderedInputBuffer(-1),
    lambda: _Item("other", b"x"),  # type: ignore[arg-type]
    lambda: _Item("audio", b""),
    lambda: _Item("audio", "1"),
    lambda: _Item("dtmf", ""),
    lambda: _Item("dtmf", b"1"),
    lambda: audio.OrderedInputBuffer().pop_next_chunk(0),
    lambda: audio.OrderedInputBuffer().pop_next_chunk(-1),
    lambda: audio.OrderedInputBuffer().discard_prefix(-1, 0),
    lambda: audio.OrderedInputBuffer().discard_prefix(0, -1),
]


@pytest.mark.parametrize("bad_call", _INVALID_BUFFER_CALLS)
def test_ordered_input_buffer_enforces_constructor_and_arg_invariants(bad_call):
    """Invalid cap_bytes, InputItem, or negative/non-positive counts fail."""
    with pytest.raises(ValueError):
        bad_call()


_DISCARD_CASES = [
    (
        7,
        1,
        {
            "items": [
                _Item("audio", b"BBB"),
                _Item("dtmf", "2"),
                _Item("audio", b"CC"),
            ],
            "buffered_bytes": 5,
        },
    ),
    (
        4,
        0,
        {
            "items": [
                _Item("dtmf", "1"),
                _Item("audio", b"BBBBBB"),
                _Item("dtmf", "2"),
                _Item("audio", b"CC"),
            ],
            "buffered_bytes": 8,
        },
    ),
    (
        0,
        1,
        {
            "items": [
                _Item("audio", b"AAAA"),
                _Item("dtmf", "1"),
                _Item("audio", b"BBBBBB"),
                _Item("dtmf", "2"),
                _Item("audio", b"CC"),
            ],
            "buffered_bytes": 12,
        },
    ),
]


@pytest.mark.parametrize("audio_bytes,dtmf_count,expected", _DISCARD_CASES)
def test_ordered_input_buffer_discard_prefix_clears_partial_audio_and_dtmf(
    audio_bytes, dtmf_count, expected
):
    """discard_prefix consumes exact sent prefix and keeps unsent tail."""
    buf = _make_buffer(
        items=(
            ("audio", b"AAAA"),
            ("dtmf", "1"),
            ("audio", b"BBBBBB"),
            ("dtmf", "2"),
            ("audio", b"CC"),
        )
    )
    result = _discard_and_measure(
        buf, audio_bytes=audio_bytes, dtmf_count=dtmf_count
    )
    harness.verify_contract_terms(result, expected=expected)


def test_ordered_input_buffer_clear_resets_items_and_counters():
    """clear empties queued items and resets buffered and dropped bytes."""
    buf = _make_buffer(items=(("audio", b"x" * 10),), cap_bytes=8)
    buf.clear()
    harness.verify_contract_terms(
        {
            "is_empty": buf.is_empty,
            "buffered_bytes": buf.buffered_bytes,
            "dropped_bytes": buf.dropped_bytes,
        },
        expected={"is_empty": True, "buffered_bytes": 0, "dropped_bytes": 0},
    )
