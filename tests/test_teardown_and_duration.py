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

"""Contract tests for hangup teardown, setup cancellation, and caps."""

import asyncio
from typing import Any

import pytest
import websockets
from websockets import frames as ws_frames

from src import call_session
from src import pacer
from src import settings
from src.backends import base
from src.backends import ces_websocket
from tests.fakes import harness


def _drop_err(code: int) -> websockets.exceptions.ConnectionClosed:
    if code == 1006:
        return websockets.exceptions.ConnectionClosedError(None, None)
    rcvd = None if code == 1005 else ws_frames.Close(code, "")
    return websockets.exceptions.ConnectionClosedOK(rcvd, None)


def _has_disc_event(msgs: list[dict[str, Any]]) -> bool:
    want = settings.settings.disconnect_event_name
    return any(
        m.get("realtimeInput", {}).get("event", {}).get("event") == want
        for m in msgs
    )


async def _open_call(h: harness.AdapterTestHarness):
    gws = await h.start_v2()
    await h.exchange(harness.open_frame(), until="opened")
    return gws, h.ces_server.connections[0]


async def _wait_end(h: harness.AdapterTestHarness) -> None:
    await h.wait_until(
        lambda: any(e.log_type == "call_end" for e in h.logs.events)
    )


async def _run_genesys_drop(*, code: int, monkeypatch):
    monkeypatch.setattr(pacer, "SEND_INTERVAL_S", 0.0)
    async with harness.AdapterTestHarness.ces_default() as h:
        gws, ces = await _open_call(h)
        gws.call.pacer.enqueue(b"\x7f" * 8000)
        await h.wait_until(lambda: h.genesys.audio_bytes() > 0)
        before = h.genesys.audio_bytes()
        h.genesys.drop(_drop_err(code))
        await _wait_end(h)
        await ces.wait_for(lambda m: "clientHalfClose" in m)
        await ces.connection.close(1000, "")
        await h.wait_until(ces.closed.is_set)
        await h.clock.sleep(0)
        out = {
            **h.call_outcome(),
            "event": _has_disc_event(ces.received),
            "half_close": any("clientHalfClose" in m for m in ces.received),
            "audio_before_nonzero": before > 0,
            "audio_after": h.genesys.audio_bytes() - before,
            "queued_after": gws.call.pacer.queued_bytes,
            "pacer_running": gws.call.pacer.is_running,
        }
        return out, h.logs


async def _run_close_during_opening():
    cfg = harness.HarnessConfig(connect_fault="stall_config")
    async with harness.AdapterTestHarness.ces_default(cfg) as h:
        await h.start_v2()
        h.genesys.push(harness.open_frame())
        await h.wait_until(h.config_stalled.is_set)
        await h.exchange(harness.close_frame(), until="closed")
        await _wait_end(h)
        await h.clock.sleep(0)
        out = {
            **h.call_outcome(),
            "aborts": h.ces_aborts,
            "aborted_before_closed": h.aborted_before_closed,
        }
        return out, h.logs


async def _run_drop_during_opening():
    cfg = harness.HarnessConfig(connect_fault="stall_config")
    async with harness.AdapterTestHarness.ces_default(cfg) as h:
        await h.start_v2()
        h.genesys.push(harness.open_frame())
        await h.wait_until(h.config_stalled.is_set)
        h.genesys.drop(_drop_err(1006))
        await _wait_end(h)
        await h.clock.sleep(0)
        out = {**h.call_outcome(), "aborts": h.ces_aborts}
        return out, h.logs


async def _run_tracker_full():
    h = harness.AdapterTestHarness.ces_default().with_tracker_full(cap=200)
    async with h:
        _, ces = await _open_call(h)
        await h.exchange(harness.close_frame(), until="closed")
        await h.wait_until(ces.closed.is_set)
        await _wait_end(h)
        drops = [
            e.record.get("cap")
            for e in h.logs.events
            if e.log_type == "detached_task_dropped"
        ]
        out = {
            **h.call_outcome(),
            "drops": drops,
            "half_close": any("clientHalfClose" in m for m in ces.received),
        }
        return out, h.logs


async def _run_hangup_half_close_drain():
    async with harness.AdapterTestHarness.ces_default() as h:
        _, ces = await _open_call(h)
        timers_before = h.clock.pending_timers
        await ces.send({"sessionOutput": {}})
        await h.wait_until(lambda: h.clock.pending_timers < timers_before)
        h.genesys.push(harness.close_frame())
        await ces.wait_for(lambda m: "clientHalfClose" in m)
        await h.wait_until(lambda: h.clock.pending_timers >= 2)
        await h.clock.advance(4.9)
        open_at_49 = not ces.closed.is_set()
        await h.clock.advance(0.1)
        await h.wait_until(ces.closed.is_set)
        out = {
            "half_close": any("clientHalfClose" in m for m in ces.received),
            "open_at_49": open_at_49,
            "closed": ces.closed.is_set(),
        }
        return out, h.logs


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [1006, 1000, 1001, 1005])
async def test_genesys_drop_sends_disconnect_event_finishes_no_closed(
    code, monkeypatch
):
    """Socket drop stops audio, sends event+finish, and omits closed frame."""
    out, logs = await _run_genesys_drop(code=code, monkeypatch=monkeypatch)
    logs.verify_events(["call_end"])
    harness.verify_log_absent(logs, text="genesys_send_closed")
    want = dict(
        closed=0,
        disc_reason=None,
        disc_info=None,
        disc_vars=None,
        end_cause="genesys_drop",
        end_code=None,
        end_sys_error=None,
        event=True,
        half_close=True,
        audio_before_nonzero=True,
        audio_after=0,
        queued_after=0,
        pacer_running=False,
    )
    harness.verify_contract_terms(out, expected=want, logs=logs)


@pytest.mark.asyncio
async def test_genesys_close_during_opening_cancels_setup_before_abort():
    """Close during setup cancels setup task and aborts before closed."""
    out, logs = await _run_close_during_opening()
    logs.verify_events(["call_end"])
    want = dict(
        opened=0,
        closed=1,
        end_cause="caller_close",
        end_code=None,
        end_sys_error=None,
        aborts=1,
        aborted_before_closed=True,
        warnings=0,
    )
    harness.verify_contract_terms(out, expected=want, logs=logs)


@pytest.mark.asyncio
async def test_genesys_drop_during_opening_cancels_setup_before_abort():
    """Drop during setup cancels setup task and aborts without closed frame."""
    out, logs = await _run_drop_during_opening()
    logs.verify_events(["call_end"])
    harness.verify_log_absent(logs, text="genesys_send_closed")
    want = dict(
        opened=0,
        closed=0,
        end_cause="genesys_drop",
        end_code=None,
        end_sys_error=None,
        aborts=1,
        warnings=1,
    )
    harness.verify_contract_terms(out, expected=want, logs=logs)


@pytest.mark.asyncio
async def test_detached_tracker_full_falls_back_to_abort_with_one_warning():
    """Full detached task tracker aborts immediately with one cap=200 warn."""
    out, logs = await _run_tracker_full()
    logs.verify_events(["call_end", "detached_task_dropped"])
    want = dict(
        closed=1,
        end_cause="caller_close",
        end_code=None,
        end_sys_error=None,
        drops=[200],
        warnings=1,
        half_close=False,
    )
    harness.verify_contract_terms(out, expected=want, logs=logs)


@pytest.mark.asyncio
async def test_finish_sends_half_close_and_drains_on_hangup():
    """Hangup sends clientHalfClose, stays open at 4.9 s, closes at 5.0 s."""
    out, logs = await _run_hangup_half_close_drain()
    want = dict(half_close=True, open_at_49=True, closed=True)
    harness.verify_contract_terms(out, expected=want, logs=logs)


async def _run_hangup_cancel_during_closed_send():
    h = harness.AdapterTestHarness.ces_default().with_slow_genesys_send(
        "closed"
    )
    async with h:
        gws, ces = await _open_call(h)
        h.genesys.push(harness.close_frame())
        await h.wait_until(h.genesys_send_paused.is_set)
        try:
            await h.cancel_connection()
            if gws.call.state is call_session.CallState.CLOSED:
                await h.wait_until(
                    lambda: any("clientHalfClose" in m for m in ces.received)
                )
                await ces.connection.close(1000, "")
                await h.wait_until(ces.closed.is_set)
        finally:
            h.release_genesys_send()
        out = {
            **h.call_outcome(),
            "state": gws.call.state.value,
            "open_calls": h.open_calls.count,
            "unregisters": h.open_calls.unregisters,
            "event": _has_disc_event(ces.received),
            "half_close": any("clientHalfClose" in m for m in ces.received),
            "ces_closed": ces.closed.is_set(),
        }
        return out, h.logs


@pytest.mark.asyncio
async def test_hangup_cancel_during_closed_send_closes_and_tears_down():
    """Cancel while closed send is held still closes and finishes backend."""
    out, logs = await _run_hangup_cancel_during_closed_send()
    logs.verify_events(["call_end"])
    want = dict(
        state="closed",
        end_n=1,
        end_cause="caller_close",
        open_calls=0,
        unregisters=1,
        event=True,
        half_close=True,
        ces_closed=True,
    )
    harness.verify_contract_terms(out, expected=want, logs=logs)


async def _run_hangup_send_event_fault(monkeypatch):
    async def fail_event(backend, name: str) -> None:
        del backend, name
        raise OSError("secret-event-error")

    monkeypatch.setattr(
        ces_websocket.CesWebSocketBackend, "send_event", fail_event
    )
    async with harness.AdapterTestHarness.ces_default() as h:
        _, ces = await _open_call(h)
        await h.exchange(harness.close_frame(), until="closed")
        await _wait_end(h)
        await h.wait_until(
            lambda: any(
                e.log_type == "detached_task_error" for e in h.logs.events
            )
        )
        await h.wait_until(
            lambda: any("clientHalfClose" in m for m in ces.received)
        )
        await ces.connection.close(1000, "")
        await h.wait_until(ces.closed.is_set)
        err_ev = next(
            e for e in h.logs.events if e.log_type == "detached_task_error"
        )
        out = {
            **h.call_outcome(),
            "task_name": err_ev.record.get("task_name"),
            "exc_type": err_ev.record.get("exc_type"),
            "err_level": err_ev.level,
            "half_close": any("clientHalfClose" in m for m in ces.received),
            "ces_closed": ces.closed.is_set(),
        }
        return out, h.logs


@pytest.mark.asyncio
async def test_hangup_send_event_fault_logs_exc_type_and_still_finishes(
    monkeypatch,
):
    """Hangup send_event fault logs detached_task_error and still finishes.

    Patches `send_event` because real CES suppresses errors; this guards
    any backend implementation that breaks the never-raises contract.
    """
    out, logs = await _run_hangup_send_event_fault(monkeypatch)
    logs.verify_events(["call_end", "detached_task_error"])
    harness.verify_log_absent(logs, text="secret-event-error")
    want = dict(
        closed=1,
        end_cause="caller_close",
        task_name="hangup_finish",
        exc_type="OSError",
        err_level="ERROR",
        half_close=True,
        ces_closed=True,
    )
    harness.verify_contract_terms(out, expected=want, logs=logs)


async def _run_disconnect_before_ces_close():
    h = (
        harness.AdapterTestHarness.ces_default()
        .with_slow_ces_close()
        .with_send_order_tap()
    )
    async with h:
        _, ces = await _open_call(h)
        await ces.send({"endSession": {"metadata": {"params": {"k": "v"}}}})
        await asyncio.wait_for(h.ces_close_started.wait(), 2.0)
        disc_before_close = (
            bool(h.genesys.messages("disconnect")) and not ces.closed.is_set()
        )
        h.release_ces_close()
        await asyncio.wait_for(ces.closed.wait(), 2.0)
        await _wait_end(h)
        order = [
            ev
            for ev in h.send_order
            if ev in ("genesys:disconnect", "ces:close")
        ]
        return {
            **h.call_outcome(),
            "order": order,
            "disc_before_close": disc_before_close,
        }, h.logs


async def _start_agent_end_drain(h: harness.AdapterTestHarness):
    gws, ces = await _open_call(h)
    await ces.send_audio(8000)
    await h.wait_until(
        lambda: gws.call.pacer.queued_bytes > 0
        or gws.call.pacer.queued_chunks > 0
    )
    queued_before = (
        gws.call.pacer.queued_bytes > 0 or gws.call.pacer.queued_chunks > 0
    )
    await ces.send({"endSession": {}})
    await h.wait_until(lambda: gws.call.state is call_session.CallState.ENDING)
    return gws, ces, queued_before


async def _finish_drain_halt(h, gws, ces, queued_before: bool):
    await _wait_end(h)
    await h.wait_until(ces.closed.is_set)
    h.genesys.end()
    await h.wait_until(lambda: h.clock.pending_timers == 0)
    end_rec = next(e.record for e in h.logs.events if e.log_type == "call_end")
    return {
        **h.call_outcome(),
        "end_kind": end_rec.get("end_kind"),
        "disc_event": _has_disc_event(ces.received),
        "queued_before_halt": queued_before,
        "audio_cut_short": h.genesys.audio_bytes() < 8000,
        "queued_after_halt": gws.call.pacer.queued_bytes,
        "timers": h.clock.pending_timers,
    }, h.logs


async def _run_close_during_agent_end_drain():
    async with harness.AdapterTestHarness.ces_default() as h:
        gws, ces, queued_before = await _start_agent_end_drain(h)
        h.genesys.push(harness.close_frame())
        return await _finish_drain_halt(h, gws, ces, queued_before)


async def _run_drop_during_agent_end_drain():
    async with harness.AdapterTestHarness.ces_default() as h:
        gws, ces, queued_before = await _start_agent_end_drain(h)
        h.genesys.drop(_drop_err(1006))
        return await _finish_drain_halt(h, gws, ces, queued_before)


@pytest.mark.asyncio
async def test_agent_end_sends_disconnect_before_backend_close_handshake():
    """Slow CES close handshake does not delay completed disconnect."""
    out, logs = await _run_disconnect_before_ces_close()
    logs.verify_events(["call_end"])
    want = dict(
        disc_reason="completed",
        disc_info=None,
        disc_vars={"k": "v"},
        end_cause="agent_end",
        end_code=None,
        end_sys_error=None,
        order=["genesys:disconnect", "ces:close"],
        disc_before_close=True,
    )
    harness.verify_contract_terms(out, expected=want, logs=logs)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("runner", "closed"),
    [
        (_run_close_during_agent_end_drain, 1),
        (_run_drop_during_agent_end_drain, 0),
    ],
)
async def test_genesys_close_during_agent_end_drain_keeps_agent_end(
    runner, closed
):
    """Caller close or drop during agent-end drain keeps agent_end cause."""
    out, logs = await runner()
    logs.verify_events(["call_end"])
    want = dict(
        closed=closed,
        disc_reason=None,
        disc_info=None,
        disc_vars=None,
        end_cause="agent_end",
        end_code=None,
        end_sys_error=None,
        end_kind="end",
        disc_event=False,
        queued_before_halt=True,
        audio_cut_short=True,
        queued_after_halt=0,
        timers=0,
    )
    harness.verify_contract_terms(out, expected=want, logs=logs)


async def _run_agent_end_tracker_full():
    h = harness.AdapterTestHarness.ces_default().with_tracker_full(cap=200)
    async with h:
        _, ces = await _open_call(h)
        await ces.send({"endSession": {}})
        await asyncio.wait_for(ces.closed.wait(), 2.0)
        await _wait_end(h)
        drops = [
            e.record.get("cap")
            for e in h.logs.events
            if e.log_type == "detached_task_dropped"
        ]
        out = {
            **h.call_outcome(),
            "drops": drops,
            "aborts": h.ces_aborts,
            "half_close": any("clientHalfClose" in m for m in ces.received),
        }
        return out, h.logs


async def _run_agent_end_fast_finish():
    async with harness.AdapterTestHarness.ces_default() as h:
        _, ces = await _open_call(h)
        t0 = h.clock.now()
        await ces.send({"endSession": {}})
        await asyncio.wait_for(ces.closed.wait(), 2.0)
        await _wait_end(h)
        out = {
            **h.call_outcome(),
            "half_close": any("clientHalfClose" in m for m in ces.received),
            "elapsed": h.clock.now() - t0,
            "ces_closed": ces.closed.is_set(),
        }
        return out, h.logs


@pytest.mark.asyncio
async def test_agent_end_with_full_detached_task_tracker_falls_back_to_abort():
    """Agent end at detached-task cap falls back to abort with one warning."""
    out, logs = await _run_agent_end_tracker_full()
    logs.verify_events(["call_end", "detached_task_dropped"])
    want = dict(
        disc_reason="completed",
        end_cause="agent_end",
        end_code=None,
        end_sys_error=None,
        drops=[200],
        warnings=1,
        aborts=1,
        half_close=False,
    )
    harness.verify_contract_terms(out, expected=want, logs=logs)


@pytest.mark.asyncio
async def test_agent_end_finish_closes_immediately_without_half_close_drain():
    """Agent end closes CES socket immediately without clientHalfClose."""
    out, logs = await _run_agent_end_fast_finish()
    logs.verify_events(["call_end"])
    want = dict(
        disc_reason="completed",
        end_cause="agent_end",
        half_close=False,
        elapsed=0.0,
        ces_closed=True,
    )
    harness.verify_contract_terms(out, expected=want, logs=logs)


async def _run_agent_end_25s_drain_cap(monkeypatch):
    monkeypatch.setattr(pacer, "SEND_INTERVAL_S", 0.0)
    h = harness.AdapterTestHarness.ces_default().with_slow_genesys_send("audio")
    async with h:
        gws, ces = await _open_call(h)
        try:
            await ces.send_audio(8000)
            await h.wait_until(h.genesys_send_paused.is_set)
            await ces.send({"endSession": {}})
            await h.wait_until(
                lambda: gws.call.pacer.end_of_stream
                and h.clock.pending_timers >= 1
            )
            await h.clock.advance(24.9)
            for _ in range(20):
                await h.clock.sleep(0)
            disc_at_249 = len(h.genesys.messages("disconnect"))
            state_at_249 = gws.call.state.value
            await h.clock.advance(0.1)
            for _ in range(30):
                await h.clock.sleep(0)
            disc_at_250 = len(h.genesys.messages("disconnect"))
            if disc_at_250 == 1:
                await asyncio.wait_for(ces.closed.wait(), 2.0)
                await _wait_end(h)
        finally:
            h.release_genesys_send()
        out = {
            **h.call_outcome(),
            "disc_at_249": disc_at_249,
            "state_at_249": state_at_249,
            "disc_at_250": disc_at_250,
            "pacer_running": gws.call.pacer.is_running,
            "ces_closed": ces.closed.is_set(),
        }
        return out, h.logs


@pytest.mark.asyncio
async def test_agent_end_stalled_audio_hits_25s_cap_not_249s(monkeypatch):
    """Agent-end drain caps stalled audio at 25.0 s, not 24.9 s."""
    out, logs = await _run_agent_end_25s_drain_cap(monkeypatch)
    logs.verify_events(["call_end"])
    want = dict(
        disc_at_249=0,
        state_at_249="ending",
        disc_at_250=1,
        disc_reason="completed",
        end_cause="agent_end",
        pacer_running=False,
        ces_closed=True,
    )
    harness.verify_contract_terms(out, expected=want, logs=logs)


def _unexpected_open_outcome(h: harness.AdapterTestHarness) -> dict[str, Any]:
    rec = next(
        e.record
        for e in h.logs.events
        if e.log_type == "genesys_unexpected_message"
    )
    return {
        "connect_calls": h.connect_calls,
        "msg_type": rec.get("message_type"),
        "state": rec.get("state"),
        "warnings": sum(1 for e in h.logs.events if e.level == "WARNING"),
    }


async def _run_dup_open_during_opening():
    cfg = harness.HarnessConfig(connect_fault="stall_config")
    async with harness.AdapterTestHarness.ces_default(cfg) as h:
        await h.start_v2()
        h.genesys.push(harness.open_frame(seq=1))
        await h.wait_until(h.config_stalled.is_set)
        h.genesys.push(harness.open_frame(seq=2))
        await h.wait_until(
            lambda: any(
                e.log_type == "genesys_unexpected_message"
                for e in h.logs.events
            )
        )
        return _unexpected_open_outcome(h), h.logs


async def _run_dup_open_during_active():
    async with harness.AdapterTestHarness.ces_default() as h:
        await _open_call(h)
        h.genesys.push(harness.open_frame(seq=2))
        await h.wait_until(
            lambda: any(
                e.log_type == "genesys_unexpected_message"
                for e in h.logs.events
            )
        )
        return _unexpected_open_outcome(h), h.logs


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("runner", "state"),
    [
        (_run_dup_open_during_opening, "opening"),
        (_run_dup_open_during_active, "active"),
    ],
)
async def test_duplicate_open_during_opening_and_active_ignored_with_warning(
    runner, state
):
    """Duplicate open in OPENING or ACTIVE logs warning with no extra open."""
    out, logs = await runner()
    logs.verify_events(["genesys_unexpected_message"])
    want = dict(connect_calls=1, msg_type="open", state=state, warnings=1)
    harness.verify_contract_terms(out, expected=want, logs=logs)


async def _open_call_delayed(h: harness.AdapterTestHarness, delay_s: float):
    dial_entered = asyncio.Event()

    async def delayed_connect(uri: str, **kwargs):
        dial_entered.set()
        await h.clock.sleep(delay_s)
        return await h.ces_connect(uri, **kwargs)

    gws = await h.start_v2(connect=delayed_connect)
    accepted_at = h.clock.now()
    h.genesys.push(harness.open_frame())
    await h.wait_until(dial_entered.is_set)
    await h.wait_until(lambda: h.clock.pending_timers >= 2)
    await h.clock.advance(delay_s)
    await h.wait_until(lambda: len(h.genesys.messages("opened")) == 1)
    return gws, h.ces_server.connections[0], accepted_at


async def _run_duration_limit(monkeypatch):
    monkeypatch.setattr(pacer, "SEND_INTERVAL_S", 0.0)
    monkeypatch.setattr(ces_websocket, "SETUP_ATTEMPT_TIMEOUT_S", 3.0)
    allow_audio = asyncio.Event()
    audio_done = asyncio.Event()
    async with harness.AdapterTestHarness.ces_default() as h:
        orig_send = h.genesys.send

        async def gated_send(data, *, timeout_s=None):
            if isinstance(data, bytes):
                await allow_audio.wait()
            await orig_send(data, timeout_s=timeout_s)
            if h.genesys.audio_bytes() >= 4800:
                audio_done.set()

        h.genesys.send = gated_send
        gws, ces, accepted_at = await _open_call_delayed(h, 2.0)
        open_delay_s = round(h.clock.now() - accepted_at, 1)
        seen_at_open = len(ces.received)
        await h.clock.advance(3537.9)
        state_before = gws.call.state.value
        disc_before = len(h.genesys.messages("disconnect"))
        await ces.send_audio(4800)
        await h.wait_until(
            lambda: any(e.log_type == "ces_recv_audio" for e in h.logs.events)
        )
        await h.clock.advance(0.1)
        await h.wait_until(
            lambda: gws.call.state is call_session.CallState.ENDING
        )
        fired_at = round(h.clock.now() - accepted_at, 1)
        audio_at_ending = h.genesys.audio_bytes()
        disc_at_ending = len(h.genesys.messages("disconnect"))
        allow_audio.set()
        await asyncio.wait_for(audio_done.wait(), 2.0)
        await h.clock.advance(1.5)
        await asyncio.wait_for(
            ces.wait_for(lambda m: "clientHalfClose" in m), 2.0
        )
        await h.wait_until(
            lambda: any(e.log_type == "call_end" for e in h.logs.events)
        )
        await h.wait_until(lambda: h.clock.pending_timers >= 2)
        await h.clock.advance(5.0)
        await asyncio.wait_for(ces.closed.wait(), 2.0)
        disc_idx = next(
            i
            for i, msg in enumerate(h.genesys.sent)
            if isinstance(msg, str) and '"disconnect"' in msg
        )
        audio_before_disc = sum(
            len(msg)
            for msg in h.genesys.sent[:disc_idx]
            if isinstance(msg, bytes)
        )
        post_open = ces.received[seen_at_open:]
        events = [m for m in post_open if "event" in m.get("realtimeInput", {})]
        half_close = any("clientHalfClose" in m for m in post_open)
        return (
            {
                **h.call_outcome(),
                "open_delay_s": open_delay_s,
                "fired_at": fired_at,
                "state_before": state_before,
                "disc_before": disc_before,
                "disc_at_ending": disc_at_ending,
                "audio_pending_at_ending": audio_at_ending < 4800,
                "audio_before_disc": audio_before_disc,
                "agent_events": len(events),
                "half_close": half_close,
                "ces_closed": ces.closed.is_set(),
            },
            h.logs,
        )


@pytest.mark.asyncio
async def test_duration_limit_fires_at_3540s_with_sys_error_no_warning(
    monkeypatch,
):
    """Call stays ACTIVE at 3539.9 s, drains audio, and ends at 3540.0 s."""
    out, logs = await _run_duration_limit(monkeypatch)
    logs.verify_events(["call_end"])
    se = base.SYS_ERROR_CALL_DURATION_LIMIT
    want = dict(
        open_delay_s=2.0,
        fired_at=3540.0,
        state_before="active",
        disc_before=0,
        disc_at_ending=0,
        audio_pending_at_ending=True,
        audio_before_disc=4800,
        disc_reason="completed",
        disc_info=None,
        disc_vars={"SYS_ERROR": se},
        end_cause="duration_limit",
        end_code=None,
        end_sys_error=se,
        agent_events=0,
        half_close=True,
        ces_closed=True,
    )
    harness.verify_contract_terms(out, expected=want, logs=logs)


def _stall_second_config_send(
    h: harness.AdapterTestHarness, stalled: asyncio.Event
):
    async def connect(uri: str, **kwargs):
        idx = h.connect_calls
        ws = await h.ces_connect(uri, **kwargs)
        if idx == 1:

            async def stall_send(data):
                del data
                stalled.set()
                await asyncio.Event().wait()

            ws.send = stall_send
        return ws

    return connect


async def _enter_rolling_near_limit(
    h: harness.AdapterTestHarness, stalled: asyncio.Event
):
    gws = await h.start_v2(connect=_stall_second_config_send(h, stalled))
    await h.exchange(harness.open_frame(), until="opened")
    await h.ces_server.connections[0].send_audio(160)
    await h.wait_until(lambda: h.genesys.audio_bytes() >= 160)
    await h.clock.advance(3539.5)
    await h.trigger_goaway(0)
    await asyncio.wait_for(stalled.wait(), 2.0)
    return gws


async def _trigger_limit_during_rollover(
    h: harness.AdapterTestHarness, gws
) -> dict[str, object]:
    ces0, ces1 = h.ces_server.connections[0], h.ces_server.connections[1]
    state_before = gws.call.state.value
    await h.clock.advance(0.5)
    await h.wait_until(
        lambda: any(e.log_type == "call_end" for e in h.logs.events), step_s=0.1
    )
    await asyncio.wait_for(ces1.closed.wait(), 2.0)
    await h.wait_until(ces0.closed.is_set, step_s=0.5)
    outcomes = [
        e.record.get("outcome")
        for e in h.logs.events
        if e.log_type == "ces_goaway_rollover"
    ]
    return dict(
        state_before=state_before,
        new_closed=ces1.closed.is_set(),
        new_half_close=any("clientHalfClose" in m for m in ces1.received),
        rollover_outcomes=outcomes,
        disc_reason=h.call_outcome()["disc_reason"],
        disc_vars=h.call_outcome()["disc_vars"],
        end_cause=h.call_outcome()["end_cause"],
        end_sys_error=h.call_outcome()["end_sys_error"],
    )


async def _run_duration_limit_while_rolling(monkeypatch):
    monkeypatch.setattr(pacer, "SEND_INTERVAL_S", 0.0)
    monkeypatch.setattr(call_session, "ROLLOVER_VETO_WINDOW_S", 0.1)
    stalled = asyncio.Event()
    async with harness.AdapterTestHarness.ces_default() as h:
        gws = await _enter_rolling_near_limit(h, stalled)
        return await _trigger_limit_during_rollover(h, gws), h.logs


@pytest.mark.asyncio
async def test_duration_limit_while_rolling_cancels_rollover_and_ends_call(
    monkeypatch,
):
    """Duration limit while ROLLING cancels rollover, aborts repl, ends."""
    out, logs = await asyncio.wait_for(
        _run_duration_limit_while_rolling(monkeypatch), 5.0
    )
    logs.verify_events(["ces_recv_goaway", "ces_goaway_rollover", "call_end"])
    se = base.SYS_ERROR_CALL_DURATION_LIMIT
    want = dict(
        state_before="rolling",
        new_closed=True,
        new_half_close=False,
        rollover_outcomes=["cancelled"],
        disc_reason="completed",
        disc_vars={"SYS_ERROR": se},
        end_cause="duration_limit",
        end_sys_error=se,
    )
    harness.verify_contract_terms(out, expected=want, logs=logs)
