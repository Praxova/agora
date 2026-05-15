# Agora Documentation Update Plan

**Created:** 2026-03-03  
**Purpose:** Systematic documentation refresh following the SQLite → PostgreSQL migration and significant feature additions across all phases.

---

## Why This Exists

The current documentation is substantially out of date:

| Document | Last Reflects | Reality |
|----------|--------------|---------|
| README.md | Phase 1 skeleton | Phase 3+ fully shipped |
| CLAUDE.md | Phase 1 (SQLite, no GUI) | PostgreSQL, full GUI, providers, voice |
| PROJECT_PLAN.md | 2025-02-11 initial planning | Phase 4 complete, Phase 5 largely done |
| docs/ | Milestone prompt archives | No living architecture reference |

The project structure advertised in existing docs is also wrong — the following directories exist and are undocumented: `providers/`, `pm/`, `voice/`, `code/`.

---

## Documentation Output Targets

After this effort, the following will be authoritative and current:

| File | Purpose | Audience |
|------|---------|---------|
| `README.md` | Quick start, what it is, how to run it | New users, GitHub visitors |
| `CLAUDE.md` | Developer context for Claude Code sessions | Claude (AI assistant) |
| `docs/PROJECT_PLAN.md` | Roadmap, milestone status, ADL | Project stakeholders |
| `docs/ARCHITECTURE.md` | System design, component diagram, data flow | Developers |
| `docs/DATABASE.md` | PostgreSQL schema, connection setup, migration notes | Developers / DevOps |
| `docs/PROVIDERS.md` | LLM provider abstraction layer | Developers |
| `docs/MCP.md` | Per-agent MCP manager + admin MCP server | Developers / Agent config |
| `docs/PM_SYSTEM.md` | Project management subsystem (pm/) | Developers |
| `docs/CLI.md` | Full CLI reference | Users |
| `docs/GUI.md` | GUI architecture, widget inventory | Developers |
| `docs/VOICE.md` | Voice pipeline (STT/TTS) | Developers |
| `docs/TESTING.md` | Test structure, how to run, fixture patterns | Developers |
| `docs/AGENT_CONFIG.md` | YAML schema for agent definitions | Agent authors |
| `docs/DEPLOYMENT.md` | Docker, systemd, env vars, postgres setup | DevOps / Alton |

---

## Chunking Strategy

Each session will read a coherent set of source files, then write or update only the documentation that pertains to those files. Context budget per session is kept under ~150 KB of source to leave room for the documentation writing itself.

Files are grouped by **logical responsibility**, not physical directory, so cross-cutting concerns get documented together.

---

## Sessions

### Session 1 — Foundation: Database & Models
**Source files to read (~32 KB):**
- `src/agora/core/database.py` (16 KB)
- `src/agora/core/models.py` (10 KB)
- `src/agora/core/config.py` (2 KB)
- `pm/database.py` (3.5 KB)
- `pm/models.py` (2.4 KB)

**Docs to produce:**
- `docs/DATABASE.md` (new — PostgreSQL schema, DSN config, connection pool, migration notes from SQLite)
- Partial input to `docs/ARCHITECTURE.md` (data model section)

**Why first:** Every other component depends on the data layer. Getting this right establishes the vocabulary (table names, field names, status enums) used throughout all other docs.

---

### Session 2 — Core Communication: Bus, Registry, Orchestrator
**Source files to read (~41 KB):**
- `src/agora/core/bus.py` (10 KB)
- `src/agora/core/registry.py` (5 KB)
- `src/agora/core/orchestrator.py` (26 KB)

**Docs to produce:**
- `docs/ARCHITECTURE.md` (primary — component diagram, message flow, sync/async modes)
- Update `docs/PROJECT_PLAN.md` Phase 4 status

**Why second:** The bus and orchestrator are the heart of Agora. The architecture doc cannot be written without these.

---

### Session 3 — Core Services: Runtime, Workspace, Usage, Attachments
**Source files to read (~94 KB):**
- `src/agora/core/runtime.py` (35 KB)
- `src/agora/core/workspace.py` (13 KB)
- `src/agora/core/usage.py` (10 KB)
- `src/agora/core/attachments.py` (12 KB)
- `src/agora/core/project_manager.py` (7.4 KB)
- `src/agora/core/mcp_registry.py` (14 KB)

**Docs to produce:**
- Append to `docs/ARCHITECTURE.md` (runtime, workspace, usage subsystems)
- `docs/AGENT_CONFIG.md` (yaml schema, driven by config_manager + registry)

**Note:** `config_manager.py` (12 KB) may push this session slightly over budget — split off if needed.

---

### Session 3b — Config Manager (overflow from Session 3 if needed)
**Source files to read (~24 KB):**
- `src/agora/core/config_manager.py` (12 KB)
- `src/agora/core/mcp_registry.py` (14 KB, if not covered in 3)
- `config/agents/` YAML examples

**Docs to produce:**
- `docs/AGENT_CONFIG.md` (finalize)

---

### Session 4 — Provider Abstraction Layer
**Source files to read (~47 KB):**
- `src/agora/providers/base.py` (9 KB)
- `src/agora/providers/factory.py` (3 KB)
- `src/agora/providers/anthropic_provider.py` (10 KB)
- `src/agora/providers/ollama_provider.py` (13 KB)
- `src/agora/providers/openai_compatible.py` (12 KB)

**Docs to produce:**
- `docs/PROVIDERS.md` (new — provider interface, how to add a provider, Anthropic vs Ollama vs OpenAI-compatible differences)
- Update `README.md` tech stack section

---

### Session 5a — MCP Manager
**Source files to read (~17 KB):**
- `src/agora/mcp/manager.py` (17 KB)
- `src/agora/mcp/__init__.py` (133 B)

**Docs to produce:**
- `docs/MCP.md` (first half — per-agent MCP lifecycle, SelectorEventLoop workaround, server config format)

**Note:** `admin_server.py` is 65 KB and gets its own session.

---

### Session 5b — MCP Admin Server
**Source files to read (~66 KB):**
- `src/agora/mcp/admin_server.py` (65.6 KB)

**Docs to produce:**
- Append to `docs/MCP.md` (admin server tools catalogue, how agents use agora-admin MCP)

**Note:** This is a large file. The session should focus on inventorying tools and documenting the admin protocol, not reading every line of handler logic.

---

### Session 6 — Project Management Subsystem
**Source files to read (~43 KB):**
- `src/agora/pm/manager.py` (18 KB)
- `src/agora/pm/mcp_server.py` (21 KB)
- `src/agora/pm/__init__.py` (79 B)

**Docs to produce:**
- `docs/PM_SYSTEM.md` (new — what the PM system does, how projects map to agents, MCP server tools exposed)

---

### Session 7 — CLI
**Source files to read (~27 KB):**
- `src/agora/cli/main.py` (27 KB)

**Docs to produce:**
- `docs/CLI.md` (new — full command reference with examples)
- Update `README.md` Quick Start section

---

### Session 8 — GUI Core
**Source files to read (~60 KB):**
- `src/agora/ui/app.py` (3 KB)
- `src/agora/ui/main_window.py` (57.5 KB)

**Docs to produce:**
- `docs/GUI.md` (new — main window architecture, signal flow, async patterns)

---

### Session 9 — GUI Widgets: Conversation & Agent Management
**Source files to read (~88 KB):**
- `src/agora/ui/widgets/chat_widget.py` (44 KB)
- `src/agora/ui/widgets/agent_directory.py` (19 KB)
- `src/agora/ui/widgets/agent_wizard.py` (25 KB)

**Docs to produce:**
- Append to `docs/GUI.md` (chat widget, agent directory, wizard)

---

### Session 10 — GUI Widgets: Infrastructure Panels
**Source files to read (~150 KB — may need to split):**
- `src/agora/ui/widgets/approval_panel.py` (14 KB)
- `src/agora/ui/widgets/bus_viewer.py` (11 KB)
- `src/agora/ui/widgets/broadcast_composer.py` (6 KB)
- `src/agora/ui/widgets/mcp_dashboard.py` (6 KB)
- `src/agora/ui/widgets/mcp_registry_panel.py` (34 KB)
- `src/agora/ui/widgets/pm_dashboard_widget.py` (30 KB)
- `src/agora/ui/widgets/usage_panel.py` (11 KB)
- `src/agora/ui/widgets/voice_controls.py` (4 KB)
- `src/agora/ui/widgets/workspace_panel.py` (34 KB)

**Split guidance:** If context is tight, do approval/bus/broadcast/mcp_dashboard in 10a, and mcp_registry_panel/pm_dashboard/usage_panel/voice_controls/workspace_panel in 10b.

**Docs to produce:**
- Append to `docs/GUI.md` (widget inventory, each panel's purpose and key signals)

---

### Session 11 — Voice Pipeline
**Source files to read (~19 KB):**
- `src/agora/voice/__init__.py` (2.6 KB)
- `src/agora/voice/audio.py` (8 KB)
- `src/agora/voice/stt_client.py` (4.5 KB)
- `src/agora/voice/tts_client.py` (4 KB)

**Docs to produce:**
- `docs/VOICE.md` (new — Whisper STT, Kokoro TTS, audio pipeline, voice config)

---

### Session 12 — Code Execution Subsystem
**Source files to read (~17 KB):**
- `src/agora/code/runtime.py` (17 KB)

**Docs to produce:**
- Section in `docs/ARCHITECTURE.md` or standalone `docs/CODE_EXECUTION.md`

---

### Session 13 — Tests
**Source files to read (selected, ~80 KB):**
- `tests/conftest.py` (9.5 KB)
- `tests/unit/test_models.py` (2.8 KB)
- `tests/unit/test_bus.py` (7.9 KB)
- `tests/unit/test_runtime.py` (27 KB)
- `tests/unit/test_sync_delivery.py` (16 KB)
- Representative integration tests

**Docs to produce:**
- `docs/TESTING.md` (new — test structure, how to run, fixture patterns, mock strategies, PostgreSQL test database setup)

---

### Session 14 — Deployment & Operations
**Source files to read (~10 KB):**
- `docker-compose.yml`
- `setup.sh`
- `.env.example`
- `Makefile`
- `pyproject.toml`
- `scripts/` directory

**Docs to produce:**
- `docs/DEPLOYMENT.md` (new — PostgreSQL setup, docker-compose, env vars, systemd service, development vs production)

---

### Session 15 — Final Integration Pass (Top-Level Docs)
**Read:** All docs produced in sessions 1–14 + current README.md, CLAUDE.md, PROJECT_PLAN.md

**Produce (final rewrites):**
- `README.md` — complete rewrite with accurate structure, tech stack, quick start
- `CLAUDE.md` — complete rewrite with current phase status, key files, architecture decisions
- `docs/PROJECT_PLAN.md` — update milestone status, ADL, open questions

**This session does no source reading — only cross-referencing the doc drafts for consistency.**

---

## Quality Principles

**1. Source-driven, not memory-driven.**  
Every factual claim in documentation must be verified by reading the actual source file in that session. Do not rely on prior knowledge of what the code "should" do.

**2. PostgreSQL-first language.**  
All database references use PostgreSQL terminology: connection pool, asyncpg, DSN, `TIMESTAMPTZ`, etc. Remove all SQLite/aiosqlite references from living docs. SQLite may be mentioned only in migration history sections.

**3. Actual current status, not aspirational.**  
If a feature is implemented, say it's implemented. If a milestone is complete, mark it complete. Do not copy wishful-future language from old planning docs.

**4. Cross-reference consistency.**  
Every module referenced in ARCHITECTURE.md should have a matching entry in the relevant detailed doc. README.md's project structure tree must match reality.

**5. CLAUDE.md is special.**  
CLAUDE.md is read at the start of every coding session by the AI assistant. It must be compact (under 200 lines), accurate, and action-oriented — not a tutorial. It is the most important document to get right.

**6. One session, one focus.**  
Do not attempt to update README.md, CLAUDE.md, and a module doc in the same session. Context contamination leads to inconsistency. Top-level docs are written only in Session 15.

**7. Dead code is a documentation problem too.**  
Code that is unreachable, contradicts the active architecture, or existed only for a superseded implementation creates misleading context for both humans and AI assistants reading the codebase. It should be deleted, not documented.

**8. Every session must append a Cleanup Flags section.**  
At the end of each documentation session, the producing agent must append a `## Cleanup Flags` section to the doc it produced. Format:

```markdown
## Cleanup Flags
<!-- Accumulated by Session N for Session 16 -->
- `path/to/file.py` — reason it should be deleted or reconciled
- `path/to/other.py:42` — specific dead function or import
```

Session 16 will read all `## Cleanup Flags` sections across all produced docs as its primary work list. If a session finds nothing to flag, it still adds the section with "None found."


---

## Session 16 — Codebase Cleanup

**Goal:** Delete or reconcile anything that is dead, misleading, or contradicts the current architecture. This runs *after* Session 15 so documentation accurately reflects what's removed.

**What to look for:**

- **Dead code contradicting the active schema** — e.g., `pm/database.py` contains SQLite DDL that is never called at runtime and conflicts with the PostgreSQL schema in `core/database.py`. Either delete the file or replace it with a stub that explains why it exists.
- **Orphaned migration scripts** — any one-off SQLite→PostgreSQL migration scripts in `scripts/` that have already been run and have no ongoing value.
- **Stale milestone prompt archives** — files in `docs/prompts/` and `docs/` like `milestone-3.2-prompt.md` etc. These served their purpose during development. Evaluate whether to keep them in a `docs/archive/` folder or delete them outright. They add noise for anyone reading the docs tree.
- **Unused imports and dead functions** — a `ruff check --select F401,F811` pass will surface these cheaply.
- **Empty or near-empty `__init__.py` stubs** — `src/agora/agents/__init__.py` is 80 bytes; confirm whether the `agents/` directory has a future purpose or is a leftover scaffold.
- **`.env` committed secrets check** — verify `.env` is in `.gitignore` and no real keys appear in `.env.example`.
- **`=6.6` mystery file** — there is a file literally named `=6.6` in the project root. This is almost certainly a botched pip install command (`pip install package=6.6` where the `=6.6` got written as a file). Should be deleted.

**Process:**
1. Read the cleanup notes accumulated from Sessions 1–15 (each session should note dead code encountered as a "Cleanup flag").
2. For each flagged item: delete, archive, or add a clear comment explaining why it exists.
3. Run `ruff check` and `mypy src/` after deletions to confirm nothing living depended on removed code.
4. Update `docs/PROJECT_PLAN.md` Architecture Decision Log with a "2026-03 codebase cleanup" entry.

**Deliverable:** A clean `git diff` with only deletions and a short `docs/CLEANUP_LOG.md` noting what was removed and why.

---

## Progress Tracking

| Session | Focus | Status |
|---------|-------|--------|
| 1 | Database & Models | ✅ Complete — `docs/DATABASE.md` produced; `pm/database.py` SQLite DDL flagged for cleanup |
| 2 | Bus, Registry, Orchestrator | ✅ Complete — `docs/ARCHITECTURE.md` expanded (bus, registry, orchestrator, diagrams); `docs/PROJECT_PLAN.md` updated with accurate phase status; 3 cleanup flags raised |
| 3 | Runtime, Workspace, Usage, Attachments | ✅ Complete — Appended to `docs/ARCHITECTURE.md` (runtime, workspace, usage, attachments, project manager, MCP registry) |
| 3b | Config Manager (overflow) | ✅ Complete — `docs/AGENT_CONFIG.md` produced |
| 4 | Provider Layer | ✅ Complete — `docs/PROVIDERS.md` produced; 7 cleanup flags raised (legacy Anthropic imports in runtime, stale SQLite refs in agent YAMLs, outdated README tech stack) |
| 5a | MCP Manager | ✅ Complete — `docs/MCP.md` produced (first half); 5 cleanup flags raised (stale SQLite refs in agent system prompts, inline imports in manager.py, orphaned .bak file) |
| 5b | MCP Admin Server | ✅ Complete — Appended to `docs/MCP.md` (admin server tool catalogue, 32 tools) |
| 6 | PM System | ✅ Complete — `docs/PM_SYSTEM.md` produced |
| 7 | CLI | ✅ Complete — `docs/CLI.md` produced |
| 8 | GUI Core | ✅ Complete — `docs/GUI.md` produced (app.py, main_window.py); 5 cleanup flags raised |
| 9 | GUI Widgets: Chat & Agents | ✅ Complete — Appended to `docs/GUI.md` (chat_widget, agent_directory, agent_wizard); 9 cleanup flags raised including 3 functional bugs (scroll pathology, double-scroll, private attribute access) |
| 10 | GUI Widgets: Infrastructure | ✅ Complete — Appended to `docs/GUI.md` (approval_panel, bus_viewer, broadcast_composer, mcp_dashboard, mcp_registry_panel, pm_dashboard_widget, usage_panel, voice_controls, workspace_panel); 10 cleanup flags raised including 4 functional/architectural issues (dead slot, private method access, stale recipients snapshot, duplicated color constants) |
| 11 | Voice Pipeline | ✅ Complete — `docs/VOICE.md` produced |
| 12 | Code Execution | ✅ Complete — `docs/CODE_EXECUTION.md` produced |
| 13 | Tests | ✅ Complete — `docs/TESTING.md` produced |
| 14 | Deployment & Operations | ✅ Complete — `docs/DEPLOYMENT.md` produced |
| 15 | Final Integration (README, CLAUDE.md, PROJECT_PLAN) | ✅ Complete — README.md, CLAUDE.md, PROJECT_PLAN.md fully rewritten |
| 16 | Codebase Cleanup (dead code, stale files, ruff pass) | ✅ Complete — `docs/CLEANUP_LOG.md` produced |
