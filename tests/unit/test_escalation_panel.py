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

"""Tests for EscalationPanel (Phase 6 Prompt 4).

Per the prompt: no live Qt rendering tests — these exercise the
widget's data-shape path and internal submit handlers with mocked
manager + registry.
"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

pytest.importorskip("PySide6.QtWidgets")

from PySide6.QtWidgets import QApplication  # noqa: E402

from agora.core.models import AgentConfig  # noqa: E402
from agora.core.notifications import (  # noqa: E402
    NotificationRequest,
    NotificationType,
    NotificationUrgency,
)
from agora.ui.widgets.escalation_panel import (  # noqa: E402
    EscalationPanel,
    is_triage_backed,
)


# ---------------------------------------------------------------------------
# QApplication fixture
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_manager(pending: list[NotificationRequest] | None = None):
    mgr = MagicMock()
    mgr.list_pending = AsyncMock(return_value=pending or [])
    mgr.resolve_route_to_agent = AsyncMock(
        return_value=_make_notification(),
    )
    mgr.resolve_handle_personally = AsyncMock(
        return_value=_make_notification(),
    )
    mgr.resolve_drop = AsyncMock(
        return_value=_make_notification(),
    )
    return mgr


def _make_registry(agents: list[AgentConfig] | None = None):
    reg = MagicMock()
    reg.list_agents = MagicMock(return_value=agents or [])
    return reg


def _make_agent(agent_id: str) -> AgentConfig:
    return AgentConfig(
        agent_id=agent_id, name=agent_id, description="",
        capabilities=[], system_prompt="",
    )


def _make_notification(
    *,
    metadata: dict | None = None,
    message: str = "test escalation",
    urgency: NotificationUrgency = NotificationUrgency.NORMAL,
) -> NotificationRequest:
    return NotificationRequest(
        type=NotificationType.ESCALATION,
        urgency=urgency,
        source="event-123",
        message=message,
        available_actions=[
            "route_to_agent", "handle_personally", "drop",
        ],
        metadata=metadata or {
            "source_type": "discord",
            "source_instance": "chan-1",
        },
        created_at=datetime.now(UTC),
    )


# ---------------------------------------------------------------------------
# is_triage_backed helper
# ---------------------------------------------------------------------------


class TestIsTriageBacked:
    def test_triage_rule_id_visible(self):
        assert is_triage_backed({"triage_rule_id": "rule-123"}) is True

    def test_triage_decision_visible(self):
        assert is_triage_backed({"triage_decision": "escalate"}) is True

    def test_triage_confidence_visible(self):
        assert is_triage_backed({"triage_confidence": "low"}) is True

    def test_none_hidden(self):
        assert is_triage_backed(None) is False

    def test_empty_hidden(self):
        assert is_triage_backed({}) is False

    def test_no_route_hidden(self):
        """A no-route digest escalation carries source_type + no_route_reason
        but NO triage metadata — checkbox must stay hidden."""
        assert is_triage_backed({
            "source_type": "email",
            "no_route_reason": "no_agent_configured",
        }) is False


# ---------------------------------------------------------------------------
# EscalationPanel
# ---------------------------------------------------------------------------


class TestRefresh:
    def test_refresh_calls_list_pending(self, qapp):
        notif = _make_notification()
        mgr = _make_manager(pending=[notif])
        reg = _make_registry()

        panel = EscalationPanel(manager=mgr, registry=reg)
        import asyncio
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(panel._refresh())
        finally:
            loop.close()

        mgr.list_pending.assert_called()
        call_kwargs = mgr.list_pending.call_args.kwargs
        assert call_kwargs["type"] == NotificationType.ESCALATION
        assert panel._rows == [notif]


class TestSubmitRoute:
    def test_submit_route_calls_resolver(self, qapp):
        notif = _make_notification(metadata={
            "source_type": "discord",
            "source_instance": "chan-1",
            "triage_rule_id": "rule-1",
        })
        mgr = _make_manager(pending=[notif])
        reg = _make_registry(agents=[_make_agent("target-agent")])
        panel = EscalationPanel(manager=mgr, registry=reg)
        panel._rows = [notif]

        import asyncio
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(panel._submit_route(
                notif, "target-agent", suggest_triage_rule=True,
            ))
        finally:
            loop.close()

        mgr.resolve_route_to_agent.assert_called_once_with(
            notif.notification_id, "target-agent",
            suggest_triage_rule=True,
        )


class TestSubmitPersonal:
    def test_submit_personal_calls_resolver(self, qapp):
        notif = _make_notification()
        mgr = _make_manager(pending=[notif])
        reg = _make_registry()
        panel = EscalationPanel(manager=mgr, registry=reg)
        panel._rows = [notif]

        import asyncio
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(panel._submit_personal(
                notif, "called the customer",
            ))
        finally:
            loop.close()

        mgr.resolve_handle_personally.assert_called_once_with(
            notif.notification_id, "called the customer",
        )


class TestSubmitDrop:
    def test_submit_drop_calls_resolver(self, qapp):
        notif = _make_notification()
        mgr = _make_manager(pending=[notif])
        reg = _make_registry()
        panel = EscalationPanel(manager=mgr, registry=reg)
        panel._rows = [notif]

        import asyncio
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(panel._submit_drop(notif, "spam"))
        finally:
            loop.close()

        mgr.resolve_drop.assert_called_once_with(
            notif.notification_id, "spam",
        )
