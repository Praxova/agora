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

"""Tests for the UsageTracker (cost tracking)."""

from __future__ import annotations

import pytest

from agora.core import usage as usage_module
from agora.core.usage import UsageTracker, estimate_cost


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

# db fixture inherited from conftest.py


@pytest.fixture
async def tracker(db):
    """UsageTracker backed by the test DB. Schema is already created by
    the ``db`` fixture's ``Database.connect()`` call — no separate
    ``ensure_table`` step exists on UsageTracker (the wrapper class was
    leaner-ified during the SQLite→Postgres migration)."""
    return UsageTracker(db)


@pytest.fixture(autouse=True)
def _clear_pricing_warn_set():
    """Reset the warn-once set between tests so each test sees a fresh
    `_warned_unknown_models` slate. Without this, the first test that
    hits an unknown model would silence the warning in every later
    test, masking regressions in the new warn-once path."""
    usage_module._warned_unknown_models.clear()
    yield
    usage_module._warned_unknown_models.clear()


# ---------------------------------------------------------------------------
# estimate_cost tests
# ---------------------------------------------------------------------------

class TestEstimateCost:
    def test_sonnet_basic(self):
        """Sonnet: 1000 input + 500 output tokens."""
        cost = estimate_cost(
            "claude-sonnet-4-5-20250929",
            input_tokens=1000,
            output_tokens=500,
        )
        # 1000/1M * $3 + 500/1M * $15 = 0.003 + 0.0075 = 0.0105
        assert abs(cost - 0.0105) < 1e-8

    def test_haiku_basic(self):
        cost = estimate_cost(
            "claude-haiku-4-5-20251001",
            input_tokens=10_000,
            output_tokens=2_000,
        )
        # 10000/1M * $1 + 2000/1M * $5 = 0.01 + 0.01 = 0.02
        assert abs(cost - 0.02) < 1e-8

    def test_with_cache(self):
        cost = estimate_cost(
            "claude-sonnet-4-5-20250929",
            input_tokens=1000,
            output_tokens=500,
            cache_read_tokens=5000,
            cache_creation_tokens=2000,
        )
        # input: 1000/1M * 3 = 0.003
        # output: 500/1M * 15 = 0.0075
        # cache_read: 5000/1M * 0.30 = 0.0015
        # cache_write: 2000/1M * 3.75 = 0.0075
        expected = 0.003 + 0.0075 + 0.0015 + 0.0075
        assert abs(cost - expected) < 1e-8

    def test_unknown_model_uses_default(self):
        """Unknown models should use Sonnet pricing as fallback."""
        cost = estimate_cost(
            "some-unknown-model",
            input_tokens=1000,
            output_tokens=500,
        )
        # Same as Sonnet
        assert abs(cost - 0.0105) < 1e-8

    def test_zero_tokens(self):
        cost = estimate_cost("claude-sonnet-4-5-20250929")
        assert cost == 0.0

    # ---- Alias keys (M1 — close the dated-vs-alias mismatch) ----

    def test_alias_opus_4_6_prices_at_opus_rate(self):
        """The canonical alias must price at Opus rates ($5/$25), not
        Sonnet's $3/$15 — the silent-fallback bug M1 closes."""
        cost = estimate_cost("claude-opus-4-6", input_tokens=1_000_000)
        assert abs(cost - 5.00) < 1e-8

    def test_alias_sonnet_4_6_prices_at_sonnet_rate(self):
        cost = estimate_cost("claude-sonnet-4-6", output_tokens=1_000_000)
        assert abs(cost - 15.00) < 1e-8

    def test_alias_opus_4_8_prices_at_opus_rate(self):
        cost = estimate_cost("claude-opus-4-8", input_tokens=1_000_000)
        assert abs(cost - 5.00) < 1e-8

    def test_alias_fable_5_prices_at_fable_rate(self):
        cost = estimate_cost("claude-fable-5", output_tokens=1_000_000)
        assert abs(cost - 50.00) < 1e-8

    def test_alias_haiku_4_5_prices_at_haiku_rate(self):
        cost = estimate_cost("claude-haiku-4-5", input_tokens=1_000_000)
        assert abs(cost - 1.00) < 1e-8

    # ---- Loud-but-debounced fallback (M1 scope item 2) ----

    def test_unknown_model_logs_warning_once_per_process(self, caplog):
        """The first call for an unknown model must log a WARNING;
        subsequent calls for the SAME model must be silent. This is the
        contract that lets daemon agents (which call estimate_cost on
        every turn) not spam the log."""
        import logging
        with caplog.at_level(logging.WARNING, logger="agora.core.usage"):
            estimate_cost("claude-opus-9", input_tokens=1000)
            estimate_cost("claude-opus-9", input_tokens=2000)
        warnings = [
            r for r in caplog.records
            if r.levelno == logging.WARNING
            and "claude-opus-9" in r.getMessage()
        ]
        assert len(warnings) == 1, (
            f"expected exactly one warning for claude-opus-9, got "
            f"{len(warnings)}: {[w.getMessage() for w in warnings]}"
        )

    def test_unknown_model_different_names_each_warn_once(self, caplog):
        """Each distinct unknown model name gets its own warning the
        first time it is seen — the debounce is per-name, not global."""
        import logging
        with caplog.at_level(logging.WARNING, logger="agora.core.usage"):
            estimate_cost("future-model-a", input_tokens=1000)
            estimate_cost("future-model-b", input_tokens=1000)
            estimate_cost("future-model-a", input_tokens=1000)  # repeat
        msgs = [
            r.getMessage() for r in caplog.records
            if r.levelno == logging.WARNING
        ]
        a_msgs = [m for m in msgs if "future-model-a" in m]
        b_msgs = [m for m in msgs if "future-model-b" in m]
        assert len(a_msgs) == 1, f"future-model-a logged {len(a_msgs)}× — expected 1"
        assert len(b_msgs) == 1, f"future-model-b logged {len(b_msgs)}× — expected 1"

    def test_unknown_model_still_returns_fallback_cost(self):
        """The warning is informational — the cost computation must
        still complete using DEFAULT_PRICING (Sonnet 4.5 rates)."""
        cost = estimate_cost(
            "claude-opus-9", input_tokens=1000, output_tokens=500,
        )
        assert abs(cost - 0.0105) < 1e-8  # Same math as Sonnet fallback

    def test_empty_model_string_does_not_warn(self, caplog):
        """An empty model string (the runtime's ``model or ""`` default)
        is not an interesting fallback signal — don't warn for it.
        Without this guard the daemon's startup probes (which can fire
        before model resolution) would spam an unhelpful warning."""
        import logging
        with caplog.at_level(logging.WARNING, logger="agora.core.usage"):
            estimate_cost("", input_tokens=1000)
        warnings = [
            r for r in caplog.records
            if r.levelno == logging.WARNING
        ]
        assert warnings == []


# ---------------------------------------------------------------------------
# UsageTracker tests
# ---------------------------------------------------------------------------

class TestUsageTracker:
    @pytest.mark.asyncio
    async def test_log_and_query(self, tracker):
        """Basic log + daily query."""
        await tracker.log_usage(
            agent_id="test-agent",
            runtime_type="messages",
            model="claude-sonnet-4-5-20250929",
            input_tokens=1000,
            output_tokens=500,
        )
        daily = await tracker.get_daily_cost()
        assert daily > 0
        assert abs(daily - 0.0105) < 1e-6

    @pytest.mark.asyncio
    async def test_get_last_message_cost(self, tracker):
        await tracker.log_usage(
            agent_id="agent-a",
            runtime_type="messages",
            model="claude-haiku-4-5-20251001",
            input_tokens=5000,
            output_tokens=1000,
        )
        last = await tracker.get_last_message_cost()
        assert last is not None
        assert last["agent_id"] == "agent-a"
        assert last["input_tokens"] == 5000
        assert last["output_tokens"] == 1000
        assert last["cost_usd"] > 0

    @pytest.mark.asyncio
    async def test_agent_breakdown(self, tracker):
        await tracker.log_usage(
            agent_id="agent-a",
            runtime_type="messages",
            model="claude-sonnet-4-5-20250929",
            input_tokens=1000,
            output_tokens=500,
        )
        await tracker.log_usage(
            agent_id="agent-b",
            runtime_type="code",
            model="claude-haiku-4-5-20251001",
            input_tokens=2000,
            output_tokens=1000,
        )
        breakdown = await tracker.get_agent_breakdown(days=7)
        assert len(breakdown) == 2
        agents = {r["agent_id"] for r in breakdown}
        assert "agent-a" in agents
        assert "agent-b" in agents

    @pytest.mark.asyncio
    async def test_model_breakdown(self, tracker):
        await tracker.log_usage(
            agent_id="test",
            runtime_type="messages",
            model="claude-sonnet-4-5-20250929",
            input_tokens=1000,
            output_tokens=500,
        )
        await tracker.log_usage(
            agent_id="test",
            runtime_type="code",
            model="claude-haiku-4-5-20251001",
            input_tokens=2000,
            output_tokens=1000,
        )
        models = await tracker.get_model_breakdown(days=7)
        assert len(models) == 2

    @pytest.mark.asyncio
    async def test_explicit_cost(self, tracker):
        """When cost_usd is provided, use it directly."""
        await tracker.log_usage(
            agent_id="code-agent",
            runtime_type="code",
            model="claude-sonnet-4-5-20250929",
            input_tokens=100,
            output_tokens=50,
            cost_usd=0.019511,
        )
        last = await tracker.get_last_message_cost()
        assert abs(last["cost_usd"] - 0.019511) < 1e-6

    @pytest.mark.asyncio
    async def test_total_cost(self, tracker):
        await tracker.log_usage(
            agent_id="a", runtime_type="messages",
            model="claude-sonnet-4-5-20250929",
            input_tokens=1000, output_tokens=500,
        )
        await tracker.log_usage(
            agent_id="b", runtime_type="messages",
            model="claude-sonnet-4-5-20250929",
            input_tokens=1000, output_tokens=500,
        )
        total = await tracker.get_total_cost()
        assert abs(total - 0.021) < 1e-6

    @pytest.mark.asyncio
    async def test_daily_history(self, tracker):
        await tracker.log_usage(
            agent_id="test", runtime_type="messages",
            model="claude-sonnet-4-5-20250929",
            input_tokens=1000, output_tokens=500,
        )
        history = await tracker.get_daily_history(days=7)
        assert len(history) >= 1
        assert history[0]["cost_usd"] > 0

    @pytest.mark.asyncio
    async def test_session_stats(self, tracker):
        await tracker.log_usage(
            agent_id="test", runtime_type="messages",
            model="claude-sonnet-4-5-20250929",
            input_tokens=1000, output_tokens=500,
        )
        stats = await tracker.get_session_stats()
        assert stats["total_messages"] == 1
        assert stats["total_cost"] > 0
        assert stats["total_input_tokens"] == 1000
        assert stats["total_output_tokens"] == 500

    @pytest.mark.asyncio
    async def test_empty_queries(self, tracker):
        """All queries should return sensible defaults on empty DB."""
        assert await tracker.get_daily_cost() == 0.0
        assert await tracker.get_weekly_cost() == 0.0
        assert await tracker.get_total_cost() == 0.0
        assert await tracker.get_last_message_cost() is None
        assert await tracker.get_agent_breakdown() == []
        assert await tracker.get_model_breakdown() == []
        assert await tracker.get_daily_history() == []
