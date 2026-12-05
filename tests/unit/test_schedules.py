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

"""Tests for ScheduleManager and the Schedule model (Phase 2, Prompt 2).

Covers CRUD, enable/disable/record_fire, the missed-fire-skip recompute,
and the ENABLE_SCHEDULER feature flag.
"""

from __future__ import annotations

import asyncio
import importlib
import json
from datetime import UTC, datetime, timedelta

import pytest

from agora.core.models import EventSourceType, Schedule
from agora.core.schedules import ScheduleManager


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def manager(db):
    return ScheduleManager(db)


# ---------------------------------------------------------------------------
# create
# ---------------------------------------------------------------------------


class TestCreate:
    async def test_cron_expression(self, manager):
        now = datetime(2026, 4, 17, 12, 30, 0, tzinfo=UTC)
        s = await manager.create(
            name="hourly",
            cron_expression="0 * * * *",
            source_type=EventSourceType.SCHEDULE,
            now=now,
        )
        assert isinstance(s, Schedule)
        assert s.next_fire_at == datetime(2026, 4, 17, 13, 0, 0, tzinfo=UTC)
        assert s.enabled is True
        assert s.payload == {}

    async def test_interval_spec(self, manager):
        now = datetime(2026, 4, 17, 12, 0, 0, tzinfo=UTC)
        s = await manager.create(
            name="every-15",
            cron_expression="every 15 minutes",
            source_type=EventSourceType.SCHEDULE,
            now=now,
        )
        assert s.next_fire_at == now + timedelta(minutes=15)

    async def test_invalid_expression_no_insert(self, manager):
        before = len(await manager.list_all())
        with pytest.raises(ValueError):
            await manager.create(
                name="bad",
                cron_expression="not a schedule",
                source_type=EventSourceType.SCHEDULE,
            )
        after = len(await manager.list_all())
        assert after == before

    async def test_defaults(self, manager):
        s = await manager.create(
            name="defaults",
            cron_expression="every 1 hour",
            source_type=EventSourceType.SCHEDULE,
        )
        assert s.owner_agent == ""
        assert s.source_instance == ""
        assert s.enabled is True
        assert s.payload == {}


# ---------------------------------------------------------------------------
# get and list_all
# ---------------------------------------------------------------------------


class TestGetAndList:
    async def test_get_unknown_returns_none(self, manager):
        assert await manager.get("does-not-exist") is None

    async def test_get_round_trips(self, manager):
        s = await manager.create(
            name="poll-sn",
            cron_expression="every 5 minutes",
            source_type=EventSourceType.SERVICENOW,
            source_instance="forum-42",
            payload={"channel": "ops", "urgency": "normal"},
            owner_agent="servicenow-agent",
        )
        fetched = await manager.get(s.schedule_id)
        assert fetched is not None
        assert fetched.name == "poll-sn"
        assert fetched.source_type == EventSourceType.SERVICENOW
        assert fetched.source_instance == "forum-42"
        assert fetched.payload == {"channel": "ops", "urgency": "normal"}
        assert fetched.owner_agent == "servicenow-agent"

    async def test_list_all_orders_by_name(self, manager):
        await manager.create(
            name="zeta",
            cron_expression="every 1 hour",
            source_type=EventSourceType.SCHEDULE,
        )
        await manager.create(
            name="alpha",
            cron_expression="every 1 hour",
            source_type=EventSourceType.SCHEDULE,
        )
        await manager.create(
            name="mu",
            cron_expression="every 1 hour",
            source_type=EventSourceType.SCHEDULE,
        )
        items = await manager.list_all()
        names = [s.name for s in items]
        assert names == sorted(names)
        assert names == ["alpha", "mu", "zeta"]

    async def test_list_enabled_only_filters(self, manager):
        s1 = await manager.create(
            name="on", cron_expression="every 1 hour",
            source_type=EventSourceType.SCHEDULE,
        )
        s2 = await manager.create(
            name="off", cron_expression="every 1 hour",
            source_type=EventSourceType.SCHEDULE,
        )
        await manager.disable(s2.schedule_id)
        items = await manager.list_all(enabled_only=True)
        assert {s.schedule_id for s in items} == {s1.schedule_id}


# ---------------------------------------------------------------------------
# update
# ---------------------------------------------------------------------------


class TestUpdate:
    async def test_cron_change_recomputes_next_fire(self, manager):
        now = datetime(2026, 4, 17, 12, 0, 0, tzinfo=UTC)
        s = await manager.create(
            name="u1",
            cron_expression="every 1 hour",
            source_type=EventSourceType.SCHEDULE,
            now=now,
        )
        original_next = s.next_fire_at
        await asyncio.sleep(0)  # let datetime.now(UTC) advance a hair
        updated = await manager.update(
            s.schedule_id, cron_expression="every 5 minutes",
        )
        assert updated is not None
        assert updated.cron_expression == "every 5 minutes"
        assert updated.next_fire_at != original_next
        # New next_fire_at should be within the next 5 minutes + slop
        delta = updated.next_fire_at - datetime.now(UTC)
        assert timedelta(seconds=0) <= delta <= timedelta(minutes=5, seconds=5)

    async def test_non_cron_update_leaves_next_fire(self, manager):
        s = await manager.create(
            name="u2",
            cron_expression="every 1 hour",
            source_type=EventSourceType.SCHEDULE,
        )
        before_next = s.next_fire_at
        updated = await manager.update(
            s.schedule_id,
            name="renamed",
            payload={"foo": "bar"},
            owner_agent="agent-x",
        )
        assert updated is not None
        assert updated.name == "renamed"
        assert updated.payload == {"foo": "bar"}
        assert updated.owner_agent == "agent-x"
        assert updated.next_fire_at == before_next

    async def test_update_unknown_returns_none(self, manager):
        assert await manager.update("nope", name="x") is None

    async def test_updated_at_always_bumps(self, manager):
        s = await manager.create(
            name="u3",
            cron_expression="every 1 hour",
            source_type=EventSourceType.SCHEDULE,
        )
        before = s.updated_at
        # Sleep a touch so the timestamp can advance
        await asyncio.sleep(0.01)
        updated = await manager.update(s.schedule_id, name="u3b")
        assert updated is not None
        assert updated.updated_at > before


# ---------------------------------------------------------------------------
# delete
# ---------------------------------------------------------------------------


class TestDelete:
    async def test_delete_removes_row(self, manager):
        s = await manager.create(
            name="d",
            cron_expression="every 1 hour",
            source_type=EventSourceType.SCHEDULE,
        )
        assert await manager.delete(s.schedule_id) is True
        assert await manager.get(s.schedule_id) is None

    async def test_delete_unknown_returns_false(self, manager):
        assert await manager.delete("does-not-exist") is False


# ---------------------------------------------------------------------------
# enable / disable
# ---------------------------------------------------------------------------


class TestEnableDisable:
    async def test_disable_sets_flag_leaves_next_fire(self, manager):
        s = await manager.create(
            name="e1",
            cron_expression="every 1 hour",
            source_type=EventSourceType.SCHEDULE,
        )
        original_next = s.next_fire_at
        assert await manager.disable(s.schedule_id) is True
        fetched = await manager.get(s.schedule_id)
        assert fetched.enabled is False
        assert fetched.next_fire_at == original_next

    async def test_enable_sets_flag_and_recomputes(self, manager):
        s = await manager.create(
            name="e2",
            cron_expression="every 1 hour",
            source_type=EventSourceType.SCHEDULE,
        )
        await manager.disable(s.schedule_id)
        await asyncio.sleep(0.01)
        assert await manager.enable(s.schedule_id) is True
        fetched = await manager.get(s.schedule_id)
        assert fetched.enabled is True
        # next_fire_at should be roughly an hour from now
        delta = fetched.next_fire_at - datetime.now(UTC)
        assert timedelta(minutes=59) <= delta <= timedelta(hours=1, seconds=5)

    async def test_enable_disable_unknown_returns_false(self, manager):
        assert await manager.enable("nope") is False
        assert await manager.disable("nope") is False


# ---------------------------------------------------------------------------
# record_fire
# ---------------------------------------------------------------------------


class TestRecordFire:
    async def test_updates_fire_timestamps(self, manager):
        s = await manager.create(
            name="r",
            cron_expression="every 1 hour",
            source_type=EventSourceType.SCHEDULE,
            payload={"k": "v"},
        )
        fired_at = datetime(2026, 4, 17, 12, 0, 0, tzinfo=UTC)
        next_at = datetime(2026, 4, 17, 13, 0, 0, tzinfo=UTC)
        await manager.record_fire(s.schedule_id, fired_at, next_at)

        fetched = await manager.get(s.schedule_id)
        assert fetched.last_fired_at == fired_at
        assert fetched.next_fire_at == next_at
        # unchanged fields
        assert fetched.name == s.name
        assert fetched.enabled is True
        assert fetched.payload == {"k": "v"}


# ---------------------------------------------------------------------------
# recompute_next_fire_on_startup
# ---------------------------------------------------------------------------


class TestRecomputeOnStartup:
    async def test_past_enabled_recomputed_future_and_disabled_untouched(
        self, manager, db,
    ):
        now = datetime(2026, 4, 17, 12, 0, 0, tzinfo=UTC)

        # A: enabled, next_fire_at 10 min in the past
        past_a = now - timedelta(minutes=10)
        # B: enabled, next_fire_at 1 hour in the future
        future_b = now + timedelta(hours=1)
        # C: disabled, next_fire_at 10 min in the past
        past_c = now - timedelta(minutes=10)

        # Seed directly via SQL to force past state (create() would set future).
        for sid, name, enabled, nfa in [
            ("sch-a", "a", True, past_a),
            ("sch-b", "b", True, future_b),
            ("sch-c", "c", False, past_c),
        ]:
            await db.execute(
                """
                INSERT INTO schedules (
                    schedule_id, name, cron_expression, source_type,
                    source_instance, payload, enabled,
                    last_fired_at, next_fire_at, owner_agent,
                    created_at, updated_at
                ) VALUES (
                    $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12
                )
                """,
                sid, name, "every 30 minutes", "schedule",
                "", "{}", enabled,
                None, nfa, "", now, now,
            )

        updated = await manager.recompute_next_fire_on_startup(now=now)
        assert updated == 1

        a = await manager.get("sch-a")
        b = await manager.get("sch-b")
        c = await manager.get("sch-c")

        # A was past+enabled -> recomputed forward
        assert a.next_fire_at > now
        # B was future -> unchanged
        assert b.next_fire_at == future_b
        # C was disabled -> unchanged
        assert c.next_fire_at == past_c

    async def test_invalid_expression_skipped_not_aborted(self, manager, db):
        now = datetime(2026, 4, 17, 12, 0, 0, tzinfo=UTC)
        past = now - timedelta(minutes=5)

        # One enabled-past row with a bad expression, one with a good one.
        await db.execute(
            """
            INSERT INTO schedules (
                schedule_id, name, cron_expression, source_type,
                source_instance, payload, enabled,
                last_fired_at, next_fire_at, owner_agent,
                created_at, updated_at
            ) VALUES
                ($1, $2, $3, $4, '', '{}', TRUE, NULL, $5, '', $6, $6),
                ($7, $8, $9, $4, '', '{}', TRUE, NULL, $5, '', $6, $6)
            """,
            "bad-1", "bad", "not a schedule", "schedule", past, now,
            "good-1", "good", "every 1 hour",
        )

        updated = await manager.recompute_next_fire_on_startup(now=now)
        assert updated == 1  # only the good one

        bad = await manager.get("bad-1")
        good = await manager.get("good-1")
        assert bad.next_fire_at == past  # unchanged
        assert good.next_fire_at > now   # recomputed


# ---------------------------------------------------------------------------
# Feature flag
# ---------------------------------------------------------------------------


class TestEnableSchedulerFlag:
    def test_defaults_false_when_env_absent(self, monkeypatch):
        monkeypatch.delenv("AGORA_ENABLE_SCHEDULER", raising=False)
        from agora.core import config as config_module
        reloaded = importlib.reload(config_module)
        assert reloaded.ENABLE_SCHEDULER is False
        assert reloaded.paths.enable_scheduler is False

    def test_enabled_when_env_set_to_1(self, monkeypatch):
        monkeypatch.setenv("AGORA_ENABLE_SCHEDULER", "1")
        from agora.core import config as config_module
        reloaded = importlib.reload(config_module)
        assert reloaded.ENABLE_SCHEDULER is True
        assert reloaded.paths.enable_scheduler is True

    def test_disabled_for_other_values(self, monkeypatch):
        monkeypatch.setenv("AGORA_ENABLE_SCHEDULER", "true")
        from agora.core import config as config_module
        reloaded = importlib.reload(config_module)
        assert reloaded.ENABLE_SCHEDULER is False


# ---------------------------------------------------------------------------
# Core export
# ---------------------------------------------------------------------------


def test_schedule_importable_from_agora_core():
    from agora.core import Schedule as Exported
    assert Exported is Schedule
