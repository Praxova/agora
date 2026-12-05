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

"""PM Dashboard Widget — Gantt and Mind Map views of PM data.

Provides two interactive views of the same backend data:
  - Gantt view (vis-timeline): milestones as groups, tasks as items
  - Mind Map view (vis-network): milestones/tasks as nodes, dependencies as edges

Both views use vis.js via QWebEngineView + QWebChannel for bidirectional
Python↔JS communication.  Clicking a task opens an inline detail/edit panel.
Data is loaded directly from PMManager (not via MCP).

**Model-readability (Unit 4 of the ``ui_context_v0`` brief).** This
widget is ContextProvider #1: it caches the last-emitted JSON payload,
tracks selection + view + project state, and exposes a
``context_id="pm_dashboard"`` provider whose ``context_serialize``
reads the *cached payload* (never the DB) so what the model sees
matches what the user sees. Registered with the process registry at
``__init__``, unregistered when the widget's C++ side is destroyed.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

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

from agora.ui_context.protocol import (
    DEFAULT_FULL_BUDGET_CHARS,
    DEFAULT_SUMMARY_BUDGET_CHARS,
    ActionResult,
    ActionSpec,
    ContextNode,
)
from agora.ui_context.registry import get_registry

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
    revealTask   = Signal(str)   # UI-context reveal action → JS focuses task

    # JS-side view changes tracked in Python for the UI context provider.
    viewChanged  = Signal(str)   # (retained for tests / future consumers)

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

    @Slot(str)
    def setView(self, view: str) -> None:
        """JS calls this from ``showView()`` so Python can track which
        view the user is looking at — the UI context provider uses it
        for ``annotations["view_mode"]``. Fires ``viewChanged`` so the
        widget can update its cached ``_view_mode`` + mark_dirty."""
        self.viewChanged.emit(view)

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

  if (bridge.revealTask) {
    bridge.revealTask.connect(function(taskId) {
      revealTaskFromContext(taskId);
    });
  }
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
  // Tell Python about the view change so the UI-context provider's
  // annotations["view_mode"] stays fresh.
  if (bridge && bridge.setView) bridge.setView(v);
}

// ── UI-context reveal action ─────────────────────────────────────────────
// Called from Python via the ``revealTask`` bridge signal (context_act
// on the pm_dashboard provider). Highlights the task in whichever view
// is active, then triggers the same select flow a user click would fire
// so the detail panel updates too.
function revealTaskFromContext(taskId) {
  try {
    if (currentView === 'gantt' && timeline) {
      timeline.setSelection([taskId], { focus: true });
    }
    if (currentView === 'network' && network) {
      network.selectNodes([taskId]);
      network.focus(taskId, { scale: 1.2, animation: true });
    }
  } catch (e) {
    if (bridge) bridge.logMessage('revealTask failed: ' + e);
  }
  if (bridge) bridge.selectTask(taskId);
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

    #: Stable panel id used by the UI-context registry / manifest.
    context_id: str = "pm_dashboard"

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

        # ── UI-context state (Unit 4 retrofit) ─────────────────────────
        # ``_last_payload`` caches the exact dict emitted via
        # ``dataReady`` so ``context_serialize`` reads what the user
        # actually sees — never the DB. ``_selected_task_id`` /
        # ``_view_mode`` mirror the JS-side selection + view for the
        # summary annotations. All three are updated on the Qt thread
        # via the bridge signal handlers below.
        self._last_payload: dict[str, Any] | None = None
        self._selected_task_id: str | None = None
        self._view_mode: str = "gantt"

        # Connect bridge signal → handle __refresh__ log messages
        self._bridge.taskUpdated.connect(self._on_task_updated)
        self._bridge.viewChanged.connect(self._on_view_changed)

        self._build_ui()
        # Initial data load after widget is shown
        QTimer.singleShot(500, lambda: asyncio.ensure_future(self._init_load()))

        # Register as a ContextProvider. Idempotent replace on repeated
        # construction. Unregistered when this widget's C++ side is
        # destroyed (parent teardown, main-window close) — the
        # ``destroyed`` signal fires before deletion, so any pending
        # marshal that arrives afterwards finds nothing and returns
        # cleanly.
        get_registry().register(self)
        self.destroyed.connect(
            lambda _: get_registry().unregister(self.context_id),
        )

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
            # Cache the payload for the UI-context provider AFTER the
            # JS side receives it — ``context_serialize`` promises to
            # return what the user sees, so the widget's cache lags
            # the JS render only by microseconds.
            self._last_payload = payload
            get_registry().mark_dirty(self.context_id)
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
        # Clear selection — the id belongs to the previous project's
        # task list and would surface as a stale annotation otherwise.
        self._selected_task_id = None
        # Update project_id in JS
        self._webview.page().runJavaScript(
            f"window._projectId = '{self._project_id}';"
        )
        # ``_load_data`` will mark_dirty after the new payload lands;
        # this early mark_dirty catches the interim state (project
        # switched, no data yet) so a periphery read isn't stale.
        get_registry().mark_dirty(self.context_id)
        asyncio.ensure_future(self._load_data())

    def _on_task_updated(self, json_str: str) -> None:
        """Track the selection surfaced by :meth:`PMBridge.selectTask`
        (JS wraps it as ``{"__selected__": True, ...task fields}``)."""
        try:
            task = json.loads(json_str)
        except Exception:
            return
        if isinstance(task, dict) and task.get("__selected__"):
            new_sel = task.get("id")
            if isinstance(new_sel, str) and new_sel != self._selected_task_id:
                self._selected_task_id = new_sel
                get_registry().mark_dirty(self.context_id)

    def _on_view_changed(self, view: str) -> None:
        """Slot for :attr:`PMBridge.viewChanged`. Keeps
        ``self._view_mode`` in sync with what the user has toggled to
        on the JS side."""
        if view != self._view_mode:
            self._view_mode = view
            get_registry().mark_dirty(self.context_id)

    def _on_status_message(self, msg: str) -> None:
        self._set_status(msg)

    def _set_status(self, msg: str) -> None:
        self._status_label.setText(msg)

    # ── ContextProvider implementation ────────────────────────────────

    def context_describe(self) -> str:
        """One-liner for the manifest — ~30 tokens.

        Called on the Qt thread from :meth:`ContextRegistry.mark_dirty`.
        The result is cached in the panel's manifest entry; the
        periphery-only ``ui_list_panels`` tool reads that cache and
        never marshals.
        """
        payload = self._last_payload
        if payload is None:
            return f"PM {self._view_mode} — {self._project_id}: loading…"
        tasks = payload.get("tasks", []) or []
        in_progress = sum(
            1 for t in tasks if t.get("status") == "in_progress"
        )
        sel = self._selected_task_id or "none"
        return (
            f"PM {self._view_mode} — {self._project_id}: "
            f"{len(tasks)} tasks ({in_progress} in progress), "
            f"selection={sel}"
        )

    def context_actions(self) -> list[ActionSpec]:
        """v0: one bidirectional action, ``reveal``. Discovery is via
        the summary read's ``annotations["actions"]``; there are no
        top-level MCP tools for panel actions."""
        return [
            ActionSpec(
                name="reveal",
                description=(
                    "Highlight and focus a task in whichever view is "
                    "active (Gantt or Mind Map), then open the detail "
                    "panel. Use the ``id`` field from any task row in "
                    "a summary or full read."
                ),
                params={
                    "task_id": {
                        "type": "string",
                        "description": "Task id to reveal.",
                    },
                },
            ),
        ]

    def context_act(
        self, action: str, params: dict[str, Any],
    ) -> ActionResult:
        """Execute an action. Marshalled onto the Qt thread by the
        registry — safe to touch the bridge signal here."""
        if action != "reveal":
            return ActionResult(
                ok=False,
                message=f"Unknown action {action!r} (only 'reveal').",
            )
        task_id = params.get("task_id")
        if not isinstance(task_id, str) or not task_id.strip():
            return ActionResult(
                ok=False,
                message="'task_id' is required and must be a non-empty string.",
            )
        task_id = task_id.strip()

        payload = self._last_payload
        if payload is None:
            return ActionResult(
                ok=False,
                message="PM dashboard has not loaded any data yet.",
            )
        tasks = payload.get("tasks", []) or []
        if not any(t.get("id") == task_id for t in tasks):
            return ActionResult(
                ok=False,
                message=(
                    f"Task {task_id!r} not in current view "
                    f"(project={self._project_id})."
                ),
            )

        # Emit the bridge signal — JS's ``revealTaskFromContext``
        # runs setSelection+focus on the active view and triggers
        # the same selectTask path a user click would.
        self._bridge.revealTask.emit(task_id)
        self._selected_task_id = task_id
        get_registry().mark_dirty(self.context_id)
        return ActionResult(
            ok=True,
            message=f"Revealed {task_id} in {self._view_mode} view.",
            data={"task_id": task_id, "view_mode": self._view_mode},
        )

    def context_serialize(
        self,
        detail: Literal["summary", "full"] = "summary",
        scope: str | None = None,
        since: str | None = None,  # noqa: ARG002 — v0 ignores delta reads
        budget_chars: int | None = None,
    ) -> ContextNode:
        """Return a :class:`ContextNode` tree reading from the cached
        payload — never from the DB. ``since`` is accepted (contract
        shape) but not honoured in v0.

        Scope forms:
          * ``None`` → whole tree (summary or full).
          * ``"selection"`` → subtree for the currently-selected task
            (or a stub node when nothing is selected).
          * ``"task:<id>"`` → subtree for that task.
        """
        payload = self._last_payload
        if payload is None:
            return ContextNode(
                id=self.context_id,
                role="pane",
                label="PM Dashboard",
                annotations={
                    "loading": True,
                    "project": self._project_id,
                    "view_mode": self._view_mode,
                },
            )

        tasks: list[dict[str, Any]] = payload.get("tasks", []) or []
        milestones: list[dict[str, Any]] = payload.get("milestones", []) or []

        # ── Scoped reads short-circuit the whole-tree build ─────────
        if scope == "selection":
            if self._selected_task_id is None:
                return ContextNode(
                    id=f"{self.context_id}:selection",
                    role="pane",
                    label="Selection",
                    annotations={"selection": None},
                )
            task = next(
                (t for t in tasks if t.get("id") == self._selected_task_id),
                None,
            )
            if task is None:
                return ContextNode(
                    id=f"{self.context_id}:selection",
                    role="pane",
                    annotations={
                        "selection": self._selected_task_id,
                        "found": False,
                    },
                )
            return _task_node(task, full=True)

        if isinstance(scope, str) and scope.startswith("task:"):
            requested = scope.split(":", 1)[1]
            task = next(
                (t for t in tasks if t.get("id") == requested), None,
            )
            if task is None:
                return ContextNode(
                    id=f"{self.context_id}:{scope}",
                    role="pane",
                    annotations={"task_id": requested, "found": False},
                )
            return _task_node(task, full=True)

        # ── Whole-tree read ─────────────────────────────────────────
        effective_budget = budget_chars if budget_chars is not None else (
            DEFAULT_SUMMARY_BUDGET_CHARS
            if detail == "summary"
            else DEFAULT_FULL_BUDGET_CHARS
        )

        status_counts: dict[str, int] = {}
        for t in tasks:
            s = t.get("status", "backlog")
            status_counts[s] = status_counts.get(s, 0) + 1

        root = ContextNode(
            id=self.context_id,
            role="pane",
            label=f"PM Dashboard — {self._project_id}",
            annotations={
                "view_mode": self._view_mode,
                "project": self._project_id,
                "selection": self._selected_task_id,
                "status_counts": status_counts,
                "total_tasks": len(tasks),
                "total_milestones": len(milestones),
            },
        )

        milestone_map = {m["id"]: m for m in milestones}
        tasks_by_milestone: dict[str, list[dict[str, Any]]] = {}
        for t in tasks:
            key = t.get("milestone_id") or "__none__"
            tasks_by_milestone.setdefault(key, []).append(t)

        def _sort_key(t: dict[str, Any]) -> tuple[int, str]:
            # Not-done statuses first (in_progress most important),
            # then oldest → newest so the tail we drop is the
            # least-interesting recent noise.
            return (
                _STATUS_KEEP_ORDER.get(t.get("status", "backlog"), 3),
                str(t.get("created_at", "")),
            )

        full_task_view = detail == "full"

        # Build milestone nodes greedily; on summary, stop when we hit
        # the budget so the tail (done/cancelled/oldest first) is what
        # gets dropped.
        milestone_ids_in_order = list(milestone_map.keys()) + ["__none__"]
        dropped = 0
        used = len(json.dumps(root.to_dict()))
        for mid in milestone_ids_in_order:
            group = tasks_by_milestone.get(mid, [])
            if not group:
                continue
            group.sort(key=_sort_key)
            m_info = milestone_map.get(mid)
            m_node = ContextNode(
                id=f"milestone:{mid}",
                role="tree_item",
                label=(
                    m_info.get("name", mid) if m_info
                    else "(no milestone)"
                ),
                annotations={"task_count": len(group)},
            )
            for t in group:
                task_node = _task_node(t, full=full_task_view)
                if detail == "summary":
                    est = len(json.dumps(task_node.to_dict())) + 2
                    if used + est > effective_budget:
                        dropped += 1
                        continue
                    used += est
                m_node.children.append(task_node)
            if m_node.children:
                root.children.append(m_node)

        if dropped > 0:
            root.annotations["truncated"] = True
            root.annotations["dropped_tasks"] = dropped

        return root


# ── ContextNode helpers ─────────────────────────────────────────────────────


# Compression sort key — module-scoped so ruff's function-scope name
# rule doesn't fight the SCREAMING_SNAKE convention it merits.
_STATUS_KEEP_ORDER: dict[str, int] = {
    "in_progress": 0, "review": 1, "blocked": 1, "ready": 2,
    "backlog": 3, "done": 4, "cancelled": 4,
}


def _task_node(task: dict[str, Any], *, full: bool) -> ContextNode:
    """Build a :class:`ContextNode` for one task.

    ``full`` widens the annotation set (adds description /
    blocked_reason / dates). Summary form intentionally omits those
    so a row costs closer to ~120 chars and the budget budget-caps
    at a useful task-count.
    """
    annotations: dict[str, Any] = {}
    for key in ("priority", "assigned_to", "task_type"):
        v = task.get(key)
        if v:
            annotations[key] = v
    created = task.get("created_at")
    if created:
        annotations["created_at"] = str(created)[:10]

    if full:
        for key in (
            "description", "blocked_reason", "blocked_by",
            "milestone_id", "completed_at",
        ):
            v = task.get(key)
            if v:
                annotations[key] = str(v)[:200] if key == "description" else v

    return ContextNode(
        id=str(task.get("id", "")),
        role="row",
        label=str(task.get("title", "")),
        value=str(task.get("status", "")),
        annotations=annotations,
    )
