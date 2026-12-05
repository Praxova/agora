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

"""Tests for Phase 4 Prompt 1 adapter infrastructure.

Covers: SourceAdapter lifecycle defaults (poll() raises, start/stop no-op),
AdapterConfigLoader directory scanning + filtering, the Dispatcher's
``adapter:<name>`` carve-out (pull-poll events invoke adapter.poll()
rather than publishing to the bus), and the new feature flags.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import os
from pathlib import Path
from typing import Any

import pytest

from agora.core.adapter_config import AdapterConfig, AdapterConfigLoader
from agora.core.agent_executions import AgentExecutionManager
from agora.core.bus import MessageBus
from agora.core.dispatch_rules import DispatchRuleManager
from agora.core.dispatcher import Dispatcher
from agora.core.event_adapter import SourceAdapter
from agora.core.event_log import EventLog
from agora.core.models import (
    AgentConfig,
    EventEnvelope,
    EventProcessingStatus,
    EventSourceType,
)
from agora.core.registry import AgentRegistry


# ---------------------------------------------------------------------------
# Helpers / fixtures
# ---------------------------------------------------------------------------


class _MinimalPullAdapter(SourceAdapter):
    """Concrete pull-mode adapter used for tests. poll() is inherited
    from the base class as a NotImplementedError raiser until overridden."""
    source_type = EventSourceType.EMAIL
    name = "test-adapter"
    mode = "pull"

    def ingest(self, raw_payload: Any) -> EventEnvelope:
        return EventEnvelope(
            source_type=self.source_type,
            source_instance="test",
        )


class _CountingPullAdapter(SourceAdapter):
    """Pull-mode adapter that records every poll() call."""
    source_type = EventSourceType.EMAIL
    name = "test-adapter"
    mode = "pull"

    def __init__(self):
        self.poll_calls = 0

    def ingest(self, raw_payload: Any) -> EventEnvelope:  # pragma: no cover
        return EventEnvelope(
            source_type=self.source_type,
            source_instance="test",
        )

    async def poll(self, event_log: EventLog) -> int:
        self.poll_calls += 1
        return 0


def _enable_dispatcher(monkeypatch) -> None:
    monkeypatch.setenv("AGORA_ENABLE_DISPATCHER", "1")
    from agora.core import config as config_module
    importlib.reload(config_module)


@pytest.fixture(autouse=True)
def reset_flags_after_test(monkeypatch):
    yield
    monkeypatch.delenv("AGORA_ENABLE_DISPATCHER", raising=False)
    monkeypatch.delenv("AGORA_ENABLE_EMAIL_ADAPTER", raising=False)
    monkeypatch.delenv("AGORA_ENABLE_DISCORD_ADAPTER", raising=False)
    monkeypatch.delenv("AGORA_ENABLE_WEBHOOK_ADAPTER", raising=False)
    from agora.core import config as config_module
    importlib.reload(config_module)


@pytest.fixture
def event_log(db):
    return EventLog(db)


@pytest.fixture
def bus(db):
    return MessageBus(db)


@pytest.fixture
def dispatch_rules(db):
    return DispatchRuleManager(db)


@pytest.fixture
def executions(db):
    return AgentExecutionManager(db)


@pytest.fixture
async def registry(db):
    return AgentRegistry(db)


async def _wait_for_status_change(
    db, event_id: str, *, timeout: float = 5.0,
) -> str:
    deadline = asyncio.get_event_loop().time() + timeout
    row = None
    while asyncio.get_event_loop().time() < deadline:
        row = await db.fetchrow(
            "SELECT processing_status FROM event_log WHERE event_id = $1",
            event_id,
        )
        if row and row["processing_status"] != "received":
            return row["processing_status"]
        await asyncio.sleep(0.05)
    return row["processing_status"] if row else "missing"


# ---------------------------------------------------------------------------
# 1. SourceAdapter defaults
# ---------------------------------------------------------------------------


class TestSourceAdapterDefaults:
    async def test_poll_raises_not_implemented_by_default(self):
        adapter = _MinimalPullAdapter()
        with pytest.raises(NotImplementedError):
            await adapter.poll(event_log=None)  # type: ignore[arg-type]

    async def test_start_and_stop_are_noops_by_default(self):
        adapter = _MinimalPullAdapter()
        # Neither raises; both return None.
        assert await adapter.start() is None
        assert await adapter.stop() is None
        # stop() remains safe to call even though start() did nothing.
        assert await adapter.stop() is None


# ---------------------------------------------------------------------------
# 2. AdapterConfigLoader
# ---------------------------------------------------------------------------


class TestAdapterConfigLoader:
    def _write_yaml(self, path: Path, content: str) -> None:
        path.write_text(content, encoding="utf-8")

    def test_loads_enabled_config(self, tmp_path, monkeypatch):
        monkeypatch.setenv("AGORA_TEST_FLAG_A", "1")
        self._write_yaml(tmp_path / "a.yaml", """
adapter_type: email
enabled: true
source_instance: a@example.com
feature_flag_env: AGORA_TEST_FLAG_A
settings:
  poll_interval: 60
""")
        configs = AdapterConfigLoader.load_all(tmp_path)
        assert len(configs) == 1
        cfg = configs[0]
        assert cfg.adapter_type == "email"
        assert cfg.source_instance == "a@example.com"
        assert cfg.feature_flag_env == "AGORA_TEST_FLAG_A"
        assert cfg.settings == {"poll_interval": 60}

    def test_skips_disabled(self, tmp_path, monkeypatch):
        monkeypatch.setenv("AGORA_TEST_FLAG_DISABLED", "1")
        self._write_yaml(tmp_path / "off.yaml", """
adapter_type: email
enabled: false
source_instance: off@example.com
feature_flag_env: AGORA_TEST_FLAG_DISABLED
""")
        configs = AdapterConfigLoader.load_all(tmp_path)
        assert configs == []

    def test_skips_unset_feature_flag(self, tmp_path, monkeypatch):
        monkeypatch.delenv("AGORA_TEST_FLAG_MISSING", raising=False)
        self._write_yaml(tmp_path / "gated.yaml", """
adapter_type: email
enabled: true
source_instance: gated@example.com
feature_flag_env: AGORA_TEST_FLAG_MISSING
""")
        configs = AdapterConfigLoader.load_all(tmp_path)
        assert configs == []

    def test_non_yaml_files_ignored(self, tmp_path, monkeypatch):
        monkeypatch.setenv("AGORA_TEST_FLAG_C", "1")
        # Non-YAML junk
        (tmp_path / "README.md").write_text("not a config", encoding="utf-8")
        (tmp_path / ".gitkeep").write_text("", encoding="utf-8")
        # One valid YAML
        self._write_yaml(tmp_path / "c.yaml", """
adapter_type: discord
enabled: true
source_instance: channel-42
feature_flag_env: AGORA_TEST_FLAG_C
""")
        configs = AdapterConfigLoader.load_all(tmp_path)
        assert len(configs) == 1
        assert configs[0].adapter_type == "discord"

    def test_malformed_yaml_is_skipped_not_raised(self, tmp_path, monkeypatch):
        monkeypatch.setenv("AGORA_TEST_FLAG_GOOD", "1")
        self._write_yaml(tmp_path / "bad.yaml", "adapter_type: [unclosed")
        self._write_yaml(tmp_path / "good.yaml", """
adapter_type: webhook
enabled: true
source_instance: /hooks/github
feature_flag_env: AGORA_TEST_FLAG_GOOD
""")
        configs = AdapterConfigLoader.load_all(tmp_path)
        assert len(configs) == 1
        assert configs[0].adapter_type == "webhook"

    def test_missing_directory_returns_empty(self, tmp_path):
        configs = AdapterConfigLoader.load_all(tmp_path / "does-not-exist")
        assert configs == []


# ---------------------------------------------------------------------------
# 3. Dispatcher ``adapter:<name>`` carve-out
# ---------------------------------------------------------------------------


class TestDispatcherAdapterCarveOut:
    async def test_pull_adapter_poll_invoked_and_no_bus_message(
        self, db, event_log, bus, registry, dispatch_rules, executions,
        monkeypatch,
    ):
        _enable_dispatcher(monkeypatch)

        adapter = _CountingPullAdapter()
        dispatcher = Dispatcher(
            db=db,
            event_log=event_log,
            bus=bus,
            registry=registry,
            dispatch_rules=dispatch_rules,
            executions=executions,
            poll_interval=0.2,
            adapters={adapter.name: adapter},
        )

        envelope = await event_log.insert(EventEnvelope(
            source_type=EventSourceType.SCHEDULE,
            source_instance="poll-test",
            intended_agent=f"adapter:{adapter.name}",
        ))

        try:
            await dispatcher.start()
            status = await _wait_for_status_change(db, envelope.event_id)
        finally:
            await dispatcher.stop()

        assert status == "processed"
        assert adapter.poll_calls == 1

        # No bus message published — the carve-out short-circuits the
        # routing path entirely.
        bus_count = await db.fetchval("SELECT COUNT(*) FROM bus_messages")
        assert bus_count == 0

        # Metadata records the adapter and the ingested count.
        row = await db.fetchrow(
            "SELECT metadata FROM event_log WHERE event_id = $1",
            envelope.event_id,
        )
        meta = json.loads(row["metadata"])
        assert meta["adapter_name"] == adapter.name
        assert meta["adapter_ingested_count"] == 0

    async def test_unregistered_adapter_marks_ignored(
        self, db, event_log, bus, registry, dispatch_rules, executions,
        monkeypatch,
    ):
        _enable_dispatcher(monkeypatch)
        dispatcher = Dispatcher(
            db=db,
            event_log=event_log,
            bus=bus,
            registry=registry,
            dispatch_rules=dispatch_rules,
            executions=executions,
            poll_interval=0.2,
            adapters={},
        )
        envelope = await event_log.insert(EventEnvelope(
            source_type=EventSourceType.SCHEDULE,
            source_instance="poll-test",
            intended_agent="adapter:missing",
        ))

        try:
            await dispatcher.start()
            status = await _wait_for_status_change(db, envelope.event_id)
        finally:
            await dispatcher.stop()

        assert status == "ignored"
        row = await db.fetchrow(
            "SELECT metadata FROM event_log WHERE event_id = $1",
            envelope.event_id,
        )
        meta = json.loads(row["metadata"])
        assert meta["ignored_reason"] == "adapter_not_registered"
        assert meta["adapter_name"] == "missing"

        # No bus message.
        bus_count = await db.fetchval("SELECT COUNT(*) FROM bus_messages")
        assert bus_count == 0

    async def test_non_adapter_events_still_route_normally(
        self, db, event_log, bus, registry, dispatch_rules, executions,
        monkeypatch,
    ):
        """Sanity: events without an adapter: prefix still route via the
        normal rule-based path. Prevents the carve-out from leaking."""
        _enable_dispatcher(monkeypatch)
        # Register a real agent and a matching rule.
        await registry.register(AgentConfig(
            agent_id="routed-agent",
            name="routed-agent",
            description="d",
            capabilities=["testing"],
            system_prompt="s",
        ))
        await dispatch_rules.create(
            source_type=EventSourceType.EMAIL, agent_id="routed-agent",
        )

        adapter = _CountingPullAdapter()
        dispatcher = Dispatcher(
            db=db,
            event_log=event_log,
            bus=bus,
            registry=registry,
            dispatch_rules=dispatch_rules,
            executions=executions,
            poll_interval=0.2,
            adapters={adapter.name: adapter},
        )
        envelope = await event_log.insert(EventEnvelope(
            source_type=EventSourceType.EMAIL,
            source_instance="ceo@x.com",
        ))

        try:
            await dispatcher.start()
            status = await _wait_for_status_change(db, envelope.event_id)
        finally:
            await dispatcher.stop()

        assert status == "dispatched"
        # Adapter's poll() was NOT called for this non-adapter event.
        assert adapter.poll_calls == 0
        # And a bus message was published.
        bus_rows = await db.fetch(
            "SELECT * FROM bus_messages WHERE target_agent = $1",
            "routed-agent",
        )
        assert len(bus_rows) == 1


# ---------------------------------------------------------------------------
# 4. Feature flags
# ---------------------------------------------------------------------------


class TestAdapterFeatureFlags:
    def test_email_adapter_flag_defaults_false(self, monkeypatch):
        monkeypatch.delenv("AGORA_ENABLE_EMAIL_ADAPTER", raising=False)
        from agora.core import config as config_module
        reloaded = importlib.reload(config_module)
        assert reloaded.ENABLE_EMAIL_ADAPTER is False
        assert reloaded.paths.enable_email_adapter is False

    def test_email_adapter_flag_on_when_env_is_1(self, monkeypatch):
        monkeypatch.setenv("AGORA_ENABLE_EMAIL_ADAPTER", "1")
        from agora.core import config as config_module
        reloaded = importlib.reload(config_module)
        assert reloaded.ENABLE_EMAIL_ADAPTER is True
        assert reloaded.paths.enable_email_adapter is True

    def test_discord_and_webhook_flags_present(self):
        from agora.core import config as config_module
        assert hasattr(config_module, "ENABLE_DISCORD_ADAPTER")
        assert hasattr(config_module, "ENABLE_WEBHOOK_ADAPTER")
        assert hasattr(config_module.paths, "enable_discord_adapter")
        assert hasattr(config_module.paths, "enable_webhook_adapter")

    def test_adapters_config_dir_path_exists(self):
        from agora.core import config as config_module
        assert config_module.ADAPTERS_CONFIG_DIR.exists()
        assert config_module.paths.adapters_config_dir == (
            config_module.ADAPTERS_CONFIG_DIR
        )
