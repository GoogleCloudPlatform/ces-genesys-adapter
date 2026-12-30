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

# pylint: disable=protected-access

import asyncio
import contextlib
import io
import json
import logging
import re

import pytest
import pytest_asyncio
import websockets

from src import health
from tests.fakes.ces_server import FakeCesServer
from tests.fakes.clock import FakeClock
from tests.fakes.genesys_peer import FakeGenesysSocket
from tests.fakes.harness import AdapterTestHarness
from tests.fakes.harness import ANY
from tests.fakes.harness import HarnessConfig
from tests.fakes.harness import open_frame
from tests.fakes.harness import StepContract
from tests.fakes.harness import verify_contract_terms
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


@pytest.fixture(name="sink")
def _sink():
    return io.StringIO()


@pytest_asyncio.fixture(name="harness")
async def _harness(sink):
    async with AdapterTestHarness.ces_default().with_log_sink(sink) as h:
        yield h


@pytest.mark.asyncio
async def test_unfired_armed_fault_fails_teardown(sink):
    """Armed fake fault never triggered raises teardown failure."""
    h = (
        AdapterTestHarness.ces_default()
        .with_log_sink(sink)
        .with_fault("ces", "http_429")
    )
    with pytest.raises(AssertionError, match="Unfired CES server faults"):
        async with h:
            h.verify_step(StepContract(unfired_faults=1))


@pytest.mark.asyncio
async def test_log_capture_silent_on_pass(harness, sink):
    """Clean verify_events emits zero dump output."""
    logging.getLogger("src.probe").debug(
        "p", extra={"log_type": "probe_ok", "detail": "kv_visible"}
    )
    harness.verify_events(["probe_ok"])
    assert harness.logs.dump_count == 0
    assert sink.getvalue() == ""


@pytest.mark.asyncio
async def test_log_capture_dumps_once_on_failure(sink):
    """Failed verify_events dumps ordered events and DEBUG KVs once."""
    async with AdapterTestHarness.ces_default().with_log_sink(sink) as h:
        logging.getLogger("src.probe").debug(
            "p", extra={"log_type": "probe_ok", "detail": "kv_visible"}
        )
        pytest.raises(AssertionError, h.verify_events, ["probe_ok", "missing"])
    assert h.logs.dump_count == 1
    assert re.search(
        r"\[0\] \+\d+ms .* DEBUG probe_ok: .*kv_visible", sink.getvalue()
    )


def test_harness_lifecycle_guards_reject_misordered_calls(harness, sink):
    """verify_* fails before enter; arrange modifiers fail after enter."""
    unentered = AdapterTestHarness.ces_default()
    assert pytest.raises(RuntimeError, unentered.verify_events, ["any"])
    assert pytest.raises(RuntimeError, harness.with_log_sink, sink)


def test_step_contract_enforces_none_absent_and_binds_to_expected_event(
    harness,
):
    """None requires absent field on matching event; ANY skips value."""
    logging.getLogger("src.p").info(
        "a", extra={"log_type": "other", "detail": "x"}
    )
    logging.getLogger("src.p").info(
        "b", extra={"log_type": "target", "detail": "y"}
    )
    pytest.raises(
        AssertionError,
        harness.verify_step,
        StepContract(
            expected_log_types=("target",), expected_fields={"detail": None}
        ),
    )
    pytest.raises(
        AssertionError,
        harness.verify_step,
        StepContract(
            expected_log_types=("target",), expected_fields={"detail": "x"}
        ),
    )
    harness.verify_step(
        StepContract(
            expected_log_types=("target",), expected_fields={"detail": ANY}
        )
    )


@pytest.mark.asyncio
async def test_harness_fails_on_swallowed_wire_violation(sink):
    """Caught outbound wire violation still fails harness teardown."""
    with pytest.raises(AssertionError, match="Wire violations"):
        async with AdapterTestHarness.ces_default().with_log_sink(sink) as h:
            with contextlib.suppress(AssertionError):
                await h.genesys.send(_BAD_ERR)


async def _exercise_stall_config(sink: io.StringIO) -> dict[str, object]:
    cfg = HarnessConfig(connect_fault="stall_config", log_sink=sink)
    async with AdapterTestHarness.ces_default(cfg) as h:
        async with h.ces_server:
            ws = await h.ces_connect(h.ces_server.base_url)
            send_task = asyncio.create_task(ws.send('{"config":{}}'))
            await asyncio.wait_for(h.config_stalled.wait(), _ASYNC_TIMEOUT_S)
            still_stalled = not send_task.done()
            ws.transport.abort()
            send_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await send_task
            return dict(
                stalled=still_stalled,
                aborts=h.ces_aborts,
                before_closed=h.aborted_before_closed,
            )


async def _exercise_close_first_socket(sink: io.StringIO) -> dict[str, object]:
    h = AdapterTestHarness.ces_default(
        HarnessConfig(log_sink=sink)
    ).close_first_socket(1011, "RESOURCE_EXHAUSTED", when="config")
    async with h:
        async with h.ces_server:
            ws = await h.ces_connect(h.ces_server.base_url)
            await ws.send('{"config":{}}')
            with pytest.raises(
                websockets.exceptions.ConnectionClosedError
            ) as e:
                await ws.send('{"realtimeInput":{}}')
            rcvd = e.value.rcvd
            return dict(
                code=rcvd.code if rcvd else None,
                reason=rcvd.reason if rcvd else None,
            )


async def _exercise_tracker_full(sink: io.StringIO) -> dict[str, object]:
    h = AdapterTestHarness.ces_default(
        HarnessConfig(log_sink=sink)
    ).with_tracker_full(cap=3)
    async with h:
        extra = h.clock.sleep(0)
        accepted = h.tracker.try_submit(extra, name="hangup_finish")
        active = h.tracker.active_count
        closed = extra.cr_frame is None
    return dict(
        active=active,
        extra_accepted=accepted,
        coro_closed=closed,
        after_exit=h.tracker.active_count,
    )


async def _exercise_slow_ces_close(sink: io.StringIO) -> dict[str, object]:
    h = AdapterTestHarness.ces_default(
        HarnessConfig(log_sink=sink)
    ).with_slow_ces_close()
    async with h:
        async with h.ces_server:
            ws = await h.ces_connect(h.ces_server.base_url)
            close_task = asyncio.create_task(ws.close())
            await h.wait_until(h.ces_close_started.is_set)
            for _ in range(50):
                await h.clock.sleep(0)
            blocked = not close_task.done()
            h.release_ces_close()
            await h.wait_until(close_task.done)
            return dict(blocked=blocked, done=close_task.done())


async def _exercise_send_order_tap(sink: io.StringIO) -> list[str]:
    h = AdapterTestHarness.ces_default(
        HarnessConfig(log_sink=sink)
    ).with_send_order_tap()
    async with h:
        async with h.ces_server:
            ws = await h.ces_connect(h.ces_server.base_url)
            await h.genesys.send(_OPENED)
            await ws.send('{"clientHalfClose":{}}')
            await ws.close()
            return list(h.send_order)


async def _exercise_slow_genesys_send(sink: io.StringIO) -> dict[str, object]:
    h = AdapterTestHarness.ces_default(
        HarnessConfig(log_sink=sink)
    ).with_slow_genesys_send("opened")
    async with h:
        send_task = asyncio.create_task(h.genesys.send(_OPENED))
        await h.wait_until(h.genesys_send_paused.is_set)
        done_while_paused = send_task.done()
        sent_before = len(h.genesys.messages("opened"))
        h.release_genesys_send()
        await h.wait_until(send_task.done)
        return dict(
            done_while_paused=done_while_paused,
            sent_before=sent_before,
            sent_after=len(h.genesys.messages("opened")),
        )


async def _exercise_connect_statuses(sink: io.StringIO) -> dict[str, object]:
    h = AdapterTestHarness.ces_default(
        HarnessConfig(log_sink=sink)
    ).with_connect_statuses(403)
    async with h:
        async with h.ces_server:
            with pytest.raises(websockets.exceptions.InvalidStatus) as exc:
                await h.ces_connect(h.ces_server.base_url)
            ws = await h.ces_connect(h.ces_server.base_url)
            await ws.close()
            return dict(
                status=exc.value.response.status_code, calls=h.connect_calls
            )


@pytest.mark.asyncio
async def test_preset_stall_config_blocks_config_and_tracks_abort(sink):
    """stall_config blocks the config send and records pre-closed abort."""
    actual = await _exercise_stall_config(sink)
    verify_contract_terms(
        actual, expected=dict(stalled=True, aborts=1, before_closed=True)
    )


@pytest.mark.asyncio
async def test_preset_close_first_socket_delivers_real_server_close(sink):
    """close_first_socket closes socket 0 on config with real code/reason."""
    actual = await _exercise_close_first_socket(sink)
    verify_contract_terms(
        actual, expected=dict(code=1011, reason="RESOURCE_EXHAUSTED")
    )


@pytest.mark.asyncio
async def test_preset_with_tracker_full_fills_cap_and_drains_on_exit(sink):
    """with_tracker_full fills cap slots, rejects overflow, drains cleanly."""
    actual = await _exercise_tracker_full(sink)
    verify_contract_terms(
        actual,
        expected=dict(
            active=3, extra_accepted=False, coro_closed=True, after_exit=0
        ),
    )


@pytest.mark.asyncio
async def test_preset_with_slow_ces_close_gates_close_until_released(sink):
    """with_slow_ces_close holds ws.close until release_ces_close runs."""
    actual = await _exercise_slow_ces_close(sink)
    verify_contract_terms(actual, expected=dict(blocked=True, done=True))


@pytest.mark.asyncio
async def test_preset_with_send_order_tap_records_cross_leaf_order(sink):
    """with_send_order_tap records Genesys frames and CES close in order."""
    order = await _exercise_send_order_tap(sink)
    verify_contract_terms(
        dict(order=order),
        expected=dict(order=["genesys:opened", "ces:half_close", "ces:close"]),
    )


@pytest.mark.asyncio
async def test_preset_with_slow_genesys_send_pauses_frame_until_released(sink):
    """with_slow_genesys_send pauses matching frame until released."""
    actual = await _exercise_slow_genesys_send(sink)
    want = dict(done_while_paused=False, sent_before=0, sent_after=1)
    verify_contract_terms(actual, expected=want)


@pytest.mark.asyncio
async def test_preset_with_connect_statuses_rejects_then_connects(sink):
    """with_connect_statuses raises InvalidStatus then connects normally."""
    actual = await _exercise_connect_statuses(sink)
    verify_contract_terms(actual, expected=dict(status=403, calls=2))


async def _run_agent_end_mutant(sink: io.StringIO, *, mutant: str):
    async with AdapterTestHarness.ces_default().with_log_sink(sink) as h:
        gws = await h.start_v2()
        await h.exchange(open_frame(), until="opened")
        call = gws.call
        ces = h.ces_server.connections[0]
        if mutant == "drop_disc":

            async def noop_disc(output_vars):
                del output_vars
                return None

            call._send_completed_disconnect = noop_disc
        elif mutant == "dup_disc":
            orig_disc = call._send_completed_disconnect

            async def dup_disc(ov):
                await orig_disc(ov)
                gws.disconnect_initiated = False
                await orig_disc(ov)

            call._send_completed_disconnect = dup_disc
        elif mutant == "drop_end":
            call._log_call_end = lambda _r, _m: None
        await ces.send({"endSession": {}})
        await asyncio.wait_for(ces.closed.wait(), 2.0)
        await h.wait_until(lambda: call.state.value == "closed")
        contract = StepContract(disconnects=1, expected_log_types=("call_end",))
        err = None
        try:
            h.verify_step(contract)
        except AssertionError as exc:
            err = str(exc)
        return err, h.logs.dump_count


@pytest.mark.asyncio
async def test_dropped_disconnect_fails_step_contract(sink):
    """Mutated handler skipping disconnect fails contract and dumps once."""
    err, dumps = await _run_agent_end_mutant(sink, mutant="drop_disc")
    assert "disconnects=0, want 1" in (err or "")
    assert dumps == 1
    assert "DEBUG " in sink.getvalue()


@pytest.mark.asyncio
async def test_duplicate_disconnect_fails_step_contract(sink):
    """Mutated handler sending two disconnects fails disconnects=1."""
    err, dumps = await _run_agent_end_mutant(sink, mutant="dup_disc")
    assert "disconnects=2, want 1" in (err or "")
    assert dumps == 1


@pytest.mark.asyncio
async def test_missing_call_end_milestone_fails_step_contract(sink):
    """Mutated session omitting call_end fails expected_log_types check."""
    err, dumps = await _run_agent_end_mutant(sink, mutant="drop_end")
    assert "logs ['call_end'] not in " in (err or "")
    assert dumps == 1


@pytest.mark.asyncio
async def test_start_concurrent_call_requires_start_v2_first(sink):
    """start_concurrent_call fails loudly if called before start_v2."""
    async with AdapterTestHarness.ces_default(
        HarnessConfig(log_sink=sink)
    ) as h:
        with pytest.raises(RuntimeError, match="start_v2"):
            await h.start_concurrent_call("peer-1")
