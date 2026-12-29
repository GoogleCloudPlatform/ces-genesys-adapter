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

"""Virtual-clock, telemetry-capture, and fake-hook contract tests."""

import asyncio
import io
import json
import logging

import pytest
import pytest_asyncio
import websockets

from src import health
from tests.fakes.ces_server import FakeCesServer
from tests.fakes.clock import FakeClock
from tests.fakes.genesys_peer import FakeGenesysSocket
from tests.fakes.telemetry import LogCapture

_ASYNC_TIMEOUT_S = 5.0
_PONG = '{"version":"2","type":"pong","seq":1,"id":"s","clientseq":1}'
_OPENED = _PONG.replace('"pong"', '"opened","parameters":{"media":[]}')
_BAD_ERR = (
    '{"type":"data","seq":3,"payload":{"type":"errorReport",'
    '"payload":{"errorType":"E","errorMessage":"m","source":"x"}}}'
)


@pytest_asyncio.fixture(name="clock")
async def _clock():
    clk = FakeClock()
    yield clk
    clk.cancel_pending()


@pytest.fixture(name="checker")
def _checker():
    hc = health.HealthChecker()
    hc.record_ces_event(latency_ms=12.0, is_error=False)
    return hc


@pytest.fixture(name="peer")
def _peer():
    sock = FakeGenesysSocket()
    sock.push({"version": "2", "type": "open", "seq": 1})
    return sock


@pytest_asyncio.fixture(name="srv")
async def _srv():
    async with FakeCesServer(lambda _, ces: ces.closed.wait()) as server:
        yield server


@pytest.fixture(name="cap")
def _cap():
    lc = LogCapture("src.order_test", sink=io.StringIO()).attach()
    for step in ("step_a", "step_b"):
        logging.getLogger("src.order_test").info(step, extra={"log_type": step})
    yield lc
    lc.detach()


@pytest.mark.asyncio
async def test_fake_clock_advances_timers_without_affecting_health_wall_time(
    clock, checker
):
    """Virtual timer wakes at exact advance while health uses wall time."""
    due, later = (
        asyncio.create_task(clock.sleep(120.0)),
        asyncio.create_task(clock.sleep(120.001)),
    )
    await asyncio.wait_for(clock.advance(120.0), _ASYNC_TIMEOUT_S)
    assert due.done()
    assert not later.done()
    assert checker.ces_metrics.get_stats()["sample_count"] == 1


@pytest.mark.asyncio
async def test_peer_inbound_fault_fires_after_real_frame(peer):
    """Inbound duplicate_open fires after seq-1 open and rejects bad mode."""
    peer.arm_fault("duplicate_open")
    frames = [await anext(peer), await anext(peer)]
    assert json.loads(frames[0])["seq"] == 1
    assert json.loads(frames[1])["seq"] == 2
    pytest.raises(ValueError, peer.arm_fault, "duplicate_open", "before_effect")


@pytest.mark.asyncio
async def test_peer_outbound_fault_gate_and_after_effect_order(peer):
    """drop_during_open skips pong and records opened first on after_effect."""
    peer.arm_fault("drop_during_open", "after_effect")
    await peer.send(_PONG)
    with pytest.raises(websockets.exceptions.ConnectionClosedError):
        await peer.send(_OPENED)
    assert len(peer.messages("opened")) == 1
    assert peer.unfired_fault_count == 0


@pytest.mark.asyncio
async def test_peer_wire_violation_recorded_when_caught(peer):
    """Outbound wire violations persist on socket even if caller catches."""
    with pytest.raises(AssertionError):
        await peer.send(_BAD_ERR)
    assert len(peer.violations) == 1
    pytest.raises(AssertionError, peer.assert_no_violations)


@pytest.mark.asyncio
async def test_ces_server_http_429_and_bad_mode_rejected(srv):
    """Handshake fault rejects with 429 and unsupported modes fail on arm."""
    srv.arm_fault("http_429")
    with pytest.raises(websockets.exceptions.InvalidStatus):
        await websockets.connect(srv.base_url)
    assert srv.rejected == 1
    srv.assert_all_faults_fired()
    pytest.raises(ValueError, srv.arm_fault, "http_429", "after_effect")


def test_log_capture_verify_events_enforces_order(cap):
    """verify_events fails when expected log_types arrive out of order."""
    cap.verify_events(["step_a", "step_b"])
    pytest.raises(AssertionError, cap.verify_events, ["step_b", "step_a"])
    assert cap.dump_count == 1
