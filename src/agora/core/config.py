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


class _Paths:
    """Simple namespace for path constants."""

    project_root = PROJECT_ROOT
    agents_config_dir = AGENTS_CONFIG_DIR
    projects_config_dir = PROJECTS_CONFIG_DIR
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


paths = _Paths()
