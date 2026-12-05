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

"""Tests for Phase 6 Prompt 1 notification subsystem foundations.

Covers: NotificationManager.create across every (type × urgency) combo,
the on_new_notification callback contract, the teams_notify stub,
read-path helpers, delivery-attempt bookkeeping, NotificationConfig
defaults and loader precedence, NotificationRouting + AgentConfig
wiring, and the ENABLE_NOTIFICATIONS feature flag.
"""

from __future__ import annotations

import importlib
import json
import logging
from pathlib import Path

import pytest

from agora.core.models import AgentConfig, NotificationRouting
from agora.core.notification_config import (
    NotificationConfig,
    load_notification_config,
)
from agora.core.notifications import (
    NotificationManager,
    NotificationRequest,
    NotificationResolutionStatus,
    NotificationType,
    NotificationUrgency,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def manager(db):
    return NotificationManager(db)


@pytest.fixture
def manager_with_callback(db):
    """NotificationManager that records each callback invocation."""
    received: list[NotificationRequest] = []

    def _cb(req: NotificationRequest) -> None:
        received.append(req)

    mgr = NotificationManager(db, on_new_notification=_cb)
    return mgr, received


def _write_yaml(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")


# ---------------------------------------------------------------------------
# NotificationManager.create — every (type × urgency) combo
# ---------------------------------------------------------------------------


class TestCreate:
    async def test_approval_immediate(self, manager):
        req = NotificationRequest(
            type=NotificationType.APPROVAL,
            urgency=NotificationUrgency.IMMEDIATE,
            source="bus-123",
            message="Send this tweet?",
            available_actions=["approve", "reject", "edit"],
        )
        saved = await manager.create(req)
        assert saved.notification_id == req.notification_id
        fetched = await manager.get(req.notification_id)
        assert fetched is not None
        assert fetched.type == NotificationType.APPROVAL.value
        assert fetched.urgency == NotificationUrgency.IMMEDIATE.value
        assert fetched.source == "bus-123"
        assert fetched.available_actions == ["approve", "reject", "edit"]

    async def test_approval_normal(self, manager):
        req = NotificationRequest(
            type=NotificationType.APPROVAL,
            urgency=NotificationUrgency.NORMAL,
            source="bus-124",
            message="Review this draft?",
        )
        await manager.create(req)
        fetched = await manager.get(req.notification_id)
        assert fetched.urgency == NotificationUrgency.NORMAL.value

    async def test_escalation_normal(self, manager):
        req = NotificationRequest(
            type=NotificationType.ESCALATION,
            urgency=NotificationUrgency.NORMAL,
            source="event-42",
            message="No-route event",
        )
        await manager.create(req)
        fetched = await manager.get(req.notification_id)
        assert fetched.type == NotificationType.ESCALATION.value
        assert fetched.urgency == NotificationUrgency.NORMAL.value

    async def test_escalation_digest(self, manager):
        req = NotificationRequest(
            type=NotificationType.ESCALATION,
            urgency=NotificationUrgency.DIGEST,
            source="event-43",
            message="Roll this one into the daily digest",
        )
        await manager.create(req)
        fetched = await manager.get(req.notification_id)
        assert fetched.urgency == NotificationUrgency.DIGEST.value

    async def test_digest_digest(self, manager):
        req = NotificationRequest(
            type=NotificationType.DIGEST,
            urgency=NotificationUrgency.DIGEST,
            source="digest-seed",
            message="Digest entry",
        )
        await manager.create(req)
        fetched = await manager.get(req.notification_id)
        assert fetched.type == NotificationType.DIGEST.value
        assert fetched.urgency == NotificationUrgency.DIGEST.value

    async def test_persists_resolution_status_pending(self, manager, db):
        req = NotificationRequest(
            type=NotificationType.APPROVAL,
            urgency=NotificationUrgency.NORMAL,
        )
        await manager.create(req)
        row = await db.fetchrow(
            "SELECT resolution_status FROM notification_log "
            "WHERE notification_id = $1",
            req.notification_id,
        )
        assert row["resolution_status"] == (
            NotificationResolutionStatus.PENDING.value
        )

    async def test_metadata_and_actions_roundtrip(self, manager):
        req = NotificationRequest(
            type=NotificationType.APPROVAL,
            urgency=NotificationUrgency.IMMEDIATE,
            available_actions=["approve", "reject"],
            metadata={"bus_message_id": "m1", "nested": {"k": 1}},
        )
        await manager.create(req)
        fetched = await manager.get(req.notification_id)
        assert fetched.available_actions == ["approve", "reject"]
        assert fetched.metadata == {"bus_message_id": "m1", "nested": {"k": 1}}


# ---------------------------------------------------------------------------
# on_new_notification callback
# ---------------------------------------------------------------------------


class TestCallback:
    async def test_callback_fires_on_immediate(self, manager_with_callback):
        mgr, received = manager_with_callback
        req = NotificationRequest(
            type=NotificationType.APPROVAL,
            urgency=NotificationUrgency.IMMEDIATE,
        )
        await mgr.create(req)
        assert len(received) == 1
        assert received[0].notification_id == req.notification_id

    async def test_callback_fires_on_normal(self, manager_with_callback):
        mgr, received = manager_with_callback
        req = NotificationRequest(
            type=NotificationType.ESCALATION,
            urgency=NotificationUrgency.NORMAL,
        )
        await mgr.create(req)
        assert len(received) == 1

    async def test_callback_skipped_on_digest(self, manager_with_callback):
        mgr, received = manager_with_callback
        req = NotificationRequest(
            type=NotificationType.DIGEST,
            urgency=NotificationUrgency.DIGEST,
        )
        await mgr.create(req)
        assert received == []

    async def test_callback_exception_does_not_block_persistence(self, db):
        def _boom(req: NotificationRequest) -> None:
            raise RuntimeError("callback crashed")

        mgr = NotificationManager(db, on_new_notification=_boom)
        req = NotificationRequest(
            type=NotificationType.APPROVAL,
            urgency=NotificationUrgency.IMMEDIATE,
        )
        # Must NOT raise — the row must still be persisted.
        await mgr.create(req)
        fetched = await mgr.get(req.notification_id)
        assert fetched is not None


# ---------------------------------------------------------------------------
# teams_notify stub
# ---------------------------------------------------------------------------


class TestTeamsNotify:
    def test_disabled_no_info_log(self, db, caplog):
        mgr = NotificationManager(
            db, config=NotificationConfig(teams_enabled=False),
        )
        with caplog.at_level(logging.INFO, logger="agora.core.notifications"):
            mgr.teams_notify(
                user="op@example.com",
                message="hi",
                structured_actions=[{"label": "approve"}],
            )
        teams_info = [
            r for r in caplog.records
            if r.levelno == logging.INFO and "[teams stub]" in r.getMessage()
        ]
        assert teams_info == []

    def test_enabled_emits_info(self, db, caplog):
        mgr = NotificationManager(
            db,
            config=NotificationConfig(
                teams_enabled=True, teams_user="op@example.com",
            ),
        )
        with caplog.at_level(logging.INFO, logger="agora.core.notifications"):
            mgr.teams_notify(
                user="op@example.com",
                message="needs approval",
                structured_actions=[{"label": "approve"}, {"label": "reject"}],
            )
        teams_info = [
            r for r in caplog.records
            if r.levelno == logging.INFO and "[teams stub]" in r.getMessage()
        ]
        assert len(teams_info) == 1
        msg = teams_info[0].getMessage()
        assert "op@example.com" in msg
        assert "actions=2" in msg

    def test_never_raises(self, db):
        mgr = NotificationManager(
            db, config=NotificationConfig(teams_enabled=True),
        )
        # Should not raise even with None actions.
        mgr.teams_notify(user="op", message="x", structured_actions=None)
        mgr.teams_notify(user="op", message="x")

    async def test_immediate_urgency_fires_stub(self, db, caplog):
        mgr = NotificationManager(
            db, config=NotificationConfig(teams_enabled=True, teams_user="op"),
        )
        req = NotificationRequest(
            type=NotificationType.APPROVAL,
            urgency=NotificationUrgency.IMMEDIATE,
            message="needs approval",
            available_actions=["approve"],
        )
        with caplog.at_level(logging.INFO, logger="agora.core.notifications"):
            await mgr.create(req)
        teams_info = [
            r for r in caplog.records
            if r.levelno == logging.INFO and "[teams stub]" in r.getMessage()
        ]
        assert len(teams_info) == 1


# ---------------------------------------------------------------------------
# Read paths
# ---------------------------------------------------------------------------


class TestReadPaths:
    async def _seed(self, manager):
        reqs = [
            NotificationRequest(
                type=NotificationType.APPROVAL,
                urgency=NotificationUrgency.IMMEDIATE,
                source="bus-1",
            ),
            NotificationRequest(
                type=NotificationType.APPROVAL,
                urgency=NotificationUrgency.NORMAL,
                source="bus-2",
            ),
            NotificationRequest(
                type=NotificationType.ESCALATION,
                urgency=NotificationUrgency.NORMAL,
                source="event-1",
            ),
            NotificationRequest(
                type=NotificationType.DIGEST,
                urgency=NotificationUrgency.DIGEST,
                source="event-2",
            ),
        ]
        for r in reqs:
            await manager.create(r)
        return reqs

    async def test_get_unknown_returns_none(self, manager):
        assert await manager.get("does-not-exist") is None

    async def test_list_pending_no_filter(self, manager):
        await self._seed(manager)
        rows = await manager.list_pending()
        assert len(rows) == 4

    async def test_list_pending_type_filter(self, manager):
        await self._seed(manager)
        approvals = await manager.list_pending(type=NotificationType.APPROVAL)
        assert len(approvals) == 2
        assert all(r.type == NotificationType.APPROVAL.value for r in approvals)

    async def test_list_pending_respects_limit(self, manager):
        await self._seed(manager)
        rows = await manager.list_pending(limit=2)
        assert len(rows) == 2

    async def test_list_pending_desc_by_created_at(self, manager):
        reqs = await self._seed(manager)
        rows = await manager.list_pending()
        ids = [r.notification_id for r in rows]
        # The last seeded row should appear first.
        assert ids[0] == reqs[-1].notification_id

    async def test_list_pending_skips_resolved(self, manager, db):
        reqs = await self._seed(manager)
        await db.execute(
            "UPDATE notification_log SET resolution_status = 'resolved' "
            "WHERE notification_id = $1",
            reqs[0].notification_id,
        )
        rows = await manager.list_pending()
        assert len(rows) == 3
        assert reqs[0].notification_id not in {r.notification_id for r in rows}

    async def test_list_by_source(self, manager):
        reqs = await self._seed(manager)
        rows = await manager.list_by_source("bus-1")
        assert len(rows) == 1
        assert rows[0].notification_id == reqs[0].notification_id

        rows = await manager.list_by_source("does-not-exist")
        assert rows == []

    async def test_count_unresolved_no_filter(self, manager, db):
        reqs = await self._seed(manager)
        # All 4 pending → count 4.
        assert await manager.count_unresolved() == 4
        # Acknowledge one — still counted.
        await db.execute(
            "UPDATE notification_log SET resolution_status = 'acknowledged' "
            "WHERE notification_id = $1",
            reqs[0].notification_id,
        )
        assert await manager.count_unresolved() == 4
        # Resolve one — drops to 3.
        await db.execute(
            "UPDATE notification_log SET resolution_status = 'resolved' "
            "WHERE notification_id = $1",
            reqs[1].notification_id,
        )
        assert await manager.count_unresolved() == 3

    async def test_count_unresolved_type_filter(self, manager):
        await self._seed(manager)
        assert await manager.count_unresolved(
            type=NotificationType.APPROVAL,
        ) == 2
        assert await manager.count_unresolved(
            type=NotificationType.ESCALATION,
        ) == 1
        assert await manager.count_unresolved(
            type=NotificationType.DIGEST,
        ) == 1


# ---------------------------------------------------------------------------
# Delivery-attempt bookkeeping
# ---------------------------------------------------------------------------


class TestDeliveryAttempts:
    async def test_append_without_clobber(self, manager, db):
        req = NotificationRequest(
            type=NotificationType.APPROVAL,
            urgency=NotificationUrgency.IMMEDIATE,
        )
        await manager.create(req)

        await manager.mark_delivery_attempt(
            req.notification_id, channel="gui", status="delivered",
        )
        await manager.mark_delivery_attempt(
            req.notification_id, channel="teams", status="skipped",
        )

        row = await db.fetchrow(
            "SELECT delivery_attempts FROM notification_log "
            "WHERE notification_id = $1",
            req.notification_id,
        )
        attempts = json.loads(row["delivery_attempts"])
        assert len(attempts) == 2
        assert attempts[0]["channel"] == "gui"
        assert attempts[0]["status"] == "delivered"
        assert "attempted_at" in attempts[0]
        assert attempts[1]["channel"] == "teams"
        assert attempts[1]["status"] == "skipped"

    async def test_unknown_id_is_noop(self, manager):
        # Must not raise.
        await manager.mark_delivery_attempt(
            "does-not-exist", channel="gui", status="delivered",
        )


# ---------------------------------------------------------------------------
# NotificationConfig defaults + loader
# ---------------------------------------------------------------------------


class TestNotificationConfigDefaults:
    def test_bare_construction_matches_section_8_8(self):
        cfg = NotificationConfig()
        assert cfg.teams_enabled is False
        assert cfg.teams_user == ""
        assert cfg.digest_schedule == "30 7 * * *"
        assert cfg.normal_to_immediate_escalation_hours == 4
        assert cfg.approval_expiration_hours == 48
        assert cfg.escalation_expiration_hours == 168


class TestNotificationConfigLoader:
    def test_missing_file_returns_defaults(self, tmp_path, monkeypatch):
        for env in (
            "AGORA_NOTIFICATIONS_TEAMS_ENABLED",
            "AGORA_NOTIFICATIONS_TEAMS_USER",
            "AGORA_NOTIFICATIONS_DIGEST_SCHEDULE",
            "AGORA_NOTIFICATIONS_NORMAL_TO_IMMEDIATE_HOURS",
            "AGORA_NOTIFICATIONS_APPROVAL_EXPIRATION_HOURS",
            "AGORA_NOTIFICATIONS_ESCALATION_EXPIRATION_HOURS",
        ):
            monkeypatch.delenv(env, raising=False)
        cfg = load_notification_config(tmp_path / "nope.yaml")
        assert cfg == NotificationConfig()

    def test_malformed_yaml_returns_defaults(self, tmp_path, monkeypatch):
        for env in (
            "AGORA_NOTIFICATIONS_TEAMS_ENABLED",
            "AGORA_NOTIFICATIONS_TEAMS_USER",
        ):
            monkeypatch.delenv(env, raising=False)
        bad = tmp_path / "notifications.yaml"
        _write_yaml(bad, "teams_enabled: [unterminated")
        cfg = load_notification_config(bad)
        assert cfg.teams_enabled is False

    def test_top_level_not_mapping_returns_defaults(self, tmp_path, monkeypatch):
        for env in ("AGORA_NOTIFICATIONS_TEAMS_ENABLED",):
            monkeypatch.delenv(env, raising=False)
        bad = tmp_path / "notifications.yaml"
        _write_yaml(bad, "- just\n- a\n- list\n")
        cfg = load_notification_config(bad)
        assert cfg == NotificationConfig()

    def test_yaml_values_override_defaults(self, tmp_path, monkeypatch):
        for env in (
            "AGORA_NOTIFICATIONS_TEAMS_ENABLED",
            "AGORA_NOTIFICATIONS_TEAMS_USER",
            "AGORA_NOTIFICATIONS_DIGEST_SCHEDULE",
            "AGORA_NOTIFICATIONS_NORMAL_TO_IMMEDIATE_HOURS",
            "AGORA_NOTIFICATIONS_APPROVAL_EXPIRATION_HOURS",
            "AGORA_NOTIFICATIONS_ESCALATION_EXPIRATION_HOURS",
        ):
            monkeypatch.delenv(env, raising=False)
        good = tmp_path / "notifications.yaml"
        _write_yaml(good, (
            "teams_enabled: true\n"
            "teams_user: alice@example.com\n"
            "digest_schedule: '0 9 * * 1-5'\n"
            "normal_to_immediate_escalation_hours: 6\n"
            "approval_expiration_hours: 24\n"
            "escalation_expiration_hours: 72\n"
        ))
        cfg = load_notification_config(good)
        assert cfg.teams_enabled is True
        assert cfg.teams_user == "alice@example.com"
        assert cfg.digest_schedule == "0 9 * * 1-5"
        assert cfg.normal_to_immediate_escalation_hours == 6
        assert cfg.approval_expiration_hours == 24
        assert cfg.escalation_expiration_hours == 72

    def test_env_override_wins_over_yaml(self, tmp_path, monkeypatch):
        good = tmp_path / "notifications.yaml"
        _write_yaml(good, (
            "teams_enabled: false\n"
            "teams_user: yaml@example.com\n"
            "approval_expiration_hours: 48\n"
        ))
        monkeypatch.setenv("AGORA_NOTIFICATIONS_TEAMS_ENABLED", "1")
        monkeypatch.setenv("AGORA_NOTIFICATIONS_TEAMS_USER", "env@example.com")
        monkeypatch.setenv(
            "AGORA_NOTIFICATIONS_APPROVAL_EXPIRATION_HOURS", "24",
        )
        cfg = load_notification_config(good)
        assert cfg.teams_enabled is True
        assert cfg.teams_user == "env@example.com"
        assert cfg.approval_expiration_hours == 24

    def test_invalid_int_env_ignored(self, tmp_path, monkeypatch):
        monkeypatch.setenv(
            "AGORA_NOTIFICATIONS_APPROVAL_EXPIRATION_HOURS", "not-a-number",
        )
        cfg = load_notification_config(tmp_path / "nope.yaml")
        # Falls back to default.
        assert cfg.approval_expiration_hours == 48


# ---------------------------------------------------------------------------
# NotificationRouting + AgentConfig wiring
# ---------------------------------------------------------------------------


class TestNotificationRouting:
    def test_defaults(self):
        r = NotificationRouting()
        assert r.approval_urgency == "normal"
        assert r.escalation_urgency == "normal"

    def test_accepts_allowed_values(self):
        r = NotificationRouting(
            approval_urgency="immediate", escalation_urgency="digest",
        )
        assert r.approval_urgency == "immediate"
        assert r.escalation_urgency == "digest"

    def test_agent_config_without_routing(self):
        agent = AgentConfig(
            agent_id="x",
            name="X",
            description="",
            capabilities=[],
            system_prompt="",
        )
        assert agent.notification is None

    def test_agent_config_with_routing(self):
        agent = AgentConfig(
            agent_id="marketing-manager",
            name="Marketing Manager",
            description="",
            capabilities=[],
            system_prompt="",
            notification=NotificationRouting(
                approval_urgency="immediate",
                escalation_urgency="normal",
            ),
        )
        assert agent.notification is not None
        assert agent.notification.approval_urgency == "immediate"


def test_notification_routing_exported_from_agora_core():
    from agora.core import NotificationRouting as Exported
    assert Exported is NotificationRouting


# ---------------------------------------------------------------------------
# ENABLE_NOTIFICATIONS feature flag
# ---------------------------------------------------------------------------


class TestEnableNotificationsFlag:
    def test_defaults_false(self, monkeypatch):
        monkeypatch.delenv("AGORA_ENABLE_NOTIFICATIONS", raising=False)
        from agora.core import config as config_module
        reloaded = importlib.reload(config_module)
        assert reloaded.ENABLE_NOTIFICATIONS is False
        assert reloaded.paths.enable_notifications is False

    def test_enabled_when_env_is_1(self, monkeypatch):
        monkeypatch.setenv("AGORA_ENABLE_NOTIFICATIONS", "1")
        from agora.core import config as config_module
        reloaded = importlib.reload(config_module)
        assert reloaded.ENABLE_NOTIFICATIONS is True
        assert reloaded.paths.enable_notifications is True

    def test_other_values_false(self, monkeypatch):
        monkeypatch.setenv("AGORA_ENABLE_NOTIFICATIONS", "true")
        from agora.core import config as config_module
        reloaded = importlib.reload(config_module)
        assert reloaded.ENABLE_NOTIFICATIONS is False

    def test_notifications_config_path_resolves(self):
        from agora.core import config as config_module
        assert (
            config_module.paths.notifications_config_path
            == config_module.NOTIFICATIONS_CONFIG_PATH
        )
