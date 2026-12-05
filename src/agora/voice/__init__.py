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

"""Agora voice integration — STT, TTS, audio I/O, and tag parsing.

The Phase 7 voice subsystem (see docs/phase7_voice_redesign.md) is
introducing a streaming tag parser. This module's public API keeps
the Phase 5 :func:`parse_voice_summary` signature intact so the GUI
auto-read path and any other non-streaming caller continues to work
without changes. Internally, the wrapper now delegates to
:class:`agora.voice.streaming.StreamingVoiceParser` and reconstructs
the Phase 5 ``(display, voice)`` tuple from the events it emits.
"""

from __future__ import annotations

import re

from agora.voice.streaming import (
    StreamingVoiceParser,
    VoiceStreamEvent,
)

__all__ = [
    "SHORT_RESPONSE_THRESHOLD",
    "parse_voice_summary",
    "StreamingVoiceParser",
    "VoiceStreamEvent",
]


# Threshold: responses under this word count are spoken directly
# (no <voice_summary> tag required).
SHORT_RESPONSE_THRESHOLD = 60

# Max words for the fallback summary extracted when no tag is present
# but the response is too long for the short-response path.
#
# Phase 7 cleanup note (docs/phase7_voice_redesign.md §13): the system
# prompt now says "under 50 words" for voice_summary, while this
# fallback stays at 40. The mismatch is deliberate — the fallback is
# more conservative because it is invoked when the agent did NOT
# comply with the prompt at all, so a tighter cap reduces the risk of
# reading something the operator did not curate.
_FALLBACK_MAX_WORDS = 40


def _extract_fallback_summary(text: str) -> str:
    """Extract first 1-2 sentences as a fallback spoken summary.

    Used when the agent doesn't produce a ``<voice_summary>`` tag but
    TTS is active. Better than silence — gives the user *something*
    to hear while they read the full response on screen.
    """
    sentences = re.split(r"(?<=[.!?])\s+", text.strip())

    fallback = sentences[0] if sentences else text[:200]
    if len(sentences) > 1:
        combined = f"{sentences[0]} {sentences[1]}"
        if len(combined.split()) <= _FALLBACK_MAX_WORDS:
            fallback = combined

    words = fallback.split()
    if len(words) > _FALLBACK_MAX_WORDS:
        fallback = " ".join(words[:_FALLBACK_MAX_WORDS]) + "…"

    return fallback


def parse_voice_summary(text: str) -> tuple[str, str | None]:
    """Extract voice summary from agent response.

    Phase 5 signature preserved verbatim. Returns:

        (display_text, voice_text)

    where:
      - ``display_text`` is the response with the ``<voice_summary>``
        tag stripped (including any surrounding whitespace, per the
        Phase 5 regex behaviour).
      - ``voice_text`` is the summary text to speak, or ``None`` when
        no spoken track should be produced.

    Priority order (unchanged from Phase 5):

      1. ``<voice_summary>`` tag present → use the tag contents.
      2. Response is short (< ``SHORT_RESPONSE_THRESHOLD`` words) →
         speak the whole thing.
      3. Long response with no tag → first 1-2 sentences (capped at
         ``_FALLBACK_MAX_WORDS``) as a fallback.

    Phase 7 internal change: the function now feeds ``text`` through
    :class:`StreamingVoiceParser` and reconstructs the same tuple from
    the emitted events. Output for any input is byte-identical to the
    Phase 5 regex-based implementation.
    """
    parser = StreamingVoiceParser()
    # Run feed() and finalize() separately so the wrapper can
    # distinguish a real close tag in the input from a synthetic close
    # the parser emits at finalize() for unclosed tags. The Phase 5
    # regex would not match an unclosed <voice_summary>; the wrapper
    # must match that behaviour for byte-identical output.
    feed_events = list(parser.feed(text))
    finalize_events = list(parser.finalize())
    summary_closed_naturally = any(
        ev.type == "summary_close" for ev in feed_events
    )

    if not summary_closed_naturally:
        word_count = len(text.split())
        if word_count <= SHORT_RESPONSE_THRESHOLD:
            return text, text
        return text, _extract_fallback_summary(text)

    events = feed_events + finalize_events

    # A closed voice_summary tag exists. Reconstruct the display and
    # summary strings from the event stream.
    #
    # Phase 5 regex semantics this branch must reproduce:
    #   - Voice payload = the FIRST <voice_summary>...</voice_summary>'s
    #     content (the regex is non-greedy and search() returns the
    #     first match).
    #   - Display = original text with EVERY <voice_summary> region
    #     stripped (the regex's sub() globally replaces).
    #   - Surrounding whitespace is consumed on both sides of each
    #     stripped region (the \s* anchors at both ends).
    #
    # Display assembly:
    #   - display_text events go to display.
    #   - ack and progress events round-trip back to display as their
    #     literal tag form — Phase 5's regex never stripped
    #     voice_ack/voice_progress, so byte-identical behaviour
    #     requires keeping them in the display string.
    #   - For each summary_open: rstrip the already-collected display
    #     (mirrors leading \s*).
    #   - For each summary_close: lstrip the next display chunk
    #     (mirrors trailing \s*).
    display_parts: list[str] = []
    summary_parts: list[str] = []
    in_summary = False
    summary_captured = False
    lstrip_next_display = False

    for ev in events:
        if ev.type == "display_text":
            content = ev.content
            if lstrip_next_display:
                content = content.lstrip()
                if content:
                    lstrip_next_display = False
            display_parts.append(content)

        elif ev.type == "ack_open":
            display_parts.append("<voice_ack>")
        elif ev.type == "ack_text":
            display_parts.append(ev.content)
        elif ev.type == "ack_close":
            display_parts.append("</voice_ack>")

        elif ev.type == "progress_open":
            display_parts.append("<voice_progress>")
        elif ev.type == "progress_text":
            display_parts.append(ev.content)
        elif ev.type == "progress_close":
            display_parts.append("</voice_progress>")

        elif ev.type == "summary_open":
            # rstrip everything assembled before this point — the
            # regex's leading \s* eats the trailing whitespace of
            # the pre-tag region for EVERY summary tag stripped.
            while display_parts:
                stripped = display_parts[-1].rstrip()
                if stripped:
                    display_parts[-1] = stripped
                    break
                display_parts.pop()
            in_summary = True
        elif ev.type == "summary_text":
            # Only capture the FIRST summary tag's content as the
            # voice payload — matches re.search() returning the
            # first match. Subsequent summary tags still strip from
            # display but don't contribute to voice.
            if in_summary and not summary_captured:
                summary_parts.append(ev.content)
        elif ev.type == "summary_close":
            in_summary = False
            lstrip_next_display = True
            if summary_parts:
                summary_captured = True

    display = "".join(display_parts).strip()
    summary = "".join(summary_parts).strip()
    return display, (summary if summary else None)
