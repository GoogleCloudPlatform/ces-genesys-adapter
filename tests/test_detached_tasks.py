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

"""Unit tests for the bounded detached teardown task tracker."""

# pylint: disable=protected-access

import asyncio
import math

import pytest

from src import detached_tasks
from tests.fakes import clock as fake_clock
from tests.fakes import telemetry
from tests.fakes.harness import verify_contract_terms
from tests.fakes.harness import verify_log_absent

Tracker = detached_tasks.DetachedTaskTracker


@pytest.fixture(name="log_capture")
def _log_capture_fixture():
    cap = telemetry.LogCapture("src.detached_tasks").attach()
    yield cap
    cap.detach()


async def _wait(gate: asyncio.Event) -> None:
    await gate.wait()


def _new_tracker() -> tuple[Tracker, fake_clock.FakeClock, asyncio.Event]:
    clk = fake_clock.FakeClock()
    return Tracker(clock=clk), clk, asyncio.Event()


def _submit(tracker: Tracker, gate: asyncio.Event, n: int) -> int:
    return sum(
        tracker.try_submit(_wait(gate), name="hangup_finish") for _ in range(n)
    )


async def _fill_and_overflow(*, count: int) -> dict[str, object]:
    tracker, _, gate = _new_tracker()
    accepted = _submit(tracker, gate, count)
    extra = _wait(gate)
    extra_accepted = tracker.try_submit(extra, name="hangup_finish")
    out = dict(
        accepted=accepted,
        extra_accepted=extra_accepted,
        coro_closed=extra.cr_frame is None,
        active=tracker.active_count,
        idle_active=tracker._idle_event.is_set(),
    )
    gate.set()
    await asyncio.wait_for(tracker.drain(1.0), timeout=1.0)
    return out


async def _free_one_and_resubmit() -> dict[str, object]:
    tracker, clk, rest = _new_tracker()
    first = asyncio.Event()
    _submit(tracker, first, 1)
    _submit(tracker, rest, tracker.cap - 1)
    await clk.advance(0.0)
    first.set()
    await clk.advance(0.0)
    out = dict(
        active_after=tracker.active_count,
        resubmitted=bool(_submit(tracker, rest, 1)),
    )
    rest.set()
    await asyncio.wait_for(tracker.drain(1.0), timeout=1.0)
    return out


async def _run_drain(*, delay_s: float, timeout_s: float) -> dict[str, object]:
    tracker, clk, gate = _new_tracker()
    coro = _wait(gate) if delay_s > timeout_s else clk.sleep(delay_s)
    tracker.try_submit(coro, name="hangup_finish")
    task = asyncio.create_task(tracker.drain(timeout_s))
    await clk.advance(min(delay_s, timeout_s))
    pending = await asyncio.wait_for(task, timeout=1.0)
    out = dict(pending=pending, now=clk.now(), timers=clk.pending_timers)
    gate.set()
    await clk.advance(0.0)
    return out


async def _run_failing(cap: telemetry.LogCapture) -> dict[str, object]:
    tracker, clk, _ = _new_tracker()

    async def _boom() -> None:
        raise RuntimeError("secret-canary-payload")

    tracker.try_submit(_boom(), name="hangup_finish")
    await clk.advance(0.0)
    ev = cap.events[-1] if cap.events else None
    rec = ev.record if ev else {}
    return dict(
        active=tracker.active_count,
        task_name=rec.get("task_name"),
        exc_type=rec.get("exc_type"),
        level=ev.level if ev else None,
    )


async def _run_non_destructive(*, mode: str) -> dict[str, object]:
    tracker, clk, gate = _new_tracker()
    tracker.try_submit(_wait(gate), name="hangup_finish")
    tracked = next(iter(tracker._tasks))
    task = asyncio.create_task(tracker.drain(2.0))
    await clk.advance(0.0)
    if mode == "timeout":
        await clk.advance(2.0)
        pending = await asyncio.wait_for(task, timeout=1.0)
        raised = False
    else:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=1.0)
        pending = tracker.active_count
        raised = True
    out = dict(
        pending=pending,
        done=tracked.done(),
        cancelled=tracked.cancelled(),
        timers=clk.pending_timers,
        raised=raised,
    )
    gate.set()
    await clk.advance(0.0)
    return out


async def _run_refill() -> dict[str, object]:
    tracker, clk, _ = _new_tracker()
    tracker.try_submit(clk.sleep(1.0), name="agent_end_finish")
    next(iter(tracker._tasks)).add_done_callback(
        lambda _: tracker.try_submit(
            clk.sleep(1.5), name="duration_limit_finish"
        )
    )
    task = asyncio.create_task(tracker.drain(3.0))
    await clk.advance(1.0)
    mid_done = task.done()
    await clk.advance(1.5)
    pending = await asyncio.wait_for(task, timeout=1.0)
    return dict(
        mid_done=mid_done,
        pending=pending,
        now=clk.now(),
        timers=clk.pending_timers,
    )


async def _cancel_one() -> dict[str, object]:
    tracker, clk, gate = _new_tracker()
    tracker.try_submit(_wait(gate), name="hangup_finish")
    await clk.advance(0.0)
    next(iter(tracker._tasks)).cancel()
    await clk.advance(0.0)
    return dict(active=tracker.active_count, idle=tracker._idle_event.is_set())


@pytest.mark.asyncio
async def test_try_submit_accepts_up_to_cap_and_rejects_at_cap():
    """Accepts tasks up to capacity 200 and closes the 201st coroutine."""
    result = await _fill_and_overflow(count=200)
    want = dict(
        accepted=200,
        extra_accepted=False,
        coro_closed=True,
        active=200,
        idle_active=False,
    )
    verify_contract_terms(result, expected=want)


@pytest.mark.asyncio
async def test_completed_task_frees_slot_for_next_submission():
    """Completing an active task frees its slot for subsequent submission."""
    result = await _free_one_and_resubmit()
    verify_contract_terms(
        result, expected=dict(active_after=199, resubmitted=True)
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "delay_s,timeout_s,pending,now",
    [(0.5, 2.0, 0, 0.5), (5.0, 2.0, 1, 2.0), (5.0, 0.0, 1, 0.0)],
)
async def test_drain_waits_for_finishing_tasks_and_bounds_slow_tasks(
    delay_s, timeout_s, pending, now
):
    """Drain completes fast tasks and bounds slow or zero-budget drains."""
    result = await _run_drain(delay_s=delay_s, timeout_s=timeout_s)
    verify_contract_terms(
        result, expected=dict(pending=pending, now=now, timers=0)
    )


@pytest.mark.asyncio
async def test_failed_detached_task_logs_and_releases_slot(log_capture):
    """Task exception is logged without crashing loop and releases slot."""
    result = await _run_failing(log_capture)
    log_capture.verify_events(["detached_task_error"])
    want = dict(
        active=0,
        task_name="hangup_finish",
        exc_type="RuntimeError",
        level="ERROR",
    )
    verify_contract_terms(result, expected=want, logs=log_capture)
    verify_log_absent(log_capture, text="secret-canary-payload")


@pytest.mark.parametrize("bad_cap", [0, -1, True, False])
def test_tracker_rejects_non_positive_or_bool_cap(bad_cap, log_capture):
    """Constructor rejects zero, negative, or bool capacity with ValueError."""
    with pytest.raises(ValueError):
        Tracker(cap=bad_cap)
    verify_contract_terms(
        dict(events=len(log_capture.events)),
        expected=dict(events=0),
        logs=log_capture,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_timeout", [-1.0, math.nan, math.inf, True])
async def test_drain_rejects_negative_or_non_finite_timeout_and_handles_zero(
    bad_timeout,
):
    """Drain rejects invalid timeouts with ValueError."""
    tracker, _, _ = _new_tracker()
    with pytest.raises(ValueError):
        await tracker.drain(bad_timeout)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,raised", [("timeout", False), ("cancel", True)])
async def test_drain_does_not_cancel_pending_tasks_on_timeout_or_caller_cancel(
    mode, raised
):
    """Timeout or caller cancel leaves tracked tasks running and zero timers."""
    result = await _run_non_destructive(mode=mode)
    want = dict(pending=1, done=False, cancelled=False, timers=0, raised=raised)
    verify_contract_terms(result, expected=want)


@pytest.mark.asyncio
async def test_drain_waits_for_task_submitted_while_draining_within_deadline():
    """Task submitted before idle completes within the same drain deadline."""
    result = await _run_refill()
    want = dict(mid_done=False, pending=0, now=2.5, timers=0)
    verify_contract_terms(result, expected=want)


@pytest.mark.asyncio
async def test_cancelled_detached_task_releases_slot_without_error_log(
    log_capture,
):
    """Cancelled task releases its slot and idle event with zero error logs."""
    result = await _cancel_one()
    verify_contract_terms(
        dict(result, events=len(log_capture.events)),
        expected=dict(active=0, idle=True, events=0),
        logs=log_capture,
    )


def test_empty_tracker_remains_truthy_for_optional_dependency_checks(
    log_capture,
):
    """Empty tracker evaluates truthy so callers do not fall back to legacy."""
    tracker = Tracker()
    actual = dict(
        truthy=bool(tracker),
        active=tracker.active_count,
        events=len(log_capture.events),
    )
    verify_contract_terms(
        actual, expected=dict(truthy=True, active=0, events=0), logs=log_capture
    )
