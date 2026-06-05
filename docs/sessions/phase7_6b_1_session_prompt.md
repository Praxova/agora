# Phase 7.6b-1 — GUI Control Surface

**Target session:** Claude Code
**Project:** Agora at `/home/alton/projects/agora/`
**Sub-phase:** 7.6b-1 of the Phase 7 voice redesign (first of a 2-session split for 7.6b)
**Estimated effort:** 1 session
**Predecessor:** 7.5 + 7.6 protocol spec; 7.6a-1 is **NOT** a hard dependency (7.6b-1 doesn't talk to the audio service yet)
**Successor:** 7.6b-2 (GUI ↔ audio service integration)
**Parallels with:** 7.6a-1 (audio service scaffolding). Both bind to the protocol spec; no code dependency between them.

---

## Required reading (in order, before writing any code)

1. `docs/phase7_voice_audio_protocol.md` — for context on what the toggle's "open-mic" state will eventually drive. Read in full; it's short.
2. `docs/phase7_voice_redesign.md` — **§8 (Voice Mode UX in the GUI)** in full; §11 7.6b entry.
3. `src/agora/ui/widgets/chat_widget.py` — the chat widget. Read the toolbar / mic button code (Phase 5 push-to-talk wiring) and the `_stream_message` / streaming-request construction path. Find the spots where the existing PTT path lives (it must stay wired). The 7.3b changes that route `voice_mode` per-call are at `_ensure_runtime` (around line 917 before 7.3b) and the streaming dispatch — read those too.
4. `src/agora/ui/` directory — locate where GUI preferences are stored (likely `preferences.py` or a settings widget). If preferences live in a different file, conform to that pattern.
5. Phase 5's PTT mode: how the existing mic button presents itself and how its state flows through. **The Phase 5 PTT path stays. Do not regress it.**

After reading, confirm in your first response that you understand:

- This sub-phase is **GUI-only**. No code talks to the audio service; that's 7.6b-2.
- The mic button becomes **three-state**: off / PTT (Phase 5) / open-mic (Phase 7). The PTT state preserves the existing Phase 5 behavior verbatim. The open-mic state records a preference and sets `voice_mode=true` on the per-call streaming parameter, but the audio service is NOT yet involved.
- The "voice tag display preference" is a **single global GUI setting**, not per-agent (locked Q6 from the 7.6 design discussion).
- Per-agent voice mode state persists across sessions. Where it persists (the existing per-agent GUI prefs store) and how (key shape) follows established convention.

Then proceed.

---

## Goal

After 7.6b-1:

- Each chat widget has a three-state mic toggle: off → PTT → open-mic → off (cycle). Visual states match design §8: crossed-out / mic+PTT-badge / pulsing.
- The per-agent voice mode state (off/PTT/open-mic) persists across GUI restarts.
- The GUI has a global "show voice tags" preference (default: off). When enabled, ack/progress/summary content renders in a subtle muted-italic style in the chat bubble. When disabled, tag content is hidden (current 7.3b behavior).
- The streaming request construction passes `voice_mode=True` to `send_message_streaming()` when the toggle is in either PTT or open-mic state. (PTT also drives the existing Phase 5 audio path; open-mic eventually drives 7.6b-2's WebSocket client.)
- Unit tests cover the toggle states, persistence, voice_mode wiring, and tag display preference.

What 7.6b-1 does NOT do:

- Talk to the audio service (`ws://127.0.0.1:8003/control`) — that's 7.6b-2.
- VU meter widget, speaking indicator — 7.6b-2.
- Subprocess management of the audio service — 7.6b-2.
- Reconnect logic, status display polish — 7.6b-2.
- Any change to the Phase 5 PTT audio path (preserve verbatim).

---

## Locked decisions

- **Three-state cycle order:** off → PTT → open-mic → off. The cycle order is the user-visible interaction; clicking the mic button advances by one. Documented in §8; lock it here so 7.6b-2 doesn't re-litigate.
- **Voice tag display: global preference, not per-agent.** Locked Q6 from the 7.6 design discussion. Reason: "show voice tags everywhere" is the user intent; per-agent confuses the toggle with agent identity.
- **Per-agent voice mode persistence.** Each agent has its own remembered mode (off/PTT/open-mic). Persisted in the existing per-agent GUI prefs store. Default for new agents: off.
- **voice_mode wiring stays request-scoped.** No regression of 7.3b: the GUI passes `voice_mode` per-call, NOT via a runtime constructor flag. PTT and open-mic both set the per-call parameter; the difference between them is what audio path the GUI uses (PTT = Phase 5, open-mic = future WebSocket client).
- **Tag display rendering:** muted italic in the chat bubble. Specific styling (color, font-size delta) is a UX choice; conform to the existing "subtle informational text" style in the chat widget if there's a precedent (e.g., tool indicators).
- **No new top-level settings widget.** Add the "show voice tags" toggle to wherever existing GUI prefs live. If no existing prefs UI, add a single menu-item toggle under the View or Settings menu; do not create a dialog.

---

## Out of scope

- Audio service WebSocket client (7.6b-2).
- VU meter widget (7.6b-2).
- Agent-speaking visual indicator (7.6b-2).
- Subprocess management (7.6b-2).
- Modifying `src/agora/voice/` (Phase 5 fallback — stays as-is).
- Modifying `src/agora/voice_shim/` (7.4 work).
- Modifying `src/agora/voice_audio/` (7.6a work).
- Bulk-adding `voice:` sections to agent YAMLs — separate hygiene pass before 7.7 (open §13 flag).
- Voice ID selection per agent (deferred; 7.6b-2 may need to surface a single default but a real picker is post-Phase-7).

---

## Deliverables

### 1. Three-state mic button in `chat_widget.py`

- Replace the current binary mic button with a three-state version.
- States: `OFF`, `PTT`, `OPEN_MIC`. Use an enum, not magic strings.
- Click handler cycles `OFF → PTT → OPEN_MIC → OFF`.
- Visual: distinct icon/style per state. Match design §8 table:
  - `OFF` — crossed-out mic
  - `PTT` — mic with a "P" or "T" badge (subtle, accessible label "Push to Talk")
  - `OPEN_MIC` — mic with a pulse animation OR a steady "active" color (the pulse is the design goal but a steady color is acceptable for 7.6b-1; 7.6b-2 can promote to a pulse driven by `mic_level`).
- Tooltip text reflects current state.
- The `OPEN_MIC` state in 7.6b-1 should show some user-facing indication that audio routing isn't fully wired (e.g., the icon styled as "open-mic preference recorded" but not "open-mic live") — a small detail that prevents a user from thinking the toggle is broken when nothing happens to their audio yet. 7.6b-2 promotes it to the live state.

### 2. Per-agent voice mode state, persisted

- Per chat widget: state is keyed by `agent_id`.
- Read on chat widget init; default to `OFF` if no key present.
- Write on every state change.
- Existing GUI preference store is the persistence layer; find it via grep for whatever the chat widget already uses for per-agent state (window geometry, recent attachments, etc.).
- Tests: open chat widget for agent A, set to OPEN_MIC, close, reopen, verify OPEN_MIC restored.

### 3. Global "show voice tags" preference

- A single bool, persisted in the global GUI prefs (not per-agent).
- Default: `False` (hidden — matches current 7.3b behavior).
- Exposed via a menu toggle (the Settings or View menu — wherever existing global toggles live; if none exist, add a "View → Show voice tags" entry).
- When `True`: ack/progress/summary content from the streaming voice events is rendered in the chat bubble in **muted italic** style. Specifically:
  - Ack text appears as a subtle prefix line in the bubble (one line above the main content), italic + lighter color.
  - Progress text appears inline as italic interjections at the point of their emission.
  - Summary text appears as a subtle suffix line, italic + lighter color.
- When `False`: ack/progress/summary content is dropped before reaching the bubble (the existing `InertVoiceSink` already does this — verify it still does after this change; you may need to route the events to a renderer instead of `InertVoiceSink` when the preference is on).

### 4. voice_mode wiring on streaming requests

- The chat widget's streaming-call construction (the path that invokes `runtime.send_message_streaming(...)`) sets `voice_mode=True` when the toggle is in PTT OR OPEN_MIC.
- This is the locked 7.3b shape — per-request parameter, not constructor flag.
- The PTT-specific audio routing (Phase 5: capture via mic button hold, transcribe via Whisper, send transcript as user text) stays unchanged.
- The OPEN_MIC path in 7.6b-1 has no audio routing yet (that's 7.6b-2). The text-based path through the chat widget still works exactly as today — the user can type a message, see it streamed back with `voice_mode=True`, and the chat bubble respects the new tag display preference.

### 5. Tests under `tests/unit/test_chat_widget_voice_toggle.py`

(Or alongside whatever existing chat widget tests live.)

- `test_mic_toggle_initial_state_is_off`
- `test_mic_toggle_cycles_off_to_ptt_to_open_mic_to_off`
- `test_mic_toggle_state_persisted_per_agent`
- `test_mic_toggle_state_loaded_on_widget_init`
- `test_voice_mode_passed_to_send_message_streaming_when_ptt`
- `test_voice_mode_passed_to_send_message_streaming_when_open_mic`
- `test_voice_mode_NOT_passed_when_off`
- `test_show_voice_tags_default_false`
- `test_show_voice_tags_persisted_globally`
- `test_ack_content_hidden_when_show_voice_tags_off`
- `test_ack_content_rendered_italic_when_show_voice_tags_on`
- (Similar for progress + summary.)

The chat widget tests in this codebase tend to be light because of Qt's test-harness friction; mock at the `QWidget` / `QToolButton` boundary where possible. Use `pytest-qt` if it's already a dev dep; do not add it as a new dep.

### 6. Manual verification checklist in the report

- Launch the GUI. Open a chat widget for any agent. Click the mic button. Observe three-state cycle. Each state's visual is distinct enough to read at a glance.
- Set agent A to OPEN_MIC, close the GUI, relaunch, open agent A's chat widget; verify OPEN_MIC restored.
- Set agent B to PTT; verify PTT-hold-to-talk still works (Phase 5 fallback unchanged).
- Toggle "Show voice tags" on. Send a message to a voice-enabled agent. Verify ack appears italic-muted in the bubble; verify summary appears italic-muted in the bubble.
- Toggle off; verify ack and summary disappear from the bubble.

### 7. End-of-session report

- Files modified with line counts.
- Where the persistence layer lives (key shapes, file path).
- A screenshot or ASCII representation of the three-state mic button.
- Manual verification checklist (see #6) with PASS/FAIL per step.
- Any spec or design-doc edits required (unlikely — this sub-phase is GUI work, the protocol spec is untouched).

---

## Implementation notes

- **Don't fight Qt's signal/slot pattern.** The mic button click → toggle state → update visual is the canonical signal/slot chain. Use it.
- **The PTT path is sacred.** It's the Phase 5 fallback the seed explicitly lists as "do not remove". Surface area: the existing mic-button-hold gesture, the existing Whisper transcribe call, the existing send-as-user-text. Don't refactor any of it as part of the three-state change — wrap, don't rewrite.
- **The "open-mic preference recorded but not yet live" message.** Resist the urge to make this elaborate. A tooltip suffix or a small status-bar line is fine. 7.6b-2 will promote the open-mic state to the live audio path; until then, the UX needs to be honest about what it does.
- **`InertVoiceSink` may need to gain a "render mode" alternative.** Currently it returns `None` for voice content (per 7.3b structural guard against tag leakage). With the preference toggle, voice content may need to render. The cleanest path is: keep `InertVoiceSink` for the `False` case; introduce a sibling `RenderedVoiceSink` (or similar) that returns formatted strings for the `True` case. The chat widget picks the sink at construction time based on the preference. Both still maintain the "voice content NEVER leaks into the bubble unintentionally" guarantee.
- **Avoid CSS-style refactoring.** If the chat bubble's "subtle informational text" style already exists (for tool indicators or similar), reuse it. If not, add a single small style helper; don't overhaul the bubble's rendering.

---

## Working environment

- Same as 7.5 / 7.6a-1.
- The GUI launches via `agora gui`. Manual verification needs the GUI binary.
- No Unmute Docker stack needed for this sub-phase. No audio service needed.

---

## Known non-issues (do NOT fix)

Same pre-existing baseline: `test_attachments`, `test_consolidator`, `test_tick_daemon`, `test_usage`.

---

## Definition of done

- Three-state mic toggle implemented and cycling correctly.
- Per-agent state persists across GUI restarts.
- Global "show voice tags" preference persists; default off; toggle renders/hides ack/progress/summary content in the bubble.
- `voice_mode=True` flows on PTT and OPEN_MIC states; `False` on OFF.
- Phase 5 PTT audio path verified working (manual checklist).
- Unit tests green; new tests under `tests/unit/test_chat_widget_voice_toggle.py` (or co-located).
- `make lint` clean.
- A discrete commit lands.
- End-of-session report includes the manual verification checklist with PASS/FAIL results.

---

*Prompt drafted by the Agora Engineering Manager session, 2026-06-05.*
