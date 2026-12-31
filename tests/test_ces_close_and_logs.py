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

"""Contract tests for CES connect pins, URL allowlist, close mapping, logs."""

# pylint: disable=protected-access

import asyncio
import dataclasses
import time
from typing import Any

import pytest
import websockets
from websockets import datastructures as ws_ds
from websockets import frames as ws_frames
from websockets import http11 as ws_http11
from websockets import protocol as ws_protocol

from src import call_session
from src import detached_tasks
from src import genesys_ws
from src import pacer
from src import redaction
from src import settings
from src.backends import base
from src.backends import ces_websocket
from tests.fakes import ces_server
from tests.fakes import clock as fake_clock
from tests.fakes import genesys_peer
from tests.fakes import harness
from tests.fakes import telemetry

_DEPLOY = "projects/p1/locations/us/apps/app1/deployments/dep1"
_START = base.SessionStart(
    session_id="s1", input_variables={"_deployment_id": _DEPLOY}
)
_BAD_URLS = (
    "wss://evil.example.com/ws/locations/",
    "ws://ces.googleapis.com/ws/locations/",
    "wss://u:p@ces.googleapis.com/ws/locations/",
)


def _extra(log_type: str, data=None) -> dict[str, Any]:
    return {"log_type": log_type, **(data or {})}


@pytest.fixture(name="log_capture")
def _log_capture_fixture():
    cap = telemetry.LogCapture("src.backends.ces_websocket").attach()
    yield cap
    cap.detach()


def _refusing_backend(url: str):
    deps = ces_websocket.CesBackendDeps(
        connect=ces_server.RefusingCesConnect(),
        auth_client=ces_server.FakeCesAuthClient(),
    )
    be = ces_websocket.CesWebSocketBackend(_extra, url, deps=deps)
    be.prepare(_START)
    return be, deps


async def _run_pinned_half_open_close() -> tuple[dict[str, Any], float]:
    seen, ready, peer = [], asyncio.Event(), []

    async def spy(uri: str, **kw: Any):
        seen.append(dict(kw))
        return await websockets.connect(uri, **kw)

    async def script(idx: int, ces: ces_server.FakeCesConnection) -> None:
        del idx
        await ces.wait_for(lambda m: "realtimeInput" in m)
        peer.append(ces.connection.transport)
        ces.connection.transport.pause_reading()
        ready.set()

    async with ces_server.FakeCesServer(script) as srv:
        deps = ces_websocket.CesBackendDeps(
            connect=spy, auth_client=ces_server.FakeCesAuthClient()
        )
        be = ces_websocket.CesWebSocketBackend(_extra, srv.base_url, deps=deps)
        be.prepare(_START)
        await be.open(deadline=None)
        try:
            await asyncio.wait_for(ready.wait(), 2.0)
            slot = be._active
            slot.mark_retired()
            tasks = [t for t in (slot.quiet_task, slot.reader_task) if t]
            await ces_websocket._cancel_tasks(tasks)
            t0 = time.monotonic()
            await slot.socket.close()
            return seen[0], time.monotonic() - t0
        finally:
            if peer:
                peer[0].resume_reading()


@pytest.mark.asyncio
async def test_ces_connect_pins_close_timeout_and_keepalive_intervals(
    log_capture,
):
    """Pins close_timeout=1.0 and 20 s keepalive; half-open close <= 1.25 s."""
    kw, elapsed_s = await asyncio.wait_for(_run_pinned_half_open_close(), 5.0)
    harness.verify_contract_terms(
        kw,
        expected={
            "close_timeout": 1.0,
            "ping_interval": 20.0,
            "ping_timeout": 20.0,
        },
        logs=log_capture,
    )
    assert elapsed_s <= 1.25, log_capture.dump_once()
    harness.verify_log_absent(log_capture, text="fake-token")


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_url", _BAD_URLS)
async def test_ces_bearer_token_never_sent_to_non_allowlisted_host(
    log_capture, bad_url
):
    """Rejects non-allowlisted CES URLs before auth or connect."""
    be, deps = _refusing_backend(bad_url)
    with pytest.raises(base.BackendOpenError) as exc_info:
        await asyncio.wait_for(be.open(deadline=1.0), 5.0)
    harness.verify_contract_terms(
        {
            "retryable": exc_info.value.retryable,
            "connect_calls": deps.connect.calls,
            "token_calls": deps.auth_client.token_calls,
        },
        expected={"retryable": False, "connect_calls": 0, "token_calls": 0},
        logs=log_capture,
    )
    harness.verify_log_absent(log_capture, text="fake-token")


class _LegacyDrop1006Socket:
    """Leaf socket that attaches a connected leaf, then drops with 1006."""

    state = ws_protocol.State.OPEN

    def __init__(self, on_first_recv):
        self._on_first_recv = on_first_recv
        self._dropped = False

    def __aiter__(self):
        return self

    async def __anext__(self) -> str:
        if not self._dropped:
            self._dropped = True
            self._on_first_recv()
        raise websockets.exceptions.ConnectionClosedError(
            ws_frames.Close(1006, "drop"), None
        )

    async def send(
        self, data: str | bytes, *, timeout_s: float | None = None
    ) -> None:
        del data, timeout_s
        raise websockets.exceptions.ConnectionClosedError(
            ws_frames.Close(1006, "drop"), None
        )


async def _run_legacy_1006_drop(cap: telemetry.LogCapture) -> dict[str, Any]:
    transport = ces_server.FakeCesTransport()

    def _attach_connected_leaf() -> None:
        ws.call._backend._websocket = transport

    ws = genesys_ws.GenesysWS(
        _LegacyDrop1006Socket(_attach_connected_leaf), "s"
    )
    await asyncio.wait_for(ws.handle_connection(), timeout=2.0)
    ces_closes = [e for e in cap.events if e.log_type == "ces_close"]
    return {
        "ces_close_logs": len(ces_closes),
        "backend_closed": transport.state == ws_protocol.State.CLOSED,
        "disconnect_initiated": ws.disconnect_initiated,
    }


async def _run_v2_send_disconnect(cap: telemetry.LogCapture) -> dict[str, Any]:
    clk = fake_clock.FakeClock()
    tracker = detached_tasks.DetachedTaskTracker(clock=clk)
    sock = genesys_peer.FakeGenesysSocket()
    gdeps = genesys_ws.GenesysDeps(detached_tasks=tracker, clock=clk)
    link = genesys_ws.GenesysWS(sock, "s1", deps=gdeps)
    link.client_session_id = "genesys-1"
    bdeps = ces_websocket.CesBackendDeps(
        connect=ces_server.RefusingCesConnect(),
        auth_client=ces_server.FakeCesAuthClient(),
        clock=clk,
    )
    cdeps = call_session.CallDeps(
        backend_factory=lambda le: ces_websocket.CesWebSocketBackend(
            le, deps=bdeps
        ),
        detached_tasks=tracker,
        clock=clk,
    )
    session = call_session.CallSession(link, "s1", deps=cdeps)
    link.call = session
    await asyncio.wait_for(link.send_disconnect("completed"), timeout=1.0)
    ces_closes = [e for e in cap.events if e.log_type == "ces_close"]
    return {
        "disconnects": len(sock.messages("disconnect")),
        "ces_close_logs": len(ces_closes),
        "call_closed": session._closed,
    }


@pytest.mark.asyncio
async def test_send_disconnect_closes_legacy_call_on_1006_drop(log_capture):
    """Legacy 1006 drop closes the call and its backend transport leaf."""
    legacy = await _run_legacy_1006_drop(log_capture)
    want = {
        "ces_close_logs": 1,
        "backend_closed": True,
        "disconnect_initiated": True,
    }
    harness.verify_contract_terms(legacy, expected=want, logs=log_capture)


@pytest.mark.asyncio
async def test_send_disconnect_skips_legacy_call_close_in_v2(log_capture):
    """v2 send_disconnect skips the legacy call.close() path."""
    v2 = await _run_v2_send_disconnect(log_capture)
    want = {"disconnects": 1, "ces_close_logs": 0, "call_closed": False}
    harness.verify_contract_terms(v2, expected=want, logs=log_capture)


async def _run_setup(*, connect=None, auth=None, iv=None, step_s: float = 0.25):
    async with harness.AdapterTestHarness.ces_default() as h:
        await h.start_v2(connect=connect, auth=auth)
        h.genesys.push(harness.open_frame(iv=iv))
        await h.wait_until(
            lambda: any(e.log_type == "call_end" for e in h.logs.events),
            step_s=step_s,
        )
        return h.call_outcome(), h.logs


async def _run_probe_call():
    ref = ces_server.RefusingCesConnect()
    async with harness.AdapterTestHarness.probe_call() as h:
        await h.start_v2(connect=ref)
        open_msg = harness.open_frame(conv_id=genesys_ws.PROBE_CONVERSATION_ID)
        await h.exchange(open_msg, until="opened")
        await h.exchange(harness.close_frame(), until="closed")
        h.genesys.end()
        await h.clock.sleep(0)
        ends = [e.record for e in h.logs.events if e.log_type == "call_end"]
        out = {
            **h.call_outcome(),
            "connect_calls": ref.calls,
            "setup_ms": ends[0].get("setup_ms") if ends else None,
        }
        return out, h.logs


async def _run_ping_during_stalled_setup():
    cfg = harness.HarnessConfig(connect_fault="stall_config")
    async with harness.AdapterTestHarness.ces_default(cfg) as h:
        await h.start_v2()
        h.genesys.push(harness.open_frame())
        await h.wait_until(h.config_stalled.is_set)
        ping = {"version": "2", "type": "ping", "seq": 2, "id": "g"}
        await h.exchange(ping, until="pong")
        out = {
            **h.call_outcome(),
            "pongs": len(h.genesys.messages("pong")),
            "aborts": h.ces_aborts,
        }
        return out, h.logs


async def _run_close_during_stalled_setup():
    cfg = harness.HarnessConfig(connect_fault="stall_config")
    async with harness.AdapterTestHarness.ces_default(cfg) as h:
        await h.start_v2()
        h.genesys.push(harness.open_frame())
        await h.wait_until(h.config_stalled.is_set)
        await h.exchange(harness.close_frame(), until="closed")
        out = {
            **h.call_outcome(),
            "aborts": h.ces_aborts,
            "aborted_before_closed": h.aborted_before_closed,
        }
        return out, h.logs


def _push_close_frame(h: harness.AdapterTestHarness) -> None:
    h.genesys.push(harness.close_frame())


def _drop_1006_socket(h: harness.AdapterTestHarness) -> None:
    err = websockets.exceptions.ConnectionClosedError(
        ws_frames.Close(1006, "drop"), None
    )
    h.genesys.drop(err)


async def _run_cancel_during_setup_disconnect(interrupt):
    h = (
        harness.AdapterTestHarness.ces_default()
        .with_connect_statuses(403)
        .with_slow_genesys_send("disconnect")
    )
    async with h:
        gws = await h.start_v2()
        h.genesys.push(harness.open_frame())
        await h.wait_until(h.genesys_send_paused.is_set)
        interrupt(h)
        await h.wait_until(
            lambda: any(e.log_type == "call_end" for e in h.logs.events)
        )
        h.release_genesys_send()
        out = {
            **h.call_outcome(),
            "open_calls": h.open_calls.count,
            "unregisters": h.open_calls.unregisters,
            "connected": gws.call.is_connected(),
        }
        return out, h.logs


@pytest.mark.asyncio
async def test_missing_agent_and_deployment_id_fails_in_prepare_before_rpc():
    """Missing _deployment_id/_agent_id fails in prepare with zero RPCs."""
    ref = ces_server.RefusingCesConnect()
    out, logs = await _run_setup(connect=ref, iv={})
    logs.verify_events(["input_error", "call_end"])
    want = dict(
        connect_calls=0,
        opened=0,
        disc_reason="error",
        disc_info=base.INFO_MISSING_AGENT_OR_DEPLOYMENT,
        disc_vars=None,
        end_cause="invalid_input",
        end_code=None,
        end_sys_error=None,
        warnings=1,
        readiness_events=0,
        readiness_errors=0,
    )
    harness.verify_contract_terms(
        {**out, "connect_calls": ref.calls}, expected=want, logs=logs
    )


@pytest.mark.asyncio
async def test_probe_call_exits_with_probe_call_end_and_no_backend_open():
    """Null-UUID probe sends opened/closed and validated probe call_end."""
    out, logs = await _run_probe_call()
    logs.verify_events(["genesys_probe", "call_end"])
    want = dict(
        opened=1,
        closed=1,
        connect_calls=0,
        end_n=1,
        end_cause="probe",
        end_code=None,
        end_sys_error=None,
        setup_ms=0,
    )
    harness.verify_contract_terms(out, expected=want, logs=logs)


@pytest.mark.asyncio
async def test_receive_loop_handles_ping_while_setup_task_runs():
    """Receive loop answers ping while v2 setup stalls in config."""
    out, logs = await _run_ping_during_stalled_setup()
    logs.verify_events(["genesys_recv_ping"])
    harness.verify_contract_terms(
        out, expected=dict(pongs=1, opened=0, aborts=0), logs=logs
    )


@pytest.mark.asyncio
async def test_close_during_setup_cancels_setup_task_before_abort():
    """Close during setup cancels setup task and aborts before closed."""
    out, logs = await _run_close_during_stalled_setup()
    logs.verify_events(["genesys_recv_closed", "genesys_send_closed"])
    want = dict(opened=0, closed=1, aborts=1, aborted_before_closed=True)
    harness.verify_contract_terms(out, expected=want, logs=logs)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "interrupt",
    [
        pytest.param(_push_close_frame, id="close"),
        pytest.param(_drop_1006_socket, id="drop"),
    ],
)
async def test_close_or_drop_during_setup_fail_disconnect_emits_one_end(
    interrupt,
):
    """Close or 1006 drop during setup-fail disconnect emits one call_end."""
    out, logs = await _run_cancel_during_setup_disconnect(interrupt)
    logs.verify_events(["call_end"])
    want = dict(
        end_n=1,
        end_cause="setup_error",
        open_calls=0,
        unregisters=1,
        connected=False,
    )
    harness.verify_contract_terms(out, expected=want, logs=logs)


_QUOTA = base.SYS_ERROR_RESOURCE_EXHAUSTED


def _http_err(
    status: int, reason: str | None = None
) -> websockets.exceptions.InvalidStatus:
    return websockets.exceptions.InvalidStatus(
        ws_http11.Response(status, reason or f"HTTP {status}", ws_ds.Headers())
    )


def _status_connect(status: int):
    calls = [0]

    async def err_connect(uri: str, **_kw):
        del uri
        calls[0] += 1
        raise _http_err(status)

    return err_connect, calls


class _FailingAuth(ces_server.FakeCesAuthClient):

    def __init__(self, exc: Exception):
        super().__init__()
        self._exc = exc

    async def get_token(self) -> str:
        self.token_calls += 1
        raise self._exc


async def _run_stalled_setup_3s_cap():
    cfg = harness.HarnessConfig(connect_fault="stall_config")
    async with harness.AdapterTestHarness.ces_default(cfg) as h:
        await h.start_v2()
        h.genesys.push(harness.open_frame())
        for retry_idx, backoff_s in ((0, 0.0), (1, 0.25), (2, 0.5)):
            if retry_idx:
                await h.wait_until(
                    lambda n=retry_idx: (
                        h.clock.pending_timers >= 1
                        and sum(
                            1
                            for e in h.logs.events
                            if e.log_type == "backend_open_retry"
                        )
                        >= n
                    )
                )
                await h.clock.advance(backoff_s)
            await h.wait_until(h.config_stalled.is_set)
            h.config_stalled.clear()
            step = 1.0 if retry_idx < 2 else max(0.0, 3.0 - h.clock.now())
            await h.clock.advance(step)
        await h.wait_until(
            lambda: any(e.log_type == "call_end" for e in h.logs.events)
        )
        ends = [e.record for e in h.logs.events if e.log_type == "call_end"]
        duration_ms = ends[0].get("duration_ms") if ends else None
        out = {
            **h.call_outcome(),
            "aborts": h.ces_aborts,
            "connect_calls": h.connect_calls,
            "duration_ms": duration_ms,
        }
        return out, h.logs


@pytest.mark.asyncio
async def test_setup_attempt_past_1s_aborts_socket_and_respects_3s_cap():
    """Stalled config aborts socket at 1 s attempt cap and ends at 3 s cap."""
    out, logs = await _run_stalled_setup_3s_cap()
    logs.verify_events(["backend_open_retry", "call_end"])
    want = dict(
        aborts=3,
        connect_calls=3,
        duration_ms=3000,
        disc_reason="error",
        disc_info=base.INFO_SETUP_FAILED,
        disc_vars=None,
        end_cause="setup_error",
        end_code="DEADLINE_EXCEEDED",
        end_sys_error=None,
        readiness_events=1,
        readiness_errors=1,
    )
    harness.verify_contract_terms(out, expected=want, logs=logs)


@pytest.mark.asyncio
async def test_setup_http_429_retries_to_resource_exhausted_no_readiness_err():
    """HTTP 429 retries twice then maps to CES_RESOURCE_EXHAUSTED, 0 errors."""
    connect, calls = _status_connect(429)
    out, logs = await _run_setup(connect=connect)
    logs.verify_events(["backend_open_retry", "backend_open_retry", "call_end"])
    want = dict(
        connect_calls=3,
        disc_reason="completed",
        disc_info=None,
        disc_vars={"SYS_ERROR": _QUOTA},
        end_cause="setup_error",
        end_code="http_429",
        end_sys_error=_QUOTA,
        retries=["http_429", "http_429"],
        warnings=2,
        readiness_events=1,
        readiness_errors=0,
    )
    harness.verify_contract_terms(
        {**out, "connect_calls": calls[0]}, expected=want, logs=logs
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exc,token_calls,code,r_err,retries,warnings",
    [
        (
            TimeoutError("t"),
            3,
            "DEADLINE_EXCEEDED",
            1,
            ["DEADLINE_EXCEEDED"] * 2,
            2,
        ),
        (RuntimeError("t"), 1, None, 0, [], 0),
    ],
)
async def test_setup_token_timeout_retries_and_non_timeout_fails_fast(
    exc, token_calls, code, r_err, retries, warnings
):
    """Token timeout retries as DEADLINE_EXCEEDED; non-timeout fails fast."""
    auth = _FailingAuth(exc)
    out, logs = await _run_setup(auth=auth)
    logs.verify_events(["call_end"])
    want = dict(
        token_calls=token_calls,
        disc_reason="error",
        disc_info=base.INFO_SETUP_FAILED,
        disc_vars=None,
        end_cause="setup_error",
        end_code=code,
        end_sys_error=None,
        retries=retries,
        warnings=warnings,
        readiness_events=1,
        readiness_errors=r_err,
    )
    harness.verify_contract_terms(
        {**out, "token_calls": auth.token_calls}, expected=want, logs=logs
    )


@pytest.mark.asyncio
async def test_setup_http_403_fails_fast_without_retry():
    """HTTP 403 fails fast on attempt 1 with zero readiness errors."""
    connect, calls = _status_connect(403)
    out, logs = await _run_setup(connect=connect)
    logs.verify_events(["call_end"])
    want = dict(
        connect_calls=1,
        disc_reason="error",
        disc_info=base.INFO_SETUP_FAILED,
        disc_vars=None,
        end_cause="setup_error",
        end_code="http_403",
        end_sys_error=None,
        retries=[],
        warnings=0,
        readiness_events=1,
        readiness_errors=0,
    )
    harness.verify_contract_terms(
        {**out, "connect_calls": calls[0]}, expected=want, logs=logs
    )


async def _run_open_v2(*, connect=None, iv=None, step_s: float = 0.0):
    async with harness.AdapterTestHarness.ces_default() as h:
        await h.start_v2(connect=connect)
        await h.exchange(
            harness.open_frame(iv=iv), until="opened", step_s=step_s
        )
        evs = h.logs.events
        out = {
            **h.call_outcome(),
            "ignored": [
                e.record.get("field")
                for e in evs
                if e.log_type == "input_ignored"
            ],
            "attempts": [
                e.record.get("attempt")
                for e in evs
                if e.log_type == "backend_open_retry"
            ],
        }
        return out, h.logs


def _flaky_connect():
    calls = [0]

    async def dial(uri: str, **kw):
        calls[0] += 1
        if calls[0] == 1:
            raise _http_err(503)
        if calls[0] == 2:
            raise TimeoutError("connect timed out")
        return await websockets.connect(uri, **kw)

    return dial, calls


@pytest.mark.asyncio
async def test_ces_prepare_ignores_conversation_profile_id_no_value_echo():
    """CES prepare ignores _conversation_profile_id without echoing value."""
    iv = {"_deployment_id": _DEPLOY, "_conversation_profile_id": "secret-prof"}
    out, logs = await _run_open_v2(iv=iv)
    logs.verify_events(["input_ignored", "genesys_open"])
    harness.verify_contract_terms(
        out,
        expected=dict(
            opened=1, warnings=0, ignored=["_conversation_profile_id"]
        ),
        logs=logs,
    )
    harness.verify_log_absent(logs, text="secret-prof")


@pytest.mark.asyncio
async def test_setup_retries_transient_503_and_connect_timeout_then_succeeds():
    """Transient 503 and connect timeout retry twice then open cleanly."""
    dial, calls = _flaky_connect()
    out, logs = await _run_open_v2(connect=dial, step_s=0.25)
    logs.verify_events(
        ["backend_open_retry", "backend_open_retry", "genesys_open"]
    )
    harness.verify_contract_terms(
        {**out, "connect_calls": calls[0]},
        expected=dict(
            connect_calls=3,
            opened=1,
            warnings=2,
            attempts=[1, 2],
            retries=["http_503", "connect_timeout"],
            readiness_events=1,
            readiness_errors=0,
        ),
        logs=logs,
    )


async def _run_unexpected_setup_exception():
    async with harness.AdapterTestHarness.ces_default() as h:
        gws = await h.start_v2()
        frame = harness.open_frame()
        frame["parameters"]["inputVariables"] = 123
        await h.exchange(frame, until="disconnect")
        await h.wait_until(
            lambda: any(e.log_type == "genesys_error" for e in h.logs.events)
        )
        await h.exchange(harness.close_frame(), until="closed")
        await h.wait_until(
            lambda: any(e.log_type == "call_end" for e in h.logs.events)
        )
        err_ev = next(e for e in h.logs.events if e.log_type == "genesys_error")
        out = {
            **h.call_outcome(),
            "state": gws.call.state.value,
            "open_calls": h.open_calls.count,
            "unregisters": h.open_calls.unregisters,
            "exc_type": err_ev.record.get("exc_type"),
            "err_level": err_ev.level,
        }
        return out, h.logs


@pytest.mark.asyncio
async def test_unexpected_setup_exception_sends_fixed_disconnect_and_closes():
    """Unexpected setup error logs exc_type, disconnects fixed, then closes."""
    out, logs = await _run_unexpected_setup_exception()
    logs.verify_events(["genesys_error", "call_end"])
    harness.verify_log_absent(logs, text="not iterable")
    want = dict(
        opened=0,
        closed=1,
        disc_reason="error",
        disc_info=base.INFO_SETUP_FAILED,
        disc_vars=None,
        state="closed",
        end_n=1,
        end_cause="caller_close",
        open_calls=0,
        unregisters=1,
        exc_type="TypeError",
        err_level="ERROR",
    )
    harness.verify_contract_terms(out, expected=want, logs=logs)


def _fault_on_send(
    h: harness.AdapterTestHarness,
    needle: str,
    *,
    entered: asyncio.Event | None = None,
    release: asyncio.Event | None = None,
):
    tripped = [False]

    async def connect(uri: str, **kw):
        ws = await h.ces_connect(uri, **kw)
        orig_send = ws.send

        async def send(data):
            if not tripped[0] and isinstance(data, str) and needle in data:
                tripped[0] = True
                if entered is not None:
                    entered.set()
                if release is not None:
                    await release.wait()
                raise RuntimeError("RAW_SEND_CANARY")
            return await orig_send(data)

        ws.send = send
        return ws

    return connect


async def _open_v2(h, *, connect=None, conv_id: str = "conv-1"):
    gws = await h.start_v2(connect=connect)
    await h.exchange(harness.open_frame(conv_id=conv_id), until="opened")
    ces = h.ces_server.connections[0] if h.ces_server.connections else None
    return gws, ces


def _has_log(h, log_type: str):
    return lambda: any(e.log_type == log_type for e in h.logs.events)


def _frame(kind: str, params: dict[str, Any], *, seq: int = 2, cid: str = "g"):
    return {
        "version": "2",
        "type": kind,
        "seq": seq,
        "id": cid,
        "parameters": params,
    }


async def _run_dtmf_send_fault():
    async with harness.AdapterTestHarness.ces_default() as h:
        gws, ces = await _open_v2(h, connect=_fault_on_send(h, '"dtmf"'))
        h.genesys.push(_frame("dtmf", {"digit": "5"}))
        await h.wait_until(lambda: bool(h.genesys.messages("data")))
        h.genesys.push(b"\x7f" * 160)
        await ces.wait_for(lambda m: "audio" in m.get("realtimeInput", {}))
        rep = h.genesys.messages("data")[0]["payload"]["payload"]
        has_audio = any(
            "audio" in m.get("realtimeInput", {}) for m in ces.received
        )
        return (
            dict(state=gws.call.state.value, rep=rep, audio_received=has_audio),
            h.logs,
        )


async def _run_audio_send_fault():
    async with harness.AdapterTestHarness.ces_default() as h:
        await _open_v2(h, connect=_fault_on_send(h, '"audio"'))
        h.genesys.push(b"\x7f" * 160)
        await h.wait_until(_has_log(h, "call_end"))
        return {**h.call_outcome(), "aborted": h.ces_aborts >= 1}, h.logs


async def _run_dtmf_fault_after_end_started():
    entered = asyncio.Event()
    release = asyncio.Event()
    async with harness.AdapterTestHarness.ces_default() as h:
        connect = _fault_on_send(h, '"dtmf"', entered=entered, release=release)
        gws, ces = await _open_v2(h, connect=connect)
        dtmf_task = asyncio.create_task(gws.call.send_dtmf("5"))
        await asyncio.wait_for(entered.wait(), 2.0)
        await ces.send_audio(8000)
        await ces.send({"endSession": {}})
        await h.wait_until(
            lambda: gws.call.state is call_session.CallState.ENDING
        )
        release.set()
        await asyncio.wait_for(dtmf_task, 2.0)
        await h.exchange(harness.close_frame(), until="closed")
        await asyncio.wait_for(ces.closed.wait(), 2.0)
        await h.wait_until(_has_log(h, "call_end"))
        out = {
            **h.call_outcome(),
            "error_reports": len(h.genesys.messages("data")),
        }
        return out, h.logs


@pytest.mark.asyncio
async def test_failed_ces_dtmf_sends_fixed_error_report_and_call_continues():
    """Non-close DTMF send failure emits fixed errorReport and stays ACTIVE."""
    out, logs = await _run_dtmf_send_fault()
    rep = {"errorType": "DTMF_FAILURE", "errorMessage": base.INFO_DTMF_FAILED}
    want = dict(state="active", rep=rep, audio_received=True)
    harness.verify_contract_terms(out, expected=want, logs=logs)


@pytest.mark.asyncio
async def test_non_close_send_audio_error_ends_call_via_backend_error():
    """Non-close audio send failure ends call fatally and aborts backend."""
    out, logs = await _run_audio_send_fault()
    logs.verify_events(["call_end"])
    want = dict(
        disc_reason="error",
        disc_info=base.INFO_SESSION_ENDED_UNEXPECTEDLY,
        disc_vars=None,
        end_cause="backend_error",
        end_code=None,
        end_sys_error=None,
        readiness_events=1,
        readiness_errors=0,
        aborted=True,
    )
    harness.verify_contract_terms(out, expected=want, logs=logs)


@pytest.mark.asyncio
async def test_failed_dtmf_after_disconnect_initiated_sends_no_error_report():
    """DTMF send failure after an end started sends zero errorReport frames."""
    out, logs = await _run_dtmf_fault_after_end_started()
    logs.verify_events(["call_end"])
    want = dict(closed=1, end_cause="agent_end", error_reports=0)
    harness.verify_contract_terms(out, expected=want, logs=logs)


async def _run_inbound_error_frame(monkeypatch, *, unredacted: bool):
    if unredacted:
        cfg = dataclasses.replace(settings.settings, log_unredacted_data=True)
        monkeypatch.setattr(settings, "settings", cfg)
    raw = (
        '{"version":"2","type":"error","seq":2,"id":"g",'
        '"parameters":{"code":400,"message":"ERR_CANARY_é"}}'
    )
    async with harness.AdapterTestHarness.ces_default() as h:
        await _open_v2(h)
        h.genesys.push(raw)
        await h.wait_until(_has_log(h, "genesys_recv_error"))
        rec = next(
            e.record
            for e in h.logs.events
            if e.log_type == "genesys_recv_error"
        )
        warns = sum(1 for e in h.logs.events if e.level == "WARNING")
        return (
            dict(
                code=rec.get("code"),
                raw_bytes=rec.get("bytes"),
                expected_bytes=len(raw.encode("utf-8")),
                has_msg="ERR_CANARY" in str(rec),
                warnings=warns,
            ),
            h.logs,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("unredacted", "has_msg"), [(False, False), (True, True)]
)
async def test_inbound_genesys_error_frame_logs_warning_with_code(
    monkeypatch, unredacted, has_msg
):
    """Inbound error frame logs genesys_recv_error WARNING, redacts msg."""
    out, logs = await _run_inbound_error_frame(
        monkeypatch, unredacted=unredacted
    )
    logs.verify_events(["genesys_recv_error"])
    want = dict(
        code=400,
        raw_bytes=out["expected_bytes"],
        has_msg=has_msg,
        warnings=1,
    )
    harness.verify_contract_terms(out, expected=want, logs=logs)


async def _run_confirmed_close(
    monkeypatch, *, code: int, reason: str, unredacted: bool = False
):
    if unredacted:
        cfg = dataclasses.replace(settings.settings, log_unredacted_data=True)
        monkeypatch.setattr(settings, "settings", cfg)
        monkeypatch.setattr(redaction, "settings", cfg)
    async with harness.AdapterTestHarness.ces_default() as h:
        gws, ces = await _open_v2(h)
        await ces.send({"sessionOutput": {"turnCompleted": True}})
        await h.wait_until(lambda: gws.call._backend._active.confirmed)
        await ces.connection.close(code, reason)
        await h.wait_until(_has_log(h, "call_end"))
        raw = next(
            e.record for e in h.logs.events if e.log_type == "ces_close_raw"
        )
        out = {
            **h.call_outcome(),
            "connects": len(h.ces_server.connections),
            "raw_code": raw.get("code"),
            "raw_reason": raw.get("reason"),
        }
        return out, h.logs


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["Quota Exhausted", "quota EXHAUSTED"])
async def test_confirmed_1011_exhausted_any_case_maps_to_sys_error_no_resume(
    monkeypatch, reason
):
    """Confirmed 1011 exhausted (any case) maps to CES_RESOURCE_EXHAUSTED."""
    out, logs = await _run_confirmed_close(
        monkeypatch, code=1011, reason=reason
    )
    logs.verify_events(["ces_close_raw", "call_end"])
    se = base.SYS_ERROR_RESOURCE_EXHAUSTED
    want = dict(
        disc_reason="completed",
        disc_info=None,
        disc_vars={"SYS_ERROR": se},
        end_cause="backend_error",
        end_code="1011",
        end_sys_error=se,
        readiness_events=1,
        readiness_errors=0,
        connects=1,
        raw_code=1011,
        raw_reason="<REDACTED>",
    )
    harness.verify_contract_terms(out, expected=want, logs=logs)


@pytest.mark.asyncio
async def test_confirmed_1007_maps_to_unsupported_payload_no_readiness_error(
    monkeypatch,
):
    """Confirmed 1007 maps to CES_UNSUPPORTED_PAYLOAD with 0 error samples."""
    out, logs = await _run_confirmed_close(
        monkeypatch, code=1007, reason="bad audio"
    )
    logs.verify_events(["ces_close_raw", "call_end"])
    se = base.SYS_ERROR_UNSUPPORTED_PAYLOAD
    want = dict(
        disc_reason="completed",
        disc_info=None,
        disc_vars={"SYS_ERROR": se},
        end_cause="backend_error",
        end_code="1007",
        end_sys_error=se,
        readiness_events=1,
        readiness_errors=0,
        connects=1,
    )
    harness.verify_contract_terms(out, expected=want, logs=logs)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("code", "reason", "rev", "rerr"),
    [
        (1000, "done", 1, 0),
        (1001, "bye", 1, 0),
        (1008, "policy", 1, 0),
        (1011, "boom", 2, 1),
    ],
)
async def test_confirmed_1000_1001_1008_unmatched_1011_fail_fixed_info(
    monkeypatch, code, reason, rev, rerr
):
    """Confirmed 1000/1001/1008 and unmatched 1011 fail with fixed info."""
    out, logs = await _run_confirmed_close(
        monkeypatch, code=code, reason=reason
    )
    logs.verify_events(["ces_close_raw", "call_end"])
    want = dict(
        disc_reason="error",
        disc_info=base.INFO_SESSION_ENDED_UNEXPECTEDLY,
        disc_vars=None,
        end_cause="backend_error",
        end_code=str(code),
        end_sys_error=None,
        readiness_events=rev,
        readiness_errors=rerr,
        connects=1,
    )
    harness.verify_contract_terms(out, expected=want, logs=logs)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("unredacted", "raw_present"), [(False, False), (True, True)]
)
async def test_ces_close_raw_redacts_reason_by_default_and_logs_raw_under_flag(
    monkeypatch, unredacted, raw_present
):
    """ces_close_raw redacts reason by default and logs raw under flag."""
    out, logs = await _run_confirmed_close(
        monkeypatch, code=1011, reason="CLOSE_CANARY", unredacted=unredacted
    )
    logs.verify_events(["ces_close_raw"])
    got = dict(
        code=out["raw_code"], has_raw="CLOSE_CANARY" in str(out["raw_reason"])
    )
    harness.verify_contract_terms(
        got, expected=dict(code=1011, has_raw=raw_present), logs=logs
    )


async def _run_post_disconnect_frames():
    async with harness.AdapterTestHarness.ces_default() as h:
        _, ces = await _open_v2(h)
        await ces.send({"endSession": {}})
        await asyncio.wait_for(ces.closed.wait(), 2.0)
        h.genesys.push(b"\x7f" * 160)
        await h.clock.sleep(0)
        bin_warns = sum(1 for e in h.logs.events if e.level == "WARNING")
        h.genesys.push(_frame("update", {}))
        h.genesys.push(_frame("dtmf", {"digit": "5"}))
        await h.wait_until(
            lambda: sum(
                e.log_type == "genesys_unexpected_message"
                for e in h.logs.events
            )
            == 2
        )
        await h.exchange(harness.close_frame(seq=3), until="closed")
        warns = sum(1 for e in h.logs.events if e.level == "WARNING")
        closed = len(h.genesys.messages("closed"))
        return dict(bin_warns=bin_warns, warns=warns, closed=closed), h.logs


async def _run_mismatched_session_id():
    async with harness.AdapterTestHarness.ces_default() as h:
        gws, ces = await _open_v2(h)
        h.genesys.push(_frame("dtmf", {"digit": "9"}, cid="other-session"))
        await h.wait_until(_has_log(h, "genesys_unexpected_message"))
        sent = any("dtmf" in m.get("realtimeInput", {}) for m in ces.received)
        warns = sum(1 for e in h.logs.events if e.level == "WARNING")
        out = dict(cid=gws.client_session_id, dtmf_sent=sent, warns=warns)
        return out, h.logs


@pytest.mark.asyncio
async def test_post_disconnect_ignores_text_warns_drops_binary_silently():
    """Post-disconnect text warns, binary drops silently, close still works."""
    out, logs = await _run_post_disconnect_frames()
    logs.verify_events(["genesys_unexpected_message", "genesys_send_closed"])
    harness.verify_contract_terms(
        out, expected=dict(bin_warns=0, warns=2, closed=1), logs=logs
    )


@pytest.mark.asyncio
async def test_inbound_mismatched_session_id_ignored_without_mutating():
    """Inbound frame with another session id warns without mutating state."""
    out, logs = await _run_mismatched_session_id()
    logs.verify_events(["genesys_unexpected_message"])
    harness.verify_contract_terms(
        out, expected=dict(cid="g", dtmf_sent=False, warns=1), logs=logs
    )


async def _advance_timed_close(h, delay_s: float):
    await h.clock.advance(delay_s - 0.1)
    before_codes = list(h.genesys.closed_codes)
    await h.clock.advance(0.1)
    await h.wait_until(lambda: bool(h.genesys.closed_codes))
    await h.wait_until(_has_log(h, "call_end"))
    rec = next(e.record for e in h.logs.events if e.log_type == "call_end")
    return dict(
        before=before_codes,
        after=list(h.genesys.closed_codes),
        cause=rec.get("cause"),
        code=rec.get("code"),
        dur=rec.get("duration_ms"),
    )


async def _run_timed_close_after_closed():
    async with harness.AdapterTestHarness.ces_default() as h:
        await _open_v2(h)
        await h.clock.advance(1.0)
        h.genesys.push(harness.close_frame())
        await h.wait_until(_has_log(h, "call_end"))
        return await _advance_timed_close(h, 5.0), h.logs


async def _run_timed_close_after_disconnect():
    async with harness.AdapterTestHarness.ces_default() as h:
        _, ces = await _open_v2(h)
        await h.clock.advance(1.0)
        await ces.send({"endSession": {}})
        await asyncio.wait_for(ces.closed.wait(), 2.0)
        await h.wait_until(_has_log(h, "call_end"))
        return await _advance_timed_close(h, 5.0), h.logs


async def _run_timed_close_probe():
    async with harness.AdapterTestHarness.ces_default() as h:
        await _open_v2(h, conv_id=genesys_ws.PROBE_CONVERSATION_ID)
        return await _advance_timed_close(h, 10.0), h.logs


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("runner", "cause", "dur"),
    [
        (_run_timed_close_after_closed, "caller_close", 1000),
        (_run_timed_close_after_disconnect, "agent_end", 1000),
        (_run_timed_close_probe, "probe", 10000),
    ],
)
async def test_timed_1000_close_fires_at_5s_and_10s_outside_call_end_code(
    runner, cause, dur
):
    """Timed 1000 close fires at +5 s (closed/disconnect) and +10 s (probe)."""
    out, logs = await runner()
    logs.verify_events(["call_end"])
    want = dict(before=[], after=[(1000, "")], cause=cause, code=None, dur=dur)
    harness.verify_contract_terms(out, expected=want, logs=logs)


async def _run_late_backend_events():
    async with harness.AdapterTestHarness.ces_default() as h:
        gws, _ = await _open_v2(h)
        h.genesys.push(harness.close_frame())
        await h.wait_until(_has_log(h, "call_end"))
        sent0 = len(h.genesys.sent)
        w0 = sum(1 for e in h.logs.events if e.level == "WARNING")
        e0 = sum(1 for e in h.logs.events if e.level in telemetry.ERR_LEVELS)
        evs = (
            base.AudioOut(b"\x7f" * 160),
            base.BargeIn(),
            base.EndOfInteraction(output_variables={}, kind="end"),
        )
        results = [await gws.call._dispatch_v2(ev) for ev in evs]
        w1 = sum(1 for e in h.logs.events if e.level == "WARNING")
        e1 = sum(1 for e in h.logs.events if e.level in telemetry.ERR_LEVELS)
        out = dict(
            state=gws.call.state.value,
            delta_sent=len(h.genesys.sent) - sent0,
            delta_w=w1 - w0,
            delta_e=e1 - e0,
            results=results,
        )
        return out, h.logs


@pytest.mark.asyncio
async def test_backend_events_after_closed_are_dropped_silently():
    """Late backend events after CLOSED emit zero frames, warnings, errors."""
    out, logs = await _run_late_backend_events()
    want = dict(
        state="closed",
        delta_sent=0,
        delta_w=0,
        delta_e=0,
        results=[False, False, False],
    )
    harness.verify_contract_terms(out, expected=want, logs=logs)


_LEAK_CANARY = "RAW_SEND_CANARY"


def _leak_outcome(h, want_type: str) -> dict[str, bool]:
    msgs = h.genesys.messages()
    return dict(
        sent=bool(h.genesys.messages(want_type)),
        leaked=_LEAK_CANARY in str(msgs),
    )


async def _run_leak_open_403():
    async def _fail_403(uri: str, **_kw):
        del uri
        raise _http_err(403, _LEAK_CANARY)

    async with harness.AdapterTestHarness.ces_default() as h:
        await h.start_v2(connect=_fail_403)
        h.genesys.push(harness.open_frame())
        await h.wait_until(_has_log(h, "call_end"))
        return _leak_outcome(h, "disconnect"), h.logs


async def _run_leak_confirmed_1011():
    async with harness.AdapterTestHarness.ces_default() as h:
        gws, ces = await _open_v2(h)
        await ces.send({"sessionOutput": {"turnCompleted": True}})
        await h.wait_until(lambda: gws.call._backend._active.confirmed)
        await ces.connection.close(1011, _LEAK_CANARY)
        await h.wait_until(_has_log(h, "call_end"))
        return _leak_outcome(h, "disconnect"), h.logs


async def _run_leak_send_audio():
    async with harness.AdapterTestHarness.ces_default() as h:
        await _open_v2(h, connect=_fault_on_send(h, '"audio"'))
        h.genesys.push(b"\x7f" * 160)
        await h.wait_until(_has_log(h, "call_end"))
        return _leak_outcome(h, "disconnect"), h.logs


async def _run_leak_send_dtmf():
    async with harness.AdapterTestHarness.ces_default() as h:
        await _open_v2(h, connect=_fault_on_send(h, '"dtmf"'))
        h.genesys.push(_frame("dtmf", {"digit": "5"}))
        await h.wait_until(lambda: bool(h.genesys.messages("data")))
        return _leak_outcome(h, "data"), h.logs


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "runner",
    [
        _run_leak_open_403,
        _run_leak_confirmed_1011,
        _run_leak_send_audio,
        _run_leak_send_dtmf,
    ],
)
async def test_caller_disconnect_info_and_error_report_never_leak_raw_text(
    runner,
):
    """Raw CES exception and close text never leaks into caller frames."""
    out, logs = await runner()
    harness.verify_contract_terms(
        out, expected=dict(sent=True, leaked=False), logs=logs
    )


async def _collect_structured_log_events(monkeypatch):
    monkeypatch.setattr(pacer, "SEND_INTERVAL_S", 0.0)
    events: list[dict[str, Any]] = []
    async with harness.AdapterTestHarness.ces_default() as h:
        await h.start_v2()
        iv = {
            "_deployment_id": _DEPLOY,
            "_conversation_profile_id": "prof-ignored",
        }
        await h.exchange(harness.open_frame(iv=iv), until="opened")
        ces = h.ces_server.connections[0]
        await ces.send_audio(3200)
        await h.wait_until(_has_log(h, "ces_pacer_prime"))
        await ces.send({"interruptionSignal": {}})
        await h.wait_until(_has_log(h, "ces_recv_interruption_clear"))
        await ces.send({"sessionOutput": {"payload": {"dtmf": "123"}}})
        await h.wait_until(_has_log(h, "ces_recv_agent_dtmf"))
        h.genesys.push(_frame("error", {"code": 400, "message": "bad"}))
        h.genesys.push(harness.open_frame(seq=3))
        await h.wait_until(_has_log(h, "genesys_unexpected_message"))
        big = {f"k{i}": "x" * 2000 for i in range(25)}
        await ces.send({"endSession": {"metadata": {"params": big}}})
        await h.wait_until(_has_log(h, "call_end"), step_s=0.5)
        events.extend(dict(e.record) for e in h.logs.events)
    async with harness.AdapterTestHarness.ces_default() as h:
        await h.start_v2(connect=_flaky_connect()[0])
        h.genesys.push(harness.open_frame())
        await h.wait_until(
            lambda: bool(h.genesys.messages("opened")), step_s=0.1
        )
        await h.ces_server.connections[0].connection.close(1011, "boom")
        await h.wait_until(_has_log(h, "call_end"))
        events.extend(dict(e.record) for e in h.logs.events)
    async with harness.AdapterTestHarness.ces_default() as h:
        await h.start_v2()
        h.genesys.push(harness.open_frame(iv={}))
        await h.wait_until(_has_log(h, "call_end"))
        tr = detached_tasks.DetachedTaskTracker(cap=1, clock=h.clock)
        hold = asyncio.Event()

        async def _boom():
            await hold.wait()
            raise RuntimeError("boom")

        tr.try_submit(_boom(), name="hangup_finish")
        hold.set()
        await asyncio.wait_for(tr.drain(1.0), 2.0)
        events.extend(dict(e.record) for e in h.logs.events)
    return events


async def _run_log_schema_check(monkeypatch) -> dict[str, Any]:
    schema = telemetry.load_log_event_schema()
    kw_errs = telemetry.validate_schema_keywords(schema)
    records = await _collect_structured_log_events(monkeypatch)
    ev_schemas = schema["$defs"]["event_schemas"]
    seen = {
        r.get("log_type") for r in records if r.get("log_type") in ev_schemas
    }
    errs = [
        err for r in records for err in telemetry.validate_log_record(r, schema)
    ]
    bad_rec = {"log_type": "call_end_typo", "logger": "src.call_session"}
    undeclared_caught = bool(telemetry.validate_log_record(bad_rec, schema))
    want_types = {
        "backend_open_retry",
        "call_end",
        "ces_close_raw",
        "ces_pacer_prime",
        "ces_recv_agent_dtmf",
        "ces_recv_endsession",
        "ces_recv_interruption_clear",
        "detached_task_error",
        "genesys_recv_error",
        "genesys_unexpected_message",
        "input_error",
        "input_ignored",
        "output_variables_truncated",
    }
    return dict(
        errors=errs,
        keyword_errors=kw_errs,
        missing=sorted(want_types - seen),
        undeclared_caught=undeclared_caught,
    )


@pytest.mark.asyncio
async def test_ces_and_lifecycle_log_events_match_exported_schema(monkeypatch):
    """Captured structured log events validate against the JSON schema."""
    out = await _run_log_schema_check(monkeypatch)
    want = dict(
        errors=[], keyword_errors=[], missing=[], undeclared_caught=True
    )
    harness.verify_contract_terms(out, expected=want)


def _err_report_frame(seq: int, **extra: Any) -> dict[str, Any]:
    body = {
        "errorType": "DTMF_FAILURE",
        "errorMessage": base.INFO_DTMF_FAILED,
        **extra,
    }
    return {
        "type": "data",
        "seq": seq,
        "payload": {"type": "errorReport", "payload": body},
    }


def _check_outbound_wire_contract() -> dict[str, Any]:
    peer = genesys_peer.FakeGenesysSocket()
    env = {"version": "2", "seq": 1, "clientseq": 1, "id": "g"}
    barge = {"entities": [{"type": "barge_in", "data": {}}]}
    valid = (
        {**env, "type": "opened", "parameters": {"media": []}},
        {**env, "type": "disconnect", "parameters": {"reason": "completed"}},
        {**env, "type": "closed", "parameters": {}},
        {**env, "type": "event", "parameters": barge},
        _err_report_frame(2),
    )
    for frame in valid:
        peer.validate_outbound_frame(frame)
    invalid = (
        {
            **env,
            "type": "disconnect",
            "parameters": {"reason": "completed", "bogus": 1},
        },
        {**env, "type": "bogus", "parameters": {}},
        _err_report_frame(3, source="CESWS"),
        _err_report_frame(4, details="raw"),
    )
    rejected = 0
    for frame in invalid:
        try:
            peer.validate_outbound_frame(frame)
        except AssertionError:
            rejected += 1
    return dict(valid_ok=len(valid), rejected=rejected)


@pytest.mark.asyncio
async def test_audiohook_outbound_frames_conform_to_wire_contract():
    """FakeGenesysSocket accepts valid wire frames and rejects violations."""
    out = _check_outbound_wire_contract()
    harness.verify_contract_terms(out, expected=dict(valid_ok=5, rejected=4))


class _CanaryAuth(ces_server.FakeCesAuthClient):

    def __init__(self, token: str):
        super().__init__()
        self._token = token

    async def get_token(self) -> str:
        self.token_calls += 1
        return self._token


async def _run_rollover_401(h, connect, token: str) -> dict[str, Any]:
    deps = ces_websocket.CesBackendDeps(
        connect=connect, auth_client=_CanaryAuth(token), clock=h.clock
    )
    be = ces_websocket.CesWebSocketBackend(
        _extra,
        "wss://ces.googleapis.com/ws/BidiRunSession/locations/",
        deps=deps,
    )
    be.prepare(
        base.SessionStart(
            session_id="s401", input_variables={"_deployment_id": _DEPLOY}
        )
    )
    be._flags.v2_started = True
    with pytest.raises(base.BackendOpenError) as exc_info:
        await be.rollover()
    rec = next(
        e.record for e in h.logs.events if e.log_type == "ces_goaway_rollover"
    )
    return {
        "roll_code": exc_info.value.code,
        "roll_retryable": exc_info.value.retryable,
        "roll_outcome": rec["outcome"],
        "roll_status": rec["status"],
    }


_TOKEN_401 = "expired-bearer-canary-999"


async def _run_expired_401(monkeypatch, *, unredacted: bool, secret: bool):
    if unredacted:
        cfg = dataclasses.replace(settings.settings, log_unredacted_data=True)
        monkeypatch.setattr(settings, "settings", cfg)
        monkeypatch.setattr(redaction, "settings", cfg)
    if secret:
        monkeypatch.setenv(
            "CES_TOKEN_SECRET", "projects/p/secrets/s/versions/1"
        )
    connect, calls = _status_connect(401)
    async with harness.AdapterTestHarness.ces_default() as h:
        await h.start_v2(connect=connect)
        await h.exchange(harness.open_frame(), until="disconnect")
        await h.wait_until(
            lambda: any(e.log_type == "call_end" for e in h.logs.events)
        )
        setup_out = {**h.call_outcome(), "setup_calls": calls[0]}
        roll_out = await _run_rollover_401(h, connect, _TOKEN_401)
        return (
            {
                "setup_cause": setup_out["end_cause"],
                "setup_code": setup_out["end_code"],
                "setup_calls": setup_out["setup_calls"],
                **roll_out,
            },
            h.logs,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "unredacted,secret",
    [(False, False), (True, False), (False, True), (True, True)],
)
async def test_expired_bearer_token_on_setup_and_rollover_fails_closed(
    monkeypatch, unredacted, secret
):
    """HTTP 401 fails fast on setup and rollover without leaking token."""
    out, logs = await asyncio.wait_for(
        _run_expired_401(monkeypatch, unredacted=unredacted, secret=secret),
        5.0,
    )
    want = {
        "setup_cause": "setup_error",
        "setup_code": "http_401",
        "setup_calls": 1,
        "roll_code": "http_401",
        "roll_retryable": False,
        "roll_outcome": "failed",
        "roll_status": "http_401",
    }
    harness.verify_contract_terms(out, expected=want, logs=logs)
    harness.verify_log_absent(logs, text=_TOKEN_401)
