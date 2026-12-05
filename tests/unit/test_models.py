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

"""Tests for core data models."""

from agora.core.models import (
    AgentConfig,
    BusMessage,
    DeliveryStatus,
    MCPServerConfig,
    MessageType,
)


class TestMessageType:
    def test_values(self):
        assert MessageType.QUERY == "query"
        assert MessageType.RESPONSE == "response"
        assert MessageType.ARTIFACT == "artifact"
        assert MessageType.NOTIFICATION == "notification"

    def test_exactly_four_types(self):
        """The four message types are infrastructure — they should not grow casually."""
        assert len(MessageType) == 4


class TestBusMessage:
    def test_create_query(self):
        msg = BusMessage(
            message_type=MessageType.QUERY,
            source_agent="engineering-manager",
            target_agent="programmer",
            subject="Code review needed",
            content="Please review the database schema in core/database.py",
        )
        assert msg.message_id  # Auto-generated UUID
        assert msg.status == DeliveryStatus.QUEUED
        assert msg.created_at is not None
        assert msg.delivered_at is None

    def test_response_with_correlation(self):
        query = BusMessage(
            message_type=MessageType.QUERY,
            source_agent="engineering-manager",
            target_agent="programmer",
            subject="Schema review",
            content="Review the schema",
        )
        response = BusMessage(
            message_type=MessageType.RESPONSE,
            source_agent="programmer",
            target_agent="engineering-manager",
            subject="Schema review complete",
            content="Looks good, minor suggestions attached.",
            correlation_id=query.message_id,
        )
        assert response.correlation_id == query.message_id


class TestAgentConfig:
    def test_minimal_config(self):
        config = AgentConfig(
            agent_id="test-agent",
            name="Test Agent",
            description="A test agent",
            capabilities=["testing"],
            system_prompt="You are a test agent.",
        )
        assert config.model == "claude-sonnet-4-6"
        assert config.max_tokens == 4096
        assert config.mcp_servers == []

    def test_config_with_mcp(self):
        config = AgentConfig(
            agent_id="dev-agent",
            name="Dev Agent",
            description="Development agent",
            capabilities=["coding", "testing"],
            system_prompt="You are a dev agent.",
            mcp_servers=[
                MCPServerConfig(
                    name="filesystem",
                    command="npx",
                    args=["-y", "@modelcontextprotocol/server-filesystem", "/home"],
                )
            ],
        )
        assert len(config.mcp_servers) == 1
        assert config.mcp_servers[0].transport == "stdio"
