"""WebSocket client to the Unmute backend.

7.6a-1 scope: single connection attempt; on success the recv loop
runs and produces stub events that match the protocol shape; on any
disconnect (clean or abrupt) the client emits a ``disconnected``
status and stops. **No reconnect.** 7.6a-2 wires the supervisor with
exponential backoff per `docs/phase7_voice_audio_protocol.md` §8.

The actual Unmute wire format is NOT verified or pinned here. Inbound
frames are accepted but their parsing is best-effort; emit stub
``transcript`` / ``speaking`` events on any received JSON frame so
the GUI can be wired against the shape. 7.6a-2 closes this open item
(spec §12).
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any

import websockets
from websockets.asyncio.client import ClientConnection

from agora.voice_audio.protocol import (
    Event,
    SpeakingEvent,
    StatusEvent,
    TranscriptEvent,
)

logger = logging.getLogger(__name__)


# Type alias: how the client surfaces events. The session installs
# this; in tests it's a list-appender.
EventSink = Callable[[Event], Awaitable[None]] | Callable[[Event], None]


class UnmuteClient:
    """Owns the WebSocket to ``ws://<unmute>/ws`` for one session.

    Lifecycle:
        client = UnmuteClient(unmute_url, emit_event=session.emit)
        await client.connect(agent_id, voice_id)
        # ... session active; client.send_audio() pushes PCM ...
        await client.close()

    Threading model: pure asyncio. All work runs on the event loop
    that called :meth:`connect`. Audio PCM crosses the thread boundary
    *before* reaching this client (see ``audio_io.AudioIO``).
    """

    def __init__(
        self,
        unmute_url: str,
        *,
        emit_event: EventSink,
    ) -> None:
        self._unmute_url = unmute_url
        self._emit_event = emit_event
        self._ws: ClientConnection | None = None
        self._recv_task: asyncio.Task[None] | None = None
        self._agent_id: str = ""
        self._voice_id: str = ""

    # ------------------------------------------------------------------
    # Connect / close
    # ------------------------------------------------------------------

    async def connect(self, agent_id: str, voice_id: str) -> bool:
        """Open the WebSocket. Returns True on success, False on
        connect failure (and emits the appropriate status / error)."""
        self._agent_id = agent_id
        self._voice_id = voice_id

        await self._emit(StatusEvent(
            connection="connecting",
            agent_id=agent_id,
            voice_id=voice_id,
        ))

        try:
            self._ws = await websockets.connect(self._unmute_url)
        except (OSError, websockets.exceptions.WebSocketException) as exc:
            logger.warning(
                "voice-audio: Unmute connect failed (%s): %s",
                self._unmute_url, exc,
            )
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

        await self._emit(StatusEvent(
            connection="connected",
            agent_id=agent_id,
            voice_id=voice_id,
        ))
        self._recv_task = asyncio.create_task(
            self._recv_loop(),
            name=f"voice-audio-recv-{agent_id}",
        )
        return True

    async def close(self) -> None:
        """Tear down the WebSocket and cancel the recv loop."""
        if self._recv_task is not None and not self._recv_task.done():
            self._recv_task.cancel()
            try:
                await self._recv_task
            except (asyncio.CancelledError, Exception):
                # Cancellation is expected; suppress any other lingering
                # error from the recv loop teardown.
                pass
            self._recv_task = None

        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:
                logger.exception("voice-audio: Unmute close failed")
            self._ws = None

    # ------------------------------------------------------------------
    # Outbound
    # ------------------------------------------------------------------

    async def send_audio(self, pcm: bytes) -> None:
        """Forward one PCM chunk to Unmute. No-op when not connected.

        7.6a-1 sends the raw PCM frame. The actual upstream protocol
        may want a specific framing or wrapper — 7.6a-2 verifies and
        adjusts if needed. For 7.6a-1, we get the shape into place.
        """
        if self._ws is None:
            return
        try:
            await self._ws.send(pcm)
        except websockets.exceptions.ConnectionClosed:
            logger.info("voice-audio: Unmute connection closed during send")

    async def send_command(self, command: dict[str, Any]) -> None:
        """Send a JSON control message to Unmute (e.g., voice change).

        7.6a-1 ships the call path; the actual upstream control-message
        shapes are documented during 7.6a-2.
        """
        if self._ws is None:
            return
        try:
            await self._ws.send(json.dumps(command))
        except websockets.exceptions.ConnectionClosed:
            logger.info("voice-audio: Unmute connection closed during send")

    # ------------------------------------------------------------------
    # Inbound
    # ------------------------------------------------------------------

    async def _recv_loop(self) -> None:
        """Consume Unmute's WebSocket frames and emit stub events.

        7.6a-1 emits a stub ``transcript`` / ``speaking`` for any JSON
        frame received. Binary frames are assumed to be TTS PCM and
        are silently dropped here — 7.6a-2 wires them to
        ``AudioIO.enqueue_output``. The point of 7.6a-1 is that the
        event shape exists for the GUI to bind against.
        """
        assert self._ws is not None
        try:
            async for frame in self._ws:
                if isinstance(frame, (bytes, bytearray)):
                    # Treat as inbound TTS PCM. 7.6a-1 does not route it
                    # to playback (no AudioIO handle here yet — that's
                    # session.py's responsibility in 7.6a-2).
                    continue
                # Text frame — try as JSON. On failure, log and skip.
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
        except asyncio.CancelledError:
            raise
        except websockets.exceptions.ConnectionClosed:
            logger.info(
                "voice-audio: Unmute connection closed (recv loop exit)"
            )
            await self._emit(StatusEvent(
                connection="disconnected",
                agent_id=self._agent_id,
                voice_id=self._voice_id,
            ))
            await self._emit_error(
                "unmute_disconnected",
                "Unmute closed the WebSocket.",
            )
        except Exception as exc:
            logger.exception(
                "voice-audio: Unmute recv loop crashed: %s", exc
            )
            await self._emit_error(
                "internal_error",
                f"Unmute recv loop failed: {exc}",
            )

    async def _dispatch_inbound(self, payload: dict[str, Any]) -> None:
        """Stub mapping from inbound JSON to protocol events.

        Real upstream payload shapes are pinned in 7.6a-2 (spec §12
        open item). For 7.6a-1, recognise a permissive set of likely
        shapes so the GUI consumer can be wired and tested:

        - Any payload with ``"text"`` is a transcript; ``final`` taken
          from the payload if present, else False.
        - Any payload with ``"speaking"`` is a speaking edge.
        - Anything else is logged and dropped.

        These guesses MUST be revisited in 7.6a-2 against the pinned
        upstream commit.
        """
        if "text" in payload:
            text = payload.get("text", "")
            final = bool(payload.get("final", False))
            if isinstance(text, str) and text:
                await self._emit(TranscriptEvent(text=text, final=final))
                return

        if "speaking" in payload:
            value = bool(payload.get("speaking", False))
            await self._emit(SpeakingEvent(value=value))
            return

        logger.debug(
            "voice-audio: Unmute frame with no recognised fields: %s",
            list(payload.keys()),
        )

    # ------------------------------------------------------------------
    # Emit helpers
    # ------------------------------------------------------------------

    async def _emit(self, event: Event) -> None:
        result = self._emit_event(event)
        if asyncio.iscoroutine(result):
            await result

    async def _emit_error(self, code: str, message: str) -> None:
        from agora.voice_audio.protocol import ErrorEvent
        await self._emit(ErrorEvent(code=code, message=message))
