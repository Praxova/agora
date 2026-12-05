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

"""Code Agent Runtime — wraps Claude Agent SDK for code-capable agents.

Instead of calling the Anthropic Messages API directly, this runtime
uses the Claude Agent SDK (ClaudeSDKClient) which provides:
- Built-in tools: Read, Write, Edit, Bash, Glob, Grep
- Working directory awareness (sees your project files)
- Session continuity across multiple queries
- Same agent loop that powers Claude Code / VS Code extension

The agent works on files in the specified working directory. VS Code
(or any editor) sees changes in real-time because the SDK operates
directly on the filesystem.

Note: The Agent SDK spawns the Claude Code CLI as a subprocess and
uses anyio for async. Under QtAsyncio, subprocess operations may fail
(same issue as MCP servers), so we run the SDK in a background thread
with its own SelectorEventLoop.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import AsyncGenerator, Callable
from typing import Any

logger = logging.getLogger(__name__)

# Sentinel to signal end of stream
_STREAM_END = object()
_STREAM_ERROR = object()


# Default tools that make Claude Code useful for development
DEFAULT_CODE_TOOLS = [
    "Read", "Write", "Edit", "Bash", "Glob", "Grep",
    "WebSearch", "WebFetch",
]


class CodeAgentRuntime:
    """Runtime for code-capable agents using the Claude Agent SDK.

    Provides the same interface as AgentRuntime (send_message_streaming,
    on_tool_call callback) but backed by the Agent SDK instead of the
    raw Messages API.

    The SDK runs in a dedicated background thread with a
    SelectorEventLoop to avoid QtAsyncio subprocess issues.
    """

    def __init__(
        self,
        agent_id: str,
        cwd: str,
        allowed_tools: list[str] | None = None,
        mcp_servers: dict[str, Any] | None = None,
        system_prompt: str | None = None,
        permission_mode: str = "bypassPermissions",
        venv_path: str | None = None,
        usage_tracker: Any | None = None,
    ):
        self.agent_id = agent_id
        self.cwd = cwd
        self.allowed_tools = allowed_tools or list(DEFAULT_CODE_TOOLS)
        self.mcp_servers = mcp_servers or {}
        self.system_prompt = system_prompt
        self.permission_mode = permission_mode
        self.venv_path = venv_path
        self.usage_tracker = usage_tracker

        # Callback for UI tool-use indicators
        self.on_tool_call: Callable[[str, dict], None] | None = None

        # ADD THESE TWO LINES — compatibility with AgentRuntime interface
        # Used by Orchestrator._sync_deliver() and set_sync_mode()
        self.on_bus_send: Callable | None = None
        self.on_supervision_check: Callable | None = None

        # Compatibility with AgentRuntime — ChatWidget reads this
        self._history: list[dict[str, Any]] = []
        # Store the config-like object for ChatWidget compatibility
        self.config = type("Config", (), {
            "agent_id": agent_id,
            "name": agent_id,
            "voice": "af_heart",
            "model": "claude-sonnet-4-6",
            "max_tokens": 16384,
            "mcp_servers": [],
            "capabilities": [],
            "can_provide_artifacts": [],
            "description": "",
            "system_prompt": system_prompt or "",
        })()

        # Background thread + event loop for the SDK
        self._bg_loop: asyncio.AbstractEventLoop | None = None
        self._bg_thread: threading.Thread | None = None
        self._client: Any = None  # ClaudeSDKClient instance
        self._started = False

    # -----------------------------------------------------------------
    # Lifecycle
    # -----------------------------------------------------------------

    async def start(self) -> None:
        """Start the background event loop and connect the SDK client."""
        if self._started:
            return

        # Create a background thread with SelectorEventLoop
        ready = threading.Event()

        def _run_bg_loop():
            # Force SelectorEventLoop (Qt's policy breaks subprocesses)
            asyncio.set_event_loop_policy(asyncio.DefaultEventLoopPolicy())
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._bg_loop = loop
            ready.set()
            loop.run_forever()

        self._bg_thread = threading.Thread(
            target=_run_bg_loop,
            name=f"code-agent-{self.agent_id}",
            daemon=True,
        )
        self._bg_thread.start()
        ready.wait(timeout=5.0)

        # Connect the SDK client on the background loop
        await self._run_on_bg(self._connect_client)
        self._started = True
        logger.info(
            "CodeAgentRuntime started for '%s' in %s",
            self.agent_id, self.cwd,
        )

    async def stop(self) -> None:
        """Disconnect the client and stop the background loop."""
        if not self._started:
            return
        try:
            await self._run_on_bg(self._disconnect_client)
        except Exception as e:
            logger.warning("Error disconnecting code agent client: %s", e)
        if self._bg_loop:
            self._bg_loop.call_soon_threadsafe(self._bg_loop.stop)
        if self._bg_thread:
            self._bg_thread.join(timeout=5.0)
        self._started = False
        logger.info("CodeAgentRuntime stopped for '%s'", self.agent_id)

    # -----------------------------------------------------------------
    # Background loop helpers
    # -----------------------------------------------------------------

    async def _run_on_bg(self, coro_func, *args) -> Any:
        """Schedule an async function on the background loop and await it."""
        if not self._bg_loop:
            raise RuntimeError("Background loop not started")
        future = asyncio.run_coroutine_threadsafe(
            coro_func(*args), self._bg_loop,
        )
        # Await from the calling (Qt) thread without blocking it
        return await asyncio.wrap_future(future)

    # -----------------------------------------------------------------
    # SDK client management (runs on background loop)
    # -----------------------------------------------------------------

    async def _connect_client(self) -> None:
        """Create and connect the ClaudeSDKClient (runs on bg loop)."""
        import os
        from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient

        # Build environment with venv activation if configured
        env = {}
        if self.venv_path:
            venv_bin = os.path.join(self.venv_path, "bin")
            # Prepend venv/bin to PATH so python/pip/pytest resolve correctly
            current_path = os.environ.get("PATH", "")
            env["PATH"] = f"{venv_bin}:{current_path}"
            env["VIRTUAL_ENV"] = self.venv_path
            # Unset PYTHONHOME if set — it conflicts with venvs
            env["PYTHONHOME"] = ""
            logger.info(
                "Code agent '%s' using venv: %s",
                self.agent_id, self.venv_path,
            )

        options = ClaudeAgentOptions(
            cwd=self.cwd,
            allowed_tools=self.allowed_tools,
            permission_mode=self.permission_mode,
            env=env,
        )
        # Add system prompt if provided
        if self.system_prompt:
            options.system_prompt = self.system_prompt

        # Add MCP servers if configured
        if self.mcp_servers:
            options.mcp_servers = self.mcp_servers

        self._client = ClaudeSDKClient(options)
        await self._client.connect()
        logger.debug("ClaudeSDKClient connected for '%s'", self.agent_id)

    async def _disconnect_client(self) -> None:
        """Disconnect the SDK client (runs on bg loop)."""
        if self._client:
            try:
                await self._client.disconnect()
            except Exception as e:
                logger.debug("Client disconnect error: %s", e)
            self._client = None

    # -----------------------------------------------------------------
    # Message sending — streaming interface for ChatWidget
    # -----------------------------------------------------------------

    async def send_message_streaming(
        self, user_input: str, *, attachments: list | None = None,
    ) -> AsyncGenerator[str, None]:
        """Send a message and yield streaming text chunks.

        Matches the AgentRuntime.send_message_streaming() interface
        so ChatWidget can use it identically.

        Args:
            user_input: The user's message text.
            attachments: File attachments (accepted for interface
                compatibility but not used — Code agents access
                files directly via their working directory).

        The SDK client runs on the background loop. We use a
        thread-safe queue to shuttle text chunks back to the
        caller's (Qt) event loop.
        """
        if not self._started:
            await self.start()

        # Track the user turn
        self._history.append({"role": "user", "content": user_input})

        # Thread-safe queue for streaming chunks
        queue: asyncio.Queue = asyncio.Queue()
        # Capture the caller's (Qt) event loop for thread-safe puts
        caller_loop = asyncio.get_event_loop()

        # Schedule the SDK query on the background loop
        async def _bg_query():
            try:
                await self._client.query(user_input)
                async for message in self._client.receive_response():
                    chunks = self._process_message(message)
                    for chunk in chunks:
                        caller_loop.call_soon_threadsafe(
                            queue.put_nowait, chunk,
                        )
            except Exception as e:
                logger.error("Code agent query failed: %s", e)
                caller_loop.call_soon_threadsafe(
                    queue.put_nowait, f"\n[Error: {e}]",
                )
            finally:
                caller_loop.call_soon_threadsafe(
                    queue.put_nowait, _STREAM_END,
                )

        # Fire and forget on background loop
        asyncio.run_coroutine_threadsafe(_bg_query(), self._bg_loop)

        # Yield chunks as they arrive, collect full response
        full_response = []
        while True:
            chunk = await queue.get()
            if chunk is _STREAM_END:
                # Track the assistant response
                if full_response:
                    self._history.append({
                        "role": "assistant",
                        "content": "".join(full_response),
                    })
                return
            full_response.append(chunk)
            yield chunk

    # -----------------------------------------------------------------
    # Message processing
    # -----------------------------------------------------------------

    def _process_message(self, message: Any) -> list[str]:
        """Extract text chunks and fire tool callbacks from an SDK message.

        Returns a list of text strings to yield to the stream.
        """
        chunks = []
        try:
            # Import SDK types locally to keep top-level import optional
            from claude_agent_sdk import (
                AssistantMessage,
                ResultMessage,
                TextBlock,
                ToolUseBlock,
            )

            if isinstance(message, AssistantMessage):
                for block in message.content:
                    if isinstance(block, TextBlock):
                        if block.text:
                            chunks.append(block.text)
                    elif isinstance(block, ToolUseBlock):
                        tool_name = block.name
                        tool_input = getattr(block, "input", {}) or {}
                        logger.info(
                            "Code agent '%s' using tool: %s",
                            self.agent_id, tool_name,
                        )
                        if self.on_tool_call:
                            try:
                                self.on_tool_call(tool_name, tool_input)
                            except Exception:
                                logger.exception("on_tool_call callback error")
                        # Show tool activity in the stream
                        chunks.append(f"\n🔧 *Using {tool_name}*\n")

            elif isinstance(message, ResultMessage):
                # Final message with stats — log and persist to usage tracker
                cost = getattr(message, "total_cost_usd", None)
                turns = getattr(message, "num_turns", None)
                model_usage = getattr(message, "modelUsage", None) or {}
                if cost is not None:
                    logger.info(
                        "Code agent '%s' completed: %d turns, $%.4f",
                        self.agent_id, turns or 0, cost,
                    )
                # Persist per-model usage to tracker
                if self.usage_tracker and model_usage:
                    try:
                        caller_loop = asyncio.get_event_loop()
                        for model_name, usage_data in model_usage.items():
                            input_tok = usage_data.get("inputTokens", 0)
                            output_tok = usage_data.get("outputTokens", 0)
                            model_cost = usage_data.get("costUSD", 0.0)
                            caller_loop.call_soon_threadsafe(
                                lambda m=model_name, i=input_tok, o=output_tok, c=model_cost: (
                                    asyncio.ensure_future(
                                        self.usage_tracker.log_usage(
                                            agent_id=self.agent_id,
                                            runtime_type="code",
                                            model=m,
                                            input_tokens=i,
                                            output_tokens=o,
                                            cost_usd=c,
                                            metadata={
                                                "num_turns": turns or 0,
                                                "total_cost": cost or 0.0,
                                            },
                                        )
                                    )
                                ),
                            )
                    except Exception:
                        logger.exception("Failed to log code agent usage")
                elif self.usage_tracker and cost is not None:
                    # No model breakdown — log aggregate
                    try:
                        caller_loop = asyncio.get_event_loop()
                        caller_loop.call_soon_threadsafe(
                            lambda: asyncio.ensure_future(
                                self.usage_tracker.log_usage(
                                    agent_id=self.agent_id,
                                    runtime_type="code",
                                    cost_usd=cost,
                                    metadata={"num_turns": turns or 0},
                                )
                            ),
                        )
                    except Exception:
                        logger.exception("Failed to log code agent usage")

        except ImportError:
            # SDK not installed — shouldn't happen but handle gracefully
            chunks.append(str(message))
        except Exception as e:
            logger.warning("Error processing SDK message: %s", e)
            # Try to extract any text we can
            text = getattr(message, "text", None) or str(message)
            chunks.append(text)

        return chunks

    # -----------------------------------------------------------------
    # Blocking send (for sync delivery / non-streaming use)
    # -----------------------------------------------------------------

    async def send_message(self, user_input: str) -> str:
        """Send a message and return the complete response text.

        Collects all streaming chunks into a single string.
        """
        parts = []
        async for chunk in self.send_message_streaming(user_input):
            parts.append(chunk)
        return "".join(parts)

    # -----------------------------------------------------------------
    # API compatibility with AgentRuntime
    # -----------------------------------------------------------------

    async def load_history(self) -> list[dict[str, Any]]:
        """No-op — SDK manages its own session history."""
        return []

    async def save_turn(self, role: str, content: str) -> None:
        """Track turns for UI compatibility (history count in status bar)."""
        self._history.append({"role": role, "content": content})

    async def clear_history(self) -> int:
        """Reset the SDK session by reconnecting."""
        count = len(self._history)
        self._history.clear()
        await self.stop()
        await self.start()
        logger.info("Code agent session reset for '%s'", self.agent_id)
        return count
