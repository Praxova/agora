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

"""Local Task Delegation — KAIROS-inspired event-driven pattern.

Replaces polling-based cloud→local LLM coordination with PG NOTIFY/LISTEN.
The cloud LLM delegates a task (fire-and-forget), the local LLM worker
processes it and fires PG NOTIFY, and the TaskDaemon delivers the result
as a bus message to the requesting agent.

Architecture (from the Claude Code leak analysis):
- KAIROS pattern: persistent daemon with event-driven triggers
- ULTRAPLAN pattern: fire-and-forget delegation with sentinel completion
- autoDream pattern: results go through consolidation, not raw injection

Components:
    LocalTaskManager — CRUD for the local_tasks table + PG NOTIFY on completion.
    LocalTaskDaemon — Listens on PG NOTIFY channel + delivers results via bus.
    LocalTaskWorker — Polls for pending tasks, calls local Ollama, writes results.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime

import asyncpg
import httpx

from agora.core.config import (
    LOCAL_TASK_BLOCKING_BUDGET,
    LOCAL_TASK_DEFAULT_MODEL,
    LOCAL_TASK_NOTIFY_CHANNEL,
    LOCAL_TASK_OLLAMA_ENDPOINT,
    LOCAL_TASK_POLL_INTERVAL,
)
from agora.core.consolidator import ConsolidatedResult, ConsolidationQuality, ResultConsolidator
from agora.core.database import Database
from agora.core.models import (
    BusMessage,
    LocalTask,
    LocalTaskStatus,
    MessageType,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# LocalTaskManager — CRUD + PG NOTIFY
# ---------------------------------------------------------------------------

class LocalTaskManager:
    """Manages the local_tasks table and fires PG NOTIFY on completion."""

    def __init__(self, db: Database):
        self.db = db

    async def create_task(
        self,
        requesting_agent: str,
        prompt: str,
        task_type: str = "general",
        context: str = "",
        metadata: dict | None = None,
    ) -> LocalTask:
        """Create a new delegated task. Returns immediately (fire-and-forget)."""
        task = LocalTask(
            requesting_agent=requesting_agent,
            task_type=task_type,
            prompt=prompt,
            context=context,
            metadata=metadata or {},
        )
        await self.db.execute(
            """INSERT INTO local_tasks
               (task_id, requesting_agent, task_type, prompt, context,
                status, metadata, created_at)
               VALUES ($1, $2, $3, $4, $5, $6, $7, $8)""",
            task.task_id,
            task.requesting_agent,
            task.task_type,
            task.prompt,
            task.context,
            task.status.value,
            json.dumps(task.metadata),
            task.created_at,
        )
        logger.info(
            "Created local task %s for agent %s (%s)",
            task.task_id[:8], requesting_agent, task_type,
        )
        return task

    async def get_task(self, task_id: str) -> LocalTask | None:
        """Fetch a single task by ID."""
        row = await self.db.fetchrow(
            "SELECT * FROM local_tasks WHERE task_id = $1", task_id,
        )
        if row is None:
            return None
        return self._row_to_task(row)

    async def get_pending_tasks(self, limit: int = 10) -> list[LocalTask]:
        """Fetch tasks waiting for the local LLM, oldest first."""
        rows = await self.db.fetch(
            """SELECT * FROM local_tasks
               WHERE status = $1
               ORDER BY created_at ASC
               LIMIT $2""",
            LocalTaskStatus.PENDING.value, limit,
        )
        return [self._row_to_task(r) for r in rows]

    async def claim_task(self, task_id: str, model: str) -> None:
        """Mark a task as running (claimed by local LLM worker)."""
        await self.db.execute(
            """UPDATE local_tasks
               SET status = $1, model = $2, started_at = $3
               WHERE task_id = $4""",
            LocalTaskStatus.RUNNING.value, model, datetime.now(UTC), task_id,
        )
        logger.info("Task %s claimed by model %s", task_id[:8], model)

    async def complete_task(self, task_id: str, result: str) -> None:
        """Mark task completed and fire PG NOTIFY to wake the daemon."""
        now = datetime.now(UTC)
        await self.db.execute(
            """UPDATE local_tasks
               SET status = $1, result = $2, completed_at = $3
               WHERE task_id = $4""",
            LocalTaskStatus.COMPLETED.value, result, now, task_id,
        )
        # Fire PG NOTIFY — the daemon's LISTEN picks this up instantly
        await self.db.execute(
            f"SELECT pg_notify('{LOCAL_TASK_NOTIFY_CHANNEL}', $1)", task_id,
        )
        logger.info("Task %s completed, NOTIFY fired", task_id[:8])

    async def fail_task(self, task_id: str, error: str) -> None:
        """Mark task as failed."""
        await self.db.execute(
            """UPDATE local_tasks
               SET status = $1, error = $2, completed_at = $3
               WHERE task_id = $4""",
            LocalTaskStatus.FAILED.value, error, datetime.now(UTC), task_id,
        )
        logger.warning("Task %s failed: %s", task_id[:8], error[:100])

    async def mark_delivered(self, task_id: str) -> None:
        """Mark task result as delivered to the requesting agent."""
        await self.db.execute(
            "UPDATE local_tasks SET status = $1 WHERE task_id = $2",
            LocalTaskStatus.DELIVERED.value, task_id,
        )

    async def get_agent_tasks(
        self, agent_id: str, limit: int = 20,
    ) -> list[LocalTask]:
        """Get recent tasks for a specific agent."""
        rows = await self.db.fetch(
            """SELECT * FROM local_tasks
               WHERE requesting_agent = $1
               ORDER BY created_at DESC LIMIT $2""",
            agent_id, limit,
        )
        return [self._row_to_task(r) for r in rows]

    @staticmethod
    def _row_to_task(row) -> LocalTask:
        """Convert an asyncpg Record to a LocalTask model."""
        metadata = row["metadata"]
        if isinstance(metadata, str):
            metadata = json.loads(metadata)
        return LocalTask(
            task_id=row["task_id"],
            requesting_agent=row["requesting_agent"],
            task_type=row["task_type"],
            prompt=row["prompt"],
            context=row["context"],
            result=row["result"],
            status=LocalTaskStatus(row["status"]),
            model=row["model"],
            created_at=row["created_at"],
            started_at=row["started_at"],
            completed_at=row["completed_at"],
            error=row["error"],
            metadata=metadata,
        )


# ---------------------------------------------------------------------------
# LocalTaskDaemon — PG LISTEN loop + bus delivery
# ---------------------------------------------------------------------------

class LocalTaskDaemon:
    """Persistent daemon that listens for task completions via PG NOTIFY.

    Opens a dedicated asyncpg connection (outside the pool) with
    LISTEN on the task completion channel. When a notification arrives,
    reads the completed task and publishes the result as a bus message
    to the requesting agent.

    Inspired by KAIROS's tick-based daemon pattern, but event-driven
    via PostgreSQL NOTIFY instead of time-based ticks.
    """

    def __init__(self, db: Database, bus, task_manager: LocalTaskManager,
                 consolidator: ResultConsolidator | None = None):
        self.db = db
        self.bus = bus  # MessageBus — avoiding circular import
        self.task_manager = task_manager
        self.consolidator = consolidator or ResultConsolidator()
        self._conn: asyncpg.Connection | None = None
        self._running = False
        self._task: asyncio.Task | None = None
        self._main_loop: asyncio.AbstractEventLoop | None = None

    async def start(self) -> None:
        """Start the daemon — opens a LISTEN connection.

        NOTE: Under QtAsyncio, asyncpg.connect() fails because Qt's
        event loop doesn't implement create_connection(). We detect this
        and dispatch the connection to the Database's background thread
        (the same SelectorEventLoop thread that handles all DB operations
        in the GUI). This gives us instant PG NOTIFY even under Qt,
        rather than falling back to 3-second polling.
        """
        if self._running:
            return
        import os
        dsn = os.environ.get("AGORA_DATABASE_URL", self.db.dsn)

        try:
            # Use the Database's background thread if we're under QtAsyncio.
            # The bg thread has a standard SelectorEventLoop that supports
            # create_connection(), which asyncpg needs for TCP.
            async def _do_connect():
                conn = await asyncpg.connect(dsn)
                return conn

            if self.db._bg_loop is not None:
                # QtAsyncio path — dispatch to the background thread.
                # Capture the main (Qt) loop so the notify callback can
                # schedule delivery back on it.
                self._main_loop = asyncio.get_event_loop()
                future = asyncio.run_coroutine_threadsafe(
                    _do_connect(), self.db._bg_loop,
                )
                self._conn = await asyncio.wrap_future(future)
                # add_listener must also run on the bg loop since the
                # connection lives there
                add_future = asyncio.run_coroutine_threadsafe(
                    self._conn.add_listener(
                        LOCAL_TASK_NOTIFY_CHANNEL,
                        self._on_notify_threadsafe,
                    ),
                    self.db._bg_loop,
                )
                await asyncio.wrap_future(add_future)
            else:
                # Standard asyncio path (CLI, tests)
                self._conn = await _do_connect()
                await self._conn.add_listener(
                    LOCAL_TASK_NOTIFY_CHANNEL, self._on_notify,
                )

            self._running = True
            logger.info(
                "TaskDaemon started (PG LISTEN on '%s')",
                LOCAL_TASK_NOTIFY_CHANNEL,
            )
        except Exception:
            # QtAsyncio or connection failure — fall back to polling
            logger.warning(
                "PG LISTEN unavailable, starting polling fallback",
                exc_info=True,
            )
            self._running = True
            self._task = asyncio.ensure_future(self._poll_fallback())

    def _on_notify(
        self,
        connection: asyncpg.Connection,
        pid: int,
        channel: str,
        payload: str,
    ) -> None:
        """Callback fired by asyncpg when PG NOTIFY arrives.

        payload is the task_id. We schedule delivery as an async task
        so the callback returns immediately (asyncpg requirement).
        """
        logger.info("NOTIFY received: task %s", payload[:8])
        asyncio.ensure_future(self._deliver_result(payload))

    def _on_notify_threadsafe(
        self,
        connection: asyncpg.Connection,
        pid: int,
        channel: str,
        payload: str,
    ) -> None:
        """Thread-safe callback for PG NOTIFY under QtAsyncio.

        When the LISTEN connection lives on the Database's background
        thread, asyncpg fires this callback on that thread. We need to
        schedule _deliver_result on the MAIN event loop (Qt's) so that
        all subsequent DB calls go through the normal dispatch path.
        """
        logger.info("NOTIFY received (bg thread): task %s", payload[:8])
        # Schedule _deliver_result on the main (Qt) event loop
        if self._main_loop is not None:
            self._main_loop.call_soon_threadsafe(
                lambda p=payload: asyncio.ensure_future(self._deliver_result(p))
            )
        else:
            asyncio.ensure_future(self._deliver_result(payload))

    async def _poll_fallback(self) -> None:
        """Fallback for QtAsyncio: poll for completed tasks periodically."""
        while self._running:
            try:
                rows = await self.db.fetch(
                    "SELECT task_id FROM local_tasks WHERE status = $1",
                    LocalTaskStatus.COMPLETED.value,
                )
                for row in rows:
                    await self._deliver_result(row["task_id"])
            except asyncio.CancelledError:
                break
            except Exception:
                logger.debug("Poll fallback error", exc_info=True)
            await asyncio.sleep(3.0)

    async def _deliver_result(self, task_id: str) -> None:
        """Read completed task, consolidate, and publish as bus message."""
        try:
            task = await self.task_manager.get_task(task_id)
            if task is None:
                logger.warning("Task %s not found for delivery", task_id[:8])
                return
            if task.status != LocalTaskStatus.COMPLETED:
                logger.debug("Task %s not completed (status=%s), skipping", task_id[:8], task.status)
                return

            # --- autoDream-inspired consolidation step ---
            consolidated = await self.consolidator.consolidate(
                original_prompt=task.prompt,
                raw_output=task.result,
                task_type=task.task_type,
            )

            # Build delivery content based on quality
            raw_hint = (
                f"\n\n[Full raw output available via get_local_task_result "
                f"tool with task_id: {task.task_id}]"
            )
            if consolidated.quality == ConsolidationQuality.LOW:
                content = (
                    f"⚠ Local task result (low quality — treat with skepticism):\n\n"
                    f"{consolidated.summary}{raw_hint}"
                )
            elif consolidated.quality == ConsolidationQuality.FAILED:
                content = (
                    f"⚠ Consolidation failed — raw local LLM output:\n\n"
                    f"{consolidated.raw_output}"
                )
            else:
                content = f"{consolidated.summary}{raw_hint}"

            elapsed = (
                (task.completed_at - task.started_at).total_seconds()
                if task.completed_at and task.started_at else None
            )

            message = BusMessage(
                message_type=MessageType.NOTIFICATION,
                source_agent="local-llm-worker",
                target_agent=task.requesting_agent,
                subject=f"Local task completed: {task.task_type} ({task.task_id[:8]})",
                content=content,
                metadata={
                    "local_task_id": task.task_id,
                    "task_type": task.task_type,
                    "model": task.model,
                    "elapsed_seconds": elapsed,
                    "consolidation_quality": consolidated.quality.value,
                    "consolidation_confidence": consolidated.confidence,
                    "consolidation_warnings": consolidated.warnings,
                    "was_truncated": consolidated.was_truncated,
                },
            )
            await self.bus.publish(message)
            await self.task_manager.mark_delivered(task_id)
            logger.info(
                "Delivered local task result %s → agent %s",
                task_id[:8], task.requesting_agent,
            )
        except Exception:
            logger.exception("Failed to deliver task %s result", task_id[:8])

    async def stop(self) -> None:
        """Shut down the daemon and close the LISTEN connection."""
        self._running = False
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        if self._conn is not None:
            try:
                async def _do_close():
                    # Try both listener variants — only one will be registered
                    for cb in (self._on_notify, self._on_notify_threadsafe):
                        try:
                            await self._conn.remove_listener(
                                LOCAL_TASK_NOTIFY_CHANNEL, cb,
                            )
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
                logger.debug("Error closing daemon connection", exc_info=True)
            self._conn = None
        logger.info("TaskDaemon stopped")


# ---------------------------------------------------------------------------
# LocalTaskWorker — polls pending tasks, dispatches to local Ollama
# ---------------------------------------------------------------------------

class LocalTaskWorker:
    """Polls for pending tasks and processes them via local Ollama.

    Runs as a background asyncio task. Polls the local_tasks table
    every few seconds (cheap local DB query, not cloud API tokens).
    When a pending task is found, sends the prompt to Ollama's
    /api/generate endpoint, writes the result, and fires PG NOTIFY
    via LocalTaskManager.complete_task().
    """

    def __init__(
        self,
        task_manager: LocalTaskManager,
        model: str = LOCAL_TASK_DEFAULT_MODEL,
        endpoint: str = LOCAL_TASK_OLLAMA_ENDPOINT,
        poll_interval: float = LOCAL_TASK_POLL_INTERVAL,
    ):
        self.task_manager = task_manager
        self.model = model
        self.endpoint = endpoint
        self.poll_interval = poll_interval
        self._running = False
        self._task: asyncio.Task | None = None

    async def start(self) -> None:
        """Start the worker's polling loop as a background task."""
        if self._running:
            return
        self._running = True
        self._task = asyncio.ensure_future(self._poll_loop())
        logger.info(
            "LocalTaskWorker started (model=%s, poll=%.1fs)",
            self.model, self.poll_interval,
        )

    async def _poll_loop(self) -> None:
        """Main loop — check for pending tasks, process one at a time."""
        while self._running:
            try:
                tasks = await self.task_manager.get_pending_tasks(limit=1)
                if tasks:
                    await self._process_task(tasks[0])
                else:
                    await asyncio.sleep(self.poll_interval)
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("Worker poll loop error")
                await asyncio.sleep(self.poll_interval * 2)

    def _post_to_ollama(self, full_prompt: str) -> str:
        """Sync HTTP call to Ollama. Runs in a worker thread.

        QtAsyncio's event loop does not implement ``getaddrinfo()`` (and
        a handful of other socket APIs), so calling httpx's *async*
        client from the GUI's main loop raises NotImplementedError on
        any non-cached hostname lookup. Same workaround pattern as
        ``OllamaProvider`` and the three subsystems flagged in
        CLAUDE.md's QtAsyncio Critical Pattern section: use the sync
        client and dispatch from a worker thread.
        """
        with httpx.Client(timeout=300.0) as client:
            resp = client.post(
                f"{self.endpoint}/api/generate",
                json={
                    "model": self.model,
                    "prompt": full_prompt,
                    "stream": False,
                },
            )
            resp.raise_for_status()
            data = resp.json()
            return str(data.get("response", ""))

    async def _process_task(self, task: LocalTask) -> None:
        """Send task prompt to Ollama and write the result back."""
        await self.task_manager.claim_task(task.task_id, self.model)

        # Build the prompt — include context if provided
        full_prompt = task.prompt
        if task.context:
            full_prompt = f"Context:\n{task.context}\n\n---\n\nTask:\n{task.prompt}"

        try:
            # Sync httpx in a worker thread — see _post_to_ollama
            # docstring for the QtAsyncio rationale.
            result = await asyncio.to_thread(
                self._post_to_ollama, full_prompt,
            )
            await self.task_manager.complete_task(task.task_id, result)
        except Exception as exc:
            error_msg = f"{type(exc).__name__}: {exc}"
            await self.task_manager.fail_task(task.task_id, error_msg)
            logger.exception("Failed to process task %s", task.task_id[:8])

    async def stop(self) -> None:
        """Stop the worker's polling loop."""
        self._running = False
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        logger.info("LocalTaskWorker stopped")
