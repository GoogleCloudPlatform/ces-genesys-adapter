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

"""Open-call registry, shutdown budget, and bounded drain types."""

import asyncio
from collections.abc import Awaitable, Callable
import dataclasses
import logging
import math
from typing import Any, Protocol

from .backends import factory
from .backends.base import Clock
from .backends.base import SystemClock
from .detached_tasks import await_event_with_clock
from .detached_tasks import DetachedTaskTracker

logger = logging.getLogger(__name__)

CLOUD_RUN_SIGKILL_GRACE_S = 10.0
UVICORN_EXIT_OVERHEAD_S = 0.2
SHUTDOWN_SAFETY_MARGIN_S = 0.5
GRACEFUL_SHUTDOWN_TIMEOUT_S = 2
SHUTDOWN_CALL_DRAIN_TIMEOUT_S = 2.0
SHUTDOWN_CANCEL_UNWIND_GRACE_S = 0.25
SHUTDOWN_DRAIN_BUDGET_S = 7.0


class DrainableCall(Protocol):
    """Call handle tracked by `OpenCallRegistry` for shutdown draining.

    Contract:
      Implementations must finish within the call-drain cap and ensure
      `call_end` logging and `backend.abort()` run in bounded cleanup even
      if cancelled at the cap.
    """

    async def shutdown_for_instance_stop(self) -> None:
        """Drains this call with `INSTANCE_SHUTDOWN` and aborts backend."""


class OpenCallRegistry:
    """Tracks live AudioHook calls owed an instance-shutdown drain.

    Invariants:
      - Set semantics: each live call is tracked once; `register(None)` raises
        `ValueError`, repeated `register` and absent `unregister` are no-ops.
      - Snapshot isolation: `snapshot()` returns a shallow copy safe against
        concurrent `unregister` calls during shutdown iteration.
      - Pure O(1) observation via `count`; omits `__len__` so empty is truthy.
    """

    def __init__(self) -> None:
        """Initializes an empty open-call registry (no errors)."""
        self._calls: set[DrainableCall] = set()

    def register(self, call: DrainableCall) -> None:
        """Registers an open call for graceful shutdown; raises ValueError."""
        if call is None:
            raise ValueError("call must not be None.")
        self._calls.add(call)

    def unregister(self, call: DrainableCall) -> None:
        """Removes a closed call or probe from drain tracking (no errors)."""
        self._calls.discard(call)

    def snapshot(self) -> list[DrainableCall]:
        """Returns a point-in-time list of tracked open calls (no errors)."""
        return list(self._calls)

    @property
    def count(self) -> int:
        """Returns count of tracked open calls (no errors)."""
        return len(self._calls)


def _is_finite_number(value: float) -> bool:
    """Returns True when `value` is a non-bool finite float or int."""
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(value)
    )


def _validate_shutdown_budget(budget: "ShutdownBudget") -> None:
    """Validates `ShutdownBudget` ordering and 10 s Cloud Run margin."""
    if not (
        _is_finite_number(budget.call_drain_timeout_s)
        and _is_finite_number(budget.cancel_unwind_grace_s)
        and _is_finite_number(budget.total_drain_budget_s)
        and 0.0 < budget.call_drain_timeout_s <= budget.total_drain_budget_s
        and 0.0 <= budget.cancel_unwind_grace_s <= budget.total_drain_budget_s
    ):
        raise ValueError("Shutdown durations must be finite and ordered.")
    graceful = budget.graceful_shutdown_timeout_s
    if (
        isinstance(graceful, bool)
        or not isinstance(graceful, int)
        or graceful < 1
    ):
        raise ValueError("graceful_shutdown_timeout_s must be a positive int.")
    worst_case_s = (
        budget.total_drain_budget_s
        + graceful
        + UVICORN_EXIT_OVERHEAD_S
        + SHUTDOWN_SAFETY_MARGIN_S
    )
    if worst_case_s > CLOUD_RUN_SIGKILL_GRACE_S:
        raise ValueError(
            "Shutdown drain, graceful timeout, and exit overhead exceed 10 s."
        )


@dataclasses.dataclass(frozen=True)
class ShutdownBudget:
    """Validated shutdown bounds fitting inside Cloud Run's 10 s grace cap.

    Invariants:
      - `0 < call_drain_timeout_s <= total_drain_budget_s` and
        `0 <= cancel_unwind_grace_s <= total_drain_budget_s` (finite non-bool).
      - `graceful_shutdown_timeout_s` is a positive integer.
      - `total_drain_budget_s + graceful_shutdown_timeout_s + 0.2 + 0.5 <= 10.0`
        (accounting for uvicorn's two 0.1 s waits and a 0.5 s safety margin).
    """

    call_drain_timeout_s: float = SHUTDOWN_CALL_DRAIN_TIMEOUT_S
    cancel_unwind_grace_s: float = SHUTDOWN_CANCEL_UNWIND_GRACE_S
    total_drain_budget_s: float = SHUTDOWN_DRAIN_BUDGET_S
    graceful_shutdown_timeout_s: int = GRACEFUL_SHUTDOWN_TIMEOUT_S

    def __post_init__(self) -> None:
        """Enforces shutdown bound ordering and the 10 s Cloud Run margin."""
        _validate_shutdown_budget(self)


@dataclasses.dataclass(frozen=True)
class ShutdownDeps:
    """Injected runtime collaborators for `ShutdownCoordinator`."""

    open_calls: OpenCallRegistry
    detached_tasks: DetachedTaskTracker
    on_draining: Callable[[], None]
    on_complete: Callable[[int], None]
    on_stop_auth_refresh: Callable[[], None] | None = None
    on_stop_background: Callable[[], Awaitable[None]] | None = None
    clock: Clock = dataclasses.field(default_factory=SystemClock)
    loop: asyncio.AbstractEventLoop | None = None


@dataclasses.dataclass(frozen=True)
class ShutdownSummary:
    """Observable outcome of one instance-shutdown drain run."""

    triggered: bool
    signal_number: int
    open_calls_count: int = 0
    timed_out_calls: int = 0
    failed_calls: int = 0
    pending_detached_tasks: int = 0
    elapsed_s: float = 0.0


@dataclasses.dataclass(frozen=True)
class SignalHandlerRegistration:
    """Handle returned by `install_signal_handlers` for restore and testing."""

    coordinator: "ShutdownCoordinator"
    restore: Callable[[], None]


def _log_instance_shutdown(open_calls_count: int) -> None:
    """Logs `instance_shutdown` warning with count of open calls."""
    logger.warning(
        "Instance shutting down",
        extra={
            "log_type": "instance_shutdown",
            "connectivity_mode": factory.DEFAULT_MODE,
            "open_calls": open_calls_count,
        },
    )


def _log_drain_task_failure(task: asyncio.Task[ShutdownSummary]) -> None:
    """Logs unexpected drain-task failure without leaking exception text."""
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.error(
            "Instance shutdown drain failed",
            extra={"log_type": "shutdown", "exc_type": type(exc).__name__},
        )


def _mark_done(
    pending: set[asyncio.Task[Any]],
    all_done: asyncio.Event,
    task: asyncio.Task[Any],
) -> None:
    """Removes completed `task` from `pending` and sets `all_done` if empty."""
    pending.discard(task)
    if not pending:
        all_done.set()


def _build_all_done_event(tasks: list[asyncio.Task[Any]]) -> asyncio.Event:
    """Returns an Event set once all `tasks` finish (O(N), eager-safe)."""
    all_done = asyncio.Event()
    pending = {task for task in tasks if not task.done()}
    if not pending:
        all_done.set()
        return all_done
    for task in tuple(pending):
        task.add_done_callback(
            lambda done_task: _mark_done(pending, all_done, done_task)
        )
    return all_done


def _on_orphan_done(
    orphans: set[asyncio.Task[Any]], task: asyncio.Task[Any]
) -> None:
    """Releases parked orphan task and retrieves any eventual exception."""
    orphans.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.error(
            "Orphaned shutdown task failed after deadline",
            extra={"log_type": "shutdown", "exc_type": type(exc).__name__},
        )


def _park_pending_tasks(
    tasks: list[asyncio.Task[Any]], orphans: set[asyncio.Task[Any]]
) -> None:
    """Retains strong references to incomplete tasks until they finish."""
    for task in tasks:
        if not task.done():
            orphans.add(task)
            task.add_done_callback(
                lambda done_task: _on_orphan_done(orphans, done_task)
            )


async def _cancel_and_bound_unwind(
    tasks: list[asyncio.Task[Any]],
    all_done: asyncio.Event,
    unwind_s: float,
    clock: Clock,
) -> None:
    """Cancels pending `tasks` and awaits unwind up to `unwind_s`."""
    for task in tasks:
        if not task.done():
            task.cancel()
    if unwind_s > 0.0 and not all_done.is_set():
        await await_event_with_clock(all_done, unwind_s, clock)


def _extract_task_error(task: asyncio.Task[Any]) -> BaseException | None:
    """Returns a completed non-cancelled task's exception, or None."""
    if task.cancelled():
        return None
    return task.exception()


def _inspect_call_drain_errors(tasks: list[asyncio.Task[Any]]) -> int:
    """Counts non-stub drain errors and re-raises `NotImplementedError`."""
    errors = [
        exc for task in tasks if (exc := _extract_task_error(task)) is not None
    ]
    for exc in errors:
        if isinstance(exc, NotImplementedError) or not isinstance(
            exc, Exception
        ):
            raise exc
        logger.error(
            "Call shutdown drain failed",
            extra={"log_type": "shutdown", "exc_type": type(exc).__name__},
        )
    return len(errors)


def _finalize_call_drain(
    tasks: list[asyncio.Task[None]], timed_out: int
) -> tuple[int, int]:
    """Logs timeout warning if any calls hit cap and inspects done outcomes."""
    if timed_out > 0:
        logger.warning(
            "Open call shutdown exceeded call-drain cap",
            extra={"log_type": "shutdown", "timed_out_calls": timed_out},
        )
    done = [task for task in tasks if task.done()]
    return timed_out, _inspect_call_drain_errors(done)


class ShutdownCoordinator:
    """Single-flight SIGTERM/SIGINT drain state machine under a hard bound.

    Invariants:
      - Single-flight while draining: duplicate `SIGTERM`/`SIGINT` signals
        during an active drain are ignored (`on_signal` returns `False`); once
        the drain finishes (normally or with error), later signals forward to
        `on_complete` so uvicorn force-exit still works.
      - Signal-handler safe entry: `on_signal` records `clock.now()` with no
        logging or blocking I/O and schedules `drain` via
        `loop.call_soon_threadsafe`, falling back to `on_complete` when the
        loop is absent or closed.
      - Unconditional exit on non-cancel error: `on_complete(signum)` always
        runs in `drain`'s `finally` unless `drain` itself was externally
        cancelled, while any non-cancel error (including stub errors) still
        propagates afterward.
      - Hard bound from signal arrival: open-call drain, bounded cancel
        unwind, detached-task drain, and background-resource shutdown all share
        one `total_drain_budget_s` deadline anchored at signal arrival; tasks
        still unwinding past the deadline are parked with strong references
        rather than awaited past the bound.
      - Complexity: O(N) over `N` snapshot calls; O(1) signal deduplication.
    """

    def __init__(
        self,
        deps: ShutdownDeps,
        *,
        budget: ShutdownBudget | None = None,
    ) -> None:
        """Initializes coordinator with `deps` and validated `budget`."""
        self._deps = deps
        self._budget = budget if budget is not None else ShutdownBudget()
        self._signal_received = False
        self._drain_executed = False
        self._drain_finished = False
        self._signal_started_at: float | None = None
        self._drain_task: asyncio.Task[ShutdownSummary] | None = None
        self._orphaned_tasks: set[asyncio.Task[Any]] = set()

    @property
    def drain_started(self) -> bool:
        """Returns whether shutdown draining has been initiated (no errors)."""
        return self._signal_received

    @property
    def drain_task(self) -> asyncio.Task[ShutdownSummary] | None:
        """Returns the scheduled background drain task, or None (no errors)."""
        return self._drain_task

    @property
    def orphaned_task_count(self) -> int:
        """Returns count of uncooperative shutdown tasks parked past cap."""
        return len(self._orphaned_tasks)

    def on_signal(self, signum: int) -> bool:
        """Handles SIGTERM/SIGINT; ignores during drain, forwards after."""
        if self._drain_finished:
            self._deps.on_complete(signum)
            return False
        if self._signal_received:
            return False
        self._signal_received = True
        self._signal_started_at = self._deps.clock.now()
        self._schedule_drain(signum)
        return True

    def _schedule_drain(self, signum: int) -> None:
        """Schedules `drain` on the loop, falling back if loop is closed."""
        loop = self._deps.loop
        if loop is None:
            self._drain_finished = True
            self._deps.on_complete(signum)
            return
        try:
            loop.call_soon_threadsafe(self._start_drain_task, signum)
        except RuntimeError:
            self._drain_finished = True
            self._deps.on_complete(signum)

    def _start_drain_task(self, signum: int) -> None:
        """Creates and retains the single background drain task."""
        if self._drain_executed or self._drain_task is not None:
            return
        task = asyncio.create_task(
            self.drain(signum), name="instance_shutdown_drain"
        )
        self._drain_task = task
        task.add_done_callback(_log_drain_task_failure)

    def _claim_drain_execution(self) -> bool:
        """Claims single-flight execution of the drain coroutine."""
        if self._drain_executed:
            return False
        self._signal_received = True
        self._drain_executed = True
        return True

    def _resolve_drain_start(self) -> float:
        """Returns monotonic start timestamp from signal arrival or now."""
        if self._signal_started_at is not None:
            return self._signal_started_at
        return self._deps.clock.now()

    def _remaining_budget(self, total_deadline: float) -> float:
        """Returns non-negative seconds remaining before `total_deadline`."""
        return max(0.0, total_deadline - self._deps.clock.now())

    def _cancel_and_park(self, tasks: list[asyncio.Task[Any]]) -> None:
        """Cancels incomplete tasks and retains strong references to them."""
        for task in tasks:
            if not task.done():
                task.cancel()
        _park_pending_tasks(tasks, self._orphaned_tasks)

    def _begin_drain_phase(self) -> list[DrainableCall]:
        """Marks instance draining, snapshots open calls, and logs count."""
        self._deps.on_draining()
        calls = self._deps.open_calls.snapshot()
        _log_instance_shutdown(len(calls))
        return calls

    async def _await_call_tasks(
        self, tasks: list[asyncio.Task[None]], total_deadline: float
    ) -> int:
        """Awaits `tasks` to cap, bounds cancel unwind, parks stragglers."""
        all_done = _build_all_done_event(tasks)
        wait_s = min(
            self._budget.call_drain_timeout_s,
            self._remaining_budget(total_deadline),
        )
        if wait_s > 0.0 and not all_done.is_set():
            await await_event_with_clock(all_done, wait_s, self._deps.clock)
        timed_out = sum(1 for task in tasks if not task.done())
        if timed_out > 0:
            unwind_s = min(
                self._budget.cancel_unwind_grace_s,
                self._remaining_budget(total_deadline),
            )
            await _cancel_and_bound_unwind(
                tasks, all_done, unwind_s, self._deps.clock
            )
        _park_pending_tasks(tasks, self._orphaned_tasks)
        return timed_out

    async def _drain_open_calls(
        self, calls: list[DrainableCall], total_deadline: float
    ) -> tuple[int, int]:
        """Drains snapshot open calls concurrently within hard deadline."""
        if not calls:
            return 0, 0
        tasks = [
            asyncio.create_task(
                call.shutdown_for_instance_stop(), name="shutdown_drain_call"
            )
            for call in calls
        ]
        try:
            timed_out = await self._await_call_tasks(tasks, total_deadline)
        except asyncio.CancelledError:
            self._cancel_and_park(tasks)
            raise
        return _finalize_call_drain(tasks, timed_out)

    async def _await_single_bounded(
        self, task: asyncio.Task[None], total_deadline: float
    ) -> None:
        """Awaits one shutdown task within `total_deadline`, parking on cap."""
        all_done = _build_all_done_event([task])
        remaining_s = self._remaining_budget(total_deadline)
        if remaining_s > 0.0 and not all_done.is_set():
            await await_event_with_clock(
                all_done, remaining_s, self._deps.clock
            )
        if not task.done():
            self._cancel_and_park([task])

    def _signal_auth_stop(self) -> None:
        """Signals background auth refresh stop non-blockingly before drain."""
        hook = self._deps.on_stop_auth_refresh
        if hook is None:
            return
        try:
            hook()
        except NotImplementedError:
            raise
        except Exception as err:  # pylint: disable=broad-exception-caught
            logger.error(
                "Auth refresh stop signal failed",
                extra={
                    "log_type": "shutdown",
                    "exc_type": type(err).__name__,
                },
            )

    async def _stop_background(self, total_deadline: float) -> None:
        """Closes optional background transports within remaining budget."""
        hook = self._deps.on_stop_background
        if hook is None or self._remaining_budget(total_deadline) <= 0.0:
            return
        task = asyncio.create_task(hook(), name="shutdown_stop_background")
        try:
            await self._await_single_bounded(task, total_deadline)
        except asyncio.CancelledError:
            self._cancel_and_park([task])
            raise
        if task.done():
            _inspect_call_drain_errors([task])

    async def _run_drain_phases(
        self, signum: int, started: float
    ) -> ShutdownSummary:
        """Runs call drain, auth stop, detached drain, and transport close."""
        total_deadline = started + self._budget.total_drain_budget_s
        calls = self._begin_drain_phase()
        timed_out, failed = await self._drain_open_calls(calls, total_deadline)
        self._signal_auth_stop()
        pending_detached = await self._deps.detached_tasks.drain(
            self._remaining_budget(total_deadline)
        )
        await self._stop_background(total_deadline)
        return ShutdownSummary(
            triggered=True,
            signal_number=signum,
            open_calls_count=len(calls),
            timed_out_calls=timed_out,
            failed_calls=failed,
            pending_detached_tasks=pending_detached,
            elapsed_s=max(0.0, self._deps.clock.now() - started),
        )

    def _finish_drain(self, signum: int, *, cancelled: bool) -> None:
        """Marks drain finished and invokes exit handler unless cancelled."""
        self._drain_finished = True
        if not cancelled:
            self._deps.on_complete(signum)

    async def drain(self, signum: int) -> ShutdownSummary:
        """Runs bounded single-flight drain; runs exit handler on error."""
        if not self._claim_drain_execution():
            return ShutdownSummary(triggered=False, signal_number=signum)
        started = self._resolve_drain_start()
        cancelled = False
        try:
            return await self._run_drain_phases(signum, started)
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            self._finish_drain(signum, cancelled=cancelled)
