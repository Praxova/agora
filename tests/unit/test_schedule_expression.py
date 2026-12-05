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

"""Tests for the schedule expression parser (Phase 2, Prompt 1).

Pure pytest, no DB fixtures. Covers interval specs, cron expressions,
DST-boundary invariance, and error cases.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest

from agora.core.schedule_expression import compute_next_fire


# ---------------------------------------------------------------------------
# Interval specs
# ---------------------------------------------------------------------------


class TestIntervalSpecs:
    def test_every_15_minutes(self):
        base = datetime(2026, 4, 17, 12, 0, 0, tzinfo=UTC)
        result = compute_next_fire("every 15 minutes", base)
        assert result == base + timedelta(minutes=15)

    def test_singular_units(self):
        base = datetime(2026, 4, 17, 12, 0, 0, tzinfo=UTC)
        assert compute_next_fire("every 1 second", base) == base + timedelta(seconds=1)
        assert compute_next_fire("every 1 minute", base) == base + timedelta(minutes=1)
        assert compute_next_fire("every 1 hour", base) == base + timedelta(hours=1)
        assert compute_next_fire("every 1 day", base) == base + timedelta(days=1)

    def test_plural_units(self):
        base = datetime(2026, 4, 17, 12, 0, 0, tzinfo=UTC)
        assert compute_next_fire("every 30 seconds", base) == base + timedelta(seconds=30)
        assert compute_next_fire("every 2 hours", base) == base + timedelta(hours=2)
        assert compute_next_fire("every 5 days", base) == base + timedelta(days=5)

    def test_mixed_case(self):
        base = datetime(2026, 4, 17, 12, 0, 0, tzinfo=UTC)
        assert compute_next_fire("EVERY 5 Minutes", base) == base + timedelta(minutes=5)
        assert compute_next_fire("Every 2 HOURS", base) == base + timedelta(hours=2)

    def test_whitespace_tolerated(self):
        base = datetime(2026, 4, 17, 12, 0, 0, tzinfo=UTC)
        assert compute_next_fire("  every 5 minutes  ", base) == base + timedelta(minutes=5)
        assert compute_next_fire("every  5  minutes", base) == base + timedelta(minutes=5)

    def test_zero_n_rejected(self):
        base = datetime(2026, 4, 17, 12, 0, 0, tzinfo=UTC)
        with pytest.raises(ValueError, match="N must be positive"):
            compute_next_fire("every 0 minutes", base)

    def test_returns_utc_aware(self):
        base = datetime(2026, 4, 17, 12, 0, 0, tzinfo=UTC)
        result = compute_next_fire("every 1 hour", base)
        assert result.tzinfo is not None
        assert result.utcoffset() == timedelta(0)


# ---------------------------------------------------------------------------
# Cron expressions
# ---------------------------------------------------------------------------


class TestCronExpressions:
    def test_top_of_hour(self):
        base = datetime(2026, 4, 17, 12, 30, 0, tzinfo=UTC)
        result = compute_next_fire("0 * * * *", base)
        assert result == datetime(2026, 4, 17, 13, 0, 0, tzinfo=UTC)

    def test_every_5_minutes_cron(self):
        base = datetime(2026, 4, 17, 12, 2, 0, tzinfo=UTC)
        result = compute_next_fire("*/5 * * * *", base)
        assert result == datetime(2026, 4, 17, 12, 5, 0, tzinfo=UTC)

    def test_monday_9am(self):
        # 2026-04-17 is a Friday; next Monday is 2026-04-20.
        base = datetime(2026, 4, 17, 12, 0, 0, tzinfo=UTC)
        result = compute_next_fire("0 9 * * MON", base)
        assert result == datetime(2026, 4, 20, 9, 0, 0, tzinfo=UTC)

    def test_returns_utc_aware(self):
        base = datetime(2026, 4, 17, 12, 0, 0, tzinfo=UTC)
        result = compute_next_fire("0 * * * *", base)
        assert result.tzinfo is not None
        assert result.utcoffset() == timedelta(0)


# ---------------------------------------------------------------------------
# DST transitions — the explicit risk called out in Section 11.3
# ---------------------------------------------------------------------------


class TestDstInvariance:
    def test_spring_forward_hour_interval_is_3600s(self):
        # 2026-03-08 07:00 UTC is the spring-forward instant in US Eastern
        # (02:00 EST -> 03:00 EDT). The parser operates in UTC and should not
        # care about local DST.
        base = datetime(2026, 3, 8, 7, 0, 0, tzinfo=UTC)
        result = compute_next_fire("every 1 hour", base)
        assert (result - base).total_seconds() == 3600

    def test_fall_back_hour_interval_is_3600s(self):
        # 2026-11-01 06:00 UTC is the fall-back instant in US Eastern
        # (02:00 EDT -> 01:00 EST).
        base = datetime(2026, 11, 1, 6, 0, 0, tzinfo=UTC)
        result = compute_next_fire("every 1 hour", base)
        assert (result - base).total_seconds() == 3600

    def test_spring_forward_day_interval_is_86400s(self):
        base = datetime(2026, 3, 8, 7, 0, 0, tzinfo=UTC)
        result = compute_next_fire("every 1 day", base)
        assert (result - base).total_seconds() == 86400


# ---------------------------------------------------------------------------
# Error cases
# ---------------------------------------------------------------------------


class TestErrors:
    def test_empty_string_raises(self):
        base = datetime(2026, 4, 17, 12, 0, 0, tzinfo=UTC)
        with pytest.raises(ValueError, match="empty"):
            compute_next_fire("", base)

    def test_garbage_raises_with_quoted_input(self):
        base = datetime(2026, 4, 17, 12, 0, 0, tzinfo=UTC)
        with pytest.raises(ValueError, match=r"'not a schedule'"):
            compute_next_fire("not a schedule", base)

    def test_unsupported_unit_falls_through_and_raises(self):
        base = datetime(2026, 4, 17, 12, 0, 0, tzinfo=UTC)
        with pytest.raises(ValueError, match="invalid schedule expression"):
            compute_next_fire("every 1 week", base)

    def test_naive_from_time_raises(self):
        naive = datetime(2026, 4, 17, 12, 0, 0)
        assert naive.tzinfo is None
        with pytest.raises(ValueError, match="timezone-aware"):
            compute_next_fire("every 5 minutes", naive)

    def test_non_utc_timezone_accepted_but_result_is_utc(self):
        # Timezone-aware but not UTC — should still work; result converted to UTC.
        est = timezone(timedelta(hours=-5))
        base = datetime(2026, 4, 17, 12, 0, 0, tzinfo=est)
        result = compute_next_fire("every 1 hour", base)
        assert result.utcoffset() == timedelta(0)
        # Semantically: base + 1 hour, expressed in UTC.
        assert result == (base + timedelta(hours=1)).astimezone(UTC)
