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

"""Tests for the DigestAdapter (Phase 6, Prompt 5).

All MCP calls are mocked — no live microsoft-mcp required.

======================================================================
MCP SEND-EMAIL TOOL SCHEMA CORRECTIONS
======================================================================

Verified against microsoft-mcp @ 2026-04-20 (tools.py:289). No
deviations from the assumed schema — Phase 6 Prompt 5's original
assumption of ``send_email(account_id, to, subject, body)`` matches
the real tool. Additional optional args exist but we don't use them:

    send_email(
        account_id: str,
        to: str | list[str],
        subject: str,
        body: str,
        cc: str | list[str] | None = None,
        attachments: str | list[str] | None = None,
    ) -> dict[str, str]   # {"status": "sent"} on success

No ``bcc`` argument exists on the real tool. The adapter passes a
single-string ``to`` (the notifications.yaml teams_user value) and
omits ``cc`` / ``attachments``.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from agora.agents.digest_adapter import DigestAdapter
from agora.agents.email_adapter import LastSeenStore
from agora.core.event_log import EventLog
from agora.core.notification_config import NotificationConfig
from agora.core.notifications import (
    NotificationManager,
    NotificationRequest,
    NotificationType,
    NotificationUrgency,
)


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def event_log(db):
    return EventLog(db)


@pytest.fixture
def manager(db):
    return NotificationManager(db)


@pytest.fixture
def last_sent_store(db):
    return LastSeenStore(db, "digest")


def _make_mcp_caller(response):
    calls: list[tuple[str, dict]] = []
    if not isinstance(response, str):
        response = json.dumps(response)

    async def _call(tool_name: str, args: dict) -> str:
        calls.append((tool_name, args))
        return response

    _call.calls = calls  # type: ignore[attr-defined]
    return _call


def _make_failing_mcp_caller(exc: Exception):
    calls: list[tuple[str, dict]] = []

    async def _call(tool_name: str, args: dict) -> str:
        calls.append((tool_name, args))
        raise exc

    _call.calls = calls  # type: ignore[attr-defined]
    return _call


async def _seed_digest_notification(
    manager: NotificationManager,
    *,
    message: str,
    metadata: dict | None = None,
    created_at: datetime | None = None,
) -> NotificationRequest:
    req = NotificationRequest(
        type=NotificationType.DIGEST,
        urgency=NotificationUrgency.DIGEST,
        message=message,
        metadata=metadata or {},
    )
    if created_at is not None:
        req.created_at = created_at
    return await manager.create(req)


def _make_adapter(
    db,
    manager: NotificationManager,
    last_sent_store: LastSeenStore,
    *,
    mcp_response=None,
    mcp_exception: Exception | None = None,
    teams_user: str = "ops@example.com",
    teams_enabled: bool = False,
) -> tuple[DigestAdapter, object]:
    if mcp_exception is not None:
        mcp = _make_failing_mcp_caller(mcp_exception)
    else:
        mcp = _make_mcp_caller(
            mcp_response if mcp_response is not None else {"status": "sent"},
        )
    cfg = NotificationConfig(
        teams_enabled=teams_enabled,
        teams_user=teams_user,
    )
    adapter = DigestAdapter(
        db=db,
        notifications=manager,
        notification_config=cfg,
        mcp_tool_caller=mcp,
        account_id="test-account-id",
        last_sent_store=last_sent_store,
    )
    return adapter, mcp


# ---------------------------------------------------------------------------
# Base contracts
# ---------------------------------------------------------------------------


class TestBaseContract:
    def test_source_type_schedule(self):
        assert DigestAdapter.name == "digest"
        assert DigestAdapter.mode == "pull"

    def test_ingest_raises(self, db, manager, last_sent_store):
        adapter, _ = _make_adapter(db, manager, last_sent_store)
        with pytest.raises(NotImplementedError):
            adapter.ingest({"anything": "here"})


# ---------------------------------------------------------------------------
# poll() — happy paths and no-op
# ---------------------------------------------------------------------------


class TestPoll:
    async def test_zero_notifications_no_mcp_call(
        self, db, manager, last_sent_store, event_log,
    ):
        adapter, mcp = _make_adapter(db, manager, last_sent_store)
        count = await adapter.poll(event_log)
        assert count == 0
        assert mcp.calls == []

    async def test_three_notifications_since_last_sent(
        self, db, manager, last_sent_store, event_log,
    ):
        a = await _seed_digest_notification(
            manager, message="wake: alpha-em completed 3 tasks",
        )
        b = await _seed_digest_notification(
            manager, message="wake: beta-em completed 1 task",
        )
        c = await _seed_digest_notification(
            manager, message="no route for email:unknown@example.com",
            metadata={
                "source_type": "email",
                "source_instance": "unknown@example.com",
                "no_route_reason": "no_agent_configured",
            },
        )

        adapter, mcp = _make_adapter(db, manager, last_sent_store)
        count = await adapter.poll(event_log)
        assert count == 3

        assert len(mcp.calls) == 1
        tool_name, args = mcp.calls[0]
        assert tool_name == "send_email"
        assert args["account_id"] == "test-account-id"
        assert args["to"] == "ops@example.com"
        assert args["subject"].startswith("Agora digest — ")
        # Each notification's message should appear in the body.
        for notif in (a, b, c):
            assert notif.message in args["body"]

        # Cursor advanced.
        advanced = await last_sent_store.get("last-sent-at")
        assert advanced is not None

        # All three rows bulk-acknowledged.
        for notif in (a, b, c):
            row = await db.fetchrow(
                "SELECT resolution_status FROM notification_log "
                "WHERE notification_id = $1",
                notif.notification_id,
            )
            assert row["resolution_status"] == "acknowledged"

    async def test_incremental_cursor(
        self, db, manager, last_sent_store, event_log,
    ):
        """Five total rows, cursor set just before rows 4+5. MCP should
        receive exactly two rows, older three left alone."""
        now = datetime.now(UTC)
        older_ids: list[str] = []
        for i in range(3):
            notif = await _seed_digest_notification(
                manager, message=f"old-{i}",
            )
            # Backdate to five minutes ago.
            backdated = now - timedelta(minutes=5 + i)
            await db.execute(
                "UPDATE notification_log SET created_at = $1 "
                "WHERE notification_id = $2",
                backdated, notif.notification_id,
            )
            older_ids.append(notif.notification_id)

        # Cursor between old and new.
        cursor = (now - timedelta(minutes=2)).isoformat()
        await last_sent_store.set("last-sent-at", cursor)

        new_a = await _seed_digest_notification(manager, message="new-a")
        new_b = await _seed_digest_notification(manager, message="new-b")

        adapter, mcp = _make_adapter(db, manager, last_sent_store)
        count = await adapter.poll(event_log)
        assert count == 2

        assert len(mcp.calls) == 1
        body = mcp.calls[0][1]["body"]
        assert "new-a" in body
        assert "new-b" in body
        assert "old-0" not in body

        # Older rows still pending (untouched).
        for nid in older_ids:
            row = await db.fetchrow(
                "SELECT resolution_status FROM notification_log "
                "WHERE notification_id = $1", nid,
            )
            assert row["resolution_status"] == "pending"

        # New rows acknowledged.
        for notif in (new_a, new_b):
            row = await db.fetchrow(
                "SELECT resolution_status FROM notification_log "
                "WHERE notification_id = $1", notif.notification_id,
            )
            assert row["resolution_status"] == "acknowledged"


# ---------------------------------------------------------------------------
# MCP failure modes
# ---------------------------------------------------------------------------


class TestMCPFailures:
    async def test_mcp_raises_leaves_cursor_unadvanced(
        self, db, manager, last_sent_store, event_log,
    ):
        notif = await _seed_digest_notification(manager, message="will-retry")

        adapter, mcp = _make_adapter(
            db, manager, last_sent_store,
            mcp_exception=RuntimeError("mcp died"),
        )
        count = await adapter.poll(event_log)
        assert count == 0
        assert len(mcp.calls) == 1

        assert await last_sent_store.get("last-sent-at") is None
        row = await db.fetchrow(
            "SELECT resolution_status FROM notification_log "
            "WHERE notification_id = $1", notif.notification_id,
        )
        assert row["resolution_status"] == "pending"

    async def test_mcp_error_response_treated_as_failure(
        self, db, manager, last_sent_store, event_log,
    ):
        notif = await _seed_digest_notification(
            manager, message="error-retry",
        )
        adapter, mcp = _make_adapter(
            db, manager, last_sent_store,
            mcp_response={"error": "rate limit"},
        )
        count = await adapter.poll(event_log)
        assert count == 0

        assert await last_sent_store.get("last-sent-at") is None
        row = await db.fetchrow(
            "SELECT resolution_status FROM notification_log "
            "WHERE notification_id = $1", notif.notification_id,
        )
        assert row["resolution_status"] == "pending"

    async def test_mcp_unknown_status_treated_as_failure(
        self, db, manager, last_sent_store, event_log,
    ):
        notif = await _seed_digest_notification(
            manager, message="weird",
        )
        adapter, _ = _make_adapter(
            db, manager, last_sent_store,
            mcp_response={"status": "queued"},
        )
        count = await adapter.poll(event_log)
        assert count == 0
        row = await db.fetchrow(
            "SELECT resolution_status FROM notification_log "
            "WHERE notification_id = $1", notif.notification_id,
        )
        assert row["resolution_status"] == "pending"

    async def test_mcp_non_json_treated_as_failure(
        self, db, manager, last_sent_store, event_log,
    ):
        notif = await _seed_digest_notification(
            manager, message="non-json",
        )
        adapter, _ = _make_adapter(
            db, manager, last_sent_store,
            mcp_response="not json at all",
        )
        count = await adapter.poll(event_log)
        assert count == 0
        row = await db.fetchrow(
            "SELECT resolution_status FROM notification_log "
            "WHERE notification_id = $1", notif.notification_id,
        )
        assert row["resolution_status"] == "pending"


# ---------------------------------------------------------------------------
# Body format (Section 8.5)
# ---------------------------------------------------------------------------


class TestBodyFormat:
    async def test_section_headings_and_activity_counts(
        self, db, manager, last_sent_store, event_log,
    ):
        # Seed at least one digest row and one row of each
        # aggregation-table type so the counts are non-zero.
        await _seed_digest_notification(manager, message="silent-win")

        # agent_executions — one completed execution
        await db.execute(
            """
            INSERT INTO agent_executions (
                execution_id, agent_id, status, started_at, cost_incurred
            ) VALUES ($1, $2, $3, NOW(), $4)
            """,
            "exec-1", "agent-a", "completed", 0.0,
        )
        # bus_messages — one read
        await db.execute(
            """
            INSERT INTO bus_messages (
                message_id, message_type, source_agent, target_agent,
                subject, content, status, created_at
            ) VALUES ($1, $2, $3, $4, $5, $6, $7, NOW())
            """,
            "bus-1", "query", "agent-a", "agent-b",
            "subj", "content", "read",
        )
        # event_log — one dispatched
        await db.execute(
            """
            INSERT INTO event_log (
                event_id, source_type, source_instance, received_at,
                processing_status
            ) VALUES ($1, $2, $3, NOW(), $4)
            """,
            "evt-1", "email", "ceo@example.com", "dispatched",
        )
        # usage_log — $0.42
        await db.execute(
            """
            INSERT INTO usage_log (
                agent_id, model, timestamp,
                input_tokens, output_tokens, cost_usd
            ) VALUES ($1, $2, NOW(), $3, $4, $5)
            """,
            "agent-a", "claude-sonnet-4-5", 100, 50, 0.42,
        )

        adapter, mcp = _make_adapter(db, manager, last_sent_store)
        count = await adapter.poll(event_log)
        assert count == 1

        body = mcp.calls[0][1]["body"]
        assert "Activity summary" in body
        assert "Needs attention" in body
        assert "Silent successes" in body
        # Counts should reflect the seeded rows.
        assert "1 agent wake-up" in body
        assert "1 delivered bus message" in body
        assert "1 dispatched event" in body
        assert "$0.42" in body

    async def test_no_route_in_needs_attention(
        self, db, manager, last_sent_store, event_log,
    ):
        await _seed_digest_notification(
            manager, message="no route for email:x@y.com",
            metadata={
                "source_type": "email",
                "source_instance": "x@y.com",
                "no_route_reason": "no_agent_configured",
            },
        )
        await _seed_digest_notification(
            manager, message="quiet success",
            metadata={"source_type": "discord"},
        )

        adapter, mcp = _make_adapter(db, manager, last_sent_store)
        await adapter.poll(event_log)
        body = mcp.calls[0][1]["body"]

        attention_idx = body.find("Needs attention")
        silent_idx = body.find("Silent successes")
        no_route_idx = body.find("no route for email:x@y.com")
        silent_msg_idx = body.find("quiet success")

        assert attention_idx < no_route_idx < silent_idx < silent_msg_idx


# ---------------------------------------------------------------------------
# Teams fallback (Phase 6+ placeholder)
# ---------------------------------------------------------------------------


class TestTeamsFallback:
    async def test_teams_enabled_still_sends_email_in_phase_6(
        self, db, manager, last_sent_store, event_log,
    ):
        """The teams_enabled branch is a TODO for the Teams MCP
        session; Phase 6 Prompt 5 sends via email regardless."""
        await _seed_digest_notification(
            manager, message="teams-enabled but email still sent",
        )
        adapter, mcp = _make_adapter(
            db, manager, last_sent_store,
            teams_enabled=True,
        )
        count = await adapter.poll(event_log)
        assert count == 1
        assert len(mcp.calls) == 1
        tool_name, _ = mcp.calls[0]
        assert tool_name == "send_email"
