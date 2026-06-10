# Phase 7.6 — Local Audio Service Protocol

> Status: drafted 2026-06-03 at the 7.6 kickoff. Consumed by sub-phases 7.6a (audio service implementation) and 7.6b (GUI integration). Both sub-phases bind to this spec; if a sub-phase needs a change, edit this doc and update the other sub-phase before proceeding.

## 1. Scope

This document specifies the contract between the **Agora audio I/O service** (`src/agora/voice_audio/`, sub-phase 7.6a) and the **Agora GUI** (`src/agora/ui/`, sub-phase 7.6b). It does **not** specify the audio service's protocol to Unmute (that's owned by Unmute upstream — the OpenAI Realtime WebSocket protocol). The local protocol's only job is to let the GUI start, stop, and observe an open-mic voice session that the audio service runs.

A reader of this doc should be able to write either side (service or GUI) without consulting the other side's source.

## 2. Connection model

- **Transport:** WebSocket.
- **Role:** the **audio service is the WebSocket server**; the GUI is the client. The service runs continuously (long-lived), the GUI connects opportunistically when voice mode activates.
- **Bind address:** loopback only — `127.0.0.1`. Non-loopback bind is out of scope for 7.6; matches the shim's loopback-default established in 7.4a.
- **Default port:** **8003**. Configurable via `agora voice-audio --port`.
- **Path:** `/control`. Single endpoint; full-duplex carrying both commands and events.
- **Authentication:** none in 7.6. Loopback-only bind is the boundary. A future API-key flow will mirror `AGORA_VOICE_SHIM_API_KEY` when needed; design for an extension point but do not implement it now.
- **Concurrency:** **one** GUI client at a time. The service accepts the latest connection; if a second client attempts to connect while the first is active, the older connection is closed with code `4001 superseded` and the new client takes over the active session (preserving steady-state continuity from the new client's perspective). Rationale: there is exactly one human at the keyboard; treating a second connection as the user reconnecting after a flaky network is more useful than rejecting it.

## 3. Message framing

Every message is a single **JSON text frame**. Binary frames are reserved for a future audio-over-control-socket extension and MUST NOT be sent in 7.6.

Every message has a top-level `type` field (string) that discriminates between message variants. Commands and events use disjoint type names so the same `type` parser works for traffic in either direction.

```
{
  "type": "<command-or-event-name>",
  "<other fields>": ...
}
```

Unknown fields MUST be tolerated by both sides (forward-compat). Unknown `type` values MUST be tolerated: the receiver responds with an `error` event (commands → service) or logs and drops (events → GUI), but does not close the connection.

## 4. Commands — GUI → audio service

| `type` | Required fields | Description |
|---|---|---|
| `start` | `agent_id` (str), `voice_id` (str) | Begin an open-mic session for the named agent using the named Kyutai voice. The service connects to Unmute (if not already), opens the mic, and starts streaming. Idempotent if a session for the same `agent_id` + `voice_id` is already active — the service responds with a fresh `status` event but does not tear down. |
| `stop` | — | End any active session. Closes the Unmute connection, releases mic + speakers. Service stays running, ready for the next `start`. Idempotent — no-op if no session is active. |
| `set_voice` | `voice_id` (str) | Change the Kyutai voice mid-session without restarting. If no session is active, returns `error` with code `not_started`. |
| `ping` | — | Liveness probe. Service replies with `pong`. No other state change. |

### `voice_id` shape

The voice_id is whatever string Unmute's TTS expects (a path under `kyutai/tts-voices` like `expresso/ex01-ex02_default_001_channel1_334s.wav`, or a name resolved by Unmute's voice resolution layer). The GUI obtains it from per-agent state until the YAML `voice:` section hygiene flag closes pre-7.7; the audio service treats it as an opaque string forwarded to Unmute.

## 5. Events — audio service → GUI

| `type` | Fields | Trigger / cadence |
|---|---|---|
| `status` | `connection` (`"disconnected"` / `"connecting"` / `"connected"` / `"reconnecting"`), `agent_id` (str, present when a session is active), `voice_id` (str, same), `attempt` (int, present on `reconnecting`) | Emitted on every state transition. Also emitted immediately after a new client connects, to bring the GUI up to speed. |
| `mic_level` | `level` (float, 0.0–1.0, RMS-normalised) | ~30 Hz when a session is active; not emitted when no session. Used to drive the VU meter. |
| `speaking` | `value` (bool) | Edge-triggered: emitted when the agent's TTS audio starts and again when it stops. Used to drive the "agent is speaking" visual indicator. |
| `transcript` | `text` (str), `final` (bool) | Emitted as Unmute's STT produces user-speech text. When `final=false`, `text` is a single **delta chunk** that the GUI accumulates (one upstream `conversation.item.input_audio_transcription.delta` → one event). When `final=true`, `text` is the **complete accumulated transcript** of the just-finished user turn, emitted on upstream `input_audio_buffer.speech_stopped`. Upstream does not have a single "transcription complete" event — the audio service synthesises `final=true` from speech-stopped + its own accumulator. |
| `error` | `code` (str, see §7), `message` (str, human-readable), `details` (object, optional) | On any service-side error. Does not close the WebSocket — the connection remains usable. The GUI surfaces errors to the user as it sees fit. |
| `pong` | — | In response to a `ping` command. |

### Notes on cadence

- The `mic_level` rate (30 Hz) is a target; the service may emit slower if the audio thread is under load. The GUI MUST NOT depend on exact timing.
- `speaking` is **edge-triggered**, not level-triggered. The GUI maintains its own boolean state from successive `true`/`false` values. This avoids 30 Hz "agent still speaking" spam.

## 6. Lifecycle

```
GUI                                                Audio service
 │                                                  │
 │── ws.connect("ws://127.0.0.1:8003/control") ────►│
 │                                                  │
 │◄──── { type: "status", connection: "disconnected" } ──┤  (idle)
 │                                                  │
 │── { type: "start", agent_id, voice_id } ────────►│
 │                                                  │
 │◄──── { type: "status", connection: "connecting", … } ─┤
 │◄──── { type: "status", connection: "connected",  … } ─┤
 │                                                  │
 │◄──── { type: "mic_level", level: 0.12 } ─────────┤  (≈30 Hz)
 │◄──── { type: "mic_level", level: 0.14 } ─────────┤
 │◄──── { type: "transcript", text: "what's", final: false } ──┤
 │◄──── { type: "transcript", text: "what's the deployment", final: true } ──┤
 │◄──── { type: "speaking", value: true } ──────────┤
 │  (agent voice_ack begins)                        │
 │◄──── { type: "speaking", value: false } ─────────┤
 │                                                  │
 │── { type: "stop" } ─────────────────────────────►│
 │◄──── { type: "status", connection: "disconnected" } ──┤
 │                                                  │
 │── ws.close() ──────────────────────────────────►│
```

Notes:

- The first message the GUI receives after connecting is **always** a `status` event with the service's current view of the world. The GUI does not need to send a hello.
- If the GUI reconnects mid-session and the service still considers itself in `connected` state, the GUI receives a `status` with the existing `agent_id` / `voice_id`. The GUI can either resume (do nothing) or restart (send `stop` then `start`) — implementation choice for 7.6b.
- On GUI WebSocket close (clean or abrupt) the service's behavior is **configurable but defaults to: leave the session running**. The next GUI to connect picks up where it left off via the initial `status` event. This is the right default for "GUI was restarted; voice should keep going" and matches the "audio service is independently runnable" design principle. A future `--stop-on-disconnect` flag can opt into the alternative.

## 7. Error semantics

Errors are reported as `error` events; they do **not** terminate the WebSocket. The connection remains usable for the GUI to recover by sending corrective commands.

### Error codes (initial set; extensible)

| Code | When | Recoverable? |
|---|---|---|
| `unmute_unreachable` | Initial connection to Unmute backend failed | Yes — service will retry (see §8); GUI can show "waiting for voice stack" |
| `unmute_disconnected` | Unmute connection dropped mid-session | Yes — service reconnects (see §8) |
| `audio_device_error` | sounddevice raised on open/start (no mic, no speakers, permission denied, etc.) | Partial — service stays alive but session is stopped; GUI must `start` again after the user resolves the device issue |
| `invalid_command` | Unknown `type` or missing required field on a command | Yes — GUI fixes the command |
| `not_started` | `set_voice` or `stop` arrived with no active session | Trivially — GUI either ignores or sends `start` first |
| `voice_unknown` | Unmute rejected the voice_id | Yes — GUI sends a different voice_id |
| `agent_unknown` | The shim's registry has no agent matching `agent_id` | Yes — GUI corrects the agent_id |
| `internal_error` | Anything unanticipated | Reported with `details` for diagnosis; service may or may not be in a recoverable state — connection remains so GUI can decide |

Every `error` event MUST carry a `message` field with a human-readable summary suitable for surfacing in the GUI (a status bar, toast, or modal — 7.6b's choice).

## 8. Reconnection — audio service ↔ Unmute

The audio service owns reconnection to the Unmute backend; the GUI does not see Unmute directly. Strategy:

- On any Unmute disconnect during an active session, emit `status(connection="reconnecting", attempt=N)` and retry.
- Exponential backoff: 1 s, 2 s, 4 s, 8 s, capped at 30 s. Reset on successful connect.
- No retry cap — the service retries indefinitely. The GUI knows via the `status` events that something is wrong; the user decides whether to `stop`.
- On reconnect success, emit `status(connection="connected", agent_id, voice_id)` and resume the session (the Unmute conversation state is gone, so this is effectively a fresh turn — the user can speak again).

## 9. Reconnection — GUI ↔ audio service

Mirror image: the GUI owns reconnection to the audio service. Recommended (7.6b's responsibility):

- On WebSocket close while voice mode is active, reconnect with the same backoff schedule.
- After reconnect, inspect the initial `status` event. If `connection == "connected"` and `agent_id` matches the chat widget's current agent, resume silently. Otherwise, send a fresh `start`.

## 10. Versioning

A `protocol_version` field is reserved for future use. Neither side sends it in 7.6 (implicit v1). When the protocol changes incompatibly, the next iteration adds:

- GUI sends `{"type": "hello", "protocol_version": 2}` as its first message.
- Service responds with `{"type": "hello_ack", "protocol_version": 2}` or `{"type": "error", "code": "unsupported_version", "message": "...", "details": {"supported": [1]}}`.

The 7.6 implementation should add a stub `hello` handler in the service that accepts both "no hello sent" and "hello with version=1" cases, so the v2 transition can land cleanly later without breaking the v1 GUI.

## 11. Out of scope

The following are NOT in this protocol and belong elsewhere:

- The Unmute backend WebSocket protocol — owned by Unmute upstream.
- The shim's `/v1/chat/completions` API — owned by `docs/phase7_voice_redesign.md` §7.
- Authentication on the local control WebSocket — deferred.
- Audio sample data crossing the control WebSocket — the audio service handles audio I/O internally, not through this channel.
- Selecting input/output audio devices — handled via `agora voice-audio --input-device` / `--output-device` CLI flags, not via this protocol.

## 12. Open items for 7.6 closure

- The `voice_id` source of truth (per-agent GUI preference until §13's YAML hygiene flag closes pre-7.7). Documented in §4; not blocking 7.6 implementation.
- ~~Confirm Unmute's transcript event shape during 7.6a integration.~~ **Closed 2026-06-05 in 7.6a-2.** Upstream emits `conversation.item.input_audio_transcription.delta` with `{delta: str, start_time: float}` and has **no** `transcription.completed` event. The audio service accumulates deltas internally and synthesises `transcript(final=true)` on `input_audio_buffer.speech_stopped`. §5 transcript description updated accordingly.

## 13. Upstream Unmute connection mechanics (verified against pinned commit)

These details affect 7.6a-2's `UnmuteClient` implementation and any future Unmute version bump. Verified against `kyutai-labs/unmute @ 4f1e394` on 2026-06-05.

- **WebSocket URL path:** `/v1/realtime` (not `/ws` as the design doc initially assumed). Default Unmute URL is therefore `ws://localhost:8000/v1/realtime`.
- **Required subprotocol:** `realtime`. The client must include `subprotocols=["realtime"]` on the WebSocket handshake.
- **First message after connect:** the client sends a `session.update` JSON event carrying `{voice, instructions, allow_recording}`. Audio data is rejected by the server until session.update has been processed.
- **Outbound audio frames:** base64-encoded **Ogg/Opus** (NOT raw PCM — Phase 7.7c correction). The audio service encodes via `sphn.OpusStreamWriter(24_000)`: int16 PCM → float32 numpy → `append_pcm()` → Ogg/Opus bytes → base64. Upstream's `main_websocket.py:470` confirms this via `opus_reader.append_bytes` on the receive side; sending raw PCM produces `ValueError: unexpected ogg capture pattern`. The `example_websocket_client.py` script in the upstream repo appears to send PCM but is stale relative to the pinned commit's actual server-side expectations. Sent inside `{"type":"input_audio_buffer.append","audio":"<base64>"}` JSON events.
- **Inbound audio frames:** base64-encoded **Opus** (from `response.audio.delta.delta`). Decoding is the audio service's job; 7.6a-2 wires the decode → output queue path.
- **Speaking edges sourced from:** `response.audio.delta` arrival (rising edge after debounce) and `response.audio.done` (immediate falling edge). The 200 ms debounce is applied to deltas to absorb burst-style chunking; `.done` bypasses the debounce.
- **Inbound `error` event shape:** `{type:"error", event_id, error: {type:str, code:str?, message:str, param:str?, details:object?}}`. The audio service maps these into our protocol's `ErrorEvent` with code `internal_error` plus the upstream `error.message` (or with a recognised mapping when one exists).

If a future Unmute version changes any of the above, the 7.6a `unmute_client.py` is the single file that needs an update — the GUI-facing local protocol (§§3–7) is insulated from these mechanics.

---

*Spec drafted by the Agora Engineering Manager session, 2026-06-03; §5 transcript shape + §12 closure + §13 upstream mechanics added by Code session, 2026-06-05.*
