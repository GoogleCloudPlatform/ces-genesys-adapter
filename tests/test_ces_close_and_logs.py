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
import time
from typing import Any

import pytest
import websockets

from src.backends import base
from src.backends import ces_websocket
from tests.fakes import ces_server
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
