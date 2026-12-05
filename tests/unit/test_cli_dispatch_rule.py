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

"""Tests for the `agora dispatch-rule` CLI command group (daemon-host
brief, Unit 2).

Mirrors ``test_cli_schedule.py`` in structure and depth:

  - CliRunner-driven invocations offloaded to a worker thread so
    ``run_async`` can construct its own loop.
  - ``point_cli_at_test_db`` autouse fixture reroutes the CLI's
    ``_load_system`` to the test DB and short-circuits agent-YAML
    loading for hermetic runs.
  - ``TestList`` / ``TestAdd`` / ``TestRemove`` / ``TestEnableDisable``
    parallel structure.

Extra coverage specific to this group:

  - NULL-vs-empty source_instance distinction: the matcher
    (dispatch_rules.route_event) treats a NULL source_instance as a
    type-wide match at lower precedence than exact. The ``add``
    command MUST pass ``None`` (not empty string) when the flag is
    omitted; a persistence-side assertion pins that contract.
  - Unknown-agent warning is non-fatal — a rule can legitimately
    reference an agent that will be loaded later.
"""

from __future__ import annotations

import asyncio

import pytest
from click.testing import CliRunner

from agora.cli import main as cli_main
from agora.core.dispatch_rules import DispatchRuleManager
from agora.core.models import EventSourceType

from tests.conftest import TEST_DATABASE_URL


async def _invoke(runner, args: list[str]):
    """Run CliRunner.invoke on a worker thread — same pattern as
    ``test_cli_schedule::_invoke``. The Click callback calls
    ``run_async(coro) → asyncio.run(coro)``, which requires no
    event loop on the current thread."""
    return await asyncio.to_thread(runner.invoke, cli_main.cli, args)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def point_cli_at_test_db(monkeypatch):
    """Route CliRunner invocations to the test database + short-circuit
    agent loading. Also: install a fake registry whose ``get`` returns
    a truthy sentinel for a fixed set of agent IDs so the ``add``
    command's ``registry.get(agent) is None`` check can be exercised
    both ways (known agent → no warning, unknown → warning printed)."""
    monkeypatch.setattr(cli_main, "DATABASE_URL", TEST_DATABASE_URL)

    from rich.console import Console
    monkeypatch.setattr(cli_main, "console", Console(width=300))

    from agora.core.bus import MessageBus
    from agora.core.database import Database

    class _FakeRegistry:
        """Registry stub. ``get`` returns an object for ids in
        ``_known``, None otherwise. Enough for the CLI's warn path."""

        _known = {"dev-ops", "consult-claude", "tool-proxy"}

        def get(self, agent_id: str):
            return object() if agent_id in self._known else None

    async def _fake_load_system():
        db = Database(TEST_DATABASE_URL)
        await db.connect()
        return db, _FakeRegistry(), MessageBus(db)

    monkeypatch.setattr(cli_main, "_load_system", _fake_load_system)


@pytest.fixture
def runner():
    return CliRunner()


async def _seed_rule(db, **overrides):
    """Create a rule in the test DB with reasonable defaults."""
    mgr = DispatchRuleManager(db)
    kwargs = {
        "source_type": overrides.pop("source_type", EventSourceType.SCHEDULE),
        "agent_id": overrides.pop("agent_id", "dev-ops"),
    }
    kwargs.update(overrides)
    return await mgr.create(**kwargs)


# ---------------------------------------------------------------------------
# list
# ---------------------------------------------------------------------------


class TestList:
    async def test_empty(self, db, runner):
        result = await _invoke(runner, ["dispatch-rule", "list"])
        assert result.exit_code == 0, result.output
        assert "No dispatch rules configured" in result.output

    async def test_two_rules_render_source_and_agent(self, db, runner):
        await _seed_rule(
            db, source_instance="alpha-heartbeat", agent_id="dev-ops",
        )
        await _seed_rule(
            db, source_instance="zeta-heartbeat", agent_id="tool-proxy",
        )

        result = await _invoke(runner, ["dispatch-rule", "list"])
        assert result.exit_code == 0, result.output
        assert "alpha-heartbeat" in result.output
        assert "zeta-heartbeat" in result.output
        assert "dev-ops" in result.output
        assert "tool-proxy" in result.output

    async def test_null_source_instance_renders_as_star(self, db, runner):
        """Type-wide rule (source_instance=None) must render as
        ``type:*`` so the operator can distinguish it from an exact
        ``type:instance`` rule at a glance."""
        await _seed_rule(
            db, source_instance=None, agent_id="dev-ops",
        )

        result = await _invoke(runner, ["dispatch-rule", "list"])
        assert result.exit_code == 0, result.output
        assert "schedule:*" in result.output

    async def test_active_only_filters_inactive(self, db, runner):
        await _seed_rule(
            db, source_instance="keep-on", agent_id="dev-ops",
        )
        await _seed_rule(
            db, source_instance="gone-off", agent_id="dev-ops",
            active=False,
        )

        result = await _invoke(
            runner, ["dispatch-rule", "list", "--active-only"],
        )
        assert result.exit_code == 0, result.output
        assert "keep-on" in result.output
        assert "gone-off" not in result.output


# ---------------------------------------------------------------------------
# add
# ---------------------------------------------------------------------------


class TestAdd:
    async def test_valid_exact_rule(self, db, runner):
        result = await _invoke(runner, [
            "dispatch-rule", "add",
            "--source-type", "schedule",
            "--source-instance", "hourly-poll",
            "--agent", "dev-ops",
        ])
        assert result.exit_code == 0, result.output
        assert "Created dispatch rule" in result.output
        assert "schedule:hourly-poll → dev-ops" in result.output

        mgr = DispatchRuleManager(db)
        rows = await mgr.list_all()
        assert len(rows) == 1
        assert rows[0].source_instance == "hourly-poll"
        assert rows[0].agent_id == "dev-ops"
        assert rows[0].active is True
        assert rows[0].priority == 100

    async def test_omitting_source_instance_persists_null(self, db, runner):
        """Load-bearing NULL contract: the ``add`` command must pass
        Python ``None`` (not empty string) to the manager so the
        column persists NULL. The matcher distinguishes NULL from
        '' — a type-wide rule needs NULL to be picked up as such."""
        result = await _invoke(runner, [
            "dispatch-rule", "add",
            "--source-type", "schedule",
            # NO --source-instance flag
            "--agent", "dev-ops",
        ])
        assert result.exit_code == 0, result.output
        assert "schedule:* → dev-ops" in result.output

        # Assert against Postgres directly — a bug that stored ''
        # would look identical in the CLI output but break matching.
        row = await db.fetchrow(
            "SELECT source_instance FROM dispatch_rules LIMIT 1"
        )
        assert row["source_instance"] is None, (
            "expected NULL source_instance, got "
            f"{row['source_instance']!r}"
        )

    async def test_priority_and_notes_flags_forward(self, db, runner):
        result = await _invoke(runner, [
            "dispatch-rule", "add",
            "--source-type", "email",
            "--source-instance", "ops@example.com",
            "--agent", "dev-ops",
            "--priority", "50",
            "--notes", "high-priority ops route",
        ])
        assert result.exit_code == 0, result.output

        mgr = DispatchRuleManager(db)
        rows = await mgr.list_all()
        assert rows[0].priority == 50
        assert rows[0].notes == "high-priority ops route"

    async def test_inactive_flag_persists_active_false(self, db, runner):
        result = await _invoke(runner, [
            "dispatch-rule", "add",
            "--source-type", "schedule",
            "--source-instance", "staged",
            "--agent", "dev-ops",
            "--inactive",
        ])
        assert result.exit_code == 0, result.output

        mgr = DispatchRuleManager(db)
        rows = await mgr.list_all()
        assert rows[0].active is False

    async def test_unknown_agent_warns_but_still_creates(self, db, runner):
        """The dispatcher never registry-validates rule targets, so a
        typo silently no-routes at fire time. The CLI's only guard is
        this warning — non-fatal, but loud."""
        result = await _invoke(runner, [
            "dispatch-rule", "add",
            "--source-type", "schedule",
            "--source-instance", "typo",
            "--agent", "dev-op",   # typo — missing s
        ])
        assert result.exit_code == 0, result.output
        assert "Warning" in result.output
        assert "not in the registry" in result.output

        # Rule was still created.
        mgr = DispatchRuleManager(db)
        rows = await mgr.list_all()
        assert len(rows) == 1
        assert rows[0].agent_id == "dev-op"

    async def test_known_agent_does_not_warn(self, db, runner):
        result = await _invoke(runner, [
            "dispatch-rule", "add",
            "--source-type", "schedule",
            "--source-instance", "known",
            "--agent", "dev-ops",   # in fake registry's _known set
        ])
        assert result.exit_code == 0, result.output
        assert "Warning" not in result.output

    async def test_invalid_source_type_rejected_by_click(self, db, runner):
        """Click.Choice enforces the enum. A bogus value should exit
        non-zero before touching the DB."""
        result = await _invoke(runner, [
            "dispatch-rule", "add",
            "--source-type", "not-a-source",
            "--agent", "dev-ops",
        ])
        assert result.exit_code != 0

        mgr = DispatchRuleManager(db)
        assert await mgr.list_all() == []


# ---------------------------------------------------------------------------
# remove
# ---------------------------------------------------------------------------


class TestRemove:
    async def test_by_full_id(self, db, runner):
        r = await _seed_rule(db, source_instance="rm-full")
        result = await _invoke(
            runner, ["dispatch-rule", "remove", r.rule_id],
        )
        assert result.exit_code == 0, result.output
        assert "Deleted dispatch rule" in result.output

        mgr = DispatchRuleManager(db)
        assert await mgr.get(r.rule_id) is None

    async def test_by_unique_8char_prefix(self, db, runner):
        r = await _seed_rule(db, source_instance="rm-prefix")
        result = await _invoke(
            runner, ["dispatch-rule", "remove", r.rule_id[:8]],
        )
        assert result.exit_code == 0, result.output
        mgr = DispatchRuleManager(db)
        assert await mgr.get(r.rule_id) is None

    async def test_ambiguous_prefix(self, db, runner):
        """Empty prefix matches all rows → the resolver reports
        Ambiguous. Same pattern as test_cli_schedule."""
        mgr = DispatchRuleManager(db)
        a = await _seed_rule(db, source_instance="amb-a")
        b = await _seed_rule(db, source_instance="amb-b")

        result = await _invoke(
            runner, ["dispatch-rule", "remove", ""],
        )
        assert result.exit_code != 0, result.output
        assert "Ambiguous prefix" in result.output

        # Nothing deleted.
        rows = await mgr.list_all()
        assert {r.rule_id for r in rows} == {a.rule_id, b.rule_id}

    async def test_unknown_prefix(self, db, runner):
        await _seed_rule(db, source_instance="exists")
        result = await _invoke(
            runner, ["dispatch-rule", "remove", "zzzzzzzz"],
        )
        assert result.exit_code != 0, result.output
        assert "No dispatch rule matches" in result.output


# ---------------------------------------------------------------------------
# enable / disable
# ---------------------------------------------------------------------------


class TestEnableDisable:
    async def test_disable_flips_flag(self, db, runner):
        r = await _seed_rule(db, source_instance="en-off")
        result = await _invoke(
            runner, ["dispatch-rule", "disable", r.rule_id],
        )
        assert result.exit_code == 0, result.output
        assert "Disabled dispatch rule" in result.output

        mgr = DispatchRuleManager(db)
        refreshed = await mgr.get(r.rule_id)
        assert refreshed.active is False

    async def test_enable_flips_flag(self, db, runner):
        r = await _seed_rule(db, source_instance="en-on")
        mgr = DispatchRuleManager(db)
        await mgr.update(r.rule_id, active=False)
        disabled = await mgr.get(r.rule_id)
        assert disabled.active is False

        result = await _invoke(
            runner, ["dispatch-rule", "enable", r.rule_id],
        )
        assert result.exit_code == 0, result.output
        assert "Enabled dispatch rule" in result.output

        refreshed = await mgr.get(r.rule_id)
        assert refreshed.active is True

    async def test_disable_unknown_prefix_errors(self, db, runner):
        result = await _invoke(
            runner, ["dispatch-rule", "disable", "zzzzzzzz"],
        )
        assert result.exit_code != 0, result.output
        assert "No dispatch rule matches" in result.output
