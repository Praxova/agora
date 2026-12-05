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

"""GUI-side WebSocket client to the audio I/O service.

One :class:`VoiceClient` per chat widget. Connects to the audio
service's control WebSocket on ``ws://127.0.0.1:8003/control``, sends
``start(agent_id, voice_id)`` after the initial ``disconnected``
status, and translates inbound events into Qt signals the chat widget
consumes.

Implements the GUI-side half of the protocol in
``docs/phase7_voice_audio_protocol.md``:

  - **Reconnect** with 1/2/4/8/16/30 s backoff, no cap (spec §9).
  - **State emission** via :attr:`connection_changed` so the chat
    widget can surface reconnecting status to the user.
  - **Channel-only event surface** — the GUI doesn't need full
    fidelity, just mic-level / speaking edges / final transcripts /
    errors. Internal lifecycle (status, pong) drives `connection_changed`.
  - **Supersede handling** — when the audio service closes with
    WebSocket code 4001 (``superseded`` per protocol §2), emit the
    ``superseded`` connection state so the chat widget can revert its
    mode to OFF gracefully.

Threading: pure asyncio + Qt signals. The codebase uses
``asyncio.ensure_future`` from Qt slots (QtAsyncio bridges the loops),
so signal emission from a coroutine reaches Qt's main thread directly
without ``QueuedConnection`` gymnastics.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import logging
import os
import threading
from typing import Any

import websockets
from PySide6.QtCore import QObject, Signal
from websockets.asyncio.client import ClientConnection
from websockets.exceptions import ConnectionClosed, WebSocketException

logger = logging.getLogger(__name__)


def _is_qt_event_loop() -> bool:
    """True when the current running loop is QtAsyncio's QAsyncioEventLoop.

    QtAsyncio doesn't implement ``loop.create_connection()`` (or
    ``getaddrinfo``, ``subprocess_exec`` …) — the same class of
    incompatibility handled by ``core.database`` and ``mcp.manager``.
    When detected, we dispatch all WebSocket I/O to a background
    SelectorEventLoop thread.
    """
    try:
        loop = asyncio.get_running_loop()
        return type(loop).__name__ == "QAsyncioEventLoop"
    except RuntimeError:
        return False


# Reconnect schedule — mirrors the audio-service side from 7.6a-2
# (`unmute_client._BACKOFF_SCHEDULE_S`). Indices past the end cap at
# the last entry; no retry cap.
_BACKOFF_SCHEDULE_S: tuple[float, ...] = (1.0, 2.0, 4.0, 8.0, 16.0, 30.0)

# WebSocket close code the audio service uses to indicate "another
# client took over". Protocol §2.
_SUPERSEDED_CLOSE_CODE = 4001

# Default voice ID — operator-overridable via env var. Upstream's
# tts.toml carries this same default; using it here keeps the GUI
# pointing at the same voice the upstream config validates against.
# Per §13 YAML hygiene flag, per-agent voice picking is deferred to
# post-Phase-7.
_DEFAULT_VOICE_ENV = "AGORA_DEFAULT_VOICE_ID"
_DEFAULT_VOICE_FALLBACK = "unmute-prod-website/default_voice.wav"


def default_voice_id(
    agent_id: str | None = None,
    registry: Any | None = None,
) -> str:
    """The voice ID the GUI sends in ``start`` commands.

    Resolution order (Phase 7.7b):

    1. **Per-agent** — when both ``agent_id`` and ``registry`` are
       supplied, look up the agent's config and return its
       ``voice.unmute_voice`` field. The §10-canonical per-agent
       picking path.
    2. **Env var override** — ``AGORA_DEFAULT_VOICE_ID`` lets an
       operator switch all agents to a single voice without editing
       YAML, useful for stack-wide testing.
    3. **Hardcoded fallback** — upstream Unmute's stock default voice.

    Args:
        agent_id: Optional agent identifier for per-agent lookup.
        registry: Optional :class:`agora.core.registry.AgentRegistry`
            (or any object exposing ``get(agent_id)`` returning an
            :class:`AgentConfig`). Typed as ``Any`` to avoid a hard
            import cycle between the GUI and the core registry.

    Returns:
        A voice ID string the audio service will forward to Unmute
        in the session.update event.
    """
    if agent_id and registry is not None:
        config = registry.get(agent_id)
        if config is not None:
            voice = getattr(config, "voice", None)
            unmute_voice = getattr(voice, "unmute_voice", None)
            if isinstance(unmute_voice, str) and unmute_voice:
                return unmute_voice
    return os.environ.get(_DEFAULT_VOICE_ENV) or _DEFAULT_VOICE_FALLBACK


def _backoff_for_attempt(attempt: int) -> float:
    """Delay before attempt ``attempt`` (1-indexed); caps at the last
    entry in the schedule."""
    idx = max(0, attempt - 1)
    if idx >= len(_BACKOFF_SCHEDULE_S):
        return _BACKOFF_SCHEDULE_S[-1]
    return _BACKOFF_SCHEDULE_S[idx]


class VoiceClient(QObject):
    """GUI-side WebSocket client to the audio service control channel.

    Lifecycle:
        client = VoiceClient(parent=chat_widget)
        client.start("agent-a", "voice-x")    # starts the session
        ...                                    # signals fire as events arrive
        await client.stop()                    # sends `stop` + closes WS

    Qt signals (all marshalled onto the main thread via Qt's signal
    machinery; safe to connect from QWidget slots):

      - ``connection_changed(state: str, attempt: int)``:
        ``state`` is one of ``"disconnected"`` / ``"connecting"`` /
        ``"connected"`` / ``"reconnecting"`` / ``"superseded"``;
        ``attempt`` is meaningful only when ``state == "reconnecting"``.
      - ``mic_level(level: float)``: 0.0–1.0, ~30 Hz; the chat widget
        forwards to the VU meter.
      - ``speaking(value: bool)``: edge-triggered; the chat widget
        forwards to its "agent speaking" indicator.
      - ``transcript_final(text: str)``: complete-turn transcript on
        ``input_audio_buffer.speech_stopped``. Partial transcripts
        (``final=false``) are received but NOT emitted (per 7.6b-2
        locked decision).
      - ``error_event(code: str, message: str)``: surface to existing
        chat-widget status mechanism (e.g., ``_add_tool_indicator``).
    """

    connection_changed = Signal(str, int)
    mic_level = Signal(float)
    speaking = Signal(bool)
    transcript_final = Signal(str)
    error_event = Signal(str, str)

    def __init__(
        self,
        service_host: str = "127.0.0.1",
        service_port: int = 8003,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._url = f"ws://{service_host}:{service_port}/control"

        self._supervisor_task: asyncio.Task[None] | None = None
        self._supervisor_future: concurrent.futures.Future | None = None
        self._ws: ClientConnection | None = None

        # Session state — captured at start(), restored on reconnect.
        self._agent_id: str = ""
        self._voice_id: str = ""
        self._active: bool = False

        # Live state for the chat widget's "current state" reads.
        self._connection_state: str = "disconnected"

        # Background event loop for QtAsyncio compatibility. Lazily
        # created on first use; one thread per VoiceClient. Not shared
        # across widgets — each chat widget's voice client has its own
        # so a stuck client doesn't block another's I/O.
        self._bg_loop: asyncio.AbstractEventLoop | None = None
        self._bg_thread: threading.Thread | None = None

    # ------------------------------------------------------------------
    # Background loop management (QtAsyncio compatibility)
    # ------------------------------------------------------------------

    def _ensure_bg_loop(self) -> None:
        """Start a background SelectorEventLoop thread if QtAsyncio is
        the current running loop. Idempotent — only starts once.

        When NOT under QtAsyncio (tests on a real asyncio loop, CLI
        startup) we run the supervisor directly on the current loop;
        no background thread is created.
        """
        if self._bg_loop is not None:
            return
        if not _is_qt_event_loop():
            return

        self._bg_loop = asyncio.SelectorEventLoop()

        def _run() -> None:
            assert self._bg_loop is not None
            asyncio.set_event_loop_policy(asyncio.DefaultEventLoopPolicy())
            asyncio.set_event_loop(self._bg_loop)
            self._bg_loop.run_forever()

        self._bg_thread = threading.Thread(
            target=_run,
            daemon=True,
            name=f"agora-voice-client-{id(self):x}",
        )
        self._bg_thread.start()
        logger.debug("voice-client: started background loop thread")

    # ------------------------------------------------------------------
    # Public API — driven by chat widget slots.
    # ------------------------------------------------------------------

    @property
    def connection_state(self) -> str:
        return self._connection_state

    @property
    def active(self) -> bool:
        return self._active

    def start(self, agent_id: str, voice_id: str) -> None:
        """Begin a voice session for ``agent_id`` using ``voice_id``.

        Synchronous wrapper that schedules the supervisor on either
        the running loop (standard asyncio) or a background
        SelectorEventLoop (QtAsyncio). Safe to call from a Qt slot.

        Idempotent: a second ``start`` with the same arguments while
        the session is active is a no-op. Different arguments trigger
        a clean stop + restart on the same loop.
        """
        if self._active:
            if (self._agent_id, self._voice_id) == (agent_id, voice_id):
                return
            # Different session requested — schedule a stop-then-start.
            self._schedule(self._restart(agent_id, voice_id))
            return

        self._agent_id = agent_id
        self._voice_id = voice_id
        self._active = True
        self._schedule(self._supervisor())

    def _schedule(self, coro) -> None:
        """Run ``coro`` on the appropriate loop.

        Under QtAsyncio: dispatched to the background SelectorEventLoop
        via ``run_coroutine_threadsafe`` and tracked as a
        ``concurrent.futures.Future``.

        Under standard asyncio: scheduled on the current loop via
        ``asyncio.ensure_future`` and tracked as a normal ``Task``.
        Tests use this path.
        """
        self._ensure_bg_loop()
        if self._bg_loop is not None:
            future = asyncio.run_coroutine_threadsafe(coro, self._bg_loop)
            self._supervisor_future = future
        else:
            self._supervisor_task = asyncio.ensure_future(coro)

    async def stop(self) -> None:
        """Send ``stop`` (best effort) and tear down the WebSocket.

        Idempotent. Cancellation-safe. When running under QtAsyncio,
        the actual teardown is dispatched to the background loop so
        ``ws.close()`` doesn't hit ``QAsyncioEventLoop.create_connection()``.
        """
        self._active = False

        if self._bg_loop is not None:
            # Dispatch the teardown to the bg loop and await its
            # completion from the Qt loop via wrap_future.
            future = asyncio.run_coroutine_threadsafe(
                self._do_stop(), self._bg_loop,
            )
            try:
                await asyncio.wrap_future(future)
            except (concurrent.futures.CancelledError, asyncio.CancelledError):
                pass
            except Exception:
                logger.exception(
                    "voice-client: stop dispatch to bg loop raised"
                )
        else:
            await self._do_stop()

        self._set_state("disconnected")

    async def _do_stop(self) -> None:
        """Actual teardown — runs on whichever loop owns the WebSocket
        (bg loop under QtAsyncio, current loop under standard asyncio).
        """
        # Best-effort send of `stop` so the audio service can release
        # its mic + Unmute connection before we drop the socket.
        if self._ws is not None:
            try:
                await self._ws.send(json.dumps({"type": "stop"}))
            except (ConnectionClosed, WebSocketException, OSError):
                pass

        # Cancel the running supervisor (whichever flavour).
        if self._supervisor_task is not None and not self._supervisor_task.done():
            self._supervisor_task.cancel()
            try:
                await self._supervisor_task
            except (asyncio.CancelledError, Exception):
                pass
            self._supervisor_task = None
        if self._supervisor_future is not None and not self._supervisor_future.done():
            self._supervisor_future.cancel()
            self._supervisor_future = None

        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:
                logger.exception("voice-client: WS close raised")
            self._ws = None

    # ------------------------------------------------------------------
    # Internals — supervisor + reconnect
    # ------------------------------------------------------------------

    async def _restart(self, agent_id: str, voice_id: str) -> None:
        await self.stop()
        self._agent_id = agent_id
        self._voice_id = voice_id
        self._active = True
        self._schedule(self._supervisor())

    async def _supervisor(self) -> None:
        """Maintain the WebSocket connection across drops.

        Outer loop: open connection, send start, run recv loop. If
        recv loop exits due to a clean supersede (4001), surface
        ``superseded`` and stop (no reconnect — the audio service has
        explicitly handed off).

        On any other disconnect: enter backoff loop with attempt
        counter; each failed connect emits ``reconnecting``; success
        resets the counter and resumes.
        """
        attempt = 0
        try:
            while self._active:
                # Open + start.
                self._set_state(
                    "connecting" if attempt == 0 else "reconnecting",
                    attempt=attempt,
                )
                try:
                    self._ws = await self._open()
                except (OSError, WebSocketException) as exc:
                    logger.warning(
                        "voice-client: connect failed (%s): %s",
                        self._url, exc,
                    )
                    self.error_event.emit(
                        "audio_service_unreachable",
                        f"Audio service unreachable: {exc}",
                    )
                    attempt += 1
                    delay = _backoff_for_attempt(attempt)
                    await asyncio.sleep(delay)
                    continue

                # Connected. Send the start command immediately —
                # the spec's initial `status` event will follow on the
                # inbound side and our recv loop picks it up.
                await self._send_start()
                self._set_state("connected")
                attempt = 0  # reset on successful connect

                # Run recv loop until disconnect.
                supersede = await self._recv_loop()
                self._ws = None

                if supersede:
                    # Audio service handed the session off to another
                    # client — do not reconnect.
                    self._set_state("superseded")
                    self._active = False
                    return

                if not self._active:
                    # stop() raced with the recv loop exit.
                    return

                # Otherwise, fall through to the reconnect logic.
                attempt = 1
                delay = _backoff_for_attempt(attempt)
                self._set_state("reconnecting", attempt=attempt)
                await asyncio.sleep(delay)
        except asyncio.CancelledError:
            logger.debug("voice-client: supervisor cancelled")
            raise

    async def _open(self) -> ClientConnection:
        """Open one WebSocket. Raises on failure."""
        return await websockets.connect(self._url)

    async def _send_start(self) -> None:
        assert self._ws is not None
        await self._ws.send(json.dumps({
            "type": "start",
            "agent_id": self._agent_id,
            "voice_id": self._voice_id,
        }))

    async def _recv_loop(self) -> bool:
        """Drain the WebSocket until close. Returns True iff the close
        was the 4001 ``superseded`` code."""
        assert self._ws is not None
        try:
            async for raw in self._ws:
                if isinstance(raw, (bytes, bytearray)):
                    # Binary not used on the control channel; ignore.
                    continue
                try:
                    payload = json.loads(raw)
                except json.JSONDecodeError:
                    logger.debug("voice-client: non-JSON frame, skipping")
                    continue
                if isinstance(payload, dict):
                    self._dispatch_event(payload)
        except ConnectionClosed as exc:
            close_code = getattr(exc, "code", None)
            if close_code is None and getattr(exc, "rcvd", None) is not None:
                close_code = exc.rcvd.code  # type: ignore[union-attr]
            if close_code == _SUPERSEDED_CLOSE_CODE:
                logger.info(
                    "voice-client: session superseded by another client"
                )
                return True
            logger.info(
                "voice-client: WebSocket closed (code=%s)", close_code,
            )
        except Exception as exc:
            logger.exception("voice-client: recv loop crashed: %s", exc)
        return False

    def _dispatch_event(self, payload: dict[str, Any]) -> None:
        """Translate one inbound event into a Qt signal emission."""
        event_type = payload.get("type")

        if event_type == "status":
            # The audio service's connection state — we surface the
            # `connection` field directly as our state, BUT we don't
            # overwrite the GUI's own client-side reconnect state with
            # the service's view (which is about Unmute, not us). The
            # GUI's connection_state is the GUI↔service WebSocket
            # state; the audio service's connection field is the
            # service↔Unmute state. Different things. Surface the
            # service's view as an error if it's stuck (re-emit on
            # reconnecting attempts) so the user knows the upstream
            # is having trouble.
            svc_conn = payload.get("connection")
            if svc_conn == "reconnecting":
                attempt = int(payload.get("attempt") or 1)
                self.error_event.emit(
                    "unmute_reconnecting",
                    f"Voice backend reconnecting (attempt {attempt})…",
                )
            return

        if event_type == "mic_level":
            level = float(payload.get("level") or 0.0)
            self.mic_level.emit(level)
            return

        if event_type == "speaking":
            self.speaking.emit(bool(payload.get("value", False)))
            return

        if event_type == "transcript":
            text = str(payload.get("text") or "")
            final = bool(payload.get("final", False))
            if final and text:
                self.transcript_final.emit(text)
            return

        if event_type == "error":
            code = str(payload.get("code") or "internal_error")
            message = str(payload.get("message") or "Voice error.")
            self.error_event.emit(code, message)
            return

        if event_type in ("pong", "hello_ack"):
            return  # operational, no signal

        logger.debug(
            "voice-client: unhandled event type=%s", event_type,
        )

    # ------------------------------------------------------------------
    # State emission helper
    # ------------------------------------------------------------------

    def _set_state(self, state: str, *, attempt: int = 0) -> None:
        if state == self._connection_state and attempt == 0:
            return
        self._connection_state = state
        self.connection_changed.emit(state, attempt)
