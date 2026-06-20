# Agora — Polish & Bug Backlog

Items that aren't worth a dedicated session but should be bundled
with nearby work when the opportunity arises.

---

## P1 — Unread Message Icon Out of Sync

**Observed:** 2026-02-12
**Area:** Sidebar agent list → 📨 unread badge
**Severity:** Cosmetic / low

The unread message indicator (📨 count next to agent name) appears
to persist after messages have already been processed/read. During
testing, the Engineering Manager showed the icon but the only bus
messages in his history were from earlier voice testing sessions
(programmer in supervised mode, relayed several sessions back).

The last approval test was a **rejection**, so the bug may be in the
rejection path — rejected messages might not be getting cleared from
the "pending" query that drives the badge count.

**Likely location:** `MainWindow._check_unread_messages()` which polls
`bus.get_pending(agent_id)`. Check whether rejected messages still
show status=QUEUED in the DB, or whether the polling query needs to
exclude REJECTED status.

**To reproduce:** Run a supervised approval flow, reject a message,
then observe the sidebar badge on the target agent.

---

## P2 — Chat Window Auto-Scroll Broken — 🔄 IN PROGRESS

**Observed:** 2026-02-12
**Area:** ChatWidget scroll behavior
**Severity:** High (UX) — "really jarring"

After an agent responds, the chat scroll position jumps to the very
top of the conversation (white screen). User must scroll down manually.

**Attempts so far (all failed):**
1. QTimer.singleShot(10ms) — too early, layout not finished
2. Double-fire (0ms + 50ms) — still too early
3. verticalScrollBar().rangeChanged signal — fires before layout settles
4. Removed addStretch() spacer + rangeChanged + singleShot(0) — still jumps

**Current state:** Stretch spacer removed, messages stack top-down with
AlignTop, rangeChanged connected with deferred scroll. Still broken.

**Next approach to consider:** Alton wants to rethink the whole chat
display — possibly switch to a web-based renderer (QWebEngineView)
or a QTextBrowser/QTextEdit-based approach instead of QVBoxLayout
with QLabel widgets. These handle scroll anchoring natively.

---

## P3 — User Messages Truncated / Don't Wrap — ✅ FIXED 2026-02-12

**Fix:** Replaced `_MessageBubble`'s VBoxLayout + AlignRight (which
constrained the QLabel to its sizeHint, preventing word wrap) with an
HBoxLayout using stretch(1) + widget(3) ratio. User messages now get
~75% of available width and wrap properly. Removed the old 60px right
margin in favour of the stretch-based layout.

---

## F1 — Project-Level Agent Teams — ✅ COMPLETED 2026-02-12

Implemented ProjectManager, project combo in sidebar, project +/−
buttons, and per-agent project membership checkboxes in Settings tab.
18 unit tests in `tests/unit/test_project_manager.py`.

---

## F2 — File Attachments in Chat Messages

**Observed:** 2026-02-12
**Area:** ChatWidget input / Anthropic API integration
**Severity:** Feature — High priority

Users cannot attach files (images, documents, code files) to messages
sent to agents. This is a core capability of the Anthropic API
(images via base64 in content blocks, PDFs via document content blocks)
that Agora doesn't expose yet.

**Desired behavior:**
- Paperclip / attach button next to the message input box
- Drag-and-drop onto the chat area
- Support images (PNG, JPEG, GIF, WebP) and PDFs at minimum
- Show thumbnail/filename preview before sending
- Files sent as base64-encoded content blocks in the API call
- Consider integration with workspace files (attach from workspace)

**Implementation notes:**
- Anthropic Messages API supports `image` and `document` content types
- Images: `{"type": "image", "source": {"type": "base64", ...}}`
- PDFs: `{"type": "document", "source": {"type": "base64", ...}}`
- Max image size varies by model; need graceful resize/error handling
- Runtime._build_messages() needs to handle multi-block content

---

## F3 — Secure API Key / Secret Management

**Observed:** 2026-02-12
**Area:** MCP Registry, agent config, security
**Severity:** Feature — Medium priority (security)

MCP server configurations store API keys (GitHub PAT, etc.) in
plaintext — both in agent YAML files and in the MCP registry database.
Need a better approach than .env files or raw plaintext.

**Options to evaluate:**
- System keyring integration (via `keyring` Python package — uses
  GNOME Keyring / libsecret on Linux)
- Encrypted secrets store with master password
- Environment variable references (`$GITHUB_TOKEN`) resolved at
  server spawn time rather than stored
- Separate secrets.yaml with restricted file permissions (0600)

**Constraints:** Must work offline, no cloud dependency. Should
integrate with both the MCP registry UI and agent settings.

---

## F4 — Spellcheck in GUI Text Input Fields

**Observed:** 2025-07-11
**Area:** GUI — all text input fields (agent creation wizard, settings, chat input)
**Severity:** Feature — Medium priority (UX)

The Agora GUI does not provide spellcheck on text input fields. This
led to a typo in an agent ID (`marketing-manger` instead of
`marketing-manager`) that required a delete/recreate to fix, since
agent IDs are immutable.

**Desired behavior:**
- Red-underline spellcheck on all QLineEdit and QTextEdit/QPlainTextEdit
  widgets, especially:
  - Agent creation wizard (name, description, system prompt fields)
  - Settings/config editing panels
  - Chat message input
- Use system dictionary (hunspell/aspell on Linux) or a Qt-native
  spellcheck solution

**Implementation options:**
- `PyEnchant` + custom QSyntaxHighlighter that underlines misspelled words
- `QWebEngineView`-based text inputs (have native spellcheck via Chromium)
- `hunspell` bindings with a custom highlighter
- KDE's Sonnet framework (if available on Fedora)

**Notes:** Priority for the agent creation wizard fields — that's
where typos in IDs and names become permanent. Chat input is lower
priority since those messages are ephemeral.

---

## B1 — Sidebar/Chat Splitter Doesn't Resize Agent Panel

**Observed:** 2025-07-11
**Area:** MainWindow → `_build_central_widget()` → sidebar splitter
**Severity:** Bug — Medium (UX annoyance)

The horizontal QSplitter between the agent sidebar (left) and the
chat content area (right) only moves the chat panel. Dragging the
splitter handle does not resize the agent/sidebar panel — it stays
fixed at 220px regardless of handle position.

**Root cause:** `self._agent_list.setFixedWidth(220)` in
`_build_central_widget()` (main_window.py ~line 213). `setFixedWidth`
sets both minimumWidth AND maximumWidth to 220, which makes the
widget immovable by the splitter. The splitter handle moves but
only the right (content) panel responds.

**Fix:** Replace `setFixedWidth(220)` with `setMinimumWidth(160)`
(prevents collapsing too small) and set initial splitter sizes via
`splitter.setSizes([220, 980])` after adding both widgets. This
gives a sensible default width while allowing the user to drag
the handle to resize both panels.

Specifically in `_build_central_widget()`:
```python
# Replace:
self._agent_list.setFixedWidth(220)

# With:
self._agent_list.setMinimumWidth(160)
```

And after `self.setCentralWidget(splitter)`:
```python
splitter.setSizes([220, 980])
```

---

## B2 — Attachment Dialog Only Shows Images/PDFs — No Text Files

**Observed:** 2025-07-11
**Area:** ChatWidget → `_on_attach_clicked()` file dialog + `attachments.py` SUPPORTED_TYPES
**Severity:** Bug — High (blocks core workflow for text-based agents)

The 📎 attachment button opens a QFileDialog with filter
`"Supported Files (*.png *.jpg *.jpeg *.gif *.webp *.pdf)"`. This
means text files (`.txt`, `.md`, `.py`, `.yaml`, `.json`, `.odt`,
`.csv`, etc.) are invisible in the file browser. The user sees an
empty directory even though it contains files they want to share
with an agent.

**Root cause — two layers:**

1. **`attachments.py` — `SUPPORTED_TYPES` dict** (line ~37) only
   lists image MIME types and `application/pdf`. No text types at
   all. `guess_media_type()` returns `None` for `.txt`, `.md`, etc.,
   which causes the chat widget to skip those files with
   "Unsupported file type".

2. **`chat_widget.py` — `_on_attach_clicked()` file filter** (line
   ~698) hardcodes the same narrow extension list that matches
   SUPPORTED_TYPES. Even if SUPPORTED_TYPES were expanded, the file
   dialog wouldn't show the new types unless the filter is updated.

**Required changes:**

### Phase 1 — Text file support (immediate)
Add text MIME types to `SUPPORTED_TYPES` in `attachments.py`.
Update the file dialog filter in `_on_attach_clicked()`.
Update `build_content_blocks()` so text files are sent as
Anthropic `document` content blocks.

### Phase 2 — Extended format support (later)
- `.odt` (LibreOffice) — would need conversion to text/PDF first
- `.docx` — same, needs python-docx or similar
- Larger text files — may need chunking or summarization

**Anthropic API support:** The Messages API supports text files as
document content blocks with `media_type: "text/plain"` (and other
text types). No conversion needed for plain text — just base64 encode
and send.

**Impact:** This is blocking the CEO from sharing prompt files,
config files, and documentation with agents via the GUI attachment
button. Currently the only workaround is copy-paste of file contents
into the chat input, which is impractical for larger files.

---

## D1 — Architecture Documentation / Diagrams

**Observed:** 2025-07-11
**Area:** docs/ — project-wide documentation
**Severity:** Feature — Medium priority (technical debt)

Agora currently has no formal architecture diagrams or up-to-date
design documentation beyond the original `PROJECT_PLAN.md` (written
during Phase 1) and the `agora-project-prompt.md` (pre-development
planning document). The project has evolved significantly through
5 phases and neither document reflects the current state.

**What's needed:**

1. **Architecture overview diagram** — high-level component diagram
   showing Orchestrator, AgentRuntime, MessageBus, MCP Manager,
   GUI, Voice, and their interactions.

2. **Data flow diagrams** — message lifecycle (user → agent →
   bus → target agent → response), MCP tool call flow, sync vs
   async delivery paths.

3. **Database schema diagram** — current SQLite tables, relationships,
   and key queries.

4. **Component inventory** — current source file map with what each
   module owns (the project has grown well beyond the original
   PROJECT_PLAN.md structure).

5. **Updated PROJECT_PLAN.md** — mark completed phases, update
   architecture decisions log, close open questions that have been
   resolved.

6. **ADR (Architecture Decision Record) series** — retroactive ADRs
   for key decisions: PySide6 over GTK4, Claude Code runtime type,
   sync delivery design, workspace/attachment system, MCP registry
   approach.

**Format:** Mermaid diagrams in Markdown (renderable in GitHub and
most Markdown viewers). Store in `docs/architecture/`.

---

## F5 — View/Edit Layer 1 System Prompt via GUI

**Observed:** 2025-07-11
**Area:** GUI — Agent workspace panel / Settings tab
**Severity:** Feature — High priority (admin UX)

The Agora GUI currently has no way to view or edit an agent's base
system prompt (Layer 1 — the YAML-sourced prompt). The workspace
panel shows:
- **Instructions tab** (Layer 2 — runtime custom instructions)
- **Files tab** (Layer 3 — workspace files)
- **Settings tab** (model, tokens, voice)

But the actual system prompt — the most important configuration
for any agent — is invisible in the GUI. The only way to view or
edit it is through:
1. Direct YAML file editing on disk
2. MCP admin tools (agora_update_agent)
3. The Add Agent wizard (at creation time only)

**Desired behavior:**
- Add a "System Prompt" tab (or section in Settings tab) that
  displays the current Layer 1 system prompt from the YAML config
- Allow editing with a multi-line text area
- Save writes back to the YAML file (single source of truth)
- Include a "Reload" button to re-read from disk (in case of
  external edits via MCP or manual YAML editing)
- Consider read-only mode with an explicit "Edit" toggle to
  prevent accidental changes

**Implementation notes:**
- The YAML files in `config/agents/` are the single source of truth
- AgentConfig.system_prompt is already loaded at startup
- WorkspaceManager.save_custom_instructions() shows the pattern for
  the Layer 2 save — Layer 1 save would write to the YAML instead
- Need to handle the case where YAML is edited externally (by MCP
  or another process) — show "file changed" warning

---

## B3 — CodeAgentRuntime Missing `on_bus_send` Attribute (Sync Delivery Crash)

**Observed:** 2025-07-11
**Area:** `src/agora/core/orchestrator.py` → `_sync_deliver()` + `src/agora/code/runtime.py`
**Severity:** Bug — High (breaks inter-agent communication with code agents)

When sync mode is enabled and a message-type agent (e.g., EM) sends a
bus message targeting a code agent (e.g., programmer), the orchestrator
calls `_sync_deliver()` which does:

```python
saved_callback = oneshot.on_bus_send  # ← works for AgentRuntime
oneshot.on_bus_send = None             # ← CodeAgentRuntime has no such attr
```

`CodeAgentRuntime` doesn't implement the `on_bus_send` attribute that
`AgentRuntime` has. The orchestrator assumes both runtime types share
this interface.

**Error from logs:**
```
[ERROR] agora.core.runtime: Sync delivery to agora-programmer failed:
'CodeAgentRuntime' object has no attribute 'on_bus_send'
```

This happened **twice** in the session — once for B1 task dispatch and
once for B2 task dispatch.

**Fix options:**
1. **Add `on_bus_send` to CodeAgentRuntime** — add the attribute in
   `__init__` (set to `None`) and respect it in the message flow.
   Code agents probably shouldn't send bus messages directly (they
   use tools, not the bus), but the attribute must exist.
2. **Duck-type check in orchestrator** — use `hasattr(oneshot, 'on_bus_send')`
   before accessing it in `_sync_deliver()`.
3. **Both** — add the attribute AND add the safety check.

**Recommended:** Option 3. Add `self.on_bus_send = None` to
`CodeAgentRuntime.__init__()` (2 seconds) AND add a `hasattr` guard
in orchestrator (belt + suspenders).

---

## B4 — `edit_file` MCP Tool Receives Invalid Arguments from Agent

**Observed:** 2025-07-11
**Area:** MCP filesystem server → `edit_file` tool
**Severity:** Bug — Medium (tool call fails, agent retries and recovers)

The `edit_file` MCP tool failed twice with:
```
MCP error -32602: Input validation error: Invalid arguments for tool
edit_file: [
  {
    "expected": "array",
    "code": "invalid_type",
    "path": ["edits"],
    "message": "Invalid in..."
```

The `edits` parameter expects a JSON array but received something else
(likely a string or object). This is the **model** sending malformed
tool input — not an Agora bug per se, but we see it happening and
the agent self-corrects on retry.

**Analysis:** This is a known issue with LLMs and complex tool schemas.
The `edit_file` tool has a nested schema (array of objects with
`oldText`/`newText` properties). Models occasionally serialize the
edits incorrectly on the first attempt.

**Mitigation options:**
1. **Input coercion layer** — in MCPManager, if `edit_file` receives
   a single edit object instead of an array, wrap it in `[]` before
   forwarding to the server.
2. **Better tool description** — add an explicit example in the tool
   description showing the expected array format.
3. **Accept both formats** — if the MCP server is ours (filesystem
   server is from `@anthropic/mcp-filesystem`), we can't modify it.
   But we could intercept in MCPManager.

**Priority:** Low — the agent self-corrects. Log and move on.

---

## B5 — 429 Rate Limiting During Heavy Tool Use Sessions

**Observed:** 2025-07-11
**Area:** Anthropic API → rate limits
**Severity:** Operational — Medium

During a session with heavy MCP tool use (reading multiple files,
updating multiple agent configs), the Anthropic API returned two
429 (Too Many Requests) responses:

```
19:54:33 [429] Retrying in 28.000000 seconds
19:55:18 [429] Retrying in 43.000000 seconds
```

The anthropic SDK's built-in retry handled this gracefully (auto-retry
with exponential backoff), but the total wait was ~71 seconds. During
this time, the GUI was unresponsive because the runtime loop was blocked
waiting for the API.

**Root cause:** Opus 4.6 with 16384 max tokens + frequent tool calls =
high token throughput that hits rate limits.

**Impact:** The GUI froze during the backoff periods. The user force-
killed the process ("Killed" in the last log line).

**Mitigation options:**
1. **GUI responsiveness** — the API call + retry must not block the
   Qt event loop. Verify the runtime is truly async (not accidentally
   blocking). The SDK retry happens inside `httpx`, which should be
   async, but check if QtAsyncio is properly yielding.
2. **Rate limit awareness** — track API calls per minute, add a
   voluntary delay between rapid-fire tool rounds.
3. **Batch tool calls** — when making multiple `agora_update_agent`
   calls, the model fires them all in parallel. Consider whether the
   MCP server can batch operations.
4. **Show rate-limit status in UI** — when a 429 is received, show
   a status bar message like "Rate limited — retrying in 28s" so the
   user knows it's not frozen.

**Most impactful fix:** #4 — communicate the wait to the user.

---

## B6 — Event Loop Cleanup Warning on MCP Server Restart

**Observed:** 2025-07-11
**Area:** MCP server lifecycle → subprocess transport cleanup
**Severity:** Bug — Low (cosmetic warning, no functional impact)

When an agent's config is hot-reloaded and MCP servers restart:
```
Exception ignored in: <function BaseSubprocessTransport.__del__>
  ...
RuntimeError: Event loop is closed
```

This is a Python asyncio cleanup issue — when the old MCP subprocess
is garbage collected, it tries to close its transport on an event loop
that has already been closed. The new servers start fine.

**Fix:** In `MCPManager.stop()`, explicitly close subprocess
transports before closing the event loop. Or suppress the warning
with a `__del__` wrapper.

**Priority:** Low — purely cosmetic, no functional impact.

---

## B7 — GUI Becomes Unresponsive During Long Agent Turns

**Observed:** 2025-07-11
**Area:** GUI event loop + runtime interaction
**Severity:** Bug — High (user had to force-kill the app)

During a long agent turn with many tool calls (reading files,
searching, updating configs), the GUI became unresponsive enough
that the user force-killed it. The session log shows:
- 20+ sequential MCP tool calls
- Two 429 rate-limit retries totaling ~71s of waiting
- Total turn: ~8 minutes of tool-call loop before response
- Final log line: `Killed` (user sent SIGKILL)

**Root cause hypothesis:** Even though the Anthropic API calls are
async, the rapid-fire tool call → API call → tool call cycle may
not be yielding to the Qt event loop frequently enough. Each API
response triggers immediate tool execution, which triggers another
API call, with no `await asyncio.sleep(0)` or `QApplication.processEvents()`
between them.

**Combined with B5** (rate limiting), the GUI was stuck in a loop
of: tool call → API call → 429 → 28s wait → retry → tool call →
API call → 429 → 43s wait → retry → ... with no UI updates.

**Fix options:**
1. **Yield between tool rounds** — insert `await asyncio.sleep(0)`
   between tool calls to let Qt process events.
2. **Progress indicator** — show tool call activity in the status
   bar so user knows the agent is working, not frozen.
3. **Cancel button** — allow the user to abort a long turn.
4. **Rate-limit feedback** — (same as B5 #4) show "Waiting for
   rate limit..." in UI.

**Priority:** High — this directly caused a force-kill.

---

## F6 — Domain-Scoped Information Request Protocol

**Observed:** 2025-07-11
**Area:** Inter-agent communication / message bus protocol
**Severity:** Feature — Medium priority (team discipline)

Currently, agents with broad filesystem access (like the Agora EM
and DevOps engineer) can read any project's files directly, bypassing
the domain-owning Engineering Manager. This breaks encapsulation —
the EM is the API for their project; the codebase is the private
implementation.

**Problem demonstrated:** When setting up the DevOps agent's IT Agent
infrastructure context, the Agora EM read IT Agent's Dockerfiles,
docker-compose.yml, and .env.example directly instead of asking the
IT Agent EM to provide curated infrastructure context.

**Interim solution (implemented):**
- Prompt-level rules: Each agent's system prompt now includes explicit
  cross-domain communication rules stating they must NOT read other
  projects' files and must ask the owning EM instead.
- Filesystem MCP scoping: Each EM's filesystem MCP is scoped to only
  their project directory (Layer 2 enforcement).
- DevOps has explicit rules distinguishing infrastructure files (their
  domain — may read directly) from application files (must ask EM).

**Desired architectural solution:**
A structured bus message pattern for cross-domain information requests:

```
Message Type: domain-info-request
From: agora-engineering-manager
To: it-agent-engineer
Request-Type: infrastructure-summary
Purpose: Setting up DevOps agent context for container management
```

The receiving EM would have templates or standard "information packages"
they can provide:
- `infrastructure-summary` — Docker, ports, services, health checks
- `coding-standards-summary` — Key patterns, conventions, anti-patterns
- `api-surface` — Public endpoints, auth, response formats
- `project-status` — Current phase, blockers, sprint focus

This ensures:
1. Consistent, curated responses (not raw file dumps)
2. The EM controls what's shared about their domain
3. Audit trail of cross-domain information flow
4. Scales to larger teams without everyone reading everyone's code

**Implementation considerations:**
- New `domain-info-request` message type on the bus (or use existing
  `query` type with metadata)
- Template responses per EM that can be generated on demand
- Could integrate with workspace files — EM maintains exportable
  "domain summaries" that are auto-included in responses

---

## F7 — Agora PM MCP Server (Project Management)

**Created:** 2026-02-13
**Area:** New module — `src/agora/pm/`
**Priority:** High — enables centralized project management
**Status:** SPEC COMPLETE — ready for implementation
**Spec:** `docs/SPEC_PM_MCP_SERVER.md`

Build a new MCP server that gives the Project Manager agent structured
project management capabilities. Replaces scattered markdown files
(`BACKLOG.md`, `PROJECT_PLAN.md`, `SPRINT_BACKLOG.md`) across project
directories with a centralized, queryable SQLite database.

**Components:**
- `src/agora/pm/models.py` — Pydantic models (Task, Milestone, Note, Report)
- `src/agora/pm/database.py` — Schema SQL + init helper
- `src/agora/pm/manager.py` — PMManager class with all CRUD + query logic
- `src/agora/pm/mcp_server.py` — FastMCP server (22 tools)
- `tests/unit/test_pm_manager.py` — Unit tests

**Key features:**
- Auto-generated project-prefixed task IDs (AGORA-001, ITA-001, QBI-001)
- Milestone tracking with target dates
- Task lifecycle: backlog → ready → in_progress → review → done
- Blocker tracking with cross-task dependencies
- Notes/comments on tasks and projects
- Dashboard view for CEO cross-project overview
- Report generation and storage

**Implementation:** Claude Code via VS Code (uses Max plan, not API credits)
**Status:** ✅ IMPLEMENTED 2026-02-13 — 5 files created, 26 tests passing, 20 MCP tools

---

## B8 — Chat Scroll Area Accumulates Excess Whitespace

**Observed:** 2026-02-13
**Area:** ChatWidget → scroll area / message layout
**Severity:** Bug — Medium (cumulative UX degradation)

The chat scroll area accumulates excessive whitespace below the last
message. The scrollbar handle position indicates the viewport is only
about 1/4 to 1/3 of the total scrollable area, with the rest being
blank space below the conversation.

This appears to be a **cumulative issue** — it seems fine at first but
gets progressively worse with each message added. Likely related to
how new space is allocated for each message in the scroll content
widget.

**Possibly related to P2** (auto-scroll broken) — both involve the
scroll area's content size calculation. The stretch/spacer removal
that was attempted for P2 may have introduced or worsened this.

**Likely location:** `ChatWidget._add_message_bubble()` or the
QVBoxLayout management in the scroll content area. Each new message
may be adding space without properly constraining the total content
height.

**To reproduce:** Have a conversation with 8-10+ messages. Observe
the scrollbar handle — it should be near the bottom if viewing the
latest messages, but instead it's much higher, indicating large
amounts of empty space below.

---

## B9 — Inter-Agent Bus Messages Not Reaching Target Agents

**Observed:** 2026-02-13
**Area:** Orchestrator sync delivery + async pickup + GUI agent selection
**Severity:** Bug — Critical (blocks all inter-agent communication)

Multiple interconnected issues prevent agents from communicating via
the message bus:

### Issue A: Sync delivery to code agents crashes (= B3)
When sync mode is on and a `messages`-type agent sends to a `code`-type
agent, `_sync_deliver()` crashes on `CodeAgentRuntime` missing
`on_bus_send`. Messages stay `queued` forever.

### Issue B: Sync delivery failures mark messages misleadingly
When sync delivery to a `messages`-type agent times out or errors,
`_fallback_to_async()` is called. This updates metadata but leaves
status as `delivered` (the publish call in some paths transitions
the status). The message then appears "delivered" but was never
actually processed by the target — `read_at` is `null`.

The `get_pending()` query looks for `status = 'queued'` — so a
message marked `delivered` (but never read) falls through the cracks.
Neither sync nor async delivery will pick it up again.

### Issue C: No async pickup on agent selection in GUI
The GUI does not call `orchestrator.process_pending()` when the user
selects an agent in the sidebar. This means `queued` messages only
get delivered if sync mode catches them. In async mode, messages
simply accumulate with no delivery trigger.

The `process_pending()` method exists on the orchestrator and works
correctly — it's just never called by the GUI.

### Issue D: Agents cannot send bus messages to offline agents
The `_sync_deliver()` method calls `get_runtime()` for the target,
which creates a full runtime (MCP servers and all). This is expensive
and can timeout, especially if the target has slow-starting MCP
servers. For agents that nobody has chatted with yet, this means
the first bus message to them will likely fail.

### Fixes Needed:

1. **B3 fix** — add `self.on_bus_send = None` to `CodeAgentRuntime.__init__`

2. **Fix `_fallback_to_async` status** — ensure the message status
   stays `queued` (not `delivered`) after sync fallback so async
   pickup can find it later.

3. **Call `process_pending()` on agent selection** — in
   `main_window.py`'s agent selection handler, after creating/
   getting the runtime, call `orchestrator.process_pending(agent_id)`
   and inject any responses into the chat.

4. **Consider lightweight delivery** — for async mode, don't create
   a full runtime for the target. Just queue the message. When the
   user opens that agent's chat, pending messages appear.

**Impact:** This blocks ALL inter-agent communication. The IT Agent EM
sent a message to the PM that was never processed. The Agora EM sent
two messages to the Agora Programmer that are still queued. No agent
can talk to any other agent right now.

---

## B10 — Voice Duplex Dead After App Restart Until Toggled Off/On

**Observed:** 2026-02-13
**Area:** Voice subsystem — duplex (full-duplex voice) init on startup
**Severity:** Bug — Medium (UX, has a manual workaround)

After restarting the application, full-duplex voice did not work on
startup. The user had to **toggle voice duplex OFF and then back ON**
to get it functioning. Once toggled, it worked correctly.

This points to an **initialization ordering / state bug** — the duplex
pipeline (mic capture, TTS playback, or the Unmute/WebSocket bridge)
comes up in a bad or half-initialized state on a fresh launch. The
off→on toggle tears down and rebuilds the pipeline, which fixes it.

**Hypotheses to investigate:**
- The duplex session is started before its dependency (TTS service,
  audio device, or WebSocket to the voice backend) is actually ready,
  so the initial connect silently fails.
- Saved "voice on" state is restored from config and the startup path
  that auto-enables it differs from the manual toggle path (toggle
  path does extra setup the startup path skips).
- Audio device/stream isn't acquired until the toggle handler runs.

**Likely fix direction:** Make the startup auto-enable path call the
*same* code as the manual toggle (single shared enable/disable routine),
and/or defer enabling duplex until the voice backend signals ready.

**To reproduce:** Restart the app with voice duplex configured on.
Observe duplex is non-functional. Toggle it off, then on — now works.

**Note:** Observed mid voice-uplift work, so this may already be in
flux. Confirm against the current voice pipeline state before fixing.

---

*Add new items above this line.*

---

## P0 (architecture invariant) — Unmetered Anthropic API Exits Bypass the Budget Gate

**Observed:** 2026-06-20 (confirmed; second instance of the same class)
**Area:** provider / runtime / budget enforcement — cross-cutting
**Severity:** High (safety-of-autonomy), low immediate $

**The invariant that must hold:** *every* call that spends money against the
Anthropic API routes through the single metered chokepoint
(`UsageTracker.log_usage()` → feeds `Dispatcher.daily_cost_for_agent` → the daily
budget ceiling). Money must not be able to leave the building through a path the
budget gate cannot see. This is load-bearing for daemon autonomy: the budget
ceiling is the safety mechanism, and an unmetered exit silently weakens it.

**Two confirmed leaks of this class so far:**
1. **GUI provider health checks** (this finding). `AnthropicProvider.health_check()`
   called `client.messages.create()` on an *ephemeral* provider, no `UsageTracker`
   in scope. ~1,800 calls/hour, ~$9.50/mo, $0 in `usage_log`. Being fixed via
   Option B (last-real-message status; delete the timer + ephemeral probe) — see
   `docs/sessions/healthcheck_fix_brief.md`.
2. **Voice spend** (bus message `4ecbb595`). Shim → runtime directly; the
   dispatcher's `daily_cost_for_agent` gate never sees voice turns.

**Why this is a backlog *class*, not two one-offs:** two accidental discoveries of
the same hole strongly imply more exist. The fix is not whack-a-mole — it's a
deliberate audit: enumerate every code path that issues an Anthropic request
(`grep` the SDK call surface: `messages.create`, `client.messages`,
`AsyncAnthropic`, any direct `httpx` to `api.anthropic.com`) and prove each either
(a) routes through `log_usage()`, or (b) is intentionally free (e.g. `/v1/models`,
`count_tokens`) and documented as such. Anything else is a leak.

**Rust-conducive framing:** this is exactly the kind of contract that must be true
and documented in Python *before* the core rewrite — the Rust port should inherit
"one metered chokepoint for paid calls" as an invariant, not rediscover the leaks.
Clean the contract now; port the clean contract later.

**Owner:** cross-cutting economics track (held in the Desktop architecture thread,
alongside prompt-caching design — both live in the provider/runtime layer).
**Effort:** 1 audit session + however many small fixes it surfaces.
