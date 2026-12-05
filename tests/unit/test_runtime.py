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

"""Tests for the Agent Runtime.

The Anthropic API is mocked for unit tests — we're testing prompt
assembly, history management, and tool execution logic, not the API itself.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from agora.core.bus import MessageBus
from agora.core.models import (
    AgentConfig,
    BusMessage,
    MessageType,
)
from agora.core.registry import AgentRegistry
from agora.core.runtime import AGENT_TOOLS, AgentRuntime

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

# db fixture inherited from conftest.py


@pytest.fixture
async def registry(db):
    reg = AgentRegistry(db)
    config_a = AgentConfig(
        agent_id="agent-alpha",
        name="Agent Alpha",
        description="Test agent A",
        capabilities=["testing", "alpha tasks"],
        system_prompt="You are Agent Alpha.",
    )
    config_b = AgentConfig(
        agent_id="agent-beta",
        name="Agent Beta",
        description="Test agent B",
        capabilities=["testing", "beta tasks"],
        system_prompt="You are Agent Beta.",
    )
    await reg.register(config_a)
    await reg.register(config_b)
    return reg


# bus fixture inherited from conftest.py


@pytest.fixture
def mock_client():
    """Create a mock Anthropic client."""
    client = MagicMock()
    return client


@pytest.fixture
async def runtime(db, registry, bus, mock_client):
    config = registry.get("agent-alpha")
    return AgentRuntime(
        agent_config=config,
        db=db,
        registry=registry,
        bus=bus,
        client=mock_client,
    )


def make_api_response(text: str, stop_reason: str = "end_turn"):
    """Create a mock Anthropic API response with a text block."""
    text_block = MagicMock()
    text_block.type = "text"
    text_block.text = text

    response = MagicMock()
    response.content = [text_block]
    response.stop_reason = stop_reason
    response.usage = MagicMock(input_tokens=100, output_tokens=50)
    return response


def make_tool_use_response(tool_id: str, name: str, tool_input: dict):
    """Create a mock API response that invokes a tool."""
    tool_block = MagicMock()
    tool_block.type = "tool_use"
    tool_block.id = tool_id
    tool_block.name = name
    tool_block.input = tool_input

    response = MagicMock()
    response.content = [tool_block]
    response.stop_reason = "tool_use"
    response.usage = MagicMock(input_tokens=100, output_tokens=50)
    return response


# ---------------------------------------------------------------------------
# System Prompt Assembly
# ---------------------------------------------------------------------------

class TestSystemPrompt:
    async def test_base_prompt_included(self, runtime):
        prompt = await runtime.assemble_system_prompt()
        assert "You are Agent Alpha." in prompt

    async def test_registry_injected(self, runtime):
        prompt = await runtime.assemble_system_prompt()
        assert "Agent Alpha" in prompt
        assert "Agent Beta" in prompt
        assert "agent-alpha" in prompt
        assert "agent-beta" in prompt

    async def test_pending_messages_injected(self, runtime, bus):
        # Queue a message for agent-alpha
        msg = BusMessage(
            message_type=MessageType.QUERY,
            source_agent="agent-beta",
            target_agent="agent-alpha",
            subject="Need help",
            content="Can you assist with testing?",
        )
        await bus.publish(msg)

        prompt = await runtime.assemble_system_prompt()
        assert "Incoming Messages" in prompt
        assert "Need help" in prompt
        assert "Can you assist with testing?" in prompt
        assert "agent-beta" in prompt

    async def test_pending_messages_marked_delivered(self, runtime, bus):
        msg = BusMessage(
            message_type=MessageType.QUERY,
            source_agent="agent-beta",
            target_agent="agent-alpha",
            subject="Test",
            content="Test content",
        )
        await bus.publish(msg)

        await runtime.assemble_system_prompt()

        # Message should now be delivered, not pending
        pending = await bus.get_pending("agent-alpha")
        assert len(pending) == 0

    async def test_no_pending_messages_section_when_empty(self, runtime):
        prompt = await runtime.assemble_system_prompt()
        assert "Incoming Messages" not in prompt


# ---------------------------------------------------------------------------
# Conversation History
# ---------------------------------------------------------------------------

class TestConversationHistory:
    async def test_save_and_load(self, runtime):
        await runtime.save_turn("user", "Hello!")
        await runtime.save_turn("assistant", "Hi there!")

        # Create a new runtime to test loading from DB
        runtime2 = AgentRuntime(
            agent_config=runtime.config,
            db=runtime.db,
            registry=runtime.registry,
            bus=runtime.bus,
        )
        history = await runtime2.load_history()

        assert len(history) == 2
        assert history[0]["role"] == "user"
        assert history[0]["content"] == "Hello!"
        assert history[1]["role"] == "assistant"
        assert history[1]["content"] == "Hi there!"

    async def test_history_isolated_per_agent(self, db, registry, bus):
        config_a = registry.get("agent-alpha")
        config_b = registry.get("agent-beta")
        rt_a = AgentRuntime(config_a, db, registry, bus)
        rt_b = AgentRuntime(config_b, db, registry, bus)

        await rt_a.save_turn("user", "Message for Alpha")
        await rt_b.save_turn("user", "Message for Beta")

        history_a = await rt_a.load_history()
        history_b = await rt_b.load_history()

        assert len(history_a) == 1
        assert history_a[0]["content"] == "Message for Alpha"
        assert len(history_b) == 1
        assert history_b[0]["content"] == "Message for Beta"

    async def test_clear_history(self, runtime):
        await runtime.save_turn("user", "msg 1")
        await runtime.save_turn("assistant", "msg 2")

        count = await runtime.clear_history()
        assert count == 2

        history = await runtime.load_history()
        assert history == []

    async def test_history_ordering(self, runtime):
        await runtime.save_turn("user", "first")
        await runtime.save_turn("assistant", "second")
        await runtime.save_turn("user", "third")

        history = await runtime.load_history()
        contents = [h["content"] for h in history]
        assert contents == ["first", "second", "third"]


# ---------------------------------------------------------------------------
# Tool Execution
# ---------------------------------------------------------------------------

class TestToolExecution:
    async def test_send_bus_message(self, runtime):
        result = await runtime.execute_tool("send_bus_message", {
            "target_agent": "agent-beta",
            "message_type": "query",
            "subject": "Test query",
            "content": "What's your status?",
        })

        assert "published successfully" in result
        assert "agent-beta" in result

    async def test_send_bus_message_creates_message(self, runtime, bus):
        await runtime.execute_tool("send_bus_message", {
            "target_agent": "agent-beta",
            "message_type": "query",
            "subject": "Status check",
            "content": "Are you operational?",
        })

        pending = await bus.get_pending("agent-beta")
        assert len(pending) == 1
        assert pending[0].subject == "Status check"
        assert pending[0].source_agent == "agent-alpha"

    async def test_send_to_unknown_agent(self, runtime):
        result = await runtime.execute_tool("send_bus_message", {
            "target_agent": "nonexistent",
            "message_type": "query",
            "subject": "Hello",
            "content": "Are you there?",
        })

        assert "Error" in result
        assert "nonexistent" in result

    async def test_unknown_tool(self, runtime):
        result = await runtime.execute_tool("bogus_tool", {})
        assert "Unknown tool" in result


# ---------------------------------------------------------------------------
# Send Message (API integration with mocks)
# ---------------------------------------------------------------------------

class TestSendMessage:
    async def test_simple_response(self, runtime, mock_client):
        """Agent gives a direct text response with no tool calls."""
        mock_client.messages.create.return_value = make_api_response(
            "Hello! I'm Agent Alpha, ready to help."
        )

        result = await runtime.send_message("Hi there!")

        assert "Agent Alpha" in result
        assert mock_client.messages.create.call_count == 1

        # Verify the API was called with correct structure
        call_kwargs = mock_client.messages.create.call_args
        assert call_kwargs.kwargs["model"] == runtime.config.model
        assert call_kwargs.kwargs["tools"] == AGENT_TOOLS

    async def test_saves_user_and_assistant_turns(self, runtime, mock_client):
        mock_client.messages.create.return_value = make_api_response(
            "I can help with that."
        )

        await runtime.send_message("Help me with something")

        # Both turns should be in history
        assert len(runtime._history) == 2
        assert runtime._history[0] == {"role": "user", "content": "Help me with something"}
        assert runtime._history[1] == {"role": "assistant", "content": "I can help with that."}

    async def test_tool_use_then_final_response(self, runtime, mock_client):
        """Agent calls a tool, then gives a final response."""
        tool_response = make_tool_use_response(
            "tool_123", "send_bus_message", {
                "target_agent": "agent-beta",
                "message_type": "query",
                "subject": "Need info",
                "content": "What's your status?",
            }
        )
        final_response = make_api_response(
            "I've sent a query to Agent Beta about their status."
        )

        mock_client.messages.create.side_effect = [tool_response, final_response]

        result = await runtime.send_message("Ask agent-beta about their status")

        assert "Agent Beta" in result
        assert mock_client.messages.create.call_count == 2

    async def test_history_persists_across_db(self, runtime, mock_client, db, registry, bus):
        """Verify history is actually saved to PostgreSQL, not just in-memory."""
        mock_client.messages.create.return_value = make_api_response("Noted.")

        await runtime.send_message("Remember this")

        # Create a fresh runtime and load from DB
        fresh = AgentRuntime(runtime.config, db, registry, bus)
        history = await fresh.load_history()

        assert len(history) == 2
        assert history[0]["content"] == "Remember this"
        assert history[1]["content"] == "Noted."


# ---------------------------------------------------------------------------
# Tool definitions
# ---------------------------------------------------------------------------

class TestToolDefinitions:
    def test_bus_tool_has_required_fields(self):
        tool = AGENT_TOOLS[0]
        assert tool["name"] == "send_bus_message"
        assert "input_schema" in tool
        schema = tool["input_schema"]
        assert "target_agent" in schema["properties"]
        assert "message_type" in schema["properties"]
        assert "subject" in schema["properties"]
        assert "content" in schema["properties"]


# ---------------------------------------------------------------------------
# MCP Integration
# ---------------------------------------------------------------------------


class TestMCPIntegration:
    """Tests for MCP tool integration in the runtime."""

    def _make_mock_mcp_manager(self, tools: dict[str, str] | None = None):
        """Create a mock MCPManager with specified tools.

        Args:
            tools: dict of {tool_name: description}
        """
        from unittest.mock import AsyncMock, MagicMock, PropertyMock

        mgr = MagicMock()
        type(mgr).is_started = PropertyMock(return_value=True)

        tool_names = list((tools or {}).keys())

        # get_anthropic_tools returns Anthropic-format dicts
        anthropic_tools = []
        for name, desc in (tools or {}).items():
            anthropic_tools.append({
                "name": name,
                "description": desc,
                "input_schema": {"type": "object", "properties": {}},
            })
        mgr.get_anthropic_tools.return_value = anthropic_tools

        # has_tool checks membership
        mgr.has_tool = lambda name: name in tool_names

        # call_tool is async
        mgr.call_tool = AsyncMock(return_value="mcp result")

        return mgr

    async def test_get_all_tools_includes_mcp(self, db, registry, bus):
        """Runtime should merge bus tools with MCP tools."""
        config = registry.get("agent-alpha")
        mcp = self._make_mock_mcp_manager({
            "read_file": "Read a file",
            "list_dir": "List directory",
        })

        runtime = AgentRuntime(config, db, registry, bus, mcp_manager=mcp)
        tools = runtime._get_all_tools()

        names = [t.name for t in tools]
        assert "send_bus_message" in names
        assert "read_file" in names
        assert "list_dir" in names
        assert len(tools) == 3  # 1 bus + 2 MCP

    async def test_get_all_tools_without_mcp(self, db, registry, bus):
        """Without MCP manager, only bus tools should be present."""
        config = registry.get("agent-alpha")
        runtime = AgentRuntime(config, db, registry, bus, mcp_manager=None)
        tools = runtime._get_all_tools()

        names = [t.name for t in tools]
        assert names == ["send_bus_message"]

    async def test_execute_tool_routes_to_mcp(self, db, registry, bus):
        """MCP tool calls should be routed to the MCPManager."""
        config = registry.get("agent-alpha")
        mcp = self._make_mock_mcp_manager({"read_file": "Read a file"})

        runtime = AgentRuntime(config, db, registry, bus, mcp_manager=mcp)
        result = await runtime.execute_tool("read_file", {"path": "/tmp/x"})

        assert result == "mcp result"
        mcp.call_tool.assert_called_once_with("read_file", {"path": "/tmp/x"})

    async def test_bus_tool_still_works_with_mcp(self, db, registry, bus):
        """send_bus_message should still work when MCP is attached."""
        config = registry.get("agent-alpha")
        mcp = self._make_mock_mcp_manager({"read_file": "Read a file"})

        runtime = AgentRuntime(config, db, registry, bus, mcp_manager=mcp)
        result = await runtime.execute_tool("send_bus_message", {
            "target_agent": "agent-beta",
            "message_type": "query",
            "subject": "Test",
            "content": "Hello",
        })

        assert "published successfully" in result
        # MCP should NOT have been called
        mcp.call_tool.assert_not_called()

    async def test_unknown_tool_with_mcp_attached(self, db, registry, bus):
        """Unknown tools should still return error even with MCP attached."""
        config = registry.get("agent-alpha")
        mcp = self._make_mock_mcp_manager({"read_file": "Read a file"})

        runtime = AgentRuntime(config, db, registry, bus, mcp_manager=mcp)
        result = await runtime.execute_tool("nonexistent_tool", {})

        assert "Unknown tool" in result

    async def test_mcp_tool_exception_returns_error(self, db, registry, bus):
        """MCP tool failures should return error text, not crash."""
        from unittest.mock import AsyncMock

        config = registry.get("agent-alpha")
        mcp = self._make_mock_mcp_manager({"bad_tool": "A broken tool"})
        mcp.call_tool = AsyncMock(side_effect=RuntimeError("Server crashed"))

        runtime = AgentRuntime(config, db, registry, bus, mcp_manager=mcp)
        result = await runtime.execute_tool("bad_tool", {})

        assert "Error executing MCP tool" in result
        assert "Server crashed" in result

    async def test_mcp_not_started_returns_bus_only(self, db, registry, bus):
        """If MCP manager exists but isn't started, only bus tools appear."""
        from unittest.mock import MagicMock, PropertyMock

        config = registry.get("agent-alpha")
        mcp = MagicMock()
        type(mcp).is_started = PropertyMock(return_value=False)

        runtime = AgentRuntime(config, db, registry, bus, mcp_manager=mcp)
        tools = runtime._get_all_tools()

        names = [t.name for t in tools]
        assert names == ["send_bus_message"]


# ---------------------------------------------------------------------------
# Attachment Integration
# ---------------------------------------------------------------------------

class TestAttachmentIntegration:
    """Tests for file attachment support in the runtime."""

    @pytest.fixture
    def attachment_manager(self, tmp_path):
        from agora.core.attachments import AttachmentManager
        return AttachmentManager(tmp_path)

    @pytest.fixture
    async def att_runtime(self, db, registry, bus, mock_client, attachment_manager):
        """Runtime with an AttachmentManager wired in."""
        config = registry.get("agent-alpha")
        return AgentRuntime(
            agent_config=config,
            db=db,
            registry=registry,
            bus=bus,
            client=mock_client,
            attachment_manager=attachment_manager,
        )

    def _make_png_attachment(self, filename="screenshot.png"):
        from agora.core.attachments import Attachment
        png_bytes = (
            b"\x89PNG\r\n\x1a\n"
            b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
            b"\x08\x02\x00\x00\x00\x90wS\xde"
            b"\x00\x00\x00\x0cIDATx"
            b"\x9cc\xf8\x0f\x00\x00\x01\x01\x00\x05\x18\xd8N"
            b"\x00\x00\x00\x00IEND\xaeB`\x82"
        )
        return Attachment(filename=filename, media_type="image/png", data=png_bytes)

    async def test_save_turn_with_attachments_stores_metadata(
        self, att_runtime, attachment_manager, db
    ):
        """save_turn with attachments should store file refs in metadata column."""
        import json

        att = self._make_png_attachment()
        await att_runtime.save_turn("user", "Look at this", attachments=[att])

        async with db.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT metadata FROM conversations WHERE agent_id = $1",
                "agent-alpha",
            )
        metadata = json.loads(row["metadata"])

        assert "attachments" in metadata
        assert len(metadata["attachments"]) == 1
        assert metadata["attachments"][0]["filename"] == "screenshot.png"
        assert metadata["attachments"][0]["media_type"] == "image/png"

    async def test_save_turn_with_attachments_writes_file(
        self, att_runtime, attachment_manager, tmp_path
    ):
        """Attachment file should exist on disk after save_turn."""
        att = self._make_png_attachment()
        await att_runtime.save_turn("user", "Check this", attachments=[att])

        # File should exist under attachments/agent-alpha/
        agent_dir = tmp_path / "attachments" / "agent-alpha"
        assert agent_dir.exists()
        files = list(agent_dir.iterdir())
        assert len(files) == 1
        assert files[0].suffix == ".png"

    async def test_save_turn_without_attachments_unchanged(self, att_runtime, db):
        """save_turn without attachments should store {} metadata as before."""
        import json

        await att_runtime.save_turn("user", "Just text")

        async with db.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT metadata FROM conversations WHERE agent_id = $1",
                "agent-alpha",
            )
        assert row["metadata"] == "{}"

    async def test_load_history_reconstructs_content_blocks(
        self, att_runtime, db, registry, bus, mock_client, attachment_manager
    ):
        """load_history should rebuild content block lists for turns with attachments."""
        import base64

        att = self._make_png_attachment()
        original_data = att.data
        await att_runtime.save_turn("user", "Describe this", attachments=[att])
        await att_runtime.save_turn("assistant", "I see an image.")

        # Fresh runtime to test loading from DB
        config = registry.get("agent-alpha")
        fresh = AgentRuntime(
            config, db, registry, bus, client=mock_client,
            attachment_manager=attachment_manager,
        )
        history = await fresh.load_history()

        assert len(history) == 2

        # First turn should have content blocks (list)
        user_content = history[0]["content"]
        assert isinstance(user_content, list)

        # Should have image block + text block
        types = [b["type"] for b in user_content]
        assert "image" in types
        assert "text" in types

        # Verify the base64 data decodes to original bytes
        image_block = next(b for b in user_content if b["type"] == "image")
        decoded = base64.b64decode(image_block["data"])
        assert decoded == original_data

        # Second turn should be plain string (assistant response, no attachments)
        assert history[1]["content"] == "I see an image."
        assert isinstance(history[1]["content"], str)

    async def test_load_history_mixed_turns(
        self, att_runtime, db, registry, bus, mock_client, attachment_manager
    ):
        """History with some attachment turns and some text-only turns."""
        att = self._make_png_attachment()
        await att_runtime.save_turn("user", "With image", attachments=[att])
        await att_runtime.save_turn("assistant", "Got it.")
        await att_runtime.save_turn("user", "Just text, no image")
        await att_runtime.save_turn("assistant", "Understood.")

        config = registry.get("agent-alpha")
        fresh = AgentRuntime(
            config, db, registry, bus, client=mock_client,
            attachment_manager=attachment_manager,
        )
        history = await fresh.load_history()

        assert len(history) == 4
        assert isinstance(history[0]["content"], list)   # image turn
        assert isinstance(history[1]["content"], str)     # assistant
        assert isinstance(history[2]["content"], str)     # text-only
        assert isinstance(history[3]["content"], str)     # assistant

    async def test_clear_history_deletes_attachment_files(
        self, att_runtime, attachment_manager, tmp_path
    ):
        """clear_history should remove attachment files from disk."""
        att = self._make_png_attachment()
        await att_runtime.save_turn("user", "Image msg", attachments=[att])

        agent_dir = tmp_path / "attachments" / "agent-alpha"
        assert agent_dir.exists()
        assert len(list(agent_dir.iterdir())) == 1

        await att_runtime.clear_history()

        assert not agent_dir.exists()

    def test_prepare_messages_text_only(self):
        """Plain string messages should pass through unchanged."""
        messages = [
            {"role": "user", "content": "Hello"},
            {"role": "assistant", "content": "Hi there"},
        ]
        result = AgentRuntime._prepare_messages_for_api(messages)
        assert result == messages

    def test_prepare_messages_with_image(self):
        """Agora image blocks should get wrapped in Anthropic source format."""
        messages = [
            {"role": "user", "content": [
                {"type": "image", "media_type": "image/png", "data": "abc123"},
                {"type": "text", "text": "What is this?"},
            ]},
        ]
        result = AgentRuntime._prepare_messages_for_api(messages)

        blocks = result[0]["content"]
        assert len(blocks) == 2

        # Image block should be translated
        img = blocks[0]
        assert img["type"] == "image"
        assert "source" in img
        assert img["source"]["type"] == "base64"
        assert img["source"]["media_type"] == "image/png"
        assert img["source"]["data"] == "abc123"

        # Text block should pass through
        assert blocks[1] == {"type": "text", "text": "What is this?"}

    def test_prepare_messages_with_pdf(self):
        """Agora document blocks should get wrapped in Anthropic source format."""
        messages = [
            {"role": "user", "content": [
                {"type": "document", "media_type": "application/pdf",
                 "data": "pdfdata", "filename": "spec.pdf"},
                {"type": "text", "text": "Summarize"},
            ]},
        ]
        result = AgentRuntime._prepare_messages_for_api(messages)

        doc = result[0]["content"][0]
        assert doc["type"] == "document"
        assert doc["source"]["type"] == "base64"
        assert doc["source"]["media_type"] == "application/pdf"

    def test_prepare_messages_tool_blocks_passthrough(self):
        """Tool use/result blocks should pass through untouched."""
        messages = [
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "t1", "name": "test", "input": {}},
            ]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t1", "content": "ok"},
            ]},
        ]
        result = AgentRuntime._prepare_messages_for_api(messages)
        assert result == messages

    def test_prepare_messages_mixed_conversation(self):
        """A realistic conversation with text, images, and tool rounds."""
        messages = [
            {"role": "user", "content": [
                {"type": "image", "media_type": "image/png", "data": "img1"},
                {"type": "text", "text": "Fix this bug"},
            ]},
            {"role": "assistant", "content": "I see the issue."},
            {"role": "user", "content": "Can you explain more?"},
        ]
        result = AgentRuntime._prepare_messages_for_api(messages)

        # First message: image should be translated
        assert result[0]["content"][0]["source"]["data"] == "img1"
        # Second: plain string passes through
        assert result[1]["content"] == "I see the issue."
        # Third: plain string passes through
        assert result[2]["content"] == "Can you explain more?"

    async def test_send_message_with_attachments(
        self, att_runtime, mock_client
    ):
        """send_message with attachments should call API with translated content."""
        mock_client.messages.create.return_value = make_api_response(
            "I can see the screenshot."
        )

        att = self._make_png_attachment()
        result = await att_runtime.send_message(
            "What's in this?", attachments=[att]
        )

        assert "screenshot" in result

        # Verify the API was called and messages include image blocks
        call_kwargs = mock_client.messages.create.call_args.kwargs
        api_messages = call_kwargs["messages"]

        # The user message should have content blocks (translated to Anthropic format)
        user_msg = api_messages[0]
        assert isinstance(user_msg["content"], list)

        # Should have an image block with Anthropic's "source" wrapper
        image_block = user_msg["content"][0]
        assert image_block["type"] == "image"
        assert "source" in image_block


# ---------------------------------------------------------------------------
# R2 Track B — U-A: _coalesce_consecutive_roles (pure static helper)
# ---------------------------------------------------------------------------


class TestCoalesceConsecutiveRoles:
    """Pure-helper tests — no fixtures, no DB. The helper is the guard
    against Anthropic 400ing on consecutive same-role messages when
    a prior errored escalation left a dangling user row in Postgres.

    Ordering that the helper is designed for::

        [ …, asst, user(dangling) ]                # after load_history
        [ …, asst, user(dangling), user(new) ]     # after save_turn
                             ^^^^^ ^^^^^^^^^
                             consecutive pair forms HERE
        list(self._history)   →   coalesce   →   API-safe messages
    """

    def test_empty_list_returns_empty_list(self):
        assert AgentRuntime._coalesce_consecutive_roles([]) == []

    def test_alternating_history_is_a_no_op(self):
        """A well-formed alternating history must pass through
        unchanged content-wise (fresh dicts are fine)."""
        original = [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "hello"},
            {"role": "user", "content": "how are you?"},
        ]
        result = AgentRuntime._coalesce_consecutive_roles(original)
        assert len(result) == 3
        assert [m["role"] for m in result] == [
            "user", "assistant", "user",
        ]
        assert [m["content"] for m in result] == [
            "hi", "hello", "how are you?",
        ]

    def test_dangling_user_plus_new_user_merges(self):
        """The main defensive case: a dangling user row (prior
        escalation errored between the entry user save and the
        assistant save) followed by the newly-appended user turn."""
        history = [
            {"role": "user", "content": "first ask"},
            {"role": "assistant", "content": "here it is"},
            {"role": "user", "content": "dangling from an error"},
            {"role": "user", "content": "the new escalation"},
        ]
        result = AgentRuntime._coalesce_consecutive_roles(history)
        assert [m["role"] for m in result] == [
            "user", "assistant", "user",
        ]
        assert result[-1]["content"] == (
            "dangling from an error\n\nthe new escalation"
        )
        # Consecutive-same-role has been eliminated — the messages
        # are safe to forward to Anthropic's passthrough translator.
        roles = [m["role"] for m in result]
        assert all(
            roles[i] != roles[i + 1]
            for i in range(len(roles) - 1)
        )

    def test_three_consecutive_same_role_merges_all(self):
        """More than two in a row (rare but possible if multiple
        prior escalations died at entry) collapse into one turn."""
        history = [
            {"role": "user", "content": "a"},
            {"role": "user", "content": "b"},
            {"role": "user", "content": "c"},
        ]
        result = AgentRuntime._coalesce_consecutive_roles(history)
        assert len(result) == 1
        assert result[0]["role"] == "user"
        assert result[0]["content"] == "a\n\nb\n\nc"

    def test_alternating_after_dangling_still_alternates(self):
        """A dangling pair EARLY in the history doesn't stop the
        rest of it from behaving well."""
        history = [
            {"role": "user", "content": "u1"},
            {"role": "user", "content": "u2"},  # dangling from error
            {"role": "assistant", "content": "a1"},
            {"role": "user", "content": "u3"},
        ]
        result = AgentRuntime._coalesce_consecutive_roles(history)
        assert [m["role"] for m in result] == [
            "user", "assistant", "user",
        ]
        assert result[0]["content"] == "u1\n\nu2"

    def test_string_plus_blocks_merges_as_blocks(self):
        """When one side is block-list content (e.g. attachments)
        and the other is plain text, the merged content becomes a
        single block list with the string coerced to a text block."""
        history = [
            {"role": "user", "content": "prior ask"},
            {
                "role": "user",
                "content": [
                    {
                        "type": "image",
                        "media_type": "image/png",
                        "data": "b64==",
                    },
                    {"type": "text", "text": "here's a screenshot"},
                ],
            },
        ]
        result = AgentRuntime._coalesce_consecutive_roles(history)
        assert len(result) == 1
        content = result[0]["content"]
        assert isinstance(content, list)
        # Prior string coerced to a text block, then the image and
        # text blocks from the second turn, in order.
        assert content[0] == {"type": "text", "text": "prior ask"}
        assert content[1]["type"] == "image"
        assert content[2]["type"] == "text"
        assert content[2]["text"] == "here's a screenshot"

    def test_blocks_plus_blocks_concatenates(self):
        """Two block-list turns → their blocks concatenated."""
        history = [
            {
                "role": "user",
                "content": [{"type": "text", "text": "part 1"}],
            },
            {
                "role": "user",
                "content": [{"type": "text", "text": "part 2"}],
            },
        ]
        result = AgentRuntime._coalesce_consecutive_roles(history)
        assert len(result) == 1
        assert result[0]["content"] == [
            {"type": "text", "text": "part 1"},
            {"type": "text", "text": "part 2"},
        ]

    def test_does_not_mutate_input(self):
        """The helper must not mutate self._history — it builds fresh
        dicts so a downstream provider translation can't leak back."""
        history = [
            {"role": "user", "content": "a"},
            {"role": "user", "content": "b"},
        ]
        # Take a snapshot of the input for comparison.
        before = [dict(m) for m in history]
        _ = AgentRuntime._coalesce_consecutive_roles(history)
        # Same content, same length after the call.
        assert history == before

    def test_assistant_consecutive_also_merges(self):
        """Symmetric handling for assistant rows (defensive — the
        runtime shouldn't produce these, but the helper shouldn't
        depend on that assumption)."""
        history = [
            {"role": "assistant", "content": "one"},
            {"role": "assistant", "content": "two"},
        ]
        result = AgentRuntime._coalesce_consecutive_roles(history)
        assert result == [
            {"role": "assistant", "content": "one\n\ntwo"},
        ]
