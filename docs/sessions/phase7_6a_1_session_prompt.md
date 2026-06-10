# Phase 7.6a-1 — Audio I/O Service Scaffolding

**Target session:** Claude Code
**Project:** Agora at `/home/alton/projects/agora/`
**Sub-phase:** 7.6a-1 of the Phase 7 voice redesign (first of a 2-session split for 7.6a)
**Estimated effort:** 1 session
**Predecessor:** 7.5 (Unmute Docker stack) merged at `c838688`; protocol spec at `docs/phase7_voice_audio_protocol.md`
**Successor:** 7.6a-2 (audio I/O hardening — reconnect, real integration, mic_level cadence polish)
**Parallels with:** 7.6b-1 (GUI control surface). Both bind to the protocol spec; no code dependency between them.

---

## Required reading (in order, before writing any code)

1. `docs/phase7_voice_audio_protocol.md` — the joint contract this work implements. Read in full; it's short.
2. `docs/phase7_voice_redesign.md` — §3 (data flow, especially where the audio service sits), §11 7.6a entry, **§12 Q1** (locked: separate process; worker threads not asyncio; bounded queue; no async generators across the audio↔WebSocket boundary; Rust-portable design).
3. `src/agora/voice_shim/` — the 7.4 shim as a structural reference: how a standalone FastAPI/uvicorn service is laid out in this codebase, the loopback-safety check pattern, CLI entry shape (`src/agora/cli/voice_shim.py`), test fixture style.
4. `src/agora/voice/audio.py` — Phase 5's existing sounddevice work. Conventions for lazy import, callback patterns, audio data shapes. Do NOT modify this file; it serves the Phase 5 PTT path, which stays as a fallback.

After reading, confirm in your first response that you understand:

- This sub-phase is **scaffolding only**. The package exists, runs, accepts WebSocket connections, can be unit-tested with mocks — but does NOT reconnect, does NOT emit mic_level at the spec's 30 Hz, does NOT speak to a real Unmute instance. Those land in 7.6a-2.
- Audio I/O **must** live in worker threads, not asyncio coroutines. The boundary to the WebSocket layer is a bounded queue. This is the Rust-portability constraint from §12 Q1 — break it and the future Rust rewrite gets harder, not easier.
- The protocol spec is **load-bearing**. If something the spec demands doesn't fit the implementation, raise it in chat and update the spec — don't deviate silently.

Then proceed.

---

## Goal

Stand up `src/agora/voice_audio/` as a runnable, mockable, unit-tested skeleton. After 7.6a-1:

- `agora voice-audio` starts the service.
- A WebSocket client (test or GUI) can connect to `ws://127.0.0.1:8003/control`.
- The service accepts `start` / `stop` / `set_voice` / `ping` commands.
- The service emits `status` / `error` / `pong` events on demand, and a **stub** `mic_level` / `speaking` / `transcript` shaped per the spec (real cadence + sourcing comes in 7.6a-2).
- All units have tests using mocked sounddevice + mocked Unmute WebSocket.

What 7.6a-1 does NOT do (intentionally, deferred to 7.6a-2):

- Reconnect to Unmute with backoff (the spec's §8 behavior). 7.6a-1 connects once; on disconnect it emits `status(connection="disconnected")` and stops.
- Real `mic_level` RMS at 30 Hz from live audio. 7.6a-1 ships the **plumbing** (event shape, periodic emitter wired to the audio thread's queue), but the values may be placeholder until 7.6a-2 verifies cadence against real input.
- Real transcript / speaking sourcing from Unmute's actual payloads. 7.6a-1 wires the event types; 7.6a-2 verifies and pins the Unmute payload shape against the pinned upstream commit.
- Integration test against the running Unmute stack — 7.6a-2.

---

## Locked decisions (do not relitigate)

These are settled — see `docs/phase7_voice_audio_protocol.md` and `docs/phase7_voice_redesign.md` §12 Q1:

- **Audio service is the WebSocket server**; GUI is the client. Bind loopback `127.0.0.1:8003`. Single full-duplex JSON channel at `/control`. No auth in 7.6.
- **One GUI client at a time.** New connection supersedes the old (close old with `4001 superseded`); the session itself is preserved.
- **JSON text frames only.** Binary frames are reserved for a future extension and must NOT be sent.
- **Audio in worker threads, WebSocket in asyncio, bounded queue between.** The audio service is a hybrid: the Unmute WebSocket client + the local control WebSocket server live in asyncio; sounddevice callbacks run in PortAudio's native threads and pass PCM buffers through a `queue.Queue` (bounded) to a small bridge that pumps them into asyncio. Do NOT use async generators across that boundary. Do NOT try to make sounddevice async-aware.
- **Sample format:** PCM, 24 kHz, 16-bit, mono. Matches Unmute's expected ingest. (Phase 5's `voice/audio.py` uses 16 kHz for Whisper — different pipeline; do not unify.)
- **PortAudio backend:** rely on whatever sounddevice picks (PipeWire on Ubuntu 24.04). Device selection via `--input-device` / `--output-device` numeric or substring flags; no auto-detection magic.
- **CLI flag shape:** `agora voice-audio --host 127.0.0.1 --port 8003 --unmute-url ws://localhost:8000/ws --input-device <opt> --output-device <opt>`. Mirrors the shim's CLI style.
- **Loopback-safety check:** same pattern as `voice_shim/auth.py` — refuse to start on a non-loopback bind unless an env-var-driven escape hatch is set (`AGORA_VOICE_AUDIO_ALLOW_PUBLIC=1` is fine; no real auth in this sub-phase).
- **Protocol version:** implicit v1. Add a stub `hello` handler that tolerates `{"type":"hello","protocol_version":1}` as a no-op (responds with `hello_ack`), so a future v2 transition is clean.

---

## Out of scope

- Reconnection to Unmute (7.6a-2).
- Real mic_level cadence + speaking edges + transcript sourcing (7.6a-2 — wire the event shape now, source it for real then).
- Integration tests against the live Unmute stack (7.6a-2).
- Modifying anything in `src/agora/voice/` (Phase 5 fallback) or `src/agora/voice_shim/` (7.4 work).
- GUI work, subprocess management, VU meter widget, speaking indicator (7.6b).
- Authentication beyond the loopback-bind safety check (deferred indefinitely; protocol spec §10 has the extension shape).
- Voice tag display preference (7.6b-1).

---

## Deliverables

### 1. Package layout

```
src/agora/voice_audio/
├── __init__.py            # version + public symbols
├── server.py              # WebSocket server (asyncio); /control endpoint, dispatch, single-client guard
├── protocol.py            # Command + event dataclasses, JSON (de)serialisation, validation
├── unmute_client.py       # WebSocket client to Unmute backend (asyncio); send/recv loop with stub payloads
├── audio_io.py            # sounddevice integration in worker threads; bounded queue interface
├── session.py             # Session-state struct: agent_id, voice_id, connection-to-Unmute status, lifecycle methods
└── auth.py                # Loopback-bind safety check (mirrors voice_shim/auth.py)
```

Plus:

- `src/agora/cli/voice_audio.py` — Click subcommand mirroring `src/agora/cli/voice_shim.py` shape.
- `src/agora/cli/main.py` — bottom-of-file side-effect import: `from agora.cli import voice_audio as _voice_audio  # noqa: E402, F401`. Pattern is established; copy it.

### 2. Protocol module (`protocol.py`)

A typed surface for every command and event in `docs/phase7_voice_audio_protocol.md`:

- Dataclasses (frozen) for each command (`StartCommand`, `StopCommand`, `SetVoiceCommand`, `PingCommand`) and each event (`StatusEvent`, `MicLevelEvent`, `SpeakingEvent`, `TranscriptEvent`, `ErrorEvent`, `PongEvent`).
- `parse_command(raw_json: str) -> Command | ErrorResult` — strict on required fields, tolerant on unknown fields (forward-compat per spec §3). On parse failure, returns a structured error that the server translates into an `error` event (do NOT raise — the spec says errors are events, not connection-fatal).
- `event_to_json(event: Event) -> str` — emits the wire format.
- `Command` and `Event` as `Union[...]` aliases.

The spec is the source of truth; if any deliverable here disagrees with it, fix the spec first.

### 3. Audio I/O module (`audio_io.py`)

- Lazy import of `sounddevice` (same pattern as `voice/audio.py:_lazy_import_sounddevice`).
- An `AudioIO` class that owns input and output streams. Configurable input/output device, sample rate fixed at 24 kHz, mono, 16-bit.
- Input stream: PortAudio callback delivers chunks → push onto `input_queue: queue.Queue[bytes]` (bounded, ~50 frames). Backpressure: drop oldest on overflow with a counter (logged each second).
- Output stream: pulls from `output_queue: queue.Queue[bytes]` → PortAudio playback. Same backpressure shape.
- `start()` / `stop()` lifecycle methods. Threadsafe.
- For 7.6a-1: a **periodic level emitter** that computes RMS over the last 33 ms of input and pushes a `MicLevelEvent` shape onto an outbound asyncio queue at ~30 Hz. The actual value can be the real RMS or a placeholder; what matters is the cadence + plumbing exist. 7.6a-2 verifies.
- Worker threads, not asyncio. The bridge between the audio worker and the asyncio event loop is `asyncio.Queue` populated via `loop.call_soon_threadsafe` (or equivalent — `janus` is a fine import if you want it, but adding a dep is optional; the manual call_soon_threadsafe path keeps deps lean).

### 4. Unmute client (`unmute_client.py`)

- Single asyncio task that owns the WebSocket to Unmute (`ws://localhost:8000/ws` default).
- `connect()` opens the WebSocket; on success, emits a `StatusEvent(connection="connected", ...)` on the outbound event queue.
- `send_audio(pcm_chunk: bytes)` enqueues for sending to Unmute.
- `recv_loop()` reads Unmute messages; for 7.6a-1, accept any incoming frame and ignore content (the actual Unmute payload parsing is **7.6a-2's** job, per the spec's §12 open item). DO emit a stub `TranscriptEvent` and `SpeakingEvent` shape when a JSON frame arrives — even if the contents are placeholder — so the GUI can be wired against the shape.
- On `connect()` failure: emit `StatusEvent(connection="disconnected")` and an `ErrorEvent(code="unmute_unreachable", ...)`. NO retry in 7.6a-1.
- On mid-session disconnect: emit `StatusEvent(connection="disconnected")` and `ErrorEvent(code="unmute_disconnected", ...)`. NO retry in 7.6a-1.

### 5. Session module (`session.py`)

A small state-holder. Tracks current agent_id, voice_id, Unmute connection status. The control server delegates lifecycle to it.

- `start(agent_id, voice_id)` → wires up `AudioIO` + `UnmuteClient` + emitter; returns immediately, work continues in the background.
- `stop()` → tears down both.
- `set_voice(voice_id)` → updates the voice on the Unmute client (the actual upstream protocol message for voice change is 7.6a-2's verification target; for 7.6a-1, the call path exists and the voice_id is recorded).
- Idempotency rules per protocol spec §4 (e.g., `start` with the same agent_id + voice_id is a no-op + status emission; `stop` with no active session is a no-op).

### 6. Server module (`server.py`)

- aiohttp **or** websockets package — match what's already in the codebase if anything is there; otherwise prefer `websockets` for a pure WS server. (uvicorn + FastAPI is overkill for one endpoint without HTTP routes; reach for it only if there's an existing pattern.)
- One handler at `/control`. On new connection:
  1. Close any existing client connection with code `4001 superseded`.
  2. Track the new connection as the active one.
  3. Immediately emit a `StatusEvent` reflecting current `Session` state.
  4. Start a pump that drains events from the session's outbound event queue and writes them to the client.
  5. Read loop: each frame → `parse_command()` → dispatch to session → on parse failure, emit `ErrorEvent(code="invalid_command", ...)`; on unknown type, same.
- Single-client guard MUST be threadsafe / asyncio-safe; a race between two near-simultaneous connections shouldn't corrupt state.
- Clean shutdown on SIGTERM / SIGINT: close any client, stop session, exit.

### 7. CLI module (`src/agora/cli/voice_audio.py`)

Click subcommand mirroring `cli/voice_shim.py`:

- `agora voice-audio --host 127.0.0.1 --port 8003 --unmute-url ws://localhost:8000/ws --input-device <int|substring|None> --output-device <int|substring|None>`
- Calls `auth.assert_startup_safe(host)` before starting the server (refuse non-loopback bind unless `AGORA_VOICE_AUDIO_ALLOW_PUBLIC=1`).
- Wires the service together: `AudioIO`, `UnmuteClient`, `Session`, control server. Runs the server.
- `--help` text describes each flag in one line.

### 8. Tests

Place under `tests/unit/test_voice_audio.py`. Patterns mirror `tests/unit/test_voice_shim.py`:

- `test_protocol_parse_*` — every command type, valid + invalid + unknown-type + missing-fields.
- `test_protocol_event_serialise_*` — every event type round-trips.
- `test_server_supersedes_old_client_on_new_connection` — open a connection, open a second, verify the first gets `4001`, second is active.
- `test_server_initial_status_emitted_on_connect` — connect, assert first frame is a `status` event.
- `test_server_start_command_triggers_unmute_connect` — mock the Unmute client; verify `start` triggers `connect()` and a corresponding status emission.
- `test_server_set_voice_without_session_returns_error` — `not_started` code.
- `test_server_unknown_type_returns_error_does_not_close` — verify connection stays usable after.
- `test_audio_io_input_queue_backpressure` — overflow the queue; verify oldest is dropped + drop counter increments.
- `test_session_idempotent_start_stop` — calling `stop` on a stopped session is a no-op.
- `test_auth_loopback_bind_ok` / `test_auth_non_loopback_refused_without_env` / `test_auth_non_loopback_ok_with_env`.

Mock `sounddevice` at the module-level import boundary so the tests are headless and don't require an audio device. Mock the Unmute WebSocket via `websockets`' test helpers or an in-process `WebSocketServer` fixture.

### 9. End-of-session report

- Files added/modified with line counts.
- Whether the protocol spec needed any edits during implementation (if so, the spec was updated AND the diff is summarised in the report — this is the load-bearing contract).
- Any surface-level disagreements between the design doc and what fits cleanly; if minor, fix; if substantive, raise in the report and we adjust.
- Confirmation of the patterns landed: worker threads for audio, asyncio for WebSockets, bounded queue boundary, no async generators across that boundary.
- The `agora voice-audio --help` output, pasted verbatim.
- Manual smoke instructions for the operator: how to run the service, how to connect with `websocat` or similar, what to expect.

---

## Implementation notes

- **Reach for `websockets` package** (already a likely indirect dep through other things) over `aiohttp` for this WS-only server, unless the project already standardises on aiohttp. Check imports in `src/agora/voice_shim/` and `src/agora/code/` first; conform.
- **Do NOT introduce a new dependency on `janus`** unless the manual `loop.call_soon_threadsafe` path becomes genuinely ugly. The simpler path is fine.
- **PortAudio thread vs asyncio thread.** sounddevice callbacks run in PortAudio's native threads (not asyncio). Use `queue.Queue` for thread→thread and `loop.call_soon_threadsafe(asyncio.Queue.put_nowait, ...)` for thread→asyncio. This keeps the audio path lock-free and the WebSocket path single-threaded — exactly the Rust-portable shape.
- **Don't try to be clever about backpressure.** Drop-oldest with a counter is fine for 7.6a-1; observability lives in the log + the counter. 7.6a-2 can tune.
- **No reconnect logic.** It's tempting to wire it in early because it's straightforward; resist. The spec separates the responsibility and 7.6a-2 will surface integration realities that affect the right backoff/retry shape.
- **CLI registration:** the side-effect import pattern in `src/agora/cli/main.py` is established. Don't try to refactor it; just add the line.

---

## Working environment

- Python ≥ 3.11, virtualenv at `.venv`.
- The protocol spec at `docs/phase7_voice_audio_protocol.md` is the authoritative wire format.
- No need for the Unmute Docker stack to be running for unit tests (mocked). Standalone `agora voice-audio` startup should not require it either (the service starts, accepts WS, and only attempts Unmute connection when a `start` command arrives).

---

## Known non-issues (do NOT fix as part of 7.6a-1)

Same pre-existing baseline as 7.3 / 7.4 / 7.5:

- `test_attachments` (text/plain stale-test drift)
- `test_consolidator`
- `test_tick_daemon`
- `test_usage`

Note if seen; do not fix.

---

## Definition of done

- `src/agora/voice_audio/` exists with the module layout above.
- `agora voice-audio` starts cleanly and binds loopback by default.
- A `websocat ws://127.0.0.1:8003/control` connection receives an immediate `status` event.
- `start` / `stop` / `set_voice` / `ping` commands work as specified (with mock-Unmute behavior; real Unmute optional).
- Unit test suite is green; new tests under `tests/unit/test_voice_audio.py`.
- `make lint` and `mypy src/agora/voice_audio/` clean.
- A discrete commit lands cleanly; conventional commit message style.
- End-of-session report includes manual smoke instructions for the operator.

---

*Prompt drafted by the Agora Engineering Manager session, 2026-06-05, as part of the 7.6 sprint decomposition.*
