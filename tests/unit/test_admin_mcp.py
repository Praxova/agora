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

"""Tests for the Agora Admin MCP Server — Phase A (read-only introspection).

These tests exercise each tool function directly (bypassing the MCP
transport layer) against a temporary database and config directory,
verifying that the server correctly reads and reports platform state.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

# We'll import and test the tool functions directly
from agora.mcp.admin_server import (
    agora_get_agent,
    agora_get_bus_messages,
    agora_get_bus_stats,
    agora_get_conversation_history,
    agora_get_mcp_entry,
    agora_get_project,
    agora_get_status,
    agora_get_unassigned_agents,
    agora_list_agents,
    agora_list_mcp_registry,
    agora_list_projects,
)


# ── Fixtures ────────────────────────────────────────────────────────

@pytest.fixture
def tmp_agora(tmp_path):
    """Create a temporary Agora project structure with test data.

    Patches the module-level path constants so all tools read from
    the temporary directory instead of the real Agora installation.
    """
    # Create directory structure
    agents_dir = tmp_path / "config" / "agents"
    agents_dir.mkdir(parents=True)
    projects_dir = tmp_path / "config" / "projects"
    projects_dir.mkdir(parents=True)
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True)
    workspaces_dir = data_dir / "workspaces"
    (workspaces_dir / "agent-alpha").mkdir(parents=True)
    (workspaces_dir / "agent-beta").mkdir(parents=True)
    (workspaces_dir / "_shared").mkdir(parents=True)

    db_path = data_dir / "agora.db"

    # Write test agent YAML files
    agent_alpha = {
        "agent_id": "agent-alpha",
        "name": "Agent Alpha",
        "description": "Test agent for unit tests",
        "capabilities": ["testing", "validation", "analysis"],
        "can_provide_artifacts": ["reports", "summaries"],
        "model": "claude-sonnet-4-5-20250929",
        "max_tokens": 4096,
        "system_prompt": "You are Agent Alpha, a test agent.",
        "mcp_servers": [
            {
                "name": "filesystem",
                "command": "npx",
                "args": ["-y", "@anthropic/mcp-filesystem"],
            }
        ],
    }
    (agents_dir / "agent-alpha.yaml").write_text(
        yaml.dump(agent_alpha, default_flow_style=False)
    )

    agent_beta = {
        "agent_id": "agent-beta",
        "name": "Agent Beta",
        "description": "Another test agent",
        "capabilities": ["development", "coding"],
        "model": "claude-haiku-4-5-20251001",
        "max_tokens": 2048,
        "system_prompt": "You are Agent Beta, a coding agent.",
        "mcp_servers": [],
    }
    (agents_dir / "agent-beta.yaml").write_text(
        yaml.dump(agent_beta, default_flow_style=False)
    )

    agent_gamma = {
        "agent_id": "agent-gamma",
        "name": "Agent Gamma",
        "description": "Unassigned test agent",
        "capabilities": ["research"],
        "model": "claude-sonnet-4-5-20250929",
        "max_tokens": 4096,
        "system_prompt": "You are Agent Gamma.",
        "mcp_servers": [],
    }
    (agents_dir / "agent-gamma.yaml").write_text(
        yaml.dump(agent_gamma, default_flow_style=False)
    )

    # Write test project YAML files
    project_one = {
        "project_id": "test-project",
        "name": "Test Project",
        "description": "A project for testing",
        "agent_ids": ["agent-alpha", "agent-beta"],
    }
    (projects_dir / "test-project.yaml").write_text(
        yaml.dump(project_one, default_flow_style=False)
    )

    # Patch module-level constants
    import agora.mcp.admin_server as mod

    with (
        patch.object(mod, "_PROJECT_ROOT", tmp_path),
        patch.object(mod, "_AGENTS_CONFIG_DIR", agents_dir),
        patch.object(mod, "_PROJECTS_CONFIG_DIR", projects_dir),
    ):
        yield tmp_path, db_path


@pytest.fixture
async def tmp_agora_with_db(tmp_agora):
    """Extend tmp_agora with mocked database responses.

    Mocks the asyncpg-based _query/_query_one helpers with canned data
    that matches the old SQLite seed data, so Phase A (read-only) tool
    tests work without a running PostgreSQL instance.
    """
    tmp_path, db_path = tmp_agora

    import agora.mcp.admin_server as mod
    from unittest.mock import AsyncMock, MagicMock

    # Seed data — values matching what PostgreSQL would return.
    # Fields that the server json.loads() must be JSON strings.
    mcp_registry = [
        {
            "registry_id": "filesystem", "name": "Filesystem",
            "description": "Read/write local files", "command": "npx",
            "args": json.dumps(["-y", "@anthropic/mcp-filesystem"]),
            "env": json.dumps({}), "transport": "stdio",
        },
        {
            "registry_id": "github", "name": "GitHub",
            "description": "GitHub API integration", "command": "npx",
            "args": json.dumps(["-y", "@anthropic/mcp-github"]),
            "env": json.dumps({"GITHUB_TOKEN": "ghp_xxx"}), "transport": "stdio",
        },
    ]

    bus_messages = [
        {
            "message_id": "msg-003", "message_type": "notification",
            "source_agent": "agent-alpha", "target_agent": "agent-beta",
            "subject": "Deploy complete", "content": "Version 0.2.0 deployed.",
            "correlation_id": None, "status": "read",
            "created_at": "2025-02-20T12:02:00+00:00", "metadata": "{}",
        },
        {
            "message_id": "msg-002", "message_type": "response",
            "source_agent": "agent-beta", "target_agent": "agent-alpha",
            "subject": "Re: Code review request", "content": "Looks good!",
            "correlation_id": "msg-001", "status": "delivered",
            "created_at": "2025-02-20T12:01:00+00:00", "metadata": "{}",
        },
        {
            "message_id": "msg-001", "message_type": "query",
            "source_agent": "agent-alpha", "target_agent": "agent-beta",
            "subject": "Code review request", "content": "Please review this code.",
            "correlation_id": None, "status": "queued",
            "created_at": "2025-02-20T12:00:00+00:00", "metadata": "{}",
        },
    ]

    # Conversations in DESC order (newest first, as the SQL returns)
    conversations = [
        {
            "role": "user", "content": "x" * 1000,
            "metadata": "{}", "timestamp": "2025-02-20T12:00:02+00:00",
        },
        {
            "role": "assistant", "content": "Hello! How can I help?",
            "metadata": "{}", "timestamp": "2025-02-20T12:00:01+00:00",
        },
        {
            "role": "user", "content": "Hello Alpha!",
            "metadata": "{}", "timestamp": "2025-02-20T12:00:00+00:00",
        },
    ]

    async def mock_query(sql, params=()):
        """Route SQL queries to canned data based on table name."""
        sql_lower = sql.lower().strip()

        # MCP registry
        if "from mcp_registry" in sql_lower:
            return list(mcp_registry)

        # Bus: GROUP BY status
        if "bus_messages" in sql_lower and "group by status" in sql_lower:
            return [
                {"status": "queued", "count": 1},
                {"status": "delivered", "count": 1},
                {"status": "read", "count": 1},
            ]
        # Bus: GROUP BY message_type
        if "bus_messages" in sql_lower and "group by message_type" in sql_lower:
            return [
                {"message_type": "query", "count": 1},
                {"message_type": "response", "count": 1},
                {"message_type": "notification", "count": 1},
            ]
        # Bus: filtered SELECT
        if "from bus_messages" in sql_lower:
            result = list(bus_messages)
            if params:
                # Apply filters — check each param against relevant fields
                for i, p in enumerate(params):
                    if isinstance(p, str):
                        result = [
                            m for m in result
                            if p in (m["source_agent"], m["target_agent"],
                                     m["status"], m["message_type"])
                        ]
                    elif isinstance(p, int):
                        # limit param — last numeric param
                        result = result[:p]
            return result

        # Conversations — params = (agent_id, limit)
        if "from conversations" in sql_lower:
            agent_id = params[0] if params else None
            if agent_id != "agent-alpha":
                return []  # Only agent-alpha has conversations
            limit = params[1] if len(params) > 1 else len(conversations)
            return conversations[:limit]

        return []

    async def mock_query_one(sql, params=()):
        sql_lower = sql.lower().strip()
        # COUNT(*) for bus_messages
        if "count(*)" in sql_lower and "bus_messages" in sql_lower:
            return {"total": 3}
        # MCP registry single entry
        if "from mcp_registry" in sql_lower and params:
            matches = [r for r in mcp_registry if r["registry_id"] == params[0]]
            return matches[0] if matches else None
        rows = await mock_query(sql, params)
        return rows[0] if rows else None

    # Mock pool for _get_status's direct pool.fetchval call
    mock_pool = AsyncMock()
    mock_pool.fetchval = AsyncMock(return_value=1024 * 1024 * 10)  # 10MB
    mock_pool.acquire = MagicMock()

    async def mock_get_pool():
        return mock_pool

    with (
        patch.object(mod, "_query", side_effect=mock_query),
        patch.object(mod, "_query_one", side_effect=mock_query_one),
        patch.object(mod, "_get_pool", side_effect=mock_get_pool),
    ):
        yield tmp_path, db_path


# ── Agent Catalog Tests ─────────────────────────────────────────────

class TestListAgents:
    async def test_lists_all_agents(self, tmp_agora):
        result = json.loads(await agora_list_agents())
        assert result["count"] == 3
        ids = [a["agent_id"] for a in result["agents"]]
        assert "agent-alpha" in ids
        assert "agent-beta" in ids
        assert "agent-gamma" in ids

    async def test_agent_summary_fields(self, tmp_agora):
        result = json.loads(await agora_list_agents())
        alpha = next(a for a in result["agents"] if a["agent_id"] == "agent-alpha")
        assert alpha["name"] == "Agent Alpha"
        assert alpha["mcp_server_count"] == 1
        assert "testing" in alpha["capabilities"]

    async def test_empty_catalog(self, tmp_agora):
        tmp_path, _ = tmp_agora
        # Remove all YAML files
        for f in (tmp_path / "config" / "agents").glob("*.yaml"):
            f.unlink()
        result = json.loads(await agora_list_agents())
        assert result["count"] == 0
        assert result["agents"] == []


class TestGetAgent:
    async def test_existing_agent(self, tmp_agora):
        result = json.loads(await agora_get_agent("agent-alpha"))
        assert result["agent_id"] == "agent-alpha"
        assert result["name"] == "Agent Alpha"
        assert "system_prompt" in result
        assert len(result["mcp_servers"]) == 1

    async def test_nonexistent_agent(self, tmp_agora):
        result = json.loads(await agora_get_agent("does-not-exist"))
        assert "error" in result


# ── Project Tests ───────────────────────────────────────────────────

class TestListProjects:
    async def test_lists_projects(self, tmp_agora):
        result = json.loads(await agora_list_projects())
        assert result["count"] == 1
        assert result["projects"][0]["project_id"] == "test-project"

    async def test_empty_projects(self, tmp_agora):
        tmp_path, _ = tmp_agora
        for f in (tmp_path / "config" / "projects").glob("*.yaml"):
            f.unlink()
        result = json.loads(await agora_list_projects())
        assert result["count"] == 0


class TestGetProject:
    async def test_existing_project(self, tmp_agora):
        result = json.loads(await agora_get_project("test-project"))
        assert result["project_id"] == "test-project"
        assert result["name"] == "Test Project"
        # Should resolve agent details
        assert len(result["agent_details"]) == 2
        alpha_detail = next(
            d for d in result["agent_details"] if d["agent_id"] == "agent-alpha"
        )
        assert alpha_detail["name"] == "Agent Alpha"

    async def test_nonexistent_project(self, tmp_agora):
        result = json.loads(await agora_get_project("nope"))
        assert "error" in result

    async def test_project_with_missing_agent(self, tmp_agora):
        """A project referencing an agent not in the catalog."""
        tmp_path, _ = tmp_agora
        broken_project = {
            "project_id": "broken",
            "name": "Broken",
            "description": "Has a ghost agent",
            "agent_ids": ["agent-alpha", "ghost-agent"],
        }
        (tmp_path / "config" / "projects" / "broken.yaml").write_text(
            yaml.dump(broken_project)
        )
        result = json.loads(await agora_get_project("broken"))
        ghost = next(
            d for d in result["agent_details"] if d["agent_id"] == "ghost-agent"
        )
        assert "not found" in ghost["name"]


class TestUnassignedAgents:
    async def test_finds_unassigned(self, tmp_agora):
        result = json.loads(await agora_get_unassigned_agents())
        assert result["count"] == 1
        assert result["unassigned"][0]["agent_id"] == "agent-gamma"
        assert result["total_agents"] == 3


# ── MCP Registry Tests ─────────────────────────────────────────────

class TestListMCPRegistry:
    async def test_lists_entries(self, tmp_agora_with_db):
        result = json.loads(await agora_list_mcp_registry())
        assert result["count"] == 2
        ids = [e["registry_id"] for e in result["entries"]]
        assert "filesystem" in ids
        assert "github" in ids

    async def test_env_keys_not_values(self, tmp_agora_with_db):
        """Env var values should not be exposed (security), only keys."""
        result = json.loads(await agora_list_mcp_registry())
        github = next(e for e in result["entries"] if e["registry_id"] == "github")
        assert "GITHUB_TOKEN" in github["env_keys"]
        # The actual token value should NOT appear in the list view
        assert "ghp_xxx" not in json.dumps(github)


class TestGetMCPEntry:
    async def test_existing_entry(self, tmp_agora_with_db):
        result = json.loads(await agora_get_mcp_entry("filesystem"))
        assert result["registry_id"] == "filesystem"
        assert result["command"] == "npx"

    async def test_full_env_in_detail_view(self, tmp_agora_with_db):
        """Detail view DOES include full env (needed for config)."""
        result = json.loads(await agora_get_mcp_entry("github"))
        assert result["env"]["GITHUB_TOKEN"] == "ghp_xxx"

    async def test_nonexistent_entry(self, tmp_agora_with_db):
        result = json.loads(await agora_get_mcp_entry("nope"))
        assert "error" in result


# ── Bus Message Tests ───────────────────────────────────────────────

class TestBusMessages:
    async def test_get_all_messages(self, tmp_agora_with_db):
        result = json.loads(await agora_get_bus_messages())
        assert result["count"] == 3

    async def test_filter_by_agent(self, tmp_agora_with_db):
        result = json.loads(await agora_get_bus_messages(agent_id="agent-alpha"))
        assert result["count"] == 3  # Alpha is source or target of all 3

    async def test_filter_by_status(self, tmp_agora_with_db):
        result = json.loads(await agora_get_bus_messages(status="queued"))
        assert result["count"] == 1
        assert result["messages"][0]["message_id"] == "msg-001"

    async def test_filter_by_type(self, tmp_agora_with_db):
        result = json.loads(await agora_get_bus_messages(message_type="notification"))
        assert result["count"] == 1
        assert result["messages"][0]["subject"] == "Deploy complete"

    async def test_limit(self, tmp_agora_with_db):
        result = json.loads(await agora_get_bus_messages(limit=1))
        assert result["count"] == 1

    async def test_limit_capped_at_200(self, tmp_agora_with_db):
        result = json.loads(await agora_get_bus_messages(limit=999))
        assert result["filters"]["limit"] == 200


class TestBusStats:
    async def test_stats(self, tmp_agora_with_db):
        result = json.loads(await agora_get_bus_stats())
        assert result["total_messages"] == 3
        assert result["by_status"]["queued"] == 1
        assert result["by_status"]["delivered"] == 1
        assert result["by_status"]["read"] == 1
        assert result["by_type"]["query"] == 1
        assert result["by_type"]["response"] == 1
        assert result["by_type"]["notification"] == 1


# ── Conversation History Tests ──────────────────────────────────────

class TestConversationHistory:
    async def test_get_history(self, tmp_agora_with_db):
        result = json.loads(await agora_get_conversation_history("agent-alpha"))
        assert result["count"] == 3
        assert result["agent_id"] == "agent-alpha"

    async def test_chronological_order(self, tmp_agora_with_db):
        """Messages should be in chronological order (oldest first)."""
        result = json.loads(await agora_get_conversation_history("agent-alpha"))
        messages = result["messages"]
        assert messages[0]["role"] == "user"
        assert messages[1]["role"] == "assistant"

    async def test_long_content_truncated(self, tmp_agora_with_db):
        """Messages over 500 chars should show preview + length."""
        result = json.loads(await agora_get_conversation_history("agent-alpha"))
        long_msg = result["messages"][2]
        assert "content_preview" in long_msg
        assert long_msg["content_length"] == 1000
        assert len(long_msg["content_preview"]) < 600

    async def test_limit(self, tmp_agora_with_db):
        result = json.loads(
            await agora_get_conversation_history("agent-alpha", limit=1)
        )
        assert result["count"] == 1

    async def test_nonexistent_agent(self, tmp_agora_with_db):
        result = json.loads(
            await agora_get_conversation_history("nobody")
        )
        assert result["count"] == 0


# ── Status Tests ────────────────────────────────────────────────────

class TestStatus:
    async def test_comprehensive_status(self, tmp_agora_with_db):
        result = json.loads(await agora_get_status())
        assert result["platform"] == "Agora"
        assert result["agents"]["count"] == 3
        assert result["projects"]["count"] == 1
        assert result["mcp_registry"]["count"] == 2
        assert "queued" in result["bus"]
        assert result["database"]["backend"] == "postgresql"
        assert result["database"]["status"] == "connected"
        assert len(result["workspaces"]) == 3  # alpha, beta, _shared
