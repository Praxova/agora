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

"""Tests for context compaction (core/compaction.py)."""

import pytest
from agora.core.compaction import (
    CLEARED_TOOL_RESULT,
    clear_tool_results,
    estimate_message_tokens,
    estimate_tokens,
    format_compact_summary,
    build_compact_user_message,
    should_auto_compact,
    strip_images_from_messages,
)


# ---------------------------------------------------------------------------
# Token estimation
# ---------------------------------------------------------------------------

class TestTokenEstimation:
    def test_estimate_tokens_basic(self):
        # ~3 chars per token
        assert estimate_tokens("hello world") > 0
        # 300 chars → ~100 tokens
        text = "a" * 300
        tokens = estimate_tokens(text)
        assert 90 <= tokens <= 110

    def test_estimate_tokens_empty(self):
        assert estimate_tokens("") >= 1  # Minimum 1

    def test_estimate_message_tokens_string_content(self):
        messages = [
            {"role": "user", "content": "Hello"},
            {"role": "assistant", "content": "Hi there!"},
        ]
        tokens = estimate_message_tokens(messages)
        assert tokens > 0
        assert tokens < 100  # Short messages

    def test_estimate_message_tokens_with_tool_blocks(self):
        messages = [
            {"role": "assistant", "content": [
                {"type": "text", "text": "Let me check that."},
                {"type": "tool_use", "id": "t1", "name": "read_file",
                 "input": {"path": "/foo/bar.py"}},
            ]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t1",
                 "content": "x" * 3000},
            ]},
        ]
        tokens = estimate_message_tokens(messages)
        assert tokens > 1000  # The tool result is large

    def test_estimate_message_tokens_with_image(self):
        messages = [
            {"role": "user", "content": [
                {"type": "image", "media_type": "image/png", "data": "base64..."},
            ]},
        ]
        tokens = estimate_message_tokens(messages)
        assert tokens >= 2000  # Images count as ~2000 tokens


# ---------------------------------------------------------------------------
# Tool result clearing
# ---------------------------------------------------------------------------

class TestClearToolResults:
    """Tests for Strategy 1: tool result clearing."""

    def _make_tool_round(self, tool_name="read_file", tool_id="t1",
                         result_text="x" * 3000):
        """Helper: build one assistant tool_use + user tool_result pair."""
        assistant = {"role": "assistant", "content": [
            {"type": "text", "text": "Let me check."},
            {"type": "tool_use", "id": tool_id, "name": tool_name,
             "input": {"path": "/foo"}},
        ]}
        user = {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": tool_id,
             "content": result_text},
        ]}
        return assistant, user

    def test_clears_old_rounds_preserves_recent(self):
        messages = [{"role": "user", "content": "Start"}]
        # Add 5 tool rounds
        for i in range(5):
            a, u = self._make_tool_round(tool_id=f"t{i}")
            messages.extend([a, u])
        messages.append({"role": "assistant", "content": "Done."})

        result = clear_tool_results(messages, keep_recent_rounds=2)
        assert result.messages_cleared > 0
        assert result.tokens_saved > 0

        # Recent rounds should still have full content
        # Last tool_result should NOT be cleared
        last_tool_result = None
        for msg in reversed(messages):
            if msg.get("role") == "user" and isinstance(msg.get("content"), list):
                for block in msg["content"]:
                    if isinstance(block, dict) and block.get("type") == "tool_result":
                        last_tool_result = block
                        break
                if last_tool_result:
                    break
        assert last_tool_result is not None
        assert last_tool_result["content"] != CLEARED_TOOL_RESULT

    def test_no_clearing_when_few_rounds(self):
        messages = [{"role": "user", "content": "Start"}]
        a, u = self._make_tool_round()
        messages.extend([a, u])

        result = clear_tool_results(messages, keep_recent_rounds=3)
        assert result.messages_cleared == 0
        assert result.tokens_saved == 0

    def test_skips_non_clearable_tools(self):
        messages = [{"role": "user", "content": "Start"}]
        # 5 rounds of send_bus_message (not clearable)
        for i in range(5):
            a, u = self._make_tool_round(
                tool_name="send_bus_message", tool_id=f"bus{i}",
            )
            messages.extend([a, u])

        result = clear_tool_results(messages, keep_recent_rounds=1)
        assert result.messages_cleared == 0

    def test_clears_only_clearable_tools(self):
        messages = [{"role": "user", "content": "Start"}]
        # Mix of clearable and non-clearable
        a1, u1 = self._make_tool_round(tool_name="read_file", tool_id="r1")
        a2, u2 = self._make_tool_round(tool_name="send_bus_message", tool_id="b1")
        a3, u3 = self._make_tool_round(tool_name="list_directory", tool_id="l1")
        a4, u4 = self._make_tool_round(tool_name="read_file", tool_id="r2")
        messages.extend([a1, u1, a2, u2, a3, u3, a4, u4])

        result = clear_tool_results(messages, keep_recent_rounds=1)
        # Should clear read_file(r1) and list_directory(l1) but not
        # send_bus_message(b1) or the recent read_file(r2)
        assert result.messages_cleared >= 2

    def test_skips_tiny_results(self):
        messages = [{"role": "user", "content": "Start"}]
        for i in range(5):
            a, u = self._make_tool_round(
                tool_id=f"t{i}", result_text="ok",  # tiny result
            )
            messages.extend([a, u])

        result = clear_tool_results(messages, keep_recent_rounds=1)
        # "ok" is smaller than the placeholder — not worth clearing
        assert result.messages_cleared == 0


# ---------------------------------------------------------------------------
# Summary formatting
# ---------------------------------------------------------------------------

class TestFormatCompactSummary:
    def test_strips_analysis_block(self):
        raw = (
            "<analysis>\nThinking about the conversation...\n</analysis>\n\n"
            "<summary>\n1. Primary Request:\n   Build a widget\n</summary>"
        )
        result = format_compact_summary(raw)
        assert "<analysis>" not in result
        assert "Thinking about" not in result
        assert "Primary Request" in result
        assert "Summary:" in result

    def test_handles_no_tags(self):
        raw = "Just plain text summary."
        result = format_compact_summary(raw)
        assert result == "Just plain text summary."

    def test_cleans_extra_whitespace(self):
        raw = "<analysis>x</analysis>\n\n\n\n<summary>\nContent\n</summary>"
        result = format_compact_summary(raw)
        assert "\n\n\n" not in result


class TestBuildCompactUserMessage:
    def test_basic_message(self):
        msg = build_compact_user_message("1. Primary: Build stuff")
        assert "compacted" in msg.lower() or "continued" in msg.lower()
        assert "Build stuff" in msg

    def test_suppress_followup(self):
        msg = build_compact_user_message("Summary here", suppress_followup=True)
        assert "without asking" in msg.lower()
        assert "resume" in msg.lower() or "pick up" in msg.lower()


# ---------------------------------------------------------------------------
# Strip images
# ---------------------------------------------------------------------------

class TestStripImages:
    def test_replaces_image_blocks(self):
        messages = [
            {"role": "user", "content": [
                {"type": "text", "text": "Look at this:"},
                {"type": "image", "media_type": "image/png", "data": "base64data"},
            ]},
        ]
        result = strip_images_from_messages(messages)
        blocks = result[0]["content"]
        assert blocks[0]["type"] == "text"
        assert blocks[1] == {"type": "text", "text": "[image]"}

    def test_replaces_document_blocks(self):
        messages = [
            {"role": "user", "content": [
                {"type": "document", "media_type": "application/pdf",
                 "data": "base64data"},
            ]},
        ]
        result = strip_images_from_messages(messages)
        assert result[0]["content"][0] == {"type": "text", "text": "[document]"}

    def test_passes_through_text_only(self):
        messages = [
            {"role": "user", "content": "Hello"},
            {"role": "assistant", "content": "Hi!"},
        ]
        result = strip_images_from_messages(messages)
        assert result == messages

    def test_handles_nested_images_in_tool_results(self):
        messages = [
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t1", "content": [
                    {"type": "text", "text": "Result text"},
                    {"type": "image", "media_type": "image/png", "data": "x"},
                ]},
            ]},
        ]
        result = strip_images_from_messages(messages)
        tool_content = result[0]["content"][0]["content"]
        assert tool_content[0]["type"] == "text"
        assert tool_content[1] == {"type": "text", "text": "[image]"}


# ---------------------------------------------------------------------------
# Auto-compact trigger
# ---------------------------------------------------------------------------

class TestAutoCompactTrigger:
    def test_no_compact_when_under_threshold(self):
        messages = [
            {"role": "user", "content": "Hello"},
            {"role": "assistant", "content": "Hi there!"},
        ]
        should, current, limit = should_auto_compact(
            messages, system_prompt_tokens=1000,
            context_window=200_000, threshold=0.85,
        )
        assert not should
        assert current < limit

    def test_compact_when_over_threshold(self):
        # Build a conversation large enough to exceed 85% of 1000 tokens
        messages = [
            {"role": "user", "content": "x" * 3000},
            {"role": "assistant", "content": "y" * 3000},
        ]
        should, current, limit = should_auto_compact(
            messages, system_prompt_tokens=500,
            context_window=1000,  # Tiny window for testing
            threshold=0.85,
        )
        assert should
        assert current >= limit

    def test_threshold_boundary(self):
        # At exactly the threshold
        should, current, limit = should_auto_compact(
            [], system_prompt_tokens=850,
            context_window=1000, threshold=0.85,
        )
        assert should  # 850 >= 850
