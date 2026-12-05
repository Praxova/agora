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

"""Inert voice-event consumer for Phase 7.3b.

The chat widget consumes the runtime's ``send_message_streaming``
output in two modes (see ``AgentRuntime.send_message_streaming``'s
overload contract):

  - ``voice_mode=False``: yields ``str`` — the widget's existing
    bubble-append path handles it unchanged. This file is NOT
    involved in that path.
  - ``voice_mode=True``: yields :class:`VoiceStreamEvent`. This file
    routes those events: ``display_text`` content goes back to the
    chat bubble; ack / progress / summary lifecycle + text events go
    to the inert sink (logged at DEBUG, accumulated per channel).

"Inert" is a Phase 7.3b scope boundary: no audio, no TTS, no
WebSocket. The sink exists so 7.3b can prove event routing is
correct without coupling to anything that doesn't exist yet.
Phase 7.4 (voice shim) and 7.6 (audio service) plug the real audio
routing into the same dispatch seam — likely by replacing
``InertVoiceSink`` with a sink subclass that pipes channel text to
TTS, or by holding the inert sink alongside a real one.

This module is intentionally pure: no Qt coupling, no async, no
I/O beyond logging. It is exercised by ``test_voice_consumer.py``
in headless unit-test mode and consumed by the chat widget's
streaming loop in the live GUI.
"""

from __future__ import annotations

import logging

from agora.voice.streaming import VoiceStreamEvent

logger = logging.getLogger(__name__)


class InertVoiceSink:
    """Routes one ``VoiceStreamEvent`` at a time and accumulates per-
    channel text. Returns the bubble-append fragment (or ``None``
    when the event is voice-bound and must not reach the bubble).

    Usage::

        sink = InertVoiceSink()
        async for event in runtime.send_message_streaming(
            "hi", voice_mode=True,
        ):
            bubble_text = sink.consume(event)
            if bubble_text is not None:
                bubble.append_text(bubble_text)
        # After iteration:
        sink.ack_text       # accumulated voice_ack content
        sink.progress_text  # accumulated voice_progress content
        sink.summary_text   # accumulated voice_summary content
        sink.display_text   # full body that went to the bubble

    The two key invariants the chat widget relies on:

      1. Voice-channel content NEVER reaches the bubble. Every
         ``ack_*`` / ``progress_*`` / ``summary_*`` event returns
         ``None`` from :meth:`consume`. Only ``display_text`` events
         return non-None content.
      2. Event ordering is preserved. The sink does not buffer or
         reorder; it processes each event synchronously and is
         purely accumulative.
    """

    def __init__(self) -> None:
        self.display_text: str = ""
        self.ack_text: str = ""
        self.progress_text: str = ""
        self.summary_text: str = ""

    def consume(self, event: VoiceStreamEvent) -> str | None:
        """Process one event; return text-to-append-to-bubble or None.

        ``display_text`` events return their content (to be appended
        to the chat bubble incrementally, mirroring the str-yielding
        path). All other event types return ``None`` and route to
        the inert sink (logged + accumulated).
        """
        et = event.type

        if et == "display_text":
            self.display_text += event.content
            return event.content

        # ack / progress / summary channels — inert sink.
        if et == "ack_text":
            self.ack_text += event.content
            logger.debug(
                "voice ack_text (+%d chars; cumulative %d)",
                len(event.content), len(self.ack_text),
            )
        elif et == "progress_text":
            self.progress_text += event.content
            logger.debug(
                "voice progress_text (+%d chars; cumulative %d)",
                len(event.content), len(self.progress_text),
            )
        elif et == "summary_text":
            self.summary_text += event.content
            logger.debug(
                "voice summary_text (+%d chars; cumulative %d)",
                len(event.content), len(self.summary_text),
            )
        else:
            # *_open / *_close lifecycle events. Log only — no content.
            logger.debug("voice lifecycle event: %s", et)

        return None


# ---------------------------------------------------------------------------
# Phase 7.6b-1 — RenderedVoiceSink
# ---------------------------------------------------------------------------


# Inline markers wrapping voice-channel text in the bubble. The chat
# widget renders bubble contents as plain text; using markdown-style
# asterisks gives a visual cue ("muted italic") without needing rich
# text rendering. If/when the bubble grows real rich-text support, swap
# these for HTML spans — the marker is contained here so the chat
# widget itself doesn't need to change.
_VOICE_OPEN_MARKER = "*"
_VOICE_CLOSE_MARKER = "*"


class RenderedVoiceSink(InertVoiceSink):
    """Voice-channel text is rendered into the bubble (in addition to
    the inert sink's logging + accumulation).

    Used by the chat widget when the global "show voice tags" GUI
    preference is on (Q6 from the 7.6 design discussion). When off,
    the widget uses :class:`InertVoiceSink` directly — voice content
    is dropped at the bubble boundary as in 7.3b.

    Returns bubble-append fragments for:

      - ``display_text`` events (identical to :class:`InertVoiceSink`)
      - ``ack_text`` / ``progress_text`` / ``summary_text`` events,
        wrapped in :data:`_VOICE_OPEN_MARKER` / :data:`_VOICE_CLOSE_MARKER`
        on the channel's open / close lifecycle events so the wrapped
        text forms a single visually-distinct span per channel.

    The wrap is opened on ``*_open`` and closed on ``*_close`` so the
    bubble sees ``*ack text...*`` even when ack content arrives across
    multiple ``ack_text`` events.
    """

    def consume(self, event: VoiceStreamEvent) -> str | None:
        et = event.type

        # Display content passes through.
        if et == "display_text":
            self.display_text += event.content
            return event.content

        # Channel open / close → emit the wrapping markers + newline so
        # voice content reads as a separate visual line in the bubble.
        if et in ("ack_open", "progress_open", "summary_open"):
            logger.debug("voice lifecycle event: %s", et)
            return "\n" + _VOICE_OPEN_MARKER

        if et in ("ack_close", "progress_close", "summary_close"):
            logger.debug("voice lifecycle event: %s", et)
            return _VOICE_CLOSE_MARKER + "\n"

        # Channel text events: forward to the bubble AND accumulate
        # in the inert accumulators (same fields as the parent class).
        if et == "ack_text":
            self.ack_text += event.content
            return event.content
        if et == "progress_text":
            self.progress_text += event.content
            return event.content
        if et == "summary_text":
            self.summary_text += event.content
            return event.content

        logger.debug("voice lifecycle event: %s", et)
        return None
