# Session Prompt: autoDream-Style Persistent Memory for Agora

## Context Bridge

You are continuing work on Agora, the multi-agent orchestration platform. Read the project README.md and ARCHITECTURE.md for full system context. The uploaded file `agora_technical_brief_claude_code_leak_patterns.md` contains architectural patterns extracted from the Claude Code v2.1.88 source leak — Section 4 (autoDream) is the primary reference for this session.

We have the `claude-code-spec-query` MCP server live in Claude Desktop, providing 7 tools for searching the leaked source and spec docs. Use it freely:
- `cc_search_specs query="autoDream"` — find spec coverage
- `cc_read_spec filename="06_services_context_state.md" section="autoDream"` — read the detailed analysis
- `cc_read_source path="services/autoDream/autoDream.ts"` — read the actual TypeScript
- `cc_search_python query="auto_dream"` — cross-reference the Python port

## What Exists in Agora Today (Context Storage Architecture)

Agora stores agent context across 5 layers — understanding these is critical before adding a 6th:

1. **Agent identity** — YAML files in `config/agents/`, cached in PostgreSQL `agents` table on startup. Source of truth for system prompt, model, capabilities, MCP servers.

2. **System prompt** — Assembled fresh every API call from: base YAML prompt + custom instructions (DB `agent_instructions` table) + workspace context files (disk, under 10KB with `inject_context=True`) + voice block + registry prompt (auto-generated agent directory) + pending bus messages.

3. **Conversation history** — PostgreSQL `conversations` table, one row per turn (agent_id, role, content, metadata, timestamp). Only final text is persisted — intermediate tool_use/tool_result blocks exist only in-memory during a session, not in the DB. Attachments: bytes on disk at `data/attachments/{agent_id}/`, metadata in the conversation row's JSON column.

4. **Bus messages** — PostgreSQL `bus_messages` table. Injected into system prompt on agent activation, marked delivered. Separate from conversation history. Immutable audit trail.

5. **Compaction** (just built) — `core/compaction.py` provides:
   - Tool result clearing: replaces old tool_result content with `[cleared]` in-memory. Zero cost.
   - Full compaction: LLM generates a 10-section structured summary, replaces all conversation rows for that agent with one summary row. Lossy.
   - Auto-compact trigger: fires at 85% of context window before API calls. Tries clearing first, falls back to full compaction.
   - CLI: `agora compact <agent_id>`, `agora context <agent_id>`
   - GUI: 📦 Compact button, 4px context usage bar (color-coded), confirmation dialog, system bubbles

## The Gap

There is no persistent memory layer. An agent's "memory" is the union of conversation history + system prompt + workspace files. Clearing history = total amnesia. Compaction = lossy compression. The only durable knowledge is workspace context files (survive clears/compactions because they're on disk).

This means:
- An agent can't learn facts across sessions that survive history clears
- Compaction loses detail even with a good summary
- There's no mechanism for an agent to decide what's worth remembering long-term
- Cross-agent knowledge (things learned from bus messages) vanishes on clear

## What Claude Code Does (autoDream Pattern)

From the leak analysis (Section 4 of the technical brief, plus the source at `services/autoDream/`):

- **Forked subagent** — runs memory consolidation in a separate context to prevent corruption of the main agent's reasoning
- **Three-layer storage**: pointer index (MEMORY.md, ~150 chars/line) → topic files (fetched on-demand) → searchable transcripts (grep'd, never fully loaded)
- **Four phases**: Orient (read index) → Gather (find new signals) → Consolidate (merge, remove contradictions, convert tentative→verified) → Prune (evict stale entries)
- **Skeptical by design** — memory is treated as a "hint" that must be verified against ground truth
- **Write-after-confirm** — index only updated after confirmed successful file write
- **Runs during idle periods** — background consolidation, not inline

## Design Questions for This Session

1. **Storage**: Should Agora's memory layer use PostgreSQL tables (consistent with everything else), workspace files on disk (survives DB wipes like the one that killed the agent conversations), or both?

2. **Scope**: Per-agent memory, shared memory, or both? The `_shared` workspace already exists but isn't used for context injection.

3. **Injection**: How does memory get into the system prompt? As another section in `assemble_system_prompt_blocks()`? As a workspace context file? As a separate pre-prompt?

4. **Consolidation trigger**: autoDream runs during idle. Agora has the tick daemon (`core/tick_daemon.py`) which could trigger consolidation. Or it could run post-compaction (natural moment to consolidate).

5. **Integration with compaction**: Should compaction feed the memory system? Right now the summary is thrown into conversation history. Instead, key facts from the summary could be extracted into durable memory before the conversation is replaced.

6. **What gets remembered**: Technical facts (file paths, architectural decisions, error patterns)? User preferences and feedback? Inter-agent relationship context? All of the above?

## Implementation Constraints

- All file I/O goes through Desktop Commander or Filesystem MCP — not the container filesystem
- PostgreSQL is the primary data store (asyncpg, connection pool)
- Test DB: `postgresql://agora:agora_dev@localhost:5433/agora_test`
- Test pattern: `.venv/bin/python -m pytest tests/unit/ -x -q --tb=short`
- GUI launch: `cd ~/projects/agora && source .venv/bin/activate && agora gui`
- Local Ollama available at localhost:11434 but not reachable from Claude Desktop container — mock for tests
