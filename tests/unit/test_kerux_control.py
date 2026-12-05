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

"""Tests for the GUI's Kerux control-plane client.

R2 Track B — U-E. The client is the GUI's read-reflect-write mirror
of Kerux's binding: ``bind()`` posts a user's agent selection to
Kerux, ``fetch_binding()`` reads Kerux's current binding and
callbacks the caller.

Strategy: spin a real threaded HTTP server on 127.0.0.1 (via Python's
``http.server``), point ``AGORA_KERUX_CONTROL_URL`` at it, and drive
the Qt event loop until the QNAM reply fires. Prefer this over
mocking ``QNetworkAccessManager`` because QNAM is Qt-native and its
internals are opaque — a real socket keeps the test aligned with
production behaviour.
"""
from __future__ import annotations

import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest
from PySide6.QtCore import QCoreApplication
from PySide6.QtWidgets import QApplication

from agora.ui.kerux_control import KeruxControlClient

# ---------------------------------------------------------------------------
# QApplication + fake Kerux server
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module", autouse=True)
def _qapp():
    """QNAM needs a Qt application to dispatch its ``finished`` signals.
    ``QCoreApplication`` is enough — no QWidget involved."""
    app = QCoreApplication.instance() or QApplication(sys.argv)
    yield app


class _FakeKerux:
    """Records the last POST body + serves a scripted /debug/state.

    Attributes:
        posts: list of parsed JSON bodies received on ``POST /bind``.
        binding: what the next ``GET /debug/state`` should return —
            ``None`` yields ``bound_agent: null``; a string yields
            that agent id; ``"__error__"`` yields HTTP 500.
    """

    def __init__(self) -> None:
        self.posts: list[dict[str, Any]] = []
        self.binding: str | None = None
        self.gets: int = 0
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> str:
        state = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                # Silence the default stderr access log — the test
                # harness is chatty enough already.
                return

            def do_POST(self) -> None:  # noqa: N802 — BaseHTTPRequestHandler
                if self.path != "/bind":
                    self.send_response(404)
                    self.end_headers()
                    return
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                try:
                    payload = json.loads(raw.decode())
                except Exception:
                    self.send_response(400)
                    self.end_headers()
                    return
                state.posts.append(payload)
                body = b'{"status":"accepted"}'
                self.send_response(202)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802
                if self.path != "/debug/state":
                    self.send_response(404)
                    self.end_headers()
                    return
                state.gets += 1
                if state.binding == "__error__":
                    self.send_response(500)
                    self.end_headers()
                    return
                body = json.dumps({
                    "state": "LISTENING",
                    "bound_agent": state.binding,
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        # 127.0.0.1:0 → OS picks a free port
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        host, port = self._server.server_address[:2]
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name="fake-kerux-server", daemon=True,
        )
        self._thread.start()
        return f"http://{host}:{port}"

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()


@pytest.fixture
def fake_kerux(monkeypatch):
    kerux = _FakeKerux()
    url = kerux.start()
    monkeypatch.setenv("AGORA_KERUX_CONTROL_URL", url)
    try:
        yield kerux
    finally:
        kerux.stop()


@pytest.fixture
def client(_qapp):
    """A fresh :class:`KeruxControlClient` parented to the QApplication
    so PySide6 keeps its C++ side alive until the fixture tears down.
    Draining the event loop after ``yield`` gives any lingering
    finished-signal callbacks a chance to run before the client is
    scheduled for destruction — otherwise a callback firing after the
    Python wrapper is GC'd can segfault (Qt owns the C++ reply as a
    child of the NAM, but the lambda captures the Python-side
    reply proxy)."""
    c = KeruxControlClient(parent=_qapp)
    yield c
    # Drain any lingering finished signals before the client dies.
    deadline = time.monotonic() + 0.5
    while time.monotonic() < deadline and c._pending:
        QCoreApplication.processEvents()
        time.sleep(0.005)
    c.deleteLater()
    QCoreApplication.processEvents()


def _spin_until(predicate, *, timeout: float = 2.0) -> bool:
    """Drive the Qt event loop until ``predicate()`` is truthy.

    QNAM delivers its ``finished`` signal via the Qt event loop;
    ``QCoreApplication.processEvents`` cranks it. Returns True on
    success, False on timeout — callers assert on the state the
    predicate is watching, not on the return value directly.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        QCoreApplication.processEvents()
        if predicate():
            return True
        time.sleep(0.005)
    QCoreApplication.processEvents()  # one final chance
    return bool(predicate())


# ---------------------------------------------------------------------------
# bind() — POST body + fire-and-forget behaviour
# ---------------------------------------------------------------------------


class TestBind:

    def test_bind_posts_agent_id_as_json_body(self, fake_kerux, client):
        """The wire contract with Kerux (U-C): body is
        ``{"agent": "<id>"}`` — exactly the shape U-C's /bind
        route accepts. Any deviation breaks the escalation
        target."""
        client.bind("agora-engineering-manager")
        assert _spin_until(lambda: len(fake_kerux.posts) == 1), (
            f"expected 1 POST, got {fake_kerux.posts}"
        )
        assert fake_kerux.posts[0] == {
            "agent": "agora-engineering-manager",
        }

    def test_bind_multiple_calls_each_reach_kerux(self, fake_kerux, client):
        """A rapid double-select shouldn't lose the second write —
        each ``bind()`` gets its own QNAM reply."""
        client.bind("agent-a")
        client.bind("agent-b")
        assert _spin_until(lambda: len(fake_kerux.posts) == 2)
        assert [p["agent"] for p in fake_kerux.posts] == [
            "agent-a", "agent-b",
        ]

    def test_bind_swallows_kerux_down(self, monkeypatch, client):
        """The load-bearing best-effort promise: Kerux may be off
        entirely. The call must not raise and must not block the
        Qt event loop."""
        # No fake_kerux fixture — point at a port with nothing on it.
        monkeypatch.setenv(
            "AGORA_KERUX_CONTROL_URL", "http://127.0.0.1:1",
        )
        client.bind("agent-x")   # must not raise
        # Spin briefly; nothing to observe except "no crash". A real
        # QNAM emits ConnectionRefusedError → _bind_done logs at
        # DEBUG and returns cleanly.
        _spin_until(lambda: False, timeout=0.5)


# ---------------------------------------------------------------------------
# fetch_binding() — callback contract + failure branch
# ---------------------------------------------------------------------------


class TestFetchBinding:

    def test_fetch_binding_callback_gets_bound_agent(self, fake_kerux, client):
        fake_kerux.binding = "agora-engineering-manager"
        result: list[str | None] = []
        client.fetch_binding(result.append)
        assert _spin_until(lambda: len(result) == 1)
        assert result[0] == "agora-engineering-manager"

    def test_fetch_binding_callback_gets_none_on_null_binding(
        self, fake_kerux, client,
    ):
        """U-D honest-unbound: Kerux surfaces ``bound_agent: null``
        on ``/debug/state``. The client must forward ``None`` to
        the callback so ``_reflect_binding`` doesn't try to select
        a nonexistent sidebar row."""
        fake_kerux.binding = None
        result: list[str | None] = []
        client.fetch_binding(result.append)
        assert _spin_until(lambda: len(result) == 1)
        assert result[0] is None

    def test_fetch_binding_callback_gets_none_on_http_error(
        self, fake_kerux, client,
    ):
        """A 5xx from Kerux is treated the same as unreachable —
        callback fires ``None`` so ``_reflect_binding``'s ``finally``
        can clear ``_suppress_bind``."""
        fake_kerux.binding = "__error__"
        result: list[str | None] = []
        client.fetch_binding(result.append)
        assert _spin_until(lambda: len(result) == 1)
        assert result[0] is None

    def test_fetch_binding_callback_gets_none_when_kerux_down(
        self, monkeypatch, client,
    ):
        """The most important failure branch. Kerux off → the
        callback MUST STILL fire once with ``None``, otherwise the
        GUI's ``_suppress_bind`` flag stays stuck ``True`` and every
        subsequent user selection is silently ignored."""
        monkeypatch.setenv(
            "AGORA_KERUX_CONTROL_URL", "http://127.0.0.1:1",
        )
        result: list[str | None] = []
        client.fetch_binding(result.append)
        assert _spin_until(lambda: len(result) == 1, timeout=3.0), (
            "fetch_binding callback must fire even when Kerux is "
            "unreachable — otherwise _suppress_bind stays stuck True"
        )
        assert result[0] is None

    def test_fetch_binding_callback_gets_none_on_malformed_json(
        self, monkeypatch, client,
    ):
        """A broken payload (malformed JSON, wrong shape) can't be
        allowed to raise into the QNAM slot — the callback still
        needs to fire so the caller resets its state."""
        # Custom handler that returns invalid JSON.
        class BadHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                return

            def do_GET(self) -> None:  # noqa: N802
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b"not-json-at-all")

        server = ThreadingHTTPServer(("127.0.0.1", 0), BadHandler)
        host, port = server.server_address[:2]
        thread = threading.Thread(
            target=server.serve_forever, daemon=True,
        )
        thread.start()
        try:
            monkeypatch.setenv(
                "AGORA_KERUX_CONTROL_URL",
                f"http://{host}:{port}",
            )
            result: list[str | None] = []
            client.fetch_binding(result.append)
            assert _spin_until(lambda: len(result) == 1)
            assert result[0] is None
        finally:
            server.shutdown()
            server.server_close()


# ---------------------------------------------------------------------------
# URL resolution
# ---------------------------------------------------------------------------


class TestBaseUrl:

    def test_env_override_takes_effect_per_call(self, monkeypatch):
        """``_base()`` reads env per-call (not at import), so a test
        that sets ``AGORA_KERUX_CONTROL_URL`` after client
        construction still routes to the overridden host."""
        from agora.ui.kerux_control import _base
        monkeypatch.setenv(
            "AGORA_KERUX_CONTROL_URL", "http://elsewhere:9999/",
        )
        assert _base() == "http://elsewhere:9999"

    def test_default_is_localhost_8004(self, monkeypatch):
        """The default matches Kerux's advertised control-plane
        port. Change breaks the operator's zero-config workflow."""
        from agora.ui.kerux_control import _base
        monkeypatch.delenv("AGORA_KERUX_CONTROL_URL", raising=False)
        assert _base() == "http://127.0.0.1:8004"
