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

"""Tests for the FastAPI adapter, Genesys close handling and auth logging."""

import asyncio
import base64
import dataclasses
import math
import signal
import time
from typing import Any
import unittest
from unittest import mock

from fastapi import FastAPI
from fastapi.websockets import WebSocketState
import pytest
import uvicorn
import websockets
from websockets import protocol as ws_protocol

from src import auth
from src import call_session
from src import detached_tasks
from src import genesys_ws
from src import health
from src import main
from src import settings as settings_lib
from src import shutdown
from src.backends import ces_websocket
from tests.fakes import ces_server
from tests.fakes import harness
from tests.fakes import starlette_ws
from tests.fakes import telemetry
from tests.fakes.harness import verify_contract_terms
from tests.fakes.harness import verify_log_absent


def _disconnect_message(code: int, reason: str) -> dict[str, object]:
    return {"type": "websocket.disconnect", "code": code, "reason": reason}


class FastApiWebSocketAdapterTest(unittest.IsolatedAsyncioTestCase):

    async def _recv_with_disconnect(self, code: int, reason: str):
        fastapi_ws = mock.MagicMock()
        fastapi_ws.receive = mock.AsyncMock(
            return_value=_disconnect_message(code, reason)
        )
        adapter = main.FastApiWebSocketAdapter(fastapi_ws)
        await adapter.recv()

    async def test_recv_disconnect_code_1000_raises_connection_closed_ok(self):
        with self.assertRaisesRegex(
            websockets.exceptions.ConnectionClosedOK, "1000"
        ) as ctx:
            await self._recv_with_disconnect(1000, "Normal Closure")

        self.assertEqual(ctx.exception.code, 1000)

    async def test_recv_disconnect_code_1001_raises_connection_closed_ok(self):
        with self.assertRaisesRegex(
            websockets.exceptions.ConnectionClosedOK, "1001"
        ) as ctx:
            await self._recv_with_disconnect(1001, "Going Away")

        self.assertEqual(ctx.exception.code, 1001)

    async def test_recv_disconnect_code_1006_raises_connection_closed_error(
        self,
    ):
        with self.assertRaisesRegex(
            websockets.exceptions.ConnectionClosedError, "1006"
        ) as ctx:
            await self._recv_with_disconnect(1006, "Abnormal Closure")

        self.assertEqual(ctx.exception.code, 1006)


async def _flush_event_loop() -> None:
    done = asyncio.Event()
    asyncio.get_running_loop().call_soon(done.set)
    await asyncio.wait_for(done.wait(), timeout=1.0)


class GenesysWsConnectionClosedTest(unittest.IsolatedAsyncioTestCase):

    async def test_connection_closed_ok_is_logged_as_info(self):
        close_frame = websockets.frames.Close(1000, "Normal Closure")
        closed_ok = websockets.exceptions.ConnectionClosedOK(close_frame, None)
        genesys_socket = mock.MagicMock()
        genesys_socket.__aiter__ = mock.MagicMock(return_value=genesys_socket)
        genesys_socket.__anext__ = mock.AsyncMock(side_effect=closed_ok)
        tracker = detached_tasks.DetachedTaskTracker()
        deps = genesys_ws.GenesysDeps(detached_tasks=tracker)
        handler = genesys_ws.GenesysWS(
            genesys_socket, adapter_session_id="test-session-123", deps=deps
        )

        with mock.patch.object(genesys_ws, "logger") as mock_logger:
            await handler.handle_connection()
            await _flush_event_loop()
            await asyncio.wait_for(tracker.drain(1.0), timeout=1.0)

        error_calls = [
            call
            for call in mock_logger.error.call_args_list
            if "closed unexpectedly" in str(call)
            or "genesys_error" in str(call)
        ]
        self.assertFalse(error_calls)
        info_calls = [
            call
            for call in mock_logger.info.call_args_list
            if "Genesys WebSocket closed as expected" in str(call)
        ]
        self.assertTrue(info_calls)


class SecretLoggingTest(unittest.TestCase):

    def test_verify_request_logs_lengths_only(self):
        test_settings = dataclasses.replace(
            settings_lib.settings,
            genesys_api_key="expected-api-key-987",
            genesys_client_secret="client-secret-12345",
        )
        request = mock.MagicMock()
        request.headers = {"x-api-key": "received-api-key"}
        request.path = "/api/v1/audiohook"

        with (
            mock.patch.object(auth, "settings", test_settings),
            mock.patch.object(auth, "logger") as mock_logger,
        ):
            result = auth.auth_provider.verify_request(request)

        self.assertFalse(result)
        info_logs = [str(call) for call in mock_logger.info.call_args_list]
        self.assertTrue(
            any(
                "received_length=16, expected_length=20" in log
                for log in info_logs
            )
        )
        self.assertFalse(any("received-api-key" in log for log in info_logs))
        self.assertFalse(
            any("expected-api-key-987" in log for log in info_logs)
        )


def _noop_handler(unused_signum: int, unused_frame: Any) -> None:
    return None


def _patch_signal_table(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[dict[int, Any], dict[int, Any], list[tuple[int, Any]]]:
    prior_calls: list[tuple[int, Any]] = []
    priors = {
        signal.SIGTERM: lambda s, f: prior_calls.append((s, f)),
        signal.SIGINT: lambda s, f: prior_calls.append((s, f)),
    }
    table = dict(priors)
    monkeypatch.setattr(signal, "getsignal", table.get)
    monkeypatch.setattr(signal, "signal", table.__setitem__)
    return table, priors, prior_calls


def _setup_lifespan_env(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[dict[int, Any], dict[int, Any], dict[str, Any]]:
    table, priors, prior_calls = _patch_signal_table(monkeypatch)
    loop_adds: list[Any] = []
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(
        loop, "add_signal_handler", lambda *a: loop_adds.append(a)
    )
    checker = health.HealthChecker()
    monkeypatch.setattr(main, "health_checker", checker)
    monkeypatch.setattr(auth.auth_provider, "initialize_adc", lambda: "proj-1")
    ctx_map = dict(
        checker=checker, loop_adds=loop_adds, prior_calls=prior_calls
    )
    return table, priors, ctx_map


async def _trigger_term_and_wait(
    test_app: FastAPI, installed_term: Any
) -> None:
    installed_term(signal.SIGTERM, None)
    ready = asyncio.Event()
    asyncio.get_running_loop().call_soon(ready.set)
    await asyncio.wait_for(ready.wait(), timeout=1.0)
    coord = test_app.state.shutdown_coordinator
    assert coord.drain_task is not None
    await asyncio.wait_for(coord.drain_task, timeout=1.0)


async def _run_lifespan_signal_check(
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, Any]:
    table, priors, ctx_map = _setup_lifespan_env(monkeypatch)
    test_app = FastAPI()
    async with main.lifespan(test_app):
        installed_term = table[signal.SIGTERM]
        await _trigger_term_and_wait(test_app, installed_term)
        out = _snapshot_lifespan_state(
            test_app,
            ctx_map["checker"],
            installed_term is not priors[signal.SIGTERM],
        )
    out["loop_adds"] = len(ctx_map["loop_adds"])
    out["prior_calls"] = ctx_map["prior_calls"]
    out["restored"] = table == priors
    return out


def _snapshot_lifespan_state(
    test_app: FastAPI, checker: health.HealthChecker, term_replaced: bool
) -> dict[str, Any]:
    return dict(
        term_replaced=term_replaced,
        has_registry=isinstance(
            test_app.state.open_calls, shutdown.OpenCallRegistry
        ),
        has_tracker=isinstance(
            test_app.state.detached_tasks, detached_tasks.DetachedTaskTracker
        ),
        has_coord=isinstance(
            test_app.state.shutdown_coordinator, shutdown.ShutdownCoordinator
        ),
        draining=checker.is_draining,
    )


def _run_main_uvicorn_check(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    captured: dict[str, Any] = {}
    test_settings = dataclasses.replace(
        settings_lib.settings,
        genesys_api_key="k",
        genesys_client_secret="s",
        port=8080,
    )
    monkeypatch.setattr(main, "settings", test_settings)
    monkeypatch.setattr(
        uvicorn, "run", lambda app_str, **kw: captured.update(app=app_str, **kw)
    )
    main.main()
    return captured


def _make_recording_adc(
    table: dict[int, Any],
    priors: dict[int, Any],
    recorded: list[bool],
) -> Any:
    def _record(*, fail: bool) -> str:
        recorded.append(
            all(table[sig] is not handler for sig, handler in priors.items())
        )
        if fail:
            raise RuntimeError("adc-unavailable")
        return "proj-1"

    return _record


async def _run_lifespan_restore_case(
    monkeypatch: pytest.MonkeyPatch, adc_fails: bool
) -> dict[str, Any]:
    table, priors, _ = _patch_signal_table(monkeypatch)
    monkeypatch.setattr(main, "health_checker", health.HealthChecker())
    installed_during_adc: list[bool] = []
    rec = _make_recording_adc(table, priors, installed_during_adc)
    monkeypatch.setattr(
        auth.auth_provider, "initialize_adc", lambda: rec(fail=adc_fails)
    )
    test_app, raised = FastAPI(), False
    try:
        async with main.lifespan(test_app):
            pass
    except RuntimeError:
        raised = True
    return dict(
        raised=raised,
        installed_both=installed_during_adc == [True],
        restored_term=table[signal.SIGTERM] is priors[signal.SIGTERM],
        restored_int=table[signal.SIGINT] is priors[signal.SIGINT],
    )


def _run_non_main_thread_install(
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, Any]:
    calls: list[int] = []

    def _fail_signal(sig: int, unused_handler: Any) -> None:
        calls.append(sig)
        raise ValueError("signal only works in main thread")

    monkeypatch.setattr(signal, "signal", _fail_signal)
    reg = main.install_signal_handlers(
        shutdown.OpenCallRegistry(), detached_tasks.DetachedTaskTracker()
    )
    before_restore = len(calls)
    reg.restore()
    return dict(
        has_coord=isinstance(reg.coordinator, shutdown.ShutdownCoordinator),
        restore_calls=len(calls) - before_restore,
    )


def _run_idempotent_restore(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    table, priors, _ = _patch_signal_table(monkeypatch)
    reg = main.install_signal_handlers(
        shutdown.OpenCallRegistry(), detached_tasks.DetachedTaskTracker()
    )
    reg.restore()
    after_first = table == priors
    table[signal.SIGTERM] = _noop_handler
    reg.restore()
    return dict(
        after_first=after_first,
        kept_later=table[signal.SIGTERM] is _noop_handler,
    )


@pytest.mark.asyncio
async def test_lifespan_installs_signal_via_signal_module(monkeypatch):
    """Lifespan installs signal.signal handlers without add_signal_handler."""
    result = await _run_lifespan_signal_check(monkeypatch)
    want = dict(
        term_replaced=True,
        has_registry=True,
        has_tracker=True,
        has_coord=True,
        draining=True,
        loop_adds=0,
        prior_calls=[(signal.SIGTERM, None)],
        restored=True,
    )
    verify_contract_terms(result, expected=want)


def test_main_passes_budget_graceful_shutdown_timeout_to_uvicorn(monkeypatch):
    """main() passes ShutdownBudget graceful_shutdown_timeout_s to uvicorn."""
    result = _run_main_uvicorn_check(monkeypatch)
    want = dict(
        app="src.main:app",
        host="0.0.0.0",
        port=8080,
        timeout_graceful_shutdown=(
            shutdown.ShutdownBudget().graceful_shutdown_timeout_s
        ),
    )
    verify_contract_terms(result, expected=want)


@pytest.mark.parametrize("adc_fails", [False, True])
@pytest.mark.asyncio
async def test_lifespan_restores_signal_handlers_on_stop_and_adc_failure(
    monkeypatch, adc_fails
):
    """Lifespan restores prior signal handlers on clean stop or ADC error."""
    result = await _run_lifespan_restore_case(monkeypatch, adc_fails)
    want = dict(
        raised=adc_fails,
        installed_both=True,
        restored_term=True,
        restored_int=True,
    )
    verify_contract_terms(result, expected=want)


def test_install_signal_handlers_handles_non_main_thread_value_error(
    monkeypatch,
):
    """Non-main-thread install succeeds cleanly with a no-op restore."""
    result = _run_non_main_thread_install(monkeypatch)
    verify_contract_terms(
        result, expected=dict(has_coord=True, restore_calls=0)
    )


def test_install_signal_handlers_restore_is_idempotent(monkeypatch):
    """Second restore() call is a no-op and does not clobber later handlers."""
    result = _run_idempotent_restore(monkeypatch)
    verify_contract_terms(
        result, expected=dict(after_first=True, kept_later=True)
    )


def _readiness_events(
    cap: telemetry.LogCapture,
) -> list[tuple[str, Any, Any, Any]]:
    return [
        (
            ev.level,
            ev.record.get("ready"),
            ev.record.get("unhealthy_reason"),
            ev.record.get("connectivity_mode"),
        )
        for ev in cap.events
        if ev.log_type == "readiness_change"
    ]


def _make_scripted_checker(
    monkeypatch: pytest.MonkeyPatch,
    lag_seq: list[tuple[bool, float]],
    auth_seq: list[bool],
) -> health.HealthChecker:
    checker = health.HealthChecker()
    lag_iter, auth_iter = iter(lag_seq), iter(auth_seq)

    async def _next_lag() -> tuple[bool, float]:
        return next(lag_iter)

    async def _next_auth() -> bool:
        return next(auth_iter)

    monkeypatch.setattr(checker, "check_event_loop_lag", _next_lag)
    monkeypatch.setattr(checker, "check_auth_health", _next_auth)
    return checker


def _record_high_latency(
    checker: health.HealthChecker, latency_ms: float
) -> None:
    checker.ces_metrics.events.clear()
    for _ in range(health.HEALTH_MIN_SAMPLES):
        checker.record_ces_event(latency_ms=latency_ms, is_error=False)


async def _drive_readiness_transitions(
    monkeypatch: pytest.MonkeyPatch,
) -> list[tuple[str, Any, Any, Any]]:
    lags = [
        (True, 1.0),
        (False, 12.3),
        (False, 45.6),
        (False, 99.1),
        (True, 1.0),
        (True, 1.0),
        (True, 1.0),
        (True, 1.0),
        (True, 1.0),
    ]
    auths = [True, True, True, True, False, True, True, True, True]
    checker = _make_scripted_checker(monkeypatch, lags, auths)
    cap = telemetry.LogCapture("src.health").attach()
    try:
        await _run_nine_probes(checker)
        return _readiness_events(cap)
    finally:
        cap.detach()


async def _run_nine_probes(checker: health.HealthChecker) -> None:
    for _ in range(5):
        await checker.evaluate_readiness()
    _record_high_latency(checker, 2000.0)
    await checker.evaluate_readiness()
    _record_high_latency(checker, 2500.0)
    await checker.evaluate_readiness()
    checker.ces_metrics.events.clear()
    await checker.evaluate_readiness()
    await checker.evaluate_readiness()


async def _drive_draining_readiness(
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, Any]:
    checker = _make_scripted_checker(monkeypatch, [(True, 1.0)], [True])
    cap = telemetry.LogCapture("src.health").attach()
    try:
        checker.set_draining()
        checker.set_draining()
        before_probe = _readiness_events(cap)
        ready, stats = await checker.evaluate_readiness()
        after_probe = _readiness_events(cap)
    finally:
        cap.detach()
    return dict(
        ready=ready,
        reason=stats.get("unhealthy_reason"),
        before_probe=before_probe,
        after_probe=after_probe,
    )


@pytest.mark.asyncio
async def test_readiness_change_dedupes_measured_lag_and_logs_recovery(
    monkeypatch,
):
    """Logs once per unhealthy key, ignores trailing numbers, INFO recovers."""
    events = await _drive_readiness_transitions(monkeypatch)
    want = [
        ("WARNING", False, "event_loop_lag_exceeded_12.3ms", "ces"),
        ("WARNING", False, "auth_health_failed", "ces"),
        ("WARNING", False, "ces_latency_exceeded_2000.0ms", "ces"),
        ("INFO", True, None, "ces"),
    ]
    verify_contract_terms(dict(events=events), expected=dict(events=want))


@pytest.mark.asyncio
async def test_set_draining_emits_readiness_change_once_no_probe_repeat(
    monkeypatch,
):
    """set_draining emits readiness_change once; follow-up probes skip it."""
    result = await _drive_draining_readiness(monkeypatch)
    ev = [("WARNING", False, "container_draining", "ces")]
    want = dict(
        ready=False,
        reason="container_draining",
        before_probe=ev,
        after_probe=ev,
    )
    verify_contract_terms(result, expected=want)


def _make_stateful_app() -> FastAPI:
    test_app = FastAPI()
    test_app.state.open_calls = shutdown.OpenCallRegistry()
    test_app.state.detached_tasks = detached_tasks.DetachedTaskTracker()
    return test_app


@dataclasses.dataclass(frozen=True)
class _AuthEnvConfig:
    api_key: str
    secret: str = ""
    unredacted: bool = False


def _setup_auth_env(
    monkeypatch: pytest.MonkeyPatch, cfg: _AuthEnvConfig
) -> None:
    monkeypatch.setattr(main, "health_checker", health.HealthChecker())

    async def _ok_token() -> str:
        return "tok-ok"

    monkeypatch.setattr(auth.auth_provider, "get_token", _ok_token)
    patched = dataclasses.replace(
        settings_lib.settings,
        genesys_api_key=cfg.api_key,
        genesys_client_secret=cfg.secret,
        log_unredacted_data=cfg.unredacted,
    )
    monkeypatch.setattr(auth, "settings", patched)
    monkeypatch.setattr(settings_lib, "settings", patched)


def _invalid_auth_headers(
    case: str, expected_key: str, bad_key: str
) -> tuple[dict[str, str], str]:
    bad_sig = "BAD-SIGNATURE-CANARY"
    if case == "bad_api_key":
        return {"x-api-key": bad_key}, bad_sig
    return (
        {
            "x-api-key": expected_key,
            "host": "adapter.example.test",
            "Signature-Input": (
                'sig1=("@request-target" "@authority");keyid="k"'
            ),
            "Signature": f"sig1=:{bad_sig}:",
        },
        bad_sig,
    )


async def _run_invalid_auth_case(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> tuple[dict[str, Any], telemetry.LogCapture, tuple[str, ...]]:
    secret_b64 = base64.b64encode(b"CLIENT-SECRET-CANARY-BYTES").decode("ascii")
    expected_key, bad_key = "EXPECTED-API-KEY-CANARY", "WRONG-API-KEY-CANARY"
    _setup_auth_env(
        monkeypatch, _AuthEnvConfig(expected_key, secret_b64, unredacted=True)
    )
    headers, bad_sig = _invalid_auth_headers(case, expected_key, bad_key)
    ws = _make_auth_ws(headers)
    cap = telemetry.LogCapture("src").attach()
    try:
        await asyncio.wait_for(main.websocket_endpoint(ws), timeout=1.0)
        return (
            dict(
                accepted=ws.accepted,
                closed=ws.closed,
                auth_errors=sum(
                    1 for ev in cap.events if ev.log_type == "auth_error"
                ),
                connection_starts=sum(
                    1 for ev in cap.events if ev.log_type == "connection_start"
                ),
            ),
            cap,
            (expected_key, bad_key, secret_b64, bad_sig),
        )
    finally:
        cap.detach()


def _make_auth_ws(
    headers: dict[str, str],
) -> starlette_ws.FakeStarletteWebSocket:
    ws = starlette_ws.FakeStarletteWebSocket(
        starlette_ws.StarletteWSConfig(
            app=_make_stateful_app(), headers=headers
        )
    )
    ws.push_disconnect()
    return ws


async def _run_rotated_key_case(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[dict[str, Any], telemetry.LogCapture, tuple[str, str]]:
    old_key, new_key = "PRIOR-API-KEY-CANARY", "ROTATED-API-KEY-CANARY"
    _setup_auth_env(monkeypatch, _AuthEnvConfig(old_key))
    ws_first = _make_auth_ws({"x-api-key": old_key})
    ws_replay = _make_auth_ws({"x-api-key": old_key})
    cap = telemetry.LogCapture("src").attach()
    try:
        await asyncio.wait_for(main.websocket_endpoint(ws_first), timeout=1.0)
        monkeypatch.setattr(
            auth,
            "settings",
            dataclasses.replace(auth.settings, genesys_api_key=new_key),
        )
        await asyncio.wait_for(main.websocket_endpoint(ws_replay), timeout=1.0)
        return (
            dict(
                first_accepted=ws_first.accepted,
                replay_accepted=ws_replay.accepted,
                replay_closed=ws_replay.closed,
                auth_errors=sum(
                    1 for ev in cap.events if ev.log_type == "auth_error"
                ),
                connection_starts=sum(
                    1 for ev in cap.events if ev.log_type == "connection_start"
                ),
            ),
            cap,
            (old_key, new_key),
        )
    finally:
        cap.detach()


def _verify_secrets_absent(
    cap: telemetry.LogCapture, secrets: tuple[str, ...]
) -> None:
    for secret in secrets:
        verify_log_absent(cap, text=secret)


@pytest.mark.parametrize("case", ["bad_api_key", "bad_signature"])
@pytest.mark.asyncio
async def test_invalid_api_key_or_signature_rejected_before_accept(
    monkeypatch, case
):
    """Bad API key or HMAC rejects 1008 before accept without secret logs."""
    result, cap, secrets = await _run_invalid_auth_case(monkeypatch, case)
    want = dict(
        accepted=False,
        closed=[(1008, "Unauthorized")],
        auth_errors=1,
        connection_starts=0,
    )
    verify_contract_terms(result, expected=want, logs=cap)
    _verify_secrets_absent(cap, secrets)


@pytest.mark.asyncio
async def test_rotated_api_key_rechecked_per_connection_rejects_prior_key(
    monkeypatch,
):
    """Replaying a rotated-out API key closes 1008 before accept."""
    result, cap, secrets = await _run_rotated_key_case(monkeypatch)
    want = dict(
        first_accepted=True,
        replay_accepted=False,
        replay_closed=[(1008, "Unauthorized")],
        auth_errors=1,
        connection_starts=1,
    )
    verify_contract_terms(result, expected=want, logs=cap)
    _verify_secrets_absent(cap, secrets)


def _stalled_ws() -> starlette_ws.FakeStarletteWebSocket:
    return starlette_ws.FakeStarletteWebSocket(
        starlette_ws.StarletteWSConfig(
            client_state=WebSocketState.CONNECTED, stall_all=True
        )
    )


async def _run_stalled_adapter_send(payload: str | bytes) -> dict[str, Any]:
    adapter = main.FastApiWebSocketAdapter(_stalled_ws())
    started = time.monotonic()
    timed_out, closed_on_retry = False, False
    try:
        await asyncio.wait_for(
            adapter.send(payload, timeout_s=0.05), timeout=1.0
        )
    except TimeoutError:
        timed_out = True
    elapsed_s = time.monotonic() - started
    try:
        await asyncio.wait_for(adapter.send(payload), timeout=1.0)
    except websockets.exceptions.ConnectionClosedOK:
        closed_on_retry = True
    return dict(
        timed_out=timed_out,
        bounded=elapsed_s < 0.5,
        state_closed=adapter.state == ws_protocol.State.CLOSED,
        closed_on_retry=closed_on_retry,
    )


async def _run_invalid_send_timeout(bad_timeout: Any) -> dict[str, Any]:
    ws = _stalled_ws()
    adapter = main.FastApiWebSocketAdapter(ws)
    raised = False
    try:
        await asyncio.wait_for(
            adapter.send("hi", timeout_s=bad_timeout), timeout=1.0
        )
    except ValueError:
        raised = True
    return dict(
        raised=raised,
        send_calls=ws.send_calls,
        state_open=adapter.state == ws_protocol.State.OPEN,
    )


@pytest.mark.parametrize("payload", ["hello", b"\xff" * 160])
@pytest.mark.asyncio
async def test_adapter_send_timeout_bounds_stalled_send_and_marks_closing(
    payload,
):
    """Stalled send raises TimeoutError within bound and marks CLOSED."""
    result = await _run_stalled_adapter_send(payload)
    want = dict(
        timed_out=True,
        bounded=True,
        state_closed=True,
        closed_on_retry=True,
    )
    verify_contract_terms(result, expected=want)


@pytest.mark.parametrize(
    "bad_timeout", [0, 0.0, -0.5, math.nan, math.inf, -math.inf, True, False]
)
@pytest.mark.asyncio
async def test_adapter_send_rejects_invalid_timeout_values(bad_timeout):
    """Non-positive, non-finite, or bool timeout_s raises ValueError."""
    result = await _run_invalid_send_timeout(bad_timeout)
    verify_contract_terms(
        result, expected=dict(raised=True, send_calls=0, state_open=True)
    )


def _configure_endpoint_env(
    monkeypatch: pytest.MonkeyPatch, *, api_key: str
) -> health.HealthChecker:
    _patch_signal_table(monkeypatch)
    checker = health.HealthChecker()
    monkeypatch.setattr(main, "health_checker", checker)
    monkeypatch.setattr(auth.auth_provider, "initialize_adc", lambda: "proj-1")

    async def _ok_token() -> str:
        return "tok-ok"

    monkeypatch.setattr(auth.auth_provider, "get_token", _ok_token)
    patched = dataclasses.replace(
        settings_lib.settings, genesys_api_key=api_key, genesys_client_secret=""
    )
    monkeypatch.setattr(auth, "settings", patched)
    monkeypatch.setattr(settings_lib, "settings", patched)
    return checker


async def _drive_late_open_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[dict[str, Any], telemetry.LogCapture]:
    key = "ENDPOINT-TEST-API-KEY"
    checker = _configure_endpoint_env(monkeypatch, api_key=key)
    ref = ces_server.RefusingCesConnect()
    bdeps = ces_websocket.CesBackendDeps(
        connect=ref, auth_client=ces_server.FakeCesAuthClient()
    )
    monkeypatch.setattr(
        call_session.factory,
        "create_backend",
        lambda le: ces_websocket.CesWebSocketBackend(le, deps=bdeps),
    )
    return await _exec_late_open_lifespan(checker=checker, key=key, ref=ref)


async def _exec_late_open_lifespan(
    *,
    checker: health.HealthChecker,
    key: str,
    ref: ces_server.RefusingCesConnect,
) -> tuple[dict[str, Any], telemetry.LogCapture]:
    test_app = FastAPI()
    cap = telemetry.LogCapture("src").attach()
    try:
        async with main.lifespan(test_app):
            ws = starlette_ws.FakeStarletteWebSocket(
                starlette_ws.StarletteWSConfig(
                    app=test_app,
                    headers={"x-api-key": key},
                    on_accept=checker.set_draining,
                )
            )
            await _exchange_late_open(ws)
            await asyncio.wait_for(
                test_app.state.detached_tasks.drain(2.0), timeout=2.0
            )
            summary = _late_open_summary(
                ws=ws, connect_calls=ref.calls, cap=cap
            )
            return summary, cap
    finally:
        cap.detach()


async def _exchange_late_open(
    ws: starlette_ws.FakeStarletteWebSocket,
) -> None:
    task = asyncio.create_task(main.websocket_endpoint(ws))
    try:
        ws.push_text(harness.open_frame())
        await ws.wait_frame("disconnect")
        ws.push_text(harness.close_frame())
        await ws.wait_frame("closed")
    finally:
        ws.disconnect_inbound()
        await asyncio.wait_for(task, timeout=2.0)


def _late_open_summary(
    *,
    ws: starlette_ws.FakeStarletteWebSocket,
    connect_calls: int,
    cap: telemetry.LogCapture,
) -> dict[str, Any]:
    disc = next(f for f in ws.sent_frames if f.get("type") == "disconnect")
    ends = [
        (ev.record.get("cause"), ev.record.get("sys_error"))
        for ev in cap.events
        if ev.log_type == "call_end"
    ]
    params = disc.get("parameters", {})
    closed_n = sum(1 for f in ws.sent_frames if f.get("type") == "closed")
    return dict(
        disc_reason=params.get("reason"),
        disc_vars=params.get("outputVariables"),
        closed_n=closed_n,
        connect_calls=connect_calls,
        call_ends=ends,
        open_calls=ws.app.state.open_calls.count,
        detached=ws.app.state.detached_tasks.active_count,
    )


async def _run_missing_lifespan_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, Any]:
    key = "ENDPOINT-TEST-API-KEY"
    _configure_endpoint_env(monkeypatch, api_key=key)
    ws = starlette_ws.FakeStarletteWebSocket(
        starlette_ws.StarletteWSConfig(
            app=FastAPI(), headers={"x-api-key": key}
        )
    )
    raised = False
    try:
        await asyncio.wait_for(main.websocket_endpoint(ws), timeout=1.0)
    except AttributeError:
        raised = True
    return dict(raised=raised, accepted=ws.accepted, sent=len(ws.sent_frames))


def _make_gated_ces_script(
    gates: tuple[asyncio.Event, asyncio.Event],
):
    half_close_seen, release_close = gates

    async def _script(index: int, ces: ces_server.FakeCesConnection) -> None:
        del index
        await ces.wait_for(
            lambda m: m.get("realtimeInput", {}).get("event", {}).get("event")
            == "sys.remote-call-disconnected"
        )
        await ces.wait_for(lambda m: m == {"clientHalfClose": True})
        half_close_seen.set()
        await asyncio.wait_for(release_close.wait(), timeout=2.0)
        await ces.send({"endSession": {"metadata": {}}})
        await ces.connection.close()

    return _script


async def _drive_live_endpoint_wiring(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[dict[str, Any], telemetry.LogCapture]:
    key = "ENDPOINT-TEST-API-KEY"
    _configure_endpoint_env(monkeypatch, api_key=key)
    bdeps = ces_websocket.CesBackendDeps(
        auth_client=ces_server.FakeCesAuthClient()
    )
    gates = (asyncio.Event(), asyncio.Event())
    async with ces_server.FakeCesServer(_make_gated_ces_script(gates)) as srv:
        monkeypatch.setattr(
            call_session.factory,
            "create_backend",
            lambda le: ces_websocket.CesWebSocketBackend(
                le, srv.base_url, deps=bdeps
            ),
        )
        return await _exec_live_endpoint_lifespan(key=key, srv=srv, gates=gates)


async def _exec_live_endpoint_lifespan(
    *,
    key: str,
    srv: ces_server.FakeCesServer,
    gates: tuple[asyncio.Event, asyncio.Event],
) -> tuple[dict[str, Any], telemetry.LogCapture]:
    test_app = FastAPI()
    cap = telemetry.LogCapture("src").attach()
    try:
        async with main.lifespan(test_app):
            ws = starlette_ws.FakeStarletteWebSocket(
                starlette_ws.StarletteWSConfig(
                    app=test_app, headers={"x-api-key": key}
                )
            )
            live = await _exchange_live_endpoint_call(ws, gates=gates)
            await asyncio.wait_for(
                test_app.state.detached_tasks.drain(2.0), timeout=2.0
            )
            await asyncio.wait_for(
                srv.connections[0].closed.wait(), timeout=2.0
            )
            return _live_endpoint_summary(ws=ws, live=live, cap=cap), cap
    finally:
        gates[1].set()
        cap.detach()


async def _exchange_live_endpoint_call(
    ws: starlette_ws.FakeStarletteWebSocket,
    *,
    gates: tuple[asyncio.Event, asyncio.Event],
) -> tuple[int, int]:
    task = asyncio.create_task(main.websocket_endpoint(ws))
    try:
        ws.push_text(harness.open_frame())
        await ws.wait_frame("opened")
        open_live = ws.app.state.open_calls.count
        ws.push_text(harness.close_frame())
        await asyncio.wait_for(gates[0].wait(), timeout=2.0)
        return open_live, ws.app.state.detached_tasks.active_count
    finally:
        gates[1].set()
        ws.disconnect_inbound()
        await asyncio.wait_for(task, timeout=2.0)


def _live_endpoint_summary(
    *,
    ws: starlette_ws.FakeStarletteWebSocket,
    live: tuple[int, int],
    cap: telemetry.LogCapture,
) -> dict[str, Any]:
    ends = [
        ev.record.get("cause") for ev in cap.events if ev.log_type == "call_end"
    ]
    closed_n = sum(1 for f in ws.sent_frames if f.get("type") == "closed")
    return dict(
        open_calls_live=live[0],
        detached_live=live[1],
        open_calls_after=ws.app.state.open_calls.count,
        closed_n=closed_n,
        call_ends=ends,
        detached_after=ws.app.state.detached_tasks.active_count,
    )


@pytest.mark.asyncio
async def test_endpoint_late_open_after_set_draining_sends_shutdown(
    monkeypatch,
):
    """open after set_draining gets INSTANCE_SHUTDOWN via real endpoint."""
    result, cap = await _drive_late_open_endpoint(monkeypatch)
    want = dict(
        disc_reason="completed",
        disc_vars={"SYS_ERROR": "INSTANCE_SHUTDOWN"},
        closed_n=1,
        connect_calls=0,
        call_ends=[("instance_shutdown", "INSTANCE_SHUTDOWN")],
        open_calls=0,
        detached=0,
    )
    verify_contract_terms(result, expected=want, logs=cap)


@pytest.mark.asyncio
async def test_endpoint_fails_loudly_when_lifespan_state_missing(monkeypatch):
    """Missing lifespan state on app.state raises AttributeError directly."""
    result = await _run_missing_lifespan_endpoint(monkeypatch)
    verify_contract_terms(
        result, expected=dict(raised=True, accepted=False, sent=0)
    )


@pytest.mark.asyncio
async def test_endpoint_wires_lifespan_registry_and_tracker(monkeypatch):
    """Real endpoint wires lifespan open_calls and detached_tasks to call."""
    result, cap = await _drive_live_endpoint_wiring(monkeypatch)
    want = dict(
        open_calls_live=1,
        detached_live=1,
        open_calls_after=0,
        closed_n=1,
        call_ends=["caller_close"],
        detached_after=0,
    )
    verify_contract_terms(result, expected=want, logs=cap)


if __name__ == "__main__":
    unittest.main()
