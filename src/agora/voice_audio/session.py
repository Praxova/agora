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

"""Session lifecycle for the audio service.

A :class:`Session` owns one active conversation: the agent it's bound
to, the Kyutai voice it's using, the connection state to Unmute, and
the audio I/O. Commands from the control WebSocket dispatch through
:meth:`handle_start` / :meth:`handle_stop` / :meth:`handle_set_voice`
with the idempotency rules of `docs/phase7_voice_audio_protocol.md`
§4.

Threading model: the session lives on the asyncio loop that runs the
control server. The audio service has at most one active session at a
time (single GUI client, single conversation — design constraint per
§9 of the design doc, hardware reality reinforced by §9 VRAM math).

7.6a-1 scope: lifecycle and dispatch. Reconnect to Unmute on
disconnect, real mic_level cadence, speaking edges from real TTS
playback, and the audio pump from input queue → Unmute → output
queue are all 7.6a-2.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from typing import Any

from agora.voice_audio.audio_io import AudioIO
from agora.voice_audio.protocol import (
    ConnectionState,
    ErrorEvent,
    Event,
    MicLevelEvent,
    StatusEvent,
)
from agora.voice_audio.unmute_client import UnmuteClient

logger = logging.getLogger(__name__)


EventEmitter = Callable[[Event], Coroutine[Any, Any, None]]


@dataclass
class Session:
    """Owns the active conversation. One per audio service process.

    The ``emit_event`` callback is the bridge from session state back
    to the control WebSocket. The server installs it; tests install a
    list-appender.

    Idempotency rules per protocol §4:

    - ``handle_start`` with the same (agent_id, voice_id) while
      already active: re-emit current ``status`` event, no teardown.
    - ``handle_start`` with different agent_id or voice_id while
      active: clean stop, then start.
    - ``handle_stop`` with no active session: no-op (no event emitted
      beyond what's already in the status stream).
    - ``handle_set_voice`` with no active session: ``error`` event
      with code ``not_started``.
    """

    unmute_url: str
    audio_io: AudioIO
    emit_event: EventEmitter

    _agent_id: str = field(default="", init=False, repr=False)
    _voice_id: str = field(default="", init=False, repr=False)
    _connection: ConnectionState = field(
        default="disconnected", init=False, repr=False,
    )
    _unmute: UnmuteClient | None = field(default=None, init=False, repr=False)
    _lock: asyncio.Lock = field(
        default_factory=asyncio.Lock, init=False, repr=False,
    )
    # Phase 7.7c: audio pump task — drains AudioIO.input_queue into
    # UnmuteClient.send_audio. Created in handle_start after Unmute
    # connect; cancelled in _stop_inner before tearing down the
    # client. None when no session is active.
    _pump_task: asyncio.Task[None] | None = field(
        default=None, init=False, repr=False,
    )

    # ------------------------------------------------------------------
    # Snapshot for the control server's "initial status on connect"
    # ------------------------------------------------------------------

    def current_status(self) -> StatusEvent:
        """The status to emit immediately when a new client connects
        (protocol §6 lifecycle requirement).

        Delegates the ``connection`` field to the live UnmuteClient
        when one exists, so a fresh GUI mid-reconnect sees
        ``reconnecting`` rather than a stale ``connected``.
        """
        connection = self._connection
        if self._unmute is not None:
            # Cast: connection_state is one of the four protocol
            # ConnectionState literals by construction.
            connection = self._unmute.connection_state  # type: ignore[assignment]
        return StatusEvent(
            connection=connection,
            agent_id=self._agent_id or None,
            voice_id=self._voice_id or None,
        )

    @property
    def active(self) -> bool:
        """True when a session is running (any connection state other
        than ``disconnected``)."""
        return self._connection != "disconnected"

    # ------------------------------------------------------------------
    # Command handlers
    # ------------------------------------------------------------------

    async def handle_start(self, agent_id: str, voice_id: str) -> None:
        """Begin or update an open-mic session. Idempotent on
        (agent_id, voice_id) match per protocol §4."""
        async with self._lock:
            if (
                self.active
                and self._agent_id == agent_id
                and self._voice_id == voice_id
            ):
                # Same session, already running — re-emit status only.
                await self.emit_event(self.current_status())
                return

            if self.active:
                # Different agent or voice — clean stop first.
                await self._stop_inner()

            self._agent_id = agent_id
            self._voice_id = voice_id

            # Bring the audio I/O up (idempotent).
            try:
                self.audio_io.start()
            except Exception as exc:
                logger.exception("voice-audio: AudioIO start failed")
                await self.emit_event(ErrorEvent(
                    code="audio_device_error",
                    message=f"Could not open audio device: {exc}",
                ))
                self._agent_id = ""
                self._voice_id = ""
                return

            # Wire the level callback. The PortAudio thread will fire
            # this; we hop to the loop via call_soon_threadsafe.
            loop = asyncio.get_running_loop()

            def _on_level(level: float) -> None:
                def _schedule_emit() -> None:
                    asyncio.create_task(
                        self.emit_event(MicLevelEvent(level=level)),
                    )
                loop.call_soon_threadsafe(_schedule_emit)

            self.audio_io.on_level = _on_level

            # Connect to Unmute. V1 (AGORA-003) — pass
            # ``audio_io.enqueue_output`` so inbound TTS audio reaches
            # the speaker. ``enqueue_output`` is a plain thread-safe
            # sync method (``queue.put_nowait`` with drop-oldest), so
            # calling it from the recv-loop coroutine is fine — no
            # event-loop hop required. Without this sink the
            # speaker queue stays empty and the operator hears
            # silence even when ``speaking=true`` events fire.
            self._unmute = UnmuteClient(
                self.unmute_url,
                emit_event=self.emit_event,
                on_audio=self.audio_io.enqueue_output,
            )
            self._connection = "connecting"
            ok = await self._unmute.connect(agent_id, voice_id)
            if ok:
                self._connection = "connected"
                # Phase 7.7c: start the audio pump — drains
                # AudioIO.input_queue into UnmuteClient.send_audio so
                # mic PCM actually reaches the backend. Deferred from
                # 7.6a-2; needed for E2E round-trip.
                self._pump_task = asyncio.create_task(
                    self._audio_pump_loop(),
                    name=f"voice-audio-pump-{agent_id}",
                )
            else:
                # connect() already emitted the disconnected status +
                # unmute_unreachable error. Clean up local state.
                self._connection = "disconnected"
                self.audio_io.on_level = None
                self.audio_io.stop()
                self._unmute = None
                self._agent_id = ""
                self._voice_id = ""

    async def handle_stop(self) -> None:
        """End the active session. No-op when idle."""
        async with self._lock:
            if not self.active and self._unmute is None:
                return
            await self._stop_inner()

    async def handle_set_voice(self, voice_id: str) -> None:
        """Change the Kyutai voice mid-session. Emits ``not_started``
        if no session is active."""
        async with self._lock:
            if not self.active or self._unmute is None:
                await self.emit_event(ErrorEvent(
                    code="not_started",
                    message="set_voice requires an active session.",
                ))
                return
            self._voice_id = voice_id
            # 7.6a-2: dispatch through the client's set_voice helper,
            # which sends a real upstream session.update event and
            # updates the client's local voice_id so a subsequent
            # reconnect replays the right voice.
            await self._unmute.set_voice(voice_id)
            await self.emit_event(StatusEvent(
                connection=self._connection,
                agent_id=self._agent_id,
                voice_id=self._voice_id,
            ))

    # ------------------------------------------------------------------
    # Internal teardown
    # ------------------------------------------------------------------

    async def _stop_inner(self) -> None:
        """Tear down the current session. Caller holds ``self._lock``."""
        # Phase 7.7c: stop the pump BEFORE closing Unmute so the pump
        # doesn't try to send into a closing socket.
        if self._pump_task is not None and not self._pump_task.done():
            self._pump_task.cancel()
            try:
                await self._pump_task
            except (asyncio.CancelledError, Exception):
                pass
        self._pump_task = None

        if self._unmute is not None:
            await self._unmute.close()
            self._unmute = None

        self.audio_io.on_level = None
        self.audio_io.stop()

        self._agent_id = ""
        self._voice_id = ""
        self._connection = "disconnected"
        await self.emit_event(StatusEvent(connection="disconnected"))

    # ------------------------------------------------------------------
    # Audio pump — Phase 7.7c (deferred from 7.6a-2)
    # ------------------------------------------------------------------

    async def _audio_pump_loop(self) -> None:
        """Drain ``AudioIO.input_queue`` into ``UnmuteClient.send_audio``.

        Runs on the session's asyncio loop. The audio queue itself is
        a ``queue.Queue`` (thread-safe; populated by PortAudio
        callbacks on PortAudio threads OR by the E2E test directly),
        so we use ``run_in_executor`` for the blocking get with a
        short timeout. Cancellation propagates cleanly.
        """
        loop = asyncio.get_running_loop()
        # Short-ish timeout so cancellation lands within ~100 ms.
        timeout = 0.1
        try:
            while True:
                chunk = await loop.run_in_executor(
                    None,
                    self.audio_io.get_input_chunk,
                    timeout,
                )
                if chunk is None:
                    # Empty tick — loop and try again. Cancellation
                    # checked on the next executor call.
                    continue
                if self._unmute is None:
                    return
                await self._unmute.send_audio(chunk)
        except asyncio.CancelledError:
            logger.debug("voice-audio: audio pump cancelled")
            raise
        except Exception:
            logger.exception("voice-audio: audio pump crashed")


# ---------------------------------------------------------------------------
# Phase 7.7c — PCM replayer for `--inject-pcm` CLI flag and E2E tests
# ---------------------------------------------------------------------------


# Block size in BYTES (BLOCK_FRAMES × 2 for int16).
_REPLAY_BLOCK_BYTES = 800 * 2

# Cadence — match the real microphone block rate so timing-sensitive
# code sees plausible inter-frame spacing.
_REPLAY_BLOCK_INTERVAL_S = 800 / 24_000  # ≈ 33.3 ms


def attach_pcm_replayer(server: Any, pcm: bytes) -> asyncio.Event:
    """Arm a one-shot PCM replayer on an already-running ControlServer.

    The replayer triggers when the first ``start`` command arrives.
    On trigger, it schedules a background task that pushes the WAV
    into :class:`AudioIO`'s input queue at the natural block cadence
    so the existing audio pump (and any timing-sensitive consumers)
    sees the same shape they'd see from a live mic.

    Phase 7.7c — after the WAV ends, the replayer also pushes ~1.5 s
    of silence. Unmute's server-side VAD only emits
    ``input_audio_buffer.speech_stopped`` (which the audio service
    translates into ``transcript(final=True)``) when it sees a
    silence gap. Without trailing silence the WAV looks like an
    ongoing utterance and VAD never fires. Mirrors the trailing-zeros
    pattern in upstream's
    ``scripts/example_websocket_client.py:send_messages``.

    Returns an :class:`asyncio.Event` that fires when the PCM (voice)
    portion has been fully pushed into the input queue — i.e. the
    moment analogous to "user stopped speaking" for latency
    measurement. The silence tail is appended *after* the event sets,
    so a caller awaiting this event gets a clean T0 for TTFA
    (time-to-first-audio) calculations without the 1.5 s VAD-trigger
    pad contaminating the number.

    The replayer is one-shot: subsequent ``start`` commands re-use
    the live mic path (if any). For multi-turn replay, wrap a fresh
    ``attach_pcm_replayer`` call around each session start.
    """
    session = server._session

    # 1.5 s of trailing silence (24 kHz mono int16) — comfortably
    # above the default OpenAI-Realtime silence_duration_ms of 500 ms,
    # so the VAD has plenty of margin to declare speech-stopped.
    _SILENCE_TAIL_BYTES = int(1.5 * 24_000 * 2)
    _silence_tail = b"\x00" * _SILENCE_TAIL_BYTES

    pcm_done = asyncio.Event()

    async def _replay() -> None:
        await asyncio.sleep(_REPLAY_BLOCK_INTERVAL_S)  # let pump arm
        pos = 0
        while pos < len(pcm):
            chunk = pcm[pos:pos + _REPLAY_BLOCK_BYTES]
            pos += _REPLAY_BLOCK_BYTES
            try:
                session.audio_io._input_queue.put_nowait(chunk)
            except Exception:
                logger.exception("voice-audio: replay put_nowait failed")
                pcm_done.set()  # unblock waiters even on failure
                return
            await asyncio.sleep(_REPLAY_BLOCK_INTERVAL_S)
        logger.info(
            "voice-audio: PCM replay complete (%d bytes pushed); "
            "appending %d bytes of silence to trigger VAD speech-stopped",
            pos, _SILENCE_TAIL_BYTES,
        )
        # Signal "voice content finished" — analogous to the moment
        # the user stops speaking on a live mic. Set BEFORE the
        # silence tail so TTFA isn't contaminated by the 1.5 s pad.
        pcm_done.set()
        # Now push silence chunks at the same cadence so VAD fires.
        spos = 0
        while spos < _SILENCE_TAIL_BYTES:
            chunk = _silence_tail[spos:spos + _REPLAY_BLOCK_BYTES]
            spos += _REPLAY_BLOCK_BYTES
            try:
                session.audio_io._input_queue.put_nowait(chunk)
            except Exception:
                logger.exception(
                    "voice-audio: silence-tail put_nowait failed"
                )
                return
            await asyncio.sleep(_REPLAY_BLOCK_INTERVAL_S)
        logger.info("voice-audio: silence tail complete")

    armed = {"done": False}
    original_handle_start = session.handle_start

    async def hooked_handle_start(
        agent_id: str, voice_id: str,
    ) -> None:
        await original_handle_start(agent_id, voice_id)
        if not armed["done"] and session.active:
            armed["done"] = True
            asyncio.create_task(_replay(), name="voice-audio-pcm-replay")

    session.handle_start = hooked_handle_start  # type: ignore[method-assign]
    return pcm_done
