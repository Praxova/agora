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

"""Tests for DiscordAdapter (Phase 4, Prompt 3 — corrected in Prompt 5).

All MCP calls are mocked. See the "MCP TOOL SCHEMA CORRECTIONS" block at
the top of ``test_adapter_manager.py`` for the list of changes relative
to the Prompt 3 shape.

Real discord_bridge ``discord_get_messages`` return shape (used here):

    {
        "thread_id": <int>,
        "count": <int>,
        "messages": [
            {"message_id": <int>, "author": <str>, "author_id": <int>,
             "content": <str>, "timestamp": <iso>, "is_bot": <bool>},
            ...
        ]
    }

source_instance on the adapter is the Discord thread ID as a string; the
adapter casts it to int when calling the MCP tool.
"""

from __future__ import annotations

import asyncio
import importlib
import json
from datetime import UTC, datetime
from typing import Any

import pytest

from agora.agents.discord_adapter import DiscordAdapter
from agora.core.agent_executions import AgentExecutionManager
from agora.core.bus import MessageBus
from agora.core.dispatch_rules import DispatchRuleManager
from agora.core.dispatcher import Dispatcher
from agora.core.event_log import EventLog
from agora.core.models import (
    AgentConfig,
    EventEnvelope,
    EventPriority,
    EventSourceType,
)
from agora.core.registry import AgentRegistry


THREAD = "1234567890"     # source_instance form — string representation
THREAD_INT = 1234567890   # what the MCP tool receives


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _wrap_messages(messages: list[dict]) -> dict:
    """Wrap a messages list in the bridge's real response envelope."""
    return {
        "thread_id": THREAD_INT,
        "count": len(messages),
        "messages": messages,
    }


def _make_mcp_caller(*responses):
    """Build an async MCP tool caller that yields successive responses.

    Each entry is either a dict/list (serialised to JSON), a str
    (returned verbatim), or an exception class/instance (raised).
    When the queue is exhausted, the last entry is reused.
    """
    queue: list[Any] = []
    for r in responses:
        if isinstance(r, (str, bytes)) or (
            isinstance(r, type) and issubclass(r, BaseException)
        ) or isinstance(r, BaseException):
            queue.append(r)
        else:
            queue.append(json.dumps(r))

    calls: list[tuple[str, dict]] = []

    async def _call(tool_name: str, args: dict) -> str:
        calls.append((tool_name, args))
        item = queue[0] if len(queue) == 1 else queue.pop(0)
        if isinstance(item, type) and issubclass(item, BaseException):
            raise item("mcp test error")
        if isinstance(item, BaseException):
            raise item
        return item  # str

    _call.calls = calls  # type: ignore[attr-defined]
    return _call


def _msg(
    *,
    id: int,
    content: str = "hi",
    timestamp: str | None = "2026-01-01T10:00:00Z",
    author: str = "alice",
    author_id: int = 42,
    is_bot: bool = False,
) -> dict:
    """Build a message in the real bridge shape."""
    out: dict[str, Any] = {
        "message_id": id,
        "author": author,
        "author_id": author_id,
        "content": content,
        "is_bot": is_bot,
    }
    if timestamp is not None:
        out["timestamp"] = timestamp
    return out


@pytest.fixture
def event_log(db):
    return EventLog(db)


@pytest.fixture
def make_adapter(event_log):
    def _make(mcp_caller, **kwargs):
        return DiscordAdapter(
            source_instance=kwargs.pop("source_instance", THREAD),
            event_log=event_log,
            mcp_tool_caller=mcp_caller,
            poll_interval_seconds=kwargs.pop("poll_interval_seconds", 0.05),
            max_messages_per_poll=kwargs.pop("max_messages_per_poll", 50),
            **kwargs,
        )
    return _make


# ---------------------------------------------------------------------------
# ingest()
# ---------------------------------------------------------------------------


class TestIngest:
    def test_message_id_dedup_key_and_thread_key_is_source_instance(
        self, make_adapter,
    ):
        adapter = make_adapter(_make_mcp_caller(_wrap_messages([])))
        raw = _msg(id=111222333)
        env = adapter.ingest(raw)
        assert env.metadata["source_dedup_key"] == "111222333"
        assert env.thread_key == THREAD
        assert env.source_type == EventSourceType.DISCORD
        assert env.source_instance == THREAD
        assert env.priority == EventPriority.NORMAL
        assert env.payload == raw

    def test_author_string_preserved(self, make_adapter):
        adapter = make_adapter(_make_mcp_caller(_wrap_messages([])))
        env = adapter.ingest(_msg(id=1, author="bob"))
        assert env.metadata["author"] == "bob"

    def test_missing_author_becomes_empty_string(self, make_adapter):
        adapter = make_adapter(_make_mcp_caller(_wrap_messages([])))
        raw = {
            "message_id": 1,
            "content": "hi",
            "author": None,
            "timestamp": "2026-01-01T10:00:00Z",
        }
        env = adapter.ingest(raw)
        assert env.metadata["author"] == ""

    def test_is_bot_flag_preserved(self, make_adapter):
        adapter = make_adapter(_make_mcp_caller(_wrap_messages([])))
        env = adapter.ingest(_msg(id=1, is_bot=True))
        assert env.metadata["is_bot"] is True

    def test_timestamp_parsed_into_origin_at(self, make_adapter):
        adapter = make_adapter(_make_mcp_caller(_wrap_messages([])))
        env = adapter.ingest(_msg(id=1, timestamp="2026-05-20T14:30:00Z"))
        assert env.origin_at == datetime(2026, 5, 20, 14, 30, 0, tzinfo=UTC)


# ---------------------------------------------------------------------------
# Lifecycle
# ---------------------------------------------------------------------------


class TestLifecycle:
    async def test_start_then_stop_no_raises(self, make_adapter):
        adapter = make_adapter(_make_mcp_caller(_wrap_messages([])))
        await adapter.start()
        assert adapter._task is not None
        assert not adapter._task.done()
        await adapter.stop()
        assert adapter._task is None

    async def test_start_is_idempotent(self, make_adapter):
        adapter = make_adapter(_make_mcp_caller(_wrap_messages([])))
        await adapter.start()
        first_task = adapter._task
        await adapter.start()
        assert adapter._task is first_task
        await adapter.stop()

    async def test_stop_without_start_is_safe(self, make_adapter):
        adapter = make_adapter(_make_mcp_caller(_wrap_messages([])))
        await adapter.stop()

    async def test_poll_raises_not_implemented(self, make_adapter, event_log):
        adapter = make_adapter(_make_mcp_caller(_wrap_messages([])))
        with pytest.raises(NotImplementedError):
            await adapter.poll(event_log)


# ---------------------------------------------------------------------------
# _poll_once() — core filtering + dedup
# ---------------------------------------------------------------------------


class TestPollOnce:
    async def test_two_new_messages_inserted_one_skipped(
        self, make_adapter, db,
    ):
        existing_id = 99999999
        mcp = _make_mcp_caller(_wrap_messages([
            _msg(id=existing_id),
            _msg(id=111),
            _msg(id=222),
        ]))
        adapter = make_adapter(mcp)
        adapter._seen_ids.add(str(existing_id))

        inserted = await adapter._poll_once()
        assert inserted == 2

        assert "111" in adapter._seen_ids
        assert "222" in adapter._seen_ids
        assert str(existing_id) in adapter._seen_ids

        count = await db.fetchval(
            "SELECT COUNT(*) FROM event_log WHERE source_type = 'discord'"
        )
        assert count == 2

    async def test_sends_thread_id_as_int(self, make_adapter):
        mcp = _make_mcp_caller(_wrap_messages([]))
        adapter = make_adapter(mcp)
        await adapter._poll_once()
        assert mcp.calls[0] == (
            "discord_get_messages",
            {"thread_id": THREAD_INT, "limit": 50},
        )

    async def test_dedup_via_event_log_when_seen_ids_empty(
        self, make_adapter, db, event_log,
    ):
        snow = "999000111"
        await event_log.insert(EventEnvelope(
            source_type=EventSourceType.DISCORD,
            source_instance=THREAD,
            metadata={"source_dedup_key": snow},
        ))
        mcp = _make_mcp_caller(_wrap_messages([_msg(id=int(snow))]))
        adapter = make_adapter(mcp)

        inserted = await adapter._poll_once()
        assert inserted == 0
        assert snow in adapter._seen_ids

        count = await db.fetchval(
            "SELECT COUNT(*) FROM event_log "
            "WHERE source_type = 'discord' AND source_dedup_key = $1",
            snow,
        )
        assert count == 1

    async def test_mcp_error_caught_by_loop_does_not_crash(
        self, make_adapter, caplog,
    ):
        mcp = _make_mcp_caller(RuntimeError, _wrap_messages([_msg(id=500)]))
        adapter = make_adapter(mcp, poll_interval_seconds=0.05)

        adapter._running = True
        adapter._task = asyncio.ensure_future(adapter._loop())
        try:
            await asyncio.sleep(0.25)
        finally:
            await adapter.stop()

        # Loop survived the RuntimeError and issued a second call.
        assert len(mcp.calls) >= 2

    async def test_empty_list_returns_zero(self, make_adapter):
        adapter = make_adapter(_make_mcp_caller(_wrap_messages([])))
        assert await adapter._poll_once() == 0

    async def test_error_response_object(self, make_adapter):
        adapter = make_adapter(_make_mcp_caller({"error": "rate limited"}))
        assert await adapter._poll_once() == 0

    async def test_bare_list_response_still_accepted(
        self, make_adapter, db,
    ):
        """Safety net: if a future bridge version returns a bare list
        instead of the wrapped dict, the adapter must still cope."""
        mcp = _make_mcp_caller([_msg(id=777)])
        adapter = make_adapter(mcp)
        inserted = await adapter._poll_once()
        assert inserted == 1


# ---------------------------------------------------------------------------
# start() seeds _seen_ids
# ---------------------------------------------------------------------------


class TestSeedOnStart:
    async def test_start_seeds_then_skips_existing_on_first_tick(
        self, make_adapter, db,
    ):
        seeded = [_msg(id=1001), _msg(id=1002), _msg(id=1003)]
        tick1 = seeded + [_msg(id=2001)]
        mcp = _make_mcp_caller(
            _wrap_messages(seeded),
            _wrap_messages(tick1),
        )

        adapter = make_adapter(mcp, poll_interval_seconds=0.05)
        await adapter.start()
        await asyncio.sleep(0.15)
        await adapter.stop()

        count = await db.fetchval(
            "SELECT COUNT(*) FROM event_log WHERE source_type = 'discord'"
        )
        assert count == 1
        assert {"1001", "1002", "1003", "2001"}.issubset(adapter._seen_ids)


# ---------------------------------------------------------------------------
# Dispatcher integration
# ---------------------------------------------------------------------------


def _enable_dispatcher(monkeypatch) -> None:
    monkeypatch.setenv("AGORA_ENABLE_DISPATCHER", "1")
    from agora.core import config as config_module
    importlib.reload(config_module)


@pytest.fixture(autouse=True)
def reset_flag_after_test(monkeypatch):
    yield
    monkeypatch.delenv("AGORA_ENABLE_DISPATCHER", raising=False)
    from agora.core import config as config_module
    importlib.reload(config_module)


async def _wait_for_bus(db, target_agent: str, *, timeout: float = 5.0) -> int:
    deadline = asyncio.get_event_loop().time() + timeout
    count = 0
    while asyncio.get_event_loop().time() < deadline:
        count = int(await db.fetchval(
            "SELECT COUNT(*) FROM bus_messages WHERE target_agent = $1",
            target_agent,
        ) or 0)
        if count > 0:
            return count
        await asyncio.sleep(0.05)
    return count


class TestDispatcherIntegration:
    async def test_ingested_event_reaches_target_agent_via_dispatcher(
        self, db, event_log, make_adapter, monkeypatch,
    ):
        _enable_dispatcher(monkeypatch)

        registry = AgentRegistry(db)
        await registry.register(AgentConfig(
            agent_id="bluewriter-em",
            name="bluewriter-em",
            description="d",
            capabilities=["discord"],
            system_prompt="s",
        ))

        dispatch_rules = DispatchRuleManager(db)
        await dispatch_rules.create(
            source_type=EventSourceType.DISCORD,
            source_instance=THREAD,
            agent_id="bluewriter-em",
        )

        mcp = _make_mcp_caller(
            _wrap_messages([]),
            _wrap_messages([_msg(id=555)]),
        )
        adapter = make_adapter(mcp, poll_interval_seconds=0.05)

        bus = MessageBus(db)
        executions = AgentExecutionManager(db)
        dispatcher = Dispatcher(
            db=db,
            event_log=event_log,
            bus=bus,
            registry=registry,
            dispatch_rules=dispatch_rules,
            executions=executions,
            poll_interval=0.2,
        )
        try:
            await dispatcher.start()
            await adapter.start()
            bus_count = await _wait_for_bus(db, "bluewriter-em")
        finally:
            await adapter.stop()
            await dispatcher.stop()

        assert bus_count == 1
        rows = await db.fetch(
            "SELECT source_agent, correlation_id "
            "FROM bus_messages WHERE target_agent = $1",
            "bluewriter-em",
        )
        assert rows[0]["source_agent"] == "event:discord"
