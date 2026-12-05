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

"""Tests for Local Task Delegation (KAIROS-inspired pattern).

Tests LocalTaskManager CRUD, PG NOTIFY signaling, LocalTaskDaemon
delivery, and runtime tool integration.
"""

import asyncio

import pytest

from agora.core.bus import MessageBus
from agora.core.local_tasks import LocalTaskDaemon, LocalTaskManager, LocalTaskWorker
from agora.core.models import (
    AgentConfig,
    BusMessage,
    DeliveryStatus,
    LocalTask,
    LocalTaskStatus,
    MessageType,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
async def task_manager(db):
    """Create a LocalTaskManager connected to the test database."""
    return LocalTaskManager(db)


@pytest.fixture
async def daemon(db, bus, task_manager):
    """Create a LocalTaskDaemon with consolidation disabled for unit tests."""
    from agora.core.consolidator import ResultConsolidator
    consolidator = ResultConsolidator(enabled=False)
    d = LocalTaskDaemon(db, bus, task_manager, consolidator)
    yield d
    await d.stop()


# ---------------------------------------------------------------------------
# LocalTaskManager — CRUD tests
# ---------------------------------------------------------------------------


class TestCreateTask:
    async def test_create_returns_task(self, task_manager):
        task = await task_manager.create_task(
            requesting_agent="agent-a",
            prompt="Summarize this document",
        )
        assert isinstance(task, LocalTask)
        assert task.requesting_agent == "agent-a"
        assert task.prompt == "Summarize this document"
        assert task.status == LocalTaskStatus.PENDING
        assert task.task_type == "general"

    async def test_create_with_type_and_context(self, task_manager):
        task = await task_manager.create_task(
            requesting_agent="agent-b",
            prompt="Review this code",
            task_type="review",
            context="def hello(): pass",
        )
        assert task.task_type == "review"
        assert task.context == "def hello(): pass"

    async def test_create_persists_to_db(self, task_manager, db):
        task = await task_manager.create_task(
            requesting_agent="agent-a",
            prompt="Test persistence",
        )
        row = await db.fetchrow(
            "SELECT * FROM local_tasks WHERE task_id = $1", task.task_id,
        )
        assert row is not None
        assert row["requesting_agent"] == "agent-a"
        assert row["status"] == "pending"

    async def test_create_with_metadata(self, task_manager):
        task = await task_manager.create_task(
            requesting_agent="agent-a",
            prompt="Test",
            metadata={"priority": "high"},
        )
        assert task.metadata == {"priority": "high"}


class TestGetTask:
    async def test_get_existing_task(self, task_manager):
        created = await task_manager.create_task(
            requesting_agent="agent-a", prompt="Test",
        )
        fetched = await task_manager.get_task(created.task_id)
        assert fetched is not None
        assert fetched.task_id == created.task_id
        assert fetched.prompt == "Test"

    async def test_get_nonexistent_returns_none(self, task_manager):
        result = await task_manager.get_task("nonexistent-id")
        assert result is None


class TestGetPendingTasks:
    async def test_returns_pending_only(self, task_manager):
        t1 = await task_manager.create_task(
            requesting_agent="agent-a", prompt="Pending 1",
        )
        t2 = await task_manager.create_task(
            requesting_agent="agent-a", prompt="Pending 2",
        )
        # Claim one so it's no longer pending
        await task_manager.claim_task(t1.task_id, "test-model")

        pending = await task_manager.get_pending_tasks()
        assert len(pending) == 1
        assert pending[0].task_id == t2.task_id

    async def test_ordered_oldest_first(self, task_manager):
        t1 = await task_manager.create_task(
            requesting_agent="agent-a", prompt="First",
        )
        t2 = await task_manager.create_task(
            requesting_agent="agent-a", prompt="Second",
        )
        pending = await task_manager.get_pending_tasks()
        assert pending[0].prompt == "First"
        assert pending[1].prompt == "Second"

    async def test_respects_limit(self, task_manager):
        for i in range(5):
            await task_manager.create_task(
                requesting_agent="agent-a", prompt=f"Task {i}",
            )
        pending = await task_manager.get_pending_tasks(limit=2)
        assert len(pending) == 2

    async def test_empty_when_none_pending(self, task_manager):
        pending = await task_manager.get_pending_tasks()
        assert pending == []


class TestClaimTask:
    async def test_claim_sets_running(self, task_manager):
        task = await task_manager.create_task(
            requesting_agent="agent-a", prompt="Test",
        )
        await task_manager.claim_task(task.task_id, "qwen2.5:32b")

        fetched = await task_manager.get_task(task.task_id)
        assert fetched.status == LocalTaskStatus.RUNNING
        assert fetched.model == "qwen2.5:32b"
        assert fetched.started_at is not None


class TestCompleteTask:
    async def test_complete_sets_result(self, task_manager):
        task = await task_manager.create_task(
            requesting_agent="agent-a", prompt="Test",
        )
        await task_manager.claim_task(task.task_id, "test-model")
        await task_manager.complete_task(task.task_id, "The summary is...")

        fetched = await task_manager.get_task(task.task_id)
        assert fetched.status == LocalTaskStatus.COMPLETED
        assert fetched.result == "The summary is..."
        assert fetched.completed_at is not None

    async def test_complete_fires_pg_notify(self, task_manager, db):
        """Verify pg_notify is called (no error from the SQL)."""
        task = await task_manager.create_task(
            requesting_agent="agent-a", prompt="Test",
        )
        await task_manager.claim_task(task.task_id, "test-model")
        # This should not raise — pg_notify fires successfully
        await task_manager.complete_task(task.task_id, "Done")

        fetched = await task_manager.get_task(task.task_id)
        assert fetched.status == LocalTaskStatus.COMPLETED


class TestFailTask:
    async def test_fail_records_error(self, task_manager):
        task = await task_manager.create_task(
            requesting_agent="agent-a", prompt="Test",
        )
        await task_manager.claim_task(task.task_id, "test-model")
        await task_manager.fail_task(task.task_id, "ConnectionError: timeout")

        fetched = await task_manager.get_task(task.task_id)
        assert fetched.status == LocalTaskStatus.FAILED
        assert fetched.error == "ConnectionError: timeout"
        assert fetched.completed_at is not None


class TestMarkDelivered:
    async def test_mark_delivered(self, task_manager):
        task = await task_manager.create_task(
            requesting_agent="agent-a", prompt="Test",
        )
        await task_manager.claim_task(task.task_id, "test-model")
        await task_manager.complete_task(task.task_id, "Result")
        await task_manager.mark_delivered(task.task_id)

        fetched = await task_manager.get_task(task.task_id)
        assert fetched.status == LocalTaskStatus.DELIVERED


class TestGetAgentTasks:
    async def test_returns_tasks_for_agent(self, task_manager):
        await task_manager.create_task(
            requesting_agent="agent-a", prompt="Task A1",
        )
        await task_manager.create_task(
            requesting_agent="agent-a", prompt="Task A2",
        )
        await task_manager.create_task(
            requesting_agent="agent-b", prompt="Task B1",
        )

        tasks_a = await task_manager.get_agent_tasks("agent-a")
        assert len(tasks_a) == 2

        tasks_b = await task_manager.get_agent_tasks("agent-b")
        assert len(tasks_b) == 1

    async def test_returns_newest_first(self, task_manager):
        await task_manager.create_task(
            requesting_agent="agent-a", prompt="Older",
        )
        await task_manager.create_task(
            requesting_agent="agent-a", prompt="Newer",
        )
        tasks = await task_manager.get_agent_tasks("agent-a")
        assert tasks[0].prompt == "Newer"


# ---------------------------------------------------------------------------
# LocalTaskDaemon — delivery tests
# ---------------------------------------------------------------------------


class TestDaemonDelivery:
    async def test_deliver_result_publishes_bus_message(
        self, task_manager, bus, daemon,
    ):
        """Directly test _deliver_result without PG LISTEN."""
        task = await task_manager.create_task(
            requesting_agent="agent-a", prompt="Test",
        )
        await task_manager.claim_task(task.task_id, "test-model")
        await task_manager.complete_task(task.task_id, "The summary result")

        # Call _deliver_result directly (bypasses PG LISTEN)
        await daemon._deliver_result(task.task_id)

        # Verify bus message was published
        pending = await bus.get_pending("agent-a")
        assert len(pending) == 1
        msg = pending[0]
        assert msg.message_type == MessageType.NOTIFICATION
        assert msg.source_agent == "local-llm-worker"
        assert msg.target_agent == "agent-a"
        assert "The summary result" in msg.content

        # Verify task marked delivered
        fetched = await task_manager.get_task(task.task_id)
        assert fetched.status == LocalTaskStatus.DELIVERED

    async def test_deliver_skips_non_completed(self, task_manager, bus, daemon):
        """Daemon should skip tasks that aren't completed."""
        task = await task_manager.create_task(
            requesting_agent="agent-a", prompt="Test",
        )
        # Task is still pending — daemon should skip it
        await daemon._deliver_result(task.task_id)

        pending = await bus.get_pending("agent-a")
        assert len(pending) == 0

    async def test_deliver_handles_missing_task(self, daemon, bus):
        """Daemon should handle nonexistent task IDs gracefully."""
        # Should not raise
        await daemon._deliver_result("nonexistent-id")


    async def test_deliver_includes_metadata(self, task_manager, bus, daemon):
        """Bus message should carry task metadata."""
        task = await task_manager.create_task(
            requesting_agent="agent-a", prompt="Test",
        )
        await task_manager.claim_task(task.task_id, "qwen2.5:32b")
        await task_manager.complete_task(task.task_id, "Result")
        await daemon._deliver_result(task.task_id)

        pending = await bus.get_pending("agent-a")
        msg = pending[0]
        assert msg.metadata["local_task_id"] == task.task_id
        assert msg.metadata["model"] == "qwen2.5:32b"
        assert msg.metadata["task_type"] == "general"


# ---------------------------------------------------------------------------
# Runtime tool integration
# ---------------------------------------------------------------------------


class TestDelegateLocalTaskTool:
    async def test_tool_creates_task(self, db, registry, bus, task_manager):
        """The delegate_local_task tool should create a task row."""
        from agora.core.runtime import AgentRuntime
        from agora.providers.base import ProviderConfig
        from tests.conftest import MockProvider

        config = AgentConfig(
            agent_id="test-agent",
            name="Test",
            description="Test agent",
            capabilities=["testing"],
            system_prompt="Test",
        )
        registry.register(config)
        provider = MockProvider(ProviderConfig(provider_type="mock", model="test"))

        runtime = AgentRuntime(
            agent_config=config,
            db=db,
            registry=registry,
            bus=bus,
            provider=provider,
            task_manager=task_manager,
        )

        result = await runtime.execute_tool(
            "delegate_local_task",
            {"prompt": "Summarize the PR", "task_type": "summarize"},
        )
        assert "Task delegated" in result
        assert "fire-and-forget" in result

        # Verify task was actually created
        tasks = await task_manager.get_agent_tasks("test-agent")
        assert len(tasks) == 1
        assert tasks[0].prompt == "Summarize the PR"
        assert tasks[0].task_type == "summarize"

    async def test_tool_without_task_manager(self, db, registry, bus):
        """Tool should return error when no task_manager is configured."""
        from agora.core.runtime import AgentRuntime
        from agora.providers.base import ProviderConfig
        from tests.conftest import MockProvider

        config = AgentConfig(
            agent_id="test-agent",
            name="Test",
            description="Test agent",
            capabilities=["testing"],
            system_prompt="Test",
        )
        registry.register(config)
        provider = MockProvider(ProviderConfig(provider_type="mock", model="test"))

        runtime = AgentRuntime(
            agent_config=config,
            db=db,
            registry=registry,
            bus=bus,
            provider=provider,
            # No task_manager — tool should error
        )

        result = await runtime.execute_tool(
            "delegate_local_task",
            {"prompt": "Test"},
        )
        assert "not available" in result

    async def test_tool_rejects_empty_prompt(self, db, registry, bus, task_manager):
        """Tool should reject empty prompts."""
        from agora.core.runtime import AgentRuntime
        from agora.providers.base import ProviderConfig
        from tests.conftest import MockProvider

        config = AgentConfig(
            agent_id="test-agent",
            name="Test",
            description="Test agent",
            capabilities=["testing"],
            system_prompt="Test",
        )
        registry.register(config)
        provider = MockProvider(ProviderConfig(provider_type="mock", model="test"))

        runtime = AgentRuntime(
            agent_config=config,
            db=db,
            registry=registry,
            bus=bus,
            provider=provider,
            task_manager=task_manager,
        )

        result = await runtime.execute_tool(
            "delegate_local_task",
            {"prompt": "   "},
        )
        assert "Error" in result

    async def test_tool_appears_only_with_task_manager(
        self, db, registry, bus, task_manager,
    ):
        """delegate_local_task should only appear in tool list when task_manager is set."""
        from agora.core.runtime import AgentRuntime
        from agora.providers.base import ProviderConfig
        from tests.conftest import MockProvider

        config = AgentConfig(
            agent_id="test-agent",
            name="Test",
            description="Test agent",
            capabilities=["testing"],
            system_prompt="Test",
        )
        registry.register(config)
        provider = MockProvider(ProviderConfig(provider_type="mock", model="test"))

        # Without task_manager
        runtime_no_tm = AgentRuntime(
            agent_config=config, db=db, registry=registry,
            bus=bus, provider=provider,
        )
        tool_names = [t.name for t in runtime_no_tm._get_all_tools()]
        assert "delegate_local_task" not in tool_names
        assert "get_local_task_result" not in tool_names
        assert "send_bus_message" in tool_names

        # With task_manager
        runtime_with_tm = AgentRuntime(
            agent_config=config, db=db, registry=registry,
            bus=bus, provider=provider, task_manager=task_manager,
        )
        tool_names = [t.name for t in runtime_with_tm._get_all_tools()]
        assert "delegate_local_task" in tool_names
        assert "get_local_task_result" in tool_names
        assert "send_bus_message" in tool_names


# ---------------------------------------------------------------------------
# Full lifecycle integration
# ---------------------------------------------------------------------------


class TestFullLifecycle:
    async def test_create_claim_complete_deliver(
        self, task_manager, bus, daemon,
    ):
        """End-to-end: create → claim → complete → daemon delivers."""
        # 1. Create task (cloud agent delegates)
        task = await task_manager.create_task(
            requesting_agent="engineering-manager",
            prompt="Summarize the sprint results",
            task_type="summarize",
        )
        assert task.status == LocalTaskStatus.PENDING

        # 2. Worker claims it
        await task_manager.claim_task(task.task_id, "qwen2.5:32b")
        t = await task_manager.get_task(task.task_id)
        assert t.status == LocalTaskStatus.RUNNING

        # 3. Worker completes it (normally fires PG NOTIFY)
        await task_manager.complete_task(task.task_id, "Sprint velocity was 42 points.")
        t = await task_manager.get_task(task.task_id)
        assert t.status == LocalTaskStatus.COMPLETED

        # 4. Daemon delivers result as bus message
        await daemon._deliver_result(task.task_id)

        # 5. Verify: bus message exists for the requesting agent
        pending = await bus.get_pending("engineering-manager")
        assert len(pending) == 1
        assert "Sprint velocity was 42 points." in pending[0].content

        # 6. Verify: task marked delivered
        t = await task_manager.get_task(task.task_id)
        assert t.status == LocalTaskStatus.DELIVERED



class TestGetLocalTaskResultTool:
    """Tests for the get_local_task_result runtime tool."""

    async def _make_runtime(self, db, registry, bus, task_manager):
        from agora.core.runtime import AgentRuntime
        from agora.providers.base import ProviderConfig
        from tests.conftest import MockProvider

        config = AgentConfig(
            agent_id="test-agent",
            name="Test",
            description="Test agent",
            capabilities=["testing"],
            system_prompt="Test",
        )
        registry.register(config)
        provider = MockProvider(ProviderConfig(provider_type="mock", model="test"))
        return AgentRuntime(
            agent_config=config, db=db, registry=registry,
            bus=bus, provider=provider, task_manager=task_manager,
        )

    async def test_retrieves_completed_task(self, db, registry, bus, task_manager):
        runtime = await self._make_runtime(db, registry, bus, task_manager)
        task = await task_manager.create_task(
            requesting_agent="test-agent", prompt="Generate code",
        )
        await task_manager.claim_task(task.task_id, "qwen2.5:32b")
        raw_code = "def fibonacci(n):\n    if n <= 1:\n        return n\n    return fibonacci(n-1) + fibonacci(n-2)"
        await task_manager.complete_task(task.task_id, raw_code)

        result = await runtime.execute_tool(
            "get_local_task_result", {"task_id": task.task_id},
        )
        assert "RAW OUTPUT" in result
        assert "def fibonacci" in result
        assert "qwen2.5:32b" in result

    async def test_pending_task_returns_status(self, db, registry, bus, task_manager):
        runtime = await self._make_runtime(db, registry, bus, task_manager)
        task = await task_manager.create_task(
            requesting_agent="test-agent", prompt="Task",
        )
        result = await runtime.execute_tool(
            "get_local_task_result", {"task_id": task.task_id},
        )
        assert "still pending" in result

    async def test_failed_task_returns_error(self, db, registry, bus, task_manager):
        runtime = await self._make_runtime(db, registry, bus, task_manager)
        task = await task_manager.create_task(
            requesting_agent="test-agent", prompt="Task",
        )
        await task_manager.claim_task(task.task_id, "model")
        await task_manager.fail_task(task.task_id, "OOM killed")

        result = await runtime.execute_tool(
            "get_local_task_result", {"task_id": task.task_id},
        )
        assert "failed" in result
        assert "OOM killed" in result

    async def test_nonexistent_task(self, db, registry, bus, task_manager):
        runtime = await self._make_runtime(db, registry, bus, task_manager)
        result = await runtime.execute_tool(
            "get_local_task_result", {"task_id": "nonexistent"},
        )
        assert "Error" in result
        assert "No task found" in result

    async def test_empty_task_id(self, db, registry, bus, task_manager):
        runtime = await self._make_runtime(db, registry, bus, task_manager)
        result = await runtime.execute_tool(
            "get_local_task_result", {"task_id": ""},
        )
        assert "Error" in result

    async def test_tool_in_tool_list(self, db, registry, bus, task_manager):
        runtime = await self._make_runtime(db, registry, bus, task_manager)
        tool_names = [t.name for t in runtime._get_all_tools()]
        assert "get_local_task_result" in tool_names


# ---------------------------------------------------------------------------
# LocalTaskWorker._process_task — HTTP path
# ---------------------------------------------------------------------------


class TestWorkerProcessTask:
    """The worker's HTTP call MUST run via asyncio.to_thread + sync
    httpx, not async httpx. QtAsyncio's event loop is missing
    ``getaddrinfo`` so async httpx blows up on any non-cached hostname
    when the worker is running inside the GUI process. The same pattern
    in OllamaProvider (commit 26ec608) is the canonical fix.
    """

    async def test_process_task_runs_http_in_worker_thread(
        self, db, task_manager, monkeypatch,
    ):
        """Verify _process_task dispatches the HTTP call via
        asyncio.to_thread — pinning the QtAsyncio bypass."""
        import threading

        worker = LocalTaskWorker(task_manager)
        task = await task_manager.create_task(
            requesting_agent="agent-a", prompt="hi",
        )

        calling_thread: dict[str, int] = {}

        def fake_post_to_ollama(self, full_prompt: str) -> str:
            calling_thread["ident"] = threading.get_ident()
            assert full_prompt == "hi"
            return "ok"

        monkeypatch.setattr(
            LocalTaskWorker, "_post_to_ollama", fake_post_to_ollama,
        )

        await worker._process_task(task)

        main_thread_ident = threading.get_ident()
        assert "ident" in calling_thread, "_post_to_ollama was not called"
        assert calling_thread["ident"] != main_thread_ident, (
            "_post_to_ollama ran on the main thread — must dispatch via "
            "asyncio.to_thread so QtAsyncio's broken getaddrinfo() is "
            "never on the call path"
        )

        # Task transitioned to completed with the mocked response body.
        fetched = await task_manager.get_task(task.task_id)
        assert fetched.status == LocalTaskStatus.COMPLETED
        assert fetched.result == "ok"

    async def test_process_task_marks_failed_on_http_error(
        self, db, task_manager, monkeypatch,
    ):
        worker = LocalTaskWorker(task_manager)
        task = await task_manager.create_task(
            requesting_agent="agent-a", prompt="hi",
        )

        def boom(self, full_prompt: str) -> str:
            raise RuntimeError("ollama unreachable")

        monkeypatch.setattr(LocalTaskWorker, "_post_to_ollama", boom)

        await worker._process_task(task)

        fetched = await task_manager.get_task(task.task_id)
        assert fetched.status == LocalTaskStatus.FAILED
        assert fetched.error and "ollama unreachable" in fetched.error

    async def test_process_task_prepends_context(
        self, db, task_manager, monkeypatch,
    ):
        worker = LocalTaskWorker(task_manager)
        task = await task_manager.create_task(
            requesting_agent="agent-a",
            prompt="summarise",
            context="here is the doc body",
        )

        seen: dict[str, str] = {}

        def capture(self, full_prompt: str) -> str:
            seen["prompt"] = full_prompt
            return ""

        monkeypatch.setattr(LocalTaskWorker, "_post_to_ollama", capture)

        await worker._process_task(task)

        # Context appears in the assembled prompt with the existing
        # "Context: ... --- ... Task: ..." framing preserved.
        assert "Context:" in seen["prompt"]
        assert "here is the doc body" in seen["prompt"]
        assert "Task:\nsummarise" in seen["prompt"]
