# Provider Abstraction Layer

**Location:** `src/agora/providers/`  
**Purpose:** Decouple the Runtime from any specific LLM backend so agents can be powered by Anthropic Claude, local Ollama models, or any OpenAI-compatible API.

---

## Overview

Every agent in Agora talks to an LLM through a **provider**. The provider translates Agora's internal message format, tool definitions, and streaming protocol into whatever the backend expects, then normalizes the response back into a unified stream of events.

The Runtime never touches provider-specific response formats. It sends messages, receives `StreamEvent` objects, executes tools, and manages conversation history. The provider's only job is to move bytes between Agora and the LLM API.

Three providers ship with Agora:

| Provider | Class | Backend | Config type string |
|----------|-------|---------|--------------------|
| Anthropic | `AnthropicProvider` | Anthropic Messages API | `"anthropic"` |
| Ollama | `OllamaProvider` | Local Ollama REST API | `"ollama"` |
| OpenAI-compatible | `OpenAICompatibleProvider` | Any OpenAI chat completions endpoint | `"openai_compatible"` |

---

## Architecture

```
Agent YAML Config
        │
        ▼
  AgentConfig.get_provider_config()
        │
        ▼
  create_provider(ProviderConfig)   ◄── factory.py (registry lookup)
        │
        ▼
  LLMProvider instance
        │
        ▼
  AgentRuntime
   ├── send_message()        → AsyncIterator[StreamEvent]  (streaming)
   └── send_message_blocking() → (text, tool_events, usage)  (one-shot)
```

The factory maintains a module-level registry mapping type strings to classes. Built-in providers are registered at import time; custom providers can be added at runtime via `register_provider()`.

---

## The LLMProvider Interface

`base.py` defines the abstract base class that all providers must implement. It also defines the data models shared across the entire provider layer.

### Lifecycle Methods

**`connect()`** — Initialize the API client, read API keys from environment, perform connectivity checks. Called lazily on first API call (the Runtime calls `_ensure_provider()` before each interaction).

**`disconnect()`** — Release connections, close HTTP clients. Called during runtime shutdown.

**`health_check()`** — Lightweight reachability test used by the GUI to display provider status indicators. Returns `True`/`False`.

### Communication Methods

**`send_message(messages, system_prompt, tools)`** — The primary interface. Takes a conversation history, system prompt, and optional tool definitions. Returns an `AsyncIterator[StreamEvent]` that yields events in this order:

1. Zero or more `TEXT_DELTA` events (streaming response text)
2. Zero or more `TOOL_CALL_END` events (if the model invokes tools)
3. One `MESSAGE_DONE` event carrying token usage

**`send_message_blocking(messages, system_prompt, tools)`** — Non-streaming variant for synchronous bus delivery (Orchestrator one-shot calls). Returns a tuple of `(final_text, tool_call_events, usage)`. The Ollama and OpenAI-compatible providers implement this by consuming their own `send_message()` stream; the Anthropic provider calls the non-streaming `messages.create()` endpoint directly.

### Capability Queries

**`supports_tools()`** — Whether the provider has native tool calling. If `False`, the Runtime falls back to prompt-based tool injection (describing tools in the system prompt and parsing structured JSON output).

**`supports_streaming()`** — Whether the provider can stream tokens incrementally. If `False`, `send_message()` yields a single `TEXT_DELTA` with the complete response.

### Properties

**`provider_name`** — Returns the config type string (e.g., `"anthropic"`), used for logging and UI display.

**`model_name`** — Returns the model identifier (e.g., `"claude-sonnet-4-5-20250929"`, `"llama3.1:8b"`).

---

## Data Models

All defined in `base.py`. These are the only types that cross the provider boundary — the Runtime and GUI never see provider-specific formats.

### StreamEventType (StrEnum)

| Value | Meaning |
|-------|---------|
| `TEXT_DELTA` | Incremental text token |
| `TOOL_CALL_START` | Agent is invoking a tool (not currently emitted by any built-in provider) |
| `TOOL_CALL_DELTA` | Streaming tool input for large inputs (reserved) |
| `TOOL_CALL_END` | Tool call fully received with name, ID, and parsed input |
| `MESSAGE_DONE` | Full response complete, carries token usage |
| `ERROR` | Provider-level error |

### StreamEvent

A single event in the response stream. Key fields: `event_type`, `text` (for text deltas), `tool_name` / `tool_call_id` / `tool_input` (for tool calls), `usage` (for message done), `error` (for errors).

### TokenUsage

Normalized token counts: `input_tokens`, `output_tokens`, `cache_read_tokens`, `cache_creation_tokens` (Anthropic-specific, zero for others), `total_tokens` (some providers only report this aggregate).

### ToolDefinition

Provider-agnostic tool definition with `name`, `description`, and `parameters` (JSON Schema). Each provider translates this to its native format — Anthropic uses `input_schema`, OpenAI-compatible uses `function.parameters`.

### ToolResult

Result of executing a tool, fed back to the provider on the next turn: `tool_call_id`, `content`, `is_error`.

### ProviderConfig

Configuration dataclass loaded from the agent's YAML. Fields: `provider_type`, `model`, `endpoint` (required for non-Anthropic), `api_key_env` (environment variable name), `max_tokens`, `temperature`, `extra` (provider-specific options like `thinking_budget_tokens`).

---

## Provider Implementations

### AnthropicProvider

**File:** `anthropic_provider.py`  
**Backend:** Anthropic Messages API via the official `anthropic` Python SDK  
**Default API key env var:** `ANTHROPIC_API_KEY`

This is the primary provider. It wraps the Anthropic Messages API with full support for streaming, native tool calling, and extended thinking.

Key behaviors:

- Uses the synchronous `anthropic.Anthropic` client (not the async variant). Streaming uses `client.messages.stream()` as a context manager, iterating `text_stream` for token-by-token delivery.
- The blocking variant calls `client.messages.create()` directly and parses content blocks from the response.
- Message format translation is currently a no-op — Agora's internal format was designed to match Anthropic's. The translation layer exists so the internal format can evolve independently.
- Tool definitions are translated by renaming `parameters` to `input_schema` (Anthropic's expected key).
- Extended thinking is activated when `thinking_budget_tokens` is set in the agent's config `extra` dict. When enabled, the provider adds `thinking` and `betas` parameters to the API call and omits `temperature` (required by the Anthropic API).
- Token usage extracts `cache_read_input_tokens` and `cache_creation_input_tokens` via `getattr()` with fallback to zero, since these fields are only present on certain models.
- Health check performs a minimal `messages.create()` call with `max_tokens=10`.

### OllamaProvider

**File:** `ollama_provider.py`  
**Backend:** Ollama REST API (`/api/chat`, `/api/show`, `/api/tags`)  
**Default endpoint:** `http://localhost:11434`

Supports local LLM inference via Ollama. Handles both models with native tool calling and those requiring prompt-based fallback.

Key behaviors:

- **Threading model:** All HTTP I/O uses a synchronous `httpx.Client` running in background daemon threads, bridged to async via `threading.Queue`. This is a deliberate workaround — PySide6's QtAsyncio event loop is missing standard asyncio methods (`getaddrinfo`) and has an incomplete `Task` implementation that breaks `httpx.AsyncClient`. The pattern uses `asyncio.to_thread()` for simple calls and a dedicated thread with queue polling (`await asyncio.sleep(0.01)`) for streaming.
- **Tool support detection:** On `connect()`, the provider probes the model's template via `/api/show` and checks whether it contains `"tool_call"` or `"tools"`. This determines whether to use native tool calling or prompt-based fallback for the lifetime of the connection.
- **Prompt-based tool fallback:** When `supports_tools()` is `False`, tools are injected into the system prompt with JSON Schema descriptions and the model is instructed to respond with `{"tool_call": {"name": "...", "input": {...}}}`. The provider parses these from the response text using brace-balanced JSON extraction (not regex on the JSON itself — the parser tracks brace depth and string escaping).
- **Content block flattening:** Ollama only accepts plain string content. The message translator flattens Anthropic-style content block arrays (lists of `{"type": "text", "text": "..."}` dicts) into joined strings.
- **Streaming:** Reads NDJSON lines from the `/api/chat` streaming response. Each chunk's `message.content` field becomes a `TEXT_DELTA` event; `message.tool_calls` (when present) become `TOOL_CALL_END` events. Token counts come from the final chunk's `prompt_eval_count` and `eval_count` fields.
- The blocking `send_message_blocking()` is implemented by consuming the streaming generator.

### OpenAICompatibleProvider

**File:** `openai_compatible.py`  
**Backend:** Any OpenAI chat completions endpoint  
**Default API key env var:** `OPENAI_API_KEY`

Works with OpenAI, Google Gemini (OpenAI-compatible endpoint), Groq, Together.ai, vLLM, LM Studio, and any other service implementing the OpenAI chat completions format.

Key behaviors:

- Uses `httpx.AsyncClient` with the configured endpoint as base URL and Bearer token authentication. Unlike the Ollama provider, this uses native async HTTP — these APIs do not have the QtAsyncio subprocess issues since they are remote HTTP calls, not local stdio subprocesses.
- **SSE streaming:** Parses Server-Sent Events (`data: {json}`) from the `/chat/completions` endpoint. Handles the `[DONE]` sentinel. Tool calls are accumulated incrementally across multiple SSE chunks (the OpenAI format streams function name and arguments separately) and emitted as `TOOL_CALL_END` events after the stream completes.
- **Tool format:** Translates to OpenAI's `{"type": "function", "function": {...}}` format. All OpenAI-compatible endpoints are assumed to support function calling (`supports_tools()` always returns `True`).
- **Content block flattening:** Same as Ollama — flattens Anthropic-style content block arrays to plain strings. Image blocks are replaced with `[Image]` placeholder text (image support may vary by endpoint).
- **System prompt:** Prepended as a `{"role": "system", "content": "..."}` message, following the OpenAI convention.
- Token usage is extracted from the final SSE chunk's `usage` field if the provider includes it; falls back to a zeroed `TokenUsage` if not present.
- Health check hits the `/models` endpoint.

---

## Factory and Registration

`factory.py` provides the `create_provider()` function and the `register_provider()` extension point.

The factory maintains a module-level `_PROVIDERS` dict mapping type strings to classes. At import time, `_register_builtins()` populates it with the three built-in providers. Custom providers can be registered at runtime:

```python
from agora.providers import register_provider
from my_plugin import CustomProvider

register_provider("custom", CustomProvider)
```

`create_provider(config)` looks up `config.provider_type` in the registry and instantiates the class. Raises `ValueError` with a list of available types if the type is unknown.

---

## Agent YAML Configuration

Agents can configure their provider in two ways.

### Legacy format (Anthropic-only, backward compatible)

The top-level `model` and `max_tokens` fields are used with an implicit Anthropic provider:

```yaml
agent_id: agora-engineering-manager
name: Agora Engineering Manager
model: claude-opus-4-6
max_tokens: 16384
# ... no provider block
```

`AgentConfig.get_provider_config()` maps this to:

```python
ProviderConfig(
    provider_type="anthropic",
    model="claude-opus-4-6",
    max_tokens=16384,
    temperature=0.7,
)
```

### New format (any provider)

A `provider` block overrides the top-level fields:

```yaml
agent_id: local-coder
name: Local Coder
provider:
  type: ollama
  model: llama3.1:8b
  endpoint: http://localhost:11434
  max_tokens: 4096
  temperature: 0.5
# ... capabilities, system_prompt, etc.
```

Or for an OpenAI-compatible endpoint:

```yaml
agent_id: groq-agent
name: Groq Fast Agent
provider:
  type: openai_compatible
  model: llama-3.3-70b-versatile
  endpoint: https://api.groq.com/openai/v1
  api_key_env: GROQ_API_KEY
  max_tokens: 8192
  temperature: 0.7
```

The `extra` dict in the provider block passes provider-specific options. Currently the only recognized extra is `thinking_budget_tokens` for Anthropic extended thinking:

```yaml
provider:
  type: anthropic
  model: claude-opus-4-6
  extra:
    thinking_budget_tokens: 10000
```

When the provider block is present, `AgentConfig.get_provider_config()` maps it directly. The top-level `thinking_budget_tokens` field on `AgentConfig` is also merged into `extra` for both legacy and new-style configs.

---

## Runtime Integration

The `AgentRuntime.__init__()` resolves the provider through a three-tier priority:

1. **Explicit provider** — A pre-built `LLMProvider` instance passed directly (used by tests and advanced orchestration).
2. **Explicit Anthropic client** — A legacy `anthropic.Anthropic` client is wrapped in an `AnthropicProvider` with the client injected directly (backward compatibility for existing test fixtures).
3. **Auto-create from config** — `AgentConfig.get_provider_config()` builds a `ProviderConfig`, then `create_provider()` instantiates the appropriate class.

The provider is connected lazily — `_ensure_provider()` calls `connect()` on first API use, avoiding async operations in the constructor and supporting test fixtures that inject mock clients.

The Runtime converts its internal bus tools and MCP tools to `ToolDefinition` objects before passing them to the provider. Tool execution and the tool-use loop remain in the Runtime; the provider only translates and transmits.

---

## Adding a New Provider

1. Create a new file in `src/agora/providers/` (e.g., `bedrock_provider.py`).

2. Subclass `LLMProvider` and implement all abstract methods:

```python
from agora.providers.base import LLMProvider, ProviderConfig, StreamEvent

class BedrockProvider(LLMProvider):
    def __init__(self, config: ProviderConfig):
        super().__init__(config)
        # Initialize your client state

    async def connect(self) -> None: ...
    async def disconnect(self) -> None: ...
    async def send_message(self, messages, system_prompt, tools=None): ...
    async def send_message_blocking(self, messages, system_prompt, tools=None): ...
    async def health_check(self) -> bool: ...
    def supports_tools(self) -> bool: ...
    def supports_streaming(self) -> bool: ...
```

3. Register it in `factory.py`'s `_register_builtins()`, or register it dynamically:

```python
from agora.providers import register_provider
from agora.providers.bedrock_provider import BedrockProvider
register_provider("bedrock", BedrockProvider)
```

4. Add the new type string to the `ProviderConfigModel.type` field validation if desired (currently a plain `str`, not enum-constrained).

5. Export from `__init__.py`.

Key implementation notes:

- Your `send_message()` must yield `StreamEvent` objects in the documented order: text deltas, then tool calls, then message done.
- If your backend has QtAsyncio incompatibilities (local subprocess-based, uses methods missing from Qt's event loop), follow the Ollama pattern: use synchronous HTTP in background daemon threads with `threading.Queue` bridging.
- If your backend is a remote HTTP API, the OpenAI-compatible provider's `httpx.AsyncClient` pattern works well.
- Tool definitions arrive as `ToolDefinition` objects with a `parameters` field containing JSON Schema. Translate to your backend's native format.
- Content blocks in the message history may be Anthropic-style lists of dicts. Flatten to plain strings if your backend requires it.

---

## Threading and Async Patterns

The three providers use different async strategies, driven by practical constraints:

| Provider | HTTP Client | Async Strategy | Why |
|----------|------------|----------------|-----|
| Anthropic | `anthropic.Anthropic` (sync SDK) | Sync client, `stream()` context manager | Official SDK is sync; streaming works via generator protocol |
| Ollama | `httpx.Client` (sync) | Background daemon threads + `threading.Queue` | QtAsyncio's event loop breaks `httpx.AsyncClient` (missing `getaddrinfo`, incomplete `Task`) |
| OpenAI-compatible | `httpx.AsyncClient` (async) | Native async | Remote HTTP calls work fine under QtAsyncio |

The Ollama threading pattern deserves attention: streaming responses are read in a daemon thread that pushes `StreamEvent` objects onto a `threading.Queue`. The async generator polls the queue with `q.get_nowait()` and `await asyncio.sleep(0.01)` to keep the Qt event loop responsive. A `None` sentinel signals stream completion; exceptions are passed through the queue and re-raised in the async context.

---

## Test Coverage

Provider tests are in `tests/`:

| File | Coverage |
|------|----------|
| `test_provider_base.py` | Data model construction, ProviderConfig defaults |
| `test_provider_factory.py` | Registry, `create_provider()`, unknown type errors |
| `test_anthropic_provider.py` | Anthropic-specific streaming, tool translation, usage extraction |
| `test_ollama_provider.py` | Ollama message translation, tool probing, prompt-based fallback |
| `test_openai_compatible_provider.py` | SSE parsing, tool accumulation, message flattening |
| `test_provider_integration.py` | Cross-provider integration scenarios |

---

## Cleanup Flags
<!-- Accumulated by Session 4 for Session 16 -->

- `src/agora/core/runtime.py:20` — `import anthropic` at module level is a leftover from pre-provider-abstraction. The Runtime still references `anthropic.Anthropic` in its constructor signature for backward compatibility, but this direct SDK dependency should eventually be removed in favor of provider-only access.
- `src/agora/core/runtime.py` — The `AgentRuntime` docstring still says "Runs a single agent conversation against the Anthropic API" — should be updated to reflect provider-agnostic operation.
- `src/agora/core/runtime.py` — `AGENT_TOOLS` list (legacy Anthropic-format tool dicts) is kept for backward compatibility with tests. Once tests migrate to `ToolDefinition` objects, this can be removed alongside `BUS_SEND_TOOL` dict.
- `config/agents/agora-engineering-manager.yaml` — System prompt references "SQLite" in the technology stack section. Should say PostgreSQL per the migration.
- `config/agents/agora-engineering-manager.yaml` — System prompt references "FastAPI, WebSockets" and "HTML/CSS/JS (vanilla), WebSocket client" for the frontend — the actual GUI is PySide6/Qt6, not a web frontend.
- `config/agents/it-agent-dev-ops.yaml` — Agora section references "SQLite (aiosqlite)" and "data/agora.db" — should reflect PostgreSQL.
- `README.md` — Tech stack section lists "SQLite via aiosqlite" and does not mention the provider abstraction layer, Ollama, or OpenAI-compatible support. (Deferred to Session 15 per plan principle #6.)
- `thinking_budget_tokens` is now semantically vestigial on adaptive-only models (Opus 4.7+, Fable) — presence merely toggles `thinking: {type: adaptive}`; the integer is ignored (see `_apply_thinking_and_temperature()`). Rename to an explicit `thinking: adaptive | off` config key once the legacy enabled-mode models age out. Added 2026-06-10 alongside M3b.
