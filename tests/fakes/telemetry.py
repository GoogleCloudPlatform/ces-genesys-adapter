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

"""Structured JSON log capture handler with failure-only diagnostic dumps."""

import collections
from collections.abc import Mapping, Sequence
import dataclasses
import json
import logging
import sys
import time
from typing import Any, TextIO

from src import logging_utils

ERR_LEVELS = frozenset({"ERROR", "CRITICAL"})


@dataclasses.dataclass(frozen=True)
class CapturedEvent:
    """One structured JSON log record captured during a test run."""

    level: str
    log_type: str | None
    record: Mapping[str, Any]
    captured_at_ms: int


class LogCapture(logging.Handler):
    """Captures adapter JSON log events silently and dumps once on failure."""

    def __init__(
        self, logger_name="src", clock: Any = None, sink: TextIO | None = None
    ):
        super().__init__(level=logging.DEBUG)
        self._name, self._clock, self._sink = logger_name, clock, sink
        self._fmt = logging_utils.JSONFormatter()
        self._events: list[CapturedEvent] = []
        self.dump_count, self._prev_lvl = 0, None

    def attach(self) -> "LogCapture":
        """Attaches capture handler at DEBUG level."""
        if self._prev_lvl is None:
            log = logging.getLogger(self._name)
            self._prev_lvl = log.level
            log.setLevel(logging.DEBUG)
            log.addHandler(self)
        return self

    def detach(self) -> None:
        """Detaches capture handler and restores prior level."""
        if self._prev_lvl is not None:
            log = logging.getLogger(self._name)
            log.removeHandler(self)
            log.setLevel(self._prev_lvl)
            self._prev_lvl = None

    def emit(self, record: logging.LogRecord) -> None:
        """Records formatted structured log entry without external export."""
        t_s = self._clock.now() if self._clock else time.monotonic()
        rec = json.loads(self._fmt.format(record))
        ms = int(t_s * 1000)
        ev = CapturedEvent(record.levelname, rec.get("log_type"), rec, ms)
        self._events.append(ev)

    @property
    def events(self) -> list[CapturedEvent]:
        """Returns ordered list of captured structured log events."""
        return list(self._events)

    def verify_events(self, ordered_log_types: Sequence[str]) -> None:
        """Asserts `ordered_log_types` appear in order; dumps once on fail."""
        got = [e.log_type for e in self._events if e.log_type is not None]
        it = iter(got)
        if not all(e in it for e in ordered_log_types):
            msg = f"Missing {list(ordered_log_types)} in {got}"
            raise AssertionError(f"{msg}\n{self.dump_once()}")

    def dump_once(self) -> str:
        """Formats and emits full event dump at most once per test run."""
        if self.dump_count:
            return ""
        self.dump_count += 1
        lvls = dict(collections.Counter(e.level for e in self._events))
        typs = dict(collections.Counter(e.log_type for e in self._events))
        t0 = prev = self._events[0].captured_at_ms if self._events else 0
        lines = [f"=== LogCapture ({len(self._events)}): {lvls} {typs} ==="]
        for i, ev in enumerate(self._events):
            t = ev.captured_at_ms
            r = json.dumps(dict(ev.record), sort_keys=True)
            tag = f"[{i}] +{t - t0}ms (d={t - prev}ms) {ev.level} {ev.log_type}"
            lines.append(f"{tag}: {r}")
            prev = t
        out = "\n".join(lines) + "\n"
        (self._sink or sys.stderr).write(out)
        return out
