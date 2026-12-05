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

"""Data-access layer for the schedules table.

CRUD plus the missed-fire-skip recompute used by the Scheduler
(Phase 2 Prompt 3) on startup. Does not emit NOTIFY on updates — the
Scheduler polls, it does not listen.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime

from agora.core.database import Database
from agora.core.models import EventSourceType, Schedule
from agora.core.schedule_expression import compute_next_fire

logger = logging.getLogger(__name__)


class ScheduleManager:
    """CRUD for the schedules table plus the startup missed-fire-skip recompute."""

    def __init__(self, db: Database) -> None:
        self._db = db

    # ------------------------------------------------------------------
    # Create / read
    # ------------------------------------------------------------------

    async def create(
        self,
        name: str,
        cron_expression: str,
        source_type: EventSourceType,
        source_instance: str = "",
        payload: dict | None = None,
        owner_agent: str = "",
        enabled: bool = True,
        now: datetime | None = None,
    ) -> Schedule:
        """Create a new schedule.

        Validates ``cron_expression`` by calling compute_next_fire() and uses
        that result as the initial next_fire_at. Invalid expressions raise
        ValueError (propagated from compute_next_fire); no row is inserted.
        """
        now = now or datetime.now(UTC)
        next_fire_at = compute_next_fire(cron_expression, now)

        schedule = Schedule(
            name=name,
            cron_expression=cron_expression,
            source_type=source_type,
            source_instance=source_instance,
            payload=payload or {},
            enabled=enabled,
            next_fire_at=next_fire_at,
            owner_agent=owner_agent,
            created_at=now,
            updated_at=now,
        )
        await self._db.execute(
            """
            INSERT INTO schedules (
                schedule_id, name, cron_expression, source_type,
                source_instance, payload, enabled,
                last_fired_at, next_fire_at, owner_agent,
                created_at, updated_at
            ) VALUES (
                $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12
            )
            """,
            schedule.schedule_id,
            schedule.name,
            schedule.cron_expression,
            str(schedule.source_type),
            schedule.source_instance,
            json.dumps(schedule.payload),
            schedule.enabled,
            schedule.last_fired_at,
            schedule.next_fire_at,
            schedule.owner_agent,
            schedule.created_at,
            schedule.updated_at,
        )
        logger.info(
            "Created schedule %s (%s) next_fire=%s",
            schedule.schedule_id[:8], name, schedule.next_fire_at.isoformat(),
        )
        return schedule

    async def get(self, schedule_id: str) -> Schedule | None:
        row = await self._db.fetchrow(
            "SELECT * FROM schedules WHERE schedule_id = $1", schedule_id,
        )
        return self._row_to_schedule(row) if row else None

    async def list_all(self, enabled_only: bool = False) -> list[Schedule]:
        if enabled_only:
            rows = await self._db.fetch(
                "SELECT * FROM schedules WHERE enabled = TRUE ORDER BY name ASC"
            )
        else:
            rows = await self._db.fetch(
                "SELECT * FROM schedules ORDER BY name ASC"
            )
        return [self._row_to_schedule(r) for r in rows]

    # ------------------------------------------------------------------
    # Update / delete
    # ------------------------------------------------------------------

    async def update(
        self,
        schedule_id: str,
        *,
        name: str | None = None,
        cron_expression: str | None = None,
        source_type: EventSourceType | None = None,
        source_instance: str | None = None,
        payload: dict | None = None,
        owner_agent: str | None = None,
        enabled: bool | None = None,
    ) -> Schedule | None:
        """Update selected fields on a schedule.

        Only non-None fields are updated. If ``cron_expression`` changes,
        next_fire_at is recomputed from the current time. Always bumps
        updated_at. Returns the updated Schedule, or None if not found.
        """
        current = await self.get(schedule_id)
        if current is None:
            return None

        now = datetime.now(UTC)
        new_name = name if name is not None else current.name
        new_expression = (
            cron_expression if cron_expression is not None else current.cron_expression
        )
        new_source_type = (
            str(source_type) if source_type is not None else str(current.source_type)
        )
        new_source_instance = (
            source_instance if source_instance is not None else current.source_instance
        )
        new_payload = payload if payload is not None else current.payload
        new_owner_agent = (
            owner_agent if owner_agent is not None else current.owner_agent
        )
        new_enabled = enabled if enabled is not None else current.enabled

        if cron_expression is not None and cron_expression != current.cron_expression:
            new_next_fire = compute_next_fire(cron_expression, now)
        else:
            new_next_fire = current.next_fire_at

        await self._db.execute(
            """
            UPDATE schedules
            SET name = $1,
                cron_expression = $2,
                source_type = $3,
                source_instance = $4,
                payload = $5,
                enabled = $6,
                next_fire_at = $7,
                owner_agent = $8,
                updated_at = $9
            WHERE schedule_id = $10
            """,
            new_name,
            new_expression,
            new_source_type,
            new_source_instance,
            json.dumps(new_payload),
            new_enabled,
            new_next_fire,
            new_owner_agent,
            now,
            schedule_id,
        )
        return await self.get(schedule_id)

    async def delete(self, schedule_id: str) -> bool:
        status = await self._db.execute(
            "DELETE FROM schedules WHERE schedule_id = $1", schedule_id,
        )
        # asyncpg returns a status string like "DELETE 1"
        return status.endswith(" 1")

    async def enable(self, schedule_id: str) -> bool:
        """Set enabled=True AND recompute next_fire_at from current time."""
        current = await self.get(schedule_id)
        if current is None:
            return False
        now = datetime.now(UTC)
        try:
            next_fire = compute_next_fire(current.cron_expression, now)
        except ValueError:
            logger.warning(
                "Cannot enable schedule %s: invalid expression %r",
                schedule_id, current.cron_expression,
            )
            return False
        await self._db.execute(
            """
            UPDATE schedules
            SET enabled = TRUE, next_fire_at = $1, updated_at = $2
            WHERE schedule_id = $3
            """,
            next_fire, now, schedule_id,
        )
        return True

    async def disable(self, schedule_id: str) -> bool:
        """Set enabled=False; leave next_fire_at unchanged."""
        current = await self.get(schedule_id)
        if current is None:
            return False
        await self._db.execute(
            """
            UPDATE schedules
            SET enabled = FALSE, updated_at = $1
            WHERE schedule_id = $2
            """,
            datetime.now(UTC), schedule_id,
        )
        return True

    async def record_fire(
        self,
        schedule_id: str,
        fired_at: datetime,
        next_fire_at: datetime,
    ) -> None:
        """Stamp last_fired_at and next_fire_at after a successful fire.

        Called by the Scheduler loop (Prompt 3). Does not touch enabled,
        payload, name, etc.
        """
        await self._db.execute(
            """
            UPDATE schedules
            SET last_fired_at = $1, next_fire_at = $2, updated_at = $3
            WHERE schedule_id = $4
            """,
            fired_at, next_fire_at, datetime.now(UTC), schedule_id,
        )

    # ------------------------------------------------------------------
    # Missed-fire-skip (Section 5.7)
    # ------------------------------------------------------------------

    async def recompute_next_fire_on_startup(
        self,
        now: datetime | None = None,
    ) -> int:
        """Implement the missed-fire-skip policy from Section 5.7.

        For every enabled schedule whose next_fire_at is <= now, recompute
        next_fire_at from ``now`` using compute_next_fire(). Disabled
        schedules are left alone, even if their next_fire_at is in the past.

        Invalid expressions encountered here are logged and skipped — a bad
        row should not abort startup. Returns the number of schedules
        successfully recomputed.
        """
        now = now or datetime.now(UTC)
        rows = await self._db.fetch(
            """
            SELECT schedule_id, cron_expression
            FROM schedules
            WHERE enabled = TRUE AND next_fire_at <= $1
            """,
            now,
        )
        updated = 0
        for row in rows:
            schedule_id = row["schedule_id"]
            expression = row["cron_expression"]
            try:
                next_fire = compute_next_fire(expression, now)
            except ValueError as exc:
                logger.warning(
                    "Skipping recompute for schedule %s: %s",
                    schedule_id, exc,
                )
                continue
            await self._db.execute(
                """
                UPDATE schedules
                SET next_fire_at = $1, updated_at = $2
                WHERE schedule_id = $3
                """,
                next_fire, now, schedule_id,
            )
            updated += 1
        if updated:
            logger.info("Recomputed next_fire_at for %d schedule(s) on startup", updated)
        return updated

    # ------------------------------------------------------------------
    # Row conversion
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_schedule(row) -> Schedule:
        payload = row["payload"]
        if isinstance(payload, str):
            payload = json.loads(payload or "{}")
        return Schedule(
            schedule_id=row["schedule_id"],
            name=row["name"],
            cron_expression=row["cron_expression"],
            source_type=row["source_type"],
            source_instance=row["source_instance"],
            payload=payload,
            enabled=row["enabled"],
            last_fired_at=row["last_fired_at"],
            next_fire_at=row["next_fire_at"],
            owner_agent=row["owner_agent"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )
