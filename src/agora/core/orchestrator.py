"""Orchestrator — central coordinator for the Agora platform.

Manages agent runtime lifecycles and controls how inter-agent messages
are delivered. The delivery mode is a configuration flag:

- **Async mode** (default during development): Messages queue on the bus
  and are delivered when the user next interacts with the target agent.

- **Sync mode** (production): When an agent sends a bus message, the
  orchestrator immediately invokes the target agent with a one-shot
  API call, gets the response, publishes it back to the bus, and
  returns the response to the requesting agent — all within the same
  tool_use round-trip.

The orchestrator is the single point of control for the human (CEO).
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
from collections.abc import Callable
from typing import Any

import anthropic

from agora.core.bus import MessageBus
from agora.core.config import (
    DATA_DIR,
    SYNC_MAX_RETRIES,
    SYNC_RETRY_BASE_DELAY,
    SYNC_RETRY_MAX_DELAY,
    SYNC_TIMEOUT_SECONDS,
)
from agora.core.database import Database
from agora.core.models import BusMessage, DeliveryStatus, MessageType
from agora.core.registry import AgentRegistry
from agora.core.runtime import AgentRuntime
from agora.core.workspace import WorkspaceManager
from agora.core.attachments import AttachmentManager
from agora.mcp.manager import MCPManager

# Lazy imports to avoid hard dependencies
CodeAgentRuntime = None

try:
    from agora.core.usage import UsageTracker
except ImportError:
    UsageTracker = None  # type: ignore

logger = logging.getLogger(__name__)


class Orchestrator:
    """Central coordinator for agent lifecycles and message delivery.

    Usage:
        async with Database(DB_PATH) as db:
            registry = AgentRegistry(db)
            await registry.load_from_directory(AGENTS_CONFIG_DIR)
            bus = MessageBus(db)

            orch = Orchestrator(db, registry, bus, sync_mode=False)
            runtime = await orch.get_runtime("engineering-manager")
            response = await runtime.send_message("Hello!")
    """

    def __init__(
        self,
        db: Database,
        registry: AgentRegistry,
        bus: MessageBus,
        client: anthropic.Anthropic | None = None,
        sync_mode: bool = False,
        workspace: WorkspaceManager | None = None,
        sync_timeout: float | None = None,
        sync_max_retries: int | None = None,
    ):
        self.db = db
        self.registry = registry
        self.bus = bus
        self.client = client or anthropic.Anthropic()
        self.sync_mode = sync_mode
        self.workspace = workspace
        self.sync_timeout = sync_timeout if sync_timeout is not None else SYNC_TIMEOUT_SECONDS
        self.sync_max_retries = sync_max_retries if sync_max_retries is not None else SYNC_MAX_RETRIES
        self._runtimes: dict[str, AgentRuntime | Any] = {}  # Any = CodeAgentRuntime
        self._mcp_managers: dict[str, MCPManager] = {}

        # Attachment manager for file storage
        self.attachment_manager: AttachmentManager | None = (
            AttachmentManager(DATA_DIR)
        )

        # Usage tracking (cost dashboard)
        self.usage_tracker: UsageTracker | None = None
        if UsageTracker is not None:
            self.usage_tracker = UsageTracker(db)

        # Human-in-the-loop supervision (3.4)
        self._supervised_agents: set[str] = set()
        # Callback notifies the UI when a message needs approval.
        # Signature: (message: BusMessage) -> None
        self.on_approval_needed: Callable[[BusMessage], None] | None = None

    # -----------------------------------------------------------------
    # Runtime lifecycle
    # -----------------------------------------------------------------

    async def get_runtime(self, agent_id: str) -> AgentRuntime:
        """Get or create a runtime for an agent.

        In sync mode, runtimes are created with the on_bus_send callback
        wired to the orchestrator's sync delivery method.

        If the agent config includes MCP servers, an MCPManager is
        created, started, and attached to the runtime. MCP servers
        are stopped when the runtime is released.

        If the agent's runtime_type is "code", a CodeAgentRuntime is
        created instead, which uses the Claude Agent SDK.
        """
        if agent_id in self._runtimes:
            return self._runtimes[agent_id]

        config = self.registry.get(agent_id)
        if not config:
            raise ValueError(f"Unknown agent: {agent_id}")

        # --- Code agent (Claude Agent SDK) ---
        if config.runtime_type == "code":
            return await self._create_code_runtime(config)

        # --- Hybrid agent (local Ollama tool execution) ---
        if config.runtime_type == "hybrid":
            return await self._create_hybrid_runtime(config)

        # --- Standard agent (Messages API) ---
        # Start MCP servers if configured
        mcp_manager = None
        if config.mcp_servers:
            mcp_manager = MCPManager(
                agent_id=agent_id,
                servers=config.mcp_servers,
            )
            await mcp_manager.start()
            self._mcp_managers[agent_id] = mcp_manager

        callback = self._sync_deliver if self.sync_mode else None

        # Only pass Anthropic client for Anthropic agents (backward compat).
        # Non-Anthropic agents (Ollama, OpenAI-compatible) need to fall
        # through to create_provider() in the runtime constructor.
        agent_client = self.client if not config.provider or config.provider.type == "anthropic" else None

        runtime = AgentRuntime(
            agent_config=config,
            db=self.db,
            registry=self.registry,
            bus=self.bus,
            client=agent_client,
            on_bus_send=callback,
            on_supervision_check=self.check_supervision,
            mcp_manager=mcp_manager,
            workspace=self.workspace,
            usage_tracker=self.usage_tracker,
            attachment_manager=self.attachment_manager,
        )
        self._runtimes[agent_id] = runtime
        logger.info(
            "Created runtime for %s (sync_mode=%s, mcp_servers=%d)",
            agent_id,
            self.sync_mode,
            len(config.mcp_servers),
        )
        return runtime

    async def _create_code_runtime(self, config) -> Any:
        """Create a CodeAgentRuntime for a code-type agent."""
        global CodeAgentRuntime
        if CodeAgentRuntime is None:
            try:
                from agora.code.runtime import CodeAgentRuntime as _CRT
                CodeAgentRuntime = _CRT
            except ImportError as e:
                raise RuntimeError(
                    f"Agent '{config.agent_id}' is configured as runtime_type='code' "
                    f"but claude-agent-sdk is not installed: {e}"
                ) from e

        cwd = config.working_directory or "."
        venv = config.venv_path or None

        # Convert Agora MCPServerConfig list to SDK dict format:
        # {"name": {"command": "...", "args": [...], "env": {...}}}
        sdk_mcp_servers: dict[str, dict] = {}
        for mcp in config.mcp_servers:
            entry: dict = {"command": mcp.command}
            if mcp.args:
                entry["args"] = mcp.args
            if mcp.env:
                entry["env"] = mcp.env
            sdk_mcp_servers[mcp.name] = entry

        runtime = CodeAgentRuntime(
            agent_id=config.agent_id,
            cwd=cwd,
            system_prompt=config.system_prompt,
            mcp_servers=sdk_mcp_servers if sdk_mcp_servers else None,
            venv_path=venv,
            usage_tracker=self.usage_tracker,
        )
        await runtime.start()
        self._runtimes[config.agent_id] = runtime
        logger.info(
            "Created CodeAgentRuntime for %s (cwd=%s)",
            config.agent_id, cwd,
        )
        return runtime

    async def _create_hybrid_runtime(self, config) -> Any:
        """Create a hybrid runtime for local tool execution.

        Hybrid agents use a LocalToolAgent backed by Ollama for executing
        MCP tool tasks locally, avoiding cloud GPU consumption for I/O-bound
        tool operations.
        """
        # Lazy imports to avoid hard dependency on hybrid module
        from agora.hybrid.local_agent import LocalToolAgent
        from agora.providers.ollama_provider import OllamaProvider
        from agora.providers.base import ProviderConfig
        from agora.core.config import (
            HYBRID_OLLAMA_MODEL, HYBRID_OLLAMA_ENDPOINT,
            HYBRID_COMPRESSION_TOKEN_BUDGET,
        )

        # Use agent's provider config if specified, else fall back to defaults
        if config.provider and config.provider.type == "ollama":
            pconfig = config.get_provider_config()
        else:
            pconfig = ProviderConfig(
                provider_type="ollama",
                model=HYBRID_OLLAMA_MODEL,
                endpoint=HYBRID_OLLAMA_ENDPOINT,
                max_tokens=config.max_tokens,
                temperature=0.1,
            )

        provider = OllamaProvider(pconfig)
        await provider.connect()

        # Start MCP servers
        mcp_manager = None
        if config.mcp_servers:
            mcp_manager = MCPManager(
                agent_id=config.agent_id,
                servers=config.mcp_servers,
            )
            await mcp_manager.start()
            self._mcp_managers[config.agent_id] = mcp_manager

        agent = LocalToolAgent(
            provider=provider,
            mcp_manager=mcp_manager,
            max_tool_rounds=config.max_tool_rounds,
        )

        self._runtimes[config.agent_id] = agent
        logger.info(
            "Created hybrid runtime for %s (model=%s, mcp_servers=%d)",
            config.agent_id, pconfig.model,
            len(config.mcp_servers),
        )
        return agent

    def get_active_agents(self) -> list[str]:
        """Return IDs of agents with active runtimes."""
        return list(self._runtimes.keys())

    async def release_runtime(self, agent_id: str) -> None:
        """Release a runtime and stop its MCP servers."""
        runtime = self._runtimes.pop(agent_id, None)
        if runtime is None:
            return

        # Stop MCP servers
        mcp = self._mcp_managers.pop(agent_id, None)
        if mcp:
            try:
                await mcp.stop()
            except Exception:
                logger.exception("Error stopping MCP manager for %s", agent_id)

        # Handle different runtime types
        config = self.registry.get(agent_id)
        if config and config.runtime_type == "code":
            if hasattr(runtime, "stop"):
                try:
                    await runtime.stop()
                except Exception:
                    logger.exception("Error stopping code agent runtime")
        elif config and config.runtime_type == "hybrid":
            # Disconnect the Ollama provider
            if hasattr(runtime, "provider") and runtime.provider:
                try:
                    await runtime.provider.disconnect()
                except Exception:
                    logger.exception("Error disconnecting hybrid provider")

        logger.info("Released runtime for %s", agent_id)

    async def release_all(self) -> None:
        """Release all active runtimes and stop all MCP servers."""
        for mgr in self._mcp_managers.values():
            try:
                await mgr.stop()
            except Exception:
                logger.exception("Error stopping MCP manager")
        self._mcp_managers.clear()
        # Stop code agent runtimes
        for runtime in self._runtimes.values():
            if hasattr(runtime, "stop"):
                try:
                    await runtime.stop()
                except Exception:
                    logger.exception("Error stopping code agent runtime")
        count = len(self._runtimes)
        self._runtimes.clear()
        logger.info("Released %d runtime(s)", count)

    # -----------------------------------------------------------------
    # Sync delivery — the production mode
    # -----------------------------------------------------------------

    async def _sync_deliver(self, message: BusMessage) -> str | None:
        """Synchronously invoke the target agent and return its response.

        This is the callback wired into agent runtimes when sync_mode
        is enabled. When an agent calls send_bus_message:

        1. The message is already published to the bus (by the runtime)
        2. This method creates a runtime for the target agent
        3. Sends the bus message content as a user message
        4. Gets the target's response (with timeout + retry)
        5. Publishes the response back on the bus (linked by correlation_id)
        6. Returns the response text so the original agent sees it

        Resilience (Phase 4):
        - Timeout: configurable per-call, defaults to SYNC_TIMEOUT_SECONDS
        - Retry: exponential backoff with jitter, up to SYNC_MAX_RETRIES
        - Fallback: on final failure, message stays QUEUED for async pickup
        """
        target_id = message.target_agent

        logger.info(
            "Sync delivering %s from %s → %s: %s",
            message.message_type.value,
            message.source_agent,
            target_id,
            message.subject,
        )

        # Check if target is a code agent — they can't process bus
        # messages via sync delivery (no Messages API, uses Claude SDK).
        # Leave the message as QUEUED for async pickup when user opens chat.
        target_config = self.registry.get(target_id)
        if target_config and target_config.runtime_type == "code":
            logger.info(
                "Target %s is a code agent — message stays queued for async delivery",
                target_id,
            )
            return "[Message queued — target is a code agent. It will be delivered when the user opens their chat.]"

        # Get or create a full runtime for the target (starts MCP if needed)
        try:
            oneshot = await self.get_runtime(target_id)
        except ValueError:
            logger.error("Sync delivery failed: unknown agent %s", target_id)
            return None
        # Disable sync callback to prevent infinite recursion
        saved_callback = oneshot.on_bus_send
        oneshot.on_bus_send = None

        # Format the bus message as a user prompt for the target agent
        prompt = (
            f"[Inter-agent message from {message.source_agent}]\n"
            f"Type: {message.message_type.value}\n"
            f"Subject: {message.subject}\n"
            f"Message ID: {message.message_id}\n\n"
            f"{message.content}\n\n"
            f"Please respond to this message. Your response will be delivered "
            f"back to {message.source_agent} via the message bus."
        )

        try:
            response_text = await self._invoke_with_retry(
                oneshot, prompt, message,
                timeout=self.sync_timeout,
                max_retries=self.sync_max_retries,
            )

            if response_text is None:
                # All retries exhausted — fall back to async
                return await self._fallback_to_async(message)

            # Publish the response back on the bus
            response_msg = BusMessage(
                message_type=MessageType.RESPONSE,
                source_agent=target_id,
                target_agent=message.source_agent,
                subject=f"Re: {message.subject}",
                content=response_text,
                correlation_id=message.message_id,
            )
            await self.bus.publish(response_msg)

            # Mark the original message as read (target processed it)
            await self.bus.mark_delivered(message.message_id)
            await self.bus.mark_read(message.message_id)

            logger.info(
                "Sync response from %s → %s (%d chars)",
                target_id, message.source_agent, len(response_text),
            )
            return response_text

        finally:
            oneshot.on_bus_send = saved_callback

    async def _invoke_with_retry(
        self,
        runtime: AgentRuntime,
        prompt: str,
        message: BusMessage,
        timeout: float | None = None,
        max_retries: int | None = None,
    ) -> str | None:
        """Invoke an agent with timeout + exponential backoff retry.

        Returns the response text on success, or None if all attempts
        failed (caller should fall back to async).

        Uses streaming internally so long responses don't hit the
        Anthropic API's own timeout limits. The streamed chunks are
        collected into a single string for the bus response.
        """
        _timeout = timeout if timeout is not None else SYNC_TIMEOUT_SECONDS
        _max_retries = max_retries if max_retries is not None else SYNC_MAX_RETRIES
        agent_id = runtime.config.agent_id

        last_error: Exception | None = None

        for attempt in range(_max_retries + 1):
            if attempt > 0:
                delay = self._backoff_delay(attempt)
                logger.warning(
                    "Sync delivery retry %d/%d for %s → %s "
                    "(delay=%.1fs, last_error=%s)",
                    attempt, _max_retries,
                    message.source_agent, agent_id,
                    delay, last_error,
                )
                await asyncio.sleep(delay)

            try:
                response_text = await asyncio.wait_for(
                    self._collect_streaming_response(runtime, prompt),
                    timeout=_timeout,
                )
                return response_text

            except asyncio.TimeoutError:
                last_error = TimeoutError(
                    f"Sync delivery to {agent_id} timed out "
                    f"after {_timeout}s (attempt {attempt + 1})"
                )
                logger.warning(str(last_error))

            except anthropic.APIStatusError as e:
                # Retry on 429 (rate limit) and 5xx (server errors)
                if e.status_code in (429, 500, 502, 503, 529):
                    last_error = e
                    logger.warning(
                        "Retryable API error for %s (status=%d): %s",
                        agent_id, e.status_code, e,
                    )
                else:
                    # Non-retryable API error — fail immediately
                    logger.error(
                        "Non-retryable API error for %s (status=%d): %s",
                        agent_id, e.status_code, e,
                    )
                    return None

            except anthropic.APIConnectionError as e:
                last_error = e
                logger.warning(
                    "Connection error for %s: %s", agent_id, e,
                )

            except Exception as e:
                # Unknown error — don't retry
                logger.error(
                    "Unexpected error in sync delivery to %s: %s",
                    agent_id, e,
                )
                return None

        # All retries exhausted
        logger.error(
            "Sync delivery to %s failed after %d attempts: %s",
            agent_id, _max_retries + 1, last_error,
        )
        return None

    async def _collect_streaming_response(
        self, runtime: AgentRuntime, prompt: str
    ) -> str:
        """Use the streaming API to collect a full response.

        Streaming is used internally so the Anthropic API sends
        incremental chunks — avoiding hard server-side timeouts on
        long responses. The chunks are collected into a single string.
        """
        chunks: list[str] = []
        async for chunk in runtime.send_message_streaming(prompt):
            chunks.append(chunk)
        return "".join(chunks)

    @staticmethod
    def _backoff_delay(attempt: int) -> float:
        """Calculate exponential backoff delay with jitter.

        delay = base * 2^(attempt-1) + random jitter, capped at max.
        """
        delay = SYNC_RETRY_BASE_DELAY * (2 ** (attempt - 1))
        delay = min(delay, SYNC_RETRY_MAX_DELAY)
        # Add ±25% jitter to avoid thundering herd
        jitter = delay * 0.25 * (2 * random.random() - 1)
        return max(0.1, delay + jitter)

    async def _fallback_to_async(self, message: BusMessage) -> str | None:
        """Fall back to async delivery after sync failure.

        The message is already on the bus as QUEUED (published by the
        runtime before _sync_deliver was called). We update its metadata
        to record the sync failure so the user/logs know it will be
        delivered asynchronously when the target agent is next active.

        Returns None to indicate no immediate response is available.
        """
        logger.warning(
            "Falling back to async delivery for message %s → %s: %s",
            message.source_agent, message.target_agent, message.subject,
        )
        # Update metadata on the existing bus row — do NOT re-publish
        metadata = dict(message.metadata)
        metadata["sync_fallback"] = True
        metadata["sync_failure_reason"] = "timeout_or_error"
        await self.bus.db.execute(
                "UPDATE bus_messages SET metadata = $1 WHERE message_id = $2",
                json.dumps(metadata), message.message_id,
            )
        message.metadata = metadata

        return None

    # -----------------------------------------------------------------
    # Async queue processing
    # -----------------------------------------------------------------

    async def process_pending(self, agent_id: str) -> list[dict[str, str]]:
        """Process all pending messages for an agent.

        In async mode, this is called when the user opens a chat session.
        Pending messages are injected into the agent's system prompt
        automatically by the runtime. This method provides a way to
        trigger processing explicitly and returns the results.

        Returns a list of {message_id, subject, response} dicts.
        """
        pending = await self.bus.get_pending(agent_id)
        if not pending:
            return []

        runtime = await self.get_runtime(agent_id)
        results = []

        for msg in pending:
            prompt = (
                f"[Incoming bus message from {msg.source_agent}]\n"
                f"Type: {msg.message_type.value}\n"
                f"Subject: {msg.subject}\n\n"
                f"{msg.content}"
            )

            try:
                response_text = await runtime.send_message(prompt)
                await self.bus.mark_delivered(msg.message_id)
                await self.bus.mark_read(msg.message_id)

                # If it was a query, publish a response
                if msg.message_type == MessageType.QUERY:
                    response_msg = BusMessage(
                        message_type=MessageType.RESPONSE,
                        source_agent=agent_id,
                        target_agent=msg.source_agent,
                        subject=f"Re: {msg.subject}",
                        content=response_text,
                        correlation_id=msg.message_id,
                    )
                    await self.bus.publish(response_msg)

                results.append({
                    "message_id": msg.message_id,
                    "subject": msg.subject,
                    "response": response_text,
                })
            except Exception as e:
                logger.error(
                    "Failed to process message %s for %s: %s",
                    msg.message_id, agent_id, e,
                )

        return results

    async def process_all_pending(self) -> dict[str, int]:
        """Process pending messages for all registered agents.

        Returns a dict of {agent_id: messages_processed}.
        Useful for batch processing in async mode.
        """
        results = {}
        for agent in self.registry.list_agents():
            processed = await self.process_pending(agent.agent_id)
            if processed:
                results[agent.agent_id] = len(processed)
        return results

    # -----------------------------------------------------------------
    # Mode switching
    # -----------------------------------------------------------------

    def set_sync_mode(self, enabled: bool) -> None:
        """Switch between sync and async delivery modes.

        This updates the callback on all active runtimes. Existing
        runtimes are updated in place — no need to recreate them.
        """
        self.sync_mode = enabled
        callback = self._sync_deliver if enabled else None

        for runtime in self._runtimes.values():
            runtime.on_bus_send = callback

        logger.info("Delivery mode: %s", "sync" if enabled else "async")

    # -----------------------------------------------------------------
    # Human-in-the-loop supervision (3.4)
    # -----------------------------------------------------------------

    def set_supervised(self, agent_id: str, supervised: bool) -> None:
        """Enable or disable supervision for an agent.

        When supervised, the agent's outgoing bus messages are held
        with PENDING_APPROVAL status until the human approves them.
        """
        if supervised:
            self._supervised_agents.add(agent_id)
        else:
            self._supervised_agents.discard(agent_id)
        logger.info(
            "Agent %s supervision: %s",
            agent_id, "ON" if supervised else "OFF",
        )

    def is_supervised(self, agent_id: str) -> bool:
        """Check if an agent is under human supervision."""
        return agent_id in self._supervised_agents

    def get_supervised_agents(self) -> set[str]:
        """Return the set of supervised agent IDs."""
        return set(self._supervised_agents)

    def set_all_supervised(self, supervised: bool) -> None:
        """Enable or disable supervision for all registered agents."""
        if supervised:
            for agent in self.registry.list_agents():
                self._supervised_agents.add(agent.agent_id)
        else:
            self._supervised_agents.clear()
        logger.info(
            "Global supervision: %s (%d agents)",
            "ON" if supervised else "OFF",
            len(self._supervised_agents),
        )

    async def check_supervision(self, message: BusMessage) -> bool:
        """Check if a message needs human approval.

        Called by the runtime before publishing. If the source agent
        is supervised:
        1. Publishes with PENDING_APPROVAL status
        2. Notifies UI via on_approval_needed callback
        3. Returns True (message was intercepted)

        If not supervised, returns False (proceed normally).
        """
        if message.source_agent not in self._supervised_agents:
            return False

        # Intercept: publish as pending_approval
        message.status = DeliveryStatus.PENDING_APPROVAL
        await self.bus.publish(message)

        logger.info(
            "Intercepted message from supervised agent %s → %s: %s",
            message.source_agent, message.target_agent, message.subject,
        )

        # Notify UI
        if self.on_approval_needed:
            try:
                self.on_approval_needed(message)
            except Exception:
                logger.exception("on_approval_needed callback error")

        return True

    async def deliver_approved_message(self, message: BusMessage) -> str | None:
        """Deliver a message that has been approved by the human.

        This handles the sync delivery for approved messages.
        Called after bus.approve_message() or bus.edit_and_approve_message()
        transitions the message to QUEUED.
        """
        if self.sync_mode:
            return await self._sync_deliver(message)
        else:
            # In async mode, message is already QUEUED — will be
            # picked up when user next interacts with the target.
            logger.info(
                "Approved message %s queued for async delivery → %s",
                message.message_id, message.target_agent,
            )
            return None

    # -----------------------------------------------------------------
    # Status
    # -----------------------------------------------------------------

    async def get_status(self) -> dict[str, Any]:
        """Get orchestrator status for the CLI status command."""
        bus_stats = await self.bus.get_stats()

        mcp_info = {}
        for agent_id, mgr in self._mcp_managers.items():
            status = mgr.get_status()
            mcp_info[agent_id] = {
                "servers": status["connected_servers"],
                "tools": status["total_tools"],
            }

        return {
            "sync_mode": self.sync_mode,
            "active_runtimes": list(self._runtimes.keys()),
            "registered_agents": [a.agent_id for a in self.registry.list_agents()],
            "supervised_agents": list(self._supervised_agents),
            "bus_stats": bus_stats,
            "mcp": mcp_info,
        }
