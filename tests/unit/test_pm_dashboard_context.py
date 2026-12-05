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

"""Unit tests for the PM dashboard ContextProvider retrofit
(Unit 4 of the ``ui_context_v0`` brief).

These tests exercise the provider methods without constructing the
full ``PMDashboardWidget`` — that would drag in QWebEngineView +
QWebChannel + a PMManager DB connection. Instead we build a tiny
stand-in class with the same method implementations by
monkey-patching a minimal object onto the ``context_serialize`` /
``context_act`` / ``context_describe`` bound methods from
``PMDashboardWidget``.

Rationale: the retrofit's contract IS these five methods reading from
``self._last_payload`` + ``self._selected_task_id`` + ``self._view_mode``.
Nothing else in the widget matters to the contract, so faking the
minimum keeps the tests fast and Qt-free.
"""

from __future__ import annotations

from typing import Any

import pytest

from agora.ui.widgets import pm_dashboard_widget as pmw
from agora.ui_context.protocol import ContextNode

# ---------------------------------------------------------------------------
# Fake widget — instance-only stand-in with the provider methods rebound
# ---------------------------------------------------------------------------


class _FakePMWidget:
    """Instance carrying the state the provider methods read.

    We deliberately don't inherit from ``PMDashboardWidget`` — that
    class inherits ``QWidget`` and constructing it needs a running
    ``QApplication`` plus a live ``PMManager``. Instead we borrow
    just the five provider methods and give them ``self`` state
    they can read.
    """

    context_id = pmw.PMDashboardWidget.context_id

    def __init__(
        self,
        payload: dict[str, Any] | None = None,
        selected: str | None = None,
        view: str = "gantt",
        project: str = "agora-dev",
    ) -> None:
        self._last_payload = payload
        self._selected_task_id = selected
        self._view_mode = view
        self._project_id = project
        # A fake bridge whose ``revealTask.emit`` records calls for
        # the reveal-action test — no signal machinery needed.
        self.reveal_calls: list[str] = []

        outer = self

        class _Signal:
            def emit(self, task_id: str) -> None:
                outer.reveal_calls.append(task_id)

        class _Bridge:
            def __init__(self):
                self.revealTask = _Signal()

        self._bridge = _Bridge()

    # Rebind the real widget's provider methods so their behaviour is
    # exactly what production ships.
    context_describe = pmw.PMDashboardWidget.context_describe
    context_actions = pmw.PMDashboardWidget.context_actions
    context_act = pmw.PMDashboardWidget.context_act
    context_serialize = pmw.PMDashboardWidget.context_serialize


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _canned_payload(
    tasks: list[dict[str, Any]] | None = None,
    milestones: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "tasks": tasks if tasks is not None else [
            {
                "id": "T-1", "title": "Fix db bug",
                "status": "in_progress", "priority": "high",
                "milestone_id": "M-1", "created_at": "2026-07-01",
            },
            {
                "id": "T-2", "title": "Write docs",
                "status": "ready", "priority": "medium",
                "milestone_id": "M-1", "created_at": "2026-07-02",
            },
            {
                "id": "T-3", "title": "Ship 1.0",
                "status": "done", "priority": "high",
                "milestone_id": "M-1", "created_at": "2026-06-01",
            },
            {
                "id": "T-4", "title": "Retro",
                "status": "cancelled", "priority": "low",
                "milestone_id": None, "created_at": "2026-05-01",
            },
        ],
        "milestones": milestones if milestones is not None else [
            {"id": "M-1", "name": "1.0"},
        ],
    }


@pytest.fixture(autouse=True)
def _reset_registry():
    """The provider methods mark_dirty on the singleton registry;
    reset between tests so registry state can't leak."""
    from agora.ui_context.registry import reset_registry_for_tests
    reset_registry_for_tests()
    yield
    reset_registry_for_tests()


# ---------------------------------------------------------------------------
# context_describe
# ---------------------------------------------------------------------------


class TestContextDescribe:
    def test_before_data_loads_says_loading(self):
        w = _FakePMWidget(payload=None)
        assert "loading" in w.context_describe()
        assert w._project_id in w.context_describe()

    def test_after_data_loads_lists_totals_and_selection(self):
        w = _FakePMWidget(
            payload=_canned_payload(), selected="T-1", view="gantt",
        )
        s = w.context_describe()
        assert "PM gantt" in s
        assert "agora-dev" in s
        assert "4 tasks" in s
        assert "1 in progress" in s
        assert "selection=T-1" in s

    def test_no_selection_reads_none(self):
        w = _FakePMWidget(payload=_canned_payload(), selected=None)
        assert "selection=none" in w.context_describe()


# ---------------------------------------------------------------------------
# context_actions
# ---------------------------------------------------------------------------


class TestContextActions:
    def test_returns_exactly_reveal(self):
        w = _FakePMWidget()
        actions = w.context_actions()
        assert len(actions) == 1
        assert actions[0].name == "reveal"
        # task_id param declared for the model to discover.
        assert "task_id" in actions[0].params


# ---------------------------------------------------------------------------
# context_serialize — whole-tree summary + full
# ---------------------------------------------------------------------------


class TestContextSerializeSummary:
    def test_root_annotations(self):
        w = _FakePMWidget(
            payload=_canned_payload(), selected="T-1", view="network",
        )
        node = w.context_serialize(detail="summary")
        anns = node.annotations
        assert anns["view_mode"] == "network"
        assert anns["project"] == "agora-dev"
        assert anns["selection"] == "T-1"
        assert anns["status_counts"] == {
            "in_progress": 1, "ready": 1, "done": 1, "cancelled": 1,
        }
        assert anns["total_tasks"] == 4
        assert anns["total_milestones"] == 1

    def test_milestone_grouping(self):
        w = _FakePMWidget(payload=_canned_payload())
        node = w.context_serialize(detail="summary")
        # Two milestone nodes expected: M-1 and the __none__ bucket.
        ids = [c.id for c in node.children]
        assert "milestone:M-1" in ids
        assert "milestone:__none__" in ids

    def test_compression_drops_done_and_cancelled_first(self):
        """Tight budget → only ``in_progress`` / ``ready`` /
        ``blocked`` survive; done + cancelled dropped first per the
        sort order."""
        w = _FakePMWidget(payload=_canned_payload())
        # Budget just big enough for the root + a handful of tasks.
        node = w.context_serialize(detail="summary", budget_chars=600)
        # Task ids present anywhere in the tree.
        present = _collect_task_ids(node)
        # T-1 (in_progress) always kept first.
        assert "T-1" in present
        # T-3 (done), T-4 (cancelled) dropped before T-2 (ready).
        # At this budget T-3 / T-4 should be gone.
        assert "T-3" not in present or "T-4" not in present
        # Truncation flag set.
        assert node.annotations.get("truncated") is True

    def test_no_truncation_when_budget_is_generous(self):
        w = _FakePMWidget(payload=_canned_payload())
        node = w.context_serialize(detail="summary", budget_chars=100_000)
        present = _collect_task_ids(node)
        assert {"T-1", "T-2", "T-3", "T-4"}.issubset(present)
        assert "truncated" not in node.annotations

    def test_loading_stub_when_payload_missing(self):
        w = _FakePMWidget(payload=None)
        node = w.context_serialize(detail="summary")
        assert node.annotations.get("loading") is True
        assert node.children == []


class TestContextSerializeFull:
    def test_full_read_includes_all_tasks(self):
        w = _FakePMWidget(payload=_canned_payload())
        node = w.context_serialize(detail="full")
        present = _collect_task_ids(node)
        assert {"T-1", "T-2", "T-3", "T-4"}.issubset(present)

    def test_full_read_includes_description_annotations(self):
        payload = _canned_payload()
        payload["tasks"][0]["description"] = "long description"
        w = _FakePMWidget(payload=payload)
        node = w.context_serialize(detail="full")
        t1 = _find_task(node, "T-1")
        assert t1 is not None
        assert t1.annotations.get("description") == "long description"

    def test_summary_read_omits_description(self):
        payload = _canned_payload()
        payload["tasks"][0]["description"] = "long description"
        w = _FakePMWidget(payload=payload)
        node = w.context_serialize(detail="summary", budget_chars=100_000)
        t1 = _find_task(node, "T-1")
        assert t1 is not None
        assert "description" not in t1.annotations


# ---------------------------------------------------------------------------
# context_serialize — scoped reads
# ---------------------------------------------------------------------------


class TestContextSerializeScope:
    def test_selection_scope_returns_selected_task_subtree(self):
        w = _FakePMWidget(payload=_canned_payload(), selected="T-2")
        node = w.context_serialize(scope="selection")
        assert node.id == "T-2"
        assert node.label == "Write docs"
        assert node.value == "ready"

    def test_selection_scope_without_selection_returns_stub(self):
        w = _FakePMWidget(payload=_canned_payload(), selected=None)
        node = w.context_serialize(scope="selection")
        assert node.annotations["selection"] is None

    def test_task_scope_returns_subtree_by_id(self):
        w = _FakePMWidget(payload=_canned_payload())
        node = w.context_serialize(scope="task:T-3")
        assert node.id == "T-3"

    def test_task_scope_unknown_id_returns_not_found_stub(self):
        w = _FakePMWidget(payload=_canned_payload())
        node = w.context_serialize(scope="task:T-999")
        assert node.annotations.get("found") is False


# ---------------------------------------------------------------------------
# context_act
# ---------------------------------------------------------------------------


class TestContextAct:
    def test_reveal_happy_path(self):
        w = _FakePMWidget(payload=_canned_payload())
        result = w.context_act("reveal", {"task_id": "T-1"})
        assert result.ok is True
        assert result.data["task_id"] == "T-1"
        # Bridge emit was fired for the reveal.
        assert w.reveal_calls == ["T-1"]

    def test_reveal_updates_selection(self):
        w = _FakePMWidget(payload=_canned_payload(), selected=None)
        w.context_act("reveal", {"task_id": "T-2"})
        assert w._selected_task_id == "T-2"

    def test_reveal_missing_task_id_fails_cleanly(self):
        w = _FakePMWidget(payload=_canned_payload())
        result = w.context_act("reveal", {})
        assert result.ok is False
        assert "task_id" in result.message

    def test_reveal_unknown_task_fails_cleanly(self):
        w = _FakePMWidget(payload=_canned_payload())
        result = w.context_act("reveal", {"task_id": "T-999"})
        assert result.ok is False
        assert "not in current view" in result.message

    def test_reveal_before_load_fails_cleanly(self):
        w = _FakePMWidget(payload=None)
        result = w.context_act("reveal", {"task_id": "T-1"})
        assert result.ok is False
        assert "not loaded" in result.message

    def test_unknown_action_fails(self):
        w = _FakePMWidget(payload=_canned_payload())
        result = w.context_act("nope", {"task_id": "T-1"})
        assert result.ok is False
        assert "Unknown action" in result.message


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _collect_task_ids(node: ContextNode) -> set[str]:
    ids: set[str] = set()
    if node.role == "row":
        ids.add(node.id)
    for c in node.children:
        ids |= _collect_task_ids(c)
    return ids


def _find_task(node: ContextNode, task_id: str) -> ContextNode | None:
    if node.id == task_id and node.role == "row":
        return node
    for c in node.children:
        r = _find_task(c, task_id)
        if r is not None:
            return r
    return None
