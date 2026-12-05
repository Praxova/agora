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

"""Tests for Milestone 3.4 — Human-in-the-Loop Supervision.

Covers:
- DeliveryStatus / ApprovalAction enums
- Bus approval workflow (approve, reject, edit & approve)
- Audit trail persistence
- Orchestrator supervision state management
- Runtime supervision check interception
"""

from __future__ import annotations

import pytest

from agora.core.bus import MessageBus
from agora.core.models import (
    AgentConfig,
    ApprovalAction,
    ApprovalAudit,
    BusMessage,
    DeliveryStatus,
    MessageType,
)
from agora.core.orchestrator import Orchestrator
from agora.core.registry import AgentRegistry
from agora.core.runtime import AgentRuntime

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

# db and bus fixtures inherited from conftest.py


@pytest.fixture
async def registry(db):
    reg = AgentRegistry(db)
    # Register two test agents
    configs = [
        AgentConfig(
            agent_id="agent-a",
            name="Agent A",
            description="Test agent A",
            capabilities=["testing"],
            system_prompt="You are test agent A.",
        ),
        AgentConfig(
            agent_id="agent-b",
            name="Agent B",
            description="Test agent B",
            capabilities=["testing"],
            system_prompt="You are test agent B.",
        ),
    ]
    for config in configs:
        await reg.register(config)
    return reg


@pytest.fixture
async def orchestrator(db, registry, bus):
    return Orchestrator(db, registry, bus, sync_mode=False)


def _make_message(
    source: str = "agent-a",
    target: str = "agent-b",
    subject: str = "test subject",
    content: str = "test content",
) -> BusMessage:
    return BusMessage(
        message_type=MessageType.QUERY,
        source_agent=source,
        target_agent=target,
        subject=subject,
        content=content,
    )


# ===========================================================================
# Model tests
# ===========================================================================

class TestModels:
    """Test new enum values and ApprovalAudit model."""

    def test_delivery_status_has_pending_approval(self):
        assert DeliveryStatus.PENDING_APPROVAL == "pending_approval"

    def test_delivery_status_has_rejected(self):
        assert DeliveryStatus.REJECTED == "rejected"

    def test_approval_action_values(self):
        assert set(ApprovalAction) == {"approved", "rejected", "edited"}

    def test_approval_audit_creation(self):
        audit = ApprovalAudit(
            message_id="msg-123",
            action=ApprovalAction.APPROVED,
            original_content="hello",
        )
        assert audit.message_id == "msg-123"
        assert audit.action == ApprovalAction.APPROVED
        assert audit.edited_content is None
        assert audit.reason == ""
        assert audit.audit_id  # auto-generated


# ===========================================================================
# Bus approval workflow tests
# ===========================================================================

class TestBusApproval:
    """Test the bus-level approval/reject/edit methods."""

    @pytest.mark.asyncio
    async def test_get_pending_approval_empty(self, bus):
        result = await bus.get_pending_approval()
        assert result == []

    @pytest.mark.asyncio
    async def test_get_pending_approval_count(self, bus):
        msg = _make_message()
        msg.status = DeliveryStatus.PENDING_APPROVAL
        await bus.publish(msg)
        assert await bus.get_pending_approval_count() == 1

    @pytest.mark.asyncio
    async def test_approve_message(self, bus):
        msg = _make_message()
        msg.status = DeliveryStatus.PENDING_APPROVAL
        await bus.publish(msg)

        result = await bus.approve_message(msg.message_id)
        assert result is not None
        assert result.status == DeliveryStatus.QUEUED

        # No longer pending
        assert await bus.get_pending_approval_count() == 0

    @pytest.mark.asyncio
    async def test_approve_creates_audit(self, bus):
        msg = _make_message(content="original text")
        msg.status = DeliveryStatus.PENDING_APPROVAL
        await bus.publish(msg)

        await bus.approve_message(msg.message_id)

        trail = await bus.get_audit_trail(msg.message_id)
        assert len(trail) == 1
        assert trail[0].action == ApprovalAction.APPROVED
        assert trail[0].original_content == "original text"

    @pytest.mark.asyncio
    async def test_reject_message(self, bus):
        msg = _make_message()
        msg.status = DeliveryStatus.PENDING_APPROVAL
        await bus.publish(msg)

        result = await bus.reject_message(msg.message_id, reason="Not appropriate")
        assert result is not None
        assert result.status == DeliveryStatus.REJECTED

        assert await bus.get_pending_approval_count() == 0

    @pytest.mark.asyncio
    async def test_reject_creates_audit(self, bus):
        msg = _make_message()
        msg.status = DeliveryStatus.PENDING_APPROVAL
        await bus.publish(msg)

        await bus.reject_message(msg.message_id, reason="Bad content")

        trail = await bus.get_audit_trail(msg.message_id)
        assert len(trail) == 1
        assert trail[0].action == ApprovalAction.REJECTED
        assert trail[0].reason == "Bad content"

    @pytest.mark.asyncio
    async def test_edit_and_approve_message(self, bus):
        msg = _make_message(content="original")
        msg.status = DeliveryStatus.PENDING_APPROVAL
        await bus.publish(msg)

        result = await bus.edit_and_approve_message(msg.message_id, "edited version")
        assert result is not None
        assert result.status == DeliveryStatus.QUEUED
        assert result.content == "edited version"

    @pytest.mark.asyncio
    async def test_edit_creates_audit_with_both_contents(self, bus):
        msg = _make_message(content="original")
        msg.status = DeliveryStatus.PENDING_APPROVAL
        await bus.publish(msg)

        await bus.edit_and_approve_message(msg.message_id, "edited")

        trail = await bus.get_audit_trail(msg.message_id)
        assert len(trail) == 1
        assert trail[0].action == ApprovalAction.EDITED
        assert trail[0].original_content == "original"
        assert trail[0].edited_content == "edited"

    @pytest.mark.asyncio
    async def test_approve_nonexistent_returns_none(self, bus):
        result = await bus.approve_message("nonexistent-id")
        assert result is None

    @pytest.mark.asyncio
    async def test_approve_already_queued_returns_none(self, bus):
        msg = _make_message()  # status defaults to QUEUED
        await bus.publish(msg)

        result = await bus.approve_message(msg.message_id)
        assert result is None  # Can only approve PENDING_APPROVAL messages

    @pytest.mark.asyncio
    async def test_get_message(self, bus):
        msg = _make_message(content="specific content")
        await bus.publish(msg)

        fetched = await bus._get_message(msg.message_id)
        assert fetched is not None
        assert fetched.content == "specific content"


# ===========================================================================
# Orchestrator supervision tests
# ===========================================================================

class TestOrchestratorSupervision:
    """Test orchestrator supervision state management."""

    def test_default_no_supervised_agents(self, orchestrator):
        assert orchestrator.get_supervised_agents() == set()

    def test_set_supervised(self, orchestrator):
        orchestrator.set_supervised("agent-a", True)
        assert orchestrator.is_supervised("agent-a")
        assert not orchestrator.is_supervised("agent-b")

    def test_unset_supervised(self, orchestrator):
        orchestrator.set_supervised("agent-a", True)
        orchestrator.set_supervised("agent-a", False)
        assert not orchestrator.is_supervised("agent-a")

    def test_set_all_supervised(self, orchestrator):
        orchestrator.set_all_supervised(True)
        assert orchestrator.is_supervised("agent-a")
        assert orchestrator.is_supervised("agent-b")

    def test_clear_all_supervised(self, orchestrator):
        orchestrator.set_all_supervised(True)
        orchestrator.set_all_supervised(False)
        assert orchestrator.get_supervised_agents() == set()

    @pytest.mark.asyncio
    async def test_check_supervision_unsupervised_returns_false(
        self, orchestrator
    ):
        msg = _make_message()
        result = await orchestrator.check_supervision(msg)
        assert result is False

    @pytest.mark.asyncio
    async def test_check_supervision_supervised_publishes_pending(
        self, orchestrator, bus
    ):
        orchestrator.set_supervised("agent-a", True)
        msg = _make_message()

        result = await orchestrator.check_supervision(msg)
        assert result is True

        # Message should be on bus with pending_approval status
        pending = await bus.get_pending_approval()
        assert len(pending) == 1
        assert pending[0].message_id == msg.message_id
        assert pending[0].status == DeliveryStatus.PENDING_APPROVAL

    @pytest.mark.asyncio
    async def test_check_supervision_fires_callback(self, orchestrator):
        orchestrator.set_supervised("agent-a", True)
        captured = []
        orchestrator.on_approval_needed = lambda m: captured.append(m)

        msg = _make_message()
        await orchestrator.check_supervision(msg)

        assert len(captured) == 1
        assert captured[0].message_id == msg.message_id

    @pytest.mark.asyncio
    async def test_status_includes_supervised_agents(self, orchestrator):
        orchestrator.set_supervised("agent-a", True)
        status = await orchestrator.get_status()
        assert "supervised_agents" in status
        assert "agent-a" in status["supervised_agents"]


# ===========================================================================
# Runtime supervision check tests
# ===========================================================================

class TestRuntimeSupervision:
    """Test that the runtime correctly calls the supervision check."""

    @pytest.mark.asyncio
    async def test_supervised_message_returns_held_text(self, db, registry, bus):
        """When supervised, the tool result tells the agent message is held."""
        config = registry.get("agent-a")

        async def mock_supervision_check(msg: BusMessage) -> bool:
            msg.status = DeliveryStatus.PENDING_APPROVAL
            await bus.publish(msg)
            return True

        runtime = AgentRuntime(
            agent_config=config,
            db=db,
            registry=registry,
            bus=bus,
            on_supervision_check=mock_supervision_check,
        )

        result = await runtime._tool_send_bus_message({
            "target_agent": "agent-b",
            "message_type": "query",
            "subject": "Test",
            "content": "Hello",
        })

        assert "held for human approval" in result
        assert "agent-b" in result

    @pytest.mark.asyncio
    async def test_unsupervised_message_publishes_normally(
        self, db, registry, bus
    ):
        """Without supervision, message publishes as QUEUED normally."""
        config = registry.get("agent-a")

        async def mock_supervision_check(msg: BusMessage) -> bool:
            return False  # Not supervised

        runtime = AgentRuntime(
            agent_config=config,
            db=db,
            registry=registry,
            bus=bus,
            on_supervision_check=mock_supervision_check,
        )

        result = await runtime._tool_send_bus_message({
            "target_agent": "agent-b",
            "message_type": "query",
            "subject": "Test",
            "content": "Hello",
        })

        assert "published successfully" in result

    @pytest.mark.asyncio
    async def test_no_supervision_callback_publishes_normally(
        self, db, registry, bus
    ):
        """Without a supervision callback at all, behaves as before."""
        config = registry.get("agent-a")

        runtime = AgentRuntime(
            agent_config=config,
            db=db,
            registry=registry,
            bus=bus,
        )

        result = await runtime._tool_send_bus_message({
            "target_agent": "agent-b",
            "message_type": "query",
            "subject": "Test",
            "content": "Hello",
        })

        assert "published successfully" in result


# ===========================================================================
# Database migration tests
# ===========================================================================

class TestDatabaseMigration:
    """Test that the schema supports supervision statuses and audit trail."""

    @pytest.mark.asyncio
    async def test_new_database_supports_pending_approval(self, db):
        """Database should accept PENDING_APPROVAL status."""
        async with db.pool.acquire() as conn:
            await conn.execute(
                """INSERT INTO bus_messages
                   (message_id, message_type, source_agent, target_agent,
                    subject, content, status)
                   VALUES ($1, $2, $3, $4, $5, $6, $7)""",
                "test-pa-1", "query", "a", "b", "s", "c", "pending_approval",
            )

            row = await conn.fetchrow(
                "SELECT status FROM bus_messages WHERE message_id = $1",
                "test-pa-1",
            )
        assert row["status"] == "pending_approval"

    @pytest.mark.asyncio
    async def test_new_database_supports_rejected(self, db):
        """Database should accept REJECTED status."""
        async with db.pool.acquire() as conn:
            await conn.execute(
                """INSERT INTO bus_messages
                   (message_id, message_type, source_agent, target_agent,
                    subject, content, status)
                   VALUES ($1, $2, $3, $4, $5, $6, $7)""",
                "test-rej-1", "query", "a", "b", "s", "c", "rejected",
            )

            row = await conn.fetchrow(
                "SELECT status FROM bus_messages WHERE message_id = $1",
                "test-rej-1",
            )
        assert row["status"] == "rejected"

    @pytest.mark.asyncio
    async def test_approval_audit_table_exists(self, db):
        """Database should have the approval_audit table."""
        async with db.pool.acquire() as conn:
            await conn.execute(
                """INSERT INTO approval_audit
                   (audit_id, message_id, action, original_content, timestamp)
                   VALUES ($1, $2, $3, $4, NOW())""",
                "a1", "m1", "approved", "content",
            )

            row = await conn.fetchrow(
                "SELECT * FROM approval_audit WHERE audit_id = $1",
                "a1",
            )
        assert row["action"] == "approved"
