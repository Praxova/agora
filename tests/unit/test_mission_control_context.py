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

"""Tests for Mission Control as ContextProvider #2
(Mission Control brief, Unit 3).

Two layers, mirroring the PM dashboard provider tests:

* **Pure reads** — a ``_FakeMC`` stand-in rebinds the provider read
  methods from ``MissionControl`` and feeds them canned caches, so
  describe / serialize / actions / resolve are exercised with no
  QApplication.
* **Actions** — enable/disable and reveal touch the managers and the
  real QTreeWidgets, so those run against a constructed widget under a
  session ``QApplication`` in async tests.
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
from agora.ui.widgets import mission_control as mc  # noqa: E402
from agora.ui.widgets.mission_control import MissionControl  # noqa: E402
from agora.ui_context.registry import reset_registry_for_tests  # noqa: E402

# ---------------------------------------------------------------------------
# Fixtures + builders
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _reset_registry():
    reset_registry_for_tests()
    yield
    reset_registry_for_tests()


@pytest.fixture(scope="session")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


_NOW = datetime(2026, 7, 15, 12, 0, tzinfo=UTC)


def _mk_schedule(name, *, enabled=True, sid=None):
    return Schedule(
        schedule_id=sid or f"sid-{name}",
        name=name,
        cron_expression="every 1 minutes",
        source_type=EventSourceType.SCHEDULE,
        source_instance=name,
        enabled=enabled,
        next_fire_at=_NOW + timedelta(minutes=1),
        owner_agent="dev-ops",
    )


def _mk_rule(*, active=True, rule_id="rid-1", instance="hb"):
    return DispatchRule(
        rule_id=rule_id,
        source_type=EventSourceType.SCHEDULE,
        source_instance=instance,
        agent_id="dev-ops",
        priority=100,
        active=active,
    )


def _mk_exec(agent="dev-ops", *, status=AgentExecutionStatus.COMPLETED,
             started=None, cost=0.0, eid=None):
    e = AgentExecution(
        agent_id=agent,
        started_at=started or _NOW,
        status=status,
        cost_incurred=cost,
    )
    if eid:
        e.execution_id = eid
    return e


class _FakeMC:
    """Stand-in carrying the caches the provider read-methods need.

    Rebinds the real read methods so their behaviour is exactly what
    production ships, without constructing a QWidget.
    """

    context_id = MissionControl.context_id

    def __init__(self, *, schedules=None, rules=None, executions=None,
                 counts=None, shadow_corpus=None):
        self._schedules = schedules or []
        self._rules = rules or []
        self._executions = executions or []
        self._counts = counts or {}
        self._shadow_corpus = shadow_corpus

    context_describe = MissionControl.context_describe
    context_actions = MissionControl.context_actions
    context_serialize = MissionControl.context_serialize
    _schedules_pane = MissionControl._schedules_pane
    _rules_pane = MissionControl._rules_pane
    _executions_pane = MissionControl._executions_pane
    _resolve_schedule = MissionControl._resolve_schedule


# ---------------------------------------------------------------------------
# describe / actions
# ---------------------------------------------------------------------------


class TestDescribe:
    def test_reads_counts(self):
        mcw = _FakeMC(counts={
            "schedules_total": 5, "schedules_enabled": 3,
            "active_execs": 2, "failures_24h": 1, "cost_today": 0.42,
        })
        s = mcw.context_describe()
        assert "Mission Control" in s
        assert "5 schedules (3 enabled)" in s
        assert "2 active execs" in s
        assert "1 failures 24h" in s
        assert "$0.42" in s


class TestActions:
    def test_three_actions_surfaced(self):
        names = {a.name for a in _FakeMC().context_actions()}
        assert names == {"enable_schedule", "disable_schedule", "reveal"}

    def test_toggle_actions_declare_schedule_param(self):
        specs = {a.name: a for a in _FakeMC().context_actions()}
        assert "schedule" in specs["enable_schedule"].params
        assert "kind" in specs["reveal"].params
        assert "id" in specs["reveal"].params


# ---------------------------------------------------------------------------
# serialize — whole tree, scopes, budget
# ---------------------------------------------------------------------------


class TestSerialize:
    def _full_caches(self):
        return _FakeMC(
            schedules=[_mk_schedule("a"), _mk_schedule("b", enabled=False)],
            rules=[_mk_rule()],
            executions=[
                _mk_exec(eid="e1", status=AgentExecutionStatus.COMPLETED),
                _mk_exec(eid="e2", status=AgentExecutionStatus.FAILED),
            ],
            counts={"schedules_total": 2, "active_execs": 0},
        )

    def test_root_has_three_panes(self):
        node = self._full_caches().context_serialize(detail="summary")
        pane_ids = [c.id for c in node.children]
        assert pane_ids == [
            "mission_control:schedules",
            "mission_control:rules",
            "mission_control:executions",
        ]

    def test_root_annotations_carry_counts(self):
        node = self._full_caches().context_serialize(detail="summary")
        assert node.annotations["schedules_total"] == 2
        assert node.annotations["active_execs"] == 0

    def test_shadow_corpus_annotation_surfaced_when_present(self):
        mcw = _FakeMC(
            schedules=[_mk_schedule("a")],
            counts={"schedules_total": 1},
            shadow_corpus={"total_gate2": 18, "shadow_rows": 1},
        )
        node = mcw.context_serialize(detail="summary")
        assert node.annotations["shadow_corpus"]["total_gate2"] == 18

    def test_shadow_corpus_annotation_absent_when_none(self):
        node = self._full_caches().context_serialize(detail="summary")
        assert "shadow_corpus" not in node.annotations

    def test_schedule_rows_shape(self):
        node = self._full_caches().context_serialize(detail="summary")
        sched_pane = node.children[0]
        rows = {c.label: c for c in sched_pane.children}
        assert rows["a"].value == "enabled"
        assert rows["b"].value == "disabled"
        assert "expression" in rows["a"].annotations

    def test_scope_schedules_returns_only_that_pane(self):
        node = self._full_caches().context_serialize(scope="schedules")
        assert node.id == "mission_control:schedules"
        assert all(c.role == "row" for c in node.children)

    def test_scope_execution_by_id_returns_full_row(self):
        node = self._full_caches().context_serialize(scope="execution:e2")
        assert node.id == "e2"
        assert node.value == "failed"
        # Full row carries execution_id + duration annotations.
        assert node.annotations.get("execution_id") == "e2"

    def test_scope_execution_unknown_id_returns_stub(self):
        node = self._full_caches().context_serialize(scope="execution:nope")
        assert node.annotations.get("found") is False

    def test_full_detail_adds_metadata_on_executions(self):
        e = _mk_exec(eid="e9", status=AgentExecutionStatus.COMPLETED)
        e.metadata = {"orphan_reason": "x"}
        mcw = _FakeMC(executions=[e])
        node = mcw.context_serialize(scope="executions", detail="full")
        row = node.children[0]
        assert row.annotations.get("metadata") == {"orphan_reason": "x"}


class TestBudgetCompression:
    def test_drops_terminal_executions_first(self):
        # Many completed execs + one failed; a tight budget should drop
        # completed (terminal) rows first and keep the failed one.
        execs = [
            _mk_exec(eid=f"c{i}", status=AgentExecutionStatus.COMPLETED,
                     started=_NOW - timedelta(minutes=i))
            for i in range(20)
        ]
        execs.append(
            _mk_exec(eid="fail", status=AgentExecutionStatus.FAILED,
                     started=_NOW)
        )
        mcw = _FakeMC(
            schedules=[_mk_schedule("a")],
            executions=execs,
            counts={"schedules_total": 1},
        )
        node = mcw.context_serialize(detail="summary", budget_chars=500)
        assert node.annotations.get("truncated") is True
        exec_pane = node.children[2]
        kept = {c.id for c in exec_pane.children}
        # The failed row is not terminal — it survives the cull.
        assert "fail" in kept

    def test_no_truncation_when_budget_generous(self):
        node = _FakeMC(
            schedules=[_mk_schedule("a")],
            executions=[_mk_exec(eid="e1")],
            counts={},
        ).context_serialize(detail="summary", budget_chars=100_000)
        assert "truncated" not in node.annotations


# ---------------------------------------------------------------------------
# _resolve_schedule
# ---------------------------------------------------------------------------


class TestResolveSchedule:
    def test_exact_name(self):
        mcw = _FakeMC(schedules=[_mk_schedule("heartbeat", sid="sid-x")])
        s, err = mcw._resolve_schedule("heartbeat")
        assert err is None
        assert s.schedule_id == "sid-x"

    def test_id_prefix(self):
        mcw = _FakeMC(schedules=[_mk_schedule("a", sid="abc12345")])
        s, err = mcw._resolve_schedule("abc123")
        assert err is None
        assert s.name == "a"

    def test_unknown(self):
        s, err = _FakeMC(schedules=[])._resolve_schedule("nope")
        assert s is None
        assert "No schedule matches" in err

    def test_ambiguous_prefix(self):
        mcw = _FakeMC(schedules=[
            _mk_schedule("a", sid="dup-1"),
            _mk_schedule("b", sid="dup-2"),
        ])
        s, err = mcw._resolve_schedule("dup")
        assert s is None
        assert "Ambiguous" in err


# ---------------------------------------------------------------------------
# Actions on the real widget (managers + Qt trees)
# ---------------------------------------------------------------------------


def _managers(schedules=None, rules=None, executions=None):
    sm = MagicMock()
    sm.list_all = AsyncMock(return_value=schedules or [])
    sm.enable = AsyncMock(return_value=True)
    sm.disable = AsyncMock(return_value=True)
    dm = MagicMock()
    dm.list_all = AsyncMock(return_value=rules or [])
    dm.update = AsyncMock(return_value=None)
    em = MagicMock()
    em.list_recent = AsyncMock(return_value=executions or [])
    em.count_active = AsyncMock(return_value=0)
    return sm, dm, em


def _widget(qapp, schedules=None, rules=None, executions=None):
    sm, dm, em = _managers(schedules, rules, executions)
    w = MissionControl(
        schedule_manager=sm,
        dispatch_rule_manager=dm,
        execution_manager=em,
    )
    w.stop()
    return w, sm, dm, em


class TestActOnWidget:
    def test_enable_schedule_by_name(self, qapp):
        sched = _mk_schedule("hb", enabled=False, sid="sid-hb")

        async def _drive():
            w, sm, _dm, _em = _widget(qapp, schedules=[sched])
            await w.refresh()
            result = w.context_act(
                "enable_schedule", {"schedule": "hb"},
            )
            # Let the scheduled toggle coroutine run.
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            return w, sm, result

        w, sm, result = _run(_drive())
        assert result.ok is True
        assert result.data["enabled"] is True
        sm.enable.assert_awaited_with("sid-hb")

    def test_disable_schedule_by_id_prefix(self, qapp):
        sched = _mk_schedule("hb", enabled=True, sid="abcdef123")

        async def _drive():
            w, sm, _dm, _em = _widget(qapp, schedules=[sched])
            await w.refresh()
            result = w.context_act(
                "disable_schedule", {"schedule": "abcdef"},
            )
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            return sm, result

        sm, result = _run(_drive())
        assert result.ok is True
        assert result.data["enabled"] is False
        sm.disable.assert_awaited_with("abcdef123")

    def test_enable_unknown_schedule_fails_cleanly(self, qapp):
        async def _drive():
            w, _sm, _dm, _em = _widget(qapp, schedules=[])
            await w.refresh()
            return w.context_act("enable_schedule", {"schedule": "nope"})

        result = _run(_drive())
        assert result.ok is False
        assert "No schedule matches" in result.message

    def test_missing_schedule_param_fails(self, qapp):
        async def _drive():
            w, _sm, _dm, _em = _widget(qapp, schedules=[])
            await w.refresh()
            return w.context_act("enable_schedule", {})

        result = _run(_drive())
        assert result.ok is False
        assert "required" in result.message

    def test_reveal_selects_execution_row(self, qapp):
        execs = [
            _mk_exec(eid="e1"), _mk_exec(eid="e2"), _mk_exec(eid="e3"),
        ]

        async def _drive():
            w, _sm, _dm, _em = _widget(qapp, executions=execs)
            await w.refresh()
            result = w.context_act(
                "reveal", {"kind": "execution", "id": "e2"},
            )
            selected = w._executions_tree.currentItem()
            sel_id = (
                selected.data(0, mc.Qt.ItemDataRole.UserRole)
                if selected else None
            )
            return result, sel_id

        result, sel_id = _run(_drive())
        assert result.ok is True
        assert sel_id == "e2"

    def test_reveal_unknown_row_fails(self, qapp):
        async def _drive():
            w, _sm, _dm, _em = _widget(qapp, executions=[_mk_exec(eid="e1")])
            await w.refresh()
            return w.context_act(
                "reveal", {"kind": "execution", "id": "nope"},
            )

        result = _run(_drive())
        assert result.ok is False

    def test_reveal_bad_kind_fails(self, qapp):
        async def _drive():
            w, _sm, _dm, _em = _widget(qapp)
            await w.refresh()
            return w.context_act("reveal", {"kind": "wat", "id": "x"})

        result = _run(_drive())
        assert result.ok is False
        assert "kind" in result.message

    def test_unknown_action_fails(self, qapp):
        async def _drive():
            w, _sm, _dm, _em = _widget(qapp)
            await w.refresh()
            return w.context_act("frobnicate", {})

        result = _run(_drive())
        assert result.ok is False
        assert "Unknown action" in result.message

    def test_refresh_registers_and_marks_dirty(self, qapp):
        from agora.ui_context.registry import get_registry

        async def _drive():
            w, _sm, _dm, _em = _widget(
                qapp, schedules=[_mk_schedule("a")],
            )
            await w.refresh()
            return get_registry().get_entry(w.context_id)

        entry = _run(_drive())
        assert entry is not None
        assert entry.panel_id == "mission_control"
        assert "Mission Control" in entry.describe
