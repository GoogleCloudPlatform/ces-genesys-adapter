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

"""Container liveness and readiness probes with rolling metrics."""

import asyncio
from collections import deque
import logging
import re
import time
from typing import Dict, Tuple

from .auth import auth_provider
from .backends import factory
from .settings import settings

logger = logging.getLogger(__name__)

_TRAILING_NUMBER_RE = re.compile(r"_\d+(?:\.\d+)?(?:ms|%)$")

# Configurable environment variable thresholds (see settings.py)
HEALTH_WINDOW_SECONDS = settings.health_window_seconds
HEALTH_MIN_SAMPLES = settings.health_min_samples
MAX_CES_ERROR_RATE_PCT = settings.max_ces_error_rate_pct
MAX_CES_AVG_LATENCY_MS = settings.max_ces_avg_latency_ms
MAX_EVENT_LOOP_LAG_MS = settings.max_event_loop_lag_ms


class RollingMetrics:
    """Tracks events in a rolling sliding window of N seconds."""

    def __init__(self, window_seconds: int = 60):
        self.window_seconds = window_seconds
        self.events = deque()  # (timestamp, is_error, latency_ms)

    def add_event(self, is_error: bool, latency_ms: float):
        now = time.monotonic()
        self.events.append((now, is_error, latency_ms))
        self._cleanup(now)

    def _cleanup(self, now: float):
        cutoff = now - self.window_seconds
        while self.events and self.events[0][0] < cutoff:
            self.events.popleft()

    def get_stats(self) -> Dict[str, float]:
        now = time.monotonic()
        self._cleanup(now)
        count = len(self.events)
        if count == 0:
            return {
                "sample_count": 0,
                "qps": 0.0,
                "error_rate_pct": 0.0,
                "avg_latency_ms": 0.0,
            }

        errors = sum(1 for _, is_error, _ in self.events if is_error)
        total_latency = sum(lat for _, _, lat in self.events)

        qps = round(count / self.window_seconds, 2)
        error_rate_pct = round((errors / count) * 100.0, 2)
        avg_latency_ms = round(total_latency / count, 2)

        return {
            "sample_count": count,
            "qps": qps,
            "error_rate_pct": error_rate_pct,
            "avg_latency_ms": avg_latency_ms,
        }


def _reason_key(unhealthy_reason: str | None) -> str | None:
    """Strips a trailing measured number from an unhealthy reason."""
    if unhealthy_reason is None:
        return None
    return _TRAILING_NUMBER_RE.sub("", unhealthy_reason)


def _check_ces_thresholds(ces_stats: Dict[str, float]) -> str | None:
    """Returns unhealthy reason when CES rolling metrics exceed limits."""
    if ces_stats["sample_count"] < HEALTH_MIN_SAMPLES:
        return None
    if ces_stats["avg_latency_ms"] > MAX_CES_AVG_LATENCY_MS:
        avg_ms = ces_stats["avg_latency_ms"]
        return f"ces_latency_exceeded_{avg_ms}ms"
    if ces_stats["error_rate_pct"] > MAX_CES_ERROR_RATE_PCT:
        err_pct = ces_stats["error_rate_pct"]
        return f"ces_error_rate_exceeded_{err_pct}%"
    return None


class HealthChecker:
    """Evaluates liveness, readiness, and container draining state."""

    def __init__(self):
        self.is_draining = False
        self._last_readiness: tuple[bool, str | None] | None = None
        self.ces_metrics = RollingMetrics(window_seconds=HEALTH_WINDOW_SECONDS)
        self.genesys_metrics = RollingMetrics(
            window_seconds=HEALTH_WINDOW_SECONDS
        )

    def _emit_readiness_change(
        self, ready: bool, unhealthy_reason: str | None
    ) -> None:
        """Emits `readiness_change` on state transitions (never raises)."""
        state = (ready, _reason_key(unhealthy_reason))
        prev = self._last_readiness
        if state == prev:
            return
        self._last_readiness = state
        if prev is None and ready:
            return
        extra = {
            "log_type": "readiness_change",
            "connectivity_mode": factory.DEFAULT_MODE,
            "ready": ready,
            "unhealthy_reason": unhealthy_reason,
        }
        if ready:
            logger.info("Instance readiness recovered", extra=extra)
        else:
            logger.warning("Instance readiness unhealthy", extra=extra)

    def set_draining(self, *args) -> None:
        """Marks container draining and emits `readiness_change` once."""
        del args
        logger.info(
            "SIGTERM/SIGINT received. Marking container as draining.",
            extra={"log_type": "shutdown"},
        )
        self.is_draining = True
        self._emit_readiness_change(False, "container_draining")

    def record_ces_event(self, latency_ms: float, is_error: bool = False):
        self.ces_metrics.add_event(is_error=is_error, latency_ms=latency_ms)

    def record_genesys_event(self, latency_ms: float, is_error: bool = False):
        self.genesys_metrics.add_event(is_error=is_error, latency_ms=latency_ms)

    async def check_event_loop_lag(self) -> Tuple[bool, float]:
        start = time.monotonic()
        await asyncio.sleep(0)
        elapsed_ms = (time.monotonic() - start) * 1000.0
        return elapsed_ms <= MAX_EVENT_LOOP_LAG_MS, round(elapsed_ms, 2)

    async def check_auth_health(self) -> bool:
        try:
            token = await asyncio.wait_for(
                auth_provider.get_token(), timeout=2.0
            )
            return bool(token)
        except Exception:  # pylint: disable=broad-exception-caught
            return False

    async def evaluate_liveness(self) -> Tuple[bool, Dict]:
        loop_ok, loop_lag_ms = await self.check_event_loop_lag()
        auth_ok = await self.check_auth_health()

        stats = {
            "draining": self.is_draining,
            "event_loop_lag_ms": loop_lag_ms,
            "auth_healthy": auth_ok,
        }

        # Container-local Health Gates ONLY
        if self.is_draining:
            stats["unhealthy_reason"] = "container_draining"
            return False, stats

        if not loop_ok:
            stats["unhealthy_reason"] = (
                f"event_loop_lag_exceeded_{loop_lag_ms}ms"
            )
            return False, stats

        if not auth_ok:
            stats["unhealthy_reason"] = "auth_health_failed"
            return False, stats

        return True, stats

    async def _compute_readiness(self) -> Tuple[bool, Dict]:
        """Evaluates liveness and CES thresholds without emitting logs."""
        is_live, stats = await self.evaluate_liveness()
        ces_stats = self.ces_metrics.get_stats()
        stats["ces_metrics"] = ces_stats
        stats["genesys_metrics"] = self.genesys_metrics.get_stats()
        if not is_live:
            return False, stats
        reason = _check_ces_thresholds(ces_stats)
        if reason is not None:
            stats["unhealthy_reason"] = reason
            return False, stats
        return True, stats

    async def evaluate_readiness(self) -> Tuple[bool, Dict]:
        """Evaluates readiness and logs `readiness_change` on transitions."""
        ready, stats = await self._compute_readiness()
        self._emit_readiness_change(ready, stats.get("unhealthy_reason"))
        return ready, stats


health_checker = HealthChecker()
