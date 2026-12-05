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

"""Agent Runtime — the engine that powers live agent conversations.

Takes an agent config, assembles its system prompt (with registry and
pending bus messages), manages conversation history in PostgreSQL, and
calls the LLM provider with tool_use support for inter-agent communication.

Supports both blocking and streaming response modes. The runtime is
provider-agnostic — it works with any LLM backend that implements the
LLMProvider interface (Anthropic, Ollama, OpenAI-compatible, etc.).
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import AsyncGenerator, Callable, Coroutine
from datetime import UTC, datetime
from typing import Any, Literal, overload

import anthropic

from agora.core.agent_executions import AgentExecutionManager
from agora.core.attachments import Attachment, AttachmentManager

from agora.core.bus import MessageBus
from agora.core.database import Database
from agora.core.models import (
    AgentConfig,
    AgentExecutionStatus,
    BusMessage,
    MessageType,
)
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
from agora.voice.streaming import StreamingVoiceParser, VoiceStreamEvent
from agora.core.compaction import (
    auto_compact_if_needed,
    clear_tool_results,
    compact_conversation,
    estimate_message_tokens,
    CompactionResult,
)

# Guarded import: avoids circular import issues in certain test configurations.
# UsageTracker and estimate_cost are stable — this guard is intentional, not provisional.
try:
    from agora.core.usage import UsageTracker, estimate_cost
except ImportError:
    UsageTracker = None  # type: ignore
    estimate_cost = None  # type: ignore

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Per-wake-up budget defaults (Section 4.5)
# ---------------------------------------------------------------------------
# Soft warnings are explicitly out of scope in Phase 3; only the hard
# limits enforced between tool calls live here. daily_cost_usd is consulted
# by the Dispatcher (Phase 3 Prompt 4) from the same execution_budgets
# object, not by the runtime.

_DEFAULT_WAKE_UP_TIME_HARD_SECONDS = 600       # 10 minutes
_DEFAULT_WAKE_UP_COST_USD = 1.00


def _resolve_hard_budgets(agent_config) -> tuple[int, float]:
    """Return (hard_seconds, hard_cost_usd) for this agent.

    Defensive lookup: AgentConfig may or may not have an
    ``execution_budgets`` attribute depending on whether Phase 3 Prompt 5
    has landed. Missing or None → Section 4.5 defaults.
    """
    budgets = getattr(agent_config, "execution_budgets", None)
    if budgets is None:
        return _DEFAULT_WAKE_UP_TIME_HARD_SECONDS, _DEFAULT_WAKE_UP_COST_USD
    hard_s = getattr(
        budgets, "wake_up_time_hard_seconds",
        _DEFAULT_WAKE_UP_TIME_HARD_SECONDS,
    )
    hard_cost = getattr(
        budgets, "wake_up_cost_usd", _DEFAULT_WAKE_UP_COST_USD,
    )
    return int(hard_s), float(hard_cost)


def _merge_message_content(a: Any, b: Any) -> Any:
    """Merge two message contents for coalescing same-role turns.

    Used by :meth:`AgentRuntime._coalesce_consecutive_roles`. Two
    plain strings join with a blank line between them (mirrors the
    natural paragraph break a human would use). Any block-list side
    triggers block-mode: a plain string is coerced to a single
    ``{"type": "text", "text": …}`` block, and the two block
    sequences concatenated in order.
    """
    a_is_list = isinstance(a, list)
    b_is_list = isinstance(b, list)
    if not a_is_list and not b_is_list:
        # Two plain strings — join with a blank line so the merged
        # turn reads as two paragraphs rather than a runthrough.
        a_str = a if isinstance(a, str) else ""
        b_str = b if isinstance(b, str) else ""
        if not a_str:
            return b_str
        if not b_str:
            return a_str
        return f"{a_str}\n\n{b_str}"

    def _as_blocks(x: Any) -> list[dict[str, Any]]:
        if isinstance(x, list):
            return list(x)
        if isinstance(x, str) and x:
            return [{"type": "text", "text": x}]
        return []

    return _as_blocks(a) + _as_blocks(b)


# ---------------------------------------------------------------------------
# Voice mode instruction block (injected when TTS is active)
# ---------------------------------------------------------------------------

VOICE_MODE_INSTRUCTIONS = """
## ⚠ Voice Mode Active — MANDATORY

The human is listening via text-to-speech. Your response will be split between
what they SEE (the screen) and what they HEAR (the speakers). You control the
spoken track with three tags. Everything you write OUTSIDE these tags goes to
the screen and is NOT spoken.

Tag examples below are written in backticks so you don't mistake them for
content you should emit unprompted. In your real responses you emit the
literal tags themselves — no backticks, no escaping.

### Tag 1 — voice_ack (MANDATORY, first tokens)

Begin every response with a brief acknowledgment, BEFORE doing any tool work:

  `<voice_ack>Right, let me check the deployment status.</voice_ack>`

Rules:
- Under 25 words.
- Conversational, not robotic.
- Tell the user what you're about to do, not how.
- Always present, even for simple questions — this is the floor-holder
  while you start work.
- Emit it FIRST, before calling any tools.

### Tag 2 — voice_progress (OPTIONAL, between tool rounds)

For tool sequences expected to take more than ~10 seconds, emit a brief
progress narration between major tool rounds:

  `<voice_progress>Got the deployment data. Now checking the error log.</voice_progress>`

Rules:
- Under 20 words per emission.
- Use ONLY when work is genuinely taking time — skip it for quick tools.
- May appear multiple times in one response, once between each long round.

### Tag 3 — voice_summary (MANDATORY, final tokens)

End every response with a curated 2-3 sentence spoken summary:

  `<voice_summary>Deployment is healthy. Three pods running, last update 2:30 UTC.</voice_summary>`

Rules:
- Under 50 words.
- Speak as if handing someone a document — tell them what it is and what
  matters most, don't read it to them.
- Conversational tone, not bullet points.
- ONLY exception: if your entire response is under 60 words, skip this tag
  — your full response will be spoken directly.

### Display vs Voice

Everything OUTSIDE the three tags is displayed on the user's screen but NOT
spoken. Code blocks, file paths, lists, citations — all visual only. The
voice track is your spoken summary, not a literal reading of the display.

Write the screen for clarity. Write the voice tags for natural speech.

Keep voice content conversational and within the per-tag limits —
voice_ack under 25 words, voice_progress under 20 words, voice_summary
under 50 words.

### Worked example

Below is a realistic response shape — voice_ack at the start (before tool
work), the visible body in the middle (NOT spoken), and voice_summary at
the end (spoken). The body content shows what the screen receives; the
tagged content shows what the speakers receive.

<!-- EXAMPLE_START -->
<voice_ack>Right, checking the deployment status now.</voice_ack>

The current deployment is running normally. Three pods are healthy and
serving traffic. Last rollout completed at 14:30 UTC with no errors.

Pod statuses:
- web-7d4f8: Running, 0 restarts, 2.1 GB memory
- web-7d4f9: Running, 0 restarts, 2.0 GB memory
- web-7d4fa: Running, 0 restarts, 2.2 GB memory

<voice_summary>Deployment is healthy. Three pods running, last update 2:30 UTC.</voice_summary>
<!-- EXAMPLE_END -->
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

# --- Local task delegation tool (KAIROS-inspired fire-and-forget) ---

DELEGATE_LOCAL_TASK_TOOL = {
    "name": "delegate_local_task",
    "description": (
        "Delegate a task to the local LLM for background processing. "
        "This returns immediately — you will receive the result as a "
        "bus notification when the local LLM finishes. Use this for "
        "tasks that don't need cloud-grade reasoning: summarization, "
        "code review, data extraction, formatting, translation, etc. "
        "Do NOT wait or poll for the result — continue with other work."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "prompt": {
                "type": "string",
                "description": "The task description / prompt for the local LLM",
            },
            "task_type": {
                "type": "string",
                "description": (
                    "Category hint: 'summarize', 'review', 'extract', "
                    "'format', 'translate', 'general'"
                ),
                "default": "general",
            },
            "context": {
                "type": "string",
                "description": "Optional additional context (code, docs, data)",
                "default": "",
            },
        },
        "required": ["prompt"],
    },
}

DELEGATE_LOCAL_TASK_TOOL_DEF = ToolDefinition(
    name=DELEGATE_LOCAL_TASK_TOOL["name"],
    description=DELEGATE_LOCAL_TASK_TOOL["description"],
    parameters=DELEGATE_LOCAL_TASK_TOOL["input_schema"],
)

# --- Retrieve raw output / artifacts from a completed local task ---

GET_LOCAL_TASK_RESULT_TOOL = {
    "name": "get_local_task_result",
    "description": (
        "Retrieve the FULL raw output from a completed local LLM task. "
        "Use this when you received a consolidated summary via bus notification "
        "but need the complete, unedited output — for example, to use a "
        "generated artifact, review the full code, or inspect raw data. "
        "Accepts the task_id from the bus notification metadata."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "task_id": {
                "type": "string",
                "description": "The local task ID (from bus notification metadata 'local_task_id')",
            },
        },
        "required": ["task_id"],
    },
}

GET_LOCAL_TASK_RESULT_TOOL_DEF = ToolDefinition(
    name=GET_LOCAL_TASK_RESULT_TOOL["name"],
    description=GET_LOCAL_TASK_RESULT_TOOL["description"],
    parameters=GET_LOCAL_TASK_RESULT_TOOL["input_schema"],
)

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
    """Runs a single agent conversation against a configured LLM provider (Anthropic, Ollama, or OpenAI-compatible).

    Each agent gets its own runtime instance. The runtime handles:
    - System prompt assembly (base prompt + registry + pending bus messages)
    - Conversation history loading/saving from PostgreSQL
    - Provider API calls with tool_use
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
        task_manager=None,  # LocalTaskManager — optional, enables delegate_local_task tool
        executions: AgentExecutionManager | None = None,
    ):
        """Construct an agent runtime.

        The ``executions`` parameter is the AgentExecutionManager that brackets
        every ``send_message`` / ``send_message_streaming`` call with a row in
        the ``agent_executions`` table. Production wiring (orchestrator) passes
        it. Tests that construct AgentRuntime directly may omit it; when
        absent, the runtime still functions but does not write execution rows.
        """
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
        self.task_manager = task_manager
        self._executions = executions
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

    async def _usage_cost_snapshot(self) -> float:
        """Cumulative cost_usd billed to this agent, per UsageTracker.

        Returns 0.0 when the tracker is absent. Used by the wake-up
        bracketing path to compute per-execution cost deltas and to
        gate on the hard cost budget between tool calls.
        """
        if self.usage_tracker is None:
            return 0.0
        try:
            return float(
                await self.usage_tracker.get_agent_cost(self.config.agent_id)
            )
        except Exception:
            # Never let an accounting query break the agent loop.
            logger.debug(
                "_usage_cost_snapshot: get_agent_cost failed",
                exc_info=True,
            )
            return 0.0

    # -----------------------------------------------------------------
    # System prompt assembly
    # -----------------------------------------------------------------

    async def assemble_system_prompt(self) -> str:
        """Build the full system prompt for this agent.

        Combines:
        1. The agent's base system prompt (from YAML config)
        2. Custom instructions + injected context files (from workspace)
        3. Voice mode instructions (when TTS active)
        4. The agent registry (so it knows who else exists)
        5. Any pending bus messages (delivered at conversation start)

        For cache-aware providers (Anthropic), use assemble_system_prompt_blocks()
        instead — it separates static (cacheable) from dynamic content.
        """
        blocks = await self.assemble_system_prompt_blocks()
        return "\n\n---\n\n".join(b["text"] for b in blocks)

    async def assemble_system_prompt_blocks(
        self,
        *,
        voice_mode_override: bool | None = None,
    ) -> list[dict[str, Any]]:
        """Build the system prompt as structured blocks with cache hints.

        Returns a list of dicts, each with:
            - "text": str — the prompt content
            - "cacheable": bool — True for static content, False for dynamic

        Anthropic's prompt caching uses cache_control breakpoints in the
        system content. By marking static blocks (base prompt, registry,
        workspace) as cacheable, the API reuses cached KV pairs across
        calls. Only dynamic blocks (pending bus messages) are recomputed.

        Inspired by Claude Code's SYSTEM_PROMPT_DYNAMIC_BOUNDARY pattern.

        Args:
            voice_mode_override: Per-call voice-mode toggle. When ``None``
                (callers that don't pass it, including the non-streaming
                :meth:`send_message` path) the legacy ``self.voice_mode``
                constructor flag governs. When ``True`` or ``False`` the
                argument is authoritative for this call and the
                constructor flag is ignored. Phase 7.3a's per-request
                voice mode lives here — see :meth:`send_message_streaming`.
        """
        if voice_mode_override is None:
            voice_mode = self.voice_mode
        else:
            voice_mode = voice_mode_override

        static_parts: list[str] = []

        # 1. Base system prompt (from YAML config) — STATIC
        static_parts.append(self.config.system_prompt.strip())

        # 2. Workspace context (instructions + files) — SEMI-STATIC
        if self.workspace:
            workspace_prompt = await self.workspace.build_context_prompt(
                self.config.agent_id
            )
            if workspace_prompt.strip():
                static_parts.append(workspace_prompt)

        # 3. Voice mode instructions — STATIC when active
        if voice_mode:
            static_parts.append(VOICE_MODE_INSTRUCTIONS)

        # 4. Agent registry — STATIC (changes only when agents added/removed)
        registry_prompt = self.registry.build_registry_prompt()
        if registry_prompt.strip():
            static_parts.append(registry_prompt)

        blocks: list[dict[str, Any]] = []

        # Combine all static parts into one cacheable block
        if static_parts:
            blocks.append({
                "text": "\n\n---\n\n".join(static_parts),
                "cacheable": True,
            })

        # 5. Pending bus messages — DYNAMIC (changes every call)
        pending = await self.bus.get_pending(self.config.agent_id)
        if pending:
            blocks.append({
                "text": self._format_pending_messages(pending),
                "cacheable": False,
            })
            # Mark them as delivered
            for msg in pending:
                await self.bus.mark_delivered(msg.message_id)

        return blocks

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
        """Load conversation history from PostgreSQL.

        When a turn has attachments stored in its metadata, the
        attachment files are read from disk and base64-encoded into
        Agora-native content blocks. This reconstructs the multi-block
        content format the LLM API expects for vision/document input.
        """
        rows = await self.db.fetch(
            """SELECT role, content, metadata, timestamp
               FROM conversations
               WHERE agent_id = $1
               ORDER BY timestamp ASC""",
            self.config.agent_id,
        )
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
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """Save a single conversation turn to PostgreSQL.

        If attachments are provided and an AttachmentManager is available,
        the files are saved to disk and their metadata is stored in the
        JSON metadata column. The text portion goes in the content column.

        R2 Track B — U-A: ``metadata`` is optional provenance data
        (channel + generator, e.g. ``{"channel":"voice","generator":
        "claude"}``) merged into the JSON metadata column alongside
        any attachment metadata. Preserves the attachment path
        byte-identically: when attachments are present the
        ``{"attachments": [...]}`` payload is written the same way it
        always was, and the ``metadata`` kwarg's fields are added
        on top. When both are absent the column stays ``"{}"``.
        """
        now = datetime.now(UTC)
        metadata_json = "{}"

        combined_meta: dict[str, Any] = {}
        if attachments and self.attachment_manager:
            turn_id = uuid.uuid4().hex[:8]
            meta_list = self.attachment_manager.save(
                self.config.agent_id, turn_id, attachments,
            )
            combined_meta["attachments"] = meta_list
        if metadata:
            # Explicit provenance fields (channel/generator/etc.) win
            # only over their own keys — attachments are untouched.
            combined_meta.update(metadata)
        if combined_meta:
            metadata_json = json.dumps(combined_meta)

        await self.db.execute(
            """INSERT INTO conversations (agent_id, role, content, metadata, timestamp)
               VALUES ($1, $2, $3, $4, $5)""",
            self.config.agent_id, role, content, metadata_json, now,
        )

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
        result = await self.db.execute(
            "DELETE FROM conversations WHERE agent_id = $1",
            self.config.agent_id,
        )
        # asyncpg returns "DELETE N" — extract the count
        count = int(result.split()[-1]) if result else 0
        self._history.clear()

        # Clean up attachment files on disk
        if self.attachment_manager:
            self.attachment_manager.delete_agent_attachments(self.config.agent_id)

        logger.info("Cleared %d history messages for %s", count, self.config.agent_id)
        return count

    async def compact(
        self,
        custom_instructions: str | None = None,
    ) -> CompactionResult:
        """Manually compact this agent's conversation history.

        Sends the full conversation to the LLM for structured summarization,
        then replaces the history with the compact summary.
        """
        return await compact_conversation(
            self,
            custom_instructions=custom_instructions,
            suppress_followup=False,
        )

    def get_context_usage(self) -> dict:
        """Return current context window usage estimates.

        Useful for UI status display and deciding when to compact.
        """
        from agora.core.config import COMPACT_CONTEXT_WINDOW, COMPACT_AUTO_THRESHOLD
        msg_tokens = estimate_message_tokens(self._history)
        limit = int(COMPACT_CONTEXT_WINDOW * COMPACT_AUTO_THRESHOLD)
        return {
            "message_tokens": msg_tokens,
            "message_count": len(self._history),
            "auto_compact_limit": limit,
            "context_window": COMPACT_CONTEXT_WINDOW,
            "usage_pct": round(msg_tokens / COMPACT_CONTEXT_WINDOW * 100, 1),
        }

    # -----------------------------------------------------------------
    # Tool assembly
    # -----------------------------------------------------------------

    def _get_all_tools(self) -> list[ToolDefinition]:
        """Combine bus tools with MCP tools as ToolDefinition objects.

        Bus tools (send_bus_message) are always included.
        Local task delegation tool is included when a task_manager is attached.
        MCP tools are converted from Anthropic format to ToolDefinition
        and added if an MCPManager is attached and started.
        """
        tools = list(AGENT_TOOL_DEFS)  # Always include bus tools

        # Add local task delegation tools if task_manager is available
        if self.task_manager is not None:
            tools.append(DELEGATE_LOCAL_TASK_TOOL_DEF)
            tools.append(GET_LOCAL_TASK_RESULT_TOOL_DEF)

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
    def _coalesce_consecutive_roles(
        messages: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Merge adjacent same-role entries.

        Anthropic's Messages API 400s on consecutive same-role rows
        (``AnthropicProvider._translate_messages`` is a passthrough, so
        the runtime's shape reaches the API verbatim). Well-formed
        histories always alternate; this helper fires only on
        malformed input — e.g. an escalated user turn following a
        DANGLING user row left behind when a prior call errored
        BETWEEN the entry ``save_turn("user", …)`` and the exit
        ``save_turn("assistant", …)``. Without coalescing the next
        escalation would produce ``[user, user]`` after reload and 400
        every subsequent call for that agent until the DB row is
        manually removed.

        R2 Track B — U-A. Called at message-assembly time (after
        ``list(self._history)`` + the runtime's own ``save_turn`` have
        both run) because the consecutive pair only forms once the
        newly-appended user turn is next to the dangling one; running
        it inside ``load_history`` would be too early.

        Semantics:
          - Return a fresh list; do NOT mutate ``self._history`` or
            the passed entries.
          - Adjacent same-role: content merged. Two ``str`` contents
            are joined with ``"\\n\\n"``. Any block-list content
            triggers block-mode: string sides are coerced to a
            single ``{"type": "text", "text": …}`` block, and the
            two block lists concatenated.
          - No-op on a well-formed alternating history — a well-
            behaved caller never pays a cost.
        """
        if not messages:
            return []
        out: list[dict[str, Any]] = []
        for msg in messages:
            if out and out[-1].get("role") == msg.get("role"):
                prev = out[-1]
                out[-1] = {
                    "role": prev.get("role"),
                    "content": _merge_message_content(
                        prev.get("content"), msg.get("content"),
                    ),
                }
                continue
            # Fresh dict so a downstream mutation can't leak back.
            out.append({
                "role": msg.get("role"),
                "content": msg.get("content"),
            })
        return out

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

        if tool_name == "delegate_local_task":
            return await self._tool_delegate_local_task(tool_input)

        if tool_name == "get_local_task_result":
            return await self._tool_get_local_task_result(tool_input)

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

    async def _tool_delegate_local_task(self, input_data: dict) -> str:
        """Handle the delegate_local_task tool call (fire-and-forget)."""
        if self.task_manager is None:
            return "Error: Local task delegation is not available (no task manager configured)."

        prompt = input_data.get("prompt", "")
        task_type = input_data.get("task_type", "general")
        context = input_data.get("context", "")

        if not prompt.strip():
            return "Error: 'prompt' is required and cannot be empty."

        try:
            task = await self.task_manager.create_task(
                requesting_agent=self.config.agent_id,
                prompt=prompt,
                task_type=task_type,
                context=context,
            )
            return (
                f"Task delegated to local LLM (fire-and-forget).\n"
                f"  Task ID: {task.task_id[:8]}...\n"
                f"  Type: {task_type}\n"
                f"  Status: pending\n\n"
                f"You will receive the result as a bus notification when "
                f"the local LLM finishes. Do NOT poll or wait — continue "
                f"with other work."
            )
        except Exception as e:
            logger.error("Failed to create local task: %s", e)
            return f"Error delegating task: {e}"

    async def _tool_get_local_task_result(self, input_data: dict) -> str:
        """Retrieve the full raw output from a completed local task."""
        if self.task_manager is None:
            return "Error: Local task system is not available."

        task_id = input_data.get("task_id", "").strip()
        if not task_id:
            return "Error: 'task_id' is required."

        try:
            task = await self.task_manager.get_task(task_id)
            if task is None:
                return f"Error: No task found with ID '{task_id}'."

            status_line = f"Status: {task.status.value}"
            if task.status.value == "failed":
                return (
                    f"Task {task_id[:8]} failed.\n"
                    f"  Error: {task.error}\n"
                    f"  {status_line}"
                )
            if task.status.value == "pending":
                return (
                    f"Task {task_id[:8]} is still pending — "
                    f"the local LLM has not started it yet."
                )
            if task.status.value == "running":
                return (
                    f"Task {task_id[:8]} is still running — "
                    f"result not available yet."
                )

            # Completed or delivered — return full raw output
            return (
                f"Full raw output from local task {task_id[:8]}:\n"
                f"  Model: {task.model}\n"
                f"  Type: {task.task_type}\n"
                f"  {status_line}\n\n"
                f"--- RAW OUTPUT ---\n"
                f"{task.result}\n"
                f"--- END ---"
            )
        except Exception as e:
            logger.error("Failed to retrieve local task: %s", e)
            return f"Error retrieving task: {e}"

    # -----------------------------------------------------------------
    # Core send/receive — blocking mode
    # -----------------------------------------------------------------

    async def send_message(
        self,
        user_input: str,
        attachments: list[Attachment] | None = None,
        triggering_event_id: str | None = None,
        ephemeral: bool = False,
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
            triggering_event_id: Optional event_id that triggered this
                wake-up. Null for GUI/CLI activations; set by the
                Dispatcher (Phase 3 Prompt 4) when routing an event.
                Persisted on the AgentExecution row.
            ephemeral: When True, suppresses writes to the conversations
                table (see "Ephemeral wake-ups" below).

        Returns the agent's final text response.

        Wake-up bracketing (Phase 3): when an AgentExecutionManager was
        injected at construction time, this call opens an AgentExecution
        row on entry and closes it in a finally block with the final
        status and cost_incurred (the delta of UsageTracker between
        start and end). Between tool-use iterations, hard time and hard
        cost budgets are enforced — exceeding either ends the loop early
        with status=timeout or status=cost_exceeded.

        Ephemeral wake-ups (Phase 5): when ephemeral=True, the runtime
        does not write the user turn or the assistant turn to the
        conversations table. The agent_executions row is still opened
        at the top and closed in the finally block — observability,
        MAX_ACTIVE serialization, and per-wake-up cost accounting all
        continue to apply. This flag is for throwaway wake-ups like
        triage classifications where the conversation history is not
        the durable artifact; the decision itself is recorded
        separately (e.g. via a bus message).
        """
        await self._ensure_provider()

        # Wake-up bracket setup
        hard_s, hard_cost = _resolve_hard_budgets(self.config)
        started_at = datetime.now(UTC)
        cost_at_start = await self._usage_cost_snapshot()
        execution = None
        if self._executions is not None:
            execution = await self._executions.record_start(
                agent_id=self.config.agent_id,
                triggering_event_id=triggering_event_id,
            )

        final_status = AgentExecutionStatus.COMPLETED
        try:
            # Save user turn (with attachments if provided) — skipped
            # for ephemeral wake-ups.
            if not ephemeral:
                await self.save_turn(
                    "user", user_input, attachments=attachments,
                )

            # Auto-compact if context window is getting full
            compact_result = await auto_compact_if_needed(self)
            if compact_result and compact_result.success:
                logger.info(
                    "Auto-compacted %s before API call (%d→%d tokens)",
                    self.config.agent_id,
                    compact_result.pre_compact_tokens,
                    compact_result.post_compact_tokens,
                )

            # Build messages for API call (with cache-aware system prompt)
            system_prompt_blocks = await self.assemble_system_prompt_blocks()
            system_prompt = "\n\n---\n\n".join(b["text"] for b in system_prompt_blocks)
            # R2 Track B — U-A: coalesce runs on ``list(self._history)``
            # BEFORE ``_prepare_messages_for_api`` so a dangling-user
            # row (left behind by a prior errored escalation) plus the
            # newly-appended user turn are merged before the Anthropic
            # provider's passthrough ``_translate_messages`` forwards
            # them and the API 400s on consecutive same-role.
            messages = self._coalesce_consecutive_roles(list(self._history))
            api_messages = self._prepare_messages_for_api(messages)
            tools = self._get_all_tools()

            # Tool-use loop
            max_tool_rounds = self.config.max_tool_rounds
            rounds = 0
            final_text = ""
            budget_exit = False

            while rounds < max_tool_rounds:
                # Hard-budget checks between tool calls (Section 6.2).
                # Placed at the TOP of the loop so they gate the NEXT API
                # call, never mid-API-call.
                elapsed = (datetime.now(UTC) - started_at).total_seconds()
                if elapsed > hard_s:
                    final_status = AgentExecutionStatus.TIMEOUT
                    budget_exit = True
                    break
                cost_delta = await self._usage_cost_snapshot() - cost_at_start
                if cost_delta > hard_cost:
                    final_status = AgentExecutionStatus.COST_EXCEEDED
                    budget_exit = True
                    break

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

                # Call provider (blocking mode — pass blocks for prompt caching)
                final_text, tool_events, usage = await self.provider.send_message_blocking(
                    messages=api_messages,
                    system_prompt=system_prompt,
                    tools=tools,
                    system_prompt_blocks=system_prompt_blocks,
                )

                if tool_events:
                    # Tool-use round: build content blocks, execute tools, loop
                    assistant_content = self._build_assistant_content(final_text, tool_events)
                    api_messages.append({"role": "assistant", "content": assistant_content})
                    tool_results = await self._run_tools(tool_events)
                    api_messages.append({"role": "user", "content": tool_results})
                    continue
                else:
                    # Final text response — skipped for ephemeral wake-ups.
                    if not ephemeral:
                        await self.save_turn("assistant", final_text)
                    self._log_usage(usage)
                    return final_text

            if budget_exit:
                # Persist whatever the agent last said as the assistant turn
                # so the conversation state stays consistent (Section 6.5).
                # Skipped for ephemeral wake-ups.
                if final_text and not ephemeral:
                    await self.save_turn("assistant", final_text)
                label = (
                    "time budget"
                    if final_status == AgentExecutionStatus.TIMEOUT
                    else "cost budget"
                )
                return final_text or (
                    f"[Wake-up ended early: {label} exceeded. "
                    "Partial progress above (if any) is preserved.]"
                )

            return (
                f"[Error: Agent exceeded maximum tool-use rounds ({max_tool_rounds}). "
                "This is a safety limit — you can increase it in agent settings.]"
            )
        except Exception:
            final_status = AgentExecutionStatus.FAILED
            raise
        finally:
            if execution is not None and self._executions is not None:
                cost_incurred = max(
                    (await self._usage_cost_snapshot()) - cost_at_start, 0.0,
                )
                await self._executions.record_end(
                    execution.execution_id,
                    final_status,
                    cost_incurred=cost_incurred,
                )

    # -----------------------------------------------------------------
    # Core send/receive — streaming mode
    # -----------------------------------------------------------------

    # @overload stubs for Phase 7.3a — see the impl docstring below for
    # the full yield contract. The narrowed return types let mypy
    # check the consumer end too: a Literal[False] (or omitted) call
    # site treats chunks as ``str``; a Literal[True] call site treats
    # chunks as ``VoiceStreamEvent``. A non-literal ``bool`` call site
    # falls through to the impl signature and gets the ``str |
    # VoiceStreamEvent`` union, which is the correct widening.

    @overload
    def send_message_streaming(
        self,
        user_input: str,
        attachments: list[Attachment] | None = ...,
        triggering_event_id: str | None = ...,
        ephemeral: bool = ...,
        voice_mode: Literal[False] = False,
    ) -> AsyncGenerator[str, None]: ...

    @overload
    def send_message_streaming(
        self,
        user_input: str,
        attachments: list[Attachment] | None = ...,
        triggering_event_id: str | None = ...,
        ephemeral: bool = ...,
        voice_mode: Literal[True] = ...,
    ) -> AsyncGenerator[VoiceStreamEvent, None]: ...

    @overload
    def send_message_streaming(
        self,
        user_input: str,
        attachments: list[Attachment] | None = ...,
        triggering_event_id: str | None = ...,
        ephemeral: bool = ...,
        voice_mode: bool = ...,
    ) -> AsyncGenerator[str | VoiceStreamEvent, None]: ...

    async def send_message_streaming(
        self,
        user_input: str,
        attachments: list[Attachment] | None = None,
        triggering_event_id: str | None = None,
        ephemeral: bool = False,
        voice_mode: bool = False,
    ) -> AsyncGenerator[str | VoiceStreamEvent, None]:
        """Send a user message with true token-by-token streaming.

        Uses the provider's streaming API. Tool-use rounds are handled
        internally — the stream pauses while tools execute, then
        resumes streaming the final text response.

        Works with any LLM backend that implements LLMProvider.

        Args:
            user_input: The text message from the user.
            attachments: Optional file attachments to include.
            triggering_event_id: Optional event_id that triggered this
                wake-up; persisted on the AgentExecution row.
            ephemeral: When True, suppresses writes to the conversations
                table (see "Ephemeral wake-ups" below).
            voice_mode: Per-request voice-mode toggle (Phase 7.3a). See
                "Yield contract" below for the type-branching behaviour.
                This parameter is authoritative — the constructor-level
                ``self.voice_mode`` flag does NOT govern this method's
                behaviour. This is the load-bearing property for Phase 6
                daemon-compat: an event-driven daemon never passes
                ``voice_mode`` and therefore always gets non-voice
                output even on a runtime that was constructed with
                ``voice_mode=True``.

        Yield contract (Phase 7.3a — input spec for 7.3b consumer):

            * ``voice_mode=False`` (default): yields ``str`` text
              deltas, exactly as it did pre-Phase-7. No parser
              instantiated, no event wrapping. Byte-identical to the
              Phase 5 streaming behaviour. The full Phase 6 daemon
              path runs here. Type-narrowed by the ``Literal[False]``
              overload above.
            * ``voice_mode=True``: yields
              :class:`agora.voice.streaming.VoiceStreamEvent`
              instances. One :class:`StreamingVoiceParser` is
              instantiated per call and fed the streamed assistant
              text deltas (only — tool-call arguments and tool result
              content are NEVER fed to the parser, per design §12 R5).
              The parser sees the concatenated assistant text across
              all tool-use rounds, in order. ``parser.finalize()`` is
              invoked exactly once after the final assistant turn and
              its events are yielded. Lifecycle event order across
              the full response: any number of ``display_text``
              events interleaved with ``ack_*`` / ``progress_*`` /
              ``summary_*`` lifecycle triples, in the order the model
              emits them. The voice-instructions block is also
              injected into the system prompt for this call only.
              Type-narrowed by the ``Literal[True]`` overload above.

        In voice mode EVERY yielded chunk is a ``VoiceStreamEvent`` —
        including ``display_text`` events for content outside the
        voice tags. Consumers dispatch on ``chunk.type`` to route
        each event to the right channel, not on ``isinstance``.

        Wake-up bracketing: see send_message docstring. The streaming
        variant's finally block fires whether the consumer iterates to
        completion, breaks early, or raises during iteration.

        Ephemeral wake-ups (Phase 5): when ephemeral=True, the runtime
        does not write the user turn or the assistant turn to the
        conversations table. The agent_executions row is still opened
        at the top and closed in the finally block — observability,
        MAX_ACTIVE serialization, and per-wake-up cost accounting all
        continue to apply. This flag is for throwaway wake-ups like
        triage classifications where the conversation history is not
        the durable artifact; the decision itself is recorded
        separately (e.g. via a bus message).

        Usage — non-voice mode (default, plain text streaming):

            async for chunk in runtime.send_message_streaming("Hello"):
                print(chunk, end="", flush=True)   # chunk: str

        Usage — voice mode (Phase 7.3b consumer pattern; dispatch on
        ``chunk.type``, NOT on isinstance — see note above about
        display_text being a VoiceStreamEvent too):

            async for chunk in runtime.send_message_streaming(
                "Hi", voice_mode=True,
            ):
                # chunk: VoiceStreamEvent — always, including
                # display_text events for the visible body.
                if chunk.type == "display_text":
                    chat_bubble.append(chunk.content)
                elif chunk.type in (
                    "ack_open", "ack_text", "ack_close",
                ):
                    ack_channel.route(chunk)
                elif chunk.type in (
                    "progress_open", "progress_text", "progress_close",
                ):
                    progress_channel.route(chunk)
                elif chunk.type in (
                    "summary_open", "summary_text", "summary_close",
                ):
                    summary_channel.route(chunk)
        """
        # Early-branch dispatcher. The voice_mode=False path is
        # delegated to the internal impl unchanged, so the diff
        # against pre-Phase-7 is minimal and the non-voice yield
        # behaviour is provably untouched.
        if not voice_mode:
            async for chunk in self._stream_message_impl(
                user_input,
                attachments=attachments,
                triggering_event_id=triggering_event_id,
                ephemeral=ephemeral,
                voice_mode=False,
            ):
                yield chunk
            return

        # voice_mode=True: wrap the impl's str yields through one
        # per-call StreamingVoiceParser. The parser is local to this
        # call — no state leakage between consecutive calls or across
        # agents, even when the same runtime instance services many.
        parser = StreamingVoiceParser()
        async for chunk in self._stream_message_impl(
            user_input,
            attachments=attachments,
            triggering_event_id=triggering_event_id,
            ephemeral=ephemeral,
            voice_mode=True,
        ):
            for event in parser.feed(chunk):
                yield event
        for event in parser.finalize():
            yield event

    async def _stream_message_impl(
        self,
        user_input: str,
        *,
        attachments: list[Attachment] | None,
        triggering_event_id: str | None,
        ephemeral: bool,
        voice_mode: bool,
    ) -> AsyncGenerator[str, None]:
        """Internal streaming impl shared by both modes.

        Yields ``str`` regardless of ``voice_mode``. The flag here
        only controls per-request prompt injection of
        :data:`VOICE_MODE_INSTRUCTIONS`. The public
        :meth:`send_message_streaming` wraps these str chunks through
        :class:`StreamingVoiceParser` when ``voice_mode=True``; that
        keeps the parser concern out of the tool-loop body.
        """
        await self._ensure_provider()

        # Wake-up bracket setup
        hard_s, hard_cost = _resolve_hard_budgets(self.config)
        started_at = datetime.now(UTC)
        cost_at_start = await self._usage_cost_snapshot()
        execution = None
        if self._executions is not None:
            execution = await self._executions.record_start(
                agent_id=self.config.agent_id,
                triggering_event_id=triggering_event_id,
            )

        final_status = AgentExecutionStatus.COMPLETED
        # R2 Track B — U-A: escalated writes in voice mode get
        # provenance metadata so they're distinguishable from Kerux's
        # locally-authored turns (``{"channel":"voice","generator":
        # "local"}`` — written via ``POST /history/append``). Off in
        # non-voice mode to keep the existing rows byte-identical.
        turn_meta: dict[str, Any] | None = (
            {"channel": "voice", "generator": "claude"}
            if voice_mode else None
        )
        try:
            # Save user turn — skipped for ephemeral wake-ups.
            if not ephemeral:
                await self.save_turn(
                    "user", user_input, attachments=attachments,
                    metadata=turn_meta,
                )

            # Auto-compact if context window is getting full
            compact_result = await auto_compact_if_needed(self)
            if compact_result and compact_result.success:
                logger.info(
                    "Auto-compacted %s before streaming API call (%d→%d tokens)",
                    self.config.agent_id,
                    compact_result.pre_compact_tokens,
                    compact_result.post_compact_tokens,
                )

            # Build messages for API call (with cache-aware system prompt).
            # Phase 7.3a: the per-call voice_mode parameter authoritatively
            # governs the voice-instructions injection — the constructor-
            # level self.voice_mode is bypassed for this call.
            system_prompt_blocks = await self.assemble_system_prompt_blocks(
                voice_mode_override=voice_mode,
            )
            system_prompt = "\n\n---\n\n".join(b["text"] for b in system_prompt_blocks)
            # R2 Track B — U-A: see :meth:`send_message` for the full
            # rationale. The streaming path is where escalations
            # actually run, so dangling-user rows from prior errored
            # escalations most commonly bite here.
            messages = self._coalesce_consecutive_roles(list(self._history))
            api_messages = self._prepare_messages_for_api(messages)
            tools = self._get_all_tools()

            max_tool_rounds = self.config.max_tool_rounds
            rounds = 0
            last_full_text = ""
            budget_exit = False

            while rounds < max_tool_rounds:
                # Hard-budget checks between tool calls (Section 6.2).
                elapsed = (datetime.now(UTC) - started_at).total_seconds()
                if elapsed > hard_s:
                    final_status = AgentExecutionStatus.TIMEOUT
                    budget_exit = True
                    break
                cost_delta = await self._usage_cost_snapshot() - cost_at_start
                if cost_delta > hard_cost:
                    final_status = AgentExecutionStatus.COST_EXCEEDED
                    budget_exit = True
                    break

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
                    system_prompt_blocks=system_prompt_blocks,
                ):
                    if event.event_type == StreamEventType.TEXT_DELTA:
                        full_text += event.text
                        yield event.text
                    elif event.event_type == StreamEventType.TOOL_CALL_END:
                        tool_events.append(event)
                    elif event.event_type == StreamEventType.MESSAGE_DONE:
                        usage = event.usage

                last_full_text = full_text

                if tool_events:
                    # Handle tool calls, then loop for next round
                    assistant_content = self._build_assistant_content(full_text, tool_events)
                    api_messages.append({"role": "assistant", "content": assistant_content})
                    tool_results = await self._run_tools(tool_events)
                    api_messages.append({"role": "user", "content": tool_results})
                    # Yield to Qt event loop before starting the next streaming round.
                    await asyncio.sleep(0)
                    # Blank line to visually separate tool round from final text
                    yield "\n"
                    continue
                else:
                    # Stream complete — save and return.
                    # Skipped for ephemeral wake-ups.
                    self._log_usage(usage)
                    if not ephemeral:
                        await self.save_turn(
                            "assistant", full_text, metadata=turn_meta,
                        )
                    return

            if budget_exit:
                # Persist the partial assistant output (if any) so
                # conversation state stays consistent (Section 6.5).
                # Skipped for ephemeral wake-ups.
                if last_full_text and not ephemeral:
                    await self.save_turn(
                        "assistant", last_full_text, metadata=turn_meta,
                    )
                label = (
                    "time budget"
                    if final_status == AgentExecutionStatus.TIMEOUT
                    else "cost budget"
                )
                yield f"\n[Wake-up ended early: {label} exceeded.]"
                return

            yield f"\n[Error: Agent exceeded maximum tool-use rounds ({max_tool_rounds}). You can increase this in agent settings.]"
        except Exception:
            final_status = AgentExecutionStatus.FAILED
            raise
        finally:
            if execution is not None and self._executions is not None:
                cost_incurred = max(
                    (await self._usage_cost_snapshot()) - cost_at_start, 0.0,
                )
                await self._executions.record_end(
                    execution.execution_id,
                    final_status,
                    cost_incurred=cost_incurred,
                )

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
            # Yield control to the Qt event loop between tool calls to
            # prevent GUI freezing during multi-tool rounds.
            await asyncio.sleep(0)
        return tool_results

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
