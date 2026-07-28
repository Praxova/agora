# Mission Control — ops panel + provider #2 (session brief)

**Repo:** agora, branch `main`. **Touches:** NEW
`src/agora/ui/widgets/mission_control.py`, `ui/main_window.py`
(lazy construction + toolbar/menu action, mirroring the
MCPDashboard/ApprovalPanel pattern), `core/agent_executions.py`
(ONE new read-only query method), tests, README.
**Does NOT touch:** scheduler/dispatcher/notification internals,
TriageReviewPanel, EscalationPanel, BusViewer, the CLI, Kerux repo
(one read-only file path, see Unit 5).

## Context (the ruling)

The North Star scenario in event_driven_daemon_architecture.md — "the
dashboard shows three agents that woke in the last hour... elapsed
attention cost: fifteen seconds" — is the one piece of the daemon
stack that never got built, and its absence is why a fully-implemented
Scheduler sat unhosted for months. Mission Control is that dashboard:
the observability and control surface over `schedules`,
`dispatch_rules`, and `agent_executions`, born as ContextProvider #2,
and the proving ground for the contract's simple write path
(enable/disable) before the mind map demands the rich one.

Boundary ruling, do not relitigate: Mission Control does NOT duplicate
the triage/escalation/approval queues — those panels exist and own
their workflows. MC shows COUNTS in a header strip and jumps to the
existing panels. MC's own tables are exactly the three the daemon
brief left CLI-only: schedules, dispatch rules, executions.

## Unit 1 — `AgentExecutionManager.list_recent` (core)

One read-only method, mirroring the module's existing style:

```python
async def list_recent(
    self, *, limit: int = 50, agent_id: str | None = None
) -> list[AgentExecution]:
    """Most recent executions, newest first, optionally per-agent."""
```

`ORDER BY started_at DESC LIMIT $n`, reusing the existing row
converter. Nothing else in core changes.

## Unit 2 — the widget (plain Qt)

`ui/widgets/mission_control.py`. Read ONE existing table panel first
(BusViewer or ApprovalPanel) and mirror its construction, styling,
and async-load idioms exactly — this panel should look like it grew
here. Layout, top to bottom:

- Header strip: active executions, failures (24h), cost today,
  escalations open + triage pending (counts via the existing
  notification/triage managers — read notifications.py for the query
  surface; counts ONLY, each with a "open panel" affordance that
  raises the existing panel).
- Three tables:
  - Schedules: name, expression, enabled, last_fired, next_fire,
    owner_agent. Row control: enable/disable toggle →
    ScheduleManager update, then refresh.
  - Dispatch rules: source (`type:instance` or `type:*`), agent,
    priority, active, notes. Row control: enable/disable →
    DispatchRuleManager update.
  - Recent executions (list_recent, 50): agent, status, started,
    duration, cost, trigger (triggering_event_id short). Read-only.
- Data loading: managers injected at construction
  (`ScheduleManager(db)`, `DispatchRuleManager(db)`,
  `AgentExecutionManager(db)`), loads via
  `asyncio.ensure_future` (the PMBridge idiom), QTimer refresh every
  10s + a manual refresh button. v0 is polling; NOTIFY-driven live
  updates are explicitly later.
- main_window: lazy `if self._mission_control is None:` construction
  + toolbar/menu action, exactly like the MCPDashboard site
  (~line 1156). Match how other panels are shown (tab/dock/window —
  whatever the neighbors do).

## Unit 3 — ContextProvider #2

Register at construction, unregister at teardown (mirror the PM
dashboard retrofit).

- `context_id = "mission_control"`.
- `context_describe()`: "Mission Control — {n} schedules ({m}
  enabled), {a} active execs, {f} failures 24h, cost today ${c}".
- Summary: root pane, three child panes (schedules / rules /
  executions) rendered as row nodes, header counts in root
  `annotations`. Budget compression: drop old completed executions
  first, then disabled schedules.
- Scopes: `"schedules"`, `"rules"`, `"executions"`,
  `"execution:<id>"` (full row incl. metadata).
- Actions (the simple write path, this brief's raison d'être):
  - `enable_schedule` / `disable_schedule`, params
    `{"schedule": "<name-or-id-prefix>"}` — resolve like the CLI
    does, act via ScheduleManager, refresh, return the new state in
    `ActionResult.data`.
  - `reveal`, params `{"kind": "schedule|rule|execution",
    "id": str}` — select + scroll the row (Qt-thread via the
    marshal, like PM's reveal).
- `mark_dirty` at the end of every refresh cycle and after any
  toggle/action.

## Unit 4 — shadow-corpus card (droppable if the session runs long)

A small read-only card in the header area, and the operational
trigger for gate training made visible:

- Path from `AGORA_KERUX_CORPUS_PATH`, default
  `/home/alton/projects/kerux/data/decision_log.jsonl`. Read-only,
  cross-repo file read is acceptable and deliberate.
- Parse on refresh with mtime caching (full parse is fine at current
  sizes; keep it off the Qt thread via the async load path). Show:
  total gate-2 decisions, shadow rows, would-be verdict split
  (LOCAL% / ESCALATE%), turns in last 24h.
- Expose the same numbers in the provider summary annotations
  (`annotations["shadow_corpus"]`) — an agent reading Mission
  Control can answer "do we have enough data to train yet?" (the
  ruled trigger: ~500–1000 labeled turns).
- Missing/unreadable file → card shows "corpus: n/a", never an error.

## Tests

- `list_recent`: ordering, limit, agent filter (existing DB test
  idioms in whatever covers agent_executions today).
- Widget models/loading with mocked managers (no live DB): row
  shaping, toggle calls the right manager method, refresh marks
  dirty.
- Provider: serialize against canned data (panes, counts, budget
  order), action specs surfaced, enable/disable action happy path +
  unknown-schedule error, reveal marshaling stub.
- Corpus parser: fixture JSONL (live + shadow rows), split math,
  missing-file → n/a.
- Full suite green before and after; the known 12 failures + 3
  errors remain not this session's problem.

## Acceptance (closed loop on existing test data)

1. Flags from the runbook exported, GUI up. Open Mission Control:
   it should ALREADY show tonight's history — the disabled
   `accept-heartbeat` schedule, its dispatch rule, and its execution
   row(s). The corpus card shows this evening's shadow turns.
2. In Claude Code (agora-ui already registered):
   `ui_read_panel mission_control` → three panes + counts +
   shadow_corpus annotations match the screen.
3. `ui_act mission_control enable_schedule {"schedule":
   "accept-heartbeat"}` → row flips on screen, next_fire populates;
   within ~90s a NEW execution row appears (watch the panel refresh
   catch it). Then `disable_schedule` the same way.
4. `ui_act reveal {"kind": "execution", "id": "<from summary>"}` →
   the row selects + scrolls.

## Scope out (relitigation guards)

- NO duplication of triage/escalation/approval queues — counts +
  jump-to-panel only. Those workflows live where they live.
- No schedule/rule CREATION forms — the CLI owns creation in v0;
  this panel is read + toggle.
- No "run now" action (would need Scheduler support; separate
  ruling if ever wanted).
- No NOTIFY-driven live updates — 10s polling is v0.
- No writes to anything Kerux; the corpus card is read-only.
- No changes to the ui_context package — if the contract pinches
  here, STOP and surface it rather than patching around it; that
  feedback is exactly what provider #2 is for.

## Session start checklist

1. `git status` clean on `main`; suite baseline recorded.
2. Read this brief top to bottom. Read before editing: one existing
   table panel (BusViewer or ApprovalPanel) end to end,
   `core/schedules.py` + `core/dispatch_rules.py` +
   `core/agent_executions.py` (query surfaces),
   `notifications.py` (count queries), the PM dashboard's provider
   methods (the retrofit pattern to mirror), the MCPDashboard
   construction site in main_window.py.
3. Units in order 1→4; commit per unit with `mission-control:`
   prefix. Unit 4 is droppable to a follow-up if the session runs
   long — say so in the handoff rather than rushing it.

**Effort:** 1–1.5 sessions. The care points: mirroring house table
style so the panel looks native, toggle→refresh→mark_dirty ordering,
and the provider actions resolving schedules the same forgiving way
the CLI does.
