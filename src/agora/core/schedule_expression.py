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

"""Schedule expression parser for Agora's scheduler.

Accepts two expression formats stored in schedules.cron_expression:
  - Interval specs: "every N {seconds|minutes|hours|days}"
  - Standard 5-field cron expressions (via croniter)

Parse order: interval first, then croniter fallback. Both formats are
stored verbatim in the schedules table; this module is the only place
that interprets them.

All computation happens in UTC. DST never affects the math — "every 1 hour"
always advances by exactly 3600 seconds.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

from croniter import croniter

_INTERVAL_RE = re.compile(
    r"^\s*every\s+(\d+)\s+(second|minute|hour|day)s?\s*$",
    re.IGNORECASE,
)

_UNIT_TO_KWARG = {
    "second": "seconds",
    "minute": "minutes",
    "hour": "hours",
    "day": "days",
}


def compute_next_fire(expression: str, from_time: datetime) -> datetime:
    """Compute the next firing time for a schedule expression.

    Args:
        expression: Either an interval spec like "every 15 minutes" or a
            standard 5-field cron expression.
        from_time: Timezone-aware UTC datetime to compute the next fire from.

    Returns:
        A timezone-aware UTC datetime strictly after (for intervals) or at
        the next cron tick after ``from_time``.

    Raises:
        ValueError: If ``expression`` is empty or unparseable, if ``from_time``
            is naive, or if an interval spec uses N == 0.
    """
    if from_time.tzinfo is None:
        raise ValueError("from_time must be timezone-aware")

    if not expression:
        raise ValueError("schedule expression must not be empty")

    # Interval spec first.
    interval_match = _INTERVAL_RE.match(expression)
    if interval_match:
        n = int(interval_match.group(1))
        if n == 0:
            raise ValueError(
                f"invalid schedule expression: {expression!r} (N must be positive)"
            )
        unit = interval_match.group(2).lower()
        kwarg = _UNIT_TO_KWARG[unit]
        return (from_time + timedelta(**{kwarg: n})).astimezone(UTC)

    # Fall back to croniter.
    try:
        next_fire = croniter(expression, from_time).get_next(datetime)
    except Exception as exc:
        raise ValueError(
            f"invalid schedule expression: {expression!r}"
        ) from exc

    if next_fire.tzinfo is None:
        next_fire = next_fire.replace(tzinfo=UTC)
    else:
        next_fire = next_fire.astimezone(UTC)
    return next_fire
