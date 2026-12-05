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

"""Manual verification: Scheduler restart behavior (Section 5.7 missed-fire-skip).

Acceptance criterion from Section 11.3:
  "Restart Agora mid-schedule; verify no duplicate fires and no missed-fire
   replay."

This script simulates a restart by stopping and recreating the Scheduler
with a gap of "real downtime" in between. Counts events before/after the
restart and compares against the replay scenario.

Run from the project root with the venv active:
    AGORA_ENABLE_SCHEDULER=1 python scripts/manual_test_scheduler_restart.py
"""

from __future__ import annotations

import asyncio
import os

# Enable the scheduler before importing agora modules (config is read once).
os.environ.setdefault("AGORA_ENABLE_SCHEDULER", "1")

from agora.core import config  # noqa: E402  (env var set first)
from agora.core.database import Database  # noqa: E402
from agora.core.event_log import EventLog  # noqa: E402
from agora.core.models import EventSourceType  # noqa: E402
from agora.core.scheduler import Scheduler  # noqa: E402
from agora.core.schedules import ScheduleManager  # noqa: E402


TEST_SOURCE_INSTANCE = "scheduler-restart-manual-test"


async def _count_events(db: Database) -> int:
    return await db.fetchval(
        "SELECT COUNT(*) FROM event_log WHERE source_instance = $1",
        TEST_SOURCE_INSTANCE,
    )


async def main() -> None:
    # Use the default production-ish DSN unless overridden.
    db = Database()
    await db.connect()

    try:
        # Preconditions
        print(f"ENABLE_SCHEDULER = {config.ENABLE_SCHEDULER}")
        assert config.ENABLE_SCHEDULER, "set AGORA_ENABLE_SCHEDULER=1"

        # 1. Clean previous runs.
        await db.execute(
            "DELETE FROM event_log WHERE source_instance = $1",
            TEST_SOURCE_INSTANCE,
        )
        # Also clean any stale schedule rows from previous runs.
        await db.execute(
            "DELETE FROM schedules WHERE source_instance = $1",
            TEST_SOURCE_INSTANCE,
        )

        # 2. Create the schedule.
        sm = ScheduleManager(db)
        schedule = await sm.create(
            name="restart-test",
            cron_expression="every 10 seconds",
            source_type=EventSourceType.SCHEDULE,
            source_instance=TEST_SOURCE_INSTANCE,
        )
        print(
            f"Created schedule {schedule.schedule_id[:8]} "
            f"next_fire_at={schedule.next_fire_at.isoformat()}"
        )

        event_log = EventLog(db)

        # 3. First run (~25 s, expect 2-3 fires).
        sch1 = Scheduler(db, event_log, sm, poll_interval=0.5)
        await sch1.start()
        print("[phase 1] scheduler started; sleeping 25s...")
        await asyncio.sleep(25.0)
        await sch1.stop()
        pre_count = await _count_events(db)
        print(f"[phase 1] stopped. pre-downtime event count = {pre_count}")

        # 4. Downtime (30 s — 3 fires missed in a naive catch-up world).
        print("[downtime] sleeping 30s (simulating real downtime)...")
        await asyncio.sleep(30.0)

        mid_count = await _count_events(db)
        assert mid_count == pre_count, (
            f"unexpected events during downtime: {pre_count} -> {mid_count}"
        )

        # 5. Restart (~25 s, expect 2-3 more fires with NO replay).
        sch2 = Scheduler(db, event_log, sm, poll_interval=0.5)
        await sch2.start()
        print("[phase 2] scheduler restarted; sleeping 25s...")
        await asyncio.sleep(25.0)
        await sch2.stop()
        post_count = await _count_events(db)
        delta = post_count - pre_count
        print(f"[phase 2] stopped. post-restart event count = {post_count}")

        # 6. Report.
        print("---")
        print(f"Pre-downtime count  : {pre_count}")
        print(f"Post-restart count  : {post_count}")
        print(f"Delta (phase 2 fires): {delta}")
        print("Expected delta: 2 or 3 (one fire per ~10s of uptime).")
        print("If delta is 5-6, the scheduler replayed missed fires (BUG).")
        if 2 <= delta <= 4:
            print("RESULT: OK — no replay observed.")
        else:
            print("RESULT: SUSPECT — delta outside expected range.")

        # Cleanup
        await db.execute(
            "DELETE FROM event_log WHERE source_instance = $1",
            TEST_SOURCE_INSTANCE,
        )
        await db.execute(
            "DELETE FROM schedules WHERE source_instance = $1",
            TEST_SOURCE_INSTANCE,
        )

    finally:
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
