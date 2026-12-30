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

"""Contract tests for first-socket unconfirmed closes and CES rollover."""

# pylint: disable=protected-access

import asyncio
from collections.abc import Callable
from typing import Any

import pytest
import websockets

from src.backends import base
from src.backends import ces_websocket
from tests.fakes import ces_server
from tests.fakes import harness
from tests.fakes import telemetry

_QUOTA = base.SYS_ERROR_RESOURCE_EXHAUSTED
_DEPLOY = "projects/p1/locations/us/apps/app1/deployments/dep1"
_ROLLOVER_START = base.SessionStart(
    session_id="s1",
    input_variables={"_deployment_id": _DEPLOY, "tier": "vip"},
    initial_message="hello",
)


async def _run_close_on_config(*, code: int, reason: str):
    h = harness.AdapterTestHarness.ces_default().close_first_socket(
        code, reason, when="config"
    )
    async with h:
        await h.start_v2()
        h.genesys.push(harness.open_frame())
        await h.wait_until(
            lambda: any(e.log_type == "call_end" for e in h.logs.events)
        )
        return {**h.call_outcome(), "connect_calls": h.connect_calls}, h.logs


async def _run_close_after_opened(*, code: int, reason: str):
    h = harness.AdapterTestHarness.ces_default().close_first_socket(
        code, reason, when="after_opened"
    )
    async with h:
        await h.start_v2()
        await h.exchange(harness.open_frame(), until="opened")
        h.trigger_first_close()
        await h.wait_until(
            lambda: any(e.log_type == "call_end" for e in h.logs.events)
        )
        return {**h.call_outcome(), "connect_calls": h.connect_calls}, h.logs


@pytest.mark.asyncio
@pytest.mark.parametrize("code,reason", [(1006, ""), (1011, "UNAVAILABLE")])
async def test_first_socket_config_1006_and_1011_end_no_second_socket(
    code, reason
):
    """Unconfirmed 1006/unavailable 1011 during config end without retry."""
    out, logs = await _run_close_on_config(code=code, reason=reason)
    logs.verify_events(["ces_close_raw", "call_end"])
    want = dict(
        connect_calls=1,
        retries=[],
        disc_reason="error",
        disc_info=base.INFO_SETUP_FAILED,
        disc_vars=None,
        end_cause="setup_error",
        end_code=str(code),
        end_sys_error=None,
        readiness_events=1,
        readiness_errors=1,
    )
    harness.verify_contract_terms(out, expected=want, logs=logs)


@pytest.mark.asyncio
@pytest.mark.parametrize("code,reason", [(1006, ""), (1011, "UNAVAILABLE")])
async def test_first_socket_unconfirmed_1006_and_1011_end_no_second_socket(
    code, reason
):
    """Unconfirmed 1006/unavailable 1011 after opened end without retry."""
    out, logs = await _run_close_after_opened(code=code, reason=reason)
    logs.verify_events(["ces_close_raw", "call_end"])
    want = dict(
        connect_calls=1,
        retries=[],
        disc_reason="error",
        disc_info=base.INFO_SETUP_FAILED,
        disc_vars=None,
        end_cause="backend_error",
        end_code=str(code),
        end_sys_error=None,
        readiness_events=2,
        readiness_errors=1,
    )
    harness.verify_contract_terms(out, expected=want, logs=logs)


@pytest.mark.asyncio
async def test_first_socket_config_quota_1011_maps_to_resource_exhausted():
    """Quota 1011 during config maps to CES_RESOURCE_EXHAUSTED, no retry."""
    out, logs = await _run_close_on_config(
        code=1011, reason="RESOURCE_EXHAUSTED: quota"
    )
    logs.verify_events(["ces_close_raw", "call_end"])
    want = dict(
        connect_calls=1,
        retries=[],
        disc_reason="completed",
        disc_info=None,
        disc_vars={"SYS_ERROR": _QUOTA},
        end_cause="setup_error",
        end_code="1011",
        end_sys_error=_QUOTA,
        readiness_events=1,
        readiness_errors=0,
    )
    harness.verify_contract_terms(out, expected=want, logs=logs)


@pytest.mark.asyncio
async def test_first_socket_unconfirmed_quota_1011_maps_to_resource_exhausted():
    """Quota 1011 after opened maps to CES_RESOURCE_EXHAUSTED, no retry."""
    out, logs = await _run_close_after_opened(
        code=1011, reason="RESOURCE_EXHAUSTED: quota"
    )
    logs.verify_events(["ces_close_raw", "call_end"])
    want = dict(
        connect_calls=1,
        retries=[],
        disc_reason="completed",
        disc_info=None,
        disc_vars={"SYS_ERROR": _QUOTA},
        end_cause="backend_error",
        end_code="1011",
        end_sys_error=_QUOTA,
        readiness_events=1,
        readiness_errors=0,
    )
    harness.verify_contract_terms(out, expected=want, logs=logs)


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [1007, 1000])
async def test_first_socket_unconfirmed_1007_and_1000_fail_setup_info(code):
    """Unconfirmed first-socket 1007/1000 fail with setup-failed info."""
    out, logs = await _run_close_after_opened(code=code, reason="bad")
    logs.verify_events(["ces_close_raw", "call_end"])
    want = dict(
        connect_calls=1,
        disc_reason="error",
        disc_info=base.INFO_SETUP_FAILED,
        disc_vars=None,
        end_cause="backend_error",
        end_code=str(code),
        end_sys_error=None,
    )
    harness.verify_contract_terms(out, expected=want, logs=logs)


_BASE_ROLLOVER_RECORD: dict[str, object] = {
    "outcome": "retrying",
    "status": "1011",
    "cause": "goaway",
    "attempt": 1,
    "duration_ms": 50,
    "gap_ms": None,
}

_INVALID_ROLLOVER_RECORDS: list[dict[str, object]] = [
    {**_BASE_ROLLOVER_RECORD, "outcome": "unknown"},
    {**_BASE_ROLLOVER_RECORD, "cause": "timeout"},
    {**_BASE_ROLLOVER_RECORD, "status": ""},
    {**_BASE_ROLLOVER_RECORD, "attempt": 0},
    {**_BASE_ROLLOVER_RECORD, "attempt": -1},
    {**_BASE_ROLLOVER_RECORD, "duration_ms": -1},
    {**_BASE_ROLLOVER_RECORD, "outcome": "retrying", "gap_ms": 0},
    {**_BASE_ROLLOVER_RECORD, "outcome": "failed", "gap_ms": 5},
    {**_BASE_ROLLOVER_RECORD, "outcome": "exhausted", "gap_ms": 1},
    {**_BASE_ROLLOVER_RECORD, "outcome": "cancelled", "gap_ms": 0},
    {**_BASE_ROLLOVER_RECORD, "outcome": "confirmed", "gap_ms": -1},
]


@pytest.mark.parametrize("kwargs", _INVALID_ROLLOVER_RECORDS)
def test_rollover_log_record_enforces_enum_timing_and_gap_invariants(kwargs):
    """Invalid RolloverLogRecord outcome, cause, timing, or gap_ms fails."""
    with pytest.raises(ValueError):
        ces_websocket.RolloverLogRecord(**kwargs)


@pytest.mark.parametrize(
    "kwargs",
    [
        {
            **_BASE_ROLLOVER_RECORD,
            "outcome": "confirmed",
            "status": "OK",
            "gap_ms": 0,
        },
        {
            **_BASE_ROLLOVER_RECORD,
            "outcome": "confirmed",
            "status": "OK",
            "cause": "abrupt",
            "gap_ms": None,
        },
        {
            **_BASE_ROLLOVER_RECORD,
            "outcome": "cancelled",
            "status": "CANCELLED",
        },
    ],
)
def test_rollover_log_record_accepts_valid_confirmed_and_non_confirmed(kwargs):
    """Valid RolloverLogRecord combinations construct with exact fields."""
    record = ces_websocket.RolloverLogRecord(**kwargs)
    harness.verify_contract_terms(
        {
            "outcome": record.outcome,
            "status": record.status,
            "cause": record.cause,
            "gap_ms": record.gap_ms,
        },
        expected={
            "outcome": kwargs["outcome"],
            "status": kwargs["status"],
            "cause": kwargs["cause"],
            "gap_ms": kwargs["gap_ms"],
        },
    )


_INVALID_STATE_CALLS: list[Callable[[], object]] = [
    lambda: ces_websocket._RolloverState(active=True, started_at=None),
    lambda: ces_websocket._RolloverState(active=False, started_at=1.0),
    lambda: ces_websocket._RolloverState(cause="timeout"),
    lambda: ces_websocket._RolloverState(attempt=-1),
    lambda: ces_websocket._RolloverState(
        attempt=ces_websocket.ROLLOVER_MAX_ATTEMPTS + 1
    ),
    lambda: ces_websocket._RolloverState(replayed_audio_bytes=-1),
    lambda: ces_websocket._RolloverState(replayed_dtmf_count=-1),
    lambda: ces_websocket._RolloverState().begin(1.0, "timeout"),
    lambda: ces_websocket._RolloverState().next_attempt(),
]


@pytest.mark.parametrize("bad_call", _INVALID_STATE_CALLS)
def test_rollover_state_rejects_inconsistent_window_cause_and_counters(
    bad_call,
):
    """Inconsistent _RolloverState fields or unknown cause raise ValueError."""
    with pytest.raises(ValueError):
        bad_call()


def _raises_value_error(fn: Callable[[], object]) -> bool:
    try:
        fn()
    except ValueError:
        return True
    return False


def _active_rollover_state(
    *, replaying: bool = False
) -> ces_websocket._RolloverState:
    state = ces_websocket._RolloverState()
    state.begin(10.0, "goaway")
    if replaying:
        state.next_attempt()
        state.begin_replay()
    state.replayed_audio_bytes, state.replayed_dtmf_count = 800, 1
    return state


def _consume_attempt_budget(
    state: ces_websocket._RolloverState,
) -> dict[str, object]:
    attempts = [state.next_attempt() for _ in range(4)]
    fifth_rejected = _raises_value_error(state.next_attempt)
    return {
        "attempts": attempts,
        "fifth_rejected": fifth_rejected,
        "attempt_after": state.attempt,
    }


def test_rollover_state_next_attempt_stops_after_four_attempts():
    """next_attempt returns 1..4 on an active window and rejects the 5th."""
    state = _active_rollover_state()
    result = _consume_attempt_budget(state)
    harness.verify_contract_terms(
        result,
        expected={
            "attempts": [1, 2, 3, 4],
            "fifth_rejected": True,
            "attempt_after": 4,
        },
    )


def test_rollover_state_begin_replay_sets_flag_and_zeros_counters():
    """begin_replay marks replay active and resets prefix counters."""
    state = _active_rollover_state()
    state.begin_replay()
    harness.verify_contract_terms(
        {
            "replaying": state.replaying,
            "replayed_audio_bytes": state.replayed_audio_bytes,
            "replayed_dtmf_count": state.replayed_dtmf_count,
        },
        expected={
            "replaying": True,
            "replayed_audio_bytes": 0,
            "replayed_dtmf_count": 0,
        },
    )


def test_rollover_state_reset_clears_window_and_replay_cursor():
    """reset clears active window, attempt counter, and replay cursor."""
    state = _active_rollover_state(replaying=True)
    state.reset()
    harness.verify_contract_terms(
        {
            "active": state.active,
            "started_at": state.started_at,
            "attempt": state.attempt,
            "replaying": state.replaying,
            "replayed_audio_bytes": state.replayed_audio_bytes,
            "replayed_dtmf_count": state.replayed_dtmf_count,
        },
        expected={
            "active": False,
            "started_at": None,
            "attempt": 0,
            "replaying": False,
            "replayed_audio_bytes": 0,
            "replayed_dtmf_count": 0,
        },
    )


def _measure_failure(
    failure: ces_websocket._RolloverFailure,
) -> dict[str, object]:
    open_err = failure.to_open_error()
    backend_err = failure.to_backend_error(base.Outcome.FATAL)
    return {
        "code": failure.code,
        "sys_error": failure.sys_error,
        "avail": failure.is_availability_error,
        "status": failure.status,
        "open_retryable": open_err.retryable,
        "open_code": open_err.code,
        "open_sys_error": open_err.sys_error,
        "open_avail": open_err.is_availability_error,
        "open_info": open_err.caller_info,
        "backend_outcome": backend_err.outcome,
        "backend_code": backend_err.code,
        "backend_sys_error": backend_err.sys_error,
        "backend_avail": backend_err.is_availability_error,
        "backend_info": backend_err.caller_info,
    }


def _expected_failure(
    spec: tuple[str | None, str | None, bool, str],
) -> dict[str, object]:
    code, sys_error, avail, status = spec
    info = base.INFO_SESSION_ENDED_UNEXPECTEDLY
    return {
        "code": code,
        "sys_error": sys_error,
        "avail": avail,
        "status": status,
        "open_retryable": False,
        "open_code": code,
        "open_sys_error": sys_error,
        "open_avail": avail,
        "open_info": info,
        "backend_outcome": base.Outcome.FATAL,
        "backend_code": code,
        "backend_sys_error": sys_error,
        "backend_avail": avail,
        "backend_info": info,
    }


_FAILURE_CASES = [
    (
        lambda: ces_websocket._failure_from_close(1011, "RESOURCE_EXHAUSTED"),
        _expected_failure(("1011", _QUOTA, False, "1011")),
    ),
    (
        lambda: ces_websocket._failure_from_close(1007, "bad frame"),
        _expected_failure(
            ("1007", base.SYS_ERROR_UNSUPPORTED_PAYLOAD, False, "1007")
        ),
    ),
    (
        lambda: ces_websocket._failure_from_close(1006, ""),
        _expected_failure(("1006", None, True, "1006")),
    ),
    (
        lambda: ces_websocket._failure_from_close(1011, "UNAVAILABLE"),
        _expected_failure(("1011", None, True, "1011")),
    ),
    (
        lambda: ces_websocket._failure_from_close(1008, "policy"),
        _expected_failure(("1008", None, False, "1008")),
    ),
    (
        lambda: ces_websocket._failure_from_open_error(
            base.BackendOpenError(
                base.INFO_SETUP_FAILED,
                retryable=False,
                code=None,
                is_availability_error=False,
            )
        ),
        _expected_failure((None, None, False, "auth_error")),
    ),
    (
        lambda: ces_websocket._failure_from_open_error(
            base.BackendOpenError(
                base.INFO_SETUP_FAILED,
                retryable=True,
                code="http_429",
                sys_error=_QUOTA,
                is_availability_error=False,
            )
        ),
        _expected_failure(("http_429", _QUOTA, False, "http_429")),
    ),
    (
        lambda: ces_websocket._INTERNAL_ROLLOVER_FAILURE,
        _expected_failure(("INTERNAL", None, False, "INTERNAL")),
    ),
]


@pytest.mark.parametrize("factory,expected", _FAILURE_CASES)
def test_rollover_failure_mappers_preserve_code_sys_error_and_availability(
    factory, expected
):
    """_failure_from_close, _failure_from_open_error, and _RolloverFailure."""
    failure = factory()
    result = _measure_failure(failure)
    harness.verify_contract_terms(result, expected=expected)


_RL_KEYS = ("outcome", "status", "cause", "attempt", "gap_ms")


def _rollover_logs(logs: telemetry.LogCapture) -> list[tuple[Any, ...]]:
    return [
        (e.level, *(e.record.get(k) for k in _RL_KEYS))
        for e in logs.events
        if e.log_type == "ces_goaway_rollover"
    ]


async def _drive_backoff(task, clk, pending):
    for _ in range(5000):
        if task.done():
            return
        if pending and clk.pending_timers:
            await clk.advance(pending.pop(0))
        else:
            await clk.sleep(0)
    raise TimeoutError("Rollover task did not complete")


async def _close_ces(ces, *, code: int, reason: str):
    if code == 1006:
        ces.connection.transport.abort()
    else:
        await ces.connection.close(code, reason)
    await ces.closed.wait()


def _closing_dialer(*, close_on: set[int]):
    count = [0]

    async def dial(uri: str, **kw: Any):
        count[0] += 1
        ws = await websockets.connect(uri, **kw)
        if count[0] in close_on:
            await asyncio.wait_for(ws.wait_closed(), 2.0)
        return ws

    return dial, count


def _rollover_script(*, close_idx: set[int], code: int, reason: str):
    async def script(idx: int, ces: ces_server.FakeCesConnection):
        if idx in close_idx:
            await _close_ces(ces, code=code, reason=reason)
            return
        await ces.wait_for(lambda m: "config" in m)
        if idx == 0:
            await ces.send_audio(160)
        await ces.closed.wait()

    return script


def _make_jitter_recorder(pending: list[float]) -> Callable[[float], float]:
    def _record_jitter(cap: float) -> float:
        pending.append(cap)
        return cap

    return _record_jitter


async def _run_goaway_rollover(h, *, connect):
    pending: list[float] = []
    deps = ces_websocket.CesBackendDeps(
        connect=connect,
        auth_client=ces_server.FakeCesAuthClient(),
        clock=h.clock,
        jitter=_make_jitter_recorder(pending),
    )
    be = ces_websocket.CesWebSocketBackend(
        lambda t, d=None: {"log_type": t, **(d or {})},
        h.ces_server.base_url,
        deps=deps,
    )
    be.prepare(_ROLLOVER_START)
    await be.open(deadline=h.clock.now() + 3.0)
    await asyncio.wait_for(be.receive(), 2.0)
    await h.trigger_goaway(0)
    goaway = await asyncio.wait_for(be.receive(), 2.0)
    task = asyncio.create_task(be.rollover())
    await _drive_backoff(task, h.clock, pending)
    return be, goaway, task


async def _run_exhausted_rollover(*, code: int, reason: str):
    dial, count = _closing_dialer(close_on={2, 3, 4, 5})
    script = _rollover_script(close_idx={1, 2, 3, 4}, code=code, reason=reason)
    cfg = harness.HarnessConfig(script=script)
    async with harness.AdapterTestHarness.ces_default(cfg) as h:
        async with h.ces_server:
            be, _, task = await _run_goaway_rollover(h, connect=dial)
            err = task.exception()
            await be.abort()
        return {
            "exc_type": type(err).__name__,
            "retryable": getattr(err, "retryable", None),
            "code": getattr(err, "code", None),
            "sys_error": getattr(err, "sys_error", None),
            "avail": getattr(err, "is_availability_error", None),
            "info": getattr(err, "caller_info", None),
            "connects": count[0],
            "elapsed_ms": int(h.clock.now() * 1000),
            "records": _rollover_logs(h.logs),
        }, h.logs


def _want_exhausted(code: int, *, sys_error: str | None, avail: bool):
    st = str(code)
    return {
        "exc_type": "BackendOpenError",
        "retryable": False,
        "code": st,
        "sys_error": sys_error,
        "avail": avail,
        "info": base.INFO_SESSION_ENDED_UNEXPECTEDLY,
        "connects": 5,
        "elapsed_ms": 1750,
        "records": [
            ("WARNING", "retrying", st, "goaway", i, None) for i in range(1, 4)
        ]
        + [("INFO", "exhausted", st, "goaway", 4, None)],
    }


@pytest.mark.asyncio
async def test_rollover_quota_1011_exhausted_maps_to_sys_error():
    """Spent rollover quota 1011 raises CES_RESOURCE_EXHAUSTED, non-avail."""
    out, logs = await asyncio.wait_for(
        _run_exhausted_rollover(code=1011, reason="RESOURCE_EXHAUSTED"), 5.0
    )
    want = _want_exhausted(1011, sys_error=_QUOTA, avail=False)
    harness.verify_contract_terms(out, expected=want, logs=logs)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "code,reason",
    [(1011, "DEADLINE_EXCEEDED"), (1011, "UNAVAILABLE"), (1006, "")],
)
async def test_rollover_retryable_closes_retry_and_exhaust_to_error(
    code, reason
):
    """Retryable 1011 deadline/unavailable and 1006 exhaust to avail error."""
    out, logs = await asyncio.wait_for(
        _run_exhausted_rollover(code=code, reason=reason), 5.0
    )
    want = _want_exhausted(code, sys_error=None, avail=True)
    harness.verify_contract_terms(out, expected=want, logs=logs)


async def _run_config_only_and_trigger_goaway():
    dial, _ = _closing_dialer(close_on={2})
    script = _rollover_script(close_idx={1}, code=1006, reason="")
    async with harness.AdapterTestHarness.ces_default(
        harness.HarnessConfig(script=script)
    ) as h:
        async with h.ces_server:
            be, goaway, task = await _run_goaway_rollover(h, connect=dial)
            records = _rollover_logs(h.logs)
            await be._pending.socket.close()
            await asyncio.wait_for(
                h.ces_server.connections[2].closed.wait(), 2.0
            )
            msgs = list(h.ces_server.connections[2].received)
            await be.abort()
        return {
            "goaway_outcome": getattr(goaway, "outcome", None),
            "repl_keys": sorted(msgs[0].keys()),
            "repl_n": len(msgs),
            "same_session": msgs[0]["config"].get("session")
            == be.ces_session_id,
            "has_history": "historicalContexts" in msgs[0]["config"],
            "deployment": msgs[0]["config"].get("deployment"),
            "elapsed_ms": int(h.clock.now() * 1000),
            "records": records,
            "task_err": task.exception(),
        }, h.logs


@pytest.mark.asyncio
async def test_rollover_sends_config_only_and_honors_trigger_goaway():
    """trigger_goaway anchors window; replacement sends config-only frame."""
    out, logs = await asyncio.wait_for(
        _run_config_only_and_trigger_goaway(), 5.0
    )
    want = {
        "goaway_outcome": base.Outcome.ROLLOVER,
        "repl_keys": ["config"],
        "repl_n": 1,
        "same_session": True,
        "has_history": False,
        "deployment": _DEPLOY,
        "elapsed_ms": 250,
        "records": [("WARNING", "retrying", "1006", "goaway", 1, None)],
        "task_err": None,
    }
    harness.verify_contract_terms(out, expected=want, logs=logs)
