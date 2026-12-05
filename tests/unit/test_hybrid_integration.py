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

"""Integration tests for hybrid execution wiring into Agora core.

Tests verify orchestrator recognizes runtime_type="hybrid", creates
HybridRuntime, and that config settings are properly defined.
Uses mocks — no real Ollama or MCP servers needed.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import pytest
import yaml

from agora.core.config import (
    HYBRID_COMPRESSION_TOKEN_BUDGET,
    HYBRID_MAX_TOOL_CALLS,
    HYBRID_OLLAMA_ENDPOINT,
    HYBRID_OLLAMA_MODEL,
    HYBRID_TASK_TIMEOUT,
)
from agora.core.models import AgentConfig, ProviderConfigModel
from agora.core.runtime import AgentRuntime
from agora.hybrid.local_agent import HybridRuntime
from agora.hybrid.models import TaskRequest, TaskResult, TaskStatus


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _make_hybrid_config(
    agent_id: str = "test-hybrid",
    with_provider: bool = True,
    with_mcp: bool = True,
) -> AgentConfig:
    """Create a hybrid agent config for testing."""
    provider = None
    if with_provider:
        provider = ProviderConfigModel(
            type="ollama",
            model="qwen2.5:32b",
            endpoint="http://localhost:11434",
            max_tokens=8192,
            temperature=0.1,
        )

    mcp_servers = []
    if with_mcp:
        from agora.core.models import MCPServerConfig
        mcp_servers = [
            MCPServerConfig(name="filesystem", command="npx", args=["-y", "test"]),
        ]

    return AgentConfig(
        agent_id=agent_id,
        name="Test Hybrid Agent",
        description="Test hybrid agent for integration tests",
        capabilities=["local tool execution"],
        system_prompt="You are a test agent.",
        runtime_type="hybrid",
        max_tokens=8192,
        max_tool_rounds=50,
        provider=provider,
        mcp_servers=mcp_servers,
    )


# ---------------------------------------------------------------------------
# Orchestrator creates hybrid runtime
# ---------------------------------------------------------------------------


class TestOrchestratorHybrid:
    @pytest.mark.asyncio
    async def test_orchestrator_creates_hybrid_runtime(self):
        """Register an agent with runtime_type='hybrid', verify HybridRuntime created."""
        config = _make_hybrid_config()

        # Mock the Ollama provider
        mock_provider_instance = MagicMock()
        mock_provider_instance.connect = AsyncMock()
        mock_provider_instance.disconnect = AsyncMock()
        mock_provider_instance.config = MagicMock()
        mock_provider_instance.config.model = "qwen2.5:32b"

        # Mock MCPManager
        mock_mcp_instance = MagicMock()
        mock_mcp_instance.start = AsyncMock()
        mock_mcp_instance.stop = AsyncMock()
        mock_mcp_instance.is_started = True
        mock_mcp_instance.get_anthropic_tools.return_value = [
            {"name": "read_file", "description": "Read", "input_schema": {}},
        ]

        with patch(
            "agora.providers.create_provider",
            return_value=mock_provider_instance,
        ) as mock_create, \
             patch(
            "agora.core.orchestrator.MCPManager",
            return_value=mock_mcp_instance,
        ):
            # Create a minimal orchestrator
            mock_db = MagicMock()
            mock_registry = MagicMock()
            mock_registry.get.return_value = config
            mock_bus = MagicMock()

            from agora.core.orchestrator import Orchestrator

            orch = Orchestrator(
                db=mock_db,
                registry=mock_registry,
                bus=mock_bus,
            )

            runtime = await orch.get_runtime("test-hybrid")

            # Verify we got a HybridRuntime (AgentRuntime subclass)
            assert isinstance(runtime, HybridRuntime)
            assert runtime.provider is mock_provider_instance
            assert runtime.mcp_manager is mock_mcp_instance  # base-class field name

            # Verify the runtime was built through the create_provider factory
            # (Part 2: no longer a hardcoded OllamaProvider)
            mock_create.assert_called_once()

            # Verify provider was connected
            mock_provider_instance.connect.assert_called_once()

            # Verify MCP was started
            mock_mcp_instance.start.assert_called_once()

    @pytest.mark.asyncio
    async def test_orchestrator_release_hybrid_runtime(self):
        """Verify release disconnects provider and stops MCP."""
        config = _make_hybrid_config()

        mock_provider_instance = MagicMock()
        mock_provider_instance.connect = AsyncMock()
        mock_provider_instance.disconnect = AsyncMock()
        mock_provider_instance.config = MagicMock()
        mock_provider_instance.config.model = "qwen2.5:32b"

        mock_mcp_instance = MagicMock()
        mock_mcp_instance.start = AsyncMock()
        mock_mcp_instance.stop = AsyncMock()
        mock_mcp_instance.is_started = True

        with patch(
            "agora.providers.create_provider",
            return_value=mock_provider_instance,
        ), \
             patch(
            "agora.core.orchestrator.MCPManager",
            return_value=mock_mcp_instance,
        ):
            mock_db = MagicMock()
            mock_registry = MagicMock()
            mock_registry.get.return_value = config
            mock_bus = MagicMock()

            from agora.core.orchestrator import Orchestrator

            orch = Orchestrator(
                db=mock_db,
                registry=mock_registry,
                bus=mock_bus,
            )

            await orch.get_runtime("test-hybrid")
            await orch.release_runtime("test-hybrid")

            # Verify provider was disconnected
            mock_provider_instance.disconnect.assert_called_once()

            # Verify MCP was stopped
            mock_mcp_instance.stop.assert_called_once()

            # Verify runtime was removed
            assert "test-hybrid" not in orch._runtimes

    @pytest.mark.asyncio
    async def test_orchestrator_hybrid_uses_agent_provider_config(self):
        """Hybrid runtime uses agent's provider config when available."""
        config = _make_hybrid_config(with_provider=True)

        mock_provider_instance = MagicMock()
        mock_provider_instance.connect = AsyncMock()
        mock_provider_instance.config = MagicMock()
        mock_provider_instance.config.model = "qwen2.5:32b"

        mock_mcp_instance = MagicMock()
        mock_mcp_instance.start = AsyncMock()
        mock_mcp_instance.is_started = True

        with patch(
            "agora.providers.create_provider",
            return_value=mock_provider_instance,
        ) as mock_create, \
             patch(
            "agora.core.orchestrator.MCPManager",
            return_value=mock_mcp_instance,
        ):
            mock_db = MagicMock()
            mock_registry = MagicMock()
            mock_registry.get.return_value = config
            mock_bus = MagicMock()

            from agora.core.orchestrator import Orchestrator

            orch = Orchestrator(
                db=mock_db,
                registry=mock_registry,
                bus=mock_bus,
            )

            await orch.get_runtime("test-hybrid")

            # Verify OllamaProvider was called with agent's config
            call_args = mock_create.call_args[0][0]
            assert call_args.model == "qwen2.5:32b"
            assert call_args.endpoint == "http://localhost:11434"

    @pytest.mark.asyncio
    async def test_orchestrator_hybrid_falls_back_to_defaults(self):
        """Hybrid runtime falls back to HYBRID_* defaults when no provider config."""
        config = _make_hybrid_config(with_provider=False)

        mock_provider_instance = MagicMock()
        mock_provider_instance.connect = AsyncMock()
        mock_provider_instance.config = MagicMock()
        mock_provider_instance.config.model = HYBRID_OLLAMA_MODEL

        mock_mcp_instance = MagicMock()
        mock_mcp_instance.start = AsyncMock()
        mock_mcp_instance.is_started = True

        with patch(
            "agora.providers.ollama_provider.OllamaProvider",
            return_value=mock_provider_instance,
        ) as mock_ollama_cls, \
             patch(
            "agora.core.orchestrator.MCPManager",
            return_value=mock_mcp_instance,
        ):
            mock_db = MagicMock()
            mock_registry = MagicMock()
            mock_registry.get.return_value = config
            mock_bus = MagicMock()

            from agora.core.orchestrator import Orchestrator

            orch = Orchestrator(
                db=mock_db,
                registry=mock_registry,
                bus=mock_bus,
            )

            await orch.get_runtime("test-hybrid")

            call_args = mock_ollama_cls.call_args[0][0]
            assert call_args.model == HYBRID_OLLAMA_MODEL
            assert call_args.endpoint == HYBRID_OLLAMA_ENDPOINT


# ---------------------------------------------------------------------------
# Agent YAML loading
# ---------------------------------------------------------------------------


class TestHybridAgentYAML:
    def test_hybrid_agent_registered(self):
        """Load agent YAML, verify it parses correctly with hybrid runtime_type."""
        yaml_path = Path(__file__).resolve().parents[2] / "config" / "agents" / "tool-proxy.yaml"
        if not yaml_path.exists():
            pytest.skip("tool-proxy.yaml not found")

        with open(yaml_path) as f:
            data = yaml.safe_load(f)

        config = AgentConfig(**data)
        assert config.agent_id == "tool-proxy"
        assert config.runtime_type == "hybrid"
        assert config.model == "qwen3-coder-30b-a3b"
        assert "local tool execution" in config.capabilities
        assert config.provider is not None
        assert config.provider.type == "openai_compatible"
        assert config.max_tool_rounds == 50
        assert len(config.mcp_servers) >= 1


# ---------------------------------------------------------------------------
# Config settings
# ---------------------------------------------------------------------------


class TestConfigHybridSettings:
    def test_config_hybrid_settings(self):
        """Verify default settings exist in config.py."""
        assert HYBRID_OLLAMA_MODEL == "qwen2.5:32b"
        assert HYBRID_OLLAMA_ENDPOINT == "http://localhost:11434"
        assert HYBRID_MAX_TOOL_CALLS == 50
        assert HYBRID_COMPRESSION_TOKEN_BUDGET == 2000
        assert HYBRID_TASK_TIMEOUT == 300

    def test_config_paths_namespace(self):
        """Verify hybrid settings are accessible via the paths namespace."""
        from agora.core.config import paths

        assert paths.hybrid_ollama_model == HYBRID_OLLAMA_MODEL
        assert paths.hybrid_ollama_endpoint == HYBRID_OLLAMA_ENDPOINT
        assert paths.hybrid_max_tool_calls == HYBRID_MAX_TOOL_CALLS
        assert paths.hybrid_compression_token_budget == HYBRID_COMPRESSION_TOKEN_BUDGET
        assert paths.hybrid_task_timeout == HYBRID_TASK_TIMEOUT


# ---------------------------------------------------------------------------
# HybridRuntime dual-mode (UG-1): execute_task batch + inherited conversation
# ---------------------------------------------------------------------------


class TestHybridRuntimeDualMode:
    def _runtime(self, mcp_manager=None) -> HybridRuntime:
        provider = MagicMock()
        provider.client = None
        return HybridRuntime(
            agent_config=_make_hybrid_config(),
            db=MagicMock(),
            registry=MagicMock(),
            bus=MagicMock(),
            provider=provider,
            mcp_manager=mcp_manager if mcp_manager is not None else MagicMock(),
            max_tool_rounds=7,
        )

    @pytest.mark.asyncio
    async def test_execute_task_delegates_to_shared_executor(self):
        """execute_task runs the batch loop via the shared execute_tool_task,
        passing this runtime's own provider + mcp_manager + round cap."""
        rt = self._runtime()
        mock_result = TaskResult(task_id="x", status=TaskStatus.COMPLETED)
        with patch(
            "agora.hybrid.local_agent.execute_tool_task",
            AsyncMock(return_value=mock_result),
        ) as m:
            result = await rt.execute_task(TaskRequest(task="do it", task_id="x"))
        assert result is mock_result
        m.assert_called_once_with(rt.provider, rt.mcp_manager, ANY, 7)

    @pytest.mark.asyncio
    async def test_execute_task_without_mcp_manager_fails_cleanly(self):
        """No MCP manager → a FAILED TaskResult, not a crash."""
        rt = self._runtime()
        rt.mcp_manager = None
        result = await rt.execute_task(TaskRequest(task="x", task_id="y"))
        assert result.status == TaskStatus.FAILED
        assert "MCP manager" in result.error

    def test_conversation_is_inherited_not_stubbed(self):
        """The old LocalToolAgent stubs are gone: conversation now comes REAL from
        AgentRuntime (streaming, history, clear) — not the '[]' / info-message stubs."""
        assert HybridRuntime.send_message_streaming is AgentRuntime.send_message_streaming
        assert HybridRuntime.load_history is AgentRuntime.load_history
        assert HybridRuntime.clear_history is AgentRuntime.clear_history
        # on_tool_call is a real assignable attribute (ChatWidget sets it), not a stub method
        rt = self._runtime()
        assert rt.on_tool_call is None
        assert not hasattr(HybridRuntime, "set_on_tool_call")   # stub removed
