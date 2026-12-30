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
from websockets import frames as ws_frames
from websockets import protocol as ws_protocol

from src import call_session
from src import detached_tasks
from src import genesys_ws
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

    async def send(self, data: str | bytes) -> None:
        del data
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
