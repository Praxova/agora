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

"""Centralized configuration for Agora.

All path defaults and settings in one place so the CLI, tests,
and future components agree on where things live.
"""

from __future__ import annotations

import os
from pathlib import Path

# Project root — works whether running from source or installed
PROJECT_ROOT = Path.home() / "projects" / "agora"

# Standard paths
AGENTS_CONFIG_DIR = PROJECT_ROOT / "config" / "agents"
PROJECTS_CONFIG_DIR = PROJECT_ROOT / "config" / "projects"
ADAPTERS_CONFIG_DIR = PROJECT_ROOT / "config" / "adapters"
TRIAGE_RULES_CONFIG_DIR = PROJECT_ROOT / "config" / "triage_rules"
NOTIFICATIONS_CONFIG_PATH = PROJECT_ROOT / "config" / "notifications.yaml"
DATA_DIR = PROJECT_ROOT / "data"
WORKSPACES_DIR = DATA_DIR / "workspaces"
SHARED_WORKSPACE_DIR = WORKSPACES_DIR / "_shared" / "files"

# Database — PostgreSQL connection string
DATABASE_URL = os.environ.get(
    "AGORA_DATABASE_URL",
    "postgresql://agora:agora_dev@localhost:5433/agora",
)

# Legacy alias — some modules may still reference DB_PATH for data dir logic.
# This now points to the data directory (for workspaces/attachments), NOT a db file.
DB_PATH = DATA_DIR / "agora.db"  # Kept for attachment_manager path derivation

# Workspace settings
CONTEXT_INJECT_MAX_SIZE = 10 * 1024  # 10KB — files under this are injected into prompt

# Sync delivery settings (Phase 4)
SYNC_TIMEOUT_SECONDS = 120       # Max time to wait for a single sync delivery
SYNC_MAX_RETRIES = 2             # Retry count on transient failures (0 = no retry)
SYNC_RETRY_BASE_DELAY = 1.0     # Base delay in seconds for exponential backoff
SYNC_RETRY_MAX_DELAY = 10.0     # Cap on backoff delay


# Hybrid execution settings (Phase 6)
HYBRID_OLLAMA_MODEL = os.environ.get("AGORA_HYBRID_MODEL", "qwen2.5:32b")
HYBRID_OLLAMA_ENDPOINT = os.environ.get("AGORA_HYBRID_ENDPOINT", "http://localhost:11434")
HYBRID_MAX_TOOL_CALLS = 50
HYBRID_COMPRESSION_TOKEN_BUDGET = 2000
HYBRID_TASK_TIMEOUT = 300  # 5 minutes for complex tasks

# Local task daemon settings (KAIROS-inspired event-driven delegation)
LOCAL_TASK_POLL_INTERVAL = 2.0         # Seconds between local worker polls for pending tasks
LOCAL_TASK_NOTIFY_CHANNEL = "agora_task_complete"  # PG NOTIFY channel name
LOCAL_TASK_BLOCKING_BUDGET = 15.0      # Max seconds before deferring result delivery (KAIROS pattern)
LOCAL_TASK_DEFAULT_MODEL = os.environ.get("AGORA_LOCAL_MODEL", "qwen2.5:32b")
LOCAL_TASK_OLLAMA_ENDPOINT = os.environ.get("AGORA_LOCAL_ENDPOINT", "http://localhost:11434")
LOCAL_TASK_CONSOLIDATION_ENABLED = os.environ.get("AGORA_LOCAL_CONSOLIDATION", "1") != "0"


# Context compaction settings (inspired by Claude Code's services/compact/)
COMPACT_AUTO_THRESHOLD = 0.85       # Trigger at 85% of context window usage
COMPACT_CONTEXT_WINDOW = 200_000    # Default context window size (Claude models)
COMPACT_KEEP_RECENT_ROUNDS = 3     # Tool-use rounds to preserve during clearing
COMPACT_MAX_OUTPUT_TOKENS = 8192   # Max tokens for compaction summary


# Event system settings
# Event-driven daemon architecture (Phase 1+)
ENABLE_EVENT_SYSTEM: bool = os.environ.get("AGORA_ENABLE_EVENT_SYSTEM", "0") == "1"
# Scheduler loop (Phase 2) — fires scheduled events via EventLog.insert()
ENABLE_SCHEDULER: bool = os.environ.get("AGORA_ENABLE_SCHEDULER", "0") == "1"
# Dispatcher loop (Phase 3) — routes event_log entries to agents via the bus
ENABLE_DISPATCHER: bool = os.environ.get("AGORA_ENABLE_DISPATCHER", "0") == "1"
# Dispatcher backpressure thresholds (Section 5.4)
DISPATCHER_MAX_ACTIVE = int(os.environ.get("AGORA_DISPATCHER_MAX_ACTIVE", "2"))
DISPATCHER_BACKPRESSURE_WARN_AT = 100      # received-events threshold
DISPATCHER_BACKPRESSURE_PAUSE_LOW_AT = 1000

# Source adapter feature flags (Phase 4) — gated individually so operators
# can bring adapters online one at a time. Each adapter's config YAML also
# carries its own feature_flag_env for additional per-instance gating.
ENABLE_EMAIL_ADAPTER: bool = os.environ.get("AGORA_ENABLE_EMAIL_ADAPTER", "0") == "1"
ENABLE_DISCORD_ADAPTER: bool = os.environ.get("AGORA_ENABLE_DISCORD_ADAPTER", "0") == "1"
ENABLE_WEBHOOK_ADAPTER: bool = os.environ.get("AGORA_ENABLE_WEBHOOK_ADAPTER", "0") == "1"

# Triage layer (Phase 5) — classifies events via the tool-proxy agent
# before they reach cloud agents. Default off; operator enables per
# deployment. Per-source opt-in by adding a row to triage_rules.
ENABLE_TRIAGE: bool = os.environ.get("AGORA_ENABLE_TRIAGE", "0") == "1"
# Max seconds an event may sit in 'dispatched_to_triage' before the
# dispatcher falls back (strict → escalate, permissive → forward).
# Per Section 7.7.
TRIAGE_TIMEOUT_SECONDS = float(
    os.environ.get("AGORA_TRIAGE_TIMEOUT_SECONDS", "60")
)

# Notification subsystem (Phase 6) — unifies approvals, escalations,
# and digests. Default off; operator enables per deployment.
ENABLE_NOTIFICATIONS: bool = os.environ.get(
    "AGORA_ENABLE_NOTIFICATIONS", "0",
) == "1"


class _Paths:
    """Simple namespace for path constants."""

    project_root = PROJECT_ROOT
    agents_config_dir = AGENTS_CONFIG_DIR
    projects_config_dir = PROJECTS_CONFIG_DIR
    adapters_config_dir = ADAPTERS_CONFIG_DIR
    triage_rules_config_dir = TRIAGE_RULES_CONFIG_DIR
    notifications_config_path = NOTIFICATIONS_CONFIG_PATH
    data_dir = DATA_DIR
    database_url = DATABASE_URL
    workspaces_dir = WORKSPACES_DIR
    shared_workspace_dir = SHARED_WORKSPACE_DIR

    # Hybrid execution (Phase 6)
    hybrid_ollama_model = HYBRID_OLLAMA_MODEL
    hybrid_ollama_endpoint = HYBRID_OLLAMA_ENDPOINT
    hybrid_max_tool_calls = HYBRID_MAX_TOOL_CALLS
    hybrid_compression_token_budget = HYBRID_COMPRESSION_TOKEN_BUDGET
    hybrid_task_timeout = HYBRID_TASK_TIMEOUT

    # Local task daemon (KAIROS-inspired)
    local_task_poll_interval = LOCAL_TASK_POLL_INTERVAL
    local_task_notify_channel = LOCAL_TASK_NOTIFY_CHANNEL
    local_task_blocking_budget = LOCAL_TASK_BLOCKING_BUDGET
    local_task_default_model = LOCAL_TASK_DEFAULT_MODEL
    local_task_ollama_endpoint = LOCAL_TASK_OLLAMA_ENDPOINT
    local_task_consolidation_enabled = LOCAL_TASK_CONSOLIDATION_ENABLED

    # Context compaction
    compact_auto_threshold = COMPACT_AUTO_THRESHOLD
    compact_context_window = COMPACT_CONTEXT_WINDOW
    compact_keep_recent_rounds = COMPACT_KEEP_RECENT_ROUNDS
    compact_max_output_tokens = COMPACT_MAX_OUTPUT_TOKENS

    # Event system
    enable_event_system = ENABLE_EVENT_SYSTEM
    enable_scheduler = ENABLE_SCHEDULER
    enable_dispatcher = ENABLE_DISPATCHER
    dispatcher_max_active = DISPATCHER_MAX_ACTIVE
    dispatcher_backpressure_warn_at = DISPATCHER_BACKPRESSURE_WARN_AT
    dispatcher_backpressure_pause_low_at = DISPATCHER_BACKPRESSURE_PAUSE_LOW_AT
    enable_email_adapter = ENABLE_EMAIL_ADAPTER
    enable_discord_adapter = ENABLE_DISCORD_ADAPTER
    enable_webhook_adapter = ENABLE_WEBHOOK_ADAPTER
    enable_triage = ENABLE_TRIAGE
    triage_timeout_seconds = TRIAGE_TIMEOUT_SECONDS
    enable_notifications = ENABLE_NOTIFICATIONS


paths = _Paths()
