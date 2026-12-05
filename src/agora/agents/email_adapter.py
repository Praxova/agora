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

"""Email source adapter (pull mode).

Invoked by the dispatcher when a scheduler-generated poll event arrives
with ``intended_agent='adapter:email'``. The adapter calls the existing
microsoft-mcp integration via an injected ``mcp_tool_caller`` to list
recent messages from a configured mailbox, normalises each message into
an ``EventEnvelope``, and inserts it via ``EventLog.insert()`` so the
normal dispatcher routing path takes over from there.

MCP tool (real schema, verified against microsoft-mcp @ 2026-04-20):
    list_emails(account_id, folder="inbox", limit=10, include_body=True)
        → list[dict]

The microsoft-mcp tool has no server-side "since" filter, so the
adapter fetches the latest ``max_messages_per_poll`` rows (newest-first
by ``receivedDateTime``) and filters client-side against a per-mailbox
``receivedDateTime`` cursor stored in ``adapter_state``. The Graph
message ``id`` is the stable dedup key; ``conversationId`` is the
thread key.

The adapter does not decide what to do with an email. It normalises and
inserts. Routing, triage, approval, and the actual agent response all
happen downstream.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import Any, Awaitable, Callable

from agora.core.database import Database
from agora.core.event_adapter import SourceAdapter
from agora.core.event_log import EventLog
from agora.core.models import EventEnvelope, EventPriority, EventSourceType

logger = logging.getLogger(__name__)


McpToolCaller = Callable[[str, dict[str, Any]], Awaitable[str]]


# ---------------------------------------------------------------------------
# LastSeenStore — persists per-adapter/instance cursor state
# ---------------------------------------------------------------------------


class LastSeenStore:
    """PostgreSQL-backed cursor state for pull-mode adapters.

    Each (adapter_name, instance_key) pair stores one opaque string —
    typically the newest ``receivedDateTime`` the adapter has seen.
    ``set()`` upserts; ``get()`` returns ``None`` for missing rows.
    """

    def __init__(self, db: Database, adapter_name: str) -> None:
        self._db = db
        self._adapter_name = adapter_name

    async def get(self, instance_key: str) -> str | None:
        row = await self._db.fetchrow(
            """
            SELECT state_value FROM adapter_state
            WHERE adapter_name = $1 AND instance_key = $2
            """,
            self._adapter_name, instance_key,
        )
        return row["state_value"] if row else None

    async def set(self, instance_key: str, value: str) -> None:
        await self._db.execute(
            """
            INSERT INTO adapter_state
                (adapter_name, instance_key, state_value, updated_at)
            VALUES ($1, $2, $3, NOW())
            ON CONFLICT (adapter_name, instance_key) DO UPDATE SET
                state_value = EXCLUDED.state_value,
                updated_at = NOW()
            """,
            self._adapter_name, instance_key, value,
        )


# ---------------------------------------------------------------------------
# Field helpers
# ---------------------------------------------------------------------------


def _parse_iso(value: Any) -> datetime | None:
    """Parse an ISO-8601 timestamp (with or without trailing ``Z``)."""
    if not value:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
    return None


def _sender_address(raw: dict) -> str:
    """Pull the sender email address out of a Graph message dict.

    Graph's shape is ``from: {emailAddress: {name, address}}``. Returns
    an empty string when the field is absent.
    """
    sender = raw.get("from")
    if isinstance(sender, dict):
        addr_obj = sender.get("emailAddress")
        if isinstance(addr_obj, dict):
            return str(addr_obj.get("address") or "")
    return ""


# ---------------------------------------------------------------------------
# EmailAdapter
# ---------------------------------------------------------------------------


class EmailAdapter(SourceAdapter):
    """Pull-mode email adapter backed by the microsoft-mcp integration."""

    source_type = EventSourceType.EMAIL
    name = "email"
    mode = "pull"

    def __init__(
        self,
        source_instance: str,
        account_id: str,
        mcp_tool_caller: McpToolCaller,
        last_seen_store: LastSeenStore,
        *,
        max_messages_per_poll: int = 20,
        folder: str = "inbox",
    ) -> None:
        """Construct an EmailAdapter.

        Args:
            source_instance: The mailbox address (e.g. ``ceo@praxova.ai``).
                Used as the EventEnvelope source_instance.
            account_id: The MSAL ``account_id`` the microsoft-mcp
                ``list_emails`` tool needs to identify the mailbox. The
                mailbox address is human-facing; ``account_id`` is opaque.
                Retrieve it once via the microsoft-mcp ``list_accounts``
                tool and pin it in the adapter config.
            mcp_tool_caller: Async callable invoking MCP tools by name.
            last_seen_store: Per-adapter cursor store.
            max_messages_per_poll: Cap per poll cycle (max 100, Graph
                limit).
            folder: Which Graph mail folder to read from. Default
                ``inbox``.
        """
        self.source_instance = source_instance
        self.account_id = account_id
        self._mcp_tool_caller = mcp_tool_caller
        self._last_seen_store = last_seen_store
        self.max_messages_per_poll = max_messages_per_poll
        self.folder = folder

    # ------------------------------------------------------------------
    # poll() — dispatcher entry point
    # ------------------------------------------------------------------

    async def poll(self, event_log: EventLog) -> int:
        """Fetch new messages from the mailbox and persist them as events.

        Returns the count of events actually inserted (dedup collisions
        and MCP errors don't count). MCP errors, non-JSON responses, and
        unexpected shapes all short-circuit to ``return 0`` without
        raising — one poll's worth of failure should never take the
        dispatcher down.
        """
        last_seen = await self._last_seen_store.get(self.source_instance)
        last_seen_dt = _parse_iso(last_seen)

        try:
            raw = await self._mcp_tool_caller(
                "list_emails",
                {
                    "account_id": self.account_id,
                    "folder": self.folder,
                    "limit": self.max_messages_per_poll,
                    "include_body": True,
                },
            )
        except Exception:
            logger.exception(
                "EmailAdapter: list_emails MCP call failed for %s",
                self.source_instance,
            )
            return 0

        messages = self._parse_list_emails_response(raw)
        if not messages:
            return 0

        # Enforce the per-poll cap defensively even if the MCP tool
        # returned more than we asked for.
        messages = messages[: self.max_messages_per_poll]

        inserted = 0
        newest_dt: datetime | None = last_seen_dt

        for message in messages:
            if not isinstance(message, dict):
                continue
            received_dt = _parse_iso(message.get("receivedDateTime"))

            # Client-side "since" filter: skip anything at or before the
            # cursor. Messages with no receivedDateTime still go through
            # — EventLog's dedup will catch replays by message id.
            if (
                last_seen_dt is not None
                and received_dt is not None
                and received_dt <= last_seen_dt
            ):
                continue

            try:
                envelope = self.ingest(message)
            except Exception:
                logger.exception(
                    "EmailAdapter: ingest() failed for a message in %s",
                    self.source_instance,
                )
                continue

            try:
                result = await event_log.insert(envelope)
            except Exception:
                logger.exception(
                    "EmailAdapter: EventLog.insert() failed for %s",
                    envelope.metadata.get("source_dedup_key", "?"),
                )
                continue

            if result is not None:
                inserted += 1

            if received_dt is not None and (
                newest_dt is None or received_dt > newest_dt
            ):
                newest_dt = received_dt

        if newest_dt is not None and newest_dt != last_seen_dt:
            await self._last_seen_store.set(
                self.source_instance, newest_dt.isoformat(),
            )

        logger.info(
            "EmailAdapter: poll ingested %d event(s) for %s "
            "(saw %d message(s))",
            inserted, self.source_instance, len(messages),
        )
        return inserted

    # ------------------------------------------------------------------
    # ingest() — per-message normalization
    # ------------------------------------------------------------------

    def ingest(self, raw_payload: dict) -> EventEnvelope:
        """Produce an ``EventEnvelope`` from a Graph message dict."""
        graph_id = raw_payload.get("id") or ""
        conversation_id = raw_payload.get("conversationId")
        origin_at = _parse_iso(raw_payload.get("receivedDateTime"))

        return EventEnvelope(
            source_type=self.source_type,
            source_instance=self.source_instance,
            origin_at=origin_at,
            thread_key=str(conversation_id) if conversation_id else None,
            priority=EventPriority.NORMAL,
            payload=dict(raw_payload),
            metadata={
                "source_dedup_key": (
                    self.make_dedup_key("email", graph_id)
                    if graph_id
                    else self.make_dedup_key("email", "no-id")
                ),
                "from_address": _sender_address(raw_payload),
                "subject": raw_payload.get("subject") or "",
            },
        )

    # ------------------------------------------------------------------
    # Response shape parsing
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_list_emails_response(raw: Any) -> list[dict]:
        """Normalize the microsoft-mcp ``list_emails`` response.

        Accepts either a JSON string (the on-wire shape) or a pre-parsed
        list (when an in-process caller passes the raw return). Returns
        ``[]`` for errors, non-list shapes, and unparseable strings.
        """
        parsed: Any = raw
        if isinstance(raw, str):
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                logger.warning(
                    "EmailAdapter: list_emails returned non-JSON"
                )
                return []

        if isinstance(parsed, dict) and "error" in parsed:
            logger.warning(
                "EmailAdapter: list_emails returned error: %s",
                parsed.get("error"),
            )
            return []

        if not isinstance(parsed, list):
            logger.warning(
                "EmailAdapter: list_emails returned unexpected shape: %r",
                type(parsed).__name__,
            )
            return []

        return parsed
