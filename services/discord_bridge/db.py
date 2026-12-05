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

"""
Database layer for the Agora Discord Bridge.
Manages the routing table mapping Discord threads → Agora agents.
Uses the same PostgreSQL instance as Agora.
"""

import json
import logging
import uuid
from datetime import UTC, datetime
from typing import Optional

import asyncpg

from .models import RoutingEntry

logger = logging.getLogger(__name__)

CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS discord_routing (
    thread_id        BIGINT PRIMARY KEY,
    agent_id         TEXT NOT NULL,
    product          TEXT NOT NULL,
    version          TEXT NOT NULL,
    channel_id       BIGINT NOT NULL,
    is_bug_channel   BOOLEAN NOT NULL DEFAULT FALSE,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    closed_at        TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_discord_routing_agent
    ON discord_routing (agent_id)
    WHERE closed_at IS NULL;
"""


class BridgeDB:
    """Async PostgreSQL connection pool for the bridge routing table."""

    def __init__(self, db_url: str):
        self._db_url = db_url
        self._pool: Optional[asyncpg.Pool] = None

    async def connect(self) -> None:
        self._pool = await asyncpg.create_pool(self._db_url, min_size=2, max_size=5)
        async with self._pool.acquire() as conn:
            await conn.execute(CREATE_TABLE_SQL)
        logger.info("Discord bridge DB connected and schema ready")

    async def close(self) -> None:
        if self._pool:
            await self._pool.close()

    async def register_thread(self, entry: RoutingEntry) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO discord_routing
                    (thread_id, agent_id, product, version, channel_id, is_bug_channel, created_at)
                VALUES ($1, $2, $3, $4, $5, $6, $7)
                ON CONFLICT (thread_id) DO NOTHING
                """,
                entry.thread_id, entry.agent_id, entry.product, entry.version,
                entry.channel_id, entry.is_bug_channel, entry.created_at,
            )

    async def lookup_thread(self, thread_id: int) -> Optional[RoutingEntry]:
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT thread_id, agent_id, product, version, channel_id,
                       is_bug_channel, created_at, closed_at
                FROM discord_routing
                WHERE thread_id = $1 AND closed_at IS NULL
                """,
                thread_id,
            )
        if row is None:
            return None
        return RoutingEntry(**dict(row))

    async def close_thread(self, thread_id: int) -> bool:
        async with self._pool.acquire() as conn:
            result = await conn.execute(
                "UPDATE discord_routing SET closed_at = NOW() WHERE thread_id = $1 AND closed_at IS NULL",
                thread_id,
            )
        return result == "UPDATE 1"

    async def list_active_sessions(self, agent_id: Optional[str] = None) -> list[RoutingEntry]:
        async with self._pool.acquire() as conn:
            if agent_id:
                rows = await conn.fetch(
                    """SELECT thread_id, agent_id, product, version, channel_id,
                              is_bug_channel, created_at, closed_at
                       FROM discord_routing WHERE closed_at IS NULL AND agent_id = $1
                       ORDER BY created_at DESC""",
                    agent_id,
                )
            else:
                rows = await conn.fetch(
                    """SELECT thread_id, agent_id, product, version, channel_id,
                              is_bug_channel, created_at, closed_at
                       FROM discord_routing WHERE closed_at IS NULL
                       ORDER BY created_at DESC"""
                )
        return [RoutingEntry(**dict(row)) for row in rows]

    async def publish_to_bus(
        self,
        source_agent: str,
        target_agent: str,
        subject: str,
        content: str,
        metadata: dict,
        message_type: str = "query",
    ) -> str:
        """
        Write a message directly to the Agora bus_messages table.

        V1: Direct DB write — same Postgres instance as Agora.
        V2 (future): Replace with POST to Agora REST API for multi-node support.

        Returns the generated message_id.
        """
        message_id = str(uuid.uuid4())
        created_at = datetime.now(UTC)

        async with self._pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO bus_messages
                    (message_id, message_type, source_agent, target_agent,
                     subject, content, correlation_id, metadata, status, created_at)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
                """,
                message_id,
                message_type,
                source_agent,
                target_agent,
                subject,
                content,
                None,                      # correlation_id
                json.dumps(metadata),      # metadata as JSON string (matches Agora convention)
                "queued",
                created_at,
            )

        logger.info(
            "Published to Agora bus: %s → %s | %s (id: %s)",
            source_agent, target_agent, subject, message_id,
        )
        return message_id
