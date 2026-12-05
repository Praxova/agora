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

"""Tests for AdapterManager + Orchestrator event-system wiring
(Phase 4, Prompt 5).

# MCP TOOL SCHEMA CORRECTIONS (from Phase 4 Prompt 5 inspection)
# -----------------------------------------------------------------
#
# EmailAdapter (corrected):
#   * Assumed tool name was "list_messages"; actual tool name is
#     "list_emails" (microsoft-mcp @ src/microsoft_mcp/tools.py:132).
#   * Argument schema change: assumed {mailbox, since, limit}; actual
#     {account_id, folder="inbox", limit=10, include_body=True}. There
#     is no server-side "since" filter, so the adapter now fetches the
#     latest N messages and filters client-side against the cursor.
#   * Added an `account_id` constructor parameter (MSAL
#     home_account_id, distinct from the human-facing mailbox address
#     that remains as `source_instance`).
#   * Message field remap in ingest():
#       - message_id → id
#       - thread_id → conversationId  (Outlook conversation ID)
#       - sent_at   → receivedDateTime
#       - author.username → from.emailAddress.address (nested)
#   * Cursor format changed from an opaque message id to the ISO-8601
#     `receivedDateTime` of the newest message seen.
#
# DiscordAdapter (corrected):
#   * Assumed tool name was "read_messages"; actual tool name is
#     "discord_get_messages"
#     (services/discord_bridge/mcp_server.py:176).
#   * Argument schema change: assumed {channel_id: str, limit}; actual
#     {thread_id: int, limit: int, after_message_id: int | None}. The
#     adapter now casts its string source_instance to int when calling
#     the MCP tool.
#   * Response is wrapped: the bridge returns
#     `{"thread_id": ..., "count": ..., "messages": [...]}`, not a bare
#     list. The adapter unwraps the messages key (and falls back to a
#     bare list as a safety net).
#   * Message field remap in ingest():
#       - id     → message_id (int, stringified for dedup)
#       - author.username → author (string, not a dict)
#     Also preserves is_bot into metadata.
#
# WebhookAdapter: no corrections (no external MCP server involved).
#
# No corrections needed beyond the two adapters above.
"""

from __future__ import annotations

import importlib
from pathlib import Path
from typing import Any

import pytest

from agora.core.adapter_config import AdapterConfig
from agora.core.adapter_manager import AdapterManager
from agora.core.event_adapter import SourceAdapter
from agora.core.event_log import EventLog
from agora.core.models import EventEnvelope, EventSourceType


# ---------------------------------------------------------------------------
# Mock adapters + stub dispatcher
# ---------------------------------------------------------------------------


class _StubDispatcher:
    """Minimal stand-in for agora.core.dispatcher.Dispatcher.

    AdapterManager only touches ``dispatcher._adapters`` — a bare dict
    is enough for the tests that don't require a live dispatcher loop.
    """

    def __init__(self):
        self._adapters: dict[str, SourceAdapter] = {}


class _MockPullAdapter(SourceAdapter):
    source_type = EventSourceType.EMAIL
    name = "mock-pull"
    mode = "pull"

    def ingest(self, raw_payload: Any) -> EventEnvelope:  # pragma: no cover
        return EventEnvelope(
            source_type=self.source_type,
            source_instance="mock",
        )


class _MockPushAdapter(SourceAdapter):
    source_type = EventSourceType.DISCORD
    name = "mock-push"
    mode = "push"

    def __init__(self):
        self.start_calls = 0
        self.stop_calls = 0

    def ingest(self, raw_payload: Any) -> EventEnvelope:  # pragma: no cover
        return EventEnvelope(
            source_type=self.source_type,
            source_instance="mock",
        )

    async def start(self) -> None:
        self.start_calls += 1

    async def stop(self) -> None:
        self.stop_calls += 1


class _MockMcpManager:
    """Stand-in that records stop() calls."""

    def __init__(self):
        self.stop_calls = 0

    def get_status(self) -> dict[str, Any]:
        return {"connected_servers": 1, "total_tools": 0}

    async def stop(self) -> None:
        self.stop_calls += 1


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _write_yaml(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")


# ---------------------------------------------------------------------------
# 1–3. load_and_start — empty / disabled / pull
# ---------------------------------------------------------------------------


class TestLoadAndStart:
    async def test_empty_dir_loads_nothing(self, db, tmp_path):
        dispatcher = _StubDispatcher()
        mgr = AdapterManager(
            db=db, event_log=EventLog(db),
            dispatcher=dispatcher, config_dir=tmp_path,
        )
        await mgr.load_and_start()
        assert mgr._adapters == {}
        assert dispatcher._adapters == {}

    async def test_disabled_config_skipped(self, db, tmp_path, monkeypatch):
        monkeypatch.setenv("AGORA_TEST_FLAG_X", "1")
        _write_yaml(tmp_path / "disabled.yaml", """
adapter_type: email
enabled: false
source_instance: x@example.com
feature_flag_env: AGORA_TEST_FLAG_X
""")
        dispatcher = _StubDispatcher()
        mgr = AdapterManager(
            db=db, event_log=EventLog(db),
            dispatcher=dispatcher, config_dir=tmp_path,
        )
        await mgr.load_and_start()
        assert mgr._adapters == {}

    async def test_pull_adapter_registered_with_dispatcher_not_started(
        self, db, tmp_path, monkeypatch,
    ):
        """A pull-mode adapter must be registered with the dispatcher
        (for the adapter:<name> carve-out) and must NOT have start()
        called on it."""
        mock_adapter = _MockPullAdapter()

        async def _fake_instantiate(self, config):
            return mock_adapter

        monkeypatch.setattr(
            AdapterManager, "_instantiate", _fake_instantiate,
        )
        monkeypatch.setenv("AGORA_TEST_FLAG_P", "1")
        _write_yaml(tmp_path / "pull.yaml", """
adapter_type: email
enabled: true
source_instance: p@example.com
feature_flag_env: AGORA_TEST_FLAG_P
""")

        dispatcher = _StubDispatcher()
        mgr = AdapterManager(
            db=db, event_log=EventLog(db),
            dispatcher=dispatcher, config_dir=tmp_path,
        )
        await mgr.load_and_start()

        assert dispatcher._adapters == {"mock-pull": mock_adapter}
        assert mgr._adapters == {"mock-pull": mock_adapter}

    async def test_push_adapter_started_not_registered_with_dispatcher(
        self, db, tmp_path, monkeypatch,
    ):
        mock_adapter = _MockPushAdapter()

        async def _fake_instantiate(self, config):
            return mock_adapter

        monkeypatch.setattr(
            AdapterManager, "_instantiate", _fake_instantiate,
        )
        monkeypatch.setenv("AGORA_TEST_FLAG_Q", "1")
        _write_yaml(tmp_path / "push.yaml", """
adapter_type: discord
enabled: true
source_instance: "12345"
feature_flag_env: AGORA_TEST_FLAG_Q
""")

        dispatcher = _StubDispatcher()
        mgr = AdapterManager(
            db=db, event_log=EventLog(db),
            dispatcher=dispatcher, config_dir=tmp_path,
        )
        await mgr.load_and_start()

        # Push adapters are NOT in dispatcher._adapters (they don't use
        # the adapter:<name> carve-out).
        assert dispatcher._adapters == {}
        assert mgr._adapters == {"mock-push": mock_adapter}
        # But start() was called exactly once.
        assert mock_adapter.start_calls == 1

    async def test_instantiate_exception_skips_single_bad_config(
        self, db, tmp_path, monkeypatch,
    ):
        good = _MockPullAdapter()

        async def _fake_instantiate(self, config):
            if config.source_instance == "bad":
                raise RuntimeError("boom")
            return good

        monkeypatch.setattr(
            AdapterManager, "_instantiate", _fake_instantiate,
        )
        monkeypatch.setenv("AGORA_TEST_FLAG_Z", "1")
        _write_yaml(tmp_path / "bad.yaml", """
adapter_type: email
enabled: true
source_instance: bad
feature_flag_env: AGORA_TEST_FLAG_Z
""")
        _write_yaml(tmp_path / "good.yaml", """
adapter_type: email
enabled: true
source_instance: good
feature_flag_env: AGORA_TEST_FLAG_Z
""")
        dispatcher = _StubDispatcher()
        mgr = AdapterManager(
            db=db, event_log=EventLog(db),
            dispatcher=dispatcher, config_dir=tmp_path,
        )
        await mgr.load_and_start()
        # One good adapter loaded; the bad one was logged+skipped.
        assert list(mgr._adapters.keys()) == ["mock-pull"]


# ---------------------------------------------------------------------------
# 5–7. stop() behaviour
# ---------------------------------------------------------------------------


class TestStop:
    async def test_stop_calls_push_adapter_stop(self, db):
        dispatcher = _StubDispatcher()
        mgr = AdapterManager(
            db=db, event_log=EventLog(db), dispatcher=dispatcher,
        )
        push = _MockPushAdapter()
        mgr._adapters["mock-push"] = push
        await mgr.stop()
        assert push.stop_calls == 1
        assert mgr._adapters == {}

    async def test_stop_calls_mcp_manager_stop(self, db):
        dispatcher = _StubDispatcher()
        mgr = AdapterManager(
            db=db, event_log=EventLog(db), dispatcher=dispatcher,
        )
        mcp = _MockMcpManager()
        mgr._mcp_managers["email"] = mcp
        await mgr.stop()
        assert mcp.stop_calls == 1
        assert mgr._mcp_managers == {}

    async def test_stop_clears_pull_adapters_from_dispatcher(self, db):
        dispatcher = _StubDispatcher()
        mgr = AdapterManager(
            db=db, event_log=EventLog(db), dispatcher=dispatcher,
        )
        pull = _MockPullAdapter()
        mgr._adapters["mock-pull"] = pull
        dispatcher._adapters["mock-pull"] = pull
        await mgr.stop()
        assert "mock-pull" not in dispatcher._adapters

    async def test_stop_is_safe_when_no_adapters(self, db):
        dispatcher = _StubDispatcher()
        mgr = AdapterManager(
            db=db, event_log=EventLog(db), dispatcher=dispatcher,
        )
        await mgr.stop()  # no raise


# ---------------------------------------------------------------------------
# 8–10. Orchestrator wiring
# ---------------------------------------------------------------------------


class _FakeOrch:
    """Minimal fake orchestrator surface for wiring tests."""

    def __init__(self, db, registry, bus):
        self.db = db
        self.registry = registry
        self.bus = bus
        self.executions = None
        self.dispatcher = None
        self.adapter_manager = None


@pytest.fixture(autouse=True)
def reset_event_flags(monkeypatch):
    yield
    for v in (
        "AGORA_ENABLE_EVENT_SYSTEM",
        "AGORA_ENABLE_DISPATCHER",
        "AGORA_ENABLE_EMAIL_ADAPTER",
        "AGORA_ENABLE_DISCORD_ADAPTER",
        "AGORA_ENABLE_WEBHOOK_ADAPTER",
    ):
        monkeypatch.delenv(v, raising=False)
    from agora.core import config as config_module
    importlib.reload(config_module)


class TestOrchestratorWiring:
    async def test_start_adapters_noop_without_event_system(
        self, db, monkeypatch,
    ):
        monkeypatch.delenv("AGORA_ENABLE_EVENT_SYSTEM", raising=False)
        from agora.core import config as config_module
        importlib.reload(config_module)

        from agora.core.bus import MessageBus
        from agora.core.orchestrator import Orchestrator
        from agora.core.registry import AgentRegistry

        registry = AgentRegistry(db)
        bus = MessageBus(db)
        orch = Orchestrator(db=db, registry=registry, bus=bus)

        dispatcher = _StubDispatcher()
        await orch.start_adapters(dispatcher)
        assert orch.adapter_manager is None

    async def test_start_event_system_noop_without_event_system(
        self, db, monkeypatch,
    ):
        monkeypatch.delenv("AGORA_ENABLE_EVENT_SYSTEM", raising=False)
        from agora.core import config as config_module
        importlib.reload(config_module)

        from agora.core.bus import MessageBus
        from agora.core.orchestrator import Orchestrator
        from agora.core.registry import AgentRegistry

        registry = AgentRegistry(db)
        bus = MessageBus(db)
        orch = Orchestrator(db=db, registry=registry, bus=bus)

        await orch.start_event_system()
        assert orch.dispatcher is None
        assert orch.adapter_manager is None

    async def test_release_all_stops_adapter_manager_and_dispatcher(
        self, db,
    ):
        from agora.core.bus import MessageBus
        from agora.core.orchestrator import Orchestrator
        from agora.core.registry import AgentRegistry

        registry = AgentRegistry(db)
        bus = MessageBus(db)
        orch = Orchestrator(db=db, registry=registry, bus=bus)

        class _TrackingAdapterMgr:
            def __init__(self):
                self.stop_calls = 0

            async def stop(self):
                self.stop_calls += 1

        class _TrackingDispatcher:
            def __init__(self):
                self.stop_calls = 0

            async def stop(self):
                self.stop_calls += 1

        fake_am = _TrackingAdapterMgr()
        fake_disp = _TrackingDispatcher()
        orch.adapter_manager = fake_am
        orch.dispatcher = fake_disp

        await orch.release_all()
        assert fake_am.stop_calls == 1
        assert fake_disp.stop_calls == 1
        assert orch.adapter_manager is None
        assert orch.dispatcher is None

    async def test_get_status_includes_adapters(self, db):
        from agora.core.bus import MessageBus
        from agora.core.orchestrator import Orchestrator
        from agora.core.registry import AgentRegistry

        registry = AgentRegistry(db)
        bus = MessageBus(db)
        orch = Orchestrator(db=db, registry=registry, bus=bus)

        # With no adapter_manager: adapters key present and empty.
        status_empty = await orch.get_status()
        assert status_empty["adapters"] == {}

        # With a manager present: surfaced verbatim.
        expected = {"adapters": {"email": {"mode": "pull"}}, "mcp_managers": {}}

        class _FakeAM:
            def get_status(self):
                return expected

        orch.adapter_manager = _FakeAM()
        status_full = await orch.get_status()
        assert status_full["adapters"] == expected


# ---------------------------------------------------------------------------
# 11. AdapterManager.get_status
# ---------------------------------------------------------------------------


class TestGetStatus:
    async def test_summary_shape(self, db):
        dispatcher = _StubDispatcher()
        mgr = AdapterManager(
            db=db, event_log=EventLog(db), dispatcher=dispatcher,
        )
        mgr._adapters["mock-pull"] = _MockPullAdapter()
        mgr._mcp_managers["email"] = _MockMcpManager()
        status = mgr.get_status()
        assert "mock-pull" in status["adapters"]
        assert status["adapters"]["mock-pull"]["mode"] == "pull"
        assert status["adapters"]["mock-pull"]["type"] == "_MockPullAdapter"
        assert "email" in status["mcp_managers"]
