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

"""Tests for TriageReviewManager.list_rule_suggestions (Phase 6 Prompt 4).

Covers the read path that powers the "Suggested Rules" tab in the
Triage Review panel. The write path lives in NotificationManager's
resolve_route_to_agent flow and is covered by
test_notification_resolution.py.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest

from agora.core.triage_review import (
    TriageReviewManager,
    TriageRuleSuggestion,
)


@pytest.fixture
def manager(db):
    return TriageReviewManager(db)


async def _insert(
    db,
    *,
    source_type: str = "discord",
    source_instance: str | None = "chan-1",
    routed_to: str = "target-agent",
    decision: str = "escalate",
    reasoning: str = "mentions VIP",
    confidence: str = "low",
    operator_resolution: str = "route_to_agent",
    thread_key: str | None = None,
) -> str:
    suggestion_id = str(uuid.uuid4())
    await db.execute(
        """
        INSERT INTO triage_rule_suggestions (
            suggestion_id, event_id, source_type, source_instance,
            thread_key, routed_to_agent_id,
            original_triage_decision, original_reasoning,
            original_confidence, operator_resolution
        ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
        """,
        suggestion_id,
        str(uuid.uuid4()),
        source_type,
        source_instance,
        thread_key,
        routed_to,
        decision,
        reasoning,
        confidence,
        operator_resolution,
    )
    return suggestion_id


class TestListRuleSuggestions:
    async def test_empty(self, manager):
        assert await manager.list_rule_suggestions() == []

    async def test_desc_by_created_at(self, db, manager):
        id_a = await _insert(db, source_instance="a")
        await asyncio.sleep(0.01)
        id_b = await _insert(db, source_instance="b")
        await asyncio.sleep(0.01)
        id_c = await _insert(db, source_instance="c")

        rows = await manager.list_rule_suggestions()
        assert [r.suggestion_id for r in rows] == [id_c, id_b, id_a]
        for r in rows:
            assert isinstance(r, TriageRuleSuggestion)

    async def test_field_mapping(self, db, manager):
        await _insert(
            db,
            source_type="email",
            source_instance="ceo@example.com",
            routed_to="email-triage",
            decision="escalate",
            reasoning="legal language",
            confidence="high",
            operator_resolution="route_to_agent",
            thread_key="thread-xyz",
        )
        rows = await manager.list_rule_suggestions()
        assert len(rows) == 1
        r = rows[0]
        assert r.source_type == "email"
        assert r.source_instance == "ceo@example.com"
        assert r.routed_to_agent_id == "email-triage"
        assert r.original_triage_decision == "escalate"
        assert r.original_reasoning == "legal language"
        assert r.original_confidence == "high"
        assert r.operator_resolution == "route_to_agent"
        assert r.thread_key == "thread-xyz"
        assert r.event_id  # non-empty
        assert r.created_at is not None

    async def test_limit_clamps(self, db, manager):
        for i in range(5):
            await _insert(db, source_instance=f"chan-{i}")
        rows = await manager.list_rule_suggestions(limit=2)
        assert len(rows) == 2

    async def test_null_source_instance_empty_string(self, db, manager):
        await _insert(db, source_instance=None)
        rows = await manager.list_rule_suggestions()
        assert len(rows) == 1
        assert rows[0].source_instance == ""
        assert rows[0].thread_key == ""
