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

"""Voice control widgets for the chat interface.

Provides:
- RecordingIndicator: Pulsing circle with audio level display
- VoiceMixin-style helpers integrated into ChatWidget
"""

from __future__ import annotations

import logging

from PySide6.QtCore import Qt, QTimer, QPropertyAnimation, QEasingCurve, Property
from PySide6.QtGui import QColor, QPainter, QPen, QBrush, QFont
from PySide6.QtWidgets import QWidget, QHBoxLayout, QLabel, QSizePolicy

logger = logging.getLogger(__name__)


class RecordingIndicator(QWidget):
    """Pulsing recording indicator with audio level visualization.

    Shows a pulsing red dot and level bar while recording.
    Compact enough to sit in the input area.
    """

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setFixedHeight(36)
        self.setMinimumWidth(140)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)

        self._level: float = 0.0       # 0.0 – 1.0 audio level
        self._pulse: float = 1.0       # 0.6 – 1.0 pulse animation
        self._active = False

        # Pulse animation
        self._pulse_anim = QPropertyAnimation(self, b"pulse_value")
        self._pulse_anim.setDuration(800)
        self._pulse_anim.setStartValue(0.6)
        self._pulse_anim.setEndValue(1.0)
        self._pulse_anim.setEasingCurve(QEasingCurve.Type.InOutSine)
        self._pulse_anim.setLoopCount(-1)  # Loop forever

        # Repaint timer for level updates
        self._repaint_timer = QTimer(self)
        self._repaint_timer.setInterval(50)  # 20fps
        self._repaint_timer.timeout.connect(self.update)

        self.hide()

    # -- Qt property for animation -----------------------------------------

    def _get_pulse(self) -> float:
        return self._pulse

    def _set_pulse(self, val: float) -> None:
        self._pulse = val
        self.update()

    pulse_value = Property(float, _get_pulse, _set_pulse)

    # -- Public API --------------------------------------------------------

    def start(self) -> None:
        """Show and start the pulsing indicator."""
        self._active = True
        self._level = 0.0
        self.show()
        self._pulse_anim.start()
        self._repaint_timer.start()

    def stop(self) -> None:
        """Stop and hide the indicator."""
        self._active = False
        self._pulse_anim.stop()
        self._repaint_timer.stop()
        self.hide()

    def set_level(self, level: float) -> None:
        """Update the audio level (0.0 – 1.0)."""
        self._level = max(0.0, min(1.0, level))

    # -- Painting ----------------------------------------------------------

    def paintEvent(self, event) -> None:  # noqa: N802
        """Draw the recording indicator."""
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        w, h = self.width(), self.height()

        # Pulsing red dot
        dot_radius = int(6 * self._pulse)
        dot_x, dot_y = 14, h // 2
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QBrush(QColor(239, 68, 68)))  # red-500
        painter.drawEllipse(dot_x - dot_radius, dot_y - dot_radius,
                            dot_radius * 2, dot_radius * 2)

        # "Recording…" text
        painter.setPen(QPen(QColor(239, 68, 68)))
        painter.setFont(QFont("Sans", 9))
        painter.drawText(28, 0, 75, h, Qt.AlignmentFlag.AlignVCenter, "Recording…")

        # Level bar
        bar_x = 105
        bar_w = w - bar_x - 8
        bar_h = 8
        bar_y = (h - bar_h) // 2

        # Background
        painter.setBrush(QBrush(QColor(55, 65, 81)))  # gray-700
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawRoundedRect(bar_x, bar_y, bar_w, bar_h, 4, 4)

        # Level fill
        if self._level > 0.01:
            fill_w = int(bar_w * self._level)
            painter.setBrush(QBrush(QColor(239, 68, 68, 200)))
            painter.drawRoundedRect(bar_x, bar_y, fill_w, bar_h, 4, 4)

        painter.end()
