# PostgreSQL Migration — Detailed Implementation Plan

**Sprint: PostgreSQL Migration + Async/GUI Infrastructure**
**Date: 2026-02-26**
**Status: PLANNING**

---

## Summary of Findings

After reading all affected files, here is the full migration surface:

### Two Separate SQLite Databases
1. **`data/agora.db`** — Main database (via `Database` class in `core/database.py`)
   - Tables: `agents`, `bus_messages`, `approval_audit`, `agent_instructions`, `workspace_files`, `mcp_registry`, `conversations`, `usage_log`
   - Used by: `Database`, `MessageBus`, `AgentRuntime`, `AgentRegistry`, `UsageTracker`, `WorkspaceManager`, `admin_server.py`

2. **`data/agora_pm.db`** — PM database (via `PMManager` in `pm/manager.py`)
   - Tables: `milestones`, `tasks`, `notes`, `reports`
   - Used by: `PMManager`, `pm/mcp_server.py`
   - **Pattern**: Opens a new `aiosqlite.connect()` per query — no persistent connection

### Safe (Not in SQLite)
- Agent configs → `config/agents/*.yaml` files ✅
- Project configs → `config/projects/*.yaml` files ✅
- Workspace files → `data/workspaces/` filesystem ✅
- Attachment files → `data/attachments/` filesystem ✅

---

## P0 — PostgreSQL Migration

### Step 1: Docker Infrastructure

**New file: `docker-compose.yml`** (project root)

```yaml
services:
  postgres:
    image: postgres:17-alpine
    container_name: agora-postgres
    environment:
      POSTGRES_DB: agora
      POSTGRES_USER: agora
      POSTGRES_PASSWORD: ${AGORA_PG_PASSWORD:-agora_dev}
    ports:
      - "5432:5432"
    volumes:
      - agora_pgdata:/var/lib/postgresql/data
    restart: unless-stopped

volumes:
  agora_pgdata:
```

**New file: `.env`** (project root, gitignored)

```bash
AGORA_DATABASE_URL=postgresql://agora:agora_dev@localhost:5432/agora
```

### Step 2: Replace `core/database.py`

Current: Single `aiosqlite.Connection`, manual schema via `executescript()`.

New design:
- Replace `aiosqlite` with `asyncpg` connection **pool**
- `Database.connect()` creates `asyncpg.create_pool(min_size=5, max_size=20)`
- `Database.conn` property → replaced with `Database.pool` (returns `asyncpg.Pool`)
- All callers use `async with self.db.pool.acquire() as conn:` for individual operations
- Schema creation via `pool.execute()` statements (asyncpg doesn't have `executescript`)
- `close_sync()` keeps its "suppress shutdown errors" pattern but for asyncpg

**SQL dialect changes (SQLite → PostgreSQL):**

| SQLite | PostgreSQL |
|--------|-----------|
| `TEXT PRIMARY KEY` | `TEXT PRIMARY KEY` (same) |
| `INTEGER PRIMARY KEY AUTOINCREMENT` | `SERIAL PRIMARY KEY` or `BIGSERIAL PRIMARY KEY` |
| `datetime('now')` | `NOW()` or `CURRENT_TIMESTAMP` |
| `CHECK (status IN (...))` | Same, or use `CREATE TYPE ... AS ENUM` |
| `?` parameter placeholder | `$1, $2, $3` numbered placeholders |
| `conn.row_factory = aiosqlite.Row` | `asyncpg.Record` (dict-like by default) |
| `PRAGMA journal_mode=WAL` | N/A (Postgres has MVCC natively) |
| `PRAGMA foreign_keys=ON` | On by default |

**Key architectural decision:** Use `$N` parameterized queries directly rather than an ORM. This keeps the migration mechanical and avoids adding a dependency.

### Step 3: Migrate `core/bus.py`

Current pattern:
```python
await self.db.conn.execute("INSERT INTO bus_messages (...) VALUES (?, ?, ...)", (...))
await self.db.conn.commit()
```

New pattern:
```python
async with self.db.pool.acquire() as conn:
    await conn.execute("INSERT INTO bus_messages (...) VALUES ($1, $2, ...)", ...)
    # No explicit commit needed — asyncpg auto-commits by default
    # Use `async with conn.transaction():` for multi-statement atomicity
```

**Every method in MessageBus** needs:
- `?` → `$N` parameter conversion
- `self.db.conn.execute(...)` → `async with self.db.pool.acquire() as conn: await conn.execute(...)`
- Remove explicit `await self.db.conn.commit()` calls (asyncpg auto-commits)
- `cursor.fetchall()` → `await conn.fetch(...)` (returns list of Records)
- `cursor.fetchone()` → `await conn.fetchrow(...)` (returns single Record or None)
- `aiosqlite.Row` dict access `row["field"]` → `asyncpg.Record` dict access `row["field"]` (compatible)

Methods to update (15 methods):
- `publish()`, `get_pending()`, `mark_delivered()`, `mark_read()`
- `get_pending_approval()`, `get_pending_approval_count()`
- `approve_message()`, `reject_message()`, `edit_and_approve_message()`
- `get_audit_trail()`, `_get_message()`, `_save_audit()`
- `get_history()`, `get_stats()`
- `_row_to_message()` — may need minor Record access adjustment

### Step 4: Migrate `core/runtime.py`

Database-touching methods:
- `load_history()` — SELECT from conversations
- `save_turn()` — INSERT into conversations
- `clear_history()` — DELETE from conversations

Same pattern change as bus: acquire connection from pool, `$N` params.

### Step 5: Migrate `core/usage.py`

`UsageTracker` uses `self.db.conn` directly (same main Database).

Methods to update:
- `ensure_table()` — schema creation via pool
- `log_usage()` — INSERT into usage_log
- `get_last_message_cost()`, `get_daily_cost()`, `get_weekly_cost()`, `get_total_cost()`
- `get_agent_cost()`, `get_agent_breakdown()`, `get_daily_history()`, `get_model_breakdown()`
- `get_session_stats()`

**Note**: `LIKE ?` for date matching → `timestamp::date = $1::date` or `timestamp >= $1 AND timestamp < $2` (more Postgres-idiomatic).

### Step 6: Migrate `pm/manager.py`

This is the **separate PM database**. Current pattern opens a new `aiosqlite.connect()` per query call. This is the worst case for SQLite contention.

**Option A** (Recommended): Merge PM tables into the main Postgres database.
- Add PM schema (`milestones`, `tasks`, `notes`, `reports`) to main schema
- PMManager takes `Database` instance instead of its own path
- Eliminates the second database entirely
- One connection pool serves everything

**Option B**: Keep PM as separate Postgres database.
- Not recommended — no benefit, adds complexity.

**Going with Option A.** PMManager refactored to:
```python
class PMManager:
    def __init__(self, db: Database):
        self.db = db
    
    async def _query(self, sql, *params):
        async with self.db.pool.acquire() as conn:
            return await conn.fetch(sql, *params)
```

All 20+ methods in PMManager need the same `aiosqlite` → `asyncpg` conversion.

### Step 7: Migrate `mcp/admin_server.py`

The admin server has its own lightweight DB access via module-level `_query()` and `_execute()` helper functions that open short-lived `aiosqlite` connections.

New pattern:
- Module-level connection pool (lazy-initialized)
- Same `$N` parameter style
- `_query()` → `async with pool.acquire() as conn: return await conn.fetch(...)`

### Step 8: Migrate `core/registry.py`

AgentRegistry uses `self.db.conn` for the `agents` table. Same pool pattern.

### Step 9: Update Config

**`core/config.py`** changes:
- Remove `DB_PATH` (SQLite file path)
- Add `DATABASE_URL` loaded from env: `os.environ.get("AGORA_DATABASE_URL", "postgresql://agora:agora_dev@localhost:5432/agora")`
- Keep `DATA_DIR` for workspaces/attachments (filesystem, not DB)

**`core/database.py`** constructor:
```python
class Database:
    def __init__(self, dsn: str = None):
        self.dsn = dsn or os.environ.get("AGORA_DATABASE_URL", DEFAULT_DSN)
        self._pool: asyncpg.Pool | None = None
```

### Step 10: Update Tests

Current test pattern uses `Database(":memory:")` for in-memory SQLite.

New pattern options:
1. **Use a test Postgres database** — `DATABASE_URL=postgresql://agora:agora_dev@localhost:5432/agora_test`
2. **Create/drop schemas per test** — cleanest isolation
3. **Transaction rollback per test** — fastest

Recommended: Option 2 with a `pytest-asyncio` fixture that creates a fresh schema per test and drops it after. Tests that don't need real Postgres can mock the Database.

**conftest.py** changes:
```python
@pytest.fixture
async def db():
    """Create a test database with fresh schema."""
    dsn = os.environ.get("AGORA_TEST_DATABASE_URL", 
                         "postgresql://agora:agora_dev@localhost:5432/agora_test")
    database = Database(dsn)
    await database.connect()
    yield database
    # Clean up: drop all tables or truncate
    await database.cleanup_test()
    await database.close()
```

### Step 11: Dependencies

**Add to `pyproject.toml` / `requirements.txt`:**
```
asyncpg>=0.30.0
```

**Remove:**
```
aiosqlite  # Can remove once migration is complete
```

### Step 12: Fresh Start Procedure

Since we're doing a fresh start:
1. Start Postgres container: `docker compose up -d`
2. First `Database.connect()` creates all tables automatically
3. Agent configs load from YAML (unchanged)
4. PM data starts empty (acceptable)
5. Conversation history starts empty (acceptable)
6. Usage log starts empty (acceptable)
7. Bus messages start empty (acceptable)

---

## P1 — GUI Concurrency Fix

### Root Cause Analysis

Looking at `chat_widget.py` line 970:
```python
async for chunk in self._runtime.send_message_streaming(text, attachments=attachments):
```

This async for loop runs within the QtAsyncio event loop. The **streaming itself** yields properly (each chunk returns control). But the problem is in `runtime.py`'s tool-use loop — when tools execute, especially MCP tools that spawn subprocesses in background threads, the entire `_run_tools()` call blocks the async for loop, which blocks the Qt event loop.

Specifically in `send_message_streaming()` (runtime.py line ~615):
```python
if tool_events:
    assistant_content = self._build_assistant_content(full_text, tool_events)
    api_messages.append({"role": "assistant", "content": assistant_content})
    tool_results = await self._run_tools(tool_events)  # ← BLOCKS HERE
    api_messages.append({"role": "user", "content": tool_results})
    yield "\n"
    continue
```

The `await self._run_tools(tool_events)` awaits MCP tool execution which can take seconds per tool. During this await, the Qt event loop is paused.

### Fix

Insert a `QTimer.singleShot(0)` yield between tool-use rounds to let the Qt event loop process pending events. This can be done by yielding a special marker from the streaming generator, or by restructuring the tool-use loop to use `asyncio.ensure_future()` with callbacks.

**Preferred approach**: Yield `await asyncio.sleep(0)` before each tool execution round. This is the lightest touch — `asyncio.sleep(0)` explicitly yields control to the event loop, which under QtAsyncio means Qt events get processed.

```python
# In send_message_streaming, inside the tool-use branch:
if tool_events:
    # Yield control to Qt event loop between tool rounds
    await asyncio.sleep(0)
    tool_results = await self._run_tools(tool_events)
    ...
```

If `asyncio.sleep(0)` alone isn't sufficient (because the tool call itself blocks for seconds), we need to run MCP tool calls in a thread:

```python
async def _run_tools_with_yield(self, tool_calls):
    """Execute tools with event loop yielding between each call."""
    tool_results = []
    for tool_call in tool_calls:
        await asyncio.sleep(0)  # Yield to Qt event loop
        result = await self.execute_tool(name, input_data)
        tool_results.append(...)
        await asyncio.sleep(0)  # Yield again after completion
    return tool_results
```

### Tab Running Indicator

In the main window's tab bar, add a state indicator:
- When `ChatWidget._is_streaming` is True → show tool name (from `on_tool_call` callback)
- Use a pulsing dot (QTimer animation) or spinner icon
- Signal: `ChatWidget` emits `agent_busy(agent_id, tool_name)` / `agent_idle(agent_id)`
- `MainWindow` updates the tab label: `"Engineering Manager 🔄 read_file"` → `"Engineering Manager"`

---

## P2 — max_tool_rounds in agora_update_agent

### Changes Required

**`mcp/admin_server.py`** — `agora_update_agent()` function signature:

Add parameter:
```python
async def agora_update_agent(
    agent_id: str,
    name: str | None = None,
    ...
    mcp_servers: list[dict[str, Any]] | None = None,
    max_tool_rounds: int | None = None,  # NEW
) -> str:
```

Add merge logic:
```python
if max_tool_rounds is not None:
    existing["max_tool_rounds"] = max_tool_rounds
```

Add to changed_fields tracking:
```python
("max_tool_rounds", max_tool_rounds),
```

**`mcp/admin_server.py`** — `agora_create_agent()` already accepts max_tool_rounds implicitly through the YAML config, but should also accept it as an explicit parameter if not already present.

**`core/models.py`** — `AgentConfig` already has `max_tool_rounds: int = 30`. No change needed.

**`_agent_config_to_yaml_dict()`** — Verify it includes `max_tool_rounds` in the YAML output. If not, add it.

---

## Execution Order

### Session 1: PostgreSQL Infrastructure + Database Layer
1. Create `docker-compose.yml` and `.env`
2. `docker compose up -d` to start Postgres
3. Rewrite `core/database.py` — asyncpg pool, full schema
4. Update `core/config.py` — DATABASE_URL
5. Verify: can connect and create tables

### Session 2: Core Module Migration
6. Migrate `core/bus.py` — all 15 methods
7. Migrate `core/runtime.py` — load_history, save_turn, clear_history
8. Migrate `core/registry.py` — register, get, list
9. Migrate `core/usage.py` — all methods
10. Migrate `pm/manager.py` — merge into main DB, refactor all methods
11. Migrate `mcp/admin_server.py` — _query/_execute helpers
12. Run tests, fix breakage

### Session 3: P2 + P1
13. P2: Add max_tool_rounds to agora_update_agent (30 min)
14. P1: Add asyncio.sleep(0) yields in tool-use loop
15. P1: Add agent_busy/agent_idle signals + tab indicator
16. Integration testing with 5+ agents

---

## Risk Assessment

| Risk | Likelihood | Impact | Mitigation |
|------|-----------|--------|-----------|
| asyncpg `$N` parameter conversion errors | High | Medium | Systematic find/replace, comprehensive tests |
| PM database merge breaks MCP server | Medium | Medium | Test PM MCP tools thoroughly |
| Record access differs from Row | Low | Low | asyncpg Records support dict-like access |
| Docker Postgres not available in tests | Medium | High | CI fixture or conditional skip |
| `close_sync()` shutdown pattern breaks | Medium | Medium | asyncpg pool has `terminate()` for forced close |
| Admin MCP server's standalone DB access pattern | Medium | Medium | Give it its own pool or use shared pool |

---

## Files Modified (Complete List)

### Modified
- `src/agora/core/database.py` — Complete rewrite (aiosqlite → asyncpg pool)
- `src/agora/core/config.py` — DATABASE_URL, remove DB_PATH
- `src/agora/core/bus.py` — All SQL queries
- `src/agora/core/runtime.py` — History load/save/clear
- `src/agora/core/registry.py` — Agent CRUD
- `src/agora/core/usage.py` — Schema + all queries
- `src/agora/core/orchestrator.py` — Tool-use yield fix (P1)
- `src/agora/pm/manager.py` — Complete refactor (standalone → shared DB)
- `src/agora/pm/database.py` — Schema only (merged into main)
- `src/agora/mcp/admin_server.py` — DB helpers + max_tool_rounds (P2)
- `src/agora/ui/widgets/chat_widget.py` — Agent busy signal (P1)
- `tests/conftest.py` — Postgres test fixtures
- `pyproject.toml` — asyncpg dependency
- `requirements.txt` — asyncpg dependency
- `.gitignore` — Add .env

### New
- `docker-compose.yml` — Postgres container
- `.env` — Database URL (gitignored)
- `.env.example` — Template for .env

### Not Modified
- `config/agents/*.yaml` — Unchanged ✅
- `config/projects/*.yaml` — Unchanged ✅
- `src/agora/core/models.py` — Already has max_tool_rounds ✅
- `src/agora/mcp/manager.py` — No DB access ✅
- `src/agora/core/workspace.py` — Uses DB but only via Database class ✅
