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

"""Agent Registry — capability-based service discovery.

The registry loads agent configurations and provides capability-based
lookup so agents (and the orchestrator) can find the right agent for
a given query without hardcoding agent names.

The full registry summary is injected into every agent's system prompt
so each agent knows who exists and what they handle.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import yaml

from agora.core.database import Database
from agora.core.models import AgentConfig

logger = logging.getLogger(__name__)


class AgentRegistry:
    """Manages agent configurations and capability-based discovery."""

    def __init__(self, db: Database):
        self.db = db
        self._agents: dict[str, AgentConfig] = {}

    async def load_from_directory(self, config_dir: Path) -> None:
        """Load all agent configs from YAML files in a directory."""
        config_dir = Path(config_dir)
        if not config_dir.exists():
            logger.warning("Agent config directory does not exist: %s", config_dir)
            return

        for path in sorted(config_dir.glob("*.yaml")):
            try:
                with open(path) as f:
                    data = yaml.safe_load(f)
                config = AgentConfig(**data)
                await self.register(config)
                logger.info("Loaded agent: %s from %s", config.agent_id, path.name)
            except Exception as e:
                logger.error("Failed to load agent config %s: %s", path, e)

    async def register(self, config: AgentConfig) -> None:
        """Register an agent in memory and persist to database."""
        self._agents[config.agent_id] = config

        await self.db.execute(
            """INSERT INTO agents
               (agent_id, name, description, capabilities, artifacts,
                system_prompt, model, max_tokens, mcp_servers, provider, updated_at)
               VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, NOW())
               ON CONFLICT (agent_id) DO UPDATE SET
                name = EXCLUDED.name,
                description = EXCLUDED.description,
                capabilities = EXCLUDED.capabilities,
                artifacts = EXCLUDED.artifacts,
                system_prompt = EXCLUDED.system_prompt,
                model = EXCLUDED.model,
                max_tokens = EXCLUDED.max_tokens,
                mcp_servers = EXCLUDED.mcp_servers,
                provider = EXCLUDED.provider,
                updated_at = NOW()""",
            config.agent_id,
            config.name,
            config.description,
            json.dumps(config.capabilities),
            json.dumps(config.can_provide_artifacts),
            config.system_prompt,
            config.model,
            config.max_tokens,
            json.dumps([s.model_dump() for s in config.mcp_servers]),
            json.dumps(config.provider.model_dump()) if config.provider else None,
        )

    def get(self, agent_id: str) -> AgentConfig | None:
        """Get an agent config by ID."""
        return self._agents.get(agent_id)

    def list_agents(self) -> list[AgentConfig]:
        """Return all registered agents."""
        return list(self._agents.values())

    def find_by_capability(self, capability: str) -> list[AgentConfig]:
        """Find agents whose capabilities match a keyword.

        Uses simple substring matching for now.
        Could be upgraded to semantic matching later.
        """
        capability_lower = capability.lower()
        matches = []
        for agent in self._agents.values():
            for cap in agent.capabilities:
                if capability_lower in cap.lower():
                    matches.append(agent)
                    break
        return matches

    def build_registry_prompt(self) -> str:
        """Build the registry summary that gets injected into every agent's system prompt.

        This is how each agent knows who exists and what they can do,
        without seeing each other's conversation history.
        """
        lines = ["## Available Agents in the Agora\n"]
        for agent in self._agents.values():
            lines.append(f"### {agent.name} (`{agent.agent_id}`)")
            lines.append(f"**Role:** {agent.description}")
            lines.append(f"**Capabilities:** {', '.join(agent.capabilities)}")
            if agent.can_provide_artifacts:
                lines.append(f"**Can provide:** {', '.join(agent.can_provide_artifacts)}")
            lines.append("")

        lines.append("## Inter-Agent Communication Rules\n")
        lines.append(
            "IMPORTANT: To communicate with another agent, you MUST call the "
            "`send_bus_message` tool. Never describe or narrate sending a message "
            "without actually invoking the tool — the message will not be delivered "
            "unless you use the tool. Every time you want to contact another agent, "
            "use the tool. Do not assume a previous tool call covers a new request."
        )
        lines.append("")

        return "\n".join(lines)
