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

"""Adapter configuration loader for Agora source adapters.

Loads one ``AdapterConfig`` per ``*.yaml`` file in ``config/adapters/``.
Each file describes a single adapter instance (email mailbox, Discord
bot connection, webhook endpoint, etc.). The loader filters out disabled
configs and configs whose ``feature_flag_env`` environment variable is
not set to ``"1"``, so operators can bring adapters online individually
without a restart matrix.

Concrete adapter classes register themselves with the dispatcher at
process startup; this module only loads and validates the declarative
configuration. Wiring from AdapterConfig to an adapter instance happens
in the orchestrator / startup code (Phase 4 Prompts 2–4).
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)


class AdapterConfig(BaseModel):
    """Declarative configuration for one source adapter instance."""

    adapter_type: str
    """Which adapter class to instantiate (``"email"``, ``"discord"``,
    ``"webhook"``, etc.). The mapping from adapter_type to class lives in
    the orchestrator / startup wiring."""

    enabled: bool = True
    """Operator-level toggle. Set ``false`` to keep a config on disk but
    not instantiate it at startup."""

    source_instance: str
    """Passed to the adapter as the EventEnvelope.source_instance on
    ingested events. Examples: mailbox address, Discord channel ID,
    webhook endpoint path."""

    feature_flag_env: str
    """Environment variable name that gates this adapter. The adapter is
    loaded only when ``os.environ[feature_flag_env] == "1"``. This is the
    per-instance kill switch layered on top of the top-level
    ``AGORA_ENABLE_<TYPE>_ADAPTER`` flag in ``config.py``."""

    poll_schedule_name: str | None = None
    """For pull-mode adapters only. Name of the Schedule row whose fired
    events route to this adapter. Documentation/wiring aid — routing is
    actually driven by the ``intended_agent = "adapter:<name>"`` field on
    the schedule's payload, not by this reference."""

    settings: dict[str, Any] = Field(default_factory=dict)
    """Adapter-type-specific settings (credential references, polling
    intervals, channel IDs, etc.). Schema is defined per adapter type."""


class AdapterConfigLoader:
    """Load + filter adapter configs from a directory of YAML files."""

    @staticmethod
    def load_all(config_dir: Path) -> list[AdapterConfig]:
        """Return enabled adapter configs from ``config_dir``.

        Reads every ``*.yaml`` file in ``config_dir``, parses each into
        an ``AdapterConfig``, and returns only those that are both
        ``enabled`` and whose ``feature_flag_env`` env var is set to
        ``"1"``. Non-YAML files are ignored. Malformed YAML or invalid
        schemas are logged and skipped rather than aborting the load —
        one bad config should not prevent other adapters from coming up.
        """
        if not config_dir.exists():
            logger.info(
                "Adapter config dir %s does not exist; no adapters loaded",
                config_dir,
            )
            return []

        loaded: list[AdapterConfig] = []
        for path in sorted(config_dir.iterdir()):
            if not path.is_file():
                continue
            if path.suffix.lower() not in (".yaml", ".yml"):
                continue
            try:
                with path.open() as f:
                    data = yaml.safe_load(f) or {}
                cfg = AdapterConfig.model_validate(data)
            except Exception:
                logger.exception(
                    "AdapterConfigLoader: failed to load %s; skipping", path,
                )
                continue

            if not cfg.enabled:
                logger.info(
                    "Adapter %s (%s) disabled in YAML; skipping",
                    cfg.adapter_type, cfg.source_instance,
                )
                continue

            if os.environ.get(cfg.feature_flag_env) != "1":
                logger.info(
                    "Adapter %s (%s) gated off by %s != '1'; skipping",
                    cfg.adapter_type, cfg.source_instance, cfg.feature_flag_env,
                )
                continue

            loaded.append(cfg)
            logger.info(
                "Loaded adapter config: %s (%s)",
                cfg.adapter_type, cfg.source_instance,
            )

        return loaded
