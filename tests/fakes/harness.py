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

"""Test harness coordinating fakes, health, log capture, and contracts."""

import asyncio
import collections
from collections.abc import Mapping, Sequence
import contextlib
import dataclasses
import json
import signal
from typing import Any, TextIO

import websockets
from websockets import datastructures as ws_ds
from websockets import http11 as ws_http11

from src import detached_tasks as dt_lib
from src import genesys_ws
from src import health
from src import shutdown
from src.backends import ces_websocket
from tests.fakes.ces_server import CesScript
from tests.fakes.ces_server import FakeCesAuthClient
from tests.fakes.ces_server import FakeCesConnection
from tests.fakes.ces_server import FakeCesServer
from tests.fakes.clock import FakeClock
from tests.fakes.genesys_peer import FakeGenesysSocket
from tests.fakes.telemetry import CapturedEvent
from tests.fakes.telemetry import ERR_LEVELS
from tests.fakes.telemetry import LogCapture

ANY: Any = object()
_DEPLOY = "projects/p1/locations/us/apps/app1/deployments/dep1"
_PCMU = [
    {"type": "audio", "format": "PCMU", "channels": ["external"], "rate": 8000}
]
_CONNECT_FAULTS = frozenset({"stall_config"})


def open_frame(*, conv_id="conv-1", iv=None, seq=1) -> dict[str, Any]:
    """Builds a valid AudioHook v2 `open` frame for harness tests."""
    variables = {"_deployment_id": _DEPLOY} if iv is None else dict(iv)
    params = {
        "conversationId": conv_id,
        "media": _PCMU,
        "inputVariables": variables,
    }
    return {
        "version": "2",
        "type": "open",
        "seq": seq,
        "id": "g",
        "parameters": params,
    }


def close_frame(*, seq=2) -> dict[str, Any]:
    """Builds a valid AudioHook v2 `close` frame for harness tests."""
    params = {"reason": "end"}
    return {
        "version": "2",
        "type": "close",
        "seq": seq,
        "id": "g",
        "parameters": params,
    }


async def _wait_gate(gate: asyncio.Event) -> None:
    await gate.wait()


async def _noop_script(index: int, ces: FakeCesConnection) -> None:
    del index, ces


@dataclasses.dataclass(frozen=True)
class HarnessConfig:
    """Configuration options for `AdapterTestHarness`."""

    script: CesScript | None = None
    logger_name: str = "src"
    log_sink: TextIO | None = None
    connect_fault: str | None = None

    def __post_init__(self) -> None:
        if (
            self.connect_fault is not None
            and self.connect_fault not in _CONNECT_FAULTS
        ):
            raise ValueError(f"Unknown connect_fault: {self.connect_fault!r}")


@dataclasses.dataclass(frozen=True)
class Checkpoint:
    """Payload-free snapshot of observable in-memory fake and health state."""

    open_ces_sockets: int
    readiness_error_count: int
    readiness_latency_count: int
    disconnect_count: int
    wire_violation_count: int


ALLOWED_CONTRACT_FIELDS: frozenset[str] = frozenset(
    {
        "closed_frame",
        "detail",
        "readiness",
        "readiness_errors",
        "readiness_latency",
    }
)


@dataclasses.dataclass(frozen=True)
class StepContract:
    """Declared observable contract for one test step under safe defaults."""

    open_ces_sockets: int = 0
    disconnects: int = 0
    errors: int = 0
    warnings: int = 0
    unfired_faults: int = 0
    wire_violations: int = 0
    expected_log_types: tuple[str, ...] = ()
    expected_fields: Mapping[str, Any] = dataclasses.field(default_factory=dict)

    def __post_init__(self) -> None:
        """Rejects undeclared `expected_fields` keys at construction time."""
        unknown = set(self.expected_fields) - ALLOWED_CONTRACT_FIELDS
        if unknown:
            raise ValueError(
                f"Unknown StepContract field keys: {sorted(unknown)}"
            )


@dataclasses.dataclass(frozen=True)
class _StepView:
    """Bundled checkpoint delta and step logs for contract checks."""

    cur: Checkpoint
    prev: Checkpoint
    logs: list[CapturedEvent]
    expected_types: tuple[str, ...]


@dataclasses.dataclass(frozen=True)
class PeerCall:
    """Isolated concurrent call handle sharing the harness CES server."""

    label: str
    genesys: FakeGenesysSocket
    gws: genesys_ws.GenesysWS


class _OpenCallCounter:
    """Tracks registered open calls in `AdapterTestHarness`."""

    def __init__(self) -> None:
        self._calls: set[genesys_ws.GenesysWS] = set()
        self.unregisters = 0

    def register(self, call: genesys_ws.GenesysWS) -> None:
        self._calls.add(call)

    def unregister(self, call: genesys_ws.GenesysWS) -> None:
        if call in self._calls:
            self._calls.discard(call)
            self.unregisters += 1

    @property
    def count(self) -> int:
        return len(self._calls)

    def snapshot(self) -> list[genesys_ws.GenesysWS]:
        """Returns a shallow snapshot of tracked calls for shutdown drain."""
        return list(self._calls)


class AdapterTestHarness:
    """Coordinates fakes, health metrics, log capture, and step contracts."""

    def __init__(self, preset_name: str, config: HarnessConfig | None = None):
        """Initializes harness metadata for `preset_name` without attaching."""
        cfg = config or HarnessConfig()
        self.preset_name = preset_name
        self._logger_name = cfg.logger_name
        self.clock = FakeClock()
        self.genesys = FakeGenesysSocket()
        self.ces_server = FakeCesServer(cfg.script or _noop_script)
        self.health = health.HealthChecker()
        self.logs = LogCapture(cfg.logger_name, sink=cfg.log_sink)
        self._tasks: list[asyncio.Task[Any]] = []
        self._peer_sockets: list[FakeGenesysSocket] = []
        self._entered = False
        self._failed = False
        self._closed = False
        self._last_cp = self.checkpoint()
        self._last_log_idx = 0
        self._connect_fault = cfg.connect_fault
        self._connect_statuses: collections.deque[int] = collections.deque()
        self._slow_ces_close = False
        self._slow_genesys_frame: str | None = None
        self._tap_send_order = False
        self._tracker_full_cap: int | None = None
        self._tracker_gate = asyncio.Event()
        self.tracker: dt_lib.DetachedTaskTracker | None = None
        self.detached_tasks: dt_lib.DetachedTaskTracker | None = None
        self.connect_calls = 0
        self.ces_aborts = 0
        self.aborted_before_closed = False
        self.config_stalled = asyncio.Event()
        self._release_stall = asyncio.Event()
        self.ces_close_started = asyncio.Event()
        self._release_ces_close = asyncio.Event()
        self.genesys_send_paused = asyncio.Event()
        self._release_genesys_send = asyncio.Event()
        self.send_order: list[str] = []
        self._srv_stack = contextlib.AsyncExitStack()
        self._prev_hc: health.HealthChecker | None = None
        self.open_calls = _OpenCallCounter()

    @classmethod
    def ces_default(
        cls, config: HarnessConfig | None = None
    ) -> "AdapterTestHarness":
        """Builds the default CES test harness preset."""
        return cls("ces_default", config)

    @classmethod
    def probe_call(
        cls, config: HarnessConfig | None = None
    ) -> "AdapterTestHarness":
        """Builds the AudioHook null-UUID connection probe preset."""
        return cls("probe_call", config)

    @classmethod
    def draining_instance(
        cls, config: HarnessConfig | None = None
    ) -> "AdapterTestHarness":
        """Builds the preset with the instance already marked draining."""
        return cls("draining_instance", config)

    def _build_genesys_deps(
        self, *, connect=None, auth=None, tracker=None
    ) -> genesys_ws.GenesysDeps:
        backend_deps = ces_websocket.CesBackendDeps(
            connect=connect or self.ces_connect,
            auth_client=auth or FakeCesAuthClient(),
            clock=self.clock,
        )
        if self.detached_tasks is None:
            self.detached_tasks = (
                tracker
                or self.tracker
                or dt_lib.DetachedTaskTracker(clock=self.clock)
            )
        detached = tracker or self.detached_tasks
        url = self.ces_server.base_url

        def make_backend(log_extra):
            return ces_websocket.CesWebSocketBackend(
                log_extra, url, deps=backend_deps
            )

        return genesys_ws.GenesysDeps(
            backend_factory=make_backend,
            detached_tasks=detached,
            open_calls=self.open_calls,
            clock=self.clock,
            is_draining=lambda: self.health.is_draining,
        )

    async def start_v2(
        self, *, connect=None, auth=None, tracker=None
    ) -> genesys_ws.GenesysWS:
        """Starts real `GenesysWS` + v2 `CallSession` against fake leaves."""
        self._require_entered()
        await self._srv_stack.enter_async_context(self.ces_server)
        self._prev_hc = health.health_checker
        health.health_checker = self.health
        genesys_deps = self._build_genesys_deps(
            connect=connect, auth=auth, tracker=tracker
        )
        gws = genesys_ws.GenesysWS(self.genesys, "adapter-1", deps=genesys_deps)
        self._tasks.append(asyncio.create_task(gws.handle_connection()))
        await self.clock.sleep(0)
        return gws

    async def start_concurrent_call(
        self, call_label: str, *, connect=None
    ) -> PeerCall:
        """Starts an isolated peer call against the same harness server."""
        self._require_entered()
        if self._prev_hc is None:
            raise RuntimeError(
                "start_concurrent_call requires start_v2() to have run first."
            )
        peer_sock = FakeGenesysSocket()
        self._peer_sockets.append(peer_sock)
        deps = self._build_genesys_deps(connect=connect)
        gws = genesys_ws.GenesysWS(peer_sock, call_label, deps=deps)
        self._tasks.append(asyncio.create_task(gws.handle_connection()))
        await self.clock.sleep(0)
        return PeerCall(label=call_label, genesys=peer_sock, gws=gws)

    async def exchange(
        self, frame: dict[str, Any], *, until: str, step_s: float = 0.0
    ) -> None:
        """Pushes `frame` and waits until Genesys receives `until` reply."""
        before = len(self.genesys.messages(until))
        self.genesys.push(frame)
        await self.wait_until(
            lambda: len(self.genesys.messages(until)) > before, step_s=step_s
        )

    async def trigger_goaway(self, connection_index: int = 0) -> None:
        """Sends a CES `goAway` frame on the indexed server connection."""
        self._require_entered()
        await self.ces_server.connections[connection_index].send({"goAway": {}})

    async def cancel_connection(self) -> None:
        """Cancels and awaits the active Genesys connection handler task."""
        task = self._tasks[-1]
        task.cancel()
        await asyncio.wait((task,))

    def _build_drain_task(
        self, completed: list[int]
    ) -> asyncio.Task[shutdown.ShutdownSummary]:
        tracker = (
            self.detached_tasks
            or self.tracker
            or dt_lib.DetachedTaskTracker(clock=self.clock)
        )
        deps = shutdown.ShutdownDeps(
            open_calls=self.open_calls,
            detached_tasks=tracker,
            on_draining=self.health.set_draining,
            on_complete=completed.append,
            clock=self.clock,
        )
        return asyncio.create_task(
            shutdown.ShutdownCoordinator(deps).drain(signal.SIGTERM)
        )

    async def drain_instance(
        self, *, advance_s: float = 1.0
    ) -> tuple[shutdown.ShutdownSummary, list[int]]:
        """Drains open calls via `ShutdownCoordinator` on the fake clock."""
        self._require_entered()
        completed, n_calls = [], self.open_calls.count
        seq_before = self.clock.next_seq
        task = self._build_drain_task(completed)
        if advance_s > 0.0 and n_calls > 0:
            target = self.clock.now() + advance_s
            await self.wait_until(
                lambda: task.done()
                or self.clock.timers_at(target, min_seq=seq_before) >= n_calls,
                step_s=0.0,
            )
            if not task.done():
                await self.clock.advance(advance_s)
        await self.wait_until(task.done, step_s=0.0)
        return await asyncio.wait_for(task, timeout=1.0), completed

    def with_log_sink(self, sink: TextIO) -> "AdapterTestHarness":
        """Configures the failure-dump output stream during arrange."""
        self._require_arrange()
        self.logs = LogCapture(self._logger_name, sink=sink)
        return self

    def close_first_socket(
        self, code: int, reason: str = "", *, when: str = "config"
    ) -> "AdapterTestHarness":
        """Closes socket 0 with `(code, reason)` at `when`.

        Under `when='config'`, `_instrument_ces_socket` awaits
        `ws.wait_closed()` after sending `config` to deterministically force
        the pre-confirm close interleaving.
        """
        self._require_arrange()
        self.ces_server.close_first_socket(code, reason, when=when)
        return self

    def trigger_first_close(self) -> None:
        """Releases an armed `close_first_socket(..., when='after_opened')`."""
        self.ces_server.release_first_close.set()

    def with_tracker_full(self, cap: int = 200) -> "AdapterTestHarness":
        """Pre-fills the harness `DetachedTaskTracker` to `cap` on enter."""
        self._require_arrange()
        self._tracker_full_cap = cap
        return self

    def with_slow_ces_close(self) -> "AdapterTestHarness":
        """Gates CES client `ws.close()` until `release_ces_close()` runs."""
        self._require_arrange()
        self._slow_ces_close = True
        return self

    def release_ces_close(self) -> None:
        """Unblocks a gated slow CES `ws.close()`."""
        self._release_ces_close.set()

    def with_send_order_tap(self) -> "AdapterTestHarness":
        """Records ordered Genesys frame sends and CES half-close/close."""
        self._require_arrange()
        self._tap_send_order = True
        return self

    def with_slow_genesys_send(self, frame_type: str) -> "AdapterTestHarness":
        """Pauses the first Genesys send of `frame_type` until released."""
        self._require_arrange()
        self._slow_genesys_frame = frame_type
        return self

    def release_genesys_send(self) -> None:
        """Unblocks a paused Genesys frame send."""
        self._release_genesys_send.set()

    def with_connect_statuses(self, *statuses: int) -> "AdapterTestHarness":
        """Rejects initial `ces_connect` attempts with HTTP `statuses`."""
        self._require_arrange()
        self._connect_statuses = collections.deque(statuses)
        return self

    async def ces_connect(self, uri: str, **kwargs: Any) -> Any:
        """Leaf CES WebSocket connector wired with armed harness presets."""
        self.connect_calls += 1
        if self._connect_statuses:
            status = self._connect_statuses.popleft()
            raise websockets.exceptions.InvalidStatus(
                ws_http11.Response(status, "Err", ws_ds.Headers())
            )
        ws = await websockets.connect(uri, **kwargs)
        self._instrument_ces_socket(ws)
        return ws

    def _instrument_ces_socket(self, ws: Any) -> None:
        orig_abort = ws.transport.abort

        def tracked_abort() -> None:
            self.ces_aborts += 1
            if not self.genesys.messages("closed"):
                self.aborted_before_closed = True
            orig_abort()

        ws.transport.abort = tracked_abort
        orig_send = ws.send

        async def wrapped_send(data: str | bytes) -> None:
            if (
                self._tap_send_order
                and isinstance(data, str)
                and '"clientHalfClose"' in data
            ):
                self.send_order.append("ces:half_close")
            if (
                self._connect_fault == "stall_config"
                and isinstance(data, str)
                and '"config"' in data
            ):
                self.config_stalled.set()
                await self._release_stall.wait()
            await orig_send(data)
            if (
                self.connect_calls == 1
                and self.ces_server.close_first_when == "config"
                and isinstance(data, str)
                and '"config"' in data
            ):
                await ws.wait_closed()

        ws.send = wrapped_send
        orig_close = ws.close

        async def wrapped_close(*args: Any, **kwargs: Any) -> None:
            if self._tap_send_order:
                self.send_order.append("ces:close")
            if self._slow_ces_close:
                self.ces_close_started.set()
                await self._release_ces_close.wait()
            await orig_close(*args, **kwargs)

        ws.close = wrapped_close

    async def wait_until(self, pred, *, step_s: float = 0.0) -> None:
        """Drives loop and optional virtual clock until `pred()` holds."""
        for _ in range(3000):
            if pred():
                return
            if step_s and self.clock.pending_timers:
                await self.clock.advance(step_s)
            else:
                await self.clock.sleep(0)
        raise TimeoutError("Condition not met within wait_until budget")

    def call_outcome(self) -> dict[str, Any]:
        """Returns flat summary of Genesys frames, logs, and readiness."""
        ends = [e.record for e in self.logs.events if e.log_type == "call_end"]
        disconnects = self.genesys.messages("disconnect")
        params = disconnects[0]["parameters"] if disconnects else {}
        events = self.health.ces_metrics.events
        retries = [
            e.record.get("code")
            for e in self.logs.events
            if e.log_type == "backend_open_retry"
        ]
        warnings = sum(1 for e in self.logs.events if e.level == "WARNING")
        return dict(
            opened=len(self.genesys.messages("opened")),
            closed=len(self.genesys.messages("closed")),
            disc_reason=params.get("reason"),
            disc_info=params.get("info"),
            disc_vars=params.get("outputVariables"),
            end_cause=ends[0].get("cause") if ends else None,
            end_code=ends[0].get("code") if ends else None,
            end_sys_error=ends[0].get("sys_error") if ends else None,
            end_n=len(ends),
            retries=retries,
            warnings=warnings,
            readiness_events=len(events),
            readiness_errors=sum(1 for _, err, _ in events if err),
        )

    def with_fault(
        self, target: str, kind: str, mode: str | None = None
    ) -> "AdapterTestHarness":
        """Arms and validates a fault on `ces` or `genesys` fake."""
        if target == "ces":
            self.ces_server.arm_fault(kind, mode or "before_effect")
            return self
        if target == "genesys":
            self.genesys.arm_fault(kind, mode)
            return self
        raise ValueError(f"Unknown fault target: {target!r}")

    async def __aenter__(self) -> "AdapterTestHarness":
        self.logs.attach()
        self._entered = True
        if self.preset_name == "draining_instance":
            self.health.set_draining()
        if self._tracker_full_cap is not None:
            self.tracker = dt_lib.DetachedTaskTracker(
                cap=self._tracker_full_cap, clock=self.clock
            )
            for _ in range(self._tracker_full_cap):
                self.tracker.try_submit(
                    _wait_gate(self._tracker_gate), name="hangup_finish"
                )
        if self._tap_send_order or self._slow_genesys_frame is not None:
            self._install_genesys_send_hooks()
        self._last_cp = self.checkpoint()
        self._last_log_idx = len(self.logs.events)
        return self

    def _install_genesys_send_hooks(self) -> None:
        orig_send = self.genesys.send
        paused_once = False

        async def hooked_send(
            data: str | bytes, *, timeout_s: float | None = None
        ) -> None:
            nonlocal paused_once
            frame_type = (
                "audio"
                if isinstance(data, bytes)
                else json.loads(data).get("type")
            )
            if self._tap_send_order and frame_type:
                self.send_order.append(f"genesys:{frame_type}")
            if (
                not paused_once
                and self._slow_genesys_frame is not None
                and frame_type == self._slow_genesys_frame
            ):
                paused_once = True
                self.genesys_send_paused.set()
                await self._release_genesys_send.wait()
            await orig_send(data, timeout_s=timeout_s)

        self.genesys.send = hooked_send

    async def __aexit__(self, exc_type, exc, tb) -> None:
        self._failed = self._failed or exc_type is not None
        await self.close(check_faults=exc_type is None)

    @property
    def unfired_fault_count(self) -> int:
        """Returns total armed fake faults that have not yet fired."""
        return (
            self.genesys.unfired_fault_count
            + self.ces_server.unfired_fault_count
        )

    def checkpoint(self) -> Checkpoint:
        """Captures a payload-free state snapshot without mutating state."""
        events = self.health.ces_metrics.events
        return Checkpoint(
            open_ces_sockets=self.ces_server.open_socket_count,
            readiness_error_count=sum(1 for _, err, _ in events if err),
            readiness_latency_count=len(events),
            disconnect_count=len(self.genesys.messages("disconnect")),
            wire_violation_count=len(self.genesys.violations),
        )

    def verify_step(self, contract: StepContract) -> "AdapterTestHarness":
        """Asserts `contract` against checkpoints and logs; dumps on fail."""
        self._require_entered()
        cur = self.checkpoint()
        view = _StepView(
            cur,
            self._last_cp,
            self.logs.events[self._last_log_idx :],
            contract.expected_log_types,
        )
        diffs = self._diff_counts(contract, view)
        diffs.extend(self._diff_logs_and_fields(contract, view))
        if diffs:
            self._failed = True
            body = "\n  ".join(diffs)
            raise AssertionError(
                f"StepContract mismatch:\n  {body}\n{self.logs.dump_once()}"
            )
        self._last_cp, self._last_log_idx = cur, len(self.logs.events)
        return self

    def verify_chain(
        self, contracts: Sequence[StepContract]
    ) -> "AdapterTestHarness":
        """Asserts a sequence of step contracts in order; dumps on fail."""
        self._require_entered()
        for contract in contracts:
            self.verify_step(contract)
        return self

    def verify_events(
        self, ordered_log_types: Sequence[str]
    ) -> "AdapterTestHarness":
        """Asserts ordered `log_type` subsequence; dumps once on fail."""
        self._require_entered()
        try:
            self.logs.verify_events(ordered_log_types)
        except AssertionError:
            self._failed = True
            raise
        return self

    async def close(self, *, check_faults: bool = True) -> None:
        """Stops tasks, checks armed faults and violations, and detaches."""
        if self._closed:
            return
        self._closed = True
        await self._stop_resources()
        try:
            self._finalize_checks(check_faults)
        finally:
            self.logs.detach()

    async def _stop_resources(self) -> None:
        self._release_stall.set()
        self._release_ces_close.set()
        self._release_genesys_send.set()
        self.ces_server.release_first_close.set()
        self._tracker_gate.set()
        for task in self._tasks:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._tasks.clear()
        if self.tracker is not None:
            await self.tracker.drain(1.0)
        self.clock.cancel_pending()
        self._end_genesys_sockets()
        await self._srv_stack.aclose()
        if self._prev_hc is not None:
            health.health_checker = self._prev_hc
            self._prev_hc = None

    def _end_genesys_sockets(self) -> None:
        self.genesys.end()
        for peer in self._peer_sockets:
            peer.end()
        self._peer_sockets.clear()

    def _finalize_checks(self, check_faults: bool) -> None:
        if self._failed:
            self.logs.dump_once()
        if not check_faults:
            return
        try:
            self.genesys.assert_no_violations()
            self.genesys.assert_all_faults_fired()
            self.ces_server.assert_all_faults_fired()
        except AssertionError:
            self._failed = True
            self.logs.dump_once()
            raise

    def _require_arrange(self) -> None:
        if self._entered:
            raise RuntimeError("Arrange modifiers must run before entering.")

    def _require_entered(self) -> None:
        if not self._entered:
            raise RuntimeError("Harness must be entered via async with first.")

    def _diff_counts(
        self, contract: StepContract, view: _StepView
    ) -> list[str]:
        cur, prev = view.cur, view.prev
        errs = sum(1 for e in view.logs if e.level in ERR_LEVELS)
        warns = sum(1 for e in view.logs if e.level == "WARNING")
        checks = (
            (
                "open_ces_sockets",
                cur.open_ces_sockets,
                contract.open_ces_sockets,
            ),
            (
                "disconnects",
                cur.disconnect_count - prev.disconnect_count,
                contract.disconnects,
            ),
            ("errors", errs, contract.errors),
            ("warnings", warns, contract.warnings),
            (
                "unfired_faults",
                self.unfired_fault_count,
                contract.unfired_faults,
            ),
            (
                "wire_violations",
                cur.wire_violation_count - prev.wire_violation_count,
                contract.wire_violations,
            ),
        )
        return [f"{k}={g}, want {w}" for k, g, w in checks if g != w]

    def _diff_logs_and_fields(
        self, contract: StepContract, view: _StepView
    ) -> list[str]:
        diffs: list[str] = []
        types = [e.log_type for e in view.logs if e.log_type is not None]
        it = iter(types)
        if not all(exp in it for exp in contract.expected_log_types):
            diffs.append(
                f"logs {list(contract.expected_log_types)} not in {types}"
            )
        for key, want in contract.expected_fields.items():
            err = self._check_field(key, want, view)
            if err:
                diffs.append(err)
        return diffs

    def _check_field(self, key: str, want: Any, view: _StepView) -> str | None:
        if want is ANY:
            return None
        cur, prev = view.cur, view.prev
        direct = {
            "readiness_errors": cur.readiness_error_count
            - prev.readiness_error_count,
            "readiness_latency": cur.readiness_latency_count
            - prev.readiness_latency_count,
            "closed_frame": bool(self.genesys.messages("closed")),
            "readiness": 503 if self.health.is_draining else 200,
        }
        if key in direct:
            got = direct[key]
            return None if got == want else f"{key}={got}, want {want}"
        return self._check_log_field(key, want, view)

    def _check_log_field(
        self, key: str, want: Any, view: _StepView
    ) -> str | None:
        target = (
            [e for e in view.logs if e.log_type in view.expected_types]
            if view.expected_types
            else view.logs
        )
        if want is None:
            bad = [
                e.record.get(key)
                for e in target
                if e.record.get(key) is not None
            ]
            return f"field {key} expected absent, got {bad}" if bad else None
        if any(e.record.get(key) == want for e in target):
            return None
        return f"field {key}={want!r} not found in matching step logs"


def verify_contract_terms(
    actual: Mapping[str, Any],
    *,
    expected: Mapping[str, Any],
    logs: LogCapture | None = None,
) -> None:
    """Asserts named contract terms match `expected`; dumps logs on failure."""
    diffs = [
        f"{key}={actual.get(key)!r}, want {want!r}"
        for key, want in expected.items()
        if actual.get(key) != want
    ]
    if not diffs:
        return
    body = "\n  ".join(diffs)
    dump = f"\n{logs.dump_once()}" if logs is not None else ""
    raise AssertionError(f"Contract mismatch:\n  {body}{dump}")


def verify_log_absent(logs: LogCapture, *, text: str) -> None:
    """Asserts `text` never appears in captured logs; dumps once on failure."""
    if text in str(logs.events):
        raise AssertionError(
            f"Forbidden text {text!r} found in logs:\n{logs.dump_once()}"
        )
