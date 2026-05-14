"""Local Tool Agent — executes MCP tool tasks on a local Ollama model.

This is the workhorse of hybrid execution. It receives a natural language
task description, plans tool calls, executes them against local MCP servers,
and returns the raw results for compression.

Unlike a standard AgentRuntime, the local agent:
- Has no bus messaging (it's not an inter-agent participant)
- Uses a tool-execution-focused system prompt
- Has much higher tool call limits (50 vs. typical 10)
- Does not persist conversation history
- Returns structured ToolCallRecords instead of streaming text
"""

from __future__ import annotations

import logging
import time
from typing import Any

from agora.hybrid.models import (
    OutputFormat,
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

LOCAL_AGENT_SYSTEM_PROMPT = """You are a tool execution agent. You receive task descriptions and execute them \
using your available MCP tools. You do NOT engage in conversation, creative \
writing, or reasoning about the task's purpose.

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


class LocalToolAgent:
    """Agent runtime optimized for local tool execution via Ollama.

    Uses the same LLMProvider and MCPManager infrastructure as a standard
    AgentRuntime but stripped down to just the tool-use loop. No bus, no
    history, no streaming to UI.
    """

    def __init__(
        self,
        provider: LLMProvider,
        mcp_manager: MCPManager,
        max_tool_rounds: int = 50,
    ):
        self.provider = provider
        self.mcp = mcp_manager
        self.max_tool_rounds = max_tool_rounds
        self._connected = False
        # ChatWidget compatibility: it reads ._history directly for message count
        self._history: list = []
        # ChatWidget assigns on_tool_call as an attribute
        self.on_tool_call = None
        self.voice_mode = False

    async def connect(self) -> None:
        """Connect provider and start MCP servers."""
        if not self._connected:
            await self.provider.connect()
            if not self.mcp.is_started:
                await self.mcp.start()
            self._connected = True

    async def disconnect(self) -> None:
        """Release provider and MCP resources."""
        if self._connected:
            await self.provider.disconnect()
            await self.mcp.stop()
            self._connected = False

    def _get_tools(self) -> list[ToolDefinition]:
        """Gather available MCP tools (no bus tools — this agent doesn't message)."""
        tools: list[ToolDefinition] = []
        if self.mcp.is_started:
            for mcp_tool in self.mcp.get_anthropic_tools():
                tools.append(ToolDefinition(
                    name=mcp_tool["name"],
                    description=mcp_tool.get("description", ""),
                    parameters=mcp_tool.get("input_schema", {}),
                ))
        return tools

    async def execute_task(self, request: TaskRequest) -> TaskResult:
        """Execute a task using the local LLM and MCP tools.

        Runs the full tool-use loop: sends the task to the local LLM,
        executes any tool calls it makes, feeds results back, and
        repeats until the LLM produces a final text response.

        Args:
            request: The task to execute.

        Returns:
            TaskResult with tool call records and raw output.
        """
        await self.connect()

        task_id = request.task_id
        start_time = time.monotonic()
        tool_records: list[ToolCallRecord] = []
        raw_parts: list[str] = []

        # Build the user message from the task request
        user_msg = self._format_task_message(request)
        messages: list[dict[str, Any]] = [{"role": "user", "content": user_msg}]
        tools = self._get_tools()

        if not tools:
            return TaskResult(
                task_id=task_id,
                status=TaskStatus.FAILED,
                error="No MCP tools available. Ensure MCP servers are configured and started.",
            )

        logger.info(
            "Local agent starting task %s (%d tools available, max %d rounds)",
            task_id, len(tools), self.max_tool_rounds,
        )

        rounds = 0

        try:
            while rounds < self.max_tool_rounds:
                rounds += 1

                # Collect the full response (we don't stream to UI)
                text = ""
                tool_events: list[StreamEvent] = []

                async for event in self.provider.send_message(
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
                assistant_content = self._build_assistant_content(text, tool_events)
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
                            "content": "Error: Tool call limit reached. Stop and respond with TASK COMPLETE.",
                        })
                        continue

                    record = await self._execute_tool(event)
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

    async def _execute_tool(self, event: StreamEvent) -> ToolCallRecord:
        """Execute a single tool call and return a record."""
        t0 = time.monotonic()
        try:
            result = await self.mcp.call_tool(event.tool_name, event.tool_input)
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

    @staticmethod
    def _format_task_message(request: TaskRequest) -> str:
        """Format the task request as a user message for the local LLM."""
        parts = [f"## Task\n{request.task}"]
        if request.context:
            parts.append(f"## Context\n{request.context}")
        parts.append(f"## Output Format\n{request.output_format.value}")
        if request.max_tools < 50:
            parts.append(f"## Tool Limit\nMaximum {request.max_tools} tool calls.")
        return "\n\n".join(parts)

    @staticmethod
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

    # ------------------------------------------------------------------
    # ChatWidget compatibility stubs
    # These methods are called by ChatWidget on whatever runtime it receives.
    # LocalToolAgent doesn't maintain conversation history or stream to UI —
    # it's a batch executor — but it must implement the interface.
    # ------------------------------------------------------------------

    async def load_history(self) -> list:
        """Return empty history — local agent has no persistent conversation."""
        return []

    async def clear_history(self) -> int:
        """No-op — local agent has no history to clear. Returns 0."""
        return 0

    async def send_message_streaming(self, content, attachments=None):
        """Yield a single informational message instead of tool execution.

        The ChatWidget calls this when the user types into the tool-proxy chat.
        Direct conversation with the local agent isn't meaningful — it's a
        batch executor. We return a helpful explanation rather than running
        the task loop, which requires a structured TaskRequest.
        """
        yield "ℹ️ The Tool Proxy agent is a local execution engine, not a conversational agent.\n\nTo use it, have another agent call `delegate_tools` and this agent will execute the requested tool tasks locally using Ollama.\n\nYou can monitor its status in the **⚡ Hybrid** panel (Ctrl+Y)."

    def set_on_tool_call(self, callback) -> None:
        """No-op — local agent tool calls are not surfaced to the UI individually."""
