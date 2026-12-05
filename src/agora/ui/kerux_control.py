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

"""GUI-side client to the Kerux voice control plane (:8004).

R2 Track B — U-E. The GUI is a read-reflect-write controller: on load
it reads Kerux's current binding (``GET /debug/state``) and reflects
it into the sidebar selection; on a user-driven agent change it writes
via ``POST /bind {"agent": <id>}``. Kerux owns the binding (persists
it, restores on its own restart per U-C), so this module deliberately
holds no local persistence and never diverges from Kerux's view.

QNetworkAccessManager choice — the Qt-native async HTTP surface —
avoids the QtAsyncio ``create_connection`` incompatibility that
:mod:`agora.ui.voice_client` has to work around with a background
``SelectorEventLoop`` thread. A fire-and-forget POST and a single
GET is far too little to justify that machinery.

Best-effort: Kerux may not be running (headset voice off). Every
call catches + logs at DEBUG and never surfaces an error to the
user. The GUI's own agent selection is unaffected by Kerux being
down.
"""
from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable

from PySide6.QtCore import QObject, QUrl
from PySide6.QtNetwork import (
    QNetworkAccessManager,
    QNetworkReply,
    QNetworkRequest,
)

logger = logging.getLogger(__name__)

_DEFAULT_URL = "http://127.0.0.1:8004"
_URL_ENV = "AGORA_KERUX_CONTROL_URL"


def _base() -> str:
    """Return the Kerux control-plane base URL (env override → default).

    Read per-call so a test can monkeypatch ``AGORA_KERUX_CONTROL_URL``
    without rebuilding the client. ``rstrip('/')`` normalises trailing
    slashes so URL joins never produce ``…//bind``.
    """
    return (os.environ.get(_URL_ENV) or _DEFAULT_URL).rstrip("/")


class KeruxControlClient(QObject):
    """Thin QNAM-backed client for Kerux's ``/bind`` and
    ``/debug/state``. Owned by :class:`MainWindow`, parented as a
    ``QObject`` so Qt tears the NAM down with the window.

    Public surface:

      - :meth:`bind` — POST the current agent selection to Kerux.
        Fire-and-forget, never blocks the UI thread, never raises.
      - :meth:`fetch_binding` — GET Kerux's current binding.
        Callback fires exactly once, with the bound agent id
        (``str``) on success or ``None`` on any failure — the
        caller's ``_reflect_binding`` relies on the callback ALWAYS
        firing to clear its suppression flag.
    """

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._nam = QNetworkAccessManager(self)
        # Keep Python-side strong refs to in-flight replies. Without
        # this, the local ``reply`` variable in bind() / fetch_binding()
        # can be GC'd before Qt's ``finished`` signal fires; the C++
        # object survives (it's a child of the NAM) but the PySide6
        # wrapper is gone, and the lambda's captured reply reference
        # can segfault on emit. Cleared in the handlers.
        self._pending: set[QNetworkReply] = set()

    def bind(self, agent_id: str) -> None:
        """POST /bind {"agent": agent_id} — fire-and-forget.

        Fails silently on network error — Kerux may not be running
        (headset voice off). A dead ``:8004`` produces a DEBUG log
        line; the caller doesn't see anything.
        """
        req = QNetworkRequest(QUrl(f"{_base()}/bind"))
        req.setHeader(
            QNetworkRequest.KnownHeaders.ContentTypeHeader,
            "application/json",
        )
        body = json.dumps({"agent": agent_id}).encode()
        reply = self._nam.post(req, body)
        self._pending.add(reply)
        reply.finished.connect(lambda: self._bind_done(reply, agent_id))

    def _bind_done(self, reply: QNetworkReply, agent_id: str) -> None:
        if reply.error() != QNetworkReply.NetworkError.NoError:
            logger.debug(
                "kerux /bind %s failed (voice likely off): %s",
                agent_id, reply.errorString(),
            )
        self._pending.discard(reply)
        # ALWAYS deleteLater — QNAM replies are otherwise leaked to
        # Qt's owner tree and pile up over long sessions.
        reply.deleteLater()

    def fetch_binding(
        self, callback: Callable[[str | None], None],
    ) -> None:
        """GET /debug/state → callback(bound_agent | None).

        Callback is invoked EXACTLY ONCE, with:

          - ``str`` (the agent id) when Kerux is up and has a real
            binding on its snapshot,
          - ``None`` on ANY failure or when Kerux reports
            ``bound_agent: null`` (honestly-unbound per U-D).

        The caller uses the always-fires contract to clear its
        ``_suppress_bind`` flag in a ``finally`` — otherwise a
        Kerux-down load would leave the GUI silently ignoring
        subsequent user selections.
        """
        req = QNetworkRequest(QUrl(f"{_base()}/debug/state"))
        reply = self._nam.get(req)
        self._pending.add(reply)
        reply.finished.connect(
            lambda: self._binding_done(reply, callback),
        )

    def _binding_done(
        self,
        reply: QNetworkReply,
        callback: Callable[[str | None], None],
    ) -> None:
        agent: str | None = None
        try:
            if reply.error() == QNetworkReply.NetworkError.NoError:
                # QByteArray → bytes via ``.data()`` then decode. mypy
                # types ``QByteArray.data`` as a union that includes
                # ``memoryview`` so we coerce with ``bytes()``.
                raw = bytes(reply.readAll().data()).decode()
                data = json.loads(raw)
                a = data.get("bound_agent")
                # Coerce anything non-string-non-empty to None so
                # ``_reflect_binding`` never tries to select a
                # nonexistent sidebar row on a malformed payload.
                agent = a if isinstance(a, str) and a else None
            else:
                logger.debug(
                    "kerux /debug/state unreachable: %s",
                    reply.errorString(),
                )
        except Exception as exc:
            logger.debug("kerux binding parse failed: %s", exc)
        finally:
            self._pending.discard(reply)
            reply.deleteLater()
        # Callback is invoked OUTSIDE the try — a callback exception
        # would crash the GUI here, but that's the caller's contract
        # to keep clean; wrapping it would hide bugs.
        callback(agent)
