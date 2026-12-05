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

"""VU meter widget — horizontal level bar driven by mic_level events.

Small custom widget that renders a 0.0–1.0 level as a coloured fill
bar. Pure ``QPaintEvent``; no QPalette / QPropertyAnimation.

The audio service emits ``mic_level`` at ~30 Hz when an OPEN_MIC
session is active. The chat widget wires the
:meth:`set_level` slot to the ``VoiceClient.mic_level`` signal.

Sizing locked by the 7.6b-2 prompt: 16–32 px tall, ~80–120 px wide.
This implementation picks 20 × 100 px — readable at a glance, doesn't
crowd the toolbar.
"""

from __future__ import annotations

from PySide6.QtCore import QRectF, Qt, Slot
from PySide6.QtGui import QBrush, QColor, QPainter, QPaintEvent, QPen
from PySide6.QtWidgets import QWidget

# Locked dimensions; see module docstring.
_WIDTH_PX = 100
_HEIGHT_PX = 20

# Visual styling.
_BORDER_COLOR = QColor("#6b7280")          # mid-grey border (slate-500, ~3:1 vs bg)
_BG_COLOR = QColor("#1f2937")              # near-black fill background
_LEVEL_COLOR_LOW = QColor("#10b981")       # green (matches OPEN_MIC button)
_LEVEL_COLOR_MID = QColor("#fbbf24")       # amber
_CLIP_COLOR = QColor("#ef4444")            # red — clip indicator above 0.9
_INACTIVE_COLOR = QColor("#374151")        # grey — shown when not active

# Baseline shown when active-but-quiet (level == 0). Phase 7.7c
# polish: signals "channel armed, no signal" without looking dead.
# Uses the OPEN_MIC green at lower brightness so the affordance is
# unambiguous and visually consistent with the mic button.
_BASELINE_COLOR = QColor("#059669")        # emerald-600 (~2.5:1 vs bg)
_BASELINE_HEIGHT_PX = 2

# Threshold at which the fill switches to the clip colour.
_CLIP_THRESHOLD = 0.9


class VuMeter(QWidget):
    """Horizontal level bar; updated via :meth:`set_level` slot.

    The :meth:`set_active` slot toggles between live colouring and a
    flat grey when the parent (chat widget) is not in OPEN_MIC mode.
    Calling :meth:`set_level` while inactive is a no-op — the level
    state stays at zero.
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFixedSize(_WIDTH_PX, _HEIGHT_PX)
        self.setToolTip("Microphone level (only active during open-mic)")

        self._level: float = 0.0
        self._active: bool = False

    # ------------------------------------------------------------------
    # Public slots
    # ------------------------------------------------------------------

    @Slot(float)
    def set_level(self, level: float) -> None:
        """Update the displayed level (0.0–1.0). Clamped at the bounds.
        Connects to the :class:`VoiceClient.mic_level` signal."""
        if not self._active:
            return
        # Coerce + reject non-finite levels (defensive against bad
        # floats from the wire — NaN/Inf would otherwise propagate
        # into Qt's paint math and produce undefined visuals).
        try:
            level_f = float(level)
        except (TypeError, ValueError):
            return
        import math
        if not math.isfinite(level_f):
            return
        clipped = max(0.0, min(1.0, level_f))
        if clipped == self._level:
            return
        self._level = clipped
        self.update()

    @Slot(bool)
    def set_active(self, active: bool) -> None:
        """Toggle live colouring. Called when the chat widget's mic
        mode enters / leaves OPEN_MIC."""
        if active == self._active:
            return
        self._active = active
        if not active:
            self._level = 0.0
        self.update()

    # ------------------------------------------------------------------
    # Read-only properties (tests)
    # ------------------------------------------------------------------

    @property
    def level(self) -> float:
        return self._level

    @property
    def active(self) -> bool:
        return self._active

    def fill_fraction(self) -> float:
        """Fraction of the bar width currently filled — exposed for
        tests so they can verify level→fill math without paint events."""
        if not self._active:
            return 0.0
        return self._level

    # ------------------------------------------------------------------
    # Paint
    # ------------------------------------------------------------------

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802 — Qt override
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)

        rect = QRectF(0, 0, self.width(), self.height())

        # Background frame.
        painter.setPen(QPen(_BORDER_COLOR, 1))
        painter.setBrush(QBrush(_BG_COLOR))
        painter.drawRect(rect.adjusted(0.5, 0.5, -0.5, -0.5))

        if not self._active:
            # Inactive state — flat grey wash, no level reading.
            inactive_rect = rect.adjusted(2, 2, -2, -2)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(_INACTIVE_COLOR))
            painter.drawRect(inactive_rect)
            return

        # Active fill.
        fill_width = (self.width() - 4) * self._level
        if fill_width > 0:
            fill_rect = QRectF(2, 2, fill_width, self.height() - 4)
            painter.setPen(Qt.PenStyle.NoPen)

            if self._level >= _CLIP_THRESHOLD:
                colour = _CLIP_COLOR
            elif self._level >= 0.6:
                colour = _LEVEL_COLOR_MID
            else:
                colour = _LEVEL_COLOR_LOW

            painter.setBrush(QBrush(colour))
            painter.drawRect(fill_rect)
        else:
            # Phase 7.7c polish — visible baseline so "live but quiet"
            # reads differently from "off." A horizontal emerald strip
            # spanning the bar at its vertical centre; the colour
            # matches the OPEN_MIC mic button so the operator gets a
            # consistent "channel armed" affordance even with no signal.
            baseline = QRectF(
                2, (self.height() - _BASELINE_HEIGHT_PX) / 2.0,
                self.width() - 4, _BASELINE_HEIGHT_PX,
            )
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(_BASELINE_COLOR))
            painter.drawRect(baseline)
