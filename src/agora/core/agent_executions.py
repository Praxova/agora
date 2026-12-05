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

"""Data-access layer for the agent_executions table.

Used by the AgentRuntime to bracket each wake-up (record_start /
record_end) and by the Dispatcher to enforce MAX_ACTIVE serialization
and the per-agent daily cost ceiling.

On dispatcher startup, reset_orphaned_on_startup() closes out any
rows whose process died before record_end could run (Section 5.7).
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, time

from agora.core.database import Database
from agora.core.models import AgentExecution, AgentExecutionStatus

logger = logging.getLogger(__name__)


class AgentExecutionManager:
    """CRUD + serialization/cost helpers for the agent_executions table."""

    def __init__(self, db: Database) -> None:
        self._db = db

    # ------------------------------------------------------------------
    # Write path — record_start / record_end
    # ------------------------------------------------------------------

    async def record_start(
        self,
        agent_id: str,
        *,
        triggering_event_id: str | None = None,
        metadata: dict | None = None,
        now: datetime | None = None,
    ) -> AgentExecution:
        """Open a new execution row with status=ACTIVE and cost_incurred=0.0."""
        started_at = now or datetime.now(UTC)
        execution = AgentExecution(
            agent_id=agent_id,
            triggering_event_id=triggering_event_id,
            started_at=started_at,
            status=AgentExecutionStatus.ACTIVE,
            cost_incurred=0.0,
            metadata=metadata or {},
        )
        await self._db.execute(
            """
            INSERT INTO agent_executions (
                execution_id, agent_id, triggering_event_id,
                started_at, ended_at, status, cost_incurred, metadata
            ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
            """,
            execution.execution_id,
            execution.agent_id,
            execution.triggering_event_id,
            execution.started_at,
            None,
            str(execution.status),
            execution.cost_incurred,
            json.dumps(execution.metadata),
        )
        logger.debug(
            "record_start: execution=%s agent=%s event=%s",
            execution.execution_id[:8],
            agent_id,
            (triggering_event_id or "-")[:8],
        )
        return execution

    async def record_end(
        self,
        execution_id: str,
        status: AgentExecutionStatus,
        *,
        cost_incurred: float = 0.0,
        metadata_update: dict | None = None,
        now: datetime | None = None,
    ) -> AgentExecution | None:
        """Close an execution row with a final status and recorded cost.

        If ``metadata_update`` is provided, it is merged into the existing
        metadata (not replaced). Returns the updated row, or None if the
        id is unknown.
        """
        ended_at = now or datetime.now(UTC)
        row = await self._db.fetchrow(
            "SELECT metadata FROM agent_executions WHERE execution_id = $1",
            execution_id,
        )
        if row is None:
            return None

        existing_metadata = row["metadata"]
        if isinstance(existing_metadata, str):
            existing_metadata = json.loads(existing_metadata or "{}")
        if metadata_update:
            existing_metadata.update(metadata_update)

        await self._db.execute(
            """
            UPDATE agent_executions
            SET ended_at = $1,
                status = $2,
                cost_incurred = $3,
                metadata = $4
            WHERE execution_id = $5
            """,
            ended_at,
            str(status),
            float(cost_incurred),
            json.dumps(existing_metadata),
            execution_id,
        )
        logger.debug(
            "record_end: execution=%s status=%s cost=%.4f",
            execution_id[:8], str(status), float(cost_incurred),
        )
        return await self.get(execution_id)

    # ------------------------------------------------------------------
    # Read path
    # ------------------------------------------------------------------

    async def get(self, execution_id: str) -> AgentExecution | None:
        row = await self._db.fetchrow(
            "SELECT * FROM agent_executions WHERE execution_id = $1",
            execution_id,
        )
        return self._row_to_execution(row) if row else None

    async def list_active(self) -> list[AgentExecution]:
        """Return active executions (ended_at IS NULL), oldest first."""
        rows = await self._db.fetch(
            """
            SELECT * FROM agent_executions
            WHERE ended_at IS NULL
            ORDER BY started_at ASC
            """
        )
        return [self._row_to_execution(r) for r in rows]

    async def list_recent(
        self,
        *,
        limit: int = 50,
        agent_id: str | None = None,
    ) -> list[AgentExecution]:
        """Most recent executions, newest first, optionally per-agent.

        Read-only view for Mission Control's executions table. Orders
        by ``started_at DESC`` so the freshest wake-ups surface first;
        ``agent_id`` narrows to a single agent when given.
        """
        if agent_id is not None:
            rows = await self._db.fetch(
                """
                SELECT * FROM agent_executions
                WHERE agent_id = $1
                ORDER BY started_at DESC
                LIMIT $2
                """,
                agent_id, limit,
            )
        else:
            rows = await self._db.fetch(
                """
                SELECT * FROM agent_executions
                ORDER BY started_at DESC
                LIMIT $1
                """,
                limit,
            )
        return [self._row_to_execution(r) for r in rows]

    async def count_active(self) -> int:
        """Number of executions with ended_at IS NULL (MAX_ACTIVE gate)."""
        count = await self._db.fetchval(
            "SELECT COUNT(*) FROM agent_executions WHERE ended_at IS NULL"
        )
        return int(count or 0)

    # ------------------------------------------------------------------
    # Recovery — orphan cleanup (Section 5.7)
    # ------------------------------------------------------------------

    async def reset_orphaned_on_startup(
        self,
        *,
        now: datetime | None = None,
    ) -> int:
        """Close out orphaned active executions on startup.

        Per Section 5.7: rows with ``status='active'`` AND ``ended_at IS
        NULL`` represent executions whose process died before record_end
        could run. Mark them ``status='failed'`` with ``ended_at=now`` and
        merge ``{"orphan_reason": "dispatcher_restart"}`` into metadata.

        Rows whose ``ended_at`` is already set are NOT reset, even if
        their ``status`` is still ``'active'`` — the end-timestamp is the
        truth signal.

        Returns the number of rows updated.
        """
        ended_at = now or datetime.now(UTC)
        rows = await self._db.fetch(
            """
            SELECT execution_id, metadata
            FROM agent_executions
            WHERE ended_at IS NULL AND status = 'active'
            """
        )
        updated = 0
        for row in rows:
            metadata = row["metadata"]
            if isinstance(metadata, str):
                metadata = json.loads(metadata or "{}")
            metadata["orphan_reason"] = "dispatcher_restart"
            await self._db.execute(
                """
                UPDATE agent_executions
                SET status = 'failed',
                    ended_at = $1,
                    metadata = $2
                WHERE execution_id = $3
                """,
                ended_at,
                json.dumps(metadata),
                row["execution_id"],
            )
            updated += 1
        if updated:
            logger.info(
                "reset_orphaned_on_startup: closed %d orphaned execution(s)", updated,
            )
        return updated

    # ------------------------------------------------------------------
    # Daily cost accounting (Section 5.2 / 4.5)
    # ------------------------------------------------------------------

    async def daily_cost_for_agent(
        self,
        agent_id: str,
        *,
        now: datetime | None = None,
    ) -> float:
        """Sum cost_incurred for this agent over the current UTC day.

        Counts rows whose started_at is within [UTC midnight of ``now``,
        ``now``]. Includes still-active rows (their partial cost counts),
        matching Section 5.2's gate semantics. Returns 0.0 if no rows.
        """
        now = now or datetime.now(UTC)
        day_start = datetime.combine(now.date(), time.min, tzinfo=UTC)
        total = await self._db.fetchval(
            """
            SELECT COALESCE(SUM(cost_incurred), 0.0)
            FROM agent_executions
            WHERE agent_id = $1
              AND started_at >= $2
              AND started_at <= $3
            """,
            agent_id, day_start, now,
        )
        return float(total or 0.0)

    # ------------------------------------------------------------------
    # Row conversion
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_execution(row) -> AgentExecution:
        metadata = row["metadata"]
        if isinstance(metadata, str):
            metadata = json.loads(metadata or "{}")
        return AgentExecution(
            execution_id=row["execution_id"],
            agent_id=row["agent_id"],
            triggering_event_id=row["triggering_event_id"],
            started_at=row["started_at"],
            ended_at=row["ended_at"],
            status=row["status"],
            cost_incurred=float(row["cost_incurred"] or 0.0),
            metadata=metadata,
        )
