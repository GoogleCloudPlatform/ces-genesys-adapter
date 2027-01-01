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

"""Genesys AudioHook protocol handling for one WebSocket connection.

`GenesysWS` speaks the AudioHook wire protocol (open/opened, ping/pong,
dtmf, close/closed, disconnect, sequence numbers). Everything about the
call itself is delegated to `call_session.CallSession`.
"""

import asyncio
from collections.abc import Callable, Coroutine, Mapping
import contextlib
import dataclasses
import json
import logging
import re
from typing import Any, Protocol

from starlette import websockets as starlette_websockets
import websockets
from websockets import protocol

from src import call_session
from src import detached_tasks as detached_tasks_lib
from src import redaction
from src import settings
from src.backends import base

logger = logging.getLogger(__name__)

PROBE_CONVERSATION_ID = "00000000-0000-0000-0000-000000000000"
TIMED_CLOSE_NORMAL_S = 5.0
TIMED_CLOSE_PROBE_S = 10.0
CONTROL_SEND_TIMEOUT_S = call_session.SHUTDOWN_DISCONNECT_SEND_TIMEOUT_S
_EXPECTED_CLOSE_CODES = (1000, 1001, 1005)
_ABNORMAL_CLOSE_CODE = 1006
_MAX_ERROR_KEYS = 64
_MAX_ERROR_KEY_LEN = 128
_MESSAGE_TYPE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


def _safe_message_type(message_type: Any) -> str:
    """Returns validated AudioHook message type or `invalid`."""
    if isinstance(message_type, str) and _MESSAGE_TYPE_RE.match(message_type):
        return message_type
    return "invalid"


def _collect_key_paths(data: Mapping[str, Any]) -> tuple[list[str], bool]:
    """Collects two-level key paths capped at 64 entries and 128 chars."""
    raw: list[str] = []
    for key, value in data.items():
        if isinstance(value, Mapping) and value:
            raw.extend(f"{key}.{sub}" for sub in value)
        else:
            raw.append(str(key))
    truncated = len(raw) > _MAX_ERROR_KEYS or any(
        len(p) > _MAX_ERROR_KEY_LEN for p in raw[:_MAX_ERROR_KEYS]
    )
    return [p[:_MAX_ERROR_KEY_LEN] for p in raw[:_MAX_ERROR_KEYS]], truncated


# Keeps detached tasks referenced until they finish.
_background_tasks: set[asyncio.Task[None]] = set()


def _create_detached_task(
    coro: Coroutine[Any, Any, None],
) -> asyncio.Task[None]:
    """Runs a coroutine as a task that outlives the connection handler."""
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return task


def _close_code_and_reason(
    err: websockets.exceptions.ConnectionClosed,
) -> tuple[int, str]:
    close_frame = err.rcvd
    if close_frame is None:
        return _ABNORMAL_CLOSE_CODE, ""
    return close_frame.code, close_frame.reason


def select_media(
    offered_media: list[Mapping[str, Any]],
) -> dict[str, Any] | None:
    """Chooses the media to accept from a Genesys `open` offer (TC-3.5).

    Follows the rule Google's production Genesys channel uses: take the
    first PCMU offer whose rate is missing or 8000, and accept a single
    channel, `external` if offered, else the first non-empty channel, else
    `external`. The backends are mono, so stereo is never echoed back.

    Args:
      offered_media: `parameters.media` from the Genesys `open` message.

    Returns:
      The media entry to echo in `opened`, or None if nothing is usable.
    """
    for media in offered_media:
        if media.get("format") != "PCMU":
            continue
        if media.get("rate", 8000) != 8000:
            continue
        if media.get("type", "audio") != "audio":
            continue
        channels = [c for c in media.get("channels") or [] if c]
        if "external" in channels or not channels:
            channel = "external"
        else:
            channel = channels[0]
        return {
            "type": "audio",
            "format": "PCMU",
            "channels": [channel],
            "rate": 8000,
        }
    return None


class OpenCallTracker(Protocol):
    """Registry interface for tracking live calls owed shutdown drain."""

    def register(self, call: "GenesysWS") -> None:
        """Registers an open call."""

    def unregister(self, call: "GenesysWS") -> None:
        """Unregisters a closed call or probe."""


@dataclasses.dataclass(frozen=True)
class GenesysDeps:
    """Injected runtime collaborators for `GenesysWS`."""

    backend_factory: (
        Callable[[base.LogExtra], base.VirtualAgentBackend] | None
    ) = None
    detached_tasks: detached_tasks_lib.DetachedTaskTracker | None = None
    open_calls: OpenCallTracker | None = None
    clock: base.Clock = dataclasses.field(default_factory=base.SystemClock)
    is_draining: Callable[[], bool] = lambda: False


class GenesysWS:
    """AudioHook server side of one Genesys connection."""

    def __init__(
        self,
        websocket: Any,
        adapter_session_id: str,
        *,
        deps: GenesysDeps | None = None,
    ):
        """Initializes one AudioHook handler with injected collaborators."""
        resolved = deps or GenesysDeps()
        self.websocket = websocket
        self.adapter_session_id = adapter_session_id
        self._backend_factory = resolved.backend_factory
        self._detached_tasks = resolved.detached_tasks
        self._open_calls = resolved.open_calls
        self._clock = resolved.clock
        self._is_draining = resolved.is_draining
        self._init_protocol_state()

    def _init_protocol_state(self) -> None:
        self.call: call_session.CallSession | None = None
        self.last_server_sequence_number = 0
        self.last_client_sequence_number = 0
        self.client_session_id: str | None = None
        self.conversation_id: str | None = None
        self.disconnect_initiated = False
        self.is_probe = False
        self._selected_media: dict[str, Any] | None = None
        self._teardown_task: asyncio.Task[None] | None = None
        self._init_setup_state()

    def _init_setup_state(self) -> None:
        self._open_received = False
        self._probe_end_emitted = False
        self._shutdown_disconnect_claimed = False
        self._shutdown_binary_logged = False
        self._shutdown_text_logged = False
        self._setup_task: asyncio.Task[None] | None = None
        self._timed_close_task: asyncio.Task[None] | None = None
        self._probe_started_at: float | None = None
        self._probe_opened_at: float | None = None

    def _is_v2_mode(self) -> bool:
        """Returns whether this connection runs the v2 `CallSession` path."""
        return (
            self._backend_factory is not None
            or self._detached_tasks is not None
        )

    def _log_extra(
        self, log_type: str, data: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        extra = {
            "log_type": log_type,
            "adapter_session_id": self.adapter_session_id,
            "genesys_session_id": self.client_session_id,
            "genesys_conv_id": self.conversation_id,
            "server_seq": self.last_server_sequence_number,
            "client_seq": self.last_client_sequence_number,
            "ces_session_id": self.call.ces_session_id if self.call else None,
            "agent_session_id": (
                self.call.agent_session_id if self.call else None
            ),
            "connectivity_mode": (
                self.call.connectivity_mode if self.call else None
            ),
        }
        if data:
            extra.update(redaction.redact(dict(data)))
        return extra

    def _build_call_session(self) -> call_session.CallSession:
        unreg = (
            (lambda: self._open_calls.unregister(self))
            if self._open_calls is not None
            else None
        )
        cdeps = call_session.CallDeps(
            backend_factory=self._backend_factory,
            detached_tasks=self._detached_tasks,
            unregister_open_call=unreg,
            clock=self._clock,
        )
        return call_session.CallSession(
            self, self.adapter_session_id, deps=cdeps
        )

    async def shutdown_for_instance_stop(self) -> None:
        """Drains this connection for instance stop; no-op before call build."""
        if self.call is None:
            return
        await self.call.shutdown_for_instance_stop()

    async def handle_connection(self) -> None:
        """Reads Genesys messages until the connection ends."""
        self.call = self._build_call_session()
        try:
            logger.debug(
                "Genesys WS: Waiting for message...",
                extra=self._log_extra("genesys_recv_wait"),
            )
            async for message in self.websocket:
                if isinstance(message, str):
                    await self.handle_text_message(message)
                elif isinstance(message, bytes):
                    await self.handle_binary_message(message)
        except websockets.exceptions.ConnectionClosed as err:
            await self._on_connection_closed(err)
        except Exception as err:  # pylint: disable=broad-exception-caught
            logger.error(
                "Error in Genesys WebSocket handler",
                exc_info=True,
                extra=self._log_extra("genesys_error"),
            )
            if not self.disconnect_initiated:
                await self.send_disconnect(
                    "error", info=f"WebSocket Error: {err}"
                )
        finally:
            self._on_connection_finished()

    async def _on_connection_closed(
        self, err: websockets.exceptions.ConnectionClosed
    ) -> None:
        code, reason = _close_code_and_reason(err)
        if self.disconnect_initiated or code in _EXPECTED_CLOSE_CODES:
            logger.info(
                "Genesys WebSocket closed as expected.",
                extra=self._log_extra(
                    "genesys_connection_closed",
                    {"code": code, "reason": reason},
                ),
            )
            return
        logger.warning(
            "Genesys WebSocket closed unexpectedly mid-session.",
            extra=self._log_extra(
                "genesys_connection_closed",
                {"code": code, "reason": reason, "exc": str(err)},
            ),
        )
        if not self._is_v2_mode() and self.call and self.call.is_connected():
            await self.send_disconnect(
                "error", info=f"Genesys WS ConnectionClosedError: {err}"
            )

    async def _teardown_v2_drop(self) -> None:
        """Cancels any in-flight setup task then runs v2 drop hangup."""
        await self._cancel_setup_task()
        if self.call is not None:
            await self.call.hangup(send_closed=False)

    def _schedule_drop_teardown(self) -> None:
        """Triggers background hangup when the client socket finishes."""
        if not self.disconnect_initiated:
            logger.info(
                "Abrupt client disconnect detected. Triggering graceful"
                " teardown in background.",
                extra=self._log_extra("genesys_abrupt_teardown"),
            )
            self.disconnect_initiated = True
            coro = (
                self._teardown_v2_drop()
                if self._is_v2_mode()
                else self.call.hangup()
            )
            self._teardown_task = _create_detached_task(coro)
            return
        if self._is_v2_mode() and self.call is not None:
            self._teardown_task = _create_detached_task(
                self._teardown_v2_drop()
            )

    def _cancel_timed_close(self) -> None:
        """Cancels any pending post-close timed WebSocket close task."""
        task = self._timed_close_task
        self._timed_close_task = None
        if task is not None and not task.done():
            task.cancel()

    def _on_connection_finished(self) -> None:
        self._cancel_timed_close()
        logger.info(
            "Genesys connection loop finished. Cleaning up CES connection.",
            extra=self._log_extra("genesys_connection_cleanup"),
        )
        if self.is_probe:
            self._log_probe_call_end()
            return
        self._cleanup_non_probe_finish()

    def _cleanup_non_probe_finish(self) -> None:
        if self._teardown_task and not self._teardown_task.done():
            logger.info(
                "Background teardown task running asynchronously. Exiting"
                " connection loop.",
                extra=self._log_extra("genesys_teardown_running"),
            )
        self._schedule_drop_teardown()

    async def _parse_text_json(self, message: str) -> dict[str, Any] | None:
        """Logs raw inbound frame and decodes JSON; sends error on failure."""
        logger.info(
            "Received text message from Genesys",
            extra=self._log_extra(
                "genesys_recv", {"data": redaction.redact(message)}
            ),
        )
        try:
            return json.loads(message)
        except json.JSONDecodeError:
            logger.error(
                "Error decoding JSON from Genesys",
                extra=self._log_extra(
                    "genesys_json_decode_error", {"message": message}
                ),
            )
            await self.send_disconnect("error", "Invalid JSON received")
            return None

    def _accept_inbound_frame(
        self, message_type: Any, data: Mapping[str, Any]
    ) -> bool:
        """Validates session id binding in v2 mode and updates seq state."""
        msg_id = data.get("id")
        if (
            self._is_v2_mode()
            and self.client_session_id is not None
            and msg_id != self.client_session_id
        ):
            self._handle_post_disconnect_text(message_type)
            return False
        self.last_client_sequence_number = data.get("seq")
        self.client_session_id = msg_id
        return True

    async def handle_text_message(self, message: str) -> None:
        """Handles one AudioHook text message."""
        data = await self._parse_text_json(message)
        if data is None:
            return
        message_type = data.get("type")
        logger.info(
            "Received Genesys message",
            extra=self._log_extra(
                "genesys_recv_parsed", {"message_type": message_type}
            ),
        )
        if not self._accept_inbound_frame(message_type, data):
            return
        await self._dispatch(message_type, data, len(message.encode("utf-8")))

    async def _on_ping(self, data: Mapping[str, Any]) -> None:
        del data
        logger.info(
            "Received 'ping' message from Genesys",
            extra=self._log_extra("genesys_recv_ping"),
        )
        await self.send_message(self._reply("pong"))

    async def _on_playback_event(
        self, message_type: str, data: Mapping[str, Any]
    ) -> None:
        logger.info(
            "Received %s from Genesys",
            message_type.replace("_", "-"),
            extra=self._log_extra(
                f"genesys_recv_{message_type}", {"data": data}
            ),
        )
        if message_type == "playback_completed":
            self.call.on_playback_completed()

    async def _on_update(self, data: Mapping[str, Any]) -> None:
        logger.info(
            "Received update message from Genesys",
            extra=self._log_extra("genesys_recv_update", {"data": data}),
        )

    async def _on_error_frame(
        self, data: Mapping[str, Any], raw_bytes: int
    ) -> None:
        """Logs inbound AudioHook `error` frame via `genesys_recv_error`."""
        params = data.get("parameters")
        raw = params.get("code") if isinstance(params, Mapping) else None
        code = (
            raw if isinstance(raw, int) and not isinstance(raw, bool) else None
        )
        keys, truncated = _collect_key_paths(data)
        fields: dict[str, Any] = {
            "code": code,
            "keys": keys,
            "bytes": raw_bytes,
            "keys_truncated": truncated,
        }
        if settings.settings.log_unredacted_data:
            fields["data"] = dict(data)
        logger.warning(
            "Received error frame from Genesys",
            extra=self._log_extra("genesys_recv_error", fields),
        )

    def _handle_post_disconnect_text(self, message_type: Any) -> None:
        """Logs `genesys_unexpected_message`; once after shutdown disconnect."""
        if self._shutdown_disconnect_claimed:
            if self._shutdown_text_logged:
                return
            self._shutdown_text_logged = True
        state = self.call.state.value if self.call is not None else "closed"
        extra = self._log_extra(
            "genesys_unexpected_message",
            {"message_type": _safe_message_type(message_type), "state": state},
        )
        logger.warning("Ignored unexpected Genesys text message", extra=extra)

    async def _run_timed_close(self, delay_s: float) -> None:
        """Waits `delay_s` on injected clock then closes socket with 1000."""
        await self._clock.sleep(delay_s)
        with contextlib.suppress(websockets.exceptions.ConnectionClosed):
            await self.websocket.close(1000, "")

    def _schedule_timed_close(self, delay_s: float) -> None:
        """Schedules post-close 1000 WebSocket close outside `call_end.code`."""
        if (
            self._timed_close_task is not None
            and not self._timed_close_task.done()
        ):
            return
        self._timed_close_task = asyncio.create_task(
            self._run_timed_close(delay_s)
        )

    async def _dispatch_known(
        self, message_type: str, data: Mapping[str, Any], raw_bytes: int
    ) -> bool:
        """Dispatches known AudioHook message types; False if unknown."""
        handlers: Mapping[str, Callable[[], Coroutine[Any, Any, None]]] = {
            "open": lambda: self._on_open(data.get("parameters", {})),
            "ping": lambda: self._on_ping(data),
            "dtmf": lambda: self._on_dtmf(data),
            "close": self._on_close,
            "update": lambda: self._on_update(data),
            "error": lambda: self._on_error_frame(data, raw_bytes),
            "playback_started": lambda: self._on_playback_event(
                message_type, data
            ),
            "playback_completed": lambda: self._on_playback_event(
                message_type, data
            ),
            "paused": lambda: self._on_pause_state(message_type, data),
            "resumed": lambda: self._on_pause_state(message_type, data),
            "discarded": lambda: self._on_pause_state(message_type, data),
        }
        handler = handlers.get(message_type)
        if handler is None:
            return False
        await handler()
        return True

    async def _dispatch(
        self, message_type: str, data: dict[str, Any], raw_bytes: int
    ) -> None:
        if (
            self._is_v2_mode()
            and self.disconnect_initiated
            and not self.is_probe
            and message_type != "close"
        ):
            self._handle_post_disconnect_text(message_type)
            return
        if await self._dispatch_known(message_type, data, raw_bytes):
            return
        logger.info(
            "Received unhandled message type from Genesys",
            extra=self._log_extra(
                "genesys_recv_unhandled",
                {"message_type": message_type, "data": data},
            ),
        )

    async def _on_pause_state(
        self, message_type: str, data: Mapping[str, Any]
    ) -> None:
        logger.info(
            "Received '%s' message from Genesys",
            message_type,
            extra=self._log_extra(
                f"genesys_recv_{message_type}", {"data": data}
            ),
        )
        if message_type == "paused":
            self.call.pause()
        elif message_type == "resumed":
            await self.call.resume()

    def _reply(
        self, message_type: str, parameters: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        reply = {
            "type": message_type,
            "version": "2",
            "id": self.client_session_id,
            "clientseq": self.last_client_sequence_number,
        }
        if parameters is not None:
            reply["parameters"] = dict(parameters)
        return reply

    def _parse_initial_message(self, raw_vars: Mapping[str, Any]) -> Any | None:
        """Parses optional `_initial_message` JSON, keeping raw on warning."""
        if "_initial_message" not in raw_vars:
            return None
        raw = raw_vars["_initial_message"]
        try:
            return json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            data = {"data": redaction.redact_value(str(raw))}
            extra = self._log_extra("genesys_config_warning", data)
            logger.warning("Invalid _initial_message JSON", extra=extra)
            return raw

    def _build_session_start(
        self, parameters: Mapping[str, Any]
    ) -> base.SessionStart:
        """Builds a mode-neutral `SessionStart` from Genesys `open` params."""
        rv = parameters.get("inputVariables") or {}
        force = settings.settings.force_adapter_session_id
        if "_session_id" in rv and not force:
            sid = str(rv["_session_id"])
            conv_id = sid
        else:
            conv_id = self.conversation_id
            default_sid = conv_id or self.adapter_session_id
            sid = self.adapter_session_id if force else default_sid
        return base.SessionStart(
            adapter_session_id=self.adapter_session_id,
            session_id=sid,
            genesys_conv_id=conv_id,
            input_variables=rv,
            initial_message=self._parse_initial_message(rv),
        )

    async def _run_setup_task(
        self, parameters: Mapping[str, Any], selected_media: Mapping[str, Any]
    ) -> None:
        """Runs backend prepare/open off the receive loop so close cancels."""
        del selected_media
        self._log_custom_config(parameters.get("customConfig"))
        start = self._build_session_start(parameters)
        self.conversation_id = start.genesys_conv_id
        try:
            if await self.call.start(start):
                logger.info(
                    "Genesys session opened",
                    extra=self._log_extra("genesys_open"),
                )
        finally:
            if self._setup_task is asyncio.current_task():
                self._setup_task = None

    def _on_setup_task_done(self, task: asyncio.Task[None]) -> None:
        """Logs unexpected setup errors by exc_type and fails setup closed."""
        if task.cancelled():
            return
        exc = task.exception()
        if exc is None:
            return
        logger.error(
            "Unexpected error in setup task",
            extra=self._log_extra(
                "genesys_error", {"exc_type": type(exc).__name__}
            ),
        )
        if (
            self.call is not None
            and self.call.state is call_session.CallState.OPENING
        ):
            _create_detached_task(self._fail_closed_setup_disconnect())

    async def _fail_closed_setup_disconnect(self) -> None:
        """Sends fixed setup-failure disconnect after an unexpected error."""
        if (
            self.call is None
            or self.call.state is not call_session.CallState.OPENING
        ):
            return
        try:
            await self.send_disconnect("error", info=base.INFO_SETUP_FAILED)
        except (OSError, RuntimeError, TimeoutError) as err:
            logger.warning(
                "Failed sending setup-failure disconnect to Genesys",
                extra=self._log_extra(
                    "genesys_send_error", {"exc_type": type(err).__name__}
                ),
            )

    async def _cancel_setup_task(self) -> None:
        """Cancels and awaits an in-flight setup task before backend abort."""
        task = self._setup_task
        self._setup_task = None
        if task is None or task.done() or task is asyncio.current_task():
            return
        task.cancel()
        await asyncio.wait((task,))

    def _probe_elapsed_ms(
        self, start: float | None, end: float | None
    ) -> int | None:
        if start is None or end is None:
            return None
        return max(0, round((end - start) * 1000))

    def _log_probe_call_end(self) -> None:
        """Marks probe disconnected and emits one validated `call_end`."""
        self.disconnect_initiated = True
        if self._probe_end_emitted:
            return
        self._probe_end_emitted = True
        record = call_session.CallEndRecord(cause="probe")
        now = self._clock.now()
        dur = self._probe_elapsed_ms(self._probe_started_at, now) or 0
        setup_ms = self._probe_elapsed_ms(
            self._probe_started_at, self._probe_opened_at
        )
        fields = {
            "cause": record.cause,
            "code": record.code,
            "sys_error": record.sys_error,
            "duration_ms": dur,
            "setup_ms": setup_ms,
            "agent_idle_ms": None,
            "end_kind": record.end_kind,
        }
        logger.info("Call ended", extra=self._log_extra("call_end", fields))

    def _select_offered_media(
        self, parameters: Mapping[str, Any]
    ) -> dict[str, Any] | None:
        """Logs media offer and selects compatible PCMU 8 kHz media."""
        offered_media = parameters.get("media") or []
        selected_media = select_media(offered_media)
        logger.info(
            "Genesys media offer",
            extra=self._log_extra(
                "genesys_media_offer",
                {"offered_media": offered_media, "selected": selected_media},
            ),
        )
        return selected_media

    def _on_duplicate_open(self) -> None:
        """Logs unexpected duplicate `open` in v2 mode without re-opening."""
        if self._is_v2_mode():
            self._handle_post_disconnect_text("open")

    async def _reject_open_while_draining(self) -> None:
        """Disconnects late `open` after SIGTERM with `INSTANCE_SHUTDOWN`."""
        if self.call is None or not self.call.close_rejected_open():
            return
        try:
            await self.send_disconnect(
                "completed",
                output_variables={
                    "SYS_ERROR": base.SYS_ERROR_INSTANCE_SHUTDOWN
                },
            )
        finally:
            self.call.emit_rejected_open_end()

    async def _accept_open(self, parameters: Mapping[str, Any]) -> None:
        """Selects media for a non-draining `open` and routes to probe/setup."""
        self.conversation_id = parameters.get("conversationId")
        selected_media = self._select_offered_media(parameters)
        if not selected_media:
            await self.send_disconnect("error", base.INFO_NO_COMPATIBLE_MEDIA)
            return
        self._selected_media = selected_media
        await self._route_open(parameters, selected_media)

    async def _on_open(self, parameters: Mapping[str, Any]) -> None:
        """Orchestrates AudioHook `open`: dedup, drain, media, probe, setup."""
        if self._open_received:
            self._on_duplicate_open()
            return
        self._open_received = True
        if self._is_draining():
            await self._reject_open_while_draining()
            return
        await self._accept_open(parameters)

    async def _route_open(
        self, parameters: Mapping[str, Any], selected_media: Mapping[str, Any]
    ) -> None:
        """Routes validated `open` to probe, v2 setup task, or legacy open."""
        if self.conversation_id == PROBE_CONVERSATION_ID:
            await self._finish_probe_open(parameters, selected_media)
            return
        if self._open_calls is not None:
            self._open_calls.register(self)
        if self._is_v2_mode():
            task = asyncio.create_task(
                self._run_setup_task(parameters, selected_media)
            )
            task.add_done_callback(self._on_setup_task_done)
            self._setup_task = task
            return
        await self._run_legacy_open(parameters, selected_media)

    async def _finish_probe_open(
        self, parameters: Mapping[str, Any], selected_media: Mapping[str, Any]
    ) -> None:
        """Replies `opened` to a connection probe without opening a backend."""
        self.is_probe = True
        self._probe_started_at = self._clock.now()
        logger.info(
            "Connection Probe detected (Null UUID). Skipping CES connection.",
            extra=self._log_extra("genesys_probe"),
        )
        self._log_custom_config(parameters.get("customConfig"))
        await self._send_opened_frame(selected_media)
        self._probe_opened_at = self._clock.now()
        if self._open_calls is not None:
            self._open_calls.unregister(self)
        if self._is_v2_mode():
            self._schedule_timed_close(TIMED_CLOSE_PROBE_S)

    async def _run_legacy_open(
        self, parameters: Mapping[str, Any], selected_media: Mapping[str, Any]
    ) -> None:
        """Legacy open path retained until the v2 switchover."""
        started = await self.call.start(
            parameters.get("inputVariables"), self.conversation_id
        )
        self.conversation_id = self.call.genesys_conv_id
        if not started:
            return
        logger.info(
            "Genesys session opened", extra=self._log_extra("genesys_open")
        )
        self._log_custom_config(parameters.get("customConfig"))
        await self._send_opened_frame(selected_media)

    async def send_opened(self) -> None:
        """Sends AudioHook `opened` echoing the negotiated `selected_media`."""
        if self._selected_media is None:
            raise RuntimeError("Cannot send opened before media selection.")
        await self._send_opened_frame(self._selected_media)

    async def send_closed(self) -> None:
        """Sends AudioHook `closed` acknowledgement frame to Genesys."""
        closed_message = self._reply("closed", {})
        logger.info(
            "Sending 'closed' message to Genesys",
            extra=self._log_extra(
                "genesys_send_closed",
                {"closed_message": redaction.redact(closed_message)},
            ),
        )
        await self.send_message(closed_message)
        if self._is_v2_mode() and not self.is_probe:
            self._schedule_timed_close(TIMED_CLOSE_NORMAL_S)

    async def _send_opened_frame(
        self, selected_media: Mapping[str, Any]
    ) -> None:
        """Sends AudioHook `opened` frame echoing `selected_media`."""
        opened_message = self._reply(
            "opened", {"startPaused": False, "media": [selected_media]}
        )
        logger.info(
            "Sending 'opened' message to Genesys",
            extra=self._log_extra(
                "genesys_send_opened", {"opened_msg": opened_message}
            ),
        )
        await self.send_message(opened_message)

    def _log_custom_config(self, custom_config_str: str | None) -> None:
        if not custom_config_str:
            return
        logger.info(
            "Found customConfig from Genesys",
            extra=self._log_extra(
                "genesys_custom_config",
                {"custom_config_str": custom_config_str},
            ),
        )
        try:
            custom_config = json.loads(custom_config_str)
        except json.JSONDecodeError:
            logger.error(
                "Error decoding customConfig JSON",
                extra=self._log_extra(
                    "genesys_custom_config_error",
                    {"custom_config": custom_config_str},
                ),
            )
            return
        if not isinstance(custom_config, dict):
            logger.warning(
                "Custom config is not a dict",
                extra=self._log_extra(
                    "genesys_custom_config", {"custom_config": custom_config}
                ),
            )
            return
        for key, value in custom_config.items():
            logger.info(
                "Custom config item",
                extra=self._log_extra(
                    "genesys_custom_config", {"key": key, "value": value}
                ),
            )

    async def _on_dtmf(self, data: Mapping[str, Any]) -> None:
        logger.info(
            "Received 'dtmf' message from Genesys",
            extra=self._log_extra("genesys_recv_dtmf"),
        )
        digit = data.get("parameters", {}).get("digit")
        if not digit:
            logger.warning(
                "Received DTMF message without digit",
                extra=self._log_extra(
                    "genesys_recv_dtmf_missing", {"data": data}
                ),
            )
            return
        logger.info(
            "Received DTMF from Genesys",
            extra=self._log_extra(
                "genesys_recv_dtmf", {"digit": redaction.redact_value(digit)}
            ),
        )
        await self.call.send_dtmf(digit)

    async def _finish_probe_close(self) -> None:
        """Sends `closed` and emits probe `call_end` on Genesys `close`."""
        await self.send_closed()
        self._log_probe_call_end()

    async def _on_close_v2(self) -> None:
        """Routes v2 Genesys `close` so `CallSession` owns `closed`."""
        self.disconnect_initiated = True
        if self.is_probe:
            await self._finish_probe_close()
            return
        await self._cancel_setup_task()
        if self.call is not None:
            await self.call.hangup(send_closed=True)

    async def _on_close_legacy(self) -> None:
        """Handles legacy Genesys `close` until v2 switchover."""
        if self.is_probe:
            await self._finish_probe_close()
            return
        await self.call.stop_audio()
        if not self.disconnect_initiated:
            self.disconnect_initiated = True
            self._teardown_task = _create_detached_task(self.call.hangup())
        await self.send_closed()

    async def _on_close(self) -> None:
        logger.info(
            "Received 'close' message from Genesys",
            extra=self._log_extra("genesys_recv_closed"),
        )
        if self._is_v2_mode():
            await self._on_close_v2()
            return
        await self._on_close_legacy()

    @staticmethod
    def _build_disconnect_params(
        reason: str,
        info: str | None,
        output_variables: Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        parameters: dict[str, Any] = {"reason": reason}
        if info:
            parameters["info"] = info
        if output_variables:
            parameters["outputVariables"] = {
                key: (
                    value
                    if isinstance(value, str)
                    else json.dumps(value, default=str)
                )
                for key, value in output_variables.items()
            }
        return parameters

    async def _close_legacy_call_for_disconnect(self) -> None:
        if self.call is None or self._is_v2_mode():
            return
        logger.info(
            "Stopping audio and clearing queues...",
            extra=self._log_extra("genesys_disconnect_audio_drain"),
        )
        await self.call.close()
        logger.info(
            "Audio queues cleared and tasks cleaned up.",
            extra=self._log_extra("genesys_disconnect_audio_drain"),
        )

    def _claim_disconnect(
        self, output_variables: Mapping[str, Any] | None
    ) -> bool:
        if self.disconnect_initiated:
            logger.info(
                "Disconnect already in progress, skipping duplicate call",
                extra=self._log_extra("genesys_disconnect_duplicate"),
            )
            return False
        self.disconnect_initiated = True
        if (
            output_variables
            and output_variables.get("SYS_ERROR")
            == base.SYS_ERROR_INSTANCE_SHUTDOWN
        ):
            self._shutdown_disconnect_claimed = True
        return True

    async def send_disconnect(
        self,
        reason: str = "completed",
        info: str | None = None,
        output_variables: Mapping[str, Any] | None = None,
    ) -> bool:
        """Sends AudioHook `disconnect`; returns True if written to socket.

        Args:
          reason: AudioHook disconnect reason (`completed`, `error`, etc.).
          info: Optional fixed caller-facing info string.
          output_variables: Optional key/value map forwarded to Architect.
        """
        if not self._claim_disconnect(output_variables):
            return False
        logger.info(
            "Preparing to send disconnect",
            extra=self._log_extra(
                "genesys_disconnect_start",
                {
                    "reason": reason,
                    "info": info,
                    "output_variables": (
                        sorted(output_variables) if output_variables else None
                    ),
                },
            ),
        )
        msg = self._reply(
            "disconnect",
            self._build_disconnect_params(reason, info, output_variables),
        )
        await self._close_legacy_call_for_disconnect()
        logger.info(
            "Sending disconnect message to Genesys",
            extra=self._log_extra(
                "genesys_send_disconnect",
                {"disconnect_message": redaction.redact(msg)},
            ),
        )
        sent = await self.send_message(msg)
        if self._is_v2_mode() and sent:
            self._schedule_timed_close(TIMED_CLOSE_NORMAL_S)
        return sent

    def get_next_server_sequence_number(self) -> int:
        """Increments and returns the server sequence number."""
        self.last_server_sequence_number += 1
        return self.last_server_sequence_number

    def _log_ignored_binary(self) -> None:
        """Logs ignored binary frames; once per call after shutdown."""
        if self._shutdown_disconnect_claimed:
            if self._shutdown_binary_logged:
                return
            self._shutdown_binary_logged = True
        logger.info(
            "GenesysWS: Ignoring binary message during disconnect",
            extra=self._log_extra("genesys_ignore_binary"),
        )

    async def handle_binary_message(self, message: bytes) -> None:
        """Forwards caller audio to the call.

        Args:
          message: PCMU audio at 8 kHz.
        """
        if self.disconnect_initiated:
            self._log_ignored_binary()
            return
        if logger.isEnabledFor(logging.DEBUG):
            logger.debug(
                "GenesysWS: Received binary message",
                extra=self._log_extra(
                    "genesys_recv_binary", {"audio_size": len(message)}
                ),
            )
        if self.call:
            await self.call.send_audio(message)

    async def send_audio(self, chunk: bytes) -> None:
        """Sends one binary audio frame to Genesys (used by the pacer).

        Args:
          chunk: PCMU audio at 8 kHz.
        """
        await self.websocket.send(chunk)

    async def send_barge_in(self) -> None:
        """Sends the AudioHook `barge_in` event (TC-5.1).

        Genesys then discards the agent audio it has buffered; clearing the
        pacer alone leaves up to about 780 ms of stale audio playing.
        """
        event = self._reply(
            "event", {"entities": [{"type": "barge_in", "data": {}}]}
        )
        logger.info(
            "Sending barge_in event to Genesys",
            extra=self._log_extra("genesys_send_barge_in"),
        )
        await self.send_message(event)

    def audio_sink_open(self) -> bool:
        """Returns whether audio can still be sent to Genesys."""
        return (
            self.websocket is not None
            and self.websocket.state != protocol.State.CLOSED
        )

    async def send_message(self, message: dict[str, Any]) -> bool:
        """Sends a JSON control message with the 0.5 s send bound.

        Args:
          message: The message; `seq` is added.

        Returns:
          True if the frame was written to an open socket, False otherwise.

        Raises:
          Exception: Unexpected send errors are logged and re-raised.
            Connection drops and send timeouts are logged and swallowed.
        """
        if not self.websocket or self.websocket.state != protocol.State.OPEN:
            logger.debug(
                "Attempted to send message on non-open WebSocket",
                extra=self._log_extra(
                    "genesys_send_error", {"payload": redaction.redact(message)}
                ),
            )
            return False
        try:
            message["seq"] = self.get_next_server_sequence_number()
            logger.debug(
                "Sending message to Genesys",
                extra=self._log_extra(
                    "genesys_send", {"payload": redaction.redact(message)}
                ),
            )
            await self.websocket.send(
                json.dumps(message), timeout_s=CONTROL_SEND_TIMEOUT_S
            )
            return True
        except (
            RuntimeError,
            TimeoutError,
            websockets.exceptions.ConnectionClosed,
            starlette_websockets.WebSocketDisconnect,
        ) as err:
            logger.warning(
                "Connection dropped or stalled during send to Genesys",
                extra=self._log_extra(
                    "genesys_send_dropped", {"exc_type": type(err).__name__}
                ),
            )
            return False
        except Exception:
            logger.error(
                "Error sending message to Genesys",
                exc_info=True,
                extra=self._log_extra(
                    "genesys_send_error", {"payload": redaction.redact(message)}
                ),
            )
            raise

    async def send_error_report(
        self,
        error_type: str,
        error_message: str,
        source: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        """Sends an error report to Genesys unless a disconnect is underway.

        Args:
          error_type: Short error category.
          error_message: Human-readable description.
          source: Where the error happened.
          details: Extra details.
        """
        payload: dict[str, Any] = {
            "errorType": error_type,
            "errorMessage": error_message,
        }
        if source:
            payload["source"] = source
        if details:
            payload["details"] = dict(details)
        if self.disconnect_initiated:
            logger.debug(
                "Suppressing error report due to disconnect in progress.",
                extra=self._log_extra("genesys_error_report_suppress"),
            )
            return
        data_message = {
            "type": "data",
            "payload": {"type": "errorReport", "payload": payload},
        }
        try:
            await self.send_message(data_message)
        except Exception:  # pylint: disable=broad-exception-caught
            logger.error(
                "Failed to send error report to Genesys",
                exc_info=True,
                extra=self._log_extra(
                    "genesys_error_report_failed", {"errorType": error_type}
                ),
            )
            return
        logger.info(
            "Sent error report to Genesys",
            extra=self._log_extra(
                "genesys_send_error_report",
                {
                    "errorType": error_type,
                    "errorMessage": error_message,
                    "details": details,
                },
            ),
        )
