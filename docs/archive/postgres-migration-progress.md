# PostgreSQL Migration — Progress Tracker

**Sprint: PostgreSQL Migration + Async/GUI Infrastructure**
**Created: 2026-02-26**
**Last Updated: 2026-02-26**

---

## How to Use This File

When starting a new chat to continue this work, read this file FIRST. It tells
you exactly where things stand so you don't spend context gathering state.

---

## Current Status: **SPRINT COMPLETE — ALL P0/P1/P2 DONE**

The PostgreSQL migration (P0) is fully implemented and working.
All 12 tables are present and verified in the running PostgreSQL instance.
6 pre-existing test failures remain — none are migration-related.

---

## Infrastructure State

| Component | Status | Notes |
|-----------|--------|-------|
| `agora-postgres` Docker container | ✅ Running | port 5433 → 5432 |
| `botjobs-db` Docker container | ✅ Running | port 5432 (separate, untouched) |
| `.env` DATABASE_URL | ✅ Set | `postgresql://agora:agora_dev@localhost:5433/agora` |
| `docker-compose.yml` | ✅ Created | project root |
| Old `data/agora.db` (SQLite) | ⚠️ Still exists | Can be deleted — not used |
| Old `data/agora_pm.db` (SQLite) | ⚠️ Still exists | Can be deleted — not used |

**IMPORTANT**: The agora-postgres container must be started with `docker compose up -d`
from `/home/alton/projects/agora` before Agora can run. Add this to startup if needed.

---

## P0 — PostgreSQL Migration: ✅ COMPLETE

### What Was Done

- [x] `docker-compose.yml` created (port 5433, agora_pgdata volume)
- [x] `.env` created with DATABASE_URL
- [x] `core/database.py` completely rewritten — asyncpg pool, all tables
- [x] `core/config.py` — DATABASE_URL, removed DB_PATH
- [x] `core/bus.py` — all SQL methods migrated ($N params, pool.acquire)
- [x] `core/runtime.py` — load_history, save_turn, clear_history migrated
- [x] `core/registry.py` — migrated
- [x] `core/usage.py` — all methods migrated
- [x] `pm/manager.py` — refactored to use shared Database pool (NOT standalone SQLite)
- [x] `pm/mcp_server.py` — updated to use shared Database via _get_manager()
- [x] `mcp/admin_server.py` — _query/_execute helpers migrated to asyncpg pool
- [x] `tests/conftest.py` — postgres fixtures (TEST_DATABASE_URL at port 5433)
- [x] PM tables (milestones, tasks, notes, reports) merged into main agora DB
- [x] asyncpg added to dependencies, aiosqlite removed

### Verified Working

- PostgreSQL schema: all 12 tables present (agent_instructions, agents,
  approval_audit, bus_messages, conversations, mcp_registry, milestones,
  notes, reports, tasks, usage_log, workspace_files)
- Database.connect() and pool.acquire() work correctly
- 397 tests pass, 222 skipped, 6 pre-existing failures (not migration-related)

---

## Pre-Existing Test Failures (Not Migration-Related)

These failures existed BEFORE the migration. Do not try to fix them as part of this sprint.

| Test File | Failures | Root Cause |
|-----------|----------|------------|
| `tests/unit/test_attachments.py` | 3 | Attachment validation logic (F2 feature) |
| `tests/unit/test_voice_dual_stream.py` | 3 | Voice parsing threshold logic |

---

## P1 — GUI Event Loop Fix: ✅ COMPLETE

**Root cause**: `await self._run_tools(tool_events)` in `runtime.py`'s 
`send_message_streaming()` blocked the Qt event loop during tool execution —
no yield points while tools ran sequentially.

**Fix applied** (two locations in `src/agora/core/runtime.py`):
1. Inside `_run_tools()`: `await asyncio.sleep(0)` after each individual tool
   execution — yields control between tool calls in a multi-tool round.
2. In `send_message_streaming()`: `await asyncio.sleep(0)` after `_run_tools()`
   returns, before the next streaming API round begins.

**Test result**: 397 passed, 6 failed (same 6 pre-existing failures). No regressions.

---

## P2 — max_tool_rounds in agora_update_agent: ✅ COMPLETE

**Goal**: Expose max_tool_rounds as a parameter in the agora_update_agent MCP tool.

**Completed**:
- Added `max_tool_rounds: int | None = None` parameter to `agora_update_agent()`
- Added merge logic (`if max_tool_rounds is not None: existing["max_tool_rounds"] = max_tool_rounds`)
- Added to changed_fields tracking loop
- Added `"max_tool_rounds"` to `_agent_config_to_yaml_dict()` key_order list (after max_tokens)
- Updated docstring
- 397 tests still passing, no regressions

---

## Next Steps (In Order)

1. **OPTIONAL cleanup**: Delete `data/agora.db` and `data/agora_pm.db` (SQLite relics)
2. **P2** (30 min): Add max_tool_rounds to agora_update_agent — quick win
3. **P1** (1-2 hrs): GUI event loop fix in runtime.py
4. **Test the full Agora app** against PostgreSQL (start with `agora-gui`)

---

## How to Start Agora Against PostgreSQL

```bash
cd /home/alton/projects/agora

# Ensure Postgres is running
docker compose up -d

# Start Agora GUI
AGORA_DATABASE_URL=postgresql://agora:agora_dev@localhost:5433/agora agora-gui

# Or: .env is already set, so just:
agora-gui  # if .env is auto-loaded
```

---

## Context for Next Session

**Do NOT re-read the entire migration plan** (`postgres-migration-plan.md`) —
that's what was planned. This file tells you what was actually done.

The migration is done. Focus on:
1. P2 (max_tool_rounds) — 30 min
2. P1 (GUI freeze) — 1-2 hrs
3. Integration testing with Agora running against PostgreSQL

**The botjobs-db (port 5432) was NOT touched** — it's a completely separate
container with its own volume. No data loss there.
