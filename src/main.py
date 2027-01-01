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

"""FastAPI entrypoint and graceful shutdown process wiring."""

import asyncio
import contextlib
import logging
import signal
import sys
from typing import Any
import uuid

from fastapi import FastAPI
from fastapi import status
from fastapi import WebSocket
from fastapi.responses import JSONResponse
from fastapi.websockets import WebSocketState
from starlette.websockets import WebSocketDisconnect
import uvicorn
import websockets
from websockets.protocol import State

from .auth import auth_provider
from .backends import factory
from .backends.base import Clock
from .backends.base import SystemClock
from .detached_tasks import DEFAULT_DETACHED_TASK_CAP
from .detached_tasks import DetachedTaskTracker
from .genesys_ws import GenesysDeps
from .genesys_ws import GenesysWS
from .health import health_checker
from .logging_utils import setup_logger
from .settings import settings
from .shutdown import _is_finite_number
from .shutdown import GRACEFUL_SHUTDOWN_TIMEOUT_S
from .shutdown import OpenCallRegistry
from .shutdown import ShutdownBudget
from .shutdown import ShutdownCoordinator
from .shutdown import ShutdownDeps
from .shutdown import SignalHandlerRegistration

# Setup JSON logging for the entire application
setup_logger()
logger = logging.getLogger(__name__)

_SHUTDOWN_SIGNALS = (signal.SIGTERM, signal.SIGINT)
UPGRADE_REJECT_REASONS: frozenset[str] = frozenset(
    {"container_draining", "auth_health_failed"}
)


def _call_saved_handler(signum: int, saved_handler: Any) -> None:
    """Calls a callable saved signal handler, logging exc_type on error."""
    try:
        saved_handler(signum, None)
    except Exception as err:  # pylint: disable=broad-exception-caught
        logger.error(
            "Saved signal handler failed",
            extra={"log_type": "shutdown", "exc_type": type(err).__name__},
        )


def _invoke_saved_signal_handler(signum: int, saved_handler: Any) -> None:
    """Delegates to the saved uvicorn SIGTERM/SIGINT handler."""
    if saved_handler in (None, signal.SIG_IGN):
        return
    if saved_handler == signal.SIG_DFL:
        signal.signal(signum, signal.SIG_DFL)
        signal.raise_signal(signum)
        return
    if callable(saved_handler):
        _call_saved_handler(signum, saved_handler)


def _stop_auth_refresh() -> None:
    """No-op hook until a background auth refresh thread exists."""
    return None


async def _stop_background_resources() -> None:
    """Closes background mode transports after detached tasks finish."""
    return None


def _running_loop_or_none() -> asyncio.AbstractEventLoop | None:
    """Returns the running event loop, or None outside an active loop."""
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


def _restore_saved_signals(
    saved: dict[signal.Signals, Any], installed: list[signal.Signals]
) -> None:
    """Restores each installed OS signal handler once (idempotent)."""
    pending = list(installed)
    installed.clear()
    for sig in pending:
        signal.signal(sig, saved[sig])


def _install_os_handlers(
    saved: dict[signal.Signals, Any], coordinator: ShutdownCoordinator
) -> list[signal.Signals]:
    """Installs OS signal handlers, ignoring non-main-thread ValueError."""
    installed: list[signal.Signals] = []
    try:
        for sig in _SHUTDOWN_SIGNALS:
            signal.signal(
                sig, lambda signum, _frame: coordinator.on_signal(signum)
            )
            installed.append(sig)
    except ValueError:
        _restore_saved_signals(saved, installed)
    return installed


def install_signal_handlers(
    open_calls: OpenCallRegistry,
    detached_tasks: DetachedTaskTracker,
    *,
    clock: Clock | None = None,
    budget: ShutdownBudget | None = None,
) -> SignalHandlerRegistration:
    """Installs saved SIGTERM/SIGINT drain handlers via `signal.signal`."""
    saved = {sig: signal.getsignal(sig) for sig in _SHUTDOWN_SIGNALS}
    deps = ShutdownDeps(
        open_calls=open_calls,
        detached_tasks=detached_tasks,
        on_draining=health_checker.set_draining,
        on_complete=lambda signum: _invoke_saved_signal_handler(
            signum, saved[signum]
        ),
        on_stop_auth_refresh=_stop_auth_refresh,
        on_stop_background=_stop_background_resources,
        clock=clock if clock is not None else SystemClock(),
        loop=_running_loop_or_none(),
    )
    coordinator = ShutdownCoordinator(deps, budget=budget)
    installed = _install_os_handlers(saved, coordinator)
    return SignalHandlerRegistration(
        coordinator=coordinator,
        restore=lambda: _restore_saved_signals(saved, installed),
    )


async def _reject_upgrade(websocket: WebSocket, reason: str) -> None:
    """Validates `reason`, logs `upgrade_rejected`, closes 1013 pre-accept."""
    if reason not in UPGRADE_REJECT_REASONS:
        raise ValueError(f"Unsupported upgrade rejection reason: {reason!r}")
    logger.warning(
        "WebSocket upgrade rejected before accept",
        extra={
            "log_type": "upgrade_rejected",
            "connectivity_mode": factory.DEFAULT_MODE,
            "reason": reason,
        },
    )
    await websocket.close(
        code=status.WS_1013_TRY_AGAIN_LATER,
        reason="Service Unavailable",
    )


def _validate_send_timeout(timeout_s: float) -> float:
    """Validates positive finite `timeout_s`; raises `ValueError`."""
    if not _is_finite_number(timeout_s) or timeout_s <= 0.0:
        raise ValueError("timeout_s must be a positive finite number.")
    return float(timeout_s)


class FastApiWebSocketAdapter:
    """
    Adapter wrapper to bridge FastAPI WebSocket instances with standard
    websockets Protocol interface used across the codebase.
    """

    def __init__(self, websocket: WebSocket):
        self._ws = websocket
        self._rate_limit = 50.0  # max 50 messages per second
        self._tokens = self._rate_limit
        self._last_token_update = None
        self._is_closing = False

    @property
    def client(self):
        return self._ws.client

    @property
    def state(self):
        if (
            self._ws.client_state == WebSocketState.CONNECTED
            and not self._is_closing
        ):
            return State.OPEN
        return State.CLOSED

    async def _wait_for_token(self):
        loop = asyncio.get_running_loop()
        now = loop.time()

        if self._last_token_update is None:
            self._last_token_update = now
            self._tokens -= 1.0
            return

        while True:
            elapsed = now - self._last_token_update
            self._tokens = min(
                self._rate_limit, self._tokens + (elapsed * self._rate_limit)
            )
            self._last_token_update = now

            if self._tokens >= 1.0:
                self._tokens -= 1.0
                return

            wait_time = (1.0 - self._tokens) / self._rate_limit
            await asyncio.sleep(max(0.01, wait_time))
            now = loop.time()

    async def _send_frame(self, data: str | bytes | bytearray) -> None:
        """Writes one text or binary frame; maps disconnects to ClosedOK."""
        try:
            if isinstance(data, str):
                await self._ws.send_text(data)
            elif isinstance(data, (bytes, bytearray)):
                await self._ws.send_bytes(bytes(data))
        except (RuntimeError, WebSocketDisconnect) as exc:
            close_frame = websockets.frames.Close(1001, "Runtime disconnect")
            raise websockets.exceptions.ConnectionClosedOK(
                close_frame, None
            ) from exc

    async def _send_unbounded(self, data: str | bytes | bytearray) -> None:
        """Checks open state, waits for token, and sends one WebSocket frame."""
        if (
            self._ws.client_state != WebSocketState.CONNECTED
            or self._is_closing
        ):
            close_frame = websockets.frames.Close(1001, "Connection closing")
            raise websockets.exceptions.ConnectionClosedOK(close_frame, None)
        await self._wait_for_token()
        await self._send_frame(data)

    async def send(
        self,
        data: str | bytes | bytearray,
        *,
        timeout_s: float | None = None,
    ) -> None:
        """Sends text or binary frame, optionally bounded by `timeout_s`."""
        if timeout_s is None:
            await self._send_unbounded(data)
            return
        bounded_s = _validate_send_timeout(timeout_s)
        try:
            async with asyncio.timeout(bounded_s):
                await self._send_unbounded(data)
        except TimeoutError:
            self._is_closing = True
            raise

    async def close(self, code=1000, reason=""):
        self._is_closing = True
        try:
            await self._ws.close(code=code, reason=reason)
        except RuntimeError:
            # Swallow 'Cannot call close once a close message has been sent'
            pass
        except Exception:  # pylint: disable=broad-exception-caught
            pass

    async def recv(self):
        msg = await self._ws.receive()
        if msg["type"] == "websocket.disconnect":
            code = msg.get("code", 1000)
            reason = msg.get("reason", "")
            close_frame = websockets.frames.Close(code, reason)
            if code in (1000, 1001):
                raise websockets.exceptions.ConnectionClosedOK(
                    close_frame, None
                )
            raise websockets.exceptions.ConnectionClosedError(close_frame, None)
        if "text" in msg and msg["text"] is not None:
            return msg["text"]
        if "bytes" in msg and msg["bytes"] is not None:
            return msg["bytes"]
        close_frame = websockets.frames.Close(1000, "Closed")
        raise websockets.exceptions.ConnectionClosedOK(close_frame, None)

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            return await self.recv()
        except websockets.exceptions.ConnectionClosedOK as exc:
            raise StopAsyncIteration from exc


async def _initialize_startup_adc(loop: asyncio.AbstractEventLoop) -> None:
    """Resolves ADC and project ID off the event loop at startup."""
    try:
        project_id = await loop.run_in_executor(
            None, auth_provider.initialize_adc
        )
    except Exception as exc:
        logger.error(
            "Failed to resolve Application Default Credentials at startup",
            exc_info=True,
            extra={
                "log_type": "config_error",
                "error_type": type(exc).__name__,
            },
        )
        raise
    logger.info(
        "Application Default Credentials resolved",
        extra={"log_type": "init", "project_id": project_id},
    )


def _init_instance_state(fastapi_app: FastAPI) -> SignalHandlerRegistration:
    """Attaches instance registries and installs shutdown signal handlers."""
    fastapi_app.state.open_calls = OpenCallRegistry()
    fastapi_app.state.detached_tasks = DetachedTaskTracker(
        cap=DEFAULT_DETACHED_TASK_CAP
    )
    signal_reg = install_signal_handlers(
        fastapi_app.state.open_calls, fastapi_app.state.detached_tasks
    )
    fastapi_app.state.shutdown_coordinator = signal_reg.coordinator
    return signal_reg


@contextlib.asynccontextmanager
async def lifespan(fastapi_app: FastAPI):
    """Initializes instance registries, signal handlers, and ADC on startup."""
    loop = asyncio.get_running_loop()
    signal_reg = _init_instance_state(fastapi_app)
    try:
        await _initialize_startup_adc(loop)
        logger.info("FastAPI application started", extra={"log_type": "init"})
        yield
    finally:
        signal_reg.restore()
        logger.info(
            "FastAPI application shutting down",
            extra={"log_type": "shutdown"},
        )


app = FastAPI(title="CES Genesys Adapter", version="2.0.0", lifespan=lifespan)


# 1. Active SRE Golden Signals Health Probe Endpoints
@app.get("/health/liveness")
async def liveness_check():
    is_healthy, stats = await health_checker.evaluate_liveness()
    if not is_healthy:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"status": "unhealthy", "metrics": stats},
        )
    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content={"status": "ok", "metrics": stats},
    )


@app.get("/health/readiness")
async def readiness_check():
    is_healthy, stats = await health_checker.evaluate_readiness()
    if not is_healthy:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"status": "unhealthy", "metrics": stats},
        )
    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content={"status": "ok", "metrics": stats},
    )


async def _serve_accepted_websocket(websocket: WebSocket) -> None:
    """Validates lifespan state, accepts WebSocket, and runs `GenesysWS`."""
    deps = GenesysDeps(
        detached_tasks=websocket.app.state.detached_tasks,
        open_calls=websocket.app.state.open_calls,
        is_draining=lambda: health_checker.is_draining,
    )
    await websocket.accept()
    adapted_ws = FastApiWebSocketAdapter(websocket)
    adapter_session_id = str(uuid.uuid4())
    logger.info(
        "New WebSocket connection accepted via FastAPI",
        extra={
            "log_type": "connection_start",
            "remote_address": str(websocket.client),
            "adapter_session_id": adapter_session_id,
        },
    )
    genesys_ws = GenesysWS(
        adapted_ws, adapter_session_id=adapter_session_id, deps=deps
    )
    await genesys_ws.handle_connection()


@app.websocket("/{path:path}")
async def websocket_endpoint(websocket: WebSocket):

    # Validation 1: Check Container Draining / Auth Health -> WS 1013
    if health_checker.is_draining:
        await _reject_upgrade(websocket, "container_draining")
        return
    if not await health_checker.check_auth_health():
        await _reject_upgrade(websocket, "auth_health_failed")
        return

    # Validation 2: Verify Request Signatures / API Key -> 401 / WS 1008
    if not auth_provider.verify_fastapi_request(websocket):
        logger.warning(
            "WebSocket connection rejected: invalid API key or signature.",
            extra={"log_type": "auth_error"},
        )
        await websocket.close(
            code=status.WS_1008_POLICY_VIOLATION,
            reason="Unauthorized",
        )
        return

    await _serve_accepted_websocket(websocket)


def main():
    if not settings.genesys_api_key:
        logger.error(
            "GENESYS_API_KEY environment variable not set.",
            extra={"log_type": "config_error"},
        )
        sys.exit(1)

    if not settings.genesys_client_secret:
        logger.error(
            "GENESYS_CLIENT_SECRET environment variable not set. "
            "This is required for signature verification.",
            extra={"log_type": "config_error"},
        )
        sys.exit(1)

    port = settings.port
    logger.info(
        "Starting FastAPI server with Uvicorn",
        extra={"log_type": "init", "port": port},
    )
    uvicorn.run(
        "src.main:app",
        host="0.0.0.0",
        port=port,
        log_level="info",
        timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_TIMEOUT_S,
    )


if __name__ == "__main__":
    main()
