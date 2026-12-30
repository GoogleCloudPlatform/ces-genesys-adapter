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

"""Contract between a call session and a virtual-agent backend.

A backend owns one transport to a virtual agent (for example the CES
BidiRunSession WebSocket). It turns transport messages into the backend
events defined here, so the call session never handles JSON, protos or
transport exceptions.
"""

import asyncio
from collections.abc import Callable, Mapping
import dataclasses
import enum
import json
import time
from typing import Any, Protocol

# Builds the structured-logging `extra` dict for a log line.
LogExtra = Callable[[str, Mapping[str, Any] | None], dict[str, Any]]

SYS_ERROR_RESOURCE_EXHAUSTED = "CES_RESOURCE_EXHAUSTED"
SYS_ERROR_UNSUPPORTED_PAYLOAD = "CES_UNSUPPORTED_PAYLOAD"
SYS_ERROR_CALL_DURATION_LIMIT = "CALL_DURATION_LIMIT"
SYS_ERROR_INSTANCE_SHUTDOWN = "INSTANCE_SHUTDOWN"

INFO_NO_COMPATIBLE_MEDIA = "No compatible audio media offered."
INFO_INVALID_JSON = "Invalid JSON received"
INFO_MISSING_AGENT_OR_DEPLOYMENT = "Missing _deployment_id or _agent_id"
INFO_INVALID_DEPLOYMENT_FORMAT = "Invalid _deployment_id format"
INFO_INVALID_AGENT_FORMAT = "Invalid _agent_id format"
INFO_SETUP_FAILED = "Agent session setup failed"
INFO_SESSION_ENDED_UNEXPECTEDLY = "Agent session ended unexpectedly"
INFO_DTMF_FAILED = "Failed to send DTMF"

MAX_OUTPUT_VARIABLES_BYTES = 32_768
TRANSFER_TARGET_KEYS = (
    "transfer_phone_number",
    "transfer_sip_uri",
    "telephonyTransferCall",
    "PHONE_GATEWAY_TRANSFER",
)
_TELEPHONY_PAYLOAD_KEYS = ("TELEPHONY_PAYLOAD", "telephonyPayload")
_HANDOFF_PARAM_KEYS = ("liveAgentHandoff", "LIVE_AGENT_HANDOFF")
_TRANSFER_PARAM_KEYS = ("telephonyTransferCall", "PHONE_GATEWAY_TRANSFER")


class Clock(Protocol):
    """Injectable monotonic clock and async sleep for call-scoped timers."""

    def now(self) -> float:
        """Returns current monotonic seconds (no errors)."""

    async def sleep(self, delay_s: float) -> None:
        """Suspends for `delay_s` seconds; propagates cancellation."""


class SystemClock:
    """Default monotonic clock backed by `time.monotonic` / `asyncio.sleep`."""

    def now(self) -> float:
        """Returns `time.monotonic()` seconds (no errors)."""
        return time.monotonic()

    async def sleep(self, delay_s: float) -> None:
        """Awaits `asyncio.sleep(delay_s)` (cancellable)."""
        await asyncio.sleep(delay_s)


class Outcome(enum.IntEnum):
    """Lifecycle disposition carried on `BackendError` events."""

    OUTCOME_UNSPECIFIED = 0
    ROLLOVER = 1
    RESTART = 2
    RESTART_WARN = 3
    FATAL = 4


@dataclasses.dataclass(frozen=True)
class SessionStart:
    """Mode-neutral call start inputs passed to `VirtualAgentBackend.prepare`.

    Attributes:
      adapter_session_id: UUID the adapter assigned to this connection.
      session_id: Session ID chosen by the call session's ID policy.
      genesys_conv_id: Genesys `conversationId`, or None.
      input_variables: Raw Genesys `inputVariables` mapping.
      initial_message: Parsed kickstart payload, or None.
      agent_id: Legacy pre-migration agent resource name.
      deployment_id: Legacy pre-migration deployment resource name.
      variables: Legacy pre-migration filtered variables mapping.
    """

    adapter_session_id: str = ""
    session_id: str = ""
    genesys_conv_id: str | None = None
    input_variables: Mapping[str, Any] = dataclasses.field(default_factory=dict)
    initial_message: Any | None = None
    agent_id: str = ""
    deployment_id: str | None = None
    variables: Mapping[str, Any] = dataclasses.field(default_factory=dict)


@dataclasses.dataclass(frozen=True)
class AudioOut:
    """Agent audio to play to the caller (PCMU, 8 kHz)."""

    audio: bytes


@dataclasses.dataclass(frozen=True)
class AgentText:
    """Agent text output (already logged by the backend)."""

    text: str


@dataclasses.dataclass(frozen=True)
class BargeIn:
    """The caller interrupted the agent; queued agent audio is stale.

    Attributes:
      received_at: Monotonic timestamp captured before queue enqueue, or None.
    """

    received_at: float | None = None


@dataclasses.dataclass(frozen=True)
class TurnComplete:
    """The agent finished its current turn; trailing silence is normal."""


@dataclasses.dataclass(frozen=True)
class EndOfInteraction:
    """The agent ended the session.

    Attributes:
      output_variables: Variables to return to Genesys.
      kind: `end`, `handoff` or `transfer`.
    """

    output_variables: Mapping[str, Any]
    kind: str = "end"


@dataclasses.dataclass(frozen=True)
class Rollover:
    """Legacy rollover event superseded by `Outcome.ROLLOVER`."""

    reason: str


@dataclasses.dataclass(frozen=True)
class StreamEnded:
    """Clean backend stream closure.

    Attributes:
      code: Transport close code (WebSocket close code for CES).
      reason: Legacy close reason text.
      detail: Legacy close description.
      clean: Legacy normal-closure flag.
      sys_error: Legacy `SYS_ERROR` value.
    """

    code: int
    reason: str = ""
    detail: str = ""
    clean: bool = True
    sys_error: str | None = None


@dataclasses.dataclass(frozen=True)
class BackendError:
    """Backend lifecycle signal or mid-call transport error.

    Attributes:
      code: Close code, handshake failure code, or None.
      sys_error: `SYS_ERROR` value for graceful completed disconnect, or None.
      is_availability_error: Whether this counts as a readiness error sample.
      caller_info: Fixed caller-safe disconnect info string.
      outcome: Stream disposition (`OUTCOME_UNSPECIFIED` treated as fatal).
      message: Legacy free-text message retained for redacting logs only.
    """

    code: str | None = None
    sys_error: str | None = None
    is_availability_error: bool = False
    caller_info: str = ""
    outcome: Outcome = Outcome.OUTCOME_UNSPECIFIED
    message: str = ""


BackendEvent = (
    AudioOut
    | AgentText
    | BargeIn
    | TurnComplete
    | EndOfInteraction
    | Rollover
    | StreamEnded
    | BackendError
)


class BackendInputError(Exception):
    """Caller input failed validation before any backend network I/O."""

    def __init__(self, field: str, rule_message: str, caller_info: str):
        """Stores `field`, safe `rule_message`, and fixed `caller_info`."""
        super().__init__(caller_info)
        self.field = field
        self.rule_message = rule_message
        self.caller_info = caller_info


class BackendOpenError(Exception):
    """The backend could not open or complete a rollover session."""

    def __init__(
        self,
        caller_info: str,
        *,
        retryable: bool = False,
        code: str | None = None,
        sys_error: str | None = None,
        is_availability_error: bool = False,
    ):
        """Stores open/rollover failure metadata (no lifecycle outcome)."""
        super().__init__(caller_info)
        self.caller_info = caller_info
        self.retryable = retryable
        self.code = code
        self.sys_error = sys_error
        self.is_availability_error = is_availability_error


class BackendSendError(Exception):
    """Non-close outbound send failure (unretried, non-availability)."""

    def __init__(self, caller_message: str, *, error_type: str):
        """Stores fixed `caller_message` and required `error_type`."""
        super().__init__(caller_message)
        self.caller_message = caller_message
        self.error_type = error_type


class VirtualAgentBackend(Protocol):
    """Transport to a virtual agent for one call."""

    mode: str

    @property
    def agent_session_id(self) -> str | None:
        """Returns the backend session or conversation resource name."""

    @property
    def ces_session_id(self) -> str | None:
        """Returns the CES session resource name, or None outside CES mode."""

    def is_connected(self) -> bool:
        """Returns whether the active transport is open (no errors)."""

    def prepare(self, start: SessionStart) -> None:
        """Validates and stores mode inputs; raises `BackendInputError`."""

    async def open(
        self,
        start: SessionStart | None = None,
        *,
        deadline: float | None = None,
        rehydration_payload: str | None = None,
    ) -> None:
        """Opens transport and configures session before `deadline`.

        Args:
          start: Optional legacy session start inputs.
          deadline: Optional cutoff in absolute seconds on the call's `Clock`
            (the caller and backend must share the same `Clock` instance).
          rehydration_payload: Optional legacy rehydration payload.
        """

    async def send_audio(self, chunk: bytes) -> None:
        """Sends caller PCMU audio; raises `BackendSendError` on non-close."""

    async def send_dtmf(self, digit: str) -> None:
        """Sends one DTMF digit; raises `BackendSendError` on non-close."""

    async def send_event(self, name: str) -> None:
        """Sends a named event; logs and suppresses transport failures."""

    async def send_half_close(self) -> None:
        """Signals that the client has no more input (never raises)."""

    async def receive(self) -> BackendEvent | None:
        """Pulls next translated event from bounded queue, or None on close."""

    async def finish(self) -> None:
        """Drains and closes transport cleanly; idempotent, never raises."""

    async def abort(self) -> None:
        """Cancels tasks and drops transport immediately; never raises."""

    async def rollover(self) -> None:
        """Moves session to replacement transport; raises `BackendOpenError`."""

    async def close(self) -> None:
        """Closes the transport; safe to call more than once."""


def _ordered_output_keys(variables: Mapping[str, Any]) -> list[str]:
    """Returns transfer target keys first, then remaining keys in order."""
    transfer = [k for k in TRANSFER_TARGET_KEYS if k in variables]
    transfer_set = set(transfer)
    rest = [k for k in variables if k not in transfer_set]
    return transfer + rest


def _encode_output_entry(key: str, value: Any) -> tuple[str, int]:
    """Encodes one value and returns `(encoded_value, entry_utf8_bytes)`."""
    encoded = (
        value if isinstance(value, str) else json.dumps(value, default=str)
    )
    key_bytes = len(json.dumps(key).encode("utf-8"))
    val_bytes = len(json.dumps(encoded).encode("utf-8"))
    return encoded, key_bytes + 2 + val_bytes


def flatten_telephony_payload(params: Mapping[str, Any]) -> dict[str, Any]:
    """Merges `TELEPHONY_PAYLOAD` (else `telephonyPayload`) over `params`."""
    flattened = {
        key: value
        for key, value in params.items()
        if key not in _TELEPHONY_PAYLOAD_KEYS
    }
    for wrapper_key in _TELEPHONY_PAYLOAD_KEYS:
        payload = params.get(wrapper_key)
        if isinstance(payload, Mapping):
            flattened.update(payload)
            break
    return flattened


def encode_output_variables(
    variables: Mapping[str, Any], max_bytes: int = MAX_OUTPUT_VARIABLES_BYTES
) -> tuple[dict[str, str], list[str]]:
    """Orders transfer keys first, encodes values, caps UTF-8 JSON size."""
    ordered_keys = _ordered_output_keys(variables)
    kept: dict[str, str] = {}
    total_bytes = 2
    for index, key in enumerate(ordered_keys):
        encoded, entry_bytes = _encode_output_entry(key, variables[key])
        next_bytes = total_bytes + (2 if kept else 0) + entry_bytes
        if next_bytes > max_bytes:
            return kept, ordered_keys[index:]
        kept[key] = encoded
        total_bytes = next_bytes
    return kept, []


def classify_ces_end_kind(params: Mapping[str, Any]) -> str:
    """Returns `handoff`, `transfer`, or `end` for CES `endSession` params."""
    if any(params.get(key) is not None for key in _HANDOFF_PARAM_KEYS):
        return "handoff"
    if any(params.get(key) is not None for key in _TRANSFER_PARAM_KEYS):
        return "transfer"
    return "end"
