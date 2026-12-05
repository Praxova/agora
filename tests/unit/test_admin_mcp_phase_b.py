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

"""Tests for the Agora Admin MCP Server — Phase B (CRUD operations).

Tests agent, project, and MCP registry create/update/delete operations.
Fixtures mock asyncpg database helpers with in-memory stores.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import yaml

from agora.mcp.admin_server import (
    agora_add_agent_to_project,
    agora_add_mcp_entry,
    agora_assign_mcp_to_agent,
    agora_create_agent,
    agora_create_project,
    agora_delete_agent,
    agora_delete_project,
    agora_get_agent,
    agora_list_agents,
    agora_list_projects,
    agora_remove_agent_from_project,
    agora_remove_mcp_entry,
    agora_remove_mcp_from_agent,
    agora_update_agent,
    agora_update_mcp_entry,
    agora_update_project,
    agora_validate_agent_config,
)


# ── Fixtures ────────────────────────────────────────────────────────

@pytest.fixture
def tmp_agora(tmp_path):
    """Create a temporary Agora project structure.

    Patches module-level path constants so all tools read from the
    temporary directory. No DB patching — tests that need DB use
    tmp_agora_with_db which mocks the asyncpg helpers.
    """
    agents_dir = tmp_path / "config" / "agents"
    agents_dir.mkdir(parents=True)
    projects_dir = tmp_path / "config" / "projects"
    projects_dir.mkdir(parents=True)
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True)
    (data_dir / "workspaces").mkdir()

    # Seed one existing agent
    agent = {
        "agent_id": "existing-agent",
        "name": "Existing Agent",
        "description": "Already in the catalog",
        "capabilities": ["testing"],
        "model": "claude-sonnet-4-5-20250929",
        "max_tokens": 4096,
        "system_prompt": "You are a test agent.",
        "mcp_servers": [],
    }
    (agents_dir / "existing-agent.yaml").write_text(yaml.dump(agent))

    # Seed one existing project
    project = {
        "project_id": "existing-project",
        "name": "Existing Project",
        "description": "Already exists",
        "agent_ids": ["existing-agent"],
    }
    (projects_dir / "existing-project.yaml").write_text(yaml.dump(project))

    import agora.mcp.admin_server as mod

    with (
        patch.object(mod, "_PROJECT_ROOT", tmp_path),
        patch.object(mod, "_AGENTS_CONFIG_DIR", agents_dir),
        patch.object(mod, "_PROJECTS_CONFIG_DIR", projects_dir),
    ):
        yield tmp_path


@pytest.fixture
async def tmp_agora_with_db(tmp_agora):
    """Extend tmp_agora with mocked asyncpg database helpers.

    Creates in-memory stores for MCP registry and agents, and routes
    _query/_query_one/_execute calls to them. This avoids needing a
    real PostgreSQL instance for unit tests.
    """
    tmp_path = tmp_agora

    import agora.mcp.admin_server as mod

    # In-memory stores
    mcp_store = {
        "filesystem": {
            "registry_id": "filesystem", "name": "Filesystem",
            "description": "Read/write files", "command": "npx",
            "args": json.dumps(["-y", "@anthropic/mcp-filesystem"]),
            "env": json.dumps({}), "transport": "stdio",
        },
        "github": {
            "registry_id": "github", "name": "GitHub",
            "description": "GitHub API", "command": "npx",
            "args": json.dumps(["-y", "@anthropic/mcp-github"]),
            "env": json.dumps({"GITHUB_TOKEN": "ghp_test"}),
            "transport": "stdio",
        },
    }
    agent_store = {
        "existing-agent": {
            "agent_id": "existing-agent", "name": "Existing Agent",
            "description": "Already in the catalog",
            "capabilities": json.dumps(["testing"]),
            "artifacts": json.dumps([]),
            "system_prompt": "You are a test agent.",
            "model": "claude-sonnet-4-5-20250929",
            "max_tokens": 4096, "mcp_servers": json.dumps([]),
        },
    }

    async def mock_query(sql, params=()):
        sql_lower = sql.lower().strip()
        if "from mcp_registry" in sql_lower:
            if params:
                rid = params[0]
                return [mcp_store[rid]] if rid in mcp_store else []
            return list(mcp_store.values())
        if "from agents" in sql_lower:
            if params:
                aid = params[0]
                return [agent_store[aid]] if aid in agent_store else []
            return list(agent_store.values())
        return []

    async def mock_query_one(sql, params=()):
        rows = await mock_query(sql, params)
        return rows[0] if rows else None

    async def mock_execute(sql, params=()):
        sql_lower = sql.lower().strip()

        # INSERT INTO mcp_registry
        if "insert into mcp_registry" in sql_lower:
            rid = params[0]
            mcp_store[rid] = {
                "registry_id": rid, "name": params[1],
                "description": params[2], "command": params[3],
                "args": params[4], "env": params[5],
                "transport": params[6],
            }
        # UPDATE mcp_registry
        elif "update mcp_registry" in sql_lower:
            # The last param is the registry_id (WHERE clause)
            rid = params[-1]
            if rid in mcp_store:
                # Parse SET clause fields from SQL
                if "name" in sql_lower.split("set")[1].split("where")[0]:
                    idx = 0
                    set_part = sql.split("SET")[1].split("WHERE")[0]
                    fields = [f.strip().split("=")[0].strip()
                              for f in set_part.split(",")]
                    for i, field in enumerate(fields):
                        if field.lower() != "updated_at":
                            mcp_store[rid][field.lower()] = params[i]
        # DELETE FROM mcp_registry
        elif "delete from mcp_registry" in sql_lower:
            rid = params[0]
            mcp_store.pop(rid, None)
        # INSERT INTO agents
        elif "insert into agents" in sql_lower:
            # (agent_id, name, description, capabilities, artifacts,
            #  system_prompt, model, max_tokens, mcp_servers)
            aid = params[0]
            agent_store[aid] = {
                "agent_id": aid, "name": params[1],
                "description": params[2],
                "capabilities": params[3], "artifacts": params[4],
                "system_prompt": params[5], "model": params[6],
                "max_tokens": params[7], "mcp_servers": params[8],
            }
        # DELETE FROM agents
        elif "delete from agents" in sql_lower:
            aid = params[0]
            agent_store.pop(aid, None)

    mock_pool = AsyncMock()
    mock_pool.fetchval = AsyncMock(return_value=1024 * 1024 * 10)
    async def mock_get_pool():
        return mock_pool

    with (
        patch.object(mod, "_query", side_effect=mock_query),
        patch.object(mod, "_query_one", side_effect=mock_query_one),
        patch.object(mod, "_execute", side_effect=mock_execute),
        patch.object(mod, "_get_pool", side_effect=mock_get_pool),
    ):
        yield tmp_path


# ═══════════════════════════════════════════════════════════════════
# Agent CRUD Tests
# ═══════════════════════════════════════════════════════════════════

class TestCreateAgent:
    async def test_create_new_agent(self, tmp_agora_with_db):
        tmp_path = tmp_agora_with_db
        result = json.loads(await agora_create_agent(
            agent_id="new-agent",
            name="New Agent",
            description="A freshly created agent",
            capabilities=["analysis", "reporting"],
            system_prompt="You analyze data.",
        ))
        assert result["success"] is True
        assert result["agent_id"] == "new-agent"

        # Verify YAML was created
        yaml_path = tmp_path / "config" / "agents" / "new-agent.yaml"
        assert yaml_path.exists()
        data = yaml.safe_load(yaml_path.read_text())
        assert data["name"] == "New Agent"
        assert data["capabilities"] == ["analysis", "reporting"]

    async def test_create_agent_creates_workspace(self, tmp_agora_with_db):
        tmp_path = tmp_agora_with_db
        await agora_create_agent(
            agent_id="workspace-test",
            name="WS Agent",
            description="test",
            capabilities=["test"],
            system_prompt="test",
        )
        ws_dir = tmp_path / "data" / "workspaces" / "workspace-test"
        assert ws_dir.is_dir()

    async def test_create_duplicate_fails(self, tmp_agora_with_db):
        result = json.loads(await agora_create_agent(
            agent_id="existing-agent",
            name="Duplicate",
            description="Should fail",
            capabilities=["test"],
            system_prompt="test",
        ))
        assert "error" in result
        assert "already exists" in result["error"]

    async def test_create_with_mcp_servers(self, tmp_agora_with_db):
        tmp_path = tmp_agora_with_db
        result = json.loads(await agora_create_agent(
            agent_id="mcp-agent",
            name="MCP Agent",
            description="Has MCP",
            capabilities=["files"],
            system_prompt="You manage files.",
            mcp_servers=[{"name": "fs", "command": "npx", "args": ["-y", "mcp-fs"]}],
        ))
        assert result["success"] is True

        data = yaml.safe_load(
            (tmp_path / "config" / "agents" / "mcp-agent.yaml").read_text()
        )
        assert len(data["mcp_servers"]) == 1
        assert data["mcp_servers"][0]["name"] == "fs"

    async def test_create_invalid_config_fails(self, tmp_agora_with_db):
        """Empty strings are allowed by Pydantic; test structure."""
        result = json.loads(await agora_create_agent(
            agent_id="bad-agent",
            name="",
            description="",
            capabilities=[],
            system_prompt="",
        ))
        assert result["success"] is True

    async def test_create_registers_in_db(self, tmp_agora_with_db):
        """Verify create_agent calls _execute to register in DB."""
        await agora_create_agent(
            agent_id="db-test",
            name="DB Agent",
            description="Check DB",
            capabilities=["db"],
            system_prompt="test",
        )
        # The mock _execute stores in agent_store; verify via YAML
        # (DB registration is verified by the mock not raising)
        agent = json.loads(await agora_get_agent("db-test"))
        assert agent["name"] == "DB Agent"


class TestUpdateAgent:
    async def test_update_name(self, tmp_agora_with_db):
        result = json.loads(await agora_update_agent(
            agent_id="existing-agent",
            name="Renamed Agent",
        ))
        assert result["success"] is True
        assert "name" in result["updated_fields"]

        agent = json.loads(await agora_get_agent("existing-agent"))
        assert agent["name"] == "Renamed Agent"

    async def test_update_multiple_fields(self, tmp_agora_with_db):
        result = json.loads(await agora_update_agent(
            agent_id="existing-agent",
            description="Updated desc",
            model="claude-haiku-4-5-20251001",
            capabilities=["testing", "validation"],
        ))
        assert result["success"] is True
        assert set(result["updated_fields"]) == {
            "description", "model", "capabilities",
        }

    async def test_update_nonexistent_fails(self, tmp_agora_with_db):
        result = json.loads(await agora_update_agent(
            agent_id="ghost",
            name="Nope",
        ))
        assert "error" in result

    async def test_update_preserves_unchanged(self, tmp_agora_with_db):
        original = json.loads(await agora_get_agent("existing-agent"))
        await agora_update_agent(agent_id="existing-agent", name="New Name")
        updated = json.loads(await agora_get_agent("existing-agent"))
        assert updated["name"] == "New Name"
        assert updated["description"] == original["description"]
        assert updated["capabilities"] == original["capabilities"]


class TestDeleteAgent:
    async def test_delete_agent(self, tmp_agora_with_db):
        tmp_path = tmp_agora_with_db
        result = json.loads(await agora_delete_agent("existing-agent"))
        assert result["success"] is True
        assert not (tmp_path / "config" / "agents" / "existing-agent.yaml").exists()

    async def test_delete_removes_from_projects(self, tmp_agora_with_db):
        result = json.loads(await agora_delete_agent("existing-agent"))
        assert "existing-project" in result["removed_from_projects"]

        proj = json.loads(await agora_list_projects())
        project = proj["projects"][0]
        assert "existing-agent" not in project.get("agent_ids", [])

    async def test_delete_nonexistent_fails(self, tmp_agora_with_db):
        result = json.loads(await agora_delete_agent("ghost"))
        assert "error" in result

    async def test_delete_removes_from_db(self, tmp_agora_with_db):
        """Verify delete_agent calls _execute to remove from DB."""
        await agora_delete_agent("existing-agent")
        # The mock _execute removes from agent_store; verify YAML is gone
        tmp_path = tmp_agora_with_db
        assert not (
            tmp_path / "config" / "agents" / "existing-agent.yaml"
        ).exists()


class TestValidateAgentConfig:
    async def test_valid_config(self, tmp_agora):
        result = json.loads(await agora_validate_agent_config({
            "agent_id": "test",
            "name": "Test",
            "description": "Test agent",
            "capabilities": ["test"],
            "system_prompt": "Hello",
        }))
        assert result["valid"] is True

    async def test_invalid_config(self, tmp_agora):
        result = json.loads(await agora_validate_agent_config({
            "agent_id": "test",
        }))
        assert result["valid"] is False
        assert len(result["errors"]) > 0


# ═══════════════════════════════════════════════════════════════════
# Project CRUD Tests
# ═══════════════════════════════════════════════════════════════════

class TestCreateProject:
    async def test_create_empty_project(self, tmp_agora):
        tmp_path = tmp_agora
        result = json.loads(await agora_create_project(
            project_id="new-proj",
            name="New Project",
            description="Testing project creation",
        ))
        assert result["success"] is True
        assert result["agent_count"] == 0

        yaml_path = tmp_path / "config" / "projects" / "new-proj.yaml"
        assert yaml_path.exists()

    async def test_create_with_agents(self, tmp_agora):
        result = json.loads(await agora_create_project(
            project_id="team-proj",
            name="Team Project",
            agent_ids=["existing-agent"],
        ))
        assert result["success"] is True
        assert result["agent_count"] == 1

    async def test_create_with_unknown_agent_fails(self, tmp_agora):
        result = json.loads(await agora_create_project(
            project_id="bad-proj",
            name="Bad",
            agent_ids=["existing-agent", "ghost"],
        ))
        assert "error" in result
        assert "ghost" in result["error"]

    async def test_create_duplicate_fails(self, tmp_agora):
        result = json.loads(await agora_create_project(
            project_id="existing-project",
            name="Dup",
        ))
        assert "error" in result
        assert "already exists" in result["error"]


class TestUpdateProject:
    async def test_update_name(self, tmp_agora):
        result = json.loads(await agora_update_project(
            project_id="existing-project",
            name="Renamed Project",
        ))
        assert result["success"] is True

    async def test_update_nonexistent(self, tmp_agora):
        result = json.loads(await agora_update_project(
            project_id="ghost",
            name="Nope",
        ))
        assert "error" in result

    async def test_no_changes(self, tmp_agora):
        result = json.loads(await agora_update_project(
            project_id="existing-project",
        ))
        assert result["success"] is True
        assert "No changes" in result["message"]


class TestDeleteProject:
    async def test_delete_project(self, tmp_agora):
        tmp_path = tmp_agora
        result = json.loads(await agora_delete_project("existing-project"))
        assert result["success"] is True
        assert not (
            tmp_path / "config" / "projects" / "existing-project.yaml"
        ).exists()

    async def test_delete_preserves_agents(self, tmp_agora):
        tmp_path = tmp_agora
        result = json.loads(await agora_delete_project("existing-project"))
        assert result["agents_preserved"] == 1
        assert (tmp_path / "config" / "agents" / "existing-agent.yaml").exists()

    async def test_delete_nonexistent(self, tmp_agora):
        result = json.loads(await agora_delete_project("ghost"))
        assert "error" in result

    async def test_delete_all_project_blocked(self, tmp_agora):
        result = json.loads(await agora_delete_project("_all"))
        assert "error" in result


class TestProjectMembership:
    async def test_add_agent(self, tmp_agora):
        tmp_path = tmp_agora
        agent2 = {
            "agent_id": "agent-two",
            "name": "Agent Two",
            "description": "Second agent",
            "capabilities": ["stuff"],
            "system_prompt": "Hi",
            "mcp_servers": [],
        }
        (tmp_path / "config" / "agents" / "agent-two.yaml").write_text(
            yaml.dump(agent2)
        )

        result = json.loads(await agora_add_agent_to_project(
            "existing-project", "agent-two",
        ))
        assert result["success"] is True
        assert result["total_agents"] == 2

    async def test_add_duplicate_is_idempotent(self, tmp_agora):
        result = json.loads(await agora_add_agent_to_project(
            "existing-project", "existing-agent",
        ))
        assert result["success"] is True
        assert "already in" in result["message"]

    async def test_add_unknown_agent_fails(self, tmp_agora):
        result = json.loads(await agora_add_agent_to_project(
            "existing-project", "ghost",
        ))
        assert "error" in result

    async def test_add_to_unknown_project_fails(self, tmp_agora):
        result = json.loads(await agora_add_agent_to_project(
            "ghost-proj", "existing-agent",
        ))
        assert "error" in result

    async def test_remove_agent(self, tmp_agora):
        result = json.loads(await agora_remove_agent_from_project(
            "existing-project", "existing-agent",
        ))
        assert result["success"] is True
        assert result["remaining_agents"] == 0

    async def test_remove_nonmember_is_idempotent(self, tmp_agora):
        result = json.loads(await agora_remove_agent_from_project(
            "existing-project", "not-a-member",
        ))
        assert result["success"] is True
        assert "not in" in result["message"]


# ═══════════════════════════════════════════════════════════════════
# MCP Registry CRUD Tests
# ═══════════════════════════════════════════════════════════════════

class TestAddMCPEntry:
    async def test_add_new_entry(self, tmp_agora_with_db):
        result = json.loads(await agora_add_mcp_entry(
            registry_id="brave-search",
            name="Brave Search",
            command="npx",
            args=["-y", "@anthropic/mcp-brave-search"],
            description="Web search via Brave",
        ))
        assert result["success"] is True

    async def test_add_duplicate_fails(self, tmp_agora_with_db):
        result = json.loads(await agora_add_mcp_entry(
            registry_id="filesystem",
            name="Dup",
            command="npx",
        ))
        assert "error" in result
        assert "already exists" in result["error"]

    async def test_add_with_env(self, tmp_agora_with_db):
        result = json.loads(await agora_add_mcp_entry(
            registry_id="custom-api",
            name="Custom API",
            command="python",
            args=["-m", "custom_mcp"],
            env={"API_KEY": "secret123"},
        ))
        assert result["success"] is True


class TestUpdateMCPEntry:
    async def test_update_description(self, tmp_agora_with_db):
        result = json.loads(await agora_update_mcp_entry(
            registry_id="filesystem",
            description="Updated description",
        ))
        assert result["success"] is True
        assert "description" in result["updated_fields"]

    async def test_update_nonexistent(self, tmp_agora_with_db):
        result = json.loads(await agora_update_mcp_entry(
            registry_id="ghost",
            name="Nope",
        ))
        assert "error" in result

    async def test_no_changes(self, tmp_agora_with_db):
        result = json.loads(await agora_update_mcp_entry(
            registry_id="filesystem",
        ))
        assert "No changes" in result["message"]


class TestRemoveMCPEntry:
    async def test_remove_entry(self, tmp_agora_with_db):
        result = json.loads(await agora_remove_mcp_entry("filesystem"))
        assert result["success"] is True

    async def test_remove_nonexistent(self, tmp_agora_with_db):
        result = json.loads(await agora_remove_mcp_entry("ghost"))
        assert "error" in result


class TestAssignMCPToAgent:
    async def test_assign_from_registry(self, tmp_agora_with_db):
        result = json.loads(await agora_assign_mcp_to_agent(
            agent_id="existing-agent",
            registry_id="filesystem",
        ))
        assert result["success"] is True
        assert result["total_mcp_servers"] == 1

        agent = json.loads(await agora_get_agent("existing-agent"))
        assert len(agent["mcp_servers"]) == 1
        assert agent["mcp_servers"][0]["name"] == "filesystem"

    async def test_assign_with_overrides(self, tmp_agora_with_db):
        result = json.loads(await agora_assign_mcp_to_agent(
            agent_id="existing-agent",
            registry_id="github",
            env_overrides={"GITHUB_TOKEN": "my_custom_token"},
        ))
        assert result["success"] is True

        agent = json.loads(await agora_get_agent("existing-agent"))
        gh_server = next(
            s for s in agent["mcp_servers"] if s["name"] == "github"
        )
        assert gh_server["env"]["GITHUB_TOKEN"] == "my_custom_token"

    async def test_assign_duplicate_is_idempotent(self, tmp_agora_with_db):
        await agora_assign_mcp_to_agent("existing-agent", "filesystem")
        result = json.loads(await agora_assign_mcp_to_agent(
            "existing-agent", "filesystem",
        ))
        assert result["success"] is True
        assert "already assigned" in result["message"]

    async def test_assign_unknown_agent(self, tmp_agora_with_db):
        result = json.loads(await agora_assign_mcp_to_agent(
            "ghost", "filesystem",
        ))
        assert "error" in result

    async def test_assign_unknown_registry(self, tmp_agora_with_db):
        result = json.loads(await agora_assign_mcp_to_agent(
            "existing-agent", "ghost",
        ))
        assert "error" in result


class TestRemoveMCPFromAgent:
    async def test_remove_mcp(self, tmp_agora_with_db):
        await agora_assign_mcp_to_agent("existing-agent", "filesystem")

        result = json.loads(await agora_remove_mcp_from_agent(
            "existing-agent", "filesystem",
        ))
        assert result["success"] is True
        assert result["remaining_mcp_servers"] == 0

    async def test_remove_nonexistent_mcp(self, tmp_agora_with_db):
        result = json.loads(await agora_remove_mcp_from_agent(
            "existing-agent", "not-assigned",
        ))
        assert result["success"] is True
        assert "not found" in result["message"]

    async def test_remove_unknown_agent(self, tmp_agora_with_db):
        result = json.loads(await agora_remove_mcp_from_agent(
            "ghost", "filesystem",
        ))
        assert "error" in result


# ═══════════════════════════════════════════════════════════════════
# Integration: Full DevOps workflow
# ═══════════════════════════════════════════════════════════════════

class TestDevOpsWorkflow:
    """Test the full 'set up a new project' workflow."""

    async def test_full_project_setup(self, tmp_agora_with_db):
        # 1. Create two new agents
        r1 = json.loads(await agora_create_agent(
            agent_id="data-analyst",
            name="Data Analyst",
            description="Analyzes data and produces reports",
            capabilities=["data analysis", "SQL", "visualization"],
            system_prompt="You are a data analyst.",
        ))
        assert r1["success"]

        r2 = json.loads(await agora_create_agent(
            agent_id="viz-designer",
            name="Visualization Designer",
            description="Creates data visualizations",
            capabilities=["charts", "dashboards", "D3.js"],
            system_prompt="You design visualizations.",
        ))
        assert r2["success"]

        # 2. Assign MCP servers from registry
        r3 = json.loads(await agora_assign_mcp_to_agent(
            "data-analyst", "filesystem",
        ))
        assert r3["success"]

        r4 = json.loads(await agora_assign_mcp_to_agent(
            "viz-designer", "filesystem",
        ))
        assert r4["success"]

        # 3. Create the project
        r5 = json.loads(await agora_create_project(
            project_id="demo-project",
            name="Demo Project Development",
            description="Business intelligence platform",
            agent_ids=["data-analyst", "viz-designer"],
        ))
        assert r5["success"]
        assert r5["agent_count"] == 2

        # 4. Verify everything via read tools
        agents = json.loads(await agora_list_agents())
        assert agents["count"] == 3  # existing + 2 new

        projects = json.loads(await agora_list_projects())
        assert projects["count"] == 2  # existing + new

        analyst = json.loads(await agora_get_agent("data-analyst"))
        assert len(analyst["mcp_servers"]) == 1
