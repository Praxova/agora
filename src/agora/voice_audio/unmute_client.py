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

"""WebSocket client to the Unmute backend.

Implements the upstream connection mechanics verified against
``kyutai-labs/unmute @ 4f1e394`` and documented in
``docs/phase7_voice_audio_protocol.md`` §13:

  - URL path: ``/v1/realtime``.
  - WebSocket subprotocol: ``realtime``.
  - First outbound message: ``session.update`` with voice + instructions.
  - Outbound audio: base64-encoded PCM int16 inside JSON
    ``input_audio_buffer.append`` events.
  - Inbound transcript: ``conversation.item.input_audio_transcription.delta``
    deltas, finalised by ``input_audio_buffer.speech_stopped``.
  - Inbound speaking edges: rising from ``response.audio.delta``
    arrival (with 200 ms debounce), falling from ``response.audio.done``.

7.6a-2 scope (this iteration):

  - **Reconnect supervisor** with exponential backoff
    (1/2/4/8/16/30 s cap, indefinite, reset on success), per
    protocol §8. ``connect()`` returns the FIRST attempt's outcome
    so the session can fail-fast at session start; subsequent
    drops are handled in the background via the supervisor.
  - **Real transcript dispatch** — accumulator + final synthesis on
    speech_stopped.
  - **Speaking edge logic** with 200 ms debounce on audio deltas.
  - **Audio frame encoding** — caller passes raw PCM int16 bytes;
    this module base64-encodes and JSON-wraps before send.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from collections.abc import Callable, Coroutine
from typing import Any

import websockets
from websockets.asyncio.client import ClientConnection
from websockets.exceptions import ConnectionClosed, WebSocketException

from agora.voice_audio.protocol import (
    ErrorEvent,
    Event,
    SpeakingEvent,
    StatusEvent,
    TranscriptEvent,
)

logger = logging.getLogger(__name__)


EventEmitter = Callable[[Event], Coroutine[Any, Any, None]]


# Reconnect backoff schedule (§8 of the protocol spec). Indices past
# the end of the list cap at 30 s; the supervisor never gives up.
_BACKOFF_SCHEDULE_S: tuple[float, ...] = (1.0, 2.0, 4.0, 8.0, 16.0, 30.0)

# Debounce on the rising edge of `speaking`. response.audio.delta
# arrives in bursts; we debounce by 200 ms so the rising edge only
# fires once per agent utterance. The falling edge from
# response.audio.done is NOT debounced (it's a definitive end).
_SPEAKING_DEBOUNCE_S: float = 0.2

# V2-diag — log a counter line every N decoded TTS blocks. At 800
# samples per block / 24 kHz that's 33 ms per block, so 100 blocks
# ≈ 3.3 s of audio. Tuned to keep the log readable: a 1-minute
# utterance produces ~18 counter lines, not 1800.
_DIAG_FRAME_LOG_INTERVAL: int = 100


def _backoff_for_attempt(attempt: int) -> float:
    """Return the delay before attempt ``attempt`` (1-indexed). Caps
    at the last entry in the schedule."""
    idx = max(0, attempt - 1)
    if idx >= len(_BACKOFF_SCHEDULE_S):
        return _BACKOFF_SCHEDULE_S[-1]
    return _BACKOFF_SCHEDULE_S[idx]


def _is_audio_delta(payload: dict[str, Any]) -> bool:
    return payload.get("type") == "response.audio.delta"


def _build_session_update(voice_id: str) -> dict[str, Any]:
    """Initial session.update payload. ``allow_recording`` defaults to
    False (we don't ship server-side recording). ``instructions``
    are intentionally omitted: the agent's system prompt is injected
    by Agora's runtime, which the shim drives — Unmute should not
    add its own."""
    return {
        "type": "session.update",
        "session": {
            "voice": voice_id,
            "allow_recording": False,
        },
    }


class UnmuteClient:
    """Owns the WebSocket connection to Unmute for one session.

    Lifecycle:
        client = UnmuteClient(unmute_url, emit_event=session.emit)
        ok = await client.connect(agent_id, voice_id)
        if ok:
            # client is now live; if the connection drops, the
            # supervisor reconnects in the background and emits
            # status events. The session keeps using the same
            # client instance through reconnects.
            await client.send_audio(pcm_chunk)
        await client.close()

    All public methods are coroutine-safe (no thread interaction).
    Audio PCM crosses the thread boundary in ``audio_io.AudioIO`` before
    reaching this client.
    """

    def __init__(
        self,
        unmute_url: str,
        *,
        emit_event: EventEmitter,
        on_audio: Callable[[bytes], None] | None = None,
    ) -> None:
        self._unmute_url = unmute_url
        self._emit_event = emit_event

        # V1 (AGORA-003) — speaker sink for inbound TTS audio. Caller
        # passes a sync callable; we feed it 800-sample (1600-byte)
        # PCM int16 blocks at 24 kHz. The sink is expected to be
        # ``AudioIO.enqueue_output``, which is already thread-safe
        # (``queue.put_nowait`` with drop-oldest), so calling it
        # directly from this coroutine is fine. Without this, inbound
        # ``response.audio.delta`` events were dropped on the floor
        # and the speaker callback pulled from an empty queue → pure
        # silence.
        self._on_audio = on_audio

        self._ws: ClientConnection | None = None
        self._supervisor_task: asyncio.Task[None] | None = None

        # Phase 7.7c — Opus encoder. Unmute's backend reads inbound
        # audio via `sphn.OpusStreamReader.append_bytes` (the
        # `opus_bytes` variable name in upstream's main_websocket.py),
        # so the audio service has to encode raw PCM to Ogg/Opus
        # before sending. Lazily constructed on first send_audio so
        # tests that don't exercise the audio path don't pay the
        # encoder-init cost.
        self._opus_writer: Any = None

        # V1 (AGORA-003) — Opus DECODER, mirror of ``_opus_writer``.
        # Unmute sends TTS as base64-encoded Opus inside
        # ``response.audio.delta`` events; we decode here and forward
        # PCM to the speaker sink. Lazily constructed on the first
        # inbound delta.
        self._opus_reader: Any = None

        # V2-diag — first-time-only INFO-log flags. V1 emitted nothing
        # at INFO between "streams started" and "streams stopped", so
        # a perfectly-working audio path was visually indistinguishable
        # from a totally-no-op one in the log. These flags fire one
        # log line each at each chokepoint so the next operator-side
        # debug session can see EXACTLY where the path dies. Reset in
        # :meth:`close` so a reconnect re-logs from scratch — same
        # pattern as the lazy reader/writer.
        self._logged: dict[str, bool] = {}
        # V2-diag — periodic counter for decoded TTS blocks. Logged
        # every ``_DIAG_FRAME_LOG_INTERVAL`` blocks while the audio
        # path is hot, so the log shows ongoing activity without
        # ballooning at 30 Hz. Reset on close.
        self._diag_decoded_block_count: int = 0

        # V1 (AGORA-003) — short-tail of int16 PCM samples carried
        # between deltas so we only ever emit full
        # ``BLOCK_FRAMES``-sized blocks to the speaker. Short blocks
        # would be zero-padded by ``AudioIO._output_callback`` and
        # produce audible clicks.
        self._pcm_remainder: Any = None

        # Live connection state — kept in sync with what the supervisor
        # has most recently emitted. The session reads this to build
        # its "initial status on new GUI connect" snapshot so the GUI
        # sees the real current state even mid-reconnect.
        self._connection_state: str = "disconnected"

        self._agent_id: str = ""
        self._voice_id: str = ""

        # Transcript accumulator — drained on speech_stopped, reset to
        # empty after emission.
        self._transcript_buffer: str = ""

        # Speaking-edge tracking. We track our own emitted state so
        # the GUI sees clean rising/falling edges even when upstream
        # bursts response.audio.delta back-to-back.
        self._speaking: bool = False
        self._last_audio_delta_at: float = 0.0
        self._speaking_rising_task: asyncio.Task[None] | None = None

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    @property
    def connection_state(self) -> str:
        """Current live connection state — one of ``"disconnected"``,
        ``"connecting"``, ``"connected"``, ``"reconnecting"``. The
        session reads this when building its initial-status snapshot
        for a fresh GUI client so the GUI sees the real current state
        even while the supervisor is mid-reconnect."""
        return self._connection_state

    async def connect(self, agent_id: str, voice_id: str) -> bool:
        """Open the WebSocket and start the supervisor.

        Returns ``True`` if the first attempt succeeded (the
        supervisor is now running in the background). Returns
        ``False`` if the first attempt failed — the session bails;
        no supervisor task remains.
        """
        self._agent_id = agent_id
        self._voice_id = voice_id

        self._connection_state = "connecting"
        await self._emit(StatusEvent(
            connection="connecting",
            agent_id=agent_id,
            voice_id=voice_id,
        ))

        try:
            self._ws = await self._open_connection()
        except (OSError, WebSocketException) as exc:
            logger.warning(
                "voice-audio: Unmute connect failed (%s): %s",
                self._unmute_url, exc,
            )
            self._connection_state = "disconnected"
            await self._emit(StatusEvent(
                connection="disconnected",
                agent_id=agent_id,
                voice_id=voice_id,
            ))
            await self._emit_error(
                "unmute_unreachable",
                f"Could not reach Unmute at {self._unmute_url}: {exc}",
            )
            return False

        # Phase 7.7c — catch ConnectionClosed during the initial
        # session.update send. Unmute can crash mid-handshake with
        # code 1011 + a generic "internal server error" message
        # (auth issue, missing voice, GPU exhaustion, etc.); without
        # this catch the exception propagates up through handle_start
        # → dispatch → the control WS's read loop, taking the GUI
        # connection down with no actionable signal.
        try:
            await self._send_session_update()
        except (ConnectionClosed, WebSocketException) as exc:
            close_code = getattr(exc, "code", None)
            if close_code is None and hasattr(exc, "rcvd"):
                close_code = getattr(exc.rcvd, "code", None)
            close_reason = getattr(exc, "reason", "")
            if not close_reason and hasattr(exc, "rcvd"):
                close_reason = getattr(exc.rcvd, "reason", "") or ""
            logger.warning(
                "voice-audio: Unmute closed during session.update "
                "(code=%s reason=%s)", close_code, close_reason,
            )
            self._connection_state = "disconnected"
            await self._emit(StatusEvent(
                connection="disconnected",
                agent_id=agent_id,
                voice_id=voice_id,
            ))
            await self._emit_error(
                "unmute_unreachable",
                f"Unmute closed the WebSocket during session.update "
                f"(code={close_code} reason={close_reason!r}). "
                "Common causes: shim unreachable from container, "
                "KYUTAI_LLM_API_KEY mismatch, unknown voice_id, "
                "or GPU exhaustion. Check `docker compose logs "
                "unmute-backend`.",
            )
            return False

        self._connection_state = "connected"
        await self._emit(StatusEvent(
            connection="connected",
            agent_id=agent_id,
            voice_id=voice_id,
        ))

        # V2-diag — proof of life on the WS leg. If this never appears
        # in the log, the recv loop never starts and nothing else
        # below can fire either.
        if not self._logged.get("handshake"):
            self._logged["handshake"] = True
            logger.info(
                "voice-audio: Unmute handshake complete "
                "(agent=%s voice=%s url=%s)",
                agent_id, voice_id, self._unmute_url,
            )

        self._supervisor_task = asyncio.create_task(
            self._supervisor_loop(),
            name=f"voice-audio-unmute-supervisor-{agent_id}",
        )
        return True

    async def close(self) -> None:
        """Tear down the WebSocket and stop the supervisor.

        Idempotent. Cancellation-safe — if the supervisor is in the
        middle of a backoff sleep, it exits cleanly without leaving
        sockets open.
        """
        # Cancel speaking-rising debounce task if pending.
        if (
            self._speaking_rising_task is not None
            and not self._speaking_rising_task.done()
        ):
            self._speaking_rising_task.cancel()
            try:
                await self._speaking_rising_task
            except (asyncio.CancelledError, Exception):
                pass
            self._speaking_rising_task = None

        # Cancel the supervisor.
        if self._supervisor_task is not None and not self._supervisor_task.done():
            self._supervisor_task.cancel()
            try:
                await self._supervisor_task
            except (asyncio.CancelledError, Exception):
                pass
            self._supervisor_task = None

        # Close the active socket if any.
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:
                logger.exception("voice-audio: Unmute close failed")
            self._ws = None

        # Reset the Opus encoder on close so a reconnect starts a
        # fresh stream (Ogg headers are emitted on the first
        # append_pcm call after construction).
        self._opus_writer = None

        # V1 (AGORA-003) — symmetric reset for the decoder + the
        # sub-block PCM remainder so a reconnect doesn't try to feed
        # the new stream's Opus into the old decoder's state, and
        # doesn't prepend stale samples to the first decoded block.
        self._opus_reader = None
        self._pcm_remainder = None

        # V2-diag — clear the first-time flags + counter so a
        # reconnect re-logs every chokepoint from scratch. Without
        # this, a session that fails on the second turn would look
        # like the first turn never happened.
        self._logged.clear()
        self._diag_decoded_block_count = 0

        self._connection_state = "disconnected"

    async def send_audio(self, pcm: bytes) -> None:
        """Forward one PCM int16 chunk to Unmute, Ogg/Opus-encoded.

        Phase 7.7c — Unmute's backend pipeline expects Opus on the
        inbound side (``opus_reader.append_bytes`` in
        ``unmute/main_websocket.py:470``). Sending raw PCM bytes
        produces "unexpected ogg capture pattern" ValueErrors on the
        server. We convert int16 PCM → float32 → ``sphn.OpusStreamWriter``,
        then base64-encode the resulting Ogg/Opus bytes for the
        ``input_audio_buffer.append`` event.

        The encoder buffers internally; ``append_pcm`` may return
        empty bytes for small chunks (the buffer isn't full enough to
        produce an Opus packet). That's fine — we just don't send that
        frame on the wire; the next chunk gets concatenated and
        eventually produces packet bytes.

        No-op when not currently connected (drop-on-floor — the
        supervisor's reconnect cadence is the operator-visible signal,
        not the audio backlog).
        """
        if self._ws is None:
            return

        # Lazy-init the encoder on first send.
        if self._opus_writer is None:
            import sphn  # type: ignore[import-untyped]
            self._opus_writer = sphn.OpusStreamWriter(24_000)

        # int16 PCM bytes → float32 numpy array in [-1.0, 1.0].
        import numpy as np
        int16 = np.frombuffer(pcm, dtype=np.int16)
        # Defensive: bail on a truncated frame so the encoder's
        # internal state isn't corrupted by a non-int16-aligned chunk.
        if int16.size == 0:
            return
        float32 = (int16.astype(np.float32) / 32768.0)

        # Encode. Returns bytes; may be empty if the encoder is
        # still buffering.
        opus_bytes = await asyncio.to_thread(
            self._opus_writer.append_pcm, float32,
        )
        if not opus_bytes:
            return

        payload = {
            "type": "input_audio_buffer.append",
            "audio": base64.b64encode(opus_bytes).decode("ascii"),
        }
        # V2-diag — first outbound Opus frame. If handshake fires but
        # this never does, the audio pump never delivered a mic frame
        # OR the encoder is still buffering — neither would surface
        # without this line.
        if not self._logged.get("first_outbound"):
            self._logged["first_outbound"] = True
            logger.info(
                "voice-audio: first outbound Opus frame encoded "
                "(opus_bytes=%d, b64_bytes=%d)",
                len(opus_bytes), len(payload["audio"]),
            )
        try:
            await self._ws.send(json.dumps(payload))
        except ConnectionClosed:
            logger.debug(
                "voice-audio: Unmute connection closed during send_audio"
            )

    async def send_command(self, command: dict[str, Any]) -> None:
        """Send a JSON control message to Unmute (e.g., a fresh
        ``session.update`` for a voice change). No-op when not
        connected.

        Note that :meth:`set_voice` is the preferred mid-session
        voice-change path — it goes through the same `session.update`
        machinery and updates the local ``voice_id`` so a reconnect
        replays the right voice.
        """
        if self._ws is None:
            return
        try:
            await self._ws.send(json.dumps(command))
        except ConnectionClosed:
            logger.debug(
                "voice-audio: Unmute connection closed during send_command"
            )

    async def set_voice(self, voice_id: str) -> None:
        """Change the active voice. Updates the local state so a
        subsequent reconnect uses the new voice in its session.update,
        and forwards a fresh session.update to the current connection."""
        self._voice_id = voice_id
        if self._ws is None:
            return
        await self.send_command(_build_session_update(voice_id))

    # ------------------------------------------------------------------
    # Internals — connection + supervisor
    # ------------------------------------------------------------------

    async def _open_connection(self) -> ClientConnection:
        """Open one WebSocket with the upstream's required subprotocol.
        Raises on failure (caller decides how to react)."""
        return await websockets.connect(
            self._unmute_url,
            subprotocols=[websockets.Subprotocol("realtime")],
        )

    async def _send_session_update(self) -> None:
        """Send the initial session.update with our current voice.
        Idempotent if called twice with the same voice."""
        if self._ws is None:
            return
        payload = _build_session_update(self._voice_id)
        await self._ws.send(json.dumps(payload))

    async def _supervisor_loop(self) -> None:
        """Run the recv loop; on disconnect, reconnect with backoff.

        Reconnect schedule (protocol §8): 1, 2, 4, 8, 16, 30, 30, ...
        seconds. Reset to 1 s after a successful reconnect. No retry
        cap. Cancellation drops the current sleep / connect cleanly.
        """
        attempt = 0
        try:
            while True:
                # Run the recv loop until the connection drops.
                if self._ws is not None:
                    try:
                        await self._recv_loop()
                    except ConnectionClosed:
                        pass
                    except Exception as exc:
                        logger.exception(
                            "voice-audio: Unmute recv loop crashed: %s", exc,
                        )
                        await self._emit_error(
                            "internal_error",
                            f"Unmute recv loop failed: {exc}",
                        )

                # Recv loop exited → connection is gone.
                self._ws = None
                attempt = 1

                # Reconnect loop.
                while True:
                    delay = _backoff_for_attempt(attempt)
                    self._connection_state = "reconnecting"
                    await self._emit(StatusEvent(
                        connection="reconnecting",
                        agent_id=self._agent_id,
                        voice_id=self._voice_id,
                        attempt=attempt,
                    ))
                    await asyncio.sleep(delay)

                    try:
                        self._ws = await self._open_connection()
                    except (OSError, WebSocketException) as exc:
                        logger.info(
                            "voice-audio: Unmute reconnect attempt %d failed: %s",
                            attempt, exc,
                        )
                        attempt += 1
                        continue

                    # Reconnect succeeded — restore session, reset
                    # attempt counter, jump back to the outer loop
                    # to run the recv loop again.
                    await self._send_session_update()
                    self._connection_state = "connected"
                    await self._emit(StatusEvent(
                        connection="connected",
                        agent_id=self._agent_id,
                        voice_id=self._voice_id,
                    ))
                    break
        except asyncio.CancelledError:
            logger.debug("voice-audio: Unmute supervisor cancelled")
            raise

    # ------------------------------------------------------------------
    # Internals — recv loop + dispatch
    # ------------------------------------------------------------------

    async def _recv_loop(self) -> None:
        """Consume Unmute's WebSocket frames and emit protocol events.

        Binary frames are NOT used by upstream (verified against
        the pinned commit); we accept-and-drop them defensively in
        case a future version changes that. Text frames are JSON
        events per `openai_realtime_api_events.py`.
        """
        assert self._ws is not None
        async for frame in self._ws:
            if isinstance(frame, (bytes, bytearray)):
                # Upstream doesn't send binary in the pinned commit;
                # tolerate and drop.
                continue
            try:
                payload = json.loads(frame)
            except json.JSONDecodeError:
                logger.debug(
                    "voice-audio: non-JSON Unmute text frame, skipping"
                )
                continue
            if not isinstance(payload, dict):
                continue
            await self._dispatch_inbound(payload)

    async def _dispatch_inbound(self, payload: dict[str, Any]) -> None:
        """Translate one upstream event into a protocol Event (or
        side-effect such as updating the speaking debounce state).

        Only the event types we surface are handled here; unknown
        types are logged at DEBUG and dropped. The full upstream
        event taxonomy is in
        `kyutai-labs/unmute @ 4f1e394 — openai_realtime_api_events.py`.
        """
        event_type = payload.get("type")

        # V2-diag — proof Unmute is actually sending us anything. If
        # this never fires, the recv loop is parked on ``async for
        # frame in self._ws`` waiting on a socket Unmute never writes
        # to. Logs the first event's type so we can see whether
        # Unmute opened with session.updated, jumped straight to a
        # transcript, or something unexpected.
        if not self._logged.get("first_inbound"):
            self._logged["first_inbound"] = True
            logger.info(
                "voice-audio: first inbound Unmute event: type=%s",
                event_type,
            )

        if event_type == "conversation.item.input_audio_transcription.delta":
            delta = payload.get("delta", "")
            if isinstance(delta, str) and delta:
                self._transcript_buffer += delta
                await self._emit(TranscriptEvent(text=delta, final=False))
            return

        if event_type == "input_audio_buffer.speech_stopped":
            # Synthesise the "transcription complete" signal upstream
            # doesn't emit. Drain the accumulator and reset.
            text = self._transcript_buffer
            self._transcript_buffer = ""
            await self._emit(TranscriptEvent(text=text, final=True))
            return

        if event_type == "response.audio.delta":
            # V2-diag — first inbound TTS frame. If the handshake log
            # fires but THIS never does, Unmute connected but never
            # produced TTS — the shim → Unmute LLM path is broken,
            # not V1's audio path.
            if not self._logged.get("first_audio_delta"):
                self._logged["first_audio_delta"] = True
                delta_b64 = payload.get("delta") or ""
                logger.info(
                    "voice-audio: first response.audio.delta received "
                    "(b64_len=%d)", len(delta_b64),
                )
            # V1 (AGORA-003) — the speaking-edge debounce and the
            # PCM-to-speaker decode are both driven by this event.
            # Keep them in this order so that the GUI's speaking
            # indicator can light up while the first Opus packet is
            # still in the decoder's framing latency (~20 ms).
            await self._on_audio_delta()
            await self._handle_audio_payload(payload)
            return

        if event_type == "response.audio.done":
            await self._on_audio_done()
            return

        if event_type == "error":
            await self._emit_error_from_upstream(payload)
            return

        # Known-but-not-surfaced (debug-only): response.created,
        # response.text.{delta,done}, response.audio_transcript.delta,
        # input_audio_buffer.speech_started, session.updated,
        # unmute.interrupted_by_vad, unmute.additional_outputs, etc.
        logger.debug(
            "voice-audio: Unmute event ignored: type=%s keys=%s",
            event_type, list(payload.keys()),
        )

    # ------------------------------------------------------------------
    # Internals — speaking edge tracking
    # ------------------------------------------------------------------

    async def _on_audio_delta(self) -> None:
        """Rising-edge handler with debounce.

        We track the timestamp of the last delta and schedule a
        "rising edge" task that only fires the speaking=True event if
        no debounce-canceller ran first. This collapses tight bursts
        of deltas into a single rising edge per utterance.
        """
        self._last_audio_delta_at = time.monotonic()
        if self._speaking:
            return

        # If a rising-edge task is already pending, the new delta
        # extends its grace window (the task reads
        # _last_audio_delta_at when it fires).
        if (
            self._speaking_rising_task is not None
            and not self._speaking_rising_task.done()
        ):
            return

        self._speaking_rising_task = asyncio.create_task(
            self._fire_speaking_rising_edge(),
            name="voice-audio-speaking-debounce",
        )

    async def _fire_speaking_rising_edge(self) -> None:
        """Wait the debounce window, then emit speaking=True if no
        falling edge intervened. Re-scheduled if more deltas arrive
        during the wait — but only when ``_speaking`` is still False.
        """
        try:
            await asyncio.sleep(_SPEAKING_DEBOUNCE_S)
        except asyncio.CancelledError:
            raise
        if self._speaking:
            # response.audio.done already ran in the meantime;
            # rising edge is moot.
            return
        self._speaking = True
        await self._emit(SpeakingEvent(value=True))

    # ------------------------------------------------------------------
    # V1 (AGORA-003) — inbound TTS decode + speaker forwarding
    # ------------------------------------------------------------------

    async def _handle_audio_payload(self, payload: dict[str, Any]) -> None:
        """Decode one inbound ``response.audio.delta`` payload and
        forward decoded PCM blocks to the speaker sink.

        The Opus stream is *not* framed per-delta — Unmute hands us
        whatever Ogg/Opus bytes are ready, and ``sphn.OpusStreamReader``
        returns the decoded float32 samples for whatever frames are
        now complete. We carry sub-block remainders across deltas so
        the speaker callback never receives short blocks (which would
        be zero-padded and click audibly).

        The sphn calls block (Rust through PyO3 with the GIL released);
        run them via ``asyncio.to_thread`` to keep the event loop
        responsive, matching the pattern in :meth:`send_audio`.
        """
        if self._on_audio is None:
            return
        delta = payload.get("delta")
        if not delta or not isinstance(delta, str):
            return
        try:
            opus_bytes = base64.b64decode(delta)
        except (ValueError, TypeError):
            logger.debug(
                "voice-audio: malformed response.audio.delta base64 — dropped"
            )
            return
        if not opus_bytes:
            return

        # Lazy-init the decoder. 24 kHz matches both the encoder and
        # AudioIO's sample rate. The reader is cheap (~us); init on
        # first delta so tests that don't exercise this path don't
        # pay anything.
        import numpy as np
        if self._opus_reader is None:
            import sphn  # type: ignore[import-untyped]
            self._opus_reader = sphn.OpusStreamReader(24_000)

        # NOTE on sphn API: on the pinned version, ``append_bytes``
        # returns the float32 PCM that was decoded as a result of the
        # input bytes (one combined call — no separate ``read_pcm()``
        # drain). Calling ``append_bytes(b"")`` afterwards returns an
        # empty array; we don't loop on it.
        pcm_f32 = await asyncio.to_thread(
            self._opus_reader.append_bytes, opus_bytes,
        )
        if pcm_f32.size == 0:
            return

        # float32 [-1, 1] → int16 with clipping. Multiplying by
        # 32768.0 matches the encoder's ``int16 / 32768.0`` round-trip
        # so the gain is unity end-to-end; clip to int16 range to
        # absorb the [-1, +1) → ±32768 over-range at the top end.
        pcm_i16 = np.clip(
            pcm_f32 * 32768.0, -32768, 32767,
        ).astype(np.int16)

        # Prepend any sub-block remainder from the previous delta so a
        # 320-sample tail from delta N and a 600-sample head from
        # delta N+1 combine into a single 920-sample buffer →
        # one 800-sample block emitted, 120 carried again.
        if (
            self._pcm_remainder is not None
            and self._pcm_remainder.size > 0
        ):
            pcm_i16 = np.concatenate([self._pcm_remainder, pcm_i16])

        # Split into BLOCK_FRAMES (800) sample chunks. Anything below
        # one full block is carried for next time. We import the block
        # constant here to keep this module's import surface minimal
        # in the no-audio-path case.
        from agora.voice_audio.audio_io import BLOCK_FRAMES
        n_blocks = pcm_i16.size // BLOCK_FRAMES
        # V2-diag — the very first block to reach the sink. If this
        # appears in the log but the speaker-pull line never does,
        # blocks reach AudioIO's output queue but PortAudio never
        # drains them (output device wrong, callback dead, …).
        if n_blocks > 0 and not self._logged.get("first_decoded_block"):
            self._logged["first_decoded_block"] = True
            logger.info(
                "voice-audio: first decoded PCM block fed to sink "
                "(samples_in_delta=%d, blocks=%d, remainder=%d)",
                pcm_i16.size, n_blocks,
                pcm_i16.size - n_blocks * BLOCK_FRAMES,
            )
        for i in range(n_blocks):
            block = pcm_i16[i * BLOCK_FRAMES:(i + 1) * BLOCK_FRAMES]
            try:
                self._on_audio(block.tobytes())
            except Exception:
                # Sink is operator-supplied — isolate it. A crash in
                # the speaker queue should not kill the recv loop.
                logger.exception(
                    "voice-audio: on_audio sink raised"
                )
        # V2-diag — periodic heartbeat so a long utterance produces
        # ongoing log signal, not a single first-block line followed
        # by silence (which would be ambiguous between "still running"
        # and "stalled").
        if n_blocks > 0:
            self._diag_decoded_block_count += n_blocks
            ratio = self._diag_decoded_block_count // _DIAG_FRAME_LOG_INTERVAL
            prev_ratio = (
                (self._diag_decoded_block_count - n_blocks)
                // _DIAG_FRAME_LOG_INTERVAL
            )
            if ratio > prev_ratio:
                logger.info(
                    "voice-audio: TTS decode heartbeat: %d blocks "
                    "fed to sink (~%.1f s of audio)",
                    self._diag_decoded_block_count,
                    self._diag_decoded_block_count
                    * BLOCK_FRAMES / 24_000,
                )

        # Carry the trailing < BLOCK_FRAMES samples. ``.copy()`` so
        # the underlying buffer isn't held across the next concat.
        remainder_start = n_blocks * BLOCK_FRAMES
        if remainder_start < pcm_i16.size:
            self._pcm_remainder = pcm_i16[remainder_start:].copy()
        else:
            self._pcm_remainder = None

    async def _on_audio_done(self) -> None:
        """Falling edge — immediate, no debounce. Cancels any pending
        rising-edge task."""
        if (
            self._speaking_rising_task is not None
            and not self._speaking_rising_task.done()
        ):
            self._speaking_rising_task.cancel()
            try:
                await self._speaking_rising_task
            except (asyncio.CancelledError, Exception):
                pass
            self._speaking_rising_task = None
        if not self._speaking:
            return
        self._speaking = False
        await self._emit(SpeakingEvent(value=False))

    # ------------------------------------------------------------------
    # Internals — error mapping + emit helpers
    # ------------------------------------------------------------------

    async def _emit_error_from_upstream(self, payload: dict[str, Any]) -> None:
        """Map an upstream `error` event into our protocol ErrorEvent.

        Upstream shape (from ``ErrorDetails``):
            error: {type:str, code:str?, message:str, param:str?, details:object?}

        We surface ``internal_error`` as the protocol code unless the
        upstream code maps to one of our recognised codes — extensible
        as we discover real mappings during integration testing.
        """
        error_obj = payload.get("error")
        if not isinstance(error_obj, dict):
            await self._emit(ErrorEvent(
                code="internal_error",
                message="Upstream emitted an error event with no error object.",
            ))
            return

        message = error_obj.get("message", "Upstream error.")
        upstream_code = error_obj.get("code") or ""
        details: dict[str, Any] = {}
        if "type" in error_obj:
            details["upstream_type"] = error_obj["type"]
        if upstream_code:
            details["upstream_code"] = upstream_code

        await self._emit(ErrorEvent(
            code="internal_error",
            message=str(message),
            details=details,
        ))

    async def _emit(self, event: Event) -> None:
        await self._emit_event(event)

    async def _emit_error(self, code: str, message: str) -> None:
        await self._emit(ErrorEvent(code=code, message=message))
