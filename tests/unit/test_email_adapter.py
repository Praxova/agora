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

"""Tests for the EmailAdapter (Phase 4, Prompt 2 — corrected in Prompt 5).

All MCP calls are mocked — no live microsoft-mcp required. See the
"MCP TOOL SCHEMA CORRECTIONS" block at the top of
``test_adapter_manager.py`` for the list of changes relative to the
Prompt 2 shape.

Real microsoft-mcp ``list_emails`` return shape (used here):

    [
        {
            "id": "<Graph message id>",
            "subject": "...",
            "from": {"emailAddress": {"name": "...", "address": "..."}},
            "toRecipients": [...],
            "receivedDateTime": "2026-01-01T10:00:00Z",
            "hasAttachments": False,
            "body": {"contentType": "html", "content": "..."},
            "conversationId": "<thread id>",
            "isRead": False,
        },
        ...
    ]
"""

from __future__ import annotations

import asyncio
import importlib
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from agora.agents.email_adapter import (
    EmailAdapter,
    LastSeenStore,
)
from agora.core.agent_executions import AgentExecutionManager
from agora.core.bus import MessageBus
from agora.core.dispatch_rules import DispatchRuleManager
from agora.core.dispatcher import Dispatcher
from agora.core.event_log import EventLog
from agora.core.models import (
    EventEnvelope,
    EventPriority,
    EventProcessingStatus,
    EventSourceType,
)
from agora.core.registry import AgentRegistry


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


def _make_mcp_caller(response):
    calls: list[tuple[str, dict]] = []
    if not isinstance(response, str):
        response = json.dumps(response)

    async def _call(tool_name: str, args: dict) -> str:
        calls.append((tool_name, args))
        return response

    _call.calls = calls  # type: ignore[attr-defined]
    return _call


def _graph_message(
    *,
    id: str,
    subject: str = "Hello",
    conversation_id: str | None = None,
    received_at: str | None = "2026-01-01T10:00:00Z",
    from_address: str = "alice@example.com",
    body: str = "body",
) -> dict:
    """Build a Graph message dict matching the real list_emails shape."""
    out: dict[str, Any] = {
        "id": id,
        "subject": subject,
        "from": {
            "emailAddress": {"name": from_address, "address": from_address},
        },
        "toRecipients": [],
        "hasAttachments": False,
        "body": {"contentType": "text", "content": body},
        "isRead": False,
    }
    if conversation_id is not None:
        out["conversationId"] = conversation_id
    if received_at is not None:
        out["receivedDateTime"] = received_at
    return out


@pytest.fixture
def last_seen(db):
    return LastSeenStore(db, "email")


@pytest.fixture
def event_log(db):
    return EventLog(db)


@pytest.fixture
def adapter_factory(last_seen):
    def _make(
        mcp_caller,
        *,
        mailbox="ceo@example.com",
        account_id="acct-1",
        max_messages_per_poll=20,
        folder="inbox",
    ):
        return EmailAdapter(
            source_instance=mailbox,
            account_id=account_id,
            mcp_tool_caller=mcp_caller,
            last_seen_store=last_seen,
            max_messages_per_poll=max_messages_per_poll,
            folder=folder,
        )
    return _make


# ---------------------------------------------------------------------------
# ingest()
# ---------------------------------------------------------------------------


class TestIngest:
    def test_conversation_id_used_as_thread_key(self, adapter_factory):
        adapter = adapter_factory(_make_mcp_caller([]))
        raw = _graph_message(id="graph-abc", conversation_id="conv-1")
        env = adapter.ingest(raw)
        assert env.thread_key == "conv-1"
        assert env.metadata["source_dedup_key"] == "email:graph-abc"
        assert env.source_type == EventSourceType.EMAIL
        assert env.source_instance == "ceo@example.com"
        assert env.priority == EventPriority.NORMAL
        assert env.payload == raw

    def test_missing_conversation_id_yields_none_thread_key(
        self, adapter_factory,
    ):
        adapter = adapter_factory(_make_mcp_caller([]))
        raw = _graph_message(id="graph-abc", conversation_id=None)
        env = adapter.ingest(raw)
        assert env.thread_key is None

    def test_received_datetime_parsed_into_origin_at(self, adapter_factory):
        adapter = adapter_factory(_make_mcp_caller([]))
        env = adapter.ingest(_graph_message(
            id="graph-a", received_at="2026-03-15T14:30:00Z",
        ))
        assert env.origin_at == datetime(2026, 3, 15, 14, 30, 0, tzinfo=UTC)

    def test_missing_received_datetime_is_none(self, adapter_factory):
        adapter = adapter_factory(_make_mcp_caller([]))
        env = adapter.ingest(_graph_message(id="graph-a", received_at=None))
        assert env.origin_at is None

    def test_sender_address_surfaced_in_metadata(self, adapter_factory):
        adapter = adapter_factory(_make_mcp_caller([]))
        env = adapter.ingest(_graph_message(
            id="graph-a", from_address="sender@example.com",
        ))
        assert env.metadata["from_address"] == "sender@example.com"
        assert env.metadata["subject"] == "Hello"

    def test_missing_id_gets_stable_placeholder(self, adapter_factory):
        adapter = adapter_factory(_make_mcp_caller([]))
        raw = {"subject": "no id"}
        env = adapter.ingest(raw)
        assert env.metadata["source_dedup_key"] == "email:no-id"


# ---------------------------------------------------------------------------
# poll()
# ---------------------------------------------------------------------------


class TestPoll:
    async def test_happy_path_two_messages(
        self, db, event_log, adapter_factory, last_seen,
    ):
        messages = [
            _graph_message(id="m1", received_at="2026-01-01T10:00:00Z"),
            _graph_message(id="m2", received_at="2026-01-01T11:00:00Z"),
        ]
        mcp = _make_mcp_caller(messages)
        adapter = adapter_factory(mcp)

        inserted = await adapter.poll(event_log)
        assert inserted == 2

        rows = await db.fetch(
            "SELECT * FROM event_log WHERE source_type = $1", "email",
        )
        assert len(rows) == 2

        # Cursor advanced to the newest receivedDateTime.
        cursor = await last_seen.get("ceo@example.com")
        assert cursor is not None
        assert cursor.startswith("2026-01-01T11:00:00")

        # MCP call used the real list_emails arg shape.
        assert mcp.calls == [
            ("list_emails", {
                "account_id": "acct-1",
                "folder": "inbox",
                "limit": 20,
                "include_body": True,
            }),
        ]

    async def test_cursor_filters_older_messages(
        self, db, event_log, adapter_factory, last_seen,
    ):
        # Seed the cursor to an explicit "since" value.
        await last_seen.set("ceo@example.com", "2026-01-01T10:30:00+00:00")

        mcp = _make_mcp_caller([
            _graph_message(id="old", received_at="2026-01-01T09:00:00Z"),
            _graph_message(id="boundary", received_at="2026-01-01T10:30:00Z"),
            _graph_message(id="new", received_at="2026-01-01T12:00:00Z"),
        ])
        adapter = adapter_factory(mcp)
        inserted = await adapter.poll(event_log)

        # Only "new" passes the cursor (> last_seen, strict).
        assert inserted == 1
        rows = await db.fetch(
            "SELECT payload FROM event_log WHERE source_type = 'email'",
        )
        assert len(rows) == 1

    async def test_dedup_same_id_twice_inserts_once(
        self, db, event_log, adapter_factory,
    ):
        msg = _graph_message(id="dup", received_at="2026-01-01T10:00:00Z")
        # First poll inserts; the cursor advances.
        first = await adapter_factory(_make_mcp_caller([msg])).poll(event_log)
        assert first == 1
        # Second adapter with a NEW message at the same timestamp: even
        # though the cursor wouldn't block it (strict >), the existing
        # Graph id collides on the partial unique index.
        second_adapter = adapter_factory(_make_mcp_caller([
            _graph_message(id="dup", received_at="2026-01-01T10:30:00Z"),
        ]))
        second = await second_adapter.poll(event_log)
        assert second == 0

    async def test_error_response_short_circuits(
        self, db, event_log, adapter_factory,
    ):
        mcp = _make_mcp_caller({"error": "graph timeout"})
        adapter = adapter_factory(mcp)
        assert await adapter.poll(event_log) == 0
        count = await db.fetchval(
            "SELECT COUNT(*) FROM event_log WHERE source_type = 'email'",
        )
        assert count == 0

    async def test_non_json_short_circuits(
        self, db, event_log, adapter_factory,
    ):
        mcp = _make_mcp_caller("<<not json>>")
        adapter = adapter_factory(mcp)
        assert await adapter.poll(event_log) == 0

    async def test_mcp_raises(self, db, event_log, adapter_factory):
        async def _raise(name, args):
            raise RuntimeError("mcp crashed")
        adapter = adapter_factory(_raise)
        assert await adapter.poll(event_log) == 0

    async def test_empty_list(self, db, event_log, adapter_factory):
        assert await adapter_factory(_make_mcp_caller([])).poll(event_log) == 0

    async def test_limit_cap_respected_and_arg_forwarded(
        self, db, event_log, adapter_factory,
    ):
        msgs = [
            _graph_message(
                id=f"m{i}",
                received_at=f"2026-01-01T{i:02d}:00:00Z"
                if i < 24
                else "2026-01-02T00:00:00Z",
            )
            for i in range(25)
        ]
        mcp = _make_mcp_caller(msgs)
        adapter = adapter_factory(mcp, max_messages_per_poll=20)
        inserted = await adapter.poll(event_log)
        assert inserted == 20
        assert mcp.calls[0][1]["limit"] == 20


# ---------------------------------------------------------------------------
# LastSeenStore
# ---------------------------------------------------------------------------


class TestLastSeenStore:
    async def test_get_none_before_set(self, last_seen):
        assert await last_seen.get("ceo@example.com") is None

    async def test_set_then_get_round_trip(self, last_seen):
        await last_seen.set("ceo@example.com", "2026-01-15T12:00:00Z")
        assert await last_seen.get("ceo@example.com") == (
            "2026-01-15T12:00:00Z"
        )

    async def test_set_overwrites(self, last_seen):
        await last_seen.set("ceo@example.com", "old")
        await last_seen.set("ceo@example.com", "new")
        assert await last_seen.get("ceo@example.com") == "new"

    async def test_isolation_by_instance_key(self, last_seen):
        await last_seen.set("ceo@example.com", "a")
        await last_seen.set("cto@example.com", "b")
        assert await last_seen.get("ceo@example.com") == "a"
        assert await last_seen.get("cto@example.com") == "b"


# ---------------------------------------------------------------------------
# Dispatcher integration — adapter:<name> carve-out invokes poll()
# ---------------------------------------------------------------------------


def _enable_dispatcher(monkeypatch) -> None:
    monkeypatch.setenv("AGORA_ENABLE_DISPATCHER", "1")
    from agora.core import config as config_module
    importlib.reload(config_module)


@pytest.fixture(autouse=True)
def reset_flag_after_test(monkeypatch):
    yield
    monkeypatch.delenv("AGORA_ENABLE_DISPATCHER", raising=False)
    from agora.core import config as config_module
    importlib.reload(config_module)


async def _wait_for_status_change(
    db, event_id: str, *, timeout: float = 5.0,
) -> str:
    deadline = asyncio.get_event_loop().time() + timeout
    row = None
    while asyncio.get_event_loop().time() < deadline:
        row = await db.fetchrow(
            "SELECT processing_status FROM event_log WHERE event_id = $1",
            event_id,
        )
        if row and row["processing_status"] != "received":
            return row["processing_status"]
        await asyncio.sleep(0.05)
    return row["processing_status"] if row else "missing"


class TestDispatcherIntegration:
    async def test_poll_event_routes_to_email_adapter(
        self, db, event_log, adapter_factory, monkeypatch,
    ):
        _enable_dispatcher(monkeypatch)

        mcp = _make_mcp_caller([
            _graph_message(id="routed", received_at="2026-01-01T10:00:00Z"),
        ])
        adapter = adapter_factory(mcp)

        poll_event = await event_log.insert(EventEnvelope(
            source_type=EventSourceType.SCHEDULE,
            source_instance="email-poll-ceo",
            intended_agent=f"adapter:{adapter.name}",
        ))

        bus = MessageBus(db)
        registry = AgentRegistry(db)
        dispatch_rules = DispatchRuleManager(db)
        executions = AgentExecutionManager(db)

        dispatcher = Dispatcher(
            db=db,
            event_log=event_log,
            bus=bus,
            registry=registry,
            dispatch_rules=dispatch_rules,
            executions=executions,
            poll_interval=0.2,
            adapters={adapter.name: adapter},
        )
        try:
            await dispatcher.start()
            status = await _wait_for_status_change(db, poll_event.event_id)
        finally:
            await dispatcher.stop()

        assert status == "processed"
        assert len(mcp.calls) == 1
        content_rows = await db.fetch(
            "SELECT * FROM event_log WHERE source_type = 'email'",
        )
        assert len(content_rows) == 1
