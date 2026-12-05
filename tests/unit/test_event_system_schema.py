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

"""Schema tests for the event-driven daemon architecture (Phase 1, Prompt 1).

Verifies that the nine new tables exist, their key constraints are enforced,
cleanup_test() drops them, and that repeat calls to connect() are idempotent.
"""

from __future__ import annotations

import asyncpg
import pytest


NEW_TABLES = [
    "event_log",
    "dispatch_rules",
    "schedules",
    "agent_executions",
    "triage_rules",
    "notification_log",
    "agent_thread_memory",
    "agent_tasks",
    "agent_facts",
]


async def _table_exists(db, table: str) -> bool:
    row = await db.fetchval(
        """
        SELECT 1
        FROM information_schema.tables
        WHERE table_schema = 'public' AND table_name = $1
        """,
        table,
    )
    return row is not None


class TestTablesExist:
    @pytest.mark.parametrize("table", NEW_TABLES)
    async def test_table_created(self, db, table):
        assert await _table_exists(db, table), f"{table} should exist after connect()"


class TestEventLogDedupIndex:
    async def test_duplicate_dedup_key_raises(self, db):
        await db.execute(
            """
            INSERT INTO event_log (event_id, source_type, source_instance, source_dedup_key)
            VALUES ($1, $2, $3, $4)
            """,
            "evt-1",
            "email",
            "inbox-1",
            "dedup-abc",
        )
        with pytest.raises(asyncpg.UniqueViolationError):
            await db.execute(
                """
                INSERT INTO event_log (event_id, source_type, source_instance, source_dedup_key)
                VALUES ($1, $2, $3, $4)
                """,
                "evt-2",
                "email",
                "inbox-2",
                "dedup-abc",
            )

    async def test_null_dedup_keys_do_not_collide(self, db):
        await db.execute(
            """
            INSERT INTO event_log (event_id, source_type, source_instance, source_dedup_key)
            VALUES ($1, $2, $3, NULL)
            """,
            "evt-a",
            "webhook",
            "hook-1",
        )
        await db.execute(
            """
            INSERT INTO event_log (event_id, source_type, source_instance, source_dedup_key)
            VALUES ($1, $2, $3, NULL)
            """,
            "evt-b",
            "webhook",
            "hook-2",
        )
        count = await db.fetchval(
            "SELECT COUNT(*) FROM event_log WHERE source_type = 'webhook'"
        )
        assert count == 2

    async def test_same_dedup_key_different_source_type_allowed(self, db):
        await db.execute(
            """
            INSERT INTO event_log (event_id, source_type, source_instance, source_dedup_key)
            VALUES ($1, $2, $3, $4)
            """,
            "evt-x",
            "email",
            "inbox-1",
            "shared-key",
        )
        await db.execute(
            """
            INSERT INTO event_log (event_id, source_type, source_instance, source_dedup_key)
            VALUES ($1, $2, $3, $4)
            """,
            "evt-y",
            "discord",
            "channel-1",
            "shared-key",
        )


class TestThreadMemoryUniqueConstraint:
    async def test_duplicate_agent_thread_raises(self, db):
        await db.execute(
            """
            INSERT INTO agent_thread_memory
                (thread_memory_id, agent_id, thread_key, thread_source_type)
            VALUES ($1, $2, $3, $4)
            """,
            "mem-1",
            "agent-a",
            "thread-42",
            "email",
        )
        with pytest.raises(asyncpg.UniqueViolationError):
            await db.execute(
                """
                INSERT INTO agent_thread_memory
                    (thread_memory_id, agent_id, thread_key, thread_source_type)
                VALUES ($1, $2, $3, $4)
                """,
                "mem-2",
                "agent-a",
                "thread-42",
                "email",
            )

    async def test_different_agents_same_thread_allowed(self, db):
        await db.execute(
            """
            INSERT INTO agent_thread_memory
                (thread_memory_id, agent_id, thread_key, thread_source_type)
            VALUES ($1, $2, $3, $4)
            """,
            "mem-a",
            "agent-a",
            "thread-42",
            "email",
        )
        await db.execute(
            """
            INSERT INTO agent_thread_memory
                (thread_memory_id, agent_id, thread_key, thread_source_type)
            VALUES ($1, $2, $3, $4)
            """,
            "mem-b",
            "agent-b",
            "thread-42",
            "email",
        )


class TestCleanupDropsNewTables:
    async def test_cleanup_drops_all_nine(self, db):
        for table in NEW_TABLES:
            assert await _table_exists(db, table)

        await db.cleanup_test()

        for table in NEW_TABLES:
            assert not await _table_exists(db, table), (
                f"{table} should have been dropped by cleanup_test()"
            )


class TestIdempotentConnect:
    async def test_second_connect_does_not_raise(self, db):
        await db.connect()
        for table in NEW_TABLES:
            assert await _table_exists(db, table)
