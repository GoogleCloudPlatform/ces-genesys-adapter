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
from collections.abc import Mapping, Sequence
import contextlib
import dataclasses
from typing import Any, TextIO

from src import health
from tests.fakes.ces_server import CesScript
from tests.fakes.ces_server import FakeCesConnection
from tests.fakes.ces_server import FakeCesServer
from tests.fakes.clock import FakeClock
from tests.fakes.genesys_peer import FakeGenesysSocket
from tests.fakes.telemetry import CapturedEvent
from tests.fakes.telemetry import ERR_LEVELS
from tests.fakes.telemetry import LogCapture

ANY: Any = object()


async def _noop_script(index: int, ces: FakeCesConnection) -> None:
    del index, ces


@dataclasses.dataclass(frozen=True)
class HarnessConfig:
    """Configuration options for `AdapterTestHarness`."""

    script: CesScript | None = None
    logger_name: str = "src"
    log_sink: TextIO | None = None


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
        self._entered = self._failed = self._closed = False
        self._last_cp = self.checkpoint()
        self._last_log_idx = 0

    @classmethod
    def ces_default(
        cls, config: HarnessConfig | None = None
    ) -> "AdapterTestHarness":
        """Builds the default CES test harness preset."""
        return cls("ces_default", config)

    def with_log_sink(self, sink: TextIO) -> "AdapterTestHarness":
        """Configures the failure-dump output stream during arrange."""
        self._require_arrange()
        self.logs = LogCapture(self._logger_name, sink=sink)
        return self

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
        self._last_cp = self.checkpoint()
        self._last_log_idx = len(self.logs.events)
        return self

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
        evs = self.health.ces_metrics.events
        return Checkpoint(
            open_ces_sockets=self.ces_server.open_socket_count,
            readiness_error_count=sum(1 for _, err, _ in evs if err),
            readiness_latency_count=len(evs),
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
        for task in self._tasks:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._tasks.clear()
        self.clock.cancel_pending()
        self.genesys.end()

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
