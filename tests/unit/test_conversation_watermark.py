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

"""Tests for F3 — open-mic live reply display via conversation watermark.

Two surfaces under test:

1. The two new ``Database`` methods (``get_latest_conversation_id``,
   ``get_conversation_since``) that the GUI's poll loop calls — these
   need a live Postgres connection from the conftest ``db`` fixture.
2. The pure ``_compute_display_text`` helper that decides what to
   render for one conversation row — no DB, no Qt, exercised
   directly via the row-dict shape the DB methods return.

The widget-side glue (QTimer wiring, ``_send_message`` watermark
bump, runtime ``load_history`` re-sync) is verified at the smoke
level by the integration acceptance criteria in the F3 prompt
(manual operator verification on a live stack); covering it here
would require Qt-driven tests that the project deliberately avoids.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from agora.ui.widgets.chat_widget import (
    _compute_display_text,
    _extract_first_aux_voice_payload,
    _strip_aux_voice_tags,
)


# ---------------------------------------------------------------------------
# DB methods — async, requires the conftest ``db`` fixture
# ---------------------------------------------------------------------------


async def _insert_turn(db, agent_id: str, role: str, content: str) -> None:
    """Insert one conversation row; mirrors ``AgentRuntime.save_turn``
    minus the attachment-metadata path (not exercised here)."""
    await db.execute(
        """INSERT INTO conversations
           (agent_id, role, content, metadata, timestamp)
           VALUES ($1, $2, $3, $4, $5)""",
        agent_id, role, content, "{}", datetime.now(UTC),
    )


class TestGetLatestConversationId:

    @pytest.mark.asyncio
    async def test_returns_none_when_agent_has_no_history(self, db):
        """Fresh agent → ``None`` so the widget's watermark stays
        ``None`` and a subsequent fetch with that watermark returns
        the whole history."""
        assert await db.get_latest_conversation_id("fresh-agent") is None

    @pytest.mark.asyncio
    async def test_returns_max_id_per_agent(self, db):
        """MAX(id) is scoped per-agent so a chatty neighbour doesn't
        skew the watermark for the OPEN_MIC agent."""
        await _insert_turn(db, "agent-a", "user", "first a")
        await _insert_turn(db, "agent-b", "user", "first b")
        await _insert_turn(db, "agent-a", "assistant", "second a")
        a_max = await db.get_latest_conversation_id("agent-a")
        b_max = await db.get_latest_conversation_id("agent-b")
        # We don't know the absolute ids (BIGSERIAL on a shared
        # sequence), but agent-a's MAX must exceed agent-b's because
        # agent-a's second row was the most recent insert.
        assert a_max is not None and b_max is not None
        assert a_max > b_max


class TestGetConversationSince:

    @pytest.mark.asyncio
    async def test_returns_full_history_when_watermark_is_none(self, db):
        """An unseeded watermark fetches everything — matches the
        widget's "no previous watermark" cold-start case."""
        await _insert_turn(db, "agent-x", "user", "u1")
        await _insert_turn(db, "agent-x", "assistant", "a1")
        rows = await db.get_conversation_since("agent-x", None)
        assert [r["role"] for r in rows] == ["user", "assistant"]
        assert [r["content"] for r in rows] == ["u1", "a1"]

    @pytest.mark.asyncio
    async def test_returns_only_rows_with_id_strictly_greater(self, db):
        """The watermark is exclusive — re-fetching with the same
        watermark must return nothing, otherwise the poller would
        re-render the last exchange every tick."""
        await _insert_turn(db, "agent-w", "user", "u1")
        await _insert_turn(db, "agent-w", "assistant", "a1")
        watermark = await db.get_latest_conversation_id("agent-w")
        assert watermark is not None
        # Same watermark, nothing new yet.
        assert await db.get_conversation_since("agent-w", watermark) == []
        # New row → returned; watermark itself NOT returned.
        await _insert_turn(db, "agent-w", "user", "u2")
        rows = await db.get_conversation_since("agent-w", watermark)
        assert [r["content"] for r in rows] == ["u2"]

    @pytest.mark.asyncio
    async def test_rows_are_ordered_oldest_first(self, db):
        """The widget renders in arrival order — descending or
        unsorted ordering would render a 5-turn voice exchange in
        reverse, which would be unrecoverable visually."""
        for i in range(5):
            await _insert_turn(db, "agent-o", "assistant", f"r{i}")
        rows = await db.get_conversation_since("agent-o", None)
        ids = [r["id"] for r in rows]
        assert ids == sorted(ids)
        assert [r["content"] for r in rows] == ["r0", "r1", "r2", "r3", "r4"]

    @pytest.mark.asyncio
    async def test_rows_carry_id_role_content_timestamp(self, db):
        """The widget reads ``id``/``role``/``content`` from each row;
        ``timestamp`` is included for future use. ``metadata`` is
        intentionally NOT included — keep the row narrow at the
        ~1.5 s poll cadence."""
        await _insert_turn(db, "agent-shape", "assistant", "hello")
        row = (await db.get_conversation_since("agent-shape", None))[0]
        assert set(row.keys()) == {"id", "role", "content", "timestamp"}


# ---------------------------------------------------------------------------
# Pure helper — no DB, no Qt
# ---------------------------------------------------------------------------


def _row(role: str, content: str, row_id: int = 1) -> dict:
    """Mirror the dict shape ``get_conversation_since`` produces."""
    return {
        "id": row_id, "role": role, "content": content,
        "timestamp": datetime(2026, 6, 12, 0, 0, 0, tzinfo=UTC),
    }


class TestComputeDisplayText:

    def test_user_row_is_skipped(self):
        """User-turn bubbles are produced by the audio service's
        transcript_final event; re-rendering them from the DB would
        duplicate. Returning ``None`` lets the watermark advance
        while skipping the render."""
        assert _compute_display_text(_row("user", "hello")) is None

    def test_system_row_is_skipped(self):
        """Same skip-but-advance treatment for any non-assistant
        role; the chat widget only renders user/assistant bubbles."""
        assert _compute_display_text(_row("system", "X")) is None

    def test_empty_content_returns_none(self):
        """Defensive: an assistant row with no body should NEVER
        render, even though it's not the user's typical shape."""
        assert _compute_display_text(_row("assistant", "")) is None

    def test_non_string_content_returns_none(self):
        """``content`` is TEXT in the conversations schema, but the
        helper accepts anything ``get_conversation_since`` could
        plausibly produce. A future change to JSON-blob persistence
        would land here as a non-string — render-nothing is the
        right default."""
        row = _row("assistant", "")
        row["content"] = ["unexpected", "list"]  # type: ignore[assignment]
        assert _compute_display_text(row) is None

    def test_short_no_tags_renders_verbatim(self):
        """The common non-voice case: assistant reply with no tags
        and a body shorter than the voice short-reply threshold
        renders as-is."""
        text = "Sure, I'll get on that."
        assert _compute_display_text(_row("assistant", text)) == text

    def test_tag_present_strips_summary_for_display(self):
        """Voice-mode reply with text outside the summary tag:
        display gets the OUTSIDE text, the spoken summary stays
        with the audio path."""
        text = (
            "Here's the long-form answer with code blocks and detail.\n"
            "<voice_summary>Done.</voice_summary>"
        )
        out = _compute_display_text(_row("assistant", text))
        assert out is not None
        assert "Done." not in out  # summary stripped
        assert "long-form answer" in out

    def test_tags_only_summary_falls_back_to_spoken(self):
        """Tags-only reply (no body outside any tag): the helper
        falls back to the spoken summary so the turn still leaves a
        visible trace. Without this fallback the operator would see
        nothing in the chat for a voice-only reply."""
        text = "<voice_summary>All systems green.</voice_summary>"
        assert (
            _compute_display_text(_row("assistant", text))
            == "All systems green."
        )

    def test_ack_only_falls_back_to_ack_body(self):
        """Pure-ack reply (no summary, no outside text): fall back
        to the ack body. Otherwise we'd render literal
        ``<voice_ack>...</voice_ack>`` markup, which is worse than
        useless visually."""
        text = "<voice_ack>Right, checking now.</voice_ack>"
        out = _compute_display_text(_row("assistant", text))
        assert out == "Right, checking now."
        assert "<voice_ack>" not in (out or "")

    def test_ack_and_summary_strips_both_tags(self):
        """Mixed reply: ack at the head, summary at the tail, no
        outside text. Display falls back to the summary body (the
        most informative spoken track), no literal tag markup."""
        text = (
            "<voice_ack>Got it.</voice_ack>"
            "<voice_summary>Five files updated.</voice_summary>"
        )
        out = _compute_display_text(_row("assistant", text))
        assert out == "Five files updated."

    def test_progress_tag_stripped_when_body_present(self):
        """Progress tags should never reach the chat display either —
        they're spoken-only narration meant to fill the gap between
        ack and summary. With a body present, the body wins."""
        text = (
            "Full explanation here.\n"
            "<voice_progress>Still working on it…</voice_progress>"
        )
        out = _compute_display_text(_row("assistant", text))
        assert out is not None
        assert "Full explanation here." in out
        assert "<voice_progress>" not in out
        assert "Still working" not in out

    # ---- Helper coverage for the regex-based aux strippers ----

    def test_strip_aux_voice_tags_handles_multiple(self):
        text = (
            "<voice_ack>a</voice_ack>"
            "BODY"
            "<voice_progress>p</voice_progress>"
        )
        assert _strip_aux_voice_tags(text) == "BODY"

    def test_strip_aux_voice_tags_handles_newlines(self):
        """``re.DOTALL`` — agent might emit tag content with literal
        newlines inside, especially in progress narration."""
        text = "<voice_progress>line one\nline two</voice_progress>"
        assert _strip_aux_voice_tags(text) == ""

    def test_extract_first_aux_voice_payload_prefers_first_tag(self):
        text = (
            "<voice_progress>first</voice_progress>"
            "<voice_ack>second</voice_ack>"
        )
        assert _extract_first_aux_voice_payload(text) == "first"

    def test_extract_first_aux_voice_payload_returns_none_when_absent(self):
        assert _extract_first_aux_voice_payload("plain text") is None
