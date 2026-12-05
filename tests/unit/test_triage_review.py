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

"""Tests for TriageReviewManager (Phase 5, Prompt 5).

Covers list_recent filtering / ordering / clamping and the
annotate() read-modify-write path. No GUI tests here — the widget is
exercised manually; the manager is the interesting logic.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from agora.core.event_log import EventLog
from agora.core.models import (
    EventEnvelope,
    EventProcessingStatus,
    EventSourceType,
)
from agora.core.triage_review import TriageReviewManager, TriageReviewRow


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def event_log(db):
    return EventLog(db)


@pytest.fixture
def manager(db):
    return TriageReviewManager(db)


async def _seed_forward(
    event_log, *, source_type=EventSourceType.DISCORD,
    source_instance="chan-1", reason="relevant", confidence="high",
    target_agent="bluewriter-em",
) -> str:
    env = await event_log.insert(EventEnvelope(
        source_type=source_type,
        source_instance=source_instance,
    ))
    await event_log.mark_status(
        env.event_id,
        EventProcessingStatus.DISPATCHED,
        metadata_update={
            "triage_decision": "forward",
            "triage_reason": reason,
            "triage_confidence": confidence,
            "triage_target_agent": target_agent,
            "routing_reason": "triage_forward",
            "routed_to": target_agent,
        },
    )
    return env.event_id


async def _seed_drop(
    event_log, *, source_type=EventSourceType.DISCORD,
    source_instance="chan-2", reason="off-topic", confidence="medium",
) -> str:
    env = await event_log.insert(EventEnvelope(
        source_type=source_type,
        source_instance=source_instance,
    ))
    await event_log.mark_status(
        env.event_id,
        EventProcessingStatus.IGNORED,
        metadata_update={
            "triage_decision": "drop",
            "triage_reason": reason,
            "triage_confidence": confidence,
            "ignored_reason": "triage_dropped",
        },
    )
    return env.event_id


async def _seed_escalate(
    event_log, *, source_type=EventSourceType.EMAIL,
    source_instance="ceo@x.com", reason="ambiguous", confidence="low",
) -> str:
    env = await event_log.insert(EventEnvelope(
        source_type=source_type,
        source_instance=source_instance,
    ))
    await event_log.mark_status(
        env.event_id,
        EventProcessingStatus.DISPATCHED_TO_TRIAGE,
        metadata_update={
            "triage_decision": "escalate",
            "triage_reason": reason,
            "triage_confidence": confidence,
        },
    )
    return env.event_id


async def _seed_timeout(
    event_log, *, source_type=EventSourceType.WEBHOOK,
    source_instance="hook-1",
) -> str:
    env = await event_log.insert(EventEnvelope(
        source_type=source_type,
        source_instance=source_instance,
    ))
    await event_log.mark_status(
        env.event_id,
        EventProcessingStatus.TRIAGE_TIMEOUT,
        metadata_update={
            "triage_decision": "escalate",
            "triage_reason": "triage timed out after 60s",
            "triage_confidence": "low",
            "triage_timeout_at": datetime.now(UTC).isoformat(),
        },
    )
    return env.event_id


async def _shift_received_at(
    db, event_id: str, received_at: datetime,
) -> None:
    await db.execute(
        "UPDATE event_log SET received_at = $1 WHERE event_id = $2",
        received_at, event_id,
    )


# ---------------------------------------------------------------------------
# Empty state
# ---------------------------------------------------------------------------


class TestEmpty:
    async def test_list_recent_empty(self, manager):
        rows = await manager.list_recent()
        assert rows == []


# ---------------------------------------------------------------------------
# Three-event seed + ordering
# ---------------------------------------------------------------------------


class TestThreeSeeds:
    async def test_all_three_returned_desc_by_received_at(
        self, db, event_log, manager,
    ):
        now = datetime.now(UTC)
        oldest = await _seed_forward(event_log)
        middle = await _seed_drop(event_log)
        newest = await _seed_escalate(event_log)

        await _shift_received_at(db, oldest, now - timedelta(hours=3))
        await _shift_received_at(db, middle, now - timedelta(hours=2))
        await _shift_received_at(db, newest, now - timedelta(hours=1))

        rows = await manager.list_recent(limit=10)
        assert [r.event_id for r in rows] == [newest, middle, oldest]
        # Sanity: fields correctly mapped.
        by_id = {r.event_id: r for r in rows}
        assert by_id[oldest].decision == "forward"
        assert by_id[oldest].target_agent == "bluewriter-em"
        assert by_id[oldest].processing_status == "dispatched"
        assert by_id[oldest].reason == "relevant"
        assert by_id[oldest].confidence == "high"

        assert by_id[middle].decision == "drop"
        assert by_id[middle].processing_status == "ignored"
        assert by_id[middle].ignored_reason == "triage_dropped"

        assert by_id[newest].decision == "escalate"
        assert by_id[newest].processing_status == "dispatched_to_triage"
        assert by_id[newest].confidence == "low"


# ---------------------------------------------------------------------------
# Filters
# ---------------------------------------------------------------------------


class TestFilters:
    async def test_filter_by_source_type(self, event_log, manager):
        await _seed_forward(event_log)          # discord
        email_id = await _seed_escalate(event_log)  # email
        rows = await manager.list_recent(source_type=EventSourceType.EMAIL)
        assert [r.event_id for r in rows] == [email_id]

    async def test_filter_by_decision_drop(self, event_log, manager):
        await _seed_forward(event_log)
        drop_id = await _seed_drop(event_log)
        await _seed_escalate(event_log)
        rows = await manager.list_recent(decision="drop")
        assert [r.event_id for r in rows] == [drop_id]

    async def test_filter_by_decision_timeout(self, event_log, manager):
        await _seed_forward(event_log)
        timeout_id = await _seed_timeout(event_log)
        rows = await manager.list_recent(decision="timeout")
        assert [r.event_id for r in rows] == [timeout_id]
        assert rows[0].processing_status == "triage_timeout"

    async def test_filter_by_future_since_is_empty(self, event_log, manager):
        await _seed_forward(event_log)
        await _seed_drop(event_log)
        future = datetime.now(UTC) + timedelta(days=1)
        rows = await manager.list_recent(since=future)
        assert rows == []

    async def test_filter_by_since_includes_recent_excludes_old(
        self, db, event_log, manager,
    ):
        now = datetime.now(UTC)
        old_id = await _seed_forward(event_log)
        recent_id = await _seed_drop(event_log)
        await _shift_received_at(db, old_id, now - timedelta(days=30))
        await _shift_received_at(db, recent_id, now - timedelta(hours=1))

        rows = await manager.list_recent(since=now - timedelta(days=1))
        assert [r.event_id for r in rows] == [recent_id]

    async def test_limit_clamps_results(self, event_log, manager):
        for _ in range(5):
            await _seed_forward(event_log)
        rows = await manager.list_recent(limit=2)
        assert len(rows) == 2


# ---------------------------------------------------------------------------
# Skip untagged rows that happen to share the same processing_status
# ---------------------------------------------------------------------------


class TestNonTriageRowsSkipped:
    async def test_untagged_dispatched_row_not_included(
        self, event_log, manager,
    ):
        # Plain dispatched event, no triage metadata.
        env = await event_log.insert(EventEnvelope(
            source_type=EventSourceType.EMAIL,
            source_instance="noise@x.com",
        ))
        await event_log.mark_status(
            env.event_id, EventProcessingStatus.DISPATCHED,
        )
        rows = await manager.list_recent()
        assert rows == []

    async def test_non_triage_ignored_reason_excluded(
        self, event_log, manager,
    ):
        # "ignored" with ignored_reason != "triage_dropped" — e.g. a
        # no_route event. Must not show up as a triage drop, because
        # the decision label would misattribute it.
        env = await event_log.insert(EventEnvelope(
            source_type=EventSourceType.EMAIL,
            source_instance="unmapped@x.com",
        ))
        await event_log.mark_status(
            env.event_id,
            EventProcessingStatus.IGNORED,
            metadata_update={
                "ignored_reason": "no_route",
                # No triage_decision tag on metadata.
            },
        )
        rows = await manager.list_recent()
        assert rows == []

    async def test_triage_decision_drop_but_ignored_reason_wrong_excluded(
        self, event_log, manager,
    ):
        """Defence in depth: if some future Phase-6 operator action
        somehow produces an ignored row with triage_decision='drop' but
        a different ignored_reason, this review panel must NOT label
        it as a triage drop."""
        env = await event_log.insert(EventEnvelope(
            source_type=EventSourceType.EMAIL,
            source_instance="unusual@x.com",
        ))
        await event_log.mark_status(
            env.event_id,
            EventProcessingStatus.IGNORED,
            metadata_update={
                "triage_decision": "drop",
                "ignored_reason": "operator_dropped",
            },
        )
        rows = await manager.list_recent()
        assert rows == []


# ---------------------------------------------------------------------------
# annotate()
# ---------------------------------------------------------------------------


class TestAnnotate:
    async def test_annotate_writes_metadata(self, db, event_log, manager):
        event_id = await _seed_drop(event_log)
        ok = await manager.annotate(event_id, "should_have_forwarded")
        assert ok is True

        row = await db.fetchrow(
            "SELECT metadata FROM event_log WHERE event_id = $1", event_id,
        )
        meta = json.loads(row["metadata"])
        assert meta["operator_annotation"] == "should_have_forwarded"
        assert "operator_annotation_at" in meta
        # Existing triage metadata preserved.
        assert meta["triage_decision"] == "drop"
        assert meta["triage_reason"] == "off-topic"

    async def test_annotate_unknown_event_id_returns_false(self, manager):
        ok = await manager.annotate(
            "no-such-event", "should_have_forwarded",
        )
        assert ok is False

    async def test_annotate_overwrites_previous(
        self, db, event_log, manager,
    ):
        event_id = await _seed_drop(event_log)
        assert await manager.annotate(event_id, "should_have_forwarded")
        assert await manager.annotate(event_id, "should_have_dropped")
        row = await db.fetchrow(
            "SELECT metadata FROM event_log WHERE event_id = $1", event_id,
        )
        meta = json.loads(row["metadata"])
        assert meta["operator_annotation"] == "should_have_dropped"

    async def test_annotate_rejects_unknown_value(self, event_log, manager):
        event_id = await _seed_drop(event_log)
        with pytest.raises(ValueError):
            await manager.annotate(event_id, "maybe")

    async def test_annotation_visible_on_next_list(
        self, event_log, manager,
    ):
        event_id = await _seed_drop(event_log)
        await manager.annotate(event_id, "should_have_forwarded")
        rows = await manager.list_recent()
        by_id = {r.event_id: r for r in rows}
        assert by_id[event_id].operator_annotation == "should_have_forwarded"
