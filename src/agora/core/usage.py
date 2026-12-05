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

"""Usage tracking and cost calculation for Agora.

Records per-message API usage (tokens, cost) from both the Messages API
and the Claude Agent SDK.  Provides rollup queries for daily, weekly,
and per-agent cost summaries that power the usage dashboard.

All costs are calculated locally from token counts + known pricing.
Optionally, the Anthropic Admin API can be queried for authoritative
cost data, but that requires an Admin API key (sk-ant-admin...).
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, UTC
from typing import Any

from agora.core.database import Database

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Pricing table (per million tokens, USD)
# Updated: June 2026 — verified against
# https://platform.claude.com/docs/en/about-claude/pricing
#
# Keys are both the canonical alias strings (which agent YAMLs use, e.g.
# `claude-opus-4-6`) AND legacy dated strings retained because historical
# rows in the `usage_log` table reference them. `estimate_cost()` does an
# exact-match lookup, so any agent whose model string isn't a key here
# falls back to DEFAULT_PRICING (Sonnet 4.5 rates) — and now logs a
# loud-but-debounced warning so the next stale string doesn't silently
# undercount cost again.
#
# ``cache_write`` below is the 5-minute (default) cache-write rate. The
# 1-hour TTL writes bill at 2x base input and are not separately modeled
# — re-introduce a ``cache_write_1h`` column here if 1-hour caches become
# a meaningful fraction of spend.
# ---------------------------------------------------------------------------

PRICING: dict[str, dict[str, float]] = {
    # Canonical aliases (current generation — match what agent YAMLs use).
    "claude-fable-5": {
        "input": 10.00,
        "output": 50.00,
        "cache_read": 1.00,
        "cache_write": 12.50,
    },
    "claude-opus-4-8": {
        "input": 5.00,
        "output": 25.00,
        "cache_read": 0.50,
        "cache_write": 6.25,
    },
    "claude-opus-4-6": {
        "input": 5.00,
        "output": 25.00,
        "cache_read": 0.50,
        "cache_write": 6.25,
    },
    "claude-sonnet-4-6": {
        "input": 3.00,
        "output": 15.00,
        "cache_read": 0.30,
        "cache_write": 3.75,
    },
    "claude-haiku-4-5": {
        "input": 1.00,
        "output": 5.00,
        "cache_read": 0.10,
        "cache_write": 1.25,
    },
    # Legacy dated strings — preserved because historical `usage_log`
    # rows reference them. Do not remove until a backfill/migration that
    # rewrites the `model` column to current aliases lands.
    "claude-sonnet-4-5-20250929": {
        "input": 3.00,
        "output": 15.00,
        "cache_read": 0.30,
        "cache_write": 3.75,
    },
    "claude-haiku-4-5-20251001": {
        "input": 1.00,
        "output": 5.00,
        "cache_read": 0.10,
        "cache_write": 1.25,
    },
    "claude-opus-4-5-20250918": {
        "input": 5.00,
        "output": 25.00,
        "cache_read": 0.50,
        "cache_write": 6.25,
    },
    "claude-opus-4-6-20260115": {
        "input": 5.00,
        "output": 25.00,
        "cache_read": 0.50,
        "cache_write": 6.25,
    },
}

DEFAULT_PRICING = PRICING["claude-sonnet-4-5-20250929"]

# Module-level set tracking which unknown model strings have already
# fired a fallback warning, so daemon agents calling estimate_cost on
# every turn don't spam the log. Reset to empty between processes; tests
# that need a clean slate can clear it directly. Concurrent additions
# from different threads are safe — at worst two threads both log the
# warning for the same model name on the first miss.
_warned_unknown_models: set[str] = set()


def estimate_cost(
    model: str,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cache_read_tokens: int = 0,
    cache_creation_tokens: int = 0,
) -> float:
    """Estimate cost in USD from token counts and model pricing.

    On an unknown model string this falls back to ``DEFAULT_PRICING``
    (Sonnet 4.5 rates) **and** emits a one-time warning per model name
    per process — historically the silent fallback let agents using
    fresh aliases bill at the wrong rate undetected, weakening the
    Dispatcher's daily budget gate.
    """
    rates = PRICING.get(model)
    if rates is None:
        rates = DEFAULT_PRICING
        if model and model not in _warned_unknown_models:
            _warned_unknown_models.add(model)
            logger.warning(
                "usage: unknown model %r — billing at fallback rate "
                "(Sonnet 4.5: $%.2f/$%.2f per MTok). Add an entry to "
                "agora.core.usage.PRICING to price this model "
                "correctly. This warning fires once per model per "
                "process.",
                model, DEFAULT_PRICING["input"], DEFAULT_PRICING["output"],
            )
    cost = (
        (input_tokens / 1_000_000) * rates["input"]
        + (output_tokens / 1_000_000) * rates["output"]
        + (cache_read_tokens / 1_000_000) * rates["cache_read"]
        + (cache_creation_tokens / 1_000_000) * rates["cache_write"]
    )
    return cost


class UsageTracker:
    """Records and queries API usage data.

    Backed by the ``usage_log`` table in Agora's PostgreSQL database.
    The table is created by Database.connect() during schema init.
    """

    def __init__(self, db: Database) -> None:
        self.db = db

    # -----------------------------------------------------------------
    # Recording usage
    # -----------------------------------------------------------------

    async def log_usage(
        self,
        agent_id: str,
        runtime_type: str,
        model: str | None = None,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cache_read_tokens: int = 0,
        cache_creation_tokens: int = 0,
        cost_usd: float | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """Record a single API usage event."""
        if cost_usd is None and model:
            cost_usd = estimate_cost(
                model, input_tokens, output_tokens,
                cache_read_tokens, cache_creation_tokens,
            )
        cost_usd = cost_usd or 0.0

        now = datetime.now(UTC)
        meta_json = json.dumps(metadata or {})

        await self.db.execute(
            """INSERT INTO usage_log
               (agent_id, timestamp, runtime_type, model,
                input_tokens, output_tokens,
                cache_read_tokens, cache_creation_tokens,
                cost_usd, metadata)
               VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)""",
            agent_id, now, runtime_type, model or "",
            input_tokens, output_tokens,
            cache_read_tokens, cache_creation_tokens,
            cost_usd, meta_json,
        )

        logger.info(
            "Usage logged: %s (%s) — %d in / %d out — $%.6f",
            agent_id, model or "unknown", input_tokens, output_tokens, cost_usd,
        )

    # -----------------------------------------------------------------
    # Querying usage
    # -----------------------------------------------------------------

    async def get_last_message_cost(self) -> dict[str, Any] | None:
        """Get the cost of the most recent API call."""
        row = await self.db.fetchrow(
            """SELECT agent_id, model, input_tokens, output_tokens,
                      cache_read_tokens, cache_creation_tokens,
                      cost_usd, timestamp
               FROM usage_log
               ORDER BY id DESC LIMIT 1"""
        )
        if row is None:
            return None
        return dict(row)

    async def get_daily_cost(self, date: str | None = None) -> float:
        """Get total cost for a given date (YYYY-MM-DD). Defaults to today."""
        from datetime import date as date_type
        if date is None:
            d = datetime.now(UTC).date()
        else:
            d = date_type.fromisoformat(date)
        row = await self.db.fetchrow(
            "SELECT COALESCE(SUM(cost_usd), 0.0) AS total FROM usage_log "
            "WHERE timestamp::date = $1",
            d,
        )
        return row["total"] if row else 0.0

    async def get_weekly_cost(self) -> float:
        """Get rolling 7-day total cost."""
        cutoff = datetime.now(UTC) - timedelta(days=7)
        row = await self.db.fetchrow(
            "SELECT COALESCE(SUM(cost_usd), 0.0) AS total FROM usage_log "
            "WHERE timestamp >= $1",
            cutoff,
        )
        return row["total"] if row else 0.0

    async def get_total_cost(self) -> float:
        """Get all-time total cost."""
        row = await self.db.fetchrow(
            "SELECT COALESCE(SUM(cost_usd), 0.0) AS total FROM usage_log"
        )
        return row["total"] if row else 0.0

    async def get_agent_cost(
        self, agent_id: str, days: int | None = None,
    ) -> float:
        """Get total cost for a specific agent, optionally within N days."""
        if days is not None:
            cutoff = datetime.now(UTC) - timedelta(days=days)
            row = await self.db.fetchrow(
                "SELECT COALESCE(SUM(cost_usd), 0.0) AS total FROM usage_log "
                "WHERE agent_id = $1 AND timestamp >= $2",
                agent_id, cutoff,
            )
        else:
            row = await self.db.fetchrow(
                "SELECT COALESCE(SUM(cost_usd), 0.0) AS total FROM usage_log "
                "WHERE agent_id = $1",
                agent_id,
            )
        return row["total"] if row else 0.0

    async def get_agent_breakdown(
        self, days: int = 7,
    ) -> list[dict[str, Any]]:
        """Get per-agent cost breakdown for the last N days."""
        cutoff = datetime.now(UTC) - timedelta(days=days)
        rows = await self.db.fetch(
            """SELECT agent_id,
                      COALESCE(SUM(cost_usd), 0.0) AS cost_usd,
                      COUNT(*) AS messages,
                      COALESCE(SUM(input_tokens + output_tokens), 0) AS tokens
               FROM usage_log
               WHERE timestamp >= $1
               GROUP BY agent_id
               ORDER BY cost_usd DESC""",
            cutoff,
        )
        return [dict(row) for row in rows]

    async def get_daily_history(
        self, days: int = 30,
    ) -> list[dict[str, Any]]:
        """Get daily cost totals for the last N days."""
        cutoff = datetime.now(UTC) - timedelta(days=days)
        rows = await self.db.fetch(
            """SELECT timestamp::date AS date,
                      COALESCE(SUM(cost_usd), 0.0) AS cost_usd,
                      COUNT(*) AS messages,
                      COALESCE(SUM(input_tokens + output_tokens), 0) AS tokens
               FROM usage_log
               WHERE timestamp >= $1
               GROUP BY timestamp::date
               ORDER BY date ASC""",
            cutoff,
        )
        return [
            {
                "date": str(row["date"]),
                "cost_usd": row["cost_usd"],
                "messages": row["messages"],
                "tokens": row["tokens"],
            }
            for row in rows
        ]

    async def get_model_breakdown(
        self, days: int = 7,
    ) -> list[dict[str, Any]]:
        """Get per-model cost breakdown for the last N days."""
        cutoff = datetime.now(UTC) - timedelta(days=days)
        rows = await self.db.fetch(
            """SELECT model,
                      COALESCE(SUM(cost_usd), 0.0) AS cost_usd,
                      COUNT(*) AS messages,
                      COALESCE(SUM(input_tokens), 0) AS input_tokens,
                      COALESCE(SUM(output_tokens), 0) AS output_tokens
               FROM usage_log
               WHERE timestamp >= $1
               GROUP BY model
               ORDER BY cost_usd DESC""",
            cutoff,
        )
        return [dict(row) for row in rows]

    async def get_session_stats(self) -> dict[str, Any]:
        """Get aggregate stats for the current session."""
        row = await self.db.fetchrow(
            """SELECT COALESCE(SUM(cost_usd), 0.0) AS total_cost,
                      COUNT(*) AS total_messages,
                      COALESCE(SUM(input_tokens), 0) AS total_input,
                      COALESCE(SUM(output_tokens), 0) AS total_output,
                      MIN(timestamp) AS first_usage,
                      MAX(timestamp) AS last_usage
               FROM usage_log"""
        )
        return {
            "total_cost": row["total_cost"],
            "total_messages": row["total_messages"],
            "total_input_tokens": row["total_input"],
            "total_output_tokens": row["total_output"],
            "first_usage": str(row["first_usage"]) if row["first_usage"] else None,
            "last_usage": str(row["last_usage"]) if row["last_usage"] else None,
        }
