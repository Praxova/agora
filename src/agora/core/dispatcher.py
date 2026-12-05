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

"""Background daemon that routes event_log entries to agents via the bus.

Implements Sections 5.1–5.4 and 5.7 of the event-driven daemon design.

Subscribes to the ``agora_new_event`` NOTIFY channel emitted by
EventLog.insert(), with a polling fallback for environments where
LISTEN is unavailable (QtAsyncio, test harnesses). For each received
event:

  1. Pick an agent via route_event() (Phase 3 Prompt 1).
  2. Check MAX_ACTIVE via count_active() (Phase 3 Prompt 2).
  3. Check the per-agent daily cost ceiling via daily_cost_for_agent().
  4. Publish a BusMessage with source_agent = f"event:{source_type}"
     (Section 3.7) and target_agent = the chosen agent.
  5. Update processing_status to ``dispatched``, or ``ignored`` with a
     reason if routing or gating fails.

Honors ENABLE_DISPATCHER: start() is a no-op when the flag is False.
On startup, calls AgentExecutionManager.reset_orphaned_on_startup()
per Section 5.7 to close out any row whose process died before
record_end could run.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from datetime import UTC, datetime, timedelta

import asyncpg

from agora.core import config
from agora.core.agent_executions import AgentExecutionManager
from agora.core.bus import MessageBus
from agora.core.database import Database
from agora.core.dispatch_rules import DispatchRuleManager, route_event
from agora.core.event_adapter import SourceAdapter
from agora.core.event_log import EventLog
from agora.core.models import (
    BusMessage,
    EventEnvelope,
    EventProcessingStatus,
    MessageType,
)
from agora.core.notifications import (
    NotificationManager,
    NotificationRequest,
    NotificationType,
    NotificationUrgency,
)
from agora.core.registry import AgentRegistry
from agora.core.triage_decision import (
    TriageConfidence,
    TriageDecision,
    TriageDecisionType,
    parse_decision,
)
from agora.core.triage_rules import TriageRuleManager

logger = logging.getLogger(__name__)


_DEFAULT_DAILY_COST_USD = 20.00    # Section 4.5


def _resolve_daily_cost_usd(agent_config) -> float:
    """Resolve the per-agent daily USD cap.

    Defensive: AgentConfig may not yet expose execution_budgets
    (Phase 3 Prompt 5). Falls back to Section 4.5's $20 default.
    Also tolerates a None AgentConfig (e.g. an agent was routed to
    that the registry can't find right now — the caller should have
    guarded this, but default gracefully).
    """
    if agent_config is None:
        return _DEFAULT_DAILY_COST_USD
    budgets = getattr(agent_config, "execution_budgets", None)
    if budgets is None:
        return _DEFAULT_DAILY_COST_USD
    return float(
        getattr(budgets, "daily_cost_usd", _DEFAULT_DAILY_COST_USD)
    )


def _render_event_summary(envelope: EventEnvelope) -> str:
    """Compact human-readable summary of an event for the bus message content.

    Agents that need the full payload can pull it from event_log via
    metadata.event_id. Richer rendering belongs in agents, per Section 4.3.
    """
    lines = [
        f"Event source: {envelope.source_type}:{envelope.source_instance}",
        f"Received at: {envelope.received_at.isoformat()}",
    ]
    if envelope.thread_key:
        lines.append(f"Thread: {envelope.thread_key}")
    if envelope.intended_agent:
        lines.append(f"Intended agent (hint): {envelope.intended_agent}")
    payload_preview = json.dumps(envelope.payload)[:500]
    lines.append(f"Payload (preview): {payload_preview}")
    return "\n".join(lines)


class Dispatcher:
    """Background daemon that routes event_log entries to agents via the bus."""

    POLL_INTERVAL_DEFAULT = 5.0    # seconds (LISTEN-fallback poll cadence)
    NOTIFY_CHANNEL = "agora_new_event"

    def __init__(
        self,
        db: Database,
        event_log: EventLog,
        bus: MessageBus,
        registry: AgentRegistry,
        dispatch_rules: DispatchRuleManager,
        executions: AgentExecutionManager,
        *,
        max_active: int | None = None,
        poll_interval: float = POLL_INTERVAL_DEFAULT,
        adapters: dict[str, SourceAdapter] | None = None,
        triage_rules: TriageRuleManager | None = None,
        orchestrator=None,
        notifications: NotificationManager | None = None,
    ) -> None:
        """Construct the Dispatcher.

        triage_rules: Phase 5 — when non-None AND ENABLE_TRIAGE is on,
            events matching a triage rule are routed to the tool-proxy
            agent first for classification. When None, the triage branch
            is skipped entirely (no regressions vs. pre-Phase-5).
        orchestrator: duck-typed reference used ONLY to fire-and-forget
            the tool-proxy triage invocation via get_runtime(). When
            None, the dispatcher still publishes the triage bus message
            for audit but does not invoke the runtime — tests that
            construct Dispatcher directly without an orchestrator keep
            working.
        notifications: Phase 6 Prompt 3 — when non-None, escalation and
            no-route rows route through NotificationManager.create().
            When None, triage escalation writes fall back to the inline
            SQL path from Phase 5 so the older dispatcher tests keep
            working, and no-route digest notifications are suppressed.
        """
        self._db = db
        self._event_log = event_log
        self._bus = bus
        self._registry = registry
        self._dispatch_rules = dispatch_rules
        self._executions = executions
        self._max_active = (
            max_active
            if max_active is not None
            else config.DISPATCHER_MAX_ACTIVE
        )
        self._poll_interval = poll_interval
        self._adapters: dict[str, SourceAdapter] = (
            adapters if adapters is not None else {}
        )
        self._triage_rules = triage_rules
        self._orchestrator = orchestrator
        self._notifications = notifications

        self._running = False
        self._task: asyncio.Task | None = None
        self._conn: asyncpg.Connection | None = None
        self._tick_lock = asyncio.Lock()

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start(self) -> None:
        """Start the dispatcher loop.

        No-op when ENABLE_DISPATCHER is False. Before spawning the loop,
        closes out orphaned executions per Section 5.7 and opens a
        LISTEN connection (polling fallback if LISTEN fails).
        """
        if not config.ENABLE_DISPATCHER:
            logger.info(
                "Dispatcher disabled (AGORA_ENABLE_DISPATCHER != 1); "
                "start() is a no-op"
            )
            return
        if self._running:
            return

        await self._executions.reset_orphaned_on_startup()

        # Open LISTEN connection. Fall back to polling if it fails.
        dsn = os.environ.get("AGORA_DATABASE_URL", self._db.dsn)
        try:
            if self._db._bg_loop is not None:
                # QtAsyncio path — dispatch to the background thread.
                async def _do_connect():
                    conn = await asyncpg.connect(dsn)
                    await conn.add_listener(self.NOTIFY_CHANNEL, self._on_notify)
                    return conn

                future = asyncio.run_coroutine_threadsafe(
                    _do_connect(), self._db._bg_loop,
                )
                self._conn = await asyncio.wrap_future(future)
            else:
                self._conn = await asyncpg.connect(dsn)
                await self._conn.add_listener(
                    self.NOTIFY_CHANNEL, self._on_notify,
                )
            logger.info(
                "Dispatcher: LISTEN on '%s' active", self.NOTIFY_CHANNEL,
            )
        except Exception:
            logger.warning(
                "Dispatcher: LISTEN unavailable, falling back to polling",
                exc_info=True,
            )
            self._conn = None

        self._running = True
        self._task = asyncio.ensure_future(self._loop())

        # Initial drain so any events already in event_log from before
        # start() get processed without waiting for a tick.
        try:
            await self._tick()
        except Exception:
            logger.exception("Dispatcher: initial drain tick failed")

        logger.info(
            "Dispatcher started (max_active=%d, poll_interval=%.2fs)",
            self._max_active, self._poll_interval,
        )

    async def stop(self) -> None:
        """Cancel the loop and close the LISTEN connection. Safe to call always."""
        self._running = False
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

        if self._conn is not None:
            try:
                async def _do_close():
                    try:
                        await self._conn.remove_listener(
                            self.NOTIFY_CHANNEL, self._on_notify,
                        )
                    except Exception:
                        pass
                    await self._conn.close()

                if self._db._bg_loop is not None:
                    future = asyncio.run_coroutine_threadsafe(
                        _do_close(), self._db._bg_loop,
                    )
                    await asyncio.wrap_future(future)
                else:
                    await _do_close()
            except Exception:
                logger.debug(
                    "Dispatcher: error closing LISTEN connection", exc_info=True,
                )
            self._conn = None

        logger.info("Dispatcher stopped")

    # ------------------------------------------------------------------
    # Notify + loop
    # ------------------------------------------------------------------

    def _on_notify(self, _conn, _pid, _channel, payload: str) -> None:
        """asyncpg NOTIFY callback. Schedules a drain tick.

        The callback must return quickly (asyncpg contract), so we
        kick off a tick as a separate task rather than awaiting here.
        """
        logger.debug("Dispatcher: NOTIFY received event_id=%s", payload[:8])
        try:
            loop = asyncio.get_event_loop()
        except RuntimeError:
            return
        loop.call_soon_threadsafe(lambda: asyncio.ensure_future(self._tick()))

    async def _loop(self) -> None:
        """Polling safety net. Runs every poll_interval until stop()."""
        while self._running:
            try:
                await asyncio.sleep(self._poll_interval)
            except asyncio.CancelledError:
                break
            if not self._running:
                break
            try:
                await self._tick()
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("Dispatcher: poll tick failed")

    # ------------------------------------------------------------------
    # Drain / dispatch
    # ------------------------------------------------------------------

    async def _count_received(self) -> int:
        """Return the number of events with processing_status='received'."""
        count = await self._db.fetchval(
            "SELECT COUNT(*) FROM event_log WHERE processing_status = 'received'"
        )
        return int(count or 0)

    def _apply_backpressure_logging(self, pending_count: int) -> None:
        if pending_count >= config.DISPATCHER_BACKPRESSURE_PAUSE_LOW_AT:
            logger.warning(
                "Dispatcher backpressure LEVEL 3 (overloaded): %d received "
                "events; pausing low-priority dispatch",
                pending_count,
            )
        elif pending_count >= config.DISPATCHER_BACKPRESSURE_WARN_AT:
            logger.warning(
                "Dispatcher backpressure LEVEL 2 (saturated): %d received events",
                pending_count,
            )

    async def _tick(self) -> int:
        """Drain received events subject to MAX_ACTIVE and backpressure.

        Returns the number of events dispatched on this tick. Per-event
        errors are caught and the event is marked ``failed`` with a
        dispatch_error metadata tag so the dispatcher doesn't spin on it.

        NOTIFY delivery and the polling safety net can both call this
        concurrently; an internal lock serializes ticks to avoid double-
        claiming an event pair on the same connection.
        """
        async with self._tick_lock:
            # Phase 5: inbound triage decisions first — acting on them
            # may free MAX_ACTIVE slots in the same tick (forwards
            # publish a bus message; drops close the event out; escalates
            # move it to notification_log).
            if self._triage_rules is not None:
                try:
                    await self._consume_triage_decisions()
                except Exception:
                    logger.exception(
                        "Dispatcher: triage inbound consumer crashed"
                    )
                try:
                    await self._scan_triage_timeouts()
                except Exception:
                    logger.exception(
                        "Dispatcher: triage timeout scan crashed"
                    )

            # Phase 6 Prompt 6: notification expiration scan. Gated on
            # the manager being wired so Phase 5 tests that construct
            # Dispatcher without one don't pay the cost.
            if self._notifications is not None:
                try:
                    await self._notifications.scan_expirations()
                except Exception:
                    logger.exception(
                        "Dispatcher: notification expiration scan crashed"
                    )

            pending_count = await self._count_received()
            self._apply_backpressure_logging(pending_count)

            dispatched = 0
            pause_low = (
                pending_count >= config.DISPATCHER_BACKPRESSURE_PAUSE_LOW_AT
            )

            while True:
                active = await self._executions.count_active()
                if active >= self._max_active:
                    break

                # EventLog.get_pending accepts a single-value priority filter.
                # When backpressure level 3 is active we need high+normal only;
                # fetch unfiltered then filter in Python so we don't touch
                # EventLog's signature.
                if pause_low:
                    fetched = await self._event_log.get_pending(limit=10)
                    envelopes = [
                        e for e in fetched
                        if str(e.priority) != "low"
                    ]
                    if not envelopes:
                        break
                    envelope = envelopes[0]
                else:
                    envelopes = await self._event_log.get_pending(limit=1)
                    if not envelopes:
                        break
                    envelope = envelopes[0]

                try:
                    await self._dispatch_one(envelope)
                    dispatched += 1
                except Exception as exc:
                    logger.exception(
                        "Dispatcher: _dispatch_one failed for %s",
                        envelope.event_id,
                    )
                    try:
                        await self._event_log.mark_status(
                            envelope.event_id,
                            EventProcessingStatus.FAILED,
                            metadata_update={
                                "dispatch_error": type(exc).__name__,
                            },
                        )
                    except Exception:
                        logger.exception(
                            "Dispatcher: failed to mark event %s failed",
                            envelope.event_id,
                        )
            return dispatched

    async def _dispatch_one(self, envelope: EventEnvelope) -> None:
        """Route a single event, apply gates, publish or mark ignored.

        The ``adapter:<name>`` intended_agent prefix is a carve-out
        (Section 4.2): pull-poll events dispatched to that target
        invoke the named adapter's ``poll()`` directly instead of
        producing a bus message. This short-circuits the usual routing
        path so the carve-out's scope is strictly limited to this one
        call site.

        Triage branch (Section 7.3): when ``ENABLE_TRIAGE`` is on and
        a ``TriageRule`` matches the event's (source_type,
        source_instance), the event is routed to the tool-proxy agent
        for classification via ``_send_to_triage`` and the event's
        status moves to ``dispatched_to_triage``. The dispatcher does
        not wait synchronously for the decision; the inbound leg
        (Phase 5 Prompt 4) consumes the reply bus message on a
        subsequent tick. The adapter carve-out stays ahead of triage
        so infrastructure poll events never flow through the local
        model.
        """
        hinted = envelope.intended_agent or ""
        if hinted.startswith("adapter:"):
            adapter_name = hinted[len("adapter:"):]
            adapter = self._adapters.get(adapter_name)
            if adapter is None:
                await self._event_log.mark_status(
                    envelope.event_id,
                    EventProcessingStatus.IGNORED,
                    metadata_update={
                        "ignored_reason": "adapter_not_registered",
                        "adapter_name": adapter_name,
                    },
                )
                logger.warning(
                    "Dispatcher: adapter '%s' not registered; event %s ignored",
                    adapter_name, envelope.event_id[:8],
                )
                return
            try:
                count = await adapter.poll(self._event_log)
            except Exception as exc:
                logger.exception(
                    "Dispatcher: adapter '%s' poll() failed for event %s",
                    adapter_name, envelope.event_id[:8],
                )
                await self._event_log.mark_status(
                    envelope.event_id,
                    EventProcessingStatus.FAILED,
                    metadata_update={
                        "dispatch_error": type(exc).__name__,
                        "adapter_name": adapter_name,
                    },
                )
                return
            await self._event_log.mark_status(
                envelope.event_id,
                EventProcessingStatus.PROCESSED,
                metadata_update={
                    "adapter_name": adapter_name,
                    "adapter_ingested_count": int(count or 0),
                },
            )
            logger.info(
                "Dispatcher: adapter '%s' poll() ingested %s item(s) "
                "for event %s",
                adapter_name, count, envelope.event_id[:8],
            )
            return

        # Triage branch (Phase 5). Sits between the adapter carve-out
        # above and the normal route_event path below.
        #
        # No-loop guard: events that were previously routed through
        # triage and then fell back to normal routing via the
        # permissive-mode timeout path carry
        # metadata.triage_fallback="permissive_timeout". If we didn't
        # skip here, setting their status back to 'received' would
        # re-match the same triage rule and start the cycle over.
        fallback_tag = (envelope.metadata or {}).get("triage_fallback")
        if (
            config.ENABLE_TRIAGE
            and self._triage_rules is not None
            and fallback_tag != "permissive_timeout"
        ):
            matched_triage = await self._triage_rules.find_match(
                envelope.source_type, envelope.source_instance,
            )
            if matched_triage is not None:
                await self._send_to_triage(envelope, matched_triage)
                return

        matched_rule = await self._dispatch_rules.find_match(
            envelope.source_type, envelope.source_instance,
        )
        agent_id, reason = route_event(
            envelope, self._registry, matched_rule,
        )
        if agent_id is None:
            await self._event_log.mark_status(
                envelope.event_id,
                EventProcessingStatus.IGNORED,
                metadata_update={"ignored_reason": reason},
            )
            logger.info(
                "Dispatcher: event %s ignored (reason=%s)",
                envelope.event_id[:8], reason,
            )
            # Section 5.3 — surface no-route events on the dashboard
            # via a digest-urgency escalation notification. One
            # notification per event (no aggregation): if volume
            # becomes a problem, the fix is at the adapter, not here.
            if self._notifications is not None:
                await self._create_no_route_notification(envelope, reason)
            return

        # Daily cost ceiling gate (Section 5.2 + Section 4.5).
        agent = self._registry.get(agent_id)
        daily_cap = _resolve_daily_cost_usd(agent)
        spent_today = await self._executions.daily_cost_for_agent(agent_id)
        if spent_today >= daily_cap:
            await self._event_log.mark_status(
                envelope.event_id,
                EventProcessingStatus.IGNORED,
                metadata_update={
                    "ignored_reason": "daily_cost_exceeded",
                    "daily_cost_usd": daily_cap,
                    "spent_today_usd": spent_today,
                },
            )
            logger.warning(
                "Dispatcher: agent %s daily cost cap reached "
                "($%.2f of $%.2f); event %s ignored",
                agent_id, spent_today, daily_cap, envelope.event_id[:8],
            )
            return

        # Publish to the bus with synthetic source.
        synthetic_source = f"event:{envelope.source_type}"
        combined_metadata = {
            "event_id": envelope.event_id,
            "routing_reason": reason,
        }
        combined_metadata.update(envelope.metadata)

        msg = BusMessage(
            message_type=MessageType.NOTIFICATION,
            source_agent=synthetic_source,
            target_agent=agent_id,
            subject=(
                f"Event {envelope.source_type}:{envelope.source_instance}"
            ),
            content=_render_event_summary(envelope),
            correlation_id=envelope.event_id,
            metadata=combined_metadata,
        )
        await self._bus.publish(msg)
        await self._event_log.mark_status(
            envelope.event_id,
            EventProcessingStatus.DISPATCHED,
            metadata_update={
                "routed_to": agent_id,
                "routing_reason": reason,
                "bus_message_id": msg.message_id,
            },
        )
        logger.info(
            "Dispatcher: dispatched event %s → agent %s (reason=%s)",
            envelope.event_id[:8], agent_id, reason,
        )

    # ------------------------------------------------------------------
    # Triage outbound leg (Phase 5)
    # ------------------------------------------------------------------

    async def _send_to_triage(
        self,
        envelope: EventEnvelope,
        matched_triage,
    ) -> None:
        """Publish a triage classification query to tool-proxy.

        Writes one bus message for audit (target=tool-proxy,
        ephemeral=True), flips the event to ``dispatched_to_triage``,
        and — when an orchestrator is wired — spawns a fire-and-forget
        task that invokes tool-proxy's runtime so the local model
        actually processes the query. The dispatcher does not wait for
        the reply; the inbound leg (Phase 5 Prompt 4) picks up the
        decision bus message on a subsequent tick.
        """
        summary = _render_event_summary(envelope)
        content = (
            f"{matched_triage.classification_prompt}\n\n"
            f"---\n"
            f"EVENT_ID: {envelope.event_id}\n"
            f"---\n\n"
            f"{summary}"
        )

        combined_metadata: dict = {
            "ephemeral": True,
            "triage_event_id": envelope.event_id,
            "reply_to": "dispatcher",
            "triage_rule_id": matched_triage.rule_id,
        }
        combined_metadata.update(envelope.metadata)

        msg = BusMessage(
            message_type=MessageType.QUERY,
            source_agent=f"event:{envelope.source_type}",
            target_agent="tool-proxy",
            subject=(
                f"triage: {envelope.source_type}:{envelope.source_instance}"
            ),
            content=content,
            correlation_id=envelope.event_id,
            metadata=combined_metadata,
        )
        await self._bus.publish(msg)
        await self._event_log.mark_status(
            envelope.event_id,
            EventProcessingStatus.DISPATCHED_TO_TRIAGE,
            metadata_update={
                "triage_rule_id": matched_triage.rule_id,
                "triage_target_agent": matched_triage.target_agent,
                "triage_bus_message_id": msg.message_id,
            },
        )

        if self._orchestrator is not None:
            asyncio.create_task(
                self._invoke_tool_proxy_triage(envelope, content)
            )
        else:
            logger.debug(
                "Dispatcher: triage bus message for event %s published "
                "without orchestrator wiring; tool-proxy will not be "
                "invoked from this process (timeout fallback will apply)",
                envelope.event_id[:8],
            )

        logger.info(
            "Dispatcher: routed event %s to triage via rule %s",
            envelope.event_id[:8], matched_triage.rule_id[:8],
        )

    async def _invoke_tool_proxy_triage(
        self,
        envelope: EventEnvelope,
        content: str,
    ) -> None:
        """Fire-and-forget invocation of the tool-proxy runtime.

        Runs the triage classification wake-up with ``ephemeral=True``
        so the tool-proxy's conversation history is not polluted by
        triage queries. Failures here are recorded on the event's
        metadata rather than propagated — the dispatcher's next tick
        will notice the event stuck in ``dispatched_to_triage`` and
        apply the timeout policy (Phase 5 Prompt 4).
        """
        try:
            runtime = await self._orchestrator.get_runtime("tool-proxy")
            await runtime.send_message(
                user_input=content,
                ephemeral=True,
                triggering_event_id=envelope.event_id,
            )
        except Exception as exc:
            logger.exception(
                "Dispatcher: tool-proxy triage invocation failed for "
                "event %s",
                envelope.event_id[:8],
            )
            try:
                await self._event_log.mark_status(
                    envelope.event_id,
                    EventProcessingStatus.DISPATCHED_TO_TRIAGE,
                    metadata_update={
                        "triage_invocation_error": type(exc).__name__,
                    },
                )
            except Exception:
                logger.exception(
                    "Dispatcher: also failed to record triage "
                    "invocation error for event %s",
                    envelope.event_id[:8],
                )

    # ------------------------------------------------------------------
    # Triage inbound leg (Phase 5 Prompt 4)
    # ------------------------------------------------------------------

    async def _consume_triage_decisions(self) -> int:
        """Process queued bus messages targeting the synthetic "dispatcher".

        Runs at the top of each tick. Returns the count of decisions
        actually applied; per-message errors are logged and swallowed,
        and the bus message is always marked read so one poison reply
        never causes the loop to spin.
        """
        msgs = await self._bus.get_pending("dispatcher")
        if not msgs:
            return 0

        applied = 0
        for msg in msgs:
            try:
                await self._apply_triage_decision(msg)
                applied += 1
            except Exception:
                logger.exception(
                    "Dispatcher: failed to apply triage decision msg=%s",
                    msg.message_id[:8],
                )
            try:
                await self._bus.mark_read(msg.message_id)
            except Exception:
                logger.exception(
                    "Dispatcher: failed to mark triage decision "
                    "msg %s read",
                    msg.message_id[:8],
                )
        return applied

    async def _apply_triage_decision(self, msg: BusMessage) -> None:
        """Parse a single decision reply and apply its outcome."""
        expected_event_id = (
            (msg.metadata or {}).get("triage_event_id")
            or msg.correlation_id
        )
        if not expected_event_id:
            logger.warning(
                "Dispatcher: triage decision %s has no event_id linkage",
                msg.message_id[:8],
            )
            return

        event_row = await self._db.fetchrow(
            "SELECT processing_status FROM event_log WHERE event_id = $1",
            expected_event_id,
        )
        if event_row is None:
            logger.warning(
                "Dispatcher: triage decision for unknown event %s",
                expected_event_id[:8],
            )
            return
        if event_row["processing_status"] != EventProcessingStatus.DISPATCHED_TO_TRIAGE:
            logger.info(
                "Dispatcher: ignoring stale triage decision for event %s "
                "(status=%s)",
                expected_event_id[:8], event_row["processing_status"],
            )
            return

        decision = parse_decision(
            msg.content or "", expected_event_id=expected_event_id,
        )

        envelope = await self._event_log.get_by_id(expected_event_id)
        if envelope is None:
            return  # Shouldn't happen given the status check above.

        await self._dispatch_triage_outcome(envelope, decision)

    async def _dispatch_triage_outcome(
        self,
        envelope: EventEnvelope,
        decision: TriageDecision,
    ) -> None:
        """Apply a parsed decision — one branch per TriageDecisionType."""
        base_metadata: dict = {
            "triage_decision": decision.decision.value,
            "triage_reason": decision.reason,
            "triage_confidence": decision.confidence.value,
        }

        if decision.decision is TriageDecisionType.DROP:
            await self._event_log.mark_status(
                envelope.event_id,
                EventProcessingStatus.IGNORED,
                metadata_update={
                    **base_metadata,
                    "ignored_reason": "triage_dropped",
                },
            )
            logger.info(
                "Dispatcher: triage DROP event %s — %s",
                envelope.event_id[:8], decision.reason[:80],
            )
            return

        if decision.decision is TriageDecisionType.ESCALATE:
            await self._write_escalation_notification(
                envelope, decision.reason, decision.confidence,
            )
            # Event remains dispatched_to_triage — Phase 6's operator
            # resolution transitions it to a terminal status.
            await self._event_log.mark_status(
                envelope.event_id,
                EventProcessingStatus.DISPATCHED_TO_TRIAGE,
                metadata_update=base_metadata,
            )
            logger.info(
                "Dispatcher: triage ESCALATE event %s — %s",
                envelope.event_id[:8], decision.reason[:80],
            )
            return

        # forward / forward_with_context both route to the triage
        # rule's target_agent. Resolve the agent via the triage_rule
        # stored in the event's metadata at outbound time.
        rule_id = (envelope.metadata or {}).get("triage_rule_id")
        target_agent: str | None = None
        if rule_id and self._triage_rules is not None:
            rule = await self._triage_rules.get(rule_id)
            if rule is not None:
                target_agent = rule.target_agent

        if not target_agent:
            logger.warning(
                "Dispatcher: triage forward for event %s has no "
                "resolvable target_agent; escalating instead",
                envelope.event_id[:8],
            )
            await self._write_escalation_notification(
                envelope,
                "triage forward with missing target_agent",
                TriageConfidence.LOW,
            )
            await self._event_log.mark_status(
                envelope.event_id,
                EventProcessingStatus.DISPATCHED_TO_TRIAGE,
                metadata_update={
                    **base_metadata,
                    "triage_decision": "escalate",
                    "triage_reason": "triage forward with missing target_agent",
                    "triage_confidence": TriageConfidence.LOW.value,
                },
            )
            return

        content = _render_event_summary(envelope)
        if decision.decision is TriageDecisionType.FORWARD_WITH_CONTEXT:
            content = f"{decision.context}\n\n---\n\n{content}"
            base_metadata["triage_context"] = decision.context

        out_msg = BusMessage(
            message_type=MessageType.NOTIFICATION,
            source_agent=f"event:{envelope.source_type}",
            target_agent=target_agent,
            subject=(
                f"Event {envelope.source_type}:{envelope.source_instance}"
            ),
            content=content,
            correlation_id=envelope.event_id,
            metadata={
                "event_id": envelope.event_id,
                "routing_reason": "triage_forward",
                **base_metadata,
            },
        )
        await self._bus.publish(out_msg)
        await self._event_log.mark_status(
            envelope.event_id,
            EventProcessingStatus.DISPATCHED,
            metadata_update={
                **base_metadata,
                "routed_to": target_agent,
                "bus_message_id": out_msg.message_id,
            },
        )
        logger.info(
            "Dispatcher: triage %s event %s → %s",
            decision.decision.value,
            envelope.event_id[:8],
            target_agent,
        )

    async def _create_no_route_notification(
        self,
        envelope: EventEnvelope,
        reason: str,
    ) -> None:
        """Digest-urgency escalation for an event that found no route.

        Never raises — the event is already marked ignored, and this
        notification is additive. A logging exception is the worst
        outcome of a failure here.
        """
        req = NotificationRequest(
            type=NotificationType.ESCALATION,
            urgency=NotificationUrgency.DIGEST,
            source=envelope.event_id,
            message=(
                f"No route for "
                f"{envelope.source_type}:{envelope.source_instance}"
            ),
            available_actions=[
                "route_to_agent", "handle_personally", "drop",
            ],
            metadata={
                "source_type": str(envelope.source_type),
                "source_instance": envelope.source_instance,
                "no_route_reason": reason,
            },
        )
        try:
            await self._notifications.create(req)
        except Exception:
            logger.exception(
                "Failed to create no_route notification for event %s",
                envelope.event_id[:8],
            )

    async def _write_escalation_notification(
        self,
        envelope: EventEnvelope,
        reason: str,
        confidence: TriageConfidence,
    ) -> None:
        """Insert a Section 8.4 escalation row.

        Phase 6 Prompt 3 routes the write through
        :class:`NotificationManager` when one was injected, so the row
        benefits from the shared urgency fan-out (Teams stub, on-new
        callback) and the digest / expiration machinery shares one
        code path. When no manager is wired (Phase 5 tests construct
        Dispatcher directly), we keep the inline SQL fallback so those
        tests continue to assert against a raw notification_log row.
        """
        if self._notifications is not None:
            req = NotificationRequest(
                type=NotificationType.ESCALATION,
                urgency=NotificationUrgency.NORMAL,
                source=envelope.event_id,
                message=reason,
                available_actions=[
                    "route_to_agent", "handle_personally", "drop",
                ],
                metadata={
                    "source_type": str(envelope.source_type),
                    "source_instance": envelope.source_instance,
                    "triage_confidence": (
                        confidence.value
                        if hasattr(confidence, "value")
                        else str(confidence)
                    ),
                },
            )
            try:
                await self._notifications.create(req)
                return
            except Exception:
                logger.exception(
                    "Dispatcher: NotificationManager.create failed for "
                    "event %s; falling back to inline SQL",
                    envelope.event_id[:8],
                )

        notification_id = str(uuid.uuid4())
        await self._db.execute(
            """
            INSERT INTO notification_log (
                notification_id, type, urgency, source, message,
                available_actions, delivery_attempts, resolution_status,
                metadata
            ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
            """,
            notification_id,
            "escalation",
            "normal",
            envelope.event_id,
            reason,
            json.dumps(["route_to_agent", "handle_personally", "drop"]),
            json.dumps([]),
            "pending",
            json.dumps({
                "source_type": str(envelope.source_type),
                "source_instance": envelope.source_instance,
                "triage_confidence": confidence.value,
            }),
        )

    # ------------------------------------------------------------------
    # Triage timeout scan (Section 7.7)
    # ------------------------------------------------------------------

    async def _scan_triage_timeouts(self) -> int:
        """Fallback for events stuck in dispatched_to_triage.

        Strict mode (default): escalate with reason "triage timed out
        after Ns" and move the event to TRIAGE_TIMEOUT.

        Permissive mode: flip the event back to RECEIVED so the normal
        drain path picks it up, tag metadata.triage_fallback so the
        triage branch's no-loop guard skips it the second time around.

        Mode is read from the tool-proxy AgentConfig's triage_mode
        field (Section 7.7). Missing config or any other agent →
        defaults to strict.
        """
        now = datetime.now(UTC)
        cutoff = now - timedelta(seconds=config.TRIAGE_TIMEOUT_SECONDS)

        rows = await self._db.fetch(
            """
            SELECT * FROM event_log
            WHERE processing_status = 'dispatched_to_triage'
              AND received_at <= $1
            """,
            cutoff,
        )
        if not rows:
            return 0

        tool_proxy = self._registry.get("tool-proxy")
        mode = (
            getattr(tool_proxy, "triage_mode", "strict")
            if tool_proxy is not None else "strict"
        )

        applied = 0
        for row in rows:
            envelope = EventLog._row_to_envelope(row)
            try:
                if mode == "permissive":
                    await self._handle_triage_timeout_permissive(envelope)
                else:
                    await self._handle_triage_timeout_strict(envelope)
                applied += 1
            except Exception:
                logger.exception(
                    "Dispatcher: timeout fallback failed for event %s",
                    envelope.event_id[:8],
                )
        return applied

    async def _handle_triage_timeout_strict(
        self, envelope: EventEnvelope,
    ) -> None:
        reason = (
            f"triage timed out after "
            f"{config.TRIAGE_TIMEOUT_SECONDS:.0f}s"
        )
        await self._write_escalation_notification(
            envelope, reason, TriageConfidence.LOW,
        )
        await self._event_log.mark_status(
            envelope.event_id,
            EventProcessingStatus.TRIAGE_TIMEOUT,
            metadata_update={
                "triage_decision": "escalate",
                "triage_reason": reason,
                "triage_confidence": TriageConfidence.LOW.value,
                "triage_timeout_at": datetime.now(UTC).isoformat(),
            },
        )
        logger.warning(
            "Dispatcher: triage TIMEOUT strict event %s (%s)",
            envelope.event_id[:8], reason,
        )

    async def _handle_triage_timeout_permissive(
        self, envelope: EventEnvelope,
    ) -> None:
        await self._event_log.mark_status(
            envelope.event_id,
            EventProcessingStatus.RECEIVED,
            metadata_update={
                "triage_fallback": "permissive_timeout",
                "triage_timeout_at": datetime.now(UTC).isoformat(),
            },
        )
        logger.warning(
            "Dispatcher: triage TIMEOUT permissive fallback for event %s; "
            "re-queued for normal routing",
            envelope.event_id[:8],
        )
