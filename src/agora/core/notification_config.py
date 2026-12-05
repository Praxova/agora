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

"""Top-level notification subsystem config (Section 8.8).

Everything has a sensible default. A missing ``notifications.yaml``
file → ``NotificationConfig()`` with all defaults. A missing individual
field falls back to that field's default. Env-var overrides are applied
AFTER the YAML load, so CI and production can toggle Teams or adjust
timeouts without editing checked-in YAML.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

import yaml
from pydantic import BaseModel

from agora.core.config import NOTIFICATIONS_CONFIG_PATH

logger = logging.getLogger(__name__)


class NotificationConfig(BaseModel):
    """Top-level notification subsystem settings per Section 8.8.

    EVERY field has a sensible default. A missing config file means
    Teams disabled + Section 8.8 defaults for the rest; a missing
    individual field falls back to the default. Env-var overrides
    are available for every field.
    """

    teams_enabled: bool = False
    teams_user: str = ""
    # Daily at 07:30 local, standard 5-field cron. The digest generator
    # (Phase 6 Prompt 5) reads this when creating/updating the Schedule
    # row that fires digest delivery.
    digest_schedule: str = "30 7 * * *"
    # A pending 'normal'-urgency notification sitting longer than this
    # tips over into Teams DM delivery (Phase 6 Prompt 6-ish — the
    # mechanism is deferred per Section 8.2).
    normal_to_immediate_escalation_hours: int = 4
    approval_expiration_hours: int = 48          # 48 hours
    escalation_expiration_hours: int = 168       # 7 days


_ENV_PREFIX = "AGORA_NOTIFICATIONS_"


def _apply_env_overrides(cfg: NotificationConfig) -> NotificationConfig:
    """Apply env-var overrides AFTER the YAML load.

    Maps:
      AGORA_NOTIFICATIONS_TEAMS_ENABLED                 → teams_enabled (0/1)
      AGORA_NOTIFICATIONS_TEAMS_USER                    → teams_user
      AGORA_NOTIFICATIONS_DIGEST_SCHEDULE               → digest_schedule
      AGORA_NOTIFICATIONS_NORMAL_TO_IMMEDIATE_HOURS     → normal_to_immediate_escalation_hours
      AGORA_NOTIFICATIONS_APPROVAL_EXPIRATION_HOURS     → approval_expiration_hours
      AGORA_NOTIFICATIONS_ESCALATION_EXPIRATION_HOURS   → escalation_expiration_hours
    """
    data = cfg.model_dump()

    teams_enabled = os.environ.get(_ENV_PREFIX + "TEAMS_ENABLED")
    if teams_enabled is not None:
        data["teams_enabled"] = teams_enabled == "1"

    for env_key, field in (
        ("TEAMS_USER", "teams_user"),
        ("DIGEST_SCHEDULE", "digest_schedule"),
    ):
        value = os.environ.get(_ENV_PREFIX + env_key)
        if value is not None:
            data[field] = value

    for env_key, field in (
        ("NORMAL_TO_IMMEDIATE_HOURS", "normal_to_immediate_escalation_hours"),
        ("APPROVAL_EXPIRATION_HOURS", "approval_expiration_hours"),
        ("ESCALATION_EXPIRATION_HOURS", "escalation_expiration_hours"),
    ):
        value = os.environ.get(_ENV_PREFIX + env_key)
        if value is not None:
            try:
                data[field] = int(value)
            except ValueError:
                logger.warning(
                    "Ignoring non-int env override %s%s=%r",
                    _ENV_PREFIX, env_key, value,
                )

    return NotificationConfig.model_validate(data)


def load_notification_config(
    path: Path | None = None,
) -> NotificationConfig:
    """Load notifications.yaml with defaults-on-missing semantics.

    Args:
        path: Explicit path to the YAML file. Defaults to
            :data:`agora.core.config.NOTIFICATIONS_CONFIG_PATH`.

    Returns:
        A fully-populated ``NotificationConfig``. Never raises — a
        missing file or malformed YAML falls back to defaults; a
        warning is logged for the malformed case.
    """
    target = path or NOTIFICATIONS_CONFIG_PATH
    cfg: NotificationConfig

    if not target.exists():
        logger.debug(
            "notifications config %s does not exist; using defaults",
            target,
        )
        cfg = NotificationConfig()
    else:
        try:
            with target.open() as f:
                data = yaml.safe_load(f) or {}
        except Exception:
            logger.warning(
                "NotificationConfig: failed to parse %s; using defaults",
                target, exc_info=True,
            )
            cfg = NotificationConfig()
        else:
            if not isinstance(data, dict):
                logger.warning(
                    "NotificationConfig: %s top-level is %r, expected "
                    "a mapping; using defaults",
                    target, type(data).__name__,
                )
                cfg = NotificationConfig()
            else:
                try:
                    cfg = NotificationConfig.model_validate(data)
                except Exception:
                    logger.warning(
                        "NotificationConfig: %s failed validation; "
                        "using defaults",
                        target, exc_info=True,
                    )
                    cfg = NotificationConfig()

    return _apply_env_overrides(cfg)
