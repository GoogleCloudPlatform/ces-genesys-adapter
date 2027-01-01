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

"""Paces agent audio to Genesys at real-time speed.

Genesys plays whatever it receives, so sending a whole utterance at once
fills its buffer and makes barge-in slow. The pacer keeps about
`PRIME_MS` of audio queued in Genesys and then sends what has played since
the previous send.

Every queued chunk carries the barge-in epoch it was queued in. A barge-in
increments the epoch, so audio from before the barge-in is never sent, even
if it was already dequeued or in flight.
"""

import asyncio
from collections.abc import Awaitable, Callable
import logging
import time
from typing import Any

import websockets
import websockets.exceptions

from src import audio
from src.backends import base

logger = logging.getLogger(__name__)

SAMPLE_RATE_HZ = audio.SAMPLE_RATE_HZ  # PCMU: one byte per sample.
SEND_INTERVAL_S = 0.28
MAX_CHUNK_BYTES = 16000  # Safety cap; the protocol limit is 64 KiB.
PRIME_MS = 500  # Cushion kept in Genesys to absorb jitter.
PRIME_BYTES = PRIME_MS * SAMPLE_RATE_HZ // 1000
MIN_FRAME_BYTES = 160  # 20 ms; smaller sends are deferred.
_QUEUE_GET_TIMEOUT_S = 0.05
_IDLE_SLEEP_S = 0.01


def _caller_cancelled() -> bool:
    """Returns True when the awaiting task itself is being cancelled."""
    current = asyncio.current_task()
    return current is not None and current.cancelling() > 0


class OutboundPacer:
    """Queues agent audio and sends it to Genesys at real-time pace."""

    def __init__(
        self,
        send: Callable[[bytes], Awaitable[None]],
        sink_open: Callable[[], bool],
        log_extra: base.LogExtra,
        on_error: Callable[[str], Awaitable[None]],
        *,
        clock: Callable[[], float] = time.monotonic,
    ):
        """Initializes pacer with send sink, logger builder, and clock."""
        self._send = send
        self._sink_open = sink_open
        self._log_extra = log_extra
        self._on_error = on_error
        self._clock = clock
        self._queue: asyncio.Queue[tuple[int, bytes]] = asyncio.Queue()
        self._buffer = bytearray()
        self._epoch = 0
        self._primed = False
        self._turn_active = False
        self._turn_first_audio_at: float | None = None
        self._turn_playout_end: float | None = None
        self._prime_hold_started_at: float | None = None
        self._stop_event = asyncio.Event()
        self._stopped = False
        self._task: asyncio.Task[None] | None = None
        # Loop time at which everything sent so far will have played.
        self._playout_end = 0.0
        self._playback_completed = asyncio.Event()
        # Set once no more audio will be queued: the send loop then exits as
        # soon as everything queued has been sent.
        self.end_of_stream = False

    @property
    def epoch(self) -> int:
        """The current barge-in epoch."""
        return self._epoch

    @property
    def queued_bytes(self) -> int:
        """Bytes waiting in the send buffer (excluding the queue)."""
        return len(self._buffer)

    @property
    def queued_chunks(self) -> int:
        """Chunks waiting in the queue."""
        return self._queue.qsize()

    @property
    def is_running(self) -> bool:
        """Whether the pacer send loop task is currently running."""
        return self._task is not None and not self._task.done()

    def start(self) -> None:
        """Starts the send loop as a task."""
        self._task = asyncio.create_task(self.run())

    def enqueue(self, chunk: bytes) -> None:
        """Queues agent audio for sending.

        Args:
          chunk: PCMU audio at 8 kHz.
        """
        self._queue.put_nowait((self._epoch, chunk))

    def on_playback_completed(self) -> None:
        """Records that Genesys reported `playback_completed`."""
        self._playback_completed.set()

    def on_turn_complete(self) -> None:
        """Marks agent turn complete so trailing silence skips underrun log."""
        self._turn_active = False
        self._turn_first_audio_at = None
        self._turn_playout_end = None

    def record_turn_first_audio(self, received_at: float) -> None:
        """Records arrival timestamp of first audio chunk in a new turn."""
        if not self._turn_active:
            self._turn_active = True
            self._turn_first_audio_at = received_at
            self._turn_playout_end = None

    def _compute_purge_ms(self, received_at: float) -> int:
        """Computes non-negative barge-in purge latency in milliseconds."""
        return max(0, int((self._clock() - received_at) * 1000))

    def _record_underrun_if_needed(self, now: float) -> None:
        """Emits `pacer_underrun` warning when mid-turn playout ran dry."""
        if not self._turn_active or self._turn_playout_end is None:
            return
        gap_ms = int((now - self._turn_playout_end) * 1000)
        if gap_ms > 0:
            logger.warning(
                "Pacer underrun during agent turn",
                extra=self._log_extra("pacer_underrun", {"gap_ms": gap_ms}),
            )

    def _take_prime_hold_s(self) -> float:
        """Returns elapsed priming hold seconds and clears hold anchor."""
        if self._prime_hold_started_at is None:
            return 0.0
        hold_s = max(0.0, self._clock() - self._prime_hold_started_at)
        self._prime_hold_started_at = None
        return hold_s

    def _log_prime(self, chunk_size: int, hold_s: float) -> None:
        """Logs `ces_pacer_prime` with first-audio latency less hold."""
        first_audio_ms: int | None = None
        if self._turn_first_audio_at is not None:
            raw_s = (self._clock() - self._turn_first_audio_at) - hold_s
            first_audio_ms = max(0, int(raw_s * 1000))
            self._turn_first_audio_at = None
        logger.info(
            "Pacer priming Genesys buffer",
            extra=self._log_extra(
                "ces_pacer_prime",
                {"chunk_size": chunk_size, "first_audio_ms": first_audio_ms},
            ),
        )

    def _update_turn_playout_end(self, sent_bytes: int) -> None:
        """Advances estimated turn playout end on the injected clock."""
        if not self._turn_active:
            return
        now = self._clock()
        base_end = (
            self._turn_playout_end
            if self._turn_playout_end is not None
            else now
        )
        self._turn_playout_end = max(base_end, now) + (
            sent_bytes / SAMPLE_RATE_HZ
        )

    def _begin_prime_send(self, is_priming_send: bool) -> float:
        """Captures prime hold and marks primed once send is not deferred."""
        if not is_priming_send:
            return 0.0
        self._primed = True
        return self._take_prime_hold_s()

    def _reset_for_barge_in(self) -> None:
        """Resets epoch, priming, and turn state on barge-in."""
        self._epoch += 1
        self._primed = False
        self._prime_hold_started_at = None
        self.on_turn_complete()

    def clear_for_barge_in(self, received_at: float | None = None) -> None:
        """Purges queue/buffer, bumps epoch, and logs barge-in clear."""
        anchor = received_at if received_at is not None else self._clock()
        self._reset_for_barge_in()
        cleared_chunks = self._drain_queue()
        cleared_bytes = len(self._buffer)
        self._buffer.clear()
        fields = {
            "cleared_queue_chunks": cleared_chunks,
            "cleared_buffer_bytes": cleared_bytes,
            "epoch": self._epoch,
            "purge_ms": self._compute_purge_ms(anchor),
        }
        logger.info(
            "Cleared audio output queue and pacer buffer due to"
            " InterruptionSignal",
            extra=self._log_extra("ces_recv_interruption_clear", fields),
        )

    async def cancel_task(self) -> None:
        """Cancels the send loop, keeping queued audio for a restart."""
        if self._task is None or self._task.done():
            return
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            if _caller_cancelled():
                raise

    async def wait_drained(self) -> None:
        """Lets the send loop finish what is queued, then waits for it.

        The loop exits once everything is sent, when the pacer is stopped,
        or when the Genesys socket closes, so this never waits forever.
        """
        self.end_of_stream = True
        if self._task is None:
            return
        try:
            await self._task
        except Exception as err:  # pylint: disable=broad-exception-caught
            logger.error(
                "Error waiting for pacer to drain: %s",
                err,
                exc_info=True,
                extra=self._log_extra("ces_finalize_error", None),
            )

    async def _cancel_waiters(
        self, tasks: tuple[asyncio.Task[Any], ...]
    ) -> None:
        """Cancels pending helper tasks and awaits them without masking."""
        live = [task for task in tasks if not task.done()]
        for task in live:
            task.cancel()
        if live:
            await asyncio.wait(live)

    async def _race_until(
        self,
        waiters: tuple[asyncio.Task[Any], ...],
        timeout_s: float,
        sleep: Callable[[float], Awaitable[None]],
    ) -> bool:
        """Waits for any waiter or `timeout_s`; returns True if timed out."""
        timer = asyncio.create_task(sleep(timeout_s))
        all_tasks = (*waiters, timer)
        try:
            done, _ = await asyncio.wait(
                all_tasks, return_when=asyncio.FIRST_COMPLETED
            )
            return timer in done and not any(t in done for t in waiters)
        finally:
            await self._cancel_waiters(all_tasks)

    async def _wait_drained_bounded(
        self,
        total_timeout_s: float | None,
        sleep: Callable[[float], Awaitable[None]],
    ) -> bool:
        """Drains send loop within `total_timeout_s`; False if timed out."""
        if total_timeout_s is None:
            await self.wait_drained()
            return True
        waiter = asyncio.create_task(self.wait_drained())
        timed_out = await self._race_until(
            (waiter,), max(0.0, total_timeout_s), sleep
        )
        if timed_out:
            await self.stop()
        return not timed_out

    def _playout_wait_s(self, cap_s: float) -> float:
        """Returns remaining playout wait bounded by `cap_s`."""
        if self._stopped or self._playback_completed.is_set():
            return 0.0
        return min(self._playout_end - self._clock(), cap_s)

    async def _wait_playout_bounded(
        self,
        wait_s: float,
        sleep: Callable[[float], Awaitable[None]],
    ) -> None:
        """Waits for playback_completed, stop, or `wait_s` on `sleep`."""
        done_ev = asyncio.create_task(self._playback_completed.wait())
        stop_ev = asyncio.create_task(self._stop_event.wait())
        await self._race_until((done_ev, stop_ev), wait_s, sleep)
        logger.info(
            "Agent audio drained before disconnect",
            extra=self._log_extra(
                "pacer_playback_drained",
                {"playback_completed": self._playback_completed.is_set()},
            ),
        )

    async def drain_and_wait(
        self,
        cap_s: float,
        *,
        total_timeout_s: float | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        """Sends queued audio, then waits for playout within caps on clock."""
        if self._stopped:
            return
        if not await self._wait_drained_bounded(total_timeout_s, sleep):
            return
        wait_s = self._playout_wait_s(cap_s)
        if wait_s <= 0:
            return
        await self._wait_playout_bounded(wait_s, sleep)

    async def _cancel_loop_task(self) -> None:
        # A pacer error can lead to stop() being called from the pacer task
        # itself; it must not cancel or await itself.
        task = self._task
        if task is None or task is asyncio.current_task():
            return
        task.cancel()
        try:
            await self._await_cancelled_task(task)
        finally:
            self._task = None

    async def _await_cancelled_task(self, task: asyncio.Task[None]) -> None:
        try:
            await task
        except asyncio.CancelledError:
            if _caller_cancelled():
                raise
            logger.info(
                "Pacer task cancelled as expected",
                extra=self._log_extra("ces_pacer_stop", None),
            )
        except Exception:  # pylint: disable=broad-exception-caught
            logger.error(
                "Error during pacer task cancellation",
                exc_info=True,
                extra=self._log_extra("ces_pacer_error", None),
            )

    def _clear_outbound_queue(self) -> None:
        self._buffer.clear()
        cleared = self._drain_queue()
        if cleared:
            logger.info(
                "Audio OUTBOUND queue cleared: discarded %s chunks",
                cleared,
                extra=self._log_extra(
                    "ces_pacer_stop", {"cleared_count": cleared}
                ),
            )
            return
        logger.info(
            "Audio OUTBOUND queue is empty",
            extra=self._log_extra("ces_pacer_stop", None),
        )

    async def stop(self) -> None:
        """Stops the send loop and discards all queued audio; idempotent."""
        if self._stopped:
            return
        self._stopped = True
        logger.info(
            "Stopping audio pacer and clearing queues",
            extra=self._log_extra("ces_pacer_stop", None),
        )
        self._stop_event.set()
        try:
            await self._cancel_loop_task()
        finally:
            self._clear_outbound_queue()

    def _drain_queue(self) -> int:
        cleared = 0
        while not self._queue.empty():
            try:
                self._queue.get_nowait()
                self._queue.task_done()
            except (asyncio.QueueEmpty, ValueError):
                break
            cleared += 1
        return cleared

    async def run(self) -> None:
        """Runs the send loop until stopped, drained or the sink closes."""
        logger.info(
            "Starting audio pacer for Genesys",
            extra=self._log_extra("ces_pacer_start", None),
        )
        self._buffer.clear()
        self._primed = False
        try:
            await self._send_loop()
        except asyncio.CancelledError:
            logger.info(
                "Pacer task cancelled",
                extra=self._log_extra("ces_pacer_cancelled", None),
            )
            raise
        except websockets.exceptions.ConnectionClosed:
            logger.info(
                "Genesys websocket connection closed, pacer stopped",
                extra=self._log_extra("ces_pacer_connection_closed", None),
            )
        except Exception as err:  # pylint: disable=broad-exception-caught
            logger.error(
                "Unexpected error in pacer",
                exc_info=True,
                extra=self._log_extra("ces_pacer_error", None),
            )
            await self._on_error(f"Pacer Error: {err}")
        logger.info(
            "Audio pacer for Genesys stopped",
            extra=self._log_extra("ces_pacer_stopped", None),
        )

    async def _fill_buffer(self) -> None:
        try:
            epoch, chunk = await asyncio.wait_for(
                self._queue.get(), timeout=_QUEUE_GET_TIMEOUT_S
            )
        except asyncio.TimeoutError:
            return  # No new audio; the caller checks whether to send.
        try:
            self._queue.task_done()
        except ValueError:
            pass  # The queue was cleared by stop().
        if epoch != self._epoch:
            logger.debug(
                "Pacer dropped audio queued before a barge-in",
                extra=self._log_extra(
                    "pacer_stale_drop", {"audio_size": len(chunk)}
                ),
            )
            return
        if not chunk:
            return
        self._buffer.extend(chunk)
        if logger.isEnabledFor(logging.DEBUG):
            logger.debug(
                "Pacer added to buffer",
                extra=self._log_extra(
                    "ces_pacer_buffer", {"buffer_size": len(self._buffer)}
                ),
            )

    async def _send_loop(self) -> None:
        loop = asyncio.get_running_loop()
        last_send_time = loop.time()
        while not self._stop_event.is_set():
            if self.end_of_stream and self._queue.empty() and not self._buffer:
                logger.info(
                    "Audio queue drained after endSession, stopping pacer.",
                    extra=self._log_extra("ces_pacer_drained", None),
                )
                return
            await self._fill_buffer()
            now = loop.time()
            elapsed = now - last_send_time

            if not self._buffer:
                self._prime_hold_started_at = None
                if self._primed:
                    logger.info(
                        "Pacer buffer became empty, resetting primed state",
                        extra=self._log_extra("ces_pacer_empty", None),
                    )
                    self._primed = False
                await asyncio.sleep(_IDLE_SLEEP_S)
                continue
            if not self._primed and self._prime_hold_started_at is None:
                self._prime_hold_started_at = self._clock()
            if elapsed < SEND_INTERVAL_S:
                continue
            if not self._sink_open():
                logger.warning(
                    "Genesys WS unavailable or closed, breaking pacer loop",
                    extra=self._log_extra("ces_pacer_discard", None),
                )
                self._buffer.clear()
                return

            is_priming_send = not self._primed
            if is_priming_send:
                chunk_size = min(PRIME_BYTES, len(self._buffer))
            else:
                # Send the audio that should have played since the last send.
                chunk_size = min(
                    int(elapsed * SAMPLE_RATE_HZ),
                    len(self._buffer),
                    MAX_CHUNK_BYTES,
                )
            if chunk_size <= 0:
                continue
            if (
                chunk_size < MIN_FRAME_BYTES
                and not self.end_of_stream
                and elapsed < SEND_INTERVAL_S * 2
            ):
                # Avoid tiny frames, but flush a trailing remainder that has
                # waited long enough (end of utterance).
                await asyncio.sleep(_IDLE_SLEEP_S)
                continue
            prime_hold_s = self._begin_prime_send(is_priming_send)
            if not await self._send_chunk(chunk_size):
                return
            if is_priming_send:
                self._log_prime(chunk_size, prime_hold_s)
                last_send_time = now
            else:
                last_send_time += chunk_size / SAMPLE_RATE_HZ

    def _finish_sent_chunk(self, epoch: int, chunk_size: int) -> None:
        """Removes sent bytes and advances playout end on the injected clock."""
        if epoch != self._epoch:
            return
        del self._buffer[:chunk_size]
        now = self._clock()
        self._playout_end = max(self._playout_end, now) + (
            chunk_size / SAMPLE_RATE_HZ
        )
        self._update_turn_playout_end(chunk_size)
        self._playback_completed.clear()
        if logger.isEnabledFor(logging.DEBUG):
            logger.debug(
                "Pacer sent to Genesys",
                extra=self._log_extra(
                    "ces_pacer_send", {"audio_size": chunk_size}
                ),
            )

    async def _send_chunk(self, chunk_size: int) -> bool:
        epoch = self._epoch
        self._record_underrun_if_needed(self._clock())
        try:
            await self._send(bytes(self._buffer[:chunk_size]))
        except websockets.exceptions.ConnectionClosed:
            logger.warning(
                "Genesys WS closed during send",
                extra=self._log_extra("ces_pacer_send_error", None),
            )
            return False
        except Exception:  # pylint: disable=broad-exception-caught
            logger.error(
                "Error sending audio to Genesys",
                exc_info=True,
                extra=self._log_extra("ces_pacer_send_error", None),
            )
            return False
        self._finish_sent_chunk(epoch, chunk_size)
        return True
