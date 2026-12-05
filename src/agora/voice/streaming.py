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

"""Streaming voice tag parser for Phase 7 voice mode.

Token-level state machine that consumes streamed agent output and emits
routed :class:`VoiceStreamEvent` instances. Three tags are recognised:

  - ``<voice_ack>...</voice_ack>``     — brief acknowledgement played
                                          before any tool work begins.
  - ``<voice_progress>...</voice_progress>`` — mid-flight progress
                                          narration between tool rounds.
  - ``<voice_summary>...</voice_summary>`` — final spoken summary.

Everything outside the three tags is ``display_text`` — rendered in the
chat bubble, never spoken. See ``docs/phase7_voice_redesign.md`` §4 / §6
for the routing rules; this module implements §6's state machine
faithfully.

The parser is pure: no async, no I/O, no LLM coupling. Phase 7.3 wires
it into ``AgentRuntime.send_message_streaming``; Phase 7.4 wires it into
the voice shim. Phase 7.1's only consumer outside tests is the
backward-compatible :func:`agora.voice.parse_voice_summary` wrapper.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass
from typing import Iterator, Literal  # noqa: UP035 — keep typing.Iterator per Phase 7.1 prompt

VoiceEventType = Literal[
    "display_text",
    "ack_open", "ack_text", "ack_close",
    "progress_open", "progress_text", "progress_close",
    "summary_open", "summary_text", "summary_close",
]


@dataclass(frozen=True)
class VoiceStreamEvent:
    """One routed event from the streaming parser.

    ``type`` is the routing channel; ``content`` is the text payload
    (empty string for ``*_open`` / ``*_close`` lifecycle events).
    """
    type: VoiceEventType
    content: str = ""


# -------- Tag spellings ----------------------------------------------------

# The exact opening-tag strings the parser recognises. The map value is
# the "channel" name (ack/progress/summary) used to look up event types
# and the matching close tag.
_OPEN_TAGS: dict[str, str] = {
    "<voice_ack>": "ack",
    "<voice_progress>": "progress",
    "<voice_summary>": "summary",
}

_CLOSE_TAGS: dict[str, str] = {
    "ack": "</voice_ack>",
    "progress": "</voice_progress>",
    "summary": "</voice_summary>",
}

# Event-type lookup per channel.
_OPEN_EVENT: dict[str, VoiceEventType] = {
    "ack": "ack_open",
    "progress": "progress_open",
    "summary": "summary_open",
}
_TEXT_EVENT: dict[str, VoiceEventType] = {
    "ack": "ack_text",
    "progress": "progress_text",
    "summary": "summary_text",
}
_CLOSE_EVENT: dict[str, VoiceEventType] = {
    "ack": "ack_close",
    "progress": "progress_close",
    "summary": "summary_close",
}

# Safety bound on the "potentially in a tag" buffer. The longest opening
# tag is ``<voice_progress>`` at 16 chars; the longest closing tag is
# ``</voice_progress>`` at 17 chars. 20 leaves a small margin so any
# buffer longer than this cannot become a tag and is flushed as text.
_MAX_TAG_BUFFER = 20


class _State(enum.Enum):
    """Internal parser state.

    Per the Phase 7.1 session prompt the enum is six values: one for
    OUTSIDE, one shared POTENTIAL_OPEN, three distinct IN_* states for
    the three voice tags, and one shared POTENTIAL_CLOSE. The IN_*
    split keeps the state machine's vocabulary aligned with the
    design doc's state table even though, internally, the close-tag
    matching still consults ``self._current_tag`` so a single
    POTENTIAL_CLOSE branch suffices.
    """
    OUTSIDE = "outside"
    POTENTIAL_OPEN = "potential_open"
    IN_ACK = "in_ack"
    IN_PROGRESS = "in_progress"
    IN_SUMMARY = "in_summary"
    POTENTIAL_CLOSE = "potential_close"


# Channel name ('ack' / 'progress' / 'summary') → its IN_* state.
_IN_STATE_FOR_CHANNEL: dict[str, _State] = {
    "ack": _State.IN_ACK,
    "progress": _State.IN_PROGRESS,
    "summary": _State.IN_SUMMARY,
}

# All three IN_* states as a frozenset for membership checks.
_IN_STATES: frozenset[_State] = frozenset({
    _State.IN_ACK, _State.IN_PROGRESS, _State.IN_SUMMARY,
})


# ---------------------------------------------------------------------------
# StreamingVoiceParser
# ---------------------------------------------------------------------------


class StreamingVoiceParser:
    """Token-level state machine for routing streamed agent output.

    Usage::

        parser = StreamingVoiceParser()
        for token in stream_of_tokens:
            for event in parser.feed(token):
                route(event)
        for event in parser.finalize():
            route(event)

    The parser tolerates arbitrary input chunking — a single feed call
    may contain partial tag syntax (``<voi``) which is buffered until
    a later feed call completes the tag (``ce_ack>R...``). It also
    tolerates malformed input: an unclosed tag is closed cleanly at
    :meth:`finalize`, and a false start (``<not_a_tag>``) is flushed
    as display text without losing characters.

    Inside a voice tag, an inner ``<`` that does not begin the matching
    close tag is treated as literal text (Phase 7 design §6: nested
    voice tags are not honoured — they are interpreted as content of
    the outer tag).
    """

    def __init__(self) -> None:
        self._state: _State = _State.OUTSIDE
        # Buffer for a potential opening tag (POTENTIAL_OPEN) or a
        # potential closing tag (POTENTIAL_CLOSE). Holds the prefix
        # of "<..." being assembled.
        self._tag_buf: str = ""
        # Channel of the tag we are currently inside (ack/progress/
        # summary). None when state != IN_*/POTENTIAL_CLOSE.
        self._current_tag: str | None = None
        # Word-boundary chunking buffer for text inside a voice tag.
        # Flushed on whitespace, on close, or on finalize.
        self._text_buf: str = ""

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def feed(self, token: str) -> Iterator[VoiceStreamEvent]:
        """Consume one token (string of length >= 0); yield events."""
        for ch in token:
            yield from self._consume_char(ch)

    def finalize(self) -> Iterator[VoiceStreamEvent]:
        """Signal end of stream. Flush any pending buffered state.

        Behaviour by state at end-of-stream:
          - OUTSIDE: nothing pending.
          - POTENTIAL_OPEN: ``<...`` never resolved → flush buffer as
            ``display_text``.
          - IN_ACK / IN_PROGRESS / IN_SUMMARY: tag never closed →
            flush text buffer as ``*_text`` and emit ``*_close``. The
            contract is "the user always hears something sensible"
            rather than "drop unclosed content".
          - POTENTIAL_CLOSE: ``<...`` inside a tag never resolved →
            treat the buffer as literal text inside the tag, then
            close cleanly (same as the IN_* path).
        """
        if self._state == _State.OUTSIDE:
            return

        if self._state == _State.POTENTIAL_OPEN:
            if self._tag_buf:
                yield VoiceStreamEvent("display_text", self._tag_buf)
            self._reset()
            return

        # IN_* and POTENTIAL_CLOSE both end by flushing the current
        # tag cleanly. POTENTIAL_CLOSE additionally treats the buffered
        # "<..." as literal text inside the tag.
        assert self._current_tag is not None
        tag = self._current_tag

        if self._state == _State.POTENTIAL_CLOSE:
            self._text_buf += self._tag_buf
            self._tag_buf = ""

        if self._text_buf:
            yield VoiceStreamEvent(_TEXT_EVENT[tag], self._text_buf)
            self._text_buf = ""
        yield VoiceStreamEvent(_CLOSE_EVENT[tag])
        self._reset()

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _reset(self) -> None:
        self._state = _State.OUTSIDE
        self._tag_buf = ""
        self._text_buf = ""
        self._current_tag = None

    def _consume_char(self, ch: str) -> Iterator[VoiceStreamEvent]:
        """Single-char dispatch on ``self._state``.

        State table:
          OUTSIDE        + '<'   → POTENTIAL_OPEN  (buffer "<")
          OUTSIDE        + other → emit display_text(ch)
          POTENTIAL_OPEN + char  → append to buf; check match / kill
          IN_*           + '<'   → POTENTIAL_CLOSE (buffer "<")
          IN_*           + other → append to text_buf; emit *_text on
                                    whitespace
          POTENTIAL_CLOSE+ char  → append to buf; check match / kill
        """
        state = self._state

        if state == _State.OUTSIDE:
            if ch == "<":
                self._state = _State.POTENTIAL_OPEN
                self._tag_buf = "<"
                return
            yield VoiceStreamEvent("display_text", ch)
            return

        if state == _State.POTENTIAL_OPEN:
            yield from self._consume_potential_open(ch)
            return

        if state in _IN_STATES:
            yield from self._consume_in_tag(ch)
            return

        # POTENTIAL_CLOSE
        yield from self._consume_potential_close(ch)

    def _consume_potential_open(
        self, ch: str,
    ) -> Iterator[VoiceStreamEvent]:
        self._tag_buf += ch

        # Exact match → open the tag.
        if self._tag_buf in _OPEN_TAGS:
            tag = _OPEN_TAGS[self._tag_buf]
            self._current_tag = tag
            self._state = _IN_STATE_FOR_CHANNEL[tag]
            self._tag_buf = ""
            yield VoiceStreamEvent(_OPEN_EVENT[tag])
            return

        # Still possibly becoming one of the open tags?
        if _any_open_tag_has_prefix(self._tag_buf):
            if len(self._tag_buf) <= _MAX_TAG_BUFFER:
                return
            # Buffer too long without resolution — give up.

        # Cannot become a tag — flush as display_text and return to
        # OUTSIDE. The current char is already inside _tag_buf so
        # nothing is dropped.
        yield VoiceStreamEvent("display_text", self._tag_buf)
        self._tag_buf = ""
        self._state = _State.OUTSIDE

    def _consume_in_tag(self, ch: str) -> Iterator[VoiceStreamEvent]:
        assert self._current_tag is not None
        if ch == "<":
            # Might be the matching close tag — buffer and wait.
            self._state = _State.POTENTIAL_CLOSE
            self._tag_buf = "<"
            return
        self._text_buf += ch
        if ch.isspace():
            yield VoiceStreamEvent(
                _TEXT_EVENT[self._current_tag], self._text_buf,
            )
            self._text_buf = ""

    def _consume_potential_close(
        self, ch: str,
    ) -> Iterator[VoiceStreamEvent]:
        assert self._current_tag is not None
        tag = self._current_tag
        self._tag_buf += ch
        expected_close = _CLOSE_TAGS[tag]

        if self._tag_buf == expected_close:
            # Flush remaining word, emit close, return to OUTSIDE.
            if self._text_buf:
                yield VoiceStreamEvent(
                    _TEXT_EVENT[tag], self._text_buf,
                )
                self._text_buf = ""
            yield VoiceStreamEvent(_CLOSE_EVENT[tag])
            self._reset()
            return

        # Still possibly becoming the close tag?
        if (
            expected_close.startswith(self._tag_buf)
            and len(self._tag_buf) <= _MAX_TAG_BUFFER
        ):
            return

        # Cannot become the close tag — treat the buffered "<..." as
        # literal text inside the current voice tag, then return to
        # the matching IN_* state. If the last char was whitespace we
        # still need to emit the chunk before continuing.
        self._text_buf += self._tag_buf
        self._tag_buf = ""
        self._state = _IN_STATE_FOR_CHANNEL[tag]
        if self._text_buf and self._text_buf[-1].isspace():
            yield VoiceStreamEvent(_TEXT_EVENT[tag], self._text_buf)
            self._text_buf = ""


def _any_open_tag_has_prefix(buf: str) -> bool:
    """True iff some recognised open tag starts with ``buf``."""
    for tag in _OPEN_TAGS:
        if tag.startswith(buf):
            return True
    return False
