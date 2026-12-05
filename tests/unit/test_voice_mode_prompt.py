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

"""Tests for the Phase 7.2 VOICE_MODE_INSTRUCTIONS system-prompt block.

These tests pin three things:

1. Structural — the constant contains the three tag names, the three
   word-count limits (25 / 20 / 50), and the 60-word skip-tag exception.
2. Anti-priming — every voice_*-tag reference in the rules portion of
   the prompt is rendered inside markdown backticks (Phase 7 cleanup
   flag #7). The deliberately-bare worked example between HTML-comment
   markers is exempt.
3. Parser round-trip — the worked example, when fed through
   StreamingVoiceParser, emits the expected lifecycle events in the
   order documented in docs/phase7_voice_redesign.md §4.
"""

from __future__ import annotations

import re

import pytest

from agora.core.runtime import VOICE_MODE_INSTRUCTIONS
from agora.voice.streaming import StreamingVoiceParser, VoiceStreamEvent

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


_EXAMPLE_BLOCK_RE = re.compile(
    r"<!--\s*EXAMPLE_START\s*-->\s*(.*?)\s*<!--\s*EXAMPLE_END\s*-->",
    re.DOTALL,
)


def _extract_example() -> str:
    """Return the content between the EXAMPLE_START / EXAMPLE_END markers."""
    match = _EXAMPLE_BLOCK_RE.search(VOICE_MODE_INSTRUCTIONS)
    assert match is not None, (
        "VOICE_MODE_INSTRUCTIONS must contain a worked example "
        "delimited by HTML-comment markers"
    )
    return match.group(1)


def _prompt_without_example() -> str:
    """Return the prompt with the worked-example block stripped.

    The backtick anti-priming rule applies to the rules portion of
    the prompt, not to the bare-tag worked example (which deliberately
    demonstrates the exact format the agent should emit).
    """
    return _EXAMPLE_BLOCK_RE.sub("", VOICE_MODE_INSTRUCTIONS)


def _drive(text: str) -> list[VoiceStreamEvent]:
    parser = StreamingVoiceParser()
    return list(parser.feed(text)) + list(parser.finalize())


def _types(events: list[VoiceStreamEvent]) -> list[str]:
    return [ev.type for ev in events]


def _content_for(
    events: list[VoiceStreamEvent], event_type: str,
) -> str:
    return "".join(ev.content for ev in events if ev.type == event_type)


# ---------------------------------------------------------------------------
# Structural assertions
# ---------------------------------------------------------------------------


class TestStructure:
    def test_constant_is_importable_and_non_empty(self):
        assert isinstance(VOICE_MODE_INSTRUCTIONS, str)
        assert VOICE_MODE_INSTRUCTIONS.strip(), (
            "VOICE_MODE_INSTRUCTIONS must be non-empty"
        )

    def test_mentions_mandatory_in_some_form(self):
        # The header makes clear voice mode is mandatory.
        text = VOICE_MODE_INSTRUCTIONS.lower()
        assert "mandatory" in text

    @pytest.mark.parametrize(
        "tag_name",
        ["voice_ack", "voice_progress", "voice_summary"],
    )
    def test_contains_each_tag_name(self, tag_name):
        assert tag_name in VOICE_MODE_INSTRUCTIONS, (
            f"prompt body must mention the {tag_name!r} tag by name"
        )

    @pytest.mark.parametrize(
        "limit, label",
        [
            ("25", "voice_ack word limit"),
            ("20", "voice_progress word limit"),
            ("50", "voice_summary word limit"),
        ],
    )
    def test_states_each_word_limit_numerically(self, limit, label):
        # The numeric limit must appear as digits in the prompt so the
        # model can self-check rather than guessing at "brief".
        assert limit in VOICE_MODE_INSTRUCTIONS, (
            f"prompt body must state {label} as the digits {limit!r}"
        )

    def test_skip_tag_exception_mentions_60_word_threshold(self):
        # The voice_summary skip exception is keyed to "under 60 words".
        body_lower = VOICE_MODE_INSTRUCTIONS.lower()
        assert "60 words" in body_lower or "60-word" in body_lower or "under 60" in body_lower, (
            "prompt body must call out the 60-word skip-tag exception"
        )

    def test_mentions_screen_vs_speakers_split(self):
        # The "display vs voice" idea needs to land for the agent to
        # write the two tracks differently.
        body = VOICE_MODE_INSTRUCTIONS.lower()
        # Two of these three signals should appear. We use a soft check
        # rather than pinning specific phrases.
        signals = [
            "screen" in body,
            "speakers" in body or "spoken" in body,
            "display" in body,
        ]
        assert sum(signals) >= 2, (
            "prompt should explain the display vs voice split"
        )


# ---------------------------------------------------------------------------
# Backtick anti-priming (Phase 7 cleanup flag #7)
# ---------------------------------------------------------------------------


_BARE_TAG_RE = re.compile(
    r"(?<!`)<voice_(?:ack|progress|summary)>",
)


class TestBacktickRendering:
    def test_no_bare_tags_in_rules_portion(self):
        """Every <voice_*> reference outside the EXAMPLE block is
        wrapped in markdown backticks (cleanup flag #7). Bare tags
        inside the EXAMPLE block are allowed — that block is the
        deliberate demonstration of what the agent should emit."""
        rules_only = _prompt_without_example()
        offenders = _BARE_TAG_RE.findall(rules_only)
        assert not offenders, (
            f"prompt rules section contains bare <voice_*> tags "
            f"not preceded by a backtick (cleanup flag #7 violation): "
            f"{offenders}"
        )

    def test_each_inline_example_uses_backticks(self):
        """Spot-check that the three per-tag inline examples are
        backticked. The regex pattern matches a backtick followed by
        a <voice_*> tag — at least one such match must exist for
        every tag name (i.e., the per-tag example exists)."""
        rules_only = _prompt_without_example()
        for tag in ("voice_ack", "voice_progress", "voice_summary"):
            backticked = f"`<{tag}>"
            assert backticked in rules_only, (
                f"prompt body should include a backtick-wrapped "
                f"example for `{tag}`"
            )


# ---------------------------------------------------------------------------
# Embedded worked-example parser round-trip
# ---------------------------------------------------------------------------


class TestWorkedExampleRoundTrip:
    def test_example_block_present_and_non_empty(self):
        example = _extract_example()
        assert example.strip(), (
            "EXAMPLE_START / EXAMPLE_END block must enclose a "
            "non-empty example"
        )

    def test_example_emits_expected_lifecycle_sequence(self):
        """The worked example follows the design doc §4 shape:
        voice_ack at the start, display body in the middle, and
        voice_summary at the end. The parser should produce the
        lifecycle events in that exact order."""
        events = _drive(_extract_example())
        types = _types(events)

        # The three lifecycle anchors must each appear exactly once.
        for anchor in ("ack_open", "ack_close",
                       "summary_open", "summary_close"):
            assert types.count(anchor) == 1, (
                f"expected exactly one {anchor!r} in example events; "
                f"got {types.count(anchor)}"
            )

        # No progress lifecycle in the worked example (per the
        # docs/phase7_voice_redesign.md §4 shape "ack → body →
        # summary").
        assert "progress_open" not in types
        assert "progress_close" not in types

        # Ordering: ack_open < ack_close, then display_text(s) (the
        # visible body), then summary_open < summary_close.
        ack_open = types.index("ack_open")
        ack_close = types.index("ack_close")
        summary_open = types.index("summary_open")
        summary_close = types.index("summary_close")
        assert ack_open < ack_close < summary_open < summary_close, (
            f"lifecycle order broken: {types}"
        )

        # display_text events must appear BETWEEN ack_close and
        # summary_open (i.e., the visible body of the example).
        between = types[ack_close + 1 : summary_open]
        assert any(t == "display_text" for t in between), (
            "expected display_text events between ack_close and "
            "summary_open (the visible body of the worked example)"
        )

    def test_example_ack_content_under_25_words(self):
        """The example itself must comply with the voice_ack word
        limit, otherwise the prompt is teaching the wrong shape."""
        events = _drive(_extract_example())
        ack_text = _content_for(events, "ack_text").strip()
        word_count = len(ack_text.split())
        assert 0 < word_count <= 25, (
            f"example voice_ack content has {word_count} words; "
            f"limit is 25"
        )

    def test_example_summary_content_under_50_words(self):
        """Same idea for voice_summary."""
        events = _drive(_extract_example())
        summary_text = _content_for(events, "summary_text").strip()
        word_count = len(summary_text.split())
        assert 0 < word_count <= 50, (
            f"example voice_summary content has {word_count} words; "
            f"limit is 50"
        )
