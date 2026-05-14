"""Tests for the UsageTracker (cost tracking)."""

from __future__ import annotations

import pytest

from agora.core.usage import UsageTracker, estimate_cost


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

# db fixture inherited from conftest.py


@pytest.fixture
async def tracker(db):
    """UsageTracker backed by in-memory DB."""
    t = UsageTracker(db)
    await t.ensure_table()
    return t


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
