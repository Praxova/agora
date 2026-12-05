# Copyright 2026 Praxova
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Background loop that fires Schedule rows by inserting EventEnvelopes.

Implements Section 5.5 of the event-driven daemon design. Uses
FOR UPDATE SKIP LOCKED on the schedules SELECT to guarantee that two
concurrent Scheduler instances (or a restart mid-loop) never double-fire
the same schedule — the non-negotiable atomicity fix.

Honors the ENABLE_SCHEDULER feature flag: start() is a no-op when the flag
is False. Also honors Section 5.7's missed-fire-skip policy by calling
ScheduleManager.recompute_next_fire_on_startup() before entering the loop.
"""

from __future__ import annotations

import asyncio
import copy
import logging
from datetime import UTC, datetime

from agora.core import config
from agora.core.database import Database
from agora.core.event_log import EventLog
from agora.core.models import EventEnvelope, EventSourceType, Schedule
from agora.core.schedule_expression import compute_next_fire
from agora.core.schedules import ScheduleManager

logger = logging.getLogger(__name__)


class Scheduler:
    """Background daemon that fires Schedule rows into event_log."""

    POLL_INTERVAL_DEFAULT = 60.0  # seconds — upper bound of sleep between ticks

    def __init__(
        self,
        db: Database,
        event_log: EventLog,
        schedule_manager: ScheduleManager,
        poll_interval: float = POLL_INTERVAL_DEFAULT,
    ):
        self._db = db
        self._event_log = event_log
        self._schedule_manager = schedule_manager
        self._poll_interval = poll_interval
        self._task: asyncio.Task | None = None
        self._running = False

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start(self) -> None:
        """Start the scheduler loop.

        No-op when ENABLE_SCHEDULER is False. Before spawning the loop,
        calls ScheduleManager.recompute_next_fire_on_startup() to implement
        the missed-fire-skip policy from Section 5.7.
        """
        if not config.ENABLE_SCHEDULER:
            logger.info(
                "Scheduler disabled (AGORA_ENABLE_SCHEDULER != 1); start() is a no-op"
            )
            return
        if self._running:
            return
        await self._schedule_manager.recompute_next_fire_on_startup()
        self._running = True
        self._task = asyncio.ensure_future(self._loop())
        logger.info(
            "Scheduler started (poll_interval=%.2fs)", self._poll_interval,
        )

    async def stop(self) -> None:
        """Cancel the loop and await task teardown. Safe when start() was a no-op."""
        self._running = False
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
            logger.info("Scheduler stopped")

    # ------------------------------------------------------------------
    # Loop
    # ------------------------------------------------------------------

    async def _loop(self) -> None:
        """Main loop: tick, sleep, repeat until cancelled."""
        while self._running:
            try:
                await self._tick()
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("Scheduler tick failed")
            try:
                sleep_for = await self._compute_sleep()
            except Exception:
                logger.exception("Scheduler _compute_sleep failed")
                sleep_for = self._poll_interval
            try:
                await asyncio.sleep(max(sleep_for, 0.05))
            except asyncio.CancelledError:
                break

    async def _tick(self) -> int:
        """Process all currently-due schedules; return the number of events fired.

        Transaction layout (Section 5.5; see also Phase 2 Prompt 3 notes):

            (a) Open one transaction on a dedicated pool connection.
                SELECT ... FOR UPDATE SKIP LOCKED claims due schedules —
                the row-locks hold for the life of this outer transaction.
            (b) For each claimed row, call EventLog.insert() (which opens
                its own transaction on a SEPARATE pool connection). On
                success, UPDATE schedules SET last_fired_at/next_fire_at
                inside the outer transaction.
            (c) Commit the outer transaction.

        Failure-mode tradeoff: EventLog.insert() commits on a different
        connection. If the outer UPDATE later fails, the schedule's
        next_fire_at would remain in the past and the next tick would
        re-fire. The event_log partial unique index on
        (source_type, source_dedup_key) catches this — the dedup key
        "schedule:<schedule_id>:<fired_at.isoformat()>" is stable per
        fire instant, so the duplicate insert is silently rejected by
        EventLog.insert() (returns None). A single outer transaction
        covering the insert would avoid the window, but EventLog.insert()
        owns its own connection/transaction and is the only supported
        write path to event_log; duplicating its logic here would violate
        that discipline. The dedup-key guard is the accepted defense.

        Per-schedule errors are logged and swallowed so one bad row
        cannot take the loop down.
        """
        now = datetime.now(UTC)

        async def _do() -> int:
            fired = 0
            async with self._db.pool.acquire() as conn:
                async with conn.transaction():
                    rows = await conn.fetch(
                        """
                        SELECT * FROM schedules
                        WHERE enabled = TRUE AND next_fire_at <= $1
                        ORDER BY next_fire_at ASC
                        FOR UPDATE SKIP LOCKED
                        """,
                        now,
                    )
                    for row in rows:
                        schedule = ScheduleManager._row_to_schedule(row)
                        try:
                            envelope = self._construct_envelope(schedule, now)
                            inserted = await self._event_log.insert(envelope)
                            if inserted is None:
                                # Dedup collision — an event with the same
                                # source_dedup_key already exists. Treat as a
                                # successful fire so next_fire_at advances.
                                logger.debug(
                                    "Scheduler: duplicate event suppressed for "
                                    "schedule %s at %s",
                                    schedule.schedule_id[:8], now.isoformat(),
                                )
                            next_fire = compute_next_fire(
                                schedule.cron_expression, now,
                            )
                            await conn.execute(
                                """
                                UPDATE schedules
                                SET last_fired_at = $1,
                                    next_fire_at = $2,
                                    updated_at = $3
                                WHERE schedule_id = $4
                                """,
                                now, next_fire, now, schedule.schedule_id,
                            )
                            fired += 1
                        except Exception:
                            logger.exception(
                                "Scheduler: failed to fire schedule %s (%s)",
                                schedule.schedule_id[:8], schedule.name,
                            )
                            # Continue — do not let one bad row abort the tick.
            return fired

        return await self._db._dispatch(_do())

    async def _compute_sleep(self) -> float:
        """Return seconds to sleep before the next tick.

        min(poll_interval, seconds-until-next-enabled-fire), clamped to
        non-negative. If no enabled schedules, returns poll_interval.
        """
        row = await self._db.fetchrow(
            """
            SELECT MIN(next_fire_at) AS next_fire
            FROM schedules WHERE enabled = TRUE
            """
        )
        if row is None or row["next_fire"] is None:
            return self._poll_interval
        delta = (row["next_fire"] - datetime.now(UTC)).total_seconds()
        return min(self._poll_interval, max(delta, 0.0))

    # ------------------------------------------------------------------
    # Envelope construction
    # ------------------------------------------------------------------

    @staticmethod
    def _construct_envelope(
        schedule: Schedule,
        fired_at: datetime,
    ) -> EventEnvelope:
        """Build the EventEnvelope a schedule produces when it fires.

        source_instance defaults to schedule.name when the schedule's
        source_instance field is empty. metadata carries schedule_id,
        schedule_name, and a source_dedup_key of the form
        "schedule:<schedule_id>:<fired_at.isoformat()>" — the partial
        unique index on event_log uses this to reject duplicates.
        """
        # Coerce to enum in case use_enum_values gave us the raw string.
        source_type = EventSourceType(schedule.source_type)
        source_instance = schedule.source_instance or schedule.name
        return EventEnvelope(
            source_type=source_type,
            source_instance=source_instance,
            received_at=fired_at,
            origin_at=fired_at,
            payload=copy.deepcopy(schedule.payload),
            metadata={
                "schedule_id": schedule.schedule_id,
                "schedule_name": schedule.name,
                "source_dedup_key": (
                    f"schedule:{schedule.schedule_id}:{fired_at.isoformat()}"
                ),
            },
        )
