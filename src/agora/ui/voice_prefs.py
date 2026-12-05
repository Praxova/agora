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

"""Voice-mode preferences for the chat widget (Phase 7.6b-1).

Two persisted facts live here:

  - **Per-agent voice mode** (off / PTT / open-mic): the chat widget's
    mode toggle remembers its state per agent so reopening agent A's
    chat keeps its prior mic mode.
  - **Global "show voice tags" preference** (bool, default off): when
    on, ack/progress/summary content from the voice-event stream is
    rendered into the chat bubble in a muted-italic style. When off,
    that content is dropped at the sink boundary (current 7.3b
    behaviour). One toggle for the whole app — per-agent would
    conflate "show tags everywhere" (the real user intent) with agent
    identity. Locked Q6 from the 7.6 design discussion.

Backed by ``QSettings`` (the standard Qt preference store). No new
top-level config file; the OS-native location is fine for a per-user
desktop app.

This module is intentionally Qt-aware (it uses ``QSettings``) but does
NOT import any widget types. It can be imported safely from headless
test environments — ``QCoreApplication`` is enough.
"""

from __future__ import annotations

from enum import StrEnum

from PySide6.QtCore import QSettings

# QSettings application identity. Two-arg form keeps the on-disk
# location stable as the app evolves.
_QSETTINGS_ORG = "agora"
_QSETTINGS_APP = "gui"

# Settings keys. Per-agent mode is grouped under ``voice_mode/``; the
# global tag preference is a flat key.
_KEY_VOICE_MODE_PREFIX = "voice_mode"
_KEY_SHOW_VOICE_TAGS = "voice/show_voice_tags"


class VoiceMode(StrEnum):
    """The three states the chat widget's mic-mode toggle cycles
    through.

    :class:`StrEnum` so values round-trip through ``QSettings`` as
    plain strings without extra coercion (PySide6's QSettings handles
    string values cleanly across platforms).
    """

    OFF = "off"
    PTT = "ptt"
    OPEN_MIC = "open_mic"

    def next(self) -> VoiceMode:
        """Return the next state in the click-cycle.

        Order locked by the 7.6b-1 prompt: ``OFF → PTT → OPEN_MIC → OFF``.
        """
        order = (VoiceMode.OFF, VoiceMode.PTT, VoiceMode.OPEN_MIC)
        idx = order.index(self)
        return order[(idx + 1) % len(order)]


def _settings() -> QSettings:
    """A fresh ``QSettings`` handle. Cheap to construct; do not cache —
    a long-lived handle can miss writes from other processes."""
    return QSettings(_QSETTINGS_ORG, _QSETTINGS_APP)


def get_voice_mode(agent_id: str) -> VoiceMode:
    """Return the persisted voice mode for ``agent_id``, or
    :data:`VoiceMode.OFF` when no preference has been saved."""
    raw = _settings().value(
        f"{_KEY_VOICE_MODE_PREFIX}/{agent_id}", VoiceMode.OFF.value,
    )
    # QSettings may hand back a non-string on some platforms; coerce
    # defensively and fall back to OFF on any unrecognised value.
    try:
        return VoiceMode(str(raw))
    except ValueError:
        return VoiceMode.OFF


def set_voice_mode(agent_id: str, mode: VoiceMode) -> None:
    """Persist the voice mode for ``agent_id``."""
    s = _settings()
    s.setValue(f"{_KEY_VOICE_MODE_PREFIX}/{agent_id}", mode.value)
    s.sync()


def get_show_voice_tags() -> bool:
    """Return the global show-voice-tags preference. Default: ``False``."""
    raw = _settings().value(_KEY_SHOW_VOICE_TAGS, False)
    # QSettings stringifies bools on some platforms; handle both.
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        return raw.lower() in ("true", "1", "yes")
    return bool(raw)


def set_show_voice_tags(value: bool) -> None:
    """Persist the global show-voice-tags preference."""
    s = _settings()
    s.setValue(_KEY_SHOW_VOICE_TAGS, bool(value))
    s.sync()
