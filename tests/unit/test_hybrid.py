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

"""Tests for the hybrid cloud/local tool execution module.

Tests cover: models (TaskRequest, TaskResult), execute_tool_task (the extracted
batch loop), and ResultCompressor. Uses MockProvider from conftest and a local
MockMCPManager for MCP interactions.
"""

from __future__ import annotations

import json
from typing import Any, AsyncIterator

import pytest

from agora.hybrid.models import (
    OutputFormat,
    TaskRequest,
    TaskResult,
    TaskStatus,
    ToolCallRecord,
)
from agora.hybrid.executor import _format_task_message, execute_tool_task
from agora.hybrid.compressor import ResultCompressor
from agora.providers.base import (
    LLMProvider,
    ProviderConfig,
    StreamEvent,
    StreamEventType,
    TokenUsage,
    ToolDefinition,
)


# ---------------------------------------------------------------------------
# Mock MCP Manager (per prompt spec)
# ---------------------------------------------------------------------------


class MockMCPManager:
    """Minimal mock of MCPManager for hybrid tests."""

    def __init__(self, tools: dict[str, str] | None = None):
        # tools maps tool_name -> result string
        self._tools = tools or {}
        self.is_started = True
        self.call_log: list[tuple[str, dict]] = []

    def get_anthropic_tools(self) -> list[dict]:
        """Return tool schemas for all registered tools."""
        return [
            {
                "name": name,
                "description": f"Mock {name}",
                "input_schema": {"type": "object", "properties": {}},
            }
            for name in self._tools
        ]

    def has_tool(self, name: str) -> bool:
        """Check if a tool is registered."""
        return name in self._tools

    async def call_tool(self, name: str, arguments: dict | None = None) -> str:
        """Execute a tool and return its result."""
        self.call_log.append((name, arguments or {}))
        if name not in self._tools:
            raise ValueError(f"Unknown tool: {name}")
        result = self._tools[name]
        if isinstance(result, Exception):
            raise result
        return result

    async def start(self) -> None:
        """Mock start."""
        self.is_started = True

    async def stop(self) -> None:
        """Mock stop."""
        self.is_started = False


# ---------------------------------------------------------------------------
# Mock Provider for hybrid tests
# ---------------------------------------------------------------------------


class MockProviderForHybrid(LLMProvider):
    """Mock provider with configurable response sequences.

    Each call to send_message yields the next response in the sequence.
    A response is a (text, tool_calls) tuple where tool_calls is a list
    of dicts with name/id/input keys.
    """

    def __init__(self, responses: list[tuple[str, list[dict]]] | None = None):
        config = ProviderConfig(provider_type="mock", model="test")
        super().__init__(config)
        self.responses = responses or [("TASK COMPLETE", [])]
        self.call_count = 0

    async def connect(self) -> None:
        """Mock connection."""
        pass

    async def disconnect(self) -> None:
        """Mock disconnection."""
        pass

    async def send_message(
        self,
        messages: list[dict[str, Any]],
        system_prompt: str,
        tools: list[ToolDefinition] | None = None,
    ) -> AsyncIterator[StreamEvent]:
        """Stream a mock response from the sequence."""
        idx = min(self.call_count, len(self.responses) - 1)
        text, tool_calls = self.responses[idx]
        self.call_count += 1

        if text:
            yield StreamEvent(event_type=StreamEventType.TEXT_DELTA, text=text)

        for tc in tool_calls:
            yield StreamEvent(
                event_type=StreamEventType.TOOL_CALL_END,
                tool_name=tc["name"],
                tool_call_id=tc.get("id", f"call_{self.call_count}"),
                tool_input=tc.get("input", {}),
            )

        yield StreamEvent(
            event_type=StreamEventType.MESSAGE_DONE,
            usage=TokenUsage(input_tokens=10, output_tokens=20),
        )

    async def send_message_blocking(
        self,
        messages: list[dict[str, Any]],
        system_prompt: str,
        tools: list[ToolDefinition] | None = None,
    ) -> tuple[str, list[StreamEvent], TokenUsage | None]:
        """Send a blocking mock response."""
        text_parts: list[str] = []
        tool_events: list[StreamEvent] = []
        usage: TokenUsage | None = None

        async for event in self.send_message(messages, system_prompt, tools):
            if event.event_type == StreamEventType.TEXT_DELTA:
                text_parts.append(event.text)
            elif event.event_type == StreamEventType.TOOL_CALL_END:
                tool_events.append(event)
            elif event.event_type == StreamEventType.MESSAGE_DONE:
                usage = event.usage

        return "".join(text_parts), tool_events, usage

    async def health_check(self) -> bool:
        """Mock health check."""
        return True

    def supports_tools(self) -> bool:
        """Mock tool support."""
        return True

    def supports_streaming(self) -> bool:
        """Mock streaming support."""
        return True


# ===========================================================================
# Model tests
# ===========================================================================


class TestModels:
    def test_task_request_defaults(self):
        """TaskRequest creates with UUID, default output format."""
        req = TaskRequest(task="Read file.txt")
        assert req.task == "Read file.txt"
        assert req.context == ""
        assert req.output_format == OutputFormat.SUMMARY
        assert req.max_tools == 50
        assert len(req.task_id) == 12  # UUID hex[:12]

    def test_task_request_custom_values(self):
        """TaskRequest accepts custom values."""
        req = TaskRequest(
            task="Search code",
            context="Python project",
            output_format=OutputFormat.STRUCTURED,
            max_tools=10,
            task_id="custom123",
        )
        assert req.task_id == "custom123"
        assert req.max_tools == 10
        assert req.output_format == OutputFormat.STRUCTURED

    def test_task_result_status(self):
        """TaskResult tracks tool calls and status."""
        records = [
            ToolCallRecord(tool_name="read_file", result="contents", elapsed_ms=50),
            ToolCallRecord(tool_name="search", result="found", elapsed_ms=30),
        ]
        result = TaskResult(
            task_id="t1",
            status=TaskStatus.COMPLETED,
            tool_calls=records,
            raw_output="contents\nfound",
            total_tools=2,
            total_elapsed_ms=80,
        )
        assert result.status == TaskStatus.COMPLETED
        assert len(result.tool_calls) == 2
        assert result.total_tools == 2
        assert result.total_elapsed_ms == 80

    def test_task_result_failed(self):
        """TaskResult can represent a failed task."""
        result = TaskResult(
            task_id="t2",
            status=TaskStatus.FAILED,
            error="No MCP tools available",
        )
        assert result.status == TaskStatus.FAILED
        assert result.error == "No MCP tools available"
        assert result.tool_calls == []

    def test_tool_call_record_success(self):
        """ToolCallRecord defaults to success."""
        rec = ToolCallRecord(
            tool_name="read_file",
            arguments={"path": "/tmp/x"},
            result="file contents",
        )
        assert rec.success is True
        assert rec.error == ""

    def test_tool_call_record_failure(self):
        """ToolCallRecord can represent a failed tool call."""
        rec = ToolCallRecord(
            tool_name="read_file",
            arguments={"path": "/nonexistent"},
            success=False,
            error="File not found",
            elapsed_ms=5,
        )
        assert rec.success is False
        assert rec.error == "File not found"

    def test_output_format_values(self):
        """OutputFormat enum has the expected values."""
        assert OutputFormat.SUMMARY == "summary"
        assert OutputFormat.FULL == "full"
        assert OutputFormat.STRUCTURED == "structured"

    def test_task_status_values(self):
        """TaskStatus enum has the expected values."""
        assert TaskStatus.PENDING == "pending"
        assert TaskStatus.EXECUTING == "executing"
        assert TaskStatus.COMPRESSING == "compressing"
        assert TaskStatus.COMPLETED == "completed"
        assert TaskStatus.FAILED == "failed"


# ===========================================================================
# execute_tool_task (the extracted batch loop) tests
# ===========================================================================


class TestExecuteToolTask:
    @pytest.mark.asyncio
    async def test_local_agent_simple_task(self):
        """Mock provider returns text (no tools) -> COMPLETED."""
        provider = MockProviderForHybrid(responses=[("TASK COMPLETE", [])])
        mcp = MockMCPManager(tools={"read_file": "data"})

        request = TaskRequest(task="List files", task_id="t1")
        result = await execute_tool_task(provider, mcp, request)

        assert result.status == TaskStatus.COMPLETED
        assert result.task_id == "t1"
        assert result.total_tools == 0
        assert result.error == ""

    @pytest.mark.asyncio
    async def test_local_agent_with_tool_calls(self):
        """Mock provider returns tool calls -> tools executed -> COMPLETED."""
        provider = MockProviderForHybrid(responses=[
            # Round 1: LLM requests a tool call
            ("", [{"name": "read_file", "id": "call_1", "input": {"path": "/tmp/x"}}]),
            # Round 2: LLM returns final text after seeing tool result
            ("TASK COMPLETE", []),
        ])
        mcp = MockMCPManager(tools={"read_file": "file data here"})

        request = TaskRequest(task="Read /tmp/x", task_id="t2")
        result = await execute_tool_task(provider, mcp, request)

        assert result.status == TaskStatus.COMPLETED
        assert result.total_tools == 1
        assert result.tool_calls[0].tool_name == "read_file"
        assert result.tool_calls[0].result == "file data here"
        assert result.tool_calls[0].success is True
        assert "file data here" in result.raw_output
        # Verify MCP was actually called
        assert len(mcp.call_log) == 1
        assert mcp.call_log[0][0] == "read_file"

    @pytest.mark.asyncio
    async def test_local_agent_tool_failure(self):
        """MCP tool raises exception -> error recorded, task continues."""
        provider = MockProviderForHybrid(responses=[
            ("", [{"name": "bad_tool", "id": "call_1", "input": {}}]),
            ("TASK COMPLETE", []),
        ])
        mcp = MockMCPManager(tools={"bad_tool": "ok"})

        # Override call_tool to raise for bad_tool
        original_call = mcp.call_tool

        async def failing_call(name, arguments=None):
            if name == "bad_tool":
                raise RuntimeError("Tool crashed")
            return await original_call(name, arguments)

        mcp.call_tool = failing_call

        request = TaskRequest(task="Try bad tool", task_id="t3")
        result = await execute_tool_task(provider, mcp, request)

        # Task should still complete (error is recorded, not fatal)
        assert result.status == TaskStatus.COMPLETED
        assert result.total_tools == 1
        assert result.tool_calls[0].success is False
        assert "Tool crashed" in result.tool_calls[0].error

    @pytest.mark.asyncio
    async def test_local_agent_all_tools_fail(self):
        """When all tool calls fail, task still completes but records show errors."""
        provider = MockProviderForHybrid(responses=[
            ("", [{"name": "bad_tool", "id": "call_1", "input": {}}]),
            ("TASK COMPLETE", []),
        ])
        mcp = MockMCPManager(tools={"bad_tool": "ok"})

        async def always_fail(name, arguments=None):
            raise RuntimeError("Everything is broken")

        mcp.call_tool = always_fail

        request = TaskRequest(task="Fail", task_id="t4")
        result = await execute_tool_task(provider, mcp, request)

        assert result.status == TaskStatus.COMPLETED
        assert all(not r.success for r in result.tool_calls)

    @pytest.mark.asyncio
    async def test_local_agent_max_rounds(self):
        """Respects max_tools limit."""
        # Provider always requests tools, never stops
        provider = MockProviderForHybrid(responses=[
            ("", [{"name": "read_file", "id": f"call_{i}", "input": {}}])
            for i in range(20)
        ] + [("TASK COMPLETE", [])])
        mcp = MockMCPManager(tools={"read_file": "data"})

        request = TaskRequest(task="Read many files", task_id="t5", max_tools=3)
        result = await execute_tool_task(provider, mcp, request)

        # Should have at most 3 actual tool executions
        assert result.total_tools <= 3

    @pytest.mark.asyncio
    async def test_local_agent_no_tools(self):
        """If no MCP tools are available, return FAILED."""
        provider = MockProviderForHybrid()
        mcp = MockMCPManager(tools={})  # No tools

        request = TaskRequest(task="Do something", task_id="t6")
        result = await execute_tool_task(provider, mcp, request)

        assert result.status == TaskStatus.FAILED
        assert "No MCP tools available" in result.error

    @pytest.mark.asyncio
    async def test_local_agent_provider_error(self):
        """If the provider itself fails, return FAILED."""
        provider = MockProviderForHybrid()

        async def exploding_send(*args, **kwargs):
            raise RuntimeError("Provider exploded")
            yield  # noqa: unreachable — makes this an async generator

        provider.send_message = exploding_send
        mcp = MockMCPManager(tools={"read_file": "data"})

        request = TaskRequest(task="Will fail", task_id="t7")
        result = await execute_tool_task(provider, mcp, request)

        assert result.status == TaskStatus.FAILED
        assert "Provider exploded" in result.error

    @pytest.mark.asyncio
    async def test_local_agent_multiple_tools_per_round(self):
        """LLM can request multiple tool calls in a single round."""
        provider = MockProviderForHybrid(responses=[
            # Round 1: two tool calls at once
            ("", [
                {"name": "read_file", "id": "call_1", "input": {"path": "/a"}},
                {"name": "search", "id": "call_2", "input": {"q": "foo"}},
            ]),
            ("TASK COMPLETE", []),
        ])
        mcp = MockMCPManager(tools={
            "read_file": "contents of a",
            "search": "found: foo in bar.py",
        })

        request = TaskRequest(task="Read and search", task_id="t8")
        result = await execute_tool_task(provider, mcp, request)

        assert result.status == TaskStatus.COMPLETED
        assert result.total_tools == 2
        assert result.tool_calls[0].tool_name == "read_file"
        assert result.tool_calls[1].tool_name == "search"

    @pytest.mark.asyncio
    async def test_local_agent_format_task_message(self):
        """Task message formatting includes all fields when present."""
        request = TaskRequest(
            task="Search for X",
            context="Python project at /home/user/proj",
            output_format=OutputFormat.STRUCTURED,
            max_tools=10,
        )
        msg = _format_task_message(request)
        assert "## Task" in msg
        assert "Search for X" in msg
        assert "## Context" in msg
        assert "Python project" in msg
        assert "structured" in msg
        assert "Maximum 10 tool calls" in msg

    @pytest.mark.asyncio
    async def test_local_agent_format_task_message_minimal(self):
        """Minimal task omits context and tool limit sections."""
        request = TaskRequest(task="Hello")
        msg = _format_task_message(request)
        assert "## Task" in msg
        assert "## Context" not in msg
        assert "Tool Limit" not in msg


# ===========================================================================
# ResultCompressor tests
# ===========================================================================


class TestResultCompressor:
    @pytest.mark.asyncio
    async def test_compressor_full_format(self):
        """FULL format returns raw_output unchanged."""
        provider = MockProviderForHybrid()
        compressor = ResultCompressor(provider=provider)

        request = TaskRequest(task="Read files", output_format=OutputFormat.FULL)
        result = TaskResult(
            task_id="t1",
            status=TaskStatus.COMPLETED,
            raw_output="--- read_file ---\nfile contents\n",
            total_tools=1,
        )

        output = await compressor.compress(request, result)
        assert output == result.raw_output

    @pytest.mark.asyncio
    async def test_compressor_structured_format(self):
        """STRUCTURED format returns JSON per-tool."""
        provider = MockProviderForHybrid()
        compressor = ResultCompressor(provider=provider)

        request = TaskRequest(task="Read files", output_format=OutputFormat.STRUCTURED)
        result = TaskResult(
            task_id="t1",
            status=TaskStatus.COMPLETED,
            tool_calls=[
                ToolCallRecord(
                    tool_name="read_file",
                    arguments={"path": "/tmp/x"},
                    result="file contents",
                    elapsed_ms=50,
                ),
                ToolCallRecord(
                    tool_name="search",
                    arguments={"q": "foo"},
                    success=False,
                    error="Not found",
                    elapsed_ms=30,
                ),
            ],
            total_tools=2,
            total_elapsed_ms=80,
        )

        output = await compressor.compress(request, result)
        data = json.loads(output)

        assert data["task_id"] == "t1"
        assert data["status"] == "completed"
        assert data["total_tools"] == 2
        assert len(data["tools"]) == 2
        assert data["tools"][0]["tool"] == "read_file"
        assert data["tools"][0]["success"] is True
        assert data["tools"][0]["result"] == "file contents"
        assert data["tools"][1]["tool"] == "search"
        assert data["tools"][1]["success"] is False
        assert data["tools"][1]["error"] == "Not found"

    @pytest.mark.asyncio
    async def test_compressor_structured_truncates_long_results(self):
        """STRUCTURED format truncates results over 1000 chars."""
        provider = MockProviderForHybrid()
        compressor = ResultCompressor(provider=provider)

        long_result = "x" * 2000
        request = TaskRequest(task="Read", output_format=OutputFormat.STRUCTURED)
        result = TaskResult(
            task_id="t1",
            status=TaskStatus.COMPLETED,
            tool_calls=[
                ToolCallRecord(tool_name="read_file", result=long_result),
            ],
            total_tools=1,
        )

        output = await compressor.compress(request, result)
        data = json.loads(output)
        entry = data["tools"][0]
        assert "result_preview" in entry
        assert entry["result_length"] == 2000
        assert "result" not in entry

    @pytest.mark.asyncio
    async def test_compressor_summary_format(self):
        """SUMMARY format calls provider for compression."""
        provider = MockProviderForHybrid(responses=[("Compressed summary.", [])])
        compressor = ResultCompressor(provider=provider)

        request = TaskRequest(task="Analyze code", output_format=OutputFormat.SUMMARY)
        result = TaskResult(
            task_id="t1",
            status=TaskStatus.COMPLETED,
            raw_output="--- read_file ---\nlots of code here\n",
            total_tools=1,
            total_elapsed_ms=100,
        )

        output = await compressor.compress(request, result)
        assert output == "Compressed summary."
        assert provider.call_count == 1

    @pytest.mark.asyncio
    async def test_compressor_summary_llm_failure_fallback(self):
        """When LLM compression fails, falls back to raw_output."""
        provider = MockProviderForHybrid()
        # Override to raise
        async def fail_blocking(*args, **kwargs):
            raise RuntimeError("LLM down")

        provider.send_message_blocking = fail_blocking
        compressor = ResultCompressor(provider=provider)

        request = TaskRequest(task="Read", output_format=OutputFormat.SUMMARY)
        result = TaskResult(
            task_id="t1",
            status=TaskStatus.COMPLETED,
            raw_output="raw data here",
            total_tools=1,
        )

        output = await compressor.compress(request, result)
        assert output == "raw data here"

    @pytest.mark.asyncio
    async def test_compressor_custom_token_budget(self):
        """Token budget is configurable and passed to the compression prompt."""
        captured_messages: list[dict] = []

        async def capturing_blocking(messages, system_prompt, tools=None):
            captured_messages.extend(messages)
            return "Summary.", [], None

        provider = MockProviderForHybrid()
        provider.send_message_blocking = capturing_blocking
        compressor = ResultCompressor(provider=provider, token_budget=500)

        request = TaskRequest(task="Test", output_format=OutputFormat.SUMMARY)
        result = TaskResult(
            task_id="t1",
            status=TaskStatus.COMPLETED,
            raw_output="some data",
            total_tools=1,
        )

        await compressor.compress(request, result)
        # Verify the token budget appeared in the prompt
        assert "500" in captured_messages[0]["content"]
