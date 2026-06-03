# Phase 7.3b — Chat Widget: Event-Driven Voice Consumer

**Target session:** Claude Code
**Project:** Agora at `/home/alton/projects/agora/`
**Sub-phase:** 7.3b of the Phase 7 voice redesign (second half of the 7.3 split)
**Estimated effort:** 1–2 sessions (Qt event-loop coordination is the hard part)
**Predecessor:** 7.3a (runtime per-request `voice_mode` + `VoiceStreamEvent` emission) — **must be merged and validated before starting this**
**Successor:** 7.4 (voice shim), 7.6b (open-mic UX) — not this sub-phase

---

## Required reading (in order, before writing any code)

1. The **7.3a end-of-session report** and the in-code yield-type / event-contract docstring it produced. This is the authoritative input spec for what `send_message_streaming(voice_mode=True)` yields and how to branch.
2. `docs/phase7_voice_redesign.md` — section 6 (Streaming Pipeline), section 8 (especially "Voice Mode UX in the GUI" and the "Voice Mode Scope: Agent-Level UX, Request-Level API" subsection), section 10 (the cleanup flag stating the non-voice chat-widget path must remain behaviorally identical). The §8 "Voice Tag Display" note is relevant for the inert sink rendering choice.
3. `src/agora/voice/streaming.py` — the **frozen** parser, for the `VoiceStreamEvent` type/field reference only. Do not modify.
4. `src/agora/ui/widgets/chat_widget.py` — the current streaming consumer, including the post-hoc `parse_voice_summary(full_response)` call (historically around lines 1141–1151; **locate the actual current site** — line numbers drift), how the streaming loop renders deltas into the chat bubble, and where any existing per-agent voice toggle/preference state lives (Phase 5 had a per-agent voice mode toggle).

After reading, confirm in your first response that you understand:
- The `VoiceStreamEvent` contract from 7.3a and the **type-branch** rule (`str` vs `VoiceStreamEvent`)
- That the non-voice path must remain **behaviorally identical**
- That **7.3b adds no audio** — voice events go to an inert/observable sink only (locked decision Q3 below)

Then proceed.

---

## Goal

Replace the post-hoc `parse_voice_summary(full_response)` consumption with an **event-driven** consumer that handles `VoiceStreamEvent`s as they arrive during streaming. Wire the GUI's per-agent voice preference through to the per-request `voice_mode` argument at the call site. Keep the non-voice path identical.

---

## Locked decisions (do not relitigate)

- **Q3 — inert sink, no audio.** Voice events (`ack_*`, `progress_*`, `summary_*`) route to an **observable but silent** sink in 7.3b. No Kokoro, no Unmute, no TTS of any kind — the shim (7.4) and audio service (7.6) do not exist yet. Recommended sink: log the events at `DEBUG` and accumulate the per-channel text; optionally render the spoken text in the subtle "this was spoken aloud" style described in §8 "Voice Tag Display" (smaller / italic / muted) **without** any audio call. The point of 7.3b is provably-correct event routing, not sound. Audio lands in a later sprint.
- **Type-branch.** When the request is non-voice the runtime yields `str`; the widget's existing rendering path handles it unchanged. When voice, the runtime yields `VoiceStreamEvent`; branch on type.
- **Per-request flag, GUI-translated.** The GUI keeps its per-agent voice preference as UX state. The widget passes `voice_mode` **explicitly per call** into `send_message_streaming`. It must **not** set voice mode via a runtime constructor flag (Phase 6 daemon-compat — see 7.3a).

---

## Out of scope (do NOT touch)

- `src/agora/core/runtime.py` — done in 7.3a. Consume its contract; do not modify it.
- `src/agora/voice/streaming.py` — frozen.
- The three-state mic toggle UI / VU meter / open-mic UX — that is **7.6b**. 7.3b only routes the *existing* per-agent voice preference into the per-call argument and consumes events into an inert sink. Do not build new mic UI here.
- Any TTS / audio / WebSocket / shim work — 7.4 and later.
- `parse_voice_summary` itself — frozen at 7.1; it remains for the non-voice-mode auto-read path. You are replacing the *chat widget's interactive-streaming use* of it, not deleting the function.

---

## Deliverables

### 1. Modified `src/agora/ui/widgets/chat_widget.py`

**Event-driven consumer.** Locate the streaming loop and the current post-hoc `parse_voice_summary` site. For a voice-mode request, iterate the `VoiceStreamEvent`s as they arrive:
- `display_text` → render into the chat bubble incrementally, exactly as plain text is rendered today.
- `ack_open` / `ack_text` / `ack_close`, and the `progress_*` and `summary_*` equivalents → the inert sink: log at `DEBUG` with the channel, accumulate the channel text, and (optionally, per §8) render the accumulated spoken text in the muted/italic "spoken aloud" style. **No audio.**
- The voice tag *content* must not leak into the chat bubble — the parser already separates it (only `display_text` carries bubble content), but add an assertion/guard or a test confirming tag content never reaches the bubble.

**Non-voice path identical.** When the request is non-voice, the runtime yields `str`. The widget's existing rendering must be **behaviorally identical** to today — same incremental rendering, same finalization, same auto-read behavior if the user later clicks the speaker icon (that path still uses the frozen `parse_voice_summary`). Branch on yielded type; do not route non-voice output through the new event consumer.

**Per-request flag wiring.** Locate where the widget constructs the `send_message_streaming` call and where the per-agent voice preference currently lives. Pass `voice_mode=<per-agent preference>` explicitly as the per-call argument. **The GUI must no longer pass `voice_mode=True` to the `AgentRuntime` constructor — it should default to `False` and the preference travels per-call only.** This closes the latent non-streaming footgun documented in §13 of `docs/phase7_voice_redesign.md` (and is the practical reason that §13 flag exists). Note in your report exactly where the constructor argument was removed.

**Qt/asyncio discipline.** Follow the established patterns:
- Bridge async iteration to Qt via the existing `asyncio.ensure_future` / `QtAsyncio` approach used elsewhere in the widget.
- No blocking modal dialogs inside async methods (the known "Cannot enter into task" hazard).
- Preserve cooperative yields so the GUI does not freeze during long agent runs.
- The event consumer must not block the Qt event loop.

### 2. Tests / verification

- If the event-routing logic can be factored into a pure, headless helper (e.g., a function/class that maps an event stream → (bubble text, inert-sink records)), unit-test that helper in `tests/unit/` with the 7.3a contract: correct display vs spoken separation, voice content never in bubble, ordering preserved.
- The Qt-coupled glue is hard to unit-test; provide a short, explicit **manual verification checklist** in the report (e.g., "send a prompt to a voice-enabled agent; confirm bubble shows only display text; confirm DEBUG log shows ack/summary events with expected content; confirm a non-voice agent's bubble is visually identical to before").
- Any existing chat-widget tests must continue to pass unchanged (non-voice behavioral-identity guarantee).

### 3. End-of-session report

- Files changed (with line counts).
- Exactly where the per-agent preference lives and how it is now passed per-call.
- What the inert sink does and where its output is observable.
- Confirmation that the non-voice path is behaviorally identical, and how you verified it.
- Manual verification checklist (since GUI is hard to autotest).
- Any deviations, open questions, or new §13 cleanup flags.

---

## Implementation notes

- The simplest robust design: a small consumer object that, given the yielded item, branches `isinstance(item, VoiceStreamEvent)` vs `str`. Keep it readable; this is the seam future audio (7.4+) plugs into, so a clean event-dispatch shape pays off later.
- Do not pre-judge audio needs. 7.3b's sink is deliberately dumb. Resist adding hooks "for later" beyond a clean dispatch point — 7.4 will define the real audio routing.
- The non-voice path is the safety contract. When in doubt, change less. If a refactor would touch shared rendering code, prefer adding a branch over modifying the shared path.

---

## Working environment

- Python 3.11+, virtualenv at `.venv/`
- Targeted: `.venv/bin/python -m pytest tests/unit/ -k "voice or chat_widget" -x -q --tb=short`
- Full unit suite: `.venv/bin/python -m pytest tests/unit/ -q --tb=no`
- Lint: `.venv/bin/ruff check src/agora/ui/widgets/chat_widget.py`
- Type check: `.venv/bin/mypy src/agora/ui/widgets/chat_widget.py`

---

## Known non-issues (do NOT fix as part of 7.3b)

Same pre-existing unrelated failures listed in the 7.3a prompt (schedules relation; consolidator / tick_daemon / usage / dispatcher / adapter / scheduler / PM ordering flakes). Note if seen; do not fix.

---

## Definition of done

- Chat widget consumes `VoiceStreamEvent`s event-driven during streaming; voice content routed to an inert observable sink; **no audio**.
- `display_text` renders into the bubble incrementally; voice tag content never appears in the bubble (guarded/tested).
- Non-voice path behaviorally identical; existing chat-widget tests pass unchanged.
- Per-agent voice preference passed as the per-call `voice_mode` argument; no constructor-flag coupling.
- `runtime.py` and `streaming.py` untouched.
- ruff and mypy clean on `chat_widget.py`; no new regressions beyond documented pre-existing failures.
- End-of-session report delivered with the manual verification checklist.

---

*Prompt drafted by the Agora Engineering Manager session, 2026-05-15.*
