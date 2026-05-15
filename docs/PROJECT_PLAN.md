# Agora — Project Plan

**Last Updated:** 2026-03-03 (Session 15 — Documentation refresh)  
**Status:** Phase 5 — Voice Integration (Phases 1–4 complete, Phase 3 complete, Phase 5 largely done)

---

## Phase 1 — Core Engine ✅ COMPLETE

**Goal:** Two agents talking to each other via async message bus, controlled from CLI.

### Milestones
- [x] Project scaffold, repo init, dev environment
- [x] PostgreSQL database schema (migrated from SQLite): agents, bus_messages, conversations, approval_audit, workspace_files, mcp_registry, usage_log, agent_instructions, milestones, tasks, notes, reports
- [x] `AgentConfig` Pydantic model — system prompt, capabilities, MCP server list, provider config, voice, runtime type
- [x] `AgentRegistry` class — load from YAML, register to DB, capability-based discovery, prompt injection
- [x] `MessageBus` class — publish, queue, deliver, history, statistics, approval workflow
- [x] Message types: `query`, `response`, `artifact`, `notification` (static, never changed since Phase 1)
- [x] PostgreSQL-backed message persistence with full delivery status lifecycle (pending_approval → queued → delivered → read)
- [x] `AgentRuntime` class — provider-agnostic LLM interaction, tool-use loop, conversation history, streaming
- [x] System prompt assembly: base prompt + workspace context + voice instructions + registry injection + pending messages
- [x] Conversation history management (PostgreSQL-backed)
- [x] Agent-initiated bus messages via `send_bus_message` tool
- [x] `Orchestrator` class — manages agent lifecycles, coordinates bus delivery, supervision
- [x] Async delivery mode: queue messages, deliver on next interaction
- [x] CLI interface: `chat`, `bus`, `agents`, `broadcast`, `status`, `tools`, `find`, and more
- [x] 114 tests passing (Phase 1 exit count; now 397+)

---

## Phase 2 — MCP Integration ✅ COMPLETE

**Goal:** Each agent loads its own MCP servers. Tools are per-agent, not global.

### Milestones
- [x] `MCPManager` class — start/stop MCP servers per agent, stdio transport
- [x] Per-agent MCP config in YAML agent definitions
- [x] MCP tool discovery and injection into API calls
- [x] Tool result handling and response assembly
- [x] MCP server lifecycle tied to agent runtime (start on get_runtime, stop on release)
- [x] SelectorEventLoop workaround for QtAsyncio compatibility (background thread with DefaultEventLoopPolicy)
- [x] Central MCP registry (`mcp_registry` table) for reusable server templates
- [x] MCP admin server (`admin_server.py`) — 32 tools for agent self-management
- [x] PM MCP server (`pm/mcp_server.py`) — 19 tools for project management

---

## Phase 3 — Linux-Native Client ✅ COMPLETE

**Goal:** GUI application replacing the Photon wrapper.

### Milestone 3.1 — UI Framework ✅
- [x] Evaluated GTK4, Qt6, Textual — chose PySide6/Qt6
- [x] QtAsyncio integration for async operations in the GUI event loop
- [x] Foundation application structure (`app.py`, `main_window.py`)

### Milestone 3.2 — Core UI ✅
- [x] Agent selector/switcher (sidebar agent directory)
- [x] Chat interface with Markdown rendering, token-by-token streaming
- [x] Message bus viewer (filterable by agent, type, status)
- [x] Agent configuration via agent wizard and agent directory panel
- [x] Lazy runtime initialization (no resource overhead until agent is used)

### Milestone 3.3 — Advanced UI ✅
- [x] Conversation history browser
- [x] MCP server status dashboard
- [x] Broadcast message composer
- [x] Human-in-the-loop: message approval/veto/edit before delivery (approval panel)
- [x] Keyboard shortcuts and command palette

### Milestone 3.4 — Human-in-the-Loop Supervision ✅
- [x] Per-agent supervision toggle in orchestrator
- [x] `pending_approval` status on bus messages from supervised agents
- [x] Approval, rejection, and edit-and-approve workflows
- [x] Immutable audit trail in `approval_audit` table
- [x] GUI approval panel with callback notification

### Milestone 3.5 — Additional Panels ✅
- [x] Usage panel (cost dashboard with per-agent, per-model, daily breakdowns)
- [x] Workspace panel (agent file management, custom instructions, context injection)
- [x] MCP registry panel (central template management with test-server capability)
- [x] PM dashboard widget (project management visualization with vis-network/timeline)
- [x] Voice controls widget (push-to-talk, TTS toggle)

---

## Phase 4 — Synchronous Communication ✅ COMPLETE

**Goal:** Real-time inter-agent queries via one-shot API calls.

### Milestones
- [x] Sync delivery mode in orchestrator (`set_sync_mode()` config flag)
- [x] One-shot agent invocation: publish message → invoke target runtime → return response
- [x] Streaming collection for long responses (`_collect_streaming_response`)
- [x] Timeout with configurable deadline (default 120s via `SYNC_TIMEOUT_SECONDS`)
- [x] Retry with exponential backoff and ±25% jitter (`_invoke_with_retry`)
- [x] Retryable error classification (429, 5xx, connection errors) vs. non-retryable (4xx, unknown)
- [x] Fallback to async on final failure (metadata tagged with `sync_fallback: true`)
- [x] Recursion prevention (target agent's `on_bus_send` callback disabled during sync delivery)
- [x] Code agent exclusion (messages to code agents stay queued for async pickup)
- [x] Mode switching on live runtimes (`set_sync_mode` updates all active callbacks)
- [x] Load testing with multiple concurrent agent queries (17 tests, 20-way stress)

### Phase 4 Exit Criteria — ALL MET
- ✅ Agent A can query Agent B and get a response in real-time
- ✅ Sync/async is a config toggle, not an architecture change
- ✅ Graceful degradation when target agent is slow/unavailable (timeout → retry → async fallback)

---

## Phase 5 — Voice Integration 🔄 IN PROGRESS

**Goal:** Voice interaction with agents using existing Whisper + Kokoro services.

### Milestones
- [x] Voice subsystem structure (`src/agora/voice/`)
- [x] Audio pipeline with recording, playback, and device management (`voice/audio.py`)
- [x] Whisper STT client — local REST API on port 8890 (`voice/stt_client.py`)
- [x] Kokoro TTS client — local REST API on port 8880, 67 voices, OpenAI-compatible (`voice/tts_client.py`)
- [x] Per-agent voice configuration (`voice` field in AgentConfig, default: `af_heart`)
- [x] Voice summary extraction from agent responses (`<voice_summary>` tag injection)
- [x] Voice controls widget in GUI (push-to-talk button, TTS toggle, recording indicator)
- [x] ChatWidget integration (Ctrl+Space shortcut, auto-read toggle)
- [ ] Push-to-talk input refinement
- [ ] Voice-activated agent switching

### Phase 5 Exit Criteria
- ✅ Can have a voice conversation with any agent
- 🔄 Push-to-talk works (refinement needed)
- ✅ TTS reads agent responses naturally
- ✅ Audio works natively (no container audio issues)

---

## Future Considerations

These are not scheduled phases but represent known future directions.

**Domain memory.** How agents persist knowledge across sessions beyond conversation history. Options: vector DB, structured summaries, enhanced workspace files. Current approach: conversation history in PostgreSQL + workspace context injection.

**Inter-instance communication.** Agora instances on separate machines communicating via the bus. A v2 feature, with acknowledged "gravitational pull" toward implementing in v1.

**Cost tracking enhancements.** Current `usage_log` tracks per-call. Aggregate dashboards exist. Budget limits per agent/project and alerting are future work.

**Agent hot-reload.** Registry re-loads from YAML on startup. Runtime switching (release + re-create) is supported. True hot-reload without restart is not yet implemented.

**Secure API key management.** Currently uses `.env` files and environment variables. System keyring integration or encrypted storage planned.

**File attachment support expansion.** Current attachment pipeline handles images, PDFs, and text files. Broader file type support and inter-agent file sharing are potential enhancements.

---

## Architecture Decision Log

| Date | Decision | Rationale |
|------|----------|-----------|
| 2025-02 | Python 3.11+, pip + venv | Simplicity, Alton's preference, wide compatibility |
| 2025-02 | SQLite for initial persistence | Single-file DB, no server process, good enough for initial development |
| 2025-02 | Async-first development | Simpler to build and debug, same bus API as sync mode |
| 2025-Q1 | PySide6/Qt6 for GUI | Chosen over GTK4 and Textual after evaluation; rich widget set, good async story via QtAsyncio |
| 2025-Q2 | PostgreSQL migration (from SQLite) | SQLite's single-writer limit caused `database is locked` errors under concurrent multi-agent workloads; PostgreSQL connection pooling resolved this |
| 2025-Q2 | Provider abstraction layer | Support Anthropic, Ollama, and OpenAI-compatible backends behind a unified `LLMProvider` interface |
| 2025-Q2 | Pydantic models over dataclasses | Validation, JSON serialization, and YAML parsing in one package |
| 2025-Q2 | JSON-in-TEXT over PostgreSQL JSONB | Application-layer validation via Pydantic; simpler schema, no PG-specific JSON operators |
| 2025-Q2 | No foreign key constraints | Flexibility during rapid development; referential integrity at application layer |
| 2025-Q2 | YAML as source of truth for agents | Database is a runtime cache; editing agents means editing config files, not DB rows |
| 2025-Q3 | MCP servers in background threads (SelectorEventLoop) | QtAsyncio breaks `subprocess_exec()`; background thread with `DefaultEventLoopPolicy` required for reliable MCP operation |
| 2025-Q3 | CodeAgentRuntime via Claude Agent SDK | Separate runtime type for agents that need full code execution (shell access, file I/O) rather than just tool-calling |
| 2025-Q3 | Local voice services (Whisper + Kokoro) | Privacy, zero latency, no external API costs; services already running on workstation |
| 2026-03 | Comprehensive documentation refresh | 14 session docs covering every subsystem, plus top-level doc rewrites. Cleanup flags accumulated for Session 16 codebase cleanup. |

---

## Open Questions

1. **Domain memory:** How do agents persist knowledge across sessions beyond conversation history? Vector DB? Structured summaries? Current approach: conversation history in PostgreSQL + workspace files.
2. **Inter-instance communication:** Agora instances on separate machines communicating via the bus. v2 feature with acknowledged pull toward v1.
3. **Cost tracking granularity:** Current `usage_log` tracks per-call with agent and model breakdowns. Budget limits and alerts are future work.

---

## Documentation Sessions (2026-03 Refresh)

| Session | Focus | Status |
|---------|-------|--------|
| 1 | Database & Models → `docs/DATABASE.md` | ✅ Complete |
| 2 | Bus, Registry, Orchestrator → `docs/ARCHITECTURE.md` | ✅ Complete |
| 3 | Runtime, Workspace, Usage, Attachments → `docs/ARCHITECTURE.md` append | ✅ Complete |
| 3b | Config Manager → `docs/AGENT_CONFIG.md` | ✅ Complete |
| 4 | Provider Layer → `docs/PROVIDERS.md` | ✅ Complete |
| 5a | MCP Manager → `docs/MCP.md` | ✅ Complete |
| 5b | MCP Admin Server → `docs/MCP.md` append | ✅ Complete |
| 6 | PM System → `docs/PM_SYSTEM.md` | ✅ Complete |
| 7 | CLI → `docs/CLI.md` | ✅ Complete |
| 8 | GUI Core → `docs/GUI.md` | ✅ Complete |
| 9 | GUI Widgets: Chat & Agents → `docs/GUI.md` append | ✅ Complete |
| 10 | GUI Widgets: Infrastructure → `docs/GUI.md` append | ✅ Complete |
| 11 | Voice Pipeline → `docs/VOICE.md` | ✅ Complete |
| 12 | Code Execution → `docs/CODE_EXECUTION.md` | ✅ Complete |
| 13 | Tests → `docs/TESTING.md` | ✅ Complete |
| 14 | Deployment → `docs/DEPLOYMENT.md` | ✅ Complete |
| 15 | Final Integration (README, CLAUDE.md, PROJECT_PLAN) | ✅ Complete |
| 16 | Codebase Cleanup (dead code, stale files, ruff pass) | ⬜ Not started |

---

## Cleanup Flags
<!-- Accumulated by Session 15 for Session 16 -->

### Cross-Document Consistency Issues
- `DOC_UPDATE_PLAN.md` progress table (in `docs/`) shows sessions 3, 3b, 5b, 6, 7, 11, 12, 13, 14 as "Not started" but all corresponding docs exist and are complete. The progress table should be updated to reflect reality.
- `.env.example` shows port 5432 in the DSN but `config.py` and `docker-compose.yml` use port 5433. `.env.example` should be updated to 5433.
- `pyproject.toml` still lists `aiosqlite>=0.20.0` as a runtime dependency with comment "Kept for potential fallback/migration." The migration is complete. Evaluate removal.
- `requirements.txt` is out of sync with `pyproject.toml` (missing providers, voice, and other deps). Either update or remove in favor of `pyproject.toml` exclusively.

### Stale Files at Project Root
- `=6.6` — botched pip install artifact, should be deleted.
- `milestone-1.3-deploy.sh` — Phase 1 deployment script, no longer relevant. Delete or archive.
- `programmer.yaml.bak` in `config/agents/` — backup file, should be deleted.

### Agent YAML SQLite References
- `config/agents/agora-engineering-manager.yaml` — system prompt references "SQLite", "FastAPI, WebSockets", "HTML/CSS/JS" — should say PostgreSQL, PySide6/Qt6.
- `config/agents/agora-programmer.yaml` — system prompt references "SQLite via aiosqlite" — should say PostgreSQL via asyncpg.
- `config/agents/it-agent-dev-ops.yaml` — references "SQLite (aiosqlite)" and "data/agora.db" — should reflect PostgreSQL.

### Source Code Items (from all sessions)
- Full cleanup flag inventory is distributed across all `docs/*.md` files under their respective `## Cleanup Flags` sections. Session 16 should aggregate these.


---

## Phase 6 — Hybrid Cloud/Local Tool Execution ⬜ IN PROGRESS

**Goal:** Offload multi-step MCP tool tasks from cloud LLMs to a local Ollama-hosted model, reducing cloud tool-use turns from N to 1.

**Design doc:** [HYBRID_ARCHITECTURE.md](HYBRID_ARCHITECTURE.md)  
**Session prompts:** `docs/sessions/SESSION_6_*.md`

### Milestone 6.1 — Hybrid Module Foundation ⬜
- [ ] `src/agora/hybrid/__init__.py` — package init
- [ ] `src/agora/hybrid/models.py` — TaskRequest, TaskResult, ToolCallRecord, OutputFormat, TaskStatus
- [ ] `src/agora/hybrid/local_agent.py` — LocalToolAgent (Ollama tool-use loop, MCP tool execution)
- [ ] `src/agora/hybrid/compressor.py` — ResultCompressor (summary, structured, full output modes)
- [ ] `tests/unit/test_hybrid.py` — unit tests with MockProvider and MockMCPManager
- [ ] All existing tests still pass (397+)

### Milestone 6.2 — Bridge FastMCP Server ⬜
- [ ] `src/agora/hybrid/bridge.py` — FastMCP server with `delegate_tools` and `hybrid_status` tools
- [ ] `src/agora/hybrid/__main__.py` — module entry point
- [ ] `config/hybrid.yaml` — default bridge configuration (model, endpoint, MCP servers)
- [ ] `tests/unit/test_hybrid_bridge.py` — bridge unit tests
- [ ] Entry point in `pyproject.toml`: `agora-hybrid-bridge`

### Milestone 6.3 — System Integration ⬜
- [ ] `src/agora/core/config.py` — hybrid execution settings (model, endpoint, token budget, timeout)
- [ ] `src/agora/core/orchestrator.py` — `runtime_type="hybrid"` handling, `_create_hybrid_runtime()`
- [ ] `config/agents/tool-proxy.yaml` — hybrid agent definition
- [ ] `tests/unit/test_hybrid_integration.py` — orchestrator integration tests
- [ ] All existing tests still pass

### Milestone 6.4 — GUI Integration ⬜
- [ ] `src/agora/ui/widgets/hybrid_panel.py` — hybrid status panel (connection, tasks, config)
- [ ] `src/agora/ui/widgets/agent_directory.py` — [LOCAL] badge for hybrid agents
- [ ] `src/agora/ui/main_window.py` — register hybrid panel in sidebar
- [ ] Graceful degradation when Ollama not running

### Milestone 6.5 — Anthropic Pitch Package (Future)
- [ ] Clean proposal document from HYBRID_ARCHITECTURE.md
- [ ] Demo video: complex task with vs. without hybrid execution
- [ ] Benchmark data: tool turns, GPU hold time, task quality
- [ ] One-command evaluation setup (Docker Compose)


---

## Backlog — Session Items (2026-04-08)

Items identified during the Claude Code leak analysis session. These are implementation-ready tasks with code already partially in place.

### Cache-Aware Prompts for Non-Anthropic Providers ⬜
**Priority:** Medium  
**Effort:** Small (1-2 hours)  
**Context:** Cache-aware system prompt splitting is implemented for the Anthropic provider (`_build_system_param()` in `anthropic_provider.py`). The `system_prompt_blocks` parameter is already plumbed through all providers, but Ollama and OpenAI-compatible providers currently ignore it.

**Tasks:**
- [ ] Research Ollama's prompt caching capabilities (if any exist at the API level)
- [ ] Research OpenAI-compatible endpoint caching (OpenAI has its own `cached_tokens` mechanism)
- [ ] Implement `_build_system_param()` equivalent in `ollama_provider.py` if Ollama supports caching
- [ ] Implement `_build_system_param()` equivalent in `openai_compatible.py` for OpenAI's cached prompt format
- [ ] Add tests for non-Anthropic cache-aware prompt handling
- [ ] Update `docs/PROVIDERS.md` with caching behavior per provider

**Files:**
- `src/agora/providers/ollama_provider.py` (line 167: `send_message_blocking` already accepts `system_prompt_blocks`)
- `src/agora/providers/openai_compatible.py` (line 218: `send_message_blocking` already accepts `system_prompt_blocks`)

**Note:** Even if Ollama/OpenAI don't support server-side caching, the block structure could be used client-side to hash and skip re-tokenizing static content, or to implement a local KV cache if we move to vLLM or other inference backends.

### QtAsyncio Network I/O Implementation ⬜
**Priority:** Low (deferred — good Agora dogfood project)  
**Effort:** Large (4-5 days)  
**Context:** Full seed prompt at `docs/projects/qtasyncio-network-io.md`. Implement the 29 missing methods in PySide6's QtAsyncio event loop using `QSocketNotifier`. Would eliminate all background thread workarounds in `database.py`, `mcp/manager.py`, `local_tasks.py`, and `mcp_registry.py`.

### autoDream Memory Consolidation (Extended) ⬜
**Priority:** Medium  
**Effort:** Medium (2-3 days)  
**Context:** Basic result consolidation is implemented in `consolidator.py` for local task results. The full autoDream pattern includes periodic memory consolidation across sessions: pointer-based indexing, topic files, and a "verify before trusting" discipline. This would improve inter-session agent memory.

### Context Compaction ⬜
**Priority:** Medium  
**Effort:** Medium  
**Context:** Claude Code leak revealed 5 distinct strategies for keeping context windows manageable. Directly relevant to long agent conversations that currently hit token limits. Not yet scoped.

### Compile-Time Feature Flags ⬜
**Priority:** Low  
**Effort:** Small  
**Context:** Claude Code uses 108 gated modules with feature flags. Agora could adopt a similar pattern for release management as the feature set grows. Not yet scoped.
