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

"""Unit tests for Phase 7.6b-2 — GUI ↔ audio service.

Covers the three new GUI-side modules:

- :mod:`agora.ui.voice_client` — WebSocket client + reconnect supervisor
  + Qt signal emission.
- :mod:`agora.ui.widgets.vu_meter` — level → fill math + active gating.
- :mod:`agora.ui.voice_subprocess` — port probe, subprocess launch /
  no-launch decision, termination on shutdown.

Headless: uses ``QCoreApplication`` (for the Qt signal machinery
``VoiceClient`` depends on) and an in-process fake audio service when
the WebSocket transport is exercised. No real audio service required.
"""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from unittest.mock import MagicMock

import pytest
import websockets
from PySide6.QtWidgets import QApplication
from websockets.asyncio.server import ServerConnection, serve

from agora.ui.voice_client import (
    _SUPERSEDED_CLOSE_CODE,
    VoiceClient,
    _backoff_for_attempt,
    default_voice_id,
)
from agora.ui.voice_subprocess import VoiceServiceLifecycle
from agora.ui.widgets.vu_meter import VuMeter

# ===========================================================================
# Headless QCoreApplication for the Qt signal machinery
# ===========================================================================


@pytest.fixture(scope="module", autouse=True)
def _qapp():
    """QApplication (not QCoreApplication) — VuMeter is a QWidget,
    which requires the GUI app even with the offscreen platform."""
    app = QApplication.instance() or QApplication(sys.argv)
    yield app


# ===========================================================================
# Fake audio service
# ===========================================================================


class _FakeAudioService:
    """In-process WebSocket server playing the audio service's role.

    Records inbound frames so tests can verify ``start`` was sent.
    Lets tests push canned events to clients. Optionally rejects N
    connect attempts so tests can exercise the backoff path.
    """

    def __init__(self) -> None:
        self.received: list[dict] = []
        self.connections: list[ServerConnection] = []
        self._server: websockets.asyncio.server.Server | None = None
        self._port: int = 0
        self._connect_handler = None

    async def start(self) -> int:
        async def handle(ws: ServerConnection) -> None:
            self.connections.append(ws)
            if self._connect_handler is not None:
                await self._connect_handler(ws)
            try:
                async for raw in ws:
                    if isinstance(raw, str):
                        try:
                            self.received.append(json.loads(raw))
                        except json.JSONDecodeError:
                            self.received.append({"type": "<bad>"})
            except websockets.exceptions.ConnectionClosed:
                pass

        self._server = await serve(handle, "127.0.0.1", 0)
        assert self._server.sockets
        self._port = self._server.sockets[0].getsockname()[1]
        return self._port

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    async def send_event(
        self, ws: ServerConnection, payload: dict,
    ) -> None:
        await ws.send(json.dumps(payload))

    async def close_supersede(self, ws: ServerConnection) -> None:
        await ws.close(code=_SUPERSEDED_CLOSE_CODE, reason="superseded")


@asynccontextmanager
async def _running_service() -> AsyncIterator[_FakeAudioService]:
    svc = _FakeAudioService()
    await svc.start()
    try:
        yield svc
    finally:
        await svc.stop()


def _await_until(
    predicate, *, timeout: float = 2.0, step: float = 0.01,
):
    """Spin the event loop until predicate is truthy or timeout."""
    async def _run():
        deadline = asyncio.get_event_loop().time() + timeout
        while asyncio.get_event_loop().time() < deadline:
            if predicate():
                return True
            await asyncio.sleep(step)
        return False

    return _run()


# ===========================================================================
# default_voice_id + backoff schedule
# ===========================================================================


class TestDefaultVoiceId:

    def test_env_override(self, monkeypatch):
        monkeypatch.setenv("AGORA_DEFAULT_VOICE_ID", "custom-voice")
        assert default_voice_id() == "custom-voice"

    def test_fallback_when_unset(self, monkeypatch):
        monkeypatch.delenv("AGORA_DEFAULT_VOICE_ID", raising=False)
        assert default_voice_id() == "unmute-prod-website/default_voice.wav"


class TestBackoffSchedule:

    def test_progression(self):
        assert _backoff_for_attempt(1) == 1.0
        assert _backoff_for_attempt(2) == 2.0
        assert _backoff_for_attempt(3) == 4.0
        assert _backoff_for_attempt(4) == 8.0
        assert _backoff_for_attempt(5) == 16.0
        assert _backoff_for_attempt(6) == 30.0
        # Caps thereafter.
        assert _backoff_for_attempt(7) == 30.0
        assert _backoff_for_attempt(100) == 30.0


# ===========================================================================
# VoiceClient — connect path, signals, supersede
# ===========================================================================


class TestVoiceClientConnect:

    @pytest.mark.asyncio
    async def test_sends_start_after_connect(self):
        async with _running_service() as svc:
            client = VoiceClient(
                service_host="127.0.0.1", service_port=svc._port,
            )
            states: list[tuple[str, int]] = []
            client.connection_changed.connect(
                lambda s, a: states.append((s, a))
            )
            client.start("agent-a", "voice-x")
            assert await _await_until(
                lambda: any(s == "connected" for s, _ in states),
            )
            # The audio service should have received a start command.
            assert await _await_until(
                lambda: any(
                    r.get("type") == "start" for r in svc.received
                ),
            )
            start_cmd = next(
                r for r in svc.received if r.get("type") == "start"
            )
            assert start_cmd["agent_id"] == "agent-a"
            assert start_cmd["voice_id"] == "voice-x"
            await client.stop()

    @pytest.mark.asyncio
    async def test_mic_level_signal(self):
        async with _running_service() as svc:
            client = VoiceClient(
                service_host="127.0.0.1", service_port=svc._port,
            )
            levels: list[float] = []
            client.mic_level.connect(lambda v: levels.append(v))
            client.start("a", "v")
            assert await _await_until(
                lambda: len(svc.connections) > 0,
            )
            ws = svc.connections[0]
            for level in (0.1, 0.5, 0.9):
                await svc.send_event(ws, {
                    "type": "mic_level", "level": level,
                })
            assert await _await_until(lambda: len(levels) == 3)
            assert levels == [0.1, 0.5, 0.9]
            await client.stop()

    @pytest.mark.asyncio
    async def test_speaking_signal_edges(self):
        async with _running_service() as svc:
            client = VoiceClient(
                service_host="127.0.0.1", service_port=svc._port,
            )
            edges: list[bool] = []
            client.speaking.connect(lambda v: edges.append(v))
            client.start("a", "v")
            assert await _await_until(lambda: len(svc.connections) > 0)
            ws = svc.connections[0]
            await svc.send_event(ws, {"type": "speaking", "value": True})
            await svc.send_event(ws, {"type": "speaking", "value": False})
            assert await _await_until(lambda: edges == [True, False])
            await client.stop()

    @pytest.mark.asyncio
    async def test_final_transcript_emitted_partial_dropped(self):
        async with _running_service() as svc:
            client = VoiceClient(
                service_host="127.0.0.1", service_port=svc._port,
            )
            finals: list[str] = []
            client.transcript_final.connect(lambda t: finals.append(t))
            client.start("a", "v")
            assert await _await_until(lambda: len(svc.connections) > 0)
            ws = svc.connections[0]
            # Partial — should be dropped.
            await svc.send_event(ws, {
                "type": "transcript", "text": "hel", "final": False,
            })
            await svc.send_event(ws, {
                "type": "transcript", "text": "hello", "final": False,
            })
            # Final — should be emitted.
            await svc.send_event(ws, {
                "type": "transcript", "text": "hello world",
                "final": True,
            })
            assert await _await_until(lambda: finals == ["hello world"])
            await client.stop()

    @pytest.mark.asyncio
    async def test_error_event_surfaced(self):
        async with _running_service() as svc:
            client = VoiceClient(
                service_host="127.0.0.1", service_port=svc._port,
            )
            errors: list[tuple[str, str]] = []
            client.error_event.connect(lambda c, m: errors.append((c, m)))
            client.start("a", "v")
            assert await _await_until(lambda: len(svc.connections) > 0)
            ws = svc.connections[0]
            await svc.send_event(ws, {
                "type": "error",
                "code": "audio_device_error",
                "message": "Mic in use.",
            })
            assert await _await_until(
                lambda: any(c == "audio_device_error" for c, _ in errors),
            )
            await client.stop()


class TestVoiceClientQtAsyncioCompat:
    """Regression guard for the QtAsyncio bug surfaced during 7.6b-2
    manual verification. ``websockets.connect`` calls
    ``loop.create_connection`` which ``QAsyncioEventLoop`` does not
    implement. The fix routes WebSocket I/O to a background
    SelectorEventLoop thread — same shape as
    :class:`agora.core.database.Database` and
    :class:`agora.mcp.manager.MCPManager`.

    These tests verify the dispatch shape without spinning up the
    actual Qt event loop (that would require a Qt event-loop
    integration only available under live ``agora gui``).
    """

    def test_detects_standard_loop_does_not_start_bg_thread(self):
        """Under a normal asyncio loop, no background thread is started."""
        client = VoiceClient(service_port=58989)

        async def go():
            client._ensure_bg_loop()

        asyncio.run(go())
        assert client._bg_loop is None
        assert client._bg_thread is None

    def test_detects_qt_loop_and_starts_bg_thread(self, monkeypatch):
        """When ``_is_qt_event_loop`` reports True, a SelectorEventLoop
        thread is created and ``_schedule`` uses
        ``run_coroutine_threadsafe`` instead of ``ensure_future``."""
        import agora.ui.voice_client as vc_mod
        monkeypatch.setattr(vc_mod, "_is_qt_event_loop", lambda: True)

        client = VoiceClient(service_port=58989)

        async def go():
            client._ensure_bg_loop()

        asyncio.run(go())
        try:
            assert client._bg_loop is not None
            assert client._bg_thread is not None
            assert client._bg_thread.is_alive()
        finally:
            # Clean up the bg loop — stop it so the daemon thread exits.
            if client._bg_loop is not None:
                client._bg_loop.call_soon_threadsafe(client._bg_loop.stop)
                client._bg_thread.join(timeout=1.0)


class TestVoiceClientSupersede:

    @pytest.mark.asyncio
    async def test_supersede_emits_state_and_stops_reconnect(self):
        async with _running_service() as svc:
            client = VoiceClient(
                service_host="127.0.0.1", service_port=svc._port,
            )
            states: list[str] = []
            client.connection_changed.connect(
                lambda s, a: states.append(s)
            )
            client.start("a", "v")
            assert await _await_until(lambda: "connected" in states)
            ws = svc.connections[0]
            await svc.close_supersede(ws)
            assert await _await_until(lambda: "superseded" in states)
            # active flag should be False — no reconnect spinning.
            assert client.active is False


class TestVoiceClientReconnect:

    @pytest.mark.asyncio
    async def test_reconnect_after_connect_failure_with_backoff(
        self, monkeypatch,
    ):
        # Speed up sleeps so the test runs fast while preserving
        # ordering checks.
        sleeps: list[float] = []
        real_sleep = asyncio.sleep

        async def fast_sleep(delay):
            sleeps.append(delay)
            await real_sleep(0)

        import agora.ui.voice_client as vc_mod
        monkeypatch.setattr(vc_mod.asyncio, "sleep", fast_sleep)

        # Start with no service; fail twice; then start service.
        client = VoiceClient(service_host="127.0.0.1", service_port=58989)
        # Pick a port unlikely to be open; if it IS open this test is
        # invalid — confirm with a quick connect attempt.
        states: list[str] = []
        client.connection_changed.connect(
            lambda s, a: states.append(s)
        )
        client.start("a", "v")
        # Allow a few attempts to fail.
        for _ in range(20):
            await real_sleep(0)
        # The first attempt fires "connecting", subsequent ones
        # fire "reconnecting" — at least one of each should be present.
        assert "connecting" in states
        assert "reconnecting" in states
        # Backoff sleep delays should include the schedule's leading
        # values.
        assert sleeps[:2] == [1.0, 2.0]
        await client.stop()


# ===========================================================================
# VuMeter
# ===========================================================================


class TestVuMeter:

    def test_initial_state_inactive_zero(self, _qapp):
        m = VuMeter()
        assert m.active is False
        assert m.level == 0.0
        assert m.fill_fraction() == 0.0

    def test_set_level_no_op_when_inactive(self, _qapp):
        m = VuMeter()
        m.set_level(0.5)
        assert m.level == 0.0
        assert m.fill_fraction() == 0.0

    def test_set_active_then_level(self, _qapp):
        m = VuMeter()
        m.set_active(True)
        m.set_level(0.5)
        assert m.level == 0.5
        assert m.fill_fraction() == 0.5

    def test_level_clamped_to_range(self, _qapp):
        m = VuMeter()
        m.set_active(True)
        m.set_level(1.5)
        assert m.level == 1.0
        m.set_level(-0.2)
        assert m.level == 0.0

    def test_set_active_false_resets_level(self, _qapp):
        m = VuMeter()
        m.set_active(True)
        m.set_level(0.7)
        m.set_active(False)
        assert m.level == 0.0
        assert m.fill_fraction() == 0.0

    def test_nan_inf_input_rejected(self, _qapp):
        m = VuMeter()
        m.set_active(True)
        m.set_level(0.4)
        # Junk values from the wire must not poison the paint math.
        m.set_level(float("nan"))
        assert m.level == 0.4
        m.set_level(float("inf"))
        assert m.level == 0.4

    def test_active_zero_paints_baseline_without_crash(self, _qapp):
        """Phase 7.7c polish — the empty-but-active state paints a
        faint baseline so the meter reads as live-but-quiet rather
        than dead. Regression guard for the paint path."""
        from PySide6.QtGui import QPaintEvent
        from PySide6.QtCore import QRect
        m = VuMeter()
        m.set_active(True)
        m.set_level(0.0)
        # Trigger a paint manually — must not raise.
        event = QPaintEvent(QRect(0, 0, m.width(), m.height()))
        m.paintEvent(event)
        assert m.level == 0.0
        assert m.active is True


# ===========================================================================
# VoiceServiceLifecycle
# ===========================================================================


class TestVoiceServiceLifecycleCommand:
    """Regression guard for the subprocess-invocation bug surfaced
    during 7.6b-2 manual verification — ``python -m agora.cli.main``
    fails with "No such command 'voice-audio'" because the
    ``__main__``-loaded module has a different ``cli`` Click group
    than the regular ``agora.cli.main`` module that
    ``agora.cli.voice_audio`` registers against.
    """

    def test_uses_agora_script_when_available(self, monkeypatch):
        # The lifecycle module imports shutil lazily inside
        # _build_command, so monkeypatch at the source.
        import shutil
        monkeypatch.setattr(shutil, "which", lambda _name: "/fake/agora")

        lifecycle = VoiceServiceLifecycle(host="127.0.0.1", port=8003)
        cmd = lifecycle._build_command()
        assert cmd[0] == "/fake/agora"
        assert "voice-audio" in cmd
        # And critically: NOT the broken `-m agora.cli.main` form.
        assert "-m" not in cmd

    def test_falls_back_to_python_c_when_script_missing(self, monkeypatch):
        import shutil
        monkeypatch.setattr(shutil, "which", lambda _name: None)

        lifecycle = VoiceServiceLifecycle(host="127.0.0.1", port=8003)
        cmd = lifecycle._build_command()
        assert cmd[0].endswith("python") or cmd[0].endswith("python3") or "python" in cmd[0]
        assert cmd[1] == "-c"
        # The import-and-call form loads agora.cli.main as a regular
        # module so side-effect registration works.
        assert "from agora.cli.main import cli" in cmd[2]
        assert "voice-audio" in cmd
        assert "-m" not in cmd

    def test_command_includes_log_file_argument(
        self, monkeypatch, tmp_path,
    ):
        """The GUI launcher always passes ``--log-file <path>`` so the
        voice service can be tail'd in isolation from the GUI's own
        stderr (Discord MCP spam, Qt warnings, etc.). The path is
        XDG-rooted at $XDG_CACHE_HOME/agora/voice-audio.log; we
        redirect XDG_CACHE_HOME at the test so we don't touch the
        operator's real cache."""
        import shutil
        monkeypatch.setattr(shutil, "which", lambda _name: "/fake/agora")
        monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))

        lifecycle = VoiceServiceLifecycle(host="127.0.0.1", port=8003)
        cmd = lifecycle._build_command()

        assert "--log-file" in cmd, (
            "command must always pass --log-file so voice logs are "
            "isolated from the GUI's stderr"
        )
        idx = cmd.index("--log-file")
        expected = str(tmp_path / "agora" / "voice-audio.log")
        assert cmd[idx + 1] == expected, (
            f"expected log path under XDG_CACHE_HOME; got {cmd[idx+1]}"
        )
        # And the cache directory must have been created so the child
        # never races on mkdir.
        assert (tmp_path / "agora").is_dir()

    def test_log_file_path_defaults_under_home_cache_when_xdg_unset(
        self, monkeypatch, tmp_path,
    ):
        """Without XDG_CACHE_HOME, the path falls back to
        ~/.cache/agora/voice-audio.log (XDG default). We redirect HOME
        so the test stays sandboxed."""
        monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
        monkeypatch.setenv("HOME", str(tmp_path))

        path = VoiceServiceLifecycle._log_file_path()
        assert path == str(
            tmp_path / ".cache" / "agora" / "voice-audio.log"
        )
        assert (tmp_path / ".cache" / "agora").is_dir()


class TestVoiceServiceLifecycle:

    @pytest.mark.asyncio
    async def test_does_not_launch_when_port_already_listening(
        self, monkeypatch,
    ):
        lifecycle = VoiceServiceLifecycle(port=8003)
        # Force the port probe to report "listening".
        async def fake_probe():
            return True
        monkeypatch.setattr(
            lifecycle, "_port_listening", fake_probe,
        )
        launch = MagicMock()
        monkeypatch.setattr(lifecycle, "_launch_subprocess", launch)
        await lifecycle.ensure_running()
        assert lifecycle.operator_managed is True
        assert lifecycle.gui_launched is False
        launch.assert_not_called()

    @pytest.mark.asyncio
    async def test_launches_when_port_not_listening(self, monkeypatch):
        lifecycle = VoiceServiceLifecycle(port=8003)

        async def fake_probe():
            return False

        async def fake_launch():
            lifecycle._state.pid = 9999
            lifecycle._state.gui_launched = True

        monkeypatch.setattr(
            lifecycle, "_port_listening", fake_probe,
        )
        monkeypatch.setattr(
            lifecycle, "_launch_subprocess", fake_launch,
        )
        await lifecycle.ensure_running()
        assert lifecycle.gui_launched is True
        assert lifecycle.operator_managed is False
        assert lifecycle.pid == 9999

    @pytest.mark.asyncio
    async def test_ensure_running_is_idempotent(self, monkeypatch):
        lifecycle = VoiceServiceLifecycle(port=8003)
        probe_calls = 0

        async def fake_probe():
            nonlocal probe_calls
            probe_calls += 1
            return True

        monkeypatch.setattr(
            lifecycle, "_port_listening", fake_probe,
        )
        await lifecycle.ensure_running()
        await lifecycle.ensure_running()
        await lifecycle.ensure_running()
        # Only the first call probes; subsequent calls are no-ops.
        assert probe_calls == 1

    @pytest.mark.asyncio
    async def test_shutdown_terminates_if_we_launched(self, monkeypatch):
        lifecycle = VoiceServiceLifecycle(port=8003)
        lifecycle._state.gui_launched = True
        lifecycle._state.pid = 12345
        terminated: list[int] = []

        async def fake_terminate(pid: int):
            terminated.append(pid)

        monkeypatch.setattr(
            lifecycle, "_terminate_subprocess", fake_terminate,
        )
        await lifecycle.shutdown()
        assert terminated == [12345]
        assert lifecycle.gui_launched is False
        assert lifecycle.pid is None

    @pytest.mark.asyncio
    async def test_shutdown_noop_if_operator_managed(self, monkeypatch):
        lifecycle = VoiceServiceLifecycle(port=8003)
        lifecycle._state.operator_managed = True
        terminated: list[int] = []

        async def fake_terminate(pid: int):
            terminated.append(pid)

        monkeypatch.setattr(
            lifecycle, "_terminate_subprocess", fake_terminate,
        )
        await lifecycle.shutdown()
        assert terminated == []

    @pytest.mark.asyncio
    async def test_port_probe_against_real_socket(self):
        """Sanity: the port probe really uses TCP connect and works
        against a live in-process socket. Defends against the probe
        accidentally degrading to a placeholder."""
        async with _running_service() as svc:
            lifecycle = VoiceServiceLifecycle(port=svc._port)
            assert await lifecycle._port_listening() is True
        # After the service stops, probe should return False.
        lifecycle = VoiceServiceLifecycle(port=svc._port)
        assert await lifecycle._port_listening() is False
