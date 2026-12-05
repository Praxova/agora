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

"""Project Manager — manage project teams and agent assignments.

A project is a named team of agents selected from the global catalog.
The same agent can appear in multiple projects. Projects are stored
as lightweight YAML files that reference agents by ID.

Special project ID:
  - "_all" is a virtual project showing every agent in the catalog.
"""

from __future__ import annotations

import logging
from pathlib import Path

import yaml

from agora.core.config import paths
from agora.core.models import AgentConfig, ProjectConfig
from agora.core.registry import AgentRegistry

logger = logging.getLogger(__name__)

# Virtual project that shows all agents
ALL_AGENTS_PROJECT = ProjectConfig(
    project_id="_all",
    name="All Agents",
    description="Shows every agent in the catalog",
    agent_ids=[],
)


class ProjectManager:
    """Load, save, and manage project team configurations.

    Usage:
        pm = ProjectManager(registry)
        pm.load_projects()
        pm.set_active("agora-dev")
        agents = pm.get_active_agents()  # Only agents on this team
    """

    def __init__(
        self,
        registry: AgentRegistry,
        config_dir: Path | None = None,
    ):
        self.registry = registry
        self.config_dir = config_dir or paths.projects_config_dir
        self._projects: dict[str, ProjectConfig] = {}
        self._active_project_id: str = "_all"

    # ── Load / Save ─────────────────────────────────────────────────

    def load_projects(self) -> None:
        """Load all project configs from YAML files."""
        self._projects = {}
        self.config_dir.mkdir(parents=True, exist_ok=True)

        for path in sorted(self.config_dir.glob("*.yaml")):
            try:
                with open(path) as f:
                    data = yaml.safe_load(f)
                if data:
                    project = ProjectConfig(**data)
                    self._projects[project.project_id] = project
                    logger.info(
                        "Loaded project: %s (%d agents)",
                        project.project_id, len(project.agent_ids),
                    )
            except Exception as e:
                logger.error("Failed to load project %s: %s", path, e)

    def save_project(self, project: ProjectConfig) -> Path:
        """Write a project config to its YAML file."""
        self.config_dir.mkdir(parents=True, exist_ok=True)
        path = self._yaml_path(project.project_id)
        data = {
            "project_id": project.project_id,
            "name": project.name,
            "description": project.description,
            "agent_ids": project.agent_ids,
        }
        path.write_text(
            yaml.dump(data, default_flow_style=False, sort_keys=False),
            encoding="utf-8",
        )
        self._projects[project.project_id] = project
        logger.info("Saved project: %s → %s", project.project_id, path)
        return path

    def delete_project(self, project_id: str) -> None:
        """Delete a project config (does NOT delete its agents)."""
        if project_id == "_all":
            raise ValueError("Cannot delete the virtual 'All Agents' project")
        path = self._yaml_path(project_id)
        if path.exists():
            path.unlink()
        self._projects.pop(project_id, None)
        if self._active_project_id == project_id:
            self._active_project_id = "_all"
        logger.info("Deleted project: %s", project_id)

    # ── Active project ──────────────────────────────────────────────

    @property
    def active_project_id(self) -> str:
        return self._active_project_id

    @property
    def active_project(self) -> ProjectConfig:
        if self._active_project_id == "_all":
            return ALL_AGENTS_PROJECT
        return self._projects.get(self._active_project_id, ALL_AGENTS_PROJECT)

    def set_active(self, project_id: str) -> None:
        """Switch the active project."""
        if project_id != "_all" and project_id not in self._projects:
            raise ValueError(f"Unknown project: {project_id}")
        self._active_project_id = project_id
        logger.info("Active project: %s", project_id)

    def get_active_agents(self) -> dict[str, AgentConfig]:
        """Get agents for the active project.

        Returns all catalog agents if active project is "_all",
        otherwise returns only the agents listed in the project.
        """
        all_agents = {a.agent_id: a for a in self.registry.list_agents()}

        if self._active_project_id == "_all":
            return all_agents

        project = self.active_project
        return {
            aid: all_agents[aid]
            for aid in project.agent_ids
            if aid in all_agents
        }

    # ── Agent membership ────────────────────────────────────────────

    def add_agent_to_project(
        self, project_id: str, agent_id: str,
    ) -> None:
        """Add an agent to a project team."""
        project = self._projects.get(project_id)
        if not project:
            raise ValueError(f"Unknown project: {project_id}")
        if agent_id not in project.agent_ids:
            project.agent_ids.append(agent_id)
            self.save_project(project)
            logger.info("Added %s to project %s", agent_id, project_id)

    def remove_agent_from_project(
        self, project_id: str, agent_id: str,
    ) -> None:
        """Remove an agent from a project team (does NOT delete the agent)."""
        project = self._projects.get(project_id)
        if not project:
            raise ValueError(f"Unknown project: {project_id}")
        if agent_id in project.agent_ids:
            project.agent_ids.remove(agent_id)
            self.save_project(project)
            logger.info("Removed %s from project %s", agent_id, project_id)

    def get_agent_projects(self, agent_id: str) -> list[ProjectConfig]:
        """Find all projects that include a given agent."""
        return [
            p for p in self._projects.values()
            if agent_id in p.agent_ids
        ]

    # ── Queries ─────────────────────────────────────────────────────

    def list_projects(self) -> list[ProjectConfig]:
        """Return all projects (excluding the virtual _all)."""
        return list(self._projects.values())

    def get_project(self, project_id: str) -> ProjectConfig | None:
        if project_id == "_all":
            return ALL_AGENTS_PROJECT
        return self._projects.get(project_id)

    def get_unassigned_agents(self) -> list[AgentConfig]:
        """Find agents not assigned to any project."""
        assigned = set()
        for project in self._projects.values():
            assigned.update(project.agent_ids)
        return [
            a for a in self.registry.list_agents()
            if a.agent_id not in assigned
        ]

    # ── Helpers ─────────────────────────────────────────────────────

    def _yaml_path(self, project_id: str) -> Path:
        return self.config_dir / f"{project_id}.yaml"
