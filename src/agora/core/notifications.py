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

"""Notification subsystem — the unified layer for approvals,
escalations, and digests (Section 8).

All operator-facing notifications flow through this module. Callers
construct a ``NotificationRequest``, call ``NotificationManager.create()``,
and the manager writes a ``notification_log`` row + routes the request
through the urgency-appropriate channels. This layer is additive:
existing approval / escalation / no-route paths continue to work
unchanged; Phase 6 Prompts 2–6 refactor them to go through this
manager.

Teams delivery: Section 8.6 mandates a forward-compat hook. Until the
Teams MCP lands, ``teams_notify`` is a log-only stub. The adapter-based
digest delivery path (Phase 6 Prompt 5) branches internally on
``notifications.teams_enabled``, so no dispatcher changes are needed
when Teams MCP is added.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, Field

from agora.core.database import Database
from agora.core.models import (
    BusMessage,
    EventProcessingStatus,
    MessageType,
)
from agora.core.notification_config import NotificationConfig

if TYPE_CHECKING:
    from agora.core.bus import MessageBus
    from agora.core.event_log import EventLog

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------


class NotificationType(StrEnum):
    APPROVAL = "approval"
    ESCALATION = "escalation"
    DIGEST = "digest"


class NotificationUrgency(StrEnum):
    IMMEDIATE = "immediate"
    NORMAL = "normal"
    DIGEST = "digest"


class NotificationResolutionStatus(StrEnum):
    PENDING = "pending"
    ACKNOWLEDGED = "acknowledged"
    RESOLVED = "resolved"
    EXPIRED = "expired"


# ---------------------------------------------------------------------------
# NotificationRequest
# ---------------------------------------------------------------------------


class NotificationRequest(BaseModel):
    """One operator notification — approval, escalation, or digest entry.

    See Section 8.2 for the abstraction's role. Callers construct this
    and hand it to ``NotificationManager.create()``; the manager writes
    the row and fans out through urgency-appropriate channels.
    """

    notification_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    type: NotificationType
    urgency: NotificationUrgency
    source: str = ""                # bus_message_id or event_id
    message: str = ""
    available_actions: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    model_config = ConfigDict(use_enum_values=True)


# ---------------------------------------------------------------------------
# NotificationManager
# ---------------------------------------------------------------------------


class NotificationManager:
    """Data-access + channel-routing layer for notifications.

    ``create()`` writes a ``notification_log`` row and dispatches
    through urgency-appropriate channels. Resolution APIs
    (``route_to_agent`` / ``handle_personally`` / ``drop`` for
    escalations; ``approve`` / ``reject`` / ``edit`` for approvals)
    land in later prompts; this prompt ships ``create()`` + the read
    paths + the Teams stub only.
    """

    def __init__(
        self,
        db: Database,
        *,
        config: NotificationConfig | None = None,
        on_new_notification: Callable[[NotificationRequest], None] | None = None,
        bus: "MessageBus | None" = None,
        event_log: "EventLog | None" = None,
    ) -> None:
        self._db = db
        self._config = config or NotificationConfig()
        self._on_new_notification = on_new_notification
        # Phase 6 Prompt 3: resolve_route_to_agent needs to publish a
        # bus message; resolve_* transitions need to mark the backing
        # event. Both are optional so unit tests can exercise the
        # status-transition path without wiring the full stack.
        self._bus = bus
        self._event_log = event_log

    # ------------------------------------------------------------------
    # Write path
    # ------------------------------------------------------------------

    async def create(
        self, req: NotificationRequest,
    ) -> NotificationRequest:
        """Persist the request + dispatch through urgency channels.

        Channels (Phase 6 Prompt 1 behaviour):
          - immediate → write notification_log, call teams_notify (stub),
            invoke on_new_notification callback.
          - normal → same as immediate (Teams-after-4h is Prompt 6's
            job); the callback is what surfaces it in the GUI.
          - digest → write notification_log only; the digest generator
            (Prompt 5) reads these rows on its schedule.

        Callback exceptions never prevent the row from persisting —
        the DB write is the source of truth, channels are best-effort.
        """
        urgency = (
            req.urgency
            if isinstance(req.urgency, NotificationUrgency)
            else NotificationUrgency(req.urgency)
        )

        await self._db.execute(
            """
            INSERT INTO notification_log (
                notification_id, type, urgency, created_at,
                source, message, available_actions, delivery_attempts,
                resolution_status, resolved_at, resolved_by,
                resolution_action, metadata
            ) VALUES (
                $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13
            )
            """,
            req.notification_id,
            str(req.type),
            str(req.urgency),
            req.created_at,
            req.source,
            req.message,
            json.dumps(list(req.available_actions)),
            json.dumps([]),
            NotificationResolutionStatus.PENDING.value,
            None,
            "",
            "",
            json.dumps(dict(req.metadata)),
        )

        if urgency in (
            NotificationUrgency.IMMEDIATE, NotificationUrgency.NORMAL,
        ):
            # Teams stub fires for immediate AND normal; per Section 8.2
            # normal only tips into Teams after N hours via the
            # expiration-adjacent scan (Prompt 6-ish), but for now
            # emit the log line so operators see both paths light up.
            if urgency is NotificationUrgency.IMMEDIATE:
                try:
                    self.teams_notify(
                        user=self._config.teams_user,
                        message=req.message,
                        structured_actions=[
                            {"label": a} for a in req.available_actions
                        ],
                    )
                except Exception:
                    logger.exception(
                        "NotificationManager: teams_notify stub raised "
                        "(should be impossible)"
                    )

            # on_new_notification callback wakes the GUI approval /
            # escalation panels via the Orchestrator's fan-out.
            if self._on_new_notification is not None:
                try:
                    self._on_new_notification(req)
                except Exception:
                    logger.exception(
                        "NotificationManager: on_new_notification "
                        "callback raised for notification %s",
                        req.notification_id[:8],
                    )

        logger.info(
            "Notification created: %s type=%s urgency=%s source=%s",
            req.notification_id[:8], str(req.type), str(req.urgency),
            (req.source or "-")[:16],
        )
        return req

    # ------------------------------------------------------------------
    # Read paths
    # ------------------------------------------------------------------

    async def get(
        self, notification_id: str,
    ) -> NotificationRequest | None:
        row = await self._db.fetchrow(
            "SELECT * FROM notification_log WHERE notification_id = $1",
            notification_id,
        )
        return self._row_to_request(row) if row else None

    async def list_pending(
        self,
        *,
        type: NotificationType | None = None,
        limit: int = 100,
    ) -> list[NotificationRequest]:
        """Rows with resolution_status='pending', DESC by created_at."""
        if type is not None:
            rows = await self._db.fetch(
                """
                SELECT * FROM notification_log
                WHERE resolution_status = 'pending' AND type = $1
                ORDER BY created_at DESC
                LIMIT $2
                """,
                str(type), limit,
            )
        else:
            rows = await self._db.fetch(
                """
                SELECT * FROM notification_log
                WHERE resolution_status = 'pending'
                ORDER BY created_at DESC
                LIMIT $1
                """,
                limit,
            )
        return [self._row_to_request(r) for r in rows]

    async def list_by_source(
        self, source: str,
    ) -> list[NotificationRequest]:
        """All notifications keyed on a given event_id or bus_message_id.

        Useful for the Triage Review panel's escalation lookup.
        """
        rows = await self._db.fetch(
            """
            SELECT * FROM notification_log
            WHERE source = $1
            ORDER BY created_at DESC
            """,
            source,
        )
        return [self._row_to_request(r) for r in rows]

    async def count_unresolved(
        self, type: NotificationType | None = None,
    ) -> int:
        """Count pending + acknowledged rows, optionally filtered by type.

        Phase 6 Prompt 4's dashboard count bubble calls this.
        """
        if type is not None:
            val = await self._db.fetchval(
                """
                SELECT COUNT(*) FROM notification_log
                WHERE resolution_status IN ('pending', 'acknowledged')
                  AND type = $1
                """,
                str(type),
            )
        else:
            val = await self._db.fetchval(
                """
                SELECT COUNT(*) FROM notification_log
                WHERE resolution_status IN ('pending', 'acknowledged')
                """
            )
        return int(val or 0)

    # ------------------------------------------------------------------
    # Delivery-attempt bookkeeping
    # ------------------------------------------------------------------

    async def scan_expirations(
        self,
        *,
        now: datetime | None = None,
    ) -> dict[str, int]:
        """Transition stale pending notifications to 'expired' (Section 8.7).

        Policies:
          - approvals: cutoff = now - config.approval_expiration_hours
            (default 48h). For each expiring approval, first reject the
            backing bus message with reason='approval_timeout'; then
            mark the notification expired. A bus-rejection failure does
            not block the notification transition — the notification
            expiring is the load-bearing fact and bus reject_message
            already returns None silently for non-pending messages.
          - escalations: cutoff = now - config.escalation_expiration_hours
            (default 168h). Just transition the notification row; the
            design does not define an "event expired via escalation"
            status for the backing event so we leave it alone.
          - digest: never individually expire — the digest generator
            acknowledges them in batches (Phase 6 Prompt 5).

        Both 'pending' and 'acknowledged' rows are candidates so an
        acknowledged-but-ancient row still eventually drops out of the
        active notification surface.

        Returns counts for operator telemetry (logged at INFO when
        non-zero; the dispatcher just discards the return value).
        """
        cutoff_now = now or datetime.now(UTC)
        approval_cutoff = cutoff_now - timedelta(
            hours=self._config.approval_expiration_hours,
        )
        escalation_cutoff = cutoff_now - timedelta(
            hours=self._config.escalation_expiration_hours,
        )

        rows = await self._db.fetch(
            """
            SELECT * FROM notification_log
             WHERE resolution_status IN ('pending', 'acknowledged')
               AND type IN ('approval', 'escalation')
               AND (
                    (type = 'approval'   AND created_at < $1)
                 OR (type = 'escalation' AND created_at < $2)
               )
            """,
            approval_cutoff, escalation_cutoff,
        )

        approvals_expired = 0
        escalations_expired = 0
        for row in rows:
            notif = self._row_to_request(row)
            notif_type = (
                notif.type.value
                if hasattr(notif.type, "value")
                else str(notif.type)
            )
            if notif_type == NotificationType.APPROVAL.value:
                await self._expire_approval(notif, cutoff_now)
                approvals_expired += 1
            elif notif_type == NotificationType.ESCALATION.value:
                await self._expire_escalation(notif, cutoff_now)
                escalations_expired += 1

        if approvals_expired or escalations_expired:
            logger.info(
                "NotificationManager: expired %d approval(s), "
                "%d escalation(s)",
                approvals_expired, escalations_expired,
            )
        return {
            "approvals_expired": approvals_expired,
            "escalations_expired": escalations_expired,
        }

    async def _expire_approval(
        self, notif: NotificationRequest, now: datetime,
    ) -> None:
        """Reject the backing bus message, then expire the notification.

        ``bus.reject_message`` returns ``None`` silently for non-pending
        targets, so stale-reject on an already-approved message is not
        an error. Real exceptions (DB failure, etc.) are logged but do
        NOT block the notification expiration — an expired row that
        couldn't cascade to the bus is still a correct operator signal.
        """
        if self._bus is not None and notif.source:
            try:
                await self._bus.reject_message(
                    notif.source, reason="approval_timeout",
                )
            except Exception:
                logger.exception(
                    "scan_expirations: bus.reject_message failed for "
                    "bus message %s; continuing with notification "
                    "expiration",
                    notif.source[:8],
                )
        await self._write_expiration(
            notif.notification_id, "approval_timeout", now,
        )

    async def _expire_escalation(
        self, notif: NotificationRequest, now: datetime,
    ) -> None:
        await self._write_expiration(
            notif.notification_id, "escalation_timeout", now,
        )

    async def _write_expiration(
        self,
        notification_id: str,
        action: str,
        now: datetime,
    ) -> None:
        await self._db.execute(
            """
            UPDATE notification_log
               SET resolution_status = $1,
                   resolution_action = $2,
                   resolved_by = $3,
                   resolved_at = $4
             WHERE notification_id = $5
            """,
            NotificationResolutionStatus.EXPIRED.value,
            action,
            "system:expired",
            now,
            notification_id,
        )

    async def acknowledge(
        self,
        notification_ids: list[str],
    ) -> int:
        """Bulk transition rows to ``resolution_status='acknowledged'``.

        Used by the digest generator (Phase 6 Prompt 5) to mark the
        batch included in a sent digest. Rows that are already
        resolved or expired are skipped — the UPDATE's WHERE clause
        only matches pending rows, so idempotent re-calls are safe.

        Returns the count of rows actually transitioned.
        """
        if not notification_ids:
            return 0
        result = await self._db.execute(
            """
            UPDATE notification_log
               SET resolution_status = $1
             WHERE notification_id = ANY($2::text[])
               AND resolution_status = $3
            """,
            NotificationResolutionStatus.ACKNOWLEDGED.value,
            list(notification_ids),
            NotificationResolutionStatus.PENDING.value,
        )
        # asyncpg returns a status string like "UPDATE 3".
        if isinstance(result, str):
            parts = result.split()
            if len(parts) >= 2 and parts[-1].isdigit():
                return int(parts[-1])
        return 0

    async def mark_delivery_attempt(
        self,
        notification_id: str,
        channel: str,
        status: str,
    ) -> None:
        """Append a delivery_attempts entry (JSON array).

        Entry shape: ``{"channel": ..., "attempted_at": ISO, "status": ...}``
        per Section 8.7. No-op when the notification id is unknown.
        """
        row = await self._db.fetchrow(
            "SELECT delivery_attempts FROM notification_log "
            "WHERE notification_id = $1",
            notification_id,
        )
        if row is None:
            logger.warning(
                "NotificationManager: mark_delivery_attempt on unknown id %s",
                notification_id[:8],
            )
            return

        raw = row["delivery_attempts"]
        try:
            attempts = json.loads(raw) if isinstance(raw, str) else list(raw or [])
        except json.JSONDecodeError:
            attempts = []
        if not isinstance(attempts, list):
            attempts = []

        attempts.append({
            "channel": channel,
            "attempted_at": datetime.now(UTC).isoformat(),
            "status": status,
        })
        await self._db.execute(
            "UPDATE notification_log SET delivery_attempts = $1 "
            "WHERE notification_id = $2",
            json.dumps(attempts), notification_id,
        )

    # ------------------------------------------------------------------
    # Operator-resolution API (Section 8.4)
    # ------------------------------------------------------------------

    async def resolve_route_to_agent(
        self,
        notification_id: str,
        agent_id: str,
        *,
        resolved_by: str = "operator",
        suggest_triage_rule: bool = False,
    ) -> NotificationRequest | None:
        """Route an escalated event to the operator-chosen agent.

        Publishes a bus message to ``agent_id`` with the original
        event's id as correlation, transitions the backing event to
        ``dispatched``, and marks the notification resolved. When
        ``suggest_triage_rule`` is True AND the event carries triage
        metadata, records a row in ``triage_rule_suggestions`` for
        Phase 6 Prompt 4's Suggested Rules tab — it is a *suggestion*,
        not an auto-created rule.

        Returns the updated notification, or None when the id is
        unknown / already resolved / not an escalation / the bus is
        unwired (missing ``bus`` kwarg in the constructor).
        """
        notif = await self._guard_resolvable(
            notification_id, NotificationType.ESCALATION,
        )
        if notif is None:
            return None

        if self._bus is None:
            logger.error(
                "NotificationManager.resolve_route_to_agent: no bus "
                "wired; cannot publish route for notification %s",
                notification_id[:8],
            )
            return None

        event_id = notif.source
        envelope = None
        if self._event_log is not None and event_id:
            try:
                envelope = await self._event_log.get_by_id(event_id)
            except Exception:
                logger.exception(
                    "resolve_route_to_agent: event_log.get_by_id(%s) failed",
                    event_id[:8] if event_id else "-",
                )

        source_type = (notif.metadata or {}).get("source_type", "unknown")
        source_instance = (
            (notif.metadata or {}).get("source_instance") or ""
        )
        if envelope is not None:
            source_type = str(envelope.source_type)
            source_instance = envelope.source_instance or source_instance

        out_msg = BusMessage(
            message_type=MessageType.NOTIFICATION,
            source_agent=f"event:{source_type}",
            target_agent=agent_id,
            subject=(
                f"Escalation routed: {source_type}:{source_instance}"
                if source_instance else f"Escalation routed: {source_type}"
            ),
            content=notif.message,
            correlation_id=event_id,
            metadata={
                "event_id": event_id,
                "routing_reason": "escalation_route_to_agent",
                "escalation_notification_id": notif.notification_id,
            },
        )
        try:
            await self._bus.publish(out_msg)
        except Exception:
            logger.exception(
                "resolve_route_to_agent: bus.publish failed for "
                "notification %s",
                notification_id[:8],
            )
            return None

        if self._event_log is not None and event_id:
            try:
                await self._event_log.mark_status(
                    event_id,
                    EventProcessingStatus.DISPATCHED,
                    metadata_update={
                        "routed_to": agent_id,
                        "resolution_source": "escalation",
                        "bus_message_id": out_msg.message_id,
                    },
                )
            except Exception:
                logger.exception(
                    "resolve_route_to_agent: event_log.mark_status "
                    "failed for event %s",
                    event_id[:8] if event_id else "-",
                )

        updated = await self._mark_resolved(
            notification_id,
            action="route_to_agent",
            resolved_by=resolved_by,
        )
        if updated is not None and suggest_triage_rule:
            await self._maybe_suggest_triage_rule(updated, agent_id)
        return updated

    async def resolve_handle_personally(
        self,
        notification_id: str,
        note: str,
        *,
        resolved_by: str = "operator",
    ) -> NotificationRequest | None:
        """Operator handled the escalation outside the agent system.

        Marks the backing event ignored with
        ``ignored_reason="operator_resolved"`` and ``operator_note=note``
        so the audit trail records the handoff, then resolves the
        notification.
        """
        notif = await self._guard_resolvable(
            notification_id, NotificationType.ESCALATION,
        )
        if notif is None:
            return None

        event_id = notif.source
        if self._event_log is not None and event_id:
            try:
                await self._event_log.mark_status(
                    event_id,
                    EventProcessingStatus.IGNORED,
                    metadata_update={
                        "ignored_reason": "operator_resolved",
                        "operator_note": note,
                    },
                )
            except Exception:
                logger.exception(
                    "resolve_handle_personally: event_log.mark_status "
                    "failed for event %s",
                    event_id[:8] if event_id else "-",
                )

        return await self._mark_resolved(
            notification_id,
            action="handle_personally",
            resolved_by=resolved_by,
        )

    async def resolve_drop(
        self,
        notification_id: str,
        reason: str,
        *,
        resolved_by: str = "operator",
    ) -> NotificationRequest | None:
        """Operator explicitly dropped the escalation.

        Marks the backing event ignored with
        ``ignored_reason="operator_dropped"`` and ``operator_reason=reason``
        so tuning data survives, then resolves the notification.
        """
        notif = await self._guard_resolvable(
            notification_id, NotificationType.ESCALATION,
        )
        if notif is None:
            return None

        event_id = notif.source
        if self._event_log is not None and event_id:
            try:
                await self._event_log.mark_status(
                    event_id,
                    EventProcessingStatus.IGNORED,
                    metadata_update={
                        "ignored_reason": "operator_dropped",
                        "operator_reason": reason,
                    },
                )
            except Exception:
                logger.exception(
                    "resolve_drop: event_log.mark_status failed for "
                    "event %s",
                    event_id[:8] if event_id else "-",
                )

        return await self._mark_resolved(
            notification_id,
            action="drop",
            resolved_by=resolved_by,
        )

    # ------------------------------------------------------------------
    # Resolver helpers
    # ------------------------------------------------------------------

    async def _guard_resolvable(
        self,
        notification_id: str,
        expected_type: NotificationType,
    ) -> NotificationRequest | None:
        """Return the notification only if it's resolvable.

        None when: unknown id, wrong type, or not pending. Logs a
        warning for non-fatal mismatches so operator-side tooling can
        diagnose "why didn't my resolve call take effect?" without
        reading every log level.
        """
        row = await self._db.fetchrow(
            "SELECT * FROM notification_log WHERE notification_id = $1",
            notification_id,
        )
        if row is None:
            logger.warning(
                "NotificationManager: resolve called on unknown id %s",
                notification_id[:8],
            )
            return None
        if row["type"] != expected_type.value:
            logger.warning(
                "NotificationManager: resolve called on %s but "
                "notification %s is type=%s",
                expected_type.value, notification_id[:8], row["type"],
            )
            return None
        if row["resolution_status"] != (
            NotificationResolutionStatus.PENDING.value
        ):
            logger.warning(
                "NotificationManager: notification %s already %s; "
                "resolve is a no-op",
                notification_id[:8], row["resolution_status"],
            )
            return None
        return self._row_to_request(row)

    async def _mark_resolved(
        self,
        notification_id: str,
        *,
        action: str,
        resolved_by: str,
    ) -> NotificationRequest | None:
        """Transition the row to resolved. Returns the updated model."""
        now = datetime.now(UTC)
        await self._db.execute(
            """
            UPDATE notification_log
               SET resolution_status = $1,
                   resolution_action = $2,
                   resolved_by = $3,
                   resolved_at = $4
             WHERE notification_id = $5
            """,
            NotificationResolutionStatus.RESOLVED.value,
            action,
            resolved_by,
            now,
            notification_id,
        )
        return await self.get(notification_id)

    async def _maybe_suggest_triage_rule(
        self,
        notification: NotificationRequest,
        agent_id: str,
    ) -> None:
        """Record a triage_rule_suggestions row when the source event
        carries triage metadata. Silent no-op for non-triage sources
        (e.g. no-route digest escalations). Never raises.

        Suggestion only — the Phase 5 triage loop NEVER auto-creates
        rules from operator resolutions; Phase 6 Prompt 4's Suggested
        Rules tab surfaces these for human curation.
        """
        event_id = notification.source
        if not event_id or self._event_log is None:
            return
        try:
            envelope = await self._event_log.get_by_id(event_id)
        except Exception:
            logger.exception(
                "_maybe_suggest_triage_rule: get_by_id(%s) failed",
                event_id[:8],
            )
            return
        if envelope is None:
            return

        meta = envelope.metadata or {}
        triage_rule_id = meta.get("triage_rule_id")
        triage_decision = meta.get("triage_decision")
        triage_reason = meta.get("triage_reason")
        triage_confidence = meta.get("triage_confidence")
        triage_touched = any(k.startswith("triage_") for k in meta)
        if not (triage_rule_id or triage_touched):
            return

        suggestion_id = str(uuid.uuid4())
        try:
            await self._db.execute(
                """
                INSERT INTO triage_rule_suggestions (
                    suggestion_id, event_id, source_type, source_instance,
                    thread_key, routed_to_agent_id,
                    original_triage_decision, original_reasoning,
                    original_confidence, operator_resolution
                ) VALUES (
                    $1, $2, $3, $4, $5, $6, $7, $8, $9, $10
                )
                """,
                suggestion_id,
                event_id,
                str(envelope.source_type),
                envelope.source_instance,
                envelope.thread_key,
                agent_id,
                str(triage_decision or ""),
                str(triage_reason or ""),
                str(triage_confidence or ""),
                "route_to_agent",
            )
        except Exception:
            logger.exception(
                "_maybe_suggest_triage_rule: insert failed for "
                "notification %s",
                notification.notification_id[:8],
            )

    # ------------------------------------------------------------------
    # Teams-ready stub (Section 8.6)
    # ------------------------------------------------------------------

    def teams_notify(
        self,
        user: str,
        message: str,
        structured_actions: list[dict] | None = None,
    ) -> None:
        """Section 8.6 forward-compat stub.

        Logs-only until the Teams MCP lands. Signature matches the
        Section 8.6 spec verbatim so the Teams MCP can replace the
        body without touching callers. Never raises.
        """
        try:
            actions_count = (
                len(structured_actions) if structured_actions else 0
            )
            if self._config.teams_enabled:
                logger.info(
                    "[teams stub] would notify user=%r message=%r "
                    "actions=%d",
                    user, message[:120], actions_count,
                )
            else:
                logger.debug(
                    "[teams stub] teams_enabled=false; suppressing "
                    "notification for user=%r message=%r actions=%d",
                    user, message[:120], actions_count,
                )
        except Exception:
            # Defensive: a logging misconfig must never bubble up.
            pass

    # ------------------------------------------------------------------
    # Row conversion
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_request(row) -> NotificationRequest:
        actions = row["available_actions"]
        if isinstance(actions, str):
            try:
                actions = json.loads(actions or "[]")
            except json.JSONDecodeError:
                actions = []
        if not isinstance(actions, list):
            actions = []

        metadata = row["metadata"]
        if isinstance(metadata, str):
            try:
                metadata = json.loads(metadata or "{}")
            except json.JSONDecodeError:
                metadata = {}
        if not isinstance(metadata, dict):
            metadata = {}

        return NotificationRequest(
            notification_id=row["notification_id"],
            type=row["type"],
            urgency=row["urgency"],
            source=row["source"] or "",
            message=row["message"] or "",
            available_actions=actions,
            metadata=metadata,
            created_at=row["created_at"],
        )
