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

"""Base class for Agora event source adapters.

All inserts to ``event_log`` must go through ``EventLog.insert()``, not through
source adapters directly — adapters construct ``EventEnvelope`` objects and pass
them to ``EventLog``. This ensures dedup logic and NOTIFY emission are never bypassed.

Source adapters translate source-specific input (IMAP email, Discord gateway event,
webhook POST body, scheduler-generated dict) into ``EventEnvelope`` objects.

Each adapter has one job: normalize, never decide.
- Normalize: extract envelope fields from source-specific conventions.
- Never decide: do not route, classify, or determine what Agora should do with the event.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Literal, TYPE_CHECKING

from agora.core.models import EventEnvelope, EventSourceType

if TYPE_CHECKING:
    from agora.core.event_log import EventLog


class SourceAdapter(ABC):
    """Abstract base class for event source adapters.

    Subclasses implement ``ingest()`` to translate source-specific input
    into an ``EventEnvelope``. The envelope is returned to the caller
    (typically ``EventLog.insert()``), not persisted here.

    Subclasses should also override ``source_type`` (enum identifier for
    the event shape), ``name`` (lookup key used by the dispatcher's
    adapter registry and the ``adapter:<name>`` target prefix), and
    ``mode`` (``"pull"`` for dispatcher-invoked adapters, ``"push"`` for
    adapters that manage their own ingestion loop).

    Example minimal pull-mode implementation::

        class WebhookAdapter(SourceAdapter):
            source_type = EventSourceType.WEBHOOK
            name = "webhook"
            mode = "pull"

            def ingest(self, raw_payload: dict) -> EventEnvelope:
                return EventEnvelope(
                    source_type=self.source_type,
                    source_instance=raw_payload.get("endpoint", "unknown"),
                    payload=raw_payload,
                )
    """

    #: Override in subclasses to identify this adapter's source type.
    source_type: EventSourceType
    #: Override in subclasses — lookup key for the dispatcher's adapter
    #: registry and the ``adapter:<name>`` target prefix on schedule payloads.
    name: str
    #: Override in subclasses. ``"pull"`` means the dispatcher invokes
    #: ``poll()``; ``"push"`` means the adapter manages its own ingestion
    #: via ``start()`` / ``stop()``.
    mode: Literal["push", "pull"]

    @abstractmethod
    def ingest(self, raw_payload: Any) -> EventEnvelope:
        """Translate source-specific input into an EventEnvelope.

        Args:
            raw_payload: Source-specific data. Type depends on the adapter —
                may be a dict, a string, a dataclass, etc.

        Returns:
            A populated EventEnvelope. The ``processing_status`` should be
            left at its default (RECEIVED). The caller is responsible for
            persisting it via EventLog.insert().

        Notes:
            - Do not persist the envelope here.
            - Do not make routing decisions.
            - Set metadata["source_dedup_key"] if the source provides a
              stable identifier for deduplication.
        """
        ...

    # ------------------------------------------------------------------
    # Pull-mode entry point
    # ------------------------------------------------------------------

    async def poll(self, event_log: "EventLog") -> int:
        """Pull-mode entry point called by the dispatcher.

        Invoked when the dispatcher sees ``intended_agent = "adapter:<name>"``
        on a scheduled poll event. Concrete pull-mode adapters fetch new
        content from the source, call ``event_log.insert()`` for each new
        item (after normalizing via ``ingest()``), and return the count of
        items successfully ingested.

        Must be idempotent — the source may deliver duplicates across polls
        and the ``source_dedup_key`` in each envelope's metadata is the
        guard.

        Default implementation raises NotImplementedError so push-mode
        adapters don't accidentally silently no-op when misrouted.
        """
        raise NotImplementedError(
            f"{type(self).__name__} is mode={self.mode!r}; poll() is not implemented"
        )

    # ------------------------------------------------------------------
    # Push-mode lifecycle
    # ------------------------------------------------------------------

    async def start(self) -> None:
        """Push-mode entry point.

        Starts the adapter's own ingestion loop (gateway connection, HTTP
        server, IMAP IDLE, etc.). Pull-mode adapters inherit the default
        no-op — they do nothing at process startup because the dispatcher
        invokes their ``poll()`` per fired schedule.
        """
        return None

    async def stop(self) -> None:
        """Stop whatever ``start()`` started.

        Safe to call even when ``start()`` was never called. Pull-mode
        adapters inherit the default no-op.
        """
        return None

    # ------------------------------------------------------------------
    # Utility
    # ------------------------------------------------------------------

    def make_dedup_key(self, *parts: str) -> str:
        """Utility: build a stable dedup key from parts.

        Joins parts with ':' to create a composite key. Use this to
        avoid inconsistent key construction across the adapter.

        Example:
            self.make_dedup_key("email", "message-id-header-value")
            # -> "email:message-id-header-value"
        """
        return ":".join(str(p) for p in parts)
