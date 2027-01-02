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
import signal
import types

import pytest
import websockets
from websockets import datastructures as ws_ds
from websockets import http11 as ws_http11
from websockets import protocol as ws_protocol

from src import call_session
from src import detached_tasks
from src import genesys_ws
from src import health
from src import pacer
from src import shutdown
from src.backends import base
from src.backends import ces_websocket
from tests.fakes import ces_server
from tests.fakes import clock as fake_clock
from tests.fakes import genesys_peer
from tests.fakes import harness
from tests.fakes import telemetry

_S = call_session.CallState
_CANARY = "canary-dependency-secret"
_DEPLOY = "projects/p1/locations/us/apps/app1/deployments/dep1"
_PCMU_MEDIA = {
    "type": "audio",
    "format": "PCMU",
    "channels": ["external"],
    "rate": 8000,
}
_START = base.SessionStart(
    session_id="sess-1",
    genesys_conv_id="conv-1",
    input_variables={"_deployment_id": _DEPLOY},
)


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
    connect=None,
    base_url: str | None = None,
    jitter=None,
):
    clk = fake_clock.FakeClock(initial_s=initial_s)
    bdeps = ces_websocket.CesBackendDeps(
        connect=connect or ces_server.RefusingCesConnect(),
        auth_client=ces_server.FakeCesAuthClient(),
        clock=clk,
    )
    tracker = detached_tasks.DetachedTaskTracker(clock=clk)
    bkwargs = {"base_url": base_url} if base_url else {}
    deps = call_session.CallDeps(
        backend_factory=lambda le: ces_websocket.CesWebSocketBackend(
            le, deps=bdeps, **bkwargs
        ),
        detached_tasks=tracker,
        unregister_open_call=on_unregister,
        clock=clk,
        jitter=jitter or call_session._full_jitter,
    )
    sock = genesys_peer.FakeGenesysSocket()
    gdeps = genesys_ws.GenesysDeps(detached_tasks=tracker, clock=clk)
    link = genesys_ws.GenesysWS(sock, "sess-1", deps=gdeps)
    link.client_session_id = "genesys-1"
    link._selected_media = dict(_PCMU_MEDIA)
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
    gdeps = genesys_ws.GenesysDeps(
        detached_tasks=detached_tasks.DetachedTaskTracker()
    )
    link = genesys_ws.GenesysWS(
        genesys_peer.FakeGenesysSocket(), "sess-1", deps=gdeps
    )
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
    async def _fail_send(
        data: str | bytes, *, timeout_s: float | None = None
    ) -> None:
        del data, timeout_s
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


async def _noop_ces_script(idx: int, ces: ces_server.FakeCesConnection) -> None:
    del idx, ces


async def _run_shared_clock_open(
    cap: telemetry.LogCapture, *, fail_first: bool
) -> dict[str, object]:
    calls = 0
    retrying = asyncio.Event()
    async with ces_server.FakeCesServer(_noop_ces_script) as srv:

        async def dial(uri: str, **kw):
            nonlocal calls
            calls += 1
            if fail_first and calls == 1:
                raise websockets.exceptions.InvalidStatus(
                    ws_http11.Response(503, _CANARY, ws_ds.Headers())
                )
            return await websockets.connect(uri, **kw)

        def jitter_fn(cap_s: float) -> float:
            retrying.set()
            return cap_s

        session, _, sock, clk = _build_session(
            initial_s=100.0,
            connect=dial,
            base_url=srv.base_url,
            jitter=jitter_fn,
        )
        task = asyncio.create_task(session.start(_START))
        if fail_first:
            await asyncio.wait_for(retrying.wait(), timeout=1.0)
            await clk.advance(0.25)
        ok = await asyncio.wait_for(task, timeout=2.0)
        opened = sock.messages("opened")
        params = opened[0]["parameters"] if opened else {}
        retries = [
            e.record for e in cap.events if e.log_type == "backend_open_retry"
        ]
        evs = health.health_checker.ces_metrics.events
        result = dict(
            ok=ok,
            calls=calls,
            state=session.state,
            opened=len(opened),
            start_paused=params.get("startPaused"),
            media=params.get("media"),
            violations=len(sock.violations),
            retry_count=len(retries),
            retry_code=retries[0].get("code") if retries else None,
            retry_error=retries[0].get("error") if retries else None,
            readiness_events=len(evs),
            readiness_errors=sum(1 for _, err, _ in evs if err),
        )
        if srv.connections:
            await srv.connections[-1].connection.close()
        await asyncio.wait_for(session.close(), timeout=2.0)
        clk.cancel_pending()
        return result


async def _run_cancel_during_setup_failure(
    cap: telemetry.LogCapture, *, variant: str
) -> dict[str, object]:
    unreg = []
    in_disconnect = asyncio.Event()
    release_disconnect = asyncio.Event()

    async def fail_403(uri: str, **kw):
        del uri, kw
        raise websockets.exceptions.InvalidStatus(
            ws_http11.Response(403, "Forbidden", ws_ds.Headers())
        )

    session, _, sock, clk = _build_session(
        initial_s=10.0, on_unregister=lambda: unreg.append(1), connect=fail_403
    )
    orig_send = sock.send

    async def slow_disconnect(
        data: str | bytes, *, timeout_s: float | None = None
    ) -> None:
        if isinstance(data, str) and '"disconnect"' in data:
            in_disconnect.set()
            await release_disconnect.wait()
        await orig_send(data, timeout_s=timeout_s)

    sock.send = slow_disconnect
    start = (
        _START
        if variant == "setup_error"
        else base.SessionStart(session_id="sess-1", input_variables={})
    )
    task = asyncio.create_task(session.start(start))
    await asyncio.wait_for(in_disconnect.wait(), timeout=1.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=1.0)
    ends = [e.record for e in cap.events if e.log_type == "call_end"]
    evs = health.health_checker.ces_metrics.events
    return dict(
        state=session.state,
        call_ends=len(ends),
        cause=ends[0].get("cause") if ends else None,
        unreg=len(unreg),
        aborted=session._backend._flags.closing,
        readiness_events=len(evs),
        readiness_errors=sum(1 for _, err, _ in evs if err),
        timers=clk.pending_timers,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fail_first,calls,retry_count,retry_code,retry_error,events",
    [
        (False, 1, 0, None, None, []),
        (True, 2, 1, "http_503", "<REDACTED>", ["backend_open_retry"]),
    ],
)
async def test_call_session_and_backend_share_one_clock_for_open_deadline(
    log_capture,
    fail_first,
    calls,
    retry_count,
    retry_code,
    retry_error,
    events,
):
    """Session and backend share one Clock across open, retry, and opened."""
    actual = await _run_shared_clock_open(log_capture, fail_first=fail_first)
    log_capture.verify_events(events)
    want = dict(
        ok=True,
        calls=calls,
        state=_S.ACTIVE,
        opened=1,
        start_paused=False,
        media=[_PCMU_MEDIA],
        violations=0,
        retry_count=retry_count,
        retry_code=retry_code,
        retry_error=retry_error,
        readiness_events=1,
        readiness_errors=0,
    )
    harness.verify_contract_terms(actual, expected=want, logs=log_capture)
    harness.verify_log_absent(log_capture, text=_CANARY)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "variant,aborted,readiness_events",
    [("setup_error", True, 1), ("invalid_input", False, 0)],
)
async def test_setup_task_cancel_during_failure_disconnect_finalizes_call(
    log_capture, variant, aborted, readiness_events
):
    """Cancelled setup failure still emits call_end, unregisters, and aborts."""
    actual = await _run_cancel_during_setup_failure(
        log_capture, variant=variant
    )
    log_capture.verify_events(["call_end"])
    want = dict(
        state=_S.CLOSED,
        call_ends=1,
        cause=variant,
        unreg=1,
        aborted=aborted,
        readiness_events=readiness_events,
        readiness_errors=0,
        timers=0,
    )
    harness.verify_contract_terms(actual, expected=want, logs=log_capture)


class _HangingOpenBackend:
    """Minimal backend ignoring `deadline` to prove CallSession's 3 s bound."""

    mode = "ces"
    agent_session_id = None

    def __init__(self, entered: asyncio.Event) -> None:
        self._entered = entered
        self.open_calls = 0
        self.abort_calls = 0

    def prepare(self, start: base.SessionStart) -> None:
        del start

    async def open(self, start=None, *, deadline=None, **_kw) -> None:
        del start, deadline
        self.open_calls += 1
        self._entered.set()
        await asyncio.Event().wait()

    async def abort(self) -> None:
        self.abort_calls += 1

    async def receive(self) -> None:
        return None


def _setup_outcome(
    *,
    session: call_session.CallSession,
    sock: genesys_peer.FakeGenesysSocket,
    cap: telemetry.LogCapture,
    extra: dict[str, object],
) -> dict[str, object]:
    ends = [e.record for e in cap.events if e.log_type == "call_end"]
    frames = sock.messages("disconnect")
    params = frames[0]["parameters"] if frames else {}
    evs = health.health_checker.ces_metrics.events
    return {
        "state": session.state,
        "opened": len(sock.messages("opened")),
        "disc_reason": params.get("reason"),
        "disc_info": params.get("info"),
        "end_cause": ends[0].get("cause") if ends else None,
        "end_code": ends[0].get("code") if ends else None,
        "readiness_events": len(evs),
        "readiness_errors": sum(1 for _, err, _ in evs if err),
        **extra,
    }


async def _run_jitter_cutoff_real_ces(
    cap: telemetry.LogCapture, monkeypatch: pytest.MonkeyPatch
) -> dict[str, object]:
    monkeypatch.setattr(ces_websocket, "SETUP_ATTEMPT_TIMEOUT_S", 3.0)
    calls = 0
    dial_entered = asyncio.Event()
    async with ces_server.FakeCesServer(_noop_ces_script, reject_first=1) as s:

        async def slow_dial(uri: str, **kw):
            nonlocal calls
            calls += 1
            dial_entered.set()
            await clk.sleep(2.8)
            return await websockets.connect(uri, **kw)

        session, _, sock, clk = _build_session(
            initial_s=0.0,
            connect=slow_dial,
            base_url=s.base_url,
            jitter=lambda _cap: 0.2,
        )
        task = asyncio.create_task(session.start(_START))
        try:
            await asyncio.wait_for(dial_entered.wait(), timeout=1.0)
            await clk.advance(2.8)
            ok = await asyncio.wait_for(task, timeout=1.0)
        finally:
            if not task.done():
                task.cancel()
                with contextlib.suppress(BaseException):
                    await asyncio.wait_for(task, timeout=1.0)
            clk.cancel_pending()
        retries = sum(
            1 for e in cap.events if e.log_type == "backend_open_retry"
        )
        return _setup_outcome(
            session=session,
            sock=sock,
            cap=cap,
            extra=dict(
                ok=ok,
                calls=calls,
                rejected=s.rejected,
                clock_s=round(clk.now(), 2),
                retries=retries,
            ),
        )


async def _run_hanging_open_3s_bound(
    cap: telemetry.LogCapture,
) -> dict[str, object]:
    clk = fake_clock.FakeClock(initial_s=5.0)
    entered = asyncio.Event()
    backend = _HangingOpenBackend(entered)
    tracker = detached_tasks.DetachedTaskTracker(clock=clk)
    sock = genesys_peer.FakeGenesysSocket()
    gdeps = genesys_ws.GenesysDeps(detached_tasks=tracker, clock=clk)
    link = genesys_ws.GenesysWS(sock, "sess-1", deps=gdeps)
    link.client_session_id = "genesys-1"
    link._selected_media = dict(_PCMU_MEDIA)
    deps = call_session.CallDeps(
        backend_factory=lambda _le: backend,
        detached_tasks=tracker,
        clock=clk,
    )
    session = call_session.CallSession(link, "sess-1", deps=deps)
    link.call = session
    task = asyncio.create_task(session.start(_START))
    await asyncio.wait_for(entered.wait(), timeout=1.0)
    await clk.advance(2.99)
    mid_state = session.state
    await clk.advance(0.01)
    ok = await asyncio.wait_for(task, timeout=1.0)
    link._cancel_timed_close()
    await clk.sleep(0)
    return _setup_outcome(
        session=session,
        sock=sock,
        cap=cap,
        extra=dict(
            ok=ok,
            calls=backend.open_calls,
            aborts=backend.abort_calls,
            mid_state=mid_state,
            timers=clk.pending_timers,
        ),
    )


async def _run_spent_budget_guard() -> dict[str, object]:
    clk = fake_clock.FakeClock(initial_s=10.0)
    backend = _HangingOpenBackend(asyncio.Event())
    tracker = detached_tasks.DetachedTaskTracker(clock=clk)
    sock = genesys_peer.FakeGenesysSocket()
    gdeps = genesys_ws.GenesysDeps(detached_tasks=tracker, clock=clk)
    link = genesys_ws.GenesysWS(sock, "sess-1", deps=gdeps)
    deps = call_session.CallDeps(
        backend_factory=lambda _le: backend,
        detached_tasks=tracker,
        clock=clk,
    )
    session = call_session.CallSession(link, "sess-1", deps=deps)
    err = await asyncio.wait_for(
        session._try_open_attempt(deadline=10.0), timeout=1.0
    )
    return dict(
        calls=backend.open_calls,
        state=session.state,
        err_code=err.code if err else None,
        timers=clk.pending_timers,
    )


async def _run_backoff_state_leave_guard(
    cap: telemetry.LogCapture,
) -> dict[str, object]:
    calls = 0
    retrying = asyncio.Event()

    async def fail_503(uri: str, **kw):
        nonlocal calls
        del uri, kw
        calls += 1
        raise websockets.exceptions.InvalidStatus(
            ws_http11.Response(503, "Unavailable", ws_ds.Headers())
        )

    def jitter_fn(cap_s: float) -> float:
        retrying.set()
        return cap_s

    session, _, _, clk = _build_session(
        initial_s=0.0, connect=fail_503, jitter=jitter_fn
    )
    task = asyncio.create_task(session.start(_START))
    await asyncio.wait_for(retrying.wait(), timeout=1.0)
    session.transition_state(_S.HANGING_UP)
    await clk.advance(0.25)
    ok = await asyncio.wait_for(task, timeout=1.0)
    ends = [e.record for e in cap.events if e.log_type == "call_end"]
    return dict(
        ok=ok,
        calls=calls,
        state=session.state,
        end_code=ends[0].get("code") if ends else None,
        timers=clk.pending_timers,
    )


async def _run_duplicate_start_guard() -> dict[str, object]:
    calls = 0
    entered = asyncio.Event()

    async def stall_connect(uri: str, **kw):
        nonlocal calls
        del uri, kw
        calls += 1
        entered.set()
        await asyncio.Event().wait()

    session, _, _, clk = _build_session(connect=stall_connect)
    first = asyncio.create_task(session.start(_START))
    await asyncio.wait_for(entered.wait(), timeout=1.0)
    second_ok = await asyncio.wait_for(session.start(_START), timeout=1.0)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(first, timeout=1.0)
    clk.cancel_pending()
    return dict(second_ok=second_ok, calls=calls, state=session.state)


async def _run_stream_end_while_end_pending(
    cap: telemetry.LogCapture,
) -> dict[str, object]:
    session, _, sock, _ = _build_session(setup_path=(_S.ACTIVE,))
    session.endsession_received = True
    await asyncio.wait_for(
        session._handle_stream_ended_v2(base.StreamEnded(code=1000)),
        timeout=1.0,
    )
    ends = [e.record for e in cap.events if e.log_type == "call_end"]
    frames = sock.messages("disconnect")
    params = frames[0]["parameters"] if frames else {}
    return dict(
        state=session.state,
        call_ends=len(ends),
        disc_info=params.get("info"),
    )


async def _run_unexpected_receive_none(
    cap: telemetry.LogCapture,
) -> dict[str, object]:
    session, _, sock, _ = _build_session(setup_path=(_S.ACTIVE,))
    session._backend._flags.v2_started = True
    session._backend._receive_queue.put_nowait(None)
    await asyncio.wait_for(session._listen_v2(), timeout=1.0)
    ends = [e.record for e in cap.events if e.log_type == "call_end"]
    frames = sock.messages("disconnect")
    params = frames[0]["parameters"] if frames else {}
    return dict(
        state=session.state,
        call_ends=len(ends),
        disc_info=params.get("info"),
    )


@pytest.mark.asyncio
async def test_setup_retry_cuts_off_when_jitter_delay_would_exceed_3s_budget(
    log_capture, monkeypatch
):
    """Retry aborts immediately when jitter delay hits the exact 3 s bound."""
    actual = await _run_jitter_cutoff_real_ces(log_capture, monkeypatch)
    log_capture.verify_events(["call_end"])
    want = dict(
        ok=False,
        state=_S.CLOSED,
        opened=0,
        disc_reason="error",
        disc_info=base.INFO_SETUP_FAILED,
        end_cause="setup_error",
        end_code="http_503",
        readiness_events=1,
        readiness_errors=1,
        calls=1,
        rejected=1,
        clock_s=2.8,
        retries=0,
    )
    harness.verify_contract_terms(actual, expected=want, logs=log_capture)


@pytest.mark.asyncio
async def test_setup_3s_clock_bound_cancels_hanging_backend_open(log_capture):
    """Setup cancels a backend open that hangs past the 3 s clock deadline."""
    actual = await _run_hanging_open_3s_bound(log_capture)
    log_capture.verify_events(["call_end"])
    want = dict(
        ok=False,
        state=_S.CLOSED,
        opened=0,
        disc_reason="error",
        disc_info=base.INFO_SETUP_FAILED,
        end_cause="setup_error",
        end_code="DEADLINE_EXCEEDED",
        readiness_events=1,
        readiness_errors=1,
        calls=1,
        aborts=1,
        mid_state=_S.OPENING,
        timers=0,
    )
    harness.verify_contract_terms(actual, expected=want, logs=log_capture)


@pytest.mark.asyncio
async def test_retry_stops_when_state_leaves_opening_during_backoff(
    log_capture,
):
    """Backoff retry exits without another open after concurrent state leave."""
    actual = await _run_backoff_state_leave_guard(log_capture)
    want = dict(ok=False, calls=1, state=_S.HANGING_UP, end_code=None, timers=0)
    harness.verify_contract_terms(actual, expected=want, logs=log_capture)


@pytest.mark.asyncio
async def test_try_open_attempt_returns_deadline_error_when_budget_spent(
    log_capture,
):
    """Spent-budget open attempt fails immediately without calling open."""
    actual = await _run_spent_budget_guard()
    want = dict(
        calls=0, state=_S.OPENING, err_code="DEADLINE_EXCEEDED", timers=0
    )
    harness.verify_contract_terms(actual, expected=want, logs=log_capture)


@pytest.mark.asyncio
async def test_duplicate_start_while_opening_returns_false_without_second_open(
    log_capture,
):
    """Concurrent second start while setup_task is active returns False."""
    actual = await _run_duplicate_start_guard()
    want = dict(second_ok=False, calls=1, state=_S.OPENING)
    harness.verify_contract_terms(actual, expected=want, logs=log_capture)


@pytest.mark.asyncio
async def test_stream_ended_skips_failure_when_end_is_already_pending(
    log_capture,
):
    """StreamEnded does not fail the call when an end is already pending."""
    actual = await _run_stream_end_while_end_pending(log_capture)
    want = dict(state=_S.ACTIVE, call_ends=0, disc_info=None)
    harness.verify_contract_terms(actual, expected=want, logs=log_capture)


@pytest.mark.asyncio
async def test_unexpected_none_from_receive_fails_call_as_backend_error(
    log_capture,
):
    """Unexpected None from receive fails the call with backend_error."""
    actual = await _run_unexpected_receive_none(log_capture)
    want = dict(
        state=_S.CLOSED,
        call_ends=1,
        disc_info=base.INFO_SESSION_ENDED_UNEXPECTEDLY,
    )
    harness.verify_contract_terms(actual, expected=want, logs=log_capture)


async def _run_error_then_close_race():
    async with harness.AdapterTestHarness.ces_default() as h:
        gws = await h.start_v2()
        await h.exchange(harness.open_frame(), until="opened")
        ces = h.ces_server.connections[0]
        timers_before = h.clock.pending_timers
        await ces.send({"sessionOutput": {}})
        await h.wait_until(lambda: h.clock.pending_timers < timers_before)
        await ces.connection.close(1008, "policy")
        await h.wait_until(lambda: bool(h.genesys.messages("disconnect")))
        await h.exchange(harness.close_frame(), until="closed")
        await h.wait_until(
            lambda: any(e.log_type == "call_end" for e in h.logs.events)
        )
        out = {
            **h.call_outcome(),
            "state": gws.call.state,
            "open_calls": h.open_calls.count,
            "unregisters": h.open_calls.unregisters,
            "disconnects": len(h.genesys.messages("disconnect")),
        }
        return out, h.logs


async def _run_hangup_vs_error_race():
    async with harness.AdapterTestHarness.ces_default() as h:
        gws = await h.start_v2()
        await h.exchange(harness.open_frame(), until="opened")
        ces = h.ces_server.connections[0]
        timers_before = h.clock.pending_timers
        await ces.send({"sessionOutput": {}})
        await h.wait_until(lambda: h.clock.pending_timers < timers_before)
        await asyncio.gather(
            gws.call.hangup(send_closed=True),
            gws.call.hangup(send_closed=False),
            ces.connection.close(1008, "policy"),
        )
        await h.wait_until(
            lambda: any(e.log_type == "call_end" for e in h.logs.events)
        )
        out = {
            **h.call_outcome(),
            "state": gws.call.state,
            "open_calls": h.open_calls.count,
            "unregisters": h.open_calls.unregisters,
            "disconnects": len(h.genesys.messages("disconnect")),
        }
        return out, h.logs


async def _run_duplicate_start_bounded():
    entered = asyncio.Event()
    release = asyncio.Event()
    prep_calls = [0]
    connect_calls = [0]

    class _CountingCesBackend(ces_websocket.CesWebSocketBackend):

        def prepare(self, start: base.SessionStart) -> None:
            prep_calls[0] += 1
            super().prepare(start)

    async def gated_connect(uri: str, **kw):
        connect_calls[0] += 1
        entered.set()
        await release.wait()
        return await websockets.connect(uri, **kw)

    async def noop_script(index, ces):
        del index, ces
        return None

    async with ces_server.FakeCesServer(noop_script) as srv:
        clk = fake_clock.FakeClock()
        tracker = detached_tasks.DetachedTaskTracker(clock=clk)
        bdeps = ces_websocket.CesBackendDeps(
            connect=gated_connect,
            auth_client=ces_server.FakeCesAuthClient(),
            clock=clk,
        )
        deps = call_session.CallDeps(
            backend_factory=lambda le: _CountingCesBackend(
                le, srv.base_url, deps=bdeps
            ),
            detached_tasks=tracker,
            clock=clk,
        )
        sock = genesys_peer.FakeGenesysSocket()
        gdeps = genesys_ws.GenesysDeps(detached_tasks=tracker, clock=clk)
        link = genesys_ws.GenesysWS(sock, "s1", deps=gdeps)
        link.client_session_id = "genesys-1"
        link._selected_media = dict(_PCMU_MEDIA)
        session = call_session.CallSession(link, "s1", deps=deps)
        link.call = session
        t1 = asyncio.create_task(session.start(_START))
        await asyncio.wait_for(entered.wait(), timeout=1.0)
        dup_opening = await asyncio.wait_for(session.start(_START), timeout=1.0)
        release.set()
        ok = await asyncio.wait_for(t1, timeout=1.0)
        dup_active = await asyncio.wait_for(session.start(_START), timeout=1.0)
        await session.hangup(send_closed=False)
        await srv.connections[0].connection.close(1000, "")
        await asyncio.wait_for(tracker.drain(1.0), timeout=1.0)
        clk.cancel_pending()
        return {
            "ok": ok,
            "dup_opening": dup_opening,
            "dup_active": dup_active,
            "prepare_calls": prep_calls[0],
            "connect_calls": connect_calls[0],
            "opened": len(sock.messages("opened")),
        }


async def _run_cancelled_setup_mid_retry(cap: telemetry.LogCapture):
    prep_calls = [0]
    connect_calls = [0]

    class _CountingCesBackend(ces_websocket.CesWebSocketBackend):

        def prepare(self, start: base.SessionStart) -> None:
            prep_calls[0] += 1
            super().prepare(start)

    async def fail_503(uri: str, **kw):
        del uri, kw
        connect_calls[0] += 1
        raise websockets.exceptions.InvalidStatus(
            ws_http11.Response(503, "Unavailable", ws_ds.Headers())
        )

    clk = fake_clock.FakeClock()
    tracker = detached_tasks.DetachedTaskTracker(clock=clk)
    bdeps = ces_websocket.CesBackendDeps(
        connect=fail_503,
        auth_client=ces_server.FakeCesAuthClient(),
        clock=clk,
    )
    deps = call_session.CallDeps(
        backend_factory=lambda le: _CountingCesBackend(le, deps=bdeps),
        detached_tasks=tracker,
        clock=clk,
        jitter=lambda _cap: 0.25,
    )
    sock = genesys_peer.FakeGenesysSocket()
    gdeps = genesys_ws.GenesysDeps(detached_tasks=tracker, clock=clk)
    link = genesys_ws.GenesysWS(sock, "s2", deps=gdeps)
    link.client_session_id = "genesys-2"
    link._selected_media = dict(_PCMU_MEDIA)
    session = call_session.CallSession(link, "s2", deps=deps)
    link.call = session
    task = asyncio.create_task(session.start(_START))
    for _ in range(100):
        if (
            any(e.log_type == "backend_open_retry" for e in cap.events)
            and clk.pending_timers > 0
        ):
            break
        await clk.sleep(0)
    task.cancel()
    cancelled = False
    try:
        await asyncio.wait_for(task, timeout=1.0)
    except asyncio.CancelledError:
        cancelled = True
    await tracker.drain(1.0)
    return {
        "cancelled": cancelled,
        "prepare_calls": prep_calls[0],
        "connect_calls": connect_calls[0],
        "opened": len(sock.messages("opened")),
        "disconnects": len(sock.messages("disconnect")),
        "call_ends": sum(1 for e in cap.events if e.log_type == "call_end"),
        "timers": clk.pending_timers,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "runner,want",
    [
        (
            _run_error_then_close_race,
            dict(
                state=_S.CLOSED,
                open_calls=0,
                unregisters=1,
                end_n=1,
                end_cause="backend_error",
                end_code="1008",
                disconnects=1,
                closed=1,
            ),
        ),
        (
            _run_hangup_vs_error_race,
            dict(
                state=_S.CLOSED,
                open_calls=0,
                unregisters=1,
                end_n=1,
                end_cause="caller_close",
                disconnects=0,
                closed=1,
            ),
        ),
    ],
)
async def test_concurrent_end_races_emit_single_call_end_and_single_winner(
    runner, want
):
    """Concurrent backend-error and hangup races yield exact single winners."""
    out, logs = await runner()
    logs.verify_events(["call_end"])
    harness.verify_contract_terms(out, expected=want, logs=logs)


@pytest.mark.asyncio
async def test_duplicate_start_in_opening_or_active_returns_false_bounded(
    log_capture,
):
    """Duplicate start while OPENING or ACTIVE returns False within bound."""
    actual = await _run_duplicate_start_bounded()
    want = dict(
        ok=True,
        dup_opening=False,
        dup_active=False,
        prepare_calls=1,
        connect_calls=1,
        opened=1,
    )
    harness.verify_contract_terms(actual, expected=want, logs=log_capture)


@pytest.mark.asyncio
async def test_cancelled_setup_mid_retry_propagates_without_opened_or_call_end(
    log_capture,
):
    """Cancelling setup mid-retry propagates with zero opened or call_end."""
    actual = await _run_cancelled_setup_mid_retry(log_capture)
    want = dict(
        cancelled=True,
        prepare_calls=1,
        connect_calls=1,
        opened=0,
        disconnects=0,
        call_ends=0,
        timers=0,
    )
    harness.verify_contract_terms(actual, expected=want, logs=log_capture)


async def _open_harness_call(h: harness.AdapterTestHarness):
    gws = await h.start_v2()
    await h.exchange(harness.open_frame(), until="opened")
    return gws, h.ces_server.connections[0]


async def _wait_call_end(h: harness.AdapterTestHarness) -> None:
    await h.wait_until(
        lambda: any(e.log_type == "call_end" for e in h.logs.events)
    )


def _fatal_outcome(h: harness.AdapterTestHarness, gws) -> dict[str, object]:
    return {
        **h.call_outcome(),
        "state": gws.call.state,
        "unregisters": h.open_calls.unregisters,
        "aborts": h.ces_aborts,
        "canary_in_wire": "RAW_PACER_CANARY" in str(h.genesys.sent),
    }


async def _run_active_receive_none(cap, monkeypatch):
    del cap, monkeypatch
    async with harness.AdapterTestHarness.ces_default() as h:
        gws, _ = await _open_harness_call(h)
        await gws.call._backend.abort()
        await _wait_call_end(h)
        return _fatal_outcome(h, gws), h.logs


async def _run_rolling_receive_none(cap, monkeypatch):
    del cap, monkeypatch
    async with harness.AdapterTestHarness.ces_default() as h:
        gws, _ = await _open_harness_call(h)
        gws.call.transition_state(_S.ROLLING)
        await gws.call._backend.abort()
        await _wait_call_end(h)
        return _fatal_outcome(h, gws), h.logs


class _FaultyStateSocket(genesys_peer.FakeGenesysSocket):
    """Leaf Genesys socket that raises once on state read when armed."""

    fault_once = False

    @property
    def state(self):
        if self.fault_once:
            self.fault_once = False
            raise RuntimeError("RAW_PACER_CANARY")
        return self._state

    @state.setter
    def state(self, value) -> None:
        self._state = value


async def _run_pacer_socket_send_fault(cap, monkeypatch):
    del cap
    monkeypatch.setattr(pacer, "SEND_INTERVAL_S", 0.0)
    async with harness.AdapterTestHarness.ces_default() as h:
        sock = _FaultyStateSocket()
        h.genesys = sock
        gws, ces = await _open_harness_call(h)
        sock.fault_once = True
        await ces.send_audio(4000)
        await _wait_call_end(h)
        return _fatal_outcome(h, gws), h.logs


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "runner",
    [
        _run_active_receive_none,
        _run_rolling_receive_none,
        _run_pacer_socket_send_fault,
    ],
)
async def test_v2_receive_none_and_pacer_error_route_to_fatal_backend_error(
    log_capture, monkeypatch, runner
):
    """v2 receive()->None (ACTIVE/ROLLING) and pacer fault end fatally."""
    actual, logs = await runner(log_capture, monkeypatch)
    logs.verify_events(["call_end"])
    want = dict(
        state=_S.CLOSED,
        unregisters=1,
        aborts=1,
        disc_reason="error",
        disc_info=base.INFO_SESSION_ENDED_UNEXPECTEDLY,
        end_cause="backend_error",
        end_code=None,
        end_n=1,
        canary_in_wire=False,
    )
    harness.verify_contract_terms(actual, expected=want, logs=logs)


async def _run_active_v2_dispatch(monkeypatch):
    monkeypatch.setattr(pacer, "SEND_INTERVAL_S", 0.0)
    async with harness.AdapterTestHarness.ces_default() as h:
        gws, ces = await _open_harness_call(h)
        await ces.send_audio(4000)
        await h.wait_until(lambda: h.genesys.audio_bytes() >= 4000)
        audio_bytes = h.genesys.audio_bytes()
        await ces.send({"interruptionSignal": {}})
        await h.wait_until(lambda: bool(h.genesys.messages("event")))
        await ces.send_audio(4000)
        await h.wait_until(lambda: gws.call.pacer._turn_active)
        await ces.send({"sessionOutput": {"turnCompleted": True}})
        await h.wait_until(lambda: not gws.call.pacer._turn_active)
        entities = [
            e.get("type")
            for m in h.genesys.messages("event")
            for e in m["parameters"]["entities"]
        ]
        underruns = sum(e.log_type == "pacer_underrun" for e in h.logs.events)
        return {
            "audio_received": audio_bytes >= 4000,
            "barge_in_events": entities,
            "turn_active": gws.call.pacer._turn_active,
            "underruns": underruns,
        }, h.logs


@pytest.mark.asyncio
async def test_active_v2_dispatch_forwards_audio_barge_in_and_turn_complete(
    monkeypatch,
):
    """ACTIVE v2 dispatch routes AudioOut, BargeIn, and TurnComplete."""
    out, logs = await _run_active_v2_dispatch(monkeypatch)
    logs.verify_events(["ces_recv_interruption_clear", "genesys_send_barge_in"])
    want = dict(
        audio_received=True,
        barge_in_events=["barge_in"],
        turn_active=False,
        underruns=0,
    )
    harness.verify_contract_terms(out, expected=want, logs=logs)


@pytest.mark.parametrize(
    "path,target",
    [
        ((_S.ACTIVE, _S.ENDING), _S.ENDING),
        ((_S.ACTIVE, _S.HANGING_UP), _S.HANGING_UP),
        ((_S.ACTIVE, _S.ENDING, _S.CLOSED), _S.CLOSED),
    ],
)
def test_pause_in_ending_hanging_up_or_closed_spawns_no_silence_task(
    path, target
):
    """pause() in ENDING, HANGING_UP, or CLOSED spawns zero silence task."""
    session, _, sock, _ = _build_session(setup_path=path)
    session.pause()
    actual = dict(
        state=session.state,
        silence_task=session._silence_task,
        audio_bytes=sock.audio_bytes(),
    )
    harness.verify_contract_terms(
        actual, expected=dict(state=target, silence_task=None, audio_bytes=0)
    )


async def _run_end_drain_discards_300_events(monkeypatch):
    monkeypatch.setattr(pacer, "SEND_INTERVAL_S", 0.0)
    sent_300 = asyncio.Event()
    async with harness.AdapterTestHarness.ces_default() as h:
        gws, ces = await _open_harness_call(h)
        orig_send = h.genesys.send

        async def gated_audio(
            data: str | bytes, *, timeout_s: float | None = None
        ) -> None:
            if isinstance(data, bytes):
                await sent_300.wait()
            await orig_send(data, timeout_s=timeout_s)

        h.genesys.send = gated_audio
        gws.call.pacer.enqueue(b"\x7f" * 4000)
        await gws.call._cancel_tasks_for_ending()
        drain = asyncio.create_task(gws.call._drain_for_ending())
        await h.clock.sleep(0)
        try:
            for idx in range(300):
                await asyncio.wait_for(
                    ces.send({"sessionOutput": {"text": f"m{idx}"}}),
                    timeout=1.0,
                )
            await h.wait_until(
                lambda: sum(
                    e.log_type == "ces_recv_text" for e in h.logs.events
                )
                == 300
                and gws.call._backend._receive_queue.qsize() == 0
            )
            sent_300.set()
            await h.wait_until(drain.done, step_s=0.5)
        finally:
            sent_300.set()
            if not drain.done():
                drain.cancel()
                await gws.call._backend.abort()
                ces.connection.transport.abort()
        queue_after_drain = gws.call._backend._receive_queue.qsize()
        await asyncio.wait_for(ces.connection.close(1000, ""), timeout=1.0)
        await gws.call._backend.finish()
        evs = h.logs.events
        return {
            "drain_done": drain.result(),
            "queue_size": queue_after_drain,
            "recv_count": sum(e.log_type == "ces_recv_text" for e in evs),
            "halfclose_errors": sum(
                e.log_type == "ces_halfclose_error" for e in evs
            ),
            "errors": sum(e.level in telemetry.ERR_LEVELS for e in evs),
        }, h.logs


@pytest.mark.asyncio
async def test_end_drain_discards_backend_events_no_stall_or_halfclose_err(
    monkeypatch,
):
    """End drain reads and drops 300 backend events with zero errors."""
    out, logs = await _run_end_drain_discards_300_events(monkeypatch)
    want = dict(
        drain_done=True,
        queue_size=0,
        recv_count=300,
        halfclose_errors=0,
        errors=0,
    )
    harness.verify_contract_terms(out, expected=want, logs=logs)


def _call_end_metrics(logs: telemetry.LogCapture) -> dict[str, object]:
    rec = next(e.record for e in logs.events if e.log_type == "call_end")
    return dict(
        duration_ms=rec.get("duration_ms"),
        setup_ms=rec.get("setup_ms"),
        agent_idle_ms=rec.get("agent_idle_ms"),
    )


async def _open_timed_call(h: harness.AdapterTestHarness):
    async def timed_connect(uri: str, **kw):
        await h.clock.advance(0.120)
        return await h.ces_connect(uri, **kw)

    gws = await h.start_v2(connect=timed_connect)
    await h.exchange(harness.open_frame(), until="opened")
    return gws, h.ces_server.connections[0]


async def _run_metrics_before_open():
    async with harness.AdapterTestHarness.ces_default() as h:
        gws = await h.start_v2()
        await h.clock.advance(0.050)
        await gws.call.hangup(send_closed=True)
        return _call_end_metrics(h.logs), h.logs


async def _run_metrics_invalid_input():
    async with harness.AdapterTestHarness.ces_default() as h:
        await h.start_v2()
        h.genesys.push(harness.open_frame(iv={}))
        await _wait_call_end(h)
        return _call_end_metrics(h.logs), h.logs


async def _run_metrics_no_audio():
    async with harness.AdapterTestHarness.ces_default() as h:
        _, ces = await _open_timed_call(h)
        await h.clock.advance(0.400)
        await h.exchange(harness.close_frame(), until="closed")
        await ces.connection.close(1000, "")
        await _wait_call_end(h)
        return _call_end_metrics(h.logs), h.logs


async def _run_metrics_audio_idle():
    async with harness.AdapterTestHarness.ces_default() as h:
        gws, ces = await _open_timed_call(h)
        await h.clock.advance(0.200)
        await ces.send_audio(160)
        await h.wait_until(
            lambda: gws.call._timing.last_agent_activity_at is not None
        )
        await h.clock.advance(0.300)
        await h.exchange(harness.close_frame(), until="closed")
        await ces.connection.close(1000, "")
        await _wait_call_end(h)
        return _call_end_metrics(h.logs), h.logs


async def _run_metrics_agent_end():
    async with harness.AdapterTestHarness.ces_default() as h:
        _, ces = await _open_timed_call(h)
        await h.clock.advance(0.200)
        await ces.send({"endSession": {}})
        await asyncio.wait_for(ces.closed.wait(), 2.0)
        await _wait_call_end(h)
        return _call_end_metrics(h.logs), h.logs


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("runner", "expected"),
    [
        (
            _run_metrics_before_open,
            dict(duration_ms=50, setup_ms=None, agent_idle_ms=None),
        ),
        (
            _run_metrics_invalid_input,
            dict(duration_ms=0, setup_ms=None, agent_idle_ms=None),
        ),
        (
            _run_metrics_no_audio,
            dict(duration_ms=520, setup_ms=120, agent_idle_ms=None),
        ),
        (
            _run_metrics_audio_idle,
            dict(duration_ms=620, setup_ms=120, agent_idle_ms=300),
        ),
        (
            _run_metrics_agent_end,
            dict(duration_ms=320, setup_ms=120, agent_idle_ms=0),
        ),
    ],
)
async def test_call_end_metrics_measure_duration_setup_and_agent_idle(
    runner, expected
):
    """call_end metrics measure duration, setup, and agent_idle accurately."""
    actual, logs = await runner()
    logs.verify_events(["call_end"])
    harness.verify_contract_terms(actual, expected=expected, logs=logs)


async def _run_agent_end_then_close_race():
    async with harness.AdapterTestHarness.ces_default() as h:
        gws, ces = await _open_harness_call(h)
        await ces.send({"endSession": {}})
        await asyncio.wait_for(ces.closed.wait(), 2.0)
        await h.exchange(harness.close_frame(), until="closed")
        await _wait_call_end(h)
        out = {
            **h.call_outcome(),
            "state": gws.call.state,
            "open_calls": h.open_calls.count,
            "unregisters": h.open_calls.unregisters,
            "disconnects": len(h.genesys.messages("disconnect")),
        }
        return out, h.logs


async def _run_hangup_vs_agent_end_race():
    async with harness.AdapterTestHarness.ces_default() as h:
        gws, ces = await _open_harness_call(h)
        await asyncio.gather(
            gws.call.hangup(send_closed=True),
            ces.send({"endSession": {}}),
        )
        await ces.connection.close(1000, "")
        await _wait_call_end(h)
        out = {
            **h.call_outcome(),
            "state": gws.call.state,
            "open_calls": h.open_calls.count,
            "unregisters": h.open_calls.unregisters,
            "disconnects": len(h.genesys.messages("disconnect")),
        }
        return out, h.logs


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("runner", "want"),
    [
        (
            _run_agent_end_then_close_race,
            dict(
                state=_S.CLOSED,
                open_calls=0,
                unregisters=1,
                end_n=1,
                end_cause="agent_end",
                disconnects=1,
                closed=1,
            ),
        ),
        (
            _run_hangup_vs_agent_end_race,
            dict(
                state=_S.CLOSED,
                open_calls=0,
                unregisters=1,
                end_n=1,
                end_cause="caller_close",
                disconnects=0,
                closed=1,
            ),
        ),
    ],
)
async def test_concurrent_agent_end_and_hangup_race_emits_exact_single_call_end(
    runner, want
):
    """Concurrent agent end and hangup yield exact deterministic winners."""
    out, logs = await runner()
    logs.verify_events(["call_end"])
    harness.verify_contract_terms(out, expected=want, logs=logs)


async def _run_agent_end_drain_cancels_discard_reader():
    h = harness.AdapterTestHarness.ces_default().with_slow_genesys_send(
        "disconnect"
    )
    async with h:
        gws, ces = await _open_harness_call(h)
        try:
            await ces.send({"endSession": {}})
            await asyncio.wait_for(h.genesys_send_paused.wait(), 2.0)
            await ces.send({"sessionOutput": {"text": "after-drain"}})
            await h.wait_until(
                lambda: any(
                    e.log_type == "ces_recv_text" for e in h.logs.events
                )
            )
            for _ in range(10):
                await h.clock.sleep(0)
            queued_after_drain = gws.call._backend._receive_queue.qsize()
        finally:
            h.release_genesys_send()
        await asyncio.wait_for(ces.closed.wait(), 2.0)
        await h.wait_until(
            lambda: any(e.log_type == "call_end" for e in h.logs.events)
        )
        out = {
            **h.call_outcome(),
            "queued_after_drain": queued_after_drain,
            "ces_closed": ces.closed.is_set(),
        }
        return out, h.logs


@pytest.mark.asyncio
async def test_agent_end_drain_cancels_discard_reader_leaving_event_queued():
    """End drain cancels its discard reader so later events stay queued."""
    out, logs = await _run_agent_end_drain_cancels_discard_reader()
    logs.verify_events(["call_end"])
    want = dict(
        disc_reason="completed",
        end_cause="agent_end",
        queued_after_drain=1,
        ces_closed=True,
    )
    harness.verify_contract_terms(out, expected=want, logs=logs)


async def _enter_duration_drain(h: harness.AdapterTestHarness):
    gws, ces = await _open_harness_call(h)
    seen_at_open = len(ces.received)
    await ces.send_audio(8000)
    await h.wait_until(
        lambda: any(e.log_type == "ces_recv_audio" for e in h.logs.events)
    )
    await h.clock.advance(call_session.CALL_DURATION_LIMIT_S)
    await h.wait_until(lambda: gws.call.state is _S.ENDING)
    return gws, ces, seen_at_open


async def _collect_duration_interrupt_outcome(
    h: harness.AdapterTestHarness, ces, seen_at_open: int
):
    await _wait_call_end(h)
    await asyncio.wait_for(ces.wait_for(lambda m: "clientHalfClose" in m), 2.0)
    await ces.connection.close(1000, "")
    await asyncio.wait_for(ces.closed.wait(), 2.0)
    h.genesys.end()
    await h.clock.sleep(0)
    post_open = ces.received[seen_at_open:]
    events = [m for m in post_open if "event" in m.get("realtimeInput", {})]
    out = {
        **h.call_outcome(),
        "disconnects": len(h.genesys.messages("disconnect")),
        "half_close": any("clientHalfClose" in m for m in post_open),
        "events": events,
        "timers": h.clock.pending_timers,
    }
    return out, h.logs


async def _run_close_during_duration_drain():
    async with harness.AdapterTestHarness.ces_default() as h:
        _, ces, seen = await _enter_duration_drain(h)
        await h.exchange(harness.close_frame(), until="closed")
        return await _collect_duration_interrupt_outcome(h, ces, seen)


async def _run_drop_during_duration_drain():
    async with harness.AdapterTestHarness.ces_default() as h:
        _, ces, seen = await _enter_duration_drain(h)
        h.genesys.drop(websockets.exceptions.ConnectionClosedError(None, None))
        return await _collect_duration_interrupt_outcome(h, ces, seen)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("runner", "closed"),
    [
        (_run_close_during_duration_drain, 1),
        (_run_drop_during_duration_drain, 0),
    ],
)
async def test_genesys_close_during_duration_drain_keeps_duration_cause(
    runner, closed
):
    """Caller close/drop during 3540 s drain keeps duration_limit, no disc."""
    actual, logs = await runner()
    logs.verify_events(["call_end"])
    want = dict(
        closed=closed,
        disconnects=0,
        half_close=True,
        events=[],
        end_cause="duration_limit",
        end_sys_error=None,
        timers=0,
    )
    harness.verify_contract_terms(actual, expected=want, logs=logs)


def _duration_race_outcome(h: harness.AdapterTestHarness, gws):
    return {
        **h.call_outcome(),
        "state": gws.call.state,
        "open_calls": h.open_calls.count,
        "unregisters": h.open_calls.unregisters,
        "disconnects": len(h.genesys.messages("disconnect")),
    }


async def _run_duration_then_close_race():
    async with harness.AdapterTestHarness.ces_default() as h:
        gws, ces = await _open_harness_call(h)
        await h.clock.advance(call_session.CALL_DURATION_LIMIT_S)
        await asyncio.wait_for(
            ces.wait_for(lambda m: "clientHalfClose" in m), 2.0
        )
        await h.exchange(harness.close_frame(), until="closed")
        await ces.connection.close(1000, "")
        await asyncio.wait_for(ces.closed.wait(), 2.0)
        await _wait_call_end(h)
        return _duration_race_outcome(h, gws), h.logs


async def _run_hangup_vs_duration_race():
    async with harness.AdapterTestHarness.ces_default() as h:
        gws, ces = await _open_harness_call(h)
        await h.clock.advance(call_session.CALL_DURATION_LIMIT_S - 0.1)
        await asyncio.gather(
            gws.call.hangup(send_closed=True),
            h.clock.advance(0.1),
        )
        await ces.connection.close(1000, "")
        await asyncio.wait_for(ces.closed.wait(), 2.0)
        await _wait_call_end(h)
        return _duration_race_outcome(h, gws), h.logs


async def _run_duration_vs_agent_end_race():
    async with harness.AdapterTestHarness.ces_default() as h:
        gws, ces, _ = await _enter_duration_drain(h)
        await ces.send({"endSession": {}})
        await h.wait_until(
            lambda: any(
                e.log_type == "ces_recv_endsession" for e in h.logs.events
            )
        )
        await gws.call.stop_audio()
        await asyncio.wait_for(ces.closed.wait(), 2.0)
        await _wait_call_end(h)
        return _duration_race_outcome(h, gws), h.logs


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("runner", "want"),
    [
        (
            _run_duration_then_close_race,
            dict(
                state=_S.CLOSED,
                open_calls=0,
                unregisters=1,
                end_n=1,
                end_cause="duration_limit",
                disconnects=1,
                closed=1,
            ),
        ),
        (
            _run_hangup_vs_duration_race,
            dict(
                state=_S.CLOSED,
                open_calls=0,
                unregisters=1,
                end_n=1,
                end_cause="caller_close",
                disconnects=0,
                closed=1,
            ),
        ),
        (
            _run_duration_vs_agent_end_race,
            dict(
                state=_S.CLOSED,
                open_calls=0,
                unregisters=1,
                end_n=1,
                end_cause="duration_limit",
                disconnects=1,
                closed=0,
            ),
        ),
    ],
)
async def test_concurrent_duration_limit_and_hangup_emits_exact_single_end(
    runner, want
):
    """Concurrent duration limit, hangup, and agent end emit one call_end."""
    out, logs = await runner()
    logs.verify_events(["call_end"])
    harness.verify_contract_terms(out, expected=want, logs=logs)


_D = call_session.RolloverDecision
_O = base.Outcome
_VETO_CASES = [
    pytest.param(
        (3510.0, False, _O.ROLLOVER), _D.PROCEED, id="at_30s_rollover"
    ),
    pytest.param((3510.0, False, _O.RESTART), _D.PROCEED, id="at_30s_restart"),
    pytest.param(
        (3510.0, False, _O.RESTART_WARN), _D.PROCEED, id="at_30s_restart_warn"
    ),
    pytest.param(
        (3510.001, False, _O.ROLLOVER), _D.IGNORE, id="under_30s_rollover"
    ),
    pytest.param(
        (3510.001, False, _O.RESTART), _D.END_AT_LIMIT, id="under_30s_restart"
    ),
    pytest.param(
        (3510.001, False, _O.RESTART_WARN),
        _D.END_AT_LIMIT,
        id="under_30s_restart_warn",
    ),
    pytest.param((3510.0, False, _O.FATAL), _D.IGNORE, id="fatal_ignored"),
    pytest.param(
        (3510.0, False, _O.OUTCOME_UNSPECIFIED),
        _D.IGNORE,
        id="unspecified_ignored",
    ),
    pytest.param(
        (3530.0, True, _O.RESTART), _D.IGNORE, id="end_pending_beats_restart"
    ),
]


async def _eval_veto_case(
    elapsed_s: float, end_pending: bool, outcome: base.Outcome
) -> call_session.RolloverDecision:
    sess, _, _, clk = _build_session(setup_path=(_S.ACTIVE,))
    await clk.advance(elapsed_s)
    sess.endsession_received = end_pending
    return sess._check_rollover_veto(outcome)


@pytest.mark.asyncio
@pytest.mark.parametrize("case,want", _VETO_CASES)
async def test_rollover_veto_boundary_at_30s_and_end_pending_precedence(
    case, want
):
    """Exact 30 s proceeds; under-30 s splits; end-pending beats RESTART."""
    decision = await _eval_veto_case(*case)
    harness.verify_contract_terms(
        {"decision": decision}, expected={"decision": want}
    )


async def _route_active_input() -> dict[str, object]:
    async with harness.AdapterTestHarness.ces_default() as h:
        gws, ces = await _open_harness_call(h)
        await gws.call.send_audio(b"\xaa" * 160)
        await gws.call.send_dtmf("5")
        await ces.wait_for(
            lambda m: m.get("realtimeInput", {}).get("dtmf") == "5"
        )
        sent = sum(
            1 for m in ces.received if "audio" in m.get("realtimeInput", {})
        )
        return {"sent_audio": sent, "rolling": []}


async def _route_rolling_input() -> dict[str, object]:
    async with harness.AdapterTestHarness.ces_default() as h:
        gws, ces = await _open_harness_call(h)
        gws.call.transition_state(_S.ROLLING)
        await gws.call.send_audio(b"\xbb" * 160)
        await gws.call.send_dtmf("7")
        await gws.call.send_audio(b"\xcc" * 160)
        sent = sum(
            1 for m in ces.received if "audio" in m.get("realtimeInput", {})
        )
        items = [
            (it.kind, it.data) for it in gws.call._rolling_buffer.peek_items()
        ]
        return {"sent_audio": sent, "rolling": items}


def _make_dropped_route(path: tuple[call_session.CallState, ...]):
    async def _run() -> dict[str, object]:
        sess, _, _, _ = _build_session(setup_path=path)
        await sess.send_audio(b"\x01" * 160)
        await sess.send_dtmf("9")
        return {
            "sent_audio": 0,
            "rolling": list(sess._rolling_buffer.peek_items()),
        }

    return _run


_STATE_ROUTING_CASES = [
    pytest.param(
        _route_active_input, {"sent_audio": 1, "rolling": []}, id="active"
    ),
    pytest.param(
        _route_rolling_input,
        {
            "sent_audio": 0,
            "rolling": [
                ("audio", b"\xbb" * 160),
                ("dtmf", "7"),
                ("audio", b"\xcc" * 160),
            ],
        },
        id="rolling",
    ),
    pytest.param(
        _make_dropped_route(()), {"sent_audio": 0, "rolling": []}, id="opening"
    ),
    pytest.param(
        _make_dropped_route((_S.ACTIVE, _S.ENDING)),
        {"sent_audio": 0, "rolling": []},
        id="ending",
    ),
    pytest.param(
        _make_dropped_route((_S.ACTIVE, _S.HANGING_UP)),
        {"sent_audio": 0, "rolling": []},
        id="hanging_up",
    ),
    pytest.param(
        _make_dropped_route((_S.ACTIVE, _S.ENDING, _S.CLOSED)),
        {"sent_audio": 0, "rolling": []},
        id="closed",
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("runner,want", _STATE_ROUTING_CASES)
async def test_send_audio_dtmf_and_pause_respect_call_state_routing(
    runner, want
):
    """Audio/DTMF forward in ACTIVE, buffer in ROLLING, drop in other states."""
    out = await asyncio.wait_for(runner(), 5.0)
    harness.verify_contract_terms(out, expected=want)


async def _run_unexpected_rollover_task_error():
    async with harness.AdapterTestHarness.ces_default() as h:
        gws, _ = await _open_harness_call(h)

        async def boom():
            raise RuntimeError("secret-rollover-boom")

        gws.call._backend.rollover = boom
        await h.trigger_goaway(0)
        await _wait_call_end(h)
        err_recs = [
            e for e in h.logs.events if e.log_type == "rollover_task_error"
        ]
        schema = telemetry.load_log_event_schema()
        out = {
            **h.call_outcome(),
            "state": gws.call.state,
            "err_logs": [
                (e.level, e.record.get("exc_type"), "error" in e.record)
                for e in err_recs
            ],
            "schema_errs": [
                err
                for e in err_recs
                for err in telemetry.validate_log_record(e.record, schema)
            ],
            "secret_in_wire": "secret-rollover-boom" in str(h.genesys.sent),
            "rolling_bytes": gws.call._rolling_buffer.buffered_bytes,
            "aborts": h.ces_aborts,
        }
        return out, h.logs


@pytest.mark.asyncio
async def test_rollover_task_unexpected_error_logs_and_ends_call():
    """Unexpected rollover task error logs exc_type only and ends call."""
    out, logs = await asyncio.wait_for(
        _run_unexpected_rollover_task_error(), 5.0
    )
    logs.verify_events(["rollover_task_error", "call_end"])
    want = dict(
        opened=1,
        closed=0,
        disc_reason="error",
        disc_info=base.INFO_SESSION_ENDED_UNEXPECTEDLY,
        disc_vars=None,
        end_cause="backend_error",
        end_code=None,
        end_sys_error=None,
        end_n=1,
        retries=[],
        warnings=0,
        readiness_events=1,
        readiness_errors=0,
        state=_S.CLOSED,
        err_logs=[("ERROR", "RuntimeError", False)],
        schema_errs=[],
        secret_in_wire=False,
        rolling_bytes=0,
        aborts=1,
    )
    harness.verify_contract_terms(out, expected=want, logs=logs)
    harness.verify_log_absent(logs, text="secret-rollover-boom")


def _stall_second_connect(
    h: harness.AdapterTestHarness, gate: asyncio.Event, started: asyncio.Event
):
    async def connect(uri: str, **kwargs):
        if h.connect_calls >= 1:
            started.set()
            await gate.wait()
        return await h.ces_connect(uri, **kwargs)

    return connect


async def _cancel_hangup_while_rolling(
    h: harness.AdapterTestHarness, gws, *, gate: asyncio.Event
) -> dict[str, object]:
    rtask = gws.call._rollover_state.task
    await gws.call.send_audio(b"\x11" * 1600)
    h.genesys.push(harness.close_frame())
    await asyncio.wait_for(h.genesys_send_paused.wait(), 2.0)
    await h.cancel_connection()
    gate.set()
    await asyncio.wait_for(asyncio.wait((rtask,)), 2.0)
    return dict(
        state=gws.call.state,
        rtask_done=rtask.done(),
        rolling_bytes=gws.call._rolling_buffer.buffered_bytes,
        connect_calls=h.connect_calls,
        end_n=h.call_outcome()["end_n"],
        end_cause=h.call_outcome()["end_cause"],
    )


async def _run_hangup_cancelled_in_closed_ack_rolling():
    gate, started = asyncio.Event(), asyncio.Event()
    h = harness.AdapterTestHarness.ces_default().with_slow_genesys_send(
        "closed"
    )
    async with h:
        gws = await h.start_v2(connect=_stall_second_connect(h, gate, started))
        await h.exchange(harness.open_frame(), until="opened")
        await h.trigger_goaway(0)
        await asyncio.wait_for(started.wait(), 2.0)
        out = await _cancel_hangup_while_rolling(h, gws, gate=gate)
        return out, h.logs


@pytest.mark.asyncio
async def test_hangup_cancelled_in_closed_ack_while_rolling_cancels_loop():
    """Hang-up cancelled in closed ack cancels rollover and clears buffer."""
    out, logs = await asyncio.wait_for(
        _run_hangup_cancelled_in_closed_ack_rolling(), 5.0
    )
    logs.verify_events(["call_end"])
    want = dict(
        state=_S.CLOSED,
        rtask_done=True,
        rolling_bytes=0,
        connect_calls=1,
        end_n=1,
        end_cause="caller_close",
    )
    harness.verify_contract_terms(out, expected=want, logs=logs)


def _run_loop_exit_with_end_pending() -> dict[str, object]:
    sess, _, _, _ = _build_session(setup_path=(_S.ACTIVE, _S.ROLLING))
    sess._rollover_state.active_since_enter = True
    sess._rolling_buffer.append_audio(b"\x22" * 1600)
    sess.endsession_received = True
    sess._finish_rollover_to_active()
    return dict(
        state=sess.state,
        rolling_bytes=sess._rolling_buffer.buffered_bytes,
        active_flag=sess._rollover_state.active_since_enter,
    )


def test_rollover_loop_exit_with_end_pending_clears_rolling_buffer():
    """Rollover loop exit with an end pending clears caller audio buffer."""
    out = _run_loop_exit_with_end_pending()
    want = dict(state=_S.ACTIVE, rolling_bytes=0, active_flag=False)
    harness.verify_contract_terms(out, expected=want)


def _fail_input_transport() -> ces_server.FakeCesTransport:
    async def on_send(msg: str | bytes) -> None:
        if isinstance(msg, str) and '"realtimeInput"' in msg:
            raise RuntimeError("flush-transport-failure")

    return ces_server.FakeCesTransport(on_send=on_send)


def _dial_failing_repl(
    h: harness.AdapterTestHarness, gate: asyncio.Event, started: asyncio.Event
):
    async def connect(uri: str, **kwargs):
        if h.connect_calls >= 1:
            started.set()
            await gate.wait()
            return _fail_input_transport()
        return await h.ces_connect(uri, **kwargs)

    return connect


async def _open_confirmed_and_abort(
    h: harness.AdapterTestHarness, gate: asyncio.Event, started: asyncio.Event
):
    gws = await h.start_v2(connect=_dial_failing_repl(h, gate, started))
    await h.exchange(harness.open_frame(), until="opened")
    ces0 = h.ces_server.connections[0]
    await ces0.send_audio(160)
    await h.wait_until(lambda: gws.call._backend._active.confirmed)
    ces0.connection.transport.abort()
    await asyncio.wait_for(started.wait(), 2.0)
    return gws


async def _trigger_flush_send_error(
    h: harness.AdapterTestHarness, gws, gate: asyncio.Event
) -> dict[str, object]:
    listen_alive = not gws.call._listen_task.done()
    await gws.call.send_audio(b"\x55" * 80800)
    gate.set()
    await _wait_call_end(h)
    drops = [
        (e.record.get("buffer"), e.record.get("dropped_bytes"))
        for e in h.logs.events
        if e.log_type == "input_buffer_dropped"
    ]
    return dict(
        listen_alive=listen_alive,
        drops=drops,
        end_cause=h.call_outcome()["end_cause"],
        end_code=h.call_outcome()["end_code"],
        disc_info=h.call_outcome()["disc_info"],
        readiness_errors=h.call_outcome()["readiness_errors"],
        state=gws.call.state,
    )


async def _run_restart_warn_and_flush_send_error():
    gate, started = asyncio.Event(), asyncio.Event()
    async with harness.AdapterTestHarness.ces_default() as h:
        gws = await _open_confirmed_and_abort(h, gate, started)
        return await _trigger_flush_send_error(h, gws, gate), h.logs


@pytest.mark.asyncio
async def test_restart_warn_keeps_listener_and_flush_send_error_ends():
    """RESTART_WARN keeps listener alive; flush send error logs drop & ends."""
    out, logs = await asyncio.wait_for(
        _run_restart_warn_and_flush_send_error(), 5.0
    )
    logs.verify_events(["input_buffer_dropped", "call_end"])
    want = dict(
        listen_alive=True,
        drops=[("rolling", 800)],
        end_cause="backend_error",
        end_code=None,
        disc_info=base.INFO_SESSION_ENDED_UNEXPECTEDLY,
        readiness_errors=0,
        state=_S.CLOSED,
    )
    harness.verify_contract_terms(out, expected=want, logs=logs)


def _wrap_stop_with_hangup(call) -> None:
    orig_stop = call._pacer.stop
    fired = False

    async def stop_and_hangup():
        nonlocal fired
        if not fired:
            fired = True
            await call.hangup(send_closed=True)
        await orig_stop()

    call._pacer.stop = stop_and_hangup


async def _run_fail_mid_call_skips_disc_after_close() -> dict[str, object]:
    async with harness.AdapterTestHarness.ces_default() as h:
        gws = await h.start_v2()
        await h.exchange(harness.open_frame(), until="opened")
        ces0 = h.ces_server.connections[0]
        await ces0.send_audio(160)
        await h.wait_until(lambda: gws.call._backend._active.confirmed)
        _wrap_stop_with_hangup(gws.call)
        await ces0.connection.close(1007, "unsupported")
        await _wait_call_end(h)
        return dict(
            disc_n=len(h.genesys.messages("disconnect")),
            closed_n=len(h.genesys.messages("closed")),
            end_cause=h.call_outcome()["end_cause"],
            end_code=h.call_outcome()["end_code"],
            state=gws.call.state,
        )


def _trace_rollover(call, order: list[str], repl_aborted: list[bool]) -> None:
    orig_rollover = call._backend.rollover

    async def traced_rollover():
        try:
            await orig_rollover()
        finally:
            repl_aborted.append(call._backend._pending is None)
            order.append("rollover_unwound")

    call._backend.rollover = traced_rollover


def _trace_drain(call, order: list[str]) -> None:
    orig_drain = call._drain_pacer_for_end

    async def traced_drain():
        order.append("drain_started")
        await orig_drain()

    call._drain_pacer_for_end = traced_drain


async def _start_traced_replaying_rollover(
    h: harness.AdapterTestHarness, gate: asyncio.Event, started: asyncio.Event
):
    gws = await h.start_v2(connect=_stall_second_connect(h, gate, started))
    await h.exchange(harness.open_frame(), until="opened")
    await h.ces_server.connections[0].send_audio(160)
    await h.wait_until(lambda: gws.call._backend._active.confirmed)
    return gws


async def _finish_traced_agent_end(
    h: harness.AdapterTestHarness, gws, gate: asyncio.Event
) -> bool:
    await gws.call._backend.send_audio(b"\x11" * 16000)
    gate.set()
    await h.wait_until(lambda: gws.call._backend._rollover.replaying)
    ces1 = h.ces_server.connections[1]
    await h.ces_server.connections[0].send({"endSession": {}})
    await h.wait_until(
        lambda: any(e.log_type == "call_end" for e in h.logs.events), step_s=0.5
    )
    await asyncio.wait_for(ces1.closed.wait(), 2.0)
    return ces1.closed.is_set()


async def _run_rollover_cancel_precedes_drain() -> dict[str, object]:
    gate, started = asyncio.Event(), asyncio.Event()
    order: list[str] = []
    repl_aborted: list[bool] = []
    async with harness.AdapterTestHarness.ces_default() as h:
        gws = await _start_traced_replaying_rollover(h, gate, started)
        _trace_rollover(gws.call, order, repl_aborted)
        _trace_drain(gws.call, order)
        await h.trigger_goaway(0)
        await asyncio.wait_for(started.wait(), 2.0)
        new_closed = await _finish_traced_agent_end(h, gws, gate)
        return dict(
            order=order,
            repl_aborted=repl_aborted,
            new_closed=new_closed,
            end_cause=h.call_outcome()["end_cause"],
        )


async def _run_skip_disc_and_cancel_order():
    return dict(
        skip_disc=await _run_fail_mid_call_skips_disc_after_close(),
        cancel_order=await _run_rollover_cancel_precedes_drain(),
    )


@pytest.mark.asyncio
async def test_fail_mid_call_skips_disc_and_rollover_cancel_before_drain():
    """Failure skips disconnect after close; rollover unwind precedes drain."""
    out = await asyncio.wait_for(_run_skip_disc_and_cancel_order(), 5.0)
    want = dict(
        skip_disc=dict(
            disc_n=0,
            closed_n=1,
            end_cause="backend_error",
            end_code="1007",
            state=_S.CLOSED,
        ),
        cancel_order=dict(
            order=["rollover_unwound", "drain_started"],
            repl_aborted=[True],
            new_closed=True,
            end_cause="agent_end",
        ),
    )
    harness.verify_contract_terms(out, expected=want)


async def _wait_first_repl_audio(h: harness.AdapterTestHarness) -> None:
    await h.wait_until(lambda: len(h.ces_server.connections) >= 2)
    await h.ces_server.connections[1].wait_for(
        lambda m: "audio" in m.get("realtimeInput", {})
    )


async def _start_gated_flush(h: harness.AdapterTestHarness, *, chunk: bytes):
    gate, started = asyncio.Event(), asyncio.Event()
    gws = await h.start_v2(connect=_stall_second_connect(h, gate, started))
    await h.exchange(harness.open_frame(), until="opened")
    await h.trigger_goaway(0)
    await asyncio.wait_for(started.wait(), 2.0)
    await gws.call.send_audio(chunk)
    gate.set()
    await _wait_first_repl_audio(h)
    return gws


async def _run_same_tick_cancel_vs_retry() -> dict[str, object]:
    async with harness.AdapterTestHarness.ces_default() as h:
        gws = await _start_gated_flush(h, chunk=b"\x01" * 1600)
        connects_before = h.connect_calls
        rtask = gws.call._rollover_state.task
        gws.call._enqueue_rollover(base.Outcome.RESTART)
        rtask.cancel()
        await gws.call.hangup(send_closed=True)
        return dict(
            state=gws.call.state,
            rtask_cancelled=rtask.cancelled(),
            extra_connects=h.connect_calls - connects_before,
            end_cause=h.call_outcome()["end_cause"],
            rolling_bytes=gws.call._rolling_buffer.buffered_bytes,
        )


async def _run_tail_appended_on_flush_tick() -> dict[str, object]:
    async with harness.AdapterTestHarness.ces_default() as h:
        gws = await _start_gated_flush(h, chunk=b"\xdd" * 160)
        state_at_append = gws.call.state
        await gws.call.send_audio(b"\xee" * 160)
        await h.wait_until(lambda: gws.call.state is _S.ACTIVE, step_s=0.05)
        return dict(
            state_at_append=state_at_append,
            state=gws.call.state,
            audio_cnt=sum(
                1
                for m in h.ces_server.connections[1].received
                if "audio" in m.get("realtimeInput", {})
            ),
            rolling_bytes=gws.call._rolling_buffer.buffered_bytes,
        )


_FLUSH_CANCEL_AND_TAIL_CASES = [
    pytest.param(
        _run_same_tick_cancel_vs_retry,
        dict(
            state=_S.CLOSED,
            rtask_cancelled=True,
            extra_connects=0,
            end_cause="caller_close",
            rolling_bytes=0,
        ),
        id="external_cancel_beats_retry",
    ),
    pytest.param(
        _run_tail_appended_on_flush_tick,
        dict(
            state_at_append=_S.ROLLING,
            state=_S.ACTIVE,
            audio_cnt=2,
            rolling_bytes=0,
        ),
        id="tail_appended_mid_flush_drains",
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("runner,want", _FLUSH_CANCEL_AND_TAIL_CASES)
async def test_rollover_external_cancel_beats_mid_flush_retry_drains_tail(
    runner, want
):
    """External cancel beats mid-flush retry; tail drains before ACTIVE."""
    out = await asyncio.wait_for(runner(), 5.0)
    harness.verify_contract_terms(out, expected=want)


def _count_aborts(
    session: call_session.CallSession, *, hang: asyncio.Event | None = None
) -> list[int]:
    aborts: list[int] = []
    orig_abort = session._backend.abort

    async def _wrapped() -> None:
        aborts.append(1)
        if hang is not None:
            await hang.wait()
        await orig_abort()

    session._backend.abort = _wrapped
    return aborts


def _shutdown_end_summary(
    session: call_session.CallSession,
    sock: genesys_peer.FakeGenesysSocket,
    cap: telemetry.LogCapture,
) -> dict[str, object]:
    ends = [e.record for e in cap.events if e.log_type == "call_end"]
    discs = sock.messages("disconnect")
    params = discs[0]["parameters"] if discs else {}
    return dict(
        state=session.state,
        disc_n=len(discs),
        disc_vars=params.get("outputVariables"),
        end_n=len(ends),
        end_cause=ends[0].get("cause") if ends else None,
        end_sys_error=ends[0].get("sys_error") if ends else None,
    )


async def _slow_unwind_task(clk: fake_clock.FakeClock) -> None:
    try:
        await clk.sleep(3600.0)
    except asyncio.CancelledError:
        await clk.sleep(3.0)
        raise


def _make_shutdown_coord(
    session: call_session.CallSession, clk: fake_clock.FakeClock
) -> shutdown.ShutdownCoordinator:
    reg = shutdown.OpenCallRegistry()
    reg.register(session)
    deps = shutdown.ShutdownDeps(
        open_calls=reg,
        detached_tasks=detached_tasks.DetachedTaskTracker(clock=clk),
        on_draining=lambda: None,
        on_complete=lambda _: None,
        clock=clk,
    )
    return shutdown.ShutdownCoordinator(deps)


async def _step_clk(clk: fake_clock.FakeClock, *dts: float) -> None:
    for dt in dts:
        for _ in range(5):
            await clk.sleep(0)
        await clk.advance(dt)


async def _run_slow_unwind_shutdown(cap: telemetry.LogCapture):
    unreg: list[int] = []
    session, link, sock, clk = _build_session(
        setup_path=(_S.ACTIVE,), on_unregister=lambda: unreg.append(1)
    )
    aborts = _count_aborts(session)
    session._listen_task = asyncio.create_task(_slow_unwind_task(clk))
    await clk.sleep(0)
    task = asyncio.create_task(
        _make_shutdown_coord(session, clk).drain(signal.SIGTERM)
    )
    await _step_clk(clk, 0.2, 1.0)
    summary = await asyncio.wait_for(task, timeout=1.0)
    link._cancel_timed_close()
    clk.cancel_pending()
    return {
        **_shutdown_end_summary(session, sock, cap),
        "timed_out": summary.timed_out_calls,
        "elapsed_s": round(summary.elapsed_s, 2),
        "aborts": len(aborts),
        "unreg": len(unreg),
    }


async def _run_non_open_socket_shutdown(cap: telemetry.LogCapture, mode: str):
    session, _, sock, clk = _build_session(setup_path=(_S.ACTIVE,))
    aborts = _count_aborts(session)
    if mode == "drop_during_disconnect":
        sock.arm_fault("drop_during_disconnect", "before_effect")
    else:
        sock.state = ws_protocol.State.CLOSED
    await asyncio.wait_for(session.shutdown_for_instance_stop(), timeout=1.0)
    sock.assert_all_faults_fired()
    return {
        **_shutdown_end_summary(session, sock, cap),
        "elapsed_s": round(clk.now(), 2),
        "aborts": len(aborts),
        "timers": clk.pending_timers,
    }


async def _drive_close_wait(
    session: call_session.CallSession, clk: fake_clock.FakeClock, mode: str
) -> bool:
    task = asyncio.create_task(session.shutdown_for_instance_stop())
    if mode == "early":
        await _step_clk(clk, 0.05)
        await asyncio.wait_for(session.hangup(send_closed=True), timeout=1.0)
        done_before = True
    else:
        await _step_clk(clk, 0.99)
        done_before = task.done()
        await _step_clk(clk, 0.01)
    await asyncio.wait_for(task, timeout=1.0)
    return done_before


async def _run_shutdown_close_wait(cap: telemetry.LogCapture, mode: str):
    session, link, sock, clk = _build_session(setup_path=(_S.ACTIVE,))
    aborts = _count_aborts(session)
    done_before = await _drive_close_wait(session, clk, mode)
    await asyncio.wait_for(session.shutdown_for_instance_stop(), timeout=1.0)
    link._cancel_timed_close()
    await clk.sleep(0)
    return {
        **_shutdown_end_summary(session, sock, cap),
        "done_before": done_before,
        "elapsed_s": round(clk.now(), 2),
        "aborts": len(aborts),
        "timers": clk.pending_timers,
    }


def _stall_genesys_disconnect(
    sock: genesys_peer.FakeGenesysSocket,
    entered: asyncio.Event,
    gate: asyncio.Event,
) -> None:
    orig_send = sock.send

    async def _stalled(
        data: str | bytes, *, timeout_s: float | None = None
    ) -> None:
        if isinstance(data, str) and '"disconnect"' in data:
            entered.set()
            await gate.wait()
        await orig_send(data, timeout_s=timeout_s)

    sock.send = _stalled


async def _cancel_and_bound_abort(
    sd_task: asyncio.Task[None], gate: asyncio.Event, clk: fake_clock.FakeClock
) -> bool:
    sd_task.cancel()
    await _step_clk(clk, 0.2)
    try:
        await asyncio.wait_for(sd_task, timeout=1.0)
        return False
    except asyncio.CancelledError:
        return True
    finally:
        gate.set()


def _seed_rolling_audio(
    session: call_session.CallSession, gate: asyncio.Event
) -> list[int]:
    session._rollover_state.active_since_enter = True
    session._rolling_buffer.append_audio(b"\xff" * 320)
    return _count_aborts(session, hang=gate)


async def _run_cancel_at_cap(cap: telemetry.LogCapture, phase: str):
    unreg, gate, entered = [], asyncio.Event(), asyncio.Event()
    session, link, sock, clk = _build_session(
        setup_path=(_S.ACTIVE, _S.ROLLING),
        on_unregister=lambda: unreg.append(1),
    )
    aborts = _seed_rolling_audio(session, gate)
    if phase == "before_send":
        _stall_genesys_disconnect(sock, entered, gate)
    sd_task = asyncio.create_task(session.shutdown_for_instance_stop())
    await (entered.wait() if phase == "before_send" else _step_clk(clk, 0.0))
    cancelled = await _cancel_and_bound_abort(sd_task, gate, clk)
    link._cancel_timed_close()
    await clk.sleep(0)
    return {
        **_shutdown_end_summary(session, sock, cap),
        "cancelled": cancelled,
        "rolling_bytes": session._rolling_buffer.buffered_bytes,
        "aborts": len(aborts),
        "unreg": len(unreg),
        "timers": clk.pending_timers,
    }


@pytest.mark.asyncio
async def test_shutdown_slow_task_unwind_still_sends_instance_shutdown(
    log_capture,
):
    """Slow call-task unwind is bounded at 0.2 s so disconnect still sends."""
    out = await _run_slow_unwind_shutdown(log_capture)
    want = dict(
        state=_S.CLOSED,
        disc_n=1,
        disc_vars={"SYS_ERROR": base.SYS_ERROR_INSTANCE_SHUTDOWN},
        end_n=1,
        end_cause="instance_shutdown",
        end_sys_error=base.SYS_ERROR_INSTANCE_SHUTDOWN,
        timed_out=0,
        elapsed_s=1.2,
        aborts=1,
        unreg=1,
    )
    harness.verify_contract_terms(out, expected=want, logs=log_capture)


@pytest.mark.parametrize("mode", ["closed_socket", "drop_during_disconnect"])
@pytest.mark.asyncio
async def test_shutdown_non_open_socket_skips_sys_error_and_close_wait(
    log_capture, mode
):
    """Non-open or dropped Genesys write skips sys_error and close wait."""
    out = await _run_non_open_socket_shutdown(log_capture, mode)
    want = dict(
        state=_S.CLOSED,
        disc_n=0,
        disc_vars=None,
        end_n=1,
        end_cause="instance_shutdown",
        end_sys_error=None,
        elapsed_s=0.0,
        aborts=1,
        timers=0,
    )
    harness.verify_contract_terms(out, expected=want, logs=log_capture)


_CLOSE_WAIT_CASES = [
    ("early", dict(done_before=True, elapsed_s=0.05)),
    ("timeout", dict(done_before=False, elapsed_s=1.0)),
]


@pytest.mark.parametrize(("mode", "extra"), _CLOSE_WAIT_CASES)
@pytest.mark.asyncio
async def test_shutdown_close_wait_wakes_early_bounds_1s_idempotent(
    log_capture, mode, extra
):
    """Close wait wakes early on hangup, bounds at 1.0 s, and is idempotent."""
    out = await _run_shutdown_close_wait(log_capture, mode)
    want = {
        "state": _S.CLOSED,
        "disc_n": 1,
        "disc_vars": {"SYS_ERROR": base.SYS_ERROR_INSTANCE_SHUTDOWN},
        "end_n": 1,
        "end_cause": "instance_shutdown",
        "end_sys_error": base.SYS_ERROR_INSTANCE_SHUTDOWN,
        "aborts": 1,
        "timers": 0,
        **extra,
    }
    harness.verify_contract_terms(out, expected=want, logs=log_capture)


_CAP_CANCEL_CASES = [
    ("before_send", dict(end_sys_error=None, disc_n=0, disc_vars=None)),
    (
        "during_wait",
        dict(
            end_sys_error=base.SYS_ERROR_INSTANCE_SHUTDOWN,
            disc_n=1,
            disc_vars={"SYS_ERROR": base.SYS_ERROR_INSTANCE_SHUTDOWN},
        ),
    ),
]


@pytest.mark.parametrize(("phase", "extra"), _CAP_CANCEL_CASES)
@pytest.mark.asyncio
async def test_shutdown_cancel_at_cap_emits_call_end_and_bounds_abort(
    log_capture, phase, extra
):
    """Cap cancel still closes, clears buffer, emits call_end, bounds abort."""
    out = await _run_cancel_at_cap(log_capture, phase)
    want = {
        "state": _S.CLOSED,
        "end_n": 1,
        "end_cause": "instance_shutdown",
        "cancelled": True,
        "rolling_bytes": 0,
        "aborts": 1,
        "unreg": 1,
        "timers": 0,
        **extra,
    }
    harness.verify_contract_terms(out, expected=want, logs=log_capture)


def _attach_failing_open(
    session: call_session.CallSession,
    entered: asyncio.Event,
    release: asyncio.Event,
) -> tuple[list[int], list[int]]:
    open_n: list[int] = [0]

    async def _failing_open(*, deadline: float) -> None:
        del deadline
        open_n[0] += 1
        entered.set()
        await release.wait()
        raise base.BackendOpenError(
            retryable=True,
            code="connect_timeout",
            caller_info=base.INFO_SETUP_FAILED,
        )

    session._backend.open = _failing_open
    return open_n, _count_aborts(session)


def _gate_closed_send(
    sock: genesys_peer.FakeGenesysSocket,
) -> tuple[asyncio.Event, asyncio.Event]:
    paused, resume = asyncio.Event(), asyncio.Event()
    orig_send = sock.send

    async def _gated_send(data, *, timeout_s=None):
        paused.set()
        await resume.wait()
        await orig_send(data, timeout_s=timeout_s)

    sock.send = _gated_send
    return paused, resume


async def _race_late_open(
    session: call_session.CallSession,
    sock: genesys_peer.FakeGenesysSocket,
    racer_ctx: tuple[str, asyncio.Event, asyncio.Task[None]],
) -> asyncio.Task[None]:
    racer, release, st = racer_ctx
    if racer == "shutdown":
        rt = asyncio.create_task(session.shutdown_for_instance_stop())
        release.set()
        return rt
    paused, resume = _gate_closed_send(sock)
    rt = asyncio.create_task(session.hangup(send_closed=True))
    await asyncio.wait_for(paused.wait(), timeout=1.0)
    release.set()
    await asyncio.wait_for(st, timeout=1.0)
    resume.set()
    return rt


async def _run_late_open_failure_no_steal(
    cap: telemetry.LogCapture, racer: str
):
    unreg, entered, release = [], asyncio.Event(), asyncio.Event()
    session, link, sock, clk = _build_session(
        on_unregister=lambda: unreg.append(1), jitter=lambda _: 0.0
    )
    open_n, aborts = _attach_failing_open(session, entered, release)
    st = asyncio.create_task(session.start(_START))
    await asyncio.wait_for(entered.wait(), timeout=1.0)
    rt = await _race_late_open(session, sock, (racer, release, st))
    await _step_clk(clk, 0.0, 0.0, 1.0)
    await asyncio.wait_for(
        asyncio.gather(rt, st, return_exceptions=True), timeout=1.0
    )
    link._cancel_timed_close()
    return {
        **_shutdown_end_summary(session, sock, cap),
        "open_n": open_n[0],
        "aborts": len(aborts),
        "unreg": len(unreg),
        "timers": clk.pending_timers,
    }


_HANGUP_END = dict(
    end_cause="caller_close", end_sys_error=None, disc_n=0, disc_vars=None
)
_SHUTDOWN_END = dict(
    end_cause="instance_shutdown",
    end_sys_error=base.SYS_ERROR_INSTANCE_SHUTDOWN,
    disc_n=1,
    disc_vars={"SYS_ERROR": base.SYS_ERROR_INSTANCE_SHUTDOWN},
)


@pytest.mark.parametrize(
    ("racer", "extra"), [("hangup", _HANGUP_END), ("shutdown", _SHUTDOWN_END)]
)
@pytest.mark.asyncio
async def test_setup_open_failure_during_hangup_or_shutdown_no_steal(
    log_capture, racer, extra
):
    """Late open failure after hangup or shutdown cannot steal teardown."""
    out = await _run_late_open_failure_no_steal(log_capture, racer)
    want = dict(
        state=_S.CLOSED, end_n=1, open_n=1, aborts=1, unreg=1, timers=0, **extra
    )
    harness.verify_contract_terms(out, expected=want, logs=log_capture)


async def _blocking_cancel_task(
    gate: asyncio.Event, entered: asyncio.Event
) -> None:
    try:
        await gate.wait()
    except asyncio.CancelledError:
        entered.set()
        await gate.wait()
        raise


async def _run_skip_or_preempt_ending(cap: telemetry.LogCapture, mode: str):
    if mode == "preempt":
        return await _drive_preempt_ending(cap)
    session, _, sock, _ = _build_session(setup_path=(_S.ACTIVE,))
    aborts = _count_aborts(session)
    session._claim_ending(
        "backend_error" if mode == "backend_error" else "agent_end"
    )
    session._teardown.ending_drain_done = mode == "post_drain"
    await asyncio.wait_for(session.shutdown_for_instance_stop(), 1.0)
    return dict(
        state=session.state,
        disc_n=len(sock.messages("disconnect")),
        end_n=sum(e.log_type == "call_end" for e in cap.events),
        aborts=len(aborts),
    )


async def _finish_preempt_tasks(
    session: call_session.CallSession,
    gate: asyncio.Event,
    clk: fake_clock.FakeClock,
) -> None:
    sd_t = asyncio.create_task(session.shutdown_for_instance_stop())
    await _step_clk(clk, 0.2)
    gate.set()
    await _step_clk(clk, 1.0)
    await asyncio.wait_for(sd_t, 1.0)


def _prep_preempt_session(gate: asyncio.Event, entered: asyncio.Event) -> tuple[
    call_session.CallSession,
    genesys_ws.GenesysWS,
    genesys_peer.FakeGenesysSocket,
    fake_clock.FakeClock,
]:
    session, link, sock, clk = _build_session(setup_path=(_S.ACTIVE,))
    session._backend._flags.v2_started = True
    session.pacer.enqueue(b"\xff" * 1600)
    session._silence_task = asyncio.create_task(
        _blocking_cancel_task(gate, entered)
    )
    return session, link, sock, clk


async def _drive_preempt_ending(cap: telemetry.LogCapture):
    gate, entered = asyncio.Event(), asyncio.Event()
    session, link, sock, clk = _prep_preempt_session(gate, entered)
    aborts = _count_aborts(session)
    end_t = asyncio.create_task(session._finish_agent_end_v2())
    await asyncio.wait_for(entered.wait(), timeout=1.0)
    await _finish_preempt_tasks(session, gate, clk)
    await asyncio.wait_for(end_t, 1.0)
    link._cancel_timed_close()
    return {
        **_shutdown_end_summary(session, sock, cap),
        "aborts": len(aborts),
        "audio_bytes": sock.audio_bytes(),
        "pacer_drained": any(
            e.log_type == "pacer_playback_drained" for e in cap.events
        ),
    }


_ENDING_SKIP_PREEMPT_CASES = [
    ("backend_error", dict(state=_S.ENDING, disc_n=0, end_n=0, aborts=0)),
    ("post_drain", dict(state=_S.ENDING, disc_n=0, end_n=0, aborts=0)),
    (
        "preempt",
        dict(
            state=_S.CLOSED,
            disc_n=1,
            disc_vars={"SYS_ERROR": base.SYS_ERROR_INSTANCE_SHUTDOWN},
            end_n=1,
            end_cause="instance_shutdown",
            end_sys_error=base.SYS_ERROR_INSTANCE_SHUTDOWN,
            aborts=1,
            audio_bytes=0,
            pacer_drained=False,
        ),
    ),
]


@pytest.mark.parametrize(("mode", "want"), _ENDING_SKIP_PREEMPT_CASES)
@pytest.mark.asyncio
async def test_shutdown_skips_backend_error_and_preempts_drainable(
    log_capture, mode, want
):
    """Shutdown skips backend_error/post-drain ENDING; preempts drainable."""
    out = await asyncio.wait_for(
        _run_skip_or_preempt_ending(log_capture, mode), timeout=3.0
    )
    harness.verify_contract_terms(out, expected=want, logs=log_capture)


async def _start_end_racer(
    h: harness.AdapterTestHarness, gws: genesys_ws.GenesysWS, racer: str
) -> asyncio.Task[object] | None:
    if racer == "hangup":
        return asyncio.create_task(gws.call.hangup(send_closed=True))
    ces = h.ces_server.connections[0]
    await ces.send_audio(4000)
    await h.wait_until(h.genesys_send_paused.is_set)
    if racer == "agent_end":
        await ces.send({"sessionOutput": {"endSession": {}}})
    else:
        await h.clock.advance(3540.0)
    await h.wait_until(lambda: gws.call.state is _S.ENDING)
    return None


def _build_race_harness(
    monkeypatch: pytest.MonkeyPatch, racer: str
) -> harness.AdapterTestHarness:
    monkeypatch.setattr(pacer, "SEND_INTERVAL_S", 0.0)
    monkeypatch.setattr(pacer, "_QUEUE_GET_TIMEOUT_S", 0.001)
    h = harness.AdapterTestHarness.ces_default()
    if racer != "hangup":
        h.with_slow_genesys_send("audio")
    return h


async def _run_shutdown_vs_end_race(
    monkeypatch: pytest.MonkeyPatch, racer: str
):
    async with _build_race_harness(monkeypatch, racer) as h:
        gws, _ = await _open_harness_call(h)
        t1 = await _start_end_racer(h, gws, racer)
        t2 = asyncio.create_task(gws.call.shutdown_for_instance_stop())
        await _step_clk(h.clock, 0.0, 0.0, 1.0)
        h.release_genesys_send()
        tasks = [t2, t1] if t1 is not None else [t2]
        await asyncio.wait_for(
            asyncio.gather(*tasks, return_exceptions=True), timeout=2.0
        )
        out = h.call_outcome()
        keys = ("end_n", "end_cause", "end_sys_error", "disc_vars", "closed")
        return {
            **{k: out[k] for k in keys},
            "state": gws.call.state,
            "disc_n": len(h.genesys.messages("disconnect")),
            "unreg": h.open_calls.unregisters,
        }


_SHUTDOWN_RACE_CASES = [
    ("hangup", {**_HANGUP_END, "closed": 1}),
    ("agent_end", {**_SHUTDOWN_END, "closed": 0}),
    ("duration_limit", {**_SHUTDOWN_END, "closed": 0}),
]


@pytest.mark.parametrize(("racer", "extra"), _SHUTDOWN_RACE_CASES)
@pytest.mark.asyncio
async def test_concurrent_shutdown_and_end_race_emits_exact_single_call_end(
    monkeypatch, racer, extra
):
    """Concurrent shutdown and end race yields one exact deterministic end."""
    out = await asyncio.wait_for(
        _run_shutdown_vs_end_race(monkeypatch, racer), timeout=5.0
    )
    want = {"state": _S.CLOSED, "end_n": 1, "unreg": 1, **extra}
    harness.verify_contract_terms(out, expected=want)
