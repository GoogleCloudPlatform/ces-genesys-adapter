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

"""CES BidiRunSession over WebSocket (`ces` connectivity mode)."""

import asyncio
import base64
import binascii
from collections.abc import Awaitable, Callable, Coroutine, Mapping
import dataclasses
import enum
import json
import logging
import random
from typing import Any, Protocol, TypeVar
from urllib import parse as urllib_parse

import websockets
from websockets import protocol

from src import audio as audio_lib
from src import auth
from src import redaction
from src.backends import base

logger = logging.getLogger(__name__)

_T = TypeVar("_T")

CES_WS_BASE_URL = (
    "wss://ces.googleapis.com/ws/google.cloud.ces.v1.SessionService/"
    "BidiRunSession/locations/"
)
_MAX_MESSAGE_BYTES = 4 * 1024 * 1024  # Avoids message-size errors.
_OPEN_TIMEOUT_S = 30  # Survives bursts of network delay.
_CLEAN_CLOSE_CODES = (1000, 1001)
# WebSocket close code when no close frame was received.
_ABNORMAL_CLOSE_CODE = 1006
_DEPLOYMENT_PATH_SEGMENTS = 8
_MAX_RESOURCE_PATH_LEN = 512
_RETRYABLE_1011_TOKENS = ("exhausted", "unavailable", "deadline")
_VALID_ROLLOVER_OUTCOMES = frozenset(
    {"retrying", "confirmed", "failed", "exhausted", "cancelled"}
)
_VALID_ROLLOVER_CAUSES = frozenset({"goaway", "abrupt"})
_ALLOWED_CES_HOSTS = frozenset(
    {
        "ces.googleapis.com",
        "ces.us.rep.googleapis.com",
        "ces.eu.rep.googleapis.com",
    }
)
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

RECEIVE_QUEUE_MAXSIZE = 256
CLOSE_TIMEOUT_S = 1.0
KEEPALIVE_INTERVAL_S = 20.0
KEEPALIVE_TIMEOUT_S = 20.0
SETUP_ATTEMPT_TIMEOUT_S = 1.0
ROLLOVER_MAX_ATTEMPTS = 4
ROLLOVER_BUDGET_S = 5.0
ROLLOVER_BACKOFF_CAPS_S = (0.25, 0.5, 1.0)
CONFIRM_QUIET_WINDOW_S = 2.0
ABRUPT_RESUME_BUDGET = 1
FINISH_DRAIN_TIMEOUT_S = 5.0


class CesTransport(Protocol):
    """Minimal WebSocket transport interface used by `CesWebSocketBackend`."""

    state: protocol.State

    async def send(self, message: str | bytes) -> None:
        """Sends one outbound WebSocket frame."""

    async def recv(self) -> str | bytes:
        """Receives the next inbound WebSocket frame."""

    async def close(self) -> None:
        """Closes the WebSocket connection."""


class WebSocketConnect(Protocol):
    """Factory protocol matching `websockets.connect`."""

    def __call__(self, uri: str, **kwargs: Any) -> Awaitable[CesTransport]:
        """Connects to `uri` and returns an open `CesTransport`."""


class AuthClient(Protocol):
    """Credential provider protocol for CES bearer token and project ID."""

    async def get_project_id(self) -> str:
        """Returns the GCP project ID for `X-Goog-User-Project`."""

    async def get_token(self) -> str:
        """Returns a fresh bearer token for CES authentication."""


@dataclasses.dataclass(frozen=True)
class CesBackendDeps:
    """Injected runtime collaborators for `CesWebSocketBackend`."""

    connect: WebSocketConnect | None = None
    auth_client: AuthClient | None = None
    clock: base.Clock = dataclasses.field(default_factory=base.SystemClock)
    jitter: Callable[[float], float] | None = None


@dataclasses.dataclass(frozen=True)
class RolloverLogRecord:
    """Structured fields for one `ces_goaway_rollover` attempt log event.

    Invariants:
      - `outcome` in `{retrying, confirmed, failed, exhausted, cancelled}`.
      - `cause` in `{goaway, abrupt}`; `status` is non-empty.
      - `attempt >= 1`, `duration_ms >= 0`, `gap_ms` is None unless confirmed
        (and `>= 0` when set).
    """

    outcome: str
    status: str
    cause: str
    attempt: int
    duration_ms: int
    gap_ms: int | None = None

    def __post_init__(self) -> None:
        """Enforces schema and numeric invariants; raises `ValueError`."""
        _check_rollover_enums(self)
        _check_rollover_numbers(self)


def _check_rollover_enums(record: RolloverLogRecord) -> None:
    """Validates `outcome`, `cause`, and non-empty `status`."""
    if record.outcome not in _VALID_ROLLOVER_OUTCOMES:
        raise ValueError(f"Invalid rollover outcome: {record.outcome!r}")
    if record.cause not in _VALID_ROLLOVER_CAUSES:
        raise ValueError(f"Invalid rollover cause: {record.cause!r}")
    if not record.status:
        raise ValueError("Rollover status must be non-empty")


def _check_rollover_numbers(record: RolloverLogRecord) -> None:
    """Validates `attempt`, `duration_ms`, and `gap_ms` bounds."""
    if record.attempt < 1 or record.duration_ms < 0:
        raise ValueError("Invalid attempt or duration_ms")
    if record.gap_ms is not None and record.outcome != "confirmed":
        raise ValueError("gap_ms is allowed only when outcome is confirmed")
    if record.gap_ms is not None and record.gap_ms < 0:
        raise ValueError("gap_ms must be non-negative")


class _SocketRole(enum.Enum):
    """Lifecycle role of one CES WebSocket slot."""

    FIRST = "first"
    REPLACEMENT = "replacement"


@dataclasses.dataclass(frozen=True)
class _CloseInfo:
    """Observed WebSocket close code, reason, and non-close fatal flag."""

    code: int
    reason: str
    fatal: bool = False


@dataclasses.dataclass(frozen=True)
class _RolloverFailure:
    """Classified failure metadata carried across serialized rollover steps."""

    code: str | None
    sys_error: str | None
    is_availability_error: bool
    status: str
    caller_info: str = base.INFO_SESSION_ENDED_UNEXPECTEDLY

    def to_open_error(self) -> base.BackendOpenError:
        """Converts to a terminal non-retryable `BackendOpenError`."""
        return base.BackendOpenError(
            self.caller_info,
            retryable=False,
            code=self.code,
            sys_error=self.sys_error,
            is_availability_error=self.is_availability_error,
        )

    def to_backend_error(self, outcome: base.Outcome) -> base.BackendError:
        """Converts to a `BackendError` carrying `outcome`."""
        return base.BackendError(
            code=self.code,
            sys_error=self.sys_error,
            is_availability_error=self.is_availability_error,
            caller_info=self.caller_info,
            outcome=outcome,
        )


class _AuthFetchError(Exception):
    """Boundary error distinguishing token lookup failures from connect I/O."""

    def __init__(self, *, is_timeout: bool) -> None:
        super().__init__("auth_timeout" if is_timeout else "auth_error")
        self.is_timeout = is_timeout


class _AttemptDeadlineError(TimeoutError):
    """Clock-driven timeout expiry for bounded setup, rollover, or teardown."""


class _ReplayClosedError(Exception):
    """Internal signal that a replacement socket closed during kept replay."""


@dataclasses.dataclass(frozen=True)
class _PreparedSession:
    """Validated CES inputs produced by `prepare()` before any network I/O.

    Invariants:
      - `agent_id`, `location`, and `session_name` are non-empty strings.
    """

    agent_id: str
    deployment_id: str | None
    location: str
    session_name: str
    variables: Mapping[str, Any]
    initial_message: Any | None

    def __post_init__(self) -> None:
        """Enforces non-empty identity fields; raises `ValueError`."""
        if not self.agent_id or not self.location or not self.session_name:
            raise ValueError("Prepared session fields must be non-empty")


@dataclasses.dataclass
class _SocketSlot:
    """One live CES WebSocket and its reader, quiet timer, and state.

    Invariants:
      - `confirmed` transitions `False -> True` once via `mark_confirmed()`,
        and never after `closed` or `retired`.
      - `retired` transitions `False -> True` once, suppressing queue writes.
    """

    socket: CesTransport
    role: _SocketRole
    confirmed: bool = False
    closed: bool = False
    retired: bool = False
    goaway_received: bool = False
    first_input_at: float | None = None
    reader_task: asyncio.Task[None] | None = None
    quiet_task: asyncio.Task[None] | None = None
    closed_event: asyncio.Event = dataclasses.field(
        default_factory=asyncio.Event
    )
    close_info: _CloseInfo | None = None

    def __post_init__(self) -> None:
        """Enforces `_SocketRole` type invariant; raises `ValueError`."""
        if not isinstance(self.role, _SocketRole):
            raise ValueError(f"Invalid socket role: {self.role!r}")

    def mark_confirmed(self) -> bool:
        """Marks slot confirmed once; returns True only on transition."""
        if self.confirmed or self.closed or self.retired:
            return False
        self.confirmed = True
        return True

    def mark_closed(self, info: _CloseInfo) -> None:
        """Records observed close metadata and wakes close waiters."""
        self.closed = True
        self.close_info = info
        self.closed_event.set()

    def mark_retired(self) -> None:
        """Marks slot retired monotonically once, suppressing queue writes."""
        self.retired = True


@dataclasses.dataclass
class _RolloverState:
    """Attempt window and replay cursor spanning serialized rollover retries.

    Invariants:
      - `active` holds iff `started_at is not None`.
      - `0 <= attempt <= ROLLOVER_MAX_ATTEMPTS`; `cause` in `{goaway, abrupt}`.
      - `replayed_audio_bytes >= 0` and `replayed_dtmf_count >= 0`.
    """

    active: bool = False
    started_at: float | None = None
    attempt: int = 0
    cause: str = "goaway"
    last_failure: _RolloverFailure | None = None
    replaying: bool = False
    replayed_audio_bytes: int = 0
    replayed_dtmf_count: int = 0

    def __post_init__(self) -> None:
        """Enforces rollover state invariants at construction."""
        if self.active != (self.started_at is not None):
            raise ValueError("active must match started_at presence")
        if self.cause not in _VALID_ROLLOVER_CAUSES:
            raise ValueError(f"Invalid rollover cause: {self.cause!r}")
        if (
            not 0 <= self.attempt <= ROLLOVER_MAX_ATTEMPTS
            or self.replayed_audio_bytes < 0
            or self.replayed_dtmf_count < 0
        ):
            raise ValueError("Rollover counters out of bounds")

    def begin(self, started_at: float, cause: str) -> None:
        """Anchors a new 5 s rollover window; raises `ValueError` on cause."""
        if cause not in _VALID_ROLLOVER_CAUSES:
            raise ValueError(f"Invalid rollover cause: {cause!r}")
        self.active = True
        self.started_at = started_at
        self.attempt = 0
        self.cause = cause
        self.last_failure = None

    def next_attempt(self) -> int:
        """Increments and returns attempt count within rollover budget."""
        if not self.active or self.attempt >= ROLLOVER_MAX_ATTEMPTS:
            raise ValueError("Cannot advance rollover attempt past budget")
        self.attempt += 1
        return self.attempt

    def reset(self) -> None:
        """Clears rollover state after confirm, exhaustion, fail, or cancel."""
        self.active = False
        self.started_at = None
        self.attempt = 0
        self.cause = "goaway"
        self.last_failure = None
        self.end_replay()

    def begin_replay(self) -> None:
        """Starts tracking replayed prefix counts for mid-replay confirm."""
        self.replaying = True
        self.replayed_audio_bytes = 0
        self.replayed_dtmf_count = 0

    def end_replay(self) -> None:
        """Stops tracking replayed prefix counts."""
        self.replaying = False
        self.replayed_audio_bytes = 0
        self.replayed_dtmf_count = 0


@dataclasses.dataclass
class _LifecycleFlags:
    """Mutable per-backend lifecycle flags and abrupt-resume counter."""

    abrupt_resumes_used: int = 0
    v2_started: bool = False
    in_rollover_call: bool = False
    end_session_received: bool = False
    closing: bool = False


def _validate_ces_url(url: str) -> None:
    """Rejects non-allowlisted CES hosts or schemes before sending tokens."""
    parsed = urllib_parse.urlsplit(url)
    host = (parsed.hostname or "").lower()
    invalid_parts = bool(
        parsed.username or parsed.password or parsed.query or parsed.fragment
    )
    allowed = (host in _ALLOWED_CES_HOSTS and parsed.scheme == "wss") or (
        host in _LOOPBACK_HOSTS and parsed.scheme in ("ws", "wss")
    )
    if invalid_parts or not allowed:
        raise base.BackendOpenError(
            base.INFO_SETUP_FAILED, retryable=False, is_availability_error=False
        )


def _abort_transport(socket: Any) -> None:
    """Drops the underlying TCP transport immediately without close wait."""
    transport = getattr(socket, "transport", None)
    if transport is not None and hasattr(transport, "abort"):
        transport.abort()


async def _cancel_tasks(tasks: list[asyncio.Task[Any]]) -> None:
    """Cancels all live non-current tasks and awaits them without raising."""
    current = asyncio.current_task()
    live = [t for t in tasks if t is not current and not t.done()]
    for task in live:
        task.cancel()
    if live:
        await asyncio.gather(*live, return_exceptions=True)


async def _await_with_clock_timeout(
    coro: Coroutine[Any, Any, _T], timeout_s: float, clock: base.Clock
) -> _T:
    """Bounds `coro` by `timeout_s` on `clock`; raises deadline error."""
    if timeout_s <= 0:
        coro.close()
        raise _AttemptDeadlineError("Operation budget exhausted")
    work = asyncio.create_task(coro)
    timer = asyncio.create_task(clock.sleep(timeout_s))
    return await _race_work_and_timer(work, timer)


async def _race_work_and_timer(
    work: asyncio.Task[_T], timer: asyncio.Task[None]
) -> _T:
    """Returns `work`'s result or cancels both tasks on timeout or cancel."""
    try:
        done, _ = await asyncio.wait(
            {work, timer}, return_when=asyncio.FIRST_COMPLETED
        )
    except asyncio.CancelledError:
        await _cancel_tasks([work, timer])
        raise
    if work in done:
        await _cancel_tasks([timer])
        return work.result()
    await _cancel_tasks([work])
    raise _AttemptDeadlineError("Operation timed out")


def _is_slot_open(slot: _SocketSlot | None) -> bool:
    """Returns True when `slot` is active, unretired, and WebSocket OPEN."""
    return (
        slot is not None
        and not slot.closed
        and not slot.retired
        and slot.socket.state == protocol.State.OPEN
    )


def _extract_agent_variables(start: base.SessionStart) -> dict[str, Any]:
    """Filters non-underscore variables and attaches `adapterSessionId`."""
    raw = start.input_variables or start.variables
    filtered = {k: v for k, v in raw.items() if not k.startswith("_")}
    if start.adapter_session_id:
        filtered["adapterSessionId"] = start.adapter_session_id
    return filtered


def _close_code_from_error(
    err: websockets.exceptions.ConnectionClosed,
) -> tuple[int, str]:
    """Extracts `(code, reason)` from a `ConnectionClosed` exception."""
    frame = err.rcvd
    return (frame.code, frame.reason) if frame else (_ABNORMAL_CLOSE_CODE, "")


def is_retryable_rollover_close(code: int, reason: str) -> bool:
    """Returns True for 1006 or 1011 exhausted/unavailable/deadline closes.

    Contract: in=code, reason; out=bool; state=none; effects=none;
    idempotency=idempotent; errors=none.
    """
    if code == _ABNORMAL_CLOSE_CODE:
        return True
    if code != 1011:
        return False
    lower = reason.lower()
    return any(token in lower for token in _RETRYABLE_1011_TOKENS)


def close_sys_error(code: int, reason: str) -> str | None:
    """Maps an unexpected CES close to a `SYS_ERROR` output variable.

    Contract: in=code, reason; out=SYS_ERROR str|None; state=none;
    effects=none; idempotency=idempotent; errors=none.
    """
    if code == 1011 and "exhausted" in reason.lower():
        return base.SYS_ERROR_RESOURCE_EXHAUSTED
    if code == 1007:
        return base.SYS_ERROR_UNSUPPORTED_PAYLOAD
    return None


def _classify_unconfirmed_first_close(
    code: int, reason: str
) -> base.BackendError:
    """Maps a first-socket close before confirmation to a fatal error."""
    quota = code == 1011 and "exhausted" in reason.lower()
    return base.BackendError(
        code=str(code),
        sys_error=base.SYS_ERROR_RESOURCE_EXHAUSTED if quota else None,
        is_availability_error=not quota
        and code in (_ABNORMAL_CLOSE_CODE, 1011),
        caller_info=base.INFO_SETUP_FAILED,
        outcome=base.Outcome.FATAL,
    )


def _first_socket_close_to_open_error(
    err: websockets.exceptions.ConnectionClosed,
) -> base.BackendOpenError:
    """Maps a first-socket close during setup to non-retryable open error."""
    code, reason = _close_code_from_error(err)
    fatal = _classify_unconfirmed_first_close(code, reason)
    return base.BackendOpenError(
        fatal.caller_info,
        code=fatal.code,
        retryable=False,
        sys_error=fatal.sys_error,
        is_availability_error=fatal.is_availability_error,
    )


def _classify_confirmed_close(
    code: int, reason: str, *, can_resume: bool
) -> base.BackendError:
    """Maps an unexpected close on a confirmed socket to a backend error."""
    sys_err = close_sys_error(code, reason)
    if sys_err is not None:
        return base.BackendError(
            code=str(code),
            sys_error=sys_err,
            is_availability_error=False,
            caller_info=base.INFO_SESSION_ENDED_UNEXPECTEDLY,
            outcome=base.Outcome.FATAL,
        )
    is_abrupt = code == _ABNORMAL_CLOSE_CODE or (
        code == 1011 and "unavailable" in reason.lower()
    )
    outcome = (
        base.Outcome.RESTART_WARN
        if is_abrupt and can_resume
        else base.Outcome.FATAL
    )
    return base.BackendError(
        code=str(code),
        sys_error=None,
        is_availability_error=is_abrupt or code == 1011,
        caller_info=base.INFO_SESSION_ENDED_UNEXPECTEDLY,
        outcome=outcome,
    )


def _failure_from_close(code: int, reason: str) -> _RolloverFailure:
    """Builds rollover failure metadata for an unconfirmed replacement close."""
    sys_err = close_sys_error(code, reason)
    is_avail = code in (_ABNORMAL_CLOSE_CODE, 1011) and sys_err is None
    return _RolloverFailure(
        code=str(code),
        sys_error=sys_err,
        is_availability_error=is_avail,
        status=str(code),
    )


_INTERNAL_ROLLOVER_FAILURE = _RolloverFailure(
    code="INTERNAL",
    sys_error=None,
    is_availability_error=False,
    status="INTERNAL",
)


def _failure_from_open_error(err: base.BackendOpenError) -> _RolloverFailure:
    """Builds rollover failure metadata from a handshake `BackendOpenError`."""
    return _RolloverFailure(
        code=err.code,
        sys_error=err.sys_error,
        is_availability_error=err.is_availability_error,
        status=err.code or "auth_error",
    )


_TRANSIENT_OPEN_ERRORS: tuple[tuple[type[Exception], str], ...] = (
    (_AttemptDeadlineError, "DEADLINE_EXCEEDED"),
    (TimeoutError, "connect_timeout"),
    (OSError, "network_error"),
)
_GOAWAY_ERR = base.BackendError(outcome=base.Outcome.ROLLOVER)
_SIGNAL_SPECS: Mapping[str, tuple[str, base.BackendEvent]] = {
    "interruptionSignal": ("ces_recv_interruption", base.BargeIn()),
    "goAway": ("ces_recv_goaway", _GOAWAY_ERR),
}


def _open_err(
    code: str | None, *, retryable: bool, is_availability_error: bool
) -> base.BackendOpenError:
    """Builds a fixed-info `BackendOpenError` without a `sys_error`."""
    return base.BackendOpenError(
        base.INFO_SETUP_FAILED,
        retryable=retryable,
        code=code,
        is_availability_error=is_availability_error,
    )


def _classify_ws_open_error(err: Exception) -> base.BackendOpenError:
    """Maps WebSocket handshake HTTP status or close errors to open error."""
    if isinstance(err, websockets.exceptions.InvalidStatus):
        st = err.response.status_code
        is_429, is_5xx = st == 429, st >= 500
        return base.BackendOpenError(
            base.INFO_SETUP_FAILED,
            retryable=is_429 or is_5xx,
            code=f"http_{st}",
            sys_error=base.SYS_ERROR_RESOURCE_EXHAUSTED if is_429 else None,
            is_availability_error=is_5xx,
        )
    if isinstance(err, websockets.exceptions.ConnectionClosed):
        code, reason = _close_code_from_error(err)
        sys_err = close_sys_error(code, reason)
        avail = code in (_ABNORMAL_CLOSE_CODE, 1011) and sys_err is None
        return base.BackendOpenError(
            base.INFO_SETUP_FAILED,
            retryable=is_retryable_rollover_close(code, reason),
            code=str(code),
            sys_error=sys_err,
            is_availability_error=avail,
        )
    return _open_err(None, retryable=False, is_availability_error=False)


def _count_dtmf_digits(dtmf_payload: Any) -> int:
    """Counts agent DTMF digits without retaining or logging digit values."""
    if isinstance(dtmf_payload, Mapping):
        return _count_dtmf_digits(
            dtmf_payload.get("digits", dtmf_payload.get("digit"))
        )
    return (
        len(dtmf_payload) if isinstance(dtmf_payload, (str, list, tuple)) else 0
    )


def _sanitize_end_session_for_log(end: Mapping[str, Any]) -> dict[str, Any]:
    """Copies `endSession` without `metadata.params` output-variable values."""
    safe = {k: v for k, v in end.items() if k != "params"}
    meta = safe.get("metadata")
    if isinstance(meta, Mapping):
        safe["metadata"] = {k: v for k, v in meta.items() if k != "params"}
    return safe


def _extract_end_session(data: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """Returns top-level or nested `endSession` mapping, if present."""
    end = data.get("endSession")
    if end is None and isinstance(data.get("sessionOutput"), Mapping):
        end = data["sessionOutput"].get("endSession")
    return end if isinstance(end, Mapping) else None


def _build_ces_config(prepared: _PreparedSession) -> dict[str, Any]:
    """Builds CES BidiRunSession config without historicalContexts."""
    audio = {"audioEncoding": "MULAW", "sampleRateHertz": 8000}
    cfg: dict[str, Any] = {
        "session": prepared.session_name,
        "inputAudioConfig": dict(audio),
        "outputAudioConfig": dict(audio),
    }
    if prepared.deployment_id:
        cfg["deployment"] = prepared.deployment_id
    return {"config": cfg}


def is_transient_open_error(err: Exception) -> bool:
    """Returns whether a connect or setup failure is worth retrying.

    Transient: timeouts, network errors and HTTP 5xx during the handshake.
    Everything else (HTTP 4xx, protocol errors) fails fast.

    Args:
      err: The exception raised while opening the session.
    """
    if isinstance(err, websockets.exceptions.InvalidStatus):
        return err.response.status_code >= 500
    if isinstance(err, websockets.exceptions.ConnectionClosed):
        return False
    return isinstance(err, (TimeoutError, OSError))


def location_from_agent_id(agent_id: str) -> str | None:
    """Extracts the location from an agent resource name.

    Args:
      agent_id: `projects/PROJECT/locations/LOCATION/apps/APP_ID`.

    Returns:
      The location, or None if the name has no location segment.
    """
    parts = agent_id.split("/")
    try:
        return parts[parts.index("locations") + 1]
    except (ValueError, IndexError):
        return None


class CesWebSocketBackend:
    """CES `BidiRunSession` over a WebSocket carrying JSON messages."""

    mode = "ces"

    def __init__(
        self,
        log_extra: base.LogExtra,
        base_url: str = CES_WS_BASE_URL,
        *,
        deps: CesBackendDeps | None = None,
    ) -> None:
        """Initializes backend dependencies without network I/O (no errors)."""
        resolved = deps or CesBackendDeps()
        self._log_extra = log_extra
        self._base_url = base_url
        self._connect_fn = resolved.connect
        self._auth_client = resolved.auth_client
        self._clock = resolved.clock
        self._jitter = resolved.jitter
        self._websocket: Any = None
        # Every reader task, so abort() reaches one whose slot a close
        # handler has already detached.
        self._reader_tasks: set[asyncio.Task[None]] = set()
        self._init_session_state()

    def _init_session_state(self) -> None:
        """Initializes per-call mutable queues, slots, and flags."""
        self._session_name: str | None = None
        self._prepared: _PreparedSession | None = None
        self._receive_queue: asyncio.Queue[base.BackendEvent | None] = (
            asyncio.Queue(maxsize=RECEIVE_QUEUE_MAXSIZE)
        )
        self._active: _SocketSlot | None = None
        self._pending: _SocketSlot | None = None
        self._retire_tasks: dict[asyncio.Task[None], _SocketSlot] = {}
        # Sockets finish() has detached but not yet torn down; abort() and
        # finish()'s own `finally` abort whatever is still here.
        self._finishing: list[_SocketSlot] = []
        self._kept_input = audio_lib.OrderedInputBuffer()
        self._rollover = _RolloverState()
        self._flags = _LifecycleFlags()

    @property
    def agent_session_id(self) -> str | None:
        """The CES session name, once prepared or opened (read-only)."""
        return self._session_name

    @property
    def ces_session_id(self) -> str | None:
        """The CES session resource name, once prepared or opened."""
        return self._session_name

    def is_connected(self) -> bool:
        """Returns whether any managed CES transport is currently open.

        Contract: in=none; out=bool; state=read-only; effects=none;
        idempotency=idempotent; errors=none.
        """
        if _is_slot_open(self._pending) or _is_slot_open(self._active):
            return True
        return (
            self._active is None
            and self._pending is None
            and self._websocket is not None
            and self._websocket.state == protocol.State.OPEN
        )

    def prepare(self, start: base.SessionStart) -> None:
        """Validates and stores CES inputs synchronously before network I/O.

        Contract: in=SessionStart; out=None; state=_prepared, _session_name;
        effects=input_ignored/input_error logs; idempotency=idempotent;
        errors=BackendInputError.
        """
        self._warn_ignored_inputs(start.input_variables)
        deployment_id, agent_id = self._resolve_agent_ids(start)
        location = self._require_location(agent_id)
        session_name = f"{agent_id}/sessions/{start.session_id}"
        self._prepared = _PreparedSession(
            agent_id=agent_id,
            deployment_id=deployment_id,
            location=location,
            session_name=session_name,
            variables=_extract_agent_variables(start),
            initial_message=start.initial_message,
        )
        self._session_name = session_name

    def _warn_ignored_inputs(self, raw_vars: Mapping[str, Any]) -> None:
        """Logs `input_ignored` without echoing values for unused mode keys."""
        if "_conversation_profile_id" not in raw_vars:
            return
        logger.info(
            "Ignoring unused input variable for CES mode",
            extra=self._log_extra(
                "input_ignored",
                {
                    "field": "_conversation_profile_id",
                    "reason": "ignored_in_ces_mode",
                },
            ),
        )

    def _resolve_agent_ids(
        self, start: base.SessionStart
    ) -> tuple[str | None, str]:
        """Validates `_deployment_id` or `_agent_id`; raises input error."""
        raw = start.input_variables
        if "_deployment_id" in raw:
            return self._validate_deployment_id(raw["_deployment_id"])
        if "_agent_id" in raw:
            return None, self._validate_agent_id(raw["_agent_id"])
        if start.agent_id:
            return start.deployment_id, self._validate_agent_id(start.agent_id)
        self._raise_input_error(
            "_deployment_id",
            "missing_agent_or_deployment",
            base.INFO_MISSING_AGENT_OR_DEPLOYMENT,
        )
        raise AssertionError("unreachable")

    def _validate_deployment_id(self, value: Any) -> tuple[str, str]:
        """Validates `_deployment_id` type, length, and path structure."""
        valid = isinstance(value, str) and len(value) <= _MAX_RESOURCE_PATH_LEN
        parts = value.split("/") if valid else []
        if len(parts) != _DEPLOYMENT_PATH_SEGMENTS or parts[6] != "deployments":
            self._raise_input_error(
                "_deployment_id",
                "invalid_deployment_format",
                base.INFO_INVALID_DEPLOYMENT_FORMAT,
            )
        return value, "/".join(parts[:6])

    def _validate_agent_id(self, value: Any) -> str:
        """Validates `_agent_id` type, non-emptiness, and max length."""
        if (
            not isinstance(value, str)
            or not value
            or len(value) > _MAX_RESOURCE_PATH_LEN
        ):
            self._raise_input_error(
                "_agent_id",
                "invalid_agent_format",
                base.INFO_INVALID_AGENT_FORMAT,
            )
        return value

    def _require_location(self, agent_id: str) -> str:
        """Extracts and validates a safe location segment from `agent_id`."""
        location = location_from_agent_id(agent_id)
        if not location or any(ch in location for ch in "/?#@."):
            self._raise_input_error(
                "_agent_id",
                "invalid_agent_format",
                base.INFO_INVALID_AGENT_FORMAT,
            )
        return location

    def _raise_input_error(
        self, field: str, rule_message: str, caller_info: str
    ) -> None:
        """Logs rule-only `input_error` warning and raises input error."""
        logger.warning(
            "Invalid CES input for %s: %s",
            field,
            rule_message,
            extra=self._log_extra(
                "input_error", {"field": field, "error": rule_message}
            ),
        )
        raise base.BackendInputError(field, rule_message, caller_info)

    def _classify_open_error(self, err: Exception) -> base.BackendOpenError:
        """Maps auth, timeout, network, or HTTP status error to open error."""
        if isinstance(err, _AuthFetchError):
            code = "DEADLINE_EXCEEDED" if err.is_timeout else None
            return _open_err(
                code,
                retryable=err.is_timeout,
                is_availability_error=err.is_timeout,
            )
        for exc_cls, code in _TRANSIENT_OPEN_ERRORS:
            if isinstance(err, exc_cls):
                return _open_err(
                    code, retryable=True, is_availability_error=True
                )
        return _classify_ws_open_error(err)

    def _translate_frame_events(
        self, data: Mapping[str, Any]
    ) -> list[base.BackendEvent]:
        """Translates one CES JSON frame into ordered domain events."""
        if not isinstance(data, Mapping):
            self._log(logging.WARNING, "ces_recv_unhandled")
            return []
        events: list[base.BackendEvent] = []
        handled = self._translate_signal(data, "interruptionSignal", events)
        handled = self._translate_session_output(data, events) or handled
        handled = self._translate_end_session(data, events) or handled
        handled = self._translate_signal(data, "goAway", events) or handled
        if not handled and "recognitionResult" not in data:
            self._log_unmatched_frame(data)
        return events

    def _log(
        self, level: int, log_type: str, data: Mapping[str, Any] | None = None
    ) -> None:
        """Emits a structured CES event record through `self._log_extra`."""
        if logger.isEnabledFor(level):
            logger.log(level, log_type, extra=self._log_extra(log_type, data))

    def _translate_signal(
        self, data: Mapping[str, Any], key: str, events: list[base.BackendEvent]
    ) -> bool:
        """Handles top-level `interruptionSignal` or `goAway` frame."""
        if key not in data:
            return False
        log_type, event = _SIGNAL_SPECS[key]
        self._log(logging.INFO, log_type)
        events.append(event)
        return True

    def _translate_session_output(
        self, data: Mapping[str, Any], events: list[base.BackendEvent]
    ) -> bool:
        """Translates `sessionOutput` media, DTMF, text, and turn flags."""
        out = data.get("sessionOutput")
        if not isinstance(out, Mapping):
            return False
        media = self._translate_audio(out, events)
        payload = out.get("payload")
        if isinstance(payload, Mapping) and "dtmf" in payload:
            self._log_agent_dtmf(payload["dtmf"])
            media = True
        return self._translate_session_text(out, events) or media

    def _translate_audio(
        self, out: Mapping[str, Any], events: list[base.BackendEvent]
    ) -> bool:
        """Decodes `sessionOutput.audio`, logging unhandled on bad base64."""
        raw = out.get("audio")
        if raw is None:
            return False
        try:
            audio = base64.b64decode(raw, validate=True)
        except (binascii.Error, TypeError, ValueError):
            self._log(logging.WARNING, "ces_recv_unhandled")
            return True
        self._log(logging.DEBUG, "ces_recv_audio", {"audio_size": len(audio)})
        events.append(base.AudioOut(audio))
        return True

    def _translate_session_text(
        self, out: Mapping[str, Any], events: list[base.BackendEvent]
    ) -> bool:
        """Translates `sessionOutput.text` and `sessionOutput.turnCompleted`."""
        handled = False
        if out.get("text") is not None:
            text = out["text"]
            redacted = redaction.redact(text)
            self._log(logging.INFO, "ces_recv_text", {"text": redacted})
            events.append(base.AgentText(text))
            handled = True
        if out.get("turnCompleted"):
            events.append(base.TurnComplete())
            return True
        return handled

    def _translate_end_session(
        self, data: Mapping[str, Any], events: list[base.BackendEvent]
    ) -> bool:
        """Translates top-level or nested `sessionOutput.endSession`."""
        end = _extract_end_session(data)
        if end is None:
            return False
        body = {
            "session_escalated": self._extract_session_escalated(end),
            "data": redaction.redact_value(_sanitize_end_session_for_log(end)),
        }
        self._log(logging.INFO, "ces_recv_endsession", body)
        meta = end.get("metadata")
        raw = meta.get("params") if isinstance(meta, Mapping) else {}
        flat = base.flatten_telephony_payload(
            raw if isinstance(raw, Mapping) else {}
        )
        events.append(
            base.EndOfInteraction(flat, kind=base.classify_ces_end_kind(flat))
        )
        return True

    def _log_unmatched_frame(self, data: Mapping[str, Any]) -> None:
        """Logs unmatched CES frames except silently ignored recognitions."""
        is_out = data.get("sessionOutput") is not None
        lvl = logging.DEBUG if is_out else logging.WARNING
        kind = "ces_recv_sessionoutput" if is_out else "ces_recv_unhandled"
        self._log(lvl, kind, {"data": redaction.redact(dict(data))})

    def _log_agent_dtmf(self, dtmf_payload: Any) -> None:
        """Logs `ces_recv_agent_dtmf` digit count without logging digits."""
        cnt = _count_dtmf_digits(dtmf_payload)
        self._log(logging.INFO, "ces_recv_agent_dtmf", {"digit_count": cnt})

    @staticmethod
    def _extract_session_escalated(
        end_session: Mapping[str, Any],
    ) -> bool | None:
        """Extracts bool `session_escalated` from metadata or top-level flag."""
        meta = end_session.get("metadata")
        esc = (
            meta.get("session_escalated") if isinstance(meta, Mapping) else None
        )
        if isinstance(esc, bool):
            return esc
        top = end_session.get("sessionEscalated")
        return top if isinstance(top, bool) else None

    def _log_close_raw(self, code: int, reason: str) -> None:
        """Logs `ces_close_raw` with raw code and redacted close reason."""
        lvl = logging.INFO if code in _CLEAN_CLOSE_CODES else logging.WARNING
        body = {"code": code, "reason": redaction.redact_value(reason)}
        self._log(lvl, "ces_close_raw", body)

    async def open(
        self,
        start: base.SessionStart | None = None,
        *,
        deadline: float | None = None,
        rehydration_payload: str | None = None,
    ) -> None:
        """Opens transport and configures session before `deadline`.

        Contract: in=deadline (or legacy start); out=None; state=_active,
        _flags, _websocket; effects=CES connect/setup + reader/quiet tasks;
        idempotency=non-idemp; errors=BackendOpenError, CancelledError.
        """
        if start is None:
            await self._open_with_deadline(deadline)
            return
        self._session_name = f"{start.agent_id}/sessions/{start.session_id}"
        location = location_from_agent_id(start.agent_id)
        if location is None:
            logger.error(
                "Could not extract location from agent_id",
                extra=self._log_extra(
                    "ces_connect_error", {"agent_id": start.agent_id}
                ),
            )
            raise base.BackendOpenError(
                "Could not extract location from agent_id"
            )
        try:
            await self._connect(location)
            await self._send_setup(start, rehydration_payload)
        except Exception as err:
            logger.error(
                "Error during CES connect/config",
                exc_info=True,
                extra=self._log_extra("ces_connect_error", None),
            )
            await self._discard_websocket()
            raise base.BackendOpenError(
                str(err), retryable=is_transient_open_error(err)
            ) from err

    async def _open_with_deadline(self, deadline: float | None) -> None:
        """Connects first socket, sends setup, starts reader and quiet timer."""
        prepared, url = self._prepared_target()
        timeout_s = self._attempt_timeout(deadline)
        try:
            socket = await self._open_bounded_socket(
                url,
                lambda ws: self._send_first_setup_frames(ws, prepared),
                timeout_s,
            )
        except websockets.exceptions.ConnectionClosed as err:
            self._log_close_raw(*_close_code_from_error(err))
            raise _first_socket_close_to_open_error(err) from err
        self._activate_first_slot(socket)

    def _prepared_target(self) -> tuple[_PreparedSession, str]:
        """Returns validated `(prepared, url)` or fails fast before auth."""
        if self._prepared is None:
            raise base.BackendOpenError(base.INFO_SETUP_FAILED, retryable=False)
        url = f"{self._base_url}{self._prepared.location}"
        _validate_ces_url(url)
        return self._prepared, url

    def _activate_first_slot(self, socket: CesTransport) -> None:
        """Registers `socket` as unconfirmed first slot and starts tasks."""
        slot = _SocketSlot(socket=socket, role=_SocketRole.FIRST)
        self._flags.v2_started = True
        self._flags.closing = False
        self._flags.end_session_received = False
        self._active = slot
        self._start_slot(slot)

    def _attempt_timeout(self, deadline: float | None) -> float:
        """Returns `min(1.0 s, budget_left)` for one setup/rollover attempt."""
        if deadline is None:
            return SETUP_ATTEMPT_TIMEOUT_S
        return min(SETUP_ATTEMPT_TIMEOUT_S, deadline - self._clock.now())

    async def _open_bounded_socket(
        self,
        url: str,
        setup_fn: Callable[[CesTransport], Awaitable[None]],
        timeout_s: float,
    ) -> CesTransport:
        """Runs bounded connect + `setup_fn`, aborting transport on any err."""
        holder: list[CesTransport] = []
        try:
            return await _await_with_clock_timeout(
                self._connect_and_configure(url, setup_fn, holder),
                timeout_s,
                self._clock,
            )
        except (
            asyncio.CancelledError,
            base.BackendOpenError,
            websockets.exceptions.ConnectionClosed,
        ):
            self._abort_if_present(holder)
            raise
        except Exception as err:
            self._abort_if_present(holder)
            raise self._classify_open_error_checked(err) from err

    async def _connect_and_configure(
        self,
        url: str,
        setup_fn: Callable[[CesTransport], Awaitable[None]],
        holder: list[CesTransport],
    ) -> CesTransport:
        """Connects transport, records it in `holder`, and runs `setup_fn`."""
        socket = await self._connect_transport(url)
        holder.append(socket)
        await setup_fn(socket)
        return socket

    @staticmethod
    def _abort_if_present(holder: list[CesTransport]) -> None:
        """Aborts any socket captured in `holder` on timeout/cancel/error."""
        if holder:
            _abort_transport(holder[0])

    def _classify_open_error_checked(
        self, err: Exception
    ) -> base.BackendOpenError:
        """Classifies `err` into `BackendOpenError`, rejecting bad types."""
        mapped = self._classify_open_error(err)
        if not isinstance(mapped, base.BackendOpenError):
            raise TypeError(
                "Open error classifier must return BackendOpenError"
            )
        return mapped

    async def _fetch_auth_headers(self) -> dict[str, str]:
        """Fetches fresh project ID and bearer token for CES handshake."""
        client = self._auth_client or auth.auth_provider
        try:
            proj, tok = await client.get_project_id(), await client.get_token()
        except TimeoutError as err:
            raise _AuthFetchError(is_timeout=True) from err
        except Exception as err:
            raise _AuthFetchError(is_timeout=False) from err
        return {"Authorization": f"Bearer {tok}", "X-Goog-User-Project": proj}

    async def _connect_transport(self, url: str) -> CesTransport:
        """Fetches fresh auth headers and opens a pinned CES WebSocket."""
        headers = await self._fetch_auth_headers()
        dial = self._connect_fn or websockets.connect
        self._log(logging.INFO, "ces_connect", {"url": url})
        return await dial(
            url,
            additional_headers=headers,
            max_size=_MAX_MESSAGE_BYTES,
            close_timeout=CLOSE_TIMEOUT_S,
            ping_interval=KEEPALIVE_INTERVAL_S,
            ping_timeout=KEEPALIVE_TIMEOUT_S,
        )

    async def _send_setup_frame(
        self, socket: CesTransport, payload: Mapping[str, Any], log_type: str
    ) -> None:
        """Sends one JSON setup frame and logs its redacted payload."""
        await socket.send(json.dumps(payload))
        self._log(
            logging.INFO, log_type, {"data": redaction.redact(dict(payload))}
        )

    async def _send_first_setup_frames(
        self, socket: CesTransport, prepared: _PreparedSession
    ) -> None:
        """Sends initial `config`, optional `variables`, and kickstart frame."""
        await self._send_setup_frame(
            socket, _build_ces_config(prepared), "ces_send_config"
        )
        if prepared.variables:
            msg = {"realtimeInput": {"variables": dict(prepared.variables)}}
            await self._send_setup_frame(socket, msg, "ces_send_variables")
        if prepared.initial_message:
            msg = {"realtimeInput": {"text": prepared.initial_message}}
            await self._send_setup_frame(socket, msg, "ces_send_kickstart_text")
        else:
            msg = {"realtimeInput": {"event": {"event": "session_start"}}}
            await self._send_setup_frame(socket, msg, "ces_send_session_start")

    def _start_slot(self, slot: _SocketSlot) -> None:
        """Starts background reader and 2.0 s quiet-confirmation tasks."""
        slot.reader_task = asyncio.create_task(self._reader_loop(slot))
        self._reader_tasks.add(slot.reader_task)
        slot.reader_task.add_done_callback(self._reader_tasks.discard)
        slot.quiet_task = asyncio.create_task(self._quiet_confirm_timer(slot))

    async def _quiet_confirm_timer(self, slot: _SocketSlot) -> None:
        """Confirms `slot` if 2.0 s elapse with no frame, close, or error."""
        try:
            await self._clock.sleep(CONFIRM_QUIET_WINDOW_S)
        except asyncio.CancelledError:
            return
        self._confirm_slot(slot)

    def _confirm_slot(self, slot: _SocketSlot) -> None:
        """Atomically confirms `slot`, clears kept input, and swaps rollover."""
        if not slot.mark_confirmed():
            return
        self._cancel_quiet_nowait(slot)
        self._flush_kept_dropped_log()
        self._clear_confirmed_kept_input()
        if slot.role is _SocketRole.REPLACEMENT and slot is self._pending:
            self._promote_confirmed_replacement(slot)

    @staticmethod
    def _cancel_quiet_nowait(slot: _SocketSlot) -> None:
        """Cancels `slot.quiet_task` unless it is the current task."""
        task = slot.quiet_task
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    def _clear_confirmed_kept_input(self) -> None:
        """Clears kept input, preserving unsent replay tail during replay."""
        if not self._rollover.replaying:
            self._kept_input.clear()
            return
        self._kept_input.discard_prefix(
            self._rollover.replayed_audio_bytes,
            self._rollover.replayed_dtmf_count,
        )
        self._rollover.replayed_audio_bytes = 0
        self._rollover.replayed_dtmf_count = 0

    def _promote_confirmed_replacement(self, slot: _SocketSlot) -> None:
        """Swaps confirmed replacement into `_active`, logs, and retires old."""
        old_slot = self._active
        self._active = slot
        self._pending = None
        self._emit_rollover_log(
            self._build_rollover_record(
                "confirmed", "OK", self._compute_gap_ms(slot)
            )
        )
        self._rollover.reset()
        if old_slot is not None:
            self._schedule_slot_retirement(old_slot, abort_socket=False)

    def _compute_gap_ms(self, slot: _SocketSlot) -> int | None:
        """Computes rollover-start to first-input gap in ms, or None if idle."""
        if slot.first_input_at is None or self._rollover.started_at is None:
            return None
        return max(
            0, int((slot.first_input_at - self._rollover.started_at) * 1000)
        )

    def _schedule_slot_retirement(
        self, slot: _SocketSlot, *, abort_socket: bool
    ) -> None:
        """Marks `slot` retired and schedules tracked reader/socket cleanup."""
        slot.mark_retired()
        self._cancel_quiet_nowait(slot)
        if slot.reader_task is not None:
            slot.reader_task.cancel()
        task = asyncio.create_task(
            self._teardown_slot(slot, abort_socket=abort_socket)
        )
        self._retire_tasks[task] = slot
        task.add_done_callback(lambda t: self._retire_tasks.pop(t, None))

    async def _teardown_slot(
        self, slot: _SocketSlot, *, abort_socket: bool
    ) -> None:
        """Retires `slot`, aborts synchronously if requested, cancels tasks."""
        slot.mark_retired()
        if abort_socket:
            _abort_transport(slot.socket)
        tasks = [t for t in (slot.quiet_task, slot.reader_task) if t]
        await _cancel_tasks(tasks)
        if not abort_socket:
            await self._close_or_abort_socket(slot.socket)

    async def _close_or_abort_socket(self, socket: CesTransport) -> None:
        """Closes `socket` within `CLOSE_TIMEOUT_S`; aborts on err/cancel."""
        try:
            await _await_with_clock_timeout(
                socket.close(), CLOSE_TIMEOUT_S, self._clock
            )
        except asyncio.CancelledError:
            _abort_transport(socket)
            raise
        except Exception:  # pylint: disable=broad-exception-caught
            _abort_transport(socket)

    async def _reader_loop(self, slot: _SocketSlot) -> None:
        """Reads frames from `slot` into the bounded 256-item receive queue."""
        try:
            await self._read_slot_frames(slot)
        except asyncio.CancelledError:
            self._cancel_quiet_nowait(slot)
            raise
        except websockets.exceptions.ConnectionClosed as err:
            await self._on_reader_closed(slot, err)
        except Exception:  # pylint: disable=broad-exception-caught
            await self._on_reader_unexpected_error(slot)

    async def _read_slot_frames(self, slot: _SocketSlot) -> None:
        """Loops on `slot.socket.recv()` until retired or socket closes."""
        while not slot.retired:
            raw = await slot.socket.recv()
            if slot.retired:
                return
            self._confirm_slot(slot)
            events = self._translate_frame_events(json.loads(raw))
            await self._enqueue_slot_events(slot, events)

    async def _enqueue_slot_events(
        self, slot: _SocketSlot, events: list[base.BackendEvent]
    ) -> None:
        """Updates state and puts translated events with backpressure."""
        for raw_event in events:
            if slot.retired:
                return
            event = self._prepare_outbound_event(slot, raw_event)
            await self._receive_queue.put(event)

    def _prepare_outbound_event(
        self, slot: _SocketSlot, event: base.BackendEvent
    ) -> base.BackendEvent:
        """Stamps `BargeIn`, resets resume budget on output, marks GoAway."""
        if isinstance(event, base.BargeIn) and event.received_at is None:
            event = dataclasses.replace(event, received_at=self._clock.now())
        if isinstance(
            event, (base.AudioOut, base.BargeIn, base.EndOfInteraction)
        ):
            self._on_agent_output_event(slot, event)
        elif (
            isinstance(event, base.BackendError)
            and event.outcome is base.Outcome.ROLLOVER
        ):
            slot.goaway_received = True
            self._begin_rollover_window("goaway")
        return event

    def _on_agent_output_event(
        self, slot: _SocketSlot, event: base.BackendEvent
    ) -> None:
        """Tracks `endSession` and resets abrupt resume counter on output."""
        if isinstance(event, base.EndOfInteraction):
            self._flags.end_session_received = True
        if (
            slot is self._active
            and slot.confirmed
            and not self._rollover.active
        ):
            self._flags.abrupt_resumes_used = 0

    async def _on_reader_closed(
        self, slot: _SocketSlot, err: websockets.exceptions.ConnectionClosed
    ) -> None:
        """Logs raw close, updates slot state, and routes close disposition."""
        self._cancel_quiet_nowait(slot)
        code, reason = _close_code_from_error(err)
        info = _CloseInfo(code=code, reason=reason)
        slot.mark_closed(info)
        self._log_close_raw(code, reason)
        if slot.retired or self._flags.closing:
            return
        await self._route_slot_close(slot, info)

    async def _route_slot_close(
        self, slot: _SocketSlot, info: _CloseInfo
    ) -> None:
        """Dispatches unretired close by role (first, pending, active)."""
        if slot.role is _SocketRole.FIRST and not slot.confirmed:
            await self._handle_unconfirmed_first_close(info)
            return
        if slot is self._pending:
            await self._handle_pending_close(info)
            return
        if slot is self._active:
            await self._handle_confirmed_active_close(slot, info)

    async def _handle_unconfirmed_first_close(self, info: _CloseInfo) -> None:
        """Ends call with no second socket on first-socket pre-confirm close."""
        self._active = None
        self._clear_kept_input()
        await self._receive_queue.put(
            _classify_unconfirmed_first_close(info.code, info.reason)
        )

    async def _handle_pending_close(self, info: _CloseInfo) -> None:
        """Handles close of an unconfirmed replacement socket."""
        self._pending = None
        if self._flags.in_rollover_call:
            return
        failure = _failure_from_close(info.code, info.reason)
        retryable = is_retryable_rollover_close(info.code, info.reason)
        if retryable and self._can_start_another_attempt():
            await self._emit_rollover_retry(failure)
        else:
            await self._emit_rollover_fatal(failure, retryable=retryable)

    async def _emit_rollover_fatal(
        self, failure: _RolloverFailure, *, retryable: bool
    ) -> None:
        """Logs `exhausted`/`failed` and signals FATAL."""
        outcome = "exhausted" if retryable else "failed"
        self._end_rollover_with_failure(outcome, failure)
        await self._receive_queue.put(
            failure.to_backend_error(base.Outcome.FATAL)
        )

    async def _emit_rollover_retry(self, failure: _RolloverFailure) -> None:
        """Logs `retrying` and signals `RESTART` keeping old slot."""
        self._rollover.last_failure = failure
        self._emit_rollover_log(
            self._build_rollover_record("retrying", failure.status, None)
        )
        await self._receive_queue.put(
            failure.to_backend_error(base.Outcome.RESTART)
        )

    async def _handle_confirmed_active_close(
        self, slot: _SocketSlot, info: _CloseInfo
    ) -> None:
        """Handles close on confirmed `_active`: end, suppress, or fail."""
        self._active = None
        if self._flags.end_session_received:
            await self._receive_queue.put(base.StreamEnded(code=info.code))
            return
        if slot.goaway_received or self._rollover.active:
            return
        await self._emit_unexpected_confirmed_close(info)

    async def _emit_unexpected_confirmed_close(self, info: _CloseInfo) -> None:
        """Applies single abrupt-resume budget or emits fatal error."""
        can_resume = self._flags.abrupt_resumes_used < ABRUPT_RESUME_BUDGET
        event = _classify_confirmed_close(
            info.code, info.reason, can_resume=can_resume
        )
        if event.outcome is base.Outcome.RESTART_WARN:
            self._flags.abrupt_resumes_used += 1
            self._begin_rollover_window("abrupt")
        else:
            self._clear_kept_input()
        await self._receive_queue.put(event)

    async def _on_reader_unexpected_error(self, slot: _SocketSlot) -> None:
        """Aborts errored slot, detaches it, and emits fixed fatal error."""
        self._cancel_quiet_nowait(slot)
        _abort_transport(slot.socket)
        logger.error(
            "Error in CES listener",
            exc_info=True,
            extra=self._log_extra("ces_listener_error", None),
        )
        was_pending = self._detach_errored_slot(slot)
        if slot.retired or self._flags.closing:
            return
        if was_pending and self._flags.in_rollover_call:
            return
        await self._emit_reader_fatal(slot, was_pending=was_pending)

    def _detach_errored_slot(self, slot: _SocketSlot) -> bool:
        """Marks `slot` fatally closed and removes it from active/pending."""
        slot.mark_closed(_CloseInfo(_ABNORMAL_CLOSE_CODE, "", fatal=True))
        if slot is self._pending:
            self._pending = None
            return True
        if slot is self._active:
            self._active = None
        return False

    async def _emit_reader_fatal(
        self, slot: _SocketSlot, *, was_pending: bool
    ) -> None:
        """Clears kept state and pushes fixed caller-safe FATAL error."""
        self._clear_kept_input()
        if was_pending and self._rollover.active:
            self._end_rollover_with_failure(
                "failed", _failure_from_close(_ABNORMAL_CLOSE_CODE, "")
            )
        caller_info = (
            base.INFO_SETUP_FAILED
            if slot.role is _SocketRole.FIRST and not slot.confirmed
            else base.INFO_SESSION_ENDED_UNEXPECTEDLY
        )
        await self._receive_queue.put(
            base.BackendError(
                caller_info=caller_info, outcome=base.Outcome.FATAL
            )
        )

    async def rollover(self) -> None:
        """Moves session to replacement config-only socket; raises open err.

        Contract: in=none; out=None; state=_pending, _rollover;
        effects=connect replacement, config send, rollover logs;
        idempotency=non-idemp; errors=BackendOpenError(retryable=False),
        CancelledError.
        """
        prepared, url = self._prepared_target()
        self._check_not_closing()
        deadline = self._begin_rollover_window("goaway")
        self._flags.in_rollover_call = True
        try:
            await self._run_rollover_or_fail(url, prepared, deadline)
        except asyncio.CancelledError:
            await self._on_rollover_cancelled()
            raise
        finally:
            self._flags.in_rollover_call = False

    def _check_not_closing(self) -> None:
        """Fails closed with `BackendOpenError` once teardown has started."""
        if self._flags.closing:
            raise base.BackendOpenError(
                base.INFO_SESSION_ENDED_UNEXPECTEDLY, retryable=False
            )

    def _begin_rollover_window(self, cause: str) -> float:
        """Anchors the 5.0 s window once; returns its deadline."""
        if not self._rollover.active:
            self._rollover.begin(self._clock.now(), cause)
        assert self._rollover.started_at is not None
        return self._rollover.started_at + ROLLOVER_BUDGET_S

    def _can_start_another_attempt(self) -> bool:
        """Returns True if attempt count and 5 s window allow another try."""
        if not self._rollover.active or self._rollover.started_at is None:
            return False
        deadline = self._rollover.started_at + ROLLOVER_BUDGET_S
        return (
            self._rollover.attempt < ROLLOVER_MAX_ATTEMPTS
            and self._clock.now() < deadline
        )

    async def _run_rollover_or_fail(
        self, url: str, prepared: _PreparedSession, deadline: float
    ) -> None:
        """Runs attempts; ends an error outside the contract as `failed`."""
        try:
            await self._run_rollover_attempts(url, prepared, deadline)
        except base.BackendOpenError:
            raise
        except Exception as err:
            await self._on_rollover_unexpected_error(err)
            raise base.BackendOpenError(
                base.INFO_SESSION_ENDED_UNEXPECTEDLY, retryable=False
            ) from err

    async def _run_rollover_attempts(
        self, url: str, prepared: _PreparedSession, deadline: float
    ) -> None:
        """Runs bounded rollover attempts until a replacement can flush."""
        while True:
            await self._prepare_next_attempt(deadline)
            slot = await self._try_open_replacement(url, prepared, deadline)
            if slot is None:
                continue
            if await self._replay_on_replacement(slot, deadline):
                return

    async def _prepare_next_attempt(self, deadline: float) -> None:
        """Enforces attempt/time budget, waits backoff, increments counter."""
        delay = self._check_budget_and_delay(deadline)
        if delay > 0:
            await self._clock.sleep(delay)
        self._check_not_closing()
        if self._clock.now() >= deadline:
            self._raise_terminal_rollover("exhausted")
        self._rollover.next_attempt()

    def _check_budget_and_delay(self, deadline: float) -> float:
        """Validates attempt cap and 5 s window; returns backoff delay."""
        if self._rollover.attempt >= ROLLOVER_MAX_ATTEMPTS:
            self._raise_terminal_rollover("exhausted")
        delay = self._retry_delay_for_attempt(self._rollover.attempt + 1)
        remaining = deadline - self._clock.now()
        if remaining <= 0 or delay >= remaining:
            self._raise_terminal_rollover("exhausted")
        return delay

    def _retry_delay_for_attempt(self, attempt: int) -> float:
        """Returns capped full-jitter delay in seconds (0.0 for attempt 1)."""
        if attempt <= 1:
            return 0.0
        idx = min(attempt - 2, len(ROLLOVER_BACKOFF_CAPS_S) - 1)
        cap = ROLLOVER_BACKOFF_CAPS_S[idx]
        if self._jitter is not None:
            return max(0.0, min(cap, self._jitter(cap)))
        return random.uniform(0.0, cap)

    async def _try_open_replacement(
        self, url: str, prepared: _PreparedSession, deadline: float
    ) -> _SocketSlot | None:
        """Opens one config-only replacement slot; returns None on retryable."""
        await self._abort_retiring_slots()
        self._check_not_closing()
        timeout_s = self._attempt_timeout(deadline)
        try:
            socket = await self._open_bounded_socket(
                url,
                lambda ws: self._send_rollover_config(ws, prepared),
                timeout_s,
            )
        except (
            base.BackendOpenError,
            websockets.exceptions.ConnectionClosed,
        ) as err:
            open_err = self._as_replacement_open_error(err)
            self._handle_attempt_failure(
                _failure_from_open_error(open_err), open_err.retryable, deadline
            )
            return None
        return self._install_pending_slot(socket)

    def _as_replacement_open_error(
        self,
        err: base.BackendOpenError | websockets.exceptions.ConnectionClosed,
    ) -> base.BackendOpenError:
        """Logs raw close if needed and classifies replacement open error."""
        if isinstance(err, base.BackendOpenError):
            return err
        self._log_close_raw(*_close_code_from_error(err))
        return self._classify_open_error_checked(err)

    def _install_pending_slot(self, socket: CesTransport) -> _SocketSlot:
        """Installs `socket` as `_pending`, or aborts it if teardown started."""
        if self._flags.closing:
            _abort_transport(socket)
            raise base.BackendOpenError(
                base.INFO_SESSION_ENDED_UNEXPECTEDLY, retryable=False
            )
        slot = _SocketSlot(socket=socket, role=_SocketRole.REPLACEMENT)
        self._pending = slot
        self._start_slot(slot)
        return slot

    async def _abort_retiring_slots(self) -> None:
        """Drops any retiring old sockets before opening a replacement."""
        if not self._retire_tasks:
            return
        entries = list(self._retire_tasks.items())
        self._retire_tasks.clear()
        for _, slot in entries:
            slot.mark_retired()
            _abort_transport(slot.socket)
        await _cancel_tasks([task for task, _ in entries])

    def _handle_attempt_failure(
        self, failure: _RolloverFailure, retryable: bool, deadline: float
    ) -> None:
        """Records a failed attempt; raises if terminal, else logs a retry."""
        self._check_not_closing()
        self._rollover.last_failure = failure
        if not retryable:
            self._raise_terminal_rollover("failed", failure)
        if (
            self._rollover.attempt >= ROLLOVER_MAX_ATTEMPTS
            or self._clock.now() >= deadline
        ):
            self._raise_terminal_rollover("exhausted", failure)
        self._emit_rollover_log(
            self._build_rollover_record("retrying", failure.status, None)
        )

    async def _replay_on_replacement(
        self, slot: _SocketSlot, deadline: float
    ) -> bool:
        """Replays kept input at 2x; returns False to retry on close."""
        items = self._kept_input.peek_items()
        closed_mid_replay = await self._run_kept_replay(slot, items)
        if not closed_mid_replay and not slot.closed_event.is_set():
            return True
        if slot.confirmed:
            return True
        await self._handle_in_call_replacement_close(slot, deadline)
        return False

    async def _run_kept_replay(
        self, slot: _SocketSlot, items: list[audio_lib.InputItem]
    ) -> bool:
        """Streams `items` at 2x without re-recording; True if socket closed."""
        if not items:
            return False
        self._rollover.begin_replay()
        cfg = audio_lib.ReplayConfig(
            clock=self._clock.now, sleep=self._clock.sleep
        )
        try:
            await audio_lib.pace_replay(
                items,
                lambda chunk: self._replay_send_item(
                    slot,
                    {
                        "realtimeInput": {
                            "audio": base64.b64encode(chunk).decode("utf-8")
                        }
                    },
                    audio_bytes=len(chunk),
                ),
                lambda digit: self._replay_send_item(
                    slot, {"realtimeInput": {"dtmf": digit}}
                ),
                config=cfg,
            )
            return False
        except _ReplayClosedError:
            return True
        finally:
            self._rollover.end_replay()

    async def _replay_send_item(
        self,
        slot: _SocketSlot,
        frame: Mapping[str, Any],
        *,
        audio_bytes: int = 0,
    ) -> None:
        """Sends one replayed frame and tracks/consumes prefix after send."""
        if slot.closed or not _is_slot_open(slot):
            raise _ReplayClosedError()
        if slot.first_input_at is None:
            slot.first_input_at = self._clock.now()
        try:
            await slot.socket.send(json.dumps(frame))
        except websockets.exceptions.ConnectionClosed as err:
            raise _ReplayClosedError() from err
        self._record_replayed_progress(slot, audio_bytes)

    def _record_replayed_progress(
        self, slot: _SocketSlot, audio_bytes: int
    ) -> None:
        """Consumes prefix once confirmed, else increments replay counters."""
        dtmf_inc = 0 if audio_bytes > 0 else 1
        if slot.confirmed:
            self._kept_input.discard_prefix(audio_bytes, dtmf_inc)
            return
        self._rollover.replayed_audio_bytes += audio_bytes
        self._rollover.replayed_dtmf_count += dtmf_inc

    async def _handle_in_call_replacement_close(
        self, slot: _SocketSlot, deadline: float
    ) -> None:
        """Waits for reader close metadata and logs retry or raises fatal."""
        self._check_not_closing()
        info = await self._await_slot_close_info(slot)
        retryable = not info.fatal and is_retryable_rollover_close(
            info.code, info.reason
        )
        self._handle_attempt_failure(
            _failure_from_close(info.code, info.reason), retryable, deadline
        )

    async def _await_slot_close_info(self, slot: _SocketSlot) -> _CloseInfo:
        """Awaits `slot.closed_event` briefly so reader close metadata lands."""
        if not slot.closed_event.is_set():
            try:
                await _await_with_clock_timeout(
                    slot.closed_event.wait(), CLOSE_TIMEOUT_S, self._clock
                )
            except TimeoutError:
                self._retire_timed_out_slot(slot)
        return slot.close_info or _CloseInfo(_ABNORMAL_CLOSE_CODE, "")

    def _retire_timed_out_slot(self, slot: _SocketSlot) -> None:
        """Detaches `slot` from `_pending` and schedules its retirement."""
        if self._pending is slot:
            self._pending = None
        self._schedule_slot_retirement(slot, abort_socket=True)

    def _raise_terminal_rollover(
        self, outcome: str, failure: _RolloverFailure | None = None
    ) -> None:
        """Ends rollover with terminal log/cleanup and raises open error."""
        resolved = (
            failure
            or self._rollover.last_failure
            or _RolloverFailure(
                code="DEADLINE_EXCEEDED",
                sys_error=None,
                is_availability_error=True,
                status="DEADLINE_EXCEEDED",
            )
        )
        self._end_rollover_with_failure(outcome, resolved)
        raise resolved.to_open_error()

    def _end_rollover_with_failure(
        self, outcome: str, failure: _RolloverFailure
    ) -> None:
        """Logs terminal rollover outcome, flushes drops, clears state."""
        self._emit_rollover_log(
            self._build_rollover_record(outcome, failure.status, None)
        )
        self._clear_kept_input()
        self._rollover.reset()

    async def _on_rollover_cancelled(self) -> None:
        """Handles call-end cancel: cleans state synchronously, aborts slot."""
        self._emit_rollover_cancelled_if_active()
        self._clear_kept_input()
        pending = self._pending
        self._pending = None
        if pending is not None:
            await self._teardown_slot(pending, abort_socket=True)

    async def _on_rollover_unexpected_error(self, err: Exception) -> None:
        """Logs `failed`, clears kept input, and aborts the replacement."""
        logger.error(
            "CES rollover failed unexpectedly",
            extra=self._log_extra(
                "ces_rollover_error", {"exc_type": type(err).__name__}
            ),
        )
        if self._rollover.active:
            self._end_rollover_with_failure(
                "failed", _INTERNAL_ROLLOVER_FAILURE
            )
        self._clear_kept_input()
        pending, self._pending = self._pending, None
        if pending is not None:
            await self._teardown_slot(pending, abort_socket=True)

    def _emit_rollover_cancelled_if_active(self) -> None:
        """Emits `cancelled` if an attempt ran, else resets silently."""
        if not self._rollover.active:
            return
        if self._rollover.attempt >= 1:
            self._emit_rollover_log(
                self._build_rollover_record("cancelled", "CANCELLED", None)
            )
        self._rollover.reset()

    def _build_rollover_record(
        self, outcome: str, status: str, gap_ms: int | None
    ) -> RolloverLogRecord:
        """Builds validated `RolloverLogRecord` from live state and clock."""
        started = (
            self._rollover.started_at
            if self._rollover.started_at is not None
            else self._clock.now()
        )
        duration_ms = max(0, int((self._clock.now() - started) * 1000))
        return RolloverLogRecord(
            outcome=outcome,
            status=status,
            cause=self._rollover.cause,
            attempt=max(1, self._rollover.attempt),
            duration_ms=duration_ms,
            gap_ms=gap_ms if outcome == "confirmed" else None,
        )

    async def _send_rollover_config(
        self, socket: CesTransport, prepared: _PreparedSession
    ) -> None:
        """Sends config-only frame (no variables, kickstart, or history)."""
        await self._send_setup_frame(
            socket, _build_ces_config(prepared), "ces_send_config"
        )

    def _emit_rollover_log(self, entry: RolloverLogRecord) -> None:
        """Logs one `ces_goaway_rollover` attempt record (never raises)."""
        level = logging.WARNING if entry.outcome == "retrying" else logging.INFO
        self._log(
            level,
            "ces_goaway_rollover",
            {
                "outcome": entry.outcome,
                "status": entry.status,
                "cause": entry.cause,
                "attempt": entry.attempt,
                "duration_ms": entry.duration_ms,
                "gap_ms": entry.gap_ms,
            },
        )

    def _flush_kept_dropped_log(self) -> None:
        """Emits one `input_buffer_dropped(buffer='kept')` if bytes evicted."""
        dropped = self._kept_input.take_dropped_bytes()
        if dropped > 0:
            self._emit_kept_buffer_dropped(dropped)

    def _clear_kept_input(self) -> None:
        """Flushes dropped-byte warning then clears kept-input buffer."""
        self._flush_kept_dropped_log()
        self._kept_input.clear()

    def _emit_kept_buffer_dropped(self, dropped_bytes: int) -> None:
        """Logs `input_buffer_dropped` warning for the kept-input buffer."""
        self._log(
            logging.WARNING,
            "input_buffer_dropped",
            {"buffer": "kept", "dropped_bytes": dropped_bytes},
        )

    def _select_teardown_slot(self) -> _SocketSlot | None:
        """Selects old socket while alive and new unconfirmed, else newest."""
        if _is_slot_open(self._active) and (
            self._pending is None or not self._pending.confirmed
        ):
            return self._active
        if _is_slot_open(self._pending):
            return self._pending
        return None

    async def finish(self) -> None:
        """Half-closes where applicable, drains up to 5 s, and closes sockets.

        Contract: in=none; out=None; state=_flags, _active, _pending,
        _finishing; effects=half-close, drain, bounded close, sentinel enqueue;
        idempotency=idempotent; errors=none (never raises; if cancelled, it
        aborts the sockets it holds and enqueues the sentinel before
        `CancelledError` goes on).
        """
        self._flags.closing = True
        self._emit_rollover_cancelled_if_active()
        primary, secondary = self._split_teardown_slots()
        try:
            await self._close_finish_slots(primary, secondary)
            await self._drain_retire_tasks()
        finally:
            self._abort_finished_slots_sync((primary, secondary))
            self._finalize_teardown_state()

    async def _close_finish_slots(
        self, primary: _SocketSlot | None, secondary: _SocketSlot | None
    ) -> None:
        """Aborts `secondary`, then drains and closes `primary`."""
        if secondary is not None:
            await self._teardown_slot(secondary, abort_socket=True)
        if primary is not None:
            await self._drain_and_close_primary(primary)

    def _abort_finished_slots_sync(
        self, slots: tuple[_SocketSlot | None, _SocketSlot | None]
    ) -> None:
        """Drops `slots` from `_finishing`, aborts them, cancels their tasks.

        Never awaits, so it is safe in a cancelled task; aborting a socket
        that already closed is a no-op.
        """
        held = [s for s in slots if s is not None]
        self._finishing = [
            s for s in self._finishing if all(s is not h for h in held)
        ]
        current = asyncio.current_task()
        for task in [t for s in held for t in self._abort_one_slot_sync(s)]:
            if task is not current:
                task.cancel()

    def _split_teardown_slots(
        self,
    ) -> tuple[_SocketSlot | None, _SocketSlot | None]:
        """Moves `_active` and `_pending` to `_finishing` as the pair."""
        primary = self._select_teardown_slot()
        active, pending = self._active, self._pending
        self._active = None
        self._pending = None
        self._finishing.extend(s for s in (active, pending) if s is not None)
        if primary is pending:
            return pending, active
        return active, pending

    async def _drain_and_close_primary(self, slot: _SocketSlot) -> None:
        """Half-closes, drains up to 5 s unless ended, then closes `slot`."""
        abort_primary = False
        if not self._flags.end_session_received and _is_slot_open(slot):
            if await self._send_half_close_on(slot.socket):
                await self._wait_finish_drain(slot)
            else:
                abort_primary = True
        await self._teardown_slot(slot, abort_socket=abort_primary)

    async def _wait_finish_drain(self, slot: _SocketSlot) -> None:
        """Waits up to 5 s for server close on `slot`; suppresses timeout."""
        if slot.closed_event.is_set():
            return
        try:
            await _await_with_clock_timeout(
                slot.closed_event.wait(), FINISH_DRAIN_TIMEOUT_S, self._clock
            )
        except TimeoutError:
            return

    async def abort(self) -> None:
        """Cancels reader tasks and drops transports immediately; never raises.

        Contract: in=none; out=None; state=_flags, _active, _pending,
        _retire_tasks; effects=sync transport abort, task cancel, sentinel
        enqueue; idempotency=idempotent; errors=none.
        """
        self._flags.closing = True
        self._emit_rollover_cancelled_if_active()
        tasks = self._abort_all_slots_sync()
        self._finalize_teardown_state()
        await _cancel_tasks(tasks)

    def _abort_all_slots_sync(self) -> list[asyncio.Task[Any]]:
        """Synchronously detaches, aborts all transports, collects tasks."""
        retire_items = list(self._retire_tasks.items())
        self._retire_tasks.clear()
        slots = [
            s
            for s in (self._pending, self._active, *self._finishing)
            if s is not None
        ]
        self._pending, self._active, self._finishing = None, None, []
        tasks = [task for task, _ in retire_items]
        for slot in slots + [s for _, s in retire_items]:
            tasks.extend(self._abort_one_slot_sync(slot))
        return tasks + list(self._reader_tasks)

    @staticmethod
    def _abort_one_slot_sync(slot: _SocketSlot) -> list[asyncio.Task[Any]]:
        """Marks `slot` retired, aborts transport, returns its tasks."""
        slot.mark_retired()
        _abort_transport(slot.socket)
        return [t for t in (slot.quiet_task, slot.reader_task) if t is not None]

    async def _drain_retire_tasks(self) -> None:
        """Awaits any in-flight old-socket retirement tasks without raising."""
        tasks = [t for t in list(self._retire_tasks) if not t.done()]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _finalize_teardown_state(self) -> None:
        """Clears kept input and enqueues queue EOF sentinel if v2 active."""
        self._clear_kept_input()
        if self._flags.v2_started:
            self._put_queue_sentinel_nowait()

    def _put_queue_sentinel_nowait(self) -> None:
        """Places `None` onto `_receive_queue`, evicting oldest if full."""
        if self._receive_queue.full():
            try:
                self._receive_queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            self._receive_queue.put_nowait(None)
        except asyncio.QueueFull:
            pass

    async def _discard_websocket(self) -> None:
        """Closes a half-set-up socket so a retry starts clean."""
        if self._websocket is None:
            return
        try:
            await self._websocket.close()
        except Exception:  # pylint: disable=broad-exception-caught
            pass  # Best effort; the socket is being abandoned.
        self._websocket = None

    async def _connect(self, location: str) -> None:
        project_id = await auth.auth_provider.get_project_id()
        access_token = await auth.auth_provider.get_token()
        url = f"{self._base_url}{location}"
        logger.info(
            "Connecting to CES with session ID: %s",
            self._session_name,
            extra=self._log_extra("ces_connect", {"url": url}),
        )
        self._websocket = await websockets.connect(
            url,
            additional_headers={
                "Authorization": f"Bearer {access_token}",
                "X-Goog-User-Project": project_id,
            },
            max_size=_MAX_MESSAGE_BYTES,
            open_timeout=_OPEN_TIMEOUT_S,
        )
        logger.info(
            "Connected to CES with session ID: %s",
            self._session_name,
            extra=self._log_extra("ces_connect", None),
        )

    async def _send_setup(
        self, start: base.SessionStart, rehydration_payload: str | None
    ) -> None:
        config = {
            "session": self._session_name,
            "inputAudioConfig": {
                "audioEncoding": "MULAW",
                "sampleRateHertz": 8000,
            },
            "outputAudioConfig": {
                "audioEncoding": "MULAW",
                "sampleRateHertz": 8000,
            },
        }
        if start.deployment_id:
            config["deployment"] = start.deployment_id
        if rehydration_payload:
            config["historicalContexts"] = [
                {
                    "role": "user",
                    "chunks": [
                        {"text": f"[SESSION_CONTEXT]{rehydration_payload}"}
                    ],
                }
            ]
        config_message = {"config": config}
        await self._send_json(
            config_message,
            "Error sending config message to CES",
            "ces_send_config_error",
        )
        logger.info(
            "Sent config message to CES",
            extra=self._log_extra(
                "ces_send_config", {"data": redaction.redact(config_message)}
            ),
        )

        if start.variables:
            variables_message = {
                "realtimeInput": {"variables": dict(start.variables)}
            }
            await self._send_json(
                variables_message,
                "Error sending variables to CES",
                "ces_send_variables_error",
            )
            logger.info(
                "Sent variables to CES",
                extra=self._log_extra(
                    "ces_send_variables",
                    {"data": redaction.redact(variables_message)},
                ),
            )

        if start.initial_message:
            kickstart = {"realtimeInput": {"text": start.initial_message}}
            message, log_type = (
                "Sent kickstart message (text) to CES",
                "ces_send_kickstart_text",
            )
        else:
            kickstart = {"realtimeInput": {"event": {"event": "session_start"}}}
            message, log_type = (
                "Sent session_start event to CES",
                "ces_send_session_start",
            )
        await self._send_json(
            kickstart,
            "Error sending kickstart/event message to CES",
            "ces_send_kickstart_error",
        )
        logger.info(
            message, extra=self._log_extra(log_type, {"data": kickstart})
        )

    async def _send_json(
        self,
        message: Mapping[str, Any],
        error_text: str,
        error_log_type: str,
    ) -> None:
        try:
            await self._websocket.send(json.dumps(message))
        except Exception:
            logger.error(
                error_text,
                exc_info=True,
                extra=self._log_extra(error_log_type, None),
            )
            raise

    def _select_send_slot(
        self, item: audio_lib.InputItem
    ) -> _SocketSlot | None:
        """Records input on unconfirmed/dying sockets before open check."""
        slot = self._pending or self._active
        if slot is None:
            if self._rollover.active:
                self._record_kept_item(item)
            return None
        if slot.goaway_received and self._pending is None:
            self._record_kept_item(item)
            return None
        return self._prepare_slot_for_item(slot, item)

    def _prepare_slot_for_item(
        self, slot: _SocketSlot, item: audio_lib.InputItem
    ) -> _SocketSlot | None:
        """Records kept input before open check and stamps `first_input_at`."""
        if not slot.confirmed:
            self._record_kept_item(item)
        if not _is_slot_open(slot):
            return None
        if not slot.confirmed and slot.first_input_at is None:
            slot.first_input_at = self._clock.now()
        return slot

    def _record_kept_item(self, item: audio_lib.InputItem) -> None:
        """Appends one `InputItem` to `_kept_input`."""
        if item.kind == "audio":
            assert isinstance(item.data, bytes)
            self._kept_input.append_audio(item.data)
        else:
            assert isinstance(item.data, str)
            self._kept_input.append_dtmf(item.data)

    async def send_audio(self, chunk: bytes) -> None:
        """Sends caller PCMU audio, keeping input until socket confirmation.

        Contract: in=bytes; out=None; state=_kept_input, slot.first_input_at;
        effects=WebSocket audio send; idempotency=non-idemp;
        errors=BackendSendError on non-close failure only.
        """
        if not self._flags.v2_started:
            await self._send_audio_legacy(chunk)
            return
        if not chunk:
            return
        slot = self._select_send_slot(audio_lib.InputItem("audio", chunk))
        if slot is None:
            return
        payload = base64.b64encode(chunk).decode("utf-8")
        await self._send_input_frame(
            slot.socket, {"realtimeInput": {"audio": payload}}, is_dtmf=False
        )

    async def send_dtmf(self, digit: str) -> None:
        """Sends one DTMF digit, keeping input until socket confirmation.

        Contract: in=digit str; out=None; state=_kept_input,
        slot.first_input_at; effects=WebSocket DTMF send; idempotency=non-idemp;
        errors=BackendSendError on non-close failure only.
        """
        if not self._flags.v2_started:
            await self._send_dtmf_legacy(digit)
            return
        if not digit:
            return
        slot = self._select_send_slot(audio_lib.InputItem("dtmf", digit))
        if slot is None:
            return
        await self._send_input_frame(
            slot.socket, {"realtimeInput": {"dtmf": digit}}, is_dtmf=True
        )

    async def _send_input_frame(
        self, socket: CesTransport, frame: Mapping[str, Any], *, is_dtmf: bool
    ) -> None:
        """Sends audio/DTMF frame, catching `ConnectionClosed` (code only)."""
        try:
            await socket.send(json.dumps(frame))
        except websockets.exceptions.ConnectionClosed as err:
            code, _ = _close_code_from_error(err)
            log_type = (
                "ces_send_dtmf_closed" if is_dtmf else "ces_send_audio_closed"
            )
            logger.warning(
                "CES socket closed during send (code=%s)",
                code,
                extra=self._log_extra(log_type, {"code": code}),
            )
        except Exception as err:
            raise self._wrap_send_error(err, is_dtmf=is_dtmf) from err

    def _wrap_send_error(
        self, err: Exception, *, is_dtmf: bool
    ) -> base.BackendSendError:
        """Logs non-close send failure and returns fixed caller-safe error."""
        log_type = "ces_send_dtmf_error" if is_dtmf else "ces_send_audio_error"
        logger.error(
            "Error sending input to CES",
            exc_info=True,
            extra=self._log_extra(log_type, None),
        )
        if is_dtmf:
            return _dtmf_send_error(None, err)
        return base.BackendSendError(
            base.INFO_SESSION_ENDED_UNEXPECTEDLY,
            error_type="AUDIO_SEND_FAILURE",
        )

    async def send_event(self, name: str) -> None:
        """Sends a named event on the teardown socket; failures are suppressed.

        Contract: in=event name; out=None; state=read-only; effects=WebSocket
        event send + logs; idempotency=non-idemp; errors=none (never raises).
        """
        socket = self._resolve_event_socket()
        if socket is None:
            logger.warning(
                "Cannot send event, CES WS not connected",
                extra=self._log_extra("ces_send_event_skip", None),
            )
            return
        await self._send_event_on(socket, name)

    def _resolve_event_socket(self) -> CesTransport | None:
        """Returns teardown slot's socket in v2 mode or legacy `_websocket`."""
        if self._flags.v2_started:
            slot = self._select_teardown_slot()
            return slot.socket if slot is not None else None
        return self._websocket if self.is_connected() else None

    async def _send_event_on(self, socket: CesTransport, name: str) -> None:
        """Sends one named realtimeInput event within `CLOSE_TIMEOUT_S`."""
        event_message = {"realtimeInput": {"event": {"event": name}}}
        try:
            await _await_with_clock_timeout(
                socket.send(json.dumps(event_message)),
                CLOSE_TIMEOUT_S,
                self._clock,
            )
        except Exception:  # pylint: disable=broad-exception-caught
            _abort_transport(socket)
            logger.error(
                "Error sending '%s' event to CES",
                name,
                exc_info=True,
                extra=self._log_extra("ces_send_event_error", None),
            )
            return
        logger.info(
            "Sent '%s' event to CES",
            name,
            extra=self._log_extra("ces_send_event_success", event_message),
        )

    async def _send_half_close_on(self, socket: CesTransport) -> bool:
        """Sends `clientHalfClose` within `CLOSE_TIMEOUT_S`; True on success."""
        try:
            await _await_with_clock_timeout(
                socket.send(json.dumps({"clientHalfClose": True})),
                CLOSE_TIMEOUT_S,
                self._clock,
            )
            return True
        except Exception as err:  # pylint: disable=broad-exception-caught
            _abort_transport(socket)
            logger.error(
                "Error sending clientHalfClose",
                exc_info=err,
                extra=self._log_extra("ces_halfclose_error", None),
            )
            return False

    async def _send_audio_legacy(self, chunk: bytes) -> None:
        if logger.isEnabledFor(logging.DEBUG):
            logger.debug(
                "CESWS: send_audio: Received MULAW audio",
                extra=self._log_extra(
                    "ces_send_audio_recv", {"audio_size": len(chunk)}
                ),
            )
        if not self.is_connected():
            return
        payload = base64.b64encode(chunk).decode("utf-8")
        try:
            await self._websocket.send(
                json.dumps({"realtimeInput": {"audio": payload}})
            )
        except Exception as err:
            logger.error(
                "Error sending audio to CES",
                exc_info=True,
                extra=self._log_extra("ces_send_audio_error", None),
            )
            raise base.BackendSendError(
                base.INFO_SESSION_ENDED_UNEXPECTEDLY,
                error_type="AUDIO_SEND_FAILURE",
            ) from err

    async def _send_dtmf_legacy(self, digit: str) -> None:
        redacted_digit = redaction.redact_value(digit)
        logger.info(
            "Attempting to send DTMF",
            extra=self._log_extra("ces_send_dtmf", {"digit": redacted_digit}),
        )
        connected = self.is_connected()
        logger.info(
            "CES WS connected state",
            extra=self._log_extra("ces_send_dtmf", {"connected": connected}),
        )
        if not connected:
            logger.warning(
                "Cannot send DTMF, CES WS not connected",
                extra=self._log_extra(
                    "ces_send_dtmf_error", {"digit": redacted_digit}
                ),
            )
            return
        try:
            await self._websocket.send(
                json.dumps({"realtimeInput": {"dtmf": digit}})
            )
        except websockets.exceptions.ConnectionClosedError as err:
            logger.warning(
                "Failed to send DTMF, CES connection closed",
                extra=self._log_extra(
                    "ces_send_dtmf_closed",
                    {"digit": redacted_digit, "error": str(err)},
                ),
            )
            return
        except Exception as err:
            logger.error(
                "Error sending DTMF to CES",
                exc_info=True,
                extra=self._log_extra(
                    "ces_send_dtmf_error",
                    {"digit": redacted_digit, "error": str(err)},
                ),
            )
            raise _dtmf_send_error(redacted_digit, err) from err
        logger.info(
            "Sent DTMF to CES",
            extra=self._log_extra("ces_send_dtmf", {"digit": redacted_digit}),
        )

    async def send_half_close(self) -> None:
        """Sends the `clientHalfClose` frame within `CLOSE_TIMEOUT_S`.

        Contract: in=none; out=None; state=read-only; effects=bounded
        clientHalfClose send (aborts on timeout/error); idempotency=idempotent;
        errors=none (never raises).
        """
        if not self.is_connected():
            return
        logger.info(
            "Sending clientHalfClose to CES",
            extra=self._log_extra("ces_send_halfclose", None),
        )
        socket = self._resolve_event_socket()
        if socket is not None:
            await self._send_half_close_on(socket)

    async def receive(self) -> base.BackendEvent | None:
        """Pulls the next translated event from the bounded queue, or None.

        Contract: in=none; out=BackendEvent|None; state=_receive_queue;
        effects=none; idempotency=non-idemp; errors=CancelledError.
        """
        if self._flags.v2_started:
            return await self._receive_queue.get()
        return await self._receive_legacy()

    async def _receive_legacy(self) -> base.BackendEvent | None:
        try:
            message = await self._websocket.recv()
            return self._translate(json.loads(message))
        except websockets.exceptions.ConnectionClosed as err:
            close_frame = err.rcvd
            code = close_frame.code if close_frame else _ABNORMAL_CLOSE_CODE
            reason = close_frame.reason if close_frame else ""
            return base.StreamEnded(
                code=code,
                reason=reason,
                detail=str(err),
                clean=code in _CLEAN_CLOSE_CODES,
                sys_error=close_sys_error(code, reason),
            )
        except Exception as err:  # pylint: disable=broad-exception-caught
            logger.error(
                "Error in CES listener",
                exc_info=True,
                extra=self._log_extra("ces_listener_error", None),
            )
            return base.BackendError(
                caller_info=base.INFO_SESSION_ENDED_UNEXPECTEDLY,
                outcome=base.Outcome.FATAL,
                message=f"CES Listen Error: {err}",
            )

    def _translate(self, data: Mapping[str, Any]) -> base.BackendEvent | None:
        session_output = data.get("sessionOutput")
        if "interruptionSignal" in data:
            logger.info(
                "Received InterruptionSignal from CES",
                extra=self._log_extra("ces_recv_interruption", None),
            )
            return base.BargeIn()
        if session_output is not None and "audio" in session_output:
            audio = base64.b64decode(session_output["audio"])
            if logger.isEnabledFor(logging.DEBUG):
                logger.debug(
                    "CESWS: listen: Received MULAW audio",
                    extra=self._log_extra(
                        "ces_recv_audio", {"audio_size": len(audio)}
                    ),
                )
            return base.AudioOut(audio)
        if session_output is not None and "text" in session_output:
            text = session_output["text"]
            logger.info(
                "Received text from CES",
                extra=self._log_extra(
                    "ces_recv_text", {"text": redaction.redact(text)}
                ),
            )
            return base.AgentText(text)
        if "endSession" in data:
            logger.info(
                "Received endSession from CES",
                extra=self._log_extra("ces_recv_endsession", {"data": data}),
            )
            metadata = data["endSession"].get("metadata", {})
            return base.EndOfInteraction(metadata.get("params") or {})
        if "goAway" in data:
            logger.info(
                "Received goAway from CES (approaching session limit)",
                extra=self._log_extra("ces_recv_goaway", {"data": data}),
            )
            return base.Rollover("goAway")
        if "recognitionResult" in data:
            return None
        if session_output is not None:
            # DEBUG: these can carry large diagnosticInfo payloads (TC-4.4).
            logger.debug(
                "Received sessionOutput from CES",
                extra=self._log_extra(
                    "ces_recv_sessionoutput", {"data": redaction.redact(data)}
                ),
            )
            return None
        logger.warning(
            "Received unhandled message from CES",
            extra=self._log_extra(
                "ces_recv_unhandled", {"data": redaction.redact(data)}
            ),
        )
        return None

    async def close(self) -> None:
        """Closes the WebSocket; safe to call more than once.

        Contract: in=none; out=None; state=delegates to `finish()` when active
        (else closes legacy socket); effects=socket teardown;
        idempotency=idempotent; errors=none in active mode.
        """
        if self._flags.v2_started:
            await self.finish()
            return
        if self.is_connected():
            logger.info(
                "Closing WebSocket connection to CES",
                extra=self._log_extra("ces_close", None),
            )
            await self._websocket.close()
        else:
            logger.info(
                "WebSocket connection to CES was already closed",
                extra=self._log_extra("ces_close", None),
            )


def _dtmf_send_error(
    redacted_digit: Any, err: Exception
) -> base.BackendSendError:
    """Returns fixed caller-safe DTMF send error without leaking internals."""
    del redacted_digit, err
    send_err = base.BackendSendError(
        base.INFO_DTMF_FAILED, error_type="DTMF_FAILURE"
    )
    send_err.details = {}
    return send_err
