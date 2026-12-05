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

"""Tests for EventLog data-access class (Phase 1, Prompt 3).

Covers: insert (basic + dedup + NOTIFY), get_by_id, get_pending (ordering/filtering),
mark_status, and the ENABLE_EVENT_SYSTEM feature flag.
"""

from __future__ import annotations

import asyncio
import importlib
import os
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg
import pytest

from agora.core.event_log import EventLog
from agora.core.models import (
    EventEnvelope,
    EventPriority,
    EventProcessingStatus,
    EventSourceType,
)

from tests.conftest import TEST_DATABASE_URL


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def event_log(db):
    return EventLog(db)


# ---------------------------------------------------------------------------
# insert() — basic
# ---------------------------------------------------------------------------


class TestInsertBasic:
    async def test_insert_returns_envelope(self, event_log):
        env = EventEnvelope(
            source_type=EventSourceType.EMAIL,
            source_instance="inbox-1",
        )
        result = await event_log.insert(env)
        assert result is not None
        assert result.event_id == env.event_id

    async def test_insert_is_retrievable(self, event_log):
        env = EventEnvelope(
            source_type=EventSourceType.DISCORD,
            source_instance="channel-7",
            payload={"text": "hello"},
        )
        await event_log.insert(env)

        fetched = await event_log.get_by_id(env.event_id)
        assert fetched is not None
        assert fetched.event_id == env.event_id
        assert fetched.source_type == EventSourceType.DISCORD
        assert fetched.source_instance == "channel-7"
        assert fetched.payload == {"text": "hello"}

    async def test_processing_status_defaults_to_received(self, event_log):
        env = EventEnvelope(
            source_type=EventSourceType.EMAIL,
            source_instance="inbox-1",
        )
        await event_log.insert(env)
        fetched = await event_log.get_by_id(env.event_id)
        assert fetched.processing_status == EventProcessingStatus.RECEIVED


# ---------------------------------------------------------------------------
# insert() — dedup
# ---------------------------------------------------------------------------


class TestInsertDedup:
    async def test_duplicate_dedup_key_returns_none(self, event_log, db):
        first = EventEnvelope(
            source_type=EventSourceType.EMAIL,
            source_instance="inbox-1",
            metadata={"source_dedup_key": "test-key-1"},
        )
        second = EventEnvelope(
            source_type=EventSourceType.EMAIL,
            source_instance="inbox-2",
            metadata={"source_dedup_key": "test-key-1"},
        )

        r1 = await event_log.insert(first)
        r2 = await event_log.insert(second)

        assert r1 is not None
        assert r2 is None

        count = await db.fetchval(
            "SELECT COUNT(*) FROM event_log WHERE source_dedup_key = $1",
            "test-key-1",
        )
        assert count == 1

    async def test_null_dedup_keys_not_deduplicated(self, event_log, db):
        first = EventEnvelope(
            source_type=EventSourceType.EMAIL,
            source_instance="inbox-a",
        )
        second = EventEnvelope(
            source_type=EventSourceType.EMAIL,
            source_instance="inbox-b",
        )
        r1 = await event_log.insert(first)
        r2 = await event_log.insert(second)

        assert r1 is not None
        assert r2 is not None

        count = await db.fetchval(
            "SELECT COUNT(*) FROM event_log WHERE source_type = 'email'"
        )
        assert count == 2

    async def test_same_key_different_source_types_allowed(self, event_log):
        a = EventEnvelope(
            source_type=EventSourceType.EMAIL,
            source_instance="inbox-1",
            metadata={"source_dedup_key": "shared"},
        )
        b = EventEnvelope(
            source_type=EventSourceType.DISCORD,
            source_instance="channel-1",
            metadata={"source_dedup_key": "shared"},
        )
        assert await event_log.insert(a) is not None
        assert await event_log.insert(b) is not None


# ---------------------------------------------------------------------------
# insert() — NOTIFY
#
# Manual REPL verification (Phase 1 Prompt 3 acceptance criterion):
#
#   from agora.core.database import Database
#   from agora.core.event_log import EventLog
#   from agora.core.models import EventEnvelope, EventSourceType
#   import asyncio
#
#   async def test():
#       db = Database()
#       await db.connect()
#       log = EventLog(db)
#       env = EventEnvelope(source_type=EventSourceType.EMAIL,
#                           source_instance="test@example.com")
#       result = await log.insert(env)
#       print("Inserted:", result.event_id)
#       await db.close()
#
#   asyncio.run(test())
#
# Output observed:
#   Inserted: af5ff3ac-7a8b-434a-9bf1-36696ae51e78
#
# Then: docker exec agora-postgres psql -U agora -d agora -c \
#       "SELECT event_id, source_type, source_instance, processing_status FROM event_log;"
#
#   event_id                             | source_type | source_instance  | processing_status
#   af5ff3ac-7a8b-434a-9bf1-36696ae51e78 | email       | test@example.com | received
#   (1 row)
#
# The row was then cleaned up manually. The automated test below verifies NOTIFY
# delivery by subscribing a side-connection listener before inserting.
# ---------------------------------------------------------------------------


class TestInsertNotify:
    async def test_insert_emits_notify(self, event_log):
        listener = await asyncpg.connect(TEST_DATABASE_URL)
        received: list[str] = []
        arrived = asyncio.Event()

        def _cb(_conn, _pid, _channel, payload):
            received.append(payload)
            arrived.set()

        try:
            await listener.add_listener(EventLog.NOTIFY_CHANNEL, _cb)

            env = EventEnvelope(
                source_type=EventSourceType.WEBHOOK,
                source_instance="hook-42",
            )
            result = await event_log.insert(env)
            assert result is not None

            await asyncio.wait_for(arrived.wait(), timeout=2.0)

            assert len(received) == 1
            assert received[0] == env.event_id
        finally:
            try:
                await listener.remove_listener(EventLog.NOTIFY_CHANNEL, _cb)
            except Exception:
                pass
            await listener.close()


# ---------------------------------------------------------------------------
# get_by_id
# ---------------------------------------------------------------------------


class TestGetById:
    async def test_missing_returns_none(self, event_log):
        assert await event_log.get_by_id("does-not-exist") is None

    async def test_returns_envelope_for_existing(self, event_log):
        env = EventEnvelope(
            source_type=EventSourceType.EMAIL,
            source_instance="inbox-1",
            thread_key="t-1",
            intended_agent="engineering-manager",
            payload={"k": "v"},
            metadata={"trace": "x"},
        )
        await event_log.insert(env)

        fetched = await event_log.get_by_id(env.event_id)
        assert fetched is not None
        assert fetched.event_id == env.event_id
        assert fetched.thread_key == "t-1"
        assert fetched.intended_agent == "engineering-manager"
        assert fetched.payload == {"k": "v"}
        assert fetched.metadata == {"trace": "x"}


# ---------------------------------------------------------------------------
# get_pending
# ---------------------------------------------------------------------------


class TestGetPending:
    async def test_empty_returns_empty_list(self, event_log):
        result = await event_log.get_pending()
        assert result == []

    async def test_only_received_status_returned(self, event_log):
        received_env = EventEnvelope(
            source_type=EventSourceType.EMAIL, source_instance="a"
        )
        dispatched_env = EventEnvelope(
            source_type=EventSourceType.EMAIL, source_instance="b"
        )
        ignored_env = EventEnvelope(
            source_type=EventSourceType.EMAIL, source_instance="c"
        )
        await event_log.insert(received_env)
        await event_log.insert(dispatched_env)
        await event_log.insert(ignored_env)

        await event_log.mark_status(
            dispatched_env.event_id, EventProcessingStatus.DISPATCHED
        )
        await event_log.mark_status(
            ignored_env.event_id, EventProcessingStatus.IGNORED
        )

        pending = await event_log.get_pending()
        ids = {e.event_id for e in pending}
        assert ids == {received_env.event_id}

    async def test_priority_ordering(self, event_log):
        high = EventEnvelope(
            source_type=EventSourceType.EMAIL,
            source_instance="h",
            priority=EventPriority.HIGH,
        )
        low = EventEnvelope(
            source_type=EventSourceType.EMAIL,
            source_instance="l",
            priority=EventPriority.LOW,
        )
        normal = EventEnvelope(
            source_type=EventSourceType.EMAIL,
            source_instance="n",
            priority=EventPriority.NORMAL,
        )
        # Insert in non-priority order: high, low, normal
        await event_log.insert(high)
        await event_log.insert(low)
        await event_log.insert(normal)

        pending = await event_log.get_pending()
        priorities = [e.priority for e in pending]
        assert priorities == [
            EventPriority.HIGH,
            EventPriority.NORMAL,
            EventPriority.LOW,
        ]

    async def test_fifo_within_same_priority(self, event_log):
        now = datetime.now(UTC)
        a = EventEnvelope(
            source_type=EventSourceType.EMAIL,
            source_instance="a",
            received_at=now - timedelta(seconds=30),
        )
        b = EventEnvelope(
            source_type=EventSourceType.EMAIL,
            source_instance="b",
            received_at=now - timedelta(seconds=20),
        )
        c = EventEnvelope(
            source_type=EventSourceType.EMAIL,
            source_instance="c",
            received_at=now - timedelta(seconds=10),
        )
        # Insert out of received_at order
        await event_log.insert(c)
        await event_log.insert(a)
        await event_log.insert(b)

        pending = await event_log.get_pending()
        instances = [e.source_instance for e in pending]
        assert instances == ["a", "b", "c"]

    async def test_limit_parameter(self, event_log):
        for i in range(5):
            await event_log.insert(
                EventEnvelope(
                    source_type=EventSourceType.EMAIL,
                    source_instance=f"inst-{i}",
                )
            )
        pending = await event_log.get_pending(limit=2)
        assert len(pending) == 2

    async def test_priority_filter(self, event_log):
        await event_log.insert(
            EventEnvelope(
                source_type=EventSourceType.EMAIL,
                source_instance="h",
                priority=EventPriority.HIGH,
            )
        )
        await event_log.insert(
            EventEnvelope(
                source_type=EventSourceType.EMAIL,
                source_instance="n",
                priority=EventPriority.NORMAL,
            )
        )
        high_only = await event_log.get_pending(priority="high")
        assert len(high_only) == 1
        assert high_only[0].priority == EventPriority.HIGH


# ---------------------------------------------------------------------------
# mark_status
# ---------------------------------------------------------------------------


class TestMarkStatus:
    async def test_changes_status(self, event_log):
        env = EventEnvelope(
            source_type=EventSourceType.EMAIL,
            source_instance="a",
        )
        await event_log.insert(env)

        await event_log.mark_status(env.event_id, EventProcessingStatus.DISPATCHED)
        fetched = await event_log.get_by_id(env.event_id)
        assert fetched.processing_status == EventProcessingStatus.DISPATCHED

    async def test_metadata_merge_preserves_existing(self, event_log):
        env = EventEnvelope(
            source_type=EventSourceType.EMAIL,
            source_instance="a",
            metadata={"trace": "t-1", "source": "imap"},
        )
        await event_log.insert(env)

        await event_log.mark_status(
            env.event_id,
            EventProcessingStatus.IGNORED,
            metadata_update={"ignored_reason": "no_route"},
        )
        fetched = await event_log.get_by_id(env.event_id)
        assert fetched.processing_status == EventProcessingStatus.IGNORED
        assert fetched.metadata == {
            "trace": "t-1",
            "source": "imap",
            "ignored_reason": "no_route",
        }

    async def test_metadata_update_overrides_same_key(self, event_log):
        env = EventEnvelope(
            source_type=EventSourceType.EMAIL,
            source_instance="a",
            metadata={"reason": "initial"},
        )
        await event_log.insert(env)

        await event_log.mark_status(
            env.event_id,
            EventProcessingStatus.FAILED,
            metadata_update={"reason": "updated"},
        )
        fetched = await event_log.get_by_id(env.event_id)
        assert fetched.metadata == {"reason": "updated"}

    async def test_nonexistent_event_id_is_silent_noop(self, event_log):
        # Should not raise
        await event_log.mark_status("does-not-exist", EventProcessingStatus.FAILED)
        await event_log.mark_status(
            "does-not-exist",
            EventProcessingStatus.FAILED,
            metadata_update={"x": "y"},
        )


# ---------------------------------------------------------------------------
# Feature flag
# ---------------------------------------------------------------------------


class TestFeatureFlag:
    def test_defaults_false_when_env_absent(self, monkeypatch):
        monkeypatch.delenv("AGORA_ENABLE_EVENT_SYSTEM", raising=False)
        # Re-import to re-evaluate the module-level constant
        from agora.core import config as config_module
        reloaded = importlib.reload(config_module)
        assert reloaded.ENABLE_EVENT_SYSTEM is False
        assert reloaded.paths.enable_event_system is False

    def test_enabled_when_env_set_to_1(self, monkeypatch):
        monkeypatch.setenv("AGORA_ENABLE_EVENT_SYSTEM", "1")
        from agora.core import config as config_module
        reloaded = importlib.reload(config_module)
        assert reloaded.ENABLE_EVENT_SYSTEM is True
        assert reloaded.paths.enable_event_system is True

    def test_disabled_when_env_set_to_other_value(self, monkeypatch):
        monkeypatch.setenv("AGORA_ENABLE_EVENT_SYSTEM", "true")
        from agora.core import config as config_module
        reloaded = importlib.reload(config_module)
        assert reloaded.ENABLE_EVENT_SYSTEM is False


# ---------------------------------------------------------------------------
# Core package export
# ---------------------------------------------------------------------------


def test_event_log_importable_from_agora_core():
    from agora.core import EventLog as Exported

    assert Exported is EventLog
