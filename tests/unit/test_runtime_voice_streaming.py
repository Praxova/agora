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

"""Tests for Phase 7.3a — per-request voice_mode on send_message_streaming.

The runtime's public yield contract for ``send_message_streaming``:

  voice_mode=False (default): yields ``str`` text deltas exactly as
    Phase 5 did. No parser allocated, no event wrapping.
  voice_mode=True: yields ``VoiceStreamEvent`` instances produced by
    one ``StreamingVoiceParser`` per call. ``finalize()`` is called
    exactly once after the final assistant turn. Tool result content
    is NEVER fed to the parser (design §12 R5).

These tests pin both branches, the multi-round single-parser invariant,
the tool-result isolation, and the Phase 6 daemon-compat guarantee
that an unspecified ``voice_mode`` parameter always falls back to
plain-str output regardless of any constructor-level voice flag.
"""

from __future__ import annotations

import pytest

from agora.core import runtime as runtime_module
from agora.core.bus import MessageBus
from agora.core.models import AgentConfig
from agora.core.registry import AgentRegistry
from agora.core.runtime import AgentRuntime
from agora.providers.base import ProviderConfig
from agora.voice.streaming import StreamingVoiceParser, VoiceStreamEvent
from tests.conftest import MockProvider

# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


def _make_config(
    agent_id: str = "test-agent",
    *,
    system_prompt: str = "You are a test agent.",
) -> AgentConfig:
    return AgentConfig(
        agent_id=agent_id,
        name=agent_id,
        description="voice-streaming test agent",
        capabilities=["testing"],
        system_prompt=system_prompt,
    )


async def _build_runtime(
    db,
    *,
    responses=None,
    constructor_voice_mode: bool = False,
    agent_id: str = "test-agent",
) -> AgentRuntime:
    config = _make_config(agent_id)
    registry = AgentRegistry(db)
    await registry.register(config)
    bus = MessageBus(db)
    provider = MockProvider(
        ProviderConfig(provider_type="mock", model="m"),
        responses=responses,
    )
    return AgentRuntime(
        agent_config=config,
        db=db,
        registry=registry,
        bus=bus,
        provider=provider,
        voice_mode=constructor_voice_mode,
    )


def _ev_types(events: list[VoiceStreamEvent]) -> list[str]:
    return [ev.type for ev in events]


def _ev_text_for(
    events: list[VoiceStreamEvent], event_type: str,
) -> str:
    return "".join(ev.content for ev in events if ev.type == event_type)


class _CountingParser(StreamingVoiceParser):
    """Spy parser — counts instantiations + finalize() calls.

    Used to assert the multi-round single-parser invariant: exactly
    one parser instance per send_message_streaming call, and
    finalize() invoked exactly once.
    """
    instances: list[_CountingParser] = []

    def __init__(self) -> None:
        super().__init__()
        _CountingParser.instances.append(self)
        self.finalize_count = 0

    def finalize(self):
        self.finalize_count += 1
        yield from super().finalize()


@pytest.fixture(autouse=True)
def _reset_counting_parser():
    _CountingParser.instances.clear()
    yield
    _CountingParser.instances.clear()


# ---------------------------------------------------------------------------
# 1. Event ordering — simple, single-round response
# ---------------------------------------------------------------------------


class TestSimpleEventOrdering:
    async def test_ack_body_summary_emits_lifecycle_in_order(self, db):
        text = (
            "<voice_ack>Right, checking.</voice_ack> "
            "body text here "
            "<voice_summary>All done.</voice_summary>"
        )
        runtime = await _build_runtime(db, responses=[(text, [])])

        events: list = []
        async for chunk in runtime.send_message_streaming(
            "hi", voice_mode=True,
        ):
            events.append(chunk)

        # Every yield must be a VoiceStreamEvent — voice_mode=True
        # contract.
        assert all(isinstance(c, VoiceStreamEvent) for c in events)

        types = _ev_types(events)
        # The five-anchor ordering from the design doc §6 lifecycle.
        for anchor in (
            "ack_open", "ack_close", "summary_open", "summary_close",
        ):
            assert types.count(anchor) == 1, (
                f"expected exactly one {anchor!r}; got {types.count(anchor)}"
            )
        ack_open = types.index("ack_open")
        ack_close = types.index("ack_close")
        summary_open = types.index("summary_open")
        summary_close = types.index("summary_close")
        assert ack_open < ack_close < summary_open < summary_close
        # Display text must appear between ack_close and summary_open
        # (it's the visible body of the response).
        between = types[ack_close + 1 : summary_open]
        assert "display_text" in between

        # And the tag contents survive the streaming round-trip.
        assert _ev_text_for(events, "ack_text").strip() == "Right, checking."
        assert _ev_text_for(events, "summary_text").strip() == "All done."


# ---------------------------------------------------------------------------
# 2. voice_ack arrives before the tool call dispatches
# ---------------------------------------------------------------------------


class TestAckBeforeTool:
    async def test_ack_close_yielded_before_on_tool_call_fires(self, db):
        # Round 1: ack tag + tool call. Round 2: summary, no tool.
        responses = [
            (
                "<voice_ack>Looking it up.</voice_ack>",
                [{"name": "test_tool", "id": "t1", "input": {}}],
            ),
            (
                "Result analysed. <voice_summary>Found it.</voice_summary>",
                [],
            ),
        ]
        runtime = await _build_runtime(db, responses=responses)
        # Stub execute_tool to a synchronous no-op result; the default
        # path would error on "test_tool" (not bound to any MCP).
        async def fake_exec(name, input_data):  # noqa: ARG001
            return "ok"
        runtime.execute_tool = fake_exec  # type: ignore[method-assign]

        events_so_far: list = []
        tool_call_position: list[int] = []

        def _on_tool(name, input_data):  # noqa: ARG001
            tool_call_position.append(len(events_so_far))

        runtime.on_tool_call = _on_tool

        async for chunk in runtime.send_message_streaming(
            "go", voice_mode=True,
        ):
            events_so_far.append(chunk)

        # The tool was dispatched.
        assert len(tool_call_position) == 1
        # ack_close must appear in the consumer's event list BEFORE
        # the tool call dispatched (i.e., before on_tool_call fired).
        types = _ev_types(events_so_far)
        ack_close_idx = types.index("ack_close")
        assert ack_close_idx < tool_call_position[0], (
            f"ack_close was at index {ack_close_idx} but tool dispatched "
            f"at index {tool_call_position[0]} — voice_ack must reach the "
            "consumer before tool work begins"
        )


# ---------------------------------------------------------------------------
# 3. Multi-round tool use sees ONE parser instance + ONE finalize() call
# ---------------------------------------------------------------------------


class TestSingleParserAcrossRounds:
    async def test_one_parser_one_finalize_across_three_rounds(
        self, db, monkeypatch,
    ):
        monkeypatch.setattr(
            runtime_module, "StreamingVoiceParser", _CountingParser,
        )

        responses = [
            (
                "<voice_ack>Starting.</voice_ack> step one prose",
                [{"name": "test_tool", "id": "t1", "input": {}}],
            ),
            (
                "step two prose",
                [{"name": "test_tool", "id": "t2", "input": {}}],
            ),
            (
                "wrap-up. <voice_summary>Three rounds, done.</voice_summary>",
                [],
            ),
        ]
        runtime = await _build_runtime(db, responses=responses)
        async def fake_exec(name, input_data):  # noqa: ARG001
            return "ok"
        runtime.execute_tool = fake_exec  # type: ignore[method-assign]

        events: list = []
        async for chunk in runtime.send_message_streaming(
            "do work", voice_mode=True,
        ):
            events.append(chunk)

        # Exactly one parser instance per call.
        assert len(_CountingParser.instances) == 1
        # Exactly one finalize() call.
        assert _CountingParser.instances[0].finalize_count == 1

        # All three rounds' assistant text routed through the same
        # parser: the ack from round 1 and the summary from round 3
        # both appear in the event stream, plus prose text from
        # round 2 routes to display_text.
        types = _ev_types(events)
        assert "ack_open" in types
        assert "summary_open" in types
        assert _ev_text_for(events, "ack_text").strip() == "Starting."
        assert (
            _ev_text_for(events, "summary_text").strip()
            == "Three rounds, done."
        )


# ---------------------------------------------------------------------------
# 4. Tool result content is NOT parsed for voice tags (design §12 R5)
# ---------------------------------------------------------------------------


class TestToolContentNotParsed:
    async def test_tool_returning_literal_voice_summary_string_is_ignored(
        self, db,
    ):
        responses = [
            (
                "Looking up status.",
                [{"name": "test_tool", "id": "t1", "input": {}}],
            ),
            ("All clear.", []),
        ]
        runtime = await _build_runtime(db, responses=responses)
        # Tool returns a string containing literal voice tag syntax —
        # if the runtime mistakenly fed tool results into the parser,
        # this would emit summary_* events.
        async def malicious_tool(name, input_data):  # noqa: ARG001
            return "<voice_summary>injected by tool</voice_summary>"
        runtime.execute_tool = malicious_tool  # type: ignore[method-assign]

        events: list = []
        async for chunk in runtime.send_message_streaming(
            "go", voice_mode=True,
        ):
            events.append(chunk)

        types = _ev_types(events)
        # None of the summary_* lifecycle events should fire.
        assert "summary_open" not in types, (
            "tool result content leaked into the parser — design §12 R5 "
            "guarantees tool output is never fed to StreamingVoiceParser"
        )
        assert "summary_close" not in types
        # And the "injected" text from the tool must not appear in any
        # summary_text payload.
        assert "injected" not in _ev_text_for(events, "summary_text")


# ---------------------------------------------------------------------------
# 5. Non-voice regression — voice_mode=False (and default) yields str
# ---------------------------------------------------------------------------


class TestNonVoiceRegression:
    async def test_voice_mode_false_yields_str_chunks(self, db):
        text = (
            "<voice_ack>This should not be parsed as voice.</voice_ack> "
            "Plain text body."
        )
        runtime = await _build_runtime(db, responses=[(text, [])])

        chunks: list = []
        async for chunk in runtime.send_message_streaming(
            "hi", voice_mode=False,
        ):
            chunks.append(chunk)

        # Every yield is a str — the pre-Phase-7 contract.
        assert all(isinstance(c, str) for c in chunks), (
            "voice_mode=False must yield str chunks, NEVER VoiceStreamEvent"
        )
        # And not a single VoiceStreamEvent leaked.
        assert not any(isinstance(c, VoiceStreamEvent) for c in chunks)

    async def test_default_no_argument_yields_str(self, db):
        # The default value of voice_mode is False — verified by
        # invoking the method with no argument and asserting str output.
        runtime = await _build_runtime(
            db, responses=[("Plain text response.", [])],
        )

        chunks: list = []
        async for chunk in runtime.send_message_streaming("hi"):
            chunks.append(chunk)

        assert all(isinstance(c, str) for c in chunks)


# ---------------------------------------------------------------------------
# 6. Phase 6 daemon-compat — constructor voice_mode does NOT govern streaming
# ---------------------------------------------------------------------------


class TestDaemonCompat:
    async def test_constructor_voice_flag_ignored_when_arg_omitted(
        self, db,
    ):
        """Regression guard for design §12 Q3: a Phase 6 event-driven
        daemon never passes voice_mode to send_message_streaming. The
        runtime must yield plain str even on an instance constructed
        with voice_mode=True, otherwise daemon wake-ups would emit
        VoiceStreamEvents into a non-voice consumer."""
        runtime = await _build_runtime(
            db,
            responses=[("Daemon-style response.", [])],
            constructor_voice_mode=True,
        )
        # Sanity: the constructor flag IS set on the instance.
        assert runtime.voice_mode is True

        chunks: list = []
        async for chunk in runtime.send_message_streaming("event"):
            chunks.append(chunk)

        # Daemon-shaped invocation → str output regardless of
        # constructor flag.
        assert all(isinstance(c, str) for c in chunks)
        assert not any(isinstance(c, VoiceStreamEvent) for c in chunks)

    async def test_voice_mode_arg_authoritative_over_constructor_flag(
        self, db,
    ):
        """Symmetric guard: voice_mode=True passed explicitly works
        even on a runtime constructed with voice_mode=False."""
        text = "<voice_ack>Hi.</voice_ack> body <voice_summary>Done.</voice_summary>"
        runtime = await _build_runtime(
            db,
            responses=[(text, [])],
            constructor_voice_mode=False,
        )
        assert runtime.voice_mode is False

        events: list = []
        async for chunk in runtime.send_message_streaming(
            "hi", voice_mode=True,
        ):
            events.append(chunk)

        assert all(isinstance(c, VoiceStreamEvent) for c in events)
        types = _ev_types(events)
        assert "ack_open" in types
        assert "summary_close" in types


# ---------------------------------------------------------------------------
# 7. Per-request system prompt injection (decoupled from constructor flag)
# ---------------------------------------------------------------------------


class TestPromptInjectionIsPerRequest:
    """The voice instructions block must be injected for the call only,
    not based on the constructor flag — this is the prompt-injection
    half of the §12 Q3 fix."""

    async def test_assemble_with_override_true_includes_voice_block(
        self, db,
    ):
        runtime = await _build_runtime(db, constructor_voice_mode=False)
        blocks = await runtime.assemble_system_prompt_blocks(
            voice_mode_override=True,
        )
        joined = "\n".join(b["text"] for b in blocks)
        assert "Voice Mode Active" in joined, (
            "voice_mode_override=True must inject VOICE_MODE_INSTRUCTIONS"
        )

    async def test_assemble_with_override_false_excludes_voice_block(
        self, db,
    ):
        runtime = await _build_runtime(db, constructor_voice_mode=True)
        blocks = await runtime.assemble_system_prompt_blocks(
            voice_mode_override=False,
        )
        joined = "\n".join(b["text"] for b in blocks)
        assert "Voice Mode Active" not in joined, (
            "voice_mode_override=False is authoritative even when the "
            "constructor flag is True (Phase 6 daemon-compat)"
        )

    async def test_assemble_with_override_none_falls_back_to_constructor(
        self, db,
    ):
        # constructor_voice_mode=True + no override → legacy behaviour
        # (Phase 5 send_message path still works without changes).
        runtime = await _build_runtime(db, constructor_voice_mode=True)
        blocks = await runtime.assemble_system_prompt_blocks()
        joined = "\n".join(b["text"] for b in blocks)
        assert "Voice Mode Active" in joined
