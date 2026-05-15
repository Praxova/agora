# Hybrid Cloud/Local Tool Execution Architecture

**Status:** Proposal  
**Author:** Alton / Claude  
**Date:** 2026-03-15  
**Phase:** 6 — Hybrid Execution  

---

## Problem Statement

Cloud-hosted LLMs like Claude execute tool calls synchronously within a single inference turn. When Claude calls an MCP tool (read a file, search code, run a shell command), the cloud GPU slot stays allocated while the local machine does the actual work. The server waits for the `tool_result` before continuing generation.

**The cost structure:**

| Scenario | Tool calls | Cloud GPU hold time | Turns consumed |
|----------|-----------|-------------------|----------------|
| Simple question | 0 | ~2s generation | 1 |
| Read a file and comment | 2 | ~2s gen + 2×(tool latency) | 3 |
| Complex code task | 15-30 | ~2s gen + 15×(tool latency) | 16-31 |

Anthropic has responded by imposing per-turn tool-use limits. This is rational from their perspective — a single user doing 30 tool calls is holding a GPU slot for minutes while 29 of those minutes are spent waiting for local I/O. But for power users, the limit breaks complex workflows.

**The fundamental misalignment:** Cloud GPUs are expensive and scarce. Local GPUs (RTX 5080, consumer hardware) are idle most of the time. Tool execution is I/O-bound, not compute-bound — it doesn't need a datacenter GPU at all. Yet the current architecture chains them together.

**Who this hurts most:** Linux power users — developers, researchers, DevOps engineers — who are disproportionately heavy tool users. This is also the audience Anthropic has most neglected (no official Linux client).

---

## Solution: Public/Private LLM Partnership

Split the workload along its natural boundary:

- **Cloud LLM (Claude)** handles reasoning, planning, and synthesis — what it's actually good at and what requires frontier-scale compute.
- **Local LLM (Qwen, Llama, Mistral via Ollama)** handles tool execution — what requires local I/O access and benefits from zero-latency tool calls.

The cloud agent never calls MCP tools directly. Instead, it calls a single meta-tool (`delegate_tools`) that describes *what it wants done*. The local agent receives the task, executes however many tool calls are needed, aggregates the results, and returns a compressed summary. The cloud agent then reasons over the summary.

**From the cloud's perspective:** 1 tool call out, 1 tool result back. Two turns, regardless of how many local operations were needed.

**From the local machine's perspective:** Full tool execution at native speed, no network round-trips per call, no cloud cost during execution.

---

## Architecture

### Component Overview

```
┌─────────────────────────────────────────────────────────────┐
│  ANTHROPIC CLOUD                                            │
│                                                             │
│  ┌──────────────┐   ┌──────────────┐   ┌──────────────┐   │
│  │ Claude Agent  │   │ Claude Agent  │   │ Tool Proxy   │   │
│  │ (reasoning)   │──►│ (domain)     │──►│ (meta-tool)  │   │
│  └──────────────┘   └──────────────┘   └──────┬───────┘   │
│                                                │            │
│  Only 1 tool_use + 1 tool_result per task      │            │
└────────────────────────────────────────────────┼────────────┘
                                                 │ SSE / WS
                                                 │ (task batch)
┌────────────────────────────────────────────────┼────────────┐
│  LOCAL WORKSTATION                             │            │
│                                     ┌──────────▼─────────┐ │
│                                     │   Agora Bridge     │ │
│                                     │   (transport)      │ │
│                                     └──────────┬─────────┘ │
│                                                │            │
│                                     ┌──────────▼─────────┐ │
│                                     │  Local Tool Agent  │ │
│                                     │  (Ollama LLM)     │ │
│                                     └──┬──┬──┬──┬───────┘ │
│                                        │  │  │  │         │
│  ┌────────┐ ┌────────┐ ┌────────┐ ┌────────┐             │
│  │Filesys │ │GitHub  │ │Desktop │ │Custom  │             │
│  │  MCP   │ │  MCP   │ │Cmd MCP │ │  MCP   │             │
│  └────────┘ └────────┘ └────────┘ └────────┘             │
│                                                            │
│  Tool calls execute at local I/O speed, zero cloud cost   │
└────────────────────────────────────────────────────────────┘
```

### Layer 1: Tool Proxy (Cloud-Side)

The Tool Proxy is the cloud-facing component. From Claude's perspective, it is a single MCP tool — `delegate_tools` — that accepts a structured task description and returns results. Claude never knows or cares how many individual tool calls were needed.

**The `delegate_tools` MCP tool schema:**

```json
{
  "name": "delegate_tools",
  "description": "Delegate a multi-step tool task to the local execution agent. Use this instead of calling filesystem, search, or other tools directly. Describe what you need done and what context the local agent needs. Results are aggregated and returned as a single summary.",
  "parameters": {
    "type": "object",
    "properties": {
      "task": {
        "type": "string",
        "description": "What you need done. Be specific about files, paths, search terms, expected outputs. The local agent will break this into individual tool calls."
      },
      "context": {
        "type": "string",
        "description": "Relevant context the local agent needs: current file paths, project structure, what you're trying to accomplish. The local agent has no memory of your conversation."
      },
      "output_format": {
        "type": "string",
        "enum": ["summary", "full", "structured"],
        "description": "How to return results. 'summary' = compressed natural language (default). 'full' = complete tool outputs. 'structured' = JSON with per-tool results."
      },
      "max_tools": {
        "type": "integer",
        "description": "Optional cap on tool calls. Default: 50. Safety valve to prevent runaway execution."
      }
    },
    "required": ["task"]
  }
}
```

**Why a single meta-tool?** The cloud agent could instead get a `plan_tools` + `execute_plan` two-step, but that doubles the cloud round-trips. The local agent is perfectly capable of planning its own tool sequence from a natural language task description — that's literally what LLMs are good at. One call, one result, minimum cloud GPU time.

### Layer 2: Agora Bridge (Transport)

The bridge connects cloud inference to local execution. It needs to solve one specific problem: Claude's tool-use protocol is synchronous (call → wait → result), but we want the cloud GPU released during local execution.

**Two transport options, depending on Anthropic's cooperation level:**

#### Option A: Native MCP Remote Transport (Preferred — Requires Anthropic)

If Anthropic builds support for remote MCP servers with async completion, the bridge is just an MCP server running on the user's machine, reachable via SSE or WebSocket. Claude calls the tool, the connection stays open but the GPU slot is released, and the result streams back when ready.

This is the pitch to Anthropic: *"Give us remote MCP with async tool completion, and we'll solve your tool-use cost problem for you."*

#### Option B: Polling Bridge (Works Today)

Without Anthropic's help, the bridge uses a polling pattern:

1. Cloud Claude calls `delegate_tools` → the MCP server (running locally, connected to Claude Desktop) receives the task.
2. The MCP server writes the task to a queue (PostgreSQL, same as the Agora bus).
3. A local daemon polls the queue, dispatches to the local LLM agent, executes tools, writes results back.
4. The MCP server returns the result to Claude.

The GPU hold time is still there in this mode (Claude is waiting for the tool_result), but the *number of tool calls* drops from N to 1, which directly addresses the per-turn limit. The GPU efficiency win comes with Option A.

#### Option C: Hybrid with Streaming Heartbeat

A middle ground: the local MCP tool returns a streaming response. Every few seconds it sends a heartbeat chunk (`{"status": "executing", "progress": "3/7 tools complete"}`), keeping the connection alive and providing progress feedback. The final chunk contains the actual results. This prevents timeout disconnects and gives the user visibility into local execution progress — all within the existing MCP streaming protocol.

### Layer 3: Local Tool Agent

The local tool agent is an Agora agent backed by an Ollama-hosted model. It receives structured task descriptions, plans and executes tool calls against local MCP servers, and returns compressed results.

**Model selection criteria:**

| Requirement | Why | Candidates |
|------------|-----|-----------|
| Strong tool calling | Must reliably generate valid tool_use JSON | Qwen 2.5 32B, Llama 3.3 70B |
| Fast inference | Tool execution should be faster than cloud round-trips | Quantized models (Q4_K_M, Q5_K_M) |
| Low creativity needs | Executing tools, not writing poetry | Smaller models are fine |
| Context window ≥ 32K | Must hold task + multiple tool results | Most modern models |

**Recommended starting point:** Qwen 2.5 32B (Q5_K_M quantization) on the RTX 5080. This model has excellent tool-calling reliability, fits in 16GB VRAM at Q5, and generates at ~40 tok/s on consumer hardware. The 5080's 16GB VRAM handles this comfortably.

**The local agent's system prompt** is laser-focused:

```
You are a tool execution agent. You receive task descriptions and execute
them using your available MCP tools. You do NOT engage in conversation,
creative writing, or reasoning about the task's purpose.

Your job:
1. Parse the task description into individual tool calls
2. Execute tools in the optimal order (parallelize when independent)
3. Handle errors gracefully — report what failed and why
4. Aggregate results into a compressed summary
5. Return the summary in the requested format

Rules:
- Execute ALL requested operations before returning
- If a tool call fails, try an alternative approach once, then report the failure
- Never fabricate tool results — only report what tools actually returned
- Keep your summary under 2000 tokens unless output_format is "full"
- For file contents, include relevant excerpts, not entire files
- For search results, include matches with surrounding context (3 lines)
```

### Result Compression

The local agent's most important job after execution is **compression**. Raw MCP tool results are verbose — a `read_file` returns the entire file, a `search_code` returns every match with full context. Sending all of this back to the cloud agent wastes context window and input tokens.

The compression strategy depends on the `output_format`:

| Format | Compression | Token budget | Use case |
|--------|------------|-------------|----------|
| `summary` | Local LLM summarizes results in natural language | ~500-2000 tokens | Default. Cloud agent needs the gist, not raw data |
| `structured` | JSON with per-tool status, key findings, error details | ~1000-3000 tokens | Cloud agent needs to reason over specific results |
| `full` | Raw tool outputs, concatenated | Unlimited | Debugging, or when cloud agent needs exact content |

**The compression prompt** (appended to task context after execution):

```
You have executed {n} tool calls. Here are the raw results:

{raw_results}

Compress these results into a summary that answers the original task.
Include: key findings, relevant code/text excerpts (keep short), 
file paths, error details. Exclude: boilerplate, unchanged files,
empty results, directory listings of unrelated files.
Target length: under {token_budget} tokens.
```

This is where the local LLM earns its keep. A 32B model is more than capable of reading 50KB of tool output and producing a 500-token summary that captures everything the cloud agent needs. The cloud agent never sees the noise.

---

## Integration with Agora

This architecture maps cleanly onto Agora's existing abstractions. The implementation requires:

### New Components

**1. `src/agora/hybrid/bridge.py` — The Bridge Server**

A FastMCP server that exposes `delegate_tools` and manages the local execution pipeline. Runs as a persistent service on the local machine.

```python
class HybridBridge:
    """Bridge between cloud tool requests and local execution."""
    
    def __init__(self, ollama_provider: OllamaProvider, mcp_manager: MCPManager):
        self.provider = ollama_provider
        self.mcp = mcp_manager
        self.task_queue: asyncio.Queue[Task] = asyncio.Queue()
        self.result_store: dict[str, TaskResult] = {}
    
    async def delegate_tools(
        self, task: str, context: str = "", 
        output_format: str = "summary", max_tools: int = 50
    ) -> str:
        """Execute a multi-tool task locally and return results."""
        # 1. Format task for local agent
        # 2. Run tool-use loop against local Ollama model
        # 3. Compress results
        # 4. Return summary
```

**2. `src/agora/hybrid/local_agent.py` — The Local Executor**

A specialized `AgentRuntime` variant optimized for tool execution. Uses the existing `OllamaProvider` and `MCPManager` infrastructure but with a stripped-down system prompt and higher tool-call limits.

```python
class LocalToolAgent:
    """Agent runtime optimized for local tool execution."""
    
    def __init__(self, provider: OllamaProvider, mcp_manager: MCPManager):
        self.provider = provider
        self.mcp = mcp_manager
        self.max_tool_rounds = 50  # Much higher than cloud agents
    
    async def execute_task(self, task: str, context: str) -> TaskResult:
        """Execute a task using the tool-use loop."""
        # Reuses AgentRuntime's tool-use loop pattern
        # but with local-optimized system prompt
        # and no bus messaging overhead
```

**3. `src/agora/hybrid/compressor.py` — Result Compressor**

Uses the same local Ollama model (or a smaller one) to compress raw tool results. This is a second LLM call after execution, specifically for summarization.

**4. Agent YAML config: `config/agents/tool-proxy.yaml`**

```yaml
agent_id: tool-proxy
name: Tool Proxy
description: >-
  Local tool execution proxy. Delegates multi-step tool tasks to a local LLM
  agent backed by Ollama, reducing cloud tool-use turns from N to 1.
capabilities:
  - local tool execution
  - file operations
  - code search
  - shell commands
  - MCP tool aggregation
runtime_type: hybrid  # New runtime type
provider:
  type: ollama
  model: qwen2.5:32b
  endpoint: http://localhost:11434
  max_tokens: 8192
  temperature: 0.1  # Low creativity, high reliability
mcp_servers:
  - registry_id: filesystem
  - registry_id: desktop-commander
  - registry_id: github
  # All local MCP servers that cloud agents currently use
```

### Changes to Existing Components

**`src/agora/core/orchestrator.py`** — Add `runtime_type="hybrid"` handling in `get_runtime()`. Hybrid agents get a `LocalToolAgent` instead of a standard `AgentRuntime`.

**`src/agora/providers/ollama_provider.py`** — Already works. The existing Ollama provider handles tool calling via both native and prompt-based modes. No changes needed for the core execution path.

**`src/agora/mcp/manager.py`** — Already works. MCP servers start per-agent. The local tool agent gets its own `MCPManager` with all the MCP servers that cloud agents currently use individually.

**`src/agora/core/config.py`** — New settings:

```python
# Hybrid execution settings (Phase 6)
HYBRID_OLLAMA_MODEL = "qwen2.5:32b"
HYBRID_OLLAMA_ENDPOINT = "http://localhost:11434"
HYBRID_MAX_TOOL_CALLS = 50
HYBRID_COMPRESSION_TOKEN_BUDGET = 2000
HYBRID_TASK_TIMEOUT = 300  # 5 minutes for complex tasks
```

---

## The Pitch to Anthropic

### The Problem Anthropic Has

1. **GPU utilization is terrible during tool use.** A user doing 15 tool calls holds a GPU slot for ~60 seconds, of which ~55 seconds is idle waiting for local I/O. That's <10% utilization on their most expensive resource.

2. **The tool-use limit alienates power users.** Developers, the most vocal and influential user segment, are the ones hitting the limit. They're the ones writing blog posts, giving conference talks, and recommending tools to their teams.

3. **Linux has no official client.** The third-largest desktop OS in the developer demographic has zero first-party support. Claude Desktop is an Electron app ported from Windows via Photon — it barely works.

### What Agora Offers

**A reference implementation of the hybrid execution model that:**

- Reduces cloud GPU hold time per user by 80-90% on tool-heavy workloads
- Eliminates the need for restrictive per-turn tool limits
- Provides a native Linux client that Anthropic doesn't have to build or maintain
- Demonstrates a public/private LLM partnership model that makes Claude Pro/Max subscriptions *more* valuable (Claude does the hard thinking, local models do the grunt work)

### The Business Case

**For Anthropic:**

- **Capacity relief.** If 10% of users adopt hybrid execution and their average tool-heavy session drops from 15 turns to 2, that's a meaningful reduction in GPU-hours per subscriber. At scale, this could free up capacity equivalent to thousands of GPUs.
- **Premium positioning.** Hybrid execution becomes a Claude Max feature: "Bring your own GPU, extend Claude's capabilities." This justifies the premium tier pricing — users with powerful local hardware get dramatically more value.
- **Platform lock-in (the good kind).** Users who set up Agora with their local models are deeply invested in the Claude ecosystem. They've configured agents, trained workflows, built custom MCP servers. Switching cost is high because the value is high.
- **Linux market.** Developers on Linux are disproportionately influencers — they write the tooling, set the standards, and make purchasing decisions for their teams. A proper Linux client, especially one this capable, is a competitive advantage against OpenAI and Google, neither of which has one.

**For Users:**

- No more "tool use limit reached" interruptions
- Complex multi-tool tasks execute faster (local I/O vs. network round-trips)
- Privacy-sensitive operations stay entirely local
- Local GPU hardware finally earns its keep
- A proper Linux desktop client with features Claude Desktop doesn't have

### What Anthropic Needs to Do (The Ask)

**Minimum viable partnership (we can start here):**

1. **Raise or remove the tool-use limit for single-tool batched responses.** If the cloud sees 1 `delegate_tools` call and 1 result, that should count as 1 tool use, not trigger the limit. This costs Anthropic nothing — the GPU hold time is the same as a 1-tool call.

2. **Document the MCP remote transport spec.** SSE-based MCP servers are partially documented but the async completion semantics (server holds the connection, client releases compute, result arrives later) aren't specified. Codifying this enables the full GPU-release benefit.

**Full partnership (the long-term play):**

3. **Bless Agora as the official Linux client** under Anthropic's open-source umbrella, similar to how Anthropic maintains the Claude Code CLI. Agora's feature set already exceeds Claude Desktop: multi-agent orchestration, human-in-the-loop supervision, per-agent MCP, voice, project management, usage tracking.

4. **Include Agora in the Claude Max subscription.** Cloud-backed agents in Agora count against the Max plan's usage. Local agents are free (user's hardware). This gives Max subscribers a reason to use Agora over Claude Desktop — more capability for the same price.

5. **Async tool completion API.** The real GPU efficiency win: Claude emits a tool_use, the system acknowledges receipt, the GPU slot is released, and when the result arrives, a new (cheaper) inference pass picks up where it left off. This is architecturally non-trivial but the payoff is enormous.

---

## Implementation Roadmap

### Phase 6.1 — Local Tool Agent (2-3 sessions)

- [ ] Create `src/agora/hybrid/` module
- [ ] Implement `LocalToolAgent` class reusing `AgentRuntime` tool-use loop
- [ ] Specialized system prompt for tool execution
- [ ] Test with Ollama + Qwen 2.5 32B locally
- [ ] Verify tool-calling reliability across common MCP operations
- [ ] Add `runtime_type="hybrid"` to orchestrator

### Phase 6.2 — Result Compression (1-2 sessions)

- [ ] Implement `ResultCompressor` with configurable token budgets
- [ ] Test compression quality: does Claude get enough signal from summaries?
- [ ] Benchmark: local execution time vs. cloud round-trip time
- [ ] Tune compression prompts for different output formats

### Phase 6.3 — Bridge Server (2-3 sessions)

- [ ] Implement `HybridBridge` as a FastMCP server
- [ ] `delegate_tools` tool with full schema
- [ ] Task queue (PostgreSQL-backed, reuse bus infrastructure)
- [ ] Streaming heartbeat for long-running tasks
- [ ] Error handling and partial result reporting
- [ ] Integration test: Claude Desktop → Bridge → Local Agent → MCP → Result

### Phase 6.4 — Agora GUI Integration (1-2 sessions)

- [ ] Hybrid agent status in agent directory (show local model, GPU usage)
- [ ] Task execution progress panel (which tools are running, progress)
- [ ] Result inspection: expand compressed results to see full tool outputs
- [ ] Configuration UI for hybrid settings (model, token budget, timeout)

### Phase 6.5 — Anthropic Pitch Package (1 session)

- [ ] Clean up this document into a formal proposal
- [ ] Record a demo video: complex coding task with vs. without hybrid execution
- [ ] Benchmark data: tool-use turns consumed, GPU hold time, task completion quality
- [ ] Package Agora for easy evaluation (Docker Compose, one-command setup)

---

## Risks and Mitigations

| Risk | Impact | Mitigation |
|------|--------|-----------|
| Local model tool-calling reliability | Failed/malformed tool calls waste time | Use models with proven tool-call support (Qwen 2.5); validate tool JSON before execution; fallback to prompt-based extraction (already in OllamaProvider) |
| Compression loses critical detail | Cloud agent makes wrong decisions | Allow `output_format="full"` escape hatch; tune compression prompts iteratively; A/B test compressed vs. full results |
| Latency worse than direct cloud calls | Simple tasks take longer through the proxy | Smart routing: tasks with ≤3 expected tool calls go direct to cloud; proxy only for complex batches. Configurable threshold. |
| Anthropic changes MCP protocol | Bridge breaks | Bridge is thin (transport only); Agora already tracks MCP spec changes; the local agent is protocol-independent |
| Anthropic ignores the pitch | No GPU efficiency win | Option B (polling bridge) still reduces tool-use turns from N to 1, which solves the immediate per-turn limit problem without Anthropic's help |
| Security: local agent has full MCP access | Rogue task could be destructive | Same mitigation as current MCP: human-in-the-loop supervision, per-agent tool restrictions, audit trail. The local agent is no more dangerous than the current setup where cloud Claude has the same tools. |

---

## Rust Migration Notes

The hybrid execution layer is a strong candidate for the eventual Rust rewrite:

- **The bridge server** is I/O-bound (SSE/WS transport, task queue, result routing). Tokio + axum would handle this beautifully with zero-cost async and no GIL.
- **The task queue** is the same message bus pattern already identified as the Rust migration candidate. A Rust task queue could serve both inter-agent messaging and hybrid task routing.
- **Tool execution orchestration** involves spawning MCP server processes and managing their stdio — exactly the kind of subprocess management where Rust's ownership model prevents resource leaks.
- **The compressor** stays in Python (it's an LLM call — the bottleneck is model inference, not the glue code).

The hybrid module can be designed with a clean Rust FFI boundary from day one: the Python side handles LLM calls and prompt assembly; the Rust side handles transport, queuing, and process management. This is a natural split that doesn't require rewriting the entire platform.

---

## Open Questions

1. **Smart routing threshold.** At what point does delegating to the local agent become faster than direct cloud tool calls? Hypothesis: ≥4 expected tool calls. Needs benchmarking.

2. **Parallel tool execution.** Can the local agent execute independent tool calls concurrently? The `MCPManager` currently executes tools sequentially. Parallel execution could halve local execution time for tasks with independent operations (e.g., reading 5 unrelated files).

3. **Model hot-swapping.** Should the local agent support switching models per task? A small model (7B) for simple file reads, a large model (32B) for complex multi-step tasks? Or is the complexity not worth it?

4. **Shared context across delegations.** If Claude delegates three tasks in one conversation, should the local agent retain context from previous delegations? Currently each delegation is stateless. Context retention would improve efficiency but adds complexity.

5. **Cost accounting.** How do we track and display hybrid execution costs? Local Ollama inference has a real cost (electricity, GPU wear) but no API bill. The usage tracker currently only handles cloud API costs.

6. **Multi-GPU support.** Users with multiple GPUs could run the local agent on one GPU and keep another free for other tasks (or run two local agents in parallel). Worth designing for?

---

*This document will be expanded as implementation proceeds. See PROJECT_PLAN.md for phase status tracking.*
