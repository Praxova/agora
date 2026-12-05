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

"""Data-access layer for the triage_rules table plus find_match() for
the dispatcher's triage routing path (Phase 5).

Resolution precedence in find_match():
  1. Active rule with exact (source_type, source_instance) match —
     tie-broken by created_at ASC.
  2. Active rule with source_type match and source_instance IS NULL —
     same tie-breaker.
  3. None.

Also provides TriageRuleLoader for reading YAML files under
config/triage_rules/ and upserting them by natural key. The loader
converges the DB toward the YAML set but never deletes rules it
didn't create — operators who add rules via direct SQL or a future
CLI keep them after a YAML-driven reload.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from pathlib import Path

import yaml

from agora.core.database import Database
from agora.core.models import EventSourceType, TriageRule

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# TriageRuleManager
# ---------------------------------------------------------------------------


class TriageRuleManager:
    """CRUD for the triage_rules table + find_match + upsert-by-natural-key."""

    def __init__(self, db: Database) -> None:
        self._db = db

    # ------------------------------------------------------------------
    # Create / read
    # ------------------------------------------------------------------

    async def create(
        self,
        source_type: EventSourceType,
        target_agent: str,
        *,
        source_instance: str | None = None,
        classification_prompt: str = "",
        forward_threshold: str = "moderate",
        active: bool = True,
        notes: str = "",
    ) -> TriageRule:
        now = datetime.now(UTC)
        rule = TriageRule(
            source_type=source_type,
            source_instance=source_instance,
            target_agent=target_agent,
            classification_prompt=classification_prompt,
            forward_threshold=forward_threshold,
            active=active,
            created_at=now,
            updated_at=now,
            notes=notes,
        )
        await self._db.execute(
            """
            INSERT INTO triage_rules (
                rule_id, source_type, source_instance, target_agent,
                classification_prompt, forward_threshold, active,
                created_at, updated_at, notes
            ) VALUES (
                $1, $2, $3, $4, $5, $6, $7, $8, $9, $10
            )
            """,
            rule.rule_id,
            str(rule.source_type),
            rule.source_instance,
            rule.target_agent,
            rule.classification_prompt,
            rule.forward_threshold,
            rule.active,
            rule.created_at,
            rule.updated_at,
            rule.notes,
        )
        logger.info(
            "Created triage_rule %s (%s:%s → %s)",
            rule.rule_id[:8],
            rule.source_type,
            rule.source_instance if rule.source_instance else "*",
            rule.target_agent,
        )
        return rule

    async def get(self, rule_id: str) -> TriageRule | None:
        row = await self._db.fetchrow(
            "SELECT * FROM triage_rules WHERE rule_id = $1", rule_id,
        )
        return self._row_to_rule(row) if row else None

    async def list_all(self, active_only: bool = False) -> list[TriageRule]:
        """Return rules ordered by source_type ASC, created_at ASC."""
        if active_only:
            rows = await self._db.fetch(
                """
                SELECT * FROM triage_rules
                WHERE active = TRUE
                ORDER BY source_type ASC, created_at ASC
                """
            )
        else:
            rows = await self._db.fetch(
                """
                SELECT * FROM triage_rules
                ORDER BY source_type ASC, created_at ASC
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
        target_agent: str | None = None,
        classification_prompt: str | None = None,
        forward_threshold: str | None = None,
        active: bool | None = None,
        notes: str | None = None,
    ) -> TriageRule | None:
        """Update selected fields. Bumps updated_at.

        NOTE: Python ``None`` cannot be distinguished from "unchanged" with
        this signature — in particular, ``source_instance=None`` leaves the
        column as-is. Use ``upsert_by_natural_key`` or direct SQL when an
        explicit NULL is needed.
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
        new_target_agent = (
            target_agent if target_agent is not None else current.target_agent
        )
        new_classification_prompt = (
            classification_prompt
            if classification_prompt is not None
            else current.classification_prompt
        )
        new_forward_threshold = (
            forward_threshold
            if forward_threshold is not None
            else current.forward_threshold
        )
        new_active = active if active is not None else current.active
        new_notes = notes if notes is not None else current.notes

        await self._db.execute(
            """
            UPDATE triage_rules
            SET source_type = $1,
                source_instance = $2,
                target_agent = $3,
                classification_prompt = $4,
                forward_threshold = $5,
                active = $6,
                notes = $7,
                updated_at = $8
            WHERE rule_id = $9
            """,
            new_source_type,
            new_source_instance,
            new_target_agent,
            new_classification_prompt,
            new_forward_threshold,
            new_active,
            new_notes,
            now,
            rule_id,
        )
        return await self.get(rule_id)

    async def delete(self, rule_id: str) -> bool:
        status = await self._db.execute(
            "DELETE FROM triage_rules WHERE rule_id = $1", rule_id,
        )
        return status.endswith(" 1")

    # ------------------------------------------------------------------
    # find_match
    # ------------------------------------------------------------------

    async def find_match(
        self,
        source_type: EventSourceType,
        source_instance: str,
    ) -> TriageRule | None:
        """Highest-priority active rule for (source_type, source_instance).

        Resolution precedence:
          1. Exact-match rules (source_type, source_instance) — tie-broken
             by created_at ASC.
          2. Type-wide rules (source_type, NULL) — same tie-breaker.
          3. None.

        Only ``active = TRUE`` rules participate.
        """
        st = str(source_type)
        exact = await self._db.fetchrow(
            """
            SELECT * FROM triage_rules
            WHERE active = TRUE
              AND source_type = $1
              AND source_instance = $2
            ORDER BY created_at ASC
            LIMIT 1
            """,
            st, source_instance,
        )
        if exact:
            return self._row_to_rule(exact)

        typewide = await self._db.fetchrow(
            """
            SELECT * FROM triage_rules
            WHERE active = TRUE
              AND source_type = $1
              AND source_instance IS NULL
            ORDER BY created_at ASC
            LIMIT 1
            """,
            st,
        )
        return self._row_to_rule(typewide) if typewide else None

    # ------------------------------------------------------------------
    # Upsert by natural key
    # ------------------------------------------------------------------

    async def upsert_by_natural_key(
        self,
        source_type: EventSourceType,
        source_instance: str | None,
        *,
        target_agent: str,
        classification_prompt: str = "",
        forward_threshold: str = "moderate",
        active: bool = True,
        notes: str = "",
    ) -> TriageRule:
        """Idempotent upsert keyed by (source_type, source_instance).

        NULL source_instance is a distinct key from any non-NULL value
        under the same source_type. If a row with this key exists, every
        field except rule_id and created_at is updated; otherwise a new
        row is inserted.
        """
        st = str(source_type)
        if source_instance is None:
            row = await self._db.fetchrow(
                """
                SELECT * FROM triage_rules
                WHERE source_type = $1 AND source_instance IS NULL
                LIMIT 1
                """,
                st,
            )
        else:
            row = await self._db.fetchrow(
                """
                SELECT * FROM triage_rules
                WHERE source_type = $1 AND source_instance = $2
                LIMIT 1
                """,
                st, source_instance,
            )

        if row is None:
            return await self.create(
                source_type=source_type,
                target_agent=target_agent,
                source_instance=source_instance,
                classification_prompt=classification_prompt,
                forward_threshold=forward_threshold,
                active=active,
                notes=notes,
            )

        now = datetime.now(UTC)
        await self._db.execute(
            """
            UPDATE triage_rules
            SET target_agent = $1,
                classification_prompt = $2,
                forward_threshold = $3,
                active = $4,
                notes = $5,
                updated_at = $6
            WHERE rule_id = $7
            """,
            target_agent,
            classification_prompt,
            forward_threshold,
            active,
            notes,
            now,
            row["rule_id"],
        )
        return await self.get(row["rule_id"])  # type: ignore[return-value]

    # ------------------------------------------------------------------
    # Row conversion
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_rule(row) -> TriageRule:
        return TriageRule(
            rule_id=row["rule_id"],
            source_type=row["source_type"],
            source_instance=row["source_instance"],
            target_agent=row["target_agent"],
            classification_prompt=row["classification_prompt"],
            forward_threshold=row["forward_threshold"],
            active=row["active"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            notes=row["notes"],
        )


# ---------------------------------------------------------------------------
# TriageRuleLoader
# ---------------------------------------------------------------------------


class TriageRuleLoader:
    """Load + upsert triage rules from a directory of YAML files.

    Semantics (per Phase 5 sign-off):
      - Upserts by natural key (source_type, source_instance).
      - Rules in the DB but not in any YAML file are LEFT ALONE —
        the loader converges toward YAML but never deletes rules
        it didn't create.
      - Malformed YAML / invalid schema: log-and-skip the file.
      - Non-YAML files ignored (including README.md, .gitkeep).
      - Missing directory → empty result, no error.
    """

    @staticmethod
    async def load_all(
        manager: TriageRuleManager,
        config_dir: Path,
    ) -> list[TriageRule]:
        if not config_dir.exists():
            logger.info(
                "Triage-rules config dir %s does not exist; no rules loaded",
                config_dir,
            )
            return []

        loaded: list[TriageRule] = []
        for path in sorted(config_dir.iterdir()):
            if not path.is_file():
                continue
            if path.suffix.lower() not in (".yaml", ".yml"):
                continue
            try:
                with path.open() as f:
                    data = yaml.safe_load(f) or {}
            except Exception:
                logger.exception(
                    "TriageRuleLoader: failed to parse %s; skipping", path,
                )
                continue

            # Accept single-rule or multi-rule form.
            if isinstance(data, dict) and "rules" in data:
                entries = data.get("rules") or []
                if not isinstance(entries, list):
                    logger.warning(
                        "TriageRuleLoader: %s has a 'rules' key that isn't "
                        "a list; skipping", path,
                    )
                    continue
            elif isinstance(data, dict):
                entries = [data]
            else:
                logger.warning(
                    "TriageRuleLoader: %s top-level is %r; skipping",
                    path, type(data).__name__,
                )
                continue

            for idx, entry in enumerate(entries):
                if not isinstance(entry, dict):
                    logger.warning(
                        "TriageRuleLoader: %s entry #%d is not a dict; "
                        "skipping", path, idx,
                    )
                    continue
                rule = await TriageRuleLoader._upsert_entry(
                    manager, entry, path, idx,
                )
                if rule is not None:
                    loaded.append(rule)

        logger.info(
            "TriageRuleLoader: upserted %d rule(s) from %s",
            len(loaded), config_dir,
        )
        return loaded

    @staticmethod
    async def _upsert_entry(
        manager: TriageRuleManager,
        entry: dict,
        path: Path,
        idx: int,
    ) -> TriageRule | None:
        try:
            source_type_raw = entry["source_type"]
            target_agent = entry["target_agent"]
        except KeyError as exc:
            logger.warning(
                "TriageRuleLoader: %s entry #%d missing required field %s; "
                "skipping", path, idx, exc,
            )
            return None

        try:
            source_type = EventSourceType(source_type_raw)
        except ValueError:
            logger.warning(
                "TriageRuleLoader: %s entry #%d has unknown source_type %r; "
                "skipping", path, idx, source_type_raw,
            )
            return None

        source_instance = entry.get("source_instance")
        if source_instance is not None:
            source_instance = str(source_instance)

        try:
            return await manager.upsert_by_natural_key(
                source_type=source_type,
                source_instance=source_instance,
                target_agent=str(target_agent),
                classification_prompt=str(entry.get("classification_prompt", "")),
                forward_threshold=str(entry.get("forward_threshold", "moderate")),
                active=bool(entry.get("active", True)),
                notes=str(entry.get("notes", "")),
            )
        except Exception:
            logger.exception(
                "TriageRuleLoader: upsert failed for %s entry #%d",
                path, idx,
            )
            return None
