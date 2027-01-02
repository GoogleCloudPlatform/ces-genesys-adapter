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

"""Unit and contract tests for graceful instance shutdown draining."""

# pylint: disable=protected-access

import asyncio
from collections.abc import Awaitable, Callable
import dataclasses
import json
import math
import signal
import time
from typing import Any

from fastapi.websockets import WebSocketState
import pytest
import websockets
from websockets import protocol as ws_protocol

from src import auth
from src import call_session
from src import detached_tasks
from src import genesys_ws
from src import health
from src import main
from src import pacer
from src import shutdown
from src.backends import base
from src.backends import ces_websocket
from tests.fakes import ces_server
from tests.fakes import clock as fake_clock
from tests.fakes import genesys_peer
from tests.fakes import harness
from tests.fakes import starlette_ws
from tests.fakes import telemetry
from tests.fakes.harness import verify_contract_terms
from tests.fakes.harness import verify_log_absent


@pytest.fixture(name="log_capture")
def _log_capture_fixture():
    cap = telemetry.LogCapture("src.shutdown").attach()
    yield cap
    cap.detach()


class _FnCall:
    """Drainable call delegating `shutdown_for_instance_stop` to a coroutine."""

    def __init__(self, fn: Callable[[], Awaitable[None]]) -> None:
        self._fn = fn

    async def shutdown_for_instance_stop(self) -> None:
        """Runs the configured drain coroutine."""
        await self._fn()


@dataclasses.dataclass(frozen=True)
class _CoordOpts:
    """Optional collaborator overrides for `_make_coord`."""

    calls: tuple[shutdown.DrainableCall, ...] = ()
    budget: shutdown.ShutdownBudget | None = None
    loop: Any = None
    on_draining: Callable[[], None] | None = None
    on_complete: Callable[[int], None] | None = None
    on_stop_auth_refresh: Callable[[], None] | None = None
    on_stop_background: Callable[[], Awaitable[None]] | None = None


def _make_coord(clk: Any, opts: _CoordOpts | None = None) -> tuple[
    shutdown.ShutdownCoordinator,
    detached_tasks.DetachedTaskTracker,
    list[int],
]:
    cfg = opts or _CoordOpts()
    reg = shutdown.OpenCallRegistry()
    for call in cfg.calls:
        reg.register(call)
    tracker = detached_tasks.DetachedTaskTracker(clock=clk)
    completed: list[int] = []
    deps = shutdown.ShutdownDeps(
        open_calls=reg,
        detached_tasks=tracker,
        on_draining=cfg.on_draining or (lambda: None),
        on_complete=cfg.on_complete or completed.append,
        on_stop_auth_refresh=cfg.on_stop_auth_refresh,
        on_stop_background=cfg.on_stop_background,
        clock=clk,
        loop=cfg.loop,
    )
    return (
        shutdown.ShutdownCoordinator(deps, budget=cfg.budget),
        tracker,
        completed,
    )


class _DummyCall:
    """Minimal drainable handle for `OpenCallRegistry` unit tests."""

    async def shutdown_for_instance_stop(self) -> None:
        """No-op drain used only for registry membership checks."""


def _rejects_none(reg: shutdown.OpenCallRegistry) -> bool:
    try:
        reg.register(None)  # type: ignore[arg-type]
    except ValueError:
        return True
    return False


def _registry_duplicate() -> dict[str, Any]:
    reg, call_a = shutdown.OpenCallRegistry(), _DummyCall()
    empty_truthy = bool(reg)
    reg.register(call_a)
    reg.register(call_a)
    return dict(empty_truthy=empty_truthy, count=reg.count)


def _registry_reject_none() -> dict[str, Any]:
    reg = shutdown.OpenCallRegistry()
    return dict(rejected=_rejects_none(reg), count=reg.count)


def _registry_absent_unregister() -> dict[str, Any]:
    reg = shutdown.OpenCallRegistry()
    reg.unregister(_DummyCall())
    return dict(empty_truthy=bool(reg), count=reg.count)


def _registry_snapshot_isolation() -> dict[str, Any]:
    reg, call_a, call_b = (
        shutdown.OpenCallRegistry(),
        _DummyCall(),
        _DummyCall(),
    )
    reg.register(call_a)
    reg.register(call_b)
    snap = reg.snapshot()
    reg.unregister(call_a)
    return dict(
        snap_len=len(snap),
        snap_has_a=call_a in snap,
        count=reg.count,
        remaining_is_b=reg.snapshot() == [call_b],
    )


@pytest.mark.parametrize(
    "kwargs",
    [
        dict(call_drain_timeout_s=0.0),
        dict(call_drain_timeout_s=-1.0),
        dict(call_drain_timeout_s=math.nan),
        dict(call_drain_timeout_s=math.inf),
        dict(call_drain_timeout_s=True),
        dict(call_drain_timeout_s=7.1, total_drain_budget_s=7.0),
        dict(cancel_unwind_grace_s=-0.1),
        dict(cancel_unwind_grace_s=7.1, total_drain_budget_s=7.0),
        dict(cancel_unwind_grace_s=False),
        dict(total_drain_budget_s=math.inf),
        dict(graceful_shutdown_timeout_s=0),
        dict(graceful_shutdown_timeout_s=-1),
        dict(graceful_shutdown_timeout_s=True),
        dict(graceful_shutdown_timeout_s=2.0),
        dict(total_drain_budget_s=7.95, graceful_shutdown_timeout_s=2),
        dict(total_drain_budget_s=7.31, graceful_shutdown_timeout_s=2),
    ],
)
def test_shutdown_budget_enforces_ordering_and_cloud_run_10s_margin(kwargs):
    """ShutdownBudget rejects invalid ordering or totals past 10 s margin."""
    with pytest.raises(ValueError):
        shutdown.ShutdownBudget(**kwargs)


@pytest.mark.parametrize(
    ("kwargs", "want"),
    [
        ({}, dict(total=7.0, graceful=2, unwind=0.25)),
        (
            dict(
                call_drain_timeout_s=2.0,
                cancel_unwind_grace_s=0.0,
                total_drain_budget_s=7.3,
                graceful_shutdown_timeout_s=2,
            ),
            dict(total=7.3, graceful=2, unwind=0.0),
        ),
    ],
    ids=["default", "exact_10s_margin"],
)
def test_shutdown_budget_accepts_default_and_exact_10s_margin(kwargs, want):
    """Default 7 s + 2 s and exact 10 s margin budgets construct cleanly."""
    budget = shutdown.ShutdownBudget(**kwargs)
    actual = dict(
        total=budget.total_drain_budget_s,
        graceful=budget.graceful_shutdown_timeout_s,
        unwind=budget.cancel_unwind_grace_s,
    )
    verify_contract_terms(actual, expected=want)


@pytest.mark.parametrize(
    ("runner", "want"),
    [
        (_registry_duplicate, dict(empty_truthy=True, count=1)),
        (_registry_reject_none, dict(rejected=True, count=0)),
        (_registry_absent_unregister, dict(empty_truthy=True, count=0)),
        (
            _registry_snapshot_isolation,
            dict(snap_len=2, snap_has_a=True, count=1, remaining_is_b=True),
        ),
    ],
    ids=[
        "duplicate_register",
        "reject_none",
        "absent_unregister",
        "snapshot_isolation",
    ],
)
def test_open_call_registry_idempotent_and_snapshot_isolated(runner, want):
    """Registry deduplicates, ignores absent unregister, isolates snapshot."""
    result = runner()
    verify_contract_terms(result, expected=want)


def test_shutdown_call_timeout_constants_fit_within_drain_and_unwind_caps():
    """Per-call shutdown timeouts fit inside drain cap and unwind grace."""
    per_call_s = (
        call_session.SHUTDOWN_TASK_UNWIND_S
        + call_session.SHUTDOWN_DISCONNECT_SEND_TIMEOUT_S
        + call_session.SHUTDOWN_CLOSE_WAIT_S
        + call_session.SHUTDOWN_ABORT_TIMEOUT_S
    )
    assert per_call_s <= shutdown.SHUTDOWN_CALL_DRAIN_TIMEOUT_S
    assert (
        call_session.SHUTDOWN_ABORT_TIMEOUT_S
        < shutdown.SHUTDOWN_CANCEL_UNWIND_GRACE_S
    )


async def _step(clk: fake_clock.FakeClock, timers: int, dt: float) -> None:
    for _ in range(20):
        if clk.pending_timers >= timers:
            break
        await clk.advance(0.0)
    await clk.advance(dt)


async def _slow_unwind_call(clk: fake_clock.FakeClock) -> None:
    try:
        await clk.sleep(10.0)
    except asyncio.CancelledError:
        await clk.sleep(1.5)


async def _run_uncooperative_unwind() -> dict[str, Any]:
    clk = fake_clock.FakeClock()
    budget = shutdown.ShutdownBudget(
        call_drain_timeout_s=0.2,
        cancel_unwind_grace_s=0.25,
        total_drain_budget_s=0.5,
        graceful_shutdown_timeout_s=2,
    )
    call = _FnCall(lambda: _slow_unwind_call(clk))
    coord, _, done = _make_coord(clk, _CoordOpts(calls=(call,), budget=budget))
    task = asyncio.create_task(coord.drain(signal.SIGTERM))
    await _step(clk, 2, 0.2)
    await _step(clk, 2, 0.25)
    summary = await asyncio.wait_for(task, timeout=1.0)
    parked = coord.orphaned_task_count
    await clk.advance(1.5)
    return dict(
        parked=parked,
        after_unwind=coord.orphaned_task_count,
        timed_out=summary.timed_out_calls,
        within_budget=summary.elapsed_s <= 0.5,
        completed=done,
        timers=clk.pending_timers,
    )


def _event_fields(cap: telemetry.LogCapture, log_type: str) -> dict[str, Any]:
    for ev in cap.events:
        if ev.log_type == log_type:
            return dict(level=ev.level, **ev.record)
    return {}


@pytest.mark.asyncio
async def test_coordinator_bounds_uncooperative_call_cancel_unwind(log_capture):
    """Slow cancel unwind is parked so exit handler runs within total budget."""
    result = await asyncio.wait_for(_run_uncooperative_unwind(), timeout=5.0)
    log_capture.verify_events(["instance_shutdown", "shutdown"])
    want = dict(
        parked=1,
        after_unwind=0,
        timed_out=1,
        within_budget=True,
        completed=[signal.SIGTERM],
        timers=0,
    )
    verify_contract_terms(result, expected=want, logs=log_capture)
    verify_contract_terms(
        _event_fields(log_capture, "instance_shutdown"),
        expected=dict(level="WARNING", open_calls=1, connectivity_mode="ces"),
        logs=log_capture,
    )


class _DeferredLoop:
    """Loop proxy queuing `call_soon_threadsafe` callbacks to simulate lag."""

    def __init__(self) -> None:
        self._queued: list[tuple[Callable[..., Any], tuple[Any, ...]]] = []

    def call_soon_threadsafe(
        self, callback: Callable[..., Any], *args: Any
    ) -> None:
        """Records `callback` without running it until `flush()`."""
        self._queued.append((callback, args))

    def flush(self) -> None:
        """Runs queued callbacks in FIFO order on the live event loop."""
        for callback, args in self._queued:
            callback(*args)
        self._queued.clear()


class _GatedCancelClock:
    """Clock wrapper pausing inside cancelled `sleep()` for unwind tests."""

    def __init__(self, inner: fake_clock.FakeClock) -> None:
        self._inner = inner
        self.unwind_entered = asyncio.Event()
        self.release_unwind = asyncio.Event()

    def now(self) -> float:
        """Returns virtual seconds from the wrapped clock."""
        return self._inner.now()

    async def sleep(self, delay_s: float) -> None:
        """Pauses on cancellation until released, then re-raises cancel."""
        try:
            await self._inner.sleep(delay_s)
        except asyncio.CancelledError:
            self.unwind_entered.set()
            await self.release_unwind.wait()
            raise


async def _boom_call() -> None:
    raise RuntimeError("secret-shutdown-payload")


async def _mark_sibling(clk: fake_clock.FakeClock, drained: list[bool]) -> None:
    await clk.sleep(0.1)
    drained.append(True)


async def _record_cancel_at(
    clk: fake_clock.FakeClock, times: list[float]
) -> None:
    try:
        await clk.sleep(10.0)
    except asyncio.CancelledError:
        times.append(clk.now())
        raise


async def _cancellable_call(
    clk: fake_clock.FakeClock,
    unwind_gate: asyncio.Event,
    cancelled_out: list[bool],
) -> None:
    try:
        await clk.sleep(10.0)
    except asyncio.CancelledError:
        cancelled_out.append(True)
        await unwind_gate.wait()
        raise


async def _drive_lagged_drain(
    clk: fake_clock.FakeClock,
    coord: shutdown.ShutdownCoordinator,
    loop: _DeferredLoop,
) -> shutdown.ShutdownSummary:
    coord.on_signal(signal.SIGTERM)
    await clk.advance(0.5)
    loop.flush()
    await _step(clk, 2, 2.0)
    await clk.advance(0.0)
    await _step(clk, 1, 4.5)
    assert coord.drain_task is not None
    return await asyncio.wait_for(coord.drain_task, timeout=1.0)


async def _expect_cancelled(task: asyncio.Task[Any]) -> None:
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=1.0)


async def _cancel_live_drain(
    clk: fake_clock.FakeClock, coord: shutdown.ShutdownCoordinator
) -> None:
    task = asyncio.create_task(coord.drain(signal.SIGTERM))
    await _step(clk, 2, 0.0)
    task.cancel()
    await _expect_cancelled(task)


async def _release_gates_and_drain(
    gates: tuple[asyncio.Event, ...],
    tracker: detached_tasks.DetachedTaskTracker,
) -> None:
    for gate in gates:
        gate.set()
    await asyncio.wait_for(tracker.drain(1.0), timeout=1.0)


async def _run_single_call_error(
    cap: telemetry.LogCapture,
) -> dict[str, Any]:
    clk, drained = fake_clock.FakeClock(), []
    calls = (
        _FnCall(_boom_call),
        _FnCall(lambda: _mark_sibling(clk, drained)),
    )
    coord, tracker, done = _make_coord(clk, _CoordOpts(calls=calls))
    tracker.try_submit(clk.sleep(0.2), name="hangup_finish")
    task = asyncio.create_task(coord.drain(signal.SIGTERM))
    await _step(clk, 3, 0.1)
    await _step(clk, 1, 0.2)
    summary = await asyncio.wait_for(task, timeout=1.0)
    err_ev = _event_fields(cap, "shutdown")
    return dict(
        open_calls=summary.open_calls_count,
        failed=summary.failed_calls,
        pending_detached=summary.pending_detached_tasks,
        sibling_drained=bool(drained),
        completed=done,
        exc_type=err_ev.get("exc_type"),
        err_level=err_ev.get("level"),
        error_count=sum(1 for ev in cap.events if ev.level == "ERROR"),
    )


async def _run_hung_call_and_lag(
    cap: telemetry.LogCapture,
) -> dict[str, Any]:
    clk, loop, cancelled_at = fake_clock.FakeClock(), _DeferredLoop(), []
    call = _FnCall(lambda: _record_cancel_at(clk, cancelled_at))
    coord, tracker, done = _make_coord(
        clk, _CoordOpts(calls=(call,), loop=loop)
    )
    gate = asyncio.Event()
    tracker.try_submit(gate.wait(), name="hangup_finish")
    summary = await _drive_lagged_drain(clk, coord, loop)
    await _release_gates_and_drain((gate,), tracker)
    warn_ev = _event_fields(cap, "shutdown")
    return dict(
        cancelled_at=cancelled_at,
        timed_out=summary.timed_out_calls,
        pending_detached=summary.pending_detached_tasks,
        elapsed_s=summary.elapsed_s,
        completed=done,
        timers=clk.pending_timers,
        warn_timed_out=warn_ev.get("timed_out_calls"),
        warn_level=warn_ev.get("level"),
    )


async def _run_external_cancel() -> dict[str, Any]:
    clk, cancelled = fake_clock.FakeClock(), []
    unwind_gate, detached_gate = asyncio.Event(), asyncio.Event()
    call = _FnCall(lambda: _cancellable_call(clk, unwind_gate, cancelled))
    coord, tracker, done = _make_coord(clk, _CoordOpts(calls=(call,)))
    tracker.try_submit(detached_gate.wait(), name="hangup_finish")
    await _cancel_live_drain(clk, coord)
    out = dict(
        call_cancelled=bool(cancelled),
        parked=coord.orphaned_task_count,
        completed=list(done),
        timers=clk.pending_timers,
        detached_active=tracker.active_count,
    )
    await _release_gates_and_drain((unwind_gate, detached_gate), tracker)
    out["after_cleanup"] = coord.orphaned_task_count
    return out


async def _run_waiter_unwind_cancel() -> dict[str, Any]:
    inner, call_gate = fake_clock.FakeClock(), asyncio.Event()
    clk = _GatedCancelClock(inner)
    coord, _, done = _make_coord(
        clk, _CoordOpts(calls=(_FnCall(call_gate.wait),))
    )
    task = asyncio.create_task(coord.drain(signal.SIGTERM))
    await inner.advance(0.0)
    call_gate.set()
    await asyncio.wait_for(clk.unwind_entered.wait(), timeout=1.0)
    task.cancel()
    clk.release_unwind.set()
    await _expect_cancelled(task)
    return dict(
        cancelled=task.cancelled(),
        completed=done,
        timers=inner.pending_timers,
    )


@pytest.mark.asyncio
async def test_coordinator_isolates_single_call_error_and_completes_drain(
    log_capture,
):
    """Failing call drain logs exc_type, drains siblings, calls exit handler."""
    result = await _run_single_call_error(log_capture)
    log_capture.verify_events(["instance_shutdown", "shutdown"])
    want = dict(
        open_calls=2,
        failed=1,
        pending_detached=0,
        sibling_drained=True,
        completed=[signal.SIGTERM],
        exc_type="RuntimeError",
        err_level="ERROR",
        error_count=1,
    )
    verify_contract_terms(result, expected=want, logs=log_capture)
    verify_log_absent(log_capture, text="secret-shutdown-payload")


@pytest.mark.asyncio
async def test_coordinator_caps_hung_call_and_drains_remaining_budget(
    log_capture,
):
    """Hung call cancels at 2 s cap; detached drain gets remaining budget."""
    result = await _run_hung_call_and_lag(log_capture)
    log_capture.verify_events(["instance_shutdown", "shutdown"])
    want = dict(
        cancelled_at=[2.5],
        timed_out=1,
        pending_detached=1,
        elapsed_s=7.0,
        completed=[signal.SIGTERM],
        timers=0,
        warn_timed_out=1,
        warn_level="WARNING",
    )
    verify_contract_terms(result, expected=want, logs=log_capture)


@pytest.mark.asyncio
async def test_coordinator_external_cancel_cleans_up_without_exit():
    """Cancelling drain cancels call tasks, leaves exit handler uncalled."""
    result = await _run_external_cancel()
    want = dict(
        call_cancelled=True,
        parked=1,
        after_cleanup=0,
        completed=[],
        timers=0,
        detached_active=1,
    )
    verify_contract_terms(result, expected=want)


@pytest.mark.asyncio
async def test_coordinator_cancel_during_waiter_unwind_propagates():
    """Cancel arriving during waiter cleanup propagates without exit handler."""
    result = await _run_waiter_unwind_cancel()
    want = dict(cancelled=True, completed=[], timers=0)
    verify_contract_terms(result, expected=want)


def _closed_real_loop() -> asyncio.AbstractEventLoop:
    loop = asyncio.new_event_loop()
    loop.close()
    return loop


def _run_closed_loop_fallback(loop: Any) -> dict[str, Any]:
    clk = fake_clock.FakeClock()
    coord, _, done = _make_coord(clk, _CoordOpts(loop=loop))
    first = coord.on_signal(signal.SIGTERM)
    second = coord.on_signal(signal.SIGINT)
    return dict(
        first=first,
        second=second,
        completed=done,
        drain_started=coord.drain_started,
        drain_task=coord.drain_task,
    )


async def _gate_then_raise_not_impl(gate: asyncio.Event) -> None:
    await gate.wait()
    raise NotImplementedError("stub-drain-boom")


def _record_during_and_raise(holder: list[Any], seen: dict[str, Any]) -> None:
    coord_ref, done_ref = holder[0]
    seen["during"] = coord_ref.on_signal(signal.SIGINT)
    seen["before_done"] = list(done_ref)
    raise RuntimeError("draining-boom")


async def _run_on_draining_error() -> dict[str, Any]:
    clk, holder, seen = fake_clock.FakeClock(), [], {}
    opts = _CoordOpts(
        on_draining=lambda: _record_during_and_raise(holder, seen)
    )
    coord, _, done = _make_coord(clk, opts)
    holder.append((coord, done))
    with pytest.raises(RuntimeError):
        await asyncio.wait_for(coord.drain(signal.SIGTERM), timeout=1.0)
    post = coord.on_signal(signal.SIGINT)
    return dict(**seen, post=post, completed=done)


async def _run_call_stub_error() -> dict[str, Any]:
    clk, gate = fake_clock.FakeClock(), asyncio.Event()
    call = _FnCall(lambda: _gate_then_raise_not_impl(gate))
    coord, _, done = _make_coord(clk, _CoordOpts(calls=(call,)))
    task = asyncio.create_task(coord.drain(signal.SIGTERM))
    await _step(clk, 1, 0.0)
    during, before_done = coord.on_signal(signal.SIGINT), list(done)
    gate.set()
    with pytest.raises(NotImplementedError):
        await asyncio.wait_for(task, timeout=1.0)
    post = coord.on_signal(signal.SIGINT)
    return dict(
        during=during, before_done=before_done, post=post, completed=done
    )


async def _run_signal_parity_case(
    first_sig: int, dup_sigs: tuple[int, ...]
) -> dict[str, Any]:
    clk, loop = fake_clock.FakeClock(), _DeferredLoop()
    draining_calls, call_done = [], []
    opts = _CoordOpts(
        calls=(_FnCall(lambda: _mark_sibling(clk, call_done)),),
        loop=loop,
        on_draining=lambda: draining_calls.append(True),
    )
    coord, tracker, completed = _make_coord(clk, opts)
    tracker.try_submit(clk.sleep(0.2), name="hangup_finish")
    return await _drive_signal_parity(
        clk,
        coord,
        dict(
            loop=loop,
            first_sig=first_sig,
            dup_sigs=dup_sigs,
            draining_calls=draining_calls,
            forwarded=completed,
            call_done=call_done,
        ),
    )


async def _drive_signal_parity(
    clk: fake_clock.FakeClock,
    coord: shutdown.ShutdownCoordinator,
    ctx_map: dict[str, Any],
) -> dict[str, Any]:
    first = coord.on_signal(ctx_map["first_sig"])
    ctx_map["loop"].flush()
    await _step(clk, 2, 0.0)
    dups = [coord.on_signal(sig) for sig in ctx_map["dup_sigs"]]
    await _step(clk, 2, 0.1)
    await _step(clk, 1, 0.2)
    assert coord.drain_task is not None
    summary = await asyncio.wait_for(coord.drain_task, timeout=1.0)
    return dict(
        first=first,
        dups=dups,
        draining_count=len(ctx_map["draining_calls"]),
        call_done=bool(ctx_map["call_done"]),
        pending_detached=summary.pending_detached_tasks,
        open_calls=summary.open_calls_count,
        forwarded=ctx_map["forwarded"],
    )


@pytest.mark.parametrize("loop_factory", [lambda: None, _closed_real_loop])
def test_coordinator_signal_on_closed_loop_falls_back_to_saved_handler(
    loop_factory,
):
    """Signal arriving on a closed event loop delegates to exit handler."""
    result = _run_closed_loop_fallback(loop_factory())
    want = dict(
        first=True,
        second=False,
        completed=[signal.SIGTERM, signal.SIGINT],
        drain_started=True,
        drain_task=None,
    )
    verify_contract_terms(result, expected=want)


@pytest.mark.parametrize(
    "runner",
    [_run_on_draining_error, _run_call_stub_error],
    ids=["runtime_error", "not_implemented_error"],
)
@pytest.mark.asyncio
async def test_coordinator_runs_exit_handler_on_error_and_forwards_signal(
    runner,
):
    """Drain error still runs exit handler; post-drain signals forward."""
    result = await asyncio.wait_for(runner(), timeout=5.0)
    want = dict(
        during=False,
        before_done=[],
        post=False,
        completed=[signal.SIGTERM, signal.SIGINT],
    )
    verify_contract_terms(result, expected=want)


@pytest.mark.parametrize(
    ("first_sig", "dup_sigs"),
    [
        (signal.SIGTERM, (signal.SIGTERM, signal.SIGINT)),
        (signal.SIGINT, (signal.SIGINT, signal.SIGTERM)),
    ],
)
@pytest.mark.asyncio
async def test_duplicate_signals_ignored_during_drain_and_sigint_parity(
    first_sig, dup_sigs, log_capture
):
    """Duplicate signals during drain are ignored; SIGINT matches SIGTERM."""
    result = await asyncio.wait_for(
        _run_signal_parity_case(first_sig, dup_sigs), timeout=5.0
    )
    log_capture.verify_events(["instance_shutdown"])
    want = dict(
        first=True,
        dups=[False, False],
        draining_count=1,
        call_done=True,
        pending_detached=0,
        open_calls=1,
        forwarded=[first_sig],
    )
    verify_contract_terms(result, expected=want, logs=log_capture)


def _raise_secret_signal_err() -> None:
    raise RuntimeError("secret-saved-handler-text")


def _saved_handler_input(
    kind: str, called: list[tuple[int, Any]]
) -> tuple[int, Any]:
    handlers: dict[str, tuple[int, Any]] = {
        "callable": (signal.SIGTERM, lambda s, f: called.append((s, f))),
        "sig_dfl": (signal.SIGTERM, signal.SIG_DFL),
        "sig_ign": (signal.SIGINT, signal.SIG_IGN),
        "none": (signal.SIGINT, None),
        "raising": (signal.SIGTERM, lambda s, f: _raise_secret_signal_err()),
    }
    return handlers[kind]


def _run_saved_handler_case(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> tuple[dict[str, Any], telemetry.LogCapture]:
    ops, called = [], []
    monkeypatch.setattr(
        signal, "signal", lambda s, h: ops.append(("signal", s, h))
    )
    monkeypatch.setattr(
        signal, "raise_signal", lambda s: ops.append(("raise", s))
    )
    sig, handler = _saved_handler_input(kind, called)
    cap = telemetry.LogCapture("src.main").attach()
    try:
        main._invoke_saved_signal_handler(sig, handler)
        err_ev = _event_fields(cap, "shutdown")
        return (
            dict(
                called=called,
                ops=ops,
                exc_type=err_ev.get("exc_type"),
                err_level=err_ev.get("level"),
            ),
            cap,
        )
    finally:
        cap.detach()


@pytest.mark.parametrize(
    ("kind", "want"),
    [
        (
            "callable",
            dict(
                called=[(signal.SIGTERM, None)],
                ops=[],
                exc_type=None,
                err_level=None,
            ),
        ),
        (
            "sig_dfl",
            dict(
                called=[],
                ops=[
                    ("signal", signal.SIGTERM, signal.SIG_DFL),
                    ("raise", signal.SIGTERM),
                ],
                exc_type=None,
                err_level=None,
            ),
        ),
        (
            "sig_ign",
            dict(called=[], ops=[], exc_type=None, err_level=None),
        ),
        (
            "none",
            dict(called=[], ops=[], exc_type=None, err_level=None),
        ),
        (
            "raising",
            dict(
                called=[],
                ops=[],
                exc_type="RuntimeError",
                err_level="ERROR",
            ),
        ),
    ],
)
def test_invoke_saved_signal_handler_handles_callable_dfl_ign_and_errors(
    monkeypatch, kind, want
):
    """Saved handler forwards callable, restores SIG_DFL, ignores SIG_IGN."""
    result, cap = _run_saved_handler_case(monkeypatch, kind)
    verify_contract_terms(result, expected=want, logs=cap)
    verify_log_absent(cap, text="secret-saved-handler-text")


async def _sleep_and_mark(
    clk: fake_clock.FakeClock, delay_s: float, out: list[str]
) -> None:
    await clk.sleep(delay_s)
    out.append("detached_done")


async def _bg_and_mark(
    clk: fake_clock.FakeClock, delay_s: float, out: list[str]
) -> None:
    out.append("bg_start")
    await clk.sleep(delay_s)
    out.append("bg_done")


async def _bg_uncooperative(
    clk: fake_clock.FakeClock, out: list[str], unwind_s: float
) -> None:
    out.append("bg_start")
    try:
        await clk.sleep(20.0)
    except asyncio.CancelledError:
        await clk.sleep(unwind_s)
        raise


def _bg_opts(
    order: list[str], bg_hook: Callable[[], Awaitable[None]]
) -> _CoordOpts:
    return _CoordOpts(
        on_draining=lambda: order.append("draining"),
        on_complete=lambda _s: order.append("complete"),
        on_stop_auth_refresh=lambda: order.append("auth_stop"),
        on_stop_background=bg_hook,
    )


async def _run_bg_within_budget() -> dict[str, Any]:
    clk, order = fake_clock.FakeClock(), []
    coord, tracker, _ = _make_coord(
        clk, _bg_opts(order, lambda: _bg_and_mark(clk, 0.2, order))
    )
    tracker.try_submit(_sleep_and_mark(clk, 0.3, order), name="hangup_finish")
    task = asyncio.create_task(coord.drain(signal.SIGTERM))
    await _step(clk, 2, 0.3)
    await _step(clk, 2, 0.2)
    summary = await asyncio.wait_for(task, timeout=1.0)
    return dict(
        order=order,
        elapsed_s=round(summary.elapsed_s, 2),
        parked=coord.orphaned_task_count,
        timers=clk.pending_timers,
    )


async def _run_bg_skipped_when_zero_remaining() -> dict[str, Any]:
    clk, order, bg_calls = fake_clock.FakeClock(), [], []

    def _bg_hook() -> Awaitable[None]:
        bg_calls.append(1)
        return _bg_and_mark(clk, 0.1, order)

    coord, tracker, _ = _make_coord(clk, _bg_opts(order, _bg_hook))
    gate = asyncio.Event()
    tracker.try_submit(gate.wait(), name="hangup_finish")
    task = asyncio.create_task(coord.drain(signal.SIGTERM))
    await _step(clk, 1, 7.0)
    summary = await asyncio.wait_for(task, timeout=1.0)
    await _release_gates_and_drain((gate,), tracker)
    return dict(
        order=order,
        bg_calls=len(bg_calls),
        elapsed_s=summary.elapsed_s,
        parked=coord.orphaned_task_count,
        timers=clk.pending_timers,
    )


async def _run_bg_parked_on_timeout() -> dict[str, Any]:
    clk, order = fake_clock.FakeClock(), []
    coord, tracker, _ = _make_coord(
        clk, _bg_opts(order, lambda: _bg_uncooperative(clk, order, 1.0))
    )
    tracker.try_submit(_sleep_and_mark(clk, 1.0, order), name="hangup_finish")
    task = asyncio.create_task(coord.drain(signal.SIGTERM))
    await _step(clk, 2, 1.0)
    await _step(clk, 2, 6.0)
    summary = await asyncio.wait_for(task, timeout=1.0)
    parked = coord.orphaned_task_count
    await clk.advance(1.0)
    return dict(
        order=order,
        elapsed_s=summary.elapsed_s,
        parked=parked,
        after_unwind=coord.orphaned_task_count,
        timers=clk.pending_timers,
    )


@pytest.mark.parametrize(
    ("runner", "want"),
    [
        (
            _run_bg_within_budget,
            dict(
                order=[
                    "draining",
                    "auth_stop",
                    "detached_done",
                    "bg_start",
                    "bg_done",
                    "complete",
                ],
                elapsed_s=0.5,
                parked=0,
                timers=0,
            ),
        ),
        (
            _run_bg_skipped_when_zero_remaining,
            dict(
                order=["draining", "auth_stop", "complete"],
                bg_calls=0,
                elapsed_s=7.0,
                parked=0,
                timers=0,
            ),
        ),
        (
            _run_bg_parked_on_timeout,
            dict(
                order=[
                    "draining",
                    "auth_stop",
                    "detached_done",
                    "bg_start",
                    "complete",
                ],
                elapsed_s=7.0,
                parked=1,
                after_unwind=0,
                timers=0,
            ),
        ),
    ],
    ids=["within_budget", "zero_remaining_skips_bg", "bg_timeout_parked"],
)
@pytest.mark.asyncio
async def test_coordinator_runs_background_stop_hook_within_remaining_budget(
    runner, want
):
    """Auth stop fires before detached drain; transport close fits budget."""
    result = await asyncio.wait_for(runner(), timeout=5.0)
    verify_contract_terms(result, expected=want)


def _upgrade_summary(
    ws: starlette_ws.FakeStarletteWebSocket,
    cap: telemetry.LogCapture,
) -> dict[str, Any]:
    rejected = [
        (
            ev.level,
            ev.record.get("reason"),
            ev.record.get("connectivity_mode"),
        )
        for ev in cap.events
        if ev.log_type == "upgrade_rejected"
    ]
    return dict(
        accepted=ws.accepted,
        closed=ws.closed,
        warnings=sum(1 for ev in cap.events if ev.level == "WARNING"),
        errors=sum(1 for ev in cap.events if ev.level == "ERROR"),
        call_ends=sum(1 for ev in cap.events if ev.log_type == "call_end"),
        connection_starts=sum(
            1 for ev in cap.events if ev.log_type == "connection_start"
        ),
        rejected=rejected,
    )


def _setup_upgrade_env(
    monkeypatch: pytest.MonkeyPatch, *, draining: bool, auth_ok: bool
) -> None:
    checker = health.HealthChecker()
    if draining:
        checker.set_draining()
    monkeypatch.setattr(main, "health_checker", checker)

    async def _fake_token() -> str:
        if not auth_ok:
            raise RuntimeError("token-unavailable")
        return "tok-1"

    monkeypatch.setattr(auth.auth_provider, "get_token", _fake_token)


async def _run_upgrade_rejection(
    monkeypatch: pytest.MonkeyPatch, *, draining: bool, auth_ok: bool
) -> dict[str, Any]:
    _setup_upgrade_env(monkeypatch, draining=draining, auth_ok=auth_ok)
    ws = starlette_ws.FakeStarletteWebSocket()
    ws.push_disconnect()
    cap = telemetry.LogCapture("src").attach()
    try:
        await asyncio.wait_for(main.websocket_endpoint(ws), timeout=1.0)
        return _upgrade_summary(ws, cap)
    finally:
        cap.detach()


async def _run_invalid_reject_reason() -> dict[str, Any]:
    ws, raised = starlette_ws.FakeStarletteWebSocket(), False
    cap = telemetry.LogCapture("src").attach()
    try:
        try:
            await asyncio.wait_for(
                main._reject_upgrade(ws, "unknown"), timeout=1.0
            )
        except ValueError:
            raised = True
        return dict(
            raised=raised,
            closed=ws.closed,
            warnings=sum(1 for ev in cap.events if ev.level == "WARNING"),
            errors=sum(1 for ev in cap.events if ev.level == "ERROR"),
        )
    finally:
        cap.detach()


@pytest.mark.asyncio
async def test_upgrade_rejected_1013_with_log_while_draining(monkeypatch):
    """Draining instance rejects upgrades with 1013 and upgrade_rejected."""
    result = await _run_upgrade_rejection(
        monkeypatch, draining=True, auth_ok=True
    )
    want = dict(
        accepted=False,
        closed=[(1013, "Service Unavailable")],
        warnings=1,
        errors=0,
        call_ends=0,
        connection_starts=0,
        rejected=[("WARNING", "container_draining", "ces")],
    )
    verify_contract_terms(result, expected=want)


@pytest.mark.asyncio
async def test_upgrade_rejected_1013_with_log_on_auth_health_failure(
    monkeypatch,
):
    """Auth health failure rejects upgrades with 1013 and upgrade_rejected."""
    result = await _run_upgrade_rejection(
        monkeypatch, draining=False, auth_ok=False
    )
    want = dict(
        accepted=False,
        closed=[(1013, "Service Unavailable")],
        warnings=1,
        errors=0,
        call_ends=0,
        connection_starts=0,
        rejected=[("WARNING", "auth_health_failed", "ces")],
    )
    verify_contract_terms(result, expected=want)


@pytest.mark.asyncio
async def test_reject_upgrade_validates_reason_before_closing():
    """Unsupported rejection reason raises ValueError before close or log."""
    result = await _run_invalid_reject_reason()
    want = dict(raised=True, closed=[], warnings=0, errors=0)
    verify_contract_terms(result, expected=want)


async def _send_all_genesys_frames(gws: genesys_ws.GenesysWS) -> None:
    await gws.send_opened()
    await gws.send_barge_in()
    await gws.send_error_report("DTMF_FAILURE", "Failed to send DTMF")
    await gws.send_closed()
    await gws.send_disconnect("completed")
    await gws.send_audio(b"\xff" * 160)


async def _exercise_genesys_send_timeouts() -> list[tuple[str | None, Any]]:
    sock = genesys_peer.FakeGenesysSocket()
    clk = fake_clock.FakeClock()
    deps = genesys_ws.GenesysDeps(
        detached_tasks=detached_tasks.DetachedTaskTracker(clock=clk),
        clock=clk,
    )
    gws = genesys_ws.GenesysWS(sock, "adapter-1", deps=deps)
    gws.client_session_id = "genesys-1"
    gws._selected_media = {
        "type": "audio",
        "format": "PCMU",
        "channels": ["external"],
        "rate": 8000,
    }
    try:
        await _send_all_genesys_frames(gws)
    finally:
        gws._cancel_timed_close()
    return sock.send_timeouts


def _make_barge_in_script(
    ws: starlette_ws.FakeStarletteWebSocket, ended: asyncio.Event
):
    async def _script(index: int, ces: ces_server.FakeCesConnection) -> None:
        del index
        await ces.wait_for(lambda m: "config" in m)
        await ws.wait_frame("opened")
        await ces.send({"interruptionSignal": {}})
        await ces.send({"sessionOutput": {"endSession": {}}})
        await ces.closed.wait()
        ended.set()

    return _script


def _build_barge_in_gws(
    adapter: main.FastApiWebSocketAdapter,
    base_url: str,
) -> tuple[
    genesys_ws.GenesysWS,
    shutdown.OpenCallRegistry,
    detached_tasks.DetachedTaskTracker,
]:
    reg = shutdown.OpenCallRegistry()
    tracker = detached_tasks.DetachedTaskTracker()
    bdeps = ces_websocket.CesBackendDeps(
        auth_client=ces_server.FakeCesAuthClient()
    )
    deps = genesys_ws.GenesysDeps(
        backend_factory=lambda le: ces_websocket.CesWebSocketBackend(
            le, base_url, deps=bdeps
        ),
        detached_tasks=tracker,
        open_calls=reg,
    )
    return (
        genesys_ws.GenesysWS(adapter, "adapter-barge-1", deps=deps),
        reg,
        tracker,
    )


async def _run_stalled_barge_in_call(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[dict[str, Any], telemetry.LogCapture]:
    monkeypatch.setattr(health, "health_checker", health.HealthChecker())
    ended = asyncio.Event()
    ws = starlette_ws.FakeStarletteWebSocket(
        starlette_ws.StarletteWSConfig(
            client_state=WebSocketState.CONNECTED, stall_on_frame="event"
        )
    )
    adapter = main.FastApiWebSocketAdapter(ws)
    cap = telemetry.LogCapture("src").attach()
    try:
        async with ces_server.FakeCesServer(
            _make_barge_in_script(ws, ended)
        ) as srv:
            result = await _drive_stalled_barge_in(
                ws, adapter, (srv.base_url, ended)
            )
        return _merge_barge_in_logs(result, cap), cap
    finally:
        ws.disconnect_inbound()
        cap.detach()


async def _await_stalled_barge_in_elapsed(
    ws: starlette_ws.FakeStarletteWebSocket, ended: asyncio.Event
) -> float:
    ws.push_text(harness.open_frame())
    await asyncio.wait_for(ws.stall_started.wait(), timeout=2.0)
    barge_in_started = time.monotonic()
    await asyncio.wait_for(ended.wait(), timeout=2.0)
    return time.monotonic() - barge_in_started


async def _drive_stalled_barge_in(
    ws: starlette_ws.FakeStarletteWebSocket,
    adapter: main.FastApiWebSocketAdapter,
    ces_ctx: tuple[str, asyncio.Event],
) -> dict[str, Any]:
    base_url, ended = ces_ctx
    gws, reg, tracker = _build_barge_in_gws(adapter, base_url)
    conn_task = asyncio.create_task(gws.handle_connection())
    try:
        elapsed_s = await _await_stalled_barge_in_elapsed(ws, ended)
    finally:
        ws.disconnect_inbound()
        await asyncio.wait_for(conn_task, timeout=2.0)
        await tracker.drain(2.0)
    return dict(
        bounded=elapsed_s < 0.75,
        unregistered=reg.count == 0,
        adapter_closed=adapter.state == ws_protocol.State.CLOSED,
        final_state=gws.call.state.value if gws.call is not None else None,
    )


def _merge_barge_in_logs(
    base_result: dict[str, Any], cap: telemetry.LogCapture
) -> dict[str, Any]:
    drops = [
        (ev.level, ev.record.get("exc_type"))
        for ev in cap.events
        if ev.log_type == "genesys_send_dropped"
    ]
    ends = [
        ev.record.get("cause") for ev in cap.events if ev.log_type == "call_end"
    ]
    error_logs = sum(1 for ev in cap.events if ev.level == "ERROR")
    return {
        **base_result,
        "drops": drops,
        "error_logs": error_logs,
        "call_ends": ends,
    }


@pytest.mark.asyncio
async def test_control_frames_use_half_second_bound_and_paced_audio_unbounded():
    """Control-frame Genesys sends pass timeout_s=0.5; audio passes None."""
    timeouts = await _exercise_genesys_send_timeouts()
    want = [
        ("opened", 0.5),
        ("event", 0.5),
        ("data", 0.5),
        ("closed", 0.5),
        ("disconnect", 0.5),
        ("audio", None),
    ]
    verify_contract_terms(dict(timeouts=timeouts), expected=dict(timeouts=want))


@pytest.mark.asyncio
async def test_stalled_genesys_barge_in_drops_within_bound_and_keeps_listening(
    monkeypatch,
):
    """Stalled barge-in drops within 0.5 s and listen task keeps reading."""
    result, cap = await _run_stalled_barge_in_call(monkeypatch)
    want = dict(
        bounded=True,
        unregistered=True,
        adapter_closed=True,
        drops=[("WARNING", "TimeoutError")],
        error_logs=0,
        call_ends=["agent_end"],
        final_state="closed",
    )
    verify_contract_terms(result, expected=want, logs=cap)
    verify_log_absent(cap, text="Traceback")


async def _run_precall_shutdown_noop() -> dict[str, Any]:
    pre_sock = genesys_peer.FakeGenesysSocket()
    pre_deps = genesys_ws.GenesysDeps(
        detached_tasks=detached_tasks.DetachedTaskTracker()
    )
    pre_gws = genesys_ws.GenesysWS(pre_sock, "pre-call", deps=pre_deps)
    await asyncio.wait_for(pre_gws.shutdown_for_instance_stop(), timeout=1.0)
    return dict(precall_sent=len(pre_sock.sent))


async def _run_probe_shutdown_no_disconnect() -> dict[str, Any]:
    async with harness.AdapterTestHarness.probe_call() as h:
        await h.start_v2()
        await h.exchange(
            harness.open_frame(conv_id=genesys_ws.PROBE_CONVERSATION_ID),
            until="opened",
        )
        summary, completed = await h.drain_instance()
        return dict(
            open_calls_seen=summary.open_calls_count,
            probe_disconnects=len(h.genesys.messages("disconnect")),
            draining=h.health.is_draining,
            completed=completed,
        )


async def _drive_late_open_mode(
    h: harness.AdapterTestHarness, gws: genesys_ws.GenesysWS, mode: str
) -> None:
    if mode == "normal":
        await h.exchange(harness.open_frame(), until="disconnect")
        await h.exchange(harness.close_frame(), until="closed")
        return
    h.genesys.push(harness.open_frame())
    await asyncio.wait_for(h.genesys_send_paused.wait(), timeout=2.0)
    if mode == "cancel_during_send":
        await h.cancel_connection()
        return
    await asyncio.wait_for(gws.call.hangup(send_closed=True), timeout=1.0)
    h.release_genesys_send()
    await h.wait_until(lambda: h.call_outcome()["end_n"] == 1)


async def _run_late_open_while_draining(mode: str) -> dict[str, Any]:
    h = harness.AdapterTestHarness.draining_instance()
    if mode != "normal":
        h.with_slow_genesys_send("disconnect")
    async with h:
        gws = await h.start_v2()
        await _drive_late_open_mode(h, gws, mode)
        out = h.call_outcome()
        return dict(
            connect_calls=h.connect_calls,
            ces_aborts=h.ces_aborts,
            open_calls=h.open_calls.count,
            disc_reason=out["disc_reason"],
            disc_vars=out["disc_vars"],
            closed=out["closed"],
            end_n=out["end_n"],
            end_cause=out["end_cause"],
            end_sys_error=out["end_sys_error"],
            final_state=gws.call.state.value if gws.call else None,
        )


async def _run_two_active_calls_drain() -> dict[str, Any]:
    async with harness.AdapterTestHarness.ces_default() as h:
        await h.start_v2()
        await h.exchange(harness.open_frame(conv_id="conv-1"), until="opened")
        peer = await h.start_concurrent_call("adapter-2")
        peer.genesys.push(harness.open_frame(conv_id="conv-2"))
        await h.wait_until(lambda: bool(peer.genesys.messages("opened")))
        drain_out = await h.drain_instance()
        return _two_call_drain_summary(h, peer, drain_out)


def _two_call_drain_summary(
    h: harness.AdapterTestHarness,
    peer: harness.PeerCall,
    drain_out: tuple[shutdown.ShutdownSummary, list[int]],
) -> dict[str, Any]:
    summary, completed = drain_out
    ends = [
        (e.record.get("cause"), e.record.get("sys_error"))
        for e in h.logs.events
        if e.log_type == "call_end"
    ]
    readiness = [
        (e.level, e.record.get("ready"), e.record.get("unhealthy_reason"))
        for e in h.logs.events
        if e.log_type == "readiness_change"
    ]
    discs = [
        s.messages("disconnect")[0]["parameters"]["outputVariables"]
        for s in (h.genesys, peer.genesys)
    ]
    return dict(
        draining=h.health.is_draining,
        readiness=readiness,
        open_calls_seen=summary.open_calls_count,
        open_calls_after=h.open_calls.count,
        open_ces_sockets=h.ces_server.open_socket_count,
        elapsed_s=round(summary.elapsed_s, 1),
        discs=discs,
        closed_before_disc=len(h.genesys.closed_codes)
        + len(peer.genesys.closed_codes),
        ends=ends,
        ces_aborts=h.ces_aborts,
        completed=completed,
    )


async def _run_sigterm_during_opening() -> dict[str, Any]:
    cfg = harness.HarnessConfig(connect_fault="stall_config")
    async with harness.AdapterTestHarness.ces_default(cfg) as h:
        gws = await h.start_v2()
        h.genesys.push(harness.open_frame())
        await asyncio.wait_for(h.config_stalled.wait(), timeout=2.0)
        setup_task = gws._setup_task
        summary, completed = await h.drain_instance()
        out = h.call_outcome()
        return dict(
            opened=out["opened"],
            setup_cancelled=setup_task is not None and setup_task.cancelled(),
            ces_aborts=h.ces_aborts,
            disc_vars=out["disc_vars"],
            end_cause=out["end_cause"],
            end_sys_error=out["end_sys_error"],
            open_calls_after=h.open_calls.count,
            open_ces_sockets=h.ces_server.open_socket_count,
            completed=completed,
            open_calls_seen=summary.open_calls_count,
        )


async def _run_sigterm_during_rolling() -> dict[str, Any]:
    async with harness.AdapterTestHarness.ces_default() as h:
        gws = await h.start_v2()
        await h.exchange(harness.open_frame(), until="opened")
        await h.trigger_goaway(0)
        await h.wait_until(
            lambda: len(h.ces_server.connections) >= 2
            and gws.call.state is call_session.CallState.ROLLING
        )
        _, completed = await h.drain_instance()
        out = h.call_outcome()
        cancelled = any(
            e.log_type == "ces_goaway_rollover"
            and e.record.get("outcome") == "cancelled"
            for e in h.logs.events
        )
        return dict(
            rollover_cancelled=cancelled,
            disc_vars=out["disc_vars"],
            end_cause=out["end_cause"],
            end_sys_error=out["end_sys_error"],
            aborted_both=h.ces_aborts >= 2,
            open_ces_sockets=h.ces_server.open_socket_count,
            open_calls_after=h.open_calls.count,
            completed=completed,
        )


async def _send_agent_audio_and_end(
    ces: ces_server.FakeCesConnection,
) -> None:
    await ces.send_audio(4000)
    await ces.send(
        {"sessionOutput": {"endSession": {"params": {"agent_k": "v"}}}}
    )


async def _run_sigterm_during_ending_drain(
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, Any]:
    monkeypatch.setattr(pacer, "SEND_INTERVAL_S", 0.0)
    h = harness.AdapterTestHarness.ces_default().with_slow_genesys_send("audio")
    async with h:
        gws = await h.start_v2()
        await h.exchange(harness.open_frame(), until="opened")
        await _send_agent_audio_and_end(h.ces_server.connections[0])
        await h.wait_until(
            lambda: gws.call.state is call_session.CallState.ENDING
            and h.genesys_send_paused.is_set()
        )
        _, completed = await h.drain_instance()
        out = h.call_outcome()
        return dict(
            disc_vars=out["disc_vars"],
            end_cause=out["end_cause"],
            end_sys_error=out["end_sys_error"],
            open_calls_after=h.open_calls.count,
            open_ces_sockets=h.ces_server.open_socket_count,
            completed=completed,
        )


@pytest.mark.parametrize(
    ("runner", "want"),
    [
        (_run_precall_shutdown_noop, dict(precall_sent=0)),
        (
            _run_probe_shutdown_no_disconnect,
            dict(
                open_calls_seen=0,
                probe_disconnects=0,
                draining=True,
                completed=[signal.SIGTERM],
            ),
        ),
    ],
    ids=["precall_noop", "probe_opened"],
)
@pytest.mark.asyncio
async def test_sigterm_after_probe_opened_sends_no_shutdown_disconnect(
    runner, want
):
    """Probe unregisters after opened; pre-call shutdown is a safe no-op."""
    result = await asyncio.wait_for(runner(), timeout=5.0)
    verify_contract_terms(result, expected=want)


_LATE_OPEN_CASES = [
    (
        "normal",
        dict(
            disc_reason="completed",
            disc_vars={"SYS_ERROR": base.SYS_ERROR_INSTANCE_SHUTDOWN},
            closed=1,
        ),
    ),
    (
        "cancel_during_send",
        dict(disc_reason=None, disc_vars=None, closed=0),
    ),
    (
        "close_during_send",
        dict(
            disc_reason="completed",
            disc_vars={"SYS_ERROR": base.SYS_ERROR_INSTANCE_SHUTDOWN},
            closed=1,
        ),
    ),
]


@pytest.mark.parametrize(("mode", "extra"), _LATE_OPEN_CASES)
@pytest.mark.asyncio
async def test_late_open_after_sigterm_sends_instance_shutdown_no_backend(
    mode, extra
):
    """Late open while draining rejects with INSTANCE_SHUTDOWN and no CES."""
    result = await asyncio.wait_for(
        _run_late_open_while_draining(mode), timeout=5.0
    )
    want = dict(
        connect_calls=0,
        ces_aborts=0,
        open_calls=0,
        end_n=1,
        end_cause="instance_shutdown",
        end_sys_error=base.SYS_ERROR_INSTANCE_SHUTDOWN,
        final_state="closed",
        **extra,
    )
    verify_contract_terms(result, expected=want)


@pytest.mark.asyncio
async def test_sigterm_drains_active_calls_with_instance_shutdown():
    """SIGTERM flips readiness 503 and drains active calls in one shared 1 s."""
    result = await _run_two_active_calls_drain()
    sd_var = {"SYS_ERROR": base.SYS_ERROR_INSTANCE_SHUTDOWN}
    want = dict(
        draining=True,
        readiness=[("WARNING", False, "container_draining")],
        open_calls_seen=2,
        open_calls_after=0,
        open_ces_sockets=0,
        elapsed_s=1.0,
        discs=[sd_var, sd_var],
        closed_before_disc=0,
        ends=[
            ("instance_shutdown", base.SYS_ERROR_INSTANCE_SHUTDOWN),
            ("instance_shutdown", base.SYS_ERROR_INSTANCE_SHUTDOWN),
        ],
        ces_aborts=2,
        completed=[signal.SIGTERM],
    )
    verify_contract_terms(result, expected=want)


@pytest.mark.asyncio
async def test_sigterm_during_opening_cancels_setup_sends_shutdown_no_opened():
    """SIGTERM during setup cancels setup, aborts CES, and skips opened."""
    result = await _run_sigterm_during_opening()
    want = dict(
        opened=0,
        setup_cancelled=True,
        ces_aborts=1,
        disc_vars={"SYS_ERROR": base.SYS_ERROR_INSTANCE_SHUTDOWN},
        end_cause="instance_shutdown",
        end_sys_error=base.SYS_ERROR_INSTANCE_SHUTDOWN,
        open_calls_after=0,
        open_ces_sockets=0,
        completed=[signal.SIGTERM],
        open_calls_seen=1,
    )
    verify_contract_terms(result, expected=want)


@pytest.mark.asyncio
async def test_sigterm_during_rolling_cancels_rollover_aborts_both_sockets():
    """SIGTERM while ROLLING cancels rollover and aborts both CES sockets."""
    result = await _run_sigterm_during_rolling()
    want = dict(
        rollover_cancelled=True,
        disc_vars={"SYS_ERROR": base.SYS_ERROR_INSTANCE_SHUTDOWN},
        end_cause="instance_shutdown",
        end_sys_error=base.SYS_ERROR_INSTANCE_SHUTDOWN,
        aborted_both=True,
        open_ces_sockets=0,
        open_calls_after=0,
        completed=[signal.SIGTERM],
    )
    verify_contract_terms(result, expected=want)


@pytest.mark.asyncio
async def test_sigterm_during_ending_drain_stops_drain_sends_shutdown(
    monkeypatch,
):
    """SIGTERM during ENDING drain stops drain and drops agent variables."""
    result = await _run_sigterm_during_ending_drain(monkeypatch)
    want = dict(
        disc_vars={"SYS_ERROR": base.SYS_ERROR_INSTANCE_SHUTDOWN},
        end_cause="instance_shutdown",
        end_sys_error=base.SYS_ERROR_INSTANCE_SHUTDOWN,
        open_calls_after=0,
        open_ces_sockets=0,
        completed=[signal.SIGTERM],
    )
    verify_contract_terms(result, expected=want)


async def _run_post_shutdown_frame_flood() -> dict[str, Any]:
    async with harness.AdapterTestHarness.ces_default() as h:
        gws = await h.start_v2()
        await h.exchange(harness.open_frame(), until="opened")
        await gws.send_disconnect(
            "completed",
            output_variables={"SYS_ERROR": base.SYS_ERROR_INSTANCE_SHUTDOWN},
        )
        for seq in range(2, 52):
            await gws.handle_binary_message(b"\xff" * 160)
            frame = {"version": "2", "type": "update", "seq": seq, "id": "g"}
            await gws.handle_text_message(json.dumps(frame))
        types = [e.log_type for e in h.logs.events]
        return dict(
            bin_logs=types.count("genesys_ignore_binary"),
            txt_logs=types.count("genesys_unexpected_message"),
        )


async def _close_on_half_close(
    index: int, ces: ces_server.FakeCesConnection
) -> None:
    del index
    await ces.wait_for(lambda m: "clientHalfClose" in m)
    await ces.connection.close(1000)


async def _drop_during_ending(h: harness.AdapterTestHarness) -> None:
    await _send_agent_audio_and_end(h.ces_server.connections[0])
    await h.wait_until(h.genesys_send_paused.is_set)
    h.genesys.drop(websockets.exceptions.ConnectionClosedOK(None, None))
    await h.wait_until(lambda: h.open_calls.count == 0)


def _build_skip_harness(mode: str) -> harness.AdapterTestHarness:
    cfg = harness.HarnessConfig(
        script=_close_on_half_close if mode == "hanging_up" else None
    )
    h = harness.AdapterTestHarness.ces_default(cfg)
    if mode == "hanging_up":
        h.with_slow_genesys_send("closed")
    elif mode == "ending_after_drop":
        h.with_slow_genesys_send("audio")
    return h


async def _enter_skip_state(h: harness.AdapterTestHarness, mode: str) -> None:
    await h.start_v2()
    await h.exchange(harness.open_frame(), until="opened")
    if mode == "after_disconnect":
        await h.ces_server.connections[0].send(
            {"sessionOutput": {"endSession": {}}}
        )
        await h.wait_until(lambda: bool(h.genesys.messages("disconnect")))
    elif mode == "hanging_up":
        h.genesys.push(harness.close_frame())
        await h.wait_until(h.genesys_send_paused.is_set)
    else:
        await _drop_during_ending(h)


async def _run_sigterm_skip_case(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> dict[str, Any]:
    monkeypatch.setattr(pacer, "SEND_INTERVAL_S", 0.0)
    monkeypatch.setattr(pacer, "_QUEUE_GET_TIMEOUT_S", 0.001)
    async with _build_skip_harness(mode) as h:
        await _enter_skip_state(h, mode)
        discs_before = len(h.genesys.messages("disconnect"))
        summary, completed = await h.drain_instance(advance_s=0.0)
        h.release_genesys_send()
        await h.wait_until(lambda: h.open_calls.count == 0)
        out = h.call_outcome()
        return dict(
            extra_discs=len(h.genesys.messages("disconnect")) - discs_before,
            elapsed_s=round(summary.elapsed_s, 2),
            end_cause=out["end_cause"],
            end_n=out["end_n"],
            completed=completed,
        )


async def _run_stalled_send_and_half_open_ces() -> dict[str, Any]:
    h = (
        harness.AdapterTestHarness.ces_default()
        .with_slow_genesys_send("disconnect")
        .with_slow_ces_close()
    )
    async with h:
        await h.start_v2()
        await h.exchange(harness.open_frame(), until="opened")
        summary, completed = await h.drain_instance(advance_s=0.5)
        out = h.call_outcome()
        return dict(
            elapsed_s=round(summary.elapsed_s, 2),
            open_ces_sockets=h.ces_server.open_socket_count,
            ces_aborts=h.ces_aborts,
            end_cause=out["end_cause"],
            end_sys_error=out["end_sys_error"],
            completed=completed,
        )


@pytest.mark.asyncio
async def test_post_shutdown_disconnect_logs_only_first_ignored_frame():
    """50 binary + 50 text frames after shutdown disconnect log once each."""
    result = await _run_post_shutdown_frame_flood()
    verify_contract_terms(result, expected=dict(bin_logs=1, txt_logs=1))


@pytest.mark.parametrize(
    ("mode", "want_cause"),
    [
        ("after_disconnect", "agent_end"),
        ("hanging_up", "caller_close"),
        ("ending_after_drop", "agent_end"),
    ],
)
@pytest.mark.asyncio
async def test_sigterm_after_disconnect_or_hanging_up_skips_disconnect(
    monkeypatch, mode, want_cause
):
    """Calls past disconnect or in HANGING_UP skip shutdown disconnect."""
    result = await _run_sigterm_skip_case(monkeypatch, mode)
    want = dict(
        extra_discs=0,
        elapsed_s=0.0,
        end_cause=want_cause,
        end_n=1,
        completed=[signal.SIGTERM],
    )
    verify_contract_terms(result, expected=want)


@pytest.mark.asyncio
async def test_stalled_genesys_send_and_half_open_ces_finish_within_7s():
    """Stalled Genesys send and half-open CES finish within 7 s drain."""
    result = await asyncio.wait_for(
        _run_stalled_send_and_half_open_ces(), timeout=5.0
    )
    want = dict(
        elapsed_s=0.5,
        open_ces_sockets=0,
        ces_aborts=1,
        end_cause="instance_shutdown",
        end_sys_error=None,
        completed=[signal.SIGTERM],
    )
    verify_contract_terms(result, expected=want)
