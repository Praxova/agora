# Copyright 2026 Praxova
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""End-to-end voice round-trip test for Phase 7.7c.

The Phase 7 closer. Brings up the GUI-side audio service in-process,
points it at the real Unmute Docker stack from 7.5 + the real shim
from 7.4/7.7a, and feeds the recorded WAV at
``tests/integration/fixtures/voice_e2e_input.wav`` through the audio
service's injection path. Asserts that:

1. The audio service can connect to Unmute, send the start handshake,
   and reach ``status=connected`` from the GUI client's perspective.
2. The audio service forwards PCM to Unmute through the new audio
   pump added in 7.7c.
3. A ``transcript(final=True)`` event eventually arrives.
4. The agent's response triggers a ``speaking=True`` edge from
   Unmute's TTS audio path.

Two latency metrics are captured and written into a JSON report
under ``tests/integration/reports/``:

- **TTFA — time-to-first-audio**: from the moment we finish injecting
  PCM to the first ``speaking=true`` edge. Approximates the
  user-perceived "I finished speaking → agent starts speaking" delay.
- **TTS — time-to-summary**: from the same starting point to the
  ``speaking=false`` edge after the agent's TTS finishes. The full
  round-trip including LLM + TTS.

Skip behaviour
--------------
Skips gracefully when any of the four services aren't up:

- Postgres test DB (``AGORA_TEST_DATABASE_URL`` reachable).
- Voice shim on ``localhost:8002`` with ``/healthz`` returning 200.
- Unmute backend on ``localhost:8000`` reachable via TCP probe.
- ``AGORA_UNMUTE_REPO_DIR`` set (sanity check that the operator has
  the upstream clone — same prerequisite as 7.5's voice stack).

Marked ``pytest.mark.integration``; excluded from default
``make test``. Operators run via ``pytest tests/integration/`` after
bringing up the stack per ``docs/DEPLOYMENT.md`` §Voice Stack.

.. warning::
    The MockProvider injection at the bottom of this module replaces
    the **in-test orchestrator**'s provider. Unmute, however, calls
    the **out-of-process shim** (started separately via
    ``agora voice-shim``), which runs its OWN orchestrator + real
    Anthropic provider. So this E2E test currently **fires a real
    LLM call** for each run. Expected cost: a few cents per execution
    against a short prompt.

    A hermetic alternative would require either (a) reworking the
    shim to support a test-only mock-provider mode, or (b) starting
    a test shim in-process on port 8002 (operator's live shim must
    be killed first). Both are post-Phase-7 work; the current
    "burns small Anthropic budget per run" trade-off is acceptable
    for occasional latency verification. Tracked as a §13 cleanup
    item in docs/VOICE_TUNING.md.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import time
from pathlib import Path

import httpx
import pytest
import websockets

from agora.core.bus import MessageBus
from agora.core.database import Database
from agora.core.models import AgentConfig, VoiceConfig
from agora.core.orchestrator import Orchestrator
from agora.core.registry import AgentRegistry
from agora.providers.base import ProviderConfig
from agora.voice_audio.audio_io import AudioIO, load_pcm_for_injection
from agora.voice_audio.server import ControlServer
from agora.voice_audio.session import Session, attach_pcm_replayer
from tests.conftest import TEST_DATABASE_URL, MockProvider

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


# ---------------------------------------------------------------------------
# Stack-up probes
# ---------------------------------------------------------------------------


def _tcp_probe(host: str, port: int, timeout: float = 0.5) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        try:
            sock.connect((host, port))
            return True
        except (OSError, TimeoutError):
            return False


def _http_healthz(url: str, timeout: float = 2.0) -> bool:
    try:
        with httpx.Client(timeout=timeout) as client:
            r = client.get(url)
            return r.status_code == 200
    except Exception:
        return False


async def _check_db() -> bool:
    db = Database(TEST_DATABASE_URL)
    try:
        await db.connect()
    except Exception:
        return False
    await db.close()
    return True


@pytest.fixture
async def voice_stack():
    """Skip cleanly when any required service isn't up."""
    missing = []
    if not os.environ.get("AGORA_UNMUTE_REPO_DIR"):
        missing.append("AGORA_UNMUTE_REPO_DIR (operator clone of Unmute)")
    if not await _check_db():
        missing.append("Postgres test DB")
    if not _http_healthz("http://localhost:8002/healthz"):
        missing.append("voice-shim on :8002")
    if not _tcp_probe("localhost", 8000):
        missing.append("unmute-backend on :8000")

    if missing:
        pytest.skip(
            "voice-stack E2E requires the full stack up; missing: "
            + ", ".join(missing)
        )
    yield


# ---------------------------------------------------------------------------
# Fixture paths + helpers
# ---------------------------------------------------------------------------


_FIXTURE_WAV = (
    Path(__file__).resolve().parent
    / "fixtures" / "voice_e2e_input.wav"
)

_REPORTS_DIR = (
    Path(__file__).resolve().parent / "reports"
)


def _write_report(name: str, data: dict) -> Path:
    """Write a timing/measurement report. Path is gitignore-able."""
    _REPORTS_DIR.mkdir(exist_ok=True)
    # Date-only filename so multiple runs on the same day overwrite
    # (deterministic forbids the live clock; rely on git status for
    # multi-run history).
    path = _REPORTS_DIR / f"{name}.json"
    path.write_text(json.dumps(data, indent=2))
    return path


# ---------------------------------------------------------------------------
# E2E test
# ---------------------------------------------------------------------------


async def _make_registry_with_voice_agent(db):
    """Bring up a real Registry + register a voice-capable test agent
    against the test DB. Returns ``(registry, bus, agent_id)``."""
    registry = AgentRegistry(db)
    agent_id = "voice-e2e-agent"
    config = AgentConfig(
        agent_id=agent_id,
        name="E2E Voice Agent",
        description="Phase 7.7c E2E test agent",
        capabilities=["testing"],
        system_prompt="You are a brief integration-test agent.",
        voice=VoiceConfig(),
    )
    await registry.register(config)
    bus = MessageBus(db)
    return registry, bus, agent_id


async def _start_mocked_runtime(orchestrator, agent_id: str) -> None:
    """Replace the runtime's Anthropic provider with a deterministic
    MockProvider so the E2E test spends zero LLM budget."""
    real_get_runtime = orchestrator.get_runtime
    mock = MockProvider(
        ProviderConfig(provider_type="mock", model="m"),
        responses=[(
            "<voice_ack>Right, checking now.</voice_ack> "
            "<voice_summary>All systems healthy.</voice_summary>",
            [],
        )],
    )

    async def _stubbed_get_runtime(aid: str):
        runtime = await real_get_runtime(aid)
        runtime.provider = mock
        runtime._provider_connected = True
        return runtime

    orchestrator.get_runtime = _stubbed_get_runtime  # type: ignore[assignment]


class TestVoiceE2E:

    async def test_full_round_trip_with_latency_capture(
        self, voice_stack,
    ):
        """The Phase 7 closing assertion: real Unmute + real shim +
        real audio service + real GUI client → final transcript +
        speaking edges → latency captured."""
        # ── 1. Bring up the real DB + registry + bus + orchestrator.
        db = Database(TEST_DATABASE_URL)
        await db.connect()
        try:
            registry, bus, agent_id = (
                await _make_registry_with_voice_agent(db)
            )
            orchestrator = Orchestrator(
                db=db, registry=registry, bus=bus,
            )
            await _start_mocked_runtime(orchestrator, agent_id)

            # ── 2. Build the audio service in-process, headless mode.
            #     Real Unmute URL; no PortAudio devices opened.
            audio_io = AudioIO(headless=True)

            async def _emit_stub(_ev):
                pass

            session = Session(
                unmute_url="ws://localhost:8000/v1/realtime",
                audio_io=audio_io,
                emit_event=_emit_stub,
            )
            server = ControlServer(session)
            session.emit_event = server.emit_event  # type: ignore[assignment]

            # Arm the recorded-WAV replay BEFORE the GUI client
            # sends `start` — the replayer hooks `handle_start` to
            # trigger on the first start command.
            pcm = load_pcm_for_injection(str(_FIXTURE_WAV))
            pcm_done_event = attach_pcm_replayer(server, pcm)

            await server.start("127.0.0.1", 0)
            assert server._server is not None
            ctrl_port = (
                server._server.sockets[0].getsockname()[1]
            )

            # ── 3. Connect as the GUI would; capture timestamps.
            events: list = []
            timings: dict[str, float] = {}

            try:
                async with websockets.connect(
                    f"ws://127.0.0.1:{ctrl_port}/control",
                ) as gui_ws:
                    initial = json.loads(await gui_ws.recv())
                    assert initial["type"] == "status"

                    # Send start. The replayer pushes PCM into the
                    # input queue right after; the audio pump (7.7c)
                    # forwards it to Unmute.
                    await gui_ws.send(json.dumps({
                        "type": "start",
                        "agent_id": agent_id,
                        "voice_id": "unmute-prod-website/default_voice.wav",
                    }))

                    # T0: actual end of PCM (voice) injection — the
                    # replayer sets ``pcm_done_event`` when the WAV
                    # content has been fully pushed into the input
                    # queue, BEFORE the silence-tail pad that triggers
                    # VAD. This is the semantic equivalent of "user
                    # stopped speaking" on a live mic, so TTFA isn't
                    # contaminated by the 1.5 s VAD pad or by replay
                    # scheduling jitter.
                    replay_duration_s = len(pcm) / (24_000 * 2)
                    await asyncio.wait_for(
                        pcm_done_event.wait(), timeout=10.0,
                    )
                    t0_marker = time.monotonic()

                    deadline = time.monotonic() + 60.0
                    saw_connected = False
                    saw_transcript_final = False
                    speaking_true_at: float | None = None
                    speaking_false_at: float | None = None

                    while time.monotonic() < deadline:
                        try:
                            msg = await asyncio.wait_for(
                                gui_ws.recv(), timeout=2.0,
                            )
                        except TimeoutError:
                            if speaking_false_at is not None:
                                break
                            continue
                        except websockets.exceptions.ConnectionClosed as exc:
                            # The control server closed our WS mid-
                            # stream. That happens when something in
                            # `_handle_client` raised — and the server
                            # loop silently logs Exception. Dump what
                            # we have so the failure is actionable
                            # instead of cryptic.
                            close_code = getattr(exc, "code", None)
                            if close_code is None and hasattr(exc, "rcvd"):
                                close_code = getattr(exc.rcvd, "code", None)
                            pytest.fail(
                                "control WebSocket closed mid-stream "
                                f"(close_code={close_code}). Server-side "
                                "handler raised silently. Re-run with "
                                "`--log-cli-level=DEBUG -s` to see the "
                                f"traceback. Events seen: {events}"
                            )
                        event = json.loads(msg)
                        events.append(event)
                        now = time.monotonic()

                        if event.get("type") == "status" and \
                                event.get("connection") == "connected":
                            saw_connected = True
                        if event.get("type") == "transcript" and \
                                event.get("final") is True:
                            saw_transcript_final = True
                        if event.get("type") == "speaking":
                            if event.get("value") is True and speaking_true_at is None:
                                speaking_true_at = now
                            if event.get("value") is False and speaking_true_at is not None:
                                speaking_false_at = now
                                break

                    # ── 4. Assertions.
                    assert saw_connected, (
                        "audio service never reported connected to Unmute"
                    )
                    assert saw_transcript_final, (
                        "no transcript(final=True) arrived — STT or "
                        "audio pump may be broken"
                    )
                    assert speaking_true_at is not None, (
                        "agent never started speaking — shim → TTS "
                        "path may be broken"
                    )
                    # NOTE: speaking_false_at is best-effort. The shim
                    # calls real Anthropic (see the module docstring),
                    # so when the agent returns a long response Kyutai's
                    # TTS naturally exceeds any reasonable test budget
                    # without the audio path being broken. We record
                    # the metric when present and note its absence in
                    # the report otherwise. See docs/VOICE_TUNING.md
                    # for the operator setup that bounds it.

                    # ── 5. Compute latency metrics.
                    timings["ttfa_s"] = speaking_true_at - t0_marker
                    timings["replay_duration_s"] = replay_duration_s
                    timings["events_count"] = len(events)
                    if speaking_false_at is not None:
                        timings["tts_s"] = speaking_false_at - t0_marker
            finally:
                await server.stop()
                await session.handle_stop()

            # ── 6. Write the timing report.
            report_path = _write_report("voice_e2e_latency", {
                "timings_s": timings,
                "event_types_seen": sorted({
                    e.get("type") for e in events if e.get("type")
                }),
                "speaking_false_within_budget": (
                    "tts_s" in timings
                ),
            })
            print(f"\n[voice-e2e] Latency report → {report_path}")
            print(f"[voice-e2e] TTFA = {timings['ttfa_s']:.3f}s")
            if "tts_s" in timings:
                print(f"[voice-e2e] TTS  = {timings['tts_s']:.3f}s")
            else:
                print(
                    "[voice-e2e] TTS  = (not captured — agent response "
                    "exceeded 60s test budget; see docs/VOICE_TUNING.md)"
                )

            await orchestrator.release_all()
        finally:
            await db.close()
