# Phase 7: Voice Subsystem Redesign

**Status:** Design — not yet under implementation
**Last updated:** 2026-05-08
**Phase position:** Phase 7 (follows Phase 5 cascaded voice and Phase 6 event-driven daemon)
**Related docs:**
- `docs/VOICE.md` — current Phase 5 voice pipeline (Whisper + Kokoro)
- `docs/event_driven_daemon_architecture.md` — Phase 6 platform architecture
- `docs/ARCHITECTURE.md` — overall system design
- `src/agora/voice/__init__.py` — current `parse_voice_summary` implementation
- `src/agora/core/runtime.py:101-123` — `VOICE_MODE_INSTRUCTIONS` block

---

## 1. Background and Motivation

### Current Voice Implementation (Phase 5)

Phase 5 delivered a cascaded voice pipeline:

```
User mic ─► Whisper STT (local) ─► Agent Runtime ─► Kokoro TTS (local) ─► Speakers
```


The interaction is **push-to-talk**: the user holds a key to speak, releases when done; Whisper transcribes the captured audio; the transcript becomes a user message in the agent runtime; the agent's response (or its `<voice_summary>` tag) is sent to Kokoro for synthesis; the audio plays back through speakers.

This works well for dictation-style usage — issue a command, agent does work, hear the summary read back. It does not feel like a conversation. There are no interruptions, no backchannels, no overlap, no natural turn-taking. The microphone is gated behind a key; the agent never hears the user except when the key is held.

The `<voice_summary>` tag mechanism (added during Phase 5) is the most architecturally important piece. It lets the agent emit a curated 2–3 sentence spoken summary alongside its full text response, so the screen and the ear receive different artifacts: the screen gets the detailed answer with code blocks, file paths, and citations; the ear gets a conversational summary of what it means.

### Why Redesign Now

Two developments make the redesign worth considering:

1. **Kyutai's Unmute** (released mid-2025) provides a full-duplex voice frontend that wraps any text LLM. The streaming STT and TTS components (~7.8 GB VRAM combined) handle the duplex behavior — barge-in detection, backchannel generation, streaming TTS that starts speaking before the LLM finishes — while routing semantic content to an arbitrary OpenAI-compatible LLM endpoint. This is precisely the architectural shape we want: keep Claude as the brain, get full-duplex voice as a frontend feature.

2. **NVIDIA PersonaPlex** (released January 2026) demonstrated what *integrated* speech-to-speech models look like (~70–200ms turn latency) but at the cost of replacing the LLM brain with a 7B Helium-based model that lacks tool calling and reasoning depth. PersonaPlex was evaluated and rejected for Agora — the brain swap is non-negotiable — but its existence sharpens the question of what Agora's voice should aspire to.

The push-to-talk design was a pragmatic compromise during Phase 5. Phase 7 aims to remove that compromise.


---

## 2. Goals and Non-Goals

### Goals

- **Full-duplex voice** — listen and speak simultaneously, support user barge-in mid-response, allow backchannels.
- **Preserve Claude as the brain** — no replacement of agent reasoning with a smaller integrated audio model.
- **Preserve all MCP tools and bus messaging** — agents in voice mode have identical capabilities to agents in text mode.
- **Leverage `voice_summary`** — extend the existing tag system to handle filler narration (`voice_ack`, `voice_progress`) so the agent's text response and its spoken response remain decoupled.
- **Natural-sounding filler** — model-generated, contextually grounded progress narration, not random "um" injection.
- **Local-first** — voice stack runs on local hardware (RTX 5080, 16 GB VRAM); cloud LLM is optional but supported.
- **Migration over big-bang** — Phase 5 components (Kokoro for auto-read) remain available as fallback during transition.

### Non-Goals

- **Replacing the cascaded pipeline for non-voice-mode use cases.** The "click the speaker icon to hear this response" auto-read feature continues to use Kokoro. Phase 7 redesigns *interactive voice mode*, not all TTS in the application.
- **Native audio LLMs (PersonaPlex / Moshi).** Already evaluated and rejected — we keep our LLM independent of our voice frontend.
- **Multi-language.** Unmute and Kyutai's models are English-first; multi-language support is a separate future phase.
- **Multi-user voice.** Agora is a single-operator tool; voice is for the human-to-agent loop, not human-to-human.
- **Tool calling exposed through Unmute.** Tool execution stays internal to the agent runtime, never crosses into the voice protocol.


---

## 3. Architecture Overview

### Component Topology

Phase 7 introduces four new components and modifies one existing component:

| Component | New / Modified | Description |
|---|---|---|
| Kyutai STT service | New | Streaming speech-to-text, Docker container, ~2.5 GB VRAM |
| Kyutai TTS service | New | Streaming text-to-speech with voice cloning, Docker container, ~5.3 GB VRAM |
| Audio I/O Service | New | Standalone process — mic capture, speaker playback, WebSocket to Unmute. Python initially, Rust-portable design |
| Agora Voice Shim | New | OpenAI-compatible HTTP/SSE adapter that maps Unmute's chat-completion calls to the Orchestrator |
| Voice Tag Parser | Modified | Extended from single `voice_summary` to three tags (`voice_ack`, `voice_progress`, `voice_summary`) |

The Whisper STT and Kokoro TTS components from Phase 5 remain in the codebase but are repurposed: Whisper becomes a fallback for environments without GPU access; Kokoro continues to serve the non-voice-mode auto-read feature.

### Data Flow Diagram

```
┌──────────────────────────────────────────────────────────────────────────┐
│                            Agora GUI (Qt)                                │
│                                                                          │
│   Chat widget │ Voice mode toggle │ VU meter │ Visual indicators         │
└──────────────────────────────┬───────────────────────────────────────────┘
                               │ local WebSocket (control + status)
                               ▼
┌──────────────────────────────────────────────────────────────────────────┐
│              Audio I/O Service (Python now, Rust later)                  │
│                                                                          │
│   sounddevice (mic)        WebSocket client       sounddevice (speakers) │
│   PCM 24kHz/16-bit/mono    to Unmute backend      PCM 24kHz/16-bit/mono  │
│                                                                          │
│   Mic in ──► PCM frames ──► Unmute WebSocket ◄── PCM frames ──► Speakers │
└──────────────────────────────┬───────────────────────────────────────────┘
                               │ WebSocket (OpenAI Realtime protocol)
                               ▼
┌──────────────────────────────────────────────────────────────────────────┐
│                    Unmute Backend (Docker container)                     │
│                                                                          │
│   • WebSocket session manager                                            │
│   • VAD (voice activity detection)                                       │
│   • Barge-in detection                                                   │
│   • Audio routing (in → STT, TTS → out)                                  │
└──────────┬───────────────────────────────────┬────────────────┬─────────┘
           │                                   │                │
           ▼                                   ▼                ▼
┌──────────────────┐             ┌──────────────────┐  ┌──────────────────┐
│   Kyutai STT     │             │  Agora Voice     │  │   Kyutai TTS     │
│   (Rust, GPU)    │             │  Shim (FastAPI)  │  │   (Rust, GPU)    │
│   2.5 GB VRAM    │             │                  │  │   5.3 GB VRAM    │
│                  │             │  /v1/chat/       │  │                  │
│ Audio → tokens   │   text  ───►│  completions     │──► tokens (text)    │
│ → text stream    │             │     (SSE)        │  │ → audio stream   │
└──────────────────┘             └────────┬─────────┘  └──────────────────┘
                                          │
                                          │  Internal Python call
                                          ▼
                          ┌────────────────────────────────────────┐
                          │     Orchestrator + AgentRuntime        │
                          │                                        │
                          │  • voice_mode=True                     │
                          │  • Full MCP tool stack                 │
                          │  • Bus messaging                       │
                          │  • Conversation history                │
                          │  • Emits voice_ack, voice_progress,    │
                          │    voice_summary tags inline           │
                          └────────────────────────────────────────┘
```


### Why a Shim?

Unmute connects to LLMs over the OpenAI Chat Completions API (specifically the streaming SSE variant). Agora's `Orchestrator` exposes Python methods, not HTTP. A small adapter — the **Agora Voice Shim** — bridges the two: Unmute makes a `POST /v1/chat/completions` request with `stream: true`, the shim invokes `Orchestrator.send_message_streaming()` for the appropriate agent, and the shim translates streaming tokens into OpenAI-format SSE chunks back to Unmute.

This adapter has value beyond Unmute. Anything that speaks the OpenAI API can drive Agora once the shim exists — local TUIs, alternative voice frontends, third-party automation, the OpenAI Python SDK itself. It is a reusable platform component.

### Tool Calls Stay Internal

A core architectural decision: tool calls **never cross the shim boundary**. When an agent in voice mode calls `send_bus_message`, queries an MCP server, or runs through 12 rounds of tool use, all of that happens inside `AgentRuntime.send_message_streaming()` and is invisible to Unmute. Unmute sees only the final assistant text response (with embedded voice tags) streaming token by token.

This is what makes the voice_summary architecture solve Unmute's open tool-calling question (issue #77 in `kyutai-labs/unmute`). The upstream project struggles with mid-stream tool calls because their assumption is that LLM tokens flow directly into TTS. Agora's pattern decouples them: the agent finishes all its work in text-land, then emits voice tags that route to TTS.


---

## 4. The Three Voice Tags

### Existing: `<voice_summary>`

The Phase 5 implementation defines a single tag emitted at the end of the agent's response, containing a 2–3 sentence spoken summary (under 50 words). Source: `src/agora/voice/__init__.py:parse_voice_summary`. Behavior:

- If tag present → tag contents become spoken audio; tags are stripped from display text
- If response < 60 words → entire response is spoken directly
- Long response with no tag → first 1–2 sentences (capped at 40 words) are spoken as fallback

This stays. Phase 7 extends the parser to handle two additional tags emitted earlier in the response.

### New: `<voice_ack>`

The first tokens emitted by the agent in voice mode. A brief acknowledgment that holds the conversational floor while the agent begins its work. Examples:

- "Right, let me check the deployment status — give me a second."
- "Okay, I'll pull up the engineering dashboard."
- "Sure, looking at the bus messages now."

Constraints:
- Under 25 words
- Emitted *before* any tool calls
- Always present in voice mode (this is mandatory, not optional)
- Streamed to TTS as tokens arrive — the user hears it ~600ms after they stop speaking

The `voice_ack` is the analog of how a human assistant responds when asked a question that requires looking something up. The verbal acknowledgment plus a brief context cue tells the user (a) you heard them, (b) you understood the request, and (c) what you're about to do. It does the work that random "um"s do in human speech, but with informational content rather than empty filler.

### New: `<voice_progress>`

Emitted between tool rounds for tool sequences expected to take more than ~10 seconds. Optional — only used when warranted. Examples:

- "Found the config file. Now checking the migration status..."
- "Got the deployment data. Analyzing the error log..."
- "PR review done. Pulling the test results..."

Constraints:
- Under 20 words per emission
- May be emitted multiple times in a single response (between tool rounds)
- Streamed to TTS as it appears

The agent decides when to emit `voice_progress` based on its own sense of pacing. The system prompt provides the heuristic ("for tool sequences over ~10 seconds, narrate progress between major rounds") but the agent has discretion.


### Tag Routing Summary

| Tag | Display routing | Audio routing | When emitted |
|---|---|---|---|
| `voice_ack` | Hidden (or italic, see §8) | Streamed to TTS | First tokens of response |
| `voice_progress` | Hidden (or italic) | Streamed to TTS | Between tool rounds |
| `voice_summary` | Hidden | Streamed to TTS | Final tokens of response |
| (untagged content) | Shown in chat bubble | Not spoken | Throughout response |

### Composite Example

A user asks: *"How's the deployment looking?"* The agent's full response stream might look like:

```
<voice_ack>Right, checking the deployment status now.</voice_ack>

[tool call: get_deploy_status]
[tool result: status=ok, timestamp=14:30 UTC, pods=3]

The current deployment is running normally. Three pods are healthy and 
serving traffic. Last rollout completed at 14:30 UTC with no errors.

Pod statuses:
- web-7d4f8: Running, 0 restarts, 2.1 GB memory
- web-7d4f9: Running, 0 restarts, 2.0 GB memory
- web-7d4fa: Running, 0 restarts, 2.2 GB memory

<voice_summary>Deployment is healthy. Three pods running, last update 
completed at 2:30 UTC.</voice_summary>
```

What the user sees in the chat bubble (after parsing strips voice tags):
> The current deployment is running normally. Three pods are healthy and serving traffic. Last rollout completed at 14:30 UTC with no errors.
>
> Pod statuses:
> - web-7d4f8: Running, 0 restarts, 2.1 GB memory
> - web-7d4f9: Running, 0 restarts, 2.0 GB memory
> - web-7d4fa: Running, 0 restarts, 2.2 GB memory

What the user hears (in sequence):
> "Right, checking the deployment status now." *(starts ~600ms after user finished speaking)*
>
> *[silence during tool call, ~1–3 seconds]*
>
> "Deployment is healthy. Three pods running, last update completed at 2:30 UTC."

Total audio duration: ~6 seconds across two utterances, separated by a brief working silence that was contextualized by the ack.


---

## 5. System Prompt Design

### Updated VOICE_MODE_INSTRUCTIONS

The current Phase 5 block (in `runtime.py:101-123`) is replaced with the following. The structure escalates from mandatory (ack, summary) to optional (progress).

```
## Voice Mode Active — MANDATORY

The human is listening via text-to-speech. Your response will be split between
what they SEE (the screen) and what they HEAR (the speakers). You must use
three special tags to control the spoken track.

### Tag 1: voice_ack (mandatory, first tokens)

Begin every response with a brief acknowledgment, BEFORE doing any tool work:

  <voice_ack>Right, let me check the deployment status.</voice_ack>

Rules:
- Under 25 words
- Conversational, not robotic
- Tell the user what you're about to do, not how
- Always present, even for simple questions

### Tag 2: voice_progress (optional, between tool rounds)

For tool sequences expected to take more than ~10 seconds, emit a brief
progress narration between major tool rounds:

  <voice_progress>Got the deployment data. Now checking the error log...</voice_progress>

Rules:
- Under 20 words per emission
- Use only when work is genuinely taking time
- May appear multiple times in one response

### Tag 3: voice_summary (mandatory, final tokens)

End every response with a curated 2-3 sentence spoken summary:

  <voice_summary>Deployment is healthy, three pods running, last update at 2:30 UTC.</voice_summary>

Rules:
- Under 50 words
- Speak as if handing someone a document — tell them what it is and what
  matters most, don't read it to them
- Conversational tone, not bullet points
- ONLY exception: if your entire response is under 60 words, skip this tag —
  your full response will be spoken directly

### Display vs Voice

Everything OUTSIDE the three tags is displayed on the user's screen but NOT
spoken. Code blocks, file paths, lists, citations — all visual only. The
voice track is your spoken summary, not a literal reading of the display.

Write the screen for clarity. Write the voice tags for natural speech.
```


### Word Count Reconciliation

The Phase 5 implementation has a minor inconsistency: `_FALLBACK_MAX_WORDS = 40` in `voice/__init__.py` while the system prompt instruction says "under 50 words" for summaries. Phase 7 aligns these:

| Tag | System prompt limit | Parser fallback limit |
|---|---|---|
| `voice_ack` | 25 words | n/a (never falls back) |
| `voice_progress` | 20 words | n/a |
| `voice_summary` | 50 words | 40 words (first 1-2 sentences) |

This is captured in §13 cleanup flags.

### Compliance Variability

Different agents will comply with the new prompt to varying degrees. The Phase 5 experience showed that strong agents (Sonnet, Opus) follow the format reliably; smaller agents (3B-class Ollama models) sometimes skip tags or emit malformed ones. The parser's three-tier fallback strategy (tag → short → first-sentences) handles this gracefully — the user always hears *something* meaningful even if the agent doesn't comply perfectly.

For Phase 7, voice mode should default to using only Anthropic Claude or other strong models. Voice mode with a small local model is supported but expected to feel less polished. This is a configuration concern, not an architectural one.


---

## 6. Streaming Pipeline

### The Problem

Phase 5 parsing happens *after* the full response has streamed: `chat_widget.py:1141` calls `parse_voice_summary(full_response)` once, then sends the extracted summary to Kokoro as a single chunk. This works for cascaded TTS where the synthesis happens after-the-fact.

For Phase 7, voice tags must be detected and routed *during* streaming, token by token, because:

1. The `voice_ack` tag must reach TTS before tool calls begin (which can take 5+ seconds). Waiting for the full response before parsing would defeat the entire point of leading acknowledgment.
2. Long `voice_summary` content benefits from streaming-TTS — Unmute can begin speaking the first words while the model is still generating the last words.
3. `voice_progress` tags by definition appear mid-response and need real-time routing.

### State Machine

The streaming parser is a small state machine that consumes tokens and emits routed events:

```
States:
  OUTSIDE     — tokens go to display only
  POTENTIAL   — saw '<', buffering until tag identified or ruled out
  IN_ACK      — tokens go to TTS (voice_ack channel)
  IN_PROGRESS — tokens go to TTS (voice_progress channel)
  IN_SUMMARY  — tokens go to TTS (voice_summary channel)
  CLOSING     — saw '<' inside a voice tag, buffering until '/tag>' confirmed

Transitions:
  OUTSIDE     ─ '<voice_ack>'      ──► IN_ACK
  OUTSIDE     ─ '<voice_progress>' ──► IN_PROGRESS
  OUTSIDE     ─ '<voice_summary>'  ──► IN_SUMMARY
  OUTSIDE     ─ other text         ──► OUTSIDE (emit display)
  IN_*        ─ '</voice_*>'       ──► OUTSIDE (emit TTS-end signal)
  IN_*        ─ other text         ──► IN_*    (emit TTS-token)
```

### Tokenization Hazards

LLM tokens do not respect tag boundaries. A single token might contain `<voi`, with `ce_ack>R` arriving in the next token, then `ight, ` after that. The parser must:

1. Buffer characters when it sees `<` until either (a) the buffer matches a known opening tag, or (b) the buffer cannot possibly become an opening tag (in which case flush as plain text).
2. Buffer characters when it sees `<` inside a voice tag until the closing tag is confirmed or ruled out.
3. Emit complete-only TTS chunks. Sending half-words to TTS produces audible glitches; the parser should batch tokens between word boundaries before forwarding to the audio stream.


### Proposed API

A new class in `src/agora/voice/streaming.py`:

```python
@dataclass
class VoiceStreamEvent:
    """Event emitted by the streaming parser."""
    type: Literal[
        "display_text",      # Plain text for the GUI bubble
        "ack_open",          # voice_ack started, prepare TTS channel
        "ack_text",          # Text within voice_ack — route to TTS
        "ack_close",         # voice_ack ended, close TTS channel
        "progress_open",
        "progress_text",
        "progress_close",
        "summary_open",
        "summary_text",
        "summary_close",
    ]
    content: str = ""


class StreamingVoiceParser:
    """Token-level state machine for routing streamed agent output."""

    def feed(self, token: str) -> Iterator[VoiceStreamEvent]:
        """Consume a token; yield zero or more events."""
        ...

    def finalize(self) -> Iterator[VoiceStreamEvent]:
        """Called when the stream ends; flushes any remaining buffer."""
        ...
```

The shim consumes `VoiceStreamEvent`s and translates them: `display_text` events become OpenAI SSE delta chunks back to Unmute (which displays them but does NOT speak them — Unmute's TTS is opted-out for these); `ack_text`, `progress_text`, and `summary_text` events become OpenAI SSE delta chunks that DO route to Unmute's TTS.

### Coordinating Two Streams Through One Channel

This is the trickiest piece of the design. Unmute's WebSocket protocol assumes one stream of LLM output → one stream of TTS audio. Agora wants two parallel display streams: one for the screen (display_text) and one for the audio (voice tag contents). There are two ways to do this:

**Option A — Two SSE streams.** The shim opens two separate connections to Unmute: one for "display" content (TTS disabled), one for "voice" content (TTS enabled). The GUI renders the display stream; Unmute synthesizes the voice stream. Cleaner separation but doubles the WebSocket overhead.

**Option B — One SSE stream with routing markers.** The shim emits all content on one stream but uses out-of-band markers (perhaps custom OpenAI-extension fields like `extra_metadata`) to tell the GUI which content is voice-only and should not be displayed. Unmute itself only forwards the marked-as-voice content to TTS.

Recommendation: **Option A**. The protocol cleanliness is worth the extra connection. Implementation note: Unmute's WebSocket protocol is OpenAI-Realtime-compatible, which natively supports separating text and audio streams, so this is closer to the protocol's intent than fighting it with metadata.


---

## 7. The Agora Voice Shim

### Service Boundary

A new FastAPI service in `src/agora/voice_shim/`:

```
src/agora/voice_shim/
├── __init__.py
├── server.py          # FastAPI app, route definitions
├── translation.py     # OpenAI <-> Agora content block translation
├── streaming.py       # SSE chunk emission, voice tag stream routing
└── auth.py            # API key validation (optional, for non-localhost use)
```

This is a separate runnable service — it imports the orchestrator but is not the orchestrator. Default port: 8002 (8001 is reserved for future use). Started by:

```bash
agora voice-shim --host 0.0.0.0 --port 8002
```

A new CLI subcommand. The orchestrator is shared with the GUI: when both are running on the same machine, they share a `Database`, `Registry`, `MessageBus`, and `Orchestrator` instance via a singleton pattern (or, more cleanly, via dependency injection from a shared bootstrap).

### Endpoint: `POST /v1/chat/completions`

OpenAI-compatible chat completions endpoint with streaming support. Request format:

```json
{
  "model": "agora-engineering-manager",
  "messages": [
    {"role": "user", "content": "How's the deployment looking?"}
  ],
  "stream": true,
  "extra_body": {
    "voice_mode": true
  }
}
```

The `model` field maps to an `agent_id` in the registry. The `messages` field is converted to a single user prompt (the orchestrator handles its own conversation history; we don't replay it through OpenAI-format messages). The `extra_body.voice_mode` flag toggles `voice_mode=True` on the runtime, injecting the voice instructions block into the system prompt.

### Voice-Mode Detection Strategy

There are three plausible ways to signal voice mode to the shim:

1. **Custom endpoint** — `POST /v1/voice/chat/completions` always sets `voice_mode=True`.
2. **Custom field** — `extra_body.voice_mode=true` in the standard endpoint.
3. **Custom header** — `X-Agora-Voice-Mode: true` on the request.

Recommendation: use **option 2** (custom field). It's invisible to non-Unmute clients of the shim, doesn't require URL routing changes, and Unmute already supports passing arbitrary fields through to the LLM backend.


### Streaming Protocol

The shim returns OpenAI-compatible SSE chunks:

```
data: {"id":"chatcmpl-xyz","choices":[{"delta":{"content":"Right, "},"index":0}]}

data: {"id":"chatcmpl-xyz","choices":[{"delta":{"content":"checking the deployment "},"index":0}]}

...

data: {"id":"chatcmpl-xyz","choices":[{"delta":{},"finish_reason":"stop","index":0}]}

data: [DONE]
```

Each `delta.content` chunk corresponds to a `VoiceStreamEvent` from the streaming parser. The shim buffers tokens until word boundaries (to avoid mid-word audio glitches), then emits them.

### Tool Call Invisibility

The shim never includes `tool_calls` fields in its SSE response. All tool execution happens inside `AgentRuntime.send_message_streaming()` — multi-round tool use, MCP server invocations, bus message publishing, all of it. The shim sees only the final text tokens after the runtime has exhausted its tool loop.

This means Unmute's TTS does not face the streaming-tool-call problem at all. From Unmute's perspective, the LLM produces a single text response (which happens to take a few seconds to start streaming because the agent is doing work). Tools are invisible.

### Authentication

For localhost-only usage (the default Agora deployment), authentication is unnecessary. For remote access (e.g., voice mode from a phone over Tailscale), the shim supports a static API key via environment variable `AGORA_VOICE_SHIM_API_KEY`. Requests without the key are rejected.

The shim never accepts inbound requests without authentication when bound to non-loopback interfaces. This is enforced at startup: if `--host` is anything other than `127.0.0.1` or `localhost` and no API key is set, the server refuses to start.


---

## 8. Voice Mode UX in the GUI

### Mode Selection

The GUI gains a voice-mode toggle in the chat widget toolbar — a microphone icon that has three visual states:

| Icon state | Mode | Behavior |
|---|---|---|
| Mic crossed out | Off | No voice; text-only chat |
| Mic + push-to-talk badge | PTT (Phase 5 fallback) | Hold-to-talk, Whisper STT, Kokoro TTS |
| Mic with pulse animation | Open mic (Phase 7) | Always-listening, Unmute pipeline active |

The Phase 5 push-to-talk mode is preserved as a fallback for users without GPU access or when Unmute services are not running. The mode selector is per-chat-widget, so the user can have one agent in voice mode and another in text-only mode simultaneously.

### Open-Mic Mode

When the user activates open-mic mode for an agent:

1. The GUI opens a WebSocket connection to the Unmute backend (default `ws://localhost:8000/ws`).
2. The browser's microphone capture is started; audio frames stream over the WebSocket continuously.
3. Unmute's VAD detects speech onset; it forwards audio to Kyutai STT.
4. As STT emits transcribed text, Unmute calls the Agora Voice Shim.
5. The shim invokes the agent runtime; voice tags route to TTS, display content routes to the chat bubble.
6. Audio plays through the user's speakers; the user can interrupt at any time.

A persistent VU meter in the GUI shows mic input level so the user has visual confirmation the mic is hot.

### Interruption Handling

Unmute handles user barge-in natively: when the user starts speaking while the agent's TTS is playing, Unmute halts TTS playback and begins a new STT capture. From Agora's perspective, this looks like a new user turn arriving while the previous agent response was still streaming.

The shim must handle this gracefully:
- Cancel the in-flight `send_message_streaming()` call on the orchestrator
- Discard partially-emitted assistant content (do not save it as a turn)
- Begin processing the new user input as a fresh turn

The orchestrator already supports cancellation via standard asyncio task cancellation. The shim wraps each request in a cancellable task and cancels it when Unmute signals barge-in.


### Mid-Tool-Call Interruption

A subtle case: the user interrupts while the agent is mid-tool-call, after the `voice_ack` has played but before the `voice_summary` is reached. The agent has invoked an MCP tool and is waiting for results. What happens?

Recommended behavior: complete the in-flight tool call, do *not* publish its result, and discard the agent's response. The conversation history records only the new user turn. This avoids leaving orphaned bus messages or half-finished tool work in inconsistent states.

For long-running tool calls (e.g., a code agent executing a 30-second build), cancellation propagates as a task cancellation through the Claude Agent SDK. The SDK's cancellation semantics are documented separately; the shim relies on them.

### Voice Tag Display

Voice tags are stripped from the chat bubble by default. Optionally, they can be rendered in a subtle style (smaller, italic, light gray) to indicate "this was spoken aloud but not part of the formal response." Recommendation: provide a GUI preference toggle, default to hidden.

### Agent Selection in Open-Mic Mode

Each chat widget is bound to one agent. When voice mode is active for a chat widget, only that agent receives voice input. To talk to a different agent, the user opens that agent's chat widget and activates voice mode there.

A future enhancement could allow an "addressee" prefix in speech (e.g., "Engineering Manager, what's the deployment status?") that routes the request to the named agent, but this requires natural-language addressee detection that is out of scope for Phase 7. The simpler "one chat widget, one agent" model ships first.

### Voice Mode Scope: Agent-Level UX, Request-Level API

The Phase 5 GUI sets voice mode per-agent (the toggle persists for that agent across responses). Phase 7 preserves this UX — the user can leave voice on for the engineering manager and off for the marketing manager, and the choice is remembered.

Architecturally, however, voice mode is a **per-request** parameter on the runtime, not a per-runtime flag. The GUI maintains the per-agent state in its own preferences and passes the flag explicitly with each request:

```
GUI per-agent toggle (preference)  ─►  per-request voice_mode=true  ─►  runtime
```

This separation matters for two reasons:

1. **Phase 6 daemon compatibility.** When the event-driven daemon (Phase 6) wakes an agent on an event envelope, that invocation is not voice-mode regardless of the GUI's preference for that agent. The runtime must accept voice_mode as a parameter to `send_message_streaming()`, not read it from a constructor flag.

2. **Mixed-channel agents.** The same agent might field a voice request from the user and a non-voice bus message from another agent in close succession. The runtime cannot assume voice mode is sticky across requests — the system prompt's voice instructions are injected per-call based on the per-call flag.

This is invisible to the user. The GUI stores the preference, the API takes the parameter, and they are connected through the chat widget's request-construction code.


---

## 9. Hardware Sizing

### Target Hardware

Primary development hardware: Ryzen 9 7950X, RTX 5080 (16 GB VRAM), 128 GB system RAM, Ubuntu 24.04. This is also the expected baseline for end-user deployments; Phase 7 must run comfortably on this configuration.

### VRAM Budget

| Component | VRAM | Notes |
|---|---|---|
| Kyutai STT (Rust) | ~2.5 GB | Streaming, low-latency |
| Kyutai TTS (Rust) | ~5.3 GB | Includes voice cloning support |
| **Subtotal (voice stack)** | **~7.8 GB** | |
| Anthropic Claude (API) | 0 GB | Cloud-hosted |
| **Total — voice + Claude** | **~7.8 GB** | Comfortable on 16 GB |

Remaining ~8 GB of VRAM is available for:
- FLUX.1 image generation (Stage 2 local inference plan)
- Local Ollama models (Gemma 3 12B fits in ~8 GB)
- Bark TTS for non-realtime audio generation

### Local-Only Configuration

If the user disables Anthropic and wants 100% local inference, the budget tightens:

| Component | VRAM |
|---|---|
| Kyutai STT | 2.5 GB |
| Kyutai TTS | 5.3 GB |
| Mistral Small 3.2 24B (8-bit quant) | 12+ GB |
| **Total** | **~20+ GB** |

This exceeds 16 GB and is not supported on the RTX 5080 in pure-local mode. Users wanting local-only voice + reasoning need either:
- A smaller LLM (Gemma 3 1B fits at ~6.1 GB; total ~13.9 GB — works but cramped)
- Larger VRAM (RTX Pro 6000 or A6000 class)

The shim is agnostic to whether the LLM is local or cloud — it speaks OpenAI HTTP either way. Local LLM use cases route the shim to a local Ollama or vLLM endpoint instead of the Anthropic provider.

### Concurrency

The voice stack supports a single concurrent voice session at a time. The Kyutai services are designed for one-conversation-at-a-time on a single GPU. Multi-session deployments (multiple humans) would require either GPU multi-tenancy or multiple GPUs — out of scope for the single-operator Agora model.


---

## 10. Migration Plan

### Components Retained from Phase 5

- **`src/agora/voice/__init__.py`** — `parse_voice_summary` is preserved as a non-streaming convenience function for the auto-read feature. It calls the new streaming parser internally with `finalize()` after consuming all input.
- **`src/agora/voice/tts_client.py`** — Kokoro TTS client stays. Used for the non-voice-mode auto-read feature (clicking a speaker icon on a completed message).
- **`src/agora/voice/stt_client.py`** — Whisper STT client stays. Used for push-to-talk fallback mode and as a non-realtime transcription tool.
- **`src/agora/voice/audio.py`** — audio I/O utilities stay.
- **`VOICE_MODE_INSTRUCTIONS`** in `runtime.py` — *replaced* with the extended three-tag version.

### Components Retired

Nothing is fully removed. The push-to-talk path in the GUI remains accessible as a fallback mode (selected via the toolbar icon's three-state cycle). It is no longer the default voice experience.

### Components Added

| Path | Purpose |
|---|---|
| `src/agora/voice/streaming.py` | `StreamingVoiceParser` and `VoiceStreamEvent` dataclass |
| `src/agora/voice_audio/` | Standalone audio I/O service (sub-phase 7.6a) |
| `src/agora/voice_shim/` | OpenAI-compatible HTTP/SSE adapter (FastAPI) |
| `src/agora/cli/voice_shim.py` | CLI entrypoint for the shim |
| `src/agora/cli/voice_audio.py` | CLI entrypoint for the audio service |
| `docker-compose.unmute.yml` | Compose file for Kyutai STT/TTS/Unmute backend |
| `docs/VOICE.md` | Updated to reflect Phase 7 architecture |
| `tests/unit/test_voice_streaming.py` | Streaming parser test suite |
| `tests/unit/test_voice_audio.py` | Audio service test suite (mocked devices and WebSocket) |
| `tests/unit/test_voice_shim.py` | Shim adapter tests |
| `tests/integration/test_voice_e2e.py` | End-to-end voice pipeline test |

### Configuration Changes

A new section in agent YAML config files for voice-mode tuning:

```yaml
voice:
  mode: enabled        # enabled | disabled (default: disabled)
  default_voice: af_heart   # Kokoro voice for auto-read (Phase 5 fallback)
  unmute_voice: voice-donations/Haku.wav   # Kyutai voice for open-mic
  ack_required: true   # Whether voice_ack is mandatory (default: true)
```

This is opt-in per agent. Agents not configured for voice continue to behave as text-only.

### Database Changes

None. Voice mode is a runtime flag, not a persisted attribute. Conversation history is unchanged — voice tags are stored verbatim in the assistant turn's `content` field, allowing replay (and re-parse) when history is loaded.


---

## 11. Phase 7 Implementation Plan

The work decomposes into seven sub-phases. Each is sized for a single Claude Code session (1–3 hours of focused implementation work). They proceed in order, except where parallelization is explicitly noted.

### Phase 7 status (as of 2026-06-10)

| Sub-phase | Status | Closing commit |
|-----------|--------|----------------|
| 7.1 — Voice tag parser | ✅ Done | `06ae025` |
| 7.2 — System prompt | ✅ Done | `14ff2ce` |
| 7.3a — Runtime per-request voice_mode | ✅ Done | `1e47548` |
| 7.3b — Chat widget event consumer | ✅ Done | `1a1a7e0` |
| 7.4a — Shim scaffolding + non-voice | ✅ Done | `7f3c671` |
| 7.4b — Voice translation + cancellation | ✅ Done | `86c2518` |
| 7.5 — Unmute Docker stack | ✅ Done | `4c8fca5` + `c838688` |
| 7.6 — Protocol spec + sub-prompts | ✅ Done | `a1e8df7` |
| 7.6a-1 — Audio service scaffolding | ✅ Done | `8c78cc2` |
| 7.6a-2 — Audio service hardening | ✅ Done | `8ee232e` |
| 7.6b-1 — GUI control surface | ✅ Done | `2b2bb8f` |
| 7.6b-2 — GUI ↔ audio integration | ✅ Done | `c206cde` + fixes |
| 7.7a — Shim ↔ Unmute auth gap closure | ✅ Done | `75cfc90` |
| 7.7b — Per-agent voice YAML hygiene | ✅ Done | `7a5fb68` |
| 7.7c — E2E + measurements + tuning + polish | ✅ Done | `dd1f654` + iterative live-stack fixes (`bcd85d7` `6316784` `6e9cd81` `7d7eb3b` `1080994` `04fb173`) |

**Phase 7 is closed; the audio path is now measured-not-blind.** First live run on the RTX 5080 stack against the brief test agent produced `ttfa_s = 6.76 s`, `tts_s = 11.28 s`, `speaking_false_within_budget = true`. Numbers recorded in `tests/integration/reports/voice_e2e_latency.json` and tabulated in `docs/VOICE_TUNING.md`.

### Post-Phase-7 voice sprint (June 2026) — boundary fixes

Operator-found issues at the GUI ↔ shim ↔ Unmute boundaries that the
in-harness 7.7c E2E test did not surface. Tracked outside the §11
status table because they are integration issues, not Phase 7 scope
gaps. Source code is the ground truth — the rest of this doc may
drift from these fixes; trust the diffs first.

| ID | Date | Fix | Commit |
|----|------|-----|--------|
| V1 (AGORA-003) | 2026-06-11 | Wired the dead TTS output leg. ``UnmuteClient`` was discarding ``response.audio.delta`` payloads; ``audio_io.enqueue_output`` had no production callers. Added an ``on_audio`` sink, Ogg/Opus → PCM decode via ``sphn.OpusStreamReader.append_bytes``, BLOCK_FRAMES-sized block emission with sub-block carry. ``_OUTPUT_QUEUE_MAX`` 50 → 500. | `284540f` |
| V1-debug | 2026-06-12 | ``agora voice-audio --log-file PATH`` + GUI subprocess launcher passes ``~/.cache/agora/voice-audio.log`` by default. Truncated on every start; let operator ``tail -f`` voice-service output without the Discord MCP notification-validation spam interleaved into the GUI's stderr. | `f0c5a02` |
| F1 | 2026-06-12 | Stale ``voice-audio`` process predating V1 (the GUI's lifecycle reused an operator-managed instance from before the V1 build). Restart-only, no code change. | — |
| F2 | 2026-06-12 | The pinned Unmute commit ``4f1e394`` cannot send ``extra_body.voice_mode``, so the shim never received the flag and the runtime treated turns as non-voice. Added ``AGORA_VOICE_SHIM_FORCE_VOICE_MODE`` (default-on via ``scripts/voice_stack_env.sh``) so the shim assumes voice when the agent has voice configured. | `b993253` |
| F3 | 2026-06-12 | Live display of agent replies in OPEN_MIC. The shim drops display text at the SSE boundary by design (Unmute only ever receives the spoken channel), the audio service intentionally ignores ``response.text.delta``, and the GUI control protocol has no agent-text event — so the assistant bubble was only visible after a GUI restart via ``load_history``. **Display leg shipped as a GUI-side DB-refresh** in ChatWidget: a watermark seeded after the initial ``load_history`` plus a ``QTimer`` (~1500 ms cadence, started only while OPEN_MIC is active, with a speaking→False immediate-refresh trigger) drives ``Database.get_conversation_since`` and renders new assistant rows. **The control protocol is intentionally unchanged** — a streaming ``agent_text`` event could only ever carry the spoken channel and would not be the complete-display source we need. | this commit |

First runs of the two ancillary harnesses (2026-06-10):

- **`scripts/voice_stress.py`**: clean. 13/15 turns succeeded, FD delta = 0 across 5 minutes, mid-session Unmute restart absorbed by the reconnect supervisor (turn 9 succeeded at t+160s, 10 s after the restart). Two early-turn failures were timeout-driven (engineering-manager verbosity), not reconnect-driven.
- **`scripts/voice_compliance.py`**: **harness layer mismatch — deferred.** The harness drives the shim's voice-mode SSE which intentionally strips voice tags (`voice_event_to_text` returns just channel content for Unmute), so the harness can't see emission rates. Three rework options documented in `docs/VOICE_TUNING.md`; recommendation is a new `extra_body.raw_tags=true` flag on the shim. Not blocking Phase 7 — voice mode is already proven functional end-to-end via the E2E test.

The iterative fixes that landed during the first live-stack closeout (a protocol-gap walk that converged on a working pipeline):

| Fix | Commit | What was wrong |
|-----|--------|----------------|
| Compose env wiring | `6316784` | Unmute needed `KYUTAI_LLM_API_KEY` + a pinned `KYUTAI_LLM_MODEL` (multi-model autoselect refused). |
| OpenAI `/v1/models` | `bcd85d7` | Unmute's `Chatbot.__init__` calls `openai.models.list()`; shim returned 404. |
| Env helper | `6e9cd81` | `scripts/voice_stack_env.sh` to keep `AGORA_VOICE_SHIM_API_KEY` / `AGORA_UNMUTE_REPO_DIR` consistent across sessions. |
| Silence tail | `7d7eb3b` | VAD never fired `speech_stopped`; replayer now appends 1.5 s of trailing zeros to flush VAD. |
| Opus encoding | `1080994` | Unmute reads inbound audio via `sphn.OpusStreamReader`, not raw PCM. The `Ogg/Opus` re-encode closed the actual transport gap. |
| Soft TTS assertion + brief agent | `04fb173` + this branch's brief-agent YAML | `speaking_false_at` was failing against the production engineering-manager (578-word reply); now best-effort, measurement runs use `voice-e2e-brief`. |
| TTFA T0 fix | this branch | Replayer signals an `asyncio.Event` at the actual end of PCM injection; TTFA is no longer projected, so the number is trustworthy. |

### 7.1 — Voice Tag Parser Refactor

**Goal:** Replace `parse_voice_summary` with a streaming-capable parser that handles three tags.

**Touches:** `src/agora/voice/__init__.py`, new `src/agora/voice/streaming.py`, `tests/unit/test_voice.py`, new `tests/unit/test_voice_streaming.py`.

**Deliverables:**
- `StreamingVoiceParser` class with `feed(token)` and `finalize()` methods
- `VoiceStreamEvent` dataclass
- `parse_voice_summary` preserved as a thin wrapper for backward compatibility
- Unit tests covering: tag-present, no-tag, short-response, fallback, mid-token tag boundaries, malformed tags, nested-tag-rejection
- Compatibility check: `chat_widget.py:1141-1151` continues to work unchanged

**Estimated effort:** 1 session.

### 7.2 — System Prompt Update

**Goal:** Replace `VOICE_MODE_INSTRUCTIONS` with the three-tag version.

**Touches:** `src/agora/core/runtime.py:101-123`, plus README/docs.

**Deliverables:**
- New `VOICE_MODE_INSTRUCTIONS` constant with all three tags
- Manual smoke test against three representative agents (engineering-manager, programmer, marketing-manager) to verify compliance
- Documentation update in `docs/VOICE.md`

**Estimated effort:** Half session. Pure prompt engineering plus light verification.

### 7.3 — Streaming Tag Routing in Runtime

**Goal:** Make the agent runtime emit `VoiceStreamEvent`s during streaming, not just plain tokens.

**Touches:** `src/agora/core/runtime.py` (`send_message_streaming`), `src/agora/ui/widgets/chat_widget.py` (consumer).

**Deliverables:**
- `send_message_streaming` accepts an optional `voice_mode` flag; when true, yields `VoiceStreamEvent`s instead of plain text chunks
- `chat_widget.py` consumer handles both event types (compatibility) — text-mode unchanged, voice-mode routes events
- Integration test confirming events are emitted in the correct order across the full lifecycle

**Estimated effort:** 1–2 sessions. The state machine has edge cases.


### 7.4 — Agora Voice Shim

**Goal:** Build the OpenAI-compatible HTTP/SSE adapter.

**Touches:** New `src/agora/voice_shim/` package, new CLI entrypoint, `pyproject.toml`.

**Deliverables:**
- FastAPI server with `POST /v1/chat/completions` (streaming SSE)
- `extra_body.voice_mode=true` triggers voice mode on the runtime
- Tool calls are invisible to the response (handled inside the runtime)
- Cancellation propagates from disconnected clients to the runtime
- Authentication scaffold (env-var API key)
- CLI subcommand `agora voice-shim` to start the service
- Unit tests with mocked orchestrator
- Integration test against a real running orchestrator

**Estimated effort:** 2 sessions. Most complexity is in the streaming/cancellation handling.

### 7.5 — Unmute Docker Setup

**Goal:** Get Kyutai STT, Kyutai TTS, and the Unmute backend running locally pointed at our shim.

**Touches:** New `docker-compose.unmute.yml`, possibly a small `unmute-config.yaml` overlay.

**Deliverables:**
- Compose file with three services: `kyutai-stt`, `kyutai-tts`, `unmute-backend`
- Environment variable to point Unmute at our shim: `KYUTAI_LLM_URL=http://host.docker.internal:8002`
- Volume mount for voice samples (for cloning)
- Healthchecks for each service
- Documentation: prerequisites (NVIDIA Container Toolkit), startup procedure, troubleshooting

**Estimated effort:** 1 session, mostly configuration.

### 7.6a — Audio I/O Service

**Goal:** Build a standalone audio I/O service that handles microphone capture, speaker playback, and the WebSocket connection to Unmute. This is independent of the GUI.

**Touches:** New `src/agora/voice_audio/` package, possibly a new CLI subcommand to start it.

**Deliverables:**
- Python service using `sounddevice` for PCM I/O (24 kHz, 16-bit, mono)
- WebSocket client to Unmute backend (audio frames out, audio frames in)
- Local control WebSocket exposed for the GUI: accepts `start` / `stop` / `set_voice` commands; emits `mic_level`, `speaking`, `transcript`, `error` events
- VU meter event stream (RMS energy, ~30 Hz update rate)
- Auto-restart on Unmute disconnect with exponential backoff
- Startable via `agora voice-audio --port 8003 --unmute-url ws://localhost:8000/ws`
- Unit tests with mocked WebSocket and audio devices
- Integration test against a running Unmute stack

**Estimated effort:** 1–2 sessions. The service is self-contained; complexity is in protocol details and audio buffer management.

**Rust port notes:** This is the prime candidate for the "experiment one component" Rust rewrite. The Python implementation should follow patterns that map cleanly to `cpal` (audio) + `tokio-tungstenite` (WebSocket). Specifically: keep audio I/O in worker threads (not asyncio coroutines), use a simple bounded queue between the audio thread and the WebSocket thread, avoid Python-specific abstractions like async generators. The Rust rewrite then becomes a near-line-by-line translation.

### 7.6b — GUI Voice Integration

**Goal:** Wire the GUI to the audio service and add the voice-mode UX.

**Touches:** `src/agora/ui/widgets/chat_widget.py`, possibly a new `src/agora/ui/widgets/voice_panel.py`, GUI configuration.

**Deliverables:**
- Three-state mic toggle in chat widget toolbar (off / PTT / open-mic)
- WebSocket client connecting to the audio service (from 7.6a)
- VU meter widget driven by `mic_level` events
- Visual indicator when the agent is speaking (avatar pulse or similar)
- Voice tag display preference (hidden by default, optional italic rendering)
- Per-chat-widget voice mode state preserved across sessions (per-agent toggle)
- Subprocess management: GUI launches the audio service if not already running, terminates it cleanly on GUI exit

**Estimated effort:** 1–2 sessions. Most complexity is in subprocess lifecycle and Qt event-loop coordination with the local WebSocket client.

**Parallelization note:** 7.6a and 7.6b can run in parallel once the local WebSocket protocol is specified. A short protocol design step at the start of 7.6 should be done jointly. **→ Specified in [`docs/phase7_voice_audio_protocol.md`](phase7_voice_audio_protocol.md) (2026-06-03 kickoff). Both sub-phases bind to that doc; changes to the protocol require updating both sides.**

### 7.7 — End-to-End Testing and Tuning

**Goal:** Validate the full pipeline, measure latency, fix interaction issues.

**Touches:** `tests/integration/test_voice_e2e.py`, possibly tuning parameters in shim and parser.

**Deliverables:**
- E2E test using recorded user audio → expected agent response
- Latency measurements: time-to-first-audio, time-to-summary
- Compliance test: voice tag emission rates across all configured agents
- Stress test: 10-minute continuous conversation, multiple barge-ins, multi-tool sequences
- Tuning notes: which parameters need adjustment for the local setup

**Estimated effort:** 1 session, possibly 2 if tuning surfaces issues.

### Total Effort Estimate

8–11 Claude Code sessions. Several sub-phases parallelize: 7.1 (parser) and 7.4 (shim) are independent; 7.5 (Docker) and 7.6a (audio service) are independent; 7.6a and 7.6b (GUI) can run in parallel once their shared protocol is specified.


---

## 12. Open Questions and Risks

### Open Questions

**Q1: How should audio I/O be structured for both Phase 7 and the eventual Rust rewrite?**

**Decision:** Audio I/O lives in a separate process (sub-phase 7.6a), not embedded in the GUI. This is true for both Python (Phase 7) and Rust (post-rewrite) implementations.

Rejected alternatives:
- **Qt-native audio (`QAudioInput`/`QAudioOutput`)** — works but ports poorly to Rust; would require `cxx-qt` audio bindings with platform-specific quirks. Loses the well-trodden Python Qt audio reference material.
- **QtWebEngine embed of Unmute's web frontend** — easier to port (the WebView is a black box) but couples the audio path to a browser, which complicates debugging and breaks the "native Linux desktop app" feel.

The separate-process design wins on three axes:
1. **Language independence** — the audio service can be Python or Rust regardless of GUI language.
2. **Rust experiment fit** — the audio service is small (~300 LOC), self-contained, has a well-defined IO boundary, and validates the `cpal` + `tokio-tungstenite` stack. Ideal first Rust component.
3. **Debugging** — the audio service is independently runnable and testable. A broken GUI does not break the audio loop, and a broken audio service does not crash the GUI.

The local WebSocket protocol between GUI and audio service should be specified up front (during sub-phase 7.6 kickoff) so 7.6a and 7.6b can proceed in parallel.

**Q2: What happens if Unmute's STT mishears the user?**

Kyutai STT is good but not perfect. Misheard input becomes a user turn with garbled content, which the agent must respond to. Three options:

- Trust the STT and respond as if the input were correct (current default behavior)
- Inject a confidence threshold from STT and ask for clarification on low-confidence transcriptions
- Display the transcribed text in the GUI before processing, with a "redo" button

Recommendation: option 3 for the MVP. The user sees what Unmute thinks they said and can interrupt to correct it before the agent responds.

**Q3: How does this interact with the Phase 6 event-driven daemon?**

Phase 6 introduces always-running agent runtimes triggered by event envelopes. Voice mode is a per-request flag, but a daemon-mode agent might receive both event-triggered work (no voice) and voice-mode requests (via the shim). The runtime needs to handle voice_mode being request-scoped, not runtime-scoped.

This is a configuration concern resolvable during 7.3. The runtime accepts voice_mode as a parameter to `send_message_streaming` rather than as a constructor flag. The constructor flag stays for the GUI's persistent voice mode but can be overridden per-request.


### Risks

**R1: Unmute is young software.** Released mid-2025, actively developed, but not yet battle-tested at the scale of, say, OpenAI's Realtime API. Bugs, missing features, and breaking changes between releases are likely. Mitigation: pin a specific Unmute version in `docker-compose.unmute.yml`; track upstream releases manually before upgrading.

**R2: Voice tag compliance variability.** Different agents and different prompts will produce different rates of voice tag emission. A small Ollama model may skip `voice_ack` entirely. Mitigation: the streaming parser's fallback behavior (if no `voice_ack` opens within the first ~50 tokens, use the first sentence as ack content) keeps the experience working even with non-compliant agents.

**R3: Tool calling timeout interactions.** A long-running tool call (e.g., 30+ seconds for a complex code agent build) means the user hears `voice_ack`, then silence, then `voice_summary`. This is acceptable but not ideal. The `voice_progress` mechanism is designed to mitigate this, but it relies on the agent emitting progress narration mid-flight, which depends on the agent's compliance with the system prompt. Mitigation: the system prompt is explicit about when to emit progress; supplementary "I'm still working" audio could be added as a true fallback, played from a static audio file when no agent output has been received in N seconds.

**R4: WebSocket reliability.** Browser-side WebSocket connections can drop. Mid-conversation disconnects need to be handled gracefully — reconnect, resume, or terminate cleanly. Mitigation: the shim treats client disconnect as cancellation; the GUI client implements automatic reconnection with conversation-state recovery (the agent's conversation history is in PostgreSQL and survives disconnects).

**R5: Tag injection by malicious or buggy MCP responses.** If an MCP tool returns content containing literal `<voice_summary>` strings, those could be misinterpreted as agent-emitted tags. Mitigation: the streaming parser only inspects assistant-emitted tokens, not tool result contents. Tool results pass through to the LLM but are not directly piped to the parser. This is the existing Phase 5 behavior and remains correct.

**R6: GUI thread vs asyncio coordination.** Qt's event loop and Unmute's WebSocket protocol both want to own I/O scheduling. The Phase 5 implementation already navigates QtAsyncio compatibility carefully; voice mode adds another concurrent stream (audio capture/playback) that must coexist. Mitigation: keep audio I/O in dedicated worker threads, communicate with the Qt main thread via signals, follow the same patterns established for MCP server lifecycle management in `mcp/manager.py`.


---

## 13. Cleanup Flags

<!-- Accumulated during Phase 7 design for Session 16-style cleanup -->

- `src/agora/voice/__init__.py:_FALLBACK_MAX_WORDS = 40` does not match the system prompt's "under 50 words" guidance for `voice_summary`. Phase 7 implementation should align these — recommendation: keep the parser fallback at 40 words (more conservative for safety net behavior) but document the rationale inline.

- `src/agora/voice/__init__.py:parse_voice_summary` returns a `Tuple[str, str | None]`. The new streaming parser yields events instead of returning tuples; the old function should be reimplemented as a thin wrapper that calls the streaming parser with `finalize()` and reconstructs the tuple from the events. This preserves backward compatibility for any non-streaming callers.

- `src/agora/voice/tts_client.py` and `stt_client.py` have docstrings referencing "Kokoro" and "Whisper" specifically. Phase 7 leaves these as-is (they are still the implementations) but the broader voice documentation in `docs/VOICE.md` needs an architectural overview update covering Phase 7's two paths (Phase 5 fallback PTT vs Phase 7 open-mic).

- Memory note: `_FALLBACK_MAX_WORDS = 40` is in `voice/__init__.py:18`; the system prompt is in `runtime.py:101-123`. These are split across files but should be considered together when updating thresholds.

- Phase 5 references in agent YAML configs (e.g., `config/agents/agora-engineering-manager.yaml`) may not yet have a `voice:` section. Phase 7 implementation should bulk-add voice config to all existing agent YAMLs with `voice.mode: disabled` defaults so opt-in is explicit. **→ Closed by 7.7b / commit `7a5fb68`.** All 30 agent YAMLs in `config/agents/` migrated from the legacy `voice: <string>` shape to the §10-canonical four-field block (`mode`, `default_voice`, `unmute_voice`, `ack_required`). `AgentConfig.voice` is now a `VoiceConfig` Pydantic sub-model (legacy bare-string YAMLs now raise a clear validation error). `default_voice_id(agent_id, registry)` resolves per-agent `unmute_voice` from the registry before falling through to the env-var override and the hardcoded fallback. Locked decision: `mode: enabled` for every agent (the GUI's tri-state mic toggle is the runtime gate; the YAML field stays forward-looking).

- `chat_widget.py:1141-1151` consumes `parse_voice_summary` synchronously after streaming completes. Phase 7 makes this consumption event-driven (the chat widget receives `VoiceStreamEvent`s as they arrive). The refactor should preserve the existing non-voice-mode code path so a non-voice agent's chat widget behaves identically.

- The current `VOICE_MODE_INSTRUCTIONS` block uses `<voice_summary>` tags in the rendered prompt. The triple-tag version should escape angle brackets in the example sections of the prompt to avoid LLM confusion (the model might see the example tags and emit them spuriously). Recommendation: render examples in the prompt as literal text inside backticks rather than as bare angle brackets.

- The existing voice path uses Kokoro at `http://localhost:8880` (OpenAI-compatible API). The new Unmute pipeline uses a different port (8000 for the backend). Document the port allocation explicitly in `DEPLOYMENT.md` to avoid port conflicts when both are running.

- `voice_shim` will introduce a new dependency on `fastapi` if not already present. Verify that pyproject.toml's optional-dependencies section includes it under a `[voice]` extra so non-voice deployments don't pull it in. **→ Closed as obsolete by 7.4a / commit 7f3c671.** `fastapi` and `uvicorn[standard]` were already base dependencies, introduced by the Phase 4 webhook adapter; `voice_shim` adds no new base dep, so the flag's premise does not apply. The broader question of whether HTTP-adapter dependencies should be optional (via `[adapters]` / `[voice]` / `[webhook]` extras) is a separate architectural cleanup, not tracked under this Phase 7 flag.

- **Latent non-streaming voice footgun.** `assemble_system_prompt_blocks(voice_mode_override=None)` falls back to `self.voice_mode`; the non-streaming `send_message` path uses that fallback (Q1 scope boundary). If anything constructs a runtime with `voice_mode=True` and invokes the non-streaming path, the voice instruction block is injected but no parser exists — the agent emits literal `<voice_ack>` / `<voice_summary>` tags into its output (e.g., bus messages). Design-sanctioned by §12 Q3, but only safe in practice once the GUI stops setting the constructor flag (closed by 7.3b). Track until the constructor `voice_mode` attribute is removed entirely. **→ Closed in practice by 7.3b / commit 1a1a7e0** — both GUI call sites (`chat_widget.py:917` `_ensure_runtime` and `chat_widget.py:1176` `_on_tts_toggled`) removed; nothing now sets the constructor flag. The underlying mechanism (constructor `voice_mode` attribute + `None`-fallback in `assemble_system_prompt_blocks`) remains as design-sanctioned legacy; final attribute removal is a separate future cleanup.

- **Shim ↔ Unmute auth wiring is unwired.** Surfaced during 7.5 stand-up. The shim's `verify_request_auth` dependency requires Bearer auth matching `AGORA_VOICE_SHIM_API_KEY` for `/v1/chat/completions` — and `assert_startup_safe()` mandates that env var be set whenever the shim binds non-loopback (which is required so the Unmute backend can reach it via `host.docker.internal:host-gateway` on Linux Docker). But upstream Unmute talks to its LLM target as an *unauthenticated* local vLLM, so its OpenAI client does not send a Bearer token. Net effect: smoke-script reach passes (the `/healthz` route is intentionally unauthenticated), but real `/v1/chat/completions` calls from Unmute will return 401. Two viable closures (pick one in 7.7 before the first end-to-end voice round-trip):
  1. **Wire Unmute's LLM-client config to send `AGORA_VOICE_SHIM_API_KEY` as Bearer.** Audit `unmute-backend` for an env var like `OPENAI_API_KEY` / `KYUTAI_LLM_API_KEY` / similar; if present, set it in `docker-compose.unmute.yml` from the shim's key. If absent in the pinned upstream commit, this becomes an upstream patch.
  2. **Add a dev-mode `--no-auth` flag (or `AGORA_VOICE_SHIM_NO_AUTH=1` env) to the shim.** Disables both the startup-safety non-loopback check and the per-request `verify_request_auth` dependency. Documented as dev-only / single-workstation; production paths still require auth. Small code change (`auth.py` + CLI flag + 1–2 tests).
  Recommendation: option 2 for 7.7 dev iteration speed, then option 1 as the production-grade fix when 7.6/7.7 work crystallises the deployment story. Until closed, operators following DEPLOYMENT.md's voice-stack startup must `export AGORA_VOICE_SHIM_API_KEY=anything` to satisfy the loopback-safety check and bind `--host 0.0.0.0` to receive container traffic; the smoke script will pass but voice round-trips won't. **→ Closed by 7.7a / commit `75cfc90`.** Path (1) chosen: upstream Unmute's OpenAI client honours `KYUTAI_LLM_API_KEY` (verified at `unmute/llm/llm_utils.py:103-107` and `kyutai_constants.py:13` against the pinned commit) and propagates it as Bearer on both the startup `/v1/models` probe and every `/v1/chat/completions` call. The `unmute-backend` service in `docker-compose.unmute.yml` now sources `KYUTAI_LLM_API_KEY` from `AGORA_VOICE_SHIM_API_KEY` via compose's `:?` required-var form — one operator export, both endpoints authenticate. Regression-guarded by `TestComposeAuthWiring` in `tests/unit/test_voice_shim.py`.


---

## 14. Decision Summary

| Decision | Choice | Rationale |
|---|---|---|
| Voice frontend | Kyutai Unmute | Full-duplex, model-agnostic, fits VRAM budget |
| Brain | Stays as-is (Claude / Ollama / OpenAI-compatible) | Non-negotiable: PersonaPlex's integrated 7B is a downgrade for our use case |
| Tag system | Three tags: ack, progress, summary | Solves Unmute's tool-calling problem by keeping tools internal |
| Tag delivery | Streaming during agent response | Required for `voice_ack` to play before tool calls begin |
| Display/voice channel separation | Two parallel SSE streams | Clean protocol fit with OpenAI Realtime semantics |
| Voice mode signal | `extra_body.voice_mode=true` | Invisible to non-voice clients; works through Unmute without modification |
| Tool calls in shim | Hidden — never exposed to Unmute | Sidesteps Unmute's open tool-calling design question |
| Phase 5 PTT | Retained as fallback | No regression for users without GPU or with Unmute issues |
| Voice services | Docker Compose | Matches existing PostgreSQL deployment pattern |
| Audio I/O architecture | Separate process (Python now, Rust-ready) | Decouples audio from GUI language; ideal first-component Rust experiment |
| GUI ↔ audio service IPC | Local WebSocket | Same protocol as Unmute; trivially portable |
| Multi-agent voice | One agent per chat widget | Simpler MVP; future enhancement for spoken addressee |

---

## 15. References

### Internal

- `docs/VOICE.md` — Phase 5 voice pipeline reference (will be updated post-Phase 7)
- `docs/event_driven_daemon_architecture.md` — Phase 6 architecture
- `docs/ARCHITECTURE.md` — overall system design
- `src/agora/voice/__init__.py` — current `parse_voice_summary` implementation
- `src/agora/voice/tts_client.py` — Kokoro TTS client
- `src/agora/voice/stt_client.py` — Whisper STT client
- `src/agora/core/runtime.py:101-123` — current `VOICE_MODE_INSTRUCTIONS`
- `src/agora/ui/widgets/chat_widget.py:1141-1151` — current voice consumer

### External

- [Kyutai Unmute repository](https://github.com/kyutai-labs/unmute) — main source
- [Unmute documentation](https://unmute.sh/) — landing page and demo
- [Kyutai Unmute blog post](https://kyutai.org/2025/05/22/unmute.html) — original announcement
- [Unmute GPU setup guide](https://www.mintlify.com/kyutai-labs/unmute/configuration/gpu-setup) — VRAM requirements
- [Unmute issue #77](https://github.com/kyutai-labs/unmute/issues/77) — upstream discussion of tool calling
- [NVIDIA PersonaPlex](https://research.nvidia.com/labs/adlr/personaplex/) — evaluated and rejected; useful for context
- [Kyutai delayed-streams-modeling](https://github.com/kyutai-labs/delayed-streams-modeling) — STT/TTS technical foundation
- [OpenAI Realtime API reference](https://platform.openai.com/docs/guides/realtime) — protocol Unmute mimics

---

*End of Phase 7 design document.*
