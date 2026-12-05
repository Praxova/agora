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

"""Tests for the dispatcher's inbound triage leg + timeout scan
(Phase 5, Prompt 4).

Covers:
  - The triage_decision parser (pure, no DB).
  - End-to-end decision consumption for forward / forward_with_context /
    drop / escalate / unparseable, including stale-decision + unknown-
    event_id guards.
  - The per-tick timeout scan in both strict and permissive modes, plus
    the no-loop guard that prevents permissive fallbacks from re-entering
    triage.
"""

from __future__ import annotations

import asyncio
import importlib
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from agora.core.agent_executions import AgentExecutionManager
from agora.core.bus import MessageBus
from agora.core.dispatch_rules import DispatchRuleManager
from agora.core.dispatcher import Dispatcher
from agora.core.event_log import EventLog
from agora.core.models import (
    AgentConfig,
    BusMessage,
    EventEnvelope,
    EventPriority,
    EventProcessingStatus,
    EventSourceType,
    MessageType,
)
from agora.core.registry import AgentRegistry
from agora.core.triage_decision import (
    TriageConfidence,
    TriageDecisionType,
    parse_decision,
)
from agora.core.triage_rules import TriageRuleManager


# ---------------------------------------------------------------------------
# Parser tests — pure, no DB
# ---------------------------------------------------------------------------


class TestParser:
    def test_forward_happy_path(self):
        d = parse_decision(
            "EVENT_ID: evt-1\n"
            "DECISION: forward\n"
            "REASON: relevant tester feedback\n"
            "CONFIDENCE: high\n"
            "CONTEXT: \n",
            expected_event_id="evt-1",
        )
        assert d.decision is TriageDecisionType.FORWARD
        assert d.confidence is TriageConfidence.HIGH
        assert d.reason == "relevant tester feedback"
        assert d.context == ""
        assert d.event_id == "evt-1"

    def test_forward_with_context_requires_context(self):
        # CONTEXT present → accepted.
        d_ok = parse_decision(
            "EVENT_ID: evt-1\n"
            "DECISION: forward_with_context\n"
            "REASON: needs background\n"
            "CONFIDENCE: medium\n"
            "CONTEXT: this is a follow-up to yesterday\n",
            expected_event_id="evt-1",
        )
        assert d_ok.decision is TriageDecisionType.FORWARD_WITH_CONTEXT
        assert d_ok.context == "this is a follow-up to yesterday"

        # CONTEXT empty → escalate parse-failure default.
        d_bad = parse_decision(
            "EVENT_ID: evt-1\n"
            "DECISION: forward_with_context\n"
            "REASON: needs background\n"
            "CONFIDENCE: medium\n"
            "CONTEXT: \n",
            expected_event_id="evt-1",
        )
        assert d_bad.decision is TriageDecisionType.ESCALATE
        assert d_bad.confidence is TriageConfidence.LOW
        assert "without CONTEXT" in d_bad.reason

    def test_drop_happy_path(self):
        d = parse_decision(
            "EVENT_ID: evt-1\nDECISION: drop\n"
            "REASON: off topic\nCONFIDENCE: medium\nCONTEXT: \n",
            expected_event_id="evt-1",
        )
        assert d.decision is TriageDecisionType.DROP
        assert d.confidence is TriageConfidence.MEDIUM

    def test_escalate_happy_path(self):
        d = parse_decision(
            "EVENT_ID: evt-1\nDECISION: escalate\n"
            "REASON: mentions a customer name\nCONFIDENCE: low\nCONTEXT: \n",
            expected_event_id="evt-1",
        )
        assert d.decision is TriageDecisionType.ESCALATE
        assert d.confidence is TriageConfidence.LOW

    def test_missing_event_id_escalates(self):
        d = parse_decision(
            "DECISION: drop\nREASON: x\nCONFIDENCE: low\nCONTEXT: \n",
            expected_event_id="evt-1",
        )
        assert d.decision is TriageDecisionType.ESCALATE
        assert d.event_id == "evt-1"
        assert "missing EVENT_ID" in d.reason

    def test_mismatched_event_id_escalates(self):
        d = parse_decision(
            "EVENT_ID: evt-other\nDECISION: drop\nREASON: x\n"
            "CONFIDENCE: low\nCONTEXT: \n",
            expected_event_id="evt-1",
        )
        assert d.decision is TriageDecisionType.ESCALATE
        assert "mismatch" in d.reason

    def test_case_insensitive(self):
        d = parse_decision(
            "EVENT_ID: evt-1\n"
            "DECISION: FORWARD\n"
            "REASON: ok\n"
            "CONFIDENCE: HIGH\n"
            "CONTEXT: \n",
            expected_event_id="evt-1",
        )
        assert d.decision is TriageDecisionType.FORWARD
        assert d.confidence is TriageConfidence.HIGH

    def test_surrounding_garbage_tolerated(self):
        d = parse_decision(
            "Sure, here's my decision:\n\n"
            "EVENT_ID: evt-1\n"
            "DECISION: forward\n"
            "REASON: looks legit\n"
            "CONFIDENCE: high\n"
            "CONTEXT: \n"
            "\n(end of response)\n",
            expected_event_id="evt-1",
        )
        assert d.decision is TriageDecisionType.FORWARD
        assert d.reason == "looks legit"

    def test_unknown_decision_value_escalates(self):
        d = parse_decision(
            "EVENT_ID: evt-1\nDECISION: ignore\nREASON: x\n"
            "CONFIDENCE: low\nCONTEXT: \n",
            expected_event_id="evt-1",
        )
        assert d.decision is TriageDecisionType.ESCALATE
        assert "unknown DECISION" in d.reason

    def test_unknown_confidence_defaults_to_low(self):
        d = parse_decision(
            "EVENT_ID: evt-1\nDECISION: drop\n"
            "REASON: off topic\nCONFIDENCE: weirdo\nCONTEXT: \n",
            expected_event_id="evt-1",
        )
        # Decision still accepted; confidence floors to low.
        assert d.decision is TriageDecisionType.DROP
        assert d.confidence is TriageConfidence.LOW

    def test_empty_content_escalates(self):
        d = parse_decision("", expected_event_id="evt-1")
        assert d.decision is TriageDecisionType.ESCALATE
        assert "empty content" in d.reason


# ---------------------------------------------------------------------------
# End-to-end helpers
# ---------------------------------------------------------------------------


def _enable_triage_and_dispatcher(monkeypatch) -> None:
    monkeypatch.setenv("AGORA_ENABLE_EVENT_SYSTEM", "1")
    monkeypatch.setenv("AGORA_ENABLE_DISPATCHER", "1")
    monkeypatch.setenv("AGORA_ENABLE_TRIAGE", "1")
    from agora.core import config as config_module
    importlib.reload(config_module)


@pytest.fixture(autouse=True)
def reset_flags_after_test(monkeypatch):
    yield
    monkeypatch.delenv("AGORA_ENABLE_EVENT_SYSTEM", raising=False)
    monkeypatch.delenv("AGORA_ENABLE_DISPATCHER", raising=False)
    monkeypatch.delenv("AGORA_ENABLE_TRIAGE", raising=False)
    monkeypatch.delenv("AGORA_TRIAGE_TIMEOUT_SECONDS", raising=False)
    from agora.core import config as config_module
    importlib.reload(config_module)


@pytest.fixture
def event_log(db):
    return EventLog(db)


@pytest.fixture
def bus(db):
    return MessageBus(db)


@pytest.fixture
def dispatch_rules(db):
    return DispatchRuleManager(db)


@pytest.fixture
def triage_rules(db):
    return TriageRuleManager(db)


@pytest.fixture
def executions(db):
    return AgentExecutionManager(db)


@pytest.fixture
async def registry(db):
    return AgentRegistry(db)


def _make_agent(agent_id: str, **extra) -> AgentConfig:
    return AgentConfig(
        agent_id=agent_id,
        name=agent_id,
        description="d",
        capabilities=["testing"],
        system_prompt="s",
        **extra,
    )


async def _new_dispatcher(
    db, event_log, bus, registry, dispatch_rules,
    executions, triage_rules,
    *, max_active: int = 2, poll_interval: float = 0.2, orchestrator=None,
) -> Dispatcher:
    return Dispatcher(
        db=db,
        event_log=event_log,
        bus=bus,
        registry=registry,
        dispatch_rules=dispatch_rules,
        executions=executions,
        max_active=max_active,
        poll_interval=poll_interval,
        triage_rules=triage_rules,
        orchestrator=orchestrator,
    )


async def _wait_for_status(
    db, event_id: str, target_status: str, *, timeout: float = 5.0,
) -> str:
    deadline = asyncio.get_event_loop().time() + timeout
    row = None
    while asyncio.get_event_loop().time() < deadline:
        row = await db.fetchrow(
            "SELECT processing_status FROM event_log WHERE event_id = $1",
            event_id,
        )
        if row and row["processing_status"] == target_status:
            return row["processing_status"]
        await asyncio.sleep(0.05)
    return row["processing_status"] if row else "missing"


async def _seed_triage_pending_event(
    event_log, triage_rules, bus,
    *,
    source_type=EventSourceType.DISCORD,
    source_instance="chan-1",
    target_agent="bluewriter-em",
    db=None,
    received_at: datetime | None = None,
) -> tuple[str, str]:
    """Seed an event in dispatched_to_triage with the rule link on metadata.

    Returns (event_id, rule_id).
    """
    rule = await triage_rules.create(
        source_type=source_type,
        source_instance=source_instance,
        target_agent=target_agent,
        classification_prompt="test prompt",
    )
    envelope = await event_log.insert(EventEnvelope(
        source_type=source_type,
        source_instance=source_instance,
        payload={"content": "hi"},
    ))
    await event_log.mark_status(
        envelope.event_id,
        EventProcessingStatus.DISPATCHED_TO_TRIAGE,
        metadata_update={
            "triage_rule_id": rule.rule_id,
            "triage_target_agent": target_agent,
        },
    )
    if received_at is not None and db is not None:
        await db.execute(
            "UPDATE event_log SET received_at = $1 WHERE event_id = $2",
            received_at, envelope.event_id,
        )
    return envelope.event_id, rule.rule_id


async def _publish_decision(
    bus, *, event_id: str, decision: str, reason: str = "x",
    confidence: str = "medium", context: str = "",
) -> BusMessage:
    content = (
        f"EVENT_ID: {event_id}\n"
        f"DECISION: {decision}\n"
        f"REASON: {reason}\n"
        f"CONFIDENCE: {confidence}\n"
        f"CONTEXT: {context}\n"
    )
    msg = BusMessage(
        message_type=MessageType.NOTIFICATION,
        source_agent="tool-proxy",
        target_agent="dispatcher",
        subject="triage_decision",
        content=content,
        correlation_id=event_id,
        metadata={
            "reply_to": "dispatcher",
            "triage_event_id": event_id,
        },
    )
    await bus.publish(msg)
    return msg


# ---------------------------------------------------------------------------
# End-to-end tests
# ---------------------------------------------------------------------------


class TestForwardDecision:
    async def test_forward_routes_to_target_agent(
        self, db, event_log, bus, registry, dispatch_rules,
        executions, triage_rules, monkeypatch,
    ):
        _enable_triage_and_dispatcher(monkeypatch)
        await registry.register(_make_agent("bluewriter-em"))
        event_id, _ = await _seed_triage_pending_event(
            event_log, triage_rules, bus,
        )
        await _publish_decision(
            bus, event_id=event_id, decision="forward",
            reason="tester feedback", confidence="high",
        )

        dispatcher = await _new_dispatcher(
            db, event_log, bus, registry, dispatch_rules,
            executions, triage_rules,
        )
        try:
            await dispatcher.start()
            await _wait_for_status(db, event_id, "dispatched")
        finally:
            await dispatcher.stop()

        bus_rows = await db.fetch(
            "SELECT * FROM bus_messages WHERE target_agent = 'bluewriter-em'"
        )
        assert len(bus_rows) == 1
        bm = bus_rows[0]
        assert bm["correlation_id"] == event_id
        meta = json.loads(bm["metadata"])
        assert meta["routing_reason"] == "triage_forward"
        assert meta["triage_decision"] == "forward"
        assert meta["triage_reason"] == "tester feedback"
        assert meta["triage_confidence"] == "high"

        ev_row = await db.fetchrow(
            "SELECT metadata FROM event_log WHERE event_id = $1", event_id,
        )
        ev_meta = json.loads(ev_row["metadata"])
        assert ev_meta["routed_to"] == "bluewriter-em"
        assert ev_meta["triage_decision"] == "forward"


class TestForwardWithContext:
    async def test_context_prepended_and_recorded(
        self, db, event_log, bus, registry, dispatch_rules,
        executions, triage_rules, monkeypatch,
    ):
        _enable_triage_and_dispatcher(monkeypatch)
        await registry.register(_make_agent("bluewriter-em"))
        event_id, _ = await _seed_triage_pending_event(
            event_log, triage_rules, bus,
        )
        await _publish_decision(
            bus,
            event_id=event_id,
            decision="forward_with_context",
            reason="needs prior thread",
            confidence="high",
            context="this is a follow-up to yesterday's complaint",
        )

        dispatcher = await _new_dispatcher(
            db, event_log, bus, registry, dispatch_rules,
            executions, triage_rules,
        )
        try:
            await dispatcher.start()
            await _wait_for_status(db, event_id, "dispatched")
        finally:
            await dispatcher.stop()

        bus_rows = await db.fetch(
            "SELECT * FROM bus_messages WHERE target_agent = 'bluewriter-em'"
        )
        assert len(bus_rows) == 1
        content = bus_rows[0]["content"]
        assert content.startswith(
            "this is a follow-up to yesterday's complaint"
        )
        assert "---" in content
        assert "Event source: discord:chan-1" in content
        meta = json.loads(bus_rows[0]["metadata"])
        assert meta["triage_context"].startswith("this is a follow-up")


class TestDropDecision:
    async def test_drop_marks_ignored_no_bus_message(
        self, db, event_log, bus, registry, dispatch_rules,
        executions, triage_rules, monkeypatch,
    ):
        _enable_triage_and_dispatcher(monkeypatch)
        await registry.register(_make_agent("bluewriter-em"))
        event_id, _ = await _seed_triage_pending_event(
            event_log, triage_rules, bus,
        )
        await _publish_decision(
            bus, event_id=event_id, decision="drop",
            reason="self-echo", confidence="high",
        )

        dispatcher = await _new_dispatcher(
            db, event_log, bus, registry, dispatch_rules,
            executions, triage_rules,
        )
        try:
            await dispatcher.start()
            await _wait_for_status(db, event_id, "ignored")
        finally:
            await dispatcher.stop()

        ev_row = await db.fetchrow(
            "SELECT metadata FROM event_log WHERE event_id = $1", event_id,
        )
        meta = json.loads(ev_row["metadata"])
        assert meta["ignored_reason"] == "triage_dropped"
        assert meta["triage_reason"] == "self-echo"

        # No bus message published to the target agent.
        forwarded = await db.fetchval(
            "SELECT COUNT(*) FROM bus_messages WHERE target_agent = 'bluewriter-em'"
        )
        assert forwarded == 0


class TestEscalateDecision:
    async def test_escalate_writes_notification_keeps_status(
        self, db, event_log, bus, registry, dispatch_rules,
        executions, triage_rules, monkeypatch,
    ):
        _enable_triage_and_dispatcher(monkeypatch)
        await registry.register(_make_agent("bluewriter-em"))
        event_id, _ = await _seed_triage_pending_event(
            event_log, triage_rules, bus,
        )
        await _publish_decision(
            bus, event_id=event_id, decision="escalate",
            reason="mentions VIP customer name", confidence="low",
        )

        dispatcher = await _new_dispatcher(
            db, event_log, bus, registry, dispatch_rules,
            executions, triage_rules,
        )
        try:
            await dispatcher.start()
            # Wait for processing: escalate keeps status the same, so
            # poll for metadata.triage_decision to appear.
            deadline = asyncio.get_event_loop().time() + 5.0
            ev_meta: dict | None = None
            while asyncio.get_event_loop().time() < deadline:
                row = await db.fetchrow(
                    "SELECT processing_status, metadata FROM event_log "
                    "WHERE event_id = $1", event_id,
                )
                meta = json.loads(row["metadata"])
                if meta.get("triage_decision") == "escalate":
                    ev_meta = meta
                    assert row["processing_status"] == "dispatched_to_triage"
                    break
                await asyncio.sleep(0.05)
        finally:
            await dispatcher.stop()

        assert ev_meta is not None
        assert ev_meta["triage_reason"] == "mentions VIP customer name"
        assert ev_meta["triage_confidence"] == "low"

        # notification_log has exactly one escalation row for this event.
        notif_rows = await db.fetch(
            "SELECT * FROM notification_log WHERE source = $1", event_id,
        )
        assert len(notif_rows) == 1
        n = notif_rows[0]
        assert n["type"] == "escalation"
        assert n["urgency"] == "normal"
        assert n["resolution_status"] == "pending"
        assert n["message"] == "mentions VIP customer name"
        available = json.loads(n["available_actions"])
        assert set(available) == {"route_to_agent", "handle_personally", "drop"}


class TestStaleDecision:
    async def test_decision_for_already_resolved_event_silently_ignored(
        self, db, event_log, bus, registry, dispatch_rules,
        executions, triage_rules, monkeypatch,
    ):
        _enable_triage_and_dispatcher(monkeypatch)
        await registry.register(_make_agent("bluewriter-em"))
        event_id, _ = await _seed_triage_pending_event(
            event_log, triage_rules, bus,
        )
        # Flip the event to dispatched BEFORE the decision is processed.
        await event_log.mark_status(
            event_id, EventProcessingStatus.DISPATCHED,
        )
        await _publish_decision(
            bus, event_id=event_id, decision="drop",
            reason="late", confidence="low",
        )

        dispatcher = await _new_dispatcher(
            db, event_log, bus, registry, dispatch_rules,
            executions, triage_rules,
        )
        try:
            await dispatcher.start()
            await asyncio.sleep(0.6)  # let at least one tick run
        finally:
            await dispatcher.stop()

        ev_row = await db.fetchrow(
            "SELECT processing_status FROM event_log WHERE event_id = $1",
            event_id,
        )
        # Status unchanged — stale decision was silently ignored.
        assert ev_row["processing_status"] == "dispatched"

        # The bus message was marked read so the loop doesn't spin.
        bm_rows = await db.fetch(
            "SELECT status FROM bus_messages WHERE target_agent = 'dispatcher'"
        )
        assert all(r["status"] == "read" for r in bm_rows)


class TestUnknownEventId:
    async def test_unknown_event_id_no_crash(
        self, db, event_log, bus, registry, dispatch_rules,
        executions, triage_rules, monkeypatch,
    ):
        _enable_triage_and_dispatcher(monkeypatch)
        await _publish_decision(
            bus, event_id="no-such-event", decision="drop",
            reason="x", confidence="low",
        )
        dispatcher = await _new_dispatcher(
            db, event_log, bus, registry, dispatch_rules,
            executions, triage_rules,
        )
        try:
            await dispatcher.start()
            await asyncio.sleep(0.6)
        finally:
            await dispatcher.stop()
        # No crash; the bus message was marked read.
        bm_rows = await db.fetch(
            "SELECT status FROM bus_messages WHERE target_agent = 'dispatcher'"
        )
        assert all(r["status"] == "read" for r in bm_rows)


class TestUnparseableReply:
    async def test_unparseable_reply_escalates(
        self, db, event_log, bus, registry, dispatch_rules,
        executions, triage_rules, monkeypatch,
    ):
        _enable_triage_and_dispatcher(monkeypatch)
        await registry.register(_make_agent("bluewriter-em"))
        event_id, _ = await _seed_triage_pending_event(
            event_log, triage_rules, bus,
        )
        # Total garbage content.
        garbage = BusMessage(
            message_type=MessageType.NOTIFICATION,
            source_agent="tool-proxy",
            target_agent="dispatcher",
            subject="triage_decision",
            content="I think maybe we should... forward? idk",
            correlation_id=event_id,
            metadata={"triage_event_id": event_id, "reply_to": "dispatcher"},
        )
        await bus.publish(garbage)

        dispatcher = await _new_dispatcher(
            db, event_log, bus, registry, dispatch_rules,
            executions, triage_rules,
        )
        try:
            await dispatcher.start()
            deadline = asyncio.get_event_loop().time() + 5.0
            notif: list = []
            while asyncio.get_event_loop().time() < deadline:
                notif = await db.fetch(
                    "SELECT * FROM notification_log WHERE source = $1",
                    event_id,
                )
                if notif:
                    break
                await asyncio.sleep(0.05)
        finally:
            await dispatcher.stop()

        assert len(notif) == 1
        assert notif[0]["type"] == "escalation"
        assert "unparseable" in notif[0]["message"].lower()


class TestMultipleDecisionsSameTick:
    async def test_all_processed(
        self, db, event_log, bus, registry, dispatch_rules,
        executions, triage_rules, monkeypatch,
    ):
        _enable_triage_and_dispatcher(monkeypatch)
        await registry.register(_make_agent("bluewriter-em"))

        # Three events, three decisions: forward, drop, escalate.
        e1, _ = await _seed_triage_pending_event(
            event_log, triage_rules, bus,
            source_instance="chan-1",
        )
        e2, _ = await _seed_triage_pending_event(
            event_log, triage_rules, bus,
            source_type=EventSourceType.EMAIL,
            source_instance="m2@example.com",
            target_agent="email-em",
        )
        e3, _ = await _seed_triage_pending_event(
            event_log, triage_rules, bus,
            source_type=EventSourceType.WEBHOOK,
            source_instance="hook-3",
            target_agent="webhook-em",
        )
        await registry.register(_make_agent("email-em"))
        await registry.register(_make_agent("webhook-em"))

        await _publish_decision(
            bus, event_id=e1, decision="forward", reason="r1",
            confidence="high",
        )
        await _publish_decision(
            bus, event_id=e2, decision="drop", reason="r2",
            confidence="high",
        )
        await _publish_decision(
            bus, event_id=e3, decision="escalate", reason="r3",
            confidence="low",
        )

        dispatcher = await _new_dispatcher(
            db, event_log, bus, registry, dispatch_rules,
            executions, triage_rules,
        )
        try:
            await dispatcher.start()
            await _wait_for_status(db, e1, "dispatched")
            await _wait_for_status(db, e2, "ignored")
            # escalate leaves status unchanged; poll metadata.
            deadline = asyncio.get_event_loop().time() + 5.0
            while asyncio.get_event_loop().time() < deadline:
                row = await db.fetchrow(
                    "SELECT metadata FROM event_log WHERE event_id = $1", e3,
                )
                if json.loads(row["metadata"]).get("triage_decision") == "escalate":
                    break
                await asyncio.sleep(0.05)
        finally:
            await dispatcher.stop()

        # e1 forwarded, e2 dropped, e3 escalated.
        assert (await db.fetchval(
            "SELECT processing_status FROM event_log WHERE event_id = $1", e1,
        )) == "dispatched"
        assert (await db.fetchval(
            "SELECT processing_status FROM event_log WHERE event_id = $1", e2,
        )) == "ignored"
        e3_row = await db.fetchrow(
            "SELECT processing_status, metadata FROM event_log WHERE event_id = $1",
            e3,
        )
        assert e3_row["processing_status"] == "dispatched_to_triage"
        assert json.loads(e3_row["metadata"])["triage_decision"] == "escalate"


# ---------------------------------------------------------------------------
# Timeout scan
# ---------------------------------------------------------------------------


class TestTimeoutStrict:
    async def test_strict_mode_escalates_and_moves_to_triage_timeout(
        self, db, event_log, bus, registry, dispatch_rules,
        executions, triage_rules, monkeypatch,
    ):
        _enable_triage_and_dispatcher(monkeypatch)
        monkeypatch.setenv("AGORA_TRIAGE_TIMEOUT_SECONDS", "1")
        from agora.core import config as config_module
        importlib.reload(config_module)

        # tool-proxy agent with strict triage_mode.
        await registry.register(
            _make_agent("tool-proxy", triage_mode="strict"),
        )
        await registry.register(_make_agent("bluewriter-em"))

        # Seed an event that has been in dispatched_to_triage for 2
        # seconds (past the 1-second timeout).
        past = datetime.now(UTC) - timedelta(seconds=2)
        event_id, _ = await _seed_triage_pending_event(
            event_log, triage_rules, bus, db=db, received_at=past,
        )

        dispatcher = await _new_dispatcher(
            db, event_log, bus, registry, dispatch_rules,
            executions, triage_rules,
        )
        try:
            await dispatcher.start()
            await _wait_for_status(db, event_id, "triage_timeout")
        finally:
            await dispatcher.stop()

        ev_row = await db.fetchrow(
            "SELECT metadata FROM event_log WHERE event_id = $1", event_id,
        )
        meta = json.loads(ev_row["metadata"])
        assert meta["triage_decision"] == "escalate"
        assert "timed out" in meta["triage_reason"].lower()
        assert meta["triage_confidence"] == "low"
        assert "triage_timeout_at" in meta

        notif = await db.fetch(
            "SELECT * FROM notification_log WHERE source = $1", event_id,
        )
        assert len(notif) == 1
        assert notif[0]["type"] == "escalation"


class TestTimeoutPermissive:
    async def test_permissive_mode_reenters_normal_routing(
        self, db, event_log, bus, registry, dispatch_rules,
        executions, triage_rules, monkeypatch,
    ):
        _enable_triage_and_dispatcher(monkeypatch)
        monkeypatch.setenv("AGORA_TRIAGE_TIMEOUT_SECONDS", "1")
        from agora.core import config as config_module
        importlib.reload(config_module)

        # Permissive mode + a normal dispatch_rule for the same source.
        await registry.register(
            _make_agent("tool-proxy", triage_mode="permissive"),
        )
        await registry.register(_make_agent("bluewriter-em"))
        await dispatch_rules.create(
            source_type=EventSourceType.DISCORD,
            source_instance="chan-1",
            agent_id="bluewriter-em",
        )

        past = datetime.now(UTC) - timedelta(seconds=2)
        event_id, _ = await _seed_triage_pending_event(
            event_log, triage_rules, bus, db=db, received_at=past,
        )

        dispatcher = await _new_dispatcher(
            db, event_log, bus, registry, dispatch_rules,
            executions, triage_rules,
        )
        try:
            await dispatcher.start()
            # First tick flips to received; subsequent tick dispatches.
            await _wait_for_status(db, event_id, "dispatched", timeout=8.0)
        finally:
            await dispatcher.stop()

        ev_row = await db.fetchrow(
            "SELECT processing_status, metadata FROM event_log WHERE event_id = $1",
            event_id,
        )
        assert ev_row["processing_status"] == "dispatched"
        meta = json.loads(ev_row["metadata"])
        assert meta["triage_fallback"] == "permissive_timeout"
        assert "triage_timeout_at" in meta

        # The event was forwarded to the normal dispatch-rule target,
        # NOT through triage.
        forwarded = await db.fetch(
            "SELECT * FROM bus_messages WHERE target_agent = 'bluewriter-em'"
        )
        assert len(forwarded) == 1
        assert "triage" not in forwarded[0]["subject"].lower()


class TestNoLoopGuard:
    async def test_fallback_tagged_event_not_recaptured_by_triage(
        self, db, event_log, bus, registry, dispatch_rules,
        executions, triage_rules, monkeypatch,
    ):
        """Once an event's metadata carries triage_fallback=permissive_timeout,
        the triage branch must skip it even if a matching rule exists."""
        _enable_triage_and_dispatcher(monkeypatch)

        # Seed a matching triage rule AND a dispatch rule.
        await registry.register(_make_agent("bluewriter-em"))
        await triage_rules.create(
            source_type=EventSourceType.DISCORD,
            source_instance="chan-1",
            target_agent="bluewriter-em",
        )
        await dispatch_rules.create(
            source_type=EventSourceType.DISCORD,
            source_instance="chan-1",
            agent_id="bluewriter-em",
        )

        # Insert an event already tagged with triage_fallback.
        envelope = await event_log.insert(EventEnvelope(
            source_type=EventSourceType.DISCORD,
            source_instance="chan-1",
            metadata={
                "triage_fallback": "permissive_timeout",
                "triage_timeout_at": datetime.now(UTC).isoformat(),
            },
        ))

        dispatcher = await _new_dispatcher(
            db, event_log, bus, registry, dispatch_rules,
            executions, triage_rules,
        )
        try:
            await dispatcher.start()
            await _wait_for_status(db, envelope.event_id, "dispatched")
        finally:
            await dispatcher.stop()

        # Normal routing path fired: one bus row targeting bluewriter-em
        # with routing_reason="rule:..." (NOT triage_forward).
        forwarded = await db.fetch(
            "SELECT * FROM bus_messages WHERE target_agent = 'bluewriter-em'"
        )
        assert len(forwarded) == 1
        meta = json.loads(forwarded[0]["metadata"])
        assert meta["routing_reason"].startswith("rule:")
        # No triage bus message published for this event.
        triage_bus = await db.fetch(
            "SELECT * FROM bus_messages WHERE subject LIKE 'triage:%'"
        )
        assert triage_bus == []
