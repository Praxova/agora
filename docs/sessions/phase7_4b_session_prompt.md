# Phase 7.4b — Voice-Mode Translation + Cancellation

**Target session:** Claude Code
**Project:** Agora at `/home/alton/projects/agora/`
**Sub-phase:** 7.4b of the Phase 7 voice redesign (second half of the 7.4 split)
**Estimated effort:** 1 session
**Predecessor:** 7.4a (shim skeleton, non-voice path, auth, CLI) — **must be merged and validated before starting this**
**Successor:** 7.5 (Unmute Docker setup)

---

## Required reading (in order, before writing any code)

1. The **7.4a end-of-session report** — particularly the "what works now / what 7.4b adds on top" statement, and where the orchestrator is instantiated in `server.py`. This is the authoritative input spec.
2. `docs/phase7_voice_redesign.md` — §6 (Streaming Pipeline — the Option A/B discussion and why we chose voice-channel-only filtering at the shim), §7 "Streaming Protocol" subsection (word-boundary buffering), §8 "Interruption Handling" (cancellation semantics from the user-barge-in perspective; 7.4b implements the cancellation mechanic at the shim that 7.5+ will trigger via Unmute).
3. `src/agora/voice/streaming.py` — the **frozen** Phase 7.1 parser. The `VoiceStreamEvent` contract is what voice-mode `send_message_streaming` yields and what 7.4b consumes. Do not modify.
4. `src/agora/core/runtime.py` — the `@overload` contract from 7.3a: `voice_mode=True` yields `VoiceStreamEvent`, `voice_mode=False` yields `str`. Confirm the runtime's tool-loop is cancellation-safe (it should be — verify against the actual code).
5. The 7.4a-built `src/agora/voice_shim/` package — you extend it; you do not rebuild it.

After reading, confirm in your first response that you understand:

- Voice-channel only: emit `ack_text` / `progress_text` / `summary_text` content; drop `display_text` and all lifecycle events (`*_open` / `*_close`) at the shim boundary.
- Word-boundary buffering is voice-mode-only. The 7.4a non-voice path must remain byte-identical (modulo the cancellation hook addition, which is a strict superset).
- Client disconnect must cancel the runtime task. The runtime is cancellation-safe; the shim's job is to detect disconnect and propagate it.
- Tool calls never appear in the shim's SSE output — this is structurally true (the shim consumes the runtime's text yield; tool execution is internal) and must be pinned with an explicit test.

Then proceed.

---

## Goal

Make `extra_body.voice_mode=true` actually work: route it through to the runtime as voice mode, consume the `VoiceStreamEvent` stream, filter to voice-channel content with word-boundary buffering, and propagate client disconnects as runtime task cancellations. Preserve the non-voice path from 7.4a exactly (byte-identical on the SSE output side; the cancellation hook is an additive lifecycle change).

---

## Locked decisions (do not relitigate)

- **Q1 — shim voice-mode output: voice-channel content only.** `ack_text` / `progress_text` / `summary_text` reach the SSE consumer. `display_text` and all lifecycle events are dropped at the shim boundary. This is the §6 Option A choice resolved through Gall's law: simplest thing that lets Unmute (or any OpenAI client) get the spoken content. The display channel for speech-driven GUI updates is a separate later concern (7.5/7.6).
- **Q4 — word-boundary buffering: voice mode only.** Non-voice path stays byte-identical to 7.4a on the output side.
- **Tool-call invisibility is structural**, not a feature — the shim only sees the runtime's text yield, and tool execution is internal. Test it explicitly anyway.

---

## Out of scope

- Display channel for speech-driven GUI updates — deferred (7.5/7.6).
- Two-stream Option A (separate display SSE) — deferred.
- Unmute integration (7.5), audio service (7.6a), GUI voice UX (7.6b).
- Any changes to 7.4a's plumbing (HTTP routing, auth, CLI structure, orchestrator lifecycle) unless cancellation requires hooking into the request lifecycle — and even there, keep the change minimal and additive.

---

## Deliverables

### 1. `src/agora/voice_shim/translation.py` — extend

When `extra_body.voice_mode=true`:

- Call `orchestrator.send_message_streaming(agent_id, prompt, voice_mode=True)`.
- Consume the resulting iterator (which yields `VoiceStreamEvent` per the 7.3a `@overload` contract).
- **Channel filter:** for each event:
  - `ack_text` / `progress_text` / `summary_text` → forward the `text` field to the word-boundary buffer for emission.
  - `display_text` / `ack_open` / `ack_close` / `progress_open` / `progress_close` / `summary_open` / `summary_close` (and any future event types) → discarded at the shim boundary.
- The non-voice branch (from 7.4a) is unchanged on the output side.

### 2. `src/agora/voice_shim/streaming.py` — add word-boundary buffer

- Accumulate filtered voice-channel text deltas into a buffer.
- When whitespace is encountered, flush the buffer up to (and including) the most recent whitespace; emit the flushed slice as an OpenAI SSE `delta.content` chunk.
- At stream end (runtime iterator exhausted), flush whatever remains in the buffer as a final content chunk before the `finish_reason: "stop"` + `[DONE]` framing.
- Voice mode only. The non-voice path does not touch this buffer.

### 3. Cancellation

- Wrap the runtime call in an `asyncio.Task` per request.
- Detect client disconnect via Starlette's `request.is_disconnected()` (polled between SSE chunks) **or** by reading `request.receive()` in a parallel task and reacting to `{"type": "http.disconnect"}`. Choose one approach; document the choice and rationale in the `streaming.py` module docstring.
- On disconnect: cancel the runtime task; `await` its completion with a short grace timeout (5 seconds is fine) to let in-flight tool calls finish cleanly without persisting their results; log the cancellation event and exit the request handler cleanly.
- Applies to **both** voice and non-voice requests. The 7.4a non-voice path gains this disconnect handling as a small additive change; its output framing on success remains byte-identical.

### 4. Tool-call invisibility — explicit test

Add a test: with a voice-mode agent that internally uses tools (mock the runtime so it emits the same `VoiceStreamEvent` stream as a real tool-using agent would), assert the shim's SSE output contains no `"tool_calls"` substring anywhere across all chunks. This is structurally true given the design, but pin it.

### 5. Tests (extend `tests/unit/test_voice_shim.py`)

- **Voice happy path:** mocked event stream of `ack_open → ack_text → ack_close → display_text → summary_open → summary_text → summary_close`. Assert SSE output contains only the ack + summary text content, in order; `display_text` is dropped; lifecycle events produce no output.
- **Word-boundary buffering:** feed `ack_text` events whose `text` fields split words across event boundaries (e.g., `"Hel"`, `"lo wor"`, `"ld."`); assert SSE chunks emit at word boundaries (`"Hello "`, `"world."`), not at event boundaries.
- **Tool-call invisibility:** as above.
- **Cancellation, voice mode:** simulate client disconnect mid-stream (mock the disconnect signal); assert the runtime task is cancelled, no further SSE chunks are emitted, and the request handler exits cleanly within the grace window.
- **Cancellation, non-voice mode:** same simulation against a non-voice request; assert the same cancellation propagation.
- **Non-voice regression:** the 7.4a unit tests pass unchanged (on the SSE output side); confirm explicitly.

### 6. Integration test

Extend the 7.4a integration test (or add a sibling): one voice-mode happy-path against a real orchestrator with a voice-enabled agent; verify the spoken content arrives in word-boundaried SSE chunks. A cancellation integration test is optional and may be flaky — gate appropriately or skip with a note.

### 7. End-of-session report

- Files changed (with line counts).
- Word-boundary buffering implementation and any tradeoffs.
- Cancellation implementation: how disconnect is detected (which Starlette mechanism), how propagation works, what happens to in-flight tool calls during the 5-second grace window, where the design choice is documented.
- Tool-call invisibility test result.
- Statement: **7.4 is complete**; the shim is now usable end-to-end as an OpenAI-compatible voice adapter; 7.5 (Unmute Docker setup) can begin.
- Any new §13 cleanup flags.

---

## Implementation notes

- Word boundary: keep it simple. Flush on whitespace. The 7.1 parser already does word-aware chunking; this buffer is a safety net for cross-event splits, not a replacement for the parser's logic.
- Cancellation: don't over-engineer. A 5-second grace period for in-flight tool calls to settle is fine; document the choice in the streaming module docstring so it's discoverable.
- The voice-mode branch in `translation.py` should be **visibly separate** from the non-voice branch — keep the diff readable. The non-voice output path from 7.4a should be unchanged on diff except for the cancellation hook addition.
- Preserve 7.4a's tests as-is; **add** to the file, don't rewrite it.
- If you find yourself wanting to refactor 7.4a's plumbing during 7.4b, stop and ask first. 7.4a is the contract; 7.4b is additive.

---

## Working environment

Same as 7.4a.

---

## Known non-issues

Same pre-existing baseline as 7.4a. Don't fix.

---

## Definition of done

- `voice_mode=true` requests produce voice-channel-only SSE chunks with word-boundary buffering.
- Tool calls invisible in SSE output (explicit test passes).
- Client disconnect cancels the runtime task; in-flight tool calls finish or time out cleanly within the grace window; same behavior for voice and non-voice requests.
- Non-voice path from 7.4a is behaviorally unchanged on the output side (existing tests still pass).
- New voice-mode tests pass; no new regressions beyond documented baseline.
- ruff and mypy clean.
- End-of-session report includes the cancellation semantics documented in the streaming module docstring and a clear "7.4 complete; 7.5 unblocked" statement.

---

*Prompt drafted by the Agora Engineering Manager session, 2026-05-15.*
