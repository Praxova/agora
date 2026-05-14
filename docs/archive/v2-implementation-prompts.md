# V2 Provider Interface — Implementation Prompts

**Status:** Implementation Guide
**Date:** 2026-02-12
**Reference:** docs/design/v2-provider-interface.md

Each prompt below is designed to be run in an independent session. They are
ordered sequentially — each builds on the output of the previous one. Every
prompt includes the context needed to work independently.

---

## Prompt 1 of 8: Provider Base Classes & Data Models

**Files created:** `src/agora/providers/__init__.py`, `src/agora/providers/base.py`
**Files modified:** None
**Context needed:** Design doc only

```
Read the design document at docs/design/v2-provider-interface.md — specifically
sections 1 (The Provider Protocol) and 5 (Provider Factory & Registry).

Create the provider abstraction package at src/agora/providers/ with:

1. src/agora/providers/__init__.py
   - Export all public classes from base.py

2. src/agora/providers/base.py containing:
   - StreamEventType (StrEnum): TEXT_DELTA, TOOL_CALL_START, TOOL_CALL_DELTA,
     TOOL_CALL_END, MESSAGE_DONE, ERROR
   - StreamEvent (dataclass): event_type, text, tool_name, tool_call_id,
     tool_input, usage, error
   - TokenUsage (dataclass): input_tokens, output_tokens, cache_read_tokens,
     cache_creation_tokens, total_tokens
   - ToolDefinition (dataclass): name, description, parameters (JSON Schema dict)
   - ToolResult (dataclass): tool_call_id, content, is_error
   - ProviderConfig (dataclass): provider_type, model, endpoint, api_key_env,
     max_tokens, temperature, extra dict
   - LLMProvider (ABC): abstract base class with methods:
     - connect() / disconnect() — async lifecycle
     - send_message() — async generator yielding StreamEvent
     - send_message_blocking() — returns (text, tool_events, usage)
     - health_check() — async bool
     - supports_tools() — bool
     - supports_streaming() — bool
     - provider_name / model_name — properties

Use dataclasses (not Pydantic) for the provider-layer types to keep this
package lightweight and dependency-free. The LLMProvider ABC should have
thorough docstrings explaining what implementations handle vs what the
Runtime handles (implementations do NOT manage history, tool execution,
system prompt assembly, or bus messaging).

Write tests in tests/test_provider_base.py covering:
- StreamEvent construction and field defaults
- ProviderConfig construction
- ToolDefinition construction
- That LLMProvider cannot be instantiated directly (is abstract)
- A minimal concrete subclass that implements all methods can be instantiated

Run the tests to verify everything passes.
```

---

## Prompt 2 of 8: Anthropic Provider

**Files created:** `src/agora/providers/anthropic_provider.py`
**Files modified:** None
**Context needed:** `src/agora/providers/base.py`, `src/agora/core/runtime.py` (read-only reference)

```
Read these files for context:
- src/agora/providers/base.py (the provider interface you'll implement)
- src/agora/core/runtime.py (the EXISTING Anthropic API integration to extract from)

Create src/agora/providers/anthropic_provider.py containing class
AnthropicProvider(LLMProvider) that wraps the Anthropic Messages API.

This is a REFACTOR of the Anthropic-specific logic currently embedded in
runtime.py — extract it into the provider interface. Specifically:

1. connect(): Initialize anthropic.Anthropic client. Read API key from
   the env var named in config.api_key_env (default "ANTHROPIC_API_KEY").

2. disconnect(): Release the client reference.

3. send_message(): Streaming implementation that:
   - Translates ToolDefinition list → Anthropic's tool format
     (name, description, input_schema)
   - Calls client.messages.stream() with model, max_tokens, system,
     messages, tools
   - Yields StreamEvent(TEXT_DELTA) for each text chunk
   - After stream completes, yields StreamEvent(TOOL_CALL_END) for each
     tool_use block in the final message
   - Yields StreamEvent(MESSAGE_DONE) with TokenUsage extracted from
     response.usage (including cache_read_input_tokens and
     cache_creation_input_tokens)

4. send_message_blocking(): Non-streaming implementation that:
   - Calls client.messages.create() (same params, no streaming)
   - Extracts text blocks and tool_use blocks from response.content
   - Returns (final_text, tool_call_events, token_usage)

5. health_check(): Minimal API call to verify connectivity.

6. supports_tools() → True, supports_streaming() → True

7. _translate_tools(): Convert list[ToolDefinition] → Anthropic format
8. _translate_messages(): Pass-through for now (Agora internal format
   matches Anthropic's format currently), but having this method means
   we can evolve the internal format later without breaking the provider.

IMPORTANT: This provider does NOT handle the tool-use loop (calling tools
and feeding results back). That stays in the Runtime. The provider just
reports what tool calls the model wants to make via StreamEvent.

Write tests in tests/test_anthropic_provider.py:
- Test _translate_tools converts ToolDefinition list correctly
- Test _translate_messages passes through correctly
- Mock the anthropic client to test send_message_blocking returns
  correct (text, tool_events, usage) tuple
- Mock the streaming API to test send_message yields correct
  StreamEvent sequence (TEXT_DELTA chunks, then TOOL_CALL_END if
  tools were called, then MESSAGE_DONE)
- Test connect() reads the right environment variable

Update src/agora/providers/__init__.py to export AnthropicProvider.

Run the tests to verify everything passes.
```

---

## Prompt 3 of 8: Ollama Provider

**Files created:** `src/agora/providers/ollama_provider.py`
**Files modified:** None
**Context needed:** `src/agora/providers/base.py`

```
Read src/agora/providers/base.py for the provider interface.

Create src/agora/providers/ollama_provider.py containing class
OllamaProvider(LLMProvider) for local models via Ollama's REST API.

Key design requirements:

1. Uses httpx.AsyncClient for all HTTP communication with Ollama's API
   at the configured endpoint (default http://localhost:11434).

2. connect(): Create AsyncClient with generous timeouts (120s read, 10s
   connect — local models can be slow on first inference). Probe the model
   for native tool calling support using /api/show endpoint.

3. disconnect(): Close the AsyncClient.

4. DUAL-PATH TOOL STRATEGY:
   a) Native tool calling: For models that support it (detected at connect
      time). Translate ToolDefinition → OpenAI-style function format that
      Ollama uses. Tool calls appear in message.tool_calls in the response.
   b) Prompt-based fallback: For models WITHOUT native tool support. Inject
      tool descriptions into the system prompt with instructions to respond
      using a specific JSON format:
      {"tool_call": {"name": "tool_name", "input": {...}}}
      Parse this from the response text after streaming completes.

5. send_message(): Streaming via POST /api/chat with stream=true.
   - Build messages in Ollama format (system message first, then conversation)
   - CRITICAL: Flatten Anthropic-style content blocks (list of dicts with
     type: text, type: tool_result) into plain text strings, since Ollama
     only accepts string content.
   - Parse NDJSON stream line by line
   - Yield TEXT_DELTA for content chunks
   - Yield TOOL_CALL_END for native tool calls
   - On done=true chunk, yield MESSAGE_DONE with TokenUsage from
     prompt_eval_count and eval_count fields
   - If using prompt-based fallback, parse tool calls from accumulated text

6. send_message_blocking(): Collect streaming events into final result.

7. health_check(): GET /api/tags, check for 200 status.

8. supports_tools(): Return the result of the connect-time probe.
   supports_streaming(): Always True.

9. _check_tool_support(): POST /api/show to inspect model template for
   tool_call/tools keywords. This is a heuristic — not all models
   advertise cleanly, so default to False if uncertain.

10. _parse_prompt_tool_calls(): Regex-based parser for the JSON tool_call
    format from prompt-based fallback responses.

Write tests in tests/test_ollama_provider.py:
- Test _translate_tools_native produces correct OpenAI-style format
- Test _inject_tools_in_prompt adds tool descriptions to system prompt
- Test _translate_messages flattens Anthropic content blocks to strings
- Test _parse_prompt_tool_calls extracts tool calls from text
- Mock httpx to test streaming response parsing (NDJSON lines)
- Mock httpx to test native tool call response parsing
- Test connect probes for tool support
- Test health_check with mock 200 and mock failure

Update src/agora/providers/__init__.py to export OllamaProvider.

Run the tests to verify everything passes.
```

---

## Prompt 4 of 8: OpenAI-Compatible Provider

**Files created:** `src/agora/providers/openai_compatible.py`
**Files modified:** None
**Context needed:** `src/agora/providers/base.py`

```
Read src/agora/providers/base.py for the provider interface.

Create src/agora/providers/openai_compatible.py containing class
OpenAICompatibleProvider(LLMProvider) for any API that speaks the OpenAI
chat completions format. This covers: Google Gemini (via its OpenAI-
compatible endpoint), Groq, Together.ai, vLLM, LM Studio, and OpenAI itself.

Key design requirements:

1. Uses httpx.AsyncClient with Bearer token auth from the configured
   api_key_env environment variable.

2. connect(): Create AsyncClient with base_url from config.endpoint,
   Authorization header, and generous timeouts.

3. disconnect(): Close the AsyncClient.

4. send_message(): Streaming via POST /chat/completions with stream=true.
   - Translate messages to OpenAI format (system message first, then
     conversation). Flatten Anthropic-style content blocks to plain strings.
   - Translate ToolDefinition → OpenAI function calling format:
     {"type": "function", "function": {"name", "description", "parameters"}}
   - Parse SSE stream (lines starting with "data: ")
   - Handle "[DONE]" sentinel
   - Yield TEXT_DELTA for delta.content
   - ACCUMULATE tool calls across chunks (OpenAI streams tool calls
     incrementally: first chunk has id+name, subsequent chunks append
     to arguments string). Use a dict keyed by tool call index.
   - After stream ends, emit accumulated TOOL_CALL_END events with
     parsed JSON arguments
   - Yield MESSAGE_DONE with TokenUsage from the usage field in the
     final chunk (prompt_tokens, completion_tokens, total_tokens)

5. send_message_blocking(): Collect streaming events into final result.

6. health_check(): GET /models, check for 200 status.

7. supports_tools() → True, supports_streaming() → True.

8. Handle edge cases:
   - Some providers don't include usage in streaming responses — make
     TokenUsage fields default to 0
   - Tool call arguments may not be valid JSON (malformed from some
     providers) — catch JSONDecodeError and return raw string in a
     {"raw": "..."} dict
   - Empty delta chunks (heartbeats) — skip gracefully

Write tests in tests/test_openai_compatible_provider.py:
- Test _translate_tools produces correct OpenAI function format
- Test _translate_messages flattens content blocks correctly
- Test _translate_messages includes system prompt as first message
- Mock httpx to test SSE stream parsing with text deltas
- Mock httpx to test incremental tool call accumulation across chunks
- Test malformed tool call arguments fallback to raw string
- Test health_check with mock success and failure

Update src/agora/providers/__init__.py to export OpenAICompatibleProvider.

Run the tests to verify everything passes.
```

---

## Prompt 5 of 8: Provider Factory & AgentConfig Changes

**Files created:** `src/agora/providers/factory.py`
**Files modified:** `src/agora/core/models.py`, `src/agora/providers/__init__.py`
**Context needed:** `src/agora/providers/base.py`, `src/agora/core/models.py`

```
Read these files for context:
- src/agora/providers/base.py (ProviderConfig dataclass)
- src/agora/core/models.py (current AgentConfig)

This prompt implements the factory that creates providers from config,
and updates AgentConfig to support the new provider block in YAML files.

PART A — Provider Factory:

Create src/agora/providers/factory.py containing:
- _PROVIDERS: module-level dict mapping provider type strings to classes
- register_provider(name, cls): Register a provider class
- create_provider(config: ProviderConfig) -> LLMProvider: Look up the class
  by config.provider_type and instantiate it. Raise ValueError with
  available types listed if the type is unknown.
- _register_builtins(): Import and register AnthropicProvider, OllamaProvider,
  OpenAICompatibleProvider. Call this at module load time.

PART B — AgentConfig Updates:

Modify src/agora/core/models.py:
- Add ProviderConfigModel (Pydantic BaseModel) with fields:
  type (str, default "anthropic"), model (str, default "claude-sonnet-4-5-20250929"),
  endpoint (str, default ""), api_key_env (str, default ""),
  max_tokens (int, default 4096), temperature (float, default 0.7),
  extra (dict, default_factory=dict)
- Add to AgentConfig: provider: ProviderConfigModel | None = None
- Add method AgentConfig.get_provider_config() -> ProviderConfig that:
  - If self.provider is set, build ProviderConfig from it
  - If self.provider is None (legacy), build ProviderConfig with
    provider_type="anthropic", model=self.model, max_tokens=self.max_tokens
  This ensures ALL existing agent YAML files continue to work unchanged.

PART C — Update __init__.py:

Update src/agora/providers/__init__.py to export:
- All base classes (LLMProvider, ProviderConfig, StreamEvent, etc.)
- All provider classes
- create_provider, register_provider from factory

PART D — Tests:

Write tests in tests/test_provider_factory.py:
- create_provider("anthropic", ...) returns AnthropicProvider
- create_provider("ollama", ...) returns OllamaProvider
- create_provider("openai_compatible", ...) returns OpenAICompatibleProvider
- create_provider("unknown", ...) raises ValueError with available types
- register_provider adds custom provider that can be instantiated
- AgentConfig without provider field → get_provider_config() returns
  Anthropic ProviderConfig with model from legacy field
- AgentConfig with provider field → get_provider_config() returns
  ProviderConfig matching the provider block
- AgentConfig loaded from YAML with no provider block (backward compat)
- AgentConfig loaded from YAML with an Ollama provider block

Write a sample YAML test fixture at tests/fixtures/agents/test-ollama-agent.yaml:
  agent_id: test-ollama
  name: Test Ollama Agent
  description: Test agent using local Ollama
  capabilities: ["testing"]
  system_prompt: "You are a test agent."
  provider:
    type: ollama
    model: llama3.1:8b
    endpoint: http://localhost:11434
    temperature: 0.2

Run all tests to verify nothing is broken.
```

---

## Prompt 6 of 8: Runtime Refactor to Use Providers

**Files modified:** `src/agora/core/runtime.py`
**Context needed:** `src/agora/core/runtime.py`, `src/agora/providers/base.py`,
`src/agora/providers/factory.py`, `src/agora/core/models.py`

```
Read these files for context:
- src/agora/core/runtime.py (the file being refactored)
- src/agora/providers/base.py (LLMProvider, StreamEvent, ToolDefinition)
- src/agora/providers/factory.py (create_provider)
- src/agora/core/models.py (AgentConfig.get_provider_config)

Refactor AgentRuntime to use the LLMProvider abstraction instead of
directly calling the Anthropic API. This is the critical integration point.

CHANGES TO __init__:
- Add parameter: provider: LLMProvider | None = None
- Keep parameter: client: anthropic.Anthropic | None = None (deprecated,
  backward compat)
- If provider is given, use it directly
- If provider is None and client is given, wrap the legacy client in an
  AnthropicProvider for backward compatibility
- If neither is given, use create_provider(agent_config.get_provider_config())
  to auto-create from the agent's config
- Store as self.provider (replacing self.client)

CHANGES TO _get_all_tools:
- Convert the existing AGENT_TOOLS list (dict format) and MCP tools into
  ToolDefinition objects that the provider can translate
- Return list[ToolDefinition] instead of list[dict]
- Keep the internal BUS_SEND_TOOL dict for backward compat but also
  create a ToolDefinition version

CHANGES TO send_message (blocking):
- Replace self.client.messages.create() with
  self.provider.send_message_blocking()
- The provider returns (text, tool_call_events, usage)
- Convert tool_call StreamEvents back into the format that _run_tools
  expects (tool_call objects with .name, .id, .input attributes or
  equivalent)
- The tool-use loop stays in Runtime — call provider again for each
  round, feeding tool results back via messages
- Handle providers that don't support tools: if not
  self.provider.supports_tools(), exclude tools from the call

CHANGES TO send_message_streaming:
- Replace self.client.messages.stream() with async iteration over
  self.provider.send_message()
- Yield text from TEXT_DELTA events
- Collect TOOL_CALL_END events, then run tools and loop
- The overall structure (tool-use loop with max rounds) stays the same
- Handle MESSAGE_DONE event for usage logging

CHANGES TO _log_usage:
- Accept TokenUsage object from the provider instead of reading from
  an Anthropic response object directly

KEEP UNCHANGED:
- assemble_system_prompt() — no changes needed
- load_history() / save_turn() / clear_history() — no changes needed
- execute_tool() / _tool_send_bus_message() — no changes needed
- _run_tools() — minimal changes to accept StreamEvent tool calls
- on_tool_call callback — still fires for every tool call
- on_bus_send / on_supervision_check — unchanged

BACKWARD COMPATIBILITY:
- All existing tests that pass `client=mock_anthropic_client` must still
  work (the legacy client gets wrapped in an AnthropicProvider)
- The Orchestrator's interface to Runtime is unchanged
- The GUI's interface to Runtime is unchanged

Write/update tests in tests/test_runtime_provider.py:
- Test that Runtime auto-creates provider from AgentConfig
- Test that Runtime wraps legacy client parameter
- Test that Runtime accepts explicit provider parameter
- Test send_message_streaming with a mock provider that yields
  TEXT_DELTA events
- Test send_message_streaming with a mock provider that yields
  TOOL_CALL_END then TEXT_DELTA (tool-use loop)
- Test send_message_blocking with a mock provider

Run the FULL test suite (pytest) to verify no existing tests break.
This is critical — the refactor must be backward compatible.
```

---

## Prompt 7 of 8: Integration Tests & Provider Validation

**Files created:** `tests/test_provider_integration.py`, `tests/conftest.py` updates
**Files modified:** None
**Context needed:** `src/agora/providers/`, `src/agora/core/runtime.py`,
`src/agora/core/models.py`

```
Read the src/agora/providers/ package and src/agora/core/runtime.py for context.

Create comprehensive integration tests that verify the full provider
abstraction works end-to-end. These tests use mock providers — they do
NOT require live API access.

1. tests/test_provider_integration.py:

   a) MockProvider class: A concrete LLMProvider that returns canned
      responses. Configurable to:
      - Return a simple text response
      - Return a text response with tool calls
      - Return an error
      - Track how many times send_message was called (for tool-use loop testing)

   b) Test: agent_with_mock_provider_sends_message
      - Create AgentRuntime with MockProvider
      - Send a message, verify the response text comes through
      - Verify conversation history is saved to DB

   c) Test: agent_with_mock_provider_handles_tool_calls
      - Configure MockProvider to return a tool call on first round,
        then a text response on second round
      - Verify the tool-use loop executes correctly
      - Verify the on_tool_call callback fires

   d) Test: agent_with_mock_provider_sends_bus_message
      - Configure MockProvider to call send_bus_message tool
      - Verify the bus message is published
      - Verify the on_bus_send callback fires for sync delivery

   e) Test: mixed_provider_bus_communication
      - Create two agents: one with AnthropicProvider (mocked), one with
        MockProvider (simulating Ollama)
      - Agent A sends a bus message to Agent B
      - Verify the message traverses the bus correctly
      - Verify both agents can respond regardless of provider

   f) Test: provider_that_doesnt_support_tools
      - Create MockProvider with supports_tools() → False
      - Verify Runtime still works (sends messages without tools)

   g) Test: provider_health_check_integration
      - Test healthy provider → agent status shows active
      - Test unhealthy provider → appropriate error handling

   h) Test: streaming_event_sequence
      - Verify MockProvider's send_message yields events in correct order:
        TEXT_DELTA* → TOOL_CALL_END* → MESSAGE_DONE

2. Update tests/conftest.py:
   - Add MockProvider as a reusable fixture
   - Add fixture for creating an agent with a mock provider
   - Add fixture for creating two agents with different providers

Run the full test suite to verify everything passes together.
```

---

## Prompt 8 of 8: GUI Provider Status & Indicators

**Files modified:** `src/agora/gui/widgets/chat_widget.py`, `src/agora/gui/main_window.py`
**Context needed:** `src/agora/gui/widgets/chat_widget.py`, `src/agora/gui/main_window.py`,
`src/agora/providers/base.py`

```
Read these files for context:
- src/agora/gui/widgets/chat_widget.py (the chat interface)
- src/agora/gui/main_window.py (the main application window)
- src/agora/providers/base.py (LLMProvider, ProviderConfig)

Add visual indicators in the GUI so the user can see which provider
backs each agent and its health status.

CHANGES TO chat_widget.py:

1. Add a provider status indicator in the chat header area (near the
   agent name). Display:
   - Provider type icon/label: "Claude", "Ollama", "Gemini", etc.
   - Model name: e.g., "claude-sonnet-4-5-20250929", "llama3.1:8b"
   - Connection status dot: green (healthy), yellow (connecting),
     red (error/unreachable)

2. When a chat is opened for an agent, check the provider's health
   asynchronously. Update the status dot based on the result.

3. If the provider health check fails, show a non-blocking warning
   banner at the top of the chat: "Provider unreachable — messages
   may fail" with a retry button.

4. During streaming, if the provider is Ollama and the model is cold-
   loading, show a "Model loading..." indicator instead of the typing
   indicator.

CHANGES TO main_window.py:

1. In the agent list sidebar, add a small provider type badge next to
   each agent name. Use short labels:
   - "Claude" for anthropic
   - "Local" for ollama
   - "Gemini" / "Groq" / "OAI" for openai_compatible (parse from
     endpoint or model name)

2. Add a provider health summary to the status bar: e.g.,
   "3 agents online, 1 unreachable"

IMPLEMENTATION NOTES:
- Use QTimer for periodic health checks (every 60 seconds)
- Health checks run in the background via asyncio.ensure_future()
- Status updates use Qt signals to safely update the UI from async code
- Keep the visual design minimal and consistent with existing UI style
- Provider info comes from agent_config.get_provider_config()

Do NOT write tests for GUI components (Qt testing is complex and
better validated manually). Instead, add logging at key points so
provider status changes are visible in the debug log.

Run the application to verify the indicators display correctly for
existing Anthropic-backed agents. Verify that the "Local" badge
would display correctly by temporarily modifying an agent YAML to
use provider.type: ollama (then revert).
```

---

## Execution Order & Dependencies

```
Prompt 1 ──► Prompt 2 ──► Prompt 5 ──► Prompt 6 ──► Prompt 7
   │              │                         ▲
   │              │                         │
   ├──► Prompt 3 ─┘         Prompt 5 ───────┘
   │                            ▲
   └──► Prompt 4 ───────────────┘

Prompt 8 can run after Prompt 6 (needs runtime refactor complete)
```

- **Prompts 1-4** can be worked in parallel after Prompt 1 completes
  (2, 3, 4 all depend only on the base classes from Prompt 1)
- **Prompt 5** depends on Prompts 1, and reads models.py
- **Prompt 6** depends on Prompts 1-5 (needs all providers and factory)
- **Prompt 7** depends on Prompt 6 (integration tests need the refactored runtime)
- **Prompt 8** depends on Prompt 6 (GUI needs providers in the runtime)

## Session Context Optimization

Each prompt is grouped to keep related code in context:

| Prompt | Primary Context | Why Grouped |
|--------|----------------|-------------|
| 1 | New files only | Foundation — no existing code needed |
| 2 | base.py + runtime.py | Extracting Anthropic logic from runtime |
| 3 | base.py only | Standalone Ollama implementation |
| 4 | base.py only | Standalone OpenAI implementation |
| 5 | base.py + models.py | Factory wiring + config changes |
| 6 | runtime.py + providers/ | The integration refactor |
| 7 | runtime.py + providers/ | Verifying the integration |
| 8 | GUI files + base.py | UI layer changes |
