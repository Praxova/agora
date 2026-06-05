# Phase 7.6a-2 — Audio I/O Service Hardening

**Target session:** Claude Code
**Project:** Agora at `/home/alton/projects/agora/`
**Sub-phase:** 7.6a-2 of the Phase 7 voice redesign (second of a 2-session split for 7.6a)
**Estimated effort:** 1 session
**Predecessor:** 7.6a-1 (audio I/O service scaffolding) — must be merged first
**Successor:** 7.7 (E2E testing) — but 7.6b-2 can land between if convenient
**Parallels with:** none — 7.6a-2 depends on 7.6a-1 and may surface protocol refinements that affect 7.6b-2.

---

## Required reading (in order, before writing any code)

1. `docs/phase7_voice_audio_protocol.md` — the contract, especially **§5** (event cadence), **§6** (lifecycle), **§7** (error codes), **§8** (service ↔ Unmute reconnect strategy), and **§12 open items** (transcript event shape verification — this sub-phase closes that item).
2. `docs/phase7_voice_redesign.md` — §3 (data flow, especially what Unmute actually sends down the wire), §11 7.6a entry, §12 R1 (Unmute version pinning — relevant when verifying Unmute's payload shape against the pinned commit).
3. The 7.6a-1 implementation that just landed — `src/agora/voice_audio/` package and the report from the 7.6a-1 session. Read every file you'll modify (`unmute_client.py`, `audio_io.py`, `session.py` especially).
4. Kyutai upstream's **`unmute/realtime_protocol.py` (or equivalent)** in the operator's clone at `${AGORA_UNMUTE_REPO_DIR}` (pinned commit `4f1e394...` per `docker-compose.unmute.yml` header). This is the ground truth for the actual transcript/speaking payload shape; the spec's §12 open item explicitly defers this to 7.6a-2.

After reading, confirm in your first response that you understand:

- This sub-phase **hardens** what 7.6a-1 scaffolded. The package layout, the protocol surface, the CLI, the test patterns are all there; you're filling in real behavior on top.
- Three things land in 7.6a-2: **reconnect with backoff**, **real mic_level cadence at 30 Hz**, and **verified Unmute payload sourcing** (transcript + speaking edges).
- The spec is still authoritative. If Unmute's real payload shape requires a spec change (e.g., transcript needs additional fields), update the spec **first**, then implement.
- One **integration test** against the live Unmute stack must land. Manual checklist in DEPLOYMENT.md was good enough for 7.5; 7.6a-2 promotes the verification to a runnable test (skipped gracefully when the stack isn't up).

Then proceed.

---

## Goal

After 7.6a-2:

- The audio service reconnects to Unmute indefinitely with exponential backoff, per protocol §8. Status events emit `reconnecting` with `attempt` counter; backs off to 30 s cap; resets on success.
- `mic_level` events emit at ~30 Hz (drift OK, ±20% acceptable) with real RMS energy from live mic input.
- `speaking` events emit edge-triggered from the real TTS audio path (Unmute → audio service → speakers): `true` when playback begins, `false` when it ends.
- `transcript` events emit from Unmute's real STT payloads, with verified `text` / `final` field shape per upstream.
- Integration test under `tests/integration/test_voice_audio_e2e.py` runs against a live Unmute stack + voice shim; verifies a synthetic command round-trips end-to-end (mocked LLM call inside the shim, real audio path).

What 7.6a-2 does NOT do:

- GUI work (7.6b).
- Latency tuning or compliance measurement (7.7).
- Auth on the GUI ↔ audio-service WebSocket (deferred indefinitely).
- Multi-session support (one session at a time is the design).

---

## Locked decisions

The locked decisions from 7.6a-1 carry over verbatim. Two additional 7.6a-2-specific locks:

- **Reconnect strategy:** exponential backoff at 1 s, 2 s, 4 s, 8 s, 16 s, 30 s (cap), repeating 30 s thereafter. No retry cap — retry indefinitely. Reset to 1 s on a successful connection. Emit `status(connection="reconnecting", attempt=N)` on each failed attempt; emit `status(connection="connected", ...)` on success.
- **mic_level normalisation:** compute RMS over a 33 ms window, normalise to 0.0–1.0 using a fixed reference of full-scale int16 (32767). Do NOT auto-calibrate; if the value is consistently in 0.0–0.1 for a normal speaking voice, that's a real signal the user can act on (microphone gain too low). Don't paper over it.

---

## Out of scope

- GUI (7.6b).
- Latency telemetry beyond what's needed to verify reconnect timing (7.7).
- Auth.
- Voice tag display preference (7.6b-1).
- Subprocess management (7.6b-2).
- Voice-cloning sample handling (out of Phase 7 scope entirely; reach for it post-7.7 if there's appetite).

---

## Deliverables

### 1. Reconnect logic in `unmute_client.py`

Replace the 7.6a-1 stub behavior with:

- A `_supervisor` coroutine that owns the lifecycle of the Unmute WebSocket.
- On `connect()`: try to open; on success, emit connected status and start the send/recv loops.
- On any disconnect (clean or abrupt) while the session is active: emit `status(connection="reconnecting", attempt=1)` and start the backoff loop.
- The backoff loop tries the connect at 1 s, then doubles each failure to 30 s cap, then stays at 30 s. Each failed attempt emits a new `reconnecting` status with the incremented attempt counter.
- The supervisor exits cleanly when `Session.stop()` is called (cancellation propagates).
- The supervisor is **cancellation-safe**: a cancellation mid-backoff cleanly tears down without leaving file descriptors open.

Tests under `tests/unit/test_voice_audio.py`:

- `test_unmute_reconnect_backoff_progression` — fake transport that fails N times; verify the delays match 1, 2, 4, 8, 16, 30, 30, ... within ±100ms.
- `test_unmute_reconnect_resets_on_success` — fail twice, succeed, fail again; verify backoff returns to 1 s.
- `test_unmute_reconnect_emits_status_with_attempt` — verify the event sequence.
- `test_unmute_reconnect_cancelled_cleanly` — start the supervisor, trigger a `stop()`, verify no leaked tasks.

### 2. mic_level emitter wired to real RMS

In `audio_io.py`:

- The input PortAudio callback computes RMS over its 33 ms chunk, pushes a float onto an asyncio-bridged queue (via `call_soon_threadsafe`).
- The asyncio side drains the queue, emits `MicLevelEvent(level=...)` on the outbound event queue.
- Cadence: with 33 ms blocks at 24 kHz, that's ~30 Hz natural rate. No additional pacing needed.
- Normalisation: `min(1.0, rms / 32767.0)`. Clip at 1.0; do NOT auto-scale.

Tests:

- `test_audio_io_mic_level_cadence` — feed a synthetic 1-second sine wave at known amplitude; verify ~30 events emitted with consistent values within reasonable tolerance.
- `test_audio_io_mic_level_silence_is_near_zero` — feed silence; verify levels are < 0.01.
- `test_audio_io_mic_level_full_scale_clips_to_one` — feed full-scale samples; verify level == 1.0.

### 3. speaking edges from the real TTS playback path

In `audio_io.py` or `session.py` (whichever owns playback state):

- Track playback state: whether the output queue currently has audio queued or is feeding the speaker.
- Emit `SpeakingEvent(value=True)` on the rising edge (queue goes from empty → non-empty).
- Emit `SpeakingEvent(value=False)` on the falling edge after a debounce window (e.g., 200 ms of empty queue — TTS frames arrive in bursts; don't flap on inter-chunk gaps).
- Edge-triggered only. No 30 Hz spam.

Tests:

- `test_speaking_edge_rising` — feed audio chunks; verify exactly one `value=True` event.
- `test_speaking_edge_falling_after_debounce` — feed audio chunks, then nothing for >200 ms; verify exactly one `value=False` event.
- `test_speaking_no_event_on_brief_gap` — feed chunks with a 50 ms gap; verify no spurious `false` then `true`.

### 4. Transcript sourcing from real Unmute payloads

This is the spec's §12 open item.

**Process:**

1. Read upstream's `unmute/` source code (in the operator's clone) for whatever module sends transcript-shaped messages over the Unmute WebSocket. Document the actual field names + types.
2. If they match the spec's `transcript` event shape (`text`, `final`), implement and pass through. Done.
3. If they differ, **update `docs/phase7_voice_audio_protocol.md` first** to match the real upstream shape, then implement. Update §12 to mark the open item closed with a one-line reference to what was found.
4. Either way, the report explicitly calls out what upstream's actual payload looks like.

Tests:

- `test_transcript_partial_event_shape` — fake Unmute message with a partial transcript; verify event emitted with `final=false`.
- `test_transcript_final_event_shape` — same with final; verify `final=true`.
- (Use whatever upstream's actual message shape is — this is what step 1 above identifies.)

### 5. Integration test under `tests/integration/test_voice_audio_e2e.py`

- Tests are skipped gracefully if (a) the Unmute Docker stack isn't reachable on `localhost:8000`, (b) `AGORA_UNMUTE_REPO_DIR` isn't set, (c) the voice shim isn't reachable on `localhost:8002`. Match the skip pattern from `tests/integration/test_voice_shim_e2e.py`.
- **Test 1:** start the audio service in-process. Connect a WebSocket client. Send `start(agent_id="some-test-agent", voice_id="default")`. Verify the status events progress `connecting → connected`. Send `stop`. Verify `disconnected`.
- **Test 2:** start the audio service. Send `start` with an invalid `voice_id`; verify an `error(code="voice_unknown")` event arrives (and the connection stays open — error is not connection-fatal per protocol §7).
- Document that `make test-integration` or equivalent runs these; they are NOT part of the default `make test` run.

### 6. End-of-session report

- Files added/modified with line counts.
- The verified Unmute transcript payload shape (verbatim quote from upstream source) and how it maps onto the spec's `transcript` event. Any spec edits.
- Reconnect timing measurements from the unit tests (do they consistently match the 1/2/4/8/16/30 schedule?).
- The full text of the `agora voice-audio` standard log output when the Unmute stack is down (so a future debugger knows what "service can't reach Unmute" looks like).
- Whether the integration tests pass on Alton's RTX 5080 with the live stack — noted but not blocking (manual verification step).

---

## Implementation notes

- **Cancellation safety in the supervisor matters.** Use `asyncio.shield` sparingly — the right tool here is structured task management with `try / finally` for cleanup. Test the cancellation path explicitly.
- **The reconnect schedule shouldn't drift across long runs.** Use absolute deadlines (`monotonic() + delay`) rather than relative sleeps if pause/resume timing is critical. For 7.6a-2's spec (the schedule resets on success), relative sleeps are fine.
- **The debounce window for `speaking=False`** is a guess at 200 ms. If 7.7's testing surfaces a different value, change it then; don't tune blind now.
- **Don't read the entire Unmute source.** The realtime protocol is in one or two specific modules; find them via grep for `transcript` / `delta` / `text` and stop. The point is to verify shape, not understand all of Unmute.

---

## Working environment

- Same as 7.6a-1.
- The Unmute Docker stack should be running for integration test verification. Start instructions in `docs/DEPLOYMENT.md` "Voice Stack (Phase 7)" section.
- Voice shim should be running on `127.0.0.1:8002` (loopback default is fine — these tests don't traverse the bridge to a container).

---

## Known non-issues (do NOT fix as part of 7.6a-2)

Same pre-existing baseline: `test_attachments`, `test_consolidator`, `test_tick_daemon`, `test_usage`.

---

## Definition of done

- `unmute_client.py` reconnects per the spec; all four reconnect tests green.
- `mic_level` emits real RMS at ~30 Hz; cadence test green.
- `speaking` edge-triggered on real TTS playback; edge tests green.
- `transcript` events sourced from verified Unmute payload shape; spec updated if needed; §12 open item closed.
- `tests/integration/test_voice_audio_e2e.py` exists, gracefully skips when stack absent, passes when stack present.
- `make lint` + `mypy src/agora/voice_audio/` clean.
- A discrete commit lands cleanly.
- End-of-session report documents the verified Unmute payload shape (verbatim) and any spec edits.

---

*Prompt drafted by the Agora Engineering Manager session, 2026-06-05.*
