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

"""Tests for the Inter-Agent Message Bus."""

import pytest

from agora.core.bus import MessageBus
from agora.core.models import BusMessage, DeliveryStatus, MessageType


# db and bus fixtures inherited from conftest.py


def make_query(source: str = "agent-a", target: str = "agent-b", **kwargs) -> BusMessage:
    """Helper to create a query message with sensible defaults."""
    defaults = dict(
        message_type=MessageType.QUERY,
        source_agent=source,
        target_agent=target,
        subject="Test query",
        content="This is a test query.",
    )
    defaults.update(kwargs)
    return BusMessage(**defaults)


class TestPublish:
    async def test_publish_creates_message(self, bus):
        msg = make_query()
        result = await bus.publish(msg)
        assert result.message_id == msg.message_id
        assert result.status == DeliveryStatus.QUEUED

    async def test_publish_persists_to_db(self, bus, db):
        msg = make_query()
        await bus.publish(msg)

        async with db.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT COUNT(*) as cnt FROM bus_messages"
            )
        assert row["cnt"] == 1

    async def test_publish_multiple_messages(self, bus):
        for i in range(5):
            await bus.publish(make_query(subject=f"Query {i}"))

        stats = await bus.get_stats()
        assert stats.get("queued", 0) == 5


class TestPending:
    async def test_get_pending_for_target(self, bus):
        await bus.publish(make_query(target="agent-b"))
        await bus.publish(make_query(target="agent-b"))
        await bus.publish(make_query(target="agent-c"))  # Different target

        pending = await bus.get_pending("agent-b")
        assert len(pending) == 2

    async def test_get_pending_empty(self, bus):
        pending = await bus.get_pending("agent-b")
        assert pending == []

    async def test_pending_ordered_by_time(self, bus):
        msg1 = make_query(subject="First")
        msg2 = make_query(subject="Second")
        msg3 = make_query(subject="Third")
        await bus.publish(msg1)
        await bus.publish(msg2)
        await bus.publish(msg3)

        pending = await bus.get_pending("agent-b")
        subjects = [m.subject for m in pending]
        assert subjects == ["First", "Second", "Third"]


class TestDelivery:
    async def test_mark_delivered(self, bus):
        msg = make_query()
        await bus.publish(msg)
        await bus.mark_delivered(msg.message_id)

        # Should no longer appear in pending
        pending = await bus.get_pending("agent-b")
        assert len(pending) == 0

    async def test_mark_read(self, bus):
        msg = make_query()
        await bus.publish(msg)
        await bus.mark_delivered(msg.message_id)
        await bus.mark_read(msg.message_id)

        # Verify via history
        history = await bus.get_history()
        assert history[0].status == DeliveryStatus.READ
        assert history[0].read_at is not None

    async def test_delivered_not_in_pending(self, bus):
        msg1 = make_query(subject="Delivered")
        msg2 = make_query(subject="Still queued")
        await bus.publish(msg1)
        await bus.publish(msg2)
        await bus.mark_delivered(msg1.message_id)

        pending = await bus.get_pending("agent-b")
        assert len(pending) == 1
        assert pending[0].subject == "Still queued"


class TestHistory:
    async def test_history_returns_all(self, bus):
        await bus.publish(make_query(subject="Msg 1"))
        await bus.publish(make_query(subject="Msg 2"))

        history = await bus.get_history()
        assert len(history) == 2

    async def test_history_filter_by_agent(self, bus):
        await bus.publish(make_query(source="agent-a", target="agent-b"))
        await bus.publish(make_query(source="agent-c", target="agent-d"))

        history = await bus.get_history(agent_id="agent-a")
        assert len(history) == 1

    async def test_history_filter_by_type(self, bus):
        await bus.publish(make_query())
        await bus.publish(
            BusMessage(
                message_type=MessageType.NOTIFICATION,
                source_agent="agent-a",
                target_agent="agent-b",
                subject="FYI",
                content="Something happened",
            )
        )

        queries = await bus.get_history(message_type=MessageType.QUERY)
        assert len(queries) == 1

        notifs = await bus.get_history(message_type=MessageType.NOTIFICATION)
        assert len(notifs) == 1

    async def test_history_limit(self, bus):
        for i in range(10):
            await bus.publish(make_query(subject=f"Msg {i}"))

        history = await bus.get_history(limit=3)
        assert len(history) == 3

    async def test_history_newest_first(self, bus):
        await bus.publish(make_query(subject="Older"))
        await bus.publish(make_query(subject="Newer"))

        history = await bus.get_history()
        assert history[0].subject == "Newer"


class TestCorrelation:
    async def test_query_response_correlation(self, bus):
        query = make_query(source="agent-a", target="agent-b", subject="Need info")
        await bus.publish(query)

        response = BusMessage(
            message_type=MessageType.RESPONSE,
            source_agent="agent-b",
            target_agent="agent-a",
            subject="Here's the info",
            content="The answer is 42.",
            correlation_id=query.message_id,
        )
        await bus.publish(response)

        # Both should be in history
        history = await bus.get_history()
        assert len(history) == 2

        # Response should link back to query
        resp = [m for m in history if m.message_type == MessageType.RESPONSE][0]
        assert resp.correlation_id == query.message_id


class TestStats:
    async def test_stats_empty(self, bus):
        stats = await bus.get_stats()
        assert stats == {}

    async def test_stats_counts_by_status(self, bus):
        msg1 = make_query()
        msg2 = make_query()
        msg3 = make_query()
        await bus.publish(msg1)
        await bus.publish(msg2)
        await bus.publish(msg3)
        await bus.mark_delivered(msg1.message_id)
        await bus.mark_read(msg2.message_id)

        stats = await bus.get_stats()
        assert stats["queued"] == 1
        assert stats["delivered"] == 1
        assert stats["read"] == 1


class TestAllMessageTypes:
    """Verify all four static message types work through the bus."""

    async def test_query(self, bus):
        msg = BusMessage(
            message_type=MessageType.QUERY,
            source_agent="a", target_agent="b",
            subject="Question", content="What time is it?",
        )
        await bus.publish(msg)
        pending = await bus.get_pending("b")
        assert pending[0].message_type == MessageType.QUERY

    async def test_response(self, bus):
        msg = BusMessage(
            message_type=MessageType.RESPONSE,
            source_agent="b", target_agent="a",
            subject="Answer", content="It's noon.",
        )
        await bus.publish(msg)
        pending = await bus.get_pending("a")
        assert pending[0].message_type == MessageType.RESPONSE

    async def test_artifact(self, bus):
        msg = BusMessage(
            message_type=MessageType.ARTIFACT,
            source_agent="a", target_agent="b",
            subject="Design doc", content="# Architecture\n...",
        )
        await bus.publish(msg)
        pending = await bus.get_pending("b")
        assert pending[0].message_type == MessageType.ARTIFACT

    async def test_notification(self, bus):
        msg = BusMessage(
            message_type=MessageType.NOTIFICATION,
            source_agent="a", target_agent="b",
            subject="Deploy complete", content="v0.1.0 is live.",
        )
        await bus.publish(msg)
        pending = await bus.get_pending("b")
        assert pending[0].message_type == MessageType.NOTIFICATION
