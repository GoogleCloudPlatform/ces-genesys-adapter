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
import base64
from collections.abc import Callable
import contextlib
import json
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


async def _start_and_goaway(h, *, connect, jitter):
    deps = ces_websocket.CesBackendDeps(
        connect=connect,
        auth_client=ces_server.FakeCesAuthClient(),
        clock=h.clock,
        jitter=jitter,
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
    return be, await asyncio.wait_for(be.receive(), 2.0)


async def _run_goaway_rollover(h, *, connect, delay_before_s: float = 0.0):
    pending: list[float] = []
    be, goaway = await _start_and_goaway(
        h, connect=connect, jitter=_make_jitter_recorder(pending)
    )
    if delay_before_s:
        await h.clock.advance(delay_before_s)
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


def _confirm_script(*, repl_frame: dict[str, Any] | None):
    async def script(idx: int, ces: ces_server.FakeCesConnection):
        await ces.wait_for(lambda m: "config" in m)
        if idx == 0:
            await ces.send_audio(160)
        elif repl_frame is not None:
            await ces.send(repl_frame)
        await ces.closed.wait()

    return script


def _parse_input_msg(msg: dict[str, Any]) -> tuple[str, Any] | None:
    ri = msg.get("realtimeInput", {})
    if "audio" in ri:
        return ("audio", base64.b64decode(ri["audio"]))
    return ("dtmf", ri["dtmf"]) if "dtmf" in ri else None


def _input_items(msgs: list[dict[str, Any]]) -> list[tuple[str, Any]]:
    return [x for m in msgs if (x := _parse_input_msg(m)) is not None]


async def _send_live_pair(be, conn):
    await be.send_audio(b"\x01" * 160)
    await be.send_dtmf("5")
    await conn.wait_for(lambda m: m.get("realtimeInput", {}).get("dtmf") == "5")
    return _input_items(conn.received[1:])


async def _run_goaway_confirm_and_retire():
    frame = {"sessionOutput": {"audio": "f38="}}
    async with _goaway_session(_confirm_script(repl_frame=frame)) as (
        h,
        be,
        pending,
    ):
        await be.send_audio(b"\x02" * 160)
        await be.send_dtmf("1")
        await _drive_rollover(be, h.clock, pending)
        ev = await asyncio.wait_for(be.receive(), 2.0)
        await asyncio.wait_for(h.ces_server.connections[0].closed.wait(), 2.0)
        c1 = h.ces_server.connections[1]
        items = await _send_live_pair(be, c1)
        return {
            "ev_type": type(ev).__name__,
            "old_closed": h.ces_server.connections[0].closed.is_set(),
            "open_sockets": h.ces_server.open_socket_count,
            "repl_cfg_keys": sorted(c1.received[0].keys()),
            "items": items,
            "records": _rollover_logs(h.logs),
        }, h.logs


@pytest.mark.asyncio
async def test_goaway_rollover_config_only_and_closes_old_socket():
    """First server frame confirms replacement, retires old, routes order."""
    out, logs = await asyncio.wait_for(_run_goaway_confirm_and_retire(), 5.0)
    want = {
        "ev_type": "AudioOut",
        "old_closed": True,
        "open_sockets": 1,
        "repl_cfg_keys": ["config"],
        "items": [
            ("audio", b"\x02" * 160),
            ("dtmf", "1"),
            ("audio", b"\x01" * 160),
            ("dtmf", "5"),
        ],
        "records": [("INFO", "confirmed", "OK", "goaway", 1, 0)],
    }
    harness.verify_contract_terms(out, expected=want, logs=logs)


async def _run_quiet_window_confirm():
    cfg = harness.HarnessConfig(script=_confirm_script(repl_frame=None))
    async with harness.AdapterTestHarness.ces_default(cfg) as h:
        async with h.ces_server:
            be, _, _ = await _run_goaway_rollover(h, connect=websockets.connect)
            await h.clock.advance(1.99)
            before = (
                be._pending is not None,
                h.ces_server.connections[0].closed.is_set(),
                len(_rollover_logs(h.logs)),
            )
            await h.clock.advance(0.01)
            await asyncio.wait_for(
                h.ces_server.connections[0].closed.wait(), 2.0
            )
            out = {
                "before_2s": before,
                "pending_after": be._pending is None,
                "old_closed": h.ces_server.connections[0].closed.is_set(),
                "records": _rollover_logs(h.logs),
            }
            await be.abort()
        return out, h.logs


@pytest.mark.asyncio
async def test_rollover_confirms_by_2s_quiet_window_when_no_frame_arrives():
    """Silent replacement stays unconfirmed at 1.99 s and confirms at 2.0 s."""
    out, logs = await asyncio.wait_for(_run_quiet_window_confirm(), 5.0)
    want = {
        "before_2s": (True, False, 0),
        "pending_after": True,
        "old_closed": True,
        "records": [("INFO", "confirmed", "OK", "goaway", 1, None)],
    }
    harness.verify_contract_terms(out, expected=want, logs=logs)


async def _run_attempt4_near_5s_confirm():
    dial, _ = _closing_dialer(close_on={2, 3, 4})
    async with harness.AdapterTestHarness.ces_default(
        harness.HarnessConfig(
            script=_rollover_script(close_idx={1, 2, 3}, code=1006, reason="")
        )
    ) as h:
        async with h.ces_server:
            be, _, task = await _run_goaway_rollover(
                h, connect=dial, delay_before_s=3.15
            )
            await task
            start_ms = int(h.clock.now() * 1000)
            await h.clock.advance(2.0)
            await asyncio.wait_for(
                h.ces_server.connections[0].closed.wait(), 2.0
            )
            out = {
                "start_ms": start_ms,
                "end_ms": int(h.clock.now() * 1000),
                "connected": be.is_connected(),
                "old_closed": h.ces_server.connections[0].closed.is_set(),
                "last_rec": _rollover_logs(h.logs)[-1],
            }
            await be.abort()
        return out, h.logs


@pytest.mark.asyncio
async def test_last_rollover_attempt_near_5s_confirms_by_quiet_after_5s():
    """Attempt 4 started at 4.9 s still confirms at 6.9 s via quiet window."""
    out, logs = await asyncio.wait_for(_run_attempt4_near_5s_confirm(), 5.0)
    want = {
        "start_ms": 4900,
        "end_ms": 6900,
        "connected": True,
        "old_closed": True,
        "last_rec": ("INFO", "confirmed", "OK", "goaway", 4, None),
    }
    harness.verify_contract_terms(out, expected=want, logs=logs)


def _chained_goaway_script():
    async def script(idx: int, ces: ces_server.FakeCesConnection):
        await ces.wait_for(lambda m: "config" in m)
        if idx in (0, 2):
            await ces.send_audio(160)
        elif idx == 1:
            await ces.send({"goAway": {}})
        await ces.closed.wait()

    return script


async def _run_goaway_on_unconfirmed_replacement():
    async with harness.AdapterTestHarness.ces_default(
        harness.HarnessConfig(script=_chained_goaway_script())
    ) as h:
        async with h.ces_server:
            be, _, _ = await _run_goaway_rollover(h, connect=websockets.connect)
            ev1 = await asyncio.wait_for(be.receive(), 2.0)
            await asyncio.wait_for(
                h.ces_server.connections[0].closed.wait(), 2.0
            )
            await be.rollover()
            ev2 = await asyncio.wait_for(be.receive(), 2.0)
            await asyncio.wait_for(
                h.ces_server.connections[1].closed.wait(), 2.0
            )
            out = {
                "ev1_outcome": getattr(ev1, "outcome", None),
                "ev2_type": type(ev2).__name__,
                "c0_closed": h.ces_server.connections[0].closed.is_set(),
                "c1_closed": h.ces_server.connections[1].closed.is_set(),
                "open_sockets": h.ces_server.open_socket_count,
                "records": _rollover_logs(h.logs),
            }
            await be.abort()
        return out, h.logs


@pytest.mark.asyncio
async def test_goaway_on_unconfirmed_replacement_confirms_and_rolls():
    """Immediate goAway on replacement confirms attempt 1 and rolls cleanly."""
    out, logs = await asyncio.wait_for(
        _run_goaway_on_unconfirmed_replacement(), 5.0
    )
    want = {
        "ev1_outcome": base.Outcome.ROLLOVER,
        "ev2_type": "AudioOut",
        "c0_closed": True,
        "c1_closed": True,
        "open_sockets": 1,
        "records": [
            ("INFO", "confirmed", "OK", "goaway", 1, None),
            ("INFO", "confirmed", "OK", "goaway", 1, None),
        ],
    }
    harness.verify_contract_terms(out, expected=want, logs=logs)


async def _run_post_rollover_pending_close(*, code: int, reason: str):
    cfg = harness.HarnessConfig(script=_confirm_script(repl_frame=None))
    async with harness.AdapterTestHarness.ces_default(cfg) as h:
        async with h.ces_server:
            be, _, _ = await _run_goaway_rollover(h, connect=websockets.connect)
            await _close_ces(
                h.ces_server.connections[1], code=code, reason=reason
            )
            ev = await asyncio.wait_for(be.receive(), 2.0)
            out = {
                "outcome": getattr(ev, "outcome", None),
                "code": getattr(ev, "code", None),
                "old_open": not h.ces_server.connections[0].closed.is_set(),
                "records": _rollover_logs(h.logs),
            }
            await be.abort()
        return out, h.logs


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "code,reason,expected",
    [
        (
            1011,
            "UNAVAILABLE",
            (
                base.Outcome.RESTART,
                ("WARNING", "retrying", "1011", "goaway", 1, None),
            ),
        ),
        (
            1008,
            "policy",
            (
                base.Outcome.FATAL,
                ("INFO", "failed", "1008", "goaway", 1, None),
            ),
        ),
    ],
)
async def test_post_rollover_pending_close_routes_retry_or_fatal(
    code, reason, expected
):
    """Unconfirmed replacement close after rollover emits RESTART or FATAL."""
    out, logs = await asyncio.wait_for(
        _run_post_rollover_pending_close(code=code, reason=reason), 5.0
    )
    want = {
        "outcome": expected[0],
        "code": str(code),
        "old_open": True,
        "records": [expected[1]],
    }
    harness.verify_contract_terms(out, expected=want, logs=logs)


def _err_log_tuples(
    logs: telemetry.LogCapture, *, secret: str
) -> list[tuple[str, Any, bool]]:
    return [
        (
            e.level,
            e.record.get("exc_type"),
            secret in json.dumps(dict(e.record)),
        )
        for e in logs.events
        if e.log_type == "ces_rollover_error"
    ]


def _failing_jitter(secret: str) -> Callable[[float], float]:
    def _raise(unused_cap: float) -> float:
        raise RuntimeError(secret)

    return _raise


async def _run_unexpected_jitter_error(*, secret: str):
    dial, _ = _closing_dialer(close_on={2})
    cfg = harness.HarnessConfig(
        script=_rollover_script(close_idx={1}, code=1006, reason="")
    )
    async with harness.AdapterTestHarness.ces_default(cfg) as h:
        async with h.ces_server:
            be, _ = await _start_and_goaway(
                h, connect=dial, jitter=_failing_jitter(secret)
            )
            task = asyncio.create_task(be.rollover())
            await asyncio.wait({task}, timeout=2.0)
            err, pending_none = task.exception(), be._pending is None
            await be.abort()
        return {
            "exc_type": type(err).__name__,
            "retryable": getattr(err, "retryable", None),
            "pending_none": pending_none,
            "records": _rollover_logs(h.logs),
            "err_logs": _err_log_tuples(h.logs, secret=secret),
        }, h.logs


@pytest.mark.asyncio
async def test_rollover_unexpected_jitter_error_logs_internal_and_aborts():
    """Unexpected error from jitter logs exc_type only, INTERNAL, no pending."""
    out, logs = await asyncio.wait_for(
        _run_unexpected_jitter_error(secret="secret-4155550123"), 5.0
    )
    want = {
        "exc_type": "BackendOpenError",
        "retryable": False,
        "pending_none": True,
        "records": [
            ("WARNING", "retrying", "1006", "goaway", 1, None),
            ("INFO", "failed", "INTERNAL", "goaway", 1, None),
        ],
        "err_logs": [("ERROR", "RuntimeError", False)],
    }
    harness.verify_contract_terms(out, expected=want, logs=logs)


async def _advance_until_done(task: asyncio.Task[Any], clk, step: float):
    for _ in range(500):
        if task.done():
            return
        await clk.advance(step)
    raise TimeoutError("Task did not finish within virtual clock budget")


def _gated_second_dialer():
    count, started, gate = [0], asyncio.Event(), asyncio.Event()

    async def dial(uri: str, **kw: Any):
        count[0] += 1
        if count[0] == 2:
            started.set()
            await gate.wait()
        return await websockets.connect(uri, **kw)

    return dial, count, started, gate


async def _drive_gated_race(h, be, opts):
    teardown, started, gate = opts
    task = asyncio.create_task(be.rollover())
    await asyncio.wait_for(started.wait(), 2.0)
    td = asyncio.create_task(
        be.finish() if teardown == "finish" else be.abort()
    )
    await _advance_until_done(td, h.clock, 0.05)
    await td
    gate.set()
    await _advance_until_done(task, h.clock, 0.05)
    await asyncio.wait_for(
        asyncio.gather(*(c.closed.wait() for c in h.ces_server.connections)),
        2.0,
    )
    return task.exception()


async def _run_teardown_racing_gated_dial(*, teardown: str):
    dial, count, started, gate = _gated_second_dialer()
    cfg = harness.HarnessConfig(
        script=_rollover_script(close_idx=set(), code=1006, reason="")
    )
    async with harness.AdapterTestHarness.ces_default(cfg) as h:
        async with h.ces_server:
            be, _ = await _start_and_goaway(h, connect=dial, jitter=None)
            err = await _drive_gated_race(h, be, (teardown, started, gate))
            return {
                "exc_type": type(err).__name__,
                "dials": count[0],
                "records": _rollover_logs(h.logs),
                "open_sockets": h.ces_server.open_socket_count,
                "pending_none": be._pending is None,
            }, h.logs


@pytest.mark.asyncio
@pytest.mark.parametrize("teardown", ["finish", "abort"])
async def test_finish_or_abort_racing_gated_dial_logs_cancelled_no_socket(
    teardown,
):
    """finish/abort racing gated replacement dial logs cancelled, 0 sockets."""
    out, logs = await asyncio.wait_for(
        _run_teardown_racing_gated_dial(teardown=teardown), 8.0
    )
    want = {
        "exc_type": "BackendOpenError",
        "dials": 2,
        "records": [("INFO", "cancelled", "CANCELLED", "goaway", 1, None)],
        "open_sockets": 0,
        "pending_none": True,
    }
    harness.verify_contract_terms(out, expected=want, logs=logs)


@contextlib.asynccontextmanager
async def _goaway_session(script, *, connect=None):
    pending: list[float] = []
    cfg = harness.HarnessConfig(script=script)
    async with contextlib.AsyncExitStack() as stack:
        h = await stack.enter_async_context(
            harness.AdapterTestHarness.ces_default(cfg)
        )
        await stack.enter_async_context(h.ces_server)
        be, _ = await _start_and_goaway(
            h,
            connect=connect or websockets.connect,
            jitter=_make_jitter_recorder(pending),
        )
        stack.push_async_callback(be.abort)
        yield h, be, pending


def _is_replaying(be) -> bool:
    return be._flags.in_rollover_call and (
        be._rollover.replaying or not be._rollover.active
    )


async def _advance_rollover_clock(be, clk, pending) -> None:
    if pending and clk.pending_timers:
        await clk.advance(pending.pop(0))
    elif clk.pending_timers and (pending is None or _is_replaying(be)):
        await clk.sleep(0)
        await clk.advance(0.05)
    else:
        await clk.sleep(0)


async def _drive_rollover(be, clk, pending):
    task = asyncio.create_task(be.rollover())
    for _ in range(5000):
        if task.done():
            return task
        await _advance_rollover_clock(be, clk, pending)
    raise TimeoutError("Rollover did not finish within virtual clock budget")


def _repl_dialer(repl):
    conns = [0]

    async def dial(uri: str, **kw: Any):
        conns[0] += 1
        return await websockets.connect(uri, **kw) if conns[0] == 1 else repl

    return dial


def _mid_replay_confirm_script(confirm_ev: asyncio.Event):
    async def script(idx: int, ces: ces_server.FakeCesConnection):
        await ces.wait_for(lambda m: "config" in m)
        if idx == 0:
            await ces.send_audio(160)
        else:
            await ces.wait_for(lambda m: "realtimeInput" in m)
            await ces.send_audio(160)
            confirm_ev.set()
        await ces.closed.wait()

    return script


async def _finish_mid_replay(h, task):
    while not task.done():
        await h.clock.advance(0.05)
    c1 = h.ces_server.connections[1]
    await c1.wait_for(lambda _: len(c1.received) >= 4)
    return b"".join(d for _, d in _input_items(c1.received[1:]))


async def _run_confirm_mid_replay():
    confirmed = asyncio.Event()
    async with _goaway_session(_mid_replay_confirm_script(confirmed)) as (
        h,
        be,
        _,
    ):
        await be.send_audio(b"\x11" * 800 + b"\x22" * 800 + b"\x33" * 800)
        task = asyncio.create_task(be.rollover())
        await asyncio.wait_for(confirmed.wait(), 2.0)
        await asyncio.wait_for(be.receive(), 2.0)
        kept_mid = be._kept_input.buffered_bytes
        sent = await _finish_mid_replay(h, task)
        return {
            "kept_mid": kept_mid,
            "kept_end": be._kept_input.buffered_bytes,
            "sent": sent,
        }, h.logs


@pytest.mark.asyncio
async def test_confirm_mid_replay_drains_tail_without_duplication():
    """Confirm mid-replay discards sent prefix and drains tail once."""
    out, logs = await asyncio.wait_for(_run_confirm_mid_replay(), 5.0)
    want = {
        "kept_mid": 1600,
        "kept_end": 0,
        "sent": b"\x11" * 800 + b"\x22" * 800 + b"\x33" * 800,
    }
    harness.verify_contract_terms(out, expected=want, logs=logs)


async def _run_between_goaway_and_rollover():
    async with _goaway_session(_confirm_script(repl_frame=None)) as (
        h,
        be,
        pending,
    ):
        await be.send_audio(b"\xaa" * 160)
        await be.send_dtmf("9")
        old_in = _input_items(h.ces_server.connections[0].received)
        await _drive_rollover(be, h.clock, pending)
        c1 = h.ces_server.connections[1]
        await c1.wait_for(
            lambda m: m.get("realtimeInput", {}).get("dtmf") == "9"
        )
        return {
            "old_in": old_in,
            "repl_in": _input_items(c1.received[1:]),
        }, h.logs


@pytest.mark.asyncio
async def test_audio_between_goaway_and_rolling_kept_and_replayed():
    """Input after goAway and before rollover is kept and replayed in order."""
    out, logs = await asyncio.wait_for(_run_between_goaway_and_rollover(), 5.0)
    want = {
        "old_in": [],
        "repl_in": [("audio", b"\xaa" * 160), ("dtmf", "9")],
    }
    harness.verify_contract_terms(out, expected=want, logs=logs)


async def _run_kept_overflow_warning():
    frame = {"sessionOutput": {"audio": "f38="}}
    async with _goaway_session(_confirm_script(repl_frame=frame)) as (
        h,
        be,
        pending,
    ):
        await be.send_audio(b"\x01" * 80000)
        await be.send_audio(b"\x02" * 160)
        await _drive_rollover(be, h.clock, pending)
        await asyncio.wait_for(be.receive(), 2.0)
        drops = [
            (e.level, e.record.get("buffer"), e.record.get("dropped_bytes"))
            for e in h.logs.events
            if e.log_type == "input_buffer_dropped"
        ]
        return {"drops": drops}, h.logs


@pytest.mark.asyncio
async def test_kept_buffer_overflow_emits_one_warning_at_confirmation():
    """Overflowing kept buffer emits one input_buffer_dropped warning."""
    out, logs = await asyncio.wait_for(_run_kept_overflow_warning(), 5.0)
    harness.verify_contract_terms(
        out, expected={"drops": [("WARNING", "kept", 160)]}, logs=logs
    )


async def _run_unexpected_replay_error():
    async def fail_input(msg: str | bytes):
        if isinstance(msg, str) and '"realtimeInput"' in msg:
            raise RuntimeError("boom")

    repl = ces_server.FakeCesTransport(on_send=fail_input)
    async with _goaway_session(
        _confirm_script(repl_frame=None), connect=_repl_dialer(repl)
    ) as (h, be, _):
        old_slot = be._active
        await be.send_audio(b"\x07" * 160)
        with pytest.raises(base.BackendOpenError) as exc_info:
            await be.rollover()
        await h.clock.advance(2.2)
        return {
            "retryable": exc_info.value.retryable,
            "kept": be._kept_input.buffered_bytes,
            "pending_none": be._pending is None,
            "same_active": be._active is old_slot,
            "aborted": repl.transport.aborted,
            "errs": _err_log_tuples(h.logs, secret="boom"),
            "records": _rollover_logs(h.logs),
        }, h.logs


@pytest.mark.asyncio
async def test_replay_unexpected_send_error_logs_internal_and_aborts():
    """Non-close replay error raises BackendOpenError, logs INTERNAL, aborts."""
    out, logs = await asyncio.wait_for(_run_unexpected_replay_error(), 5.0)
    want = {
        "retryable": False,
        "kept": 0,
        "pending_none": True,
        "same_active": True,
        "aborted": True,
        "errs": [("ERROR", "RuntimeError", False)],
        "records": [("INFO", "failed", "INTERNAL", "goaway", 1, None)],
    }
    harness.verify_contract_terms(out, expected=want, logs=logs)


def _close_on_input_transport():
    async def on_send(msg: str | bytes):
        if isinstance(msg, str) and '"realtimeInput"' in msg:
            raise websockets.exceptions.ConnectionClosedError(None, None)

    return ces_server.FakeCesTransport(on_send=on_send)


async def _run_close_info_timeout():
    repl = _close_on_input_transport()
    async with _goaway_session(
        _confirm_script(repl_frame=None), connect=_repl_dialer(repl)
    ) as (h, be, _):
        await be.send_audio(b"\x08" * 160)
        await h.ces_server.connections[0].connection.close(1000, "")
        await h.wait_until(lambda: be._active is None)
        await h.clock.advance(4.5)
        task = await _drive_rollover(be, h.clock, None)
        sends_before = len(repl.sent)
        await be.send_audio(b"\x09" * 160)
        return {
            "exc": type(task.exception()).__name__,
            "pending_none": be._pending is None,
            "aborted": repl.transport.aborted,
            "kept": be._kept_input.buffered_bytes,
            "extra_sends": len(repl.sent) - sends_before,
        }, h.logs


@pytest.mark.asyncio
async def test_close_info_timeout_retires_slot_and_clears_kept_input():
    """Close-info timeout detaches pending slot so sends never pick or keep."""
    out, logs = await asyncio.wait_for(_run_close_info_timeout(), 5.0)
    want = {
        "exc": "BackendOpenError",
        "pending_none": True,
        "aborted": True,
        "kept": 0,
        "extra_sends": 0,
    }
    harness.verify_contract_terms(out, expected=want, logs=logs)
