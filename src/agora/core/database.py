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

"""PostgreSQL database layer for Agora.

Handles schema creation, connection pooling, and provides the pool
used by the registry, message bus, conversation store, PM system,
and usage tracker.

Migrated from SQLite (aiosqlite) to PostgreSQL (asyncpg) to eliminate
write contention under concurrent multi-agent workloads.
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
from typing import Any

import asyncpg

logger = logging.getLogger(__name__)

# Default connection string — override via AGORA_DATABASE_URL env var
DEFAULT_DSN = "postgresql://agora:agora_dev@localhost:5433/agora"

SCHEMA_SQL = [
    # --- Agent registry (runtime cache — source of truth is YAML) ---
    """
    CREATE TABLE IF NOT EXISTS agents (
        agent_id        TEXT PRIMARY KEY,
        name            TEXT NOT NULL,
        description     TEXT NOT NULL,
        capabilities    TEXT NOT NULL,
        artifacts       TEXT NOT NULL DEFAULT '[]',
        system_prompt   TEXT NOT NULL,
        model           TEXT NOT NULL DEFAULT 'claude-sonnet-4-6',
        max_tokens      INTEGER NOT NULL DEFAULT 4096,
        mcp_servers     TEXT NOT NULL DEFAULT '[]',
        provider        TEXT,
        status          TEXT NOT NULL DEFAULT 'idle',
        created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,

    # --- UG-2/H6a: provider block (JSON as TEXT, like capabilities/mcp_servers).
    # Idempotent migration for the long-lived DB; the CREATE TABLE above already
    # carries it for fresh installs. ---
    """
    ALTER TABLE agents ADD COLUMN IF NOT EXISTS provider TEXT
    """,

    # --- Inter-agent message bus ---
    """
    DO $$ BEGIN
        CREATE TYPE message_type_enum AS ENUM (
            'query', 'response', 'artifact', 'notification'
        );
    EXCEPTION WHEN duplicate_object THEN NULL;
    END $$
    """,
    """
    DO $$ BEGIN
        CREATE TYPE delivery_status_enum AS ENUM (
            'pending_approval', 'queued', 'delivered',
            'read', 'failed', 'rejected'
        );
    EXCEPTION WHEN duplicate_object THEN NULL;
    END $$
    """,
    """
    CREATE TABLE IF NOT EXISTS bus_messages (
        message_id      TEXT PRIMARY KEY,
        message_type    TEXT NOT NULL,
        source_agent    TEXT NOT NULL,
        target_agent    TEXT NOT NULL,
        subject         TEXT NOT NULL,
        content         TEXT NOT NULL,
        correlation_id  TEXT,
        metadata        TEXT NOT NULL DEFAULT '{}',
        status          TEXT NOT NULL DEFAULT 'queued',
        created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        delivered_at    TIMESTAMPTZ,
        read_at         TIMESTAMPTZ
    )
    """,

    # --- Approval audit trail ---
    """
    CREATE TABLE IF NOT EXISTS approval_audit (
        audit_id        TEXT PRIMARY KEY,
        message_id      TEXT NOT NULL,
        action          TEXT NOT NULL,
        original_content TEXT NOT NULL,
        edited_content  TEXT,
        reason          TEXT NOT NULL DEFAULT '',
        timestamp       TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,

    # --- Agent custom instructions ---
    """
    CREATE TABLE IF NOT EXISTS agent_instructions (
        agent_id        TEXT PRIMARY KEY,
        instructions    TEXT NOT NULL DEFAULT '',
        updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,

    # --- Workspace file metadata ---
    """
    CREATE TABLE IF NOT EXISTS workspace_files (
        file_id         TEXT PRIMARY KEY,
        agent_id        TEXT NOT NULL,
        filename        TEXT NOT NULL,
        description     TEXT NOT NULL DEFAULT '',
        inject_context  BOOLEAN NOT NULL DEFAULT TRUE,
        file_size       INTEGER NOT NULL DEFAULT 0,
        created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,

    # --- Central MCP server registry ---
    """
    CREATE TABLE IF NOT EXISTS mcp_registry (
        registry_id     TEXT PRIMARY KEY,
        name            TEXT NOT NULL,
        description     TEXT NOT NULL DEFAULT '',
        command         TEXT NOT NULL,
        args            TEXT NOT NULL DEFAULT '[]',
        env             TEXT NOT NULL DEFAULT '{}',
        transport       TEXT NOT NULL DEFAULT 'stdio',
        created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,

    # --- MCP HTTP client (url-shaped servers). Idempotent migration for
    # the long-lived DB; fresh installs get url via a later relaxed
    # CREATE, but the ADD COLUMN carries existing DBs. http/sse entries
    # have no command, so the NOT NULL constraint is dropped. ---
    """
    ALTER TABLE mcp_registry ADD COLUMN IF NOT EXISTS url TEXT
    """,
    """
    ALTER TABLE mcp_registry ALTER COLUMN command DROP NOT NULL
    """,

    # --- Conversation history per agent ---
    """
    CREATE TABLE IF NOT EXISTS conversations (
        id              BIGSERIAL PRIMARY KEY,
        agent_id        TEXT NOT NULL,
        role            TEXT NOT NULL,
        content         TEXT NOT NULL,
        metadata        TEXT NOT NULL DEFAULT '{}',
        timestamp       TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,

    # --- Usage tracking ---
    """
    CREATE TABLE IF NOT EXISTS usage_log (
        id                    BIGSERIAL PRIMARY KEY,
        agent_id              TEXT NOT NULL,
        timestamp             TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        runtime_type          TEXT NOT NULL DEFAULT 'messages',
        model                 TEXT,
        input_tokens          INTEGER DEFAULT 0,
        output_tokens         INTEGER DEFAULT 0,
        cache_read_tokens     INTEGER DEFAULT 0,
        cache_creation_tokens INTEGER DEFAULT 0,
        cost_usd              DOUBLE PRECISION DEFAULT 0.0,
        metadata              TEXT DEFAULT '{}'
    )
    """,

    # --- PM: Milestones ---
    """
    CREATE TABLE IF NOT EXISTS milestones (
        id              TEXT PRIMARY KEY,
        project_id      TEXT NOT NULL,
        name            TEXT NOT NULL,
        description     TEXT NOT NULL DEFAULT '',
        target_date     TEXT,
        status          TEXT NOT NULL DEFAULT 'active',
        created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        completed_at    TIMESTAMPTZ
    )
    """,

    # --- PM: Tasks ---
    """
    CREATE TABLE IF NOT EXISTS tasks (
        id              TEXT PRIMARY KEY,
        project_id      TEXT NOT NULL,
        milestone_id    TEXT,
        title           TEXT NOT NULL,
        description     TEXT NOT NULL DEFAULT '',
        status          TEXT NOT NULL DEFAULT 'backlog',
        priority        TEXT NOT NULL DEFAULT 'medium',
        task_type       TEXT NOT NULL DEFAULT 'task',
        assigned_to     TEXT,
        blocked_by      TEXT,
        blocked_reason  TEXT,
        tags            TEXT NOT NULL DEFAULT '[]',
        created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        completed_at    TIMESTAMPTZ
    )
    """,

    # --- PM: Notes ---
    """
    CREATE TABLE IF NOT EXISTS notes (
        id              BIGSERIAL PRIMARY KEY,
        task_id         TEXT,
        project_id      TEXT NOT NULL,
        author          TEXT NOT NULL,
        content         TEXT NOT NULL,
        created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,

    # --- PM: Reports ---
    """
    CREATE TABLE IF NOT EXISTS reports (
        id              BIGSERIAL PRIMARY KEY,
        project_id      TEXT,
        report_type     TEXT NOT NULL,
        title           TEXT NOT NULL,
        content         TEXT NOT NULL,
        generated_by    TEXT NOT NULL DEFAULT 'project-manager',
        created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,

    # --- Mind map: brainstorm canvas (v0) ---
    """
    CREATE TABLE IF NOT EXISTS mind_maps (
        map_id      TEXT PRIMARY KEY,
        title       TEXT NOT NULL,
        created_at  TIMESTAMPTZ NOT NULL,
        updated_at  TIMESTAMPTZ NOT NULL,
        metadata    JSONB NOT NULL DEFAULT '{}'
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS mind_map_nodes (
        node_id     TEXT PRIMARY KEY,
        map_id      TEXT NOT NULL REFERENCES mind_maps(map_id)
                    ON DELETE CASCADE,
        parent_id   TEXT REFERENCES mind_map_nodes(node_id)
                    ON DELETE CASCADE,
        position    INTEGER NOT NULL,
        text        TEXT NOT NULL,
        notes       TEXT,
        style       JSONB,
        created_at  TIMESTAMPTZ NOT NULL,
        updated_at  TIMESTAMPTZ NOT NULL
    )
    """,

    # --- Local task delegation (KAIROS-inspired) ---
    """
    CREATE TABLE IF NOT EXISTS local_tasks (
        task_id         TEXT PRIMARY KEY,
        requesting_agent TEXT NOT NULL,
        task_type       TEXT NOT NULL DEFAULT 'general',
        prompt          TEXT NOT NULL,
        context         TEXT NOT NULL DEFAULT '',
        result          TEXT NOT NULL DEFAULT '',
        status          TEXT NOT NULL DEFAULT 'pending',
        model           TEXT NOT NULL DEFAULT '',
        created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        started_at      TIMESTAMPTZ,
        completed_at    TIMESTAMPTZ,
        error           TEXT NOT NULL DEFAULT '',
        metadata        TEXT NOT NULL DEFAULT '{}'
    )
    """,

    # --- Event-driven daemon: persisted event envelope log ---
    """
    CREATE TABLE IF NOT EXISTS event_log (
        event_id            TEXT PRIMARY KEY,
        source_type         TEXT NOT NULL,
        source_instance     TEXT NOT NULL,
        received_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        origin_at           TIMESTAMPTZ,
        thread_key          TEXT,
        intended_agent      TEXT,
        priority            TEXT NOT NULL DEFAULT 'normal',
        payload             TEXT NOT NULL DEFAULT '{}',
        metadata            TEXT NOT NULL DEFAULT '{}',
        processing_status   TEXT NOT NULL DEFAULT 'received',
        source_dedup_key    TEXT,
        created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,

    # --- Event-driven daemon: dispatch rules (event source -> agent) ---
    """
    CREATE TABLE IF NOT EXISTS dispatch_rules (
        rule_id         TEXT PRIMARY KEY,
        source_type     TEXT NOT NULL,
        source_instance TEXT,
        agent_id        TEXT NOT NULL,
        priority        INTEGER NOT NULL DEFAULT 100,
        active          BOOLEAN NOT NULL DEFAULT TRUE,
        notes           TEXT NOT NULL DEFAULT '',
        created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,

    # --- Event-driven daemon: cron-based scheduled events ---
    """
    CREATE TABLE IF NOT EXISTS schedules (
        schedule_id     TEXT PRIMARY KEY,
        name            TEXT NOT NULL,
        cron_expression TEXT NOT NULL,
        source_type     TEXT NOT NULL,
        source_instance TEXT NOT NULL DEFAULT '',
        payload         TEXT NOT NULL DEFAULT '{}',
        enabled         BOOLEAN NOT NULL DEFAULT TRUE,
        last_fired_at   TIMESTAMPTZ,
        next_fire_at    TIMESTAMPTZ NOT NULL,
        owner_agent     TEXT NOT NULL DEFAULT '',
        created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,

    # --- Event-driven daemon: agent execution tracking ---
    """
    CREATE TABLE IF NOT EXISTS agent_executions (
        execution_id        TEXT PRIMARY KEY,
        agent_id            TEXT NOT NULL,
        triggering_event_id TEXT,
        started_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        ended_at            TIMESTAMPTZ,
        status              TEXT NOT NULL DEFAULT 'active',
        cost_incurred       DOUBLE PRECISION NOT NULL DEFAULT 0.0,
        metadata            TEXT NOT NULL DEFAULT '{}'
    )
    """,

    # --- Event-driven daemon: triage classification rules ---
    """
    CREATE TABLE IF NOT EXISTS triage_rules (
        rule_id               TEXT PRIMARY KEY,
        source_type           TEXT NOT NULL,
        source_instance       TEXT,
        target_agent          TEXT NOT NULL,
        classification_prompt TEXT NOT NULL DEFAULT '',
        forward_threshold     TEXT NOT NULL DEFAULT 'moderate',
        active                BOOLEAN NOT NULL DEFAULT TRUE,
        created_at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        notes                 TEXT NOT NULL DEFAULT ''
    )
    """,

    # --- Event-driven daemon: human notification delivery log ---
    """
    CREATE TABLE IF NOT EXISTS notification_log (
        notification_id     TEXT PRIMARY KEY,
        type                TEXT NOT NULL,
        urgency             TEXT NOT NULL,
        created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        source              TEXT NOT NULL DEFAULT '',
        message             TEXT NOT NULL DEFAULT '',
        available_actions   TEXT NOT NULL DEFAULT '[]',
        delivery_attempts   TEXT NOT NULL DEFAULT '[]',
        resolution_status   TEXT NOT NULL DEFAULT 'pending',
        resolved_at         TIMESTAMPTZ,
        resolved_by         TEXT NOT NULL DEFAULT '',
        resolution_action   TEXT NOT NULL DEFAULT '',
        metadata            TEXT NOT NULL DEFAULT '{}'
    )
    """,

    # --- Event-driven daemon: per-thread agent memory ---
    """
    CREATE TABLE IF NOT EXISTS agent_thread_memory (
        thread_memory_id    TEXT PRIMARY KEY,
        agent_id            TEXT NOT NULL,
        thread_key          TEXT NOT NULL,
        thread_source_type  TEXT NOT NULL,
        first_engaged_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        last_engaged_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        interaction_count   INTEGER NOT NULL DEFAULT 0,
        content             TEXT NOT NULL DEFAULT '[]',
        active              BOOLEAN NOT NULL DEFAULT TRUE,
        metadata            TEXT NOT NULL DEFAULT '{}',
        UNIQUE (agent_id, thread_key)
    )
    """,

    # --- Event-driven daemon: agent long-running task state ---
    """
    CREATE TABLE IF NOT EXISTS agent_tasks (
        task_id                 TEXT PRIMARY KEY,
        agent_id                TEXT NOT NULL,
        goal                    TEXT NOT NULL DEFAULT '',
        plan                    TEXT NOT NULL DEFAULT '',
        progress_notes          TEXT NOT NULL DEFAULT '[]',
        outstanding_questions   TEXT NOT NULL DEFAULT '[]',
        status                  TEXT NOT NULL DEFAULT 'active',
        created_at              TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at              TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        closed_at               TIMESTAMPTZ
    )
    """,

    # --- Event-driven daemon: agent factual memory (key/value) ---
    """
    CREATE TABLE IF NOT EXISTS agent_facts (
        fact_id         TEXT PRIMARY KEY,
        agent_id        TEXT NOT NULL,
        key             TEXT NOT NULL,
        value           TEXT NOT NULL DEFAULT '',
        source          TEXT NOT NULL DEFAULT '',
        confidence      TEXT NOT NULL DEFAULT 'medium',
        created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        verified_at     TIMESTAMPTZ,
        active          BOOLEAN NOT NULL DEFAULT TRUE
    )
    """,

    # --- Source adapters: per-adapter last-seen / cursor state (Phase 4) ---
    """
    CREATE TABLE IF NOT EXISTS adapter_state (
        adapter_name    TEXT NOT NULL,
        instance_key    TEXT NOT NULL,
        state_value     TEXT NOT NULL,
        updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        PRIMARY KEY (adapter_name, instance_key)
    )
    """,

    # --- Triage rule suggestions (Phase 6) — operator pattern-recognition ---
    """
    CREATE TABLE IF NOT EXISTS triage_rule_suggestions (
        suggestion_id              TEXT PRIMARY KEY,
        event_id                   TEXT NOT NULL,
        source_type                TEXT NOT NULL,
        source_instance            TEXT,
        thread_key                 TEXT,
        routed_to_agent_id         TEXT NOT NULL,
        original_triage_decision   TEXT NOT NULL DEFAULT '',
        original_reasoning         TEXT NOT NULL DEFAULT '',
        original_confidence        TEXT NOT NULL DEFAULT '',
        operator_resolution        TEXT NOT NULL DEFAULT 'route_to_agent',
        created_at                 TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,

    # --- Indexes ---
    "CREATE INDEX IF NOT EXISTS idx_bus_target_status ON bus_messages(target_agent, status)",
    "CREATE INDEX IF NOT EXISTS idx_bus_source ON bus_messages(source_agent)",
    "CREATE INDEX IF NOT EXISTS idx_bus_correlation ON bus_messages(correlation_id)",
    "CREATE INDEX IF NOT EXISTS idx_conv_agent ON conversations(agent_id, timestamp)",
    "CREATE INDEX IF NOT EXISTS idx_audit_message ON approval_audit(message_id)",
    "CREATE INDEX IF NOT EXISTS idx_workspace_agent ON workspace_files(agent_id)",
    "CREATE INDEX IF NOT EXISTS idx_usage_agent ON usage_log(agent_id)",
    "CREATE INDEX IF NOT EXISTS idx_usage_timestamp ON usage_log(timestamp)",
    "CREATE INDEX IF NOT EXISTS idx_usage_model ON usage_log(model)",
    "CREATE INDEX IF NOT EXISTS idx_tasks_project ON tasks(project_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_tasks_milestone ON tasks(milestone_id)",
    "CREATE INDEX IF NOT EXISTS idx_tasks_assigned ON tasks(assigned_to)",
    "CREATE INDEX IF NOT EXISTS idx_notes_task ON notes(task_id)",
    "CREATE INDEX IF NOT EXISTS idx_notes_project ON notes(project_id)",
    "CREATE INDEX IF NOT EXISTS idx_milestones_project ON milestones(project_id)",
    "CREATE INDEX IF NOT EXISTS idx_local_tasks_status ON local_tasks(status)",
    "CREATE INDEX IF NOT EXISTS idx_local_tasks_agent ON local_tasks(requesting_agent)",

    # event_log
    "CREATE INDEX IF NOT EXISTS idx_event_log_source_type ON event_log(source_type)",
    "CREATE INDEX IF NOT EXISTS idx_event_log_status ON event_log(processing_status)",
    "CREATE INDEX IF NOT EXISTS idx_event_log_thread_key ON event_log(thread_key)",
    "CREATE INDEX IF NOT EXISTS idx_event_log_received_at ON event_log(received_at)",
    (
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_event_log_dedup "
        "ON event_log(source_type, source_dedup_key) "
        "WHERE source_dedup_key IS NOT NULL"
    ),

    # dispatch_rules
    "CREATE INDEX IF NOT EXISTS idx_dispatch_rules_source ON dispatch_rules(source_type, source_instance)",
    "CREATE INDEX IF NOT EXISTS idx_dispatch_rules_active ON dispatch_rules(active)",

    # schedules
    "CREATE INDEX IF NOT EXISTS idx_schedules_next_fire ON schedules(next_fire_at)",
    "CREATE INDEX IF NOT EXISTS idx_schedules_enabled ON schedules(enabled)",

    # agent_executions
    "CREATE INDEX IF NOT EXISTS idx_agent_executions_agent ON agent_executions(agent_id)",
    "CREATE INDEX IF NOT EXISTS idx_agent_executions_status ON agent_executions(status)",
    "CREATE INDEX IF NOT EXISTS idx_agent_executions_started ON agent_executions(started_at)",

    # triage_rules
    "CREATE INDEX IF NOT EXISTS idx_triage_rules_source ON triage_rules(source_type, source_instance)",
    "CREATE INDEX IF NOT EXISTS idx_triage_rules_active ON triage_rules(active)",

    # notification_log
    "CREATE INDEX IF NOT EXISTS idx_notification_log_status ON notification_log(resolution_status)",
    "CREATE INDEX IF NOT EXISTS idx_notification_log_created ON notification_log(created_at)",
    "CREATE INDEX IF NOT EXISTS idx_notification_log_urgency ON notification_log(urgency)",

    # agent_thread_memory
    "CREATE INDEX IF NOT EXISTS idx_thread_memory_agent ON agent_thread_memory(agent_id)",
    "CREATE INDEX IF NOT EXISTS idx_thread_memory_last_engaged ON agent_thread_memory(last_engaged_at)",
    "CREATE INDEX IF NOT EXISTS idx_thread_memory_active ON agent_thread_memory(active)",

    # agent_tasks
    "CREATE INDEX IF NOT EXISTS idx_agent_tasks_agent ON agent_tasks(agent_id, status)",

    # agent_facts
    "CREATE INDEX IF NOT EXISTS idx_agent_facts_agent ON agent_facts(agent_id, active)",

    # triage_rule_suggestions (Phase 6)
    "CREATE INDEX IF NOT EXISTS idx_triage_suggestions_created ON triage_rule_suggestions(created_at DESC)",

    # mind_map_nodes — tree traversal by (map, parent)
    "CREATE INDEX IF NOT EXISTS idx_mind_map_nodes_map_parent ON mind_map_nodes(map_id, parent_id)",
]


def _is_qt_event_loop() -> bool:
    """Return True when running inside QtAsyncio's event loop.

    QtAsyncio doesn't implement create_connection(), which asyncpg needs
    for TCP connections. We detect this to route DB calls to a background
    thread with a standard SelectorEventLoop instead.
    """
    try:
        loop = asyncio.get_running_loop()
        return type(loop).__name__ == "QAsyncioEventLoop"
    except RuntimeError:
        return False


class Database:
    """Async PostgreSQL database manager with connection pooling.

    Under standard asyncio (CLI, tests), calls run directly on the
    running loop. Under QtAsyncio (GUI), all asyncpg I/O is dispatched
    to a background thread with a SelectorEventLoop, because Qt's event
    loop doesn't implement create_connection().

    Callers should use the helper methods rather than pool.acquire():

        row  = await db.fetchrow("SELECT ... WHERE id = $1", some_id)
        rows = await db.fetch("SELECT ...", ...)
        await db.execute("INSERT ...", ...)

    """

    def __init__(self, dsn: str | None = None):
        self.dsn = dsn or os.environ.get("AGORA_DATABASE_URL", DEFAULT_DSN)
        self._pool: asyncpg.Pool | None = None

        # Background thread for QtAsyncio compatibility
        self._bg_loop: asyncio.AbstractEventLoop | None = None
        self._bg_thread: threading.Thread | None = None

    # -----------------------------------------------------------------
    # Background loop management (QtAsyncio compatibility)
    # -----------------------------------------------------------------

    def _ensure_bg_loop(self) -> None:
        """Start a background thread with a standard asyncio SelectorEventLoop.

        Called lazily when we detect we're running under QtAsyncio.
        Safe to call multiple times — only creates the thread once.
        """
        if self._bg_loop is not None:
            return

        self._bg_loop = asyncio.SelectorEventLoop()

        def _run():
            asyncio.set_event_loop_policy(asyncio.DefaultEventLoopPolicy())
            asyncio.set_event_loop(self._bg_loop)
            self._bg_loop.run_forever()

        self._bg_thread = threading.Thread(
            target=_run,
            daemon=True,
            name="agora-db",
        )
        self._bg_thread.start()
        logger.debug("Started database background thread")

    async def _dispatch(self, coro):
        """Run a coroutine on the background loop and await the result.

        If no background loop is active (standard asyncio), runs the
        coroutine directly on the current loop.
        """
        if self._bg_loop is None:
            return await coro
        future = asyncio.run_coroutine_threadsafe(coro, self._bg_loop)
        return await asyncio.wrap_future(future)

    # -----------------------------------------------------------------
    # Lifecycle
    # -----------------------------------------------------------------

    async def connect(self) -> asyncpg.Pool:
        """Create the connection pool and ensure schema exists."""
        if _is_qt_event_loop():
            self._ensure_bg_loop()

        async def _do_connect():
            pool = await asyncpg.create_pool(
                self.dsn,
                min_size=5,
                max_size=20,
                command_timeout=60,
            )
            async with pool.acquire() as conn:
                for statement in SCHEMA_SQL:
                    await conn.execute(statement)
            return pool

        self._pool = await self._dispatch(_do_connect())
        logger.info("Database connected: %s (pool: 5–20)", self._dsn_display())
        return self._pool

    def _dsn_display(self) -> str:
        """Mask password in DSN for logging."""
        # Simple masking: postgresql://user:****@host/db
        if "@" in self.dsn:
            prefix, rest = self.dsn.split("@", 1)
            if ":" in prefix:
                parts = prefix.rsplit(":", 1)
                return f"{parts[0]}:****@{rest}"
        return self.dsn

    async def close(self) -> None:
        """Close the connection pool gracefully."""
        if self._pool:
            await self._dispatch(self._pool.close())
            self._pool = None
            logger.info("Database pool closed")
        if self._bg_loop is not None:
            self._bg_loop.call_soon_threadsafe(self._bg_loop.stop)
            self._bg_thread = None
            self._bg_loop = None

    def close_sync(self) -> None:
        """Force-close the pool during shutdown.

        Used in shutdown paths where the asyncio event loop may already
        be tearing down (e.g., Qt application exit). Calls terminate()
        which closes all connections immediately without waiting.
        """
        if self._pool is None:
            return

        pool = self._pool
        self._pool = None

        try:
            pool.terminate()
        except Exception:
            pass  # Best-effort during shutdown

        logger.info("Database pool terminated (sync)")

    @property
    def pool(self) -> asyncpg.Pool:
        """Get the active connection pool, raising if not connected."""
        if self._pool is None:
            raise RuntimeError("Database not connected. Call connect() first.")
        return self._pool

    # -----------------------------------------------------------------
    # SQL helper methods — use these instead of pool.acquire() directly
    # -----------------------------------------------------------------

    async def execute(self, query: str, *args: Any) -> str:
        """Execute a DML statement (INSERT/UPDATE/DELETE). Returns status string."""
        async def _do():
            async with self._pool.acquire() as conn:
                return await conn.execute(query, *args)
        return await self._dispatch(_do())

    async def fetch(self, query: str, *args: Any) -> list:
        """Execute a SELECT and return all rows."""
        async def _do():
            async with self._pool.acquire() as conn:
                return await conn.fetch(query, *args)
        return await self._dispatch(_do())

    async def fetchrow(self, query: str, *args: Any) -> Any | None:
        """Execute a SELECT and return the first row, or None."""
        async def _do():
            async with self._pool.acquire() as conn:
                return await conn.fetchrow(query, *args)
        return await self._dispatch(_do())

    async def fetchval(self, query: str, *args: Any, column: int = 0) -> Any | None:
        """Execute a SELECT and return a single value from the first row."""
        async def _do():
            async with self._pool.acquire() as conn:
                return await conn.fetchval(query, *args, column=column)
        return await self._dispatch(_do())

    async def transaction(self, fn: Any) -> Any:
        """Run ``await fn(conn)`` inside a single connection + transaction.

        ``fn`` is an async callable receiving one asyncpg connection; it
        may issue several statements that all commit or roll back
        together. Routed through the same background-loop dispatch as the
        other helpers, so it is QtAsyncio-safe. Used for multi-statement
        mutations that must be atomic — e.g. mind-map sibling renumbering
        under concurrent agent edits.
        """
        async def _do():
            async with self._pool.acquire() as conn:
                async with conn.transaction():
                    return await fn(conn)
        return await self._dispatch(_do())

    # -----------------------------------------------------------------
    # Conversation watermark queries — F3 (open-mic live reply display)
    #
    # The GUI's ChatWidget polls the conversations table at ~1.5 s
    # cadence while OPEN_MIC is active because the agent's reply text
    # never transits Unmute (only the spoken channel does) and is
    # therefore not visible on the audio-service event stream. The
    # idx_conv_agent index (agent_id, timestamp) keeps both queries
    # cheap; PRIMARY KEY id is implicitly indexed by Postgres.
    # -----------------------------------------------------------------

    async def get_latest_conversation_id(
        self, agent_id: str,
    ) -> int | None:
        """Return the MAX(id) of conversations for ``agent_id``, or
        ``None`` if the agent has no history yet. Used by the GUI to
        initialise its poll watermark after :func:`load_history`."""
        return await self.fetchval(
            "SELECT MAX(id) FROM conversations WHERE agent_id = $1",
            agent_id,
        )

    async def get_conversation_since(
        self, agent_id: str, after_id: int | None,
    ) -> list[dict[str, Any]]:
        """Return every conversation row for ``agent_id`` with id
        strictly greater than ``after_id``, oldest first.

        When ``after_id`` is ``None`` (no watermark yet), returns the
        full history — callers that don't want that should initialise
        the watermark first via :meth:`get_latest_conversation_id`.

        Each row is a dict with ``id``, ``role``, ``content``,
        ``timestamp`` keys. ``metadata`` is intentionally NOT included
        — the GUI's display path doesn't need attachment context (it
        renders the conversation text only), and excluding it keeps
        the row size small at the ~1.5 s poll cadence.
        """
        watermark = -1 if after_id is None else after_id
        rows = await self.fetch(
            """SELECT id, role, content, timestamp
               FROM conversations
               WHERE agent_id = $1 AND id > $2
               ORDER BY id ASC""",
            agent_id, watermark,
        )
        return [dict(r) for r in rows]

    async def cleanup_test(self) -> None:
        """Drop all tables — used by test fixtures for clean isolation.

        WARNING: This deletes all data. Only call in test environments.
        """
        tables = [
            "reports", "notes", "tasks", "milestones",
            "mind_map_nodes", "mind_maps",
            "adapter_state",
            "triage_rule_suggestions",
            "agent_facts", "agent_tasks", "agent_thread_memory",
            "notification_log", "triage_rules", "agent_executions",
            "schedules", "dispatch_rules", "event_log",
            "local_tasks", "usage_log", "conversations", "workspace_files",
            "agent_instructions", "approval_audit", "bus_messages",
            "mcp_registry", "agents",
        ]
        async with self._pool.acquire() as conn:
            for table in tables:
                await conn.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
            # Drop custom types
            await conn.execute("DROP TYPE IF EXISTS message_type_enum CASCADE")
            await conn.execute("DROP TYPE IF EXISTS delivery_status_enum CASCADE")
        logger.info("Test cleanup: all tables dropped")

    async def __aenter__(self) -> Database:
        await self.connect()
        return self

    async def __aexit__(self, *args) -> None:
        await self.close()
