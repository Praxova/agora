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

"""Tests for TriageRuleManager, TriageRuleLoader, and the ENABLE_TRIAGE
feature flag (Phase 5, Prompt 1).
"""

from __future__ import annotations

import asyncio
import importlib
from pathlib import Path

import pytest

from agora.core.models import EventSourceType, TriageRule
from agora.core.triage_rules import TriageRuleLoader, TriageRuleManager


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def manager(db):
    return TriageRuleManager(db)


def _write_yaml(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")


# ---------------------------------------------------------------------------
# CRUD
# ---------------------------------------------------------------------------


class TestCreate:
    async def test_basic(self, manager):
        r = await manager.create(
            source_type=EventSourceType.DISCORD,
            target_agent="bluewriter-em",
        )
        assert isinstance(r, TriageRule)
        assert r.source_type == EventSourceType.DISCORD
        assert r.source_instance is None
        assert r.target_agent == "bluewriter-em"
        assert r.classification_prompt == ""
        assert r.forward_threshold == "moderate"
        assert r.active is True

    async def test_full_options(self, manager):
        r = await manager.create(
            source_type=EventSourceType.EMAIL,
            target_agent="triage-agent",
            source_instance="ceo@example.com",
            classification_prompt="Forward anything that mentions a contract.",
            forward_threshold="strict",
            active=False,
            notes="VIP inbox rule",
        )
        assert r.source_instance == "ceo@example.com"
        assert r.classification_prompt.startswith("Forward anything")
        assert r.forward_threshold == "strict"
        assert r.active is False
        assert r.notes == "VIP inbox rule"


class TestGetAndList:
    async def test_get_unknown_returns_none(self, manager):
        assert await manager.get("does-not-exist") is None

    async def test_get_round_trips(self, manager):
        r = await manager.create(
            source_type=EventSourceType.DISCORD,
            target_agent="bluewriter-em",
            source_instance="chan-1",
            classification_prompt="forward testers",
        )
        fetched = await manager.get(r.rule_id)
        assert fetched is not None
        assert fetched.source_instance == "chan-1"
        assert fetched.classification_prompt == "forward testers"

    async def test_list_all_ordered(self, manager):
        await manager.create(
            source_type=EventSourceType.EMAIL,
            target_agent="email-triage",
        )
        await asyncio.sleep(0.01)
        await manager.create(
            source_type=EventSourceType.DISCORD,
            target_agent="bluewriter-em",
        )
        await asyncio.sleep(0.01)
        await manager.create(
            source_type=EventSourceType.EMAIL,
            target_agent="email-triage-2",
            source_instance="b",
        )
        rows = await manager.list_all()
        keys = [(r.source_type, r.target_agent) for r in rows]
        # source_type ASC: discord < email; within email, created_at ASC
        assert keys == [
            ("discord", "bluewriter-em"),
            ("email", "email-triage"),
            ("email", "email-triage-2"),
        ]

    async def test_list_active_only(self, manager):
        on = await manager.create(
            source_type=EventSourceType.DISCORD, target_agent="on",
        )
        off = await manager.create(
            source_type=EventSourceType.DISCORD, target_agent="off", active=False,
        )
        items = await manager.list_all(active_only=True)
        assert {r.rule_id for r in items} == {on.rule_id}


class TestUpdate:
    async def test_partial_update_preserves_other_fields(self, manager):
        r = await manager.create(
            source_type=EventSourceType.DISCORD,
            target_agent="orig",
            classification_prompt="orig prompt",
            notes="orig notes",
        )
        before_updated = r.updated_at
        await asyncio.sleep(0.01)
        updated = await manager.update(
            r.rule_id, target_agent="renamed",
        )
        assert updated is not None
        assert updated.target_agent == "renamed"
        # Unchanged
        assert updated.classification_prompt == "orig prompt"
        assert updated.notes == "orig notes"
        assert updated.active is True
        assert updated.updated_at > before_updated

    async def test_toggle_active(self, manager):
        r = await manager.create(
            source_type=EventSourceType.DISCORD, target_agent="a",
        )
        updated = await manager.update(r.rule_id, active=False)
        assert updated.active is False
        updated2 = await manager.update(r.rule_id, active=True)
        assert updated2.active is True

    async def test_unknown_id_returns_none(self, manager):
        assert await manager.update("nope", target_agent="x") is None


class TestDelete:
    async def test_delete_success(self, manager):
        r = await manager.create(
            source_type=EventSourceType.DISCORD, target_agent="a",
        )
        assert await manager.delete(r.rule_id) is True
        assert await manager.get(r.rule_id) is None

    async def test_unknown_returns_false(self, manager):
        assert await manager.delete("does-not-exist") is False


# ---------------------------------------------------------------------------
# find_match
# ---------------------------------------------------------------------------


class TestFindMatch:
    async def _seed(self, manager):
        exact = await manager.create(
            source_type=EventSourceType.DISCORD,
            source_instance="chan-1",
            target_agent="exact-agent",
        )
        await asyncio.sleep(0.005)
        typewide = await manager.create(
            source_type=EventSourceType.DISCORD,
            target_agent="typewide-agent",
        )
        return exact, typewide

    async def test_exact_beats_type_wide(self, manager):
        exact, _ = await self._seed(manager)
        found = await manager.find_match(EventSourceType.DISCORD, "chan-1")
        assert found is not None
        assert found.rule_id == exact.rule_id

    async def test_type_wide_fallback(self, manager):
        _, typewide = await self._seed(manager)
        found = await manager.find_match(EventSourceType.DISCORD, "other")
        assert found is not None
        assert found.rule_id == typewide.rule_id

    async def test_inactive_skipped(self, manager):
        exact, _ = await self._seed(manager)
        await manager.update(exact.rule_id, active=False)
        # Inactive exact rule — type-wide fallback takes over for the
        # same instance.
        found = await manager.find_match(EventSourceType.DISCORD, "chan-1")
        assert found is not None
        assert found.target_agent == "typewide-agent"

    async def test_no_rules_returns_none(self, manager):
        assert await manager.find_match(
            EventSourceType.EMAIL, "anything@example.com",
        ) is None

    async def test_type_wide_deleted_exact_still_wins_on_key(self, manager):
        exact, typewide = await self._seed(manager)
        await manager.delete(typewide.rule_id)
        # Exact still matches on its own key.
        assert (await manager.find_match(
            EventSourceType.DISCORD, "chan-1",
        )).rule_id == exact.rule_id
        # Other instance under the same source_type → None now.
        assert await manager.find_match(
            EventSourceType.DISCORD, "chan-2",
        ) is None

    async def test_exact_tie_broken_by_created_at(self, manager):
        # Two exact-match rules on the same (type, instance); the earlier
        # one wins per created_at ASC.
        first = await manager.create(
            source_type=EventSourceType.DISCORD,
            source_instance="chan-1",
            target_agent="first",
        )
        await asyncio.sleep(0.01)
        await manager.create(
            source_type=EventSourceType.DISCORD,
            source_instance="chan-1",
            target_agent="second",
        )
        found = await manager.find_match(EventSourceType.DISCORD, "chan-1")
        assert found.rule_id == first.rule_id


# ---------------------------------------------------------------------------
# upsert_by_natural_key
# ---------------------------------------------------------------------------


class TestUpsertByNaturalKey:
    async def test_insert_then_update(self, manager):
        first = await manager.upsert_by_natural_key(
            source_type=EventSourceType.DISCORD,
            source_instance="chan-1",
            target_agent="v1",
            notes="initial",
        )
        assert first.target_agent == "v1"
        assert first.notes == "initial"

        await asyncio.sleep(0.01)
        second = await manager.upsert_by_natural_key(
            source_type=EventSourceType.DISCORD,
            source_instance="chan-1",
            target_agent="v2",
            notes="updated",
        )
        # Same rule_id — it's an update, not a new row.
        assert second.rule_id == first.rule_id
        assert second.target_agent == "v2"
        assert second.notes == "updated"
        assert second.updated_at > first.updated_at

        rows = await manager.list_all()
        assert len(rows) == 1

    async def test_null_vs_non_null_are_distinct_keys(self, manager):
        typewide = await manager.upsert_by_natural_key(
            source_type=EventSourceType.DISCORD,
            source_instance=None,
            target_agent="type-wide",
        )
        exact = await manager.upsert_by_natural_key(
            source_type=EventSourceType.DISCORD,
            source_instance="foo",
            target_agent="exact",
        )
        assert typewide.rule_id != exact.rule_id
        rows = await manager.list_all()
        assert len(rows) == 2

    async def test_active_flag_roundtrip(self, manager):
        r = await manager.upsert_by_natural_key(
            source_type=EventSourceType.DISCORD,
            source_instance="chan-1",
            target_agent="a",
            active=False,
        )
        assert r.active is False
        r2 = await manager.upsert_by_natural_key(
            source_type=EventSourceType.DISCORD,
            source_instance="chan-1",
            target_agent="a",
            active=True,
        )
        assert r2.rule_id == r.rule_id
        assert r2.active is True


# ---------------------------------------------------------------------------
# TriageRuleLoader
# ---------------------------------------------------------------------------


class TestLoader:
    async def test_single_rule_file(self, manager, tmp_path):
        _write_yaml(tmp_path / "one.yaml", """
source_type: discord
source_instance: chan-1
target_agent: bluewriter-em
classification_prompt: |
  forward testers, drop bots
""")
        loaded = await TriageRuleLoader.load_all(manager, tmp_path)
        assert len(loaded) == 1
        assert loaded[0].source_instance == "chan-1"
        assert loaded[0].target_agent == "bluewriter-em"
        assert "forward testers" in loaded[0].classification_prompt

    async def test_multi_rule_file(self, manager, tmp_path):
        _write_yaml(tmp_path / "multi.yaml", """
rules:
  - source_type: discord
    source_instance: chan-a
    target_agent: a-em
  - source_type: discord
    source_instance: chan-b
    target_agent: b-em
""")
        loaded = await TriageRuleLoader.load_all(manager, tmp_path)
        assert len(loaded) == 2
        instances = {r.source_instance for r in loaded}
        assert instances == {"chan-a", "chan-b"}

    async def test_malformed_plus_valid(self, manager, tmp_path):
        _write_yaml(tmp_path / "bad.yaml", "source_type: [unterminated")
        _write_yaml(tmp_path / "good.yaml", """
source_type: discord
source_instance: chan-ok
target_agent: ok-em
""")
        loaded = await TriageRuleLoader.load_all(manager, tmp_path)
        assert len(loaded) == 1
        assert loaded[0].source_instance == "chan-ok"

    async def test_missing_directory(self, manager, tmp_path):
        missing = tmp_path / "does-not-exist"
        loaded = await TriageRuleLoader.load_all(manager, missing)
        assert loaded == []

    async def test_converges_but_does_not_delete(self, manager, tmp_path):
        # Seed a rule in the DB that is NOT present in any YAML file.
        existing = await manager.create(
            source_type=EventSourceType.DISCORD,
            source_instance="db-only",
            target_agent="db-only-em",
        )
        # Load from an empty directory.
        loaded = await TriageRuleLoader.load_all(manager, tmp_path)
        assert loaded == []
        # The DB-only rule is still present.
        still = await manager.get(existing.rule_id)
        assert still is not None
        assert still.target_agent == "db-only-em"

    async def test_non_yaml_files_ignored(self, manager, tmp_path):
        (tmp_path / "README.md").write_text("not a rule", encoding="utf-8")
        (tmp_path / ".gitkeep").write_text("", encoding="utf-8")
        _write_yaml(tmp_path / "one.yaml", """
source_type: discord
source_instance: chan-1
target_agent: bluewriter-em
""")
        loaded = await TriageRuleLoader.load_all(manager, tmp_path)
        assert len(loaded) == 1

    async def test_unknown_source_type_skipped(self, manager, tmp_path):
        _write_yaml(tmp_path / "bad.yaml", """
source_type: pigeon
source_instance: chan-1
target_agent: bluewriter-em
""")
        loaded = await TriageRuleLoader.load_all(manager, tmp_path)
        assert loaded == []

    async def test_missing_required_field_skipped(self, manager, tmp_path):
        _write_yaml(tmp_path / "bad.yaml", """
source_type: discord
# target_agent missing
""")
        loaded = await TriageRuleLoader.load_all(manager, tmp_path)
        assert loaded == []

    async def test_load_twice_upserts_not_duplicates(self, manager, tmp_path):
        _write_yaml(tmp_path / "one.yaml", """
source_type: discord
source_instance: chan-1
target_agent: v1
""")
        await TriageRuleLoader.load_all(manager, tmp_path)
        # Edit the YAML and reload.
        _write_yaml(tmp_path / "one.yaml", """
source_type: discord
source_instance: chan-1
target_agent: v2
""")
        await TriageRuleLoader.load_all(manager, tmp_path)
        rows = await manager.list_all()
        assert len(rows) == 1
        assert rows[0].target_agent == "v2"


# ---------------------------------------------------------------------------
# Feature flag
# ---------------------------------------------------------------------------


class TestEnableTriageFlag:
    def test_defaults_false(self, monkeypatch):
        monkeypatch.delenv("AGORA_ENABLE_TRIAGE", raising=False)
        from agora.core import config as config_module
        reloaded = importlib.reload(config_module)
        assert reloaded.ENABLE_TRIAGE is False
        assert reloaded.paths.enable_triage is False

    def test_enabled_when_env_is_1(self, monkeypatch):
        monkeypatch.setenv("AGORA_ENABLE_TRIAGE", "1")
        from agora.core import config as config_module
        reloaded = importlib.reload(config_module)
        assert reloaded.ENABLE_TRIAGE is True
        assert reloaded.paths.enable_triage is True

    def test_other_values_false(self, monkeypatch):
        monkeypatch.setenv("AGORA_ENABLE_TRIAGE", "true")
        from agora.core import config as config_module
        reloaded = importlib.reload(config_module)
        assert reloaded.ENABLE_TRIAGE is False

    def test_timeout_defaults_to_60(self, monkeypatch):
        monkeypatch.delenv("AGORA_TRIAGE_TIMEOUT_SECONDS", raising=False)
        from agora.core import config as config_module
        reloaded = importlib.reload(config_module)
        assert reloaded.TRIAGE_TIMEOUT_SECONDS == 60.0
        assert reloaded.paths.triage_timeout_seconds == 60.0

    def test_timeout_overridable(self, monkeypatch):
        monkeypatch.setenv("AGORA_TRIAGE_TIMEOUT_SECONDS", "45")
        from agora.core import config as config_module
        reloaded = importlib.reload(config_module)
        assert reloaded.TRIAGE_TIMEOUT_SECONDS == 45.0

    def test_triage_rules_config_dir_exists_as_path(self):
        from agora.core import config as config_module
        # The directory is created as part of this phase's seed.
        assert config_module.TRIAGE_RULES_CONFIG_DIR.exists()
        assert (
            config_module.paths.triage_rules_config_dir
            == config_module.TRIAGE_RULES_CONFIG_DIR
        )


# ---------------------------------------------------------------------------
# Core-package export
# ---------------------------------------------------------------------------


def test_triage_rule_importable_from_agora_core():
    from agora.core import TriageRule as Exported
    assert Exported is TriageRule
