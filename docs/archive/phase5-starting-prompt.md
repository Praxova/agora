# Phase 5 — Voice Integration: Starting Prompt

## Task

Implement Phase 5 of the Agora project: Voice Integration. This adds push-to-talk STT (Whisper) and TTS (Kokoro) to the existing multi-agent GUI so Alton can have voice conversations with agents.

## Project Context

Read `/mnt/project/agora-project-prompt.md` for the full project overview. Agora is at `/home/alton/projects/agora`.

**Phases 1–4 are complete.** The platform has:
- Core engine: AgentRegistry, MessageBus, Orchestrator, AgentRuntime (114+ tests from Phase 1)
- Per-agent MCP integration with background thread + SelectorEventLoop pattern (Phase 2)
- Full PySide6/Qt6 GUI with chat, bus viewer, MCP dashboard, broadcast composer, approval panel, workspace panel with config editor (Phase 3, milestones 3.1–3.5)
- Sync delivery with timeout/retry/backoff/streaming/async-fallback, 17 tests including 20-way stress test (Phase 4)
- **214 total tests**, all passing

## Architecture Summary

```
src/agora/
├── core/
│   ├── models.py          # Pydantic models: AgentConfig, BusMessage, MCPServerConfig
│   ├── database.py        # aiosqlite wrapper, schema management
│   ├── registry.py        # Agent capability-based discovery
│   ├── bus.py             # Inter-agent message bus (4 types: query/response/artifact/notification)
│   ├── orchestrator.py    # Central coordinator, sync/async delivery, supervision
│   ├── runtime.py         # Wraps Anthropic Messages API per-agent, streaming support
│   ├── config.py          # Path constants, sync delivery settings
│   ├── config_manager.py  # YAML round-trip, hot-reload, validation
│   └── workspace.py       # Per-agent files + instructions management
├── mcp/
│   └── manager.py         # Per-agent MCP server lifecycle (background thread pattern)
├── cli/
│   └── main.py            # Click CLI: chat, bus, agents, broadcast, status
└── ui/
    ├── app.py             # Application entry: QtAsyncio.run(), keyword-arg Orchestrator init
    ├── main_window.py     # QMainWindow: sidebar, toolbar, content stack, splitters
    └── widgets/
        ├── chat_widget.py       # Streaming chat with tool-use indicators, lazy runtime init
        ├── bus_viewer.py        # Filterable message bus table
        ├── mcp_dashboard.py     # MCP server status + tools
        ├── broadcast_composer.py # Multi-agent broadcast
        ├── approval_panel.py    # Human-in-the-loop approve/reject/edit
        └── workspace_panel.py   # Instructions, files, settings tabs per agent
```

**Key Qt/async pattern:** `asyncio.ensure_future()` bridges Qt signals to async operations. `QTimer.singleShot(0, ...)` schedules async init after `QtAsyncio.run()` starts. MCP servers require a background thread with `SelectorEventLoop` + `DefaultEventLoopPolicy` override because PySide6's event loop policy breaks `subprocess_exec`.

## Voice Services Already Available

### Kokoro TTS — RUNNING
- **Service:** `kokoro-tts.service` (systemd, Docker container)
- **URL:** `http://localhost:8880`
- **API:** OpenAI-compatible (`POST /v1/audio/speech`)
- **Request:** `{"model": "kokoro", "input": "text", "voice": "af_heart", "response_format": "mp3"}`
- **67 voices available** (af_alloy, af_heart, af_bella, af_nova, af_jessica, etc.)
- **Additional endpoints:** `/v1/audio/voices` (list), `/v1/models`, `/health`, `/dev/captioned_speech`

### Whisper STT — SERVICE EXISTS BUT NOT RUNNING
- **Service file:** `/etc/systemd/system/whisper-stt.service`
- **Points to:** `/home/alton/voice-services/whisper_server.py` — **FILE DOES NOT EXIST**
- **Whisper model cached:** `~/.cache/huggingface/hub/models--Systran--faster-whisper-large-v3`
- **Action needed:** We need to create the Whisper STT server (FastAPI, using faster-whisper)

### System Audio
- **PipeWire 0.3.48** installed (Ubuntu 22.04)
- **PortAudio** (`libportaudio2`) installed — PyAudio can use this
- **PulseAudio dev headers** available
- No container audio issues — this is native Linux

## Phase 5 Milestones (from PROJECT_PLAN.md)

1. [ ] Whisper STT service integration (local API)
2. [ ] Kokoro TTS service integration (local API)  
3. [ ] Push-to-talk input in GUI
4. [ ] Audio output of agent responses
5. [ ] Voice-activated agent switching
6. [ ] Per-agent voice configuration (different voices per agent)

### Exit Criteria
- Can have a voice conversation with any agent
- Push-to-talk works reliably
- TTS reads agent responses naturally
- Audio works natively (no container audio issues)

## Suggested Implementation Plan

### 5.1 — Whisper STT Service
- Create `/home/alton/voice-services/whisper_server.py` (FastAPI + faster-whisper)
- OpenAI-compatible `POST /v1/audio/transcriptions` endpoint
- Use the cached `faster-whisper-large-v3` model
- Test with curl, update systemd service, start it

### 5.2 — Voice Service Clients
- `src/agora/voice/tts_client.py` — async Kokoro TTS client (POST audio, stream/save result)
- `src/agora/voice/stt_client.py` — async Whisper STT client (POST audio, get text)
- `src/agora/voice/audio.py` — Audio I/O (PyAudio/sounddevice for mic capture + playback)
- Tests for all clients

### 5.3 — GUI Voice Controls
- Push-to-talk button in chat widget (hold to record, release to transcribe + send)
- Keyboard shortcut (e.g., Space or Ctrl+Space when input not focused)
- Visual recording indicator (waveform or pulsing icon)
- Auto-TTS toggle: read agent responses aloud

### 5.4 — Per-Agent Voice Config
- Add `voice` field to AgentConfig model (default voice per agent)
- Voice selector in workspace panel settings tab
- Different agents speak with different voices

### 5.5 — Voice-Activated Agent Switching
- Wake word or "talk to [agent-name]" detection
- Route to correct agent based on spoken name

## Important Constraints

- **All file I/O must use Desktop Commander or Filesystem MCP** — not the container filesystem
- Python 3.11 (despite CLAUDE.md saying 3.12, the venv is actually 3.11.0rc1)
- PySide6/Qt6 for all UI
- Follow existing patterns: Pydantic models, async/await, type hints, docstrings
- Tests in `tests/unit/` mirroring source structure
- Agent configs are YAML in `config/agents/`

## Running the Project

```bash
cd /home/alton/projects/agora
. .venv/bin/activate
export ANTHROPIC_API_KEY="sk-ant-..."

# Tests
python -m pytest -v

# GUI
python -m agora.ui.app

# CLI
agora --help
```
