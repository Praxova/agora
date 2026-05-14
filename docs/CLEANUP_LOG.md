# Cleanup Log — Session 16

**Date:** 2026-03-03  
**Source:** Aggregated cleanup flags from Sessions 1–15 (see `docs/DOC_UPDATE_PLAN.md` for flag origins)

---

## Deleted Files

| File | Reason |
|------|--------|
| `=6.6` | Botched `pip install` artifact — stray filename from a malformed shell command |
| `milestone-1.3-deploy.sh` | Phase 1 deployment script; referenced tarball no longer exists |
| `config/agents/programmer.yaml.bak` | Backup file; `.bak` files not loaded by registry, pure noise |
| `scripts/fix_test_fixtures.py` | One-time SQLite→PostgreSQL migration utility; migration complete |
| `scripts/convert_sql_placeholders.py` | One-time migration tool; no ongoing value |
| `scripts/seed_mcp_registry.py` | Superseded by `scripts/populate_mcp_registry.py` |
| `src/agora/pm/database.py` | SQLite DDL (`AUTOINCREMENT`, `datetime('now')`) never called at runtime; PM tables defined in `core/database.py` with PostgreSQL syntax |
| `src/agora/pm/models.py` | Pydantic models (`Task`, `Milestone`, `Note`, `Report`) — confirmed zero imports in `src/` or `tests/` |

---

## Archived Files

Moved to `docs/archive/` (directory already existed from prior session):

| File | New Location |
|------|-------------|
| `docs/milestone-3.2-prompt.md` | `docs/archive/milestone-3.2-prompt.md` |
| `docs/milestone-3.3-prompt.md` | `docs/archive/milestone-3.3-prompt.md` |
| `docs/milestone-3.4-prompt.md` | `docs/archive/milestone-3.4-prompt.md` |
| `docs/milestone-3.5-prompt.md` | `docs/archive/milestone-3.5-prompt.md` |
| `docs/phase5-starting-prompt.md` | `docs/archive/phase5-starting-prompt.md` |
| `docs/PROMPT_8_IMPLEMENTATION.md` | `docs/archive/PROMPT_8_IMPLEMENTATION.md` |
| `docs/SPEC_PM_MCP_SERVER.md` | `docs/archive/SPEC_PM_MCP_SERVER.md` |
| `docs/SPEC_BUS_FIXES.md` | `docs/archive/SPEC_BUS_FIXES.md` |
| `docs/CONTINUATION_PROJECT_TEAMS.md` | `docs/archive/CONTINUATION_PROJECT_TEAMS.md` |

---

## Agent YAML Updates

### `config/agents/agora-engineering-manager.yaml`
- "SQLite" → "PostgreSQL" in Technology Stack section
- "aiosqlite" → "asyncpg"
- "Fedora" → "Ubuntu 24.04"
- "FastAPI, WebSockets" → "PySide6/Qt6"
- "HTML/CSS/JS (vanilla)" → "PySide6/Qt6"
- `data/agora.db` path references → `AGORA_DATABASE_URL`

### `config/agents/agora-programmer.yaml`
- "SQLite" → "PostgreSQL"
- "aiosqlite" → "asyncpg"
- Added `# TODO:` comment on empty `mcp_servers: []` explaining the intentional state

### `config/agents/it-agent-dev-ops.yaml`
- "SQLite (aiosqlite)" → "PostgreSQL (asyncpg)"
- `data/agora.db` → PostgreSQL reference

### All agent YAMLs
- Scanned all files in `config/agents/` for `YOUR_TOKEN_HERE` / `your_bot_token_here` / `your_key_here` literals
- Replaced with `${VAR_NAME}` syntax matching existing conventions in each file

---

## Config File Fixes

### `.env.example`
- Updated database DSN port from `5432` to `5433` (host-mapped port per `docker-compose.yml` and `core/config.py` default)

### `pyproject.toml`
- Removed `aiosqlite>=0.20.0` from `[project] dependencies` — migration complete, not imported anywhere in `src/`

### `requirements.txt`
- Deleted; was out of sync with `pyproject.toml`
- Updated `setup.sh` to use `pip install -e ".[dev]"` instead

### `setup.sh`
- Fixed Python version check comment: "Check Python 3.12" (was incorrectly referencing 3.11)
- Updated `pip install` call to use `pip install -e ".[dev]"`
- Added missing directories to `mkdir -p` block: `providers/`, `pm/`, `voice/`, `code/`

---

## Source Code Changes

### `src/agora/core/orchestrator.py`
- Moved inline `import json` from `_fallback_to_async()` to module level (was duplicate — `json` already imported at top; removed the inline copy)
- Refactored `_fallback_to_async()` to use `self.bus.db.execute()` / `self.bus.db.fetchrow()` helpers instead of direct `self.bus.db.pool.acquire()` — fixes QtAsyncio incompatibility in GUI mode

### `src/agora/mcp/manager.py`
- Moved inline `import os, re` from `_connect_server()` to module level

### `src/agora/mcp/admin_server.py`
- Moved `import yaml` from `_load_yaml_file()` and `_save_yaml_file()` to module level
- Removed inline duplicate `import os` from `agora_get_status()` (already at module level)
- Moved `import uuid` from multiple Phase C tool functions to single module-level import
- Removed unused `import asyncio` surfaced by ruff (introduced by inline-import consolidation)

### `src/agora/code/runtime.py`
- Moved inline imports to module level (as flagged by Session 12)

### `src/agora/core/runtime.py`
- Deleted `_extract_tool_calls()` static method — no callers in `src/` or `tests/`
- Deleted `_extract_text()` static method — no callers in `src/` or `tests/`
- Updated `UsageTracker` try/except guard comment: now explains the guard is intentional (circular import prevention in certain test configurations), not provisional uncertainty
- `AGENT_TOOLS` and `BUS_SEND_TOOL` dicts retained — test suite references `AGENT_TOOLS` (see Dead Code Retained)

### `src/agora/ui/widgets/chat_widget.py`
- Removed explicit `self._scroll_to_bottom()` call per streaming token (line ~977) — `rangeChanged` signal already handles scrolling; duplicate call caused double-scroll behavior and loss of scroll control during streaming
- Fixed `setAlignment(AlignTop)` → `addStretch(1)` in chat history layout to prevent growing whitespace with usage (scroll pathology)

### `src/agora/voice/audio.py`
- Fixed inverted mono/stereo duration logic in `AudioPlayer.play()`: both cases now correctly use `len(audio) / sample_rate` after the reshape on line 212 normalizes the shape

### `src/agora/pm/manager.py`
- Added `"bot-jobs": "BOTJOBS"` to `PROJECT_PREFIXES` — without this, bot-jobs task IDs used the 3-char fallback prefix `BOT` instead of the documented `BOTJOBS`

### `tests/unit/test_runtime.py`
- Updated docstring: "Verify history is actually saved to SQLite" → "PostgreSQL"

### `tests/test_usage.py`
- Moved to `tests/unit/test_usage.py` for consistent test structure

### `tests/integration/`
- Added `README.md` explaining integration tests require a live PostgreSQL instance and real API keys

---

## Dead Code Retained (with explanation)

| Item | File | Reason Retained |
|------|------|----------------|
| `AGENT_TOOLS` list | `src/agora/core/runtime.py` | Test suite references this symbol directly in `tests/unit/test_runtime.py`. Requires test migration before removal. Added `# TODO: migrate tests to ToolDefinition then delete` comment. |
| `BUS_SEND_TOOL` dict | `src/agora/core/runtime.py` | Same as above — co-located with `AGENT_TOOLS`, retained together. |
| `UsageTracker` try/except guard | `src/agora/core/runtime.py` | Guard is architecturally intentional: certain test configurations (importing runtime in isolation) trigger circular imports. Not provisional. |
| Admin MCP test files (3 separate files) | `tests/unit/test_admin_mcp*.py` | Evaluated for consolidation — confirmed they are independently structured by phase (A: read-only introspection, B: CRUD ops, C: bus ops). Docstrings already explain phase coverage. No consolidation needed. |

---

## Verification Pass Results

### 1. aiosqlite in src/
```
src/agora.egg-info/requires.txt: aiosqlite>=0.20.0   # generated file, not source
src/agora.egg-info/PKG-INFO: ...                     # generated file
src/agora/ui/main_window.py:                         # comment about shutdown sequence (legitimate history)
src/agora/core/database.py:                          # migration notes comment (legitimate)
```
All remaining `aiosqlite` references are in generated files or migration-history comments. Zero active imports.

### 2. pm.database imports
```
(no output)
```
Confirmed: nothing imports the deleted `pm/database.py`.

### 3. SQLite references in docs/ (non-archive)
Remaining SQLite mentions are in migration-history context sections of `DATABASE.md`, `DEPLOYMENT.md`, `ARCHITECTURE.md`. These are acceptable per the documentation quality principle: "SQLite may be mentioned only in migration history sections." Two living-doc issues deferred (see Open Items).

### 4. Ruff F401/F811
```
Found 50 errors. [*] 50 fixable with the --fix option.
```
Fixed: `import asyncio` unused in `admin_server.py` (introduced by our inline import consolidation).  
Remaining 49 errors are pre-existing across `ui/`, `tests/`, and `pm/` files — not introduced by this session's changes. Deferred to a dedicated import cleanup pass.

### 5. Full test suite
```
7 failed, 396 passed, 222 skipped
```
All 7 failures are pre-existing and unrelated to Session 16 changes:
- `test_provider_factory.py` — `thinking_budget_tokens` leaking into `extra` dict
- `test_attachments.py` (3) — validation tests
- `test_voice_dual_stream.py` (3) — voice summary parsing threshold tests

Zero regressions introduced by Session 16.

---

## Open Items

| Item | File | Reason Deferred |
|------|------|----------------|
| Stale `agora.db` path in sample output | `docs/CLI.md` | Documentation-only; `DB_PATH` in `cli/main.py` may need updating too — combined fix recommended |
| "SQLite" in project prompt | `docs/agora-project-prompt.md` | Low priority; file appears to be a legacy context document, not active developer reference |
| 49 pre-existing F401/F811 unused imports | various `ui/` and `tests/` files | Not introduced by this session; recommend a dedicated `ruff --fix` pass to auto-resolve |
| `docs/CLI.md` — `DB_PATH` still shows SQLite path | `src/agora/cli/main.py` | The `status` command renders `DB_PATH` in output; should show PostgreSQL DSN instead |
