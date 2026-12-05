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

"""Inter-Agent Message Bus.

Handles publishing, subscribing, queuing, and delivering messages
between agents. Uses PostgreSQL for persistence so messages survive
across sessions.

The bus uses four static message types (query, response, artifact,
notification) that never change. New agents and capabilities are
added without touching the bus protocol.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime

from agora.core.database import Database
from agora.core.models import (
    ApprovalAction,
    ApprovalAudit,
    BusMessage,
    DeliveryStatus,
    MessageType,
)

logger = logging.getLogger(__name__)


class MessageBus:
    """PostgreSQL-backed inter-agent message bus."""

    def __init__(self, db: Database):
        self.db = db

    async def publish(self, message: BusMessage) -> BusMessage:
        """Publish a message to the bus."""
        await self.db.execute(
            """INSERT INTO bus_messages
               (message_id, message_type, source_agent, target_agent,
                subject, content, correlation_id, metadata, status, created_at)
               VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)""",
            message.message_id,
            message.message_type.value,
            message.source_agent,
            message.target_agent,
            message.subject,
            message.content,
            message.correlation_id,
            json.dumps(message.metadata),
            message.status.value,
            message.created_at,
        )
        logger.info(
            "Published %s from %s → %s: %s",
            message.message_type.value,
            message.source_agent,
            message.target_agent,
            message.subject,
        )
        return message

    async def get_pending(self, agent_id: str) -> list[BusMessage]:
        """Get all queued messages for an agent (not yet delivered)."""
        rows = await self.db.fetch(
            """SELECT * FROM bus_messages
               WHERE target_agent = $1 AND status = 'queued'
               ORDER BY created_at ASC""",
            agent_id,
        )
        return [self._row_to_message(row) for row in rows]

    async def mark_delivered(self, message_id: str) -> None:
        """Mark a message as delivered to the target agent."""
        now = datetime.now(UTC)
        await self.db.execute(
            "UPDATE bus_messages SET status = $1, delivered_at = $2 WHERE message_id = $3",
            DeliveryStatus.DELIVERED.value, now, message_id,
        )

    async def mark_read(self, message_id: str) -> None:
        """Mark a message as read/processed by the target agent."""
        now = datetime.now(UTC)
        await self.db.execute(
            "UPDATE bus_messages SET status = $1, read_at = $2 WHERE message_id = $3",
            DeliveryStatus.READ.value, now, message_id,
        )

    # -----------------------------------------------------------------
    # Human-in-the-loop approval (3.4)
    # -----------------------------------------------------------------

    async def get_pending_approval(self) -> list[BusMessage]:
        """Get all messages awaiting human approval."""
        rows = await self.db.fetch(
            """SELECT * FROM bus_messages
               WHERE status = 'pending_approval'
               ORDER BY created_at ASC""",
        )
        return [self._row_to_message(row) for row in rows]

    async def get_pending_approval_count(self) -> int:
        """Fast count of messages awaiting approval."""
        row = await self.db.fetchrow(
            "SELECT COUNT(*) AS count FROM bus_messages WHERE status = 'pending_approval'"
        )
        return row["count"]

    async def approve_message(self, message_id: str) -> BusMessage | None:
        """Approve a pending message — sets status to QUEUED for delivery."""
        msg = await self._get_message(message_id)
        if msg is None or msg.status != DeliveryStatus.PENDING_APPROVAL:
            return None

        audit = ApprovalAudit(
            message_id=message_id,
            action=ApprovalAction.APPROVED,
            original_content=msg.content,
        )
        await self._save_audit(audit)
        await self.db.execute(
            "UPDATE bus_messages SET status = $1 WHERE message_id = $2",
            DeliveryStatus.QUEUED.value, message_id,
        )
        logger.info("Approved message %s (%s → %s)", message_id,
                     msg.source_agent, msg.target_agent)
        msg.status = DeliveryStatus.QUEUED
        return msg

    async def reject_message(self, message_id: str, reason: str = "") -> BusMessage | None:
        """Reject a pending message — sets status to REJECTED."""
        msg = await self._get_message(message_id)
        if msg is None or msg.status != DeliveryStatus.PENDING_APPROVAL:
            return None

        audit = ApprovalAudit(
            message_id=message_id,
            action=ApprovalAction.REJECTED,
            original_content=msg.content,
            reason=reason,
        )
        await self._save_audit(audit)
        await self.db.execute(
            "UPDATE bus_messages SET status = $1 WHERE message_id = $2",
            DeliveryStatus.REJECTED.value, message_id,
        )
        logger.info("Rejected message %s (%s → %s): %s", message_id,
                     msg.source_agent, msg.target_agent, reason or "(no reason)")
        msg.status = DeliveryStatus.REJECTED
        return msg

    async def edit_and_approve_message(
        self, message_id: str, new_content: str
    ) -> BusMessage | None:
        """Edit a pending message's content, then approve it."""
        msg = await self._get_message(message_id)
        if msg is None or msg.status != DeliveryStatus.PENDING_APPROVAL:
            return None

        audit = ApprovalAudit(
            message_id=message_id,
            action=ApprovalAction.EDITED,
            original_content=msg.content,
            edited_content=new_content,
        )
        await self._save_audit(audit)
        await self.db.execute(
            "UPDATE bus_messages SET content = $1, status = $2 WHERE message_id = $3",
            new_content, DeliveryStatus.QUEUED.value, message_id,
        )
        logger.info("Edited & approved message %s (%s → %s)",
                     message_id, msg.source_agent, msg.target_agent)
        msg.content = new_content
        msg.status = DeliveryStatus.QUEUED
        return msg

    async def get_audit_trail(self, message_id: str) -> list[ApprovalAudit]:
        """Get the approval audit trail for a specific message."""
        rows = await self.db.fetch(
            """SELECT * FROM approval_audit
               WHERE message_id = $1
               ORDER BY timestamp ASC""",
            message_id,
        )
        return [
            ApprovalAudit(
                audit_id=row["audit_id"],
                message_id=row["message_id"],
                action=ApprovalAction(row["action"]),
                original_content=row["original_content"],
                edited_content=row["edited_content"],
                reason=row["reason"],
                timestamp=row["timestamp"],
            )
            for row in rows
        ]

    async def _get_message(self, message_id: str) -> BusMessage | None:
        """Fetch a single message by ID."""
        row = await self.db.fetchrow(
            "SELECT * FROM bus_messages WHERE message_id = $1",
            message_id,
        )
        return self._row_to_message(row) if row else None

    async def _save_audit(self, audit: ApprovalAudit) -> None:
        """Persist an approval audit record."""
        await self.db.execute(
            """INSERT INTO approval_audit
               (audit_id, message_id, action, original_content,
                edited_content, reason, timestamp)
               VALUES ($1, $2, $3, $4, $5, $6, $7)""",
            audit.audit_id,
            audit.message_id,
            audit.action.value,
            audit.original_content,
            audit.edited_content,
            audit.reason,
            audit.timestamp,
        )

    async def get_history(
        self,
        agent_id: str | None = None,
        message_type: MessageType | None = None,
        limit: int = 50,
    ) -> list[BusMessage]:
        """Get message history with optional filters."""
        conditions = []
        params: list = []
        idx = 1

        if agent_id:
            conditions.append(f"(source_agent = ${idx} OR target_agent = ${idx + 1})")
            params.extend([agent_id, agent_id])
            idx += 2
        if message_type:
            conditions.append(f"message_type = ${idx}")
            params.append(message_type.value)
            idx += 1

        where = " AND ".join(conditions) if conditions else "TRUE"
        params.append(limit)

        query = f"""SELECT * FROM bus_messages
                    WHERE {where}
                    ORDER BY created_at DESC
                    LIMIT ${idx}"""

        rows = await self.db.fetch(query, *params)
        return [self._row_to_message(row) for row in rows]

    async def get_stats(self) -> dict:
        """Get summary statistics for the bus."""
        rows = await self.db.fetch(
            "SELECT status, COUNT(*) AS count FROM bus_messages GROUP BY status"
        )
        return {row["status"]: row["count"] for row in rows}

    @staticmethod
    def _row_to_message(row) -> BusMessage:
        """Convert a database row (asyncpg.Record) to a BusMessage."""
        return BusMessage(
            message_id=row["message_id"],
            message_type=MessageType(row["message_type"]),
            source_agent=row["source_agent"],
            target_agent=row["target_agent"],
            subject=row["subject"],
            content=row["content"],
            correlation_id=row["correlation_id"],
            metadata=json.loads(row["metadata"]),
            status=DeliveryStatus(row["status"]),
            created_at=row["created_at"],
            delivered_at=row["delivered_at"],
            read_at=row["read_at"],
        )
