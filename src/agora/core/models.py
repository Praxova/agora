"""Core data models for Agora.

These Pydantic models define the shared vocabulary for the entire system.
Everything flows from these types: agent configs, bus messages, registry entries.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field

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
    model: str = "claude-sonnet-4-5-20250929"
    endpoint: str = ""
    api_key_env: str = ""
    max_tokens: int = 4096
    temperature: float = 0.7
    extra: dict[str, Any] = Field(default_factory=dict)


class MCPServerConfig(BaseModel):
    """Configuration for a single MCP server attached to an agent."""
    name: str
    command: str                          # e.g., "npx" or "python"
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    transport: str = "stdio"              # "stdio" or "sse"


class MCPRegistryEntry(BaseModel):
    """A reusable MCP server template in the central registry.

    Stores the canonical config for an MCP server. When assigned to an
    agent, args/env can be overridden per-agent while keeping a link
    back to the registry entry for bulk updates.
    """
    registry_id: str                      # Unique slug, e.g. "filesystem", "github"
    name: str                             # Display name
    description: str = ""                 # What this server does
    command: str                          # e.g. "npx", "python", "uvx"
    args: list[str] = Field(default_factory=list)   # Default args
    env: dict[str, str] = Field(default_factory=dict)  # Default env vars
    transport: str = "stdio"              # "stdio" or "sse"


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
    model: str = "claude-sonnet-4-5-20250929"
    max_tokens: int = 4096
    voice: str = "af_heart"               # Kokoro TTS voice ID for this agent
    max_tool_rounds: int = 30             # Max tool-use loop iterations per message
    runtime_type: str = "messages"        # "messages" (API), "code" (Agent SDK), or "hybrid" (local Ollama)
    working_directory: str = ""           # For code agents: project directory path
    venv_path: str = ""                   # For code agents: path to Python venv
    thinking_budget_tokens: int | None = None  # Enable extended thinking (min 1024, Opus/Sonnet 4+ only)
    mcp_servers: list[MCPServerConfig] = Field(default_factory=list)
    provider: ProviderConfigModel | None = None  # V2 provider config (optional for backward compat)

    def get_provider_config(self) -> "ProviderConfig":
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
