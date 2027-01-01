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

"""Controllable monotonic clock with event-driven virtual timers."""

import asyncio
import heapq
import math


async def _yield() -> None:
    fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    asyncio.get_running_loop().call_soon(fut.set_result, None)
    await fut


class FakeClock:
    """Deterministic monotonic clock for hermetic async contract tests."""

    def __init__(self, initial_s: float = 0.0):
        self._now, self._seq = float(initial_s), 0
        self._timers: list[tuple[float, int, asyncio.Future[None]]] = []

    def now(self) -> float:
        """Returns current virtual monotonic seconds."""
        return self._now

    async def sleep(self, delay_s: float) -> None:
        """Suspends until clock advances by `delay_s` seconds."""
        if delay_s < 0:
            raise ValueError(f"delay_s must be >= 0, got {delay_s}")
        if delay_s == 0:
            await _yield()
            return
        fut = asyncio.get_running_loop().create_future()
        self._seq += 1
        heapq.heappush(self._timers, (self._now + delay_s, self._seq, fut))
        await fut

    async def advance(self, seconds: float) -> None:
        """Advances clock by `seconds` and wakes due timers."""
        if seconds < 0:
            raise ValueError(f"seconds must be >= 0, got {seconds}")
        await _yield()
        target = self._now + seconds
        while self._timers and self._timers[0][0] <= target:
            deadline, _, fut = heapq.heappop(self._timers)
            if not fut.done():
                self._now = max(self._now, deadline)
                fut.set_result(None)
                await _yield()
        self._now = target
        await _yield()

    def cancel_pending(self) -> None:
        """Cancels pending sleepers so tasks exit cleanly at teardown."""
        while self._timers:
            heapq.heappop(self._timers)[2].cancel()

    @property
    def pending_timers(self) -> int:
        """Returns number of active sleepers waiting on this clock."""
        return sum(1 for _, _, fut in self._timers if not fut.done())

    @property
    def next_seq(self) -> int:
        """Returns sequence watermark for timers registered after this point."""
        return self._seq + 1

    def timers_at(self, deadline: float, *, min_seq: int = 0) -> int:
        """Returns count of active sleepers scheduled at `deadline`."""
        return sum(
            1
            for due, seq, fut in self._timers
            if seq >= min_seq
            and not fut.done()
            and math.isclose(due, deadline, abs_tol=1e-9)
        )
