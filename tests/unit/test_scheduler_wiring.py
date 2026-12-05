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

"""Wiring tests for ``Orchestrator.start_event_system`` hosting the
Scheduler (daemon-host brief, Unit 1).

The Scheduler class is well-covered by its own unit tests; this file
locks the specific behaviour that AGORA_ENABLE_SCHEDULER is not a
no-op in production processes — which it silently was, until the
Dispatcher-shaped hosting block landed here.

Mirrors ``TestOrchestratorWiring`` in ``test_adapter_manager.py``:
monkeypatch env flags → reload ``agora.core.config`` → drive
``start_event_system`` / ``release_all`` → assert on the
``orch.scheduler`` attribute.
"""

from __future__ import annotations

import importlib

import pytest

from agora.core.bus import MessageBus
from agora.core.orchestrator import Orchestrator
from agora.core.registry import AgentRegistry


@pytest.fixture(autouse=True)
def reset_event_flags(monkeypatch):
    """Guarantee test isolation on the module-level ``config`` flags.

    Every wiring test flips ``AGORA_ENABLE_*`` env vars and reloads
    the config module so the flag change is observable in the code
    under test. The teardown undoes it, then reloads again so any
    later test sees the process's real environment.
    """
    yield
    for v in (
        "AGORA_ENABLE_EVENT_SYSTEM",
        "AGORA_ENABLE_DISPATCHER",
        "AGORA_ENABLE_SCHEDULER",
    ):
        monkeypatch.delenv(v, raising=False)
    from agora.core import config as config_module
    importlib.reload(config_module)


def _enable(monkeypatch, **flags: bool) -> None:
    """Set the requested ``AGORA_ENABLE_*`` env vars and reload
    config. ``**flags`` keys are the short names (event_system,
    dispatcher, scheduler)."""
    if flags.get("event_system"):
        monkeypatch.setenv("AGORA_ENABLE_EVENT_SYSTEM", "1")
    if flags.get("dispatcher"):
        monkeypatch.setenv("AGORA_ENABLE_DISPATCHER", "1")
    if flags.get("scheduler"):
        monkeypatch.setenv("AGORA_ENABLE_SCHEDULER", "1")
    from agora.core import config as config_module
    importlib.reload(config_module)


class TestSchedulerHosting:
    """The load-bearing contract that this brief exists to establish:
    a production process with ``AGORA_ENABLE_SCHEDULER=1`` actually
    runs a Scheduler. Silent no-ops in every production process were
    the pre-brief state and are the regression this locks against."""

    async def test_scheduler_field_defaults_to_none(self, db, registry, bus):
        """The attribute exists at ``__init__`` time so callers can
        introspect / assign without needing a lifecycle call first."""
        orch = Orchestrator(db=db, registry=registry, bus=bus)
        assert hasattr(orch, "scheduler")
        assert orch.scheduler is None

    async def test_scheduler_started_when_flag_is_on(
        self, db, monkeypatch,
    ):
        """The straight-line acceptance criterion for Unit 1: with
        both EVENT_SYSTEM and SCHEDULER on, ``start_event_system``
        constructs and starts a Scheduler."""
        _enable(monkeypatch, event_system=True, scheduler=True)
        registry = AgentRegistry(db)
        bus = MessageBus(db)
        orch = Orchestrator(db=db, registry=registry, bus=bus)

        await orch.start_event_system()
        try:
            assert orch.scheduler is not None
            # The Scheduler's own ``start()`` sets ``_running=True``
            # ONLY when the flag is on and a fresh loop was spawned.
            # We piggyback on it here as the "started, not just
            # constructed" tell.
            assert orch.scheduler._running is True
        finally:
            await orch.release_all()

    async def test_scheduler_stays_none_when_flag_is_off(
        self, db, monkeypatch,
    ):
        """EVENT_SYSTEM on but SCHEDULER off must not construct a
        Scheduler. Guards against the outer-if-block-missing
        regression this brief exists to close: if the outer guard
        was accidentally dropped, ``Scheduler.start()``'s internal
        no-op would still hide the fault — hence assert on
        ``is None``, not on ``_running``."""
        _enable(monkeypatch, event_system=True, dispatcher=False, scheduler=False)
        registry = AgentRegistry(db)
        bus = MessageBus(db)
        orch = Orchestrator(db=db, registry=registry, bus=bus)

        await orch.start_event_system()
        try:
            assert orch.scheduler is None
        finally:
            await orch.release_all()

    async def test_start_event_system_noop_without_event_system(
        self, db, monkeypatch,
    ):
        """EVENT_SYSTEM off short-circuits before either of the
        inner blocks. Even with SCHEDULER on, no Scheduler is
        constructed."""
        monkeypatch.delenv("AGORA_ENABLE_EVENT_SYSTEM", raising=False)
        monkeypatch.setenv("AGORA_ENABLE_SCHEDULER", "1")
        from agora.core import config as config_module
        importlib.reload(config_module)

        registry = AgentRegistry(db)
        bus = MessageBus(db)
        orch = Orchestrator(db=db, registry=registry, bus=bus)

        await orch.start_event_system()
        try:
            assert orch.scheduler is None
        finally:
            await orch.release_all()

    async def test_release_all_stops_scheduler_and_nulls_the_field(
        self, db, monkeypatch,
    ):
        """Symmetric to the start block: ``release_all`` must call
        ``stop()`` and then null the field so a repeated
        ``release_all`` is a no-op. Mirrors
        ``TestOrchestratorWiring::test_release_all_stops_adapter_manager_and_dispatcher``."""
        registry = AgentRegistry(db)
        bus = MessageBus(db)
        orch = Orchestrator(db=db, registry=registry, bus=bus)

        class _TrackingScheduler:
            def __init__(self) -> None:
                self.stop_calls = 0

            async def stop(self) -> None:
                self.stop_calls += 1

        fake = _TrackingScheduler()
        orch.scheduler = fake

        await orch.release_all()
        assert fake.stop_calls == 1
        assert orch.scheduler is None

    async def test_release_all_stop_ordering_producer_before_consumer(
        self, db, monkeypatch,
    ):
        """The Scheduler is an event PRODUCER and the Dispatcher is
        the CONSUMER. Producer must stop first so the dispatcher
        never picks up a row that's already in-flight from the
        scheduler's last tick. This test pins the ordering in
        ``release_all`` — the only place it matters."""
        registry = AgentRegistry(db)
        bus = MessageBus(db)
        orch = Orchestrator(db=db, registry=registry, bus=bus)

        stop_order: list[str] = []

        class _TrackingScheduler:
            async def stop(self) -> None:
                stop_order.append("scheduler")

        class _TrackingDispatcher:
            async def stop(self) -> None:
                stop_order.append("dispatcher")

        orch.scheduler = _TrackingScheduler()
        orch.dispatcher = _TrackingDispatcher()

        await orch.release_all()
        assert stop_order == ["scheduler", "dispatcher"], (
            f"expected scheduler stop before dispatcher; got {stop_order}"
        )

    async def test_scheduler_start_failure_does_not_leave_a_dangling_field(
        self, db, monkeypatch,
    ):
        """A raise inside ``Scheduler.start()`` must not leave
        ``orch.scheduler`` set to the partially-initialised object —
        release_all would then try to stop a Scheduler that never
        finished starting, mask the real error, or crash. Mirrors
        the Dispatcher block's try/except/None pattern."""
        _enable(monkeypatch, event_system=True, scheduler=True)
        registry = AgentRegistry(db)
        bus = MessageBus(db)
        orch = Orchestrator(db=db, registry=registry, bus=bus)

        # Force Scheduler.start to raise mid-flight. Patch on the
        # class so the new instance the orchestrator constructs
        # picks it up.
        from agora.core import scheduler as scheduler_module

        async def _boom(self) -> None:  # noqa: ARG001 — signature match
            raise RuntimeError("simulated scheduler-start failure")

        monkeypatch.setattr(
            scheduler_module.Scheduler, "start", _boom,
        )
        await orch.start_event_system()
        try:
            assert orch.scheduler is None
        finally:
            await orch.release_all()
