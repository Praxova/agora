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

"""End-to-end integration test for the Phase 7.6a-2 audio service.

Brings up a real ``ControlServer`` against an in-process fake Unmute
WebSocket server. Exercises the full local-control protocol path
plus a verified subset of the upstream Unmute event vocabulary
(transcript deltas + speech_stopped → final, response.audio.delta
debounced rising edge, response.audio.done falling edge).

Why this is `tests/integration/` and not `tests/unit/`:

The unit suite mocks ``websockets.connect`` and feeds canned frames
directly. This file spins up a real WebSocket server (the fake
Unmute) on a real ephemeral port, has the audio service connect to
it as a real WebSocket client, and exercises both directions over a
real transport. That's the integration boundary worth testing —
even with the Unmute-side faked, "the audio service can connect to
a WS speaking the real handshake" is the smoke test.

Skip conditions:

- None — this test does not require Postgres or the Anthropic API.
  It runs in any environment with ``websockets`` available (which is
  always, since the audio service depends on it).

A separate manual checklist (not automated here) covers verification
against the real Unmute Docker stack on the RTX 5080 box. See the
session report.
"""

from __future__ import annotations

import asyncio
import json
import socket

import pytest
import websockets
from websockets.asyncio.server import ServerConnection, serve

from agora.voice_audio.server import ControlServer
from agora.voice_audio.session import Session

pytestmark = pytest.mark.asyncio


# ---------------------------------------------------------------------------
# Fake Unmute backend
# ---------------------------------------------------------------------------


class FakeUnmute:
    """In-process WS server that mimics the upstream Unmute event
    vocabulary verified against ``kyutai-labs/unmute @ 4f1e394``.

    The server:
      - Requires the ``realtime`` subprotocol on the handshake.
      - Records every inbound frame (the audio service's outbound).
      - Lets the test push canned inbound frames by name.
    """

    def __init__(self) -> None:
        self.received: list[dict] = []
        self.connections: list[ServerConnection] = []
        self._server: websockets.asyncio.server.Server | None = None

    async def start(self) -> int:
        async def handle(ws: ServerConnection) -> None:
            # Subprotocol check: websockets handled the handshake; if
            # the client didn't request `realtime`, the server side
            # rejects via the `subprotocols` arg below.
            self.connections.append(ws)
            try:
                async for raw in ws:
                    if isinstance(raw, (bytes, bytearray)):
                        self.received.append(
                            {"type": "<binary>", "size": len(raw)}
                        )
                        continue
                    try:
                        self.received.append(json.loads(raw))
                    except json.JSONDecodeError:
                        self.received.append({"type": "<bad-json>"})
            except websockets.exceptions.ConnectionClosed:
                pass

        self._server = await serve(
            handle, "127.0.0.1", 0,
            subprotocols=[websockets.Subprotocol("realtime")],
        )
        assert self._server.sockets
        return self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    async def send(self, ws: ServerConnection, payload: dict) -> None:
        await ws.send(json.dumps(payload))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _stub_emit(_ev) -> None:
    pass


def _free_port() -> int:
    """Find a free local port for the control server (we need to know
    it before start() so the client can connect)."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def _drain(events_list: list, predicate, *, timeout: float = 2.0):
    """Wait until ``predicate(events_list)`` is truthy or timeout."""
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        if predicate(events_list):
            return
        await asyncio.sleep(0.01)
    raise AssertionError(
        f"predicate not satisfied within {timeout}s; events={events_list!r}"
    )


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestVoiceAudioE2E:

    async def test_full_round_trip_against_fake_unmute(self):
        """End-to-end: GUI ↔ control server ↔ session ↔ Unmute client
        ↔ fake Unmute. Verifies the audio service sends the right
        session.update on connect and surfaces a transcript +
        speaking edges from canned upstream events.
        """
        # Fake Unmute first so we have a URL to point the client at.
        fake = FakeUnmute()
        unmute_port = await fake.start()
        unmute_url = f"ws://127.0.0.1:{unmute_port}/v1/realtime"

        # Build the audio service with a real AudioIO replaced by a
        # no-op shim — we don't want PortAudio in the integration path.
        from agora.voice_audio.audio_io import AudioIO

        class _StubIO(AudioIO):
            def start(self) -> None: pass
            def stop(self) -> None: pass

        # Tighten the speaking debounce so the test stays fast.
        import agora.voice_audio.unmute_client as uc_mod
        original_debounce = uc_mod._SPEAKING_DEBOUNCE_S
        uc_mod._SPEAKING_DEBOUNCE_S = 0.0

        try:
            session = Session(
                unmute_url=unmute_url,
                audio_io=_StubIO(),
                emit_event=_stub_emit,
            )
            server = ControlServer(session)
            session.emit_event = server.emit_event  # type: ignore[assignment]

            await server.start("127.0.0.1", 0)
            assert server._server is not None
            ctrl_port = server._server.sockets[0].getsockname()[1]

            try:
                # Connect as the GUI would.
                async with websockets.connect(
                    f"ws://127.0.0.1:{ctrl_port}/control",
                ) as gui_ws:
                    # 1. Initial status snapshot per §6.
                    initial = json.loads(await gui_ws.recv())
                    assert initial["type"] == "status"
                    assert initial["connection"] == "disconnected"

                    # 2. Start a session.
                    await gui_ws.send(json.dumps({
                        "type": "start",
                        "agent_id": "agent-e2e",
                        "voice_id": "voice-e2e",
                    }))

                    # 3. Wait until we see "connected" come through.
                    events: list = []

                    async def collect_until(predicate, *, timeout: float):
                        deadline = (
                            asyncio.get_event_loop().time() + timeout
                        )
                        while (
                            asyncio.get_event_loop().time() < deadline
                        ):
                            remaining = (
                                deadline
                                - asyncio.get_event_loop().time()
                            )
                            try:
                                msg = await asyncio.wait_for(
                                    gui_ws.recv(), timeout=remaining,
                                )
                            except TimeoutError:
                                break
                            events.append(json.loads(msg))
                            if predicate(events):
                                return
                        raise AssertionError(
                            f"predicate not satisfied; events={events!r}",
                        )

                    await collect_until(
                        lambda evs: any(
                            e.get("type") == "status"
                            and e.get("connection") == "connected"
                            for e in evs
                        ),
                        timeout=3.0,
                    )

                    # 4. The fake Unmute received a session.update with
                    #    the voice the GUI requested.
                    assert fake.connections, "audio service didn't connect"
                    await _drain(
                        fake.received,
                        lambda r: any(
                            x.get("type") == "session.update"
                            for x in r
                        ),
                    )
                    su = next(
                        x for x in fake.received
                        if x.get("type") == "session.update"
                    )
                    assert su["session"]["voice"] == "voice-e2e"
                    assert su["session"]["allow_recording"] is False

                    # 5. Push canned upstream events from the fake
                    #    Unmute back through the audio service.
                    ws_to_audio = fake.connections[0]
                    await fake.send(ws_to_audio, {
                        "type": "conversation.item.input_audio_transcription.delta",
                        "delta": "hello ",
                        "start_time": 0.0,
                    })
                    await fake.send(ws_to_audio, {
                        "type": "conversation.item.input_audio_transcription.delta",
                        "delta": "world",
                        "start_time": 0.0,
                    })
                    await fake.send(ws_to_audio, {
                        "type": "input_audio_buffer.speech_stopped",
                    })
                    await fake.send(ws_to_audio, {
                        "type": "response.audio.delta", "delta": "AA",
                    })
                    # Let the debounce window (set to 0 s above) actually
                    # fire on the next loop tick so the rising edge
                    # emits before the falling-edge `done` cancels it.
                    await asyncio.sleep(0.05)
                    await fake.send(ws_to_audio, {
                        "type": "response.audio.done",
                    })

                    # 6. Drain events from the GUI side.
                    await collect_until(
                        lambda evs: any(
                            e.get("type") == "speaking"
                            and e.get("value") is False
                            for e in evs
                        ),
                        timeout=3.0,
                    )

                    # Verify transcript: two deltas + one final.
                    transcripts = [
                        e for e in events if e.get("type") == "transcript"
                    ]
                    deltas = [t for t in transcripts if not t.get("final")]
                    finals = [t for t in transcripts if t.get("final")]
                    assert [t["text"] for t in deltas] == ["hello ", "world"]
                    assert len(finals) == 1
                    assert finals[0]["text"] == "hello world"

                    # Verify speaking edges.
                    speaking = [
                        e for e in events if e.get("type") == "speaking"
                    ]
                    assert speaking[0]["value"] is True
                    assert speaking[-1]["value"] is False

                    # 7. Stop.
                    await gui_ws.send(json.dumps({"type": "stop"}))
                    await asyncio.sleep(0.1)  # let stop propagate
            finally:
                await server.stop()
                await session.handle_stop()
        finally:
            uc_mod._SPEAKING_DEBOUNCE_S = original_debounce
            await fake.stop()

    async def test_unmute_unreachable_path(self):
        """When Unmute is not running, ``start`` emits an
        ``unmute_unreachable`` error and the session bails — the
        control connection stays open per protocol §7."""
        from agora.voice_audio.audio_io import AudioIO

        class _StubIO(AudioIO):
            def start(self) -> None: pass
            def stop(self) -> None: pass

        # Point at a port that definitely isn't listening.
        dead_port = _free_port()
        unmute_url = f"ws://127.0.0.1:{dead_port}/v1/realtime"

        session = Session(
            unmute_url=unmute_url,
            audio_io=_StubIO(),
            emit_event=_stub_emit,
        )
        server = ControlServer(session)
        session.emit_event = server.emit_event  # type: ignore[assignment]

        await server.start("127.0.0.1", 0)
        assert server._server is not None
        ctrl_port = server._server.sockets[0].getsockname()[1]
        try:
            async with websockets.connect(
                f"ws://127.0.0.1:{ctrl_port}/control",
            ) as gui_ws:
                await gui_ws.recv()  # initial status
                await gui_ws.send(json.dumps({
                    "type": "start",
                    "agent_id": "a", "voice_id": "v",
                }))
                # Expect an error event with code unmute_unreachable.
                events: list = []

                async def collect():
                    async for msg in gui_ws:
                        events.append(json.loads(msg))
                        if any(
                            e.get("type") == "error"
                            and e.get("code") == "unmute_unreachable"
                            for e in events
                        ):
                            return

                await asyncio.wait_for(collect(), timeout=3.0)
                # Connection still works — send a ping, get a pong.
                await gui_ws.send(json.dumps({"type": "ping"}))
                pong = None
                for _ in range(10):
                    msg = json.loads(await asyncio.wait_for(
                        gui_ws.recv(), timeout=1.0,
                    ))
                    if msg.get("type") == "pong":
                        pong = msg
                        break
                assert pong == {"type": "pong"}
        finally:
            await server.stop()
            await session.handle_stop()
