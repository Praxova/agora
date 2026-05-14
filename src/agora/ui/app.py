"""Agora Qt6 Application — entry point for the GUI client.

Bridges PySide6's event loop with Python asyncio via QtAsyncio,
allowing the UI to directly await the async backend (Orchestrator,
AgentRuntime, MessageBus, MCPManager).
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

import PySide6.QtAsyncio as QtAsyncio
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

    # -- Run with QtAsyncio -----------------------------------------------
    # This replaces app.exec() — it runs Qt's event loop as an asyncio
    # event loop, so all our async backend methods work with await.
    QtAsyncio.run(handle_sigint=True, quit_qapp=True)


if __name__ == "__main__":
    main()
