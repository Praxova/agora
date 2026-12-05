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

"""Tests for the Phase 7.3b InertVoiceSink consumer.

These tests pin the two invariants the chat widget relies on:

1. Voice-channel content NEVER reaches the bubble (every ack/progress/
   summary event returns None from consume()).
2. display_text events route to the bubble in original order.

Plus accumulation correctness for each channel and a full end-to-end
round-trip via the frozen Phase 7.1 StreamingVoiceParser, simulating
what the chat widget sees when the runtime yields events from a real
agent response.
"""

from __future__ import annotations

import logging

import pytest

from agora.voice.consumer import InertVoiceSink
from agora.voice.streaming import StreamingVoiceParser, VoiceStreamEvent

# ---------------------------------------------------------------------------
# Direct-event tests
# ---------------------------------------------------------------------------


class TestDirectEventRouting:
    def test_display_text_returns_content(self):
        sink = InertVoiceSink()
        out = sink.consume(VoiceStreamEvent("display_text", "hello"))
        assert out == "hello"
        assert sink.display_text == "hello"

    @pytest.mark.parametrize(
        "event_type",
        [
            "ack_open", "ack_text", "ack_close",
            "progress_open", "progress_text", "progress_close",
            "summary_open", "summary_text", "summary_close",
        ],
    )
    def test_voice_events_return_none(self, event_type):
        """The load-bearing invariant: NO voice-channel content
        ever returns a non-None bubble-append fragment."""
        sink = InertVoiceSink()
        out = sink.consume(VoiceStreamEvent(event_type, "content"))
        assert out is None, (
            f"{event_type!r} returned {out!r} — voice content must "
            "not reach the bubble"
        )

    def test_ack_text_accumulates(self):
        sink = InertVoiceSink()
        sink.consume(VoiceStreamEvent("ack_text", "Right, "))
        sink.consume(VoiceStreamEvent("ack_text", "checking."))
        assert sink.ack_text == "Right, checking."

    def test_progress_text_accumulates(self):
        sink = InertVoiceSink()
        sink.consume(VoiceStreamEvent("progress_text", "Got data. "))
        sink.consume(VoiceStreamEvent("progress_text", "Now analysing."))
        assert sink.progress_text == "Got data. Now analysing."

    def test_summary_text_accumulates(self):
        sink = InertVoiceSink()
        sink.consume(VoiceStreamEvent("summary_text", "All "))
        sink.consume(VoiceStreamEvent("summary_text", "good."))
        assert sink.summary_text == "All good."

    def test_display_text_accumulates_in_order(self):
        sink = InertVoiceSink()
        sink.consume(VoiceStreamEvent("display_text", "Hello "))
        sink.consume(VoiceStreamEvent("display_text", "world."))
        assert sink.display_text == "Hello world."

    def test_lifecycle_events_log_but_dont_accumulate_content(self, caplog):
        sink = InertVoiceSink()
        with caplog.at_level(logging.DEBUG, logger="agora.voice.consumer"):
            sink.consume(VoiceStreamEvent("ack_open"))
            sink.consume(VoiceStreamEvent("ack_close"))
        # Sink stays empty across pure lifecycle events.
        assert sink.ack_text == ""
        # And the lifecycle was logged.
        messages = " ".join(r.getMessage() for r in caplog.records)
        assert "ack_open" in messages
        assert "ack_close" in messages


# ---------------------------------------------------------------------------
# End-to-end via the frozen Phase 7.1 parser
# ---------------------------------------------------------------------------


def _drive_parser(text: str) -> list[VoiceStreamEvent]:
    parser = StreamingVoiceParser()
    return list(parser.feed(text)) + list(parser.finalize())


class TestEndToEnd:
    def test_full_response_routes_correctly(self):
        """Simulate the chat widget driving a full assistant response
        through the parser → sink chain. Display content reaches the
        bubble; voice content stays in the sink."""
        response = (
            "<voice_ack>Right, checking now.</voice_ack> "
            "The deployment is healthy. Three pods running. "
            "<voice_summary>Deployment healthy.</voice_summary>"
        )
        sink = InertVoiceSink()
        bubble_appends: list[str] = []
        for event in _drive_parser(response):
            out = sink.consume(event)
            if out is not None:
                bubble_appends.append(out)

        # The bubble received the visible body and the inter-tag
        # whitespace.
        bubble = "".join(bubble_appends)
        assert "The deployment is healthy" in bubble
        assert "Three pods running" in bubble

        # Voice tag content NEVER appears in the bubble.
        assert "Right, checking now." not in bubble
        assert "Deployment healthy." not in bubble
        assert "<voice_" not in bubble

        # And the sink captured each channel separately.
        assert sink.ack_text.strip() == "Right, checking now."
        assert sink.summary_text.strip() == "Deployment healthy."
        assert sink.progress_text == ""

    def test_voice_content_never_leaks_into_bubble(self):
        """Adversarial check: a response with all three tags + a
        nested-looking inner tag (which the parser treats as literal
        text inside the outer tag per 7.1 design) must not leak any
        voice content into the bubble accumulator."""
        response = (
            "<voice_ack>ack content</voice_ack>"
            "visible body 1 "
            "<voice_progress>progress content</voice_progress>"
            " visible body 2 "
            "<voice_summary>summary content</voice_summary>"
        )
        sink = InertVoiceSink()
        for event in _drive_parser(response):
            sink.consume(event)

        assert "ack content" not in sink.display_text
        assert "progress content" not in sink.display_text
        assert "summary content" not in sink.display_text
        assert "visible body 1" in sink.display_text
        assert "visible body 2" in sink.display_text

    def test_ordering_preserved_across_interleaved_events(self):
        """The bubble accumulator should reflect the order events
        arrived — no buffering or reordering by the sink."""
        events = [
            VoiceStreamEvent("display_text", "before "),
            VoiceStreamEvent("ack_open"),
            VoiceStreamEvent("ack_text", "spoken "),
            VoiceStreamEvent("ack_text", "ack"),
            VoiceStreamEvent("ack_close"),
            VoiceStreamEvent("display_text", "middle "),
            VoiceStreamEvent("summary_open"),
            VoiceStreamEvent("summary_text", "spoken "),
            VoiceStreamEvent("summary_text", "summary"),
            VoiceStreamEvent("summary_close"),
            VoiceStreamEvent("display_text", "after"),
        ]
        sink = InertVoiceSink()
        for ev in events:
            sink.consume(ev)
        # Display text concatenates in original order.
        assert sink.display_text == "before middle after"
        # Voice channels accumulate independently.
        assert sink.ack_text == "spoken ack"
        assert sink.summary_text == "spoken summary"

    def test_non_voice_response_via_parser_only_yields_display(self):
        """A response with NO voice tags fed through parser+sink
        gives the bubble every character and leaves all voice
        channels empty."""
        sink = InertVoiceSink()
        for event in _drive_parser("plain text response, no tags."):
            sink.consume(event)
        assert sink.display_text == "plain text response, no tags."
        assert sink.ack_text == ""
        assert sink.progress_text == ""
        assert sink.summary_text == ""
