# Voice Pipeline

**Status:** Implemented (Phase 5)
**Module:** `src/agora/voice/`
**GUI integration:** `src/agora/ui/widgets/voice_controls.py` + `ChatWidget`

Agora's voice pipeline connects local Whisper STT and Kokoro TTS services to the agent conversation loop, enabling push-to-talk input and auto-read agent responses. All audio processing and speech services run locally on the workstation — nothing is sent to external cloud APIs.

---

## Architecture Overview

The pipeline has four layers:

```
┌─────────────────────────────────────────────────────────┐
│                     ChatWidget (GUI)                     │
│  Push-to-talk button · TTS toggle · RecordingIndicator  │
│  Ctrl+Space shortcut · per-agent voice config           │
└────────────┬────────────────────────┬───────────────────┘
             │ WAV bytes              │ text to speak
             ▼                        ▼
┌────────────────────┐   ┌────────────────────────────────┐
│   STTClient        │   │   TTSClient                    │
│   Whisper @ :8890  │   │   Kokoro  @ :8880              │
│   POST /v1/audio/  │   │   POST /v1/audio/speech        │
│    transcriptions  │   │   GET  /v1/audio/voices        │
└────────────────────┘   └────────────────────────────────┘
             │                        │
             ▼                        ▼
┌─────────────────────────────────────────────────────────┐
│                 AudioRecorder / AudioPlayer              │
│  sounddevice (PortAudio) · 16 kHz int16 mono capture    │
│  WAV encode/decode · threaded playback with interrupt    │
└─────────────────────────────────────────────────────────┘
             │                        │
             ▼                        ▼
┌─────────────────────────────────────────────────────────┐
│             PipeWire / PulseAudio (OS layer)            │
│             Default input + output devices              │
└─────────────────────────────────────────────────────────┘
```

**Data flow — push-to-talk:**
1. User holds the mic button (or presses Ctrl+Space).
2. `AudioRecorder` captures 16 kHz mono int16 PCM via sounddevice.
3. On release, captured chunks are concatenated and encoded as WAV bytes.
4. `STTClient` POSTs the WAV to the local Whisper server.
5. Transcribed text is injected into the chat input and sent as a normal message.

**Data flow — auto-TTS:**
1. Agent finishes streaming a response.
2. `parse_voice_summary()` extracts speakable text (see "Voice Summary Protocol" below).
3. `TTSClient` POSTs the text to the local Kokoro server.
4. Returned WAV bytes are played through `AudioPlayer` in a background thread.

---

## Module Reference

### `voice/__init__.py` — Voice Summary Parser

This module contains the text extraction logic that decides *what* gets spoken when TTS is active. It does not depend on any audio libraries, making it safe to import anywhere.

**Constants:**

| Name | Value | Purpose |
|------|-------|---------|
| `SHORT_RESPONSE_THRESHOLD` | 60 | Word count below which the entire response is spoken directly |
| `_FALLBACK_MAX_WORDS` | 40 | Maximum words for auto-generated fallback summaries |

**`parse_voice_summary(text) → (display_text, voice_text)`**

The core routing function for TTS output. It follows a three-tier priority:

1. **Explicit tag** — If the response contains `<voice_summary>...</voice_summary>`, use its contents. Strip the tags from the display text.
2. **Short response** — If the response is under 60 words (no tag needed), speak the entire response verbatim.
3. **Fallback** — For long responses with no tag, extract the first 1–2 sentences (up to 40 words) as a spoken summary. This prevents dead silence when agents don't comply with voice mode instructions.

Returns `(display_text, None)` only when there is nothing to speak (empty summary tag).

**`_extract_fallback_summary(text) → str`**

Splits text on sentence-ending punctuation, takes the first sentence, optionally adds the second if the combined word count stays under 40 words, and truncates with an ellipsis if still over limit.

### `voice/audio.py` — Audio I/O

Handles microphone capture and speaker playback using `sounddevice` (PortAudio bindings). The `sounddevice` import is lazy — if the library is missing or no audio device is available (e.g., in CI), the import raises `RuntimeError` with a clear message rather than crashing at module load.

**Audio format constants:**

| Constant | Value | Note |
|----------|-------|------|
| `SAMPLE_RATE` | 16000 | Whisper's native rate |
| `CHANNELS` | 1 | Mono |
| `DTYPE` | `"int16"` | 16-bit PCM |
| `BLOCKSIZE` | 1024 | Frames per callback block |

**`audio_to_wav_bytes(audio_data, sample_rate, channels) → bytes`**

Converts a numpy int16 array into a complete WAV file (including header) using the `wave` module. Used by `AudioRecorder.stop()` to package captured audio.

**`AudioRecorder`** (dataclass)

Push-to-talk microphone recorder. Thread-safe — `start()` and `stop()` are called from the Qt GUI thread while the audio callback runs on sounddevice's internal thread.

- `start()` — Opens a `sounddevice.InputStream` with the configured format. Each callback block is appended to an internal chunk list. If `on_level` callback is set, computes RMS level normalized to 0.0–1.0 and reports it (used by `RecordingIndicator` for visual feedback).
- `stop() → bytes` — Stops the stream, concatenates all chunks, flattens to mono if needed, and returns WAV bytes. Returns empty bytes if nothing was captured.
- `is_recording` — Property indicating active capture state.

**`AudioPlayer`** (dataclass)

Plays WAV audio bytes through the default output device. Supports mid-stream interruption.

- `play(wav_bytes)` — Blocking playback. Parses WAV header to extract format, converts to numpy, calls `sounddevice.play()`, then polls every 100ms for either completion or a stop signal.
- `play_async(wav_bytes)` — Non-blocking. Stops any current playback, then starts `play()` in a daemon thread.
- `stop()` — Sets a threading event to interrupt playback. Joins the play thread with a 1-second timeout.
- `is_playing` — Property indicating active playback state.

### `voice/stt_client.py` — Whisper STT Client

HTTP client for the local Whisper server at `http://localhost:8890`. The server exposes an OpenAI-compatible `/v1/audio/transcriptions` endpoint.

**Key design decision:** Uses synchronous `httpx.Client` internally, wrapped in `asyncio.to_thread()`. This is deliberate — QtAsyncio's event loop breaks `getaddrinfo()` which `httpx.AsyncClient` needs for DNS resolution. The sync-in-thread pattern avoids this while remaining non-blocking from the GUI's perspective.

**`STTClient`** (dataclass, async context manager)

- `base_url` — Default `http://localhost:8890`
- `language` — Language hint (e.g., `"en"`). `None` for auto-detection.
- `timeout` — HTTP timeout in seconds (default 30).

Methods:
- `transcribe(audio_data, filename, language, response_format) → str` — Main transcription method. Posts the audio as multipart form data with model `whisper-large-v3`. Returns the transcribed text string.
- `transcribe_verbose(audio_data, ...) → dict` — Returns full segment-level detail including task, language, duration, text, and segments array.
- `health() → dict` — Checks `/health` endpoint.

### `voice/tts_client.py` — Kokoro TTS Client

HTTP client for the local Kokoro TTS server at `http://localhost:8880`. The server exposes an OpenAI-compatible `/v1/audio/speech` endpoint.

Uses the same sync-httpx-in-thread pattern as `STTClient` for the same QtAsyncio compatibility reason.

**`TTSClient`** (dataclass, async context manager)

- `base_url` — Default `http://localhost:8880`
- `default_voice` — Default `"af_heart"` (female, warm and friendly)
- `default_format` — Default `"wav"` (for playback). Also supports `"mp3"` and `"opus"`.
- `timeout` — HTTP timeout in seconds (default 30).

Methods:
- `synthesize(text, voice, response_format) → bytes` — Posts JSON payload with model `"kokoro"` and returns raw audio bytes.
- `health() → dict` — Checks `/health` endpoint.
- `list_voices() → list[str]` — Queries `/v1/audio/voices` for all available voice IDs.

**Curated voice presets** (`RECOMMENDED_VOICES` dict):

| Voice ID | Description |
|----------|-------------|
| `af_heart` | Female, warm and friendly (default) |
| `af_bella` | Female, clear and professional |
| `af_nova` | Female, energetic |
| `af_jessica` | Female, calm |
| `am_adam` | Male, neutral |
| `am_michael` | Male, warm |
| `am_echo` | Male, deep |
| `bm_george` | British male |
| `bf_emma` | British female |

Kokoro has 67 voices total. The curated list above is exposed for quick selection; `list_voices()` returns the full catalogue from the running service.

---

## GUI Integration

### RecordingIndicator (`ui/widgets/voice_controls.py`)

A custom-painted QWidget that shows a pulsing red dot and audio level bar while recording is active. Compact enough to sit in the chat input area (fixed height 36px, minimum width 140px).

- **Pulse animation:** `QPropertyAnimation` on a custom `pulse_value` property cycles between 0.6–1.0 with an `InOutSine` easing curve at 800ms period, looping indefinitely. The dot radius scales by this value.
- **Level bar:** A rounded rectangle that fills proportionally to the current RMS level (0.0–1.0). Repainted at 20fps via a `QTimer`.
- **API:** `start()` shows the widget and begins animation; `stop()` hides it; `set_level(float)` updates the level bar.

### ChatWidget Voice Integration

Voice state is managed per-agent within `ChatWidget`:

- **`_recorder`** — `AudioRecorder` instance, created lazily on first mic press.
- **`_player`** — `AudioPlayer` instance, created lazily on first TTS playback.
- **`_stt_client`** / **`_tts_client`** — HTTP clients, created lazily via `_ensure_voice_clients()`.
- **`_tts_enabled`** — Boolean toggled by the 🔊 TTS button. When enabled, the `voice_mode` flag is set on the agent's runtime, causing the VOICE_MODE_INSTRUCTIONS block to be injected into the system prompt.

**Push-to-talk flow:**
1. Mic button press (`_on_mic_pressed`) → `_start_recording()` → `AudioRecorder.start()` + show `RecordingIndicator`.
2. Mic button release (`_on_mic_released`) → `_stop_recording_and_transcribe()` → `AudioRecorder.stop()` → hide indicator → `_transcribe_and_send(wav_bytes)`.
3. The `_transcribe_and_send` coroutine calls `STTClient.transcribe()`, then feeds the resulting text into `_send_message()` as if the user had typed it.

Alternatively, **Ctrl+Space** acts as a toggle — press to start recording, press again to stop and transcribe (`_on_voice_shortcut`).

**Auto-TTS flow:**
After streaming completes, if `_tts_enabled` is true:
1. The full response text is passed to `parse_voice_summary()`.
2. If the display text differs from the original (tags were stripped), the chat bubble is updated.
3. The voice text is passed to `_speak_response()`, which synthesizes via `TTSClient` using the agent's configured voice and plays back via `AudioPlayer.play_async()`.

**Cleanup:** `ChatWidget.release()` stops any active playback/recording, closes both voice HTTP clients, and releases the agent runtime.

---

## Voice Mode System Prompt Injection

When `voice_mode` is `True` on an `AgentRuntime`, the runtime prepends the
`VOICE_MODE_INSTRUCTIONS` block to the system prompt (defined in
`core/runtime.py`). The Phase 7 redesign expands this from one tag to three,
so the agent can hold the conversational floor while it works rather than
producing a single deferred summary.

### Voice Mode Tags

| Tag | Required? | Word limit | When emitted |
|-----|-----------|------------|--------------|
| `<voice_ack>` | mandatory | < 25 | First tokens, BEFORE any tool calls |
| `<voice_progress>` | optional | < 20 | Between tool rounds when work takes > ~10 s; may repeat |
| `<voice_summary>` | mandatory* | < 50 | Final tokens, 2-3 sentence curated summary |

\* `voice_summary` may be skipped when the entire response is under 60 words —
in that case the full response is spoken directly. This matches the Phase 5
backward-compatible behaviour preserved in `voice/parse_voice_summary()`.

Anything OUTSIDE the three tags is displayed on the user's screen but NOT
spoken. The voice and display tracks are decoupled, which means the agent
can give the screen a detailed multi-paragraph response while the ear hears
only the curated `voice_ack` → silence-during-tool-work → `voice_summary`
arc. See `docs/phase7_voice_redesign.md` §4 for the full design rationale.

### Anti-Priming Note

The prompt body renders example tags inside markdown backticks
(`` `<voice_ack>...</voice_ack>` ``) rather than as bare angle brackets, so
the agent does not pattern-match against literal tag spellings and start
emitting them in contexts where they were not intended. The parser
(`agora.voice.streaming.StreamingVoiceParser`) only inspects assistant-
emitted tokens, never the prompt itself, so this is purely an LLM-priming
concern. The block does include one bare-tagged "worked example" delimited
by `<!-- EXAMPLE_START -->` / `<!-- EXAMPLE_END -->` HTML comments — that
block deliberately shows the literal bare-tag format the agent should
emit. Phase 7.1 cleanup flag #7 is resolved by this rendering choice.

### Display vs Voice in Practice

The two-track output is consumed differently by each frontend:
- **Phase 5 cascaded path** (push-to-talk + Kokoro): `parse_voice_summary()`
  collects the events, returns `(display_text, voice_text)`, the display
  string is shown in the chat bubble, and the voice string is sent to TTS
  as a single chunk.
- **Phase 7 streaming path** (open-mic + Unmute + voice shim): the runtime
  yields `VoiceStreamEvent`s during generation; `display_text` events route
  to the chat bubble in real time, while `ack_text` / `progress_text` /
  `summary_text` events stream to TTS as they arrive.

---

## Per-Agent Voice Configuration

Each agent's YAML config file includes an optional `voice` field specifying a Kokoro voice ID:

```yaml
agent_id: engineering-manager
name: Engineering Manager
voice: am_michael
# ...
```

The `AgentConfig` dataclass (in `core/models.py`) exposes this as `config.voice`. When `ChatWidget._speak_response()` synthesizes audio, it passes `self._config.voice` to `TTSClient.synthesize()`. If the field is unset, the TTSClient falls back to `DEFAULT_VOICE` (`"af_heart"`).

This means different agents can sound different — the engineering manager might use `am_michael` (male, warm) while a marketing agent uses `af_bella` (female, professional).

---

## Service Dependencies

Both speech services run locally and must be started before voice features are used:

| Service | Default URL | Model | Purpose |
|---------|-------------|-------|---------|
| Whisper STT | `http://localhost:8890` | `whisper-large-v3` | Speech-to-text transcription |
| Kokoro TTS | `http://localhost:8880` | `kokoro` | Text-to-speech synthesis |

Both expose OpenAI-compatible APIs, which is why the client code uses `/v1/audio/transcriptions` and `/v1/audio/speech` endpoints with the standard request format.

**Python dependencies** (in `pyproject.toml`):
- `httpx` — HTTP client for STT/TTS service calls
- `sounddevice` — PortAudio bindings for microphone capture and playback
- `numpy` — Audio buffer manipulation (int16 arrays)

**System dependencies:**
- PortAudio (provided by `libportaudio2` on Ubuntu, typically pulled in by PipeWire)
- PipeWire or PulseAudio (Ubuntu 22.04+ default audio stack)

---

## QtAsyncio Compatibility Notes

Both `STTClient` and `TTSClient` use synchronous `httpx.Client` wrapped in `asyncio.to_thread()` rather than the more natural `httpx.AsyncClient`. This is the same pattern used in `mcp/manager.py` for MCP server communication, driven by a fundamental incompatibility: PySide6's QtAsyncio event loop policy replaces the default asyncio event loop and breaks `getaddrinfo()`, which `httpx.AsyncClient` (and any other async HTTP library) needs for DNS resolution.

The workaround is well-tested across the codebase and adds negligible overhead — the thread pool handles the blocking I/O while the Qt event loop stays responsive.

---

## Cleanup Flags
<!-- Accumulated by Session 11 for Session 16 -->
- No voice-specific tests exist yet — `tests/unit/test_voice.py` or similar should be created to cover `parse_voice_summary()` logic (pure function, easily testable) and mock-based tests for `STTClient`/`TTSClient`.
- `voice/__init__.py` contains the `parse_voice_summary` logic alongside module-level regex — this is fine architecturally but could be split into a `voice/summary.py` if the module grows.
- The `_ensure_voice_clients()` method in `ChatWidget` uses raw `__aenter__`/`__aexit__` calls rather than `async with` blocks, meaning the context manager protocol is only partially honored (no exception info passed to `__aexit__` on error paths). The `release()` method handles cleanup, but an unexpected crash before `release()` could leak HTTP connections.
- `AudioPlayer.play()` computes duration differently depending on whether audio is mono or multi-channel (`len(audio) / (sample_rate * channels)` vs `len(audio) / sample_rate`), but the conditional logic is inverted — mono audio (1D) uses the `channels` divisor while reshaped multi-channel uses plain `sample_rate`. This is a latent bug that currently has no impact because all TTS output is mono, but would produce incorrect wait times for stereo audio.
