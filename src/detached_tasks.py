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

"""Bounded tracker for post-call detached teardown tasks."""

import asyncio
from collections.abc import Coroutine
import logging
import math
import time
from typing import Any, Protocol

logger = logging.getLogger(__name__)

DEFAULT_DETACHED_TASK_CAP = 200


class TaskClock(Protocol):
    """Injectable monotonic clock and async sleep for bounded waits."""

    def now(self) -> float:
        """Returns current monotonic seconds (no errors)."""

    async def sleep(self, delay_s: float) -> None:
        """Suspends for `delay_s` seconds; propagates cancellation."""


class _SystemClock:
    """Default monotonic clock backed by `time.monotonic`/`asyncio.sleep`."""

    def now(self) -> float:
        """Returns `time.monotonic()` seconds (no errors)."""
        return time.monotonic()

    async def sleep(self, delay_s: float) -> None:
        """Awaits `asyncio.sleep(delay_s)` (cancellable)."""
        await asyncio.sleep(delay_s)


def _validate_cap(cap: int) -> int:
    """Validates `cap` is a positive non-bool int; raises `ValueError`."""
    if isinstance(cap, bool) or not isinstance(cap, int) or cap < 1:
        raise ValueError("cap must be a positive integer.")
    return cap


def _validate_timeout(timeout_s: float) -> float:
    """Validates `timeout_s` is finite and non-negative; raises `ValueError`."""
    if (
        isinstance(timeout_s, bool)
        or not isinstance(timeout_s, (int, float))
        or not math.isfinite(timeout_s)
        or timeout_s < 0.0
    ):
        raise ValueError("timeout_s must be a finite non-negative number.")
    return float(timeout_s)


def _log_detached_task_error(task_name: str, exc_type: str) -> None:
    """Logs unexpected detached-task failure metadata (never raises)."""
    logger.error(
        "Detached teardown task failed",
        extra={
            "log_type": "detached_task_error",
            "task_name": task_name,
            "exc_type": exc_type,
        },
    )


def _reraise_waiter_errors(waiters: tuple[asyncio.Task[Any], ...]) -> None:
    """Re-raises unexpected non-cancellation errors from internal waiters."""
    for task in waiters:
        if not task.cancelled():
            task.result()


async def cancel_and_await_waiters(*waiters: asyncio.Task[Any]) -> None:
    """Cancels internal waiters and awaits exit without masking cancel."""
    pending = [task for task in waiters if not task.done()]
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.wait(pending)
    _reraise_waiter_errors(waiters)


async def await_event_with_clock(
    event: asyncio.Event, timeout_s: float, clock: TaskClock
) -> bool:
    """Waits for `event` or `clock.sleep(timeout_s)`; True on timer expiry."""
    wait_event = asyncio.create_task(event.wait(), name="clock_wait_event")
    timer = asyncio.create_task(clock.sleep(timeout_s), name="clock_wait_timer")
    try:
        await asyncio.wait(
            {wait_event, timer}, return_when=asyncio.FIRST_COMPLETED
        )
        return timer.done() and not timer.cancelled()
    finally:
        await cancel_and_await_waiters(wait_event, timer)


class DetachedTaskTracker:
    """Bounds concurrent post-call detached tasks and drains them on stop.

    Invariants:
      - `cap` is a positive integer (`cap >= 1`, `bool` rejected), enforced at
        construction.
      - `0 <= active_count <= cap` holds across all operations; `try_submit`
        rejects at cap and closes the unscheduled coroutine to avoid leaks.
      - Strong references keep every running task alive until `_on_task_done`
        removes it on completion, cancellation, or error.
      - Idle-event coherence: `_idle_event.is_set() == (len(_tasks) == 0)` at
        every yield point.
      - `drain(timeout_s)` waits on the injected `clock` up to `timeout_s`,
        waits for tasks submitted before the tracker becomes idle, never
        cancels tracked tasks, and cleans up internal waiter and timer tasks on
        return, timeout, or external cancellation without masking cancellation.
      - Complexity: `try_submit`, `active_count`, and done-callback release are
        O(1); `drain` is O(1) per task completion.
      - Truthiness: `__len__` is intentionally omitted so an empty tracker
        remains truthy in optional dependency checks.
    """

    def __init__(
        self,
        cap: int = DEFAULT_DETACHED_TASK_CAP,
        *,
        clock: TaskClock | None = None,
    ) -> None:
        """Initializes tracker with positive `cap` and `clock`; ValueError."""
        self._cap = _validate_cap(cap)
        self._clock: TaskClock = clock if clock is not None else _SystemClock()
        self._tasks: set[asyncio.Task[None]] = set()
        self._idle_event = asyncio.Event()
        self._idle_event.set()

    @property
    def cap(self) -> int:
        """Returns configured maximum concurrent detached tasks (no errors)."""
        return self._cap

    @property
    def active_count(self) -> int:
        """Returns current count of running detached tasks (no errors)."""
        return len(self._tasks)

    def _track_task(self, task: asyncio.Task[None]) -> None:
        """Registers an accepted task or immediately finalizes if done."""
        if task.done():
            self._on_task_done(task)
            return
        self._tasks.add(task)
        self._idle_event.clear()
        task.add_done_callback(self._on_task_done)

    def try_submit(self, coro: Coroutine[Any, Any, None], *, name: str) -> bool:
        """Schedules `coro` if under cap, else closes it and returns False."""
        if len(self._tasks) >= self._cap:
            coro.close()
            return False
        self._track_task(asyncio.create_task(coro, name=name))
        return True

    def _on_task_done(self, task: asyncio.Task[None]) -> None:
        """Releases slot, updates idle state, and reports non-cancel errors."""
        self._tasks.discard(task)
        if not self._tasks:
            self._idle_event.set()
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            _log_detached_task_error(task.get_name(), type(exc).__name__)

    async def drain(self, timeout_s: float) -> int:
        """Awaits active tasks up to `timeout_s`; returns pending count."""
        budget_s = _validate_timeout(timeout_s)
        deadline = self._clock.now() + budget_s
        while self._tasks:
            remaining_s = deadline - self._clock.now()
            if remaining_s <= 0.0:
                break
            timed_out = await await_event_with_clock(
                self._idle_event, remaining_s, self._clock
            )
            if timed_out:
                break
        return len(self._tasks)
