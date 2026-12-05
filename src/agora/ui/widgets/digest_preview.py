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

"""Digest preview (Phase 6, Prompt 5).

Small read-only panel surfacing the last 24 hours of digest-urgency
notifications. The operator uses this to double-check what the next
scheduled digest email will contain without waiting for the fire.
Pairs with the DigestAdapter which actually delivers the digest on
the scheduled cadence — this widget is preview only, never sends.

Visible only when ``ENABLE_NOTIFICATIONS=True`` (otherwise
``notification_manager`` is None and the toolbar toggle short-
circuits on a status-bar hint, matching the EscalationPanel pattern).
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from agora.core.notifications import (
    NotificationRequest,
    NotificationType,
)

if TYPE_CHECKING:
    from agora.core.notifications import NotificationManager

logger = logging.getLogger(__name__)


_PREVIEW_LOOKBACK = timedelta(hours=24)
_PREVIEW_LIMIT = 20


class DigestPreviewPanel(QWidget):
    """Read-only list of digest-urgency notifications in the last 24h."""

    def __init__(
        self,
        manager: "NotificationManager",
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self._manager = manager
        self._rows: list[NotificationRequest] = []
        self._build_ui()
        QTimer.singleShot(
            100, lambda: asyncio.ensure_future(self._refresh()),
        )

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)

        header = QHBoxLayout()
        header.addWidget(QLabel(
            "<b>Next digest preview</b> "
            "<span style='color: palette(mid);'>— last 24h, digest urgency</span>"
        ))
        header.addStretch(1)
        self._refresh_btn = QPushButton("Refresh")
        self._refresh_btn.clicked.connect(
            lambda: asyncio.ensure_future(self._refresh())
        )
        header.addWidget(self._refresh_btn)
        layout.addLayout(header)

        layout.addWidget(QLabel(
            "<i>Pending digest rows — the DigestAdapter sweeps these "
            "into the next scheduled email (see "
            "config/notifications.yaml:digest_schedule).</i>"
        ))

        self._list = QListWidget()
        self._list.setSelectionMode(
            QAbstractItemView.SelectionMode.NoSelection,
        )
        layout.addWidget(self._list, stretch=1)

    async def _refresh(self) -> None:
        try:
            rows = await self._manager.list_pending(
                type=NotificationType.DIGEST, limit=500,
            )
        except Exception:
            logger.exception("DigestPreviewPanel: refresh failed")
            return

        # Filter in Python to the 24h lookback and clamp to _PREVIEW_LIMIT
        # per the prompt's "last 24 hours, clamped to ~20 items" rule.
        cutoff = datetime.now(UTC) - _PREVIEW_LOOKBACK
        recent = [r for r in rows if r.created_at >= cutoff]
        self._rows = recent[:_PREVIEW_LIMIT]
        self._populate()

    def _populate(self) -> None:
        self._list.clear()
        if not self._rows:
            item = QListWidgetItem(
                "(nothing queued in the last 24h)"
            )
            item.setFlags(Qt.ItemFlag.ItemIsEnabled)
            item.setForeground(Qt.GlobalColor.gray)
            self._list.addItem(item)
            return
        for r in self._rows:
            created = r.created_at.strftime("%Y-%m-%d %H:%M")
            meta = r.metadata or {}
            source_type = meta.get("source_type") or ""
            source_instance = meta.get("source_instance") or ""
            if source_type and source_instance:
                src = f"{source_type}:{source_instance}"
            elif source_type:
                src = source_type
            else:
                src = (r.source or "")[:24]
            text = f"{created} · {src} · {r.message}"
            item = QListWidgetItem(text)
            item.setToolTip(r.message)
            self._list.addItem(item)
