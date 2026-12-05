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

"""Event log data-access layer for Agora's event-driven daemon architecture.

All inserts to the ``event_log`` table must go through ``EventLog.insert()``.
Direct SQL inserts bypass NOTIFY emission and dedup logic.

This class follows the same patterns as ``MessageBus`` and uses the same
``Database`` helper methods. It does not acquire connections directly,
except for ``insert()`` where NOTIFY must be emitted within the same
transaction as the INSERT — this is the only justified exception.
"""

from __future__ import annotations

import json
import logging

from agora.core.database import Database
from agora.core.models import EventEnvelope, EventProcessingStatus

logger = logging.getLogger(__name__)


class EventLog:
    """Data-access layer for the event_log table.

    All inserts to ``event_log`` must go through this class.
    Direct SQL inserts bypass the NOTIFY emission and dedup logic.

    Usage::

        event_log = EventLog(db)
        envelope = EventEnvelope(
            source_type=EventSourceType.EMAIL,
            source_instance="ceo@praxova.ai",
            payload={"subject": "Hello"},
        )
        inserted = await event_log.insert(envelope)

    The ``insert()`` method:
    1. Checks for duplicates using source_type + source_dedup_key (if present).
    2. Inserts the envelope into ``event_log``.
    3. Emits NOTIFY agora_new_event with the event_id as payload, within the
       same transaction as the insert.
    """

    NOTIFY_CHANNEL = "agora_new_event"

    def __init__(self, db: Database) -> None:
        self._db = db

    # ------------------------------------------------------------------
    # Insert (the only write path for event_log)
    # ------------------------------------------------------------------

    async def insert(self, envelope: EventEnvelope) -> EventEnvelope | None:
        """Persist an EventEnvelope and emit NOTIFY.

        Performs dedup check before insert: if source_dedup_key is present
        in the envelope's metadata and a row with the same (source_type,
        source_dedup_key) already exists, returns None without inserting.
        The caller should treat None as "duplicate, already handled."

        On successful insert, emits ``NOTIFY agora_new_event, '<event_id>'``
        within the same transaction so that notification and durability
        are consistent — the NOTIFY fires only if the INSERT commits.

        Args:
            envelope: The EventEnvelope to persist.

        Returns:
            The envelope if inserted, None if duplicate.

        Raises:
            Exception: Propagates database errors (connection failure, etc.)
        """
        # Implementation note: this method cannot use self._db.execute()
        # because NOTIFY must be issued within the same transaction as the
        # INSERT. We acquire a connection directly from the pool — the only
        # justified exception to the "use helper methods" rule. We still
        # route through self._db._dispatch() for QtAsyncio compatibility.

        async def _do() -> EventEnvelope | None:
            async with self._db.pool.acquire() as conn:
                async with conn.transaction():
                    # Dedup check
                    dedup_key = envelope.source_dedup_key
                    if dedup_key is not None:
                        existing = await conn.fetchval(
                            """
                            SELECT event_id FROM event_log
                            WHERE source_type = $1
                              AND source_dedup_key = $2
                            LIMIT 1
                            """,
                            str(envelope.source_type),
                            dedup_key,
                        )
                        if existing:
                            logger.debug(
                                "Duplicate event skipped: source_type=%s dedup_key=%s",
                                envelope.source_type,
                                dedup_key,
                            )
                            return None

                    # Insert
                    await conn.execute(
                        """
                        INSERT INTO event_log (
                            event_id, source_type, source_instance,
                            received_at, origin_at, thread_key,
                            intended_agent, priority, payload, metadata,
                            processing_status, source_dedup_key
                        ) VALUES (
                            $1, $2, $3, $4, $5, $6,
                            $7, $8, $9, $10, $11, $12
                        )
                        """,
                        envelope.event_id,
                        str(envelope.source_type),
                        envelope.source_instance,
                        envelope.received_at,
                        envelope.origin_at,
                        envelope.thread_key,
                        envelope.intended_agent,
                        str(envelope.priority),
                        json.dumps(envelope.payload),
                        json.dumps(envelope.metadata),
                        str(envelope.processing_status),
                        dedup_key,
                    )

                    # NOTIFY within transaction — fires only if INSERT commits.
                    # Use pg_notify() with a parameter so the event_id is safely
                    # escaped (event_ids are UUIDs, but this is defense in depth).
                    await conn.execute(
                        "SELECT pg_notify($1, $2)",
                        self.NOTIFY_CHANNEL,
                        envelope.event_id,
                    )

                    logger.debug(
                        "Event inserted and NOTIFY emitted: event_id=%s source=%s:%s",
                        envelope.event_id,
                        envelope.source_type,
                        envelope.source_instance,
                    )
                    return envelope

        return await self._db._dispatch(_do())

    # ------------------------------------------------------------------
    # Read methods
    # ------------------------------------------------------------------

    async def get_by_id(self, event_id: str) -> EventEnvelope | None:
        """Retrieve a single event by its ID. Returns None if not found."""
        row = await self._db.fetchrow(
            "SELECT * FROM event_log WHERE event_id = $1",
            event_id,
        )
        return self._row_to_envelope(row) if row else None

    async def get_pending(
        self,
        limit: int = 100,
        priority: str | None = None,
    ) -> list[EventEnvelope]:
        """Return events with status 'received', ordered by priority then received_at.

        Priority order: high > normal > low. Within the same priority, FIFO
        (oldest first).

        Args:
            limit: Maximum events to return.
            priority: Filter to a specific priority level if provided.
        """
        if priority is not None:
            rows = await self._db.fetch(
                """
                SELECT * FROM event_log
                WHERE processing_status = 'received'
                  AND priority = $1
                ORDER BY
                    CASE priority
                        WHEN 'high' THEN 1
                        WHEN 'normal' THEN 2
                        WHEN 'low' THEN 3
                        ELSE 4
                    END,
                    received_at ASC
                LIMIT $2
                """,
                priority,
                limit,
            )
        else:
            rows = await self._db.fetch(
                """
                SELECT * FROM event_log
                WHERE processing_status = 'received'
                ORDER BY
                    CASE priority
                        WHEN 'high' THEN 1
                        WHEN 'normal' THEN 2
                        WHEN 'low' THEN 3
                        ELSE 4
                    END,
                    received_at ASC
                LIMIT $1
                """,
                limit,
            )
        return [self._row_to_envelope(r) for r in rows]

    async def mark_status(
        self,
        event_id: str,
        status: EventProcessingStatus,
        metadata_update: dict | None = None,
    ) -> None:
        """Transition an event's processing_status.

        Optionally merges additional fields into the event's metadata JSON.
        Use metadata_update for recording reasons (e.g. {"ignored_reason": "no_route"}).

        Args:
            event_id: Target event.
            status: New status value.
            metadata_update: If provided, merged into existing metadata (not replaced).
        """
        if metadata_update:
            row = await self._db.fetchrow(
                "SELECT metadata FROM event_log WHERE event_id = $1",
                event_id,
            )
            if row:
                existing = json.loads(row["metadata"] or "{}")
                existing.update(metadata_update)
                await self._db.execute(
                    """
                    UPDATE event_log
                    SET processing_status = $1, metadata = $2
                    WHERE event_id = $3
                    """,
                    str(status),
                    json.dumps(existing),
                    event_id,
                )
        else:
            await self._db.execute(
                "UPDATE event_log SET processing_status = $1 WHERE event_id = $2",
                str(status),
                event_id,
            )

    # ------------------------------------------------------------------
    # Row conversion
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_envelope(row) -> EventEnvelope:
        """Convert an asyncpg Row to an EventEnvelope."""
        return EventEnvelope(
            event_id=row["event_id"],
            source_type=row["source_type"],
            source_instance=row["source_instance"],
            received_at=row["received_at"],
            origin_at=row["origin_at"],
            thread_key=row["thread_key"],
            intended_agent=row["intended_agent"],
            priority=row["priority"],
            payload=json.loads(row["payload"] or "{}"),
            metadata=json.loads(row["metadata"] or "{}"),
            processing_status=row["processing_status"],
        )
