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

"""Unit tests for Phase 7.6b-1 — voice preferences + sink selection.

Coverage:

- :class:`VoiceMode` enum cycle order (locked OFF → PTT → OPEN_MIC).
- :class:`VoicePreferences` round-trips per-agent voice mode through
  ``QSettings``.
- Global "show voice tags" preference round-trips.
- :class:`RenderedVoiceSink` renders ack/progress/summary content into
  the bubble with the expected markers, while keeping ``display_text``
  identical to :class:`InertVoiceSink`.
- :class:`InertVoiceSink` does NOT render voice text into the bubble
  (regression guard for the 7.3b structural invariant).

Headless: uses ``QCoreApplication`` + a writable temp ``QSettings``
path so tests don't read/write the user's real GUI prefs.
"""

from __future__ import annotations

import sys

import pytest
from PySide6.QtCore import QCoreApplication, QSettings

from agora.ui.voice_prefs import (
    VoiceMode,
    get_show_voice_tags,
    get_voice_mode,
    set_show_voice_tags,
    set_voice_mode,
)
from agora.voice.consumer import InertVoiceSink, RenderedVoiceSink
from agora.voice.streaming import VoiceStreamEvent

# ---------------------------------------------------------------------------
# Headless QCoreApplication + writable settings location
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module", autouse=True)
def _qapp():
    """One QCoreApplication for the whole module — QSettings needs it."""
    app = QCoreApplication.instance() or QCoreApplication(sys.argv)
    yield app


@pytest.fixture(autouse=True)
def _isolated_settings(tmp_path, monkeypatch):
    """Redirect QSettings to a temp INI file so tests don't touch the
    real preferences. Each test gets a fresh empty settings store."""
    settings_path = tmp_path / "agora-test.ini"
    QSettings.setPath(
        QSettings.IniFormat,
        QSettings.UserScope,
        str(tmp_path),
    )
    # Force IniFormat for both the default constructor and the
    # voice_prefs module's _settings() helper.
    QSettings.setDefaultFormat(QSettings.IniFormat)
    yield settings_path
    # Reset between tests by zapping any persisted values.
    s = QSettings("agora", "gui")
    s.clear()
    s.sync()


# ===========================================================================
# VoiceMode enum
# ===========================================================================


class TestVoiceModeEnum:

    def test_cycle_off_to_ptt(self):
        assert VoiceMode.OFF.next() == VoiceMode.PTT

    def test_cycle_ptt_to_open_mic(self):
        assert VoiceMode.PTT.next() == VoiceMode.OPEN_MIC

    def test_cycle_open_mic_to_off(self):
        assert VoiceMode.OPEN_MIC.next() == VoiceMode.OFF

    def test_string_values_stable(self):
        # On-wire string values are what QSettings persists. If these
        # ever change, persisted prefs from older builds won't load.
        assert VoiceMode.OFF.value == "off"
        assert VoiceMode.PTT.value == "ptt"
        assert VoiceMode.OPEN_MIC.value == "open_mic"


# ===========================================================================
# Persistence — per-agent voice mode + global show-voice-tags
# ===========================================================================


class TestVoiceModePersistence:

    def test_default_is_off_when_unset(self):
        assert get_voice_mode("never-seen") == VoiceMode.OFF

    def test_round_trip_per_agent(self):
        set_voice_mode("agent-a", VoiceMode.PTT)
        set_voice_mode("agent-b", VoiceMode.OPEN_MIC)
        assert get_voice_mode("agent-a") == VoiceMode.PTT
        assert get_voice_mode("agent-b") == VoiceMode.OPEN_MIC
        # And an unrelated agent stays at default.
        assert get_voice_mode("agent-c") == VoiceMode.OFF

    def test_round_trip_survives_fresh_handle(self):
        # Mirrors "close the GUI, reopen": a fresh QSettings handle
        # must read the persisted value.
        set_voice_mode("agent-a", VoiceMode.OPEN_MIC)
        assert get_voice_mode("agent-a") == VoiceMode.OPEN_MIC

    def test_unknown_persisted_value_falls_back_to_off(self):
        # Simulate a stale / corrupted value in the store. Defensive
        # behaviour: don't crash, just fall back.
        s = QSettings("agora", "gui")
        s.setValue("voice_mode/agent-a", "magic-future-mode")
        s.sync()
        assert get_voice_mode("agent-a") == VoiceMode.OFF


class TestShowVoiceTagsPersistence:

    def test_default_is_false(self):
        assert get_show_voice_tags() is False

    def test_round_trip(self):
        set_show_voice_tags(True)
        assert get_show_voice_tags() is True
        set_show_voice_tags(False)
        assert get_show_voice_tags() is False


# ===========================================================================
# Voice sinks — InertVoiceSink (default) + RenderedVoiceSink (pref on)
# ===========================================================================


def _ev(t: str, c: str = "") -> VoiceStreamEvent:
    return VoiceStreamEvent(type=t, content=c)


class TestInertVoiceSink:
    """Regression guard: the 7.3b structural invariant is that voice
    content NEVER reaches the bubble through the inert sink. 7.6b-1
    must preserve this when the show-voice-tags preference is off."""

    def test_display_text_passes_through(self):
        sink = InertVoiceSink()
        assert sink.consume(_ev("display_text", "hello ")) == "hello "
        assert sink.consume(_ev("display_text", "world")) == "world"
        assert sink.display_text == "hello world"

    def test_ack_text_returns_none(self):
        sink = InertVoiceSink()
        assert sink.consume(_ev("ack_text", "Right,")) is None
        assert sink.ack_text == "Right,"

    def test_progress_text_returns_none(self):
        sink = InertVoiceSink()
        assert sink.consume(_ev("progress_text", "Loading")) is None
        assert sink.progress_text == "Loading"

    def test_summary_text_returns_none(self):
        sink = InertVoiceSink()
        assert sink.consume(_ev("summary_text", "Done.")) is None
        assert sink.summary_text == "Done."

    def test_lifecycle_events_return_none(self):
        sink = InertVoiceSink()
        for t in (
            "ack_open", "ack_close",
            "progress_open", "progress_close",
            "summary_open", "summary_close",
        ):
            assert sink.consume(_ev(t)) is None


class TestRenderedVoiceSink:
    """When show-voice-tags is on, voice channel text reaches the
    bubble — wrapped in markers so it reads as a separate visual span."""

    def test_display_text_passes_through_identically(self):
        sink = RenderedVoiceSink()
        assert sink.consume(_ev("display_text", "hello")) == "hello"

    def test_ack_open_emits_marker(self):
        sink = RenderedVoiceSink()
        result = sink.consume(_ev("ack_open"))
        assert result is not None
        assert result.endswith("*")
        assert result.startswith("\n")

    def test_ack_text_emits_content(self):
        sink = RenderedVoiceSink()
        # open marker, then content, then close marker.
        out = []
        for ev in (
            _ev("ack_open"),
            _ev("ack_text", "Right, "),
            _ev("ack_text", "checking."),
            _ev("ack_close"),
        ):
            r = sink.consume(ev)
            if r is not None:
                out.append(r)
        combined = "".join(out)
        assert "Right, checking." in combined
        assert combined.count("*") >= 2
        # Accumulator still populated for downstream/debug uses.
        assert sink.ack_text == "Right, checking."

    def test_progress_text_emits_content(self):
        sink = RenderedVoiceSink()
        sink.consume(_ev("progress_open"))
        result = sink.consume(_ev("progress_text", "Still working"))
        assert result == "Still working"
        sink.consume(_ev("progress_close"))
        assert sink.progress_text == "Still working"

    def test_summary_text_emits_content(self):
        sink = RenderedVoiceSink()
        sink.consume(_ev("summary_open"))
        result = sink.consume(_ev("summary_text", "All clear."))
        assert result == "All clear."
        sink.consume(_ev("summary_close"))
        assert sink.summary_text == "All clear."

    def test_close_marker_includes_trailing_newline(self):
        sink = RenderedVoiceSink()
        sink.consume(_ev("ack_open"))
        sink.consume(_ev("ack_text", "x"))
        close_result = sink.consume(_ev("ack_close"))
        assert close_result is not None
        assert close_result.endswith("\n")

    def test_full_ack_progress_summary_sequence(self):
        sink = RenderedVoiceSink()
        events = [
            _ev("ack_open"),
            _ev("ack_text", "Right, checking."),
            _ev("ack_close"),
            _ev("display_text", "Visible body. "),
            _ev("progress_open"),
            _ev("progress_text", "Almost done."),
            _ev("progress_close"),
            _ev("summary_open"),
            _ev("summary_text", "All healthy."),
            _ev("summary_close"),
        ]
        out = "".join(
            r for r in (sink.consume(ev) for ev in events) if r is not None
        )
        # All three channels' content reaches the bubble.
        assert "Right, checking." in out
        assert "Visible body." in out
        assert "Almost done." in out
        assert "All healthy." in out
