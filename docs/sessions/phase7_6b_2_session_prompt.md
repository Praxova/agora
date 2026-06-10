# Phase 7.6b-2 — GUI ↔ Audio Service Integration

**Target session:** Claude Code
**Project:** Agora at `/home/alton/projects/agora/`
**Sub-phase:** 7.6b-2 of the Phase 7 voice redesign (second of a 2-session split for 7.6b)
**Estimated effort:** 1 session
**Predecessor:** 7.6a-1 + 7.6b-1 must BOTH be merged first. 7.6a-2 NOT a hard dependency but recommended (real Unmute integration makes manual verification meaningful).
**Successor:** 7.7 (E2E testing + shim↔Unmute auth gap closure)
**Parallels with:** none — 7.6b-2 binds both sub-phases of 7.6 together.

---

## Required reading (in order, before writing any code)

1. `docs/phase7_voice_audio_protocol.md` — the protocol the GUI client will speak. Read in full.
2. `docs/phase7_voice_redesign.md` — §8 (Voice Mode UX, especially open-mic flow + interruption handling + speaking indicator), §11 7.6b entry.
3. The 7.6a-1 / 7.6a-2 implementation — `src/agora/voice_audio/`. Especially: the protocol module (event/command dataclasses), the `agora voice-audio` CLI entry, the loopback-bind safety check pattern.
4. The 7.6b-1 implementation — `src/agora/ui/widgets/chat_widget.py`. The three-state mic toggle, the per-agent persistence, the voice_mode wiring. **You build on top of all of this; you do NOT modify the toggle's cycle behavior or persistence shape.**
5. `src/agora/ui/main_window.py` or wherever GUI lifecycle (start/quit) lives — for subprocess management hooks.

After reading, confirm in your first response that you understand:

- The OPEN_MIC state from 7.6b-1 was "preference recorded but not live audio". This sub-phase **promotes it to live**: clicking the mic to OPEN_MIC starts an audio session via WebSocket; clicking back to OFF stops it.
- The GUI is the WebSocket **client**; the audio service is the server (per protocol §2). The GUI does NOT bind a port.
- The GUI manages the audio service lifecycle as a **subprocess**: launches it on first need if not already running; terminates it cleanly on GUI exit. Per the protocol's "audio service is independently runnable" principle, a pre-existing service (operator-started) should NOT be killed — only the GUI-launched instance.
- Reconnect logic mirrors the audio service's: 1/2/4/8/30 s backoff. No retry cap.
- All cross-thread / cross-event-loop coordination follows the established Qt-asyncio patterns: do NOT introduce new coordination primitives.

Then proceed.

---

## Goal

After 7.6b-2:

- Clicking the mic to OPEN_MIC starts a real audio session: the GUI launches `agora voice-audio` if not already running, opens a WebSocket to `ws://127.0.0.1:8003/control`, sends `start(agent_id, voice_id)`, and the user can speak. Clicking back to OFF sends `stop` and closes the WebSocket.
- A VU meter widget renders `mic_level` events as a small bar in the chat widget toolbar (or just below; UX choice).
- A "speaking" indicator (avatar pulse, bubble border highlight, or similar — pick one and document) reflects `speaking` events.
- `error` events surface to the user via the existing chat-widget status mechanism (the same place existing errors land; do not invent a new toast/notification system).
- `transcript` events with `final=true` display in the chat bubble as the user turn (as if the user had typed them). Partial transcripts may optionally render in a "what we hear so far" indicator; if uncertain, skip partial rendering — final is enough for a working flow.
- GUI subprocess management: `agora voice-audio` is launched on first OPEN_MIC engagement (if not already running on port 8003); terminated cleanly on GUI exit.
- Reconnection: if the WebSocket drops while OPEN_MIC is active, the GUI reconnects with backoff and re-sends `start` if needed.

---

## Locked decisions

- **GUI launches the audio service as a subprocess** only if no service is already listening on 8003 (detect via a TCP connect attempt). If a service is already listening, the GUI assumes it's operator-managed and does NOT launch a second one or terminate the existing one on quit.
- **The voice_id for `start`** comes from a placeholder default until the §13 YAML hygiene flag closes. For 7.6b-2: use a single hardcoded default voice (operator-configurable via env var `AGORA_DEFAULT_VOICE_ID` or similar; document the default). Per-agent voice picking is post-Phase-7.
- **Reconnect:** GUI side mirrors the audio service side — 1/2/4/8/16/30 s exponential backoff, indefinite retries, reset on success.
- **Speaking indicator:** pick **one** mechanism (avatar pulse OR bubble border highlight OR toolbar dot). Document which and why in the report. Avoid combining multiple — visual noise.
- **VU meter widget:** small, in or near the toolbar. NOT a full-bubble or full-window decoration. 16–32 px tall, ~80–120 px wide.
- **Transcript partial vs final:** for 7.6b-2, render only `final=true` transcripts as user-turn bubbles. Partial transcripts are received but ignored at the rendering layer. Document this — 7.7 may revisit.

---

## Out of scope

- Latency telemetry (7.7).
- Compliance / voice-tag emission rate measurement (7.7).
- Shim↔Unmute auth gap closure (7.7 — load-bearing, see open §13 flag).
- A general toast/notification system for errors (use existing chat-widget surfaces).
- Multi-voice-session support (one chat widget at a time can be OPEN_MIC; if another is already OPEN_MIC, the protocol's "newer connection supersedes" handles it from the audio-service side, but the GUI should additionally surface this — see deliverable #6).
- Modifying the protocol spec (if needed, surface it and we update).

---

## Deliverables

### 1. Audio service WebSocket client in the chat widget

A new module — e.g., `src/agora/ui/voice_client.py` — that owns the WebSocket to the audio service:

- One client per chat widget (each widget that activates OPEN_MIC gets its own).
- Connect on transition to OPEN_MIC; disconnect on transition away.
- Send `start(agent_id, voice_id)` immediately after connection establishes (the audio service's initial `status` event arrives first; the client sees `disconnected`/`connected` per spec §6 and acts accordingly).
- Handle inbound events on the asyncio loop; bridge to Qt via signals (the established Qt-asyncio pattern in this codebase).
- Outbound queue for commands (a coroutine running `send_command()`).
- Reconnect with 1/2/4/8/16/30 s backoff on disconnect; emit a Qt signal on each state change so the UI can display status.

### 2. VU meter widget

Small custom Qt widget (`src/agora/ui/widgets/vu_meter.py`):

- Renders a horizontal bar from 0.0 to 1.0.
- Updated via Qt signal from the voice client when `mic_level` events arrive (~30 Hz; Qt handles event coalescing if updates outpace paint).
- When the OPEN_MIC state is not active, the widget is hidden or grayed out.
- Color: green ramp from low to high; clip indicator (red tip) at >0.9.
- Test: feed levels 0.0, 0.5, 1.0; verify visual updates (rendering tests can be light — focus on the level → fill % math).

### 3. Speaking indicator

Pick ONE mechanism (see locked decisions) and implement:

- Driven by `speaking` events from the voice client.
- On `value=True`: indicator active.
- On `value=False`: indicator inactive.
- Tests: signal value=True, assert indicator state; signal value=False, assert cleared.

### 4. Transcript rendering as user-turn bubble

- On a `transcript(text, final=True)` event, render `text` as a new user-turn bubble in the chat widget. (Reuse the existing user-turn rendering path — do not introduce a separate "transcribed" style.)
- Partial transcripts (`final=False`) are received but not rendered. Drop them silently. (Optionally log at DEBUG.)

### 5. Error event surfacing

- On any `error` event from the voice client, surface to the user via the existing chat-widget status mechanism (whatever the chat widget already uses for streaming errors, tool errors, etc.). Use the error's `message` field as the human-readable text.
- The connection stays open; the user can continue or click OFF to stop.

### 6. Subprocess management

In the GUI's main lifecycle (`src/agora/ui/main_window.py` or `app.py`):

- On the first OPEN_MIC activation **anywhere in the GUI** (across all chat widgets): check whether something is listening on 127.0.0.1:8003.
- If yes: assume operator-managed; do NOT launch.
- If no: spawn `agora voice-audio` as a subprocess via `subprocess.Popen`. Track the PID.
- On GUI exit: if the audio service was GUI-launched, SIGTERM it and wait up to 5 s; SIGKILL if it doesn't exit.
- If the audio service was operator-managed (pre-existing): do nothing on GUI exit.
- Log every lifecycle decision: "voice-audio: launched as PID N", "voice-audio: operator-managed, not launching", "voice-audio: terminated PID N on GUI exit".

### 7. Status display polish

- Surface `status` events to the user in some lightweight way. The reconnection messages (`reconnecting`, attempt=N) should be visible — a status-bar line, a small text near the VU meter, or similar.
- Do NOT clutter the chat bubble area with these. They're operational, not conversational.

### 8. Concurrent OPEN_MIC handling

If two chat widgets are both in OPEN_MIC state simultaneously:

- The audio service supersedes the older connection (per protocol §2). The first chat widget receives a WebSocket close with code 4001.
- The first chat widget should react gracefully: log the supersede, revert its mic toggle to OFF visually, show a non-modal info message ("Voice mode handed off to <agent_name>").
- This is rare in practice (one human at a keyboard) but the handling should be defensive.

### 9. Tests

Under `tests/unit/test_voice_client.py` (and possibly `tests/unit/test_vu_meter.py`):

- `test_voice_client_sends_start_after_status_disconnected_event`
- `test_voice_client_reconnect_backoff_progression`
- `test_voice_client_reconnect_resets_on_success`
- `test_voice_client_emits_qt_signal_on_mic_level`
- `test_voice_client_emits_qt_signal_on_speaking_true_false`
- `test_voice_client_renders_final_transcript_drops_partial`
- `test_voice_client_surfaces_error_event_to_status_mechanism`
- `test_vu_meter_renders_level_as_fill_percent`
- `test_speaking_indicator_responds_to_signal`
- `test_subprocess_launched_when_no_service_listening`
- `test_subprocess_NOT_launched_when_service_already_listening`
- `test_subprocess_terminated_on_gui_exit_if_we_launched_it`

Most of these can use a fake audio service (small asyncio WebSocket server that emits canned events).

### 10. Manual verification checklist in the report

- Launch GUI (audio service not running). Activate OPEN_MIC for an agent. Verify: subprocess launched, status reaches "connected", VU meter responds to your voice, you can speak and see your transcribed text + agent response (text path).
- Activate OPEN_MIC. Kill the voice-audio process from another terminal. Verify: GUI shows reconnecting status. Restart the service. Verify: GUI reconnects, OPEN_MIC restored, audio works.
- Activate OPEN_MIC for agent A. Activate OPEN_MIC for agent B. Verify: agent A's mic toggle reverts to OFF, info message shows the handoff.
- Quit the GUI while OPEN_MIC is active. Verify: subprocess terminated cleanly; no orphans.
- Start `agora voice-audio` manually first. Launch GUI. Activate OPEN_MIC. Quit GUI. Verify: subprocess survives (operator-managed).

### 11. End-of-session report

- Files added/modified with line counts.
- Which speaking-indicator mechanism was chosen and why.
- Manual checklist results (PASS/FAIL per step).
- Reconnect timing measurements from unit tests.
- Any spec edits.
- Confirmation that PTT (Phase 5 fallback) path still works — explicit smoke against agent in PTT mode.

---

## Implementation notes

- **Qt-asyncio coordination.** Use the established pattern in this codebase — `asyncio.ensure_future` from a Qt slot, signals back to the Qt main thread on inbound events. Don't introduce `qasync` or other new bridges if not already used.
- **Don't block the Qt event loop.** Subprocess launch via `Popen` is fine (non-blocking). Subprocess termination via SIGTERM + 5 s wait should be on a worker thread or async task — don't block GUI quit.
- **The "operator-managed vs GUI-launched" distinction.** Track this with a single bool on the lifecycle manager. Don't try to detect it dynamically each time the GUI exits.
- **Concurrent OPEN_MIC handling** can be slightly racy in practice (both widgets enter OPEN_MIC in the same Qt tick). The audio service's supersede semantics handle correctness; the GUI's UI just needs to react gracefully when its client receives the 4001 close.
- **Voice ID default.** Add an env-var-overridable default (e.g., `AGORA_DEFAULT_VOICE_ID`) with a fallback to whatever the upstream Unmute voice library calls a sensible default. The hardcoded fallback + env override is enough; no need for a config file.

---

## Working environment

- Same as 7.5 / 7.6a / 7.6b-1.
- For manual verification, the full voice stack must be up: Postgres, voice shim, Unmute Docker stack (per DEPLOYMENT.md), plus the GUI.
- Note that the shim↔Unmute auth gap (open §13 flag) means real LLM round-trips will 401 until 7.7. For 7.6b-2 manual verification, the audio path can be exercised even if the LLM call ultimately fails — focus on the audio + WebSocket plumbing.

---

## Known non-issues (do NOT fix)

Same pre-existing baseline: `test_attachments`, `test_consolidator`, `test_tick_daemon`, `test_usage`.

---

## Definition of done

- OPEN_MIC state launches an audio session against the live audio service; OFF transitions stop it cleanly.
- VU meter widget renders mic_level events.
- Speaking indicator responds to speaking events.
- Final transcripts render as user-turn bubbles; partial transcripts are dropped.
- Error events surface to the user via existing status mechanisms.
- Subprocess lifecycle: GUI launches voice-audio when needed; respects operator-managed instances; terminates GUI-launched instances on exit.
- Reconnect with backoff works (unit + manual verified).
- Concurrent OPEN_MIC handoff between two chat widgets is graceful.
- PTT (Phase 5) path verified still works.
- Unit tests green; new tests under `tests/unit/test_voice_client.py` + sibling test files.
- `make lint` clean.
- A discrete commit lands.
- End-of-session report includes the full manual checklist with PASS/FAIL.

---

*Prompt drafted by the Agora Engineering Manager session, 2026-06-05.*
