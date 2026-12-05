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

"""Tests for Phase 4 — Sync delivery resilience.

Covers timeout, retry with exponential backoff, async fallback,
streaming collection, and concurrent delivery (load test).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agora.core.bus import MessageBus
from agora.core.models import (
    AgentConfig,
    BusMessage,
    DeliveryStatus,
    MessageType,
)
from agora.core.orchestrator import Orchestrator
from agora.core.registry import AgentRegistry
from agora.core.runtime import AgentRuntime


# ── Fixtures ────────────────────────────────────────────────────────

# db fixture inherited from conftest.py


@pytest.fixture
async def registry(db):
    reg = AgentRegistry(db)
    # Register two agents for inter-agent communication
    for agent_id, name in [("agent-a", "Agent A"), ("agent-b", "Agent B")]:
        config = AgentConfig(
            agent_id=agent_id,
            name=name,
            description=f"Test {name}",
            capabilities=["testing"],
            system_prompt=f"You are {name}.",
        )
        await reg.register(config)
    return reg


# bus fixture inherited from conftest.py


@pytest.fixture
def mock_client():
    return MagicMock()


@pytest.fixture
async def orchestrator(db, registry, bus, mock_client):
    orch = Orchestrator(
        db=db,
        registry=registry,
        bus=bus,
        client=mock_client,
        sync_mode=True,
        sync_timeout=0.5,       # Fast timeouts for tests
        sync_max_retries=1,
    )
    yield orch
    await orch.release_all()


def _make_message(
    source: str = "agent-a",
    target: str = "agent-b",
    subject: str = "Test query",
    content: str = "Hello from A",
) -> BusMessage:
    return BusMessage(
        message_type=MessageType.QUERY,
        source_agent=source,
        target_agent=target,
        subject=subject,
        content=content,
    )


async def _mock_streaming_gen(text: str) -> AsyncGenerator[str, None]:
    """Create a mock streaming generator that yields chunks."""
    for word in text.split():
        yield word + " "


async def _slow_streaming_gen(
    text: str, delay: float
) -> AsyncGenerator[str, None]:
    """Streaming generator that introduces delay between chunks."""
    for word in text.split():
        await asyncio.sleep(delay)
        yield word + " "


async def _failing_streaming_gen(error: Exception) -> AsyncGenerator[str, None]:
    """Streaming generator that raises an exception."""
    raise error
    yield  # Make it a generator  # noqa: E501


# ── Backoff delay ───────────────────────────────────────────────────

class TestBackoffDelay:
    def test_first_retry_near_base(self):
        """First retry delay should be around SYNC_RETRY_BASE_DELAY."""
        delays = [Orchestrator._backoff_delay(1) for _ in range(50)]
        avg = sum(delays) / len(delays)
        assert 0.5 < avg < 1.5  # base=1.0 ± jitter

    def test_second_retry_doubles(self):
        """Second retry delay should be roughly 2x base."""
        delays = [Orchestrator._backoff_delay(2) for _ in range(50)]
        avg = sum(delays) / len(delays)
        assert 1.0 < avg < 3.0  # base*2 ± jitter

    def test_capped_at_max(self):
        """High attempt numbers should be capped at SYNC_RETRY_MAX_DELAY."""
        delays = [Orchestrator._backoff_delay(100) for _ in range(50)]
        for d in delays:
            assert d <= 15.0  # max=10 + 25% jitter

    def test_always_positive(self):
        for attempt in range(1, 10):
            assert Orchestrator._backoff_delay(attempt) > 0


# ── Timeout ─────────────────────────────────────────────────────────

class TestSyncTimeout:
    async def test_timeout_triggers_retry(self, orchestrator, bus):
        """A slow agent should trigger timeout → retry."""
        msg = _make_message()
        await bus.publish(msg)

        call_count = 0

        async def slow_stream(prompt):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                # First attempt: hang forever
                await asyncio.sleep(999)
                yield "never"
            else:
                # Second attempt: succeed fast
                yield "Response from B"

        runtime = MagicMock(spec=AgentRuntime)
        runtime.config = orchestrator.registry.get("agent-b")
        runtime.on_bus_send = None
        runtime.send_message_streaming = slow_stream

        orchestrator._runtimes["agent-b"] = runtime

        result = await orchestrator._invoke_with_retry(
            runtime, "test prompt", msg,
            timeout=0.2, max_retries=1,
        )
        assert result is not None
        assert "Response from B" in result
        assert call_count == 2

    async def test_all_timeouts_returns_none(self, orchestrator, bus):
        """If all attempts timeout, should return None."""
        msg = _make_message()
        await bus.publish(msg)

        async def always_slow(prompt):
            await asyncio.sleep(999)
            yield "never"

        runtime = MagicMock(spec=AgentRuntime)
        runtime.config = orchestrator.registry.get("agent-b")
        runtime.send_message_streaming = always_slow

        result = await orchestrator._invoke_with_retry(
            runtime, "test", msg,
            timeout=0.1, max_retries=1,
        )
        assert result is None


# ── Retry on API errors ─────────────────────────────────────────────

class TestRetryOnError:
    async def test_retryable_api_error_triggers_retry(self, orchestrator, bus):
        """429/5xx errors should trigger retry."""
        import anthropic

        msg = _make_message()
        await bus.publish(msg)

        call_count = 0

        async def flaky_stream(prompt):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise anthropic.APIStatusError(
                    message="rate limited",
                    response=MagicMock(status_code=429),
                    body=None,
                )
            yield "Success after retry"

        runtime = MagicMock(spec=AgentRuntime)
        runtime.config = orchestrator.registry.get("agent-b")
        runtime.send_message_streaming = flaky_stream

        result = await orchestrator._invoke_with_retry(
            runtime, "test", msg,
            timeout=5.0, max_retries=2,
        )
        assert result is not None
        assert "Success" in result
        assert call_count == 2

    async def test_non_retryable_error_fails_immediately(self, orchestrator, bus):
        """400-level errors (not 429) should not retry."""
        import anthropic

        msg = _make_message()
        await bus.publish(msg)

        call_count = 0

        async def bad_request_stream(prompt):
            nonlocal call_count
            call_count += 1
            raise anthropic.APIStatusError(
                message="bad request",
                response=MagicMock(status_code=400),
                body=None,
            )
            yield  # noqa

        runtime = MagicMock(spec=AgentRuntime)
        runtime.config = orchestrator.registry.get("agent-b")
        runtime.send_message_streaming = bad_request_stream

        result = await orchestrator._invoke_with_retry(
            runtime, "test", msg,
            timeout=5.0, max_retries=2,
        )
        assert result is None
        assert call_count == 1  # No retry

    async def test_connection_error_retries(self, orchestrator, bus):
        """Connection errors should trigger retry."""
        import anthropic

        msg = _make_message()
        await bus.publish(msg)
        call_count = 0

        async def conn_fail_then_ok(prompt):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise anthropic.APIConnectionError(request=MagicMock())
            yield "Connected on retry"

        runtime = MagicMock(spec=AgentRuntime)
        runtime.config = orchestrator.registry.get("agent-b")
        runtime.send_message_streaming = conn_fail_then_ok

        result = await orchestrator._invoke_with_retry(
            runtime, "test", msg, timeout=5.0, max_retries=1,
        )
        assert result is not None
        assert call_count == 2


# ── Async fallback ──────────────────────────────────────────────────

class TestAsyncFallback:
    async def test_fallback_publishes_with_metadata(self, orchestrator, bus):
        """Async fallback should re-publish message with sync_fallback metadata."""
        msg = _make_message()
        # Original publish
        await bus.publish(msg)

        result = await orchestrator._fallback_to_async(msg)
        assert result is None
        assert msg.metadata.get("sync_fallback") is True

    async def test_full_delivery_falls_back_on_total_failure(
        self, orchestrator, bus
    ):
        """End-to-end: all retries fail → fallback to async → returns None."""
        msg = _make_message()
        await bus.publish(msg)

        async def always_fail(prompt):
            await asyncio.sleep(999)
            yield "never"

        runtime = MagicMock(spec=AgentRuntime)
        runtime.config = orchestrator.registry.get("agent-b")
        runtime.on_bus_send = None
        runtime.send_message_streaming = always_fail

        orchestrator._runtimes["agent-b"] = runtime

        result = await orchestrator._sync_deliver(msg)
        assert result is None  # Fallback returns None


# ── Streaming collection ────────────────────────────────────────────

class TestStreamingCollection:
    async def test_collect_streaming_chunks(self, orchestrator):
        """_collect_streaming_response should join all chunks."""

        async def chunked(prompt):
            yield "Hello "
            yield "from "
            yield "agent B"

        runtime = MagicMock(spec=AgentRuntime)
        runtime.send_message_streaming = chunked

        result = await orchestrator._collect_streaming_response(
            runtime, "test prompt"
        )
        assert result == "Hello from agent B"


# ── Successful end-to-end ────────────────────────────────────────────

class TestSuccessfulDelivery:
    async def test_happy_path_publishes_response(self, orchestrator, bus):
        """Successful sync delivery should publish response on bus."""
        msg = _make_message()
        await bus.publish(msg)

        async def good_stream(prompt):
            yield "Agent B's response to the query."

        runtime = MagicMock(spec=AgentRuntime)
        runtime.config = orchestrator.registry.get("agent-b")
        runtime.on_bus_send = None
        runtime.send_message_streaming = good_stream

        orchestrator._runtimes["agent-b"] = runtime

        result = await orchestrator._sync_deliver(msg)
        assert result == "Agent B's response to the query."

        # Check that a response message was published to the bus
        history = await bus.get_history(agent_id="agent-a", limit=10)
        responses = [
            m for m in history
            if m.message_type == MessageType.RESPONSE
            and m.target_agent == "agent-a"
            and m.correlation_id == msg.message_id
        ]
        assert len(responses) == 1
        assert "Agent B's response" in responses[0].content

    async def test_original_message_marked_read(self, orchestrator, bus):
        """After successful delivery, original message should be marked read."""
        msg = _make_message()
        await bus.publish(msg)

        async def ok_stream(prompt):
            yield "OK"

        runtime = MagicMock(spec=AgentRuntime)
        runtime.config = orchestrator.registry.get("agent-b")
        runtime.on_bus_send = None
        runtime.send_message_streaming = ok_stream

        orchestrator._runtimes["agent-b"] = runtime

        await orchestrator._sync_deliver(msg)

        # Fetch the original message from history and check status
        history = await bus.get_history(limit=50)
        original = next(
            (m for m in history if m.message_id == msg.message_id), None
        )
        assert original is not None
        assert original.status == DeliveryStatus.READ


# ── Load testing — concurrent delivery ──────────────────────────────

class TestConcurrentDelivery:
    async def test_multiple_concurrent_deliveries(self, orchestrator, bus):
        """Multiple sync deliveries should complete concurrently."""
        n_concurrent = 5

        async def fast_stream(prompt):
            await asyncio.sleep(0.05)  # Simulate a bit of API latency
            yield f"Response"

        runtime = MagicMock(spec=AgentRuntime)
        runtime.config = orchestrator.registry.get("agent-b")
        runtime.on_bus_send = None
        runtime.send_message_streaming = fast_stream

        orchestrator._runtimes["agent-b"] = runtime

        # Create N messages
        messages = []
        for i in range(n_concurrent):
            msg = _make_message(subject=f"Query {i}")
            await bus.publish(msg)
            messages.append(msg)

        # Fire all deliveries concurrently
        tasks = [
            orchestrator._invoke_with_retry(
                runtime, f"prompt {i}", msg,
                timeout=5.0, max_retries=0,
            )
            for i, msg in enumerate(messages)
        ]

        results = await asyncio.gather(*tasks)

        # All should succeed
        assert all(r is not None for r in results)
        assert len(results) == n_concurrent

    async def test_mixed_success_and_failure(self, orchestrator, bus):
        """Concurrent mix: some succeed, some fail — no cross-contamination."""
        call_count = 0

        async def alternating_stream(prompt):
            nonlocal call_count
            call_count += 1
            current = call_count
            if current % 2 == 0:
                await asyncio.sleep(999)  # Timeout
                yield "never"
            else:
                yield f"Success #{current}"

        runtime = MagicMock(spec=AgentRuntime)
        runtime.config = orchestrator.registry.get("agent-b")
        runtime.send_message_streaming = alternating_stream

        messages = []
        for i in range(4):
            msg = _make_message(subject=f"Query {i}")
            await bus.publish(msg)
            messages.append(msg)

        tasks = [
            orchestrator._invoke_with_retry(
                runtime, f"prompt {i}", msg,
                timeout=0.2, max_retries=0,
            )
            for i, msg in enumerate(messages)
        ]

        results = await asyncio.gather(*tasks)

        successes = [r for r in results if r is not None]
        failures = [r for r in results if r is None]
        assert len(successes) >= 1
        assert len(failures) >= 1

    async def test_high_concurrency_stress(self, orchestrator, bus):
        """Stress test: 20 concurrent deliveries should not deadlock."""
        n_concurrent = 20

        async def instant_stream(prompt):
            yield "OK"

        runtime = MagicMock(spec=AgentRuntime)
        runtime.config = orchestrator.registry.get("agent-b")
        runtime.send_message_streaming = instant_stream

        messages = []
        for i in range(n_concurrent):
            msg = _make_message(subject=f"Stress query {i}")
            await bus.publish(msg)
            messages.append(msg)

        tasks = [
            orchestrator._invoke_with_retry(
                runtime, f"prompt {i}", msg,
                timeout=5.0, max_retries=0,
            )
            for i, msg in enumerate(messages)
        ]

        results = await asyncio.gather(*tasks, return_exceptions=True)

        # No exceptions, all should be strings
        errors = [r for r in results if isinstance(r, Exception)]
        assert len(errors) == 0
        assert all(r == "OK" for r in results)
