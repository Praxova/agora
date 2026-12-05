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

"""Tests for the Scheduler background loop (Phase 2, Prompt 3).

Covers feature-flag gating, envelope construction, the integration test
from Section 11.3 (compressed), FOR UPDATE SKIP LOCKED concurrency,
per-schedule failure isolation, and the missed-fire-skip policy on startup.

---

MANUAL RESTART VERIFICATION
---------------------------

Section 11.3 calls out a manual test:
  "Restart Agora mid-schedule; verify no duplicate fires and no missed-fire
   replay."

The script at scripts/manual_test_scheduler_restart.py simulates a restart
(start → 25s → stop → 30s downtime → start → 25s → stop) with a schedule
of "every 10 seconds". A well-behaved scheduler fires ~2-3 times in each
uptime window; replay would produce ~5-6 fires in the second window.

Observed output (2026-04-17, run against the production-ish agora DB):

  ENABLE_SCHEDULER = True
  Created schedule 4ad88e4a next_fire_at=2026-04-19T23:57:33.887450+00:00
  [phase 1] scheduler started; sleeping 25s...
  [phase 1] stopped. pre-downtime event count = 2
  [downtime] sleeping 30s (simulating real downtime)...
  [phase 2] scheduler restarted; sleeping 25s...
  [phase 2] stopped. post-restart event count = 4
  ---
  Pre-downtime count  : 2
  Post-restart count  : 4
  Delta (phase 2 fires): 2
  Expected delta: 2 or 3 (one fire per ~10s of uptime).
  If delta is 5-6, the scheduler replayed missed fires (BUG).
  RESULT: OK — no replay observed.
"""

from __future__ import annotations

import asyncio
import importlib
import json
from datetime import UTC, datetime, timedelta

import pytest

from agora.core.event_log import EventLog
from agora.core.models import EventSourceType, Schedule
from agora.core.scheduler import Scheduler
from agora.core.schedules import ScheduleManager


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def schedule_manager(db):
    return ScheduleManager(db)


@pytest.fixture
def event_log(db):
    return EventLog(db)


@pytest.fixture
def scheduler(db, event_log, schedule_manager):
    return Scheduler(db, event_log, schedule_manager, poll_interval=0.5)


def _enable_scheduler(monkeypatch) -> None:
    """Set AGORA_ENABLE_SCHEDULER=1 and reload agora.core.config.

    Tests that need the loop to actually run call this at the top and
    then import/construct the Scheduler. Because Scheduler reads
    config.ENABLE_SCHEDULER dynamically (via `from agora.core import
    config`), reloading the module is sufficient.
    """
    monkeypatch.setenv("AGORA_ENABLE_SCHEDULER", "1")
    from agora.core import config as config_module
    importlib.reload(config_module)


def _disable_scheduler(monkeypatch) -> None:
    monkeypatch.delenv("AGORA_ENABLE_SCHEDULER", raising=False)
    from agora.core import config as config_module
    importlib.reload(config_module)


@pytest.fixture(autouse=True)
def reset_flag_after_test(monkeypatch):
    """Ensure AGORA_ENABLE_SCHEDULER is cleared and config is reloaded
    after every test, regardless of what the test did."""
    yield
    monkeypatch.delenv("AGORA_ENABLE_SCHEDULER", raising=False)
    from agora.core import config as config_module
    importlib.reload(config_module)


# ---------------------------------------------------------------------------
# 1. Feature-flag gating
# ---------------------------------------------------------------------------


class TestFeatureFlag:
    async def test_start_noop_when_disabled(self, scheduler, monkeypatch):
        _disable_scheduler(monkeypatch)
        await scheduler.start()
        assert scheduler._task is None
        # stop() must be safe to call even when start() was a no-op.
        await scheduler.stop()

    async def test_start_spawns_when_enabled(
        self, db, event_log, schedule_manager, monkeypatch,
    ):
        _enable_scheduler(monkeypatch)
        sch = Scheduler(db, event_log, schedule_manager, poll_interval=0.5)
        try:
            await sch.start()
            assert sch._task is not None
            assert not sch._task.done()
        finally:
            await sch.stop()


# ---------------------------------------------------------------------------
# 2. Envelope construction — pure, no DB
# ---------------------------------------------------------------------------


class TestConstructEnvelope:
    def test_fields_populated(self):
        fired_at = datetime(2026, 4, 17, 12, 0, 0, tzinfo=UTC)
        schedule = Schedule(
            schedule_id="sch-1",
            name="poll-sn",
            cron_expression="every 5 minutes",
            source_type=EventSourceType.SERVICENOW,
            source_instance="forum-42",
            payload={"channel": "ops"},
            next_fire_at=fired_at,
        )
        env = Scheduler._construct_envelope(schedule, fired_at)
        assert env.source_type == EventSourceType.SERVICENOW
        assert env.source_instance == "forum-42"
        assert env.received_at == fired_at
        assert env.origin_at == fired_at
        assert env.payload == {"channel": "ops"}
        assert env.metadata["schedule_id"] == "sch-1"
        assert env.metadata["schedule_name"] == "poll-sn"
        assert env.metadata["source_dedup_key"] == (
            f"schedule:sch-1:{fired_at.isoformat()}"
        )

    def test_source_instance_defaults_to_name(self):
        fired_at = datetime(2026, 4, 17, 12, 0, 0, tzinfo=UTC)
        schedule = Schedule(
            schedule_id="sch-2",
            name="morning-digest",
            cron_expression="0 8 * * *",
            source_type=EventSourceType.SCHEDULE,
            source_instance="",
            next_fire_at=fired_at,
        )
        env = Scheduler._construct_envelope(schedule, fired_at)
        assert env.source_instance == "morning-digest"

    def test_payload_is_deep_copied(self):
        fired_at = datetime(2026, 4, 17, 12, 0, 0, tzinfo=UTC)
        nested = {"outer": {"inner": [1, 2]}}
        schedule = Schedule(
            schedule_id="sch-3",
            name="x",
            cron_expression="every 1 hour",
            source_type=EventSourceType.SCHEDULE,
            payload=nested,
            next_fire_at=fired_at,
        )
        env = Scheduler._construct_envelope(schedule, fired_at)
        env.payload["outer"]["inner"].append(3)
        assert nested["outer"]["inner"] == [1, 2]


# ---------------------------------------------------------------------------
# 3. Integration — schedule fires ~3 times over 6.5s
#
# Section 11.3 literal requirement: 1-minute interval × 3 minutes = exactly 3
# events. Compressed for CI to 2-second interval × 6.5 seconds, with a
# tolerance of 2-4 events. If the reviewer prefers the literal design test,
# change cron_expression to "every 1 minute", the sleep to 180s, and the
# tolerance to exactly 3.
# ---------------------------------------------------------------------------


class TestIntegrationFireCount:
    async def test_fires_expected_count_over_window(
        self, db, event_log, schedule_manager, monkeypatch,
    ):
        _enable_scheduler(monkeypatch)

        sched = await schedule_manager.create(
            name="integration-fire",
            cron_expression="every 2 seconds",
            source_type=EventSourceType.SCHEDULE,
            source_instance="integration-fire-test",
        )
        sch = Scheduler(db, event_log, schedule_manager, poll_interval=0.5)
        try:
            await sch.start()
            await asyncio.sleep(6.5)
        finally:
            await sch.stop()

        count = await db.fetchval(
            "SELECT COUNT(*) FROM event_log WHERE source_instance = $1",
            "integration-fire-test",
        )
        assert 2 <= count <= 4, f"expected 2..4 events, got {count}"

        # Verify dedup keys have the expected shape.
        rows = await db.fetch(
            "SELECT metadata FROM event_log WHERE source_instance = $1",
            "integration-fire-test",
        )
        for row in rows:
            meta = json.loads(row["metadata"])
            assert meta["schedule_id"] == sched.schedule_id
            assert meta["source_dedup_key"].startswith(
                f"schedule:{sched.schedule_id}:"
            )


# ---------------------------------------------------------------------------
# 4. Concurrency — FOR UPDATE SKIP LOCKED prevents double-fire
# ---------------------------------------------------------------------------


class TestConcurrency:
    async def test_two_schedulers_do_not_double_fire(
        self, db, event_log, schedule_manager, monkeypatch,
    ):
        _enable_scheduler(monkeypatch)

        await schedule_manager.create(
            name="concurrency-fire",
            cron_expression="every 2 seconds",
            source_type=EventSourceType.SCHEDULE,
            source_instance="concurrency-fire-test",
        )
        sch_a = Scheduler(db, event_log, schedule_manager, poll_interval=0.3)
        sch_b = Scheduler(db, event_log, schedule_manager, poll_interval=0.3)
        try:
            await sch_a.start()
            await sch_b.start()
            await asyncio.sleep(5.0)
        finally:
            await sch_a.stop()
            await sch_b.stop()

        count = await db.fetchval(
            "SELECT COUNT(*) FROM event_log WHERE source_instance = $1",
            "concurrency-fire-test",
        )
        # A single scheduler over 5s at "every 2 seconds" fires at most 3
        # times. Double-firing would push us to 4+. Accept 1..3.
        assert count <= 3, (
            f"Two schedulers produced {count} events — double-fire suspected. "
            "FOR UPDATE SKIP LOCKED is not holding."
        )
        assert count >= 1


# ---------------------------------------------------------------------------
# 5. Failure isolation
# ---------------------------------------------------------------------------


class TestFailureIsolation:
    async def test_one_raising_schedule_does_not_kill_tick(
        self, db, event_log, schedule_manager, monkeypatch,
    ):
        # Put two schedules in the past so both are due on the next tick.
        past = datetime.now(UTC) - timedelta(seconds=30)
        a = await schedule_manager.create(
            name="schedule-a",
            cron_expression="every 2 seconds",
            source_type=EventSourceType.SCHEDULE,
            source_instance="iso-a",
            now=past,
        )
        b = await schedule_manager.create(
            name="schedule-b",
            cron_expression="every 2 seconds",
            source_type=EventSourceType.SCHEDULE,
            source_instance="iso-b",
            now=past,
        )
        # Force both next_fire_at into the past so _tick picks them up now.
        await db.execute(
            "UPDATE schedules SET next_fire_at = $1 WHERE schedule_id = ANY($2)",
            past, [a.schedule_id, b.schedule_id],
        )

        scheduler = Scheduler(
            db, event_log, schedule_manager, poll_interval=0.5,
        )

        def patched_construct_envelope(schedule, fired_at):
            if schedule.schedule_id == a.schedule_id:
                raise RuntimeError("forced failure on schedule A")
            return Scheduler._construct_envelope(schedule, fired_at)

        # Instance attribute shadows the class staticmethod via self.__dict__.
        scheduler._construct_envelope = patched_construct_envelope

        # One tick should process both rows without raising.
        fired = await scheduler._tick()
        # Only B was actually fired; A's attempt was caught and logged.
        assert fired == 1

        count_a = await db.fetchval(
            "SELECT COUNT(*) FROM event_log WHERE source_instance = $1", "iso-a",
        )
        count_b = await db.fetchval(
            "SELECT COUNT(*) FROM event_log WHERE source_instance = $1", "iso-b",
        )
        assert count_a == 0
        assert count_b == 1

        # A's next_fire_at was NOT advanced (failed fires leave it alone),
        # so a subsequent tick would pick it up again.
        a_fetched = await schedule_manager.get(a.schedule_id)
        assert a_fetched.next_fire_at <= datetime.now(UTC)


# ---------------------------------------------------------------------------
# 6. Missed-fire-skip on startup
# ---------------------------------------------------------------------------


class TestMissedFireSkipOnStartup:
    async def test_no_replay_after_startup_recompute(
        self, db, event_log, schedule_manager, monkeypatch,
    ):
        _enable_scheduler(monkeypatch)

        now = datetime.now(UTC)
        past = now - timedelta(minutes=10)

        # Seed directly via SQL to force a past next_fire_at.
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
            "missed-1", "missed-test", "every 30 minutes", "schedule",
            "missed-test-instance", "{}", True, None, past, "", now, now,
        )

        sch = Scheduler(db, event_log, schedule_manager, poll_interval=0.5)
        try:
            await sch.start()
            # Give the spawned loop a moment to not fire anything.
            await asyncio.sleep(0.2)
        finally:
            await sch.stop()

        fetched = await schedule_manager.get("missed-1")
        assert fetched is not None
        assert fetched.next_fire_at > now, (
            "recompute_next_fire_on_startup did not push next_fire_at forward"
        )

        # NO events should exist for the missed interval (no replay).
        count = await db.fetchval(
            "SELECT COUNT(*) FROM event_log WHERE source_instance = $1",
            "missed-test-instance",
        )
        assert count == 0, f"unexpected replay: {count} events"
