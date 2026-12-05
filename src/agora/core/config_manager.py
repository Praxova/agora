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

"""Agent Config Manager — load, save, validate, and hot-reload agent configs.

Handles the round-trip between YAML files on disk and live AgentConfig
objects in the registry/orchestrator.  The GUI's config editor saves
through this class so changes hit YAML → registry → active runtimes
in one atomic operation.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml
from pydantic import ValidationError

from agora.core.config import paths
from agora.core.models import AgentConfig, MCPServerConfig

if TYPE_CHECKING:
    from agora.core.orchestrator import Orchestrator
    from agora.core.registry import AgentRegistry

logger = logging.getLogger(__name__)


# ── YAML helpers ────────────────────────────────────────────────────

# Keys in the order they appear in our YAML files (for human-friendly output)
_YAML_KEY_ORDER = [
    "agent_id", "name", "description", "capabilities",
    "can_provide_artifacts", "model", "max_tokens", "voice",
    "runtime_type", "working_directory", "venv_path",
    "system_prompt", "mcp_servers",
]


def _ordered_dump(data: dict[str, Any]) -> str:
    """Dump a dict to YAML with keys in a stable, human-friendly order."""
    ordered: dict[str, Any] = {}
    for key in _YAML_KEY_ORDER:
        if key in data:
            ordered[key] = data[key]
    # Append any extra keys not in our order list
    for key in data:
        if key not in ordered:
            ordered[key] = data[key]
    return yaml.dump(
        ordered,
        default_flow_style=False,
        sort_keys=False,
        allow_unicode=True,
        width=80,
    )


def _config_to_yaml_dict(config: AgentConfig) -> dict[str, Any]:
    """Convert an AgentConfig to a YAML-friendly dict.

    Keeps the output clean:
    - Omits can_provide_artifacts if empty
    - Converts MCPServerConfig objects to plain dicts
    - Omits default env/transport from MCP entries
    """
    data: dict[str, Any] = {
        "agent_id": config.agent_id,
        "name": config.name,
        "description": config.description,
        "capabilities": config.capabilities,
    }
    if config.can_provide_artifacts:
        data["can_provide_artifacts"] = config.can_provide_artifacts
    data["model"] = config.model
    data["max_tokens"] = config.max_tokens

    # Optional fields — only include if non-default.
    # Phase 7.7b: VoiceConfig serialises as a dict; round-trip via
    # model_dump() so the default-factory shape is preserved on disk.
    voice_dict = config.voice.model_dump()
    if voice_dict:
        data["voice"] = voice_dict
    if config.runtime_type and config.runtime_type != "messages":
        data["runtime_type"] = config.runtime_type
    if config.working_directory:
        data["working_directory"] = config.working_directory
    if config.venv_path:
        data["venv_path"] = config.venv_path
    # UG-2/H6a: serialise the provider block so a load→save round-trip (agent
    # editor / save_and_reload / create_agent) does NOT silently drop it — else a
    # hybrid's llama-server binding vanishes on the next save (the flakiness U-H's
    # fallback rung must not have). Round-trip via model_dump(), like `voice`.
    if config.provider is not None:
        data["provider"] = config.provider.model_dump()

    data["system_prompt"] = config.system_prompt

    mcp_list = []
    for s in config.mcp_servers:
        entry: dict[str, Any] = {
            "name": s.name,
            "command": s.command,
            "args": s.args,
        }
        if s.env:
            entry["env"] = s.env
        if s.transport != "stdio":
            entry["transport"] = s.transport
        mcp_list.append(entry)
    data["mcp_servers"] = mcp_list

    return data


# ── ConfigManager ───────────────────────────────────────────────────

class ConfigManager:
    """Load, save, validate, and hot-reload agent configurations.

    Usage:
        mgr = ConfigManager(registry, orchestrator, config_dir)
        errors = mgr.validate(raw_dict)     # check before saving
        await mgr.save_and_reload("programmer", updated_config)
    """

    def __init__(
        self,
        registry: AgentRegistry,
        orchestrator: Orchestrator | None = None,
        config_dir: Path | None = None,
    ):
        self.registry = registry
        self.orchestrator = orchestrator
        self.config_dir = config_dir or paths.agents_config_dir

    # ── Load ────────────────────────────────────────────────────────

    def load_yaml(self, agent_id: str) -> AgentConfig:
        """Load and validate a single agent config from its YAML file.

        Raises FileNotFoundError if the YAML doesn't exist.
        Raises pydantic.ValidationError if the content is invalid.
        """
        path = self._yaml_path(agent_id)
        if not path.exists():
            raise FileNotFoundError(f"No config file for agent: {agent_id}")
        with open(path) as f:
            data = yaml.safe_load(f)
        return AgentConfig(**data)

    def load_all(self) -> list[AgentConfig]:
        """Load all agent configs from the config directory."""
        configs = []
        for path in sorted(self.config_dir.glob("*.yaml")):
            try:
                with open(path) as f:
                    data = yaml.safe_load(f)
                configs.append(AgentConfig(**data))
            except Exception as e:
                logger.error("Failed to load %s: %s", path.name, e)
        return configs

    # ── Save ────────────────────────────────────────────────────────

    def save_yaml(self, config: AgentConfig) -> Path:
        """Write an AgentConfig to its YAML file.

        Returns the path written to.
        """
        self.config_dir.mkdir(parents=True, exist_ok=True)
        path = self._yaml_path(config.agent_id)
        data = _config_to_yaml_dict(config)
        path.write_text(_ordered_dump(data), encoding="utf-8")
        logger.info("Saved config: %s → %s", config.agent_id, path)
        return path

    # ── Validate ────────────────────────────────────────────────────

    @staticmethod
    def validate(data: dict[str, Any]) -> list[str]:
        """Validate a raw dict against the AgentConfig schema.

        Returns a list of human-readable error strings.
        Empty list = valid.
        """
        errors: list[str] = []
        try:
            AgentConfig(**data)
        except ValidationError as e:
            for err in e.errors():
                field = " → ".join(str(loc) for loc in err["loc"])
                errors.append(f"{field}: {err['msg']}")
        return errors

    @staticmethod
    def validate_mcp_server(data: dict[str, Any]) -> list[str]:
        """Validate a single MCP server config dict."""
        errors: list[str] = []
        try:
            MCPServerConfig(**data)
        except ValidationError as e:
            for err in e.errors():
                field = " → ".join(str(loc) for loc in err["loc"])
                errors.append(f"{field}: {err['msg']}")
        return errors

    # ── Hot-reload ──────────────────────────────────────────────────

    async def save_and_reload(self, config: AgentConfig) -> Path:
        """Save config to YAML and hot-reload into the live system.

        Steps:
        1. Validate (raises on failure)
        2. Write YAML to disk
        3. Re-register in the registry (in-memory + DB)
        4. If an active runtime exists, update it in-place
           (restart MCP servers if they changed)

        Returns the path written to.
        """
        # 1. Validate (Pydantic will raise if bad)
        AgentConfig(**config.model_dump())

        # 2. Write to disk
        path = self.save_yaml(config)

        # 3. Re-register in registry
        await self.registry.register(config)
        logger.info("Re-registered agent: %s", config.agent_id)

        # 4. Update active runtime if one exists
        if self.orchestrator:
            await self._hot_reload_runtime(config)

        return path

    async def _hot_reload_runtime(self, config: AgentConfig) -> None:
        """Update an active runtime with a new config.

        If MCP servers changed, the old ones are stopped and new
        ones are started. The runtime's config reference is updated
        so the next API call uses the new model, max_tokens, etc.
        """
        agent_id = config.agent_id
        if agent_id not in self.orchestrator._runtimes:
            return  # No active runtime — nothing to reload

        runtime = self.orchestrator._runtimes[agent_id]
        old_config = runtime.config

        # Guard: CodeAgentRuntime uses a fake Config stub — skip MCP
        # comparison and just update what we can.
        if not isinstance(old_config, AgentConfig):
            logger.info(
                "Skipping MCP hot-reload for %s (non-AgentConfig runtime)",
                agent_id,
            )
            return

        # Check if MCP servers changed
        old_mcp = [s.model_dump() for s in old_config.mcp_servers]
        new_mcp = [s.model_dump() for s in config.mcp_servers]
        mcp_changed = old_mcp != new_mcp

        # Update the runtime's config reference
        runtime.config = config

        if mcp_changed:
            logger.info("MCP servers changed for %s — restarting", agent_id)
            # Stop old MCP manager
            if agent_id in self.orchestrator._mcp_managers:
                await self.orchestrator._mcp_managers[agent_id].stop()
                del self.orchestrator._mcp_managers[agent_id]
            # Start new MCP manager if there are servers
            if config.mcp_servers:
                from agora.mcp.manager import MCPManager
                mcp_manager = MCPManager(
                    agent_id=agent_id,
                    servers=config.mcp_servers,
                )
                await mcp_manager.start()
                self.orchestrator._mcp_managers[agent_id] = mcp_manager
                runtime.mcp_manager = mcp_manager
            else:
                runtime.mcp_manager = None

        logger.info(
            "Hot-reloaded runtime for %s (mcp_changed=%s)",
            agent_id, mcp_changed,
        )

    # ── Create / Delete ─────────────────────────────────────────────

    async def create_agent(self, config: AgentConfig) -> Path:
        """Create a new agent: validate, save YAML, register.

        Raises ValueError if agent_id already exists.
        """
        if self.registry.get(config.agent_id):
            raise ValueError(
                f"Agent already exists: {config.agent_id}"
            )
        path = self.save_yaml(config)
        await self.registry.register(config)
        logger.info("Created new agent: %s", config.agent_id)
        return path

    async def delete_agent(self, agent_id: str) -> None:
        """Delete an agent: release runtime, unregister, remove YAML.

        Raises FileNotFoundError if the YAML file doesn't exist.
        """
        # Release runtime first (stops MCP servers)
        if self.orchestrator:
            await self.orchestrator.release_runtime(agent_id)

        # Remove from registry (in-memory)
        if agent_id in self.registry._agents:
            del self.registry._agents[agent_id]

        # Remove from DB
        async with self.registry.db.pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM agents WHERE agent_id = $1", agent_id,
            )

        # Remove YAML file
        path = self._yaml_path(agent_id)
        if path.exists():
            path.unlink()
            logger.info("Deleted agent YAML: %s", path)
        else:
            logger.warning("No YAML file found for deleted agent: %s", agent_id)

        logger.info("Deleted agent: %s", agent_id)

    # ── Helpers ─────────────────────────────────────────────────────

    def _yaml_path(self, agent_id: str) -> Path:
        """Get the YAML file path for an agent."""
        return self.config_dir / f"{agent_id}.yaml"

    def get_available_models(self) -> list[str]:
        """Return available model choices for the GUI dropdown.

        Single-sourced from :data:`AVAILABLE_MODELS` at the module
        level — the wizard's combo also reads that constant, so the
        two presentations cannot drift. To add a model, edit
        :data:`AVAILABLE_MODELS`.
        """
        return list(AVAILABLE_MODELS)


# ---------------------------------------------------------------------------
# Single source for the GUI / wizard model dropdown.
#
# Lineup verified 2026-06-10 against
# https://platform.claude.com/docs/en/about-claude/models/overview.
# Order matters for the dropdown — most capable first.
#
# Sonnet 4.6 is current — there is no Sonnet 4.8. Haiku 4.5 ships as the
# dated alias `claude-haiku-4-5-20251001` (the SDK exposes both the
# alias and the dated string in its Literal; the dated form is the
# legacy default left in place to match pre-M2 catalog presentation).
#
# The wizard at src/agora/ui/widgets/agent_wizard.py imports this
# constant directly — do NOT introduce a second copy of the list there.
# ---------------------------------------------------------------------------

AVAILABLE_MODELS: list[str] = [
    "claude-fable-5",
    "claude-opus-4-8",
    "claude-sonnet-4-6",
    "claude-haiku-4-5-20251001",
]
