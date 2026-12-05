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

"""Local control WebSocket server.

One endpoint at ``/control`` per
`docs/phase7_voice_audio_protocol.md` §2. One client at a time;
newer-connection-wins via WebSocket close code ``4001 superseded`` per
§2. Errors are events, not connection-fatal, per §7.

Threading model: pure asyncio. The audio service's loop owns the
server, the session, the Unmute client, and (via bridge callbacks) the
events emitted from the PortAudio threads.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import websockets
from websockets.asyncio.server import Server, ServerConnection, serve

from agora.voice_audio.protocol import (
    ErrorEvent,
    Event,
    HelloAckEvent,
    HelloCommand,
    ParseError,
    PingCommand,
    PongEvent,
    SetVoiceCommand,
    StartCommand,
    StopCommand,
    event_to_json,
    parse_command,
)
from agora.voice_audio.session import Session

logger = logging.getLogger(__name__)


# WebSocket close code used when a newer connection supersedes an
# older one. 4000–4999 is reserved for application use.
SUPERSEDED_CLOSE_CODE = 4001


class ControlServer:
    """Owns the single active client connection + the outbound queue.

    The :class:`Session` calls :meth:`emit_event` to publish state
    changes; this class forwards them to whichever client is currently
    connected. Events queued while no client is connected are dropped
    silently — a new client receives a fresh ``status`` snapshot on
    connect via :meth:`Session.current_status`.
    """

    def __init__(self, session: Session) -> None:
        self._session = session
        self._active_ws: ServerConnection | None = None
        self._ws_lock = asyncio.Lock()
        self._server: Server | None = None

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start(self, host: str, port: int) -> None:
        """Bind the WebSocket server on ``host:port`` and start
        accepting connections."""
        self._server = await serve(
            self._handle_client, host, port,
            # ``process_request`` could reject non-/control paths, but
            # the protocol locks the path at /control — clients hitting
            # other paths get a generic websockets-default 404.
        )
        logger.info(
            "voice-audio: control server listening on ws://%s:%d/control",
            host, port,
        )

    async def stop(self) -> None:
        """Close the server and any active connection."""
        if self._active_ws is not None:
            try:
                await self._active_ws.close()
            except Exception:
                pass
            self._active_ws = None
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    # ------------------------------------------------------------------
    # Per-connection handler
    # ------------------------------------------------------------------

    async def _handle_client(self, ws: ServerConnection) -> None:
        """Per-connection coroutine. Newer connection supersedes the
        older one (close code 4001), then runs the read loop until
        the client disconnects."""
        # Single-client guard: close any existing client first.
        async with self._ws_lock:
            old = self._active_ws
            self._active_ws = ws
        if old is not None:
            try:
                await old.close(
                    code=SUPERSEDED_CLOSE_CODE,
                    reason="superseded",
                )
            except Exception:
                logger.debug(
                    "voice-audio: superseded client close raised",
                    exc_info=True,
                )

        # Send the initial status snapshot per §6.
        try:
            await ws.send(event_to_json(self._session.current_status()))
        except websockets.exceptions.ConnectionClosed:
            return

        # Read loop.
        import sys
        try:
            print(
                "[voice-audio DEBUG] entering read loop",
                file=sys.stderr, flush=True,
            )
            async for raw in ws:
                print(
                    f"[voice-audio DEBUG] dispatching frame: {raw[:120]!r}",
                    file=sys.stderr, flush=True,
                )
                await self._dispatch_frame(ws, raw)
                print(
                    "[voice-audio DEBUG] dispatch returned cleanly; "
                    "waiting for next frame",
                    file=sys.stderr, flush=True,
                )
            print(
                "[voice-audio DEBUG] read loop exited cleanly (ws closed by client?)",
                file=sys.stderr, flush=True,
            )
        except websockets.exceptions.ConnectionClosed as cc:
            print(
                f"[voice-audio DEBUG] read loop saw ConnectionClosed: "
                f"code={getattr(cc, 'code', '?')} "
                f"reason={getattr(cc, 'reason', '?')}",
                file=sys.stderr, flush=True,
            )
        except Exception as exc:
            print(
                f"[voice-audio DEBUG] read loop EXCEPTION: "
                f"{type(exc).__name__}: {exc}",
                file=sys.stderr, flush=True,
            )
            import traceback
            traceback.print_exc(file=sys.stderr)
            sys.stderr.flush()
            logger.exception("voice-audio: client read loop crashed")
            try:
                await self._send(ws, ErrorEvent(
                    code="internal_error",
                    message=f"server read loop crashed: {exc}",
                ))
            except Exception:
                pass
        finally:
            async with self._ws_lock:
                if self._active_ws is ws:
                    self._active_ws = None

    async def _dispatch_frame(
        self, ws: ServerConnection, raw: str | bytes,
    ) -> None:
        """Parse one frame and dispatch to the session. Parse errors
        and unknown command types yield ``error`` events; connection
        stays open per protocol §7."""
        if isinstance(raw, (bytes, bytearray)):
            # Binary frames are reserved (§3); reject as invalid command.
            await self._send(ws, ErrorEvent(
                code="invalid_command",
                message="Binary frames are not accepted on the control channel.",
            ))
            return

        try:
            command = parse_command(raw)
        except ParseError as exc:
            await self._send(ws, ErrorEvent(
                code=exc.code,
                message=exc.message_text,
            ))
            return

        if isinstance(command, StartCommand):
            await self._session.handle_start(
                command.agent_id, command.voice_id,
            )
            return

        if isinstance(command, StopCommand):
            await self._session.handle_stop()
            return

        if isinstance(command, SetVoiceCommand):
            await self._session.handle_set_voice(command.voice_id)
            return

        if isinstance(command, PingCommand):
            await self._send(ws, PongEvent())
            return

        if isinstance(command, HelloCommand):
            # v1: ack the version. Reject unknown future versions with
            # ``unsupported_version`` per §10.
            if command.protocol_version != 1:
                await self._send(ws, ErrorEvent(
                    code="unsupported_version",
                    message=(
                        f"Unsupported protocol_version={command.protocol_version}; "
                        "this service speaks v1 only."
                    ),
                    details={"supported": [1]},
                ))
                return
            await self._send(ws, HelloAckEvent(protocol_version=1))
            return

    # ------------------------------------------------------------------
    # Outbound — used by both the read loop and the session callback
    # ------------------------------------------------------------------

    async def emit_event(self, event: Event) -> None:
        """Forward one event to the active client. Drops silently if
        no client is connected (the next client gets a fresh status
        snapshot on connect, so dropping intermediate events between
        connections is safe)."""
        ws = self._active_ws
        if ws is None:
            return
        await self._send(ws, event)

    async def _send(
        self, ws: ServerConnection, event: Event,
    ) -> None:
        try:
            await ws.send(event_to_json(event))
        except websockets.exceptions.ConnectionClosed:
            # Client disappeared mid-send. The handler's `async for`
            # will exit shortly; nothing to do here.
            pass


# ---------------------------------------------------------------------------
# Convenience: build + run the whole stack
# ---------------------------------------------------------------------------


@asynccontextmanager
async def running_service(
    *,
    host: str,
    port: int,
    unmute_url: str,
    input_device: int | str | None = None,
    output_device: int | str | None = None,
) -> AsyncIterator[ControlServer]:
    """Wire AudioIO + Session + ControlServer together and yield the
    running server. Used by the CLI; tests can reuse it or build the
    pieces by hand."""
    from agora.voice_audio.audio_io import AudioIO

    audio_io = AudioIO(
        input_device=input_device,
        output_device=output_device,
    )

    # The session needs an emit_event callback; the server provides it
    # but is built after the session because the session is its
    # dependency. Resolve the cycle with a one-cell holder.
    server_holder: dict[str, ControlServer] = {}

    async def emit_via_server(event: Event) -> None:
        srv = server_holder.get("srv")
        if srv is not None:
            await srv.emit_event(event)

    session = Session(
        unmute_url=unmute_url,
        audio_io=audio_io,
        emit_event=emit_via_server,
    )
    server = ControlServer(session)
    server_holder["srv"] = server

    await server.start(host, port)
    try:
        yield server
    finally:
        await server.stop()
        await session.handle_stop()
