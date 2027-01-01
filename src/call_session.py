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

"""One call between Genesys and a virtual-agent backend.

`CallSession` owns everything about a call that doesn't depend on the
AudioHook wire protocol or on the backend's transport: the session-ID
policy, agent variables, the backend listen loop, the outbound pacer,
rollover and teardown.
"""

import asyncio
from collections.abc import Callable, Coroutine, Mapping
import dataclasses
import enum
import json
import logging
import random
from typing import Any, Protocol

from src import audio as audio_lib
from src import detached_tasks as detached_tasks_lib
from src import health
from src import pacer
from src import redaction
from src import settings
from src.backends import base
from src.backends import factory

logger = logging.getLogger(__name__)

# How long a caller hang-up waits for the backend to finish its turn.
HANGUP_WRAPUP_TIMEOUT_S = 5.0
# Longest total drain of queued agent audio before `disconnect`.
PACER_DRAIN_TIMEOUT_S = 25.0
# Longest wait for agent audio to finish playing before `disconnect`.
PLAYBACK_DRAIN_CAP_S = 1.5
# Fixed maximum call duration before clean forced disconnect (under 3,600 s).
CALL_DURATION_LIMIT_S = 3540.0
ROLLOVER_VETO_WINDOW_S = 30.0
# Bounded send timeout for `INSTANCE_SHUTDOWN` disconnect frame.
SHUTDOWN_DISCONNECT_SEND_TIMEOUT_S = 0.5
# Bounded wait for Genesys `close` during graceful instance shutdown.
SHUTDOWN_CLOSE_WAIT_S = 1.0
# Bounded `backend.abort()` grace during shutdown (under cancel-unwind cap).
SHUTDOWN_ABORT_TIMEOUT_S = 0.2
# Bounded wait for cancelled call tasks to unwind before the owed disconnect.
SHUTDOWN_TASK_UNWIND_S = 0.2
_MAX_LOGGED_DROPPED_KEYS = 64
_MAX_LOGGED_KEY_LEN = 128

CALL_END_CAUSES = (
    "agent_end",
    "duration_limit",
    "instance_shutdown",
    "caller_close",
    "genesys_drop",
    "probe",
    "backend_error",
    "setup_error",
    "invalid_input",
    "no_media",
    "no_open",
)
_CALL_END_CAUSES_SET = frozenset(CALL_END_CAUSES)
_VALID_SYS_ERRORS = frozenset(
    {
        base.SYS_ERROR_RESOURCE_EXHAUSTED,
        base.SYS_ERROR_UNSUPPORTED_PAYLOAD,
        base.SYS_ERROR_CALL_DURATION_LIMIT,
        base.SYS_ERROR_INSTANCE_SHUTDOWN,
    }
)
_VALID_END_KINDS = frozenset({"end", "handoff", "transfer"})
_REQUIRED_SYS_ERROR_BY_CAUSE: Mapping[str, str] = {
    "duration_limit": base.SYS_ERROR_CALL_DURATION_LIMIT,
    "instance_shutdown": base.SYS_ERROR_INSTANCE_SHUTDOWN,
}
_ROLLOVER_OUTCOMES = frozenset(
    {
        base.Outcome.ROLLOVER,
        base.Outcome.RESTART,
        base.Outcome.RESTART_WARN,
    }
)
_DRAINABLE_ENDING_CAUSES = frozenset({"agent_end", "duration_limit"})


def _full_jitter(cap_s: float) -> float:
    """Returns a full-jitter delay in `[0.0, max(0.0, cap_s)]` seconds."""
    return random.uniform(0.0, max(0.0, cap_s))


def _elapsed_ms(start: float, end: float) -> int:
    """Returns non-negative rounded elapsed milliseconds between timestamps."""
    return max(0, round((end - start) * 1000))


def _optional_elapsed_ms(start: float | None, end: float | None) -> int | None:
    """Returns elapsed milliseconds when both bounds exist, else None."""
    if start is None or end is None:
        return None
    return _elapsed_ms(start, end)


def _open_error_to_fatal(err: base.BackendOpenError) -> base.BackendError:
    """Converts a terminal rollover `BackendOpenError` to fatal error."""
    return base.BackendError(
        code=err.code,
        sys_error=err.sys_error,
        is_availability_error=err.is_availability_error,
        caller_info=err.caller_info,
        outcome=base.Outcome.FATAL,
    )


def _setup_deadline_error() -> base.BackendOpenError:
    """Builds the timeout error when the 3 s setup budget expires."""
    return base.BackendOpenError(
        base.INFO_SETUP_FAILED,
        code="DEADLINE_EXCEEDED",
        is_availability_error=True,
    )


def _unexpected_stream_end_error(code: str | None) -> base.BackendError:
    """Builds the fatal mid-call error for an unexpected stream or send end."""
    return base.BackendError(
        code=code,
        sys_error=None,
        is_availability_error=False,
        caller_info=base.INFO_SESSION_ENDED_UNEXPECTEDLY,
        outcome=base.Outcome.FATAL,
    )


class CallState(enum.Enum):
    """Per-call lifecycle state machine.

    Invariants:
      - Transitions follow OPENING -> ACTIVE <-> ROLLING -> ENDING|HANGING_UP
        -> CLOSED; OPENING may also exit to ENDING, HANGING_UP, or CLOSED.
      - CLOSED is strictly absorbing (zero outgoing transitions).
      - ENDING -> HANGING_UP is forbidden so caller close/drop during drain
        preserves the ENDING cause without sending a second disconnect.
    """

    OPENING = "opening"
    ACTIVE = "active"
    ROLLING = "rolling"
    ENDING = "ending"
    HANGING_UP = "hanging_up"
    CLOSED = "closed"


_ALLOWED_STATE_TRANSITIONS: Mapping[CallState, frozenset[CallState]] = {
    CallState.OPENING: frozenset(
        {
            CallState.ACTIVE,
            CallState.ENDING,
            CallState.HANGING_UP,
            CallState.CLOSED,
        }
    ),
    CallState.ACTIVE: frozenset(
        {CallState.ROLLING, CallState.ENDING, CallState.HANGING_UP}
    ),
    CallState.ROLLING: frozenset(
        {CallState.ACTIVE, CallState.ENDING, CallState.HANGING_UP}
    ),
    CallState.ENDING: frozenset({CallState.CLOSED}),
    CallState.HANGING_UP: frozenset({CallState.CLOSED}),
    CallState.CLOSED: frozenset(),
}
_TERMINAL_OR_ENDING_STATES = frozenset(
    {CallState.ENDING, CallState.HANGING_UP, CallState.CLOSED}
)


class RolloverDecision(enum.Enum):
    """Decision returned by the rollover veto check.

    Invariant:
      Partitions every `(state, outcome, remaining_duration_s)` into exactly
      one action: PROCEED, IGNORE, or END_AT_LIMIT.
    """

    PROCEED = "proceed"
    IGNORE = "ignore"
    END_AT_LIMIT = "end_at_limit"


@dataclasses.dataclass(frozen=True)
class CallEndRecord:
    """Validated fields recorded on the single terminal `call_end` event.

    Invariants:
      - `cause` is one of `CALL_END_CAUSES`.
      - `sys_error` is None or a known `SYS_ERROR` constant; when non-None for
        `duration_limit` or `instance_shutdown` it matches that cause.
      - `end_kind` is None or in `{end, handoff, transfer}`, and non-None only
        when `cause == "agent_end"`.
      - `probe` carries neither `code` nor `sys_error`; `code` is never `""`.
    """

    cause: str
    code: str | None = None
    sys_error: str | None = None
    end_kind: str | None = None

    def __post_init__(self) -> None:
        """Enforces `CallEndRecord` invariants at construction."""
        self._validate_members()
        self._validate_pairing()
        if self.code is not None and not self.code:
            raise ValueError("CallEndRecord.code must be non-empty or None")

    def _validate_members(self) -> None:
        """Checks `cause`, `sys_error`, and `end_kind` against valid sets."""
        if self.cause not in _CALL_END_CAUSES_SET:
            raise ValueError(f"Unknown call_end cause: {self.cause!r}")
        if (
            self.sys_error is not None
            and self.sys_error not in _VALID_SYS_ERRORS
        ):
            raise ValueError(f"Unknown sys_error: {self.sys_error!r}")
        if self.end_kind is not None and self.end_kind not in _VALID_END_KINDS:
            raise ValueError(f"Unknown end_kind: {self.end_kind!r}")

    def _validate_pairing(self) -> None:
        """Checks cross-field pairing rules between `cause` and attributes."""
        if self.end_kind is not None and self.cause != "agent_end":
            raise ValueError("end_kind is only valid for agent_end")
        expected_sys = _REQUIRED_SYS_ERROR_BY_CAUSE.get(self.cause)
        if (
            expected_sys is not None
            and self.sys_error is not None
            and self.sys_error != expected_sys
        ):
            raise ValueError(
                f"cause {self.cause!r} incompatible with {self.sys_error!r}"
            )
        if self.cause == "probe" and (
            self.code is not None or self.sys_error is not None
        ):
            raise ValueError("probe call_end must not set code or sys_error")


@dataclasses.dataclass(frozen=True)
class _CallEndMetrics:
    """Computed non-negative timing metrics for the single `call_end` event.

    Invariant:
      Every non-None millisecond field is an integer >= 0.
    """

    duration_ms: int
    setup_ms: int | None
    agent_idle_ms: int | None

    def __post_init__(self) -> None:
        """Enforces non-negative bounds on all computed timing metrics."""
        if self.duration_ms < 0:
            raise ValueError("duration_ms must be >= 0")
        if self.setup_ms is not None and self.setup_ms < 0:
            raise ValueError("setup_ms must be >= 0")
        if self.agent_idle_ms is not None and self.agent_idle_ms < 0:
            raise ValueError("agent_idle_ms must be >= 0")


@dataclasses.dataclass
class _CallTiming:
    """Per-call monotonic timestamps captured from `CallDeps.clock`.

    Invariant:
      `accepted_at` anchors the 3,540 s duration limit; `open_started_at`
      anchors `duration_ms` and `setup_ms` once `open` arrives;
      `last_agent_activity_at` tracks the latest agent audio or end signal.
    """

    accepted_at: float
    open_started_at: float | None = None
    opened_at: float | None = None
    last_agent_activity_at: float | None = None
    turn_first_audio_at: float | None = None


@dataclasses.dataclass
class _RolloverState:
    """Serialized rollover and flush coordination state for one call.

    Invariant:
      At most one `task` and one `flush_task` execute concurrently;
      `flush_cancelled_for_retry` is True only during an internal mid-flush
      retry cancellation and never suppresses external cancellation.
    """

    task: asyncio.Task[None] | None = None
    flush_task: asyncio.Task[None] | None = None
    pending: base.Outcome | None = None
    flush_cancelled_for_retry: bool = False
    active_since_enter: bool = False


@dataclasses.dataclass
class _TeardownState:
    """Task handles and atomic idempotency guards for call teardown.

    Invariant:
      `call_end_emitted` and `shutdown_started` flip False -> True at most
      once; `ending_cause` records which journey claimed `ENDING`;
      `ending_drain_done` latches True once draining finishes before
      `disconnect`; `shutdown_preempted` is True only when instance shutdown
      preempts a drainable `ENDING` call before `disconnect` begins;
      `shutdown_disconnect_sent` is True only after the `INSTANCE_SHUTDOWN`
      disconnect was written to an open Genesys socket.
    """

    setup_task: asyncio.Task[None] | None = None
    drain_task: asyncio.Task[None] | None = None
    duration_task: asyncio.Task[None] | None = None
    genesys_closed: asyncio.Event = dataclasses.field(
        default_factory=asyncio.Event
    )
    call_end_emitted: bool = False
    end_kind: str | None = None
    ending_cause: str | None = None
    ending_drain_done: bool = False
    shutdown_started: bool = False
    shutdown_preempted: bool = False
    shutdown_disconnect_sent: bool = False


@dataclasses.dataclass(frozen=True)
class CallDeps:
    """Injected runtime collaborators for `CallSession`.

    When injecting a non-default `clock`, `backend_factory` must wire that
    same `Clock` instance into the backend so `open(deadline=...)` compares
    timestamps on one clock.
    """

    backend_factory: (
        Callable[[base.LogExtra], base.VirtualAgentBackend] | None
    ) = None
    detached_tasks: detached_tasks_lib.DetachedTaskTracker | None = None
    unregister_open_call: Callable[[], None] | None = None
    clock: base.Clock = dataclasses.field(default_factory=base.SystemClock)
    jitter: Callable[[float], float] = _full_jitter


# Backoff before each retry of a transient open failure, and the total time
# budget for opening (Genesys is waiting for `opened`).
OPEN_RETRY_BACKOFFS_S = (0.25, 0.5)
OPEN_RETRY_BUDGET_S = 3.0
# 20 ms of PCMU silence, sent to the backend while Genesys is paused.
SILENCE_FRAME = audio_lib.SILENCE_FRAME_20MS
SILENCE_FRAME_S = 0.02
_HANGUP_SETTLE_S = 0.5
_ROLLOVER_DRAIN_S = 0.5
_REHYDRATION_PAYLOAD = '{"reconnected": true}'
# `projects/P/locations/L/apps/A/deployments/D` has 8 path segments.
_DEPLOYMENT_PATH_SEGMENTS = 8


class GenesysLink(Protocol):
    """What a call session needs from the Genesys connection."""

    @property
    def disconnect_initiated(self) -> bool:
        """Whether a disconnect or close is already in progress."""

    async def send_opened(self) -> None:
        """Sends the AudioHook `opened` frame for the negotiated media."""

    async def send_closed(self) -> None:
        """Sends the AudioHook `closed` acknowledgement frame."""

    async def send_disconnect(
        self,
        reason: str = "completed",
        info: str | None = None,
        output_variables: Mapping[str, Any] | None = None,
    ) -> None:
        """Sends an AudioHook `disconnect` message."""

    async def send_error_report(
        self,
        error_type: str,
        error_message: str,
        source: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        """Sends an error report to Genesys."""

    async def send_audio(self, chunk: bytes) -> None:
        """Sends one binary audio frame to Genesys."""

    async def send_barge_in(self) -> None:
        """Tells Genesys to discard the agent audio it has buffered."""

    def audio_sink_open(self) -> bool:
        """Returns whether audio can still be sent to Genesys."""


def agent_id_from_deployment(deployment_id: str) -> str | None:
    """Derives the agent (app) name from a deployment name.

    Args:
      deployment_id: `projects/P/locations/L/apps/A/deployments/D`.

    Returns:
      `projects/P/locations/L/apps/A`, or None if the name is malformed.
    """
    parts = deployment_id.split("/")
    if len(parts) == _DEPLOYMENT_PATH_SEGMENTS and parts[6] == "deployments":
        return "/".join(parts[:6])
    return None


class CallSession:
    """Lifecycle of one call against a virtual-agent backend."""

    def __init__(
        self,
        genesys: GenesysLink,
        adapter_session_id: str,
        backend: base.VirtualAgentBackend | None = None,
        *,
        deps: CallDeps | None = None,
    ):
        """Initializes session state and collaborators without I/O."""
        resolved = deps or CallDeps()
        self._genesys = genesys
        self.adapter_session_id = adapter_session_id
        self._state: CallState = CallState.OPENING
        self._v2_mode: bool = resolved.backend_factory is not None
        self._detached_tasks = resolved.detached_tasks
        self._unregister_open_call_fn = resolved.unregister_open_call
        self._clock = resolved.clock
        self._jitter = resolved.jitter
        self._timing = _CallTiming(accepted_at=self._clock.now())
        self._rollover_state = _RolloverState()
        self._teardown = _TeardownState()
        self.genesys_conv_id: str | None = None
        self.session_id: str | None = None
        self.agent_id: str | None = None
        self.deployment_id: str | None = None
        self.initial_message: Any | None = None
        self.agent_variables: dict[str, Any] = {}
        self.endsession_received = False
        # Set when the backend reports end of session, a close or an error.
        self.backend_data_received = asyncio.Event()
        if backend is not None:
            self._backend = backend
        elif resolved.backend_factory is not None:
            self._backend = resolved.backend_factory(self.log_extra)
        else:
            self._backend = factory.create_backend(self.log_extra)
        self._pacer = pacer.OutboundPacer(
            send=genesys.send_audio,
            sink_open=genesys.audio_sink_open,
            log_extra=self.log_extra,
            on_error=self._on_pacer_error,
            clock=self._clock.now,
        )
        self._start: base.SessionStart | None = None
        self._final_params: dict[str, Any] = {}
        self._inbound: asyncio.Queue[bytes] = asyncio.Queue()
        self._rolling_buffer = audio_lib.OrderedInputBuffer()
        self._listen_task: asyncio.Task[None] | None = None
        self._rollover_task: asyncio.Task[None] | None = None
        self._silence_task: asyncio.Task[None] | None = None
        self._reconnecting = False
        self._generation = 0
        self._closed = False

    @property
    def state(self) -> CallState:
        """Current lifecycle state; read-only, idempotent, no errors."""
        return self._state

    @property
    def connectivity_mode(self) -> str:
        """Backend connectivity mode; read-only, idempotent, no errors."""
        return self._backend.mode

    @property
    def agent_session_id(self) -> str | None:
        """CES session or conversation name; read-only, idempotent."""
        return self._backend.agent_session_id

    @property
    def ces_session_id(self) -> str | None:
        """CES session resource name or None; read-only, idempotent."""
        raw_ces_id = getattr(self._backend, "ces_session_id", None)
        if isinstance(raw_ces_id, str):
            return raw_ces_id
        if self._backend.mode != "ces":
            return None
        return self._backend.agent_session_id

    def transition_state(self, target: CallState) -> bool:
        """Applies valid `CallState` move; returns True iff state changed.

        Contract: inputs `(target)`; outputs `bool`; allowed paths per
        `_ALLOWED_STATE_TRANSITIONS` (`CLOSED` absorbing); effects none;
        non-idempotent (repeated move returns False); errors none.
        """
        if target not in _ALLOWED_STATE_TRANSITIONS[self._state]:
            return False
        self._state = target
        return True

    def _claim_ending(self, cause: str) -> bool:
        """Atomically claims `ENDING` ownership for `cause`."""
        if not self.transition_state(CallState.ENDING):
            return False
        self._teardown.ending_cause = cause
        return True

    def _claim_opening_failure(self) -> bool:
        """Atomically claims `OPENING -> CLOSED` for a setup failure."""
        if self._state is not CallState.OPENING:
            return False
        return self.transition_state(CallState.CLOSED)

    def close_rejected_open(self) -> bool:
        """Claims `OPENING -> CLOSED` for a late `open` while draining."""
        return self._claim_opening_failure()

    def emit_rejected_open_end(self) -> None:
        """Logs `call_end` for a draining-rejected late `open` (no abort)."""
        self._close_call(
            CallEndRecord(
                cause="instance_shutdown",
                sys_error=base.SYS_ERROR_INSTANCE_SHUTDOWN,
            )
        )

    def _is_v2(self) -> bool:
        """Returns True when v2 lifecycle and detached teardown are active."""
        return self._v2_mode or self._detached_tasks is not None

    def _is_end_pending(self) -> bool:
        """Returns True when an end, hangup, or disconnect is in progress."""
        return (
            self._state in _TERMINAL_OR_ENDING_STATES
            or self.endsession_received
            or self._genesys.disconnect_initiated
        )

    async def _fail_mid_call(self, event: base.BackendError) -> None:
        """Routes mid-call backend error to single resume or fatal teardown."""
        if event.outcome is base.Outcome.RESTART_WARN:
            await self._on_rollover_signal(event)
            return
        if not self._claim_ending("backend_error"):
            return
        record = CallEndRecord(
            cause="backend_error", code=event.code, sys_error=event.sys_error
        )
        # The call closes and aborts even if this task is cancelled meanwhile.
        try:
            await self._stop_for_failure(event)
        finally:
            await self._finalize_aborted_call(record)

    async def _stop_for_failure(self, event: base.BackendError) -> None:
        """Samples readiness, stops audio, cancels tasks, and disconnects.

        The pacer stops first: a concurrent `stop_audio()` is then a no-op and
        can't cancel a pacer task that is running this teardown.
        """
        self._record_readiness_sample(
            None, is_availability_error=event.is_availability_error
        )
        await self._pacer.stop()
        await self._cancel_tasks_for_ending()
        await self._disconnect_failure_if_open(
            event.sys_error, event.caller_info
        )

    async def _disconnect_failure_if_open(
        self, sys_error: str | None, caller_info: str
    ) -> None:
        """Sends failure `disconnect` unless caller closed or dropped."""
        if not self._teardown.genesys_closed.is_set():
            await self._send_failure_disconnect(sys_error, caller_info)

    async def _finalize_aborted_call(self, record: CallEndRecord) -> None:
        """Transitions to CLOSED, unregisters, emits `call_end`, and aborts."""
        self._cancel_rollover_nowait()
        self._close_call(record)
        await self._backend.abort()

    async def _send_failure_disconnect(
        self, sys_error: str | None, caller_info: str
    ) -> None:
        """Sends completed+`SYS_ERROR` or fixed-info error `disconnect`."""
        try:
            if sys_error:
                await self._genesys.send_disconnect(
                    "completed", output_variables={"SYS_ERROR": sys_error}
                )
            else:
                await self._genesys.send_disconnect("error", info=caller_info)
        except (OSError, RuntimeError, TimeoutError) as err:
            logger.warning(
                "Failed sending failure disconnect to Genesys",
                extra=self.log_extra(
                    "genesys_send_error", {"exc_type": type(err).__name__}
                ),
            )

    def _close_call(self, record: CallEndRecord) -> None:
        """Closes the call: unregisters it and emits `call_end` once."""
        self.transition_state(CallState.CLOSED)
        if self._unregister_open_call_fn is not None:
            self._unregister_open_call_fn()
        if self._teardown.call_end_emitted:
            return
        self._teardown.call_end_emitted = True
        self._log_call_end(record, self._compute_call_end_metrics())

    def _compute_call_end_metrics(self) -> _CallEndMetrics:
        """Computes non-negative `duration_ms`, `setup_ms`, `agent_idle_ms`."""
        now = self._clock.now()
        started = self._timing.open_started_at
        start_ref = started if started is not None else self._timing.accepted_at
        return _CallEndMetrics(
            duration_ms=_elapsed_ms(start_ref, now),
            setup_ms=_optional_elapsed_ms(started, self._timing.opened_at),
            agent_idle_ms=_optional_elapsed_ms(
                self._timing.last_agent_activity_at, now
            ),
        )

    def _log_call_end(
        self, record: CallEndRecord, metrics: _CallEndMetrics
    ) -> None:
        """Formats and emits the structured `call_end` INFO log record."""
        logger.info(
            "Call ended",
            extra=self.log_extra(
                "call_end",
                {
                    "cause": record.cause,
                    "code": record.code,
                    "sys_error": record.sys_error,
                    "duration_ms": metrics.duration_ms,
                    "setup_ms": metrics.setup_ms,
                    "agent_idle_ms": metrics.agent_idle_ms,
                    "end_kind": record.end_kind,
                },
            ),
        )

    def _log_open_retry(self, attempt: int, err: base.BackendOpenError) -> None:
        """Emits the `backend_open_retry` WARNING log record (never raises)."""
        raw = str(err) or None
        err_val = redaction.redact_value(raw) if raw is not None else None
        logger.warning(
            "Transient error opening backend; retrying",
            extra=self.log_extra(
                "backend_open_retry",
                {"attempt": attempt, "code": err.code, "error": err_val},
            ),
        )

    def _record_readiness_sample(
        self, latency_ms: float | None, *, is_availability_error: bool
    ) -> None:
        """Records availability-only error or open latency sample."""
        if latency_ms is not None:
            health.health_checker.record_ces_event(
                latency_ms, is_error=is_availability_error
            )
            return
        if is_availability_error:
            health.health_checker.record_ces_event(0.0, is_error=True)

    async def _cancel_active_rollover_for_end(self) -> None:
        """Cancels active rollover (aborting replacement socket first)."""
        self._rollover_state.pending = None
        await _cancel_tasks(
            (self._rollover_state.flush_task, self._rollover_state.task)
        )
        self._clear_rolling_buffer()

    async def _cancel_tasks_for_ending(self) -> None:
        """Cancels rollover, duration timer, silence, and listener tasks."""
        await self._cancel_active_rollover_for_end()
        await _cancel_tasks(
            (
                self._teardown.duration_task,
                self._silence_task,
                self._listen_task,
            )
        )

    def _remaining_duration_s(self) -> float:
        """Returns non-negative seconds left before the 3,540 s call limit."""
        deadline = self._timing.accepted_at + CALL_DURATION_LIMIT_S
        return max(0.0, deadline - self._clock.now())

    @property
    def pacer(self) -> pacer.OutboundPacer:
        """The outbound pacer."""
        return self._pacer

    def log_extra(
        self, log_type: str, data: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        """Builds the structured-logging `extra` dict for this call.

        Args:
          log_type: Value of the `log_type` field.
          data: Extra fields; values are redacted.

        Returns:
          The `extra` dict.
        """
        extra = {
            "log_type": log_type,
            "adapter_session_id": self.adapter_session_id,
            "genesys_conv_id": self.genesys_conv_id,
            "ces_session_id": self.ces_session_id,
            "agent_session_id": self.agent_session_id,
            "connectivity_mode": self.connectivity_mode,
        }
        if data:
            extra.update(redaction.redact(dict(data)))
        return extra

    def is_connected(self) -> bool:
        """Returns whether the backend transport is open."""
        return self._backend.is_connected()

    async def start(
        self,
        input_variables: base.SessionStart | Mapping[str, Any] | None,
        conversation_id: str | None = None,
    ) -> bool:
        """Validates inputs, opens backend within 3 s, starts listener/pacer.

        Contract: inputs `SessionStart` (or legacy dict + conversation_id);
        outputs `bool`; allowed paths `OPENING -> ACTIVE` or
        `OPENING -> CLOSED`; effects `backend.prepare`, clock-bounded 3 s
        `backend.open` (cancelled if deadline expires), `opened`, or failure
        `disconnect`/`abort`/`call_end`; non-idempotent (duplicate returns
        False); errors `invalid_input`, `setup_error`, or `CancelledError`.
        """
        if isinstance(input_variables, base.SessionStart):
            return await self._start_prepared(input_variables)
        self.genesys_conv_id = conversation_id
        if not await self._resolve_parameters(input_variables or {}):
            return False
        self._resolve_session_id(input_variables or {})
        if not self.agent_id:
            logger.error(
                "Missing _deployment_id or _agent_id",
                extra=self.log_extra(
                    "genesys_config_error", {"input_variables": input_variables}
                ),
            )
            await self._genesys.send_disconnect(
                "error",
                "Missing required parameter: _agent_id or _deployment_id",
            )
            return False
        self._start = base.SessionStart(
            agent_id=self.agent_id,
            deployment_id=self.deployment_id,
            session_id=self.session_id,
            variables=self.agent_variables,
            initial_message=self.initial_message,
        )
        if not await self._open_backend():
            logger.error(
                "CES connection failed, stopping setup",
                extra=self.log_extra("genesys_config_error"),
            )
            return False
        try:
            self._listen_task = asyncio.create_task(self._listen())
            self._pacer.start()
        except Exception as err:  # pylint: disable=broad-exception-caught
            logger.error(
                "Error creating CES listener or pacer tasks",
                exc_info=True,
                extra=self.log_extra("genesys_ces_task_error"),
            )
            await self._genesys.send_disconnect(
                "error", f"Task creation Error: {err}"
            )
            return False
        return True

    async def _start_prepared(self, start: base.SessionStart) -> bool:
        """Orchestrates prepare, 3 s open, opened, ACTIVE, and listener."""
        if (
            self._state is not CallState.OPENING
            or self._teardown.setup_task is not None
        ):
            return False
        self._v2_mode = True
        self._teardown.setup_task = asyncio.current_task()
        self._timing.open_started_at = self._clock.now()
        self.genesys_conv_id = start.genesys_conv_id
        self.session_id = start.session_id
        try:
            return await self._run_prepared_setup(start)
        finally:
            self._teardown.setup_task = None

    async def _run_prepared_setup(self, start: base.SessionStart) -> bool:
        """Runs prepare, budgeted open retries, and session activation."""
        if not await self._prepare_backend(start):
            return False
        started = self._timing.open_started_at or self._clock.now()
        deadline = started + OPEN_RETRY_BUDGET_S
        if not await self._open_backend_with_budget(deadline):
            return False
        return await self._activate_session()

    async def _prepare_backend(self, start: base.SessionStart) -> bool:
        """Validates mode inputs before RPC; fails closed on invalid input."""
        try:
            self._backend.prepare(start)
        except base.BackendInputError as err:
            await self._fail_invalid_input(err)
            return False
        return True

    async def _activate_session(self) -> bool:
        """Sends `opened`, enters ACTIVE, and starts listener and timer."""
        if self._state is not CallState.OPENING:
            return False
        await self._send_opened()
        if not self.transition_state(CallState.ACTIVE):
            return False
        self._timing.opened_at = self._clock.now()
        self._start_listener()
        self._teardown.duration_task = asyncio.create_task(
            self._run_duration_limit_timer()
        )
        return True

    async def _fail_invalid_input(self, err: base.BackendInputError) -> None:
        """Disconnects invalid caller input with zero RPCs or readiness hit."""
        if not self._claim_opening_failure():
            return
        # The call closes even if this task is cancelled during the send.
        try:
            await self._disconnect_failure_if_open(None, err.caller_info)
        finally:
            self._close_call(CallEndRecord(cause="invalid_input"))

    async def _open_backend_with_budget(self, deadline: float) -> bool:
        """Opens backend with bounded full-jitter retries within `deadline`."""
        for attempt in range(1, len(OPEN_RETRY_BACKOFFS_S) + 2):
            err = await self._try_open_attempt(deadline)
            if err is None:
                self._record_open_sample(is_availability_error=False)
                return True
            if not await self._retry_or_fail_open(attempt, err, deadline):
                return False
        return False

    async def _retry_or_fail_open(
        self, attempt: int, err: base.BackendOpenError, deadline: float
    ) -> bool:
        """Sleeps retry backoff or finalizes setup failure and returns False."""
        if self._state is not CallState.OPENING:
            return False
        delay_s = self._next_open_retry_delay(attempt, err, deadline)
        if delay_s is None:
            await self._fail_setup_open(err)
            return False
        self._log_open_retry(attempt, err)
        await self._clock.sleep(delay_s)
        return self._state is CallState.OPENING

    async def _try_open_attempt(
        self, deadline: float
    ) -> base.BackendOpenError | None:
        """Runs one backend open attempt bounded by `deadline` on `clock`."""
        remaining_s = deadline - self._clock.now()
        if remaining_s <= 0.0:
            return _setup_deadline_error()
        try:
            if not await _await_within_clock(
                self._backend.open(deadline=deadline), remaining_s, self._clock
            ):
                return _setup_deadline_error()
        except base.BackendOpenError as err:
            return err
        return None

    def _next_open_retry_delay(
        self, attempt: int, err: base.BackendOpenError, deadline: float
    ) -> float | None:
        """Computes full-jitter backoff within `deadline`, or None if spent."""
        if not err.retryable or attempt > len(OPEN_RETRY_BACKOFFS_S):
            return None
        delay_s = self._jitter(OPEN_RETRY_BACKOFFS_S[attempt - 1])
        if self._clock.now() + delay_s >= deadline:
            return None
        return delay_s

    def _record_open_sample(self, is_availability_error: bool) -> None:
        """Records one readiness sample timed from the open attempt start."""
        started = self._timing.open_started_at
        ref = started if started is not None else self._timing.accepted_at
        latency_ms = max(0.0, (self._clock.now() - ref) * 1000.0)
        self._record_readiness_sample(
            latency_ms, is_availability_error=is_availability_error
        )

    async def _fail_setup_open(self, err: base.BackendOpenError) -> None:
        """Claims setup failure from OPENING, samples readiness, and aborts."""
        if not self._claim_opening_failure():
            return
        self._record_open_sample(err.is_availability_error)
        record = CallEndRecord(
            cause="setup_error", code=err.code, sys_error=err.sys_error
        )
        # The call closes and aborts even if this task is cancelled meanwhile.
        try:
            await self._disconnect_failure_if_open(
                err.sys_error, err.caller_info
            )
        finally:
            await self._finalize_aborted_call(record)

    async def _send_opened(self) -> None:
        """Sends AudioHook `opened` frame before backend confirmation."""
        await self._genesys.send_opened()

    def _start_listener(self) -> None:
        """Starts the v2 backend receive listener and outbound pacer tasks."""
        self._listen_task = asyncio.create_task(self._listen_v2())
        self._pacer.start()

    async def _run_duration_limit_timer(self) -> None:
        """Sleeps on injected clock until the 3,540 s limit, then ends call."""
        remaining_s = self._remaining_duration_s()
        if remaining_s > 0.0:
            await self._clock.sleep(remaining_s)
        await self._on_duration_limit()

    async def _resolve_parameters(
        self, input_variables: Mapping[str, Any]
    ) -> bool:
        """Reads agent, kickstart and variables from the input variables."""
        if "_deployment_id" in input_variables:
            self.deployment_id = input_variables["_deployment_id"]
            self.agent_id = agent_id_from_deployment(self.deployment_id)
            if self.agent_id is None:
                logger.error(
                    "Invalid _deployment_id format",
                    extra=self.log_extra(
                        "genesys_config_error",
                        {"deployment_id": self.deployment_id},
                    ),
                )
                await self._genesys.send_disconnect(
                    "error", "Invalid _deployment_id format"
                )
                return False
        elif "_agent_id" in input_variables:
            self.agent_id = input_variables["_agent_id"]
        if "_initial_message" in input_variables:
            raw_message = input_variables["_initial_message"]
            try:
                self.initial_message = json.loads(raw_message)
            except json.JSONDecodeError:
                logger.warning(
                    "Failed to JSON decode _initial_message: %s",
                    raw_message,
                    exc_info=True,
                    extra=self.log_extra("genesys_config_warning"),
                )
                self.initial_message = raw_message
        if input_variables:
            self.agent_variables = {
                key: value
                for key, value in input_variables.items()
                if not key.startswith("_")
            }
            self.agent_variables["adapterSessionId"] = self.adapter_session_id
        return True

    def _resolve_session_id(self, input_variables: Mapping[str, Any]) -> None:
        """Applies the session-ID policy.

        `FORCE_ADAPTER_SESSION_ID` wins; otherwise `_session_id`, then the
        Genesys conversation ID, then the adapter session ID. A
        `_session_id` also replaces the conversation ID used in logs.
        """
        force = settings.settings.force_adapter_session_id
        if "_session_id" in input_variables and not force:
            self.session_id = input_variables["_session_id"]
            self.genesys_conv_id = self.session_id
        if force:
            self.session_id = self.adapter_session_id
        elif not self.session_id:
            self.session_id = self.genesys_conv_id or self.adapter_session_id

    async def _open_backend(
        self, rehydration_payload: str | None = None
    ) -> bool:
        """Opens the backend, retrying transient failures within a budget.

        Records every attempt in the health metrics. On final failure a
        disconnect is sent.

        Args:
          rehydration_payload: Passed through to the backend.

        Returns:
          Whether the backend is open.
        """
        loop = asyncio.get_running_loop()
        started = loop.time()
        for attempt in range(len(OPEN_RETRY_BACKOFFS_S) + 1):
            attempt_started = loop.time()
            try:
                await self._backend.open(
                    self._start, rehydration_payload=rehydration_payload
                )
            except base.BackendOpenError as err:
                health.health_checker.record_ces_event(
                    (loop.time() - attempt_started) * 1000, is_error=True
                )
                backoff_s = (
                    OPEN_RETRY_BACKOFFS_S[attempt]
                    if attempt < len(OPEN_RETRY_BACKOFFS_S)
                    else None
                )
                elapsed_s = loop.time() - started
                if (
                    not err.retryable
                    or backoff_s is None
                    or elapsed_s + backoff_s > OPEN_RETRY_BUDGET_S
                ):
                    await self._fail_open(err)
                    return False
                logger.warning(
                    "Transient error opening backend; retrying in %ss",
                    backoff_s,
                    extra=self.log_extra(
                        "backend_open_retry",
                        {"attempt": attempt + 1, "error": str(err)},
                    ),
                )
                await asyncio.sleep(backoff_s)
                continue
            latency_ms = (loop.time() - attempt_started) * 1000
            health.health_checker.record_ces_event(latency_ms)
            logger.info(
                "Backend opened",
                extra=self.log_extra(
                    "backend_open",
                    {
                        "latency_ms": round(latency_ms, 1),
                        "attempts": attempt + 1,
                    },
                ),
            )
            return True
        return False

    async def _fail_open(self, err: base.BackendOpenError) -> None:
        if not self._genesys.disconnect_initiated:
            await self._genesys.send_disconnect(
                "error", info=f"CES Connection/Config Error: {err}"
            )

    async def send_audio(self, chunk: bytes) -> None:
        """Forwards caller audio in ACTIVE, drops in terminal states.

        Contract: inputs `chunk` (PCMU 8 kHz bytes); outputs None; state
        unchanged (or ENDING -> CLOSED on non-close `BackendSendError`);
        effects forwards audio in ACTIVE and drops in OPENING/ENDING/
        HANGING_UP/CLOSED; idempotent on drop; errors none.
        """
        if self._is_v2():
            await self._send_audio_v2(chunk)
            return
        if self._reconnecting:
            self._inbound.put_nowait(chunk)
            return
        try:
            await self._backend.send_audio(chunk)
        except base.BackendSendError as err:
            await self._genesys.send_disconnect(
                "error", info=f"CES Send Audio Error: {err}"
            )

    async def _send_audio_v2(self, chunk: bytes) -> None:
        """Routes caller audio by `CallState` and handles fatal send errors."""
        if self._state is CallState.ROLLING:
            self._rolling_buffer.append_audio(chunk)
            return
        if self._state is not CallState.ACTIVE:
            return
        try:
            await self._backend.send_audio(chunk)
        except base.BackendSendError:
            await self._fail_mid_call(_unexpected_stream_end_error(None))

    async def send_dtmf(self, digit: str) -> None:
        """Forwards DTMF in ACTIVE; send failures emit `errorReport`.

        Contract: inputs `digit`; outputs None; state unchanged; effects
        forwards DTMF in ACTIVE and emits fixed `errorReport` on
        `BackendSendError` unless an end is pending, dropping in
        OPENING/ENDING/HANGING_UP/CLOSED; errors none.
        """
        if self._is_v2():
            await self._send_dtmf_v2(digit)
            return
        try:
            await self._backend.send_dtmf(digit)
        except base.BackendSendError as err:
            await self._genesys.send_error_report(
                error_type=err.error_type,
                error_message=str(err),
                source="CESWS.send_dtmf",
                details=err.details,
            )

    async def _send_dtmf_v2(self, digit: str) -> None:
        """Routes caller DTMF by `CallState`; send failure keeps call open."""
        if self._state is CallState.ROLLING:
            self._rolling_buffer.append_dtmf(digit)
            return
        if self._state is not CallState.ACTIVE:
            return
        try:
            await self._backend.send_dtmf(digit)
        except base.BackendSendError as err:
            await self._report_dtmf_error_if_live(err)

    async def _report_dtmf_error_if_live(
        self, err: base.BackendSendError
    ) -> None:
        """Reports a DTMF send failure to Genesys unless an end is pending."""
        if self._is_end_pending():
            return
        await self._genesys.send_error_report(
            error_type=err.error_type,
            error_message=err.caller_message,
        )

    async def _listen(self) -> None:
        """Reads backend events until the stream ends, then finalizes."""
        generation = self._generation
        # Read until the backend reports the end of the stream: messages
        # that arrived just before a close are still delivered first.
        while True:
            if logger.isEnabledFor(logging.DEBUG):
                logger.debug(
                    "CES WS: Waiting for message...",
                    extra=self.log_extra("ces_recv_wait"),
                )
            event = await self._backend.receive()
            if generation != self._generation:
                return  # A rollover replaced this stream; nothing to do.
            if not await self._handle_event(event):
                break
        if self.endsession_received and not self._genesys.disconnect_initiated:
            await self._finish_agent_end()
            return
        logger.info(
            "Exited listen loop, waiting for pacer to drain...",
            extra=self.log_extra("ces_listen_exit"),
        )
        await self._pacer.wait_drained()
        await self.close()

    async def _listen_v2(self) -> None:
        """Reads v2 backend events until end, error, or close, then finishes."""
        while self._state is not CallState.CLOSED:
            event = await self._backend.receive()
            if not await self._dispatch_v2(event):
                break
        await self._after_listen_v2()

    async def _after_listen_v2(self) -> None:
        """Finalizes the call after `_listen_v2` exits."""
        if self._state in _TERMINAL_OR_ENDING_STATES:
            return
        if self.endsession_received:
            await self._finish_agent_end_v2()
            return
        await self._fail_mid_call(_unexpected_stream_end_error(None))

    async def _dispatch_v2(self, event: base.BackendEvent | None) -> bool:
        """Dispatches one v2 backend event; returns False to stop listening."""
        if self._state is CallState.CLOSED or event is None:
            return False
        handler = self._V2_EVENT_HANDLERS.get(type(event))
        if handler is None:
            return True
        return await handler(self, event)

    async def _finish_agent_end_v2(self) -> None:
        """Runs agent-end teardown: cancel rollover, drain, disconnect."""
        if not self._claim_ending("agent_end"):
            return
        await self._cancel_tasks_for_ending()
        if not await self._drain_for_ending():
            return
        if not self._teardown.genesys_closed.is_set():
            output_vars = self._encode_and_log_output_variables(
                self._final_params
            )
            await self._send_completed_disconnect(output_vars)
        record = CallEndRecord(
            cause="agent_end", end_kind=self._teardown.end_kind or "end"
        )
        await self._complete_ending(record, "agent_end_finish")

    async def _drain_for_ending(self) -> bool:
        """Drains final agent audio; returns False if preempted by shutdown."""
        if self._teardown.shutdown_preempted:
            return False
        self._teardown.drain_task = asyncio.current_task()
        try:
            await self._drain_while_discarding_events()
        except asyncio.CancelledError:
            if not self._teardown.shutdown_preempted:
                raise
        finally:
            self._teardown.drain_task = None
        self._teardown.ending_drain_done = not self._teardown.shutdown_preempted
        return self._teardown.ending_drain_done

    async def _drain_while_discarding_events(self) -> None:
        """Drains final audio while reading and dropping backend events.

        Reading keeps the backend's receive queue from filling, so its
        transport keeps reading keepalive replies through the drain.
        """
        discard_task = asyncio.create_task(self._discard_backend_events())
        try:
            await self._drain_pacer_for_end()
        finally:
            await _cancel_tasks((discard_task,))

    async def _discard_backend_events(self) -> None:
        """Reads and drops backend events until the stream ends."""
        while await self._backend.receive() is not None:
            pass

    async def _complete_ending(
        self, record: CallEndRecord, task_name: str
    ) -> None:
        """Closes ENDING state, logs `call_end`, and submits finish."""
        self._close_call(record)
        await self._submit_detached_teardown(
            self._backend.finish(), name=task_name
        )

    async def _drain_pacer_for_end(self) -> None:
        """Drains final agent audio up to 25 s / 1.5 s playout cap."""
        await self._pacer.drain_and_wait(
            PLAYBACK_DRAIN_CAP_S,
            total_timeout_s=PACER_DRAIN_TIMEOUT_S,
            sleep=self._clock.sleep,
        )

    async def _send_completed_disconnect(
        self, output_variables: Mapping[str, str]
    ) -> None:
        """Sends completed AudioHook `disconnect` before backend close."""
        await self._genesys.send_disconnect(
            "completed",
            output_variables=output_variables or None,
        )

    def _encode_and_log_output_variables(
        self, raw_vars: Mapping[str, Any]
    ) -> dict[str, str]:
        """Encodes output variables under 32 KiB cap and logs truncations."""
        kept, dropped = base.encode_output_variables(raw_vars)
        if not dropped:
            return kept
        logged = [
            key[:_MAX_LOGGED_KEY_LEN]
            for key in dropped[:_MAX_LOGGED_DROPPED_KEYS]
        ]
        truncated = len(dropped) > _MAX_LOGGED_DROPPED_KEYS or any(
            len(key) > _MAX_LOGGED_KEY_LEN
            for key in dropped[:_MAX_LOGGED_DROPPED_KEYS]
        )
        logger.warning(
            "Output variables exceeded 32 KiB cap; entries dropped",
            extra=self.log_extra(
                "output_variables_truncated",
                {
                    "dropped_count": len(dropped),
                    "dropped_keys": logged,
                    "keys_truncated": truncated,
                },
            ),
        )
        return kept

    async def _handle_barge_in_v2(self, event: base.BargeIn) -> bool:
        """Clears pacer on barge-in (even while ROLLING) and notifies peer."""
        self._timing.turn_first_audio_at = None
        self._pacer.clear_for_barge_in(event.received_at)
        if not self._genesys.disconnect_initiated:
            await self._genesys.send_barge_in()
        return True

    async def _handle_audio_out_v2(self, event: base.AudioOut) -> bool:
        """Updates agent-activity timestamps and enqueues outbound audio."""
        now = self._clock.now()
        self._timing.last_agent_activity_at = now
        if self._timing.turn_first_audio_at is None:
            self._timing.turn_first_audio_at = now
            self._pacer.record_turn_first_audio(now)
        self._pacer.enqueue(event.audio)
        return True

    async def _handle_turn_complete_v2(self, event: base.TurnComplete) -> bool:
        """Resets per-turn audio marker and notifies outbound pacer."""
        del event
        self._timing.turn_first_audio_at = None
        self._pacer.on_turn_complete()
        return True

    async def _handle_end_of_interaction_v2(
        self, event: base.EndOfInteraction
    ) -> bool:
        """Records agent-end metadata and stops v2 listen loop."""
        self._timing.last_agent_activity_at = self._clock.now()
        self._teardown.end_kind = event.kind
        self.endsession_received = True
        if not self._genesys.disconnect_initiated:
            self._final_params = dict(event.output_variables)
        self.backend_data_received.set()
        return False

    async def _handle_stream_ended_v2(self, event: base.StreamEnded) -> bool:
        """Routes unexpected v2 stream closure to fatal teardown."""
        if not self._is_end_pending():
            await self._fail_mid_call(
                _unexpected_stream_end_error(str(event.code))
            )
        self.backend_data_received.set()
        return False

    async def _handle_backend_error(self, event: base.BackendError) -> bool:
        """Routes rollover/restart signals or fatal mid-call errors."""
        if event.outcome in _ROLLOVER_OUTCOMES:
            return await self._on_rollover_signal(event)
        await self._fail_mid_call(event)
        self.backend_data_received.set()
        return False

    async def _on_rollover_signal(self, event: base.BackendError) -> bool:
        """Applies rollover veto and starts or queues serialized rollover."""
        decision = self._check_rollover_veto(event.outcome)
        if decision is RolloverDecision.END_AT_LIMIT:
            await self._on_duration_limit()
            return False
        if decision is RolloverDecision.IGNORE:
            return True
        self._enqueue_rollover(event.outcome)
        return True

    def _check_rollover_veto(self, outcome: base.Outcome) -> RolloverDecision:
        """Returns PROCEED, IGNORE, or END_AT_LIMIT under the rollover veto."""
        if self._is_end_pending() or outcome not in _ROLLOVER_OUTCOMES:
            return RolloverDecision.IGNORE
        if self._remaining_duration_s() >= ROLLOVER_VETO_WINDOW_S:
            return RolloverDecision.PROCEED
        if outcome is base.Outcome.ROLLOVER:
            return RolloverDecision.IGNORE
        return RolloverDecision.END_AT_LIMIT

    def _enqueue_rollover(self, outcome: base.Outcome) -> None:
        """Enters ROLLING and starts or re-triggers the rollover loop."""
        self._rollover_state.pending = outcome
        if self._state is CallState.ACTIVE:
            self._rollover_state.active_since_enter = True
            self.transition_state(CallState.ROLLING)
            self._rollover_state.task = asyncio.create_task(
                self._rollover_loop()
            )
            return
        flush_task = self._rollover_state.flush_task
        if flush_task is not None and not flush_task.done():
            self._rollover_state.flush_cancelled_for_retry = True
            flush_task.cancel()

    async def _rollover_loop(self) -> None:
        """Runs serialized backend rollovers and paced flushes until ACTIVE."""
        try:
            while await self._run_rollover_step():
                pass
            self._finish_rollover_to_active()
        except Exception as err:  # pylint: disable=broad-exception-caught
            await self._fail_rollover_unexpected(err)
        finally:
            self._emit_rolling_buffer_drops()
            self._rollover_state.task = None
            await _cancel_tasks((self._rollover_state.flush_task,))
            self._rollover_state.flush_task = None

    async def _fail_rollover_unexpected(self, err: Exception) -> None:
        """Logs a rollover-task bug and ends the call instead of ROLLING."""
        logger.error(
            "Rollover task failed",
            extra=self.log_extra(
                "rollover_task_error", {"exc_type": type(err).__name__}
            ),
        )
        self._emit_rolling_buffer_drops()
        await self._fail_mid_call(_unexpected_stream_end_error(None))

    def _cancel_rollover_nowait(self) -> None:
        """Cancels rollover and flush tasks unawaited; clears caller audio."""
        self._rollover_state.pending = None
        current = asyncio.current_task()
        for task in (
            self._rollover_state.flush_task,
            self._rollover_state.task,
        ):
            if task is not None and task is not current:
                task.cancel()
        self._clear_rolling_buffer()

    def _finish_rollover_to_active(self) -> None:
        """Logs rolling buffer drops and returns ROLLING state to ACTIVE."""
        if self._state is not CallState.ROLLING:
            return
        if self._is_end_pending():
            self._clear_rolling_buffer()
        self._emit_rolling_buffer_drops()
        self._rollover_state.active_since_enter = False
        self.transition_state(CallState.ACTIVE)

    async def _run_rollover_step(self) -> bool:
        """Runs one rollover or flush step; returns True if more work waits."""
        pending = self._rollover_state.pending
        if pending is not None:
            self._rollover_state.pending = None
            return await self._execute_pending_rollover(pending)
        if not await self._run_cancellable_flush():
            return self._rollover_state.pending is not None
        return (
            self._rollover_state.pending is not None
            or not self._rolling_buffer.is_empty
        )

    async def _execute_pending_rollover(self, outcome: base.Outcome) -> bool:
        """Re-checks veto and executes one serialized `backend.rollover()`."""
        decision = self._check_rollover_veto(outcome)
        if decision is RolloverDecision.END_AT_LIMIT:
            await self._on_duration_limit()
            return False
        if decision is RolloverDecision.IGNORE:
            return not self._is_end_pending()
        return await self._call_backend_rollover()

    async def _call_backend_rollover(self) -> bool:
        """Awaits `backend.rollover()`, routing open errors to teardown.

        Contract: cancelling `backend.rollover()` must abort any half-open
        replacement transport before unwinding so an end while ROLLING aborts
        the replacement socket first.
        """
        try:
            await self._backend.rollover()
        except base.BackendOpenError as err:
            self._emit_rolling_buffer_drops()
            await self._fail_mid_call(_open_error_to_fatal(err))
            return False
        return True

    async def _run_cancellable_flush(self) -> bool:
        """Flushes rolling buffer in a subtask cancellable on retry."""
        self._rollover_state.flush_cancelled_for_retry = False
        self._rollover_state.flush_task = asyncio.create_task(
            self._flush_rolling_buffer()
        )
        try:
            await self._rollover_state.flush_task
        except asyncio.CancelledError:
            return await self._handle_flush_cancelled()
        except base.BackendSendError:
            await self._fail_flush_send_error()
            return False
        finally:
            self._reset_flush_state()
        return True

    async def _fail_flush_send_error(self) -> None:
        """Logs rolling drops and ends call on mid-flush `BackendSendError`."""
        self._emit_rolling_buffer_drops()
        await self._fail_mid_call(_unexpected_stream_end_error(None))

    def _reset_flush_state(self) -> None:
        """Clears active flush task handle and retry-cancel flag."""
        self._rollover_state.flush_task = None
        self._rollover_state.flush_cancelled_for_retry = False

    async def _handle_flush_cancelled(self) -> bool:
        """Distinguishes mid-flush retry cancellation from external cancel."""
        current = asyncio.current_task()
        self_cancelled = current is not None and current.cancelling() > 0
        if (
            self._rollover_state.flush_cancelled_for_retry
            and not self_cancelled
        ):
            return False
        await _cancel_tasks((self._rollover_state.flush_task,))
        raise asyncio.CancelledError

    async def _flush_rolling_buffer(self) -> None:
        """Flushes buffered input at up to 2x real time, preserving tail."""
        config = audio_lib.ReplayConfig(
            clock=self._clock.now, sleep=self._clock.sleep
        )
        await audio_lib.pace_replay(
            iter(self._rolling_buffer.pop_next_chunk, None),
            self._backend.send_audio,
            self._backend.send_dtmf,
            config=config,
        )

    def _emit_rolling_buffer_drops(self) -> None:
        """Logs `input_buffer_dropped` once if the rolling buffer dropped."""
        if not self._rollover_state.active_since_enter:
            return
        dropped = self._rolling_buffer.take_dropped_bytes()
        if dropped > 0:
            self._log_input_buffer_dropped("rolling", dropped)

    def _clear_rolling_buffer(self) -> None:
        """Logs pending rolling drops and clears caller audio from memory."""
        if not self._rollover_state.active_since_enter:
            return
        self._emit_rolling_buffer_drops()
        self._rolling_buffer.clear()
        self._rollover_state.active_since_enter = False

    def _log_input_buffer_dropped(
        self, buffer_name: str, dropped_bytes: int
    ) -> None:
        """Emits `input_buffer_dropped` warning once per dropping buffer."""
        logger.warning(
            "Dropped oldest caller audio from input buffer",
            extra=self.log_extra(
                "input_buffer_dropped",
                {"buffer": buffer_name, "dropped_bytes": dropped_bytes},
            ),
        )

    _V2_EVENT_HANDLERS: Mapping[
        type[Any],
        Callable[["CallSession", Any], Coroutine[Any, Any, bool]],
    ] = {
        base.BargeIn: _handle_barge_in_v2,
        base.AudioOut: _handle_audio_out_v2,
        base.TurnComplete: _handle_turn_complete_v2,
        base.EndOfInteraction: _handle_end_of_interaction_v2,
        base.StreamEnded: _handle_stream_ended_v2,
        base.BackendError: _handle_backend_error,
    }

    async def _finish_agent_end(self) -> None:
        """Agent-ends teardown: cancel rollover, drain, disconnect, finish."""
        if self._is_v2():
            await self._finish_agent_end_v2()
            return
        logger.info(
            "CES endSession: draining final audio before disconnect",
            extra=self.log_extra("ces_endsession_wait_audio"),
        )
        await self._pacer.drain_and_wait(PLAYBACK_DRAIN_CAP_S)
        await self._genesys.send_disconnect(
            "completed",
            info="Session has ended successfully in CES",
            output_variables=self._final_params,
        )
        await self.close()

    async def _handle_event(self, event: base.BackendEvent | None) -> bool:
        """Applies one backend event.

        Args:
          event: The event, or None for messages that need no action.

        Returns:
          Whether the listen loop should continue.
        """
        if isinstance(event, base.BargeIn):
            self._pacer.clear_for_barge_in()
            if not self._genesys.disconnect_initiated:
                await self._genesys.send_barge_in()
        elif isinstance(event, base.AudioOut):
            self._pacer.enqueue(event.audio)
        elif isinstance(event, base.EndOfInteraction):
            self._on_end_of_interaction(event)
            # Once the agent has ended the session nothing else is needed
            # from the backend, unless a hang-up teardown is already waiting
            # on it.
            return self._genesys.disconnect_initiated
        elif isinstance(event, base.Rollover):
            self._rollover_task = asyncio.create_task(self._rollover())
        elif isinstance(event, base.StreamEnded):
            await self._on_stream_ended(event)
            self.backend_data_received.set()
            return False
        elif isinstance(event, base.BackendError):
            health.health_checker.record_ces_event(0.0, is_error=True)
            if not self._genesys.disconnect_initiated:
                await self._genesys.send_disconnect("error", info=event.message)
            self.backend_data_received.set()
            return False
        return True

    def _on_end_of_interaction(self, event: base.EndOfInteraction) -> None:
        self.endsession_received = True
        if not self._genesys.disconnect_initiated:
            self._final_params = dict(event.output_variables)
        self.backend_data_received.set()

    async def _on_stream_ended(self, event: base.StreamEnded) -> None:
        data = {"code": event.code, "reason": event.reason, "exc": event.detail}
        if self._genesys.disconnect_initiated or self.endsession_received:
            logger.info(
                "CES WS connection closed cleanly",
                extra=self.log_extra("ces_connection_closed", data),
            )
            return
        # The stream ended while the call was still active, so Genesys must
        # be told; otherwise the caller hears silence until they hang up.
        logger.warning(
            "CES WS connection closed unexpectedly",
            extra=self.log_extra(
                "ces_connection_closed", {**data, "clean_code": event.clean}
            ),
        )
        health.health_checker.record_ces_event(0.0, is_error=True)
        if event.sys_error:
            # The graceful Architect error path: `completed` plus SYS_ERROR.
            await self._genesys.send_disconnect(
                "completed", output_variables={"SYS_ERROR": event.sys_error}
            )
        else:
            await self._genesys.send_disconnect(
                "error", info=f"CES WS Closed: {event.code}"
            )

    async def _rollover(self) -> None:
        """Moves the call to a new backend stream after a GoAway."""
        logger.info(
            "Starting goAway reconnect and rehydrate",
            extra=self.log_extra("ces_reconnect_start"),
        )
        self._reconnecting = True
        self._generation += 1
        await asyncio.sleep(_ROLLOVER_DRAIN_S)  # Let trailing output arrive.
        try:
            await self._backend.close()
        except Exception as err:  # pylint: disable=broad-exception-caught
            logger.warning(
                "Error closing dying CES socket: %s",
                err,
                extra=self.log_extra("ces_reconnect_close_error"),
            )
        await _cancel_and_wait(self._listen_task)
        await self._pacer.cancel_task()
        self.endsession_received = False
        if not await self._open_backend(_REHYDRATION_PAYLOAD):
            logger.error(
                "Failed to re-establish CES connection during rehydration",
                extra=self.log_extra("ces_reconnect_fail"),
            )
            await self._genesys.send_disconnect(
                "error", info="CES Reconnection Failed"
            )
            return
        self._listen_task = asyncio.create_task(self._listen())
        self._pacer.start()
        self._reconnecting = False
        flushed = await self._flush_inbound()
        logger.info(
            "Reconnected and flushed %s audio chunks",
            flushed,
            extra=self.log_extra("ces_reconnect_success"),
        )

    async def _flush_inbound(self) -> int:
        flushed = 0
        while not self._inbound.empty():
            chunk = self._inbound.get_nowait()
            try:
                await self._backend.send_audio(chunk)
            except base.BackendSendError:
                break  # Already logged by the backend.
            flushed += 1
        return flushed

    def on_playback_completed(self) -> None:
        """Records Genesys `playback_completed`; idempotent, no state change."""
        self._pacer.on_playback_completed()

    async def stop_audio(self) -> None:
        """Stops outbound agent audio before `closed`; idempotent, no errors."""
        await self._pacer.stop()

    def pause(self) -> None:
        """Starts 20 ms silence keepalive while active; idempotent.

        Contract: inputs none; outputs None; allowed paths no state change
        (no-op in ENDING/HANGING_UP/CLOSED); effects spawns silence loop;
        idempotent; errors none.
        """
        if self._state in _TERMINAL_OR_ENDING_STATES:
            return
        if self._silence_task is None or self._silence_task.done():
            self._silence_task = asyncio.create_task(self._send_silence())

    async def resume(self) -> None:
        """Cancels silence keepalive; idempotent, no state change, no errors."""
        await _cancel_tasks((self._silence_task,))
        self._silence_task = None

    async def _send_silence(self) -> None:
        loop = asyncio.get_running_loop()
        started = loop.time()
        frames = 0
        while True:
            await self.send_audio(SILENCE_FRAME)
            frames += 1
            # Anchor to the start time so the pace doesn't drift.
            delay_s = started + frames * SILENCE_FRAME_S - loop.time()
            await asyncio.sleep(max(0.0, delay_s))

    async def _on_duration_limit(self) -> None:
        """Handles 3,540 s duration cap with clean `CALL_DURATION_LIMIT` end."""
        if not self._claim_ending("duration_limit"):
            return
        await self._cancel_tasks_for_ending()
        if not await self._drain_for_ending():
            return
        sys_error = await self._disconnect_duration_limit_if_open()
        await self._complete_ending(
            CallEndRecord(cause="duration_limit", sys_error=sys_error),
            "duration_limit_finish",
        )

    async def _disconnect_duration_limit_if_open(self) -> str | None:
        """Sends `CALL_DURATION_LIMIT` disconnect unless caller closed."""
        if self._teardown.genesys_closed.is_set():
            return None
        await self._send_completed_disconnect(
            {"SYS_ERROR": base.SYS_ERROR_CALL_DURATION_LIMIT}
        )
        return base.SYS_ERROR_CALL_DURATION_LIMIT

    async def _cancel_tasks_for_hangup(self) -> None:
        """Cancels setup, rollover, duration, silence, and listener tasks."""
        await self._cancel_active_rollover_for_end()
        await _cancel_tasks(
            (
                self._teardown.setup_task,
                self._teardown.duration_task,
                self._silence_task,
                self._listen_task,
            )
        )

    async def _submit_detached_teardown(
        self, coro: Coroutine[Any, Any, None], *, name: str
    ) -> None:
        """Submits teardown to tracker, falling back to `abort()` at cap."""
        tracker = self._detached_tasks
        if tracker is not None and tracker.try_submit(coro, name=name):
            return
        coro.close()
        cap = (
            tracker.cap
            if tracker is not None
            else detached_tasks_lib.DEFAULT_DETACHED_TASK_CAP
        )
        self._log_detached_task_dropped(cap)
        await self._backend.abort()

    def _log_detached_task_dropped(self, cap: int) -> None:
        """Emits `detached_task_dropped` WARNING when tracker cap is full."""
        logger.warning(
            "Detached task cap reached; falling back to backend abort.",
            extra=self.log_extra("detached_task_dropped", {"cap": cap}),
        )

    async def _send_closed_if_requested(self, send_closed: bool) -> None:
        """Acknowledges caller `close` frame when not an abrupt socket drop."""
        if send_closed:
            await self._genesys.send_closed()

    async def _run_hangup_backend_teardown(self) -> None:
        """Sends disconnect event and finishes backend in a detached task."""
        event_name = settings.settings.disconnect_event_name
        aborted = False
        try:
            await self._backend.send_event(event_name)
        except asyncio.CancelledError:
            aborted = True
            await self._backend.abort()
            raise
        except (
            base.BackendSendError,
            OSError,
            TimeoutError,
            RuntimeError,
            ValueError,
        ) as err:
            logger.error(
                "Failed to send disconnect event during hangup teardown.",
                extra=self.log_extra(
                    "detached_task_error",
                    {
                        "task_name": "hangup_finish",
                        "exc_type": type(err).__name__,
                    },
                ),
            )
        finally:
            if not aborted:
                await self._backend.finish()

    async def hangup(self, *, send_closed: bool = True) -> None:
        """Ends call on caller close/drop; idempotent, preserves ENDING.

        Contract: inputs `send_closed`; outputs None; allowed paths
        `OPENING|ACTIVE|ROLLING -> HANGING_UP -> CLOSED` (or preserves
        `ENDING`); effects stops pacer, optional `closed`, unregisters,
        single `call_end` (`caller_close`|`genesys_drop`), and `abort()`
        (from OPENING or tracker cap) or detached `send_event`+`finish()`;
        idempotent; errors none.
        """
        if self._is_v2():
            await self._hangup_v2(send_closed)
            return
        logger.info(
            "Signalling CES and waiting up to %ss for session to end...",
            HANGUP_WRAPUP_TIMEOUT_S,
            extra=self.log_extra("genesys_recv_close_start"),
        )
        if self._backend.is_connected() and not self.endsession_received:
            await self._signal_disconnect_and_wait()
        else:
            logger.warning(
                "CES WS not connected, cannot send disconnect event",
                extra=self.log_extra("genesys_ces_event_skip"),
            )
        logger.info(
            "Forcefully closing CES WS as per teardown protocol.",
            extra=self.log_extra("genesys_close_cesHandler_force"),
        )
        await self.close()

    async def _hangup_v2(self, send_closed: bool) -> None:
        """Atomically claims HANGING_UP, stops audio, and schedules teardown."""
        send_ack, was_opening, won_hangup = self._claim_hangup(send_closed)
        if not won_hangup:
            await self._ack_hangup(send_ack)
            return
        cause = "caller_close" if send_closed else "genesys_drop"
        # The call closes even if this task is cancelled meanwhile.
        try:
            await self._ack_hangup(send_ack)
            await self._cancel_tasks_for_hangup()
        finally:
            await self._finish_hangup(cause, was_opening=was_opening)

    async def _ack_hangup(self, send_ack: bool) -> None:
        """Stops outbound audio, then acknowledges the caller's `close`."""
        await self.stop_audio()
        if send_ack:
            await self._send_closed_if_requested(send_ack)

    def _claim_hangup(self, send_closed: bool) -> tuple[bool, bool, bool]:
        """Marks Genesys closed and atomically claims HANGING_UP ownership."""
        send_ack = send_closed and not self._teardown.genesys_closed.is_set()
        self._teardown.genesys_closed.set()
        was_opening = self._state is CallState.OPENING
        won_hangup = self.transition_state(CallState.HANGING_UP)
        return send_ack, was_opening, won_hangup

    async def _finish_hangup(self, cause: str, *, was_opening: bool) -> None:
        """Closes hangup state, emits `call_end`, and aborts or finishes."""
        self._cancel_rollover_nowait()
        record = CallEndRecord(cause=cause)
        if was_opening:
            await self._finalize_aborted_call(record)
            return
        self._close_call(record)
        await self._submit_detached_teardown(
            self._run_hangup_backend_teardown(), name="hangup_finish"
        )

    async def _signal_disconnect_and_wait(self) -> None:
        event_name = settings.settings.disconnect_event_name
        logger.info(
            "Sending '%s' event and clientHalfClose to CES",
            event_name,
            extra=self.log_extra("genesys_send_ces_event"),
        )
        try:
            await self._backend.send_event(event_name)
            await self._backend.send_half_close()
            await asyncio.wait_for(
                self.backend_data_received.wait(),
                timeout=HANGUP_WRAPUP_TIMEOUT_S,
            )
            await asyncio.sleep(_HANGUP_SETTLE_S)
            logger.info(
                "CES finished processing disconnect event.",
                extra=self.log_extra("genesys_close_ces_complete"),
            )
        except asyncio.TimeoutError:
            logger.warning(
                "Timeout waiting for CES to process event after %ss."
                " Proceeding with close.",
                HANGUP_WRAPUP_TIMEOUT_S,
                extra=self.log_extra("genesys_close_timeout"),
            )
        except Exception as err:  # pylint: disable=broad-exception-caught
            logger.error(
                "Error waiting for CES event: %s",
                err,
                exc_info=True,
                extra=self.log_extra("genesys_close_error"),
            )

    async def _on_pacer_error(self, info: str) -> None:
        """Routes v2 pacer errors to fatal teardown; legacy sends raw info."""
        if self._is_v2():
            await self._fail_mid_call(_unexpected_stream_end_error(None))
            return
        if not self._genesys.disconnect_initiated:
            await self._genesys.send_disconnect("error", info=info)

    async def shutdown_for_instance_stop(self) -> None:
        """Drains call with `INSTANCE_SHUTDOWN`, logs `call_end`, and aborts.

        Contract: inputs none; outputs None; allowed paths `OPENING|ACTIVE|
        ROLLING -> ENDING -> CLOSED` or preempts drainable `ENDING`
        (`agent_end` or `duration_limit`) before `disconnect` (skips
        `backend_error`, `HANGING_UP`, `CLOSED`, post-`disconnect`, or
        post-close); effects bounded `INSTANCE_SHUTDOWN` disconnect, <= 1 s
        clock wait, and in `finally:` (even on cancellation at the per-call
        drain cap) closes state, unregisters, emits single
        `call_end(instance_shutdown)`, and runs `backend.abort()` bounded by
        `SHUTDOWN_ABORT_TIMEOUT_S`; idempotent; errors `CancelledError` or
        `NotImplementedError` on stubs.
        """
        if not self._begin_shutdown():
            return
        sys_error: str | None = None
        try:
            await self._cancel_tasks_for_shutdown()
            sys_error = await self._disconnect_shutdown_if_open()
            if sys_error is not None:
                await _wait_event_with_clock(
                    self._teardown.genesys_closed,
                    SHUTDOWN_CLOSE_WAIT_S,
                    self._clock,
                )
        finally:
            await self._finalize_shutdown_call(sys_error)

    async def _disconnect_shutdown_if_open(self) -> str | None:
        """Sends bounded `INSTANCE_SHUTDOWN` disconnect unless caller closed."""
        if self._teardown.genesys_closed.is_set():
            return None
        won = await _await_within_clock(
            self._send_instance_shutdown_if_owed(),
            SHUTDOWN_DISCONNECT_SEND_TIMEOUT_S,
            self._clock,
        )
        # A send that returned early or swallowed a drop doesn't count.
        sent = won and self._teardown.shutdown_disconnect_sent
        return base.SYS_ERROR_INSTANCE_SHUTDOWN if sent else None

    async def _finalize_shutdown_call(self, sys_error: str | None) -> None:
        """Closes shutdown call, emits `call_end`, and bounds `abort()`."""
        self._cancel_rollover_nowait()
        self._close_call(
            CallEndRecord(cause="instance_shutdown", sys_error=sys_error)
        )
        await _await_within_clock(
            self._backend.abort(), SHUTDOWN_ABORT_TIMEOUT_S, self._clock
        )

    def _is_preemptible_ending(self) -> bool:
        """Returns True when an `ENDING` call is still draining pre-close."""
        return (
            self._teardown.ending_cause in _DRAINABLE_ENDING_CAUSES
            and not self._teardown.ending_drain_done
        )

    def _is_owed_shutdown_disconnect(self) -> bool:
        """Returns whether this call still owes `INSTANCE_SHUTDOWN`."""
        if self._state in (CallState.HANGING_UP, CallState.CLOSED):
            return False
        if (
            self._state is CallState.ENDING
            and not self._is_preemptible_ending()
        ):
            return False
        return (
            not self._genesys.disconnect_initiated
            and not self._teardown.genesys_closed.is_set()
        )

    def _begin_shutdown(self) -> bool:
        """Atomically claims shutdown ownership; False if not owed."""
        if (
            self._teardown.shutdown_started
            or not self._is_owed_shutdown_disconnect()
        ):
            return False
        self._teardown.shutdown_started = True
        if self._state is CallState.ENDING:
            self._teardown.shutdown_preempted = True
            self._teardown.ending_cause = "instance_shutdown"
            return True
        return self._claim_ending("instance_shutdown")

    async def _cancel_tasks_for_shutdown(self) -> None:
        """Cancels setup, drain, rollover, timer, listen, and silence tasks."""
        self._rollover_state.pending = None
        await self._pacer.stop()
        await _cancel_tasks_within_clock(
            (
                self._teardown.setup_task,
                self._teardown.drain_task,
                self._rollover_state.flush_task,
                self._rollover_state.task,
                self._teardown.duration_task,
                self._listen_task,
                self._silence_task,
            ),
            SHUTDOWN_TASK_UNWIND_S,
            self._clock,
        )
        self._clear_rolling_buffer()

    async def _send_instance_shutdown_if_owed(self) -> None:
        """Sends the owed shutdown `disconnect`; flags it once written."""
        sent = await self._genesys.send_disconnect(
            "completed",
            output_variables={"SYS_ERROR": base.SYS_ERROR_INSTANCE_SHUTDOWN},
        )
        if sent:
            self._teardown.shutdown_disconnect_sent = True

    async def close(self) -> None:
        """Stops audio, cancels tasks and closes the backend; idempotent."""
        if self._closed:
            return
        self._closed = True
        await self._pacer.stop()
        self._clear_inbound()
        current_task = asyncio.current_task()
        for task in (
            self._listen_task,
            self._rollover_task,
            self._silence_task,
        ):
            if task is not current_task:
                await _cancel_and_wait(task)
        await self._backend.close()

    def _clear_inbound(self) -> None:
        cleared = 0
        while not self._inbound.empty():
            self._inbound.get_nowait()
            cleared += 1
        if cleared:
            logger.info(
                "Audio INBOUND queue cleared: discarded %s chunks",
                cleared,
                extra=self.log_extra(
                    "ces_inbound_queue_clear", {"cleared_count": cleared}
                ),
            )
        else:
            logger.info(
                "Audio INBOUND queue is empty",
                extra=self.log_extra("ces_inbound_queue_clear"),
            )


async def _cancel_and_wait(task: asyncio.Task[None] | None) -> None:
    """Cancels a task and waits for it, ignoring its cancellation."""
    if task is None or task.done():
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


def _consume_discarded_task(task: asyncio.Task[Any]) -> None:
    """Retrieves discarded task exception; propagates `NotImplementedError`."""
    if not task.done() or task.cancelled():
        return
    exc = task.exception()
    if isinstance(exc, NotImplementedError):
        raise exc


def _reraise_timer_error(timer: asyncio.Task[Any]) -> None:
    """Re-raises an unexpected non-cancellation error from a clock timer."""
    if timer.done() and not timer.cancelled():
        timer.result()


async def _cleanup_clock_tasks(
    tasks: tuple[asyncio.Task[Any], ...], *, discard_first: bool
) -> None:
    """Cancels clock-race tasks and drains a discarded work task."""
    if tasks[0].done() and not tasks[0].cancelled():
        tasks[0].exception()
    await _cancel_tasks(tasks)
    if discard_first:
        _consume_discarded_task(tasks[0])


def _resolve_clock_race(
    work: asyncio.Task[None], timer: asyncio.Task[None], *, work_won: bool
) -> bool:
    """Returns True (raising work's error) if work won, else checks timer."""
    if work_won:
        work.result()
        return True
    _reraise_timer_error(timer)
    return False


async def _await_within_clock(
    coro: Coroutine[Any, Any, None], timeout_s: float, clock: base.Clock
) -> bool:
    """Runs `coro` up to `timeout_s` on `clock`; returns False on timeout."""
    work = asyncio.create_task(coro)
    timer = asyncio.create_task(clock.sleep(timeout_s))
    work_won = False
    try:
        done, _ = await asyncio.wait(
            (work, timer), return_when=asyncio.FIRST_COMPLETED
        )
        work_won = work in done
    finally:
        await _cleanup_clock_tasks((work, timer), discard_first=not work_won)
    return _resolve_clock_race(work, timer, work_won=work_won)


async def _wait_event_with_clock(
    event: asyncio.Event, timeout_s: float, clock: base.Clock
) -> bool:
    """Waits for `event` up to `timeout_s` on `clock`; returns whether set."""
    if event.is_set() or timeout_s <= 0.0:
        return event.is_set()
    waiter = asyncio.create_task(event.wait())
    timer = asyncio.create_task(clock.sleep(timeout_s))
    try:
        await asyncio.wait((waiter, timer), return_when=asyncio.FIRST_COMPLETED)
    finally:
        await _cancel_tasks((waiter, timer))
        _reraise_timer_error(timer)
    return event.is_set()


async def _cancel_tasks_within_clock(
    tasks: tuple[asyncio.Task[Any] | None, ...],
    timeout_s: float,
    clock: base.Clock,
) -> None:
    """Cancels live non-current `tasks`; awaits their exit up to `timeout_s`."""
    current = asyncio.current_task()
    live = [t for t in tasks if t is not None and t is not current]
    live = [t for t in live if not t.done()]
    for task in live:
        task.cancel()
    if live:
        await _await_within_clock(asyncio.wait(live), timeout_s, clock)
    for task in live:
        _consume_discarded_task(task)


async def _cancel_tasks(tasks: tuple[asyncio.Task[Any] | None, ...]) -> None:
    """Cancels live non-current tasks in `tasks` and awaits their exit."""
    current = asyncio.current_task()
    live = [
        task
        for task in tasks
        if task is not None and task is not current and not task.done()
    ]
    if not live:
        return
    for task in live:
        task.cancel()
    await asyncio.wait(live)
    for task in live:
        _consume_discarded_task(task)
