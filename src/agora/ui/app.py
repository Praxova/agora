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

"""Agora Qt6 Application — entry point for the GUI client.

Bridges PySide6's event loop with Python asyncio via QtAsyncio,
allowing the UI to directly await the async backend (Orchestrator,
AgentRuntime, MessageBus, MCPManager).
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

import PySide6.QtAsyncio as QtAsyncio

# NOTE: QtWebEngine must be imported and AA_ShareOpenGLContexts must be set
# BEFORE the QApplication is constructed (see main()). The PM dashboard's
# QWebEngineView is the only web view in the app; without early init it hard-
# crashes (segfault) the process the first time the PM tab is opened.
#
# On many Linux setups the Chromium sandbox QtWebEngine uses also fails at
# startup, segfaulting on first web-view creation. Disabling the sandbox is the
# standard remedy. setdefault() means an explicit operator-set value still wins.
os.environ.setdefault("QTWEBENGINE_DISABLE_SANDBOX", "1")

# Force QtWebEngine to software rendering. This box shares its GPU with the
# local AI stack (Vulkan llama-server, Unmute STT/TTS) which routinely holds
# most of the VRAM; Chromium's compositor then can't allocate its shared
# images and fails hard — "Skia OOM / CreateSharedImage: could not create
# backing / context marked as lost" — after which the GPU context never
# recovers and the web views (PM Gantt, mind map) render blank with a steady
# error stream. The views are static diagrams, so software rendering is
# plenty and removes the VRAM contention entirely. setdefault() lets an
# operator with headroom re-enable GPU (e.g. QTWEBENGINE_CHROMIUM_FLAGS="").
os.environ.setdefault("QTWEBENGINE_CHROMIUM_FLAGS", "--disable-gpu")

import PySide6.QtWebEngineWidgets  # noqa: F401 — import-for-init, must precede QApplication
from PySide6.QtCore import Qt
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication

from agora.core.bus import MessageBus
from agora.core.config import paths
from agora.core.database import Database
from agora.core.orchestrator import Orchestrator
from agora.core.project_manager import ProjectManager
from agora.core.registry import AgentRegistry
from agora.core.workspace import WorkspaceManager
from agora.ui.main_window import MainWindow

logger = logging.getLogger(__name__)


def main() -> None:
    """Launch the Agora GUI application."""
    # -- Logging ----------------------------------------------------------
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    # -- Qt Application ---------------------------------------------------
    # QtWebEngine (PM dashboard's QWebEngineView) requires a shared OpenGL
    # context set before QApplication exists, or it segfaults on first use.
    QApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts)
    app = QApplication(sys.argv)
    app.setApplicationName("Agora")
    app.setApplicationDisplayName("Agora")
    app.setOrganizationName("Praxova")
    app.setOrganizationDomain("praxova.com")

    # -- Application icon -------------------------------------------------
    _icon_path = Path(__file__).parent / "assets" / "agora-icon.png"
    if _icon_path.exists():
        _icon = QIcon(str(_icon_path))
        if not _icon.isNull():
            app.setWindowIcon(_icon)
            logger.info("Application icon loaded from %s", _icon_path)
        else:
            logger.warning("Icon file found but QIcon failed to load: %s", _icon_path)
    else:
        logger.warning("Icon file not found: %s", _icon_path)
    app.setDesktopFileName("agora")

    # -- Backend bootstrap (sync portion) ---------------------------------
    # Create backend objects.  Actual async init (db connect, agent load)
    # happens inside MainWindow._initialize() via QtAsyncio.
    db = Database(paths.database_url)
    registry = AgentRegistry(db)
    bus = MessageBus(db)
    workspace = WorkspaceManager(db)
    project_mgr = ProjectManager(registry)
    orchestrator = Orchestrator(
        db=db, registry=registry, bus=bus, sync_mode=True, workspace=workspace,
    )

    # -- Main window ------------------------------------------------------
    window = MainWindow(
        orchestrator=orchestrator,
        registry=registry,
        bus=bus,
        db=db,
        workspace=workspace,
        project_manager=project_mgr,
    )
    window.show()

    # -- UI Context MCP + REST server (opt-in via AGORA_ENABLE_UI_MCP) ----
    # Started AFTER MainWindow construction so widgets have registered
    # any providers they own before the first request lands. The Qt
    # bridge is attached to the main window so it's cleaned up with
    # the GUI on shutdown. Silent no-op when the flag is off.
    from agora.ui_context.server import start_ui_context_server
    try:
        start_ui_context_server(parent=window)
    except Exception:
        logger.exception("agora-ui context server failed to start")

    # -- Run with QtAsyncio -----------------------------------------------
    # This replaces app.exec() — it runs Qt's event loop as an asyncio
    # event loop, so all our async backend methods work with await.
    QtAsyncio.run(handle_sigint=True, quit_qapp=True)


if __name__ == "__main__":
    main()
