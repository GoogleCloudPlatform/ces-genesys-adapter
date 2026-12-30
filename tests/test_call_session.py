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

"""Invariant and concurrency edge-case tests for `CallSession`."""

# pylint: disable=protected-access

import asyncio
import contextlib
import types

import pytest

from src import call_session
from src import detached_tasks
from src import genesys_ws
from src import health
from src.backends import base
from src.backends import ces_websocket
from tests.fakes import ces_server
from tests.fakes import clock as fake_clock
from tests.fakes import genesys_peer
from tests.fakes import harness
from tests.fakes import telemetry

_S = call_session.CallState
_CANARY = "canary-dependency-secret"


@pytest.fixture(name="log_capture")
def _log_capture_fixture():
    prev = health.health_checker
    health.health_checker = health.HealthChecker()
    cap = telemetry.LogCapture("src").attach()
    try:
        yield cap
    finally:
        cap.detach()
        health.health_checker = prev


def _build_session(
    *,
    setup_path: tuple[call_session.CallState, ...] = (),
    initial_s: float = 0.0,
    on_unregister=None,
    genesys_closed: bool = False,
):
    clk = fake_clock.FakeClock(initial_s=initial_s)
    bdeps = ces_websocket.CesBackendDeps(
        connect=ces_server.RefusingCesConnect(),
        auth_client=ces_server.FakeCesAuthClient(),
        clock=clk,
    )
    tracker = detached_tasks.DetachedTaskTracker(clock=clk)
    deps = call_session.CallDeps(
        backend_factory=lambda le: ces_websocket.CesWebSocketBackend(
            le, deps=bdeps
        ),
        detached_tasks=tracker,
        unregister_open_call=on_unregister,
        clock=clk,
    )
    sock = genesys_peer.FakeGenesysSocket()
    gdeps = genesys_ws.GenesysDeps(detached_tasks=tracker, clock=clk)
    link = genesys_ws.GenesysWS(sock, "sess-1", deps=gdeps)
    link.client_session_id = "genesys-1"
    session = call_session.CallSession(link, "sess-1", deps=deps)
    link.call = session
    for step in setup_path:
        assert session.transition_state(step)
    if genesys_closed:
        session._teardown.genesys_closed.set()
    return session, link, sock, clk


def _make_session(
    *, setup_path: tuple[call_session.CallState, ...] = ()
) -> call_session.CallSession:
    return _build_session(setup_path=setup_path)[0]


_ILLEGAL_MOVES = [
    ((), _S.ROLLING),
    ((), _S.OPENING),
    ((_S.ACTIVE,), _S.CLOSED),
    ((_S.ACTIVE,), _S.OPENING),
    ((_S.ACTIVE,), _S.ACTIVE),
    ((_S.ACTIVE, _S.ROLLING), _S.OPENING),
    ((_S.ACTIVE, _S.ROLLING), _S.CLOSED),
    ((_S.ACTIVE, _S.ROLLING), _S.ROLLING),
    ((_S.ACTIVE, _S.ENDING), _S.HANGING_UP),
    ((_S.ACTIVE, _S.ENDING), _S.ACTIVE),
    ((_S.ACTIVE, _S.ENDING), _S.ENDING),
    ((_S.ACTIVE, _S.HANGING_UP), _S.ENDING),
    ((_S.ACTIVE, _S.HANGING_UP), _S.ACTIVE),
    ((_S.ACTIVE, _S.HANGING_UP), _S.HANGING_UP),
]


@pytest.mark.parametrize("setup_path,target", _ILLEGAL_MOVES)
def test_call_state_rejects_illegal_non_closed_transitions_and_self_moves(
    setup_path, target
):
    """Illegal non-CLOSED moves and self-moves fail without mutating state."""
    session = _make_session(setup_path=setup_path)
    moved = session.transition_state(target)
    harness.verify_contract_terms(
        {"moved": moved, "state": session.state},
        expected={"moved": False, "state": (setup_path or (_S.OPENING,))[-1]},
    )


def test_call_state_property_is_read_only():
    """Direct writes to `session.state` raise `AttributeError`."""
    session = _make_session()
    with pytest.raises(AttributeError):
        session.state = _S.CLOSED


_INVALID_END_RECORDS = [
    {"cause": "unknown_cause"},
    {"cause": "backend_error", "sys_error": "UNKNOWN_SYS_ERROR"},
    {"cause": "agent_end", "end_kind": "unknown_kind"},
    {"cause": "caller_close", "end_kind": "end"},
    {"cause": "duration_limit", "sys_error": base.SYS_ERROR_INSTANCE_SHUTDOWN},
    {
        "cause": "instance_shutdown",
        "sys_error": base.SYS_ERROR_CALL_DURATION_LIMIT,
    },
    {"cause": "probe", "code": "1000"},
    {"cause": "probe", "sys_error": base.SYS_ERROR_INSTANCE_SHUTDOWN},
    {"cause": "backend_error", "code": ""},
]


@pytest.mark.parametrize("kwargs", _INVALID_END_RECORDS)
def test_call_end_record_enforces_cause_sys_error_and_end_kind_invariants(
    kwargs,
):
    """CallEndRecord rejects invalid causes, pairings, probe codes, empty."""
    with pytest.raises(ValueError):
        call_session.CallEndRecord(**kwargs)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"cause": "agent_end", "end_kind": "transfer"},
        {
            "cause": "duration_limit",
            "sys_error": base.SYS_ERROR_CALL_DURATION_LIMIT,
        },
        {"cause": "probe"},
    ],
)
def test_call_end_record_accepts_valid_combinations(kwargs):
    """CallEndRecord constructs cleanly for valid cause/field combinations."""
    record = call_session.CallEndRecord(**kwargs)
    harness.verify_contract_terms(
        {"cause": record.cause, "end_kind": record.end_kind},
        expected={"cause": kwargs["cause"], "end_kind": kwargs.get("end_kind")},
    )


@pytest.mark.parametrize(
    "kwargs",
    [
        {"duration_ms": -1, "setup_ms": 0, "agent_idle_ms": 0},
        {"duration_ms": 0, "setup_ms": -1, "agent_idle_ms": 0},
        {"duration_ms": 0, "setup_ms": 0, "agent_idle_ms": -1},
    ],
)
def test_call_end_metrics_rejects_negative_values(kwargs):
    """_CallEndMetrics rejects negative timing fields with ValueError."""
    with pytest.raises(ValueError):
        call_session._CallEndMetrics(**kwargs)


def test_ces_session_id_prefers_backend_ces_session_id_attribute():
    """`ces_session_id` returns a backend's explicit `ces_session_id` first."""
    backend = types.SimpleNamespace(
        mode="ces", agent_session_id="agent-1", ces_session_id="ces-explicit"
    )
    link = genesys_ws.GenesysWS(genesys_peer.FakeGenesysSocket(), "sess-1")
    session = call_session.CallSession(link, "sess-1", backend=backend)
    harness.verify_contract_terms(
        {
            "ces_id": session.ces_session_id,
            "agent_id": session.agent_session_id,
        },
        expected={"ces_id": "ces-explicit", "agent_id": "agent-1"},
    )


async def _run_concurrent_fatal(cap: telemetry.LogCapture) -> dict[str, object]:
    unreg = []
    session, _, sock, clk = _build_session(
        setup_path=(_S.ACTIVE,),
        initial_s=10.0,
        on_unregister=lambda: unreg.append(1),
    )
    session._timing.open_started_at = 10.0
    session._timing.opened_at = 10.2
    session._timing.last_agent_activity_at = 11.0
    await clk.advance(2.5)
    e1 = base.BackendError(code="1011", is_availability_error=True)
    e2 = base.BackendError(code="1008", is_availability_error=False)
    await asyncio.wait_for(
        asyncio.gather(session._fail_mid_call(e1), session._fail_mid_call(e2)),
        timeout=1.0,
    )
    ends = [e.record for e in cap.events if e.log_type == "call_end"]
    rec = ends[0] if ends else {}
    evs = health.health_checker.ces_metrics.events
    return dict(
        state=session.state,
        unreg=len(unreg),
        disconnects=len(sock.messages("disconnect")),
        call_ends=len(ends),
        cause=rec.get("cause"),
        code=rec.get("code"),
        duration_ms=rec.get("duration_ms"),
        setup_ms=rec.get("setup_ms"),
        agent_idle_ms=rec.get("agent_idle_ms"),
        readiness_events=len(evs),
        readiness_errors=sum(1 for _, err, _ in evs if err),
        violations=len(sock.violations),
    )


async def _run_fatal_disconnect(
    cap: telemetry.LogCapture, *, sys_error: str | None
) -> dict[str, object]:
    session, _, sock, _ = _build_session(setup_path=(_S.ACTIVE,))
    err = base.BackendError(
        message=_CANARY,
        code="1011" if sys_error else "1008",
        sys_error=sys_error,
        caller_info=base.INFO_SESSION_ENDED_UNEXPECTEDLY,
        outcome=base.Outcome.FATAL,
    )
    await asyncio.wait_for(session._fail_mid_call(err), timeout=1.0)
    frames = sock.messages("disconnect")
    params = frames[0]["parameters"] if frames else {}
    ends = [e.record for e in cap.events if e.log_type == "call_end"]
    return dict(
        reason=params.get("reason"),
        info=params.get("info"),
        out_vars=params.get("outputVariables"),
        canary=_CANARY in str(frames),
        call_ends=len(ends),
        cause=ends[0].get("cause") if ends else None,
        sys_error=ends[0].get("sys_error") if ends else None,
    )


@contextlib.asynccontextmanager
async def _pacer_failure_in_unwind(
    cap: telemetry.LogCapture, out: dict[str, object]
):
    unreg = []
    session, _, sock, clk = _build_session(
        setup_path=(_S.ACTIVE,), on_unregister=lambda: unreg.append(1)
    )
    transport = ces_server.FakeCesTransport()
    session._backend._active = ces_websocket._SocketSlot(
        socket=transport, role=ces_websocket._SocketRole.FIRST, confirmed=True
    )
    in_unwind = asyncio.Event()
    release_unwind = asyncio.Event()

    async def slow_listener() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            in_unwind.set()
            await asyncio.wait_for(release_unwind.wait(), timeout=1.0)
            raise

    listen_task = asyncio.create_task(slow_listener())
    session._listen_task = listen_task
    await clk.sleep(0)
    pacer_task = asyncio.create_task(session._on_pacer_error("pacer-err"))
    session._pacer._task = pacer_task
    try:
        await asyncio.wait_for(in_unwind.wait(), timeout=1.0)
        yield types.SimpleNamespace(
            session=session, pacer=pacer_task, release=release_unwind
        )
        ends = [e.record for e in cap.events if e.log_type == "call_end"]
        out.update(
            state=session.state,
            pacer_cancelled=pacer_task.cancelled(),
            call_ends=len(ends),
            cause=ends[0].get("cause") if ends else None,
            unreg=len(unreg),
            aborted=transport.transport.aborted,
            violations=len(sock.violations),
        )
    finally:
        release_unwind.set()
        for task in (listen_task, pacer_task):
            task.cancel()
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(task, timeout=1.0)


def _pacer_fail_want(*, pacer_cancelled: bool) -> dict[str, object]:
    return dict(
        state=_S.CLOSED,
        pacer_cancelled=pacer_cancelled,
        call_ends=1,
        cause="backend_error",
        unreg=1,
        aborted=True,
        violations=0,
    )


async def _run_pacer_fail_stop_audio(
    cap: telemetry.LogCapture,
) -> dict[str, object]:
    out: dict[str, object] = {}
    async with _pacer_failure_in_unwind(cap, out) as ctx:
        await asyncio.wait_for(ctx.session.stop_audio(), timeout=1.0)
        ctx.release.set()
        await asyncio.wait_for(ctx.pacer, timeout=1.0)
    return out


async def _run_pacer_fail_task_cancel(
    cap: telemetry.LogCapture,
) -> dict[str, object]:
    out: dict[str, object] = {}
    async with _pacer_failure_in_unwind(cap, out) as ctx:
        ctx.pacer.cancel()
        ctx.release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(ctx.pacer, timeout=1.0)
    return out


@pytest.mark.asyncio
async def test_concurrent_fatal_failures_emit_one_call_end_and_one_disconnect(
    log_capture,
):
    """Concurrent fatal failures claim ENDING once and emit one call_end."""
    actual = await _run_concurrent_fatal(log_capture)
    log_capture.verify_events(["call_end"])
    want = dict(
        state=_S.CLOSED,
        unreg=1,
        disconnects=1,
        call_ends=1,
        cause="backend_error",
        code="1011",
        duration_ms=2500,
        setup_ms=200,
        agent_idle_ms=1500,
        readiness_events=1,
        readiness_errors=1,
        violations=0,
    )
    harness.verify_contract_terms(actual, expected=want, logs=log_capture)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "sys_error,reason,info,out_vars",
    [
        (None, "error", base.INFO_SESSION_ENDED_UNEXPECTEDLY, None),
        (
            base.SYS_ERROR_RESOURCE_EXHAUSTED,
            "completed",
            None,
            {"SYS_ERROR": base.SYS_ERROR_RESOURCE_EXHAUSTED},
        ),
    ],
)
async def test_fatal_failure_disconnect_uses_fixed_info_or_sys_error(
    log_capture, sys_error, reason, info, out_vars
):
    """Failure disconnect carries fixed info or SYS_ERROR, never error text."""
    actual = await _run_fatal_disconnect(log_capture, sys_error=sys_error)
    log_capture.verify_events(["call_end"])
    want = dict(
        reason=reason,
        info=info,
        out_vars=out_vars,
        canary=False,
        call_ends=1,
        cause="backend_error",
        sys_error=sys_error,
    )
    harness.verify_contract_terms(actual, expected=want, logs=log_capture)
    harness.verify_log_absent(log_capture, text=_CANARY)


@pytest.mark.asyncio
async def test_mid_call_failure_survives_concurrent_stop_audio(log_capture):
    """Concurrent stop_audio during failure teardown still finalizes call."""
    actual = await _run_pacer_fail_stop_audio(log_capture)
    log_capture.verify_events(["call_end"])
    want = _pacer_fail_want(pacer_cancelled=False)
    harness.verify_contract_terms(actual, expected=want, logs=log_capture)


@pytest.mark.asyncio
async def test_mid_call_failure_survives_task_cancellation(log_capture):
    """Direct task cancel during failure teardown still finalizes call."""
    actual = await _run_pacer_fail_task_cancel(log_capture)
    log_capture.verify_events(["call_end"])
    want = _pacer_fail_want(pacer_cancelled=True)
    harness.verify_contract_terms(actual, expected=want, logs=log_capture)


@pytest.mark.asyncio
async def test_fail_mid_call_skips_disconnect_when_genesys_closed(log_capture):
    """Mid-call fatal failure skips disconnect if caller already closed."""
    session, _, sock, _ = _build_session(
        setup_path=(_S.ACTIVE,), genesys_closed=True
    )
    await asyncio.wait_for(
        session._fail_mid_call(base.BackendError(code="1008")), timeout=1.0
    )
    log_capture.verify_events(["call_end"])
    harness.verify_contract_terms(
        dict(disconnects=len(sock.messages("disconnect")), state=session.state),
        expected=dict(disconnects=0, state=_S.CLOSED),
        logs=log_capture,
    )


def _disconnect_summary(
    session: call_session.CallSession, sock: genesys_peer.FakeGenesysSocket
) -> dict[str, object]:
    frames = sock.messages("disconnect")
    params = frames[0]["parameters"] if frames else {}
    return dict(
        state=session.state,
        reason=params.get("reason"),
        info=params.get("info"),
    )


def _send_error_summary(
    session: call_session.CallSession, cap: telemetry.LogCapture
) -> dict[str, object]:
    warns = [
        e
        for e in cap.events
        if e.log_type == "genesys_send_error" and e.level == "WARNING"
    ]
    return dict(
        send_errors=len(warns),
        exc_type=warns[0].record.get("exc_type") if warns else None,
        canary_in_warn=_CANARY in str(warns[0].record) if warns else False,
        state=session.state,
    )


def _with_oserror_send(sock: genesys_peer.FakeGenesysSocket) -> None:
    async def _fail_send(data: str | bytes) -> None:
        del data
        raise OSError(_CANARY)

    sock.send = _fail_send


@pytest.mark.asyncio
async def test_v2_pacer_error_routes_to_fatal_backend_error_fixed_info(
    log_capture,
):
    """v2 pacer error routes to fatal teardown with fixed caller info."""
    session, _, sock, _ = _build_session(setup_path=(_S.ACTIVE,))
    await asyncio.wait_for(session._on_pacer_error(_CANARY), timeout=1.0)
    log_capture.verify_events(["call_end"])
    harness.verify_contract_terms(
        _disconnect_summary(session, sock),
        expected=dict(
            state=_S.CLOSED,
            reason="error",
            info=base.INFO_SESSION_ENDED_UNEXPECTEDLY,
        ),
        logs=log_capture,
    )
    harness.verify_log_absent(log_capture, text=_CANARY)


@pytest.mark.asyncio
async def test_send_failure_disconnect_logs_send_error_exc_type_only(
    log_capture,
):
    """Transport OSError on failure disconnect logs exc_type only."""
    session, _, sock, _ = _build_session(setup_path=(_S.ACTIVE,))
    _with_oserror_send(sock)
    await asyncio.wait_for(
        session._fail_mid_call(base.BackendError(code="1008")), timeout=1.0
    )
    log_capture.verify_events(["genesys_send_error", "call_end"])
    harness.verify_contract_terms(
        _send_error_summary(session, log_capture),
        expected=dict(
            send_errors=1,
            exc_type="OSError",
            canary_in_warn=False,
            state=_S.CLOSED,
        ),
        logs=log_capture,
    )


def test_close_call_second_call_emits_no_duplicate_call_end(log_capture):
    """Calling `_close_call` twice emits exactly one `call_end` record."""
    session, _, _, _ = _build_session(setup_path=(_S.ACTIVE, _S.ENDING))
    record = call_session.CallEndRecord(cause="backend_error", code="1008")
    session._close_call(record)
    session._close_call(record)
    harness.verify_contract_terms(
        dict(
            call_ends=len(log_capture.events),
            state=session.state,
        ),
        expected=dict(call_ends=1, state=_S.CLOSED),
        logs=log_capture,
    )
