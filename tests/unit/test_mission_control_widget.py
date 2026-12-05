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

"""Tests for the Mission Control widget's load/shape/toggle paths
(Mission Control brief, Unit 2).

Per the house idiom (see ``test_escalation_panel.py``): no live Qt
rendering assertions — construct the real widget under a session
``QApplication``, mock the managers, and drive the async methods with a
manual event loop. The pure ``summarize_executions`` helper is tested
directly with no Qt at all.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

pytest.importorskip("PySide6.QtWidgets")

from PySide6.QtWidgets import QApplication  # noqa: E402

from agora.core.models import (  # noqa: E402
    AgentExecution,
    AgentExecutionStatus,
    DispatchRule,
    EventSourceType,
    Schedule,
)
from agora.ui.widgets.mission_control import (  # noqa: E402
    MissionControl,
    _rule_source,
    summarize_executions,
)

# ---------------------------------------------------------------------------
# Fixtures + builders
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def _mk_schedule(
    name: str = "hb",
    *,
    enabled: bool = True,
    schedule_id: str | None = None,
) -> Schedule:
    now = datetime(2026, 7, 15, 12, 0, tzinfo=UTC)
    return Schedule(
        schedule_id=schedule_id or f"sid-{name}",
        name=name,
        cron_expression="every 1 minutes",
        source_type=EventSourceType.SCHEDULE,
        source_instance=name,
        enabled=enabled,
        next_fire_at=now + timedelta(minutes=1),
        owner_agent="dev-ops",
    )


def _mk_rule(
    *,
    active: bool = True,
    rule_id: str = "rid-1",
    instance: str | None = "hb",
) -> DispatchRule:
    return DispatchRule(
        rule_id=rule_id,
        source_type=EventSourceType.SCHEDULE,
        source_instance=instance,
        agent_id="dev-ops",
        priority=100,
        active=active,
    )


def _mk_exec(
    agent_id: str = "dev-ops",
    *,
    status: AgentExecutionStatus = AgentExecutionStatus.COMPLETED,
    started: datetime | None = None,
    cost: float = 0.0,
) -> AgentExecution:
    return AgentExecution(
        agent_id=agent_id,
        started_at=started or datetime.now(UTC),
        status=status,
        cost_incurred=cost,
    )


def _make_managers(
    *,
    schedules=None,
    rules=None,
    executions=None,
    active=0,
    escalations=None,
    triage=None,
):
    sm = MagicMock()
    sm.list_all = AsyncMock(return_value=schedules or [])
    sm.enable = AsyncMock(return_value=True)
    sm.disable = AsyncMock(return_value=True)

    dm = MagicMock()
    dm.list_all = AsyncMock(return_value=rules or [])
    dm.update = AsyncMock(return_value=None)

    em = MagicMock()
    em.list_recent = AsyncMock(return_value=executions or [])
    em.count_active = AsyncMock(return_value=active)

    nm = None
    if escalations is not None:
        nm = MagicMock()
        nm.count_unresolved = AsyncMock(return_value=escalations)

    tm = None
    if triage is not None:
        tm = MagicMock()
        tm.list_recent = AsyncMock(return_value=[object()] * triage)

    return sm, dm, em, nm, tm


def _build(qapp, **manager_kw):
    sm, dm, em, nm, tm = _make_managers(**manager_kw)
    w = MissionControl(
        schedule_manager=sm,
        dispatch_rule_manager=dm,
        execution_manager=em,
        notification_manager=nm,
        triage_review_manager=tm,
    )
    w.stop()  # kill the auto-refresh timer; tests drive refresh manually
    return w, (sm, dm, em, nm, tm)


# ---------------------------------------------------------------------------
# summarize_executions — pure, no Qt
# ---------------------------------------------------------------------------


class TestSummarizeExecutions:
    def test_counts_failures_in_last_24h(self):
        now = datetime(2026, 7, 15, 12, 0, tzinfo=UTC)
        execs = [
            _mk_exec(status=AgentExecutionStatus.FAILED,
                     started=now - timedelta(hours=1)),
            _mk_exec(status=AgentExecutionStatus.TIMEOUT,
                     started=now - timedelta(hours=2)),
            # older than 24h — excluded
            _mk_exec(status=AgentExecutionStatus.FAILED,
                     started=now - timedelta(hours=30)),
            # completed — not a failure
            _mk_exec(status=AgentExecutionStatus.COMPLETED,
                     started=now - timedelta(hours=1)),
        ]
        failures, _ = summarize_executions(execs, now=now)
        assert failures == 2

    def test_cost_today_sums_from_utc_midnight(self):
        now = datetime(2026, 7, 15, 12, 0, tzinfo=UTC)
        execs = [
            _mk_exec(started=now - timedelta(hours=1), cost=0.10),
            _mk_exec(started=now - timedelta(hours=2), cost=0.25),
            # before midnight today — excluded from cost_today
            _mk_exec(started=now - timedelta(hours=13), cost=99.0),
        ]
        _, cost = summarize_executions(execs, now=now)
        assert cost == pytest.approx(0.35)

    def test_cancelled_is_not_a_failure(self):
        now = datetime(2026, 7, 15, 12, 0, tzinfo=UTC)
        execs = [
            _mk_exec(status=AgentExecutionStatus.CANCELLED, started=now),
        ]
        failures, _ = summarize_executions(execs, now=now)
        assert failures == 0

    def test_empty(self):
        now = datetime(2026, 7, 15, 12, 0, tzinfo=UTC)
        assert summarize_executions([], now=now) == (0, 0.0)


class TestRuleSource:
    def test_exact_instance(self):
        assert _rule_source(_mk_rule(instance="hb")) == "schedule:hb"

    def test_typewide_null_instance(self):
        assert _rule_source(_mk_rule(instance=None)) == "schedule:*"


# ---------------------------------------------------------------------------
# Load path — snapshot with mocked managers
# ---------------------------------------------------------------------------


class TestLoadSnapshot:
    def test_counts_and_caches_populate(self, qapp):
        # Fixed midday UTC so the -1h/-2h execs stay within "today" —
        # otherwise cost_today's UTC-midnight cutoff flakes when the
        # suite runs within 2h of midnight.
        now = datetime(2026, 7, 15, 12, 0, tzinfo=UTC)
        execs = [
            _mk_exec(status=AgentExecutionStatus.FAILED,
                     started=now - timedelta(hours=1), cost=0.10),
            _mk_exec(status=AgentExecutionStatus.COMPLETED,
                     started=now - timedelta(hours=2), cost=0.05),
        ]
        w, _ = _build(
            qapp,
            schedules=[_mk_schedule("a"), _mk_schedule("b", enabled=False)],
            rules=[_mk_rule()],
            executions=execs,
            active=3,
            escalations=2,
            triage=4,
        )
        snap = _run(w._load_snapshot(now=now))
        assert snap.counts["active_execs"] == 3
        assert snap.counts["failures_24h"] == 1
        assert snap.counts["cost_today"] == pytest.approx(0.15)
        assert snap.counts["escalations_open"] == 2
        assert snap.counts["triage_pending"] == 4
        assert snap.counts["schedules_total"] == 2
        assert snap.counts["schedules_enabled"] == 1

    def test_optional_managers_absent_yield_none_counts(self, qapp):
        w, _ = _build(qapp, escalations=None, triage=None)
        snap = _run(w._load_snapshot())
        assert snap.counts["escalations_open"] is None
        assert snap.counts["triage_pending"] is None

    def test_refresh_populates_caches(self, qapp):
        w, _ = _build(
            qapp,
            schedules=[_mk_schedule("a")],
            rules=[_mk_rule()],
            executions=[_mk_exec()],
        )
        _run(w.refresh())
        assert len(w._schedules) == 1
        assert len(w._rules) == 1
        assert len(w._executions) == 1
        assert w._counts["schedules_total"] == 1


# ---------------------------------------------------------------------------
# Toggles call the right manager method
# ---------------------------------------------------------------------------


class TestToggles:
    def test_toggle_enabled_schedule_calls_disable(self, qapp):
        sched = _mk_schedule("a", enabled=True, schedule_id="sid-a")
        w, (sm, _dm, _em, _nm, _tm) = _build(qapp, schedules=[sched])
        _run(w.refresh())
        _run(w._toggle_schedule("sid-a"))
        sm.disable.assert_awaited_once_with("sid-a")
        sm.enable.assert_not_awaited()

    def test_toggle_disabled_schedule_calls_enable(self, qapp):
        sched = _mk_schedule("a", enabled=False, schedule_id="sid-a")
        w, (sm, _dm, _em, _nm, _tm) = _build(qapp, schedules=[sched])
        _run(w.refresh())
        _run(w._toggle_schedule("sid-a"))
        sm.enable.assert_awaited_once_with("sid-a")
        sm.disable.assert_not_awaited()

    def test_toggle_unknown_schedule_is_noop(self, qapp):
        w, (sm, _dm, _em, _nm, _tm) = _build(qapp, schedules=[])
        _run(w.refresh())
        _run(w._toggle_schedule("nope"))
        sm.enable.assert_not_awaited()
        sm.disable.assert_not_awaited()

    def test_toggle_active_rule_calls_update_inactive(self, qapp):
        rule = _mk_rule(active=True, rule_id="rid-1")
        w, (_sm, dm, _em, _nm, _tm) = _build(qapp, rules=[rule])
        _run(w.refresh())
        _run(w._toggle_rule("rid-1"))
        dm.update.assert_awaited_once_with("rid-1", active=False)

    def test_toggle_inactive_rule_calls_update_active(self, qapp):
        rule = _mk_rule(active=False, rule_id="rid-1")
        w, (_sm, dm, _em, _nm, _tm) = _build(qapp, rules=[rule])
        _run(w.refresh())
        _run(w._toggle_rule("rid-1"))
        dm.update.assert_awaited_once_with("rid-1", active=True)


# ---------------------------------------------------------------------------
# Jump affordances
# ---------------------------------------------------------------------------


class TestJumpAffordances:
    def test_open_escalations_calls_callback(self, qapp):
        called = []
        sm, dm, em, nm, tm = _make_managers(escalations=1)
        w = MissionControl(
            schedule_manager=sm,
            dispatch_rule_manager=dm,
            execution_manager=em,
            notification_manager=nm,
            on_open_escalations=lambda: called.append("esc"),
        )
        w.stop()
        w._handle_open_escalations()
        assert called == ["esc"]

    def test_open_triage_noop_without_callback(self, qapp):
        w, _ = _build(qapp)
        # No callback wired — must not raise.
        w._handle_open_triage()
