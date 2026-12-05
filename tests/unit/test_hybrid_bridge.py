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

"""Tests for the hybrid bridge FastMCP server.

Tests use mocks — no real Ollama or MCP servers needed. The bridge's
global state (_provider, _compressor, etc.) is patched per-test.
"""

from __future__ import annotations

import json
import os
import tempfile
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import yaml

from agora.hybrid.bridge import (
    _load_config,
    delegate_tools,
    hybrid_status,
)
from agora.hybrid.models import (
    OutputFormat,
    TaskResult,
    TaskStatus,
    ToolCallRecord,
)


# ---------------------------------------------------------------------------
# Config loading tests
# ---------------------------------------------------------------------------


class TestConfigLoading:
    def test_config_loading(self, tmp_path):
        """Write a temp YAML, load it, verify fields."""
        config_data = {
            "model": "llama3:8b",
            "endpoint": "http://localhost:11434",
            "max_tokens": 4096,
            "temperature": 0.2,
            "token_budget": 1500,
            "task_timeout": 120,
            "mcp_servers": [
                {
                    "name": "filesystem",
                    "command": "npx",
                    "args": ["-y", "@anthropic-ai/mcp-filesystem@latest", "/tmp"],
                },
            ],
        }
        config_file = tmp_path / "test_hybrid.yaml"
        with open(config_file, "w") as f:
            yaml.dump(config_data, f)

        with patch.dict(os.environ, {"AGORA_HYBRID_CONFIG": str(config_file)}):
            config = _load_config()

        assert config["model"] == "llama3:8b"
        assert config["endpoint"] == "http://localhost:11434"
        assert config["max_tokens"] == 4096
        assert config["temperature"] == 0.2
        assert config["token_budget"] == 1500
        assert config["task_timeout"] == 120
        assert len(config["mcp_servers"]) == 1
        assert config["mcp_servers"][0]["name"] == "filesystem"

    def test_config_loading_missing_file(self):
        """Missing config file raises FileNotFoundError."""
        with patch.dict(os.environ, {"AGORA_HYBRID_CONFIG": "/nonexistent/path.yaml"}):
            with pytest.raises(FileNotFoundError, match="Hybrid bridge config not found"):
                _load_config()

    def test_config_loading_env_override(self, tmp_path):
        """AGORA_HYBRID_CONFIG env var overrides default path."""
        config_data = {"model": "custom-model"}
        config_file = tmp_path / "custom.yaml"
        with open(config_file, "w") as f:
            yaml.dump(config_data, f)

        with patch.dict(os.environ, {"AGORA_HYBRID_CONFIG": str(config_file)}):
            config = _load_config()

        assert config["model"] == "custom-model"


# ---------------------------------------------------------------------------
# delegate_tools tests
# ---------------------------------------------------------------------------


class TestDelegateTools:
    @pytest.mark.asyncio
    async def test_delegate_tools_calls_executor(self):
        """Mock execute_tool_task, verify it's called with the correct TaskRequest."""
        mock_result = TaskResult(
            task_id="test123",
            status=TaskStatus.COMPLETED,
            raw_output="file contents here",
            total_tools=1,
            total_elapsed_ms=150,
        )

        mock_execute = AsyncMock(return_value=mock_result)

        mock_compressor = AsyncMock()
        mock_compressor.compress = AsyncMock(return_value="Compressed summary.")

        with patch("agora.hybrid.bridge.execute_tool_task", mock_execute), \
             patch("agora.hybrid.bridge._compressor", mock_compressor), \
             patch("agora.hybrid.bridge._provider", MagicMock()):

            await delegate_tools(
                task="Read /tmp/test.py",
                context="Python project",
                output_format="summary",
                max_tools=10,
            )

        # Verify execute_task was called
        mock_execute.assert_called_once()
        request = mock_execute.call_args[0][2]  # execute_tool_task(provider, mcp, request, rounds)
        assert request.task == "Read /tmp/test.py"
        assert request.context == "Python project"
        assert request.output_format == OutputFormat.SUMMARY
        assert request.max_tools == 10

    @pytest.mark.asyncio
    async def test_delegate_tools_calls_compressor(self):
        """Mock ResultCompressor.compress, verify it's called."""
        mock_result = TaskResult(
            task_id="test123",
            status=TaskStatus.COMPLETED,
            raw_output="raw data",
            total_tools=2,
            total_elapsed_ms=200,
        )

        mock_execute = AsyncMock(return_value=mock_result)

        mock_compressor = AsyncMock()
        mock_compressor.compress = AsyncMock(return_value="Summary of results.")

        with patch("agora.hybrid.bridge.execute_tool_task", mock_execute), \
             patch("agora.hybrid.bridge._compressor", mock_compressor), \
             patch("agora.hybrid.bridge._provider", MagicMock()):

            await delegate_tools(task="Search code")

        # Verify compress was called with the request and result
        mock_compressor.compress.assert_called_once()
        call_args = mock_compressor.compress.call_args[0]
        assert call_args[0].task == "Search code"
        assert call_args[1].task_id == "test123"

    @pytest.mark.asyncio
    async def test_delegate_tools_returns_compressed_output(self):
        """Full mock pipeline, verify return string includes metadata footer."""
        mock_result = TaskResult(
            task_id="test123",
            status=TaskStatus.COMPLETED,
            raw_output="raw data",
            total_tools=3,
            total_elapsed_ms=450,
        )

        mock_execute = AsyncMock(return_value=mock_result)

        mock_compressor = AsyncMock()
        mock_compressor.compress = AsyncMock(return_value="Found 3 matches in src/.")

        with patch("agora.hybrid.bridge.execute_tool_task", mock_execute), \
             patch("agora.hybrid.bridge._compressor", mock_compressor), \
             patch("agora.hybrid.bridge._provider", MagicMock()):

            output = await delegate_tools(task="Find usages of foo")

        assert "Found 3 matches in src/." in output
        assert "3 tool calls" in output
        assert "450ms" in output
        assert "---" in output

    @pytest.mark.asyncio
    async def test_delegate_tools_full_format(self):
        """output_format=full returns raw_output."""
        mock_result = TaskResult(
            task_id="test123",
            status=TaskStatus.COMPLETED,
            raw_output="--- read_file ---\nfull file contents\n",
            total_tools=1,
            total_elapsed_ms=100,
        )

        mock_execute = AsyncMock(return_value=mock_result)

        mock_compressor = AsyncMock()
        # For full format, compressor returns raw_output unchanged
        mock_compressor.compress = AsyncMock(
            return_value="--- read_file ---\nfull file contents\n"
        )

        with patch("agora.hybrid.bridge.execute_tool_task", mock_execute), \
             patch("agora.hybrid.bridge._compressor", mock_compressor), \
             patch("agora.hybrid.bridge._provider", MagicMock()):

            output = await delegate_tools(task="Read file", output_format="full")

        assert "full file contents" in output

    @pytest.mark.asyncio
    async def test_delegate_tools_with_error(self):
        """When result has an error, footer includes error info."""
        mock_result = TaskResult(
            task_id="test123",
            status=TaskStatus.COMPLETED,
            raw_output="partial data",
            total_tools=2,
            total_elapsed_ms=300,
            error="Tool read_file failed: Permission denied",
        )

        mock_execute = AsyncMock(return_value=mock_result)

        mock_compressor = AsyncMock()
        mock_compressor.compress = AsyncMock(return_value="Partial results.")

        with patch("agora.hybrid.bridge.execute_tool_task", mock_execute), \
             patch("agora.hybrid.bridge._compressor", mock_compressor), \
             patch("agora.hybrid.bridge._provider", MagicMock()):

            output = await delegate_tools(task="Read protected file")

        assert "Errors:" in output
        assert "Permission denied" in output

    @pytest.mark.asyncio
    async def test_delegate_tools_invalid_format_defaults_to_summary(self):
        """Invalid output_format defaults to summary without crashing."""
        mock_result = TaskResult(
            task_id="test123",
            status=TaskStatus.COMPLETED,
            raw_output="data",
            total_tools=1,
            total_elapsed_ms=50,
        )

        mock_execute = AsyncMock(return_value=mock_result)

        mock_compressor = AsyncMock()
        mock_compressor.compress = AsyncMock(return_value="Summary.")

        with patch("agora.hybrid.bridge.execute_tool_task", mock_execute), \
             patch("agora.hybrid.bridge._compressor", mock_compressor), \
             patch("agora.hybrid.bridge._provider", MagicMock()):

            output = await delegate_tools(task="Test", output_format="invalid_format")

        # Should not crash, should return something
        assert isinstance(output, str)
        assert "Summary." in output


# ---------------------------------------------------------------------------
# hybrid_status tests
# ---------------------------------------------------------------------------


class TestHybridStatus:
    @pytest.mark.asyncio
    async def test_hybrid_status_uninitialized(self):
        """Status before init shows 'not initialized'."""
        with patch("agora.hybrid.bridge._provider", None), \
             patch("agora.hybrid.bridge._compressor", None):

            output = await hybrid_status()

        data = json.loads(output)
        assert data["initialized"] is False
        assert "not yet initialized" in data["message"].lower()

    @pytest.mark.asyncio
    async def test_hybrid_status_after_init(self):
        """Status after init shows model and server info."""
        mock_provider = MagicMock()
        mock_provider.config.model = "qwen2.5:32b"
        mock_provider.config.endpoint = "http://localhost:11434"
        mock_provider.health_check = AsyncMock(return_value=True)

        mock_mcp = MagicMock()
        mock_mcp.is_started = True
        mock_mcp.get_anthropic_tools.return_value = [
            {"name": "read_file", "description": "Read a file from disk"},
            {"name": "search_code", "description": "Search code in project"},
        ]

        with patch("agora.hybrid.bridge._provider", mock_provider), \
             patch("agora.hybrid.bridge._compressor", MagicMock()), \
             patch("agora.hybrid.bridge._mcp_manager", mock_mcp):

            output = await hybrid_status()

        data = json.loads(output)
        assert data["initialized"] is True
        assert data["model"] == "qwen2.5:32b"
        assert data["endpoint"] == "http://localhost:11434"
        assert data["provider_connected"] is True
        assert data["mcp_servers_started"] is True
        assert data["tools_available"] == 2
        assert len(data["tools"]) == 2
        assert data["tools"][0]["name"] == "read_file"
