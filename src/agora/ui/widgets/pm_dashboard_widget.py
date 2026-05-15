"""PM Dashboard Widget — Gantt and Mind Map views of PM data.

Provides two interactive views of the same backend data:
  - Gantt view (vis-timeline): milestones as groups, tasks as items
  - Mind Map view (vis-network): milestones/tasks as nodes, dependencies as edges

Both views use vis.js via QWebEngineView + QWebChannel for bidirectional
Python↔JS communication.  Clicking a task opens an inline detail/edit panel.
Data is loaded directly from PMManager (not via MCP).
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QObject, QTimer, Qt, Signal, Slot
from PySide6.QtGui import QFont
from PySide6.QtWebChannel import QWebChannel
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QSplitter,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

if TYPE_CHECKING:
    from agora.pm.manager import PMManager

logger = logging.getLogger(__name__)

# ── Status colours (hex) ────────────────────────────────────────────────────
STATUS_COLORS = {
    "backlog":     "#6b7280",
    "ready":       "#3b82f6",
    "in_progress": "#f59e0b",
    "review":      "#8b5cf6",
    "done":        "#22c55e",
    "blocked":     "#ef4444",
    "cancelled":   "#9ca3af",
}

PRIORITY_COLORS = {
    "critical": "#dc2626",
    "high":     "#f97316",
    "medium":   "#eab308",
    "low":      "#6b7280",
}

# ── Known projects (fallback if DB query returns nothing) ────────────────────
KNOWN_PROJECTS = [
    ("agora-dev",  "Agora"),
    ("it-agent",   "IT Agent"),
    ("quantumbi",  "QuantumBI"),
    ("botjobs",    "Bot Jobs"),
    ("bluewriter", "BlueWriter"),
]


# ── QWebChannel bridge ───────────────────────────────────────────────────────

class PMBridge(QObject):
    """Exposed to JavaScript via QWebChannel.

    JS calls methods on this object; Python emits signals to JS.
    """

    # Python → JS signals (connected to JS via webChannel.objects.bridge)
    dataReady    = Signal(str)   # JSON payload for full refresh
    taskUpdated  = Signal(str)   # JSON of single updated task
    statusMessage = Signal(str)  # status bar text

    def __init__(self, manager: "PMManager", parent: QObject | None = None):
        super().__init__(parent)
        self._manager = manager

    # ── Called from JavaScript ──────────────────────────────────────────────

    @Slot(str, str)
    def moveTask(self, task_id: str, new_status: str) -> None:
        """JS calls this when user drags a task to a new status."""
        asyncio.ensure_future(self._move_task(task_id, new_status))

    @Slot(str)
    def selectTask(self, task_id: str) -> None:
        """JS calls this when user clicks a task node/item."""
        asyncio.ensure_future(self._select_task(task_id))

    @Slot(str, str)
    def createTask(self, project_id: str, title: str) -> None:
        """JS calls this when user submits quick-add task form."""
        asyncio.ensure_future(self._create_task(project_id, title))

    @Slot(str)
    def logMessage(self, msg: str) -> None:
        """JS console bridge — logs JS messages to Python logger."""
        logger.debug("JS: %s", msg)

    # ── Async implementations ───────────────────────────────────────────────

    async def _move_task(self, task_id: str, new_status: str) -> None:
        try:
            task = await self._manager.move_task(task_id, new_status)
            self.taskUpdated.emit(json.dumps(task, default=str))
            self.statusMessage.emit(f"Moved {task_id} → {new_status}")
        except Exception as e:
            logger.exception("Error moving task %s", task_id)
            self.statusMessage.emit(f"Error: {e}")

    async def _select_task(self, task_id: str) -> None:
        try:
            task = await self._manager.get_task(task_id)
            self.taskUpdated.emit(json.dumps({"__selected__": True, **task}, default=str))
        except Exception as e:
            logger.exception("Error loading task %s", task_id)

    async def _create_task(self, project_id: str, title: str) -> None:
        try:
            task = await self._manager.create_task(project_id=project_id, title=title)
            self.statusMessage.emit(f"Created {task['id']}: {title}")
        except Exception as e:
            logger.exception("Error creating task")
            self.statusMessage.emit(f"Error: {e}")


# ── Data serialiser ──────────────────────────────────────────────────────────

def _derive_end_date(task: dict, milestone: dict | None) -> str:
    """Derive a sensible end date for Gantt display."""
    if task.get("completed_at"):
        return str(task["completed_at"])[:10]
    if milestone and milestone.get("target_date"):
        return str(milestone["target_date"])[:10]
    # Fallback: created + 14 days
    created = str(task.get("created_at", ""))[:10]
    try:
        dt = datetime.fromisoformat(created)
        return (dt + timedelta(days=14)).strftime("%Y-%m-%d")
    except Exception:
        return datetime.now(UTC).strftime("%Y-%m-%d")


def build_vis_payload(
    milestones: list[dict],
    tasks: list[dict],
) -> dict[str, Any]:
    """Convert PMManager data into vis.js-ready groups/items/nodes/edges."""

    milestone_map = {m["id"]: m for m in milestones}

    # ── Gantt ──────────────────────────────────────────────────────────────
    groups = []
    for m in milestones:
        groups.append({
            "id":      m["id"],
            "content": f"<b>{m['name']}</b>",
            "title":   m.get("description", ""),
        })
    # Ungrouped bucket
    groups.append({"id": "__none__", "content": "<i>No milestone</i>"})

    items = []
    for t in tasks:
        mid = t.get("milestone_id") or "__none__"
        milestone = milestone_map.get(mid)
        start = str(t.get("created_at", ""))[:10] or datetime.now(UTC).strftime("%Y-%m-%d")
        end   = _derive_end_date(t, milestone)
        # Ensure end >= start + 1 day so vis-timeline renders it
        try:
            s = datetime.fromisoformat(start)
            e = datetime.fromisoformat(end)
            if e <= s:
                e = s + timedelta(days=1)
            end = e.strftime("%Y-%m-%d")
        except Exception:
            pass

        color = STATUS_COLORS.get(t.get("status", "backlog"), "#6b7280")
        items.append({
            "id":      t["id"],
            "group":   mid,
            "content": t["title"],
            "title":   (
                f"<b>{t['id']}</b> [{t.get('status','?')}]<br>"
                f"Priority: {t.get('priority','?')}<br>"
                f"Assigned: {t.get('assigned_to') or '—'}"
            ),
            "start":   start,
            "end":     end,
            "style":   f"background-color:{color};border-color:{color};color:#fff;",
            "_status": t.get("status", "backlog"),
            "_task":   t,
        })

    # ── Network (mind map) ────────────────────────────────────────────────
    nodes = []
    edges = []

    # Milestone nodes (large, diamond shape)
    for m in milestones:
        nodes.append({
            "id":    f"M_{m['id']}",
            "label": m["name"],
            "title": m.get("description", ""),
            "shape": "diamond",
            "size":  30,
            "color": {"background": "#1e40af", "border": "#1e3a8a"},
            "font":  {"color": "#fff", "size": 14, "bold": True},
            "group": "milestone",
            "_mid":  m["id"],
        })

    # Task nodes
    for t in tasks:
        bg    = STATUS_COLORS.get(t.get("status", "backlog"), "#6b7280")
        pring = PRIORITY_COLORS.get(t.get("priority", "medium"), "#eab308")
        nodes.append({
            "id":    t["id"],
            "label": f"{t['id']}\n{t['title'][:30]}{'…' if len(t['title'])>30 else ''}",
            "title": (
                f"<b>{t['id']}</b><br>{t['title']}<br>"
                f"Status: {t.get('status','?')} | Priority: {t.get('priority','?')}<br>"
                f"Assigned: {t.get('assigned_to') or '—'}"
            ),
            "shape": "box",
            "color": {"background": bg, "border": pring},
            "font":  {"color": "#fff", "size": 11},
            "group": t.get("status", "backlog"),
        })

        # Edge: milestone → task
        if t.get("milestone_id"):
            edges.append({
                "from":   f"M_{t['milestone_id']}",
                "to":     t["id"],
                "arrows": "to",
                "color":  {"color": "#374151", "opacity": 0.6},
                "dashes": True,
            })

        # Edge: blocked_by dependency
        if t.get("blocked_by"):
            edges.append({
                "from":   t["blocked_by"],
                "to":     t["id"],
                "arrows": "to",
                "color":  {"color": "#ef4444"},
                "width":  2,
                "title":  f"blocks {t['id']}",
            })

    return {
        "gantt":   {"groups": groups, "items": items},
        "network": {"nodes": nodes, "edges": edges},
        "tasks":   tasks,
        "milestones": milestones,
    }


# ── HTML/JS page ─────────────────────────────────────────────────────────────

HTML = r"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<title>PM Dashboard</title>
<!-- Local vis builds — no CDN required -->
<script src="vis/vis-network.min.js"></script>
<link  href="vis/vis-network.min.css" rel="stylesheet">
<!-- Stash vis.Network before vis-timeline overwrites the vis namespace -->
<script>window._visNetwork = window.vis.Network;</script>
<!-- vis-timeline standalone redefines vis namespace -->
<script src="vis/vis-timeline.min.js"></script>
<link  href="vis/vis-timeline.min.css" rel="stylesheet">
<!-- Restore vis.Network into merged namespace -->
<script>window.vis.Network = window._visNetwork;</script>
<script src="qrc:///qtwebchannel/qwebchannel.js"></script>
<style>
* { box-sizing: border-box; margin: 0; padding: 0; }
body { background: #111827; color: #f9fafb; font-family: 'Segoe UI', sans-serif; height: 100vh; display: flex; flex-direction: column; overflow: hidden; }

#toolbar { display: flex; align-items: center; gap: 8px; padding: 6px 12px; background: #1f2937; border-bottom: 1px solid #374151; flex-shrink: 0; }
#toolbar button { padding: 4px 14px; border-radius: 6px; border: 1px solid #4b5563; background: #374151; color: #f9fafb; cursor: pointer; font-size: 12px; }
#toolbar button.active { background: #2563eb; border-color: #3b82f6; }
#toolbar button:hover:not(.active) { background: #4b5563; }
#status-bar { font-size: 11px; color: #9ca3af; margin-left: auto; }

#views { flex: 1; overflow: hidden; position: relative; }
#gantt-view, #network-view { position: absolute; inset: 0; }
.hidden { display: none !important; }

/* vis-timeline dark theme */
.vis-timeline { border: none !important; background: #111827 !important; }
.vis-panel.vis-center { background: #111827; }
.vis-panel.vis-left { background: #1f2937; }
.vis-time-axis .vis-text { color: #9ca3af; }
.vis-item { border-radius: 4px; font-size: 11px; }
.vis-item.vis-selected { border: 2px solid #fff !important; }
.vis-label { color: #f9fafb; padding: 4px 8px; font-size: 12px; }
.vis-group { border-bottom: 1px solid #374151; }

/* Detail panel */
#detail-panel { position: absolute; right: 0; top: 0; bottom: 0; width: 300px; background: #1f2937; border-left: 1px solid #374151; padding: 12px; overflow-y: auto; transition: transform 0.2s; z-index: 10; }
#detail-panel.closed { transform: translateX(300px); }
#detail-close { float: right; cursor: pointer; color: #9ca3af; font-size: 16px; background: none; border: none; }
#detail-title { font-size: 14px; font-weight: bold; margin-bottom: 8px; padding-right: 20px; }
#detail-id { font-size: 11px; color: #6366f1; margin-bottom: 10px; }
#detail-body { font-size: 12px; color: #d1d5db; line-height: 1.6; }
#detail-body label { color: #9ca3af; display: block; margin-top: 8px; font-size: 11px; text-transform: uppercase; letter-spacing: 0.05em; }
#detail-body span { color: #f9fafb; }
.status-badge { display: inline-block; padding: 2px 8px; border-radius: 10px; font-size: 11px; font-weight: bold; margin-top: 10px; }
#status-select { margin-top: 10px; width: 100%; background: #374151; color: #f9fafb; border: 1px solid #4b5563; border-radius: 4px; padding: 4px 6px; font-size: 12px; }
#save-status-btn { margin-top: 8px; width: 100%; padding: 5px; background: #2563eb; color: #fff; border: none; border-radius: 4px; cursor: pointer; font-size: 12px; }
#save-status-btn:hover { background: #1d4ed8; }

/* Quick add */
#quick-add { display: flex; gap: 6px; padding: 6px 12px; background: #1f2937; border-top: 1px solid #374151; flex-shrink: 0; }
#quick-add input { flex: 1; background: #374151; color: #f9fafb; border: 1px solid #4b5563; border-radius: 4px; padding: 4px 8px; font-size: 12px; }
#quick-add button { padding: 4px 12px; background: #059669; color: #fff; border: none; border-radius: 4px; cursor: pointer; font-size: 12px; }
</style>
</head>
<body>

<div id="toolbar">
  <button id="btn-gantt" class="active" onclick="showView('gantt')">📅 Gantt</button>
  <button id="btn-network" onclick="showView('network')">🕸 Mind Map</button>
  <button onclick="bridge && bridge.logMessage('refresh'); window._refresh && window._refresh()">🔄 Refresh</button>
  <span id="status-bar">Loading…</span>
</div>

<div id="views">
  <div id="gantt-view"></div>
  <div id="network-view" class="hidden"></div>
  <div id="detail-panel" class="closed">
    <button id="detail-close" onclick="closeDetail()">✕</button>
    <div id="detail-id"></div>
    <div id="detail-title">Select a task</div>
    <div id="detail-body"></div>
    <select id="status-select">
      <option value="backlog">Backlog</option>
      <option value="ready">Ready</option>
      <option value="in_progress">In Progress</option>
      <option value="review">Review</option>
      <option value="done">Done</option>
      <option value="blocked">Blocked</option>
      <option value="cancelled">Cancelled</option>
    </select>
    <button id="save-status-btn" onclick="saveStatus()">Save Status</button>
  </div>
</div>

<div id="quick-add">
  <input id="qa-input" placeholder="Quick add task title…" onkeydown="if(event.key==='Enter') addTask()">
  <button onclick="addTask()">+ Add Task</button>
</div>

<script>
// ── State ────────────────────────────────────────────────────────────────
let bridge = null;
let timeline = null;
let network = null;
let currentView = 'gantt';
let currentTaskId = null;
let _data = null;
const PROJECT_ID = window._projectId || 'agora-dev';

const STATUS_COLORS = {
  backlog: '#6b7280', ready: '#3b82f6', in_progress: '#f59e0b',
  review: '#8b5cf6', done: '#22c55e', blocked: '#ef4444', cancelled: '#9ca3af'
};

// ── WebChannel init ──────────────────────────────────────────────────────
new QWebChannel(qt.webChannelTransport, function(channel) {
  bridge = channel.objects.bridge;
  setStatus('Connected — waiting for data…');

  bridge.dataReady.connect(function(json) {
    _data = JSON.parse(json);
    renderGantt(_data.gantt);
    renderNetwork(_data.network);
    setStatus('Loaded ' + (_data.tasks||[]).length + ' tasks, ' + (_data.milestones||[]).length + ' milestones');
  });

  bridge.taskUpdated.connect(function(json) {
    const task = JSON.parse(json);
    if (task.__selected__) {
      showDetail(task);
    } else {
      updateTaskInViews(task);
      setStatus('Updated: ' + task.id);
    }
  });

  bridge.statusMessage.connect(function(msg) { setStatus(msg); });
});

window._refresh = function() {
  if (bridge) bridge.logMessage('__refresh__');
};

// ── View switching ────────────────────────────────────────────────────────
function showView(v) {
  currentView = v;
  document.getElementById('gantt-view').classList.toggle('hidden', v !== 'gantt');
  document.getElementById('network-view').classList.toggle('hidden', v !== 'network');
  document.getElementById('btn-gantt').classList.toggle('active', v === 'gantt');
  document.getElementById('btn-network').classList.toggle('active', v === 'network');
  if (v === 'network' && network) network.fit();
  if (v === 'gantt' && timeline) timeline.fit();
}

// ── Gantt ─────────────────────────────────────────────────────────────────
function renderGantt(data) {
  const container = document.getElementById('gantt-view');
  const groups = new vis.DataSet(data.groups);
  const items  = new vis.DataSet(data.items.map(i => ({
    id: i.id, group: i.group, content: i.content,
    title: i.title, start: i.start, end: i.end, style: i.style
  })));

  const options = {
    orientation: 'top',
    stack: true,
    showMajorLabels: true,
    showMinorLabels: true,
    moveable: true,
    zoomable: true,
    selectable: true,
    multiselect: false,
    groupOrder: 'id',
    locale: 'en',
    start: new Date(Date.now() - 7*24*60*60*1000),
    end:   new Date(Date.now() + 30*24*60*60*1000),
  };

  if (timeline) { timeline.destroy(); }
  timeline = new vis.Timeline(container, items, groups, options);

  timeline.on('select', function(props) {
    if (props.items.length > 0) {
      const id = props.items[0];
      currentTaskId = id;
      if (bridge) bridge.selectTask(id);
    }
  });
}

// ── Network (mind map) ────────────────────────────────────────────────────
function renderNetwork(data) {
  const container = document.getElementById('network-view');
  const nodes = new vis.DataSet(data.nodes);
  const edges = new vis.DataSet(data.edges);

  const options = {
    layout: { hierarchical: { enabled: false } },
    physics: {
      solver: 'forceAtlas2Based',
      forceAtlas2Based: { gravitationalConstant: -50, springLength: 120 },
      stabilization: { iterations: 200 }
    },
    interaction: { hover: true, tooltipDelay: 200, navigationButtons: true },
    nodes: { borderWidth: 2, shadow: true },
    edges: { smooth: { type: 'curvedCW', roundness: 0.2 } },
  };

  if (network) { network.destroy(); }
  network = new vis.Network(container, { nodes, edges }, options);

  network.on('click', function(params) {
    if (params.nodes.length > 0) {
      const id = params.nodes[0];
      if (!String(id).startsWith('M_')) {
        currentTaskId = id;
        if (bridge) bridge.selectTask(id);
      }
    }
  });
}

// ── Detail panel ──────────────────────────────────────────────────────────
function showDetail(task) {
  const panel = document.getElementById('detail-panel');
  panel.classList.remove('closed');
  document.getElementById('detail-id').textContent    = task.id;
  document.getElementById('detail-title').textContent = task.title;

  const color = STATUS_COLORS[task.status] || '#6b7280';
  document.getElementById('detail-body').innerHTML = `
    <span class="status-badge" style="background:${color}">${task.status}</span>
    <label>Priority</label><span>${task.priority || '—'}</span>
    <label>Type</label><span>${task.task_type || '—'}</span>
    <label>Assigned</label><span>${task.assigned_to || '—'}</span>
    <label>Milestone</label><span>${task.milestone_id || '—'}</span>
    <label>Created</label><span>${(task.created_at||'').slice(0,10)}</span>
    ${task.description ? `<label>Description</label><span>${task.description}</span>` : ''}
    ${task.blocked_reason ? `<label>Blocked reason</label><span style="color:#ef4444">${task.blocked_reason}</span>` : ''}
  `;

  const sel = document.getElementById('status-select');
  sel.value = task.status;
  currentTaskId = task.id;
}

function closeDetail() {
  document.getElementById('detail-panel').classList.add('closed');
  currentTaskId = null;
}

function saveStatus() {
  if (!currentTaskId || !bridge) return;
  const newStatus = document.getElementById('status-select').value;
  bridge.moveTask(currentTaskId, newStatus);
}

// ── Live task update ──────────────────────────────────────────────────────
function updateTaskInViews(task) {
  const color = STATUS_COLORS[task.status] || '#6b7280';
  if (timeline) {
    try {
      timeline.itemsData.update({
        id: task.id,
        style: `background-color:${color};border-color:${color};color:#fff;`
      });
    } catch(e) {}
  }
  if (network) {
    try {
      network.body.data.nodes.update({
        id: task.id,
        color: { background: color }
      });
    } catch(e) {}
  }
}

// ── Quick add ─────────────────────────────────────────────────────────────
function addTask() {
  const input = document.getElementById('qa-input');
  const title = input.value.trim();
  if (!title || !bridge) return;
  bridge.createTask(PROJECT_ID, title);
  input.value = '';
  setStatus('Creating task…');
}

// ── Helpers ───────────────────────────────────────────────────────────────
function setStatus(msg) {
  document.getElementById('status-bar').textContent = msg;
}
</script>
</body>
</html>
"""


# ── Main widget ──────────────────────────────────────────────────────────────

class PMDashboardWidget(QWidget):
    """Gantt + Mind Map project management dashboard.

    Drop this widget anywhere in the Agora UI.  Pass a PMManager instance
    and optionally a default project_id.

    Usage:
        widget = PMDashboardWidget(pm_manager, project_id="agora-dev")
        layout.addWidget(widget)
    """

    def __init__(
        self,
        pm_manager: "PMManager",
        project_id: str = "agora-dev",
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self._manager    = pm_manager
        self._project_id = project_id
        self._bridge     = PMBridge(pm_manager, self)
        self._channel    = QWebChannel(self)
        self._channel.registerObject("bridge", self._bridge)

        # Connect bridge signal → handle __refresh__ log messages
        self._bridge.taskUpdated.connect(self._on_task_updated)

        self._build_ui()
        # Initial data load after widget is shown
        QTimer.singleShot(500, lambda: asyncio.ensure_future(self._init_load()))

    # ── UI construction ────────────────────────────────────────────────────

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        # ── Top bar ──────────────────────────────────────────────────────
        top_bar = QWidget()
        top_bar.setStyleSheet("background:#1f2937; border-bottom:1px solid #374151;")
        top_layout = QHBoxLayout(top_bar)
        top_layout.setContentsMargins(10, 6, 10, 6)

        title_label = QLabel("📊 PM Dashboard")
        title_label.setFont(QFont("Sans", 11, QFont.Weight.Bold))
        title_label.setStyleSheet("color:#f9fafb;")
        top_layout.addWidget(title_label)

        top_layout.addSpacing(16)

        proj_label = QLabel("Project:")
        proj_label.setStyleSheet("color:#9ca3af; font-size:12px;")
        top_layout.addWidget(proj_label)

        self._project_combo = QComboBox()
        self._project_combo.setStyleSheet(
            "background:#374151; color:#f9fafb; border:1px solid #4b5563; "
            "border-radius:4px; padding:3px 8px; font-size:12px;"
        )
        # Populate with fallback list; _load_projects() will replace with DB data
        for pid, pname in KNOWN_PROJECTS:
            self._project_combo.addItem(pname, pid)
        idx = self._project_combo.findData(self._project_id)
        if idx >= 0:
            self._project_combo.setCurrentIndex(idx)
        self._project_combo.currentIndexChanged.connect(self._on_project_changed)
        top_layout.addWidget(self._project_combo)

        refresh_btn = QPushButton("🔄 Refresh")
        refresh_btn.setStyleSheet(
            "background:#374151; color:#f9fafb; border:1px solid #4b5563; "
            "border-radius:4px; padding:3px 10px; font-size:12px;"
        )
        refresh_btn.clicked.connect(
            lambda: asyncio.ensure_future(self._load_data())
        )
        top_layout.addWidget(refresh_btn)

        top_layout.addStretch()

        self._status_label = QLabel("Loading…")
        self._status_label.setStyleSheet("color:#9ca3af; font-size:11px;")
        top_layout.addWidget(self._status_label)

        layout.addWidget(top_bar)

        # ── WebEngine view ────────────────────────────────────────────────
        self._webview = QWebEngineView()
        self._webview.page().setWebChannel(self._channel)

        # Inject project_id before page scripts run
        html = HTML.replace(
            "window._projectId || 'agora-dev'",
            f"'{self._project_id}'",
        )
        # Base URL points to the assets dir so relative paths (vis/*.js) resolve
        _assets = Path(__file__).parent.parent / "assets"
        self._webview.setHtml(html, f"file://{_assets}/")

        # Monitor JS __refresh__ requests
        self._bridge.statusMessage.connect(self._on_status_message)

        layout.addWidget(self._webview, 1)

    # ── Data loading ────────────────────────────────────────────────────────

    async def _init_load(self) -> None:
        """Load project list from DB then data for the current project."""
        await self._load_projects()
        await self._load_data()

    async def _load_projects(self) -> None:
        """Populate the project combo from distinct project_ids in the DB."""
        try:
            rows = await self._manager._query(
                """SELECT DISTINCT project_id FROM (
                       SELECT project_id FROM milestones
                       UNION
                       SELECT project_id FROM tasks
                   ) AS combined ORDER BY project_id"""
            )
            if not rows:
                return  # keep fallback list

            known = dict(KNOWN_PROJECTS)
            projects = [
                (r["project_id"],
                 known.get(r["project_id"],
                           r["project_id"].replace("-", " ").title()))
                for r in rows
            ]

            self._project_combo.blockSignals(True)
            self._project_combo.clear()
            for pid, pname in projects:
                self._project_combo.addItem(pname, pid)
            idx = self._project_combo.findData(self._project_id)
            if idx >= 0:
                self._project_combo.setCurrentIndex(idx)
            elif self._project_combo.count() > 0:
                self._project_combo.setCurrentIndex(0)
                self._project_id = self._project_combo.currentData()
            self._project_combo.blockSignals(False)
        except Exception as e:
            logger.warning("Could not load project list from DB: %s", e)

    async def _load_data(self) -> None:
        self._set_status("Loading…")
        try:
            milestones = await self._manager.list_milestones(
                project_id=self._project_id
            )
            tasks = await self._manager.list_tasks(
                project_id=self._project_id,
                limit=500,
            )
            payload = build_vis_payload(milestones, tasks)
            self._bridge.dataReady.emit(json.dumps(payload, default=str))
            self._set_status(
                f"{len(tasks)} task(s) · {len(milestones)} milestone(s) · "
                f"{self._project_id}"
            )
        except Exception as e:
            logger.exception("PM Dashboard load failed")
            self._set_status(f"Error: {e}")

    # ── Slots ───────────────────────────────────────────────────────────────

    def _on_project_changed(self) -> None:
        self._project_id = self._project_combo.currentData()
        # Update project_id in JS
        self._webview.page().runJavaScript(
            f"window._projectId = '{self._project_id}';"
        )
        asyncio.ensure_future(self._load_data())

    def _on_task_updated(self, json_str: str) -> None:
        """Handle __refresh__ signal from bridge.logMessage."""
        pass  # currently handled in JS directly

    def _on_status_message(self, msg: str) -> None:
        self._set_status(msg)

    def _set_status(self, msg: str) -> None:
        self._status_label.setText(msg)
