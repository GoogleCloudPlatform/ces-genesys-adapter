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
import math
from typing import Protocol

from .backends.base import Clock
from .backends.base import SystemClock
from .detached_tasks import DetachedTaskTracker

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
