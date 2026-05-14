# Session 16 — Codebase Cleanup Prompt

**Context:** Sessions 1–15 completed a systematic documentation review of the Agora codebase. Every session was instructed to append a `## Cleanup Flags` section to its produced document. This session aggregates all those flags and executes the cleanup.

**Your role:** You are performing a careful, surgical codebase cleanup. You are not refactoring or adding features. Every change must be minimal and targeted: delete dead files, fix stale references, move inline imports to module level, update misleading comments. Do not touch working logic unless a session explicitly flagged it as broken or a functional gap.

**File access:** Use the Filesystem MCP or Desktop Commander MCP for all file reads and writes. Do NOT write to the local container filesystem.

**Project root:** `/home/alton/projects/agora`

---

## Work Order

Work through the categories below in order. Each category lists the specific files and changes needed. After completing a category, run the verification command shown (if any) before moving on.

---

## Category 1 — Delete Files Outright

These files have no ongoing value. Delete each one.

| File | Reason |
|------|--------|
| `=6.6` | Botched `pip install` artifact — almost certainly `pip install package=6.6` where the `=6.6` fragment was saved as a file |
| `milestone-1.3-deploy.sh` | Phase 1 deployment script; the tarball it references does not exist; no longer relevant |
| `config/agents/programmer.yaml.bak` | Backup file in the agent config directory; `.bak` files are not loaded by the registry but are noise |
| `scripts/fix_test_fixtures.py` | One-time SQLite→PostgreSQL migration utility; migration is complete |
| `scripts/convert_sql_placeholders.py` | Same as above — one-time migration tool |
| `scripts/seed_mcp_registry.py` | Superseded by `scripts/populate_mcp_registry.py`; the two overlap and this older one is the dead one |
| `src/agora/pm/database.py` | Contains SQLite DDL (`INTEGER PRIMARY KEY AUTOINCREMENT`, `datetime('now')` defaults) that is never called at runtime. The PM tables are defined and created by `core/database.py` as PostgreSQL DDL. Flagged by Sessions 1 and 6. |

**After deletions:** run `grep -r "pm.database" src/ tests/` to confirm nothing imports the deleted `pm/database.py`. If any imports appear, trace and update them.

---

## Category 2 — Archive Stale Documentation

Move to `docs/archive/` (create the directory if it does not exist). These files served their purpose during development but add noise to the docs tree for anyone reading the project today.

| File | Reason |
|------|--------|
| `docs/milestone-3.2-prompt.md` | Milestone development prompt — historical artifact |
| `docs/milestone-3.3-prompt.md` | Same |
| `docs/milestone-3.4-prompt.md` | Same |
| `docs/milestone-3.5-prompt.md` | Same |
| `docs/phase5-starting-prompt.md` | Phase 5 kickoff prompt — historical artifact |
| `docs/PROMPT_8_IMPLEMENTATION.md` | Implementation prompt archive — historical |
| `docs/SPEC_PM_MCP_SERVER.md` | Original PM spec with SQLite architecture throughout; superseded by actual implementation and `docs/PM_SYSTEM.md` |
| `docs/SPEC_BUS_FIXES.md` | Bus fix spec — verify it is not referenced by active code or docs before archiving |
| `docs/CONTINUATION_PROJECT_TEAMS.md` | Verify this is a continuation prompt archive, not active documentation, before archiving |

**Note:** Also check `docs/design/` and `docs/prompts/` and `docs/specs/` subdirectories — if they contain only historical prompt archives, move their contents to `docs/archive/` and remove the empty subdirectories.

---

## Category 3 — Fix Agent YAML System Prompts

Several agent YAML files reference the old SQLite architecture and old tech stack. Update their `system_prompt` fields. **Do not change any other YAML fields** — only update the referenced text within system prompts.

### `config/agents/agora-engineering-manager.yaml`
Find and fix:
- Any reference to "SQLite" → "PostgreSQL"
- Any reference to "aiosqlite" → "asyncpg"  
- Any reference to "Fedora" → "Ubuntu 24.04"
- Any reference to "FastAPI" or "WebSockets" as the GUI/frontend → "PySide6/Qt6"
- Any reference to "HTML/CSS/JS" or "vanilla JS" as the UI stack → "PySide6/Qt6"
- Any reference to `data/agora.db` or similar SQLite file paths → the PostgreSQL DSN or `AGORA_DATABASE_URL`

### `config/agents/agora-programmer.yaml`
Find and fix:
- Any reference to "SQLite" → "PostgreSQL"
- Any reference to "aiosqlite" → "asyncpg"
- Any reference to "aiosqlite via database.py" → "asyncpg via database.py"
- `mcp_servers: []` — this is empty. If this agent is intended as a standard Messages API agent, it should have at minimum `filesystem` or `desktop-commander` assigned. If it is intended as a code agent, set `runtime_type: code` and `working_directory`. Add a YAML comment explaining the current intentional state, so future maintainers don't see an empty list and wonder. Do not assign MCP servers speculatively — leave a `# TODO:` comment if the correct servers are unknown.

### `config/agents/it-agent-dev-ops.yaml`
Find and fix:
- Any reference to "SQLite (aiosqlite)" → "PostgreSQL (asyncpg)"
- Any reference to `data/agora.db` → appropriate PostgreSQL reference

### All agent YAMLs — env var placeholder values
Scan all files in `config/agents/` for `env:` blocks that contain literal placeholder values such as:
- `YOUR_TOKEN_HERE`
- `your_bot_token_here`
- `your_key_here`
- Any obviously non-expanded value that should use `${ENV_VAR}` syntax

Replace literals with `${VAR_NAME}` syntax, using a sensible variable name that matches the convention already used in the file (e.g., `DISCORD_TOKEN`, `GITHUB_PAT`). If the correct variable name is unclear, leave a `# TODO: use ${ENV_VAR}` comment.

---

## Category 4 — Fix Configuration Files

### `.env.example`
The file shows port `5432` in the database DSN. The `docker-compose.yml` maps host port `5433` → container port `5432`. `core/config.py` defaults to `5433`. Update `.env.example` to use `5433` to match the actual running configuration.

### `pyproject.toml`
The `dependencies` section still lists `aiosqlite>=0.20.0` with comment "Kept for potential fallback/migration". The migration is complete. Remove this dependency from `[project] dependencies`. If it appears in `[project.optional-dependencies]`, evaluate removing it there too. After removal, run `grep -r "aiosqlite" src/` to confirm no source files still import it. If any still do, either update those files (Session 3 flagged `runtime.py` has a try/except import of UsageTracker that may pull in aiosqlite indirectly) or keep the dependency and update the comment to be honest.

### `requirements.txt`
This file is out of sync with `pyproject.toml` — it is missing `mcp`, `PySide6`, `httpx`, `sounddevice`, `numpy`, and other dependencies added in later phases. `setup.sh` references it. Two options:
- **Preferred:** Delete `requirements.txt` and update `setup.sh` to use `pip install -e ".[dev]"` directly (since `pyproject.toml` is the authoritative dependency list).
- **Alternative:** Update `requirements.txt` to match `pyproject.toml` exactly and add a comment "Generated from pyproject.toml — keep in sync."

Choose the preferred option unless there is a specific reason `requirements.txt` needs to exist separately.

### `setup.sh`
- Fix the Python version reference: the comment says "Check Python 3.12" but the command checks for `python3.11`. Update to `python3.12`.
- If `requirements.txt` was deleted above, update the `pip install` call to use `pip install -e ".[dev]"`.
- The directory creation block creates `src/agora/{core,agents,mcp,cli,ui}` but is missing `providers/`, `pm/`, `voice/`, `code/`. Update the list to match the current directory structure.

---

## Category 5 — Source Code: Inline Imports

Move inline imports to module level. These are pure hygiene — no logic changes.

### `src/agora/core/orchestrator.py`
- Find `import json` inside the `_fallback_to_async` method body. Move to module-level imports (check if `json` is already imported at the top first — if so, just delete the inline import).

### `src/agora/mcp/manager.py`
- Find `import os, re` inside `_connect_server()`. Move both to module-level imports (check if either is already there and avoid duplicates).

### `src/agora/mcp/admin_server.py`
Three separate inline import issues:
- `import yaml` inside `_load_yaml_file()` and `_save_yaml_file()` → module level
- `import os` inside `agora_get_status()` (already imported at module level — just delete the inline duplicate)
- `import uuid` inside Phase C tools (`agora_send_bus_message`, `agora_broadcast`, `agora_approve_message`, `agora_reject_message`, `agora_edit_and_approve_message`) → single module-level import

### `src/agora/code/runtime.py`
- Find redundant `import asyncio` statements inside `_process_message()` (at lines ~244 and ~265 per Session 12 flags). `asyncio` is already imported at the top of the file. Delete the inline duplicates.

---

## Category 6 — Source Code: Stale Comments and Docstrings

Update misleading references. No logic changes.

### `src/agora/core/runtime.py`
- The module or class docstring references "SQLite" for conversation history. Change to "PostgreSQL".
- The `AgentRuntime` class docstring says "Runs a single agent conversation against the Anthropic API". Change to "Runs a single agent conversation against a configured LLM provider (Anthropic, Ollama, or OpenAI-compatible)." (or similar provider-agnostic wording)

### `src/agora/cli/main.py`
- The module docstring says "This is the Phase 1 interface. It will be supplemented (not replaced) by the GUI in Phase 3." Phase 3 has shipped. Update the comment to reflect that both CLI and GUI are now active interfaces.
- Find where `DB_PATH` is imported and used. If it is used to display a database path in the `status` command output, update the display to show the PostgreSQL DSN (from `config.DATABASE_URL`) instead of a SQLite file path.

### `tests/unit/test_runtime.py`
- Find the docstring/comment saying "SQLite" (e.g., "Verify history is actually saved to SQLite, not just in-memory"). Change "SQLite" to "PostgreSQL".

### `docs/DOC_UPDATE_PLAN.md`
- Update the progress table: sessions 3, 3b, 5b, 6, 7, 11, 12, 13, and 14 still show "⬜ Not started" but all corresponding documents exist and are complete. Mark them "✅ Complete" with the output doc name.

---

## Category 7 — Functional Fixes

These are real bugs or gaps that sessions flagged as worth fixing now, not just documenting.

### `src/agora/pm/manager.py` — Missing `bot-jobs` project prefix
`PROJECT_PREFIXES` only maps three projects. The Project Manager agent's system prompt references `bot-jobs` with prefix `BOTJOBS`. Add the mapping:
```python
"bot-jobs": "BOTJOBS",
```
Without this, bot-jobs task IDs get `BOT` as their prefix (first 3 chars fallback) instead of `BOTJOBS`.

### `src/agora/core/orchestrator.py` — `_fallback_to_async` bypasses DB helpers
The `_fallback_to_async` method accesses `self.bus.db.pool.acquire()` directly, bypassing the `Database` helper methods that handle QtAsyncio dispatch. In the GUI this will fail because the QtAsyncio loop cannot acquire asyncpg connections directly.

Refactor to use `self.bus.db.execute()` or `self.bus.db.fetchrow()` as appropriate. Look at how other methods in `bus.py` perform their updates to understand the right helper to use, then mirror that pattern.

### `src/agora/ui/widgets/chat_widget.py` — Scroll pathology
Session 9 flagged: `setAlignment(AlignTop)` on a layout inside a resizable scroll area causes growing whitespace with usage. The fix is `addStretch(1)` instead. Find the layout setup in the chat history area and apply the fix.

### `src/agora/ui/widgets/chat_widget.py` — Double-scroll per streaming token
Session 9 flagged: `rangeChanged` signal plus explicit scroll calls = double scrolling per token, causing the user to lose scroll control during streaming. Remove one of the two scroll triggers. The `rangeChanged` handler alone is sufficient.

### `src/agora/voice/audio.py` — Inverted mono/stereo duration logic
Session 11 flagged: `AudioPlayer.play()` has inverted conditional logic for duration calculation. Mono audio (1D array) uses the `channels` divisor while reshaped multi-channel uses `sample_rate` alone — these should be swapped. Currently harmless since all TTS output is mono, but fix before it causes a silent bug.

---

## Category 8 — Dead Code: Evaluate and Remove or Retain with Comment

These items require a judgment call. Read the flagged code, decide which action is correct, and either delete it or add a clear comment explaining why it exists.

### `src/agora/core/runtime.py` — Legacy tool dicts and methods
- `AGENT_TOOLS` list (legacy Anthropic-format tool dicts) and `BUS_SEND_TOOL` dict: check if any tests still reference these. Run `grep -r "AGENT_TOOLS\|BUS_SEND_TOOL" tests/`. If no tests reference them, delete. If tests reference them, leave and add `# TODO: migrate tests to ToolDefinition then delete`.
- `_extract_tool_calls()` and `_extract_text()` marked `LEGACY`: run `grep -r "_extract_tool_calls\|_extract_text" src/ tests/`. If no callers, delete. If callers exist, leave with an existing `# LEGACY` comment or add one.
- `try/except ImportError` for `UsageTracker`: both `UsageTracker` and `estimate_cost` are stable. If the try/except exists only because of uncertainty during early development, convert to a standard import.

### `src/agora/pm/models.py` — Dead Pydantic models
Session 6 flagged that `Task`, `Milestone`, `Note`, `Report` models in `pm/models.py` are not imported by `manager.py` or `mcp_server.py`. Run `grep -r "from agora.pm.models\|import pm.models" src/ tests/`. If nothing imports them, delete the file. If tests import them, add a comment explaining they are not used at runtime, only in tests.

### `tests/integration/` — Empty stub
The `integration/` directory contains only `__init__.py`. Either:
- Add a `README.md` note: "Integration tests require a live PostgreSQL instance and real API keys. Run with `pytest tests/integration/ --integration`."
- Or remove the directory if no integration tests are planned in the near term.

### `tests/unit/test_admin_mcp.py`, `test_admin_mcp_phase_b.py`, `test_admin_mcp_phase_c.py`
Three separate files totalling ~71 KB cover the admin MCP server. Read the file headers and check if they are truly separate test layers or historical artifacts that should be one file. If they are independent test phases that each stand alone, add a comment at the top of each file explaining what phase it covers. If they can be safely consolidated, do so.

### `tests/test_usage.py` (top-level)
This file exists at `tests/test_usage.py` (not in `tests/unit/`). Check if `tests/unit/` has any usage test. Run `find tests/ -name "*usage*"`. Move `tests/test_usage.py` into `tests/unit/test_usage.py` if no unit version exists, so the test structure is consistent.

---

## Category 9 — Verification Pass

After completing all categories above:

```bash
cd /home/alton/projects/agora
source .venv/bin/activate

# 1. Confirm no remaining aiosqlite references in source
grep -r "aiosqlite" src/
# Expected: zero results (or explain any remaining)

# 2. Confirm deleted pm/database.py is not imported anywhere
grep -r "pm\.database\|from agora.pm import database\|from agora.pm.database" src/ tests/
# Expected: zero results

# 3. Confirm no remaining SQLite references in docs/ root (not archive/)
grep -r "sqlite\|aiosqlite\|agora\.db" docs/ --include="*.md" --exclude-dir=archive
# Expected: zero results (or explain any in context of migration history)

# 4. Linting pass
ruff check src/ tests/ --select F401,F811 2>&1 | head -50
# F401 = unused imports, F811 = redefined names
# Fix any newly surfaced issues from the inline import moves

# 5. Full test suite
pytest tests/ -x -q 2>&1 | tail -30
# All tests must pass. If any break, investigate before proceeding.

# 6. Type check (informational — do not fail on pre-existing errors)
mypy src/agora/ --ignore-missing-imports 2>&1 | tail -20
```

---

## Deliverable

When all categories are complete, create `docs/CLEANUP_LOG.md` with this structure:

```markdown
# Cleanup Log — Session 16

**Date:** 2026-03-XX  
**Source:** Aggregated cleanup flags from Sessions 1–15

## Deleted Files
- list each deleted file with one-line reason

## Archived Files
- list each archived file and its new location

## Agent YAML Updates
- list each agent and what was changed

## Config File Fixes
- brief description of each fix

## Source Code Changes
- list each file changed and what was done

## Dead Code Retained (with explanation)
- list items that were evaluated and intentionally kept

## Test Results
- paste the final pytest output summary

## Open Items
- any cleanup flags that were evaluated but deferred, with reason
```

Finally, update the `docs/DOC_UPDATE_PLAN.md` progress table to mark Session 16 as `✅ Complete`.
