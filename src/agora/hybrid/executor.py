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

"""Local tool-execution batch loop — decoupled from any runtime (UG-1).

The ``delegate_tools`` batch behaviour, extracted from the old ``LocalToolAgent``
into a standalone ``execute_tool_task`` that depends only on a ``LLMProvider`` and
an ``MCPManager`` — no runtime, no db, no bus. This is the *single source* of the
batch loop, shared by:

- ``HybridRuntime.execute_task`` (the orchestrator / task-daemon path), and
- the FastMCP ``bridge`` (a standalone process that has no db/registry/bus, which
  is exactly why the batch logic is a free function rather than a runtime method).

It sends the task to the local LLM under ``LOCAL_AGENT_SYSTEM_PROMPT``, executes
MCP tools, feeds the results back, and returns a ``TaskResult`` for the compressor.
MCP-only (no bus tools — a batch executor doesn't message other agents).
"""

from __future__ import annotations

import logging
import time
from typing import Any

from agora.hybrid.models import (
    TaskRequest,
    TaskResult,
    TaskStatus,
    ToolCallRecord,
)
from agora.mcp.manager import MCPManager
from agora.providers.base import (
    LLMProvider,
    StreamEvent,
    StreamEventType,
    ToolDefinition,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# System prompt — laser-focused on tool execution
# ---------------------------------------------------------------------------

LOCAL_AGENT_SYSTEM_PROMPT = """You are a tool execution agent. You receive task \
descriptions and execute them using your available MCP tools. You do NOT engage in \
conversation, creative writing, or reasoning about the task's purpose.

Your job:
1. Parse the task description into individual tool calls
2. Execute tools in a logical order
3. Handle errors gracefully — if a tool fails, try an alternative once, then move on
4. After all tools are executed, stop. Do NOT summarize — the system handles that.

Rules:
- Execute ALL requested operations before stopping
- Never fabricate tool results
- If you need information from one tool to call another, do them in sequence
- When done, respond with: "TASK COMPLETE"
""".strip()


async def execute_tool_task(
    provider: LLMProvider,
    mcp_manager: MCPManager,
    request: TaskRequest,
    max_tool_rounds: int = 50,
) -> TaskResult:
    """The delegate_tools batch loop, decoupled from any runtime.

    Sends the task to the local LLM under ``LOCAL_AGENT_SYSTEM_PROMPT``, executes
    MCP tools, feeds results back, and returns ``TaskResult(records, raw_output)``.
    Ensures the provider is connected and MCP servers are started (idempotent;
    replaces the old ``LocalToolAgent.connect()``). MCP-only tools (no bus).

    Args:
        provider: The local LLM provider (Ollama today; llama-server in UG-2).
        mcp_manager: The started (or startable) MCP manager for this agent.
        request: The task to execute.
        max_tool_rounds: Hard cap on LLM round-trips (safety valve).

    Returns:
        TaskResult with tool call records and raw output.
    """
    await provider.connect()
    if not mcp_manager.is_started:
        await mcp_manager.start()

    task_id = request.task_id
    start_time = time.monotonic()
    tool_records: list[ToolCallRecord] = []
    raw_parts: list[str] = []

    # Build the user message from the task request
    user_msg = _format_task_message(request)
    messages: list[dict[str, Any]] = [{"role": "user", "content": user_msg}]
    tools = _get_tools(mcp_manager)

    if not tools:
        return TaskResult(
            task_id=task_id,
            status=TaskStatus.FAILED,
            error="No MCP tools available. Ensure MCP servers are configured and started.",
        )

    logger.info(
        "Local agent starting task %s (%d tools available, max %d rounds)",
        task_id, len(tools), max_tool_rounds,
    )

    rounds = 0

    try:
        while rounds < max_tool_rounds:
            rounds += 1

            # Collect the full response (we don't stream to UI)
            text = ""
            tool_events: list[StreamEvent] = []

            async for event in provider.send_message(
                messages=messages,
                system_prompt=LOCAL_AGENT_SYSTEM_PROMPT,
                tools=tools,
            ):
                if event.event_type == StreamEventType.TEXT_DELTA:
                    text += event.text
                elif event.event_type == StreamEventType.TOOL_CALL_END:
                    tool_events.append(event)

            if not tool_events:
                # No more tool calls — LLM is done
                break

            # Execute tool calls and build history for next round
            assistant_content = _build_assistant_content(text, tool_events)
            messages.append({"role": "assistant", "content": assistant_content})

            tool_results = []
            for event in tool_events:
                if len(tool_records) >= request.max_tools:
                    logger.warning(
                        "Task %s hit max_tools limit (%d)",
                        task_id, request.max_tools,
                    )
                    tool_results.append({
                        "type": "tool_result",
                        "tool_use_id": event.tool_call_id,
                        "content": (
                            "Error: Tool call limit reached. Stop and respond with TASK COMPLETE."
                        ),
                    })
                    continue

                record = await _execute_tool(mcp_manager, event)
                tool_records.append(record)

                # Accumulate raw output
                raw_parts.append(
                    f"--- {record.tool_name} ---\n{record.result}\n"
                )

                tool_results.append({
                    "type": "tool_result",
                    "tool_use_id": event.tool_call_id,
                    "content": record.result if record.success else f"Error: {record.error}",
                })

            messages.append({"role": "user", "content": tool_results})

    except Exception as e:
        logger.exception("Local agent task %s failed", task_id)
        elapsed = int((time.monotonic() - start_time) * 1000)
        return TaskResult(
            task_id=task_id,
            status=TaskStatus.FAILED,
            tool_calls=tool_records,
            raw_output="\n".join(raw_parts),
            total_tools=len(tool_records),
            total_elapsed_ms=elapsed,
            error=str(e),
        )

    elapsed = int((time.monotonic() - start_time) * 1000)

    # Task is COMPLETED if it ran through the loop. Individual tool
    # errors are recorded in ToolCallRecord but don't make the task FAILED.
    # FAILED is reserved for infrastructure failures (no tools, provider crash).
    status = TaskStatus.COMPLETED

    logger.info(
        "Local agent task %s completed: %d tool calls in %dms",
        task_id, len(tool_records), elapsed,
    )

    return TaskResult(
        task_id=task_id,
        status=status,
        tool_calls=tool_records,
        raw_output="\n".join(raw_parts),
        total_tools=len(tool_records),
        total_elapsed_ms=elapsed,
    )


def _get_tools(mcp_manager: MCPManager) -> list[ToolDefinition]:
    """Gather available MCP tools (no bus tools — this loop doesn't message)."""
    tools: list[ToolDefinition] = []
    if mcp_manager.is_started:
        for mcp_tool in mcp_manager.get_anthropic_tools():
            tools.append(ToolDefinition(
                name=mcp_tool["name"],
                description=mcp_tool.get("description", ""),
                parameters=mcp_tool.get("input_schema", {}),
            ))
    return tools


async def _execute_tool(mcp_manager: MCPManager, event: StreamEvent) -> ToolCallRecord:
    """Execute a single tool call and return a record."""
    t0 = time.monotonic()
    try:
        result = await mcp_manager.call_tool(event.tool_name, event.tool_input)
        elapsed = int((time.monotonic() - t0) * 1000)
        return ToolCallRecord(
            tool_name=event.tool_name,
            arguments=event.tool_input,
            result=result,
            success=True,
            elapsed_ms=elapsed,
        )
    except Exception as e:
        elapsed = int((time.monotonic() - t0) * 1000)
        logger.error("Tool %s failed: %s", event.tool_name, e)
        return ToolCallRecord(
            tool_name=event.tool_name,
            arguments=event.tool_input,
            result="",
            success=False,
            error=str(e),
            elapsed_ms=elapsed,
        )


def _format_task_message(request: TaskRequest) -> str:
    """Format the task request as a user message for the local LLM."""
    parts = [f"## Task\n{request.task}"]
    if request.context:
        parts.append(f"## Context\n{request.context}")
    parts.append(f"## Output Format\n{request.output_format.value}")
    if request.max_tools < 50:
        parts.append(f"## Tool Limit\nMaximum {request.max_tools} tool calls.")
    return "\n\n".join(parts)


def _build_assistant_content(
    text: str, tool_events: list[StreamEvent]
) -> list[dict[str, Any]]:
    """Build assistant content blocks from text + tool call events."""
    content: list[dict[str, Any]] = []
    if text:
        content.append({"type": "text", "text": text})
    for event in tool_events:
        content.append({
            "type": "tool_use",
            "id": event.tool_call_id,
            "name": event.tool_name,
            "input": event.tool_input,
        })
    return content
