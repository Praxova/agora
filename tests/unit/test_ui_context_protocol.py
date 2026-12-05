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

"""Unit tests for :mod:`agora.ui_context.protocol`.

The protocol module is deliberately Qt-free / MCP-free, so these tests
exercise pure Python dataclasses and Protocol conformance. See
``docs/sessions/ui_context_v0_brief.md`` §Unit 1 for the contract this
covers.
"""

from __future__ import annotations

from typing import Any, Literal

from agora.ui_context.protocol import (
    DEFAULT_FULL_BUDGET_CHARS,
    DEFAULT_SUMMARY_BUDGET_CHARS,
    ActionResult,
    ActionSpec,
    ContextNode,
    ContextProvider,
    PanelManifestEntry,
)


class TestContextNode:
    """Shape + round-trip semantics for the AccessKit-shaped tree
    node. The contract's terseness comes from :meth:`to_dict`'s
    empty-field elision; verify both."""

    def test_required_fields_only(self):
        """A leaf with only ``id`` + ``role`` serialises to just
        those two keys — no ``label: ""``, no empty ``children``
        list, etc."""
        n = ContextNode(id="root", role="pane")
        assert n.to_dict() == {"id": "root", "role": "pane"}

    def test_populated_fields_appear(self):
        n = ContextNode(
            id="t-42",
            role="row",
            label="Fix bug",
            value="in_progress",
            annotations={"priority": "high"},
            bounds=(10.0, 20.0, 300.0, 20.0),
        )
        d = n.to_dict()
        assert d["id"] == "t-42"
        assert d["role"] == "row"
        assert d["label"] == "Fix bug"
        assert d["value"] == "in_progress"
        assert d["annotations"] == {"priority": "high"}
        assert d["bounds"] == [10.0, 20.0, 300.0, 20.0]

    def test_children_nested_serialise_recursively(self):
        child = ContextNode(id="c1", role="cell", value="ok")
        parent = ContextNode(id="p1", role="row", children=[child])
        d = parent.to_dict()
        assert d["children"] == [{"id": "c1", "role": "cell", "value": "ok"}]

    def test_empty_children_list_elided(self):
        """An empty children list must NOT show up on the wire — that
        elision is the point of :meth:`to_dict` existing separately
        from ``asdict``."""
        n = ContextNode(id="x", role="pane")
        assert "children" not in n.to_dict()

    def test_empty_annotations_dict_elided(self):
        n = ContextNode(id="x", role="pane")
        assert "annotations" not in n.to_dict()

    def test_empty_bounds_tuple_elided(self):
        n = ContextNode(id="x", role="pane")
        assert "bounds" not in n.to_dict()

    def test_truncation_flag_is_just_an_annotation(self):
        """Providers signal budget truncation by setting
        ``annotations["truncated"] = True``. There's no dedicated
        field for it — verify the annotation round-trips."""
        n = ContextNode(
            id="root",
            role="pane",
            annotations={"truncated": True, "dropped_rows": 12},
        )
        d = n.to_dict()
        assert d["annotations"]["truncated"] is True
        assert d["annotations"]["dropped_rows"] == 12


class TestPanelManifestEntry:
    """Manifest entries render the "periphery" — every field is
    always on the wire (predictability over terseness at this
    layer)."""

    def test_defaults(self):
        e = PanelManifestEntry(panel_id="pm_dashboard", title="PM")
        d = e.to_dict()
        assert d == {
            "panel_id": "pm_dashboard",
            "title": "PM",
            "describe": "",
            "dirty_at": "",
            "change_count": 0,
            "focused": False,
        }

    def test_all_populated(self):
        e = PanelManifestEntry(
            panel_id="pm_dashboard",
            title="PM Dashboard",
            describe="PM gantt — 14 tasks (3 in progress)",
            dirty_at="2026-07-14T14:02:00Z",
            change_count=7,
            focused=True,
        )
        d = e.to_dict()
        assert d["describe"] == "PM gantt — 14 tasks (3 in progress)"
        assert d["dirty_at"] == "2026-07-14T14:02:00Z"
        assert d["change_count"] == 7
        assert d["focused"] is True


class TestActionSpecAndResult:
    def test_action_spec_round_trip(self):
        spec = ActionSpec(
            name="reveal",
            description="Focus a task in the Gantt / mind map",
            params={"task_id": {"type": "string", "description": "task id"}},
        )
        d = spec.to_dict()
        assert d["name"] == "reveal"
        assert d["params"]["task_id"]["type"] == "string"

    def test_action_result_ok_minimal(self):
        """Bare success — ``ok=True`` alone is a valid response."""
        assert ActionResult(ok=True).to_dict() == {"ok": True}

    def test_action_result_with_message_and_data(self):
        r = ActionResult(
            ok=True, message="revealed T-042", data={"task_id": "T-042"},
        )
        d = r.to_dict()
        assert d == {
            "ok": True,
            "message": "revealed T-042",
            "data": {"task_id": "T-042"},
        }

    def test_action_result_failure(self):
        r = ActionResult(ok=False, message="unknown action")
        assert r.to_dict() == {"ok": False, "message": "unknown action"}

    def test_action_result_empty_message_elided(self):
        """A blank message shouldn't clutter the wire on the success
        path."""
        r = ActionResult(ok=True, data={"x": 1})
        assert "message" not in r.to_dict()


class TestContextProviderProtocol:
    """``ContextProvider`` is a ``typing.Protocol`` — structural
    typing. Verify isinstance() works via ``runtime_checkable`` and
    that a minimally-conforming class is accepted."""

    def test_minimal_conforming_class_is_a_provider(self):
        class _Panel:
            context_id = "test_panel"

            def context_describe(self) -> str:
                return "test panel — nothing"

            def context_serialize(
                self,
                detail: Literal["summary", "full"] = "summary",
                scope: str | None = None,
                since: str | None = None,
                budget_chars: int | None = None,
            ) -> ContextNode:
                return ContextNode(id="test_panel", role="pane")

            def context_actions(self) -> list[ActionSpec]:
                return []

            def context_act(
                self, action: str, params: dict[str, Any],
            ) -> ActionResult:
                return ActionResult(ok=False, message="no actions")

        assert isinstance(_Panel(), ContextProvider)

    def test_non_conforming_class_is_not_a_provider(self):
        """Missing methods — runtime check catches it. The
        ``context_id`` attribute is deliberately excluded from the
        Protocol's runtime check (typing quirk), so this test focuses
        on missing methods."""

        class _Broken:
            context_id = "broken"

            def context_describe(self) -> str:
                return ""

            # Missing serialize / actions / act.

        assert not isinstance(_Broken(), ContextProvider)


class TestDefaults:
    """Server defaults are exposed as module-level constants so tests
    and integrations can pin them."""

    def test_summary_budget_default(self):
        # 2000 chars ≈ 500 tokens — the "fovea" size chosen in the
        # brief. Changes to this constant are a wire-behaviour change
        # and should ripple to consumers.
        assert DEFAULT_SUMMARY_BUDGET_CHARS == 2000

    def test_full_budget_default(self):
        assert DEFAULT_FULL_BUDGET_CHARS == 80_000
