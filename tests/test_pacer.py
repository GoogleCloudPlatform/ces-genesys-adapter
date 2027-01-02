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

"""Unit tests for the outbound pacer."""

# pylint: disable=protected-access

import asyncio
import contextlib
import unittest
from unittest import mock

import pytest

from src import pacer
from tests.fakes import clock as fake_clock
from tests.fakes import harness
from tests.fakes import telemetry


def _log_extra(log_type, data=None):
    del data  # Unused.
    return {"log_type": log_type}


class OutboundPacerTest(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        super().setUp()
        self.sent: list[bytes] = []
        self.sink_open = True
        self.on_error = mock.AsyncMock()
        self.pacer = pacer.OutboundPacer(
            send=self._send,
            sink_open=lambda: self.sink_open,
            log_extra=_log_extra,
            on_error=self.on_error,
        )

    async def _send(self, chunk: bytes) -> None:
        self.sent.append(chunk)

    async def test_first_send_is_the_prime(self):
        self.pacer.enqueue(b"\x7f" * 8000)
        self.pacer.start()
        await asyncio.sleep(pacer.SEND_INTERVAL_S + 0.1)
        await self.pacer.stop()

        self.assertEqual(len(self.sent[0]), pacer.PRIME_BYTES)

    async def test_drains_and_exits_after_end_of_stream(self):
        self.pacer.enqueue(b"\x7f" * 1000)
        self.pacer.end_of_stream = True
        self.pacer.start()

        await asyncio.wait_for(self.pacer.wait_drained(), 2.0)

        self.assertEqual(sum(len(chunk) for chunk in self.sent), 1000)

    async def test_barge_in_clears_queue_and_buffer(self):
        for _ in range(5):
            self.pacer.enqueue(b"\x7f" * 800)

        self.pacer.clear_for_barge_in()

        self.assertEqual(self.pacer.queued_chunks, 0)
        self.assertEqual(self.pacer.queued_bytes, 0)

    async def test_stops_when_sink_closes(self):
        self.sink_open = False
        self.pacer.enqueue(b"\x7f" * 800)
        self.pacer.start()

        await asyncio.wait_for(self.pacer.wait_drained(), 2.0)

        self.assertFalse(self.sent)
        self.on_error.assert_not_awaited()

    async def test_audio_dequeued_before_barge_in_is_dropped(self):
        self.pacer.enqueue(b"\x7f" * 800)
        self.pacer.clear_for_barge_in()
        # Simulate a chunk that was taken off the queue before the barge-in
        # and is only handled afterwards.
        self.pacer._queue.put_nowait(  # pylint: disable=protected-access
            (self.pacer.epoch - 1, b"\x7f" * 800)
        )
        self.pacer.enqueue(b"\x01" * 400)
        self.pacer.end_of_stream = True
        self.pacer.start()

        await asyncio.wait_for(self.pacer.wait_drained(), 2.0)

        self.assertEqual(b"".join(self.sent), b"\x01" * 400)

    async def test_drain_and_wait_returns_on_playback_completed(self):
        self.pacer.enqueue(b"\x7f" * 8000)  # 1 s of audio.
        self.pacer.start()
        loop = asyncio.get_running_loop()
        started = loop.time()
        drain = asyncio.create_task(self.pacer.drain_and_wait(cap_s=5.0))
        await asyncio.sleep(0.7)  # Prime plus one paced send.
        self.pacer.on_playback_completed()

        await asyncio.wait_for(drain, 3.0)

        self.assertLess(loop.time() - started, 2.0)

    async def test_drain_and_wait_is_capped(self):
        self.pacer.enqueue(b"\x7f" * 4000)  # Sent at once as the prime.
        self.pacer.start()
        loop = asyncio.get_running_loop()
        started = loop.time()

        await asyncio.wait_for(self.pacer.drain_and_wait(cap_s=0.1), 2.0)

        # Prime goes out after one interval; then at most the 0.1 s cap.
        self.assertLess(loop.time() - started, pacer.SEND_INTERVAL_S + 0.4)

    async def test_stop_is_idempotent(self):
        self.pacer.start()

        await self.pacer.stop()
        await self.pacer.stop()

    async def test_stop_discards_queued_audio(self):
        self.pacer.enqueue(b"\x7f" * 800)
        self.pacer.start()

        await self.pacer.stop()

        self.assertEqual(self.pacer.queued_chunks, 0)
        self.assertEqual(self.pacer.queued_bytes, 0)


@pytest.fixture(name="pacer_logs")
def _pacer_logs_fixture():
    cap = telemetry.LogCapture("src.pacer").attach()
    yield cap
    cap.detach()


def _log_field_values(
    cap: telemetry.LogCapture, *, log_type: str, field: str
) -> list:
    return [e.record[field] for e in cap.events if e.log_type == log_type]


async def _run_prime_reprime_and_barge_in() -> None:
    clk = fake_clock.FakeClock(10.0)
    prime_ev, empty_ev = asyncio.Event(), asyncio.Event()
    send_calls = 0

    def extra(log_type: str, data=None):
        if log_type == "ces_pacer_empty":
            empty_ev.set()
        elif log_type == "ces_pacer_prime":
            prime_ev.set()
        return {"log_type": log_type, **(data or {})}

    async def send(chunk: bytes) -> None:
        nonlocal send_calls
        del chunk
        send_calls += 1
        if send_calls == 1:
            await clk.advance(0.015)

    async def on_error(msg: str) -> None:
        raise AssertionError(msg)

    out = pacer.OutboundPacer(
        send=send,
        sink_open=lambda: True,
        log_extra=extra,
        on_error=on_error,
        clock=clk.now,
    )
    out.record_turn_first_audio(clk.now())
    await clk.advance(0.010)
    out.enqueue(b"\x7f" * 800)
    out.start()
    try:
        # Advance virtual clock during priming hold to verify hold exclusion.
        while out._prime_hold_started_at is None:
            await clk.sleep(0)
        await clk.advance(0.280)
        await asyncio.wait_for(prime_ev.wait(), 2.0)
        await asyncio.wait_for(empty_ev.wait(), 2.0)
        prime_ev.clear()
        out.enqueue(b"\x7f" * 800)
        await asyncio.wait_for(prime_ev.wait(), 2.0)
        barge_at = clk.now()
        await clk.advance(0.025)
        out.clear_for_barge_in(received_at=barge_at)
        out.clear_for_barge_in()
    finally:
        await out.stop()


@pytest.mark.asyncio
async def test_pacer_logs_first_audio_ms_on_prime_and_purge_ms_on_barge_in(
    pacer_logs,
):
    """Logs first_audio_ms on first turn prime and purge_ms on barge-in."""
    await asyncio.wait_for(_run_prime_reprime_and_barge_in(), 5.0)
    assert _log_field_values(
        pacer_logs, log_type="ces_pacer_prime", field="first_audio_ms"
    ) == [25, None], pacer_logs.dump_once()
    assert _log_field_values(
        pacer_logs, log_type="ces_recv_interruption_clear", field="purge_ms"
    ) == [25, 0], pacer_logs.dump_once()


async def _run_deferred_tiny_prime_and_reprime() -> int:
    clk = fake_clock.FakeClock(10.0)
    deferred_ev, prime_ev, empty_ev = (
        asyncio.Event(),
        asyncio.Event(),
        asyncio.Event(),
    )
    sent: list[bytes] = []
    sink_checks = 0

    def sink_open() -> bool:
        nonlocal sink_checks
        sink_checks += 1
        if sink_checks == 2:
            deferred_ev.set()
        return True

    def extra(log_type: str, data=None):
        if log_type == "ces_pacer_empty":
            empty_ev.set()
        elif log_type == "ces_pacer_prime":
            prime_ev.set()
        return {"log_type": log_type, **(data or {})}

    async def send(chunk: bytes) -> None:
        sent.append(chunk)

    async def on_error(msg: str) -> None:
        raise AssertionError(msg)

    out = pacer.OutboundPacer(
        send=send,
        sink_open=sink_open,
        log_extra=extra,
        on_error=on_error,
        clock=clk.now,
    )
    out.record_turn_first_audio(clk.now())
    out.enqueue(b"\x7f" * 80)
    out.start()
    try:
        await asyncio.wait_for(deferred_ev.wait(), 2.0)
        sent_before_topup = len(sent)
        out.enqueue(b"\x7f" * 800)
        await asyncio.wait_for(prime_ev.wait(), 2.0)
        await asyncio.wait_for(empty_ev.wait(), 2.0)
        prime_ev.clear()
        out.enqueue(b"\x7f" * 800)
        await asyncio.wait_for(prime_ev.wait(), 2.0)
        return sent_before_topup
    finally:
        await out.stop()


@pytest.mark.asyncio
async def test_pacer_defers_tiny_first_chunk_without_dropping_prime_log(
    pacer_logs,
):
    """Tiny first chunk deferral still logs prime once and None on re-prime."""
    sent_before = await asyncio.wait_for(
        _run_deferred_tiny_prime_and_reprime(), 5.0
    )
    assert sent_before == 0, pacer_logs.dump_once()
    assert _log_field_values(
        pacer_logs, log_type="ces_pacer_prime", field="first_audio_ms"
    ) == [0, None], pacer_logs.dump_once()


async def _run_underrun_and_turn_complete() -> None:
    clk, sent_ev = fake_clock.FakeClock(10.0), asyncio.Event()

    def extra(log_type: str, data=None):
        return {"log_type": log_type, **(data or {})}

    async def send(chunk: bytes) -> None:
        del chunk
        sent_ev.set()

    async def on_error(msg: str) -> None:
        raise AssertionError(msg)

    out = pacer.OutboundPacer(
        send=send,
        sink_open=lambda: True,
        log_extra=extra,
        on_error=on_error,
        clock=clk.now,
    )
    out.record_turn_first_audio(clk.now())
    out.enqueue(b"\x7f" * 800)
    out.start()
    try:
        await asyncio.wait_for(sent_ev.wait(), 2.0)
        sent_ev.clear()
        await clk.advance(0.350)
        out.enqueue(b"\x7f" * 800)
        await asyncio.wait_for(sent_ev.wait(), 2.0)
        sent_ev.clear()
        out.on_turn_complete()
        await clk.advance(0.500)
        out.enqueue(b"\x7f" * 800)
        await asyncio.wait_for(sent_ev.wait(), 2.0)
    finally:
        await out.stop()


@pytest.mark.asyncio
async def test_pacer_logs_underrun_mid_turn_and_suppresses_after_turn_complete(
    pacer_logs,
):
    """Emits pacer_underrun mid-turn and suppresses after TurnComplete."""
    await asyncio.wait_for(_run_underrun_and_turn_complete(), 5.0)
    assert _log_field_values(
        pacer_logs, log_type="pacer_underrun", field="gap_ms"
    ) == [250], pacer_logs.dump_once()
    assert (
        sum(e.level == "WARNING" for e in pacer_logs.events) == 1
    ), pacer_logs.dump_once()


@contextlib.asynccontextmanager
async def _blocked_drain(clk: fake_clock.FakeClock):
    entered = asyncio.Event()
    gate = asyncio.Event()

    async def blocked_send(chunk: bytes) -> None:
        del chunk
        entered.set()
        await gate.wait()

    async def fail_error(msg: str) -> None:
        raise AssertionError(msg)

    out = pacer.OutboundPacer(
        send=blocked_send,
        sink_open=lambda: True,
        log_extra=_log_extra,
        on_error=fail_error,
        clock=clk.now,
    )
    out.enqueue(b"\x7f" * 8000)
    out.start()
    try:
        await asyncio.wait_for(entered.wait(), 2.0)
        drain = asyncio.create_task(
            out.drain_and_wait(1.5, total_timeout_s=25.0, sleep=clk.sleep)
        )
        for _ in range(100):
            if not clk.pending_timers:
                await clk.sleep(0)
        assert clk.pending_timers, "drain_and_wait did not arm 25 s timer"
        yield out, drain
    finally:
        gate.set()
        await out.stop()
        clk.cancel_pending()


async def _run_drain_25s_cap() -> dict[str, object]:
    clk = fake_clock.FakeClock(10.0)
    async with _blocked_drain(clk) as (out, drain):
        await clk.advance(24.9)
        still_draining = not drain.done()
        await clk.advance(0.1)
        await asyncio.wait_for(drain, 2.0)
        return dict(
            still_draining=still_draining,
            stopped=out._stopped,
            timers=clk.pending_timers,
        )


async def _run_drain_stop_exit() -> dict[str, object]:
    clk = fake_clock.FakeClock(10.0)
    async with _blocked_drain(clk) as (out, drain):
        await out.stop()
        await asyncio.wait_for(drain, 2.0)
        return dict(stopped=out._stopped, timers=clk.pending_timers)


@pytest.mark.asyncio
async def test_pacer_drain_and_wait_enforces_25s_cap():
    """drain_and_wait stays open at 24.9 s and stops at the 25.0 s cap."""
    actual = await _run_drain_25s_cap()
    want = dict(still_draining=True, stopped=True, timers=0)
    harness.verify_contract_terms(actual, expected=want)


@pytest.mark.asyncio
async def test_pacer_drain_and_wait_exits_early_on_stop():
    """drain_and_wait exits immediately on stop() with zero pending timers."""
    actual = await _run_drain_stop_exit()
    harness.verify_contract_terms(actual, expected=dict(stopped=True, timers=0))


async def _slow_unwind_send(
    entered: asyncio.Event,
    in_unwind: asyncio.Event,
    release: asyncio.Event,
) -> None:
    entered.set()
    try:
        await release.wait()
    except asyncio.CancelledError:
        in_unwind.set()
        await release.wait()
        raise


async def _noop_pacer_err(msg: str) -> None:
    del msg


def _make_slow_unwind_pacer():
    entered, in_unwind, release = (asyncio.Event() for _ in range(3))
    out = pacer.OutboundPacer(
        send=lambda _c: _slow_unwind_send(entered, in_unwind, release),
        sink_open=lambda: True,
        log_extra=_log_extra,
        on_error=_noop_pacer_err,
    )
    out.enqueue(b"\xff" * 4000)
    out.enqueue(b"\xff" * 4000)
    out.start()
    return out, entered, in_unwind, release


async def _await_caller_cancelled(
    task: asyncio.Task[None], release: asyncio.Event
) -> bool:
    task.cancel()
    release.set()
    try:
        await asyncio.wait_for(task, timeout=2.0)
        return False
    except asyncio.CancelledError:
        return True


async def _call_and_record(
    out: pacer.OutboundPacer, method_name: str, ran_after: list[bool]
) -> None:
    await getattr(out, method_name)()
    ran_after.append(True)


async def _run_pacer_caller_cancel(method_name: str) -> dict[str, object]:
    out, entered, in_unwind, release = _make_slow_unwind_pacer()
    ran_after: list[bool] = []
    await asyncio.wait_for(entered.wait(), timeout=2.0)
    caller_task = asyncio.create_task(
        _call_and_record(out, method_name, ran_after)
    )
    await asyncio.wait_for(in_unwind.wait(), timeout=2.0)
    cancelled = await _await_caller_cancelled(caller_task, release)
    result: dict[str, object] = dict(
        cancelled=cancelled, ran_after=len(ran_after)
    )
    if method_name == "stop":
        result["queued_after"] = out._queue.qsize() + len(out._buffer)
        result["task_cleared"] = out._task is None
    return result


@pytest.mark.parametrize(
    ("method_name", "want"),
    [
        (
            "stop",
            dict(
                cancelled=True, ran_after=0, queued_after=0, task_cleared=True
            ),
        ),
        ("cancel_task", dict(cancelled=True, ran_after=0)),
    ],
)
@pytest.mark.asyncio
async def test_pacer_stop_and_cancel_task_reraise_caller_cancellation(
    method_name, want
):
    """stop() and cancel_task() re-raise when the calling task is cancelled."""
    actual = await _run_pacer_caller_cancel(method_name)
    harness.verify_contract_terms(actual, expected=want)


if __name__ == "__main__":
    unittest.main()
