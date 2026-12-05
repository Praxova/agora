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

"""Mission Control — observability + control surface over the daemon stack.

The one North-Star piece of the event-driven daemon architecture that
never got built: a dashboard over ``schedules``, ``dispatch_rules``, and
``agent_executions``. It shows a header strip of live counts and three
tables (the three the daemon brief left CLI-only), and — as
ContextProvider #2 (see Unit 3) — is the proving ground for the UI
context contract's simple write path (enable/disable).

Boundary (ruled, not relitigated here): Mission Control does NOT
duplicate the triage / escalation / approval queues — those panels own
their workflows. MC shows COUNTS with a jump-to-panel affordance and its
own three tables. Creation stays in the CLI; this panel is read + toggle.

Construction mirrors the house table-panel idiom (BusViewer /
ApprovalPanel): QWidget + QTreeWidget tables, QTimer polling refresh
(10s) + a manual refresh button, async loads via
``asyncio.ensure_future``, ``stop()`` to kill the timer. v0 is polling;
NOTIFY-driven live updates are explicitly later.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import (
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from agora.ui_context.protocol import (
    DEFAULT_FULL_BUDGET_CHARS,
    DEFAULT_SUMMARY_BUDGET_CHARS,
    ActionResult,
    ActionSpec,
    ContextNode,
)
from agora.ui_context.registry import get_registry

if TYPE_CHECKING:
    from agora.core.agent_executions import AgentExecutionManager
    from agora.core.dispatch_rules import DispatchRuleManager
    from agora.core.models import AgentExecution, DispatchRule, Schedule
    from agora.core.schedules import ScheduleManager

logger = logging.getLogger(__name__)

# Execution statuses considered terminal/old — dropped FIRST under a
# tight summary budget (the provider's compression order).
_TERMINAL_STATUSES: frozenset[str] = frozenset({
    "completed", "completed_with_handoff", "cancelled",
})

# Shadow-corpus (gate-2 training data) — env override + default path.
CORPUS_PATH_ENV_VAR = "AGORA_KERUX_CORPUS_PATH"
DEFAULT_CORPUS_PATH = str(
    Path.home() / "projects" / "kerux" / "data" / "decision_log.jsonl"
)

# The gate-2 verdicts that count toward the LOCAL/ESCALATE split. Other
# gate-2 verdicts (if any) are ignored in the ratio but still counted in
# total_gate2.
_GATE2_LOCAL = "LOCAL"
_GATE2_ESCALATE = "ESCALATE"


def resolve_corpus_path() -> str:
    """The decision-log path — env override or the default kerux path."""
    return os.environ.get(CORPUS_PATH_ENV_VAR, "").strip() or DEFAULT_CORPUS_PATH


def parse_decision_corpus(
    path: str | Path,
    *,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Parse Kerux's gate-decision JSONL into a small summary.

    The operational trigger for gate training made visible: an agent
    reading Mission Control can answer "do we have enough labeled turns
    to train yet?" (~500–1000 is the ruled threshold).

    Returns a dict with:
      - ``total_gate2``: gate-2 (classifier) decisions — the count that
        matters for the training trigger.
      - ``shadow_rows``: records tagged ``mode == "shadow"``.
      - ``local_pct`` / ``escalate_pct``: would-be verdict split over
        gate-2 decisions whose verdict is LOCAL or ESCALATE.
      - ``turns_24h``: gate-2 decisions within the last 24 hours.

    Returns ``None`` when the file is missing or unreadable — the card
    renders "corpus: n/a", never an error. Malformed lines are skipped.
    """
    p = Path(path)
    now = now or datetime.now(UTC)
    day_ago_ts = now.timestamp() - 24 * 3600

    try:
        raw = p.read_text()
    except OSError:
        return None

    total_gate2 = 0
    shadow_rows = 0
    local = 0
    escalate = 0
    turns_24h = 0

    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(rec, dict):
            continue
        if rec.get("mode") == "shadow":
            shadow_rows += 1
        if rec.get("kind") != "decision" or rec.get("gate") != "gate2":
            continue
        total_gate2 += 1
        verdict = rec.get("verdict")
        if verdict == _GATE2_LOCAL:
            local += 1
        elif verdict == _GATE2_ESCALATE:
            escalate += 1
        ts = rec.get("ts")
        if isinstance(ts, (int, float)) and ts >= day_ago_ts:
            turns_24h += 1

    decided = local + escalate
    local_pct = (100.0 * local / decided) if decided else 0.0
    escalate_pct = (100.0 * escalate / decided) if decided else 0.0

    return {
        "total_gate2": total_gate2,
        "shadow_rows": shadow_rows,
        "local_pct": round(local_pct, 1),
        "escalate_pct": round(escalate_pct, 1),
        "turns_24h": turns_24h,
    }


# Execution statuses that count as failures in the header strip. Cancelled
# is a deliberate operator action, not a failure, so it is excluded.
FAILURE_STATUSES: frozenset[str] = frozenset({
    "failed", "timeout", "cost_exceeded",
})

# How many recent executions to fetch for the count windows. The table
# shows the newest 50 (brief), but failures-24h / cost-today need a wider
# scan; 500 bounds the query while comfortably covering a day on a
# single-operator box.
_COUNT_SCAN_LIMIT: int = 500
_EXECUTIONS_TABLE_LIMIT: int = 50

# Status → colour for the executions table (mirrors the PM dashboard
# palette so the panels read as one system).
_STATUS_COLORS: dict[str, str] = {
    "active": "#3b82f6",
    "completed": "#22c55e",
    "completed_with_handoff": "#22c55e",
    "failed": "#ef4444",
    "timeout": "#f59e0b",
    "cost_exceeded": "#f59e0b",
    "cancelled": "#9ca3af",
}


# ---------------------------------------------------------------------------
# Snapshot — the data one refresh cycle loads (pure, Qt-free)
# ---------------------------------------------------------------------------


@dataclass
class MissionControlSnapshot:
    """Everything a refresh loads, before it touches Qt.

    Kept as a plain dataclass so the load path is unit-testable with
    mocked managers and no QApplication.
    """

    schedules: list = field(default_factory=list)
    rules: list = field(default_factory=list)
    executions: list = field(default_factory=list)
    counts: dict[str, Any] = field(default_factory=dict)
    shadow_corpus: dict[str, Any] | None = None


def summarize_executions(
    executions: list[AgentExecution],
    *,
    now: datetime,
) -> tuple[int, float]:
    """Return ``(failures_24h, cost_today)`` over ``executions``.

    - failures_24h: rows whose status is in :data:`FAILURE_STATUSES` and
      whose ``started_at`` is within the last 24 hours.
    - cost_today: sum of ``cost_incurred`` for rows started on or after
      UTC midnight of ``now``.

    Pure function — no DB, no Qt — so the count arithmetic is testable in
    isolation.
    """
    day_ago = now - timedelta(hours=24)
    midnight = datetime.combine(now.date(), time.min, tzinfo=UTC)
    failures = 0
    cost_today = 0.0
    for e in executions:
        started = e.started_at
        if started is not None and started >= day_ago and str(
            e.status
        ) in FAILURE_STATUSES:
            failures += 1
        if started is not None and started >= midnight:
            cost_today += float(e.cost_incurred or 0.0)
    return failures, cost_today


# ---------------------------------------------------------------------------
# Widget
# ---------------------------------------------------------------------------


class MissionControl(QWidget):
    """Ops dashboard over schedules, dispatch rules, and executions.

    Managers are injected at construction so the widget owns no DB
    wiring of its own. The two count sources that may be absent
    (notification / triage) are optional; when ``None`` their header
    counts render ``—`` and the jump affordance is disabled.
    """

    #: Stable panel id used by the UI-context registry (Unit 3).
    context_id: str = "mission_control"

    REFRESH_INTERVAL_MS = 10_000

    def __init__(
        self,
        *,
        schedule_manager: ScheduleManager,
        dispatch_rule_manager: DispatchRuleManager,
        execution_manager: AgentExecutionManager,
        notification_manager: Any = None,
        triage_review_manager: Any = None,
        on_open_escalations: Callable[[], None] | None = None,
        on_open_triage: Callable[[], None] | None = None,
        corpus_path: str | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._schedule_manager = schedule_manager
        self._dispatch_rule_manager = dispatch_rule_manager
        self._execution_manager = execution_manager
        self._notification_manager = notification_manager
        self._triage_review_manager = triage_review_manager
        self._on_open_escalations = on_open_escalations
        self._on_open_triage = on_open_triage
        self._corpus_path = corpus_path or resolve_corpus_path()

        # ── State caches — the tables AND the provider (Unit 3) read
        # these; refresh writes them. "What the screen shows" lives
        # here, never re-queried by the provider. ──
        self._schedules: list[Schedule] = []
        self._rules: list[DispatchRule] = []
        self._executions: list[AgentExecution] = []
        self._counts: dict[str, Any] = {}
        # Shadow-corpus (Unit 4): parsed summary + mtime for caching so a
        # 10s refresh only re-parses when the log actually grew.
        self._shadow_corpus: dict[str, Any] | None = None
        self._corpus_mtime: float | None = None

        self._build_ui()
        self._start_refresh_timer()

        # Register as ContextProvider #2. Idempotent replace on repeated
        # construction; unregistered when the C++ side is destroyed so a
        # later marshal finds nothing and returns cleanly.
        get_registry().register(self)
        self.destroyed.connect(
            lambda _: get_registry().unregister(self.context_id),
        )

    # ── UI construction ───────────────────────────────────────────────

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        # -- Header strip -------------------------------------------------
        header = QWidget()
        header.setStyleSheet("background-color: palette(dark);")
        header_layout = QHBoxLayout(header)
        header_layout.setContentsMargins(12, 8, 12, 8)
        header_layout.setSpacing(16)

        title = QLabel("<b>🛰️ Mission Control</b>")
        title.setFont(QFont("Sans", 12))
        header_layout.addWidget(title)

        # Count chips. Each is a QLabel we update in _apply_snapshot.
        self._count_active = self._make_count_label()
        self._count_failures = self._make_count_label()
        self._count_cost = self._make_count_label()
        self._count_escalations = self._make_count_label()
        self._count_triage = self._make_count_label()

        header_layout.addWidget(self._count_active)
        header_layout.addWidget(self._count_failures)
        header_layout.addWidget(self._count_cost)

        # Escalations count + jump affordance.
        header_layout.addWidget(self._count_escalations)
        self._open_escalations_btn = QPushButton("open")
        self._open_escalations_btn.setFixedHeight(22)
        self._open_escalations_btn.clicked.connect(
            self._handle_open_escalations
        )
        header_layout.addWidget(self._open_escalations_btn)

        # Triage count + jump affordance.
        header_layout.addWidget(self._count_triage)
        self._open_triage_btn = QPushButton("open")
        self._open_triage_btn.setFixedHeight(22)
        self._open_triage_btn.clicked.connect(self._handle_open_triage)
        header_layout.addWidget(self._open_triage_btn)

        header_layout.addStretch()

        # Shadow-corpus card (Unit 4) — gate-2 training data at a glance.
        self._count_corpus = self._make_count_label()
        self._count_corpus.setToolTip(
            "Kerux gate-2 decision corpus — the training trigger "
            "(~500–1000 labeled turns)."
        )
        header_layout.addWidget(self._count_corpus)

        self._refresh_btn = QPushButton("🔄 Refresh")
        self._refresh_btn.setFixedHeight(24)
        self._refresh_btn.clicked.connect(
            lambda: asyncio.ensure_future(self.refresh())
        )
        header_layout.addWidget(self._refresh_btn)

        layout.addWidget(header)

        # -- Three tables -------------------------------------------------
        self._schedules_tree = self._make_tree(
            ["Name", "Expression", "Enabled", "Last fired",
             "Next fire", "Owner"],
        )
        self._schedules_tree.itemDoubleClicked.connect(
            self._on_schedule_double_clicked
        )
        layout.addWidget(self._section_label("Schedules"))
        layout.addWidget(self._schedules_tree, 1)

        self._rules_tree = self._make_tree(
            ["Source", "Agent", "Priority", "Active", "Notes"],
        )
        self._rules_tree.itemDoubleClicked.connect(
            self._on_rule_double_clicked
        )
        layout.addWidget(self._section_label("Dispatch rules"))
        layout.addWidget(self._rules_tree, 1)

        self._executions_tree = self._make_tree(
            ["Agent", "Status", "Started", "Duration", "Cost", "Trigger"],
        )
        layout.addWidget(self._section_label("Recent executions"))
        layout.addWidget(self._executions_tree, 1)

    def _make_count_label(self) -> QLabel:
        lbl = QLabel("")
        lbl.setFont(QFont("Sans", 10))
        return lbl

    def _section_label(self, text: str) -> QLabel:
        lbl = QLabel(f"<b>{text}</b>")
        lbl.setFont(QFont("Sans", 10))
        lbl.setContentsMargins(12, 6, 12, 2)
        return lbl

    def _make_tree(self, headers: list[str]) -> QTreeWidget:
        tree = QTreeWidget()
        tree.setHeaderLabels(headers)
        tree.setRootIsDecorated(False)
        tree.setAlternatingRowColors(True)
        tree.setFont(QFont("Sans", 10))
        hdr = tree.header()
        for i in range(len(headers) - 1):
            hdr.setSectionResizeMode(
                i, QHeaderView.ResizeMode.ResizeToContents
            )
        hdr.setSectionResizeMode(
            len(headers) - 1, QHeaderView.ResizeMode.Stretch
        )
        return tree

    # ── Auto-refresh ──────────────────────────────────────────────────

    def _start_refresh_timer(self) -> None:
        self._timer = QTimer(self)
        self._timer.timeout.connect(
            lambda: asyncio.ensure_future(self.refresh())
        )
        self._timer.start(self.REFRESH_INTERVAL_MS)
        QTimer.singleShot(
            150, lambda: asyncio.ensure_future(self.refresh())
        )

    def stop(self) -> None:
        """Stop the auto-refresh timer (called from the GUI shutdown path)."""
        if hasattr(self, "_timer"):
            self._timer.stop()

    # ── Data load (pure-ish: managers only, no Qt) ────────────────────

    async def _load_snapshot(
        self, *, now: datetime | None = None,
    ) -> MissionControlSnapshot:
        """Load everything one refresh needs. No Qt access here so the
        load path is testable with mocked managers. ``now`` is injectable
        so time-window counts (failures 24h, cost today) are deterministic
        in tests; production passes None → current UTC time."""
        now = now or datetime.now(UTC)

        schedules = await self._schedule_manager.list_all()
        rules = await self._dispatch_rule_manager.list_all()

        wide = await self._execution_manager.list_recent(
            limit=_COUNT_SCAN_LIMIT
        )
        active = await self._execution_manager.count_active()
        failures_24h, cost_today = summarize_executions(wide, now=now)
        executions = wide[:_EXECUTIONS_TABLE_LIMIT]

        escalations_open = await self._count_escalations_open()
        triage_pending = await self._count_triage_pending()
        shadow_corpus = self._load_corpus(now=now)

        counts = {
            "active_execs": active,
            "failures_24h": failures_24h,
            "cost_today": cost_today,
            "escalations_open": escalations_open,
            "triage_pending": triage_pending,
            "schedules_total": len(schedules),
            "schedules_enabled": sum(1 for s in schedules if s.enabled),
        }
        return MissionControlSnapshot(
            schedules=schedules,
            rules=rules,
            executions=executions,
            counts=counts,
            shadow_corpus=shadow_corpus,
        )

    def _load_corpus(
        self, *, now: datetime | None = None,
    ) -> dict[str, Any] | None:
        """Parse the gate-2 corpus, re-parsing only when its mtime
        changed. Runs in the async load path (off the Qt paint). A
        missing / unreadable file yields ``None`` — the card shows n/a.
        """
        try:
            mtime = os.stat(self._corpus_path).st_mtime
        except OSError:
            self._corpus_mtime = None
            return None
        if mtime == self._corpus_mtime and self._shadow_corpus is not None:
            return self._shadow_corpus
        summary = parse_decision_corpus(self._corpus_path, now=now)
        self._corpus_mtime = mtime
        return summary

    async def _count_escalations_open(self) -> int | None:
        """Unresolved escalations via the notification manager, or None
        when the notification subsystem is disabled."""
        if self._notification_manager is None:
            return None
        try:
            from agora.core.notifications import NotificationType
            return await self._notification_manager.count_unresolved(
                type=NotificationType.ESCALATION,
            )
        except Exception:
            logger.exception("mission-control: escalation count failed")
            return None

    async def _count_triage_pending(self) -> int | None:
        """Triage events awaiting human attention (triage-timeout rows),
        or None when no triage-review manager was injected."""
        if self._triage_review_manager is None:
            return None
        try:
            rows = await self._triage_review_manager.list_recent(
                decision="timeout",
            )
            return len(rows)
        except Exception:
            logger.exception("mission-control: triage count failed")
            return None

    # ── Refresh = load + apply ────────────────────────────────────────

    async def refresh(self) -> None:
        """Load a fresh snapshot and paint it. Swallows exceptions so a
        transient DB hiccup doesn't kill the timer."""
        try:
            snap = await self._load_snapshot()
        except Exception:
            logger.exception("mission-control: refresh load failed")
            return
        self._schedules = snap.schedules
        self._rules = snap.rules
        self._executions = snap.executions
        self._counts = snap.counts
        self._shadow_corpus = snap.shadow_corpus
        self._apply_snapshot()
        # Provider #2: the manifest describe-line + any focused read now
        # reflect the fresh snapshot.
        get_registry().mark_dirty(self.context_id)

    def _apply_snapshot(self) -> None:
        """Paint the current caches into the header + tables (Qt thread)."""
        self._apply_counts()
        self._apply_schedules()
        self._apply_rules()
        self._apply_executions()

    def _apply_counts(self) -> None:
        c = self._counts
        self._count_active.setText(f"active: {c.get('active_execs', 0)}")
        self._count_failures.setText(
            f"failures 24h: {c.get('failures_24h', 0)}"
        )
        self._count_cost.setText(
            f"cost today: ${c.get('cost_today', 0.0):.2f}"
        )
        esc = c.get("escalations_open")
        self._count_escalations.setText(
            f"escalations: {esc if esc is not None else '—'}"
        )
        self._open_escalations_btn.setEnabled(
            self._on_open_escalations is not None and esc is not None
        )
        tri = c.get("triage_pending")
        self._count_triage.setText(
            f"triage: {tri if tri is not None else '—'}"
        )
        self._open_triage_btn.setEnabled(
            self._on_open_triage is not None and tri is not None
        )
        self._count_corpus.setText(_corpus_label(self._shadow_corpus))

    def _apply_schedules(self) -> None:
        tree = self._schedules_tree
        tree.clear()
        for s in self._schedules:
            item = QTreeWidgetItem([
                s.name,
                s.cron_expression,
                "yes" if s.enabled else "no",
                _fmt_dt(s.last_fired_at),
                _fmt_dt(s.next_fire_at),
                s.owner_agent or "—",
            ])
            if not s.enabled:
                item.setForeground(2, QColor("#9ca3af"))
            item.setData(0, Qt.ItemDataRole.UserRole, s.schedule_id)
            tree.addTopLevelItem(item)

    def _apply_rules(self) -> None:
        tree = self._rules_tree
        tree.clear()
        for r in self._rules:
            item = QTreeWidgetItem([
                _rule_source(r),
                r.agent_id,
                str(r.priority),
                "yes" if r.active else "no",
                r.notes or "",
            ])
            if not r.active:
                item.setForeground(3, QColor("#9ca3af"))
            item.setData(0, Qt.ItemDataRole.UserRole, r.rule_id)
            tree.addTopLevelItem(item)

    def _apply_executions(self) -> None:
        tree = self._executions_tree
        tree.clear()
        for e in self._executions:
            status = str(e.status)
            item = QTreeWidgetItem([
                e.agent_id,
                status,
                _fmt_dt(e.started_at),
                _fmt_duration(e.started_at, e.ended_at),
                f"${float(e.cost_incurred or 0.0):.4f}",
                (e.triggering_event_id or "—")[:8],
            ])
            color = _STATUS_COLORS.get(status)
            if color:
                item.setForeground(1, QColor(color))
            item.setData(0, Qt.ItemDataRole.UserRole, e.execution_id)
            tree.addTopLevelItem(item)

    # ── Row controls — enable/disable toggles ─────────────────────────

    def _on_schedule_double_clicked(
        self, item: QTreeWidgetItem, _column: int,
    ) -> None:
        schedule_id = item.data(0, Qt.ItemDataRole.UserRole)
        if schedule_id:
            asyncio.ensure_future(self._toggle_schedule(schedule_id))

    async def _toggle_schedule(self, schedule_id: str) -> None:
        """Flip a schedule's enabled flag via the manager, then refresh."""
        current = next(
            (s for s in self._schedules if s.schedule_id == schedule_id),
            None,
        )
        if current is None:
            return
        try:
            if current.enabled:
                await self._schedule_manager.disable(schedule_id)
            else:
                await self._schedule_manager.enable(schedule_id)
        except Exception:
            logger.exception(
                "mission-control: schedule toggle failed (%s)", schedule_id,
            )
        await self.refresh()

    def _on_rule_double_clicked(
        self, item: QTreeWidgetItem, _column: int,
    ) -> None:
        rule_id = item.data(0, Qt.ItemDataRole.UserRole)
        if rule_id:
            asyncio.ensure_future(self._toggle_rule(rule_id))

    async def _toggle_rule(self, rule_id: str) -> None:
        """Flip a dispatch rule's active flag via the manager, then
        refresh."""
        current = next(
            (r for r in self._rules if r.rule_id == rule_id), None,
        )
        if current is None:
            return
        try:
            await self._dispatch_rule_manager.update(
                rule_id, active=not current.active,
            )
        except Exception:
            logger.exception(
                "mission-control: rule toggle failed (%s)", rule_id,
            )
        await self.refresh()

    # ── Jump-to-panel affordances ─────────────────────────────────────

    def _handle_open_escalations(self) -> None:
        if self._on_open_escalations is not None:
            self._on_open_escalations()

    def _handle_open_triage(self) -> None:
        if self._on_open_triage is not None:
            self._on_open_triage()

    # ── ContextProvider #2 ────────────────────────────────────────────

    def context_describe(self) -> str:
        """One-liner for the manifest (~30 tokens). Reads caches only."""
        c = self._counts
        cost = c.get("cost_today", 0.0)
        return (
            f"Mission Control — {c.get('schedules_total', 0)} schedules "
            f"({c.get('schedules_enabled', 0)} enabled), "
            f"{c.get('active_execs', 0)} active execs, "
            f"{c.get('failures_24h', 0)} failures 24h, "
            f"cost today ${cost:.2f}"
        )

    def context_actions(self) -> list[ActionSpec]:
        """The simple write path this panel exists to prove, plus reveal."""
        return [
            ActionSpec(
                name="enable_schedule",
                description=(
                    "Enable a schedule so it fires again. Resolves the "
                    "schedule by exact name or by schedule-id prefix, the "
                    "same forgiving way the CLI does."
                ),
                params={
                    "schedule": {
                        "type": "string",
                        "description": "Schedule name or id-prefix.",
                    },
                },
            ),
            ActionSpec(
                name="disable_schedule",
                description=(
                    "Disable a schedule so it stops firing. Resolves by "
                    "name or id-prefix like enable_schedule."
                ),
                params={
                    "schedule": {
                        "type": "string",
                        "description": "Schedule name or id-prefix.",
                    },
                },
            ),
            ActionSpec(
                name="reveal",
                description=(
                    "Select and scroll to a row in one of the three "
                    "tables. Use the id from any row in a summary/full read."
                ),
                params={
                    "kind": {
                        "type": "string",
                        "description": "One of schedule | rule | execution.",
                    },
                    "id": {
                        "type": "string",
                        "description": "The row's id.",
                    },
                },
            ),
        ]

    def context_act(
        self, action: str, params: dict[str, Any],
    ) -> ActionResult:
        """Execute an action on the Qt thread (registry-marshaled)."""
        if action in ("enable_schedule", "disable_schedule"):
            return self._act_toggle_schedule(
                params, enable=action == "enable_schedule",
            )
        if action == "reveal":
            return self._act_reveal(params)
        return ActionResult(
            ok=False,
            message=(
                f"Unknown action {action!r} (enable_schedule / "
                f"disable_schedule / reveal)."
            ),
        )

    def _act_toggle_schedule(
        self, params: dict[str, Any], *, enable: bool,
    ) -> ActionResult:
        selector = params.get("schedule")
        if not isinstance(selector, str) or not selector.strip():
            return ActionResult(
                ok=False,
                message="'schedule' is required (name or id-prefix).",
            )
        schedule, err = self._resolve_schedule(selector.strip())
        if schedule is None:
            return ActionResult(ok=False, message=err or "not found")

        async def _do() -> None:
            if enable:
                await self._schedule_manager.enable(schedule.schedule_id)
            else:
                await self._schedule_manager.disable(schedule.schedule_id)
            await self.refresh()

        # We're on the Qt thread (marshaled); schedule the async toggle
        # and report the intended new state. The next refresh — kicked
        # here and again by the 10s timer — repaints and re-marks-dirty.
        asyncio.ensure_future(_do())
        return ActionResult(
            ok=True,
            message=(
                f"{'Enabled' if enable else 'Disabled'} schedule "
                f"{schedule.name!r}."
            ),
            data={
                "schedule_id": schedule.schedule_id,
                "name": schedule.name,
                "enabled": enable,
            },
        )

    def _act_reveal(self, params: dict[str, Any]) -> ActionResult:
        kind = params.get("kind")
        row_id = params.get("id")
        if not isinstance(row_id, str) or not row_id.strip():
            return ActionResult(
                ok=False, message="'id' is required.",
            )
        tree = {
            "schedule": self._schedules_tree,
            "rule": self._rules_tree,
            "execution": self._executions_tree,
        }.get(kind if isinstance(kind, str) else "")
        if tree is None:
            return ActionResult(
                ok=False,
                message=(
                    f"'kind' must be schedule | rule | execution, "
                    f"got {kind!r}."
                ),
            )
        row_id = row_id.strip()
        for i in range(tree.topLevelItemCount()):
            item = tree.topLevelItem(i)
            if item.data(0, Qt.ItemDataRole.UserRole) == row_id:
                tree.setCurrentItem(item)
                tree.scrollToItem(item)
                return ActionResult(
                    ok=True,
                    message=f"Revealed {kind} {row_id}.",
                    data={"kind": kind, "id": row_id},
                )
        return ActionResult(
            ok=False,
            message=f"No {kind} row with id {row_id!r} in the current view.",
        )

    def _resolve_schedule(
        self, selector: str,
    ) -> tuple[Schedule | None, str | None]:
        """Resolve a name or id-prefix to a unique cached schedule.

        Forgiving, mirroring the CLI: an exact name match wins first,
        then a unique schedule-id prefix. Returns ``(schedule, None)``
        on success or ``(None, error)`` on miss/ambiguity.
        """
        by_name = [s for s in self._schedules if s.name == selector]
        if len(by_name) == 1:
            return by_name[0], None
        if len(by_name) > 1:
            return None, (
                f"Ambiguous name {selector!r} matches "
                f"{len(by_name)} schedules."
            )
        by_prefix = [
            s for s in self._schedules
            if s.schedule_id.startswith(selector)
        ]
        if len(by_prefix) == 1:
            return by_prefix[0], None
        if len(by_prefix) > 1:
            return None, (
                f"Ambiguous prefix {selector!r} matches "
                f"{len(by_prefix)} schedules."
            )
        return None, f"No schedule matches {selector!r}."

    def context_serialize(
        self,
        detail: Literal["summary", "full"] = "summary",
        scope: str | None = None,
        since: str | None = None,  # noqa: ARG002 — v0 ignores delta reads
        budget_chars: int | None = None,
    ) -> ContextNode:
        """AccessKit-shaped tree over the three tables, from caches only.

        Scopes: ``"schedules"`` / ``"rules"`` / ``"executions"`` return
        just that pane; ``"execution:<id>"`` returns one execution's
        full row (incl. metadata). ``None`` returns the whole tree.
        """
        if scope == "schedules":
            return self._schedules_pane(full=detail == "full")
        if scope == "rules":
            return self._rules_pane(full=detail == "full")
        if scope == "executions":
            return self._executions_pane(full=detail == "full")
        if isinstance(scope, str) and scope.startswith("execution:"):
            exec_id = scope.split(":", 1)[1]
            e = next(
                (x for x in self._executions if x.execution_id == exec_id),
                None,
            )
            if e is None:
                return ContextNode(
                    id=f"{self.context_id}:{scope}",
                    role="pane",
                    annotations={"execution_id": exec_id, "found": False},
                )
            return _execution_node(e, full=True)

        # ── Whole-tree read ─────────────────────────────────────────
        effective_budget = budget_chars if budget_chars is not None else (
            DEFAULT_SUMMARY_BUDGET_CHARS
            if detail == "summary"
            else DEFAULT_FULL_BUDGET_CHARS
        )
        full = detail == "full"
        root = ContextNode(
            id=self.context_id,
            role="pane",
            label="Mission Control",
            annotations=dict(self._counts),
        )
        # Shadow-corpus (Unit 4): surface the gate-2 training numbers so
        # an agent reading MC can answer "enough data to train yet?".
        if self._shadow_corpus is not None:
            root.annotations["shadow_corpus"] = self._shadow_corpus
        sched_pane = self._schedules_pane(full=full)
        rules_pane = self._rules_pane(full=full)
        execs_pane = self._executions_pane(full=full)
        root.children = [sched_pane, rules_pane, execs_pane]

        if detail == "summary":
            dropped = _compress_to_budget(
                root, sched_pane, execs_pane, effective_budget,
            )
            if dropped:
                root.annotations["truncated"] = True
                root.annotations["dropped_rows"] = dropped
        return root

    def _schedules_pane(self, *, full: bool) -> ContextNode:
        pane = ContextNode(
            id=f"{self.context_id}:schedules",
            role="pane",
            label="Schedules",
            annotations={"count": len(self._schedules)},
        )
        pane.children = [_schedule_node(s, full=full) for s in self._schedules]
        return pane

    def _rules_pane(self, *, full: bool) -> ContextNode:
        pane = ContextNode(
            id=f"{self.context_id}:rules",
            role="pane",
            label="Dispatch rules",
            annotations={"count": len(self._rules)},
        )
        pane.children = [_rule_node(r, full=full) for r in self._rules]
        return pane

    def _executions_pane(self, *, full: bool) -> ContextNode:
        pane = ContextNode(
            id=f"{self.context_id}:executions",
            role="pane",
            label="Recent executions",
            annotations={"count": len(self._executions)},
        )
        pane.children = [
            _execution_node(e, full=full) for e in self._executions
        ]
        return pane


# ---------------------------------------------------------------------------
# ContextNode builders (module-level, Qt-free)
# ---------------------------------------------------------------------------


def _schedule_node(schedule: Schedule, *, full: bool) -> ContextNode:
    annotations: dict[str, Any] = {
        "expression": schedule.cron_expression,
        "next_fire": _iso(schedule.next_fire_at),
    }
    if schedule.owner_agent:
        annotations["owner"] = schedule.owner_agent
    if full:
        annotations["last_fired"] = _iso(schedule.last_fired_at)
        annotations["source"] = _source_str(
            schedule.source_type, schedule.source_instance,
        )
    return ContextNode(
        id=schedule.schedule_id,
        role="row",
        label=schedule.name,
        value="enabled" if schedule.enabled else "disabled",
        annotations=annotations,
    )


def _rule_node(rule: DispatchRule, *, full: bool) -> ContextNode:
    annotations: dict[str, Any] = {
        "agent": rule.agent_id,
        "priority": rule.priority,
    }
    if full and rule.notes:
        annotations["notes"] = rule.notes
    return ContextNode(
        id=rule.rule_id,
        role="row",
        label=_rule_source(rule),
        value="active" if rule.active else "inactive",
        annotations=annotations,
    )


def _execution_node(execution: AgentExecution, *, full: bool) -> ContextNode:
    annotations: dict[str, Any] = {
        "started": _iso(execution.started_at),
        "cost": round(float(execution.cost_incurred or 0.0), 4),
    }
    if execution.triggering_event_id:
        annotations["trigger"] = execution.triggering_event_id[:8]
    if full:
        annotations["duration"] = _fmt_duration(
            execution.started_at, execution.ended_at,
        )
        annotations["execution_id"] = execution.execution_id
        if execution.metadata:
            annotations["metadata"] = execution.metadata
    return ContextNode(
        id=execution.execution_id,
        role="row",
        label=execution.agent_id,
        value=str(execution.status),
        annotations=annotations,
    )


def _compress_to_budget(
    root: ContextNode,
    sched_pane: ContextNode,
    execs_pane: ContextNode,
    budget: int,
) -> int:
    """Trim the summary tree to fit ``budget`` chars. Compression order
    (from the brief): drop old TERMINAL executions first (oldest last in
    the newest-first list), then disabled schedules. Returns the number
    of rows dropped."""
    import json

    def _size() -> int:
        return len(json.dumps(root.to_dict()))

    dropped = 0
    # 1) Terminal executions, oldest first (they sit at the tail of the
    #    newest-first cache, so pop from the end).
    execs = execs_pane.children
    i = len(execs) - 1
    while _size() > budget and i >= 0:
        if str(execs[i].value) in _TERMINAL_STATUSES:
            del execs[i]
            dropped += 1
        i -= 1

    # 2) Disabled schedules.
    scheds = sched_pane.children
    j = len(scheds) - 1
    while _size() > budget and j >= 0:
        if scheds[j].value == "disabled":
            del scheds[j]
            dropped += 1
        j -= 1

    return dropped


# ---------------------------------------------------------------------------
# Formatting helpers (module-level, Qt-free)
# ---------------------------------------------------------------------------


def _corpus_label(summary: dict[str, Any] | None) -> str:
    """Header text for the shadow-corpus card. ``None`` → n/a."""
    if summary is None:
        return "corpus: n/a"
    return (
        f"corpus: {summary['total_gate2']} gate-2 "
        f"({summary['shadow_rows']} shadow, "
        f"{summary['local_pct']:.0f}% local / "
        f"{summary['escalate_pct']:.0f}% escalate, "
        f"{summary['turns_24h']} in 24h)"
    )


def _iso(dt: datetime | None) -> str:
    return dt.isoformat() if dt is not None else ""


def _source_str(source_type: Any, source_instance: str) -> str:
    return f"{source_type}:{source_instance if source_instance else '*'}"


def _fmt_dt(dt: datetime | None) -> str:
    if dt is None:
        return "—"
    return dt.strftime("%Y-%m-%d %H:%M")


def _fmt_duration(
    started: datetime | None, ended: datetime | None,
) -> str:
    if started is None or ended is None:
        return "—"
    secs = (ended - started).total_seconds()
    if secs < 60:
        return f"{secs:.1f}s"
    return f"{secs / 60:.1f}m"


def _rule_source(rule: DispatchRule) -> str:
    """Render a dispatch rule's source as ``type:instance`` or ``type:*``
    for a NULL (type-wide) instance."""
    instance = rule.source_instance
    return f"{rule.source_type}:{instance if instance else '*'}"
