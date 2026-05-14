# Agora — Cost Tracking & API Usage Dashboard

## Context

Agora is a Linux-native multi-agent orchestration platform at `/home/alton/projects/agora`.
All file I/O must use Desktop Commander or Filesystem MCP — never the container filesystem.

### Current State (as of 2026-02-12)

**Phases 1-5 complete:** Core engine (240 tests, 4 skipped), MCP integration, PySide6/Qt6 GUI,
sync communication, voice integration (Whisper STT + Kokoro TTS).

**Claude Code integration just completed:** A new `CodeAgentRuntime` in `src/agora/code/runtime.py`
wraps the Claude Agent SDK (`claude-agent-sdk` pip package) to power code-capable agents.
- Uses background thread with SelectorEventLoop (same pattern as MCP servers)
- `AgentConfig` has new fields: `runtime_type` ("messages" or "code"), `working_directory`, `venv_path`
- Orchestrator routes to `CodeAgentRuntime` when `runtime_type="code"`
- Venv enforcement via subprocess `env` dict (PATH, VIRTUAL_ENV, PYTHONHOME)
- Programmer agent config: `config/agents/programmer.yaml` (runtime_type: code)
- All working and tested

**Known benign shutdown error:** `RuntimeError: Event loop is closed` from `wrap_future` callback
during Qt teardown — cosmetic, same race condition pattern as aiosqlite close.

### Key Files
- `src/agora/code/runtime.py` — CodeAgentRuntime (344 lines)
- `src/agora/code/__init__.py` — Package init
- `src/agora/core/runtime.py` — AgentRuntime (Messages API, 535 lines)
- `src/agora/core/orchestrator.py` — Routes to correct runtime type (~620 lines)
- `src/agora/core/models.py` — AgentConfig, BusMessage, etc. (~141 lines)
- `src/agora/ui/widgets/chat_widget.py` — Main chat UI with streaming
- `src/agora/ui/widgets/workspace_panel.py` — Agent settings panel
- `src/agora/ui/main_window.py` — Main window layout
- `src/agora/ui/app.py` — Application entry point
- `config/agents/programmer.yaml` — Code agent config
- `config/agents/engineering-manager.yaml` — Messages API agent config

## Feature Request: Cost Tracking & API Usage Dashboard

### What Alton wants:
1. **Per-transaction cost display in the GUI** — currently only shown in console logs
2. **Daily and weekly burn rate** — rolling totals
3. **Account balance remaining** — query from Anthropic API
4. **Essentially: the API portal dashboard, but inside Agora's client**

### Data Sources

**Per-message costs (AgentRuntime - Messages API):**
The Anthropic response object has `response.usage.input_tokens` and `response.usage.output_tokens`.
Currently logged in `AgentRuntime._log_usage()`. Need to capture and store these.

**Per-message costs (CodeAgentRuntime - Agent SDK):**
The SDK's `ResultMessage` has `total_cost_usd`, `num_turns`, and `modelUsage` with per-model breakdown.
Currently logged in `CodeAgentRuntime._process_message()`. Example from claude CLI output:
```json
{
  "total_cost_usd": 0.019511849999999997,
  "modelUsage": {
    "claude-haiku-4-5-20251001": {"inputTokens": 1359, "outputTokens": 165, "costUSD": 0.002184},
    "claude-sonnet-4-5-20250929": {"inputTokens": 2, "outputTokens": 53, "costUSD": 0.01732785}
  }
}
```

**Account balance:**
Anthropic Admin API — check `https://docs.anthropic.com/en/api/admin-api` for billing endpoints.
May need an admin API key separate from the regular API key.

### Implementation Approach

1. **Database table for cost tracking:**
```sql
CREATE TABLE usage_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    runtime_type TEXT NOT NULL,        -- "messages" or "code"
    model TEXT,
    input_tokens INTEGER DEFAULT 0,
    output_tokens INTEGER DEFAULT 0,
    cache_read_tokens INTEGER DEFAULT 0,
    cache_creation_tokens INTEGER DEFAULT 0,
    cost_usd REAL DEFAULT 0.0,
    metadata TEXT DEFAULT '{}'         -- JSON for extra details
);
```

2. **UsageTracker class** in `src/agora/core/usage.py`:
   - `log_usage(agent_id, model, tokens, cost)` — record a transaction
   - `get_daily_cost(date=None)` — sum for a given day
   - `get_weekly_cost()` — rolling 7-day sum
   - `get_agent_cost(agent_id, period)` — per-agent breakdown
   - `get_cost_history(days=30)` — time series for charting

3. **Hook into both runtimes:**
   - `AgentRuntime._log_usage()` — after logging, also write to usage_log table
   - `CodeAgentRuntime._process_message()` — capture ResultMessage cost data

4. **GUI widget** in `src/agora/ui/widgets/usage_panel.py`:
   - Status bar: running total for today + cost of last message
   - Expandable panel: daily/weekly charts, per-agent breakdown, balance
   - Consider using the existing workspace_panel area or a new tab

5. **Balance check** — separate API call, maybe periodic (every 5 min)

### Pricing Reference (as of early 2026, verify with web search)
- Claude Sonnet 4.5: $3/$15 per MTok (input/output)
- Claude Haiku 4.5: $0.80/$4 per MTok (input/output)
- Cache read discount, cache creation surcharge — check current rates

### Notes
- Alton uses API credits (not Pro/Max plan) so tracking spend is important
- The GUI uses PySide6/Qt6 with QtAsyncio
- All async patterns use `asyncio.ensure_future()` to bridge Qt signals
- Database is SQLite via aiosqlite (`src/agora/core/database.py`)
- Test suite: pytest, 240 passing tests
