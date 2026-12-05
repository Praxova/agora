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

"""Agent Tick Daemon — KAIROS-inspired autonomous agent activation.

Transforms Agora agents from purely reactive (only work when the human
opens a chat) to event-driven and optionally proactive.

Three activation modes:
1. **Bus-event-driven** — PG LISTEN on bus_messages. When a message is
   published, the daemon instantly wakes the target agent and processes it.
   This is the core fix: agents respond to each other without human
   intervention.

2. **Project activation sweep** — When a project is activated, process
   all pending messages for every agent in the project. One-time catchup.

3. **Periodic tick** (optional, per-agent) — Send a lightweight "tick"
   prompt to proactive agents on a schedule. The agent decides whether
   to take action or pass. Gated by a blocking budget to control cost.

Design principles (from Claude Code KAIROS analysis):
- 15-second blocking budget per tick — agents that need more time defer
- Idle ticks are cheap (short prompt, short "no action" response)
- Event-driven beats polling — PG NOTIFY for instant bus message handling
- Project-scoped — only tick agents in the active project
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime
from typing import Any, Callable

import asyncpg

from agora.core.database import Database

logger = logging.getLogger(__name__)

# PG NOTIFY channel for new bus messages
BUS_NOTIFY_CHANNEL = "agora_bus_message"

# Default tick interval for proactive agents (seconds). 0 = no ticks.
DEFAULT_TICK_INTERVAL = 0

# KAIROS blocking budget: max seconds per agent per tick
TICK_BLOCKING_BUDGET = 15.0

# Tick prompt — kept short to minimize idle cost
TICK_PROMPT = (
    "[SYSTEM TICK] You are receiving a periodic check-in. "
    "Review your pending work, bus messages, and project context. "
    "If you need to take action (send a message, query another agent, "
    "report status), do it now. If nothing needs your attention, "
    "respond with exactly: NO_ACTION_NEEDED\n\n"
    "Keep any response under 100 words unless taking a specific action."
)


class AgentTickDaemon:
    """Autonomous agent activation via PG LISTEN and periodic ticks.

    The daemon has two operating modes that can run simultaneously:

    1. Bus listener: PG LISTEN on agora_bus_message channel. When the
       bus publishes a new message, the daemon processes it immediately
       for the target agent. This requires a PG trigger on the
       bus_messages table (installed via ensure_bus_trigger).

    2. Tick scheduler: Periodic proactive checks for agents that have
       tick_interval > 0 in their config. The agent gets a tick prompt
       and can choose to act or pass.

    Both modes respect the project scope: only agents in the active
    project are processed.
    """

    def __init__(
        self,
        db: Database,
        orchestrator,       # Orchestrator — avoiding circular import
        project_manager,    # ProjectManager — for active project scope
    ):
        self.db = db
        self.orchestrator = orchestrator
        self.project_manager = project_manager
        self._conn: asyncpg.Connection | None = None
        self._running = False
        self._tick_task: asyncio.Task | None = None
        self._main_loop: asyncio.AbstractEventLoop | None = None
        # Track which agents are currently being processed to prevent
        # re-entrant processing (agent A's response triggers agent B
        # which triggers agent A again)
        self._processing: set[str] = set()

        # Callback for UI notification when an agent auto-processes
        self.on_agent_activity: Callable[[str, str], None] | None = None

    async def ensure_bus_trigger(self) -> None:
        """Install a PG trigger that fires NOTIFY on bus_messages INSERT.

        This is the event source for the bus listener. When any code
        calls bus.publish(), the trigger fires pg_notify with the
        target_agent as the payload, waking the daemon instantly.

        Safe to call multiple times — uses CREATE OR REPLACE.
        """
        await self.db.execute("""
            CREATE OR REPLACE FUNCTION notify_bus_message()
            RETURNS TRIGGER AS $$
            BEGIN
                PERFORM pg_notify('agora_bus_message',
                    json_build_object(
                        'target_agent', NEW.target_agent,
                        'message_id', NEW.message_id,
                        'message_type', NEW.message_type,
                        'source_agent', NEW.source_agent,
                        'status', NEW.status
                    )::text
                );
                RETURN NEW;
            END;
            $$ LANGUAGE plpgsql;
        """)
        await self.db.execute("""
            DROP TRIGGER IF EXISTS bus_message_notify ON bus_messages;
            CREATE TRIGGER bus_message_notify
                AFTER INSERT ON bus_messages
                FOR EACH ROW
                WHEN (NEW.status = 'queued')
                EXECUTE FUNCTION notify_bus_message();
        """)
        logger.info("Bus message PG trigger installed")

    async def start(self) -> None:
        """Start the tick daemon — bus listener + optional tick scheduler."""
        if self._running:
            return

        await self.ensure_bus_trigger()

        import os
        dsn = os.environ.get("AGORA_DATABASE_URL", self.db.dsn)

        try:
            if self.db._bg_loop is not None:
                # QtAsyncio path — dispatch to bg thread
                self._main_loop = asyncio.get_event_loop()
                async def _connect():
                    return await asyncpg.connect(dsn)

                future = asyncio.run_coroutine_threadsafe(
                    _connect(), self.db._bg_loop,
                )
                self._conn = await asyncio.wrap_future(future)
                add_future = asyncio.run_coroutine_threadsafe(
                    self._conn.add_listener(
                        BUS_NOTIFY_CHANNEL, self._on_bus_notify_threadsafe,
                    ),
                    self.db._bg_loop,
                )
                await asyncio.wrap_future(add_future)
            else:
                # Standard asyncio (CLI)
                self._conn = await asyncpg.connect(dsn)
                await self._conn.add_listener(
                    BUS_NOTIFY_CHANNEL, self._on_bus_notify,
                )

            self._running = True
            logger.info("AgentTickDaemon started (PG LISTEN on '%s')", BUS_NOTIFY_CHANNEL)
        except Exception:
            logger.warning("PG LISTEN unavailable for tick daemon, using polling", exc_info=True)
            self._running = True
            self._tick_task = asyncio.ensure_future(self._poll_fallback())

    # -----------------------------------------------------------------
    # PG NOTIFY callbacks
    # -----------------------------------------------------------------

    def _on_bus_notify(self, connection, pid, channel, payload):
        """Standard asyncio callback — schedule processing."""
        asyncio.ensure_future(self._handle_bus_event(payload))

    def _on_bus_notify_threadsafe(self, connection, pid, channel, payload):
        """Qt bg-thread callback — schedule on main loop."""
        if self._main_loop is not None:
            self._main_loop.call_soon_threadsafe(
                lambda p=payload: asyncio.ensure_future(
                    self._handle_bus_event(p)
                )
            )

    async def _handle_bus_event(self, payload: str) -> None:
        """Process a bus message notification.

        Payload is JSON: {target_agent, message_id, message_type, source_agent, status}
        """
        try:
            data = json.loads(payload)
        except (json.JSONDecodeError, TypeError):
            logger.debug("Invalid bus notify payload: %s", payload[:50])
            return

        target = data.get("target_agent", "")
        msg_id = data.get("message_id", "?")[:8]
        source = data.get("source_agent", "?")
        status = data.get("status", "")

        # Only process queued messages (not pending_approval, not already delivered)
        if status != "queued":
            return

        # Only process agents in the active project
        if not self._is_active_agent(target):
            logger.debug("Skipping bus event for %s (not in active project)", target)
            return

        # Prevent re-entrant processing
        if target in self._processing:
            logger.debug("Agent %s already processing, skipping", target)
            return

        logger.info(
            "Bus event: %s → %s (msg %s), auto-processing",
            source, target, msg_id,
        )
        await self._process_agent(target)

    async def _process_agent(self, agent_id: str) -> None:
        """Process all pending messages for an agent with blocking budget."""
        self._processing.add(agent_id)
        try:
            results = await asyncio.wait_for(
                self.orchestrator.process_pending(agent_id),
                timeout=TICK_BLOCKING_BUDGET,
            )
            if results:
                logger.info(
                    "Auto-processed %d message(s) for %s",
                    len(results), agent_id,
                )
                if self.on_agent_activity:
                    subjects = [r["subject"] for r in results]
                    self.on_agent_activity(
                        agent_id,
                        f"Auto-processed {len(results)} message(s): {', '.join(subjects[:3])}",
                    )
        except asyncio.TimeoutError:
            logger.warning(
                "Agent %s exceeded blocking budget (%.0fs), deferring",
                agent_id, TICK_BLOCKING_BUDGET,
            )
        except Exception:
            logger.exception("Error auto-processing agent %s", agent_id)
        finally:
            self._processing.discard(agent_id)

    # -----------------------------------------------------------------
    # Project activation sweep
    # -----------------------------------------------------------------

    async def activate_project(self, project_id: str | None = None) -> dict[str, int]:
        """Process all pending messages for every agent in a project.

        Called when a project is activated or on startup. This is the
        one-time catchup that ensures no messages are left unprocessed.

        Args:
            project_id: Project to activate. None = use current active project.

        Returns:
            Dict of {agent_id: messages_processed}.
        """
        if project_id and project_id != self.project_manager.active_project_id:
            self.project_manager.set_active(project_id)

        active_agents = self.project_manager.get_active_agents()
        results: dict[str, int] = {}

        logger.info(
            "Activating project '%s' — processing pending for %d agent(s)",
            self.project_manager.active_project_id, len(active_agents),
        )

        for agent_id in active_agents:
            try:
                processed = await asyncio.wait_for(
                    self.orchestrator.process_pending(agent_id),
                    timeout=TICK_BLOCKING_BUDGET * 2,  # More generous on activation
                )
                if processed:
                    results[agent_id] = len(processed)
                    logger.info(
                        "Activation: %s processed %d message(s)",
                        agent_id, len(processed),
                    )
            except asyncio.TimeoutError:
                logger.warning("Activation: %s timed out, skipping", agent_id)
            except Exception:
                logger.exception("Activation: error processing %s", agent_id)

        total = sum(results.values())
        logger.info(
            "Project activation complete: %d message(s) across %d agent(s)",
            total, len(results),
        )
        return results

    # -----------------------------------------------------------------
    # Helpers
    # -----------------------------------------------------------------

    def _is_active_agent(self, agent_id: str) -> bool:
        """Check if an agent is in the currently active project."""
        if self.project_manager is None:
            return True  # No project manager = all agents active
        active = self.project_manager.get_active_agents()
        return agent_id in active

    async def _poll_fallback(self) -> None:
        """Fallback: poll for pending messages when PG LISTEN unavailable."""
        while self._running:
            try:
                active_agents = self.project_manager.get_active_agents()
                for agent_id in active_agents:
                    if agent_id in self._processing:
                        continue
                    pending = await self.orchestrator.bus.get_pending(agent_id)
                    if pending:
                        await self._process_agent(agent_id)
            except asyncio.CancelledError:
                break
            except Exception:
                logger.debug("Tick poll fallback error", exc_info=True)
            await asyncio.sleep(5.0)

    async def stop(self) -> None:
        """Shut down the tick daemon."""
        self._running = False
        if self._tick_task is not None:
            self._tick_task.cancel()
            try:
                await self._tick_task
            except asyncio.CancelledError:
                pass
            self._tick_task = None
        if self._conn is not None:
            try:
                async def _do_close():
                    for cb in (self._on_bus_notify, self._on_bus_notify_threadsafe):
                        try:
                            await self._conn.remove_listener(BUS_NOTIFY_CHANNEL, cb)
                        except Exception:
                            pass
                    await self._conn.close()

                if self.db._bg_loop is not None:
                    future = asyncio.run_coroutine_threadsafe(
                        _do_close(), self.db._bg_loop,
                    )
                    await asyncio.wrap_future(future)
                else:
                    await _do_close()
            except Exception:
                logger.debug("Error closing tick daemon connection", exc_info=True)
            self._conn = None
        logger.info("AgentTickDaemon stopped")

    async def get_status(self) -> dict[str, Any]:
        """Return daemon status for monitoring."""
        return {
            "running": self._running,
            "listening": self._conn is not None,
            "active_project": self.project_manager.active_project_id,
            "processing": list(self._processing),
        }
