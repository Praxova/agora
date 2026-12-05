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

"""Digest adapter (Phase 6, Prompt 5).

An output-only pull-mode adapter. The scheduler fires a ``schedule``-
source event with ``intended_agent='adapter:digest'`` at the cadence
set by ``notifications.yaml:digest_schedule`` (default ``30 7 * * *``).
The dispatcher's Section-4.2 infrastructure carve-out invokes
``DigestAdapter.poll()`` instead of producing a bus message. No LLM,
no routing decisions, no bus traffic — the digest adapter reads the
notification subsystem, formats the Section 8.5 digest body, sends
one email via ``microsoft-mcp``, and bulk-acknowledges the rows it
included.

MCP tool (verified against microsoft-mcp @ 2026-04-20):

    send_email(
        account_id: str,
        to: str | list[str],
        subject: str,
        body: str,
        cc: str | list[str] | None = None,
        attachments: str | list[str] | None = None,
    ) -> dict[str, str]   # {"status": "sent"} on success

No ``bcc`` argument exists; ``to`` accepts a single string or a list.
We pass a single-string ``to`` (the operator's ``teams_user`` email)
and omit ``cc`` / ``attachments``.

Teams delivery is deliberately deferred: when the Teams MCP lands,
the preferred-channel branch below is where ``config.teams_enabled``
flips from email to Teams DM. This prompt ships email only.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from agora.agents.email_adapter import LastSeenStore
from agora.core.database import Database
from agora.core.event_adapter import SourceAdapter
from agora.core.event_log import EventLog
from agora.core.models import EventEnvelope, EventSourceType
from agora.core.notification_config import NotificationConfig
from agora.core.notifications import (
    NotificationManager,
    NotificationRequest,
    NotificationType,
    NotificationUrgency,
)

logger = logging.getLogger(__name__)


McpToolCaller = Callable[[str, dict[str, Any]], Awaitable[str]]

_DIGEST_BATCH_CAP = 1000
_ADAPTER_NAME = "digest"
_LAST_SENT_KEY = "last-sent-at"


class DigestAdapter(SourceAdapter):
    """Scheduled digest generator — reads notification_log, emails a
    summary, bulk-acknowledges the rows it sent."""

    source_type = EventSourceType.SCHEDULE
    name = "digest"
    mode = "pull"

    def __init__(
        self,
        *,
        db: Database,
        notifications: NotificationManager,
        notification_config: NotificationConfig,
        mcp_tool_caller: McpToolCaller,
        account_id: str,
        last_sent_store: LastSeenStore,
    ) -> None:
        self._db = db
        self._notifications = notifications
        self._config = notification_config
        self._mcp = mcp_tool_caller
        self._account_id = account_id
        self._last_sent_store = last_sent_store

    # ------------------------------------------------------------------
    # SourceAdapter contract
    # ------------------------------------------------------------------

    def ingest(self, raw_payload: Any) -> EventEnvelope:
        """DigestAdapter is output-only. The dispatcher invokes poll()
        via the ``adapter:digest`` carve-out; nothing else should be
        trying to translate source payloads through this class."""
        raise NotImplementedError(
            "DigestAdapter is output-only; ingest() is not supported"
        )

    async def poll(self, event_log: EventLog) -> int:
        """Send a digest email covering everything new since last_sent.

        Returns the count of notifications included in the digest.
        Returns 0 when there is nothing new or when the send failed —
        in the failure case, ``last_sent`` is deliberately NOT advanced
        and rows stay pending so the next fire retries the same batch.
        """
        # TODO Phase 6+: when the Teams MCP lands, flip to Teams DM
        # delivery here if self._config.teams_enabled is True. Until
        # then, the email path ships regardless — Teams-enabled
        # installs still get the digest, just via email.
        last_sent_raw = await self._last_sent_store.get(_LAST_SENT_KEY)
        last_sent = _parse_iso(last_sent_raw)

        rows = await self._fetch_digest_rows(last_sent)
        if not rows:
            return 0

        notif_ids = [r.notification_id for r in rows]
        activity = await self._collect_activity_summary(last_sent)
        body = self._format_body(rows, activity, last_sent)
        subject = self._format_subject()
        recipient = self._config.teams_user or ""

        if not recipient:
            logger.warning(
                "DigestAdapter: notification_config.teams_user is empty; "
                "skipping delivery for %d notification(s)",
                len(rows),
            )
            return 0

        sent = await self._send_email(recipient, subject, body)
        if not sent:
            # Leave last_sent + notifications alone. Next fire retries.
            return 0

        await self._last_sent_store.set(
            _LAST_SENT_KEY, datetime.now(UTC).isoformat(),
        )
        try:
            await self._notifications.acknowledge(notif_ids)
        except Exception:
            logger.exception(
                "DigestAdapter: acknowledge() failed for %d notification(s); "
                "digest was delivered but rows stay pending — the next "
                "fire will resend them",
                len(notif_ids),
            )

        logger.info(
            "DigestAdapter: delivered digest with %d notification(s)",
            len(rows),
        )
        return len(rows)

    # ------------------------------------------------------------------
    # Read paths
    # ------------------------------------------------------------------

    async def _fetch_digest_rows(
        self, last_sent: datetime | None,
    ) -> list[NotificationRequest]:
        """Pull digest-urgency rows created since last_sent, capped.

        Uses ``NotificationManager.list_pending`` as the source of
        truth — the Phase 6 Prompt 1 loader already handles the JSON
        parsing and enum coercion, so we don't replicate that here.
        """
        rows = await self._notifications.list_pending(
            type=None, limit=_DIGEST_BATCH_CAP,
        )
        out: list[NotificationRequest] = []
        for r in rows:
            if _as_str(r.urgency) != NotificationUrgency.DIGEST.value:
                continue
            if last_sent is not None and r.created_at <= last_sent:
                continue
            out.append(r)
        return out

    async def _collect_activity_summary(
        self, last_sent: datetime | None,
    ) -> dict[str, Any]:
        """Aggregate counts for the digest's activity header.

        All single aggregation queries — no per-row scans. Counts are
        from the bookkeeping tables (agent_executions, bus_messages,
        event_log, usage_log) Phase 3–5 already populate.
        """
        since = last_sent or (datetime.now(UTC) - timedelta(days=1))

        wake_ups = await self._db.fetchval(
            """
            SELECT COUNT(*) FROM agent_executions
             WHERE started_at >= $1
               AND status IN ('completed', 'completed_with_handoff')
            """,
            since,
        )
        approvals = await self._db.fetchval(
            """
            SELECT COUNT(*) FROM bus_messages
             WHERE created_at >= $1
               AND status = 'read'
            """,
            since,
        )
        events = await self._db.fetchval(
            """
            SELECT COUNT(*) FROM event_log
             WHERE received_at >= $1
               AND processing_status = 'dispatched'
            """,
            since,
        )
        cost = await self._db.fetchval(
            """
            SELECT COALESCE(SUM(cost_usd), 0) FROM usage_log
             WHERE timestamp >= $1
            """,
            since,
        )
        return {
            "wake_ups": int(wake_ups or 0),
            "approvals": int(approvals or 0),
            "events": int(events or 0),
            "cost_usd": float(cost or 0.0),
            "since": since,
        }

    # ------------------------------------------------------------------
    # Formatting (Section 8.5 structure)
    # ------------------------------------------------------------------

    def _format_subject(self) -> str:
        date_str = datetime.now(UTC).strftime("%Y-%m-%d")
        return f"Agora digest — {date_str}"

    def _format_body(
        self,
        rows: list[NotificationRequest],
        activity: dict[str, Any],
        last_sent: datetime | None,
    ) -> str:
        """Plain-text body with Section 8.5's three sections.

        Plain-text because ``microsoft-mcp``'s ``send_email`` sets
        ``contentType=Text``. The operator reads this in a mail
        client; the structure comes from the section headings, not
        from rich formatting.
        """
        lines: list[str] = []
        since = activity["since"]
        lines.append(
            f"Agora digest covering {since.isoformat()} → "
            f"{datetime.now(UTC).isoformat()}"
        )
        lines.append("")

        lines.append("Activity summary")
        lines.append("-----------------")
        lines.append(
            f"  {activity['wake_ups']} agent wake-up(s)"
        )
        lines.append(
            f"  {activity['approvals']} delivered bus message(s)"
        )
        lines.append(
            f"  {activity['events']} dispatched event(s)"
        )
        lines.append(
            f"  ${activity['cost_usd']:.2f} total LLM cost"
        )
        lines.append("")

        attention, silent = self._partition_needs_attention(rows)
        lines.append("Needs attention")
        lines.append("----------------")
        if attention:
            for r in attention:
                lines.append(f"  • {self._format_row(r)}")
        else:
            lines.append("  (none)")
        lines.append("")

        lines.append("Silent successes")
        lines.append("-----------------")
        if silent:
            for r in silent:
                lines.append(f"  • {self._format_row(r)}")
        else:
            lines.append("  (none)")
        lines.append("")

        return "\n".join(lines)

    @staticmethod
    def _partition_needs_attention(
        rows: list[NotificationRequest],
    ) -> tuple[list[NotificationRequest], list[NotificationRequest]]:
        """Split digest rows into 'needs attention' vs 'silent successes'.

        No-route events, triage drops the operator might reconsider, and
        cost-ceiling-exceeded events go into 'needs attention'. Anything
        else (plain-vanilla digest entries — per-agent completed-action
        summaries) go to 'silent successes'.
        """
        attention: list[NotificationRequest] = []
        silent: list[NotificationRequest] = []
        for r in rows:
            meta = r.metadata or {}
            flagged = any([
                meta.get("no_route_reason"),
                meta.get("ignored_reason") == "triage_dropped",
                meta.get("ignored_reason") == "daily_cost_exceeded",
            ])
            if flagged:
                attention.append(r)
            else:
                silent.append(r)
        return attention, silent

    @staticmethod
    def _format_row(r: NotificationRequest) -> str:
        meta = r.metadata or {}
        source_type = meta.get("source_type") or ""
        source_instance = meta.get("source_instance") or ""
        if source_type and source_instance:
            src = f"{source_type}:{source_instance}"
        elif source_type:
            src = source_type
        else:
            src = (r.source or "")[:16]
        created = r.created_at.strftime("%H:%M")
        return f"{created} · {src} · {r.message}"

    # ------------------------------------------------------------------
    # MCP send
    # ------------------------------------------------------------------

    async def _send_email(
        self, recipient: str, subject: str, body: str,
    ) -> bool:
        """Call microsoft-mcp send_email. Returns True on success."""
        try:
            raw = await self._mcp(
                "send_email",
                {
                    "account_id": self._account_id,
                    "to": recipient,
                    "subject": subject,
                    "body": body,
                },
            )
        except Exception:
            logger.exception(
                "DigestAdapter: send_email MCP call raised; "
                "leaving cursor unadvanced",
            )
            return False

        parsed: Any = raw
        if isinstance(raw, str):
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                logger.warning(
                    "DigestAdapter: send_email returned non-JSON "
                    "payload; treating as failure",
                )
                return False

        if isinstance(parsed, dict) and "error" in parsed:
            logger.warning(
                "DigestAdapter: send_email returned error: %s",
                parsed.get("error"),
            )
            return False

        if isinstance(parsed, dict):
            status = parsed.get("status")
            if status and status != "sent":
                logger.warning(
                    "DigestAdapter: send_email status=%r; treating as failure",
                    status,
                )
                return False

        return True


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _as_str(value: Any) -> str:
    return value.value if hasattr(value, "value") else str(value)
