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

"""Core data models for Agora.

These Pydantic models define the shared vocabulary for the entire system.
Everything flows from these types: agent configs, bus messages, registry entries.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------

class MessageType(StrEnum):
    """The four static message types on the inter-agent bus.

    These are infrastructure — they never change as the system grows.
    New agents and capabilities are added without touching these.
    """
    QUERY = "query"
    RESPONSE = "response"
    ARTIFACT = "artifact"
    NOTIFICATION = "notification"


class DeliveryStatus(StrEnum):
    """Lifecycle of a bus message."""
    PENDING_APPROVAL = "pending_approval"  # Awaiting human review
    QUEUED = "queued"
    DELIVERED = "delivered"
    READ = "read"
    FAILED = "failed"
    REJECTED = "rejected"  # Human vetoed delivery


class ApprovalAction(StrEnum):
    """Actions the human can take on a pending message."""
    APPROVED = "approved"
    REJECTED = "rejected"
    EDITED = "edited"  # Approved with modifications


class AgentStatus(StrEnum):
    """Runtime status of an agent."""
    IDLE = "idle"
    ACTIVE = "active"
    BUSY = "busy"        # Processing a bus message
    ERROR = "error"
    OFFLINE = "offline"


# ---------------------------------------------------------------------------
# Agent Configuration
# ---------------------------------------------------------------------------

class ProviderConfigModel(BaseModel):
    """Provider configuration for an agent (Pydantic model for YAML parsing).

    This is the YAML-friendly version of ProviderConfig. It gets converted
    to the dataclass ProviderConfig from agora.providers.base when creating
    the actual provider instance.
    """
    type: str = "anthropic"
    model: str = "claude-sonnet-4-6"
    endpoint: str = ""
    api_key_env: str = ""
    max_tokens: int = 4096
    temperature: float = 0.7
    extra: dict[str, Any] = Field(default_factory=dict)


# MCP transport vocabulary: "stdio" (subprocess, the default), "http"
# (streamable-HTTP, what the GUI-hosted agora-ui server speaks), "sse"
# (legacy, wired for completeness). Deliberately short tokens — they
# appear in agent YAML.
MCP_TRANSPORTS: tuple[str, ...] = ("stdio", "http", "sse")


def _validate_mcp_transport(
    label: str, transport: str, command: str, url: str | None,
) -> None:
    """Shared transport/field validation for MCP server configs.

    stdio needs a command and forbids a url; http/sse need a url and
    forbid a command. Errors name the offending server so a bad YAML is
    diagnosable without a stack trace.
    """
    if transport not in MCP_TRANSPORTS:
        raise ValueError(
            f"MCP server {label!r}: transport must be one of "
            f"{', '.join(MCP_TRANSPORTS)}; got {transport!r}"
        )
    if transport == "stdio":
        if not command:
            raise ValueError(
                f"MCP server {label!r}: stdio transport requires a "
                f"non-empty 'command'"
            )
        if url:
            raise ValueError(
                f"MCP server {label!r}: stdio transport must not set 'url' "
                f"(got {url!r})"
            )
    else:  # http / sse
        if not url:
            raise ValueError(
                f"MCP server {label!r}: {transport} transport requires a "
                f"non-empty 'url'"
            )
        if command:
            raise ValueError(
                f"MCP server {label!r}: {transport} transport must not set "
                f"'command' (got {command!r})"
            )


class MCPServerConfig(BaseModel):
    """Configuration for a single MCP server attached to an agent."""
    name: str
    command: str = ""                     # stdio: "npx"/"python"; empty for http/sse
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    transport: str = "stdio"              # "stdio" | "http" | "sse"
    url: str | None = None                # http/sse endpoint; None for stdio

    @model_validator(mode="after")
    def _check_transport(self) -> MCPServerConfig:
        _validate_mcp_transport(self.name, self.transport, self.command, self.url)
        return self


class MCPRegistryEntry(BaseModel):
    """A reusable MCP server template in the central registry.

    Stores the canonical config for an MCP server. When assigned to an
    agent, args/env can be overridden per-agent while keeping a link
    back to the registry entry for bulk updates.
    """
    registry_id: str                      # Unique slug, e.g. "filesystem", "github"
    name: str                             # Display name
    description: str = ""                 # What this server does
    command: str = ""                     # stdio command; empty for http/sse
    args: list[str] = Field(default_factory=list)   # Default args
    env: dict[str, str] = Field(default_factory=dict)  # Default env vars
    transport: str = "stdio"              # "stdio" | "http" | "sse"
    url: str | None = None                # http/sse endpoint; None for stdio

    @model_validator(mode="after")
    def _check_transport(self) -> MCPRegistryEntry:
        _validate_mcp_transport(
            self.registry_id, self.transport, self.command, self.url,
        )
        return self


class ExecutionBudgets(BaseModel):
    """Per-agent execution budgets used by the runtime and dispatcher.

    Only the HARD budgets and the daily cost ceiling are enforced
    today (Phase 3). The design doc's soft-warning budget
    (wake_up_time_soft_seconds) is deliberately omitted here — soft
    warnings are deferred to a follow-on phase (Section 6.2 soft-
    warning path).

    Defaults match Section 4.5:
      - wake_up_time_hard_seconds: 600    (10 minutes)
      - wake_up_cost_usd: 1.00
      - daily_cost_usd: 20.00
    """
    wake_up_time_hard_seconds: int = 600
    wake_up_cost_usd: float = 1.00
    daily_cost_usd: float = 20.00


class NotificationRouting(BaseModel):
    """Per-agent urgency routing for Section 8 notifications.

    Only consumed by the notification subsystem; absent on an agent
    means "use defaults" — approval_urgency=normal,
    escalation_urgency=normal. Per Section 8.3, agents that post
    publicly (Marketing Manager, Virtual-CEO) should explicitly
    declare approval_urgency=immediate in their YAML.
    """
    approval_urgency: Literal["immediate", "normal"] = "normal"
    escalation_urgency: Literal["normal", "digest"] = "normal"


class VoiceConfig(BaseModel):
    """Per-agent voice configuration.

    Phase 7.7b — structured replacement for the legacy ``voice: str``
    field that used to live directly on :class:`AgentConfig`. See
    ``docs/phase7_voice_redesign.md`` §10 for the canonical spec.

    Fields:
      - ``mode``: gates whether the agent participates in voice mode.
        ``"enabled"`` is the default for migrated agents (the GUI's
        tri-state mic toggle decides per-session whether voice fires;
        the YAML field is forward-looking for "this agent never does
        voice ever" semantics, not yet enforced).
      - ``default_voice``: Kokoro voice for the Phase 5 PTT auto-read
        fallback. The legacy ``voice: <string>`` value migrated here.
      - ``unmute_voice``: Kyutai voice for the Phase 7 open-mic path.
        :func:`agora.ui.voice_client.default_voice_id` reads this
        per-agent value when a registry is available.
      - ``ack_required``: whether ``voice_ack`` is mandatory. Parser-
        side enforcement; not yet read by the runtime.
    """
    mode: Literal["enabled", "disabled"] = "enabled"
    default_voice: str = "af_heart"
    unmute_voice: str = "unmute-prod-website/default_voice.wav"
    ack_required: bool = True


class AgentConfig(BaseModel):
    """Full configuration for an agent.

    This is what gets loaded from YAML/JSON config files.
    The registry is built from a collection of these.
    """
    agent_id: str                         # Unique identifier, e.g., "engineering-manager"
    name: str                             # Human-friendly name
    description: str                      # What this agent owns and is responsible for
    capabilities: list[str]               # Topics/domains this agent handles
    can_provide_artifacts: list[str] = Field(default_factory=list)
    system_prompt: str                    # Base system prompt (registry gets injected at runtime)
    model: str = "claude-sonnet-4-6"
    max_tokens: int = 4096
    # Phase 7.7b: VoiceConfig sub-model (was `voice: str` for Phase 5
    # Kokoro). The §10-canonical four-field block; legacy string YAMLs
    # raise a clear Pydantic validation error pointing at the new shape.
    voice: VoiceConfig = Field(default_factory=VoiceConfig)
    max_tool_rounds: int = 30             # Max tool-use loop iterations per message
    runtime_type: str = "messages"        # "messages" (API), "code" (Agent SDK), or "hybrid" (local Ollama)
    working_directory: str = ""           # For code agents: project directory path
    venv_path: str = ""                   # For code agents: path to Python venv
    thinking_budget_tokens: int | None = None  # Enable extended thinking (min 1024, Opus/Sonnet 4+ only)
    execution_budgets: ExecutionBudgets | None = None  # Phase 3: per-wake-up + daily budgets
    triage_mode: str = "strict"    # "strict" | "permissive" per Section 7.7.
                                   # Only consumed by the dispatcher's triage
                                   # timeout fallback (Phase 5 Prompt 4) and
                                   # read from the tool-proxy agent's config.
                                   # Any other agent carrying this field has
                                   # no effect.
    notification: NotificationRouting | None = None  # Phase 6: per-agent
                                   # urgency routing. None means "use defaults"
                                   # — the notification subsystem calls
                                   # `agent.notification or NotificationRouting()`.
    mcp_servers: list[MCPServerConfig] = Field(default_factory=list)
    provider: ProviderConfigModel | None = None  # V2 provider config (optional for backward compat)

    def get_provider_config(self) -> ProviderConfig:
        """Convert agent config to a provider configuration.

        This method provides backward compatibility: agents without a
        provider block fall back to Anthropic with the legacy model/max_tokens
        fields.

        Returns:
            ProviderConfig instance ready for create_provider().

        Examples:
            >>> # Legacy config (no provider block)
            >>> agent = AgentConfig(
            ...     agent_id="test",
            ...     name="Test",
            ...     description="Test agent",
            ...     capabilities=["testing"],
            ...     system_prompt="Test",
            ...     model="claude-opus-4-6"
            ... )
            >>> config = agent.get_provider_config()
            >>> config.provider_type
            'anthropic'
            >>> config.model
            'claude-opus-4-6'

            >>> # New config with provider block
            >>> from agora.core.models import ProviderConfigModel
            >>> agent = AgentConfig(
            ...     agent_id="test",
            ...     name="Test",
            ...     description="Test agent",
            ...     capabilities=["testing"],
            ...     system_prompt="Test",
            ...     provider=ProviderConfigModel(
            ...         type="ollama",
            ...         model="llama3.1:8b",
            ...         endpoint="http://localhost:11434"
            ...     )
            ... )
            >>> config = agent.get_provider_config()
            >>> config.provider_type
            'ollama'
        """
        # Import here to avoid circular dependency
        from agora.providers.base import ProviderConfig

        if self.provider is not None:
            # New-style provider config
            return ProviderConfig(
                provider_type=self.provider.type,
                model=self.provider.model,
                endpoint=self.provider.endpoint,
                api_key_env=self.provider.api_key_env,
                max_tokens=self.provider.max_tokens,
                temperature=self.provider.temperature,
                extra={**self.provider.extra, "thinking_budget_tokens": self.thinking_budget_tokens},
            )
        else:
            # Legacy config — fall back to Anthropic with model/max_tokens fields
            return ProviderConfig(
                provider_type="anthropic",
                model=self.model,
                max_tokens=self.max_tokens,
                temperature=0.7,
                extra={"thinking_budget_tokens": self.thinking_budget_tokens},
            )


class ProjectConfig(BaseModel):
    """A project team — a named subset of agents from the catalog.

    Projects reference agents by agent_id. The same agent can appear
    in multiple projects (e.g., a shared Marketing Manager).
    """
    project_id: str                       # Unique slug, e.g., "agora-dev"
    name: str                             # Human-friendly name
    description: str = ""                 # What this project is about
    agent_ids: list[str] = Field(default_factory=list)  # Agent IDs from catalog


# ---------------------------------------------------------------------------
# Bus Messages
# ---------------------------------------------------------------------------

class BusMessage(BaseModel):
    """A message on the inter-agent message bus.

    Every message is self-contained — it doesn't assume conversational context,
    even during the async development phase. This is critical for the async→sync
    transition to be a config flag rather than an architecture change.
    """
    message_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    message_type: MessageType
    source_agent: str                     # agent_id of sender
    target_agent: str                     # agent_id of recipient
    subject: str                          # Brief description of what's being asked/sent
    content: str                          # The actual message body
    correlation_id: str | None = None     # Links response to original query
    metadata: dict[str, Any] = Field(default_factory=dict)
    status: DeliveryStatus = DeliveryStatus.QUEUED
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    delivered_at: datetime | None = None
    read_at: datetime | None = None


# ---------------------------------------------------------------------------
# Conversation
# ---------------------------------------------------------------------------

class ConversationMessage(BaseModel):
    """A single message in an agent's conversation history."""
    role: str                             # "user", "assistant", or "system"
    content: str
    timestamp: datetime = Field(default_factory=lambda: datetime.now(UTC))
    metadata: dict[str, Any] = Field(default_factory=dict)


# ---------------------------------------------------------------------------
# Approval Audit
# ---------------------------------------------------------------------------

class ApprovalAudit(BaseModel):
    """Record of a human approval/rejection decision on a bus message."""
    audit_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    message_id: str                       # The bus message that was reviewed
    action: ApprovalAction                # What the human decided
    original_content: str                 # Content before any edits
    edited_content: str | None = None     # Content after edit (if action == EDITED)
    reason: str = ""                      # Optional reason for rejection
    timestamp: datetime = Field(default_factory=lambda: datetime.now(UTC))



# ---------------------------------------------------------------------------
# Event Envelope (event-driven daemon architecture)
# ---------------------------------------------------------------------------

class EventSourceType(StrEnum):
    """Source type for event envelopes. Extend by adding values here and
    adding a corresponding source adapter."""
    EMAIL = "email"
    DISCORD = "discord"
    SERVICENOW = "servicenow"
    WEBHOOK = "webhook"
    SCHEDULE = "schedule"
    TEAMS = "teams"
    BUS = "bus"


class EventPriority(StrEnum):
    """Coarse priority hint for event dispatch ordering."""
    LOW = "low"
    NORMAL = "normal"
    HIGH = "high"


class EventProcessingStatus(StrEnum):
    """Lifecycle state of an event in the event_log table."""
    RECEIVED = "received"
    DISPATCHED = "dispatched"
    DISPATCHED_TO_TRIAGE = "dispatched_to_triage"
    PROCESSED = "processed"
    IGNORED = "ignored"
    FAILED = "failed"
    TRIAGE_TIMEOUT = "triage_timeout"


class AgentExecutionStatus(StrEnum):
    """Lifecycle state of a single agent wake-up in agent_executions."""
    ACTIVE = "active"
    COMPLETED = "completed"
    COMPLETED_WITH_HANDOFF = "completed_with_handoff"
    TIMEOUT = "timeout"
    COST_EXCEEDED = "cost_exceeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


class EventEnvelope(BaseModel):
    """Unified envelope produced by every source adapter.

    Source adapters translate heterogeneous inputs (email, Discord, webhooks,
    scheduled ticks, bus broadcasts) into this single shape so that the rest
    of the platform — dispatch, triage, execution — is source-agnostic.
    """

    event_id: str = Field(
        default_factory=lambda: str(uuid.uuid4()),
        description="Unique identifier, generated on ingestion.",
    )
    source_type: EventSourceType = Field(
        description="Which kind of source produced this event.",
    )
    source_instance: str = Field(
        description="Specific instance of the source (e.g. email address, channel ID).",
    )
    received_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        description="UTC timestamp of ingestion into Agora.",
    )
    origin_at: datetime | None = Field(
        default=None,
        description="UTC timestamp of when the event originated at the source, if known.",
    )
    thread_key: str | None = Field(
        default=None,
        description=(
            "Identifies the conversational thread this event belongs to. "
            "Same thread_key across events enables per-thread context continuity."
        ),
    )
    intended_agent: str | None = Field(
        default=None,
        description=(
            "Agent ID hint from the source. Strong hint, not an override. "
            "The dispatcher respects this unless the agent doesn't exist."
        ),
    )
    priority: EventPriority = Field(
        default=EventPriority.NORMAL,
        description="Coarse priority for dispatch ordering.",
    )
    payload: dict[str, Any] = Field(
        default_factory=dict,
        description="Source-specific data. Schema is source_type-dependent.",
    )
    metadata: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "Additional context: trace IDs, upstream correlation IDs, "
            "source_dedup_key, etc."
        ),
    )
    processing_status: EventProcessingStatus = Field(
        default=EventProcessingStatus.RECEIVED,
        description="Current lifecycle state.",
    )

    model_config = ConfigDict(use_enum_values=True)

    @property
    def source_dedup_key(self) -> str | None:
        """Stable source-derived dedup key, stored in metadata.
        Set by source adapters that support deduplication."""
        return self.metadata.get("source_dedup_key")


# ---------------------------------------------------------------------------
# Schedules (event-driven daemon architecture)
# ---------------------------------------------------------------------------

class Schedule(BaseModel):
    """A recurring schedule that fires EventEnvelopes into event_log.

    The cron_expression column stores either a standard 5-field cron
    expression or an interval spec like "every 15 minutes". Both formats
    are parsed by agora.core.schedule_expression.compute_next_fire().
    """
    schedule_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    name: str
    cron_expression: str
    source_type: EventSourceType
    source_instance: str = ""
    payload: dict[str, Any] = Field(default_factory=dict)
    enabled: bool = True
    last_fired_at: datetime | None = None
    next_fire_at: datetime
    owner_agent: str = ""
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    model_config = ConfigDict(use_enum_values=True)


# ---------------------------------------------------------------------------
# Dispatch rules (event-driven daemon architecture)
# ---------------------------------------------------------------------------

class DispatchRule(BaseModel):
    """A routing rule mapping (source_type, source_instance) → agent_id.

    Used by the Dispatcher to decide which agent handles a given event
    when the event's intended_agent hint does not resolve. See
    agora.core.dispatch_rules.route_event() for the full priority order.
    """
    rule_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    source_type: EventSourceType
    source_instance: str | None = None  # None = type-wide default
    agent_id: str
    priority: int = 100                 # lower number wins on tie
    active: bool = True
    notes: str = ""
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    model_config = ConfigDict(use_enum_values=True)


# ---------------------------------------------------------------------------
# Triage rules (event-driven daemon architecture, Phase 5)
# ---------------------------------------------------------------------------

class TriageRule(BaseModel):
    """A classification rule for the triage layer.

    Every event whose (source_type, source_instance) pair matches
    exactly, or whose source_type matches a NULL-source_instance rule,
    flows through the tool-proxy agent's triage role before reaching
    its target agent. See agora.core.triage_rules.TriageRuleManager.find_match()
    for resolution semantics.
    """
    rule_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    source_type: EventSourceType
    source_instance: str | None = None  # None = type-wide rule
    target_agent: str                   # where forwarded events land
    classification_prompt: str = ""
    forward_threshold: str = "moderate"
    active: bool = True
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    notes: str = ""

    model_config = ConfigDict(use_enum_values=True)


# ---------------------------------------------------------------------------
# Agent executions (event-driven daemon architecture)
# ---------------------------------------------------------------------------

class AgentExecution(BaseModel):
    """One agent wake-up tracked for concurrency, cost, and audit.

    The runtime writes this row at the start of send_message /
    send_message_streaming and updates it at the end with final status
    and cost_incurred. The dispatcher reads the count of rows where
    ended_at is null to enforce MAX_ACTIVE, and sums cost_incurred per
    agent per day to enforce the daily cost ceiling (Section 4.5).
    """
    execution_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    agent_id: str
    triggering_event_id: str | None = None   # null for GUI/CLI wakeups
    started_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    ended_at: datetime | None = None
    status: AgentExecutionStatus = AgentExecutionStatus.ACTIVE
    cost_incurred: float = 0.0
    metadata: dict[str, Any] = Field(default_factory=dict)

    model_config = ConfigDict(use_enum_values=True)


# ---------------------------------------------------------------------------
# Local Task Delegation (KAIROS-inspired event-driven pattern)
# ---------------------------------------------------------------------------

class LocalTaskStatus(StrEnum):
    """Lifecycle of a delegated local LLM task."""
    PENDING = "pending"          # Waiting for local LLM to pick up
    RUNNING = "running"          # Local LLM is processing
    COMPLETED = "completed"      # Result ready
    FAILED = "failed"            # Local LLM errored
    DELIVERED = "delivered"      # Result pushed to requesting agent via bus


class LocalTask(BaseModel):
    """A task delegated from a cloud LLM agent to the local LLM.

    The cloud agent fires-and-forgets via the delegate_local_task tool.
    The local LLM worker picks it up, processes it, writes the result,
    and fires PG NOTIFY. The TaskDaemon catches the notification and
    delivers the result as a bus message to the requesting agent.
    """
    task_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    requesting_agent: str             # agent_id that delegated the task
    task_type: str = "general"        # category hint for the local LLM
    prompt: str                       # the actual task description / prompt
    context: str = ""                 # optional additional context
    result: str = ""                  # filled by the local LLM on completion
    status: LocalTaskStatus = LocalTaskStatus.PENDING
    model: str = ""                   # which local model processed it
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    started_at: datetime | None = None
    completed_at: datetime | None = None
    error: str = ""                   # error message if failed
    metadata: dict[str, Any] = Field(default_factory=dict)
