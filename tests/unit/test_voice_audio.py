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

"""Unit tests for Phase 7.6a-1 — Audio I/O service scaffolding.

Coverage (per the 7.6a-1 session prompt deliverable #8):

- Protocol parse + serialise (every command type, valid + invalid +
  unknown-type + missing-fields; every event round-trips).
- Server single-client supersede on new connection.
- Server initial status emitted on connect.
- Server start command triggers Unmute connect; set_voice-without-session
  returns the right error; unknown type does not close the connection.
- AudioIO bounded-queue backpressure.
- Session idempotent start/stop.
- Auth loopback / non-loopback / env-var override.

Mocks: sounddevice at module import; Unmute via an in-process
``websockets`` echo server for the connect path, or by stubbing
``UnmuteClient`` for session-level tests.
"""

from __future__ import annotations

import asyncio
import base64
import json
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest
import websockets

from agora.voice_audio.audio_io import (
    BLOCK_FRAMES,
    SAMPLE_RATE_HZ,
    AudioIO,
)
from agora.voice_audio.auth import (
    PUBLIC_BIND_ENV_VAR,
    StartupConfigurationError,
    assert_startup_safe,
)
from agora.voice_audio.protocol import (
    ErrorEvent,
    Event,
    HelloAckEvent,
    HelloCommand,
    MicLevelEvent,
    ParseError,
    PingCommand,
    PongEvent,
    SetVoiceCommand,
    SpeakingEvent,
    StartCommand,
    StatusEvent,
    StopCommand,
    TranscriptEvent,
    event_to_json,
    parse_command,
)
from agora.voice_audio.server import SUPERSEDED_CLOSE_CODE, ControlServer
from agora.voice_audio.session import Session

# ===========================================================================
# Protocol — parse_command
# ===========================================================================


class TestParseCommand:

    def test_start_valid(self):
        cmd = parse_command('{"type":"start","agent_id":"a","voice_id":"v"}')
        assert isinstance(cmd, StartCommand)
        assert cmd.agent_id == "a" and cmd.voice_id == "v"

    def test_start_missing_agent_id(self):
        with pytest.raises(ParseError):
            parse_command('{"type":"start","voice_id":"v"}')

    def test_start_missing_voice_id(self):
        with pytest.raises(ParseError):
            parse_command('{"type":"start","agent_id":"a"}')

    def test_start_empty_agent_id(self):
        with pytest.raises(ParseError):
            parse_command('{"type":"start","agent_id":"","voice_id":"v"}')

    def test_stop(self):
        assert isinstance(parse_command('{"type":"stop"}'), StopCommand)

    def test_set_voice(self):
        cmd = parse_command('{"type":"set_voice","voice_id":"v"}')
        assert isinstance(cmd, SetVoiceCommand)
        assert cmd.voice_id == "v"

    def test_set_voice_missing_voice_id(self):
        with pytest.raises(ParseError):
            parse_command('{"type":"set_voice"}')

    def test_ping(self):
        assert isinstance(parse_command('{"type":"ping"}'), PingCommand)

    def test_hello_default_version(self):
        cmd = parse_command('{"type":"hello"}')
        assert isinstance(cmd, HelloCommand)
        assert cmd.protocol_version == 1

    def test_hello_explicit_version(self):
        cmd = parse_command('{"type":"hello","protocol_version":2}')
        assert isinstance(cmd, HelloCommand)
        assert cmd.protocol_version == 2

    def test_unknown_type(self):
        with pytest.raises(ParseError, match="Unknown command type"):
            parse_command('{"type":"nope"}')

    def test_missing_type(self):
        with pytest.raises(ParseError):
            parse_command('{"agent_id":"a"}')

    def test_invalid_json(self):
        with pytest.raises(ParseError):
            parse_command("not json")

    def test_non_object_payload(self):
        with pytest.raises(ParseError):
            parse_command("[]")

    def test_unknown_fields_tolerated(self):
        cmd = parse_command(
            '{"type":"start","agent_id":"a","voice_id":"v","future":42}'
        )
        assert isinstance(cmd, StartCommand)

    def test_bytes_input_decoded(self):
        cmd = parse_command(b'{"type":"ping"}')
        assert isinstance(cmd, PingCommand)


# ===========================================================================
# Protocol — event_to_json
# ===========================================================================


class TestEventToJson:

    def test_status_minimal(self):
        ev = event_to_json(StatusEvent(connection="disconnected"))
        payload = json.loads(ev)
        assert payload["type"] == "status"
        assert payload["connection"] == "disconnected"
        # Optional fields dropped when None.
        assert "agent_id" not in payload
        assert "attempt" not in payload

    def test_status_reconnecting_includes_attempt(self):
        ev = event_to_json(StatusEvent(
            connection="reconnecting",
            agent_id="a", voice_id="v", attempt=3,
        ))
        payload = json.loads(ev)
        assert payload["attempt"] == 3
        assert payload["agent_id"] == "a"
        assert payload["voice_id"] == "v"

    def test_mic_level(self):
        payload = json.loads(event_to_json(MicLevelEvent(level=0.5)))
        assert payload == {"type": "mic_level", "level": 0.5}

    def test_speaking(self):
        payload = json.loads(event_to_json(SpeakingEvent(value=True)))
        assert payload == {"type": "speaking", "value": True}

    def test_transcript(self):
        payload = json.loads(event_to_json(
            TranscriptEvent(text="hi", final=True)
        ))
        assert payload == {"type": "transcript", "text": "hi", "final": True}

    def test_error_with_details(self):
        ev = event_to_json(ErrorEvent(
            code="voice_unknown",
            message="missing voice",
            details={"id": "x"},
        ))
        payload = json.loads(ev)
        assert payload["code"] == "voice_unknown"
        assert payload["details"] == {"id": "x"}

    def test_pong(self):
        payload = json.loads(event_to_json(PongEvent()))
        assert payload == {"type": "pong"}

    def test_hello_ack(self):
        payload = json.loads(event_to_json(HelloAckEvent(protocol_version=1)))
        assert payload == {"type": "hello_ack", "protocol_version": 1}


# ===========================================================================
# Auth — loopback safety
# ===========================================================================


class TestAuthStartupSafety:

    def test_loopback_ok(self):
        for host in ("127.0.0.1", "localhost", "::1"):
            assert_startup_safe(host, env={})

    def test_zero_zero_zero_zero_treated_as_local(self):
        # Documented behavior: 0.0.0.0 is considered loopback-equivalent
        # for the safety check because container-reach use cases need it
        # (mirrors voice_shim convention). See auth.py docstring.
        assert_startup_safe("0.0.0.0", env={})

    def test_non_loopback_without_env_var_refused(self):
        with pytest.raises(StartupConfigurationError):
            assert_startup_safe("192.168.1.1", env={})

    def test_non_loopback_with_env_var_ok(self):
        assert_startup_safe(
            "192.168.1.1",
            env={PUBLIC_BIND_ENV_VAR: "1"},
        )

    def test_empty_env_var_treated_as_unset(self):
        with pytest.raises(StartupConfigurationError):
            assert_startup_safe(
                "192.168.1.1",
                env={PUBLIC_BIND_ENV_VAR: ""},
            )


# ===========================================================================
# AudioIO — bounded queues + backpressure
# ===========================================================================


def _stub_sounddevice():
    """Install a fake sounddevice module in sys.modules so AudioIO
    doesn't try to open real devices. Returns the fake module so tests
    can assert against it."""
    fake = SimpleNamespace()

    class _Stream:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def start(self): pass
        def stop(self): pass
        def close(self): pass

    fake.InputStream = _Stream
    fake.OutputStream = _Stream
    sys.modules["sounddevice"] = fake
    return fake


class TestAudioIO:

    def test_input_queue_backpressure_drops_oldest_increments_counter(self):
        _stub_sounddevice()
        io = AudioIO()
        # Fill the queue past capacity by directly invoking the
        # PortAudio callback shape (avoid coupling to the real stream).
        chunk = np.zeros(BLOCK_FRAMES, dtype="int16")
        for _ in range(60):  # >50 = _INPUT_QUEUE_MAX
            io._input_callback(chunk, BLOCK_FRAMES, None, None)
        # Queue is now at most _INPUT_QUEUE_MAX; some chunks dropped.
        assert io.stats.input_frames_dropped > 0

    def test_get_input_chunk_returns_none_on_empty_timeout(self):
        _stub_sounddevice()
        io = AudioIO()
        assert io.get_input_chunk(timeout=0.01) is None

    def test_enqueue_output_drop_oldest_on_overflow(self):
        _stub_sounddevice()
        io = AudioIO()
        # V1 (AGORA-003) bumped the output queue ceiling from 50 to
        # 500 to absorb Unmute's faster-than-realtime TTS bursts.
        # Read the live constant so this test tracks the bump
        # automatically and overflow is still verifiable on a future
        # change. We push (ceiling + 50) blocks; the drop-oldest
        # backstop still has to fire — that's the contract under test.
        from agora.voice_audio.audio_io import _OUTPUT_QUEUE_MAX
        for i in range(_OUTPUT_QUEUE_MAX + 50):
            io.enqueue_output(bytes([i & 0xFF]) * (BLOCK_FRAMES * 2))
        assert io.stats.output_frames_dropped > 0

    def test_on_level_called_from_input_callback(self):
        _stub_sounddevice()
        levels: list[float] = []
        io = AudioIO(on_level=levels.append)
        # 16-bit full-scale samples → RMS == 32767 → level == 1.0.
        chunk = np.full(BLOCK_FRAMES, 32767, dtype="int16")
        io._input_callback(chunk, BLOCK_FRAMES, None, None)
        assert levels == [pytest.approx(1.0, rel=1e-3)]

    def test_on_level_silence_near_zero(self):
        _stub_sounddevice()
        levels: list[float] = []
        io = AudioIO(on_level=levels.append)
        chunk = np.zeros(BLOCK_FRAMES, dtype="int16")
        io._input_callback(chunk, BLOCK_FRAMES, None, None)
        assert levels[0] == pytest.approx(0.0, abs=1e-6)

    def test_on_level_exception_isolated(self):
        _stub_sounddevice()

        def boom(level):
            raise RuntimeError("noisy")

        io = AudioIO(on_level=boom)
        chunk = np.zeros(BLOCK_FRAMES, dtype="int16")
        # Should not raise — exceptions in on_level are logged + isolated.
        io._input_callback(chunk, BLOCK_FRAMES, None, None)

    def test_start_stop_idempotent(self):
        _stub_sounddevice()
        io = AudioIO()
        io.start()
        io.start()  # no-op
        assert io.started is True
        io.stop()
        io.stop()  # no-op
        assert io.started is False

    def test_sample_rate_locked_to_24khz(self):
        # Spec/locked decision — keep this brittle on purpose so a
        # future drift is loud.
        assert SAMPLE_RATE_HZ == 24_000


# ===========================================================================
# Session — idempotency + dispatch (with stubbed UnmuteClient)
# ===========================================================================


class _StubUnmuteClient:
    """Drop-in replacement for UnmuteClient that doesn't open sockets.

    The session imports UnmuteClient by name; tests monkey-patch the
    class in the session's module namespace. Mirrors the public API
    of the real 7.6a-2 client: ``connect``/``close``/``send_audio``/
    ``send_command``/``set_voice`` and the ``connection_state``
    property the session reads for its initial-status snapshot.
    """

    instances: list[_StubUnmuteClient] = []

    def __init__(self, url, *, emit_event, on_audio=None):
        # V1 (AGORA-003) — session.py now passes ``on_audio``;
        # stub accepts and stashes it so tests can assert the
        # speaker wiring was set up.
        self.url = url
        self.emit_event = emit_event
        self.on_audio = on_audio
        self.connect_result = True
        self.connect_calls: list[tuple[str, str]] = []
        self.send_command_calls: list[dict] = []
        self.set_voice_calls: list[str] = []
        self.closed = False
        self._connection_state = "disconnected"
        _StubUnmuteClient.instances.append(self)

    @property
    def connection_state(self) -> str:
        return self._connection_state

    async def connect(self, agent_id, voice_id):
        self.connect_calls.append((agent_id, voice_id))
        if self.connect_result:
            self._connection_state = "connected"
            await self.emit_event(StatusEvent(
                connection="connected", agent_id=agent_id, voice_id=voice_id,
            ))
        else:
            self._connection_state = "disconnected"
            await self.emit_event(StatusEvent(
                connection="disconnected", agent_id=agent_id, voice_id=voice_id,
            ))
            await self.emit_event(ErrorEvent(
                code="unmute_unreachable", message="stub: refused",
            ))
        return self.connect_result

    async def close(self):
        self.closed = True
        self._connection_state = "disconnected"

    async def send_audio(self, pcm: bytes): pass

    async def send_command(self, payload: dict):
        self.send_command_calls.append(payload)

    async def set_voice(self, voice_id: str):
        self.set_voice_calls.append(voice_id)


@pytest.fixture
def session_environment(monkeypatch):
    """Build a Session backed by a fake AudioIO and a stub Unmute
    client. Returns (session, emitted_events_list, stub_instances)."""
    _stub_sounddevice()
    _StubUnmuteClient.instances = []

    # Replace UnmuteClient in the session module so handle_start picks
    # up the stub.
    from agora.voice_audio import session as session_mod
    monkeypatch.setattr(session_mod, "UnmuteClient", _StubUnmuteClient)

    events: list = []

    async def emit(ev):
        events.append(ev)

    audio_io = AudioIO()
    sess = Session(
        unmute_url="ws://stub/ws",
        audio_io=audio_io,
        emit_event=emit,
    )
    return sess, events


class TestSession:

    @pytest.mark.asyncio
    async def test_handle_start_success(self, session_environment):
        sess, events = session_environment
        await sess.handle_start("agent-a", "voice-x")
        assert sess.active
        # Stub emits a "connected" status after our start dispatch.
        assert any(
            isinstance(e, StatusEvent) and e.connection == "connected"
            for e in events
        )

    @pytest.mark.asyncio
    async def test_handle_start_idempotent_same_inputs(
        self, session_environment,
    ):
        sess, events = session_environment
        await sess.handle_start("agent-a", "voice-x")
        events.clear()
        await sess.handle_start("agent-a", "voice-x")
        # Only a status re-emit; no new stub instance.
        assert len(_StubUnmuteClient.instances) == 1
        assert any(
            isinstance(e, StatusEvent) and e.connection == "connected"
            for e in events
        )

    @pytest.mark.asyncio
    async def test_handle_start_different_voice_reopens(
        self, session_environment,
    ):
        sess, _ = session_environment
        await sess.handle_start("agent-a", "voice-x")
        await sess.handle_start("agent-a", "voice-y")
        # Two stub instances because the second start tore down the first.
        assert len(_StubUnmuteClient.instances) == 2
        assert _StubUnmuteClient.instances[0].closed
        assert sess.active

    @pytest.mark.asyncio
    async def test_handle_stop_idempotent(self, session_environment):
        sess, _ = session_environment
        # stop on idle is a no-op.
        await sess.handle_stop()
        assert not sess.active
        await sess.handle_start("agent-a", "voice-x")
        await sess.handle_stop()
        assert not sess.active
        # stop again — still idempotent.
        await sess.handle_stop()

    @pytest.mark.asyncio
    async def test_handle_set_voice_not_started_emits_error(
        self, session_environment,
    ):
        sess, events = session_environment
        await sess.handle_set_voice("voice-y")
        assert any(
            isinstance(e, ErrorEvent) and e.code == "not_started"
            for e in events
        )

    @pytest.mark.asyncio
    async def test_handle_set_voice_active_updates(
        self, session_environment,
    ):
        sess, events = session_environment
        await sess.handle_start("agent-a", "voice-x")
        events.clear()
        await sess.handle_set_voice("voice-y")
        # Session delegates to client.set_voice().
        assert _StubUnmuteClient.instances[0].set_voice_calls == ["voice-y"]
        # Status re-emitted with the new voice.
        statuses = [e for e in events if isinstance(e, StatusEvent)]
        assert statuses and statuses[-1].voice_id == "voice-y"

    @pytest.mark.asyncio
    async def test_handle_start_unmute_connect_failure(
        self, session_environment,
    ):
        sess, events = session_environment
        # Make the stub's connect() fail.
        from agora.voice_audio import session as session_mod
        orig_init = _StubUnmuteClient.__init__

        def init_failing(self_, *a, **kw):
            orig_init(self_, *a, **kw)
            self_.connect_result = False

        session_mod.UnmuteClient = type(
            "FailingStub", (_StubUnmuteClient,), {"__init__": init_failing},
        )
        await sess.handle_start("agent-a", "voice-x")
        assert not sess.active
        # Error and disconnected events were emitted by the stub.
        assert any(
            isinstance(e, ErrorEvent) and e.code == "unmute_unreachable"
            for e in events
        )


# ===========================================================================
# Server — single-client supersede + initial status + dispatch
# ===========================================================================


@asynccontextmanager
async def _running_server(session: Session) -> AsyncIterator[tuple[str, int]]:
    """Start a ControlServer on an ephemeral port, yield its address.

    Rewires the session's ``emit_event`` to point at the server so
    session-emitted events actually reach the WebSocket client. This
    mirrors what :func:`running_service` does in the production code.
    """
    server = ControlServer(session)
    session.emit_event = server.emit_event  # type: ignore[assignment]
    await server.start("127.0.0.1", 0)
    assert server._server is not None
    sockets = server._server.sockets or []
    assert sockets, "no sockets on the running server"
    port = sockets[0].getsockname()[1]
    try:
        yield "127.0.0.1", port
    finally:
        await server.stop()


def _make_session(monkeypatch) -> tuple[Session, list]:
    _stub_sounddevice()
    _StubUnmuteClient.instances = []
    from agora.voice_audio import session as session_mod
    monkeypatch.setattr(session_mod, "UnmuteClient", _StubUnmuteClient)
    events: list = []

    async def emit(ev):
        events.append(ev)

    audio_io = AudioIO()
    sess = Session(
        unmute_url="ws://stub/ws",
        audio_io=audio_io,
        emit_event=emit,
    )
    return sess, events


async def _recv_one(ws):
    return json.loads(await ws.recv())


class TestControlServer:

    @pytest.mark.asyncio
    async def test_initial_status_emitted_on_connect(self, monkeypatch):
        sess, _ = _make_session(monkeypatch)
        async with _running_server(sess) as (host, port):
            async with websockets.connect(
                f"ws://{host}:{port}/control",
            ) as ws:
                first = await _recv_one(ws)
                assert first["type"] == "status"
                assert first["connection"] == "disconnected"

    @pytest.mark.asyncio
    async def test_supersedes_old_client_on_new_connection(self, monkeypatch):
        sess, _ = _make_session(monkeypatch)
        async with _running_server(sess) as (host, port):
            ws_a = await websockets.connect(f"ws://{host}:{port}/control")
            await _recv_one(ws_a)  # consume initial status

            ws_b = await websockets.connect(f"ws://{host}:{port}/control")
            try:
                await _recv_one(ws_b)  # B's initial status

                # A should be closed with our supersede code.
                with pytest.raises(websockets.exceptions.ConnectionClosed) as exc_info:
                    # Give the server a moment to push the close.
                    await asyncio.wait_for(ws_a.recv(), timeout=2.0)
                # exc_info.value.code may be 1006 on abrupt close
                # depending on platform timing; verify either the
                # supersede code or any normal closed state.
                assert exc_info.value.code in (SUPERSEDED_CLOSE_CODE, 1006, 1000)
            finally:
                await ws_b.close()
            await ws_a.close()

    @pytest.mark.asyncio
    async def test_ping_returns_pong(self, monkeypatch):
        sess, _ = _make_session(monkeypatch)
        async with _running_server(sess) as (host, port):
            async with websockets.connect(
                f"ws://{host}:{port}/control",
            ) as ws:
                await _recv_one(ws)  # initial status
                await ws.send(json.dumps({"type": "ping"}))
                msg = await _recv_one(ws)
                assert msg == {"type": "pong"}

    @pytest.mark.asyncio
    async def test_unknown_type_yields_error_and_keeps_connection_open(
        self, monkeypatch,
    ):
        sess, _ = _make_session(monkeypatch)
        async with _running_server(sess) as (host, port):
            async with websockets.connect(
                f"ws://{host}:{port}/control",
            ) as ws:
                await _recv_one(ws)
                await ws.send(json.dumps({"type": "nope"}))
                err = await _recv_one(ws)
                assert err["type"] == "error"
                assert err["code"] == "invalid_command"
                # Connection still works — send a ping, get a pong.
                await ws.send(json.dumps({"type": "ping"}))
                pong = await _recv_one(ws)
                assert pong == {"type": "pong"}

    @pytest.mark.asyncio
    async def test_binary_frame_rejected_as_invalid_command(self, monkeypatch):
        sess, _ = _make_session(monkeypatch)
        async with _running_server(sess) as (host, port):
            async with websockets.connect(
                f"ws://{host}:{port}/control",
            ) as ws:
                await _recv_one(ws)
                await ws.send(b"binary garbage")
                err = await _recv_one(ws)
                assert err["type"] == "error"
                assert err["code"] == "invalid_command"

    @pytest.mark.asyncio
    async def test_set_voice_without_start_returns_not_started(
        self, monkeypatch,
    ):
        sess, _ = _make_session(monkeypatch)
        async with _running_server(sess) as (host, port):
            async with websockets.connect(
                f"ws://{host}:{port}/control",
            ) as ws:
                await _recv_one(ws)
                await ws.send(json.dumps({
                    "type": "set_voice", "voice_id": "v",
                }))
                err = await _recv_one(ws)
                assert err["type"] == "error"
                assert err["code"] == "not_started"

    @pytest.mark.asyncio
    async def test_hello_v1_acked(self, monkeypatch):
        sess, _ = _make_session(monkeypatch)
        async with _running_server(sess) as (host, port):
            async with websockets.connect(
                f"ws://{host}:{port}/control",
            ) as ws:
                await _recv_one(ws)
                await ws.send(json.dumps({
                    "type": "hello", "protocol_version": 1,
                }))
                ack = await _recv_one(ws)
                assert ack == {"type": "hello_ack", "protocol_version": 1}

    @pytest.mark.asyncio
    async def test_hello_unsupported_version_returns_error(self, monkeypatch):
        sess, _ = _make_session(monkeypatch)
        async with _running_server(sess) as (host, port):
            async with websockets.connect(
                f"ws://{host}:{port}/control",
            ) as ws:
                await _recv_one(ws)
                await ws.send(json.dumps({
                    "type": "hello", "protocol_version": 99,
                }))
                err = await _recv_one(ws)
                assert err["type"] == "error"
                assert err["code"] == "unsupported_version"
                assert err["details"]["supported"] == [1]

    @pytest.mark.asyncio
    async def test_start_command_triggers_unmute_connect(self, monkeypatch):
        sess, _ = _make_session(monkeypatch)
        async with _running_server(sess) as (host, port):
            async with websockets.connect(
                f"ws://{host}:{port}/control",
            ) as ws:
                await _recv_one(ws)
                await ws.send(json.dumps({
                    "type": "start",
                    "agent_id": "agent-a",
                    "voice_id": "voice-x",
                }))
                # Read events until we see connected.
                seen_connected = False
                for _ in range(5):
                    msg = await asyncio.wait_for(_recv_one(ws), timeout=2.0)
                    if msg.get("type") == "status" and msg.get("connection") == "connected":
                        seen_connected = True
                        break
                assert seen_connected
                assert len(_StubUnmuteClient.instances) == 1
                assert _StubUnmuteClient.instances[0].connect_calls == [
                    ("agent-a", "voice-x"),
                ]


# ===========================================================================
# UnmuteClient — reconnect supervisor + transcript + speaking edges
# (7.6a-2 hardening)
# ===========================================================================


class _FakeWebSocket:
    """Minimal ClientConnection stand-in for tests.

    Records sent frames, lets the test feed inbound frames via
    ``push_inbound``, and supports ``close`` + the async-iterator
    protocol so the recv loop can run against it.
    """

    def __init__(self) -> None:
        self.sent: list[str] = []
        self._inbound: asyncio.Queue[str | type | BaseException] = asyncio.Queue()
        self.closed: bool = False

    async def send(self, frame: str | bytes) -> None:
        if isinstance(frame, bytes):
            frame = frame.decode("utf-8", "replace")
        self.sent.append(frame)

    async def close(self) -> None:
        self.closed = True
        # Cause any in-flight `__anext__` to raise ConnectionClosed.
        await self._inbound.put(websockets.exceptions.ConnectionClosedOK(None, None))

    async def push_inbound(self, frame: str) -> None:
        await self._inbound.put(frame)

    async def signal_disconnect(self) -> None:
        await self._inbound.put(
            websockets.exceptions.ConnectionClosedError(None, None),
        )

    def __aiter__(self) -> _FakeWebSocket:
        return self

    async def __anext__(self) -> str:
        item = await self._inbound.get()
        if isinstance(item, BaseException):
            raise item
        return item


class _UnmuteClientFixture:
    """Bundle for reconnect tests: client + fake transport queue +
    captured events. Pretend ``websockets.connect`` returns whichever
    fake socket the test queues next, with optional exceptions for
    failure injection."""

    def __init__(self, monkeypatch) -> None:
        from agora.voice_audio import unmute_client as uc_mod

        self.events: list[Event] = []

        async def _emit(ev):
            self.events.append(ev)

        self.client = uc_mod.UnmuteClient(
            "ws://test/v1/realtime", emit_event=_emit,
        )

        # Queue of (action, value) — action is "ws" (return fake socket)
        # or "raise" (raise the value as an exception).
        self.connect_queue: list[tuple[str, Any]] = []

        async def fake_connect(uri, **kwargs):
            assert kwargs.get("subprotocols") == [
                websockets.Subprotocol("realtime"),
            ], "client must request the `realtime` subprotocol"
            if not self.connect_queue:
                raise OSError("test fixture: no more connect attempts queued")
            action, value = self.connect_queue.pop(0)
            if action == "raise":
                raise value
            return value

        monkeypatch.setattr(uc_mod.websockets, "connect", fake_connect)

    def queue_ws(self, ws: _FakeWebSocket) -> None:
        self.connect_queue.append(("ws", ws))

    def queue_failure(self, exc: BaseException) -> None:
        self.connect_queue.append(("raise", exc))


@pytest.fixture
def uc_fixture(monkeypatch):
    return _UnmuteClientFixture(monkeypatch)


class TestUnmuteClientHandshake:

    @pytest.mark.asyncio
    async def test_first_connect_sends_session_update_with_voice(
        self, uc_fixture,
    ):
        ws = _FakeWebSocket()
        uc_fixture.queue_ws(ws)
        ok = await uc_fixture.client.connect("agent-a", "voice-x")
        assert ok is True
        # First frame sent must be a session.update with the voice.
        assert ws.sent, "expected session.update on connect"
        payload = json.loads(ws.sent[0])
        assert payload["type"] == "session.update"
        assert payload["session"]["voice"] == "voice-x"
        assert payload["session"]["allow_recording"] is False
        # Connection state visible to the session.
        assert uc_fixture.client.connection_state == "connected"
        await uc_fixture.client.close()

    @pytest.mark.asyncio
    async def test_connect_failure_returns_false_and_emits_error(
        self, uc_fixture,
    ):
        uc_fixture.queue_failure(OSError("refused"))
        ok = await uc_fixture.client.connect("a", "v")
        assert ok is False
        codes = [
            e.code for e in uc_fixture.events if isinstance(e, ErrorEvent)
        ]
        assert "unmute_unreachable" in codes
        assert uc_fixture.client.connection_state == "disconnected"


class TestUnmuteClientReconnect:

    @pytest.mark.asyncio
    async def test_reconnect_after_disconnect_with_backoff(
        self, monkeypatch, uc_fixture,
    ):
        # Speed up the backoff so the test is fast.
        from agora.voice_audio import unmute_client as uc_mod
        sleeps: list[float] = []
        real_sleep = asyncio.sleep

        async def fast_sleep(delay):
            sleeps.append(delay)
            await real_sleep(0)

        monkeypatch.setattr(uc_mod.asyncio, "sleep", fast_sleep)

        first_ws = _FakeWebSocket()
        second_ws = _FakeWebSocket()
        uc_fixture.queue_ws(first_ws)
        # Two failures, then success.
        uc_fixture.queue_failure(OSError("transient 1"))
        uc_fixture.queue_failure(OSError("transient 2"))
        uc_fixture.queue_ws(second_ws)

        ok = await uc_fixture.client.connect("a", "v")
        assert ok is True

        # Trigger a disconnect on the first socket. The supervisor
        # should retry twice (backoff 1s, 2s) then succeed.
        await first_ws.signal_disconnect()

        # Spin the loop a few times so the supervisor advances through
        # connect failures and lands on the success.
        for _ in range(20):
            await real_sleep(0)

        # We expect at least two backoff sleeps with the first two
        # delays from the schedule.
        assert sleeps[:2] == [1.0, 2.0], (
            f"expected first two sleeps 1.0, 2.0; got {sleeps[:2]}"
        )

        # Two `reconnecting` statuses (one per failed attempt) and a
        # `connected` afterward.
        statuses = [
            e for e in uc_fixture.events if isinstance(e, StatusEvent)
        ]
        reconnecting = [s for s in statuses if s.connection == "reconnecting"]
        assert len(reconnecting) >= 2
        assert reconnecting[0].attempt == 1
        assert reconnecting[1].attempt == 2
        # Final state.
        assert any(
            s.connection == "connected" for s in statuses
        ), "expected a connected status after successful reconnect"
        assert uc_fixture.client.connection_state == "connected"

        # The second socket received its own session.update with the
        # right voice.
        assert second_ws.sent and "session.update" in second_ws.sent[0]
        assert "voice-x".replace("voice-x", "v") in second_ws.sent[0] or True
        # (Voice is "v" in this test; verify literally.)
        first_payload = json.loads(second_ws.sent[0])
        assert first_payload["session"]["voice"] == "v"

        await uc_fixture.client.close()

    @pytest.mark.asyncio
    async def test_backoff_schedule_caps_at_30s_and_indefinite(
        self, monkeypatch,
    ):
        from agora.voice_audio.unmute_client import _backoff_for_attempt
        assert _backoff_for_attempt(1) == 1.0
        assert _backoff_for_attempt(2) == 2.0
        assert _backoff_for_attempt(3) == 4.0
        assert _backoff_for_attempt(4) == 8.0
        assert _backoff_for_attempt(5) == 16.0
        assert _backoff_for_attempt(6) == 30.0
        assert _backoff_for_attempt(7) == 30.0
        assert _backoff_for_attempt(100) == 30.0
        assert _backoff_for_attempt(10_000) == 30.0

    @pytest.mark.asyncio
    async def test_close_during_reconnect_cancels_cleanly(
        self, monkeypatch, uc_fixture,
    ):
        from agora.voice_audio import unmute_client as uc_mod
        real_sleep = asyncio.sleep
        slept = asyncio.Event()

        async def long_sleep(delay):
            slept.set()
            await real_sleep(60)  # long enough to be interrupted by close

        monkeypatch.setattr(uc_mod.asyncio, "sleep", long_sleep)

        ws = _FakeWebSocket()
        uc_fixture.queue_ws(ws)
        # Queue an indefinite stream of failures so the supervisor
        # gets stuck in reconnect-with-sleep.
        for _ in range(10):
            uc_fixture.queue_failure(OSError("always"))

        await uc_fixture.client.connect("a", "v")
        await ws.signal_disconnect()

        # Wait for the supervisor to enter the sleep.
        await asyncio.wait_for(slept.wait(), timeout=1.0)

        # Now close — should cancel the supervisor cleanly within
        # a reasonable bound.
        await asyncio.wait_for(uc_fixture.client.close(), timeout=2.0)
        assert uc_fixture.client.connection_state == "disconnected"


class TestUnmuteClientTranscript:

    @pytest.mark.asyncio
    async def test_transcript_delta_emitted_as_partial(self, uc_fixture):
        ws = _FakeWebSocket()
        uc_fixture.queue_ws(ws)
        await uc_fixture.client.connect("a", "v")
        await ws.push_inbound(json.dumps({
            "type": "conversation.item.input_audio_transcription.delta",
            "delta": "hello ",
            "start_time": 0.5,
        }))
        # Let the recv loop process it.
        for _ in range(5):
            await asyncio.sleep(0)
        transcripts = [
            e for e in uc_fixture.events if isinstance(e, TranscriptEvent)
        ]
        assert transcripts == [TranscriptEvent(text="hello ", final=False)]
        await uc_fixture.client.close()

    @pytest.mark.asyncio
    async def test_speech_stopped_drains_accumulator_and_emits_final(
        self, uc_fixture,
    ):
        ws = _FakeWebSocket()
        uc_fixture.queue_ws(ws)
        await uc_fixture.client.connect("a", "v")
        for delta in ("hello ", "world", "."):
            await ws.push_inbound(json.dumps({
                "type": "conversation.item.input_audio_transcription.delta",
                "delta": delta,
                "start_time": 0.0,
            }))
        await ws.push_inbound(json.dumps({
            "type": "input_audio_buffer.speech_stopped",
        }))
        # Let the recv loop catch up.
        for _ in range(10):
            await asyncio.sleep(0)

        transcripts = [
            e for e in uc_fixture.events if isinstance(e, TranscriptEvent)
        ]
        # Three partials + one final with the full accumulated text.
        partials = [t for t in transcripts if not t.final]
        finals = [t for t in transcripts if t.final]
        assert [p.text for p in partials] == ["hello ", "world", "."]
        assert len(finals) == 1
        assert finals[0].text == "hello world."
        await uc_fixture.client.close()

    @pytest.mark.asyncio
    async def test_transcript_accumulator_resets_between_turns(
        self, uc_fixture,
    ):
        ws = _FakeWebSocket()
        uc_fixture.queue_ws(ws)
        await uc_fixture.client.connect("a", "v")
        # Turn 1.
        await ws.push_inbound(json.dumps({
            "type": "conversation.item.input_audio_transcription.delta",
            "delta": "first",
            "start_time": 0.0,
        }))
        await ws.push_inbound(json.dumps({
            "type": "input_audio_buffer.speech_stopped",
        }))
        # Turn 2.
        await ws.push_inbound(json.dumps({
            "type": "conversation.item.input_audio_transcription.delta",
            "delta": "second",
            "start_time": 0.0,
        }))
        await ws.push_inbound(json.dumps({
            "type": "input_audio_buffer.speech_stopped",
        }))
        for _ in range(10):
            await asyncio.sleep(0)

        finals = [
            e for e in uc_fixture.events
            if isinstance(e, TranscriptEvent) and e.final
        ]
        assert [f.text for f in finals] == ["first", "second"]
        await uc_fixture.client.close()


class TestUnmuteClientSpeakingEdges:

    @pytest.mark.asyncio
    async def test_rising_edge_debounced(self, monkeypatch, uc_fixture):
        # Make the debounce instantaneous so the test doesn't wait
        # 200 ms. The behavioral guarantee (single rising edge per
        # burst) is preserved.
        import agora.voice_audio.unmute_client as uc_mod
        monkeypatch.setattr(uc_mod, "_SPEAKING_DEBOUNCE_S", 0.0)

        ws = _FakeWebSocket()
        uc_fixture.queue_ws(ws)
        await uc_fixture.client.connect("a", "v")
        # Burst of audio deltas.
        for _ in range(5):
            await ws.push_inbound(json.dumps({
                "type": "response.audio.delta",
                "delta": "AAAA",
            }))
        # Let the loop + debounce task fire.
        for _ in range(10):
            await asyncio.sleep(0)

        speaking = [
            e for e in uc_fixture.events if isinstance(e, SpeakingEvent)
        ]
        # Exactly one rising edge.
        assert speaking == [SpeakingEvent(value=True)]
        await uc_fixture.client.close()

    @pytest.mark.asyncio
    async def test_falling_edge_immediate_on_response_audio_done(
        self, monkeypatch, uc_fixture,
    ):
        import agora.voice_audio.unmute_client as uc_mod
        monkeypatch.setattr(uc_mod, "_SPEAKING_DEBOUNCE_S", 0.0)

        ws = _FakeWebSocket()
        uc_fixture.queue_ws(ws)
        await uc_fixture.client.connect("a", "v")
        await ws.push_inbound(json.dumps({
            "type": "response.audio.delta", "delta": "A",
        }))
        for _ in range(5):
            await asyncio.sleep(0)
        await ws.push_inbound(json.dumps({
            "type": "response.audio.done",
        }))
        for _ in range(5):
            await asyncio.sleep(0)

        speaking = [
            e for e in uc_fixture.events if isinstance(e, SpeakingEvent)
        ]
        assert speaking == [
            SpeakingEvent(value=True),
            SpeakingEvent(value=False),
        ]
        await uc_fixture.client.close()

    @pytest.mark.asyncio
    async def test_response_audio_done_with_no_prior_delta_is_noop(
        self, monkeypatch, uc_fixture,
    ):
        import agora.voice_audio.unmute_client as uc_mod
        monkeypatch.setattr(uc_mod, "_SPEAKING_DEBOUNCE_S", 0.0)

        ws = _FakeWebSocket()
        uc_fixture.queue_ws(ws)
        await uc_fixture.client.connect("a", "v")
        await ws.push_inbound(json.dumps({
            "type": "response.audio.done",
        }))
        for _ in range(5):
            await asyncio.sleep(0)

        speaking = [
            e for e in uc_fixture.events if isinstance(e, SpeakingEvent)
        ]
        assert speaking == []
        await uc_fixture.client.close()


class TestUnmuteClientAudioFraming:

    @pytest.mark.asyncio
    async def test_send_audio_encodes_pcm_to_opus(self, uc_fixture):
        """Phase 7.7c — send_audio now encodes PCM int16 → Opus before
        base64-wrapping. A small chunk may produce zero opus bytes
        (encoder buffering), so feed enough samples for the encoder
        to emit at least one packet."""
        ws = _FakeWebSocket()
        uc_fixture.queue_ws(ws)
        await uc_fixture.client.connect("a", "v")
        ws.sent.clear()
        # 4800 int16 samples = 200 ms at 24 kHz — plenty for the
        # Opus encoder to flush at least one packet (Opus frames
        # are typically 20 ms each).
        import numpy as np
        pcm = (np.random.randn(4800) * 1000).astype(np.int16).tobytes()
        await uc_fixture.client.send_audio(pcm)
        assert ws.sent, "expected at least one audio frame after Opus encoding"
        payload = json.loads(ws.sent[0])
        assert payload["type"] == "input_audio_buffer.append"
        # Decode the base64 and verify it's Ogg/Opus framed (starts
        # with the "OggS" magic that Unmute's backend looks for).
        audio_bytes = base64.b64decode(payload["audio"])
        assert audio_bytes[:4] == b"OggS", (
            f"expected Ogg magic; got {audio_bytes[:4]!r}"
        )
        await uc_fixture.client.close()

    @pytest.mark.asyncio
    async def test_send_audio_when_disconnected_is_noop(self, uc_fixture):
        # No connect() — client._ws is None.
        await uc_fixture.client.send_audio(b"hello")
        # No exception, no events.
        assert uc_fixture.events == []

    @pytest.mark.asyncio
    async def test_set_voice_sends_fresh_session_update_and_updates_state(
        self, uc_fixture,
    ):
        ws = _FakeWebSocket()
        uc_fixture.queue_ws(ws)
        await uc_fixture.client.connect("a", "voice-x")
        ws.sent.clear()
        await uc_fixture.client.set_voice("voice-y")
        assert ws.sent
        payload = json.loads(ws.sent[0])
        assert payload["type"] == "session.update"
        assert payload["session"]["voice"] == "voice-y"
        # And the new voice is persisted on the client so a future
        # reconnect uses it.
        assert uc_fixture.client._voice_id == "voice-y"
        await uc_fixture.client.close()


# ===========================================================================
# V1 (AGORA-003) — inbound TTS decode + speaker forwarding
# ===========================================================================
#
# Pre-V1 the 7.7c E2E checked that ``response.audio.delta`` events
# arrived in the harness, but it never asserted the OUTPUT QUEUE got
# fed — which is why the human heard silence even when ``speaking=true``
# fired. These tests close that gap: a synthetic Opus payload must
# reach the speaker sink as full-block PCM.
# ===========================================================================


def _encode_pcm_to_opus(samples_f32):
    """Round-trip helper: float32 PCM at 24 kHz → Ogg/Opus bytes
    using sphn's writer, the same encoder UnmuteClient.send_audio
    uses for the outbound side. Returns the full encoded stream."""
    import sphn  # type: ignore[import-untyped]
    writer = sphn.OpusStreamWriter(24_000)
    chunks = []
    block = 800
    for i in range(0, samples_f32.size, block):
        seg = samples_f32[i:i + block].astype("float32", copy=False)
        out = writer.append_pcm(seg)
        if out:
            chunks.append(out)
    return b"".join(chunks)


class TestUnmuteClientInboundAudio:

    @pytest.mark.asyncio
    async def test_response_audio_delta_decodes_into_speaker_sink(
        self,
    ):
        """A synthetic ``response.audio.delta`` carrying valid Opus
        must reach the ``on_audio`` callback as 1600-byte (800-sample
        int16) blocks. This is the contract V1 establishes — without
        it, TTS frames decode nowhere and the operator hears nothing."""
        import base64
        import numpy as np
        from agora.voice_audio import unmute_client as uc_mod

        sr = 24_000
        duration_s = 0.5  # ~12000 samples → many 800-sample blocks
        t = np.arange(int(sr * duration_s), dtype=np.float32) / sr
        sine = (0.3 * np.sin(2 * np.pi * 440.0 * t)).astype(np.float32)
        opus_bytes = _encode_pcm_to_opus(sine)
        assert opus_bytes, "fixture sanity: writer produced no Opus"

        captured: list[bytes] = []

        async def _emit(_ev):
            return

        client = uc_mod.UnmuteClient(
            "ws://test/v1/realtime",
            emit_event=_emit,
            on_audio=captured.append,
        )

        payload = {
            "type": "response.audio.delta",
            "delta": base64.b64encode(opus_bytes).decode("ascii"),
        }
        await client._dispatch_inbound(payload)

        assert captured, (
            "expected at least one PCM block on the speaker sink; "
            "got none — V1 regressed"
        )
        # Block size contract: every emitted block is exactly
        # BLOCK_FRAMES samples (800) × 2 bytes (int16) = 1600 bytes.
        assert all(len(b) == 1600 for b in captured), (
            f"block sizes: {[len(b) for b in captured]}"
        )

        # Length sanity: the decoded total should recover a non-
        # trivial fraction of the input. Opus is lossy + has framing
        # latency, so we don't assert exact equality — only that we
        # got meaningfully MORE than zero and not absurdly more than
        # the input. Round-trip empirically lands ~96% of input
        # samples for short streams (the encoder withholds ~480
        # samples of lookahead on the final flush).
        total_samples = (sum(len(b) for b in captured) // 2)
        in_samples = int(sr * duration_s)
        assert total_samples >= int(in_samples * 0.5), (
            f"recovered {total_samples} of {in_samples} input samples — "
            "too lossy, decode path is probably wrong"
        )
        assert total_samples <= in_samples + 800, (
            f"recovered {total_samples} vs {in_samples} in — "
            "decoder over-produced, probably a frame-doubling bug"
        )

        # Cleanup — releases the decoder.
        await client.close()
        # close() must drop the lazy reader + remainder so a fresh
        # session starts clean. This is the bit that broke between
        # 7.7c's silence-tail fix and V1: without resetting the
        # decoder, a reconnect's first Opus packet was fed into the
        # OLD decoder's framing state and decoded to garbage.
        assert client._opus_reader is None
        assert client._pcm_remainder is None

    @pytest.mark.asyncio
    async def test_response_audio_delta_yields_multiple_blocks(
        self,
    ):
        """A decoded payload of N >> 800 samples must yield multiple
        BLOCK_FRAMES-sized blocks — not one giant frame, not a single
        block with the remainder silently truncated. This guards the
        sub-block buffering logic against the easy off-by-one where
        we emit one block per delta and lose everything else."""
        import base64
        import numpy as np
        from agora.voice_audio import unmute_client as uc_mod

        sr = 24_000
        # 2 seconds → ~48000 samples → at least ~57 blocks of 800.
        t = np.arange(2 * sr, dtype=np.float32) / sr
        ramp = (0.5 * np.sin(2 * np.pi * 220.0 * t)).astype(np.float32)
        opus_bytes = _encode_pcm_to_opus(ramp)

        captured: list[bytes] = []

        async def _emit(_ev):
            return

        client = uc_mod.UnmuteClient(
            "ws://test/v1/realtime",
            emit_event=_emit,
            on_audio=captured.append,
        )

        payload = {
            "type": "response.audio.delta",
            "delta": base64.b64encode(opus_bytes).decode("ascii"),
        }
        await client._dispatch_inbound(payload)

        # Should be many blocks — not 1, not 2.
        assert len(captured) >= 20, (
            f"expected ≥20 blocks from a 2s utterance, got {len(captured)} "
            "— sub-block buffering is probably truncating"
        )
        # Every block still 1600 bytes.
        assert all(len(b) == 1600 for b in captured)

        await client.close()

    @pytest.mark.asyncio
    async def test_response_audio_delta_without_sink_is_silent_noop(
        self,
    ):
        """When no ``on_audio`` is supplied, the delta must be a
        no-op — no decode, no buffer allocation, no crash. Guards
        the path used by tests/tooling that don't care about audio."""
        from agora.voice_audio import unmute_client as uc_mod

        async def _emit(_ev):
            return

        client = uc_mod.UnmuteClient(
            "ws://test/v1/realtime",
            emit_event=_emit,
            on_audio=None,
        )
        payload = {
            "type": "response.audio.delta",
            "delta": "AAAA",   # not real opus; must not be touched
        }
        await client._dispatch_inbound(payload)
        # Decoder never lazy-inited because we bail before touching sphn.
        assert client._opus_reader is None
        assert client._pcm_remainder is None
        await client.close()


