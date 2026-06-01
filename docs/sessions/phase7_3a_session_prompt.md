# Phase 7.3a — Runtime: Per-Request voice_mode + VoiceStreamEvent Emission

**Target session:** Claude Code
**Project:** Agora at `/home/alton/projects/agora/`
**Sub-phase:** 7.3a of the Phase 7 voice redesign (7.3 split into 7.3a runtime / 7.3b chat widget)
**Estimated effort:** 1–2 sessions (state machine meets the real tool-use loop)
**Predecessor:** 7.1 (parser, frozen), 7.2 (system prompt, done)
**Successor:** 7.3b (chat widget event-driven consumer) — consumes the contract this sub-phase defines

---

## Required reading (in order, before writing any code)

1. `docs/phase7_voice_redesign.md` — section 6 (Streaming Pipeline), section 8 subsection "Voice Mode Scope: Agent-Level UX, Request-Level API", section 12 Q3 (Phase 6 daemon interaction) and R5 (tag injection by MCP responses), and the 7.3 entry in section 11. These contain all design decisions; do not deviate.
2. `src/agora/voice/streaming.py` — the **frozen** Phase 7.1 parser. You consume `StreamingVoiceParser` (`feed(token)`, `finalize()`) and `VoiceStreamEvent`. **You do not modify this file under any circumstance.**
3. `src/agora/core/runtime.py` — the current `send_message_streaming()` implementation, the current `VOICE_MODE_INSTRUCTIONS` constant (three-tag version as of 7.2), and **how the voice instructions are currently injected into the system prompt** (locate `assemble_system_prompt()` or the equivalent injection site, and locate any existing constructor-level `voice_mode` flag from Phase 5).
4. `tests/unit/` — existing runtime test patterns (likely `test_runtime*.py`). Follow these conventions for new tests, including the `asyncio_mode = "auto"` pytest setup.

After reading, confirm in your first response that you understand:
- The three tags and the `VoiceStreamEvent` event contract emitted by the frozen parser
- Why `voice_mode` must be **per-request** (parameter to `send_message_streaming`), not a constructor flag — specifically the Phase 6 daemon-compatibility and mixed-channel-agent reasons in §8 / §12 Q3
- The **type-branch** yield contract: `voice_mode=True` yields `VoiceStreamEvent`; `voice_mode=False` yields `str` exactly as today
- That `streaming.py` is frozen and only consumed here

Then proceed.

---

## Goal

Make `AgentRuntime.send_message_streaming()` accept a per-request `voice_mode` flag. When true: (a) inject the three-tag `VOICE_MODE_INSTRUCTIONS` into the system prompt **for that call only**, driven by the parameter and not by any constructor state; (b) run the streamed assistant text through a single per-call `StreamingVoiceParser` instance and yield `VoiceStreamEvent`s; call `finalize()` exactly once when the model stream ends. When false: yield plain `str` chunks with **byte-identical** behavior to today — no parser instantiated, no event wrapping.

---

## Locked decisions (do not relitigate; these are answers to prior design questions)

- **Q1 — streaming-only.** Do **not** add `voice_mode` to the non-streaming `send_message()`. Voice is streaming-only for Phase 7. Document this as a deliberate scope boundary in your report. (Long-term north star is full-duplex conversational mode; the non-streaming path is irrelevant to it.)
- **Q2 — type-branch yield contract.** `voice_mode=True` → the generator yields `VoiceStreamEvent` objects. `voice_mode=False` → the generator yields `str` exactly as it does now. The consumer branches on type. Do **not** wrap non-voice output in events. Rationale: keeping the non-voice path provably untouched, and keeping tool-call processing out of the voice path entirely.
- **Q4 — single sub-phase.** The per-request prompt-injection refactor and the parser-into-stream wiring both land here; they touch the same method and the prompt-injection change is small.

---

## Out of scope (do NOT touch these files)

- `src/agora/voice/streaming.py` — frozen at 7.1. Consume only.
- `src/agora/ui/widgets/chat_widget.py` — the GUI consumer is sub-phase 7.3b.
- `src/agora/core/runtime.py` non-streaming `send_message()` — Q1 boundary; leave it.
- The **content** of `VOICE_MODE_INSTRUCTIONS` — finalized in 7.2. Only the *per-request injection plumbing* is in scope here. Do not reword the prompt constant.
- The voice shim, audio service, GUI, Unmute — all later sub-phases (7.4+).

---

## Deliverables

### 1. Modified `src/agora/core/runtime.py`

**Signature:** add `voice_mode: bool = False` as a parameter to `send_message_streaming()`. Default `False`. The GUI will always pass it explicitly per call (7.3b); the Phase 6 event-driven daemon never passes it and therefore always gets non-voice behavior — this is the load-bearing daemon-compat property.

**Per-request prompt injection.** Locate the current injection site for `VOICE_MODE_INSTRUCTIONS`. Refactor so the injection is governed by the per-call `voice_mode` argument, **not** by a constructor flag.
- If a Phase 5 constructor-level `voice_mode` flag exists on the runtime, **decouple it from `send_message_streaming` behavior**. The per-call parameter is authoritative for this method. If other code (e.g., the current GUI path) depends on the constructor flag existing, you may keep the attribute, but it must no longer govern streaming voice behavior — and you must document precisely what you found and what you changed in the report. This investigation is a "what does the code currently do" question; resolve it against the live code and report it, do not assume.
- When `voice_mode=True`, the system prompt assembled for that invocation includes the three-tag instructions. When `voice_mode=False`, it does not. No leakage across calls.

**Parser wiring.**
- Instantiate exactly **one** `StreamingVoiceParser` per `send_message_streaming` call when `voice_mode=True`.
- Feed it **only assistant-emitted text deltas**, as they stream. Per design §12 R5, tool-call arguments and tool *result* content are **never** fed to the parser. Only the model's natural-language output reaches it.
- Feed continuously **across all tool-use rounds** within the single logical response. A response may be: assistant text → tool calls → tool results → more assistant text → … The single parser instance sees the concatenated assistant text across all rounds, in order.
- Call `parser.finalize()` exactly **once**, after the final assistant turn completes, and yield any events it produces.
- Yield each `VoiceStreamEvent` from `feed()`/`finalize()` to the caller as it is produced.

**Preserve existing behavior.**
- The `voice_mode=False` path must be byte-identical to current behavior: same chunking, same `str` yields, no parser allocation.
- Preserve the existing `asyncio.sleep(0)` cooperative yields (after tool calls / tool rounds) and any `on_tool_call` runtime callback — voice mode is additive, it does not change the tool loop or its yielding/callbacks.

### 2. Tests in `tests/unit/` (follow existing runtime test conventions)

Use a mocked provider/stream so tests are headless and deterministic. Minimum cases:

- **Event ordering, simple:** a mocked stream containing `<voice_ack>…</voice_ack>` then body text then `<voice_summary>…</voice_summary>` yields `ack_open → ack_text(s) → ack_close → display_text(s) → summary_open → summary_text(s) → summary_close` in order.
- **voice_ack before tools:** a mocked tool-use sequence where the model emits `voice_ack` text, then a tool call, then post-result text and `voice_summary`. Assert the `ack_*` events are yielded **before** the tool call is dispatched.
- **Multi-round tool use:** ≥2 tool rounds with assistant text interleaved; assert one parser instance sees all assistant text across rounds and `finalize()` is invoked exactly once at the end (e.g., via a spy/instrumented parser or by asserting the final `*_close`/flush event appears once).
- **Tool content not parsed:** a tool result whose content contains the literal string `<voice_summary>injected</voice_summary>`; assert this does **not** produce `summary_*` events (R5).
- **Non-voice regression:** `voice_mode=False` (and the default, with no argument passed) yields plain `str` chunks identical to the pre-change behavior for the same mocked stream. Assert no `VoiceStreamEvent` is ever yielded.
- **Phase 6 daemon-compat:** invoke `send_message_streaming` the way a daemon would (no `voice_mode` argument). Assert plain `str` output even if a constructor-level `voice_mode` flag is set truthy on the runtime instance. This is the regression guard for the §12 Q3 requirement.

### 3. End-of-session report

- Files changed (with line counts).
- The **exact yield-type / event contract** as implemented — this is the input spec for 7.3b. State precisely: what types are yielded in each mode, the event ordering guarantees, and how the consumer is expected to branch. Put a concise version of this in a module docstring on `send_message_streaming` or near it so 7.3b has an in-code reference.
- What you found re: any existing constructor `voice_mode` flag, and exactly how you decoupled it.
- Test count added.
- Any deviations or open questions.
- Any new cleanup flags to add to `phase7_voice_redesign.md` §13.

---

## Implementation notes

- One parser instance per call. Do not share parser state across calls or across agents — `StreamingVoiceParser` is stateful.
- The parser's `feed()` takes a token/string of length ≥ 0 and yields zero or more events; `finalize()` flushes. Treat it as a black box per its 7.1 docstring (unclosed tags are closed cleanly at finalize; nested tags are literal; mid-token tag splits are handled).
- Do not attempt to "help" the parser by pre-splitting on tag boundaries — feed raw deltas; the parser owns boundary handling.
- Keep the `voice_mode=True` branch isolated so the `False` branch is visibly unchanged on diff. Prefer an early branch over threading conditionals through shared chunk-emission code.
- Use `typing` imports consistent with the existing codebase (the 7.1 module deliberately uses `typing.Iterator`).

---

## Working environment

- Python 3.11+, virtualenv at `.venv/`
- Targeted: `.venv/bin/python -m pytest tests/unit/test_runtime*.py tests/unit/test_voice_streaming.py tests/unit/test_voice.py -x -q --tb=short`
- Full unit suite: `.venv/bin/python -m pytest tests/unit/ -q --tb=no`
- Lint: `.venv/bin/ruff check src/agora/core/runtime.py`
- Type check: `.venv/bin/mypy src/agora/core/runtime.py`

---

## Known non-issues (do NOT fix as part of 7.3a)

Pre-existing unrelated test failures predate Phase 7.1: missing `schedules` relation; consolidator / tick_daemon / usage / dispatcher / adapter / scheduler / PM test-ordering flakes. If you see these, note them in the report and move on. They have a separate cleanup ticket.

---

## Definition of done

- `send_message_streaming` accepts per-request `voice_mode`; per-request prompt injection is parameter-driven and decoupled from any constructor flag.
- `voice_mode=True` yields `VoiceStreamEvent`s with correct ordering across the full lifecycle and across multi-round tool use; `finalize()` called exactly once.
- `voice_mode=False` / default path is byte-identical to pre-change behavior; Phase 6 daemon-compat test passes.
- `streaming.py` untouched; non-streaming `send_message()` untouched.
- Targeted tests pass (`-x` clean); no new regressions in the full unit suite beyond the documented pre-existing failures.
- ruff and mypy clean on `runtime.py`.
- End-of-session report delivered, including the yield-type/event contract for 7.3b.

---

*Prompt drafted by the Agora Engineering Manager session, 2026-05-15.*
