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

from src import call_session
from src import genesys_ws
from src.backends import base
from src.backends import ces_websocket
from tests.fakes import ces_server
from tests.fakes import genesys_peer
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
    genesys = genesys_ws.GenesysWS(sock, "adapter-1")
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


if __name__ == "__main__":
    unittest.main()
