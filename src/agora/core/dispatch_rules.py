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

"""Data-access layer for the dispatch_rules table, plus the pure
route_event() function that decides which agent receives an event.

route_event() implements the four-step priority order from Section 5.3:
    1. envelope.intended_agent, if present AND the agent exists
    2. An active rule matching (source_type, source_instance)
    3. An active rule matching (source_type, NULL)  — type-wide default
    4. No route: return None with reason "no_route".

Rules at the same step are tie-broken by priority ASC, then created_at ASC.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from agora.core.database import Database
from agora.core.models import DispatchRule, EventEnvelope, EventSourceType
from agora.core.registry import AgentRegistry

logger = logging.getLogger(__name__)


class DispatchRuleManager:
    """CRUD for the dispatch_rules table plus the exact/type-wide find_match lookup."""

    def __init__(self, db: Database) -> None:
        self._db = db

    # ------------------------------------------------------------------
    # Create / read
    # ------------------------------------------------------------------

    async def create(
        self,
        source_type: EventSourceType,
        agent_id: str,
        *,
        source_instance: str | None = None,
        priority: int = 100,
        active: bool = True,
        notes: str = "",
    ) -> DispatchRule:
        """Create a new dispatch rule."""
        now = datetime.now(UTC)
        rule = DispatchRule(
            source_type=source_type,
            source_instance=source_instance,
            agent_id=agent_id,
            priority=priority,
            active=active,
            notes=notes,
            created_at=now,
            updated_at=now,
        )
        await self._db.execute(
            """
            INSERT INTO dispatch_rules (
                rule_id, source_type, source_instance, agent_id,
                priority, active, notes, created_at, updated_at
            ) VALUES (
                $1, $2, $3, $4, $5, $6, $7, $8, $9
            )
            """,
            rule.rule_id,
            str(rule.source_type),
            rule.source_instance,
            rule.agent_id,
            rule.priority,
            rule.active,
            rule.notes,
            rule.created_at,
            rule.updated_at,
        )
        logger.info(
            "Created dispatch_rule %s (%s:%s → %s, priority=%d)",
            rule.rule_id[:8],
            rule.source_type,
            rule.source_instance if rule.source_instance else "*",
            rule.agent_id,
            rule.priority,
        )
        return rule

    async def get(self, rule_id: str) -> DispatchRule | None:
        row = await self._db.fetchrow(
            "SELECT * FROM dispatch_rules WHERE rule_id = $1", rule_id,
        )
        return self._row_to_rule(row) if row else None

    async def list_all(self, active_only: bool = False) -> list[DispatchRule]:
        """Return rules ordered by source_type ASC, priority ASC, created_at ASC."""
        if active_only:
            rows = await self._db.fetch(
                """
                SELECT * FROM dispatch_rules
                WHERE active = TRUE
                ORDER BY source_type ASC, priority ASC, created_at ASC
                """
            )
        else:
            rows = await self._db.fetch(
                """
                SELECT * FROM dispatch_rules
                ORDER BY source_type ASC, priority ASC, created_at ASC
                """
            )
        return [self._row_to_rule(r) for r in rows]

    # ------------------------------------------------------------------
    # Update / delete
    # ------------------------------------------------------------------

    async def update(
        self,
        rule_id: str,
        *,
        source_type: EventSourceType | None = None,
        source_instance: str | None = None,
        agent_id: str | None = None,
        priority: int | None = None,
        active: bool | None = None,
        notes: str | None = None,
    ) -> DispatchRule | None:
        """Update selected fields. Bumps updated_at.

        NOTE: Python ``None`` cannot be distinguished from "unchanged" with
        this signature — in particular, ``source_instance=None`` leaves the
        column as-is. Per Section 5.3, direct SQL is the expected path for
        clearing source_instance to NULL in early operation.
        """
        current = await self.get(rule_id)
        if current is None:
            return None

        now = datetime.now(UTC)
        new_source_type = (
            str(source_type) if source_type is not None else str(current.source_type)
        )
        new_source_instance = (
            source_instance if source_instance is not None else current.source_instance
        )
        new_agent_id = agent_id if agent_id is not None else current.agent_id
        new_priority = priority if priority is not None else current.priority
        new_active = active if active is not None else current.active
        new_notes = notes if notes is not None else current.notes

        await self._db.execute(
            """
            UPDATE dispatch_rules
            SET source_type = $1,
                source_instance = $2,
                agent_id = $3,
                priority = $4,
                active = $5,
                notes = $6,
                updated_at = $7
            WHERE rule_id = $8
            """,
            new_source_type,
            new_source_instance,
            new_agent_id,
            new_priority,
            new_active,
            new_notes,
            now,
            rule_id,
        )
        return await self.get(rule_id)

    async def delete(self, rule_id: str) -> bool:
        status = await self._db.execute(
            "DELETE FROM dispatch_rules WHERE rule_id = $1", rule_id,
        )
        return status.endswith(" 1")

    # ------------------------------------------------------------------
    # find_match
    # ------------------------------------------------------------------

    async def find_match(
        self,
        source_type: EventSourceType,
        source_instance: str,
    ) -> DispatchRule | None:
        """Highest-priority active rule for (source_type, source_instance).

        Resolution precedence:
          1. Exact-match rules (source_type, source_instance) — ordered by
             priority ASC, then created_at ASC.
          2. Type-wide rules (source_type, NULL) — same ordering.
          3. None.

        Only ``active = TRUE`` rules participate.
        """
        st = str(source_type)
        exact = await self._db.fetchrow(
            """
            SELECT * FROM dispatch_rules
            WHERE active = TRUE
              AND source_type = $1
              AND source_instance = $2
            ORDER BY priority ASC, created_at ASC
            LIMIT 1
            """,
            st, source_instance,
        )
        if exact:
            return self._row_to_rule(exact)

        typewide = await self._db.fetchrow(
            """
            SELECT * FROM dispatch_rules
            WHERE active = TRUE
              AND source_type = $1
              AND source_instance IS NULL
            ORDER BY priority ASC, created_at ASC
            LIMIT 1
            """,
            st,
        )
        return self._row_to_rule(typewide) if typewide else None

    # ------------------------------------------------------------------
    # Row conversion
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_rule(row) -> DispatchRule:
        return DispatchRule(
            rule_id=row["rule_id"],
            source_type=row["source_type"],
            source_instance=row["source_instance"],
            agent_id=row["agent_id"],
            priority=row["priority"],
            active=row["active"],
            notes=row["notes"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )


# ---------------------------------------------------------------------------
# Pure routing function
# ---------------------------------------------------------------------------


def route_event(
    envelope: EventEnvelope,
    registry: AgentRegistry,
    matched_rule: DispatchRule | None,
) -> tuple[str | None, str]:
    """Resolve the target agent for an event envelope (Section 5.3).

    Priority order:
      1. envelope.intended_agent, if non-empty AND registry.get(...) returns
         a known AgentConfig → (agent_id, "intended_agent").
      2. matched_rule, if provided → (matched_rule.agent_id, f"rule:{rule_id}").
      3. None + "no_route".

    An intended_agent that names an unknown agent does NOT abort routing;
    the dispatcher falls through to the rule-based path per Section 5.3
    ("The dispatcher trusts this unless the named agent doesn't exist or
    is disabled"). In that fallthrough case the returned reason is
    whatever the fallthrough produces — "rule:<id>" or "no_route".

    The ``"intended_agent_missing"`` and ``"agent_disabled"`` reason codes
    are reserved for forward compatibility (e.g. once AgentConfig grows a
    disabled flag) but are not returned today.

    This function is pure. It does not touch the database. The caller is
    responsible for invoking DispatchRuleManager.find_match() and passing
    the result in as ``matched_rule``.
    """
    hinted = envelope.intended_agent
    if hinted:
        agent = registry.get(hinted)
        if agent is not None:
            return hinted, "intended_agent"
        # else: fall through to rule lookup per Section 5.3.

    if matched_rule is not None:
        return matched_rule.agent_id, f"rule:{matched_rule.rule_id}"

    return None, "no_route"
