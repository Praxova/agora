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

            # Connect to Unmute (single attempt in 7.6a-1).
            self._unmute = UnmuteClient(
                self.unmute_url,
                emit_event=self.emit_event,
            )
            self._connection = "connecting"
            ok = await self._unmute.connect(agent_id, voice_id)
            if ok:
                self._connection = "connected"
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
        if self._unmute is not None:
            await self._unmute.close()
            self._unmute = None

        self.audio_io.on_level = None
        self.audio_io.stop()

        self._agent_id = ""
        self._voice_id = ""
        self._connection = "disconnected"
        await self.emit_event(StatusEvent(connection="disconnected"))
