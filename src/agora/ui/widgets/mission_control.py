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
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from typing import TYPE_CHECKING, Any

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

if TYPE_CHECKING:
    from agora.core.agent_executions import AgentExecutionManager
    from agora.core.dispatch_rules import DispatchRuleManager
    from agora.core.models import AgentExecution, DispatchRule, Schedule
    from agora.core.schedules import ScheduleManager

logger = logging.getLogger(__name__)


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

        # ── State caches — the tables AND the provider (Unit 3) read
        # these; refresh writes them. "What the screen shows" lives
        # here, never re-queried by the provider. ──
        self._schedules: list[Schedule] = []
        self._rules: list[DispatchRule] = []
        self._executions: list[AgentExecution] = []
        self._counts: dict[str, Any] = {}

        self._build_ui()
        self._start_refresh_timer()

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

    async def _load_snapshot(self) -> MissionControlSnapshot:
        """Load everything one refresh needs. No Qt access here so the
        load path is testable with mocked managers."""
        now = datetime.now(UTC)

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
        )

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
        self._apply_snapshot()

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


# ---------------------------------------------------------------------------
# Formatting helpers (module-level, Qt-free)
# ---------------------------------------------------------------------------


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
