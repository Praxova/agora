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

"""Tests for Phase 6 Prompt 6 — the notification expiration scan.

Section 8.7 defines three policies:
  - approvals expire at 48h (default) → bus message rejected with
    reason='approval_timeout'.
  - escalations expire at 168h (default) → notification row only.
  - digest never individually expires.

Coverage:
  - Each policy at the just-expired / just-not-expired boundary.
  - Custom expiration values via NotificationConfig.
  - Bus-rejection failure doesn't block notification expiration.
  - Already-resolved rows are not re-processed.
  - Dispatcher tick integration.
"""

from __future__ import annotations

import asyncio
import importlib
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from agora.core.agent_executions import AgentExecutionManager
from agora.core.bus import MessageBus
from agora.core.dispatch_rules import DispatchRuleManager
from agora.core.dispatcher import Dispatcher
from agora.core.event_log import EventLog
from agora.core.models import (
    BusMessage,
    DeliveryStatus,
    MessageType,
)
from agora.core.notification_config import NotificationConfig
from agora.core.notifications import (
    NotificationManager,
    NotificationRequest,
    NotificationType,
    NotificationUrgency,
)
from agora.core.registry import AgentRegistry


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def bus(db):
    return MessageBus(db)


@pytest.fixture
def event_log(db):
    return EventLog(db)


@pytest.fixture
def dispatch_rules(db):
    return DispatchRuleManager(db)


@pytest.fixture
def executions(db):
    return AgentExecutionManager(db)


@pytest.fixture
async def registry(db):
    return AgentRegistry(db)


async def _seed_notification(
    manager: NotificationManager,
    *,
    notification_type: NotificationType,
    urgency: NotificationUrgency,
    created_at: datetime,
    source: str = "",
    message: str = "test",
    resolution_status: str = "pending",
) -> NotificationRequest:
    """Seed a notification via .create() then backdate + re-status it.

    Using .create() first gives us the proper INSERT + all column
    defaults; the UPDATE is just pushing the row into the shape the
    test needs to exercise expiration.
    """
    req = await manager.create(NotificationRequest(
        type=notification_type,
        urgency=urgency,
        source=source,
        message=message,
    ))
    await manager._db.execute(
        """
        UPDATE notification_log
           SET created_at = $1, resolution_status = $2
         WHERE notification_id = $3
        """,
        created_at, resolution_status, req.notification_id,
    )
    return req


async def _seed_pending_approval_bus_message(bus: MessageBus) -> BusMessage:
    msg = BusMessage(
        message_type=MessageType.QUERY,
        source_agent="agent-a",
        target_agent="agent-b",
        subject="awaiting approval",
        content="draft",
    )
    msg.status = DeliveryStatus.PENDING_APPROVAL
    await bus.publish(msg)
    return msg


async def _fetch_notification(db, notification_id: str):
    return await db.fetchrow(
        "SELECT * FROM notification_log WHERE notification_id = $1",
        notification_id,
    )


# ---------------------------------------------------------------------------
# 1-2. Approval expiration boundary
# ---------------------------------------------------------------------------


class TestApprovalExpiration:
    async def test_expires_past_48h(self, db, bus):
        now = datetime.now(UTC)
        mgr = NotificationManager(db, bus=bus)
        bus_msg = await _seed_pending_approval_bus_message(bus)
        notif = await _seed_notification(
            mgr,
            notification_type=NotificationType.APPROVAL,
            urgency=NotificationUrgency.NORMAL,
            created_at=now - timedelta(hours=49),
            source=bus_msg.message_id,
        )

        counts = await mgr.scan_expirations(now=now)
        assert counts == {"approvals_expired": 1, "escalations_expired": 0}

        row = await _fetch_notification(db, notif.notification_id)
        assert row["resolution_status"] == "expired"
        assert row["resolved_by"] == "system:expired"
        assert row["resolution_action"] == "approval_timeout"
        assert row["resolved_at"] is not None

        bus_row = await db.fetchrow(
            "SELECT status FROM bus_messages WHERE message_id = $1",
            bus_msg.message_id,
        )
        assert bus_row["status"] == "rejected"

        audit = await db.fetchrow(
            "SELECT action, reason FROM approval_audit "
            "WHERE message_id = $1",
            bus_msg.message_id,
        )
        assert audit["action"] == "rejected"
        assert audit["reason"] == "approval_timeout"

    async def test_not_yet_expired_at_47h(self, db, bus):
        now = datetime.now(UTC)
        mgr = NotificationManager(db, bus=bus)
        bus_msg = await _seed_pending_approval_bus_message(bus)
        notif = await _seed_notification(
            mgr,
            notification_type=NotificationType.APPROVAL,
            urgency=NotificationUrgency.NORMAL,
            created_at=now - timedelta(hours=47),
            source=bus_msg.message_id,
        )

        counts = await mgr.scan_expirations(now=now)
        assert counts == {"approvals_expired": 0, "escalations_expired": 0}

        row = await _fetch_notification(db, notif.notification_id)
        assert row["resolution_status"] == "pending"

        bus_row = await db.fetchrow(
            "SELECT status FROM bus_messages WHERE message_id = $1",
            bus_msg.message_id,
        )
        assert bus_row["status"] == "pending_approval"


# ---------------------------------------------------------------------------
# 3-4. Escalation expiration boundary
# ---------------------------------------------------------------------------


class TestEscalationExpiration:
    async def test_expires_past_168h(self, db):
        now = datetime.now(UTC)
        mgr = NotificationManager(db)
        notif = await _seed_notification(
            mgr,
            notification_type=NotificationType.ESCALATION,
            urgency=NotificationUrgency.NORMAL,
            created_at=now - timedelta(hours=169),
            source="event-abc",
        )

        counts = await mgr.scan_expirations(now=now)
        assert counts == {"approvals_expired": 0, "escalations_expired": 1}

        row = await _fetch_notification(db, notif.notification_id)
        assert row["resolution_status"] == "expired"
        assert row["resolution_action"] == "escalation_timeout"
        assert row["resolved_by"] == "system:expired"

    async def test_not_yet_expired_at_167h(self, db):
        now = datetime.now(UTC)
        mgr = NotificationManager(db)
        notif = await _seed_notification(
            mgr,
            notification_type=NotificationType.ESCALATION,
            urgency=NotificationUrgency.NORMAL,
            created_at=now - timedelta(hours=167),
            source="event-abc",
        )

        counts = await mgr.scan_expirations(now=now)
        assert counts == {"approvals_expired": 0, "escalations_expired": 0}

        row = await _fetch_notification(db, notif.notification_id)
        assert row["resolution_status"] == "pending"


# ---------------------------------------------------------------------------
# 5. Digest never expires
# ---------------------------------------------------------------------------


class TestDigestNeverExpires:
    async def test_ancient_digest_untouched(self, db):
        now = datetime.now(UTC)
        mgr = NotificationManager(db)
        notif = await _seed_notification(
            mgr,
            notification_type=NotificationType.DIGEST,
            urgency=NotificationUrgency.DIGEST,
            created_at=now - timedelta(days=30),
            message="ancient digest row",
        )

        counts = await mgr.scan_expirations(now=now)
        assert counts == {"approvals_expired": 0, "escalations_expired": 0}

        row = await _fetch_notification(db, notif.notification_id)
        assert row["resolution_status"] == "pending"


# ---------------------------------------------------------------------------
# 6. Custom expiration values
# ---------------------------------------------------------------------------


class TestCustomExpirationValues:
    async def test_one_hour_cutoff(self, db, bus):
        now = datetime.now(UTC)
        cfg = NotificationConfig(
            approval_expiration_hours=1,
            escalation_expiration_hours=168,
        )
        mgr = NotificationManager(db, config=cfg, bus=bus)
        bus_msg = await _seed_pending_approval_bus_message(bus)
        notif = await _seed_notification(
            mgr,
            notification_type=NotificationType.APPROVAL,
            urgency=NotificationUrgency.NORMAL,
            created_at=now - timedelta(minutes=90),
            source=bus_msg.message_id,
        )

        counts = await mgr.scan_expirations(now=now)
        assert counts["approvals_expired"] == 1

        row = await _fetch_notification(db, notif.notification_id)
        assert row["resolution_status"] == "expired"


# ---------------------------------------------------------------------------
# 7. Bus rejection failure does not block
# ---------------------------------------------------------------------------


class TestBusRejectionFailure:
    async def test_notification_still_expires(self, db, bus):
        now = datetime.now(UTC)
        failing_bus = AsyncMock(spec=MessageBus)
        failing_bus.reject_message = AsyncMock(
            side_effect=RuntimeError("bus exploded"),
        )
        mgr = NotificationManager(db, bus=failing_bus)
        notif = await _seed_notification(
            mgr,
            notification_type=NotificationType.APPROVAL,
            urgency=NotificationUrgency.NORMAL,
            created_at=now - timedelta(hours=49),
            source="bus-abc",
        )

        counts = await mgr.scan_expirations(now=now)
        assert counts["approvals_expired"] == 1

        row = await _fetch_notification(db, notif.notification_id)
        assert row["resolution_status"] == "expired"
        assert row["resolution_action"] == "approval_timeout"
        failing_bus.reject_message.assert_called_once_with(
            "bus-abc", reason="approval_timeout",
        )

    async def test_no_bus_wired_still_expires_notification(self, db):
        """A manager without a bus can still expire approvals — the
        notification row transition is load-bearing, the bus reject
        is best-effort."""
        now = datetime.now(UTC)
        mgr = NotificationManager(db)  # no bus
        notif = await _seed_notification(
            mgr,
            notification_type=NotificationType.APPROVAL,
            urgency=NotificationUrgency.NORMAL,
            created_at=now - timedelta(hours=49),
            source="bus-abc",
        )

        counts = await mgr.scan_expirations(now=now)
        assert counts["approvals_expired"] == 1

        row = await _fetch_notification(db, notif.notification_id)
        assert row["resolution_status"] == "expired"


# ---------------------------------------------------------------------------
# 8. Resolved rows not re-processed
# ---------------------------------------------------------------------------


class TestResolvedRowsSkipped:
    async def test_resolved_row_not_re_expired(self, db):
        now = datetime.now(UTC)
        mgr = NotificationManager(db)
        notif = await _seed_notification(
            mgr,
            notification_type=NotificationType.APPROVAL,
            urgency=NotificationUrgency.NORMAL,
            created_at=now - timedelta(hours=100),
            source="bus-abc",
            resolution_status="resolved",
        )
        # Backfill the resolution_action / resolved_by so we can detect
        # stomping if the scan touches this row.
        await db.execute(
            """
            UPDATE notification_log
               SET resolution_action = 'approve',
                   resolved_by = 'alice',
                   resolved_at = $1
             WHERE notification_id = $2
            """,
            now - timedelta(hours=80), notif.notification_id,
        )

        counts = await mgr.scan_expirations(now=now)
        assert counts == {"approvals_expired": 0, "escalations_expired": 0}

        row = await _fetch_notification(db, notif.notification_id)
        assert row["resolution_status"] == "resolved"
        assert row["resolution_action"] == "approve"
        assert row["resolved_by"] == "alice"

    async def test_already_expired_row_not_touched(self, db):
        now = datetime.now(UTC)
        mgr = NotificationManager(db)
        notif = await _seed_notification(
            mgr,
            notification_type=NotificationType.ESCALATION,
            urgency=NotificationUrgency.NORMAL,
            created_at=now - timedelta(hours=200),
            source="event-abc",
            resolution_status="expired",
        )
        counts = await mgr.scan_expirations(now=now)
        assert counts == {"approvals_expired": 0, "escalations_expired": 0}


# ---------------------------------------------------------------------------
# 9. Return value counts
# ---------------------------------------------------------------------------


class TestReturnCounts:
    async def test_mixed_batch(self, db, bus):
        now = datetime.now(UTC)
        mgr = NotificationManager(db, bus=bus)
        # 2 expired approvals
        for _ in range(2):
            bus_msg = await _seed_pending_approval_bus_message(bus)
            await _seed_notification(
                mgr,
                notification_type=NotificationType.APPROVAL,
                urgency=NotificationUrgency.NORMAL,
                created_at=now - timedelta(hours=49),
                source=bus_msg.message_id,
            )
        # 1 non-expired approval
        bus_msg = await _seed_pending_approval_bus_message(bus)
        await _seed_notification(
            mgr,
            notification_type=NotificationType.APPROVAL,
            urgency=NotificationUrgency.NORMAL,
            created_at=now - timedelta(hours=1),
            source=bus_msg.message_id,
        )
        # 3 expired escalations
        for _ in range(3):
            await _seed_notification(
                mgr,
                notification_type=NotificationType.ESCALATION,
                urgency=NotificationUrgency.NORMAL,
                created_at=now - timedelta(hours=200),
                source=f"event-{uuid.uuid4()}",
            )
        # 1 digest (never expires)
        await _seed_notification(
            mgr,
            notification_type=NotificationType.DIGEST,
            urgency=NotificationUrgency.DIGEST,
            created_at=now - timedelta(hours=200),
        )

        counts = await mgr.scan_expirations(now=now)
        assert counts == {"approvals_expired": 2, "escalations_expired": 3}


# ---------------------------------------------------------------------------
# 10. Dispatcher integration
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _reset_flags(monkeypatch):
    yield
    for env in (
        "AGORA_ENABLE_EVENT_SYSTEM",
        "AGORA_ENABLE_DISPATCHER",
    ):
        monkeypatch.delenv(env, raising=False)
    from agora.core import config as config_module
    importlib.reload(config_module)


def _enable_dispatcher(monkeypatch) -> None:
    monkeypatch.setenv("AGORA_ENABLE_EVENT_SYSTEM", "1")
    monkeypatch.setenv("AGORA_ENABLE_DISPATCHER", "1")
    from agora.core import config as config_module
    importlib.reload(config_module)


class TestDispatcherIntegration:
    async def test_tick_expires_stale_approval(
        self, db, bus, event_log, registry, dispatch_rules,
        executions, monkeypatch,
    ):
        _enable_dispatcher(monkeypatch)
        now = datetime.now(UTC)
        mgr = NotificationManager(db, bus=bus)

        bus_msg = await _seed_pending_approval_bus_message(bus)
        notif = await _seed_notification(
            mgr,
            notification_type=NotificationType.APPROVAL,
            urgency=NotificationUrgency.NORMAL,
            created_at=now - timedelta(hours=49),
            source=bus_msg.message_id,
        )

        dispatcher = Dispatcher(
            db=db,
            event_log=event_log,
            bus=bus,
            registry=registry,
            dispatch_rules=dispatch_rules,
            executions=executions,
            notifications=mgr,
            poll_interval=0.2,
        )

        try:
            await dispatcher.start()
            # Give the initial tick plus a scheduled tick a chance.
            deadline = asyncio.get_event_loop().time() + 5.0
            while asyncio.get_event_loop().time() < deadline:
                row = await _fetch_notification(db, notif.notification_id)
                if row["resolution_status"] == "expired":
                    break
                await asyncio.sleep(0.1)
        finally:
            await dispatcher.stop()

        row = await _fetch_notification(db, notif.notification_id)
        assert row["resolution_status"] == "expired"
        assert row["resolution_action"] == "approval_timeout"

        bus_row = await db.fetchrow(
            "SELECT status FROM bus_messages WHERE message_id = $1",
            bus_msg.message_id,
        )
        assert bus_row["status"] == "rejected"
