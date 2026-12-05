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

"""Data-access layer for the Phase 5 Triage Review UI.

Reads triage-touched events out of ``event_log`` + writes operator
annotations back into ``event_log.metadata``. The SQL path is kept
deliberately simple — the panel is a tuning surface that operators
visit occasionally, not a live dashboard, so filtering happens in
Python after a modest bounded fetch rather than via jsonb index
operators that would require a schema migration.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Literal

from agora.core.database import Database
from agora.core.models import EventProcessingStatus, EventSourceType

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# TriageReviewRow
# ---------------------------------------------------------------------------


@dataclass
class TriageReviewRow:
    event_id: str
    received_at: datetime
    source_type: str
    source_instance: str
    decision: str              # forward / forward_with_context / drop /
                               # escalate / timeout / "" (no decision yet)
    reason: str
    confidence: str            # high / medium / low / ""
    target_agent: str
    processing_status: str
    ignored_reason: str
    operator_annotation: str
    context: str = ""


@dataclass
class TriageRuleSuggestion:
    """A Phase 6 triage-rule suggestion written by the operator-
    resolution API.

    Purely informational — the suggestion surfaces in the Phase 6
    Prompt 4 "Suggested Rules" tab for operator review. NO rule is
    auto-created; the operator curates by editing
    ``config/triage_rules/*.yaml`` explicitly.
    """
    suggestion_id: str
    event_id: str
    source_type: str
    source_instance: str
    thread_key: str
    routed_to_agent_id: str
    original_triage_decision: str
    original_reasoning: str
    original_confidence: str
    operator_resolution: str
    created_at: datetime


# Events we consider "triage-touched" regardless of metadata content.
_TRIAGE_RELEVANT_STATUSES: tuple[str, ...] = (
    EventProcessingStatus.DISPATCHED_TO_TRIAGE.value,
    EventProcessingStatus.TRIAGE_TIMEOUT.value,
)


# Maximum number of rows pulled from the DB before Python-side filtering.
# Operators typically review a few dozen decisions at a time; this cap
# keeps the query cost bounded even on long-running deployments.
_FETCH_CAP = 1000


# ---------------------------------------------------------------------------
# TriageReviewManager
# ---------------------------------------------------------------------------


class TriageReviewManager:
    """CRUD-ish helper for the Triage Review panel."""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def list_recent(
        self,
        *,
        limit: int = 100,
        source_type: EventSourceType | str | None = None,
        decision: str | None = None,
        since: datetime | None = None,
    ) -> list[TriageReviewRow]:
        """Return the most recent triage-touched events, DESC by
        ``received_at``.

        Filter semantics:
          - source_type: exact match against event_log.source_type.
          - decision: one of forward / forward_with_context / drop /
            escalate / timeout. Matched against the triage_decision in
            metadata (with special case: ``timeout`` matches any event
            whose processing_status is TRIAGE_TIMEOUT, regardless of
            what the metadata says).
          - since: ``received_at >= since``.
          - limit: applied AFTER filtering in Python so the caller
            gets exactly what they asked for.
        """
        # A row is "triage-touched" if ANY of:
        #   - its processing_status is dispatched_to_triage or triage_timeout, OR
        #   - it's ignored with ignored_reason="triage_dropped", OR
        #   - its metadata already carries a triage_decision tag (covers
        #     forward/forward_with_context outcomes where the event has
        #     already moved on to 'dispatched').
        #
        # We can't cheaply test metadata at the SQL layer (it's TEXT,
        # not JSONB), so we broaden the SQL to "anything possibly
        # triage-touched" and narrow in Python. The fetch is capped at
        # _FETCH_CAP to keep the scan bounded.
        #
        # The SQL set:
        #   WHERE processing_status IN (...triage statuses...)
        #      OR processing_status = 'ignored'
        #      OR processing_status = 'dispatched'
        # — this catches escalate (status stays dispatched_to_triage),
        # drop (ignored with triage_dropped reason — filtered in Python),
        # forward (status moved to dispatched — filtered in Python),
        # timeout (status=triage_timeout).
        params: list = []
        where_clauses: list[str] = [
            "(processing_status IN ('dispatched_to_triage', 'triage_timeout', "
            "'ignored', 'dispatched'))"
        ]

        if source_type is not None:
            params.append(str(source_type))
            where_clauses.append(f"source_type = ${len(params)}")

        if since is not None:
            params.append(since)
            where_clauses.append(f"received_at >= ${len(params)}")

        params.append(_FETCH_CAP)
        sql = (
            "SELECT event_id, source_type, source_instance, received_at, "
            "processing_status, metadata "
            "FROM event_log "
            f"WHERE {' AND '.join(where_clauses)} "
            "ORDER BY received_at DESC "
            f"LIMIT ${len(params)}"
        )

        rows = await self._db.fetch(sql, *params)

        out: list[TriageReviewRow] = []
        for row in rows:
            meta = self._parse_metadata(row["metadata"])
            triage_decision = meta.get("triage_decision", "") or ""
            ignored_reason = meta.get("ignored_reason", "") or ""

            # Derive the display "decision" value:
            #   - processing_status=triage_timeout → "timeout"
            #   - else metadata.triage_decision if present
            #   - else "" (not triage-touched)
            status = row["processing_status"]
            if status == EventProcessingStatus.TRIAGE_TIMEOUT.value:
                display_decision = "timeout"
            elif triage_decision:
                display_decision = triage_decision
            else:
                # Not triage-touched at all. Skip.
                # (This catches plain 'dispatched' and 'ignored' rows
                # that the outer SQL swept in but that have no triage
                # metadata at all.)
                continue

            # Drop-ignored rows must also carry triage_dropped as the
            # ignored_reason — operator drops from Phase 6 will use
            # different reasons and should not be mistaken for triage
            # drops.
            if (
                status == EventProcessingStatus.IGNORED.value
                and display_decision == "drop"
                and ignored_reason != "triage_dropped"
            ):
                continue

            if decision is not None and display_decision != decision:
                continue

            out.append(TriageReviewRow(
                event_id=row["event_id"],
                received_at=row["received_at"],
                source_type=row["source_type"],
                source_instance=row["source_instance"] or "",
                decision=display_decision,
                reason=str(meta.get("triage_reason") or ""),
                confidence=str(meta.get("triage_confidence") or ""),
                target_agent=str(meta.get("triage_target_agent") or ""),
                processing_status=status,
                ignored_reason=ignored_reason,
                operator_annotation=str(
                    meta.get("operator_annotation") or "",
                ),
                context=str(meta.get("triage_context") or ""),
            ))

            if len(out) >= limit:
                break

        return out

    async def annotate(
        self,
        event_id: str,
        annotation: Literal["should_have_forwarded", "should_have_dropped"],
    ) -> bool:
        """Merge the operator annotation into event_log.metadata.

        Overwriting an existing annotation is allowed — operators
        change their minds as classification prompts get tuned. Returns
        True when the row exists (including the overwrite case),
        False when the event_id is unknown.
        """
        if annotation not in (
            "should_have_forwarded", "should_have_dropped",
        ):
            raise ValueError(f"Unknown annotation: {annotation!r}")

        row = await self._db.fetchrow(
            "SELECT metadata FROM event_log WHERE event_id = $1", event_id,
        )
        if row is None:
            return False

        meta = self._parse_metadata(row["metadata"])
        meta["operator_annotation"] = annotation
        meta["operator_annotation_at"] = datetime.now(UTC).isoformat()

        await self._db.execute(
            "UPDATE event_log SET metadata = $1 WHERE event_id = $2",
            json.dumps(meta), event_id,
        )
        return True

    async def list_rule_suggestions(
        self,
        *,
        limit: int = 100,
    ) -> list[TriageRuleSuggestion]:
        """Return rows from ``triage_rule_suggestions`` DESC by
        ``created_at``.

        The suggestions tab surfaces these for pattern-recognition
        only; the operator curates rules explicitly via YAML. See
        Phase 6 sign-off: auto-rule-creation was explicitly rejected.
        """
        rows = await self._db.fetch(
            """
            SELECT suggestion_id, event_id, source_type, source_instance,
                   thread_key, routed_to_agent_id,
                   original_triage_decision, original_reasoning,
                   original_confidence, operator_resolution, created_at
              FROM triage_rule_suggestions
             ORDER BY created_at DESC
             LIMIT $1
            """,
            limit,
        )
        return [
            TriageRuleSuggestion(
                suggestion_id=row["suggestion_id"],
                event_id=row["event_id"],
                source_type=row["source_type"],
                source_instance=row["source_instance"] or "",
                thread_key=row["thread_key"] or "",
                routed_to_agent_id=row["routed_to_agent_id"],
                original_triage_decision=(
                    row["original_triage_decision"] or ""
                ),
                original_reasoning=row["original_reasoning"] or "",
                original_confidence=row["original_confidence"] or "",
                operator_resolution=row["operator_resolution"] or "",
                created_at=row["created_at"],
            )
            for row in rows
        ]

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_metadata(raw) -> dict:
        if raw is None:
            return {}
        if isinstance(raw, dict):
            return raw
        try:
            return json.loads(raw or "{}") or {}
        except json.JSONDecodeError:
            logger.warning("Triage review: malformed metadata JSON; ignoring")
            return {}
