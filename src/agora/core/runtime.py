"""Agent Runtime — the engine that powers live agent conversations.

Takes an agent config, assembles its system prompt (with registry and
pending bus messages), manages conversation history in SQLite, and
calls the LLM provider with tool_use support for inter-agent communication.

Supports both blocking and streaming response modes. The runtime is
provider-agnostic — it works with any LLM backend that implements the
LLMProvider interface (Anthropic, Ollama, OpenAI-compatible, etc.).
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import AsyncGenerator, Callable, Coroutine
from datetime import UTC, datetime
from typing import Any

import anthropic

from agora.core.attachments import Attachment, AttachmentManager

from agora.core.bus import MessageBus
from agora.core.database import Database
from agora.core.models import AgentConfig, BusMessage, MessageType
from agora.core.registry import AgentRegistry
from agora.core.workspace import WorkspaceManager
from agora.mcp.manager import MCPManager
from agora.providers.base import (
    LLMProvider,
    StreamEvent,
    StreamEventType,
    TokenUsage,
    ToolDefinition,
)
from agora.providers.factory import create_provider

# Import conditionally to avoid circular imports during testing
try:
    from agora.core.usage import UsageTracker, estimate_cost
except ImportError:
    UsageTracker = None  # type: ignore
    estimate_cost = None  # type: ignore

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Voice mode instruction block (injected when TTS is active)
# ---------------------------------------------------------------------------

VOICE_MODE_INSTRUCTIONS = """
## Voice Mode Active

The human is listening via text-to-speech. You must include a spoken summary
in your response for the TTS system.

**Rules:**
- Write your full detailed response as normal (this goes to the screen)
- At the END of your response, add a `<voice_summary>` block
- The voice summary must be 2-3 sentences, under 50 words
- Speak as if handing someone a document — tell them what it is and what
  matters most, don't read it to them
- Be conversational, not robotic. This is speech, not text.
- If your response is very short (a yes/no, a single sentence, or under
  roughly 60 words), skip the voice_summary tag entirely — your full
  response will be spoken directly.

**Example format:**
Your detailed response text here...

<voice_summary>
Here's the deployment report. The main issue is the memory leak in the
worker pool — I've outlined three fixes on screen with trade-offs for each.
</voice_summary>
""".strip()


# ---------------------------------------------------------------------------
# Tool definitions for agent tool_use
# ---------------------------------------------------------------------------

BUS_SEND_TOOL = {
    "name": "send_bus_message",
    "description": (
        "Send a message to another agent via the inter-agent message bus. "
        "Use this to query other agents for information, send artifacts, "
        "or publish notifications. The message will be queued for async "
        "delivery unless sync mode is enabled."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "target_agent": {
                "type": "string",
                "description": (
                    "The agent_id of the recipient "
                    "(e.g., 'programmer', 'engineering-manager')"
                ),
            },
            "message_type": {
                "type": "string",
                "enum": ["query", "response", "artifact", "notification"],
                "description": "Type of message to send",
            },
            "subject": {
                "type": "string",
                "description": "Brief subject line describing the message",
            },
            "content": {
                "type": "string",
                "description": "The full message body",
            },
        },
        "required": ["target_agent", "message_type", "subject", "content"],
    },
}

# Legacy Anthropic-format list (kept for backward compat with tests)
AGENT_TOOLS = [BUS_SEND_TOOL]

# Provider-agnostic ToolDefinition (used by the provider abstraction)
BUS_SEND_TOOL_DEF = ToolDefinition(
    name=BUS_SEND_TOOL["name"],
    description=BUS_SEND_TOOL["description"],
    parameters=BUS_SEND_TOOL["input_schema"],
)
AGENT_TOOL_DEFS = [BUS_SEND_TOOL_DEF]

# Type for the sync delivery callback
BusSendCallback = Callable[[BusMessage], Coroutine[Any, Any, str | None]]

# Type for the supervision check callback (3.4)
SupervisionCheckCallback = Callable[[BusMessage], Coroutine[Any, Any, bool]]


class AgentRuntime:
    """Runs a single agent conversation against the Anthropic API.

    Each agent gets its own runtime instance. The runtime handles:
    - System prompt assembly (base prompt + registry + pending bus messages)
    - Conversation history loading/saving from SQLite
    - Anthropic Messages API calls with tool_use
    - Tool execution (bus messaging + MCP server tools)

    The optional ``on_bus_send`` callback enables the Orchestrator to
    intercept bus messages for synchronous delivery. When provided,
    the callback is invoked after a bus message is published and its
    return value is appended to the tool result shown to the agent.

    The optional ``on_supervision_check`` callback enables human-in-
    the-loop approval. When provided, it is called *before* publishing.
    If it returns True, the message was intercepted for human review
    and normal publishing/sync delivery is skipped.

    The optional ``mcp_manager`` provides MCP server tools. When
    provided, the agent gets both bus tools and MCP tools in every
    API call. Tool routing is automatic: ``send_bus_message`` is
    handled internally, everything else goes to the MCP manager.
    """

    def __init__(
        self,
        agent_config: AgentConfig,
        db: Database,
        registry: AgentRegistry,
        bus: MessageBus,
        client: anthropic.Anthropic | None = None,
        provider: LLMProvider | None = None,
        on_bus_send: BusSendCallback | None = None,
        on_supervision_check: SupervisionCheckCallback | None = None,
        mcp_manager: MCPManager | None = None,
        workspace: WorkspaceManager | None = None,
        usage_tracker: UsageTracker | None = None,
        attachment_manager: AttachmentManager | None = None,
        voice_mode: bool = False,
    ):
        self.config = agent_config
        self.db = db
        self.registry = registry
        self.bus = bus
        self.on_bus_send = on_bus_send
        self.on_supervision_check = on_supervision_check
        self.mcp_manager = mcp_manager
        self.workspace = workspace
        self.usage_tracker = usage_tracker
        self.attachment_manager = attachment_manager
        self.voice_mode = voice_mode
        self.on_tool_call: Callable[[str, dict], None] | None = None
        self._history: list[dict[str, Any]] = []

        # --- Provider setup (V2) ---
        # Priority: explicit provider > explicit client > auto-create from config
        if provider is not None:
            self.provider = provider
            self._provider_connected = False
        elif client is not None:
            # Backward compat: wrap an existing Anthropic client
            from agora.providers.anthropic_provider import AnthropicProvider
            provider_config = agent_config.get_provider_config()
            self.provider = AnthropicProvider(provider_config)
            self.provider.client = client  # Inject directly, skip connect()
            self._provider_connected = True
        else:
            # Auto-create from agent config (default: Anthropic)
            provider_config = agent_config.get_provider_config()
            self.provider = create_provider(provider_config)
            self._provider_connected = False

        # Legacy accessor for code that reads runtime.client
        # (e.g., Orchestrator._invoke_with_retry references)
        self.client = getattr(self.provider, "client", None) or client

    async def _ensure_provider(self) -> None:
        """Connect the provider if not yet connected.

        Called lazily on first API call. This avoids blocking the
        constructor with async operations and supports test fixtures
        that inject a mock client directly.
        """
        if not self._provider_connected:
            await self.provider.connect()
            self._provider_connected = True

    # -----------------------------------------------------------------
    # System prompt assembly
    # -----------------------------------------------------------------

    async def assemble_system_prompt(self) -> str:
        """Build the full system prompt for this agent.

        Combines:
        1. The agent's base system prompt (from YAML config)
        2. Custom instructions + injected context files (from workspace)
        3. The agent registry (so it knows who else exists)
        4. Any pending bus messages (delivered at conversation start)
        """
        parts = [self.config.system_prompt.strip()]

        # Inject workspace context (instructions + files)
        if self.workspace:
            workspace_prompt = await self.workspace.build_context_prompt(
                self.config.agent_id
            )
            if workspace_prompt.strip():
                parts.append(workspace_prompt)

        # Inject voice mode instructions when TTS is active
        if self.voice_mode:
            parts.append(VOICE_MODE_INSTRUCTIONS)

        # Inject registry
        registry_prompt = self.registry.build_registry_prompt()
        if registry_prompt.strip():
            parts.append(registry_prompt)

        # Inject pending bus messages
        pending = await self.bus.get_pending(self.config.agent_id)
        if pending:
            parts.append(self._format_pending_messages(pending))
            # Mark them as delivered
            for msg in pending:
                await self.bus.mark_delivered(msg.message_id)

        return "\n\n---\n\n".join(parts)

    def _format_pending_messages(self, messages: list[BusMessage]) -> str:
        """Format pending bus messages for injection into the system prompt."""
        lines = [
            "## Incoming Messages",
            "",
            "The following messages were waiting for you on the bus. "
            "Review them and address any queries in your responses.",
            "",
        ]
        for msg in messages:
            lines.append(f"### {msg.message_type.value.upper()} from `{msg.source_agent}`")
            lines.append(f"**Subject:** {msg.subject}")
            lines.append(f"**Message ID:** {msg.message_id}")
            lines.append("")
            lines.append(msg.content)
            lines.append("")
        return "\n".join(lines)

    # -----------------------------------------------------------------
    # Conversation history
    # -----------------------------------------------------------------

    async def load_history(self) -> list[dict[str, Any]]:
        """Load conversation history from SQLite.

        When a turn has attachments stored in its metadata, the
        attachment files are read from disk and base64-encoded into
        Agora-native content blocks. This reconstructs the multi-block
        content format the LLM API expects for vision/document input.
        """
        cursor = await self.db.conn.execute(
            """SELECT role, content, metadata, timestamp
               FROM conversations
               WHERE agent_id = ?
               ORDER BY timestamp ASC""",
            (self.config.agent_id,),
        )
        rows = await cursor.fetchall()
        self._history = []
        for row in rows:
            text = row["content"]
            metadata_str = row["metadata"] or "{}"

            # Check for attachments in metadata
            try:
                metadata = json.loads(metadata_str)
            except (json.JSONDecodeError, TypeError):
                metadata = {}

            attach_meta = metadata.get("attachments")

            if attach_meta and self.attachment_manager:
                # Reconstruct multi-block content with base64 images/documents
                content_blocks = self.attachment_manager.load(attach_meta)
                if text:
                    content_blocks.append({"type": "text", "text": text})
                self._history.append({
                    "role": row["role"],
                    "content": content_blocks if content_blocks else text,
                })
            else:
                self._history.append({
                    "role": row["role"],
                    "content": text,
                })

        logger.info(
            "Loaded %d history messages for %s",
            len(self._history),
            self.config.agent_id,
        )
        return self._history

    async def save_turn(
        self,
        role: str,
        content: str,
        attachments: list[Attachment] | None = None,
    ) -> None:
        """Save a single conversation turn to SQLite.

        If attachments are provided and an AttachmentManager is available,
        the files are saved to disk and their metadata is stored in the
        JSON metadata column. The text portion goes in the content column.
        """
        now = datetime.now(UTC).isoformat()
        metadata_json = "{}"

        if attachments and self.attachment_manager:
            turn_id = uuid.uuid4().hex[:8]
            meta_list = self.attachment_manager.save(
                self.config.agent_id, turn_id, attachments,
            )
            metadata_json = json.dumps({"attachments": meta_list})

        await self.db.conn.execute(
            """INSERT INTO conversations (agent_id, role, content, metadata, timestamp)
               VALUES (?, ?, ?, ?, ?)""",
            (self.config.agent_id, role, content, metadata_json, now),
        )
        await self.db.conn.commit()

        # Build in-memory history entry with content blocks if attachments
        if attachments and self.attachment_manager:
            content_blocks = self.attachment_manager.build_content_blocks(
                content, attachments,
            )
            self._history.append({"role": role, "content": content_blocks})
        else:
            self._history.append({"role": role, "content": content})

    async def clear_history(self) -> int:
        """Clear conversation history for this agent. Returns count deleted.

        Also removes any attachment files from disk.
        """
        cursor = await self.db.conn.execute(
            "DELETE FROM conversations WHERE agent_id = ?",
            (self.config.agent_id,),
        )
        await self.db.conn.commit()
        count = cursor.rowcount
        self._history.clear()

        # Clean up attachment files on disk
        if self.attachment_manager:
            self.attachment_manager.delete_agent_attachments(self.config.agent_id)

        logger.info("Cleared %d history messages for %s", count, self.config.agent_id)
        return count

    # -----------------------------------------------------------------
    # Tool assembly
    # -----------------------------------------------------------------

    def _get_all_tools(self) -> list[ToolDefinition]:
        """Combine bus tools with MCP tools as ToolDefinition objects.

        Bus tools (send_bus_message) are always included.
        MCP tools are converted from Anthropic format to ToolDefinition
        and added if an MCPManager is attached and started.
        """
        tools = list(AGENT_TOOL_DEFS)  # Always include bus tools
        if self.mcp_manager and self.mcp_manager.is_started:
            for mcp_tool in self.mcp_manager.get_anthropic_tools():
                tools.append(ToolDefinition(
                    name=mcp_tool["name"],
                    description=mcp_tool.get("description", ""),
                    parameters=mcp_tool.get("input_schema", {}),
                ))
        return tools

    # -----------------------------------------------------------------
    # Message format translation (pre-V2 bridge)
    # -----------------------------------------------------------------

    @staticmethod
    def _prepare_messages_for_api(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Translate Agora-native content blocks to Anthropic API format.

        This is a temporary bridge until the V2 provider interface lands,
        at which point this logic moves into
        AnthropicProvider._translate_messages().

        Agora format:
            {"type": "image", "media_type": "image/png", "data": "<base64>"}
            {"type": "document", "media_type": "application/pdf", "data": "<base64>", "filename": "..."}
            {"type": "text", "text": "..."}

        Anthropic format:
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "<base64>"}}
            {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": "<base64>"}}
            {"type": "text", "text": "..."}

        Plain string content passes through unchanged.
        """
        prepared = []
        for msg in messages:
            content = msg.get("content")

            if isinstance(content, str):
                # Plain text — pass through as-is
                prepared.append(msg)
                continue

            if isinstance(content, list):
                # Translate each content block
                translated_blocks = []
                for block in content:
                    if not isinstance(block, dict):
                        translated_blocks.append(block)
                        continue

                    block_type = block.get("type")

                    if block_type == "text":
                        # Text blocks are identical in both formats
                        translated_blocks.append(block)

                    elif block_type == "image":
                        translated_blocks.append({
                            "type": "image",
                            "source": {
                                "type": "base64",
                                "media_type": block["media_type"],
                                "data": block["data"],
                            },
                        })

                    elif block_type == "document":
                        translated_blocks.append({
                            "type": "document",
                            "source": {
                                "type": "base64",
                                "media_type": block["media_type"],
                                "data": block["data"],
                            },
                        })

                    elif block_type in ("tool_use", "tool_result"):
                        # Tool blocks are already in Anthropic format
                        translated_blocks.append(block)

                    else:
                        # Unknown block type — pass through
                        translated_blocks.append(block)

                prepared.append({**msg, "content": translated_blocks})
            else:
                # Unexpected content type — pass through
                prepared.append(msg)

        return prepared

    # -----------------------------------------------------------------
    # Tool execution
    # -----------------------------------------------------------------

    async def execute_tool(self, tool_name: str, tool_input: dict) -> str:
        """Execute a tool call from the agent and return the result text.

        Routes to the correct handler:
        - send_bus_message → internal bus handler
        - anything else → MCP manager (if available)
        """
        if tool_name == "send_bus_message":
            return await self._tool_send_bus_message(tool_input)

        # Try MCP manager
        if self.mcp_manager and self.mcp_manager.has_tool(tool_name):
            try:
                return await self.mcp_manager.call_tool(tool_name, tool_input)
            except Exception as e:
                logger.error(
                    "MCP tool '%s' failed for %s: %s",
                    tool_name, self.config.agent_id, e,
                )
                return f"Error executing MCP tool '{tool_name}': {e}"

        return f"Error: Unknown tool '{tool_name}'"

    async def _tool_send_bus_message(self, input_data: dict) -> str:
        """Handle the send_bus_message tool call."""
        target = input_data["target_agent"]
        msg_type = input_data["message_type"]
        subject = input_data["subject"]
        content = input_data["content"]

        # Validate target agent exists
        if not self.registry.get(target):
            available = [a.agent_id for a in self.registry.list_agents()]
            return (
                f"Error: Unknown agent '{target}'. "
                f"Available agents: {', '.join(available)}"
            )

        msg = BusMessage(
            message_type=MessageType(msg_type),
            source_agent=self.config.agent_id,
            target_agent=target,
            subject=subject,
            content=content,
        )

        # Check human-in-the-loop supervision (3.4)
        if self.on_supervision_check:
            try:
                intercepted = await self.on_supervision_check(msg)
                if intercepted:
                    return (
                        f"Message held for human approval.\n"
                        f"  Type: {msg_type}\n"
                        f"  To: {target}\n"
                        f"  Subject: {subject}\n"
                        f"  ID: {msg.message_id}\n\n"
                        f"The message will be delivered after the human "
                        f"CEO approves it. You will not receive an immediate "
                        f"response — continue with other work."
                    )
            except Exception as e:
                logger.error("Supervision check failed: %s", e)
                # Fall through to normal publishing on error

        await self.bus.publish(msg)

        result = (
            f"Message published successfully.\n"
            f"  Type: {msg_type}\n"
            f"  To: {target}\n"
            f"  Subject: {subject}\n"
            f"  ID: {msg.message_id}"
        )

        # If orchestrator provides sync delivery, invoke it
        if self.on_bus_send:
            try:
                sync_response = await self.on_bus_send(msg)
                if sync_response:
                    result += (
                        f"\n\n--- Synchronous Response from {target} ---\n"
                        f"{sync_response}"
                    )
            except Exception as e:
                logger.error("Sync delivery to %s failed: %s", target, e)
                result += (
                    f"\n\n[Sync delivery failed: {e}. "
                    f"Message is queued for async delivery.]"
                )

        return result

    # -----------------------------------------------------------------
    # Core send/receive — blocking mode
    # -----------------------------------------------------------------

    async def send_message(
        self,
        user_input: str,
        attachments: list[Attachment] | None = None,
    ) -> str:
        """Send a user message and get the agent's response (blocking).

        Handles the full tool_use loop: if the agent calls tools,
        we execute them and feed the results back until we get a
        final text response.

        Uses the provider abstraction — works with any LLM backend
        that implements the LLMProvider interface.

        Args:
            user_input: The text message from the user.
            attachments: Optional file attachments to include.

        Returns the agent's final text response.
        """
        await self._ensure_provider()

        # Save user turn (with attachments if provided)
        await self.save_turn("user", user_input, attachments=attachments)

        # Build messages for API call
        system_prompt = await self.assemble_system_prompt()
        messages = list(self._history)
        api_messages = self._prepare_messages_for_api(messages)
        tools = self._get_all_tools()

        # Tool-use loop
        max_tool_rounds = self.config.max_tool_rounds
        rounds = 0

        while rounds < max_tool_rounds:
            rounds += 1

            # Warn the agent 2 rounds before the limit
            if rounds == max_tool_rounds - 1:
                api_messages.append({
                    "role": "user",
                    "content": (
                        "[SYSTEM: You have 1 tool-use round remaining. "
                        "Wrap up your current task and provide a final response. "
                        "If work remains, summarize what's done and what still needs "
                        "to be completed so the user can continue in a follow-up.]"
                    ),
                })

            logger.debug(
                "API call round %d/%d for %s (%d messages)",
                rounds, max_tool_rounds, self.config.agent_id, len(api_messages),
            )

            # Call provider (blocking mode)
            final_text, tool_events, usage = await self.provider.send_message_blocking(
                messages=api_messages,
                system_prompt=system_prompt,
                tools=tools,
            )

            if tool_events:
                # Tool-use round: build content blocks, execute tools, loop
                assistant_content = self._build_assistant_content(final_text, tool_events)
                api_messages.append({"role": "assistant", "content": assistant_content})
                tool_results = await self._run_tools(tool_events)
                api_messages.append({"role": "user", "content": tool_results})
                continue
            else:
                # Final text response
                await self.save_turn("assistant", final_text)
                self._log_usage(usage)
                return final_text

        return f"[Error: Agent exceeded maximum tool-use rounds ({max_tool_rounds}). This is a safety limit — you can increase it in agent settings.]"

    # -----------------------------------------------------------------
    # Core send/receive — streaming mode
    # -----------------------------------------------------------------

    async def send_message_streaming(
        self,
        user_input: str,
        attachments: list[Attachment] | None = None,
    ) -> AsyncGenerator[str, None]:
        """Send a user message with true token-by-token streaming.

        Uses the provider's streaming API. Tool-use rounds are handled
        internally — the stream pauses while tools execute, then
        resumes streaming the final text response.

        Works with any LLM backend that implements LLMProvider.

        Args:
            user_input: The text message from the user.
            attachments: Optional file attachments to include.

        Yields individual text deltas as the provider produces them.

        Usage:
            async for chunk in runtime.send_message_streaming("Hello"):
                print(chunk, end="", flush=True)
        """
        await self._ensure_provider()

        await self.save_turn("user", user_input, attachments=attachments)

        system_prompt = await self.assemble_system_prompt()
        messages = list(self._history)
        api_messages = self._prepare_messages_for_api(messages)
        tools = self._get_all_tools()

        max_tool_rounds = self.config.max_tool_rounds
        rounds = 0

        while rounds < max_tool_rounds:
            rounds += 1

            # Warn the agent 2 rounds before the limit
            if rounds == max_tool_rounds - 1:
                api_messages.append({
                    "role": "user",
                    "content": (
                        "[SYSTEM: You have 1 tool-use round remaining. "
                        "Wrap up your current task and provide a final response. "
                        "If work remains, summarize what's done and what still needs "
                        "to be completed so the user can continue in a follow-up.]"
                    ),
                })

            logger.debug(
                "Streaming API call round %d/%d for %s (%d messages)",
                rounds, max_tool_rounds, self.config.agent_id, len(api_messages),
            )

            full_text = ""
            tool_events: list[StreamEvent] = []
            usage: TokenUsage | None = None

            async for event in self.provider.send_message(
                messages=api_messages,
                system_prompt=system_prompt,
                tools=tools,
            ):
                if event.event_type == StreamEventType.TEXT_DELTA:
                    full_text += event.text
                    yield event.text
                elif event.event_type == StreamEventType.TOOL_CALL_END:
                    tool_events.append(event)
                elif event.event_type == StreamEventType.MESSAGE_DONE:
                    usage = event.usage

            if tool_events:
                # Handle tool calls, then loop for next round
                assistant_content = self._build_assistant_content(full_text, tool_events)
                api_messages.append({"role": "assistant", "content": assistant_content})
                tool_results = await self._run_tools(tool_events)
                api_messages.append({"role": "user", "content": tool_results})
                # Blank line to visually separate tool round from final text
                yield "\n"
                continue
            else:
                # Stream complete — save and return
                self._log_usage(usage)
                await self.save_turn("assistant", full_text)
                return

        yield f"\n[Error: Agent exceeded maximum tool-use rounds ({max_tool_rounds}). You can increase this in agent settings.]"

    # -----------------------------------------------------------------
    # Shared helpers
    # -----------------------------------------------------------------

    @staticmethod
    def _build_assistant_content(
        text: str, tool_events: list[StreamEvent]
    ) -> list[dict[str, Any]]:
        """Build assistant content blocks from text and tool call events.

        Creates the message history entry for an assistant turn that
        includes both text output and tool_use blocks. This format is
        understood by all providers (Anthropic natively, others via
        their _translate_messages).
        """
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

    @staticmethod
    def _extract_tool_calls(response) -> tuple[list[dict], list]:
        """Extract assistant content blocks and tool_use calls from an Anthropic response.

        LEGACY — kept for backward compatibility with code that works
        directly with Anthropic response objects (e.g., Orchestrator).
        New code should use _build_assistant_content + provider events.
        """
        assistant_content = []
        tool_calls = []
        for block in response.content:
            if block.type == "text":
                assistant_content.append({
                    "type": "text",
                    "text": block.text,
                })
            elif block.type == "tool_use":
                assistant_content.append({
                    "type": "tool_use",
                    "id": block.id,
                    "name": block.name,
                    "input": block.input,
                })
                tool_calls.append(block)
        return assistant_content, tool_calls

    async def _run_tools(self, tool_calls: list) -> list[dict]:
        """Execute tool calls and return tool_result blocks.

        Accepts either StreamEvent objects (V2 provider path) or
        legacy Anthropic tool block objects (backward compat).
        """
        tool_results = []
        for tool_call in tool_calls:
            # Support both StreamEvent and Anthropic block objects
            if isinstance(tool_call, StreamEvent):
                name = tool_call.tool_name
                input_data = tool_call.tool_input
                call_id = tool_call.tool_call_id
            else:
                # Legacy Anthropic block (has .name, .input, .id attrs)
                name = tool_call.name
                input_data = tool_call.input
                call_id = tool_call.id

            logger.info(
                "Agent %s calling tool: %s",
                self.config.agent_id, name,
            )
            # Notify UI callback if registered
            if self.on_tool_call:
                try:
                    self.on_tool_call(name, input_data)
                except Exception:
                    logger.exception("on_tool_call callback error")

            result = await self.execute_tool(name, input_data)
            tool_results.append({
                "type": "tool_result",
                "tool_use_id": call_id,
                "content": result,
            })
        return tool_results

    @staticmethod
    def _extract_text(response) -> str:
        """Extract all text blocks from an Anthropic response.

        LEGACY — kept for backward compatibility. The provider
        abstraction returns text directly from send_message_blocking().
        """
        return "".join(
            block.text for block in response.content if block.type == "text"
        )

    def _log_usage(self, usage: TokenUsage | None) -> None:
        """Log token usage and persist to usage tracker.

        Accepts a TokenUsage object from the provider abstraction.
        Also accepts None gracefully (some providers don't report usage).
        """
        if usage is None:
            return

        input_tokens = usage.input_tokens
        output_tokens = usage.output_tokens
        cache_read = usage.cache_read_tokens
        cache_creation = usage.cache_creation_tokens

        logger.info(
            "Agent %s responded (%d tokens in, %d tokens out)",
            self.config.agent_id,
            input_tokens,
            output_tokens,
        )

        # Persist to usage tracker (async — fire and forget)
        if self.usage_tracker:
            import asyncio
            model = self.provider.model_name if self.provider else self.config.model
            try:
                asyncio.ensure_future(
                    self.usage_tracker.log_usage(
                        agent_id=self.config.agent_id,
                        runtime_type="messages",
                        model=model,
                        input_tokens=input_tokens,
                        output_tokens=output_tokens,
                        cache_read_tokens=cache_read,
                        cache_creation_tokens=cache_creation,
                    )
                )
            except Exception:
                logger.exception("Failed to log usage to tracker")
