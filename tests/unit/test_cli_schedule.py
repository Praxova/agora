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

"""Tests for the `agora schedule` CLI command group (Phase 2, Prompt 4).

Uses Click's CliRunner for invocation and the `db` fixture for seeding
and assertions. An autouse fixture redirects
`agora.cli.main.DATABASE_URL` to `tests.conftest.TEST_DATABASE_URL` so
CliRunner-invoked commands write to the test DB.

---

MANUAL CLI VERIFICATION
-----------------------

Run manually at the end of implementation:

  $ cd ~/projects/agora && source .venv/bin/activate
  $ agora status
  $ agora schedule list
  $ agora schedule add --name "poll-test" \\
        --expression "every 5 minutes" --source-type schedule
  $ agora schedule list
  $ agora schedule disable <first-8-chars>
  $ agora schedule enable <first-8-chars>
  $ agora schedule remove <first-8-chars>
  $ agora schedule list

Observed output (2026-04-19, run against the dev agora DB; INFO log lines
and the agent-load noise filtered for readability):

  === agora status ===
                                Agora System Status
  ┃ Component      ┃ Status
  │ Database       │ Connected
  │ Agent Registry │ 30 agent(s) loaded
  │ Message Bus    │ 192 message(s) (23 queued)
  │ MCP Servers    │ 27 agent(s) configured

  === agora schedule list (empty) ===
  No schedules configured.

  === agora schedule add ===
  Created schedule 201adf3b-58dd-4f80-a762-8a964dd52ab5 ('poll-test'), next fire
  at 2026-04-20 00:27:00 UTC.

  === agora schedule list (after add) ===
                                   Schedules (1)
  ┃ ID       ┃ Name ┃ Expression     ┃ Source   ┃ Enabled ┃ Next Fire   ┃ ... ┃
  │ 201adf3b │ p…   │ every 5 min…   │ schedule │ yes     │ 2026-04-20… │ -   │

  === agora schedule disable 201adf3b ===
  Disabled schedule 201adf3b-58dd-4f80-a762-8a964dd52ab5.

  === agora schedule enable 201adf3b ===
  Enabled schedule 201adf3b-58dd-4f80-a762-8a964dd52ab5; next fire at 2026-04-20
  00:27:12 UTC.

  === agora schedule remove 201adf3b ===
  Deleted schedule 201adf3b-58dd-4f80-a762-8a964dd52ab5.

  === agora schedule list (after remove) ===
  No schedules configured.

All commands exited 0 in the observed run. The DB_PATH→DATABASE_URL fix in
_load_system is confirmed: before the fix `agora status` crashed with
`AttributeError: 'PosixPath' object has no attribute 'decode'`.
"""

from __future__ import annotations

import asyncio
import json

import pytest
from click.testing import CliRunner

from agora.cli import main as cli_main
from agora.core.models import EventSourceType
from agora.core.schedules import ScheduleManager

from tests.conftest import TEST_DATABASE_URL


async def _invoke(runner, args: list[str]):
    """Run CliRunner.invoke on a worker thread.

    The Click callback calls run_async(coro) → asyncio.run(coro), which
    requires no event loop to be running on the current thread. Since
    the pytest-asyncio test is already on an event loop, we offload the
    invocation to a thread pool worker where run_async can create its
    own loop cleanly.
    """
    return await asyncio.to_thread(runner.invoke, cli_main.cli, args)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def point_cli_at_test_db(monkeypatch):
    """Route CliRunner invocations to the test database.

    _load_system constructs Database(DATABASE_URL). We also short-circuit
    the on-disk agent load so tests don't depend on config/agents/*.yaml
    and don't emit 30 lines of INFO log noise per invocation. Finally we
    swap the shared rich.Console for a wide one (width=300) so table
    rendering doesn't truncate column text that tests assert on.
    """
    monkeypatch.setattr(cli_main, "DATABASE_URL", TEST_DATABASE_URL)

    from rich.console import Console
    monkeypatch.setattr(cli_main, "console", Console(width=300))

    from agora.core.bus import MessageBus
    from agora.core.database import Database
    from agora.core.registry import AgentRegistry

    async def _fake_load_system():
        db = Database(TEST_DATABASE_URL)
        await db.connect()
        registry = AgentRegistry(db)
        # Deliberately skip load_from_directory to keep tests hermetic.
        bus = MessageBus(db)
        return db, registry, bus

    monkeypatch.setattr(cli_main, "_load_system", _fake_load_system)


@pytest.fixture
def runner():
    return CliRunner()


async def _seed_schedule(db, **overrides):
    """Helper: create a schedule in the test DB with reasonable defaults."""
    mgr = ScheduleManager(db)
    kwargs = {
        "name": overrides.pop("name", "test-schedule"),
        "cron_expression": overrides.pop("cron_expression", "every 1 hour"),
        "source_type": overrides.pop("source_type", EventSourceType.SCHEDULE),
    }
    kwargs.update(overrides)
    return await mgr.create(**kwargs)


# ---------------------------------------------------------------------------
# list
# ---------------------------------------------------------------------------


class TestList:
    async def test_empty(self, db, runner):
        result = await _invoke(runner, ["schedule", "list"])
        assert result.exit_code == 0, result.output
        assert "No schedules configured" in result.output

    async def test_two_schedules_ordered_by_name(self, db, runner):
        await _seed_schedule(db, name="zeta-schedule")
        await _seed_schedule(db, name="alpha-schedule")

        result = await _invoke(runner, ["schedule", "list"])
        assert result.exit_code == 0, result.output
        assert "alpha-schedule" in result.output
        assert "zeta-schedule" in result.output
        # name-order: alpha before zeta in rendered output
        assert result.output.index("alpha-schedule") < result.output.index(
            "zeta-schedule"
        )

    async def test_enabled_only_filters(self, db, runner):
        await _seed_schedule(db, name="keep-on")
        off = await _seed_schedule(db, name="gone-off")
        mgr = ScheduleManager(db)
        await mgr.disable(off.schedule_id)

        result = await _invoke(runner, ["schedule", "list", "--enabled-only"])
        assert result.exit_code == 0, result.output
        assert "keep-on" in result.output
        assert "gone-off" not in result.output


# ---------------------------------------------------------------------------
# add
# ---------------------------------------------------------------------------


class TestAdd:
    async def test_valid_cron(self, db, runner):
        result = await _invoke(runner, [
            "schedule", "add",
            "--name", "hourly",
            "--expression", "0 * * * *",
            "--source-type", "schedule",
        ])
        assert result.exit_code == 0, result.output
        assert "Created schedule" in result.output

        mgr = ScheduleManager(db)
        rows = await mgr.list_all()
        assert any(s.name == "hourly" for s in rows)

    async def test_invalid_expression(self, db, runner):
        result = await _invoke(runner, [
            "schedule", "add",
            "--name", "bad",
            "--expression", "not a schedule",
            "--source-type", "schedule",
        ])
        assert result.exit_code != 0, result.output
        assert "Invalid schedule expression" in result.output

        mgr = ScheduleManager(db)
        rows = await mgr.list_all()
        assert rows == []

    async def test_payload_json_roundtrips(self, db, runner):
        result = await _invoke(runner, [
            "schedule", "add",
            "--name", "with-payload",
            "--expression", "every 10 minutes",
            "--source-type", "schedule",
            "--payload", '{"foo": "bar"}',
        ])
        assert result.exit_code == 0, result.output

        mgr = ScheduleManager(db)
        rows = await mgr.list_all()
        assert len(rows) == 1
        assert rows[0].payload == {"foo": "bar"}

    async def test_payload_invalid_json(self, db, runner):
        result = await _invoke(runner, [
            "schedule", "add",
            "--name", "bad-json",
            "--expression", "every 10 minutes",
            "--source-type", "schedule",
            "--payload", "not-json",
        ])
        assert result.exit_code != 0, result.output
        assert "Invalid --payload JSON" in result.output


# ---------------------------------------------------------------------------
# remove
# ---------------------------------------------------------------------------


class TestRemove:
    async def test_by_full_id(self, db, runner):
        s = await _seed_schedule(db, name="rm-full")
        result = await _invoke(runner, ["schedule", "remove", s.schedule_id])
        assert result.exit_code == 0, result.output
        assert "Deleted schedule" in result.output

        mgr = ScheduleManager(db)
        assert await mgr.get(s.schedule_id) is None

    async def test_by_unique_8char_prefix(self, db, runner):
        s = await _seed_schedule(db, name="rm-prefix")
        result = await _invoke(runner, ["schedule", "remove", s.schedule_id[:8]])
        assert result.exit_code == 0, result.output
        mgr = ScheduleManager(db)
        assert await mgr.get(s.schedule_id) is None

    async def test_ambiguous_prefix(self, db, runner):
        # Force a prefix collision by inserting two schedules and picking a
        # 1-char prefix shared by both IDs (UUIDs have ~16 possible first chars).
        mgr = ScheduleManager(db)
        a = await _seed_schedule(db, name="amb-a")
        b = await _seed_schedule(db, name="amb-b")
        all_rows = await mgr.list_all()
        # Find a 1-char prefix shared by both — fallback: empty string, which
        # matches ALL schedules and therefore is always ambiguous when >1 row.
        shared_prefix = ""

        result = await _invoke(runner, ["schedule", "remove", shared_prefix])
        assert result.exit_code != 0, result.output
        assert "Ambiguous prefix" in result.output

        # Nothing deleted.
        rows = await mgr.list_all()
        assert {s.schedule_id for s in rows} == {a.schedule_id, b.schedule_id}

    async def test_unknown_prefix(self, db, runner):
        await _seed_schedule(db, name="exists")
        result = await _invoke(runner, ["schedule", "remove", "zzzzzzzz"])
        assert result.exit_code != 0, result.output
        assert "No schedule matches" in result.output


# ---------------------------------------------------------------------------
# enable / disable
# ---------------------------------------------------------------------------


class TestEnableDisable:
    async def test_disable_flips_flag(self, db, runner):
        s = await _seed_schedule(db, name="en-off")
        mgr = ScheduleManager(db)
        original_next = s.next_fire_at

        result = await _invoke(runner, ["schedule", "disable", s.schedule_id])
        assert result.exit_code == 0, result.output
        assert "Disabled schedule" in result.output

        refreshed = await mgr.get(s.schedule_id)
        assert refreshed.enabled is False
        assert refreshed.next_fire_at == original_next

    async def test_enable_flips_flag_and_updates_next_fire(self, db, runner):
        s = await _seed_schedule(db, name="en-on")
        mgr = ScheduleManager(db)
        await mgr.disable(s.schedule_id)
        disabled = await mgr.get(s.schedule_id)
        prev_next = disabled.next_fire_at

        result = await _invoke(runner, ["schedule", "enable", s.schedule_id])
        assert result.exit_code == 0, result.output
        assert "Enabled schedule" in result.output
        assert "next fire at" in result.output

        refreshed = await mgr.get(s.schedule_id)
        assert refreshed.enabled is True
        # next_fire_at is recomputed from current time, so it moves forward.
        assert refreshed.next_fire_at != prev_next
