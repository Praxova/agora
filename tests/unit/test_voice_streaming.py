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

"""Tests for the Phase 7.1 streaming voice tag parser.

Behaviour pinned by docs/phase7_voice_redesign.md §4 / §6 plus the
docs/sessions/phase7_1_session_prompt.md acceptance list (≥ 15 distinct
cases). No backwards-compatibility concerns live here — those are in
test_voice.py, which exercises the Phase 5 ``parse_voice_summary``
wrapper that internally uses :class:`StreamingVoiceParser`.
"""

from __future__ import annotations

import pytest

from agora.voice.streaming import (
    StreamingVoiceParser,
    VoiceStreamEvent,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _run(text: str) -> list[VoiceStreamEvent]:
    """Feed ``text`` whole-string, finalise, return concatenated events."""
    parser = StreamingVoiceParser()
    return list(parser.feed(text)) + list(parser.finalize())


def _run_chunked(text: str, chunk_size: int) -> list[VoiceStreamEvent]:
    """Feed in fixed-size chunks (the last chunk may be shorter)."""
    parser = StreamingVoiceParser()
    out: list[VoiceStreamEvent] = []
    for i in range(0, len(text), chunk_size):
        out.extend(parser.feed(text[i:i + chunk_size]))
    out.extend(parser.finalize())
    return out


def _display(events: list[VoiceStreamEvent]) -> str:
    return "".join(ev.content for ev in events if ev.type == "display_text")


def _text_of(events: list[VoiceStreamEvent], channel: str) -> str:
    """Concatenate ``ack_text`` / ``progress_text`` / ``summary_text``
    payloads for the given channel."""
    target = f"{channel}_text"
    return "".join(ev.content for ev in events if ev.type == target)


def _types(events: list[VoiceStreamEvent]) -> list[str]:
    return [ev.type for ev in events]


# ---------------------------------------------------------------------------
# 1-3. Single complete tags
# ---------------------------------------------------------------------------


class TestSingleTag:
    def test_single_voice_ack(self):
        events = _run("<voice_ack>Right, checking now.</voice_ack>")
        assert "ack_open" in _types(events)
        assert "ack_close" in _types(events)
        assert _text_of(events, "ack") == "Right, checking now."
        assert _display(events) == ""

    def test_single_voice_progress(self):
        events = _run(
            "<voice_progress>Got the data, analysing now.</voice_progress>"
        )
        assert "progress_open" in _types(events)
        assert "progress_close" in _types(events)
        assert (
            _text_of(events, "progress") == "Got the data, analysing now."
        )
        assert _display(events) == ""

    def test_single_voice_summary(self):
        events = _run(
            "<voice_summary>All three pods are healthy.</voice_summary>"
        )
        assert "summary_open" in _types(events)
        assert "summary_close" in _types(events)
        assert (
            _text_of(events, "summary") == "All three pods are healthy."
        )
        assert _display(events) == ""


# ---------------------------------------------------------------------------
# 4. Composite — all three tags in sequence
# ---------------------------------------------------------------------------


class TestComposite:
    def test_ack_progress_summary_with_display(self):
        text = (
            "<voice_ack>Right, checking the deployment.</voice_ack>"
            "Pod statuses:\n- web-1: running\n- web-2: running\n"
            "<voice_progress>Got the pod data. Now checking logs.</voice_progress>"
            "Logs are clean. No errors in the last hour."
            "<voice_summary>Deployment healthy, no errors.</voice_summary>"
        )
        events = _run(text)
        types = _types(events)
        # Ordering: ack_open before progress_open before summary_open
        assert types.index("ack_open") < types.index("progress_open")
        assert types.index("progress_open") < types.index("summary_open")
        # Each tag's content survives concatenation
        assert _text_of(events, "ack") == "Right, checking the deployment."
        assert (
            _text_of(events, "progress")
            == "Got the pod data. Now checking logs."
        )
        assert _text_of(events, "summary") == "Deployment healthy, no errors."
        # Display content has both untagged spans
        display = _display(events)
        assert "Pod statuses:" in display
        assert "Logs are clean." in display


# ---------------------------------------------------------------------------
# 5. Multiple voice_progress tags
# ---------------------------------------------------------------------------


class TestMultipleProgress:
    def test_two_progress_emissions(self):
        text = (
            "<voice_ack>Looking now.</voice_ack>"
            "Got step one. "
            "<voice_progress>One done.</voice_progress>"
            "Got step two. "
            "<voice_progress>Two done.</voice_progress>"
            "<voice_summary>Done.</voice_summary>"
        )
        events = _run(text)
        types = _types(events)
        # Two complete progress lifecycles
        assert types.count("progress_open") == 2
        assert types.count("progress_close") == 2
        # Concatenated progress text contains both pieces
        progress_concat = _text_of(events, "progress")
        assert "One done." in progress_concat
        assert "Two done." in progress_concat


# ---------------------------------------------------------------------------
# 6. No tag — pure display
# ---------------------------------------------------------------------------


class TestNoTag:
    def test_pure_display_text(self):
        text = "Hello world. No tags here."
        events = _run(text)
        assert _display(events) == text
        # No tag lifecycle events at all
        assert not any(
            ev.type.endswith("_open") or ev.type.endswith("_close")
            for ev in events
        )


# ---------------------------------------------------------------------------
# 7-8. Mid-token tag boundary
# ---------------------------------------------------------------------------


class TestChunkInvariance:
    """Chunking the input must not change the parser output."""

    @pytest.mark.parametrize("chunk_size", [1, 2, 3, 5, 7, 13])
    def test_chunk_size_independence(self, chunk_size):
        text = (
            "<voice_ack>Ack content here.</voice_ack>"
            "Display segment. "
            "<voice_progress>Progress one.</voice_progress>"
            "More display. "
            "<voice_summary>Final summary text.</voice_summary>"
        )
        whole = _run(text)
        chunked = _run_chunked(text, chunk_size)
        # Concatenated content per channel must match
        assert _display(whole) == _display(chunked)
        assert _text_of(whole, "ack") == _text_of(chunked, "ack")
        assert _text_of(whole, "progress") == _text_of(chunked, "progress")
        assert _text_of(whole, "summary") == _text_of(chunked, "summary")
        # Lifecycle event counts must match
        for kind in (
            "ack_open", "ack_close",
            "progress_open", "progress_close",
            "summary_open", "summary_close",
        ):
            assert _types(whole).count(kind) == _types(chunked).count(kind), (
                f"{kind} count differs at chunk_size={chunk_size}"
            )


# ---------------------------------------------------------------------------
# 9. Malformed tag — no closing
# ---------------------------------------------------------------------------


class TestMalformedTag:
    def test_unclosed_summary_emits_synthetic_close(self):
        text = "<voice_summary>tail content without close"
        events = _run(text)
        # The parser still emits a clean lifecycle so downstream
        # consumers (e.g., the voice shim) play the tail.
        assert "summary_open" in _types(events)
        assert "summary_close" in _types(events)
        assert _text_of(events, "summary") == "tail content without close"

    def test_unclosed_ack_emits_synthetic_close(self):
        events = _run("<voice_ack>Just speaking")
        assert "ack_open" in _types(events)
        assert "ack_close" in _types(events)
        assert _text_of(events, "ack") == "Just speaking"


# ---------------------------------------------------------------------------
# 10. False start
# ---------------------------------------------------------------------------


class TestFalseStart:
    def test_not_a_tag_emits_as_display(self):
        events = _run("<not_a_tag>foo")
        assert _display(events) == "<not_a_tag>foo"
        # No voice lifecycle events
        assert all(ev.type == "display_text" for ev in events)

    def test_only_open_bracket_then_invalid_letter(self):
        events = _run("<x")
        assert _display(events) == "<x"

    def test_voice_xyz_is_not_a_real_tag(self):
        # <voice_> prefix is in the lookup keys; <voice_xyz> is not.
        events = _run("<voice_xyz>foo</voice_xyz>")
        assert _display(events) == "<voice_xyz>foo</voice_xyz>"


# ---------------------------------------------------------------------------
# 11. Literal '<' in content
# ---------------------------------------------------------------------------


class TestLiteralBracket:
    def test_lt_in_display_content(self):
        events = _run("x < y is true")
        assert _display(events) == "x < y is true"

    def test_lt_in_tag_content(self):
        events = _run("<voice_ack>x < y in math</voice_ack>")
        assert _text_of(events, "ack") == "x < y in math"

    def test_multiple_lt_in_display(self):
        events = _run("a<b<c<d")
        assert _display(events) == "a<b<c<d"


# ---------------------------------------------------------------------------
# 12. Empty input
# ---------------------------------------------------------------------------


class TestEmpty:
    def test_empty_string(self):
        events = _run("")
        assert events == []

    def test_only_whitespace(self):
        events = _run("   \n\t  ")
        assert _display(events) == "   \n\t  "
        assert all(ev.type == "display_text" for ev in events)


# ---------------------------------------------------------------------------
# 13. Word-boundary chunking inside a voice tag
# ---------------------------------------------------------------------------


class TestWordBoundaryChunking:
    def test_ack_text_breaks_on_whitespace(self):
        """Feed char-by-char and verify *_text events fire on
        whitespace boundaries with complete word payloads."""
        text = "<voice_ack>Right, let me check.</voice_ack>"
        events = _run_chunked(text, chunk_size=1)
        ack_text_payloads = [
            ev.content for ev in events if ev.type == "ack_text"
        ]
        # Every payload should end with whitespace OR be the final
        # flushed chunk (no trailing whitespace, flushed on close).
        for payload in ack_text_payloads[:-1]:
            assert payload[-1].isspace(), (
                f"non-final ack_text {payload!r} does not end at a "
                "word boundary"
            )
        # No payload should be empty.
        assert all(p for p in ack_text_payloads)
        # Concatenation reproduces the original tag content.
        assert "".join(ack_text_payloads) == "Right, let me check."

    def test_summary_text_word_boundaries(self):
        events = _run_chunked(
            "<voice_summary>Three pods running cleanly.</voice_summary>",
            chunk_size=1,
        )
        summary_payloads = [
            ev.content for ev in events if ev.type == "summary_text"
        ]
        for payload in summary_payloads[:-1]:
            assert payload[-1].isspace()
        assert (
            "".join(summary_payloads) == "Three pods running cleanly."
        )


# ---------------------------------------------------------------------------
# 14. Nested tag — treated as literal text inside outer tag
# ---------------------------------------------------------------------------


class TestNestedTag:
    """Phase 7 design: nested tags are NOT honoured. Anything between
    an opening voice tag and its matching close — including what looks
    like another voice tag — is the content of the outer tag.
    """

    def test_summary_inside_ack_is_literal(self):
        text = (
            "<voice_ack>foo"
            "<voice_summary>bar</voice_summary>"
            "baz</voice_ack>"
        )
        events = _run(text)
        # Exactly one ack lifecycle; no summary lifecycle.
        assert _types(events).count("ack_open") == 1
        assert _types(events).count("ack_close") == 1
        assert "summary_open" not in _types(events)
        assert "summary_close" not in _types(events)
        # Content of the ack tag includes the literal nested syntax.
        ack_content = _text_of(events, "ack")
        assert ack_content == "foo<voice_summary>bar</voice_summary>baz"

    def test_ack_inside_summary_is_literal(self):
        text = (
            "<voice_summary>final "
            "<voice_ack>nope</voice_ack>"
            " text</voice_summary>"
        )
        events = _run(text)
        assert "ack_open" not in _types(events)
        summary_content = _text_of(events, "summary")
        assert summary_content == "final <voice_ack>nope</voice_ack> text"


# ---------------------------------------------------------------------------
# 15. Multiple tag types interleaved with display content
# ---------------------------------------------------------------------------


class TestInterleaving:
    def test_lifecycle_ordering(self):
        text = (
            "<voice_ack>a</voice_ack>"
            "Some display between ack and progress. "
            "<voice_progress>p1</voice_progress>"
            "More display. "
            "<voice_progress>p2</voice_progress>"
            "Final display before summary. "
            "<voice_summary>done</voice_summary>"
        )
        events = _run(text)
        types = _types(events)
        # The lifecycle structure is what the consumer relies on.
        # Opens always come before their close.
        ack_open = types.index("ack_open")
        ack_close = types.index("ack_close")
        first_prog_open = types.index("progress_open")
        last_prog_close = (
            len(types) - 1 - list(reversed(types)).index("progress_close")
        )
        summary_open = types.index("summary_open")
        summary_close = types.index("summary_close")
        assert ack_open < ack_close < first_prog_open
        assert last_prog_close < summary_open < summary_close


# ---------------------------------------------------------------------------
# 16. Display before tag is preserved
# ---------------------------------------------------------------------------


class TestDisplayBeforeTag:
    def test_display_then_tag_then_display(self):
        text = "before <voice_ack>hi</voice_ack> after"
        events = _run(text)
        assert _text_of(events, "ack") == "hi"
        assert _display(events) == "before  after"

    def test_close_bracket_inside_tag_not_close_tag(self):
        # ">" inside tag content (not a tag close) is just literal.
        text = "<voice_ack>x > y</voice_ack>"
        events = _run(text)
        assert _text_of(events, "ack") == "x > y"


# ---------------------------------------------------------------------------
# 17. Open tag immediately followed by close tag
# ---------------------------------------------------------------------------


class TestEmptyTagContent:
    def test_empty_ack_tag(self):
        events = _run("<voice_ack></voice_ack>")
        assert "ack_open" in _types(events)
        assert "ack_close" in _types(events)
        assert _text_of(events, "ack") == ""
        assert _display(events) == ""

    def test_empty_summary_tag_then_display(self):
        events = _run("<voice_summary></voice_summary>tail")
        assert _text_of(events, "summary") == ""
        assert _display(events) == "tail"


# ---------------------------------------------------------------------------
# 18. The parse_voice_summary wrapper still composes from events
# ---------------------------------------------------------------------------


class TestWrapperIntegration:
    """Spot-check that the Phase 5 wrapper still composes correctly
    from the streaming parser's output. Detailed backward-compat
    coverage lives in test_voice.py."""

    def test_tag_present(self):
        from agora.voice import parse_voice_summary
        display, voice = parse_voice_summary(
            "Hello <voice_summary>quick summary</voice_summary> world"
        )
        assert voice == "quick summary"
        # Surrounding whitespace consumed by the regex's \s*; the
        # wrapper now reproduces that via rstrip+lstrip on the
        # display chunks.
        assert display == "Helloworld"

    def test_no_tag_short_response(self):
        from agora.voice import parse_voice_summary
        display, voice = parse_voice_summary("short text here")
        assert display == "short text here"
        assert voice == "short text here"

    def test_no_tag_long_response_fallback(self):
        from agora.voice import parse_voice_summary
        long_text = " ".join([f"word{i}." for i in range(100)])
        display, voice = parse_voice_summary(long_text)
        assert display == long_text
        # Fallback summary is non-empty and shorter than the full text.
        assert voice is not None
        assert len(voice) < len(long_text)

    def test_unclosed_tag_falls_through_to_fallback(self):
        """Phase 5 regex would not match an unclosed tag; the wrapper
        must still fall through to the short-response / fallback
        path rather than treat the synthetic finalize() close as a
        real close."""
        from agora.voice import parse_voice_summary
        text = "<voice_summary>unclosed tail"
        display, voice = parse_voice_summary(text)
        assert display == text
        # Two words → short-response → speak whole thing.
        # ("unclosed" + "tail" + the prefix "<voice_summary>" → 3 split tokens)
        # Verify by comparing to original regex behaviour (no match).
        assert voice == text
