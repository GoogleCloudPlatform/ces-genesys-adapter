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

"""Unit tests for CES WebSocket message translation and close mapping."""

# pylint: disable=protected-access

import asyncio
import base64
import dataclasses
import json
import unittest
from unittest import mock

import pytest
import websockets
from websockets import datastructures as ws_headers
from websockets import http11 as ws_http11
from websockets import protocol

from src import call_session
from src import detached_tasks
from src import genesys_ws
from src.backends import base
from src.backends import ces_websocket
from tests.fakes import ces_server
from tests.fakes import clock as fake_clock
from tests.fakes import genesys_peer
from tests.fakes import harness
from tests.fakes import telemetry

_AGENT = "projects/p1/locations/us/apps/app1"
_DEPLOY = f"{_AGENT}/deployments/dep1"


def _log_extra(log_type: str, data=None) -> dict:
    return {"log_type": log_type, **(data or {})}


def _backend_with_fake_deps():
    auth, dial = ces_server.FakeCesAuthClient(), ces_server.RefusingCesConnect()
    deps = ces_websocket.CesBackendDeps(connect=dial, auth_client=auth)
    return ces_websocket.CesWebSocketBackend(_log_extra, deps=deps), deps


def _verify_prepare(cap, deps, *, log_type, field, warnings, absent) -> None:
    cap.verify_events([log_type])
    last = [e for e in cap.events if e.log_type == log_type][-1]
    assert last.record.get("field") == field, cap.dump_once()
    warns = sum(e.level == "WARNING" for e in cap.events)
    assert warns == warnings, cap.dump_once()
    assert absent not in str(cap.events), cap.dump_once()
    assert deps.auth_client.token_calls == 0, cap.dump_once()
    assert deps.connect.calls == 0, cap.dump_once()


@pytest.fixture(name="log_capture")
def _log_capture_fixture():
    cap = telemetry.LogCapture("src.backends.ces_websocket").attach()
    yield cap
    cap.detach()


def _backend_receiving(message) -> ces_websocket.CesWebSocketBackend:
    """Returns a backend whose socket yields one message or raises it."""
    backend = ces_websocket.CesWebSocketBackend(lambda *_: {})
    socket = mock.AsyncMock()
    if isinstance(message, BaseException):
        socket.recv.side_effect = message
    else:
        socket.recv.return_value = json.dumps(message)
    backend._websocket = socket  # pylint: disable=protected-access
    return backend


class TranslateTest(unittest.IsolatedAsyncioTestCase):

    async def _receive(self, message) -> base.BackendEvent | None:
        return await _backend_receiving(message).receive()

    async def test_audio(self):
        audio = base64.b64encode(b"\x01\x02").decode()

        event = await self._receive({"sessionOutput": {"audio": audio}})

        self.assertEqual(event, base.AudioOut(b"\x01\x02"))

    async def test_interruption_takes_precedence(self):
        event = await self._receive(
            {"interruptionSignal": {}, "sessionOutput": {"text": "hi"}}
        )

        self.assertEqual(event, base.BargeIn())

    async def test_text(self):
        event = await self._receive({"sessionOutput": {"text": "hello"}})

        self.assertEqual(event, base.AgentText("hello"))

    async def test_end_session_params(self):
        event = await self._receive(
            {"endSession": {"metadata": {"params": {"a": "b"}}}}
        )

        self.assertEqual(event, base.EndOfInteraction({"a": "b"}))

    async def test_end_session_without_params(self):
        event = await self._receive({"endSession": {}})

        self.assertEqual(event, base.EndOfInteraction({}))

    async def test_go_away(self):
        event = await self._receive({"goAway": {}})

        self.assertEqual(event, base.Rollover("goAway"))

    async def test_recognition_result_needs_no_action(self):
        self.assertIsNone(await self._receive({"recognitionResult": {}}))

    async def test_unknown_message_needs_no_action(self):
        self.assertIsNone(await self._receive({"somethingNew": {}}))

    async def test_invalid_json_is_a_backend_error(self):
        backend = _backend_receiving({})
        backend._websocket.recv.return_value = "not json"  # pylint: disable=protected-access

        event = await backend.receive()

        self.assertIsInstance(event, base.BackendError)
        self.assertTrue(event.message.startswith("CES Listen Error"))

    async def test_close_frame_maps_to_stream_ended(self):
        close_frame = websockets.frames.Close(1011, "RESOURCE_EXHAUSTED")
        error = websockets.exceptions.ConnectionClosedError(close_frame, None)

        event = await self._receive(error)

        self.assertEqual(event.code, 1011)
        self.assertFalse(event.clean)
        self.assertEqual(event.sys_error, "CES_RESOURCE_EXHAUSTED")

    async def test_missing_close_frame_is_abnormal(self):
        error = websockets.exceptions.ConnectionClosedError(None, None)

        event = await self._receive(error)

        self.assertEqual(event.code, 1006)
        self.assertIsNone(event.sys_error)


class CloseSysErrorTest(unittest.TestCase):

    def test_mapping(self):
        cases = [
            (1011, "resource_exhausted", "CES_RESOURCE_EXHAUSTED"),
            (1011, "internal", None),
            (1007, "Timed out waiting for 30s", "CES_UNSUPPORTED_PAYLOAD"),
            (1008, "aborted", None),
        ]
        for code, reason, expected in cases:
            with self.subTest(code=code, reason=reason):
                self.assertEqual(
                    ces_websocket.close_sys_error(code, reason), expected
                )


class LocationFromAgentIdTest(unittest.TestCase):

    def test_location(self):
        self.assertEqual(
            ces_websocket.location_from_agent_id(
                "projects/p/locations/eu/apps/a"
            ),
            "eu",
        )

    def test_missing_location(self):
        self.assertIsNone(ces_websocket.location_from_agent_id("projects/p"))


def test_outcome_enum_unspecified_zero_and_error_fields():
    """Outcome unspecified is 0/fatal; open and backend errors keep fields."""
    open_err = base.BackendOpenError(
        base.INFO_SETUP_FAILED,
        retryable=True,
        code="http_429",
        sys_error=base.SYS_ERROR_RESOURCE_EXHAUSTED,
        is_availability_error=False,
    )
    event = base.BackendError(
        code="1011",
        sys_error=base.SYS_ERROR_RESOURCE_EXHAUSTED,
        is_availability_error=False,
        caller_info=base.INFO_SESSION_ENDED_UNEXPECTEDLY,
    )
    assert base.Outcome.OUTCOME_UNSPECIFIED == 0
    assert vars(open_err) == {
        "caller_info": base.INFO_SETUP_FAILED,
        "retryable": True,
        "code": "http_429",
        "sys_error": base.SYS_ERROR_RESOURCE_EXHAUSTED,
        "is_availability_error": False,
    }
    assert event == base.BackendError(
        code="1011",
        sys_error=base.SYS_ERROR_RESOURCE_EXHAUSTED,
        is_availability_error=False,
        caller_info=base.INFO_SESSION_ENDED_UNEXPECTEDLY,
        outcome=base.Outcome.OUTCOME_UNSPECIFIED,
    )


def _legacy_dtmf_fail_session():
    """Returns a CallSession with real GenesysWS and failing CES send_dtmf."""

    async def fail_send(message: str | bytes) -> None:
        del message
        raise RuntimeError("secret-dtmf-err")

    sock = genesys_peer.FakeGenesysSocket()
    deps = genesys_ws.GenesysDeps(
        detached_tasks=detached_tasks.DetachedTaskTracker()
    )
    genesys = genesys_ws.GenesysWS(sock, "adapter-1", deps=deps)
    backend = ces_websocket.CesWebSocketBackend(_log_extra)
    backend._websocket = ces_server.FakeCesTransport(on_send=fail_send)
    return (
        call_session.CallSession(genesys, "adapter-1", backend),
        genesys,
        sock,
    )


@pytest.mark.asyncio
async def test_legacy_send_dtmf_failure_sends_one_error_report_and_stays_open():
    """Legacy send_dtmf stays open and sends one DTMF_FAILURE errorReport.

    Stage 0 GenesysWS.send_error_report still adds the legacy source field
    until the later AudioHook wire-framing change removes it, so the strict
    Genesys socket fake records that single errorReport as one wire violation.
    """
    session, genesys, sock = _legacy_dtmf_fail_session()
    await asyncio.wait_for(session.send_dtmf("5"), timeout=5.0)
    assert not genesys.disconnect_initiated
    assert not sock.messages("disconnect")
    assert sock.violations == [
        "Invalid errorReport payload: {'errorType': 'DTMF_FAILURE',"
        " 'errorMessage': 'Failed to send DTMF',"
        " 'source': 'CESWS.send_dtmf'}"
    ]


def test_session_start_mode_neutral_and_ces_session_id_property():
    """prepare(SessionStart) sets ces_session_id and agent_session_id."""
    backend, _ = _backend_with_fake_deps()
    backend.prepare(
        base.SessionStart(
            session_id="s42", input_variables={"_deployment_id": _DEPLOY}
        )
    )
    assert backend.ces_session_id == f"{_AGENT}/sessions/s42"
    assert backend.agent_session_id == backend.ces_session_id


def test_prepare_rejects_missing_agent_and_deployment_id_before_any_network_io(
    log_capture,
):
    """Missing agent and deployment fails in prepare before any RPC."""
    backend, deps = _backend_with_fake_deps()
    with pytest.raises(base.BackendInputError) as exc_info:
        backend.prepare(
            base.SessionStart(session_id="s1", input_variables={"x": "canary"})
        )
    assert exc_info.value.caller_info == base.INFO_MISSING_AGENT_OR_DEPLOYMENT
    _verify_prepare(
        log_capture,
        deps,
        log_type="input_error",
        field="_deployment_id",
        warnings=1,
        absent="canary",
    )


def test_prepare_ignores_profile_id_without_echo_or_network_io(log_capture):
    """Ignored _conversation_profile_id logs field only without network I/O."""
    backend, deps = _backend_with_fake_deps()
    backend.prepare(
        base.SessionStart(
            session_id="s2",
            input_variables={
                "_agent_id": _AGENT,
                "_conversation_profile_id": "sec-77",
            },
        )
    )
    _verify_prepare(
        log_capture,
        deps,
        log_type="input_ignored",
        field="_conversation_profile_id",
        warnings=0,
        absent="sec-77",
    )
    assert backend.ces_session_id == f"{_AGENT}/sessions/s2"
    assert backend.agent_session_id == backend.ces_session_id


_EX = base.SYS_ERROR_RESOURCE_EXHAUSTED
_UN = base.SYS_ERROR_UNSUPPORTED_PAYLOAD
_FA = base.Outcome.FATAL
_RW = base.Outcome.RESTART_WARN


def _http_err(status: int):
    return websockets.exceptions.InvalidStatus(
        ws_http11.Response(status, "canary", ws_headers.Headers())
    )


def _ws_close_err(*, code: int, reason: str):
    return websockets.exceptions.ConnectionClosedError(
        websockets.frames.Close(code, reason), None
    )


def _open_spec(
    *,
    retryable: bool,
    code: str | None,
    is_availability_error: bool,
    sys_error: str | None = None,
) -> dict:
    return {
        "caller_info": base.INFO_SETUP_FAILED,
        "retryable": retryable,
        "code": code,
        "sys_error": sys_error,
        "is_availability_error": is_availability_error,
    }


@pytest.mark.parametrize(
    ("err", "expected"),
    [
        (
            ces_websocket._AttemptDeadlineError("canary"),
            _open_spec(
                retryable=True,
                code="DEADLINE_EXCEEDED",
                is_availability_error=True,
            ),
        ),
        (
            ces_websocket._AuthFetchError(is_timeout=True),
            _open_spec(
                retryable=True,
                code="DEADLINE_EXCEEDED",
                is_availability_error=True,
            ),
        ),
        (
            ces_websocket._AuthFetchError(is_timeout=False),
            _open_spec(retryable=False, code=None, is_availability_error=False),
        ),
        (
            TimeoutError("canary"),
            _open_spec(
                retryable=True,
                code="connect_timeout",
                is_availability_error=True,
            ),
        ),
        (
            OSError("canary"),
            _open_spec(
                retryable=True,
                code="network_error",
                is_availability_error=True,
            ),
        ),
        (
            _http_err(429),
            _open_spec(
                retryable=True,
                code="http_429",
                sys_error=_EX,
                is_availability_error=False,
            ),
        ),
        (
            _http_err(503),
            _open_spec(
                retryable=True, code="http_503", is_availability_error=True
            ),
        ),
        (
            _http_err(403),
            _open_spec(
                retryable=False, code="http_403", is_availability_error=False
            ),
        ),
        (
            _ws_close_err(code=1006, reason="canary"),
            _open_spec(retryable=True, code="1006", is_availability_error=True),
        ),
        (
            _ws_close_err(code=1011, reason="Exhausted"),
            _open_spec(
                retryable=True,
                code="1011",
                sys_error=_EX,
                is_availability_error=False,
            ),
        ),
        (
            _ws_close_err(code=1007, reason="bad"),
            _open_spec(
                retryable=False,
                code="1007",
                sys_error=_UN,
                is_availability_error=False,
            ),
        ),
    ],
)
def test_open_error_classifier_maps_setup_errors_to_the_fixed_retry_table(
    err, expected
):
    """Maps setup handshake errors to the fixed retry/code table."""
    got = ces_websocket.CesWebSocketBackend(_log_extra)._classify_open_error(
        err
    )
    assert vars(got) == expected
    assert "canary" not in str(got)


@dataclasses.dataclass(frozen=True, kw_only=True)
class _FirstCase:
    code: int
    reason: str
    sys_err: str | None
    avail: bool


@dataclasses.dataclass(frozen=True, kw_only=True)
class _CloseCase:
    code: int
    reason: str
    resume: bool
    sys_err: str | None
    retry: bool
    outcome: base.Outcome
    avail: bool


_FIRST_CASES = [
    _FirstCase(code=1011, reason="Quota EXHAUSTED", sys_err=_EX, avail=False),
    _FirstCase(code=1006, reason="", sys_err=None, avail=True),
    _FirstCase(code=1007, reason="bad payload", sys_err=None, avail=False),
    _FirstCase(code=1000, reason="normal", sys_err=None, avail=False),
    _FirstCase(
        code=1011, reason="Service Unavailable", sys_err=None, avail=True
    ),
]
_CLOSE_CASES = [
    _CloseCase(
        code=1011,
        reason="Quota Exhausted",
        resume=True,
        sys_err=_EX,
        retry=True,
        outcome=_FA,
        avail=False,
    ),
    _CloseCase(
        code=1007,
        reason="bad",
        resume=True,
        sys_err=_UN,
        retry=False,
        outcome=_FA,
        avail=False,
    ),
    _CloseCase(
        code=1006,
        reason="",
        resume=True,
        sys_err=None,
        retry=True,
        outcome=_RW,
        avail=True,
    ),
    _CloseCase(
        code=1006,
        reason="",
        resume=False,
        sys_err=None,
        retry=True,
        outcome=_FA,
        avail=True,
    ),
    _CloseCase(
        code=1011,
        reason="Unavailable",
        resume=True,
        sys_err=None,
        retry=True,
        outcome=_RW,
        avail=True,
    ),
    _CloseCase(
        code=1011,
        reason="Deadline",
        resume=True,
        sys_err=None,
        retry=True,
        outcome=_FA,
        avail=True,
    ),
    _CloseCase(
        code=1011,
        reason="internal",
        resume=True,
        sys_err=None,
        retry=False,
        outcome=_FA,
        avail=True,
    ),
    _CloseCase(
        code=1000,
        reason="done",
        resume=True,
        sys_err=None,
        retry=False,
        outcome=_FA,
        avail=False,
    ),
]


@pytest.mark.parametrize("case", _FIRST_CASES)
def test_first_socket_close_maps_quota_and_setup_failures_no_retry(case):
    """Unconfirmed first-socket closes map to FATAL BackendError."""
    got = ces_websocket._classify_unconfirmed_first_close(
        case.code, case.reason
    )
    assert got == base.BackendError(
        str(case.code), case.sys_err, case.avail, base.INFO_SETUP_FAILED, _FA
    )


@pytest.mark.parametrize("case", _FIRST_CASES)
def test_first_socket_close_maps_quota_and_setup_failures_no_retry_open(case):
    """Unconfirmed first-socket closes map to non-retryable open error."""
    err = _ws_close_err(code=case.code, reason=case.reason)
    got = ces_websocket._first_socket_close_to_open_error(err)
    assert vars(got) == _open_spec(
        retryable=False,
        code=str(case.code),
        sys_error=case.sys_err,
        is_availability_error=case.avail,
    )


@pytest.mark.parametrize("case", _CLOSE_CASES)
def test_confirmed_close_classifiers_match_the_close_code_table(case):
    """Confirmed close classifier matches the close-code outcome table."""
    got = ces_websocket._classify_confirmed_close(
        case.code, case.reason, can_resume=case.resume
    )
    assert got == base.BackendError(
        str(case.code),
        case.sys_err,
        case.avail,
        base.INFO_SESSION_ENDED_UNEXPECTEDLY,
        case.outcome,
    )


@pytest.mark.parametrize("case", _CLOSE_CASES)
def test_confirmed_close_classifiers_match_the_close_code_table_sys_err(case):
    """close_sys_error maps quota 1011 and 1007 to SYS_ERROR values."""
    assert ces_websocket.close_sys_error(case.code, case.reason) == case.sys_err


@pytest.mark.parametrize("case", _CLOSE_CASES)
def test_confirmed_close_classifiers_match_the_close_code_table_retry(case):
    """is_retryable_rollover_close matches 1006 and retryable 1011 tokens."""
    assert (
        ces_websocket.is_retryable_rollover_close(case.code, case.reason)
        is case.retry
    )


@pytest.mark.parametrize(("code", "level"), [(1000, "INFO"), (1011, "WARNING")])
def test_log_close_raw_redacts_reason_and_sets_level(log_capture, code, level):
    """Logs ces_close_raw at INFO/WARNING with raw code and redacted reason."""
    ces_websocket.CesWebSocketBackend(_log_extra)._log_close_raw(code, "sec-42")
    log_capture.verify_events(["ces_close_raw"])
    assert log_capture.events[-1].level == level
    assert log_capture.events[-1].record["reason"] == "<REDACTED>"


async def _stop_active_slot(be: ces_websocket.CesWebSocketBackend) -> None:
    slot = be._active
    if slot is None:
        return
    slot.mark_retired()
    tasks = [t for t in (slot.quiet_task, slot.reader_task) if t]
    await ces_websocket._cancel_tasks(tasks)


def _activate_slot(
    transport: ces_server.FakeCesTransport,
) -> tuple[ces_websocket.CesWebSocketBackend, fake_clock.FakeClock]:
    clk = fake_clock.FakeClock()
    deps = ces_websocket.CesBackendDeps(clock=clk)
    be = ces_websocket.CesWebSocketBackend(_log_extra, deps=deps)
    be._activate_first_slot(transport)
    return be, clk


async def _run_short_stall_burst(count: int):
    sent_all = asyncio.Event()
    ping_now = asyncio.Event()
    pong_done = asyncio.Event()

    async def script(idx: int, ces: ces_server.FakeCesConnection) -> None:
        del idx
        await ces.wait_for(lambda m: "realtimeInput" in m)
        for i in range(count):
            b64 = base64.b64encode(i.to_bytes(2, "big")).decode("ascii")
            await ces.send({"sessionOutput": {"audio": b64}})
        sent_all.set()
        await ping_now.wait()
        await asyncio.wait_for(await ces.connection.ping(), 2.0)
        pong_done.set()

    async with ces_server.FakeCesServer(script) as srv:
        deps = ces_websocket.CesBackendDeps(
            auth_client=ces_server.FakeCesAuthClient()
        )
        be = ces_websocket.CesWebSocketBackend(
            _log_extra, srv.base_url, deps=deps
        )
        be.prepare(
            base.SessionStart(
                session_id="s1", input_variables={"_deployment_id": _DEPLOY}
            )
        )
        await be.open(deadline=None)
        try:
            clk = fake_clock.FakeClock()
            await asyncio.wait_for(sent_all.wait(), 2.0)
            while be._receive_queue.qsize() < 256:
                await clk.sleep(0)
            for _ in range(10):
                await clk.sleep(0)
            stalled_open = be.is_connected()
            held_qsize = be._receive_queue.qsize()
            ping_now.set()
            got = [(await be.receive()).audio for _ in range(count)]
            await asyncio.wait_for(pong_done.wait(), 2.0)
            state = {
                "held_qsize": held_qsize,
                "stalled_open": stalled_open,
                "drained_open": be.is_connected(),
                "pong_ok": pong_done.is_set(),
            }
            return state, got
        finally:
            await be.abort()


@pytest.mark.asyncio
async def test_receive_queue_holds_frames_through_short_consumer_stall():
    """Short consumer stall holds at 256, keeps socket open, loses 0 frames."""
    state, got = await asyncio.wait_for(_run_short_stall_burst(300), 5.0)
    harness.verify_contract_terms(
        state,
        expected={
            "held_qsize": 256,
            "stalled_open": True,
            "drained_open": True,
            "pong_ok": True,
        },
    )
    assert got == [i.to_bytes(2, "big") for i in range(300)]


async def _run_slot_confirmation() -> dict:
    be_quiet, clk_quiet = _activate_slot(ces_server.FakeCesTransport())
    try:
        await clk_quiet.advance(1.99)
        before = be_quiet._active.confirmed
        await clk_quiet.advance(0.01)
        after = be_quiet._active.confirmed
        quiet_timers = clk_quiet.pending_timers
    finally:
        await _stop_active_slot(be_quiet)
    delivered = asyncio.Event()

    async def send_one_frame() -> str:
        if not delivered.is_set():
            delivered.set()
            return json.dumps({"sessionOutput": {"turnCompleted": True}})
        await asyncio.Event().wait()
        return ""

    be_frame, clk_frame = _activate_slot(
        ces_server.FakeCesTransport(on_recv=send_one_frame)
    )
    try:
        await asyncio.wait_for(be_frame.receive(), 2.0)
        await clk_frame.sleep(0)
        frame_ok = be_frame._active.confirmed
        frame_timers = clk_frame.pending_timers
    finally:
        await _stop_active_slot(be_frame)
    return {
        "before_2s": before,
        "at_2s": after,
        "quiet_timers": quiet_timers,
        "on_frame": frame_ok,
        "frame_timers": frame_timers,
    }


@pytest.mark.asyncio
async def test_first_slot_confirms_at_2s_quiet_window_or_on_first_frame():
    """Slot stays unconfirmed at 1.99 s, confirms at 2.0 s or on first frame."""
    got = await asyncio.wait_for(_run_slot_confirmation(), 5.0)
    harness.verify_contract_terms(
        got,
        expected={
            "before_2s": False,
            "at_2s": True,
            "quiet_timers": 0,
            "on_frame": True,
            "frame_timers": 0,
        },
    )


async def _run_unconfirmed_first_close():
    async def drop_now() -> str:
        raise _ws_close_err(code=1006, reason="dropped")

    be, clk = _activate_slot(ces_server.FakeCesTransport(on_recv=drop_now))
    event = await asyncio.wait_for(be.receive(), 2.0)
    await clk.sleep(0)
    return event, {
        "connected": be.is_connected(),
        "timers": clk.pending_timers,
    }


@pytest.mark.asyncio
async def test_unconfirmed_first_socket_close_emits_fatal_setup_failed(
    log_capture,
):
    """Unconfirmed first-socket close emits FATAL with INFO_SETUP_FAILED."""
    ev, state = await asyncio.wait_for(_run_unconfirmed_first_close(), 5.0)
    assert ev == base.BackendError(
        "1006", None, True, base.INFO_SETUP_FAILED, _FA
    )
    harness.verify_contract_terms(
        state, expected={"connected": False, "timers": 0}, logs=log_capture
    )
    log_capture.verify_events(["ces_close_raw"])


async def _run_confirmed_close_after_end_session():
    steps = [
        json.dumps({"endSession": {}}),
        _ws_close_err(code=1000, reason="done"),
    ]

    async def recv_seq() -> str:
        item = steps.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    be, clk = _activate_slot(ces_server.FakeCesTransport(on_recv=recv_seq))
    first = await asyncio.wait_for(be.receive(), 2.0)
    second = await asyncio.wait_for(be.receive(), 2.0)
    await clk.sleep(0)
    return first, second, be.is_connected()


@pytest.mark.asyncio
async def test_confirmed_close_after_end_session_emits_stream_ended():
    """Confirmed close after endSession emits StreamEnded instead of error."""
    first, second, connected = await asyncio.wait_for(
        _run_confirmed_close_after_end_session(), 5.0
    )
    assert isinstance(first, base.EndOfInteraction)
    assert second == base.StreamEnded(code=1000)
    assert not connected


def _drop_1006_transport(gate: asyncio.Event) -> ces_server.FakeCesTransport:
    async def wait_then_drop() -> str:
        await gate.wait()
        raise _ws_close_err(code=1006, reason="")

    return ces_server.FakeCesTransport(on_recv=wait_then_drop)


async def _run_confirmed_1006_twice():
    gates = [asyncio.Event(), asyncio.Event()]
    be, clk = _activate_slot(_drop_1006_transport(gates[0]))
    await clk.advance(ces_websocket.CONFIRM_QUIET_WINDOW_S)
    gates[0].set()
    ev1 = await asyncio.wait_for(be.receive(), 2.0)
    be._rollover.reset()
    be._activate_first_slot(_drop_1006_transport(gates[1]))
    await clk.advance(ces_websocket.CONFIRM_QUIET_WINDOW_S)
    gates[1].set()
    ev2 = await asyncio.wait_for(be.receive(), 2.0)
    return ev1, ev2, be.is_connected()


@pytest.mark.asyncio
async def test_confirmed_1006_emits_restart_warn_once_then_fatal():
    """Confirmed 1006 emits RESTART_WARN once, then FATAL on second loss."""
    ev1, ev2, connected = await asyncio.wait_for(
        _run_confirmed_1006_twice(), 5.0
    )
    assert ev1 == base.BackendError(
        "1006", None, True, base.INFO_SESSION_ENDED_UNEXPECTEDLY, _RW
    )
    assert ev2 == base.BackendError(
        "1006", None, True, base.INFO_SESSION_ENDED_UNEXPECTEDLY, _FA
    )
    assert not connected


async def _open_fake_transport(
    transport: ces_server.FakeCesTransport,
) -> tuple[ces_websocket.CesWebSocketBackend, fake_clock.FakeClock]:
    clk = fake_clock.FakeClock()

    async def dial(uri: str, **kwargs):
        del uri, kwargs
        return transport

    deps = ces_websocket.CesBackendDeps(
        connect=dial, auth_client=ces_server.FakeCesAuthClient(), clock=clk
    )
    be = ces_websocket.CesWebSocketBackend(_log_extra, deps=deps)
    be.prepare(
        base.SessionStart(
            session_id="s1", input_variables={"_deployment_id": _DEPLOY}
        )
    )
    await be.open(deadline=None)
    return be, clk


async def _run_stalled_open_attempt(
    *, deadline: float | None, expected_s: float
):
    async def hang_setup(msg: str | bytes) -> None:
        del msg
        await asyncio.Event().wait()

    tr = ces_server.FakeCesTransport(on_send=hang_setup)
    clk = fake_clock.FakeClock()

    async def dial(uri: str, **kwargs):
        del uri, kwargs
        return tr

    deps = ces_websocket.CesBackendDeps(
        connect=dial, auth_client=ces_server.FakeCesAuthClient(), clock=clk
    )
    be = ces_websocket.CesWebSocketBackend(_log_extra, deps=deps)
    be.prepare(
        base.SessionStart(
            session_id="s1", input_variables={"_deployment_id": _DEPLOY}
        )
    )
    task = asyncio.create_task(be.open(deadline=deadline))
    await clk.advance(expected_s)
    err = None
    try:
        await asyncio.wait_for(task, 2.0)
    except base.BackendOpenError as caught:
        err = caught
    state = {
        "aborted": tr.transport.aborted,
        "connected": be.is_connected(),
        "now": clk.now(),
        "timers": clk.pending_timers,
    }
    return err, state


@pytest.mark.asyncio
@pytest.mark.parametrize(("deadline", "expected_s"), [(None, 1.0), (0.4, 0.4)])
async def test_open_stalled_in_setup_aborts_at_attempt_cap(
    deadline, expected_s
):
    """Setup stalled past min(1.0 s, budget) aborts with DEADLINE_EXCEEDED."""
    err, state = await asyncio.wait_for(
        _run_stalled_open_attempt(deadline=deadline, expected_s=expected_s), 5.0
    )
    assert vars(err) == _open_spec(
        retryable=True, code="DEADLINE_EXCEEDED", is_availability_error=True
    )
    harness.verify_contract_terms(
        state,
        expected={
            "aborted": True,
            "connected": False,
            "now": expected_s,
            "timers": 0,
        },
    )


async def _run_send_audio_fault(fault: Exception) -> Exception | None:
    async def fail(msg: str | bytes) -> None:
        if '"audio"' in str(msg):
            raise fault

    tr = ces_server.FakeCesTransport(on_send=fail)
    be, _ = await _open_fake_transport(tr)
    try:
        await be.send_audio(b"\xff" * 160)
    except base.BackendSendError as err:
        return err
    finally:
        await be.abort()
    return None


@pytest.mark.asyncio
async def test_send_audio_wraps_non_close_transport_error_in_fixed_send_error(
    log_capture,
):
    """Wraps non-close send_audio error in fixed BackendSendError."""
    err = await asyncio.wait_for(
        _run_send_audio_fault(RuntimeError("secret-detail")), 5.0
    )
    log_capture.verify_events(["ces_send_audio_error"])
    assert isinstance(err, base.BackendSendError), log_capture.dump_once()
    harness.verify_contract_terms(
        {
            "error_type": err.error_type,
            "caller_message": err.caller_message,
            "leaked_in_err": "secret-detail" in str(err),
            "error_logs": sum(e.level == "ERROR" for e in log_capture.events),
        },
        expected={
            "error_type": "AUDIO_SEND_FAILURE",
            "caller_message": base.INFO_SESSION_ENDED_UNEXPECTEDLY,
            "leaked_in_err": False,
            "error_logs": 1,
        },
        logs=log_capture,
    )


@pytest.mark.asyncio
async def test_send_audio_on_closed_socket_logs_close_code_only(log_capture):
    """Closed send_audio suppresses error and logs only close code."""
    err = await asyncio.wait_for(
        _run_send_audio_fault(_ws_close_err(code=1006, reason="secret-detail")),
        5.0,
    )
    log_capture.verify_events(["ces_send_audio_closed"])
    harness.verify_contract_terms(
        {
            "err": err,
            "code": log_capture.events[-1].record.get("code"),
            "error_logs": sum(e.level == "ERROR" for e in log_capture.events),
        },
        expected={"err": None, "code": 1006, "error_logs": 0},
        logs=log_capture,
    )
    harness.verify_log_absent(log_capture, text="secret-detail")


async def _run_send_dtmf(digit: str) -> dict:
    tr = ces_server.FakeCesTransport()
    be, _ = await _open_fake_transport(tr)
    try:
        await be.send_dtmf(digit)
        return json.loads(tr.sent[-1])
    finally:
        await be.abort()


@pytest.mark.asyncio
async def test_send_dtmf_sends_realtime_input_dtmf_frame_without_logging_digit(
    log_capture,
):
    """send_dtmf sends realtimeInput.dtmf JSON and never logs the digit."""
    frame = await asyncio.wait_for(_run_send_dtmf("*"), 5.0)
    assert frame == {"realtimeInput": {"dtmf": "*"}}, log_capture.dump_once()
    harness.verify_log_absent(log_capture, text="*")
    assert (
        sum(e.level in ("WARNING", "ERROR") for e in log_capture.events) == 0
    ), log_capture.dump_once()


async def _pump(clk: fake_clock.FakeClock, steps: int = 10) -> None:
    for _ in range(steps):
        await clk.sleep(0)


async def _run_stalled_finish() -> dict:
    async def stall(msg: str | bytes) -> None:
        if "clientHalfClose" in str(msg):
            await asyncio.Event().wait()

    tr = ces_server.FakeCesTransport(on_send=stall)
    be, clk = await _open_fake_transport(tr)
    task = asyncio.create_task(be.finish())
    await clk.advance(ces_websocket.CLOSE_TIMEOUT_S)
    await asyncio.wait_for(task, 2.0)
    sentinel = await asyncio.wait_for(be.receive(), 2.0)
    return {
        "now": clk.now(),
        "sentinel": sentinel,
        "aborted": tr.transport.aborted,
        "connected": be.is_connected(),
        "timers": clk.pending_timers,
    }


@pytest.mark.asyncio
async def test_finish_with_stalled_half_close_aborts_at_close_timeout(
    log_capture,
):
    """Stalled half-close finishes at CLOSE_TIMEOUT_S, aborts, sends None."""
    got = await asyncio.wait_for(_run_stalled_finish(), 5.0)
    harness.verify_contract_terms(
        got,
        expected={
            "now": ces_websocket.CLOSE_TIMEOUT_S,
            "sentinel": None,
            "aborted": True,
            "connected": False,
            "timers": 0,
        },
        logs=log_capture,
    )


async def _run_cancelled_abort() -> dict:
    async def boom() -> str:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError as err:
            raise RuntimeError("reader-cancel-boom") from err
        return ""

    tr = ces_server.FakeCesTransport(on_recv=boom)
    be, clk = await _open_fake_transport(tr)
    entered = asyncio.Event()
    completed = False

    async def worker() -> None:
        nonlocal completed
        try:
            entered.set()
            await asyncio.Event().wait()
        finally:
            await be.abort()
            await be.abort()
            completed = True

    task = asyncio.create_task(worker())
    await asyncio.wait_for(entered.wait(), 2.0)
    task.cancel()
    outcome = (await asyncio.gather(task, return_exceptions=True))[0]
    sentinel = await asyncio.wait_for(be.receive(), 2.0)
    return {
        "completed": completed,
        "was_cancelled": isinstance(outcome, asyncio.CancelledError),
        "sentinel": sentinel,
        "aborted": tr.transport.aborted,
        "connected": be.is_connected(),
        "timers": clk.pending_timers,
    }


@pytest.mark.asyncio
async def test_abort_never_raises_and_is_idempotent_inside_a_cancelled_task(
    log_capture,
):
    """abort() inside a cancelling task never raises, aborts, is idempotent."""
    got = await asyncio.wait_for(_run_cancelled_abort(), 5.0)
    harness.verify_contract_terms(
        got,
        expected={
            "completed": True,
            "was_cancelled": True,
            "sentinel": None,
            "aborted": True,
            "connected": False,
            "timers": 0,
        },
        logs=log_capture,
    )


async def _start_finish_in_drain(on_recv=None):
    half_closed = asyncio.Event()

    async def note(msg: str | bytes) -> None:
        if "clientHalfClose" in str(msg):
            half_closed.set()

    tr = ces_server.FakeCesTransport(on_send=note, on_recv=on_recv)
    be, clk = await _open_fake_transport(tr)
    slot = be._active
    task = asyncio.create_task(be.finish())
    await asyncio.wait_for(half_closed.wait(), 2.0)
    await _pump(clk)
    return be, tr, clk, slot, task


async def _run_cancelled_finish_during_drain() -> dict:
    be, tr, clk, slot, task = await _start_finish_in_drain()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    await clk.sleep(0)
    sentinel = await asyncio.wait_for(be.receive(), 2.0)
    return {
        "cancelled": task.cancelled(),
        "aborted": tr.transport.aborted,
        "reader_done": slot.reader_task.done(),
        "sentinel": sentinel,
        "connected": be.is_connected(),
        "timers": clk.pending_timers,
    }


async def _run_concurrent_abort_during_finish() -> dict:
    be, tr, clk, slot, task = await _start_finish_in_drain()
    await be.abort()
    aborted_at_once = tr.transport.aborted
    reader_done_at_once = slot.reader_task.done()
    await clk.advance(ces_websocket.FINISH_DRAIN_TIMEOUT_S)
    await asyncio.wait_for(task, 2.0)
    sentinel = await asyncio.wait_for(be.receive(), 2.0)
    return {
        "aborted_at_once": aborted_at_once,
        "reader_done_at_once": reader_done_at_once,
        "finish_done": task.done(),
        "finish_exc": task.exception(),
        "sentinel": sentinel,
        "connected": be.is_connected(),
        "timers": clk.pending_timers,
    }


async def _run_finish_5s_drain_then_close() -> dict:
    gate = asyncio.Event()

    async def close_later() -> str:
        await gate.wait()
        raise _ws_close_err(code=1000, reason="done")

    be, tr, clk, _, task = await _start_finish_in_drain(on_recv=close_later)
    await clk.advance(2.0)
    await _pump(clk)
    draining = not task.done()
    gate.set()
    await asyncio.wait_for(task, 2.0)
    sentinel = await asyncio.wait_for(be.receive(), 2.0)
    return {
        "draining_at_2s": draining,
        "now": clk.now(),
        "state": tr.state,
        "sentinel": sentinel,
        "connected": be.is_connected(),
        "timers": clk.pending_timers,
    }


async def _run_finish_hits_5s_drain_cap() -> dict:
    be, tr, clk, _, task = await _start_finish_in_drain()
    await clk.advance(4.99)
    await _pump(clk)
    draining_before_cap = not task.done()
    await clk.advance(0.01)
    await asyncio.wait_for(task, 2.0)
    sentinel = await asyncio.wait_for(be.receive(), 2.0)
    return {
        "draining_before_cap": draining_before_cap,
        "now": clk.now(),
        "state": tr.state,
        "sentinel": sentinel,
        "connected": be.is_connected(),
        "timers": clk.pending_timers,
    }


@pytest.mark.asyncio
async def test_cancelled_finish_aborts_transport_and_enqueues_sentinel(
    log_capture,
):
    """Cancelled finish() aborts transport, ends reader, and sends None."""
    got = await asyncio.wait_for(_run_cancelled_finish_during_drain(), 5.0)
    harness.verify_contract_terms(
        got,
        expected={
            "cancelled": True,
            "aborted": True,
            "reader_done": True,
            "sentinel": None,
            "connected": False,
            "timers": 0,
        },
        logs=log_capture,
    )


@pytest.mark.asyncio
async def test_concurrent_abort_during_finish_drain_aborts_immediately(
    log_capture,
):
    """Concurrent abort() during drain aborts socket and reader at once."""
    got = await asyncio.wait_for(_run_concurrent_abort_during_finish(), 5.0)
    harness.verify_contract_terms(
        got,
        expected={
            "aborted_at_once": True,
            "reader_done_at_once": True,
            "finish_done": True,
            "finish_exc": None,
            "sentinel": None,
            "connected": False,
            "timers": 0,
        },
        logs=log_capture,
    )


@pytest.mark.asyncio
async def test_finish_drains_up_to_5s_until_server_closes_after_half_close(
    log_capture,
):
    """finish() drains after half-close until server 1000 close <= 5 s."""
    got = await asyncio.wait_for(_run_finish_5s_drain_then_close(), 5.0)
    harness.verify_contract_terms(
        got,
        expected={
            "draining_at_2s": True,
            "now": 2.0,
            "state": protocol.State.CLOSED,
            "sentinel": None,
            "connected": False,
            "timers": 0,
        },
        logs=log_capture,
    )


@pytest.mark.asyncio
async def test_finish_drain_ends_at_the_5s_cap_when_server_never_closes(
    log_capture,
):
    """With no server close after half-close, finish() ends at 5.0 s cap."""
    got = await asyncio.wait_for(_run_finish_hits_5s_drain_cap(), 5.0)
    harness.verify_contract_terms(
        got,
        expected={
            "draining_before_cap": True,
            "now": 5.0,
            "state": protocol.State.CLOSED,
            "sentinel": None,
            "connected": False,
            "timers": 0,
        },
        logs=log_capture,
    )


if __name__ == "__main__":
    unittest.main()
