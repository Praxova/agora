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

"""Tests for Milestone 3.4.2/3.4.3 — Approval Panel & Supervision UI.

Tests the approval workflow end-to-end through the orchestrator
without requiring a Qt display server.
"""

from __future__ import annotations

import pytest

from agora.core.bus import MessageBus
from agora.core.models import (
    AgentConfig,
    ApprovalAction,
    BusMessage,
    DeliveryStatus,
    MessageType,
)
from agora.core.orchestrator import Orchestrator
from agora.core.registry import AgentRegistry

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

# db and bus fixtures inherited from conftest.py


@pytest.fixture
async def registry(db):
    reg = AgentRegistry(db)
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


def _make_pending_message(
    source: str = "agent-a",
    target: str = "agent-b",
    subject: str = "Test query",
    content: str = "Hello agent-b",
) -> BusMessage:
    return BusMessage(
        message_type=MessageType.QUERY,
        source_agent=source,
        target_agent=target,
        subject=subject,
        content=content,
        status=DeliveryStatus.PENDING_APPROVAL,
    )


# ===========================================================================
# End-to-end approval workflow tests
# ===========================================================================

class TestApprovalWorkflowE2E:
    """Test the full approve/reject/edit flow via orchestrator + bus."""

    @pytest.mark.asyncio
    async def test_supervised_agent_message_held_then_approved(
        self, orchestrator, bus
    ):
        """Full flow: supervised agent → held → approved → queued."""
        orchestrator.set_supervised("agent-a", True)

        # Simulate agent sending a message
        msg = BusMessage(
            message_type=MessageType.QUERY,
            source_agent="agent-a",
            target_agent="agent-b",
            subject="Architecture question",
            content="What framework should we use?",
        )
        intercepted = await orchestrator.check_supervision(msg)
        assert intercepted is True

        # Message should be pending
        pending = await bus.get_pending_approval()
        assert len(pending) == 1

        # Human approves
        approved = await bus.approve_message(msg.message_id)
        assert approved is not None
        assert approved.status == DeliveryStatus.QUEUED

        # Deliver (async mode — just queues)
        result = await orchestrator.deliver_approved_message(approved)
        assert result is None  # async mode, no immediate response

        # No more pending
        assert await bus.get_pending_approval_count() == 0

    @pytest.mark.asyncio
    async def test_supervised_agent_message_held_then_rejected(
        self, orchestrator, bus
    ):
        """Full flow: supervised agent → held → rejected."""
        orchestrator.set_supervised("agent-a", True)

        msg = BusMessage(
            message_type=MessageType.QUERY,
            source_agent="agent-a",
            target_agent="agent-b",
            subject="Bad request",
            content="Something inappropriate",
        )
        await orchestrator.check_supervision(msg)

        # Human rejects
        rejected = await bus.reject_message(msg.message_id, reason="Not OK")
        assert rejected.status == DeliveryStatus.REJECTED

        # Audit trail has rejection reason
        trail = await bus.get_audit_trail(msg.message_id)
        assert len(trail) == 1
        assert trail[0].action == ApprovalAction.REJECTED
        assert trail[0].reason == "Not OK"

    @pytest.mark.asyncio
    async def test_supervised_agent_message_edited_then_approved(
        self, orchestrator, bus
    ):
        """Full flow: supervised → held → edited → approved → queued."""
        orchestrator.set_supervised("agent-a", True)

        msg = BusMessage(
            message_type=MessageType.QUERY,
            source_agent="agent-a",
            target_agent="agent-b",
            subject="Draft request",
            content="Please do XYZ wrong way",
        )
        await orchestrator.check_supervision(msg)

        # Human edits and approves
        edited = await bus.edit_and_approve_message(
            msg.message_id, "Please do XYZ the right way"
        )
        assert edited.status == DeliveryStatus.QUEUED
        assert edited.content == "Please do XYZ the right way"

        # Audit trail has both original and edited content
        trail = await bus.get_audit_trail(msg.message_id)
        assert len(trail) == 1
        assert trail[0].action == ApprovalAction.EDITED
        assert trail[0].original_content == "Please do XYZ wrong way"
        assert trail[0].edited_content == "Please do XYZ the right way"

    @pytest.mark.asyncio
    async def test_multiple_pending_messages(self, orchestrator, bus):
        """Multiple messages can be pending simultaneously."""
        orchestrator.set_supervised("agent-a", True)

        for i in range(3):
            msg = BusMessage(
                message_type=MessageType.QUERY,
                source_agent="agent-a",
                target_agent="agent-b",
                subject=f"Query {i}",
                content=f"Content {i}",
            )
            await orchestrator.check_supervision(msg)

        assert await bus.get_pending_approval_count() == 3

    @pytest.mark.asyncio
    async def test_unsupervised_agent_bypasses_approval(
        self, orchestrator, bus
    ):
        """Unsupervised agents skip the approval flow entirely."""
        # agent-a is NOT supervised
        msg = BusMessage(
            message_type=MessageType.QUERY,
            source_agent="agent-a",
            target_agent="agent-b",
            subject="Direct query",
            content="This should go straight through",
        )
        intercepted = await orchestrator.check_supervision(msg)
        assert intercepted is False
        assert await bus.get_pending_approval_count() == 0

    @pytest.mark.asyncio
    async def test_approval_callback_fires(self, orchestrator):
        """The on_approval_needed callback fires for supervised agents."""
        orchestrator.set_supervised("agent-a", True)
        notifications = []
        orchestrator.on_approval_needed = lambda m: notifications.append(m)

        msg = BusMessage(
            message_type=MessageType.NOTIFICATION,
            source_agent="agent-a",
            target_agent="agent-b",
            subject="FYI",
            content="Something happened",
        )
        await orchestrator.check_supervision(msg)
        assert len(notifications) == 1
        assert notifications[0].subject == "FYI"

    @pytest.mark.asyncio
    async def test_toggle_supervision_on_off(self, orchestrator, bus):
        """Toggling supervision on/off changes interception behavior."""
        # Start unsupervised
        msg1 = BusMessage(
            message_type=MessageType.QUERY,
            source_agent="agent-a",
            target_agent="agent-b",
            subject="Q1",
            content="C1",
        )
        assert await orchestrator.check_supervision(msg1) is False

        # Turn on supervision
        orchestrator.set_supervised("agent-a", True)
        msg2 = BusMessage(
            message_type=MessageType.QUERY,
            source_agent="agent-a",
            target_agent="agent-b",
            subject="Q2",
            content="C2",
        )
        assert await orchestrator.check_supervision(msg2) is True

        # Turn off again
        orchestrator.set_supervised("agent-a", False)
        msg3 = BusMessage(
            message_type=MessageType.QUERY,
            source_agent="agent-a",
            target_agent="agent-b",
            subject="Q3",
            content="C3",
        )
        assert await orchestrator.check_supervision(msg3) is False
