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

import asyncio
from collections.abc import Awaitable, Callable
import dataclasses
import math
import signal
from typing import Any

import pytest

from src import call_session
from src import detached_tasks
from src import shutdown
from tests.fakes import clock as fake_clock
from tests.fakes import telemetry
from tests.fakes.harness import verify_contract_terms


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
