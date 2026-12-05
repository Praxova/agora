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

"""ContextProvider contract — dataclasses + Protocol.

The wire format is AccessKit-shaped (role/label/value/children +
domain-specific ``annotations``) so an eventual Rust GUI can implement
the same contract natively without a Python-shim round-trip. We mirror
the shape only; :mod:`accesskit` is not imported and not a dependency.

Role vocabulary (informational — v0 does NOT enforce an enum): use
AccessKit-style names where natural — ``window``, ``pane``, ``table``,
``row``, ``cell``, ``tree``, ``tree_item``, ``button``, ``label``,
``text_input``. Custom roles are allowed; readers should tolerate
unknown values.

Budget semantics: :meth:`ContextProvider.context_serialize` receives an
optional ``budget_chars``. Providers self-compress under that budget
(characters, not tokens — honest and measurable; consumers can assume
~4 chars/token). When compression drops content, set
``annotations["truncated"]`` on the root node so consumers know the read
was lossy.

This module has NO Qt / MCP / FastAPI imports. It is safe to import
from any code path, and the tests exercise it with no GUI running.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, runtime_checkable

# ---------------------------------------------------------------------------
# Server defaults — providers may respect these, consumers can override via
# the ``budget_chars`` param on ui_read_panel.
# ---------------------------------------------------------------------------

DEFAULT_SUMMARY_BUDGET_CHARS: int = 2000
DEFAULT_FULL_BUDGET_CHARS: int = 80_000


# ---------------------------------------------------------------------------
# ContextNode — AccessKit-shaped tree node
# ---------------------------------------------------------------------------


@dataclass
class ContextNode:
    """One node in the AccessKit-shaped context tree.

    Only ``id`` and ``role`` are required. All other fields default to
    empty and are elided from :meth:`to_dict` when empty — the wire
    format stays terse so a periphery read fits easily in the
    manifest's ~30-token budget per line.

    Attributes:
        id: Stable identifier for this node (unique within the tree —
            usually a domain id like a task id or ``pane:pm_dashboard``).
        role: AccessKit-style role name (informational vocabulary — see
            module docstring).
        label: Short human-readable label. What the user sees on-screen.
        value: The node's textual value (for inputs, cells, labels).
        children: Sub-nodes. Empty for leaves.
        annotations: Free-form domain metadata (``truncated`` flag,
            ``actions`` list on summary root, status counts, view
            state, etc.). Consumers ignore unknown keys.
        bounds: Optional ``(x, y, w, h)`` viewport coordinates for
            visual reveal targets. Empty tuple means "unknown / not
            spatial".
    """

    id: str
    role: str
    label: str = ""
    value: str = ""
    children: list[ContextNode] = field(default_factory=list)
    annotations: dict[str, Any] = field(default_factory=dict)
    bounds: tuple[float, float, float, float] | tuple[()] = ()

    def to_dict(self) -> dict[str, Any]:
        """Serialise this node (and its subtree) to a plain dict.

        Empty optional fields are elided so a serialised tree is as
        compact as possible on the wire. ``id`` and ``role`` always
        appear; everything else only if non-empty.
        """
        out: dict[str, Any] = {"id": self.id, "role": self.role}
        if self.label:
            out["label"] = self.label
        if self.value:
            out["value"] = self.value
        if self.children:
            out["children"] = [c.to_dict() for c in self.children]
        if self.annotations:
            out["annotations"] = self.annotations
        if self.bounds:
            out["bounds"] = list(self.bounds)
        return out


# ---------------------------------------------------------------------------
# PanelManifestEntry — one line of the "periphery" catalog
# ---------------------------------------------------------------------------


@dataclass
class PanelManifestEntry:
    """A single panel's entry in the always-available manifest.

    A rendered manifest line targets ~30 tokens; that budget is the
    point of the manifest existing at all. Callers should keep
    ``title`` and ``describe`` short.

    Attributes:
        panel_id: Stable identifier — matches
            :attr:`ContextProvider.context_id`.
        title: Human-readable panel title (e.g. ``"PM Dashboard"``).
        describe: One-liner produced by
            :meth:`ContextProvider.context_describe`. Refreshed on
            every ``mark_dirty``.
        dirty_at: ISO-8601 UTC timestamp of the most recent
            ``mark_dirty`` call. Empty string on a never-dirtied
            panel — providers should call ``mark_dirty`` at
            registration time so this is populated from the start.
        change_count: Monotonic count of ``mark_dirty`` calls since
            registration. Useful for change detection between reads.
        focused: True iff this panel is the current focus (there is
            at most one focused panel process-wide).
    """

    panel_id: str
    title: str
    describe: str = ""
    dirty_at: str = ""
    change_count: int = 0
    focused: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Serialise for the wire. Every field is always present so a
        consumer can rely on the shape without None-checks — the
        entry is small enough that terseness matters less than
        predictability."""
        return {
            "panel_id": self.panel_id,
            "title": self.title,
            "describe": self.describe,
            "dirty_at": self.dirty_at,
            "change_count": self.change_count,
            "focused": self.focused,
        }


# ---------------------------------------------------------------------------
# Action discovery — lazy, rides the summary read
# ---------------------------------------------------------------------------


@dataclass
class ActionSpec:
    """One action a panel exposes to ``ui_act``.

    Discovery is LAZY: actions are surfaced in the summary read's
    ``annotations["actions"]`` list, never registered as top-level MCP
    tools. Consumers see actions only when they focus a panel and read
    it — mirrors how a sighted user only sees the buttons on the panel
    they're looking at.

    Attributes:
        name: Action identifier passed to
            :meth:`ContextProvider.context_act`.
        description: One-line human-readable description.
        params: JSON-schema-lite dict — ``{param_name: {"type":
            "string", "description": "..."}}``. Kept intentionally
            simple; the v0 contract accepts strings / ints / bools /
            enums.
    """

    name: str
    description: str
    params: dict[str, dict[str, Any]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "params": self.params,
        }


@dataclass
class ActionResult:
    """Return value from :meth:`ContextProvider.context_act`.

    Attributes:
        ok: True on success. On False, ``message`` should explain why.
        message: Human-readable message (surfaced to the caller /
            model). Optional on success, required on failure.
        data: Optional structured result (e.g. the new selection id
            after a ``select`` action). Consumer-specific.
    """

    ok: bool
    message: str = ""
    data: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"ok": self.ok}
        if self.message:
            out["message"] = self.message
        if self.data:
            out["data"] = self.data
        return out


# ---------------------------------------------------------------------------
# The Protocol — every provider implements these five members
# ---------------------------------------------------------------------------


@runtime_checkable
class ContextProvider(Protocol):
    """The contract every model-readable panel implements.

    Implementations MUST live on the Qt main thread — the registry's
    marshaling bridge shuttles ``context_serialize`` and ``context_act``
    calls back onto that thread so provider code can touch Qt objects
    without threading care. ``context_describe`` is called from Qt
    (dirty-signal driven) and its result is cached; do NOT rely on it
    being called on the server thread.

    :attr:`context_id` is a class-or-instance attribute (both work);
    the registry reads it once at registration time. Keep it stable
    for the lifetime of the widget.
    """

    context_id: str

    def context_describe(self) -> str:
        """Return a one-liner describing the panel's current state.

        Called on the Qt thread whenever the widget's state changes
        (via ``registry.mark_dirty``). The result is cached in the
        manifest entry until the next dirty tick. Aim for ~30 tokens
        — e.g. ``"PM gantt — agora-dev: 14 tasks (3 in progress),
        selection=T-042"``.
        """
        ...

    def context_serialize(
        self,
        detail: Literal["summary", "full"] = "summary",
        scope: str | None = None,
        since: str | None = None,
        budget_chars: int | None = None,
    ) -> ContextNode:
        """Return a :class:`ContextNode` tree describing the panel.

        The registry marshals this onto the Qt thread; providers may
        touch Qt objects freely.

        The tree MUST reflect what the user currently sees, not what
        the database contains — cache the last-rendered payload on
        the widget and read from that cache. "What the user sees" is
        the contract's promise.

        Args:
            detail: ``"summary"`` (cheap, budget-constrained,
                compressed) or ``"full"`` (all visible content, up to
                the full budget). Providers self-compress under the
                budget.
            scope: Optional scope selector — provider-defined shape,
                e.g. ``"task:T-042"`` on the PM dashboard yields that
                task's subtree; ``"selection"`` yields the currently
                selected item. ``None`` means "everything at this
                detail level".
            since: Optional ISO-8601 timestamp for delta reads. v0
                providers may ignore this; declared here so the shape
                is future-proof.
            budget_chars: Optional character budget. ``None`` means
                use the server default for ``detail``
                (:data:`DEFAULT_SUMMARY_BUDGET_CHARS` /
                :data:`DEFAULT_FULL_BUDGET_CHARS`).

        Returns:
            The root :class:`ContextNode`. When compression dropped
            content, set ``annotations["truncated"] = True`` on the
            root so the consumer knows the read was lossy.
        """
        ...

    def context_actions(self) -> list[ActionSpec]:
        """Return the list of actions this panel exposes.

        Called on the Qt thread as part of the summary marshal. The
        server surfaces the result under ``annotations["actions"]``
        on the summary root — that IS the discovery mechanism, and
        why actions are not top-level MCP tools.

        Return the same list every call (or the same shape); the
        registry does not cache it separately from ``context_describe``.
        """
        ...

    def context_act(self, action: str, params: dict[str, Any]) -> ActionResult:
        """Execute a named action with the given params.

        The registry marshals this onto the Qt thread. Providers may
        raise on genuinely exceptional errors; the server converts
        exceptions into ``ActionResult(ok=False, message=str(exc))``.
        For expected failure modes (unknown action, invalid params),
        prefer returning ``ActionResult(ok=False, message=...)``
        directly.
        """
        ...
