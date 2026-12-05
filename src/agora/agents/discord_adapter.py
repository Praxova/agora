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

"""Discord source adapter (push mode).

Self-triggering: the adapter runs its own background polling loop against
the existing Discord bridge MCP's ``discord_get_messages`` tool. The
dispatcher plays no role in its ingestion lifecycle — events this
adapter writes to ``event_log`` flow through the dispatcher's normal
routing path afterwards, but ``poll()`` is never invoked by the
dispatcher for a push-mode adapter.

start() seeds ``_seen_ids`` with the latest snowflakes so existing
history is not re-ingested on startup. _loop() then polls on
``poll_interval_seconds`` and inserts new messages via
``EventLog.insert()``. Transient MCP errors are logged and the loop
continues (Section 11.5 connection-recovery acceptance criterion).

MCP tool (real schema, verified against the discord_bridge server
@ 2026-04-20):
    discord_get_messages({thread_id: int, limit: int = 20,
                          after_message_id: int | None = None})
        → JSON string of the form
          {"thread_id": <int>, "count": <int>, "messages": [
              {"message_id": <int>, "author": <str>, "author_id": <int>,
               "content": <str>, "timestamp": <iso>, "is_bot": <bool>},
              ...
          ]}

The Discord bridge models the monitored object as a Discord thread,
so ``source_instance`` on this adapter is the Discord thread ID (as a
string, cast to int when passed to the MCP tool).
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime
from typing import Any, Awaitable, Callable

from agora.core.event_adapter import SourceAdapter
from agora.core.event_log import EventLog
from agora.core.models import EventEnvelope, EventPriority, EventSourceType

logger = logging.getLogger(__name__)


McpToolCaller = Callable[[str, dict[str, Any]], Awaitable[str]]


class DiscordAdapter(SourceAdapter):
    """Push-mode Discord adapter backed by the discord_bridge MCP."""

    source_type = EventSourceType.DISCORD
    name = "discord"
    mode = "push"

    def __init__(
        self,
        source_instance: str,
        event_log: EventLog,
        mcp_tool_caller: McpToolCaller,
        *,
        poll_interval_seconds: float = 5.0,
        max_messages_per_poll: int = 50,
    ) -> None:
        """Args:
            source_instance: The Discord thread ID as a string (cast to
                int when passed to the MCP tool).
            event_log: Event log for inserting normalised messages.
            mcp_tool_caller: Async callable invoking MCP tools.
            poll_interval_seconds: Interval between _loop() ticks.
            max_messages_per_poll: Per-tick read cap (max 100, bridge limit).
        """
        self.source_instance = source_instance
        self._event_log = event_log
        self._mcp_tool_caller = mcp_tool_caller
        self.poll_interval_seconds = poll_interval_seconds
        self.max_messages_per_poll = max_messages_per_poll

        self._seen_ids: set[str] = set()
        self._task: asyncio.Task | None = None
        self._running = False

    # ------------------------------------------------------------------
    # Push-mode lifecycle
    # ------------------------------------------------------------------

    async def start(self) -> None:
        """Start the background polling loop.

        Does an initial fetch to seed ``_seen_ids`` so existing history
        is not re-ingested. The seeding fetch's messages are NOT inserted
        as events. Idempotent — calling ``start()`` twice is a no-op.
        """
        if self._running:
            return

        await self._seed_seen_ids()

        self._running = True
        self._task = asyncio.ensure_future(self._loop())
        logger.info(
            "DiscordAdapter: started (thread=%s, poll=%ss, seeded=%d)",
            self.source_instance,
            self.poll_interval_seconds,
            len(self._seen_ids),
        )

    async def stop(self) -> None:
        """Cancel the loop and await teardown. Safe when not started."""
        self._running = False
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
            logger.info(
                "DiscordAdapter: stopped (thread=%s)", self.source_instance,
            )

    async def _loop(self) -> None:
        while self._running:
            try:
                await asyncio.sleep(self.poll_interval_seconds)
            except asyncio.CancelledError:
                break
            if not self._running:
                break
            try:
                await self._poll_once()
            except asyncio.CancelledError:
                break
            except Exception:
                logger.warning(
                    "DiscordAdapter: poll tick failed for thread %s; "
                    "continuing",
                    self.source_instance,
                    exc_info=True,
                )

    # ------------------------------------------------------------------
    # poll() — not applicable in push mode
    # ------------------------------------------------------------------

    async def poll(self, event_log: EventLog) -> int:  # type: ignore[override]
        raise NotImplementedError(
            "DiscordAdapter is push-mode; the dispatcher does not call poll()."
        )

    # ------------------------------------------------------------------
    # Internal polling + seeding
    # ------------------------------------------------------------------

    async def _fetch_messages(self) -> list[dict]:
        """Call discord_get_messages and return the unwrapped messages list.

        Returns ``[]`` on transport errors (logged), non-JSON responses,
        bridge-side error payloads, or unexpected shapes.
        """
        try:
            thread_id_int = int(self.source_instance)
        except (TypeError, ValueError):
            logger.error(
                "DiscordAdapter: source_instance %r is not an integer "
                "thread ID", self.source_instance,
            )
            return []

        raw = await self._mcp_tool_caller(
            "discord_get_messages",
            {
                "thread_id": thread_id_int,
                "limit": self.max_messages_per_poll,
            },
        )

        parsed: Any = raw
        if isinstance(raw, str):
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                logger.warning(
                    "DiscordAdapter: discord_get_messages returned "
                    "non-JSON for %s", self.source_instance,
                )
                return []

        if isinstance(parsed, dict) and "error" in parsed:
            logger.warning(
                "DiscordAdapter: discord_get_messages returned error "
                "for %s: %s",
                self.source_instance, parsed.get("error"),
            )
            return []

        # Expected wrapped shape: {"thread_id": ..., "count": ..., "messages": [...]}
        if isinstance(parsed, dict) and "messages" in parsed:
            messages = parsed["messages"]
        elif isinstance(parsed, list):
            # Safety net: if a future bridge version returns a bare list.
            messages = parsed
        else:
            logger.warning(
                "DiscordAdapter: discord_get_messages returned unexpected "
                "shape for %s: %r",
                self.source_instance, type(parsed).__name__,
            )
            return []

        if not isinstance(messages, list):
            return []
        return messages

    async def _seed_seen_ids(self) -> None:
        """Initial fetch — populate ``_seen_ids`` without inserting events."""
        try:
            messages = await self._fetch_messages()
        except Exception:
            logger.warning(
                "DiscordAdapter: seeding fetch failed for %s; "
                "starting with empty _seen_ids",
                self.source_instance,
                exc_info=True,
            )
            return
        for message in messages:
            if isinstance(message, dict) and message.get("message_id") is not None:
                self._seen_ids.add(str(message["message_id"]))

    async def _poll_once(self) -> int:
        messages = await self._fetch_messages()
        if not messages:
            return 0

        inserted = 0
        for message in messages:
            if not isinstance(message, dict):
                continue
            msg_id_raw = message.get("message_id")
            if msg_id_raw is None:
                continue
            msg_id = str(msg_id_raw)

            if msg_id in self._seen_ids:
                continue

            try:
                envelope = self.ingest(message)
            except Exception:
                logger.exception(
                    "DiscordAdapter: ingest() failed for message %s", msg_id,
                )
                continue

            try:
                result = await self._event_log.insert(envelope)
            except Exception:
                logger.exception(
                    "DiscordAdapter: EventLog.insert() failed for %s", msg_id,
                )
                continue

            # Even a dedup miss on the EventLog side means "already
            # persisted somewhere" — record it locally so we don't keep
            # retrying this snowflake every tick.
            self._seen_ids.add(msg_id)
            if result is not None:
                inserted += 1

        if inserted:
            logger.info(
                "DiscordAdapter: ingested %d new message(s) for %s",
                inserted, self.source_instance,
            )
        return inserted

    # ------------------------------------------------------------------
    # ingest()
    # ------------------------------------------------------------------

    def ingest(self, raw_payload: dict) -> EventEnvelope:
        """Produce an ``EventEnvelope`` from a bridge message dict.

        Bridge shape: ``{message_id (int), author (str), author_id (int),
        content, timestamp (ISO), is_bot}``.
        """
        msg_id_raw = raw_payload.get("message_id")
        msg_id = str(msg_id_raw) if msg_id_raw is not None else ""

        origin_at = self._parse_origin_at(raw_payload)
        author = raw_payload.get("author")
        author_str = author if isinstance(author, str) else ""

        return EventEnvelope(
            source_type=self.source_type,
            source_instance=self.source_instance,
            origin_at=origin_at,
            # The bridge only exposes a single Discord thread, so the
            # thread_id is the source_instance itself.
            thread_key=self.source_instance,
            priority=EventPriority.NORMAL,
            payload=dict(raw_payload),
            metadata={
                "source_dedup_key": msg_id,
                "author": author_str,
                "is_bot": bool(raw_payload.get("is_bot", False)),
            },
        )

    @staticmethod
    def _parse_origin_at(raw_payload: dict) -> datetime | None:
        value = raw_payload.get("timestamp")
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
