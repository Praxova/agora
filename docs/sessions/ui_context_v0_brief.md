# UI Context v0 — ContextProvider contract + agora-ui MCP (session brief)

**Repo:** agora, branch `main`. **Touches:** NEW package
`src/agora/ui_context/` (protocol.py, registry.py, server.py),
`src/agora/ui/app.py` and/or `ui/main_window.py` (server lifecycle +
panel registration), `src/agora/ui/widgets/pm_dashboard_widget.py`
(retrofit, provider #1), `src/agora/voice_shim/` (push capstone),
tests, README. **Does NOT touch:** `mcp/manager.py` (see scope-out),
other widgets, Kerux repo.

## Context (the ruling)

This is the keystone contract of the UI-context track: every panel
implements one small protocol; every consumer speaks four verbs. The
model of attention is foveated vision — a cheap always-available
manifest (periphery), a budget-capped summary for the focused panel
(fovea), and scoped/full reads as deliberate attention. Rulings from
the architecture thread (2026-07-14), settled, not to be relitigated
in-session:

- Four verbs only: `ui_list_panels`, `ui_read_panel`, `ui_act`,
  `ui_focus`. Panel actions are discovered lazily (they ride the
  summary read), never registered as top-level tools.
- Wire format is an AccessKit-shaped tree (role/label/value/children +
  domain annotations) so the eventual Rust GUI implements the same
  contract natively. Mirror the shape; do NOT import accesskit.
- Server is GUI-hosted (view state lives only in the Qt process),
  streamable-HTTP on 127.0.0.1:8005, run in a daemon thread.
- F1 (agent consumption): DEFERRED. `MCPManager` is stdio-only today;
  operator ruling: "stdio was convenience, not a design decision."
  Agora agents get pull access when the follow-up brief
  `mcp_http_client_brief.md` lands (SDK HTTP client + url-shaped
  MCPServerConfig). v0 consumers are external HTTP clients (Claude
  Code) and the voice shim's push. Do not extend MCPManager here.
- Cross-thread model: the server thread NEVER touches Qt objects.
  Manifest is served from a dirty-signal-refreshed snapshot cache;
  summary/full reads and actions marshal onto the Qt thread with a
  timeout (slow panel → clean error, never a deadlock).

## Unit 1 — protocol (`ui_context/protocol.py`)

Dataclasses + a typing.Protocol. No Qt imports in this module.

- `ContextNode`: `id: str`, `role: str`, `label: str = ""`,
  `value: str = ""`, `children: list[ContextNode]`,
  `annotations: dict[str, Any]`, optional `bounds`. `to_dict()`
  emitting only non-empty fields. Role vocabulary doc-comment uses
  AccessKit names where natural (window, pane, table, row, cell,
  tree, tree_item, button, label, text_input) — documented, not an
  enforced enum in v0.
- `PanelManifestEntry`: `panel_id`, `title`, `describe` (one-liner),
  `dirty_at` (ISO), `change_count: int`, `focused: bool`. ~30 tokens
  when rendered; that budget is the point.
- `ActionSpec` (`name`, `description`, `params` as JSON-schema-lite
  dict) and `ActionResult` (`ok`, `message`, `data`).
- `ContextProvider` Protocol: `context_id: str`;
  `context_describe() -> str`;
  `context_serialize(detail: Literal["summary","full"], scope: str |
  None = None, since: str | None = None, budget_chars: int | None =
  None) -> ContextNode`; `context_actions() -> list[ActionSpec]`;
  `context_act(action: str, params: dict) -> ActionResult`.
- Budget semantics: providers self-compress under `budget_chars`
  (chars, not tokens — honest and measurable; consumers can assume
  ~4 chars/token). Server defaults: summary 2000 chars, full 80000,
  truncation noted in `annotations["truncated"]`.

## Unit 2 — registry (`ui_context/registry.py`)

Process-global singleton, lock-protected. Qt imported here only for
the marshaling bridge.

- `register(provider)` / `unregister(panel_id)` — called from the Qt
  thread at widget construction/teardown.
- Manifest cache: dict of `PanelManifestEntry`. `mark_dirty(panel_id)`
  (Qt-thread call) bumps `change_count` + `dirty_at` and refreshes the
  cached `describe()`. `manifest()` is served entirely from cache.
- Focus: `focus: str | None`, settable from either thread under the
  lock; manifest entries render `focused`.
- Marshaling bridge: a small `QtBridge(QObject)` created on the Qt
  main thread with a `@Slot` that executes submitted callables. Server
  thread calls `run_on_qt(fn, timeout=3.0)`: posts via
  `QMetaObject.invokeMethod(..., Qt.QueuedConnection)`, waits on a
  `threading.Event`, raises `TimeoutError` on expiry. ALL
  `context_serialize`/`context_act` calls go through this.

## Unit 3 — server (`ui_context/server.py`)

FastMCP app named `agora-ui` (same library admin_server.py uses),
four tools:

- `ui_list_panels()` → `{focused, panels: [ManifestEntry...]}`. Cache
  only; never marshals.
- `ui_read_panel(panel_id, detail="summary", scope=None, since=None,
  budget_chars=None)` → ContextNode dict. Summary responses MUST
  include the panel's `context_actions()` in
  `annotations["actions"]` — that is the lazy discovery mechanism.
- `ui_act(panel_id, action, params={})` → ActionResult dict.
- `ui_focus(panel_id_or_null)` → sets/clears focus, returns the
  panel's manifest entry (or `{focused: null}`).

Transport + lifecycle:
- Streamable-HTTP mounted under uvicorn on `127.0.0.1` +
  `AGORA_UI_MCP_PORT` (default 8005), running in a
  `threading.Thread(daemon=True)` with its own event loop. MUST
  construct `uvicorn.Server` with `install_signal_handlers=False`
  (signal handlers only work on the main thread). If the pinned
  fastmcp lacks streamable-HTTP, fall back to SSE transport and note
  it in the README.
- Two plain REST convenience routes on the same app for the shim:
  `GET /context/manifest`, `GET /context/focused` (focused panel's
  summary at the default budget; 204 when no focus). Same-process,
  same registry, no MCP framing.
- Flag-gated per house pattern: `AGORA_ENABLE_UI_MCP=1` (default off).
  Loopback bind only in v0; mirror the startup-safety shape of
  `voice_shim/auth.py` (refuse non-loopback binds — no API-key path
  needed yet since the bind is hardcoded loopback; reuse or mirror,
  implementer's call).
- Start from `ui/app.py` AFTER main window construction (registry
  must be populated); stop in the existing GUI shutdown path BEFORE
  orchestrator release (`server.should_exit = True`, join with
  timeout). Read app.py/main_window.py for the exact seams.

## Unit 4 — PM dashboard retrofit (provider #1)

`pm_dashboard_widget.py` is a QWebEngineView + QWebChannel widget
(vis-timeline Gantt + vis-network mind map of PM data), loading from
PMManager and pushing JSON to JS via the `dataReady` signal. Read the
whole file before editing. Retrofit shape:

- Cache the last payload: wherever `dataReady` is emitted, keep the
  dict on the widget (`self._last_payload`). `context_serialize`
  reads that cache + UI state — NEVER the database. What the user
  sees is what the model reads.
- `context_id = "pm_dashboard"`. `context_describe()`: e.g.
  "PM {view} — {project}: {n} tasks ({k} in progress), selection={id
  or none}".
- Summary: root pane node with annotations {view_mode, project,
  selection, status_counts} and children = milestone nodes with task
  rows (id, title, status, priority, dates), compressed to budget
  (drop done/cancelled first, then oldest).
- Full: same tree, all visible tasks and fields. Scope:
  `"task:<id>"` → that task's subtree; `"selection"` → the selected
  task or an empty node.
- Dirty hooks: `registry.mark_dirty("pm_dashboard")` beside every
  `dataReady` emission and on selection/view/project changes.
- ONE action (the bidirectional demo): `reveal` with params
  `{"task_id": str}` — add a `revealTask = Signal(str)` on the
  bridge and a small JS handler per view (vis-timeline
  `setSelection`+`focus`; vis-network `selectNodes`+`focus`), then
  select in the detail panel. `context_actions()` returns exactly
  this one spec. Runs on the Qt thread via the marshal like any act.
- Register/unregister in the widget's construction/teardown, or at
  the main_window construction site — whichever matches how the
  widget is owned (read main_window.py first).

## Unit 5 — voice shim push (capstone)

In `voice_shim/` (its own process, plain FastAPI asyncio — no Qt):

- Flag `AGORA_SHIM_UI_CONTEXT=1` (default off).
- Per chat-completions request, before runtime invocation: fetch
  `GET http://127.0.0.1:{AGORA_UI_MCP_PORT}/context/manifest` and
  `/context/focused` with `httpx.AsyncClient`, total timeout 300ms.
  On ANY failure (GUI down, timeout, non-200): skip silently at
  debug log level — the voice path must never degrade because the
  GUI is closed.
- On success, prepend one block to the system-side content at the
  existing prompt-assembly seam (locate it: server.py handler →
  translation.py → streaming.py):

  ```
  [UI context]
  Focused: <panel summary, rendered compactly>
  Panels: <one manifest line per panel>
  ```

  Render tersely (this rides every voice turn): manifest lines as
  "pm_dashboard — PM gantt — agora-dev: 14 tasks (3 in progress)
  [dirty 14:02]". Keep the whole block under ~800 tokens; trust the
  panel budgets to do the compression.

## Tests

- protocol: ContextNode round-trip, empty-field elision, budget
  truncation annotation.
- registry: register/dirty/manifest under two threads; focus; marshal
  happy path and TimeoutError on a deliberately slow provider (fake
  QObject event loop via the existing Qt test fixtures — mirror
  whatever tests/ui uses; if there is no Qt test infrastructure,
  test the bridge with qtbot from pytest-qt only if already a dep,
  otherwise isolate marshal logic behind an interface and unit-test
  the non-Qt half).
- server: tool handlers against a fake registry (no Qt, no HTTP);
  one HTTP smoke test that starts the thread, hits
  /context/manifest, and shuts down cleanly.
- retrofit: context_serialize against a canned payload (summary
  compression order, scope forms); reveal action spec surfaced in
  summary annotations.
- shim push: block formatting from canned manifest/focused JSON;
  silent-skip on connection error (mock transport).
- Full suite green before and after; the 12 pre-existing failures +
  3 errors are known and not this session's problem.

## Acceptance (self-demonstrating)

1. `AGORA_ENABLE_UI_MCP=1`, GUI up with PM data visible.
2. The implementing Claude Code session registers the server on
   itself (`claude mcp add --transport http agora-ui
   http://127.0.0.1:8005/mcp`) and, as the acceptance act:
   `ui_list_panels` → sees pm_dashboard; `ui_read_panel` summary →
   real task data + the reveal action; `ui_focus("pm_dashboard")`;
   `ui_act reveal` on a real task id → operator confirms the Gantt
   visibly selects/scrolls. The tool reads the panel it just taught
   to speak.
3. `curl` both REST routes; close the GUI, curl again → connection
   refused (expected).
4. With `AGORA_SHIM_UI_CONTEXT=1` and the shim running: one voice (or
   curl-simulated) completion shows the [UI context] block in shim
   debug logs; kill the GUI, repeat → block absent, no error, answer
   unaffected.

## Scope out (relitigation guards)

- NO MCPManager changes. Agent pull lands via
  `mcp_http_client_brief.md` (follow-up; direction blessed —
  "stdio was convenience, not a design decision").
- No other panels retrofit (Mission Control and the brainstorm mind
  map are born as providers in their own briefs).
- No MCP resources/subscriptions (pull-only v0), no GUI focus
  affordance (eye toggle is Mission-Control-era), no AT-SPI/Tier-2,
  no auth beyond loopback, no Kerux-repo changes.

## Session start checklist

1. `git status` clean on `main`; suite baseline recorded.
2. Read this brief top to bottom. Read before editing:
   `mcp/admin_server.py` (FastMCP house style),
   `voice_shim/auth.py` + `voice_shim/server.py` (startup safety,
   prompt-assembly seam), `ui/app.py` + `ui/main_window.py`
   (lifecycle + widget ownership), `ui/widgets/pm_dashboard_widget.py`
   (whole file).
3. Units in order 1→5; commit per unit with `ui-context:` prefix.
   Natural split point if the session runs long: land 1–3 (contract +
   server, testable headless), then 4–5.

**Effort:** 1–1.5 sessions. The care points: the marshal (queued
invoke + Event + timeout, never BlockingQueuedConnection), uvicorn
in a thread (`install_signal_handlers=False`), and serialize reading
the widget's cached payload rather than the DB — the contract's
promise is "what the user sees," not "what the tables say."
