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
from websockets import frames as ws_frames

from src import pacer
from src import settings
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


async def _build_open_backend(h, *, connect, auth):
    pending: list[float] = []
    deps = ces_websocket.CesBackendDeps(
        connect=connect or websockets.connect,
        auth_client=auth or ces_server.FakeCesAuthClient(),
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
    return be, pending


@contextlib.asynccontextmanager
async def _open_session(script, *, connect=None, auth=None):
    cfg = harness.HarnessConfig(script=script)
    async with contextlib.AsyncExitStack() as stack:
        h = await stack.enter_async_context(
            harness.AdapterTestHarness.ces_default(cfg)
        )
        await stack.enter_async_context(h.ces_server)
        be, pending = await _build_open_backend(h, connect=connect, auth=auth)
        stack.push_async_callback(be.abort)
        yield h, be, pending


@contextlib.asynccontextmanager
async def _goaway_session(script, *, connect=None, auth=None):
    async with _open_session(script, connect=connect, auth=auth) as (
        h,
        be,
        pending,
    ):
        await h.trigger_goaway(0)
        await asyncio.wait_for(be.receive(), 2.0)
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


_CLOSED_CANARY = "SECRET-CLOSE-REASON-065"


async def _open_direct_confirmed(h, sock):
    async def dial(*_args: Any, **_kw: Any):
        return sock

    deps = ces_websocket.CesBackendDeps(
        connect=dial, auth_client=ces_server.FakeCesAuthClient(), clock=h.clock
    )
    be = ces_websocket.CesWebSocketBackend(
        lambda t, d=None: {"log_type": t, **(d or {})},
        "wss://ces.googleapis.com/ws/BidiRunSession/locations/",
        deps=deps,
    )
    be.prepare(_ROLLOVER_START)
    await be.open(deadline=h.clock.now() + 3.0)
    await h.clock.advance(2.0)
    return be


async def _run_abrupt_resume(case: tuple[int, str, dict[str, Any]]):
    code, reason, repl_frame = case
    script = _confirm_script(repl_frame=repl_frame)
    async with _open_session(script) as (h, be, pending):
        await _close_ces(h.ces_server.connections[0], code=code, reason=reason)
        ev1 = await asyncio.wait_for(be.receive(), 2.0)
        await _drive_rollover(be, h.clock, pending)
        await asyncio.wait_for(be.receive(), 2.0)
        await _close_ces(h.ces_server.connections[1], code=1006, reason="")
        ev2 = await asyncio.wait_for(be.receive(), 2.0)
        return {
            "ev1": ev1.outcome,
            "ev2": ev2.outcome,
            "records": _rollover_logs(h.logs),
        }, h.logs


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case,want_ev2",
    [
        (
            (1006, "", {"sessionOutput": {"turnCompleted": True}}),
            base.Outcome.FATAL,
        ),
        (
            (1011, "UNAVAILABLE", {"sessionOutput": {"turnCompleted": True}}),
            base.Outcome.FATAL,
        ),
        (
            (1006, "", {"sessionOutput": {"audio": "f38="}}),
            base.Outcome.RESTART_WARN,
        ),
        ((1006, "", {"interruptionSignal": {}}), base.Outcome.RESTART_WARN),
    ],
)
async def test_abrupt_loss_resumes_once_and_agent_output_resets_counter(
    case, want_ev2
):
    """Abrupt loss resumes once; immediate second fails; output resets."""
    out, logs = await asyncio.wait_for(_run_abrupt_resume(case), 5.0)
    want = {
        "ev1": base.Outcome.RESTART_WARN,
        "ev2": want_ev2,
        "records": [("INFO", "confirmed", "OK", "abrupt", 1, None)],
    }
    harness.verify_contract_terms(out, expected=want, logs=logs)


async def _run_quiet_after_abrupt():
    async with _open_session(_confirm_script(repl_frame=None)) as (
        h,
        be,
        pending,
    ):
        await _close_ces(h.ces_server.connections[0], code=1006, reason="")
        ev1 = await asyncio.wait_for(be.receive(), 2.0)
        await _drive_rollover(be, h.clock, pending)
        await h.clock.advance(2.0)
        await _close_ces(h.ces_server.connections[1], code=1006, reason="")
        ev2 = await asyncio.wait_for(be.receive(), 2.0)
        return {
            "ev1": ev1.outcome,
            "ev2": ev2.outcome,
            "records": _rollover_logs(h.logs),
        }, h.logs


@pytest.mark.asyncio
async def test_quiet_confirm_after_abrupt_resume_does_not_reset_budget():
    """Quiet confirmation after abrupt resume does not reset resume budget."""
    out, logs = await asyncio.wait_for(_run_quiet_after_abrupt(), 5.0)
    want = {
        "ev1": base.Outcome.RESTART_WARN,
        "ev2": base.Outcome.FATAL,
        "records": [("INFO", "confirmed", "OK", "abrupt", 1, None)],
    }
    harness.verify_contract_terms(out, expected=want, logs=logs)


async def _abrupt_mid_drain_step(
    idx: int, ces: ces_server.FakeCesConnection, confirmed: asyncio.Event
):
    await ces.wait_for(lambda m: "config" in m)
    if idx == 1:
        await ces.wait_for(lambda m: "realtimeInput" in m)
        await ces.send_audio(160)
        await confirmed.wait()
        await _close_ces(ces, code=1006, reason="")
        return
    if idx > 1:
        await ces.wait_for(lambda m: len(ces.received) >= 3)
    await ces.send_audio(160)
    await ces.closed.wait()


async def _run_abrupt_mid_drain():
    confirmed = asyncio.Event()
    async with _goaway_session(
        lambda idx, ces: _abrupt_mid_drain_step(idx, ces, confirmed)
    ) as (h, be, pending):
        await be.send_audio(b"\x11" * 800 + b"\x22" * 800 + b"\x33" * 800)
        t1 = asyncio.create_task(be.rollover())
        await asyncio.wait_for(be.receive(), 2.0)
        confirmed.set()
        ev = await asyncio.wait_for(be.receive(), 2.0)
        await _advance_until_done(t1, h.clock, 0.05)
        await _drive_rollover(be, h.clock, pending)
        await asyncio.wait_for(be.receive(), 2.0)
        return {
            "ev": ev.outcome,
            "c2_audio": b"".join(
                d
                for _, d in _input_items(
                    h.ces_server.connections[2].received[1:]
                )
            ),
        }, h.logs


@pytest.mark.asyncio
async def test_abrupt_close_mid_drain_retains_only_unsent_tail_for_resume():
    """Abrupt 1006 mid-drain retains only unsent tail for single resume."""
    out, logs = await asyncio.wait_for(_run_abrupt_mid_drain(), 5.0)
    want = {
        "ev": base.Outcome.RESTART_WARN,
        "c2_audio": b"\x22" * 800 + b"\x33" * 800,
    }
    harness.verify_contract_terms(out, expected=want, logs=logs)


def _just_closed_transport(*, canary: str):
    close_ev = asyncio.Event()
    err = websockets.exceptions.ConnectionClosedError(
        ws_frames.Close(1006, canary), None
    )

    async def on_send(msg: str | bytes):
        if isinstance(msg, str) and ('"audio"' in msg or '"dtmf"' in msg):
            close_ev.set()
            raise err

    async def on_recv():
        await close_ev.wait()
        raise err

    return ces_server.FakeCesTransport(on_send=on_send, on_recv=on_recv)


def _send_closed_logs(logs: telemetry.LogCapture) -> list[tuple[str, Any]]:
    types = ("ces_send_audio_closed", "ces_send_dtmf_closed")
    return [
        (e.log_type, e.record.get("code"))
        for e in logs.events
        if e.log_type in types
    ]


def _dial_fake_on(hit: int, fake):
    conns = [0]

    async def dial(uri: str, **kw: Any):
        conns[0] += 1
        return fake if conns[0] == hit else await websockets.connect(uri, **kw)

    return dial


async def _run_send_on_closed_unconfirmed(*, canary: str):
    dial = _dial_fake_on(2, _just_closed_transport(canary=canary))
    async with _goaway_session(
        _confirm_script(repl_frame=None), connect=dial
    ) as (h, be, pending):
        await _drive_rollover(be, h.clock, pending)
        await be.send_audio(b"\x06" * 160)
        await be.send_dtmf("3")
        ev = await asyncio.wait_for(be.receive(), 2.0)
        await _drive_rollover(be, h.clock, pending)
        c1 = h.ces_server.connections[1]
        await c1.wait_for(lambda m: "dtmf" in m.get("realtimeInput", {}))
        return {
            "ev": ev.outcome,
            "logs": _send_closed_logs(h.logs),
            "replayed": _input_items(c1.received[1:]),
        }, h.logs


async def _run_send_on_closed_confirmed(*, canary: str):
    sock = _just_closed_transport(canary=canary)
    async with harness.AdapterTestHarness.ces_default() as h:
        be = await _open_direct_confirmed(h, sock)
        await be.send_audio(b"\x06" * 160)
        await be.send_dtmf("3")
        ev = await asyncio.wait_for(be.receive(), 2.0)
        await be.abort()
        return {
            "ev": ev.outcome,
            "logs": _send_closed_logs(h.logs),
            "replayed": [],
        }, h.logs


async def _run_send_on_closed(*, confirmed: bool):
    if confirmed:
        return await _run_send_on_closed_confirmed(canary=_CLOSED_CANARY)
    return await _run_send_on_closed_unconfirmed(canary=_CLOSED_CANARY)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "confirmed,want_ev,want_replayed",
    [
        (
            False,
            base.Outcome.RESTART,
            [("audio", b"\x06" * 160), ("dtmf", "3")],
        ),
        (True, base.Outcome.RESTART_WARN, []),
    ],
)
async def test_send_on_just_closed_socket_recovers_or_retries(
    confirmed, want_ev, want_replayed
):
    """Closed send logs code only; unconfirmed retries, confirmed resumes."""
    out, logs = await asyncio.wait_for(
        _run_send_on_closed(confirmed=confirmed), 5.0
    )
    want = {
        "ev": want_ev,
        "logs": [
            ("ces_send_audio_closed", 1006),
            ("ces_send_dtmf_closed", 1006),
        ],
        "replayed": want_replayed,
    }
    harness.verify_contract_terms(out, expected=want, logs=logs)
    harness.verify_log_absent(logs, text=_CLOSED_CANARY)


async def _run_old_close_suppressed():
    frame = {"sessionOutput": {"audio": "f38="}}
    async with _goaway_session(_confirm_script(repl_frame=frame)) as (
        h,
        be,
        pending,
    ):
        await _close_ces(h.ces_server.connections[0], code=1006, reason="")
        await h.wait_until(lambda: be._active is None)
        q_before = be._receive_queue.qsize()
        await _drive_rollover(be, h.clock, pending)
        ev = await asyncio.wait_for(be.receive(), 2.0)
        raw_codes = [
            e.record.get("code")
            for e in h.logs.events
            if e.log_type == "ces_close_raw"
        ]
        return {
            "q_before": q_before,
            "ev_type": type(ev).__name__,
            "raw_codes": raw_codes,
            "records": _rollover_logs(h.logs),
        }, h.logs


@pytest.mark.asyncio
async def test_old_socket_close_during_rollover_suppressed_logs_raw():
    """Old socket close during rollover logs raw close without error event."""
    out, logs = await asyncio.wait_for(_run_old_close_suppressed(), 5.0)
    want = {
        "q_before": 0,
        "ev_type": "AudioOut",
        "raw_codes": [1006],
        "records": [("INFO", "confirmed", "OK", "goaway", 1, None)],
    }
    harness.verify_contract_terms(out, expected=want, logs=logs)


async def _race_teardown_on_replay(h, be, *, teardown: str):
    await be.send_audio(b"\x01" * 2400)
    task = asyncio.create_task(be.rollover())
    await h.wait_until(lambda: be._rollover.replaying)
    td = asyncio.create_task(
        be.finish() if teardown == "finish" else be.abort()
    )
    await _advance_until_done(td, h.clock, 0.05)
    t_after_td = h.clock.now()
    await _advance_until_done(task, h.clock, 0.05)
    return task, round(h.clock.now() - t_after_td, 3)


async def _run_teardown_racing_replay(*, teardown: str):
    dial, dials = _closing_dialer(close_on=set())
    async with _goaway_session(
        _confirm_script(repl_frame=None), connect=dial
    ) as (h, be, _):
        task, extra_wait_s = await _race_teardown_on_replay(
            h, be, teardown=teardown
        )
        with pytest.raises(base.BackendOpenError) as exc_info:
            await asyncio.wait_for(task, 2.0)
        return {
            "exc": type(exc_info.value).__name__,
            "dials": dials[0],
            "extra_wait_s": extra_wait_s,
            "records": _rollover_logs(h.logs),
        }, h.logs


@pytest.mark.asyncio
@pytest.mark.parametrize("teardown", ["finish", "abort"])
async def test_teardown_during_replay_exits_without_close_info_wait(teardown):
    """Replay-path guard exits on teardown without waiting CLOSE_TIMEOUT_S."""
    out, logs = await asyncio.wait_for(
        _run_teardown_racing_replay(teardown=teardown), 5.0
    )
    want = {
        "exc": "BackendOpenError",
        "dials": 2,
        "extra_wait_s": 0.0,
        "records": [("INFO", "cancelled", "CANCELLED", "goaway", 1, None)],
    }
    harness.verify_contract_terms(out, expected=want, logs=logs)


def _fill_receive_queue(be) -> None:
    for _ in range(ces_websocket.RECEIVE_QUEUE_MAXSIZE):
        be._receive_queue.put_nowait(base.TurnComplete())


def _gated_close_transport(close_ev: asyncio.Event):
    async def recv_then_close():
        await close_ev.wait()
        raise websockets.exceptions.ConnectionClosedError(None, None)

    return ces_server.FakeCesTransport(on_recv=recv_then_close)


async def _run_abort_blocked_reader():
    close_ev = asyncio.Event()
    async with harness.AdapterTestHarness.ces_default() as h:
        be = await _open_direct_confirmed(h, _gated_close_transport(close_ev))
        reader = be._active.reader_task
        _fill_receive_queue(be)
        close_ev.set()
        await h.wait_until(lambda: be._active is None)
        await be.abort()
        return {
            "reader_done": reader.done(),
            "tracked": len(be._reader_tasks),
        }, h.logs


@pytest.mark.asyncio
async def test_abort_cancels_reader_blocked_on_full_receive_queue():
    """abort() cancels reader blocked on full queue after slot detach."""
    out, logs = await asyncio.wait_for(_run_abort_blocked_reader(), 5.0)
    want = {"reader_done": True, "tracked": 0}
    harness.verify_contract_terms(out, expected=want, logs=logs)


async def _run_repl_reader_error_in_window():
    fail_ev = asyncio.Event()

    async def fail_recv():
        await fail_ev.wait()
        raise RuntimeError("socket exploded")

    repl = ces_server.FakeCesTransport(on_recv=fail_recv)
    async with _goaway_session(
        _confirm_script(repl_frame=None), connect=_repl_dialer(repl)
    ) as (h, be, pending):
        await be.send_audio(b"\x04" * 160)
        await _drive_rollover(be, h.clock, pending)
        fail_ev.set()
        ev = await asyncio.wait_for(be.receive(), 2.0)
        return {
            "ev": ev.outcome,
            "kept": be._kept_input.buffered_bytes,
            "pending_none": be._pending is None,
            "records": _rollover_logs(h.logs),
        }, h.logs


@pytest.mark.asyncio
async def test_replacement_reader_error_during_window_logs_one_failed():
    """Replacement reader error during window logs one failed record."""
    out, logs = await asyncio.wait_for(_run_repl_reader_error_in_window(), 5.0)
    want = {
        "ev": base.Outcome.FATAL,
        "kept": 0,
        "pending_none": True,
        "records": [("INFO", "failed", "1006", "goaway", 1, None)],
    }
    harness.verify_contract_terms(out, expected=want, logs=logs)


async def _replay_close_step(
    idx: int,
    ces: ces_server.FakeCesConnection,
    spec: tuple[set[int], tuple[int, str], int],
):
    close_idx, (code, reason), confirm_idx = spec
    await ces.wait_for(lambda m: "config" in m)
    if idx in close_idx:
        await ces.wait_for(lambda m: "realtimeInput" in m)
        await _close_ces(ces, code=code, reason=reason)
        return
    if idx == confirm_idx:
        await ces.wait_for(lambda m: "dtmf" in m.get("realtimeInput", {}))
    if idx in (0, confirm_idx):
        await ces.send_audio(160)
    await ces.closed.wait()


def _replay_close_script(
    *, close_idx: set[int], close_spec: tuple[int, str], confirm_idx: int
):
    spec = (close_idx, close_spec, confirm_idx)
    return lambda idx, ces: _replay_close_step(idx, ces, spec)


async def _run_quota_retry_replays_then_confirms():
    script = _replay_close_script(
        close_idx={1, 2},
        close_spec=(1011, "RESOURCE_EXHAUSTED"),
        confirm_idx=3,
    )
    async with _goaway_session(script) as (h, be, pending):
        await be.send_audio(b"\x11" * 160)
        await be.send_dtmf("7")
        await _drive_rollover(be, h.clock, pending)
        old_before_confirm = not h.ces_server.connections[0].closed.is_set()
        ev = await asyncio.wait_for(be.receive(), 2.0)
        await asyncio.wait_for(h.ces_server.connections[0].closed.wait(), 2.0)
        c3 = h.ces_server.connections[3]
        recs = _rollover_logs(h.logs)
        return {
            "ev": type(ev).__name__,
            "old_before": old_before_confirm,
            "open_after": h.ces_server.open_socket_count,
            "c3_in": _input_items(c3.received[1:]),
            "records": [r[:5] for r in recs],
            "gap_ok": isinstance(recs[-1][5], int) and recs[-1][5] >= 0,
        }, h.logs


@pytest.mark.asyncio
async def test_rollover_quota_1011_retries_and_replays_kept_in_order():
    """Quota 1011 on attempts 1-2 retries, then replays kept input on 3."""
    out, logs = await asyncio.wait_for(
        _run_quota_retry_replays_then_confirms(), 5.0
    )
    want = {
        "ev": "AudioOut",
        "old_before": True,
        "open_after": 1,
        "c3_in": [("audio", b"\x11" * 160), ("dtmf", "7")],
        "records": [
            ("WARNING", "retrying", "1011", "goaway", 1),
            ("WARNING", "retrying", "1011", "goaway", 2),
            ("INFO", "confirmed", "OK", "goaway", 3),
        ],
        "gap_ok": True,
    }
    harness.verify_contract_terms(out, expected=want, logs=logs)


async def _run_non_retryable_fail_fast(*, code: int, reason: str):
    dial, count = _closing_dialer(close_on={2})
    script = _rollover_script(close_idx={1}, code=code, reason=reason)
    async with _goaway_session(script, connect=dial) as (h, be, _):
        await be.send_audio(b"\x04" * 160)
        with pytest.raises(base.BackendOpenError) as exc_info:
            await be.rollover()
        err = exc_info.value
        return {
            "connects": count[0],
            "retryable": err.retryable,
            "code": err.code,
            "kept": be._kept_input.buffered_bytes,
            "records": _rollover_logs(h.logs),
        }, h.logs


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "code,reason", [(1011, "INTERNAL_ERROR"), (1008, "policy")]
)
async def test_rollover_non_retryable_close_fails_fast_without_retry(
    code, reason
):
    """Unmatched 1011 and 1008 fail fast on attempt 1 and clear kept input."""
    out, logs = await asyncio.wait_for(
        _run_non_retryable_fail_fast(code=code, reason=reason), 5.0
    )
    want = {
        "connects": 2,
        "retryable": False,
        "code": str(code),
        "kept": 0,
        "records": [("INFO", "failed", str(code), "goaway", 1, None)],
    }
    harness.verify_contract_terms(out, expected=want, logs=logs)


class _RotatingAuth(ces_server.FakeCesAuthClient):

    async def get_token(self) -> str:
        self.token_calls += 1
        return f"tok-{self.token_calls}"


async def _run_token_and_config_only_rollover():
    seen: list[str] = []

    async def dial(uri: str, **kw: Any):
        seen.append(kw["additional_headers"]["Authorization"])
        return await websockets.connect(uri, **kw)

    async with _goaway_session(
        _confirm_script(repl_frame=None), connect=dial, auth=_RotatingAuth()
    ) as (h, be, pending):
        await be.send_audio(b"\x05" * 160)
        await _drive_rollover(be, h.clock, pending)
        c1 = h.ces_server.connections[1]
        await c1.wait_for(lambda m: "realtimeInput" in m)
        cfg = c1.received[0].get("config", {})
        return {
            "auths": seen,
            "same_session": cfg.get("session") == be.ces_session_id,
            "has_history": "historicalContexts" in cfg,
            "ri_keys": [list(m["realtimeInput"])[0] for m in c1.received[1:]],
        }, h.logs


@pytest.mark.asyncio
async def test_rollover_never_replays_vars_kickstart_or_history():
    """Replacement sends config-only bound to original session without vars."""
    out, logs = await asyncio.wait_for(
        _run_token_and_config_only_rollover(), 5.0
    )
    want = {"same_session": True, "has_history": False, "ri_keys": ["audio"]}
    harness.verify_contract_terms(out, expected=want, logs=logs)


@pytest.mark.asyncio
async def test_rollover_fetches_fresh_bearer_token_each_attempt():
    """Rollover calls auth_client.get_token() freshly instead of reusing old."""
    out, logs = await asyncio.wait_for(
        _run_token_and_config_only_rollover(), 5.0
    )
    want = {"auths": ["Bearer tok-1", "Bearer tok-2"]}
    harness.verify_contract_terms(out, expected=want, logs=logs)


def _drain_queued_errors(be) -> list[base.Outcome]:
    outcomes: list[base.Outcome] = []
    while not be._receive_queue.empty():
        ev = be._receive_queue.get_nowait()
        if isinstance(ev, base.BackendError):
            outcomes.append(ev.outcome)
    return outcomes


async def _run_close_mid_kept_replay(case: tuple[int, str, bool]):
    code, reason, retryable = case
    script = _replay_close_script(
        close_idx={1}, close_spec=(code, reason), confirm_idx=2
    )
    async with _goaway_session(script) as (h, be, pending):
        await be.send_audio(b"\x22" * 1600)
        await be.send_dtmf("8")
        task = await _drive_rollover(be, h.clock, pending)
        err = task.exception()
        queued = _drain_queued_errors(be)
        if retryable:
            await asyncio.wait_for(be.receive(), 2.0)
        return {
            "exc": type(err).__name__ if err else None,
            "code": getattr(err, "code", None),
            "queued": queued,
            "records": [r[:5] for r in _rollover_logs(h.logs)],
        }, h.logs


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case,want",
    [
        (
            (1006, "", True),
            {
                "exc": None,
                "code": None,
                "queued": [],
                "records": [
                    ("WARNING", "retrying", "1006", "goaway", 1),
                    ("INFO", "confirmed", "OK", "goaway", 2),
                ],
            },
        ),
        (
            (1011, "UNAVAILABLE", True),
            {
                "exc": None,
                "code": None,
                "queued": [],
                "records": [
                    ("WARNING", "retrying", "1011", "goaway", 1),
                    ("INFO", "confirmed", "OK", "goaway", 2),
                ],
            },
        ),
        (
            (1008, "policy", False),
            {
                "exc": "BackendOpenError",
                "code": "1008",
                "queued": [],
                "records": [("INFO", "failed", "1008", "goaway", 1)],
            },
        ),
    ],
)
async def test_close_during_kept_replay_retries_or_fails_no_dups(case, want):
    """Mid-replay close retries or fails inside rollover without dup events."""
    out, logs = await asyncio.wait_for(_run_close_mid_kept_replay(case), 5.0)
    harness.verify_contract_terms(out, expected=want, logs=logs)


async def _run_jitter_past_5s_exhausts():
    dial, count = _closing_dialer(close_on={2})
    script = _rollover_script(
        close_idx={1}, code=1011, reason="RESOURCE_EXHAUSTED"
    )
    async with _goaway_session(script, connect=dial) as (h, be, _):
        await h.clock.advance(4.8)
        with pytest.raises(base.BackendOpenError) as exc_info:
            await be.rollover()
        err = exc_info.value
        return {
            "connects": count[0],
            "elapsed_ms": int(h.clock.now() * 1000),
            "code": err.code,
            "sys_error": err.sys_error,
            "avail": err.is_availability_error,
            "records": _rollover_logs(h.logs),
        }, h.logs


@pytest.mark.asyncio
async def test_rollover_jitter_past_5s_exhausts_preserving_last_failure():
    """Jitter pushing past 5 s exhausts immediately preserving last failure."""
    out, logs = await asyncio.wait_for(_run_jitter_past_5s_exhausts(), 5.0)
    want = {
        "connects": 2,
        "elapsed_ms": 4800,
        "code": "1011",
        "sys_error": _QUOTA,
        "avail": False,
        "records": [
            ("WARNING", "retrying", "1011", "goaway", 1, None),
            ("INFO", "exhausted", "1011", "goaway", 1, None),
        ],
    }
    harness.verify_contract_terms(out, expected=want, logs=logs)


async def _run_old_1006_in_window_no_goaway():
    async with _open_session(_confirm_script(repl_frame=None)) as (
        h,
        be,
        pending,
    ):
        await _drive_rollover(be, h.clock, pending)
        await _close_ces(h.ces_server.connections[0], code=1006, reason="")
        await h.wait_until(lambda: be._active is None)
        return {
            "qsize": be._receive_queue.qsize(),
            "abrupt_used": be._flags.abrupt_resumes_used,
            "raw_codes": [
                e.record.get("code")
                for e in h.logs.events
                if e.log_type == "ces_close_raw"
            ],
        }, h.logs


@pytest.mark.asyncio
async def test_old_socket_1006_in_open_window_without_goaway_silences_error():
    """Old-socket 1006 during an active window without goAway emits no error."""
    out, logs = await asyncio.wait_for(_run_old_1006_in_window_no_goaway(), 5.0)
    want = {"qsize": 0, "abrupt_used": 0, "raw_codes": [1006]}
    harness.verify_contract_terms(out, expected=want, logs=logs)


async def _run_old_output_in_window_keeps_abrupt_counter():
    async with _open_session(_confirm_script(repl_frame=None)) as (
        h,
        be,
        pending,
    ):
        await _close_ces(h.ces_server.connections[0], code=1006, reason="")
        await asyncio.wait_for(be.receive(), 2.0)
        await _drive_rollover(be, h.clock, pending)
        await h.clock.advance(2.0)
        await h.trigger_goaway(1)
        await asyncio.wait_for(be.receive(), 2.0)
        await h.ces_server.connections[1].send_audio(160)
        ev = await asyncio.wait_for(be.receive(), 2.0)
        return {
            "ev_type": type(ev).__name__,
            "abrupt_used": be._flags.abrupt_resumes_used,
        }, h.logs


@pytest.mark.asyncio
async def test_old_socket_output_in_open_window_keeps_abrupt_resumes_used():
    """Old-socket output during a rollover window does not reset resume cap."""
    out, logs = await asyncio.wait_for(
        _run_old_output_in_window_keeps_abrupt_counter(), 5.0
    )
    want = {"ev_type": "AudioOut", "abrupt_used": 1}
    harness.verify_contract_terms(out, expected=want, logs=logs)


async def _run_pending_close_after_5s_deadline():
    async with _goaway_session(_confirm_script(repl_frame=None)) as (
        h,
        be,
        pending,
    ):
        await h.clock.advance(4.0)
        await _drive_rollover(be, h.clock, pending)
        await h.clock.advance(1.1)
        await _close_ces(
            h.ces_server.connections[1], code=1011, reason="UNAVAILABLE"
        )
        ev = await asyncio.wait_for(be.receive(), 2.0)
        return {
            "outcome": ev.outcome,
            "code": ev.code,
            "records": _rollover_logs(h.logs),
        }, h.logs


@pytest.mark.asyncio
async def test_pending_close_after_5s_deadline_exhausts_with_attempts_left():
    """Pending close at +5.1 s with attempts left emits exhausted and FATAL."""
    out, logs = await asyncio.wait_for(
        _run_pending_close_after_5s_deadline(), 5.0
    )
    want = {
        "outcome": base.Outcome.FATAL,
        "code": "1011",
        "records": [("INFO", "exhausted", "1011", "goaway", 1, None)],
    }
    harness.verify_contract_terms(out, expected=want, logs=logs)


async def _run_teardown_while_unconfirmed(*, teardown: str):
    async with _goaway_session(_confirm_script(repl_frame=None)) as (
        h,
        be,
        pending,
    ):
        await be.send_audio(b"\x01" * 160)
        await _drive_rollover(be, h.clock, pending)
        td = asyncio.create_task(
            be.finish() if teardown == "finish" else be.abort()
        )
        await _advance_until_done(td, h.clock, 5.0)
        await h.wait_until(lambda: h.ces_server.open_socket_count == 0)
        eof = await asyncio.wait_for(be.receive(), 2.0)
        return {
            "eof": eof,
            "kept": be._kept_input.buffered_bytes,
            "open_sockets": h.ces_server.open_socket_count,
            "slots_none": be._active is None and be._pending is None,
            "records": _rollover_logs(h.logs),
        }, h.logs


@pytest.mark.asyncio
@pytest.mark.parametrize("teardown", ["finish", "abort"])
async def test_finish_or_abort_while_unconfirmed_logs_cancelled_clears_kept(
    teardown,
):
    """finish()/abort() while replacement unconfirmed logs cancelled + EOF."""
    out, logs = await asyncio.wait_for(
        _run_teardown_while_unconfirmed(teardown=teardown), 5.0
    )
    want = {
        "eof": None,
        "kept": 0,
        "open_sockets": 0,
        "slots_none": True,
        "records": [("INFO", "cancelled", "CANCELLED", "goaway", 1, None)],
    }
    harness.verify_contract_terms(out, expected=want, logs=logs)


async def _retired_old_step(
    idx: int, ces: ces_server.FakeCesConnection, late_gate: asyncio.Event
):
    await ces.wait_for(lambda m: "config" in m)
    await ces.send_audio(160)
    if idx == 0:
        await late_gate.wait()
        with contextlib.suppress(websockets.exceptions.ConnectionClosed):
            await ces.send({"sessionOutput": {"text": "LATE_OLD"}})
    await ces.closed.wait()


async def _run_retired_old_socket_drops_late_frames():
    late_gate = asyncio.Event()
    async with _goaway_session(
        lambda idx, ces: _retired_old_step(idx, ces, late_gate)
    ) as (h, be, pending):
        await _drive_rollover(be, h.clock, pending)
        ev = await asyncio.wait_for(be.receive(), 2.0)
        late_gate.set()
        await asyncio.wait_for(
            h.ces_server.connections[0].closed.wait(),
            ces_websocket.CLOSE_TIMEOUT_S,
        )
        return {
            "ev": type(ev).__name__,
            "open_sockets": h.ces_server.open_socket_count,
            "qsize": be._receive_queue.qsize(),
        }, h.logs


@pytest.mark.asyncio
async def test_retired_old_socket_frames_never_enter_queue_after_confirm():
    """Retired old socket closes within CLOSE_TIMEOUT_S and queues no frame."""
    out, logs = await asyncio.wait_for(
        _run_retired_old_socket_drops_late_frames(), 5.0
    )
    want = {"ev": "AudioOut", "open_sockets": 1, "qsize": 0}
    harness.verify_contract_terms(out, expected=want, logs=logs)


async def _cancel_mid_replay(h, be) -> None:
    await be.send_audio(b"\x01" * 2400)
    task = asyncio.create_task(be.rollover())
    await h.wait_until(lambda: be._rollover.replaying)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 2.0)


async def _run_cancel_rollover_mid_attempt(*, kill_old: bool):
    async with _goaway_session(_confirm_script(repl_frame=None)) as (
        h,
        be,
        _,
    ):
        if kill_old:
            await _close_ces(h.ces_server.connections[0], code=1006, reason="")
            await h.wait_until(lambda: be._active is None)
        await _cancel_mid_replay(h, be)
        await asyncio.wait_for(h.ces_server.connections[1].closed.wait(), 2.0)
        return {
            "pending_none": be._pending is None,
            "active_open": be._active is not None,
            "old_open": not h.ces_server.connections[0].closed.is_set(),
            "repl_closed": h.ces_server.connections[1].closed.is_set(),
            "kept": be._kept_input.buffered_bytes,
            "records": _rollover_logs(h.logs),
        }, h.logs


@pytest.mark.asyncio
async def test_rollover_cancelled_mid_attempt_aborts_repl_and_clears_kept():
    """Cancelling rollover mid-attempt aborts replacement and keeps old open."""
    out, logs = await asyncio.wait_for(
        _run_cancel_rollover_mid_attempt(kill_old=False), 5.0
    )
    want = {
        "pending_none": True,
        "active_open": True,
        "old_open": True,
        "repl_closed": True,
        "kept": 0,
        "records": [("INFO", "cancelled", "CANCELLED", "goaway", 1, None)],
    }
    harness.verify_contract_terms(out, expected=want, logs=logs)


@pytest.mark.asyncio
async def test_rollover_cancelled_with_dead_old_socket_aborts_replacement():
    """Cancelling rollover with dead old socket aborts replacement."""
    out, logs = await asyncio.wait_for(
        _run_cancel_rollover_mid_attempt(kill_old=True), 5.0
    )
    want = {
        "pending_none": True,
        "active_open": False,
        "old_open": False,
        "repl_closed": True,
        "kept": 0,
        "records": [("INFO", "cancelled", "CANCELLED", "goaway", 1, None)],
    }
    harness.verify_contract_terms(out, expected=want, logs=logs)


def _setup_three_slot_state(be):
    gate = asyncio.Event()
    retiring = ces_server.FakeCesTransport(on_close=gate.wait)
    rslot = ces_websocket._SocketSlot(
        socket=retiring, role=ces_websocket._SocketRole.FIRST, confirmed=True
    )
    be._schedule_slot_retirement(rslot, abort_socket=False)
    pending = ces_server.FakeCesTransport()
    pslot = ces_websocket._SocketSlot(
        socket=pending, role=ces_websocket._SocketRole.REPLACEMENT
    )
    be._pending = pslot
    be._start_slot(pslot)
    be._kept_input.append_audio(b"\x03" * 160)
    return pending, retiring


async def _abort_on_cancel_worker(
    be, started: asyncio.Event, aborted_ok: list[bool]
) -> None:
    try:
        started.set()
        await asyncio.Event().wait()
    finally:
        await be.abort()
        aborted_ok[0] = True


async def _cancel_worker_calling_abort(be) -> bool:
    started, aborted_ok = asyncio.Event(), [False]
    task = asyncio.create_task(_abort_on_cancel_worker(be, started, aborted_ok))
    await asyncio.wait_for(started.wait(), 2.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 2.0)
    return aborted_ok[0]


async def _run_abort_inside_cancelling_task():
    active = ces_server.FakeCesTransport()
    async with harness.AdapterTestHarness.ces_default() as h:
        be = await _open_direct_confirmed(h, active)
        pending, retiring = _setup_three_slot_state(be)
        aborted_ok = await _cancel_worker_calling_abort(be)
        eof = await asyncio.wait_for(be.receive(), 2.0)
        return {
            "aborted_ok": aborted_ok,
            "aborted": (
                active.transport.aborted,
                pending.transport.aborted,
                retiring.transport.aborted,
            ),
            "kept": be._kept_input.buffered_bytes,
            "timers": h.clock.pending_timers,
            "eof": eof,
        }, h.logs


@pytest.mark.asyncio
async def test_abort_from_cancelling_task_aborts_all_and_queues_sentinel():
    """abort() in cancelling task never raises, aborts all sockets + EOF."""
    out, logs = await asyncio.wait_for(_run_abort_inside_cancelling_task(), 5.0)
    want = {
        "aborted_ok": True,
        "aborted": (True, True, True),
        "kept": 0,
        "timers": 0,
        "eof": None,
    }
    harness.verify_contract_terms(out, expected=want, logs=logs)


def _failing_recv_transport(fail_ev: asyncio.Event):
    async def on_recv():
        await fail_ev.wait()
        raise RuntimeError("boom")

    return ces_server.FakeCesTransport(on_recv=on_recv)


async def _run_reader_error_during_in_call_rollover():
    fail_ev = asyncio.Event()
    repl = _failing_recv_transport(fail_ev)
    async with _goaway_session(
        _confirm_script(repl_frame=None), connect=_repl_dialer(repl)
    ) as (h, be, _):
        await be.send_audio(b"\x01" * 2400)
        task = asyncio.create_task(be.rollover())
        await h.wait_until(lambda: be._rollover.replaying)
        fail_ev.set()
        await _advance_until_done(task, h.clock, 0.05)
        err = task.exception()
        return {
            "exc": type(err).__name__ if err else None,
            "retryable": getattr(err, "retryable", None),
            "aborted": repl.transport.aborted,
            "pending_none": be._pending is None,
            "queued": _drain_queued_errors(be),
            "kept": be._kept_input.buffered_bytes,
            "records": _rollover_logs(h.logs),
        }, h.logs


@pytest.mark.asyncio
async def test_reader_unexpected_error_aborts_and_avoids_duplicate_fatal():
    """Reader error during rollover aborts slot and fails without dup FATAL."""
    out, logs = await asyncio.wait_for(
        _run_reader_error_during_in_call_rollover(), 5.0
    )
    want = {
        "exc": "BackendOpenError",
        "retryable": False,
        "aborted": True,
        "pending_none": True,
        "queued": [],
        "kept": 0,
        "records": [("INFO", "failed", "1006", "goaway", 1, None)],
    }
    harness.verify_contract_terms(out, expected=want, logs=logs)


class _SlowCloseSocket:
    """Leaf socket wrapper whose close() waits until cancelled."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    async def close(self) -> None:
        await asyncio.Event().wait()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def _slow_first_close_dialer():
    count = [0]

    async def dial(uri: str, **kw: Any):
        count[0] += 1
        ws = await websockets.connect(uri, **kw)
        return _SlowCloseSocket(ws) if count[0] == 1 else ws

    return dial, count


async def _run_finish_during_retiring_slots():
    dial, count = _slow_first_close_dialer()
    async with _goaway_session(_chained_goaway_script(), connect=dial) as (
        h,
        be,
        pending,
    ):
        await _drive_rollover(be, h.clock, pending)
        await asyncio.wait_for(be.receive(), 2.0)
        task = asyncio.create_task(be.rollover())
        td = asyncio.create_task(be.finish())
        await _advance_until_done(td, h.clock, 0.05)
        await _advance_until_done(task, h.clock, 0.05)
        return {
            "exc": type(task.exception()).__name__,
            "dials": count[0],
            "records": _rollover_logs(h.logs),
        }, h.logs


@pytest.mark.asyncio
async def test_finish_during_retiring_slots_skips_third_dial():
    """finish() while aborting retiring slots stops before opening a dial."""
    out, logs = await asyncio.wait_for(_run_finish_during_retiring_slots(), 5.0)
    want = {
        "exc": "BackendOpenError",
        "dials": 2,
        "records": [
            ("INFO", "confirmed", "OK", "goaway", 1, None),
            ("INFO", "cancelled", "CANCELLED", "goaway", 1, None),
        ],
    }
    harness.verify_contract_terms(out, expected=want, logs=logs)


async def _run_finish_during_backoff_sleep():
    dial, count = _closing_dialer(close_on={2})
    script = _rollover_script(close_idx={1}, code=1006, reason="")
    async with _goaway_session(script, connect=dial) as (h, be, pending):
        task = asyncio.create_task(be.rollover())
        await h.wait_until(
            lambda: count[0] >= 2 and bool(pending) and h.clock.pending_timers
        )
        td = asyncio.create_task(be.finish())
        await _advance_until_done(td, h.clock, 0.05)
        await _advance_until_done(task, h.clock, 0.05)
        return {
            "exc": type(task.exception()).__name__,
            "dials": count[0],
            "records": _rollover_logs(h.logs),
            "err_logs": [
                e.log_type
                for e in h.logs.events
                if e.log_type == "ces_rollover_error"
            ],
        }, h.logs


@pytest.mark.asyncio
async def test_finish_during_backoff_sleep_exits_without_rollover_error():
    """finish() during backoff sleep raises open error without rollover err."""
    out, logs = await asyncio.wait_for(_run_finish_during_backoff_sleep(), 5.0)
    want = {
        "exc": "BackendOpenError",
        "dials": 2,
        "records": [
            ("WARNING", "retrying", "1006", "goaway", 1, None),
            ("INFO", "cancelled", "CANCELLED", "goaway", 1, None),
        ],
        "err_logs": [],
    }
    harness.verify_contract_terms(out, expected=want, logs=logs)


def _gate_second_connect(
    h: harness.AdapterTestHarness, gate: asyncio.Event, started: asyncio.Event
):
    async def connect(uri: str, **kwargs):
        if h.connect_calls == 1:
            started.set()
            await gate.wait()
        return await h.ces_connect(uri, **kwargs)

    return connect


async def _open_confirmed_goaway(
    h: harness.AdapterTestHarness, gate: asyncio.Event, started: asyncio.Event
):
    gws = await h.start_v2(connect=_gate_second_connect(h, gate, started))
    await h.exchange(harness.open_frame(), until="opened")
    await h.wait_until(lambda: gws.call._backend._active.confirmed)
    await h.trigger_goaway(0)
    await asyncio.wait_for(started.wait(), 2.0)
    return gws


async def _record_audio_times(
    ces: ces_server.FakeCesConnection, clk, times: list[float]
) -> None:
    for count in (1, 2, 3):
        await ces.wait_for(
            lambda _, k=count: sum(
                "audio" in m.get("realtimeInput", {}) for m in ces.received
            )
            >= k
        )
        times.append(clk.now())


def _make_mid_flush_1006_script(times: list[float], clk_ref: list[Any]):
    async def script(index: int, ces: ces_server.FakeCesConnection):
        await ces.wait_for(lambda m: "config" in m)
        if index == 0:
            await ces.send_audio(160)
            return
        if index == 1:
            await ces.wait_for(lambda m: "audio" in m.get("realtimeInput", {}))
            ces.connection.transport.abort()
            return
        await ces.send_audio(160)
        await _record_audio_times(ces, clk_ref[0], times)

    return script


async def _push_three_rolling_items(call) -> None:
    await call.send_audio(b"\x11" * 800)
    await call.send_audio(b"\x22" * 800)
    await call.send_dtmf("4")
    await call.send_audio(b"\x33" * 800)


async def _run_mid_flush_1006_order():
    gate, started = asyncio.Event(), asyncio.Event()
    times, clk_ref = [], []
    cfg = harness.HarnessConfig(
        script=_make_mid_flush_1006_script(times, clk_ref)
    )
    async with harness.AdapterTestHarness.ces_default(cfg) as h:
        clk_ref.append(h.clock)
        gws = await _open_confirmed_goaway(h, gate, started)
        await _push_three_rolling_items(gws.call)
        gate.set()
        await h.wait_until(
            lambda: len(times) >= 3 and gws.call.state.value == "active",
            step_s=0.05,
        )
        ces2 = h.ces_server.connections[2]
        return (
            dict(
                items=_input_items(ces2.received),
                flush_gap_ms=round((times[2] - times[1]) * 1000),
                state=gws.call.state.value,
                connects=h.connect_calls,
            ),
            h.logs,
        )


@pytest.mark.asyncio
async def test_mid_flush_1006_replays_kept_then_unsent_buffer_head():
    """Mid-flush 1006 replays kept input then unsent tail at 2x without dups."""
    out, logs = await asyncio.wait_for(_run_mid_flush_1006_order(), 5.0)
    logs.verify_events(["ces_recv_goaway", "ces_goaway_rollover"])
    want = dict(
        items=[
            ("audio", b"\x11" * 800),
            ("audio", b"\x22" * 800),
            ("dtmf", "4"),
            ("audio", b"\x33" * 800),
        ],
        flush_gap_ms=50,
        state="active",
        connects=3,
    )
    harness.verify_contract_terms(out, expected=want, logs=logs)


async def _abort_on_audio_script(index: int, ces: ces_server.FakeCesConnection):
    await ces.wait_for(lambda m: "config" in m)
    if index == 0:
        await ces.send_audio(160)
        return
    await ces.wait_for(lambda m: "audio" in m.get("realtimeInput", {}))
    ces.connection.transport.abort()


async def _run_repeated_mid_flush_unconfirmed():
    gate, started = asyncio.Event(), asyncio.Event()
    cfg = harness.HarnessConfig(script=_abort_on_audio_script)
    async with harness.AdapterTestHarness.ces_default(cfg) as h:
        gws = await _open_confirmed_goaway(h, gate, started)
        await gws.call.send_audio(b"\x11" * 3200)
        gate.set()
        await h.wait_until(
            lambda: any(e.log_type == "call_end" for e in h.logs.events),
            step_s=0.1,
        )
        return dict(
            end_cause=h.call_outcome()["end_cause"],
            end_code=h.call_outcome()["end_code"],
            connect_calls=h.connect_calls,
        )


async def _confirm_repl_and_abort(
    h: harness.AdapterTestHarness, gws, gate: asyncio.Event
) -> dict[str, object]:
    gate.set()
    await h.wait_until(
        lambda: len(h.ces_server.connections) >= 2
        and gws.call._backend._pending is not None
    )
    await h.clock.advance(2.1)
    await h.wait_until(
        lambda: gws.call._backend._active is not None
        and gws.call._backend._active.confirmed
    )
    h.ces_server.connections[1].connection.transport.abort()
    await h.wait_until(
        lambda: any(e.log_type == "call_end" for e in h.logs.events), step_s=0.1
    )
    return dict(
        end_cause=h.call_outcome()["end_cause"],
        end_code=h.call_outcome()["end_code"],
        connect_calls=h.connect_calls,
    )


async def _run_repeated_mid_flush_confirmed():
    gate, started = asyncio.Event(), asyncio.Event()
    async with harness.AdapterTestHarness.ces_default() as h:
        gws = await h.start_v2(connect=_gate_second_connect(h, gate, started))
        await h.exchange(harness.open_frame(), until="opened")
        await h.ces_server.connections[0].send_audio(160)
        await h.wait_until(lambda: gws.call._backend._active.confirmed)
        h.ces_server.connections[0].connection.transport.abort()
        await asyncio.wait_for(started.wait(), 2.0)
        await gws.call.send_audio(b"\x22" * 3200)
        return await _confirm_repl_and_abort(h, gws, gate)


async def _run_repeated_mid_flush_budgets():
    return dict(
        unconfirmed=await _run_repeated_mid_flush_unconfirmed(),
        confirmed=await _run_repeated_mid_flush_confirmed(),
    )


@pytest.mark.asyncio
async def test_repeated_mid_flush_failures_respect_budgets_then_end():
    """Repeated mid-flush 1006 obeys restart and single resume budgets."""
    out = await asyncio.wait_for(_run_repeated_mid_flush_budgets(), 5.0)
    want = dict(
        unconfirmed=dict(
            end_cause="backend_error", end_code="1006", connect_calls=5
        ),
        confirmed=dict(
            end_cause="backend_error", end_code="1006", connect_calls=2
        ),
    )
    harness.verify_contract_terms(out, expected=want)


async def _run_buffer_overflow_warnings():
    gate, started = asyncio.Event(), asyncio.Event()
    cfg = harness.HarnessConfig(
        script=_confirm_script(
            repl_frame={"sessionOutput": {"turnCompleted": True}}
        )
    )
    async with harness.AdapterTestHarness.ces_default(cfg) as h:
        gws = await _open_confirmed_goaway(h, gate, started)
        await gws.call._backend.send_audio(b"\x01" * 81600)
        await gws.call.send_audio(b"\x02" * 80800)
        gate.set()
        await h.wait_until(lambda: gws.call.state.value == "active", step_s=0.1)
        drops = [
            (e.level, e.record.get("buffer"), e.record.get("dropped_bytes"))
            for e in h.logs.events
            if e.log_type == "input_buffer_dropped"
        ]
        return dict(drops=sorted(drops), state=gws.call.state.value), h.logs


@pytest.mark.asyncio
async def test_buffer_overflow_emits_one_warning_per_dropping_buffer():
    """Overflowing kept and rolling buffers emits one warning per buffer."""
    out, logs = await asyncio.wait_for(_run_buffer_overflow_warnings(), 5.0)
    logs.verify_events(["input_buffer_dropped"])
    want = dict(
        drops=[("WARNING", "kept", 1600), ("WARNING", "rolling", 800)],
        state="active",
    )
    harness.verify_contract_terms(out, expected=want, logs=logs)


def _has_disc_event(msgs: list[dict[str, Any]]) -> bool:
    want = settings.settings.disconnect_event_name
    return any(
        m.get("realtimeInput", {}).get("event", {}).get("event") == want
        for m in msgs
    )


def _has_half_close(msgs: list[dict[str, Any]]) -> bool:
    return any("clientHalfClose" in m for m in msgs)


async def _close_mid_rollover_and_drain(
    h: harness.AdapterTestHarness, primary: ces_server.FakeCesConnection
) -> None:
    await h.exchange(harness.close_frame(), until="closed")
    await asyncio.wait_for(
        primary.wait_for(lambda m: "clientHalfClose" in m), 2.0
    )
    await h.wait_until(primary.closed.is_set, step_s=0.5)


def _unconfirmed_cfg() -> harness.HarnessConfig:
    return harness.HarnessConfig(script=_confirm_script(repl_frame=None))


async def _run_genesys_close_old_alive():
    gate, started = asyncio.Event(), asyncio.Event()
    async with harness.AdapterTestHarness.ces_default(_unconfirmed_cfg()) as h:
        gws = await _open_confirmed_goaway(h, gate, started)
        await gws.call.send_audio(b"\x11" * 16000)
        gate.set()
        await h.wait_until(lambda: len(h.ces_server.connections) >= 2)
        ces0, ces1 = h.ces_server.connections[0], h.ces_server.connections[1]
        await asyncio.wait_for(ces1.wait_for(lambda m: "config" in m), 2.0)
        await _close_mid_rollover_and_drain(h, ces0)
        await asyncio.wait_for(ces1.closed.wait(), 2.0)
        return dict(
            old_disc=_has_disc_event(ces0.received),
            old_hc=_has_half_close(ces0.received),
            new_disc=_has_disc_event(ces1.received),
            new_hc=_has_half_close(ces1.received),
            end_cause=h.call_outcome()["end_cause"],
            records=_rollover_logs(h.logs),
        )


async def _open_abrupt_unconfirmed(
    h: harness.AdapterTestHarness, gate: asyncio.Event, started: asyncio.Event
):
    gws = await h.start_v2(connect=_gate_second_connect(h, gate, started))
    await h.exchange(harness.open_frame(), until="opened")
    await h.wait_until(lambda: gws.call._backend._active.confirmed)
    h.ces_server.connections[0].connection.transport.abort()
    await asyncio.wait_for(started.wait(), 2.0)
    await gws.call.send_audio(b"\x22" * 16000)
    gate.set()
    await h.wait_until(lambda: len(h.ces_server.connections) >= 2)
    return h.ces_server.connections[1]


async def _run_genesys_close_old_dead():
    gate, started = asyncio.Event(), asyncio.Event()
    async with harness.AdapterTestHarness.ces_default(_unconfirmed_cfg()) as h:
        ces1 = await _open_abrupt_unconfirmed(h, gate, started)
        await asyncio.wait_for(ces1.wait_for(lambda m: "config" in m), 2.0)
        await _close_mid_rollover_and_drain(h, ces1)
        return dict(
            new_disc=_has_disc_event(ces1.received),
            new_hc=_has_half_close(ces1.received),
            end_cause=h.call_outcome()["end_cause"],
            records=_rollover_logs(h.logs),
        )


async def _run_genesys_close_mid_rollover():
    return dict(
        old_alive=await _run_genesys_close_old_alive(),
        old_dead=await _run_genesys_close_old_dead(),
    )


@pytest.mark.asyncio
async def test_genesys_close_mid_rollover_signals_old_else_newest():
    """Genesys close mid-rollover signals old socket if alive else newest."""
    out = await asyncio.wait_for(_run_genesys_close_mid_rollover(), 5.0)
    want = dict(
        old_alive=dict(
            old_disc=True,
            old_hc=True,
            new_disc=False,
            new_hc=False,
            end_cause="caller_close",
            records=[("INFO", "cancelled", "CANCELLED", "goaway", 1, None)],
        ),
        old_dead=dict(
            new_disc=True,
            new_hc=True,
            end_cause="caller_close",
            records=[("INFO", "cancelled", "CANCELLED", "abrupt", 1, None)],
        ),
    )
    harness.verify_contract_terms(out, expected=want)


async def _run_veto_end_pending():
    async with harness.AdapterTestHarness.ces_default(_unconfirmed_cfg()) as h:
        gws = await h.start_v2()
        await h.exchange(harness.open_frame(), until="opened")
        ces0 = h.ces_server.connections[0]
        await ces0.send_audio(4800)
        await ces0.send({"endSession": {}})
        await h.wait_until(lambda: gws.call.state.value == "ending")
        await h.trigger_goaway(0)
        await h.wait_until(
            lambda: any(e.log_type == "call_end" for e in h.logs.events),
            step_s=0.1,
        )
        return dict(
            end_cause=h.call_outcome()["end_cause"],
            connects=h.connect_calls,
            rollovers=_rollover_logs(h.logs),
        )


async def _run_veto_rollover_under_30s():
    async with harness.AdapterTestHarness.ces_default(_unconfirmed_cfg()) as h:
        gws = await h.start_v2()
        await h.exchange(harness.open_frame(), until="opened")
        await h.clock.advance(3515.0)
        await h.trigger_goaway(0)
        state_after_goaway = gws.call.state.value
        connects_after = h.connect_calls
        await h.clock.advance(25.0)
        await h.wait_until(
            lambda: any(e.log_type == "call_end" for e in h.logs.events),
            step_s=0.1,
        )
        return dict(
            state_after_goaway=state_after_goaway,
            connects_after=connects_after,
            end_cause=h.call_outcome()["end_cause"],
            end_sys_error=h.call_outcome()["end_sys_error"],
        )


async def _run_veto_restart_under_30s():
    async with harness.AdapterTestHarness.ces_default(_unconfirmed_cfg()) as h:
        gws = await h.start_v2()
        await h.exchange(harness.open_frame(), until="opened")
        await h.wait_until(lambda: gws.call._backend._active.confirmed)
        await h.clock.advance(3515.0)
        t_abort = h.clock.now()
        h.ces_server.connections[0].connection.transport.abort()
        await h.wait_until(lambda: gws.call.state.value == "ending")
        ended_at = h.clock.now()
        await h.wait_until(
            lambda: any(e.log_type == "call_end" for e in h.logs.events),
            step_s=0.1,
        )
        return dict(
            immediate=ended_at == t_abort,
            connects=h.connect_calls,
            end_cause=h.call_outcome()["end_cause"],
            end_sys_error=h.call_outcome()["end_sys_error"],
        )


_VETO_SE = base.SYS_ERROR_CALL_DURATION_LIMIT
_VETO_INTEGRATION_CASES = [
    (
        _run_veto_end_pending,
        dict(end_cause="agent_end", connects=1, rollovers=[]),
    ),
    (
        _run_veto_rollover_under_30s,
        dict(
            state_after_goaway="active",
            connects_after=1,
            end_cause="duration_limit",
            end_sys_error=_VETO_SE,
        ),
    ),
    (
        _run_veto_restart_under_30s,
        dict(
            immediate=True,
            connects=1,
            end_cause="duration_limit",
            end_sys_error=_VETO_SE,
        ),
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("runner,want", _VETO_INTEGRATION_CASES)
async def test_rollover_veto_when_end_pending_or_under_30s_to_limit(
    runner, want
):
    """Veto ignores ROLLOVER on end/under-30s; RESTART under 30s ends now."""
    out = await asyncio.wait_for(runner(), 5.0)
    harness.verify_contract_terms(out, expected=want)


async def _confirm_turn_only_script(
    idx: int, ces: ces_server.FakeCesConnection
):
    await ces.wait_for(lambda m: "config" in m)
    if idx == 0:
        await ces.send({"sessionOutput": {"turnCompleted": True}})
    await ces.closed.wait()


async def _start_replaying_rollover(
    h: harness.AdapterTestHarness, gate: asyncio.Event, started: asyncio.Event
):
    gws = await _open_confirmed_goaway(h, gate, started)
    await gws.call._backend.send_audio(b"\x11" * 16000)
    gate.set()
    await h.wait_until(lambda: gws.call._backend._rollover.replaying)
    return gws, h.ces_server.connections[0], h.ces_server.connections[1]


async def _run_agent_end_during_rollover(monkeypatch):
    monkeypatch.setattr(pacer, "SEND_INTERVAL_S", 0.0)
    gate, started = asyncio.Event(), asyncio.Event()
    async with harness.AdapterTestHarness.ces_default(
        harness.HarnessConfig(script=_confirm_turn_only_script)
    ) as h:
        _, ces0, ces1 = await _start_replaying_rollover(h, gate, started)
        await ces0.send_audio(1600)
        await ces0.send({"endSession": {}})
        await h.wait_until(lambda: h.genesys.audio_bytes() >= 1600)
        await h.wait_until(
            lambda: any(e.log_type == "call_end" for e in h.logs.events),
            step_s=0.5,
        )
        await asyncio.wait_for(ces1.closed.wait(), 2.0)
        end_ev = next(e for e in h.logs.events if e.log_type == "call_end")
        return (
            dict(
                new_closed=ces1.closed.is_set(),
                new_hc=_has_half_close(ces1.received),
                audio_sent=h.genesys.audio_bytes(),
                disc_reason=h.call_outcome()["disc_reason"],
                end_cause=h.call_outcome()["end_cause"],
                end_kind=end_ev.record.get("end_kind"),
                records=_rollover_logs(h.logs),
            ),
            h.logs,
        )


@pytest.mark.asyncio
async def test_agent_end_during_rollover_cancels_rollover_and_finishes(
    monkeypatch,
):
    """Old-socket endSession while ROLLING cancels rollover and drains."""
    out, logs = await asyncio.wait_for(
        _run_agent_end_during_rollover(monkeypatch), 5.0
    )
    logs.verify_events(["ces_recv_goaway", "ces_goaway_rollover", "call_end"])
    want = dict(
        new_closed=True,
        new_hc=False,
        audio_sent=1600,
        disc_reason="completed",
        end_cause="agent_end",
        end_kind="end",
        records=[("INFO", "cancelled", "CANCELLED", "goaway", 1, None)],
    )
    harness.verify_contract_terms(out, expected=want, logs=logs)


async def _trigger_barge_in_while_rolling(
    h: harness.AdapterTestHarness, gws, gate: asyncio.Event
) -> dict[str, object]:
    ces0 = h.ces_server.connections[0]
    epoch_before = gws.call.pacer.epoch
    await gws.call.send_audio(b"\xaa" * 800)
    await gws.call.send_dtmf("3")
    await ces0.send({"interruptionSignal": {"bargeIn": True}})
    await h.wait_until(lambda: gws.call.pacer.epoch > epoch_before)
    barge_while_rolling = len(h.genesys.messages("event"))
    gate.set()
    await h.wait_until(lambda: gws.call.state.value == "active", step_s=0.05)
    ces1 = h.ces_server.connections[1]
    return dict(
        barge_while_rolling=barge_while_rolling,
        epoch_bumped=gws.call.pacer.epoch > epoch_before,
        items=_input_items(ces1.received),
        state=gws.call.state.value,
    )


async def _run_barge_in_while_rolling():
    gate, started = asyncio.Event(), asyncio.Event()
    async with harness.AdapterTestHarness.ces_default(
        harness.HarnessConfig(
            script=_confirm_script(
                repl_frame={"sessionOutput": {"turnCompleted": True}}
            )
        )
    ) as h:
        gws = await _open_confirmed_goaway(h, gate, started)
        return await _trigger_barge_in_while_rolling(h, gws, gate), h.logs


@pytest.mark.asyncio
async def test_old_socket_barge_in_while_rolling_purges_and_keeps_buffer():
    """Old-socket barge-in while ROLLING purges pacer and keeps caller input."""
    out, logs = await asyncio.wait_for(_run_barge_in_while_rolling(), 5.0)
    logs.verify_events(["ces_recv_interruption_clear", "ces_goaway_rollover"])
    want = dict(
        barge_while_rolling=1,
        epoch_bumped=True,
        items=[("audio", b"\xaa" * 800), ("dtmf", "3")],
        state="active",
    )
    harness.verify_contract_terms(out, expected=want, logs=logs)


async def _concurrent_isolation_script(
    index: int, ces: ces_server.FakeCesConnection
):
    await ces.wait_for(lambda m: "config" in m)
    if index in (0, 1):
        await ces.send_audio(160)
        await ces.closed.wait()
        return
    await ces.connection.close(1008, "policy")


def _gate_third_connect(
    h: harness.AdapterTestHarness, gate: asyncio.Event, started: asyncio.Event
):
    async def connect(uri: str, **kwargs):
        if h.connect_calls == 2:
            started.set()
            await gate.wait()
        return await h.ces_connect(uri, **kwargs)

    return connect


async def _open_two_concurrent_calls(
    h: harness.AdapterTestHarness, gate: asyncio.Event, started: asyncio.Event
):
    gws_a = await h.start_v2(connect=_gate_third_connect(h, gate, started))
    await h.exchange(harness.open_frame(conv_id="conv-a"), until="opened")
    await h.wait_until(lambda: gws_a.call._backend._active.confirmed)
    peer_b = await h.start_concurrent_call("adapter-2")
    peer_b.genesys.push(harness.open_frame(conv_id="conv-b"))
    await h.wait_until(lambda: len(peer_b.genesys.messages("opened")) == 1)
    await h.wait_until(lambda: peer_b.gws.call._backend._active.confirmed)
    return gws_a, peer_b


async def _fault_call_a_during_rollover(
    h: harness.AdapterTestHarness,
    gws_a,
    peer_b: harness.PeerCall,
) -> int:
    await h.ces_server.connections[0].send(
        {"interruptionSignal": {"bargeIn": True}}
    )
    await gws_a.call.send_audio(b"\xaa" * 80800)
    return peer_b.gws.call._rolling_buffer.buffered_bytes


async def _verify_and_close_call_b(
    h: harness.AdapterTestHarness, peer_b: harness.PeerCall, b_epoch: int
) -> dict[str, object]:
    ces_b = h.ces_server.connections[1]
    await peer_b.gws.call.send_audio(b"\xbb" * 320)
    await h.wait_until(
        lambda: any(
            "audio" in m.get("realtimeInput", {}) for m in ces_b.received
        )
    )
    snap = dict(
        b_state=peer_b.gws.call.state.value,
        b_epoch_unchanged=peer_b.gws.call.pacer.epoch == b_epoch,
        b_barge_events=len(peer_b.genesys.messages("event")),
        b_disc=len(peer_b.genesys.messages("disconnect")),
        b_rolling_bytes=peer_b.gws.call._rolling_buffer.buffered_bytes,
        b_kept_bytes=peer_b.gws.call._backend._kept_input.buffered_bytes,
        b_items=_input_items(ces_b.received),
    )
    peer_b.genesys.push(harness.close_frame())
    await h.wait_until(lambda: len(peer_b.genesys.messages("closed")) == 1)
    await h.wait_until(ces_b.closed.is_set, step_s=0.5)
    return snap


async def _run_concurrent_call_isolation():
    gate, started = asyncio.Event(), asyncio.Event()
    async with harness.AdapterTestHarness.ces_default(
        harness.HarnessConfig(script=_concurrent_isolation_script)
    ) as h:
        gws_a, peer_b = await _open_two_concurrent_calls(h, gate, started)
        b_epoch = peer_b.gws.call.pacer.epoch
        await h.trigger_goaway(0)
        await asyncio.wait_for(started.wait(), 2.0)
        b_rolling_mid = await _fault_call_a_during_rollover(h, gws_a, peer_b)
        gate.set()
        await h.wait_until(
            lambda: gws_a.call.state.value == "closed", step_s=0.05
        )
        b_snap = await _verify_and_close_call_b(h, peer_b, b_epoch)
        return (
            dict(
                a_state=gws_a.call.state.value,
                b_rolling_mid=b_rolling_mid,
                distinct_sessions=(
                    gws_a.call.ces_session_id != peer_b.gws.call.ces_session_id
                ),
                **b_snap,
            ),
            h.logs,
        )


@pytest.mark.asyncio
async def test_concurrent_calls_isolate_sessions_buffers_and_teardown():
    """Faults, barge-in, and overflow on call A mutate zero state on call B."""
    out, logs = await asyncio.wait_for(_run_concurrent_call_isolation(), 5.0)
    logs.verify_events(["ces_recv_goaway", "input_buffer_dropped", "call_end"])
    want = dict(
        a_state="closed",
        b_rolling_mid=0,
        distinct_sessions=True,
        b_state="active",
        b_epoch_unchanged=True,
        b_barge_events=0,
        b_disc=0,
        b_rolling_bytes=0,
        b_kept_bytes=0,
        b_items=[("audio", b"\xbb" * 320)],
    )
    harness.verify_contract_terms(out, expected=want, logs=logs)
