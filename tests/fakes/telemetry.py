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
import functools
import json
import logging
import pathlib
import sys
import time
from typing import Any, TextIO

from src import logging_utils

ERR_LEVELS = frozenset({"ERROR", "CRITICAL"})
_SCHEMA_PATH = (
    pathlib.Path(__file__).resolve().parent.parent
    / "contracts"
    / "log_events.schema.json"
)
_FORMATTER_KEYS = frozenset({"lineno", "pathname", "funcName"})
_SUPPORTED_SPEC_KEYWORDS = frozenset(
    "const enum type minimum maxLength maxItems items x-class".split()
)
_SCHEMA_PREFIXES = tuple(
    (
        "backend_open_retry call_end ces_close_raw ces_goaway_ ces_pacer_prime"
        " ces_recv_agent_dtmf ces_recv_interruption_clear detached_task_"
        " genesys_recv_error genesys_unexpected_ input_buffer_ input_error"
        " input_ignored instance_shutdown output_variables_ pacer_underrun"
        " readiness_change upgrade_rejected"
    ).split()
)


@functools.lru_cache(maxsize=1)
def load_log_event_schema() -> dict[str, Any]:
    """Loads the exported structured log JSON schema."""
    return json.loads(_SCHEMA_PATH.read_text(encoding="utf-8"))


def _check_spec_keywords(spec: Mapping[str, Any], path: str) -> list[str]:
    bad = sorted(set(spec) - _SUPPORTED_SPEC_KEYWORDS)
    errs = [f"{path}: unsupported keywords {bad}"] if bad else []
    if "items" in spec:
        errs.extend(_check_spec_keywords(spec["items"], f"{path}.items"))
    return errs


def validate_schema_keywords(schema: Mapping[str, Any]) -> list[str]:
    """Returns errors if the schema uses keywords our validator ignores."""
    errs: list[str] = []
    for key, spec in schema["properties"].items():
        errs.extend(_check_spec_keywords(spec, f"properties.{key}"))
    for lt, ev in schema["$defs"]["event_schemas"].items():
        for key, spec in ev["properties"].items():
            errs.extend(_check_spec_keywords(spec, f"{lt}.{key}"))
    return errs


def _matches_type(val: Any, kind: str) -> bool:
    if kind == "null":
        return val is None
    if kind == "integer":
        return isinstance(val, int) and not isinstance(val, bool)
    kinds = {"string": str, "boolean": bool, "array": list}
    return isinstance(val, kinds[kind])


def _check_field_spec(val: Any, spec: Mapping[str, Any]) -> str | None:
    if "const" in spec and val != spec["const"]:
        return f"const mismatch: {val!r}"
    if "enum" in spec and val not in spec["enum"]:
        return f"enum mismatch: {val!r}"
    want_t = spec.get("type")
    if want_t is not None:
        ts = [want_t] if isinstance(want_t, str) else list(want_t)
        if not any(_matches_type(val, one) for one in ts):
            return f"type mismatch: {val!r} vs {want_t!r}"
    if isinstance(val, int) and not isinstance(val, bool):
        lo = spec.get("minimum")
        if lo is not None and val < lo:
            return f"got {val} < {lo}"
    if isinstance(val, str):
        mx = spec.get("maxLength")
        if mx is not None and len(val) > mx:
            return f"len {len(val)} > {mx}"
    if isinstance(val, list):
        mx = spec.get("maxItems")
        if mx is not None and len(val) > mx:
            return f"len {len(val)} > {mx}"
        if "items" in spec:
            for item in val:
                err = _check_field_spec(item, spec["items"])
                if err:
                    return err
    return None


def validate_log_record(
    rec: Mapping[str, Any], schema: Mapping[str, Any]
) -> list[str]:
    """Validates one structured log record against the schema."""
    ev_schemas = schema["$defs"]["event_schemas"]
    lt = rec.get("log_type")
    if lt not in ev_schemas:
        if isinstance(lt, str) and (
            lt.startswith(_SCHEMA_PREFIXES)
            or rec.get("logger") == "src.detached_tasks"
        ):
            return [f"{lt}: undeclared log_type"]
        return []
    ev = ev_schemas[lt]
    errs = [
        f"{lt}: missing {k}"
        for k in set(schema["required"]) | set(ev["required"])
        if k not in rec
    ]
    allowed = (
        set(schema["properties"]) | set(ev["properties"]) | _FORMATTER_KEYS
    )
    extra = sorted(set(rec) - allowed)
    if extra:
        errs.append(f"{lt}: undeclared {extra}")
    specs = {**schema["properties"], **ev["properties"]}
    for k, spec in specs.items():
        if k in rec:
            err = _check_field_spec(rec[k], spec)
            if err:
                errs.append(f"{lt}.{k}: {err}")
    return errs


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
        """Detaches capture handler, restores level, and checks log schema."""
        if self._prev_lvl is not None:
            log = logging.getLogger(self._name)
            log.removeHandler(self)
            log.setLevel(self._prev_lvl)
            self._prev_lvl = None
        if sys.exc_info()[0] is None:
            errs = self.validate_schema_events()
            if errs:
                body = "\n  ".join(errs)
                raise AssertionError(
                    f"Log schema violation:\n  {body}\n{self.dump_once()}"
                )

    def validate_schema_events(self) -> list[str]:
        """Validates captured records against the exported schema."""
        schema = load_log_event_schema()
        return [
            err
            for ev in self._events
            for err in validate_log_record(ev.record, schema)
        ]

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
