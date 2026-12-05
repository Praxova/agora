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

"""Tests for ProjectManager — project teams and agent assignments."""

from __future__ import annotations

import pytest
import yaml
from pathlib import Path
from unittest.mock import MagicMock

from agora.core.models import AgentConfig, ProjectConfig
from agora.core.project_manager import ProjectManager, ALL_AGENTS_PROJECT


# ── Fixtures ────────────────────────────────────────────────────────

def _make_agent(agent_id: str, name: str = "") -> AgentConfig:
    return AgentConfig(
        agent_id=agent_id,
        name=name or agent_id.title(),
        description=f"Test agent {agent_id}",
        capabilities=["test"],
        system_prompt="You are a test agent.",
    )


@pytest.fixture
def mock_registry():
    """Registry with 4 test agents."""
    registry = MagicMock()
    agents = [
        _make_agent("programmer", "Programmer"),
        _make_agent("engineering-manager", "Engineering Manager"),
        _make_agent("marketing-manager", "Marketing Manager"),
        _make_agent("it-agent-dev", "IT Agent Dev"),
    ]
    registry.list_agents.return_value = agents
    registry.get.side_effect = lambda aid: next(
        (a for a in agents if a.agent_id == aid), None
    )
    return registry


@pytest.fixture
def projects_dir(tmp_path):
    """Temporary directory for project YAML files."""
    d = tmp_path / "projects"
    d.mkdir()
    return d


@pytest.fixture
def pm(mock_registry, projects_dir):
    """ProjectManager instance with test registry and temp dir."""
    return ProjectManager(registry=mock_registry, config_dir=projects_dir)


# ── Load / Save / Delete ────────────────────────────────────────────

class TestLoadSaveDelete:
    def test_save_creates_yaml(self, pm, projects_dir):
        project = ProjectConfig(
            project_id="test-proj",
            name="Test Project",
            description="A test project",
            agent_ids=["programmer", "it-agent-dev"],
        )
        path = pm.save_project(project)
        assert path.exists()
        data = yaml.safe_load(path.read_text())
        assert data["project_id"] == "test-proj"
        assert data["agent_ids"] == ["programmer", "it-agent-dev"]

    def test_load_projects_reads_yaml(self, pm, projects_dir):
        # Write a YAML file manually
        (projects_dir / "dev.yaml").write_text(yaml.dump({
            "project_id": "dev",
            "name": "Dev Team",
            "description": "Developers",
            "agent_ids": ["programmer"],
        }))
        pm.load_projects()
        projects = pm.list_projects()
        assert len(projects) == 1
        assert projects[0].project_id == "dev"

    def test_delete_project(self, pm, projects_dir):
        project = ProjectConfig(project_id="temp", name="Temp")
        pm.save_project(project)
        assert (projects_dir / "temp.yaml").exists()
        pm.delete_project("temp")
        assert not (projects_dir / "temp.yaml").exists()
        assert pm.get_project("temp") is None

    def test_delete_all_raises(self, pm):
        with pytest.raises(ValueError, match="Cannot delete"):
            pm.delete_project("_all")


# ── Active Project Switching ────────────────────────────────────────

class TestActiveProject:
    def test_default_is_all(self, pm):
        assert pm.active_project_id == "_all"
        assert pm.active_project.project_id == "_all"

    def test_set_active(self, pm):
        pm.save_project(ProjectConfig(
            project_id="dev", name="Dev", agent_ids=["programmer"],
        ))
        pm.set_active("dev")
        assert pm.active_project_id == "dev"
        assert pm.active_project.name == "Dev"

    def test_set_active_unknown_raises(self, pm):
        with pytest.raises(ValueError, match="Unknown project"):
            pm.set_active("nonexistent")

    def test_delete_active_resets_to_all(self, pm):
        pm.save_project(ProjectConfig(project_id="temp", name="Temp"))
        pm.set_active("temp")
        pm.delete_project("temp")
        assert pm.active_project_id == "_all"


# ── get_active_agents Filtering ─────────────────────────────────────

class TestGetActiveAgents:
    def test_all_returns_everything(self, pm):
        agents = pm.get_active_agents()
        assert len(agents) == 4  # All 4 mock agents

    def test_project_filters_agents(self, pm):
        pm.save_project(ProjectConfig(
            project_id="small", name="Small",
            agent_ids=["programmer", "engineering-manager"],
        ))
        pm.set_active("small")
        agents = pm.get_active_agents()
        assert set(agents.keys()) == {"programmer", "engineering-manager"}

    def test_missing_agent_id_skipped(self, pm):
        """Agent IDs in project that don't exist in registry are ignored."""
        pm.save_project(ProjectConfig(
            project_id="broken", name="Broken",
            agent_ids=["programmer", "ghost-agent"],
        ))
        pm.set_active("broken")
        agents = pm.get_active_agents()
        assert set(agents.keys()) == {"programmer"}


# ── Agent Membership ────────────────────────────────────────────────

class TestAgentMembership:
    def test_add_agent_to_project(self, pm):
        pm.save_project(ProjectConfig(
            project_id="team", name="Team", agent_ids=["programmer"],
        ))
        pm.add_agent_to_project("team", "it-agent-dev")
        project = pm.get_project("team")
        assert "it-agent-dev" in project.agent_ids

    def test_add_duplicate_is_noop(self, pm):
        pm.save_project(ProjectConfig(
            project_id="team", name="Team", agent_ids=["programmer"],
        ))
        pm.add_agent_to_project("team", "programmer")
        assert pm.get_project("team").agent_ids.count("programmer") == 1

    def test_remove_agent_from_project(self, pm):
        pm.save_project(ProjectConfig(
            project_id="team", name="Team",
            agent_ids=["programmer", "it-agent-dev"],
        ))
        pm.remove_agent_from_project("team", "programmer")
        assert "programmer" not in pm.get_project("team").agent_ids

    def test_add_to_unknown_project_raises(self, pm):
        with pytest.raises(ValueError):
            pm.add_agent_to_project("nope", "programmer")


# ── Cross-Reference Queries ─────────────────────────────────────────

class TestQueries:
    def test_get_agent_projects(self, pm):
        pm.save_project(ProjectConfig(
            project_id="a", name="A", agent_ids=["programmer"],
        ))
        pm.save_project(ProjectConfig(
            project_id="b", name="B", agent_ids=["programmer", "it-agent-dev"],
        ))
        projects = pm.get_agent_projects("programmer")
        assert len(projects) == 2
        ids = {p.project_id for p in projects}
        assert ids == {"a", "b"}

    def test_get_unassigned_agents(self, pm):
        pm.save_project(ProjectConfig(
            project_id="team", name="Team",
            agent_ids=["programmer", "engineering-manager"],
        ))
        unassigned = pm.get_unassigned_agents()
        unassigned_ids = {a.agent_id for a in unassigned}
        assert "marketing-manager" in unassigned_ids
        assert "it-agent-dev" in unassigned_ids
        assert "programmer" not in unassigned_ids

    def test_virtual_all_project(self, pm):
        """The _all project is always accessible."""
        project = pm.get_project("_all")
        assert project is not None
        assert project.project_id == "_all"
        assert project.name == "All Agents"
