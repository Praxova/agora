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

"""Agora Admin MCP Server — Platform management via MCP.

A standalone MCP server that exposes the Agora platform's state and
management operations as tools callable by any MCP client (Claude
Desktop, Claude Code, or Agora agents themselves).

Phase A (read-only): Inspect agents, projects, MCP registry, bus, status.
Phase B (CRUD): Create, update, delete agents, projects, and MCP entries.
Phase C (operations): Publish bus messages, approve/reject, broadcast.

Architecture:
    This server connects to the same PostgreSQL database and reads the same
    YAML config files as the running Agora application. It does NOT need
    the Agora GUI or CLI to be running — it operates directly on the
    persisted state.

    Phase B writes modify config files and DB rows directly. If the GUI
    is running, it reflects changes on next config reload.

    Phase C bus operations write to the shared PostgreSQL DB. The running
    Orchestrator picks up new messages automatically during its normal
    delivery cycle. Approved messages become available for delivery
    immediately.

    Runtime control tools (start/stop runtimes, direct API messaging,
    mode switching) require IPC with the running Orchestrator and are
    planned for a future phase.

Usage:
    # As a standalone MCP server (stdio transport):
    python -m agora.mcp.admin_server

    # In an MCP client config (e.g., Claude Desktop):
    {
        "mcpServers": {
            "agora-admin": {
                "command": "python",
                "args": ["-m", "agora.mcp.admin_server"],
                "env": {"AGORA_PROJECT_ROOT": "/path/to/agora"}
            }
        }
    }

    # Or via the installed entry point:
    agora-admin-mcp
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import asyncpg
import yaml
from mcp.server.fastmcp import FastMCP

# ---------------------------------------------------------------------------
# Bootstrap — resolve Agora paths before importing core modules
# ---------------------------------------------------------------------------

# Allow override via env var (useful when running outside the project tree)
_PROJECT_ROOT = Path(
    os.environ.get("AGORA_PROJECT_ROOT", Path.home() / "projects" / "agora")
)
_DATABASE_URL = os.environ.get(
    "AGORA_DATABASE_URL",
    "postgresql://agora:agora_dev@localhost:5433/agora",
)
_AGENTS_CONFIG_DIR = _PROJECT_ROOT / "config" / "agents"
_PROJECTS_CONFIG_DIR = _PROJECT_ROOT / "config" / "projects"

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Shared connection pool — lazy-initialized on first DB access
# ---------------------------------------------------------------------------

_pool: asyncpg.Pool | None = None


async def _get_pool() -> asyncpg.Pool:
    """Get or create the shared asyncpg connection pool."""
    global _pool
    if _pool is None:
        _pool = await asyncpg.create_pool(
            _DATABASE_URL, min_size=2, max_size=10, command_timeout=60,
        )
    return _pool

# ---------------------------------------------------------------------------
# MCP Server definition
# ---------------------------------------------------------------------------

mcp = FastMCP(
    "agora-admin",
    instructions=(
        "Manage the Agora multi-agent orchestration platform. "
        "Phase A: query agents, projects, MCP registry, message bus, status. "
        "Phase B: create, update, delete agents, projects, MCP entries. "
        "Phase C: publish bus messages, broadcast to teams, approve/reject "
        "supervised messages, view audit trails."
    ),
)


# ---------------------------------------------------------------------------
# Database helper — lightweight async context for read-only queries
# ---------------------------------------------------------------------------

async def _query(sql: str, params: tuple = ()) -> list[dict[str, Any]]:
    """Execute a read-only SQL query and return rows as dicts.

    Uses a shared asyncpg connection pool. The pool is lazily initialized
    on first call so the server starts up quickly.
    """
    pool = await _get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(sql, *params)
        return [dict(row) for row in rows]


async def _query_one(sql: str, params: tuple = ()) -> dict[str, Any] | None:
    """Execute a query expecting zero or one result."""
    pool = await _get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(sql, *params)
        return dict(row) if row else None


# ---------------------------------------------------------------------------
# YAML config reader (supplements DB with on-disk source of truth)
# ---------------------------------------------------------------------------

def _load_yaml_file(path: Path) -> dict[str, Any] | None:
    """Load a single YAML file, returning None on failure."""
    try:
        with open(path) as f:
            return yaml.safe_load(f)
    except Exception as e:
        logger.warning("Failed to load %s: %s", path, e)
        return None


def _load_all_agent_yamls() -> list[dict[str, Any]]:
    """Load all agent config YAML files from the config directory."""
    if not _AGENTS_CONFIG_DIR.exists():
        return []
    results = []
    for path in sorted(_AGENTS_CONFIG_DIR.glob("*.yaml")):
        data = _load_yaml_file(path)
        if data:
            results.append(data)
    return results


def _load_all_project_yamls() -> list[dict[str, Any]]:
    """Load all project config YAML files from the config directory."""
    if not _PROJECTS_CONFIG_DIR.exists():
        return []
    results = []
    for path in sorted(_PROJECTS_CONFIG_DIR.glob("*.yaml")):
        data = _load_yaml_file(path)
        if data:
            results.append(data)
    return results


# ═══════════════════════════════════════════════════════════════════
# MCP Tools — Agent Catalog
# ═══════════════════════════════════════════════════════════════════

@mcp.tool()
async def agora_list_agents() -> str:
    """List all registered agents in the Agora catalog.

    Returns a summary of every agent including their ID, name,
    description, capabilities, model, and number of MCP servers.
    Use agora_get_agent for full details on a specific agent.
    """
    agents = _load_all_agent_yamls()
    if not agents:
        return json.dumps({"agents": [], "count": 0})

    summaries = []
    for a in agents:
        summaries.append({
            "agent_id": a.get("agent_id"),
            "name": a.get("name"),
            "description": a.get("description"),
            "capabilities": a.get("capabilities", []),
            "model": a.get("model", "claude-sonnet-4-6"),
            "runtime_type": a.get("runtime_type", "messages"),
            "mcp_server_count": len(a.get("mcp_servers", [])),
        })

    return json.dumps({"agents": summaries, "count": len(summaries)}, indent=2)


@mcp.tool()
async def agora_get_agent(agent_id: str) -> str:
    """Get the full configuration for a specific agent.

    Returns the complete agent config including system prompt,
    MCP server details, model settings, and all capabilities.

    Args:
        agent_id: The unique agent identifier (e.g., 'engineering-manager')
    """
    path = _AGENTS_CONFIG_DIR / f"{agent_id}.yaml"
    data = _load_yaml_file(path)
    if data is None:
        return json.dumps({"error": f"Agent not found: {agent_id}"})

    return json.dumps(data, indent=2, default=str)


# ═══════════════════════════════════════════════════════════════════
# MCP Tools — Projects
# ═══════════════════════════════════════════════════════════════════

@mcp.tool()
async def agora_list_projects() -> str:
    """List all projects (teams) configured in Agora.

    Returns each project's ID, name, description, and the list of
    agent IDs assigned to it. Use agora_get_project for details
    including resolved agent names.
    """
    projects = _load_all_project_yamls()
    if not projects:
        return json.dumps({"projects": [], "count": 0})

    return json.dumps({"projects": projects, "count": len(projects)}, indent=2)


@mcp.tool()
async def agora_get_project(project_id: str) -> str:
    """Get detailed information about a specific project.

    Returns the project config and resolves agent IDs to their
    names and descriptions for a human-readable overview.

    Args:
        project_id: The unique project identifier (e.g., 'agora-dev')
    """
    path = _PROJECTS_CONFIG_DIR / f"{project_id}.yaml"
    data = _load_yaml_file(path)
    if data is None:
        return json.dumps({"error": f"Project not found: {project_id}"})

    # Resolve agent IDs to summaries
    agent_details = []
    for aid in data.get("agent_ids", []):
        agent_path = _AGENTS_CONFIG_DIR / f"{aid}.yaml"
        agent_data = _load_yaml_file(agent_path)
        if agent_data:
            agent_details.append({
                "agent_id": aid,
                "name": agent_data.get("name"),
                "description": agent_data.get("description"),
                "capabilities": agent_data.get("capabilities", []),
            })
        else:
            agent_details.append({
                "agent_id": aid,
                "name": "(not found in catalog)",
                "description": "",
                "capabilities": [],
            })

    data["agent_details"] = agent_details
    return json.dumps(data, indent=2, default=str)


@mcp.tool()
async def agora_get_unassigned_agents() -> str:
    """Find agents that are not assigned to any project.

    Compares the full agent catalog against all project memberships
    and returns agents that don't appear in any project team.
    """
    all_agents = _load_all_agent_yamls()
    all_projects = _load_all_project_yamls()

    assigned_ids: set[str] = set()
    for proj in all_projects:
        assigned_ids.update(proj.get("agent_ids", []))

    unassigned = [
        {
            "agent_id": a["agent_id"],
            "name": a.get("name"),
            "description": a.get("description"),
        }
        for a in all_agents
        if a.get("agent_id") not in assigned_ids
    ]

    return json.dumps({
        "unassigned": unassigned,
        "count": len(unassigned),
        "total_agents": len(all_agents),
    }, indent=2)


# ═══════════════════════════════════════════════════════════════════
# MCP Tools — MCP Server Registry
# ═══════════════════════════════════════════════════════════════════

@mcp.tool()
async def agora_list_mcp_registry() -> str:
    """List all MCP server templates in the central registry.

    The MCP registry stores reusable server configurations that can
    be assigned to agents. Returns each entry's ID, name, description,
    command, and argument list.
    """
    rows = await _query(
        "SELECT * FROM mcp_registry ORDER BY name"
    )
    entries = []
    for row in rows:
        entries.append({
            "registry_id": row["registry_id"],
            "name": row["name"],
            "description": row["description"],
            "command": row["command"],
            "args": json.loads(row["args"]),
            "env_keys": list(json.loads(row["env"]).keys()),
            "transport": row["transport"],
        })

    return json.dumps({"entries": entries, "count": len(entries)}, indent=2)


@mcp.tool()
async def agora_get_mcp_entry(registry_id: str) -> str:
    """Get full details for a specific MCP registry entry.

    Returns the complete configuration including command, args, env
    vars, and transport type. Use agora_list_mcp_registry first to
    see available IDs.

    Args:
        registry_id: The registry entry ID (e.g., 'filesystem', 'github')
    """
    row = await _query_one(
        "SELECT * FROM mcp_registry WHERE registry_id = $1",
        (registry_id,),
    )
    if row is None:
        return json.dumps({"error": f"MCP registry entry not found: {registry_id}"})

    row["args"] = json.loads(row["args"])
    row["env"] = json.loads(row["env"])
    return json.dumps(row, indent=2, default=str)


# ═══════════════════════════════════════════════════════════════════
# MCP Tools — Message Bus
# ═══════════════════════════════════════════════════════════════════

@mcp.tool()
async def agora_get_bus_messages(
    agent_id: str | None = None,
    status: str | None = None,
    message_type: str | None = None,
    limit: int = 50,
) -> str:
    """Query messages on the inter-agent message bus.

    Returns bus messages with optional filtering. Messages are returned
    newest-first.

    Args:
        agent_id: Filter to messages involving this agent (as source or target).
                  Omit to see all messages.
        status: Filter by delivery status. One of: 'pending_approval',
                'queued', 'delivered', 'read', 'failed', 'rejected'.
                Omit to see all statuses.
        message_type: Filter by message type. One of: 'query', 'response',
                      'artifact', 'notification'. Omit to see all types.
        limit: Maximum number of messages to return (default 50, max 200).
    """
    limit = min(max(1, limit), 200)

    sql = "SELECT * FROM bus_messages WHERE TRUE"
    params: list[Any] = []
    idx = 1

    if agent_id:
        sql += f" AND (source_agent = ${idx} OR target_agent = ${idx + 1})"
        params.extend([agent_id, agent_id])
        idx += 2
    if status:
        sql += f" AND status = ${idx}"
        params.append(status)
        idx += 1
    if message_type:
        sql += f" AND message_type = ${idx}"
        params.append(message_type)
        idx += 1

    sql += f" ORDER BY created_at DESC LIMIT ${idx}"
    params.append(limit)

    rows = await _query(sql, tuple(params))

    # Parse JSON metadata for cleaner output
    for row in rows:
        row["metadata"] = json.loads(row.get("metadata", "{}"))

    return json.dumps({
        "messages": rows,
        "count": len(rows),
        "filters": {
            "agent_id": agent_id,
            "status": status,
            "message_type": message_type,
            "limit": limit,
        },
    }, indent=2, default=str)


@mcp.tool()
async def agora_get_bus_stats() -> str:
    """Get summary statistics for the inter-agent message bus.

    Returns counts of messages grouped by status, plus overall totals
    and breakdown by message type.
    """
    status_rows = await _query(
        "SELECT status, COUNT(*) as count FROM bus_messages GROUP BY status"
    )
    type_rows = await _query(
        "SELECT message_type, COUNT(*) as count FROM bus_messages GROUP BY message_type"
    )
    total_row = await _query_one("SELECT COUNT(*) as total FROM bus_messages")

    return json.dumps({
        "total_messages": total_row["total"] if total_row else 0,
        "by_status": {row["status"]: row["count"] for row in status_rows},
        "by_type": {row["message_type"]: row["count"] for row in type_rows},
    }, indent=2)


# ═══════════════════════════════════════════════════════════════════
# MCP Tools — System Status
# ═══════════════════════════════════════════════════════════════════

@mcp.tool()
async def agora_get_status() -> str:
    """Get a comprehensive status overview of the Agora platform.

    Returns information about:
    - Registered agents (from config files)
    - Configured projects
    - MCP registry entries (from database)
    - Bus message statistics
    - Database file info
    - Workspace directories

    Note: This reads persisted state. Runtime information (active
    runtimes, sync mode, supervision) is only available when the
    Agora application is running and requires Phase C tools.
    """
    # Agent catalog
    agents = _load_all_agent_yamls()
    agent_summary = [
        {"agent_id": a.get("agent_id"), "name": a.get("name")}
        for a in agents
    ]

    # Projects
    projects = _load_all_project_yamls()
    project_summary = [
        {
            "project_id": p.get("project_id"),
            "name": p.get("name"),
            "agent_count": len(p.get("agent_ids", [])),
        }
        for p in projects
    ]

    # MCP registry (from DB)
    mcp_rows = await _query("SELECT registry_id, name FROM mcp_registry ORDER BY name")

    # Bus stats
    bus_stats_raw = await _query(
        "SELECT status, COUNT(*) as count FROM bus_messages GROUP BY status"
    )
    bus_stats = {row["status"]: row["count"] for row in bus_stats_raw}

    # Database info
    db_info = {"backend": "postgresql", "url": _DATABASE_URL.split("@")[-1] if "@" in _DATABASE_URL else _DATABASE_URL}
    try:
        pool = await _get_pool()
        db_size_row = await pool.fetchval(
            "SELECT pg_database_size(current_database())"
        )
        if db_size_row is not None:
            db_info["size_bytes"] = db_size_row
            db_info["size_mb"] = round(db_size_row / (1024 * 1024), 2)
        db_info["status"] = "connected"
    except Exception as exc:
        db_info["status"] = f"error: {exc}"

    # Workspace directories
    workspaces_dir = _PROJECT_ROOT / "data" / "workspaces"
    workspace_dirs = []
    if workspaces_dir.exists():
        workspace_dirs = sorted([
            d.name for d in workspaces_dir.iterdir() if d.is_dir()
        ])

    return json.dumps({
        "platform": "Agora",
        "version": "0.1.0",
        "project_root": str(_PROJECT_ROOT),
        "agents": {
            "count": len(agent_summary),
            "catalog": agent_summary,
        },
        "projects": {
            "count": len(project_summary),
            "list": project_summary,
        },
        "mcp_registry": {
            "count": len(mcp_rows),
            "entries": [{"id": r["registry_id"], "name": r["name"]} for r in mcp_rows],
        },
        "bus": bus_stats,
        "database": db_info,
        "workspaces": workspace_dirs,
    }, indent=2)


@mcp.tool()
async def agora_get_conversation_history(
    agent_id: str,
    limit: int = 20,
) -> str:
    """Get recent conversation history for a specific agent.

    Returns the most recent messages exchanged with the agent,
    newest first. Useful for understanding an agent's current context.

    Args:
        agent_id: The agent whose conversation to retrieve.
        limit: Maximum number of messages to return (default 20, max 100).
    """
    limit = min(max(1, limit), 100)

    rows = await _query(
        """SELECT role, content, metadata, timestamp
           FROM conversations
           WHERE agent_id = $1
           ORDER BY timestamp DESC
           LIMIT $2""",
        (agent_id, limit),
    )

    # Reverse to chronological order for readability
    rows.reverse()

    for row in rows:
        row["metadata"] = json.loads(row.get("metadata", "{}"))
        # Truncate long content for overview (full content still available)
        content = row.get("content", "")
        if len(content) > 500:
            row["content_preview"] = content[:500] + "..."
            row["content_length"] = len(content)
            del row["content"]

    return json.dumps({
        "agent_id": agent_id,
        "messages": rows,
        "count": len(rows),
        "limit": limit,
    }, indent=2, default=str)


# ═══════════════════════════════════════════════════════════════════
# Write helpers — YAML and DB mutation for Phase B
# ═══════════════════════════════════════════════════════════════════

def _save_yaml_file(path: Path, data: dict[str, Any]) -> None:
    """Write a dict to a YAML file with clean formatting."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.dump(data, default_flow_style=False, sort_keys=False,
                  allow_unicode=True, width=80),
        encoding="utf-8",
    )


def _agent_config_to_yaml_dict(data: dict[str, Any]) -> dict[str, Any]:
    """Normalize an agent config dict for clean YAML output.

    Ensures consistent key ordering and omits empty optional fields.
    """
    # Key order matching the existing YAML convention
    key_order = [
        "agent_id", "name", "description", "capabilities",
        "can_provide_artifacts", "model", "max_tokens", "max_tool_rounds", "voice",
        "runtime_type", "working_directory", "venv_path",
        "system_prompt", "mcp_servers",
    ]
    ordered: dict[str, Any] = {}
    for key in key_order:
        if key in data:
            val = data[key]
            # Omit empty optional fields
            if key == "can_provide_artifacts" and not val:
                continue
            if key in ("voice", "runtime_type", "working_directory", "venv_path"):
                if not val or val == "" or (key == "runtime_type" and val == "messages"):
                    continue
            ordered[key] = val
    # Append any extra keys not in our order list
    for key in data:
        if key not in ordered:
            ordered[key] = data[key]
    return ordered


async def _execute(sql: str, params: tuple = ()) -> None:
    """Execute a write SQL statement."""
    pool = await _get_pool()
    async with pool.acquire() as conn:
        await conn.execute(sql, *params)


async def _register_agent_in_db(data: dict[str, Any]) -> None:
    """Insert or update an agent in the database registry cache."""
    await _execute(
        """INSERT INTO agents
           (agent_id, name, description, capabilities, artifacts,
            system_prompt, model, max_tokens, mcp_servers, updated_at)
           VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, NOW())
           ON CONFLICT (agent_id) DO UPDATE SET
            name = EXCLUDED.name,
            description = EXCLUDED.description,
            capabilities = EXCLUDED.capabilities,
            artifacts = EXCLUDED.artifacts,
            system_prompt = EXCLUDED.system_prompt,
            model = EXCLUDED.model,
            max_tokens = EXCLUDED.max_tokens,
            mcp_servers = EXCLUDED.mcp_servers,
            updated_at = NOW()""",
        (
            data["agent_id"],
            data["name"],
            data["description"],
            json.dumps(data.get("capabilities", [])),
            json.dumps(data.get("can_provide_artifacts", [])),
            data.get("system_prompt", ""),
            data.get("model", "claude-sonnet-4-6"),
            data.get("max_tokens", 4096),
            json.dumps(data.get("mcp_servers", [])),
        ),
    )


def _validate_agent_config(data: dict[str, Any]) -> list[str]:
    """Validate a raw dict against the AgentConfig schema.

    Returns a list of error strings. Empty = valid.
    """
    from pydantic import ValidationError

    from agora.core.models import AgentConfig

    errors: list[str] = []
    try:
        AgentConfig(**data)
    except ValidationError as e:
        for err in e.errors():
            field = " → ".join(str(loc) for loc in err["loc"])
            errors.append(f"{field}: {err['msg']}")
    return errors


# ═══════════════════════════════════════════════════════════════════
# Phase B — Agent CRUD
# ═══════════════════════════════════════════════════════════════════

@mcp.tool()
async def agora_create_agent(
    agent_id: str,
    name: str,
    description: str,
    capabilities: list[str],
    system_prompt: str,
    model: str = "claude-sonnet-4-6",
    max_tokens: int = 4096,
    can_provide_artifacts: list[str] | None = None,
    voice: str = "af_heart",
    runtime_type: str = "messages",
    working_directory: str = "",
    venv_path: str = "",
    mcp_servers: list[dict[str, Any]] | None = None,
) -> str:
    """Create a new agent in the Agora catalog.

    Creates the agent's YAML config file and registers it in the
    database. The agent becomes available for assignment to projects
    and for use in the GUI/CLI.

    Args:
        agent_id: Unique identifier slug (e.g., 'data-analyst').
                  Must be unique across the catalog.
        name: Human-friendly display name (e.g., 'Data Analyst').
        description: What this agent owns and is responsible for.
        capabilities: List of topics/domains this agent handles
                      (e.g., ['data analysis', 'SQL', 'visualization']).
        system_prompt: The base system prompt for this agent.
        model: Claude model to use (default: claude-sonnet-4-6).
        max_tokens: Maximum response tokens (default: 4096).
        can_provide_artifacts: Types of artifacts this agent can produce.
        voice: Kokoro TTS voice ID (default: af_heart).
        runtime_type: 'messages' (standard) or 'code' (Agent SDK).
        working_directory: For code agents — the project directory path.
        venv_path: For code agents — path to Python venv.
        mcp_servers: List of MCP server configs, each with 'name',
                     'command', 'args' keys. Use agora_list_mcp_registry
                     to find available servers, or specify custom ones.
    """
    # Check for duplicates
    existing_path = _AGENTS_CONFIG_DIR / f"{agent_id}.yaml"
    if existing_path.exists():
        return json.dumps({
            "error": f"Agent already exists: {agent_id}",
            "hint": "Use agora_update_agent to modify an existing agent.",
        })

    # Build config dict.
    # Phase 7.7b: AgentConfig.voice is now a VoiceConfig sub-model.
    # The MCP arg stays a bare string for backwards-compat with
    # callers; we wrap it into the §10 four-field block here so the
    # YAML matches what the model expects.
    config_data: dict[str, Any] = {
        "agent_id": agent_id,
        "name": name,
        "description": description,
        "capabilities": capabilities,
        "can_provide_artifacts": can_provide_artifacts or [],
        "model": model,
        "max_tokens": max_tokens,
        "voice": {
            "mode": "enabled",
            "default_voice": voice,
            "unmute_voice": "unmute-prod-website/default_voice.wav",
            "ack_required": True,
        },
        "runtime_type": runtime_type,
        "working_directory": working_directory,
        "venv_path": venv_path,
        "system_prompt": system_prompt,
        "mcp_servers": mcp_servers or [],
    }

    # Validate
    errors = _validate_agent_config(config_data)
    if errors:
        return json.dumps({"error": "Validation failed", "details": errors})

    # Write YAML
    yaml_data = _agent_config_to_yaml_dict(config_data)
    _save_yaml_file(existing_path, yaml_data)

    # Register in DB
    await _register_agent_in_db(config_data)

    # Create workspace directory
    workspace_dir = _PROJECT_ROOT / "data" / "workspaces" / agent_id
    workspace_dir.mkdir(parents=True, exist_ok=True)

    return json.dumps({
        "success": True,
        "agent_id": agent_id,
        "name": name,
        "config_path": str(existing_path),
        "workspace_path": str(workspace_dir),
        "message": f"Agent '{name}' created successfully. "
                   f"Assign it to a project with agora_add_agent_to_project.",
    }, indent=2)


@mcp.tool()
async def agora_update_agent(
    agent_id: str,
    name: str | None = None,
    description: str | None = None,
    capabilities: list[str] | None = None,
    system_prompt: str | None = None,
    model: str | None = None,
    max_tokens: int | None = None,
    can_provide_artifacts: list[str] | None = None,
    voice: str | None = None,
    mcp_servers: list[dict[str, Any]] | None = None,
    max_tool_rounds: int | None = None,
) -> str:
    """Update an existing agent's configuration.

    Only the fields you provide will be changed; all other fields
    retain their current values. Updates the YAML file and DB.

    Note: If the Agora GUI is running, it will reflect changes on
    next config reload. For immediate hot-reload of active runtimes,
    use the GUI's 'Save Config & Reload' button after this call.

    Args:
        agent_id: The agent to update (must already exist).
        name: New display name (or omit to keep current).
        description: New description (or omit to keep current).
        capabilities: New capabilities list (replaces entire list).
        system_prompt: New system prompt.
        model: New model identifier.
        max_tokens: New max tokens.
        can_provide_artifacts: New artifacts list (replaces entire list).
        voice: New Kokoro TTS voice ID.
        mcp_servers: New MCP server configs (replaces entire list).
        max_tool_rounds: Maximum tool-use rounds per agent turn (default: 30).
    """
    path = _AGENTS_CONFIG_DIR / f"{agent_id}.yaml"
    existing = _load_yaml_file(path)
    if existing is None:
        return json.dumps({
            "error": f"Agent not found: {agent_id}",
            "hint": "Use agora_create_agent to create a new agent.",
        })

    # Merge updates into existing config
    if name is not None:
        existing["name"] = name
    if description is not None:
        existing["description"] = description
    if capabilities is not None:
        existing["capabilities"] = capabilities
    if system_prompt is not None:
        existing["system_prompt"] = system_prompt
    if model is not None:
        existing["model"] = model
    if max_tokens is not None:
        existing["max_tokens"] = max_tokens
    if can_provide_artifacts is not None:
        existing["can_provide_artifacts"] = can_provide_artifacts
    if voice is not None:
        # Phase 7.7b: update only `default_voice` (the Kokoro field
        # this MCP arg has always controlled), preserving any other
        # VoiceConfig fields already on disk.
        current_voice = existing.get("voice")
        if isinstance(current_voice, dict):
            current_voice["default_voice"] = voice
            existing["voice"] = current_voice
        else:
            existing["voice"] = {
                "mode": "enabled",
                "default_voice": voice,
                "unmute_voice": "unmute-prod-website/default_voice.wav",
                "ack_required": True,
            }
    if mcp_servers is not None:
        existing["mcp_servers"] = mcp_servers
    if max_tool_rounds is not None:
        existing["max_tool_rounds"] = max_tool_rounds

    # Validate merged config
    errors = _validate_agent_config(existing)
    if errors:
        return json.dumps({"error": "Validation failed", "details": errors})

    # Write YAML
    yaml_data = _agent_config_to_yaml_dict(existing)
    _save_yaml_file(path, yaml_data)

    # Update DB
    await _register_agent_in_db(existing)

    changed_fields = []
    for field_name, value in [
        ("name", name), ("description", description),
        ("capabilities", capabilities), ("system_prompt", system_prompt),
        ("model", model), ("max_tokens", max_tokens),
        ("can_provide_artifacts", can_provide_artifacts),
        ("voice", voice), ("mcp_servers", mcp_servers),
        ("max_tool_rounds", max_tool_rounds),
    ]:
        if value is not None:
            changed_fields.append(field_name)

    return json.dumps({
        "success": True,
        "agent_id": agent_id,
        "updated_fields": changed_fields,
        "message": f"Agent '{agent_id}' updated ({', '.join(changed_fields)}).",
    }, indent=2)


@mcp.tool()
async def agora_delete_agent(agent_id: str) -> str:
    """Delete an agent from the Agora catalog.

    Removes the YAML config file and database entry. Also removes
    the agent from any projects it belongs to.

    WARNING: This is permanent. The agent's conversation history in
    the database is preserved (for audit), but the config is gone.

    Args:
        agent_id: The agent to delete.
    """
    path = _AGENTS_CONFIG_DIR / f"{agent_id}.yaml"
    if not path.exists():
        return json.dumps({"error": f"Agent not found: {agent_id}"})

    # Remove from all projects first
    removed_from_projects = []
    for proj_path in sorted(_PROJECTS_CONFIG_DIR.glob("*.yaml")):
        proj_data = _load_yaml_file(proj_path)
        if proj_data and agent_id in proj_data.get("agent_ids", []):
            proj_data["agent_ids"].remove(agent_id)
            _save_yaml_file(proj_path, proj_data)
            removed_from_projects.append(proj_data.get("project_id", proj_path.stem))

    # Remove YAML
    path.unlink()

    # Remove from DB
    await _execute(
        "DELETE FROM agents WHERE agent_id = $1", (agent_id,)
    )

    return json.dumps({
        "success": True,
        "agent_id": agent_id,
        "removed_from_projects": removed_from_projects,
        "message": f"Agent '{agent_id}' deleted."
                   + (f" Removed from projects: {', '.join(removed_from_projects)}"
                      if removed_from_projects else ""),
    }, indent=2)


@mcp.tool()
async def agora_validate_agent_config(config: dict[str, Any]) -> str:
    """Validate an agent configuration without creating it.

    Useful for checking a config before calling agora_create_agent.
    Returns validation errors or confirms the config is valid.

    Args:
        config: A dict with agent config fields (agent_id, name,
                description, capabilities, system_prompt, etc.)
    """
    errors = _validate_agent_config(config)
    if errors:
        return json.dumps({
            "valid": False,
            "errors": errors,
        }, indent=2)

    return json.dumps({
        "valid": True,
        "message": "Configuration is valid. Ready to create with agora_create_agent.",
    }, indent=2)


# ═══════════════════════════════════════════════════════════════════
# Phase B — Project CRUD
# ═══════════════════════════════════════════════════════════════════

@mcp.tool()
async def agora_create_project(
    project_id: str,
    name: str,
    description: str = "",
    agent_ids: list[str] | None = None,
) -> str:
    """Create a new project (agent team) in Agora.

    A project is a named group of agents that work together. The same
    agent can belong to multiple projects.

    Args:
        project_id: Unique identifier slug (e.g., 'my-project-dev').
        name: Human-friendly display name (e.g., 'My Project Development').
        description: What this project is about.
        agent_ids: Initial list of agent IDs to assign. Omit to create
                   an empty project and add agents later.
    """
    path = _PROJECTS_CONFIG_DIR / f"{project_id}.yaml"
    if path.exists():
        return json.dumps({
            "error": f"Project already exists: {project_id}",
            "hint": "Use agora_update_project to modify it.",
        })

    agent_ids = agent_ids or []

    # Validate that referenced agents exist
    missing = []
    for aid in agent_ids:
        agent_path = _AGENTS_CONFIG_DIR / f"{aid}.yaml"
        if not agent_path.exists():
            missing.append(aid)

    if missing:
        return json.dumps({
            "error": f"Unknown agent(s): {', '.join(missing)}",
            "hint": "Create these agents first with agora_create_agent, "
                    "or use agora_list_agents to see available agents.",
        })

    project_data = {
        "project_id": project_id,
        "name": name,
        "description": description,
        "agent_ids": agent_ids,
    }
    _save_yaml_file(path, project_data)

    return json.dumps({
        "success": True,
        "project_id": project_id,
        "name": name,
        "agent_count": len(agent_ids),
        "config_path": str(path),
        "message": f"Project '{name}' created with {len(agent_ids)} agent(s).",
    }, indent=2)


@mcp.tool()
async def agora_update_project(
    project_id: str,
    name: str | None = None,
    description: str | None = None,
) -> str:
    """Update a project's name or description.

    To manage agent membership, use agora_add_agent_to_project
    and agora_remove_agent_from_project instead.

    Args:
        project_id: The project to update.
        name: New display name (or omit to keep current).
        description: New description (or omit to keep current).
    """
    path = _PROJECTS_CONFIG_DIR / f"{project_id}.yaml"
    existing = _load_yaml_file(path)
    if existing is None:
        return json.dumps({"error": f"Project not found: {project_id}"})

    changed = []
    if name is not None:
        existing["name"] = name
        changed.append("name")
    if description is not None:
        existing["description"] = description
        changed.append("description")

    if not changed:
        return json.dumps({
            "success": True,
            "message": "No changes specified.",
        })

    _save_yaml_file(path, existing)

    return json.dumps({
        "success": True,
        "project_id": project_id,
        "updated_fields": changed,
        "message": f"Project '{project_id}' updated ({', '.join(changed)}).",
    }, indent=2)


@mcp.tool()
async def agora_delete_project(project_id: str) -> str:
    """Delete a project.

    Removes the project config file. Does NOT delete the agents
    that were in the project — they remain in the catalog.

    Args:
        project_id: The project to delete.
    """
    if project_id == "_all":
        return json.dumps({"error": "Cannot delete the virtual 'All Agents' project."})

    path = _PROJECTS_CONFIG_DIR / f"{project_id}.yaml"
    if not path.exists():
        return json.dumps({"error": f"Project not found: {project_id}"})

    data = _load_yaml_file(path)
    agent_count = len(data.get("agent_ids", [])) if data else 0
    path.unlink()

    return json.dumps({
        "success": True,
        "project_id": project_id,
        "agents_preserved": agent_count,
        "message": f"Project '{project_id}' deleted. "
                   f"{agent_count} agent(s) remain in the catalog.",
    }, indent=2)


@mcp.tool()
async def agora_add_agent_to_project(project_id: str, agent_id: str) -> str:
    """Add an agent to a project team.

    The agent must exist in the catalog. An agent can belong to
    multiple projects simultaneously.

    Args:
        project_id: The project to add the agent to.
        agent_id: The agent to add.
    """
    proj_path = _PROJECTS_CONFIG_DIR / f"{project_id}.yaml"
    proj_data = _load_yaml_file(proj_path)
    if proj_data is None:
        return json.dumps({"error": f"Project not found: {project_id}"})

    # Verify agent exists
    agent_path = _AGENTS_CONFIG_DIR / f"{agent_id}.yaml"
    if not agent_path.exists():
        return json.dumps({
            "error": f"Agent not found: {agent_id}",
            "hint": "Use agora_list_agents to see available agents.",
        })

    agent_ids = proj_data.get("agent_ids", [])
    if agent_id in agent_ids:
        return json.dumps({
            "success": True,
            "message": f"Agent '{agent_id}' is already in project '{project_id}'.",
        })

    agent_ids.append(agent_id)
    proj_data["agent_ids"] = agent_ids
    _save_yaml_file(proj_path, proj_data)

    return json.dumps({
        "success": True,
        "project_id": project_id,
        "agent_id": agent_id,
        "total_agents": len(agent_ids),
        "message": f"Added '{agent_id}' to project '{project_id}' "
                   f"({len(agent_ids)} agents total).",
    }, indent=2)


@mcp.tool()
async def agora_remove_agent_from_project(project_id: str, agent_id: str) -> str:
    """Remove an agent from a project team.

    The agent remains in the catalog — only its project membership
    is removed.

    Args:
        project_id: The project to remove the agent from.
        agent_id: The agent to remove.
    """
    proj_path = _PROJECTS_CONFIG_DIR / f"{project_id}.yaml"
    proj_data = _load_yaml_file(proj_path)
    if proj_data is None:
        return json.dumps({"error": f"Project not found: {project_id}"})

    agent_ids = proj_data.get("agent_ids", [])
    if agent_id not in agent_ids:
        return json.dumps({
            "success": True,
            "message": f"Agent '{agent_id}' is not in project '{project_id}'.",
        })

    agent_ids.remove(agent_id)
    proj_data["agent_ids"] = agent_ids
    _save_yaml_file(proj_path, proj_data)

    return json.dumps({
        "success": True,
        "project_id": project_id,
        "agent_id": agent_id,
        "remaining_agents": len(agent_ids),
        "message": f"Removed '{agent_id}' from project '{project_id}' "
                   f"({len(agent_ids)} agents remaining).",
    }, indent=2)


# ═══════════════════════════════════════════════════════════════════
# Phase B — MCP Registry CRUD
# ═══════════════════════════════════════════════════════════════════

@mcp.tool()
async def agora_add_mcp_entry(
    registry_id: str,
    name: str,
    command: str,
    args: list[str] | None = None,
    description: str = "",
    env: dict[str, str] | None = None,
    transport: str = "stdio",
) -> str:
    """Add a new MCP server template to the central registry.

    Registry entries are reusable server configurations that can be
    assigned to any agent. Think of them as a catalog of available
    MCP integrations.

    Args:
        registry_id: Unique slug (e.g., 'filesystem', 'github').
        name: Human-friendly display name.
        command: The executable command (e.g., 'npx', 'python', 'uvx').
        args: Command arguments list.
        description: What this MCP server provides.
        env: Environment variables as key-value pairs.
        transport: 'stdio' (default) or 'sse'.
    """
    # Check for duplicates
    existing = await _query_one(
        "SELECT registry_id FROM mcp_registry WHERE registry_id = $1",
        (registry_id,),
    )
    if existing:
        return json.dumps({
            "error": f"MCP registry entry already exists: {registry_id}",
            "hint": "Use agora_update_mcp_entry to modify it.",
        })

    await _execute(
        """INSERT INTO mcp_registry
           (registry_id, name, description, command, args, env, transport)
           VALUES ($1, $2, $3, $4, $5, $6, $7)""",
        (
            registry_id,
            name,
            description,
            command,
            json.dumps(args or []),
            json.dumps(env or {}),
            transport,
        ),
    )

    return json.dumps({
        "success": True,
        "registry_id": registry_id,
        "name": name,
        "message": f"MCP server '{name}' added to registry. "
                   f"Assign to agents with agora_assign_mcp_to_agent.",
    }, indent=2)


@mcp.tool()
async def agora_update_mcp_entry(
    registry_id: str,
    name: str | None = None,
    description: str | None = None,
    command: str | None = None,
    args: list[str] | None = None,
    env: dict[str, str] | None = None,
    transport: str | None = None,
) -> str:
    """Update an existing MCP registry entry.

    Only the fields you provide will be changed.

    Args:
        registry_id: The registry entry to update.
        name: New display name.
        description: New description.
        command: New executable command.
        args: New arguments list (replaces entire list).
        env: New environment variables (replaces entire dict).
        transport: New transport type ('stdio' or 'sse').
    """
    existing = await _query_one(
        "SELECT * FROM mcp_registry WHERE registry_id = $1",
        (registry_id,),
    )
    if existing is None:
        return json.dumps({"error": f"MCP registry entry not found: {registry_id}"})

    # Build SET clause dynamically with numbered $N placeholders
    updates = []
    params: list[Any] = []
    changed = []
    param_idx = 1

    if name is not None:
        updates.append(f"name = ${param_idx}")
        param_idx += 1
        params.append(name)
        changed.append("name")
    if description is not None:
        updates.append(f"description = ${param_idx}")
        param_idx += 1
        params.append(description)
        changed.append("description")
    if command is not None:
        updates.append(f"command = ${param_idx}")
        param_idx += 1
        params.append(command)
        changed.append("command")
    if args is not None:
        updates.append(f"args = ${param_idx}")
        param_idx += 1
        params.append(json.dumps(args))
        changed.append("args")
    if env is not None:
        updates.append(f"env = ${param_idx}")
        param_idx += 1
        params.append(json.dumps(env))
        changed.append("env")
    if transport is not None:
        updates.append(f"transport = ${param_idx}")
        param_idx += 1
        params.append(transport)
        changed.append("transport")

    if not updates:
        return json.dumps({"success": True, "message": "No changes specified."})

    updates.append("updated_at = NOW()")
    params.append(registry_id)

    await _execute(
        f"UPDATE mcp_registry SET {', '.join(updates)} WHERE registry_id = ${param_idx}",
        tuple(params),
    )

    return json.dumps({
        "success": True,
        "registry_id": registry_id,
        "updated_fields": changed,
        "message": f"MCP entry '{registry_id}' updated ({', '.join(changed)}).",
    }, indent=2)


@mcp.tool()
async def agora_remove_mcp_entry(registry_id: str) -> str:
    """Remove an MCP server template from the registry.

    This does NOT remove the server from agents that already have
    it configured — it only removes the registry template.

    Args:
        registry_id: The registry entry to remove.
    """
    existing = await _query_one(
        "SELECT name FROM mcp_registry WHERE registry_id = $1",
        (registry_id,),
    )
    if existing is None:
        return json.dumps({"error": f"MCP registry entry not found: {registry_id}"})

    await _execute(
        "DELETE FROM mcp_registry WHERE registry_id = $1",
        (registry_id,),
    )

    return json.dumps({
        "success": True,
        "registry_id": registry_id,
        "message": f"MCP entry '{registry_id}' removed from registry.",
    }, indent=2)


@mcp.tool()
async def agora_assign_mcp_to_agent(
    agent_id: str,
    registry_id: str,
    arg_overrides: list[str] | None = None,
    env_overrides: dict[str, str] | None = None,
) -> str:
    """Assign an MCP server from the registry to an agent.

    Looks up the registry entry and adds it to the agent's MCP
    server configuration. Optionally override the default args
    or environment variables for this specific agent.

    Args:
        agent_id: The agent to assign the MCP server to.
        registry_id: The MCP registry entry to assign.
        arg_overrides: Override the default args (replaces entirely).
        env_overrides: Override the default env vars (replaces entirely).
    """
    # Load agent
    agent_path = _AGENTS_CONFIG_DIR / f"{agent_id}.yaml"
    agent_data = _load_yaml_file(agent_path)
    if agent_data is None:
        return json.dumps({"error": f"Agent not found: {agent_id}"})

    # Load registry entry
    entry = await _query_one(
        "SELECT * FROM mcp_registry WHERE registry_id = $1",
        (registry_id,),
    )
    if entry is None:
        return json.dumps({"error": f"MCP registry entry not found: {registry_id}"})

    # Check if already assigned
    mcp_servers = agent_data.get("mcp_servers", [])
    for s in mcp_servers:
        if s.get("name") == registry_id:
            return json.dumps({
                "success": True,
                "message": f"MCP server '{registry_id}' is already assigned "
                           f"to agent '{agent_id}'.",
            })

    # Build the MCP server config
    server_config: dict[str, Any] = {
        "name": registry_id,
        "command": entry["command"],
        "args": arg_overrides if arg_overrides is not None
                else json.loads(entry["args"]),
    }
    env_val = env_overrides if env_overrides is not None else json.loads(entry["env"])
    if env_val:
        server_config["env"] = env_val
    transport = entry["transport"]
    if transport != "stdio":
        server_config["transport"] = transport

    mcp_servers.append(server_config)
    agent_data["mcp_servers"] = mcp_servers

    # Validate and save
    errors = _validate_agent_config(agent_data)
    if errors:
        return json.dumps({"error": "Validation failed after adding MCP", "details": errors})

    yaml_data = _agent_config_to_yaml_dict(agent_data)
    _save_yaml_file(agent_path, yaml_data)
    await _register_agent_in_db(agent_data)

    return json.dumps({
        "success": True,
        "agent_id": agent_id,
        "registry_id": registry_id,
        "total_mcp_servers": len(mcp_servers),
        "message": f"Assigned MCP server '{registry_id}' to agent '{agent_id}' "
                   f"({len(mcp_servers)} server(s) total).",
    }, indent=2)


@mcp.tool()
async def agora_remove_mcp_from_agent(agent_id: str, mcp_server_name: str) -> str:
    """Remove an MCP server from an agent's configuration.

    Args:
        agent_id: The agent to remove the MCP server from.
        mcp_server_name: The name of the MCP server to remove
                         (matches the 'name' field in the agent's
                         mcp_servers list).
    """
    agent_path = _AGENTS_CONFIG_DIR / f"{agent_id}.yaml"
    agent_data = _load_yaml_file(agent_path)
    if agent_data is None:
        return json.dumps({"error": f"Agent not found: {agent_id}"})

    mcp_servers = agent_data.get("mcp_servers", [])
    original_count = len(mcp_servers)
    mcp_servers = [s for s in mcp_servers if s.get("name") != mcp_server_name]

    if len(mcp_servers) == original_count:
        return json.dumps({
            "success": True,
            "message": f"MCP server '{mcp_server_name}' not found on agent '{agent_id}'.",
        })

    agent_data["mcp_servers"] = mcp_servers
    yaml_data = _agent_config_to_yaml_dict(agent_data)
    _save_yaml_file(agent_path, yaml_data)
    await _register_agent_in_db(agent_data)

    return json.dumps({
        "success": True,
        "agent_id": agent_id,
        "removed": mcp_server_name,
        "remaining_mcp_servers": len(mcp_servers),
        "message": f"Removed MCP server '{mcp_server_name}' from agent '{agent_id}'.",
    }, indent=2)


# ═══════════════════════════════════════════════════════════════════
# Phase C — Bus Operations (DB-based, works without running GUI)
# ═══════════════════════════════════════════════════════════════════

@mcp.tool()
async def agora_send_bus_message(
    source_agent: str,
    target_agent: str,
    subject: str,
    content: str,
    message_type: str = "query",
    correlation_id: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> str:
    """Publish a message on the inter-agent message bus.

    The message is queued in the database with QUEUED status. If the
    Agora application is running, the Orchestrator will deliver it
    according to the current delivery mode (sync or async).

    This is how agents communicate — queries, responses, artifacts,
    and notifications all flow through the bus.

    Args:
        source_agent: The sending agent's ID (or 'human' for operator messages).
        target_agent: The receiving agent's ID.
        subject: Brief description of the message purpose.
        content: The full message body.
        message_type: One of 'query', 'response', 'artifact', 'notification'.
                      Default: 'query'.
        correlation_id: Links a response to its original query (optional).
                        Set this when sending a response to a previous query.
        metadata: Optional key-value metadata dict attached to the message.
    """

    # Validate message type
    valid_types = {"query", "response", "artifact", "notification"}
    if message_type not in valid_types:
        return json.dumps({
            "error": f"Invalid message_type: '{message_type}'",
            "valid_types": sorted(valid_types),
        })

    # Validate agents exist (source can be 'human')
    if source_agent != "human":
        src_path = _AGENTS_CONFIG_DIR / f"{source_agent}.yaml"
        if not src_path.exists():
            return json.dumps({
                "error": f"Source agent not found: {source_agent}",
                "hint": "Use 'human' as source_agent for operator messages.",
            })

    tgt_path = _AGENTS_CONFIG_DIR / f"{target_agent}.yaml"
    if not tgt_path.exists():
        return json.dumps({
            "error": f"Target agent not found: {target_agent}",
            "hint": "Use agora_list_agents to see available agents.",
        })

    message_id = str(uuid.uuid4())

    await _execute(
        """INSERT INTO bus_messages
           (message_id, message_type, source_agent, target_agent,
            subject, content, correlation_id, metadata, status, created_at)
           VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, NOW())""",
        (
            message_id,
            message_type,
            source_agent,
            target_agent,
            subject,
            content,
            correlation_id,
            json.dumps(metadata or {}),
            "queued",
        ),
    )

    return json.dumps({
        "success": True,
        "message_id": message_id,
        "source": source_agent,
        "target": target_agent,
        "type": message_type,
        "status": "queued",
        "message": f"Message published: {source_agent} → {target_agent} ({message_type}). "
                   f"ID: {message_id}",
    }, indent=2)


@mcp.tool()
async def agora_broadcast(
    source_agent: str,
    subject: str,
    content: str,
    project_id: str | None = None,
    message_type: str = "notification",
) -> str:
    """Broadcast a message to multiple agents.

    Sends the same message to every agent in a project, or to all
    agents in the catalog if no project is specified. Each recipient
    gets their own copy as a separate bus message.

    Useful for announcements, status updates, or directive broadcasts
    from the human operator.

    Args:
        source_agent: The sending agent's ID (or 'human' for operator).
        subject: Brief description of the broadcast.
        content: The broadcast message body.
        project_id: Target project — all agents in this project receive
                    the message. Omit to broadcast to ALL agents.
        message_type: One of 'query', 'response', 'artifact', 'notification'.
                      Default: 'notification'.
    """

    valid_types = {"query", "response", "artifact", "notification"}
    if message_type not in valid_types:
        return json.dumps({
            "error": f"Invalid message_type: '{message_type}'",
            "valid_types": sorted(valid_types),
        })

    # Determine target agents
    if project_id:
        proj_path = _PROJECTS_CONFIG_DIR / f"{project_id}.yaml"
        proj_data = _load_yaml_file(proj_path)
        if proj_data is None:
            return json.dumps({"error": f"Project not found: {project_id}"})
        target_ids = proj_data.get("agent_ids", [])
    else:
        agents = _load_all_agent_yamls()
        target_ids = [a["agent_id"] for a in agents]

    # Exclude the sender from the broadcast
    target_ids = [tid for tid in target_ids if tid != source_agent]

    if not target_ids:
        return json.dumps({
            "success": True,
            "message": "No agents to broadcast to (empty list or sender is only member).",
            "sent_count": 0,
        })

    now = datetime.now(UTC)
    message_ids = []

    for target_id in target_ids:
        mid = str(uuid.uuid4())
        message_ids.append(mid)
        await _execute(
            """INSERT INTO bus_messages
               (message_id, message_type, source_agent, target_agent,
                subject, content, correlation_id, metadata, status, created_at)
               VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, NOW())""",
            (
                mid,
                message_type,
                source_agent,
                target_id,
                subject,
                content,
                None,
                json.dumps({"broadcast": True, "project_id": project_id}),
                "queued",
            ),
        )

    return json.dumps({
        "success": True,
        "sent_count": len(message_ids),
        "recipients": target_ids,
        "message_ids": message_ids,
        "scope": project_id or "all agents",
        "message": f"Broadcast sent to {len(target_ids)} agent(s)"
                   + (f" in project '{project_id}'" if project_id else "")
                   + ".",
    }, indent=2)


# ── Approval workflow ───────────────────────────────────────────────

@mcp.tool()
async def agora_get_pending_approvals() -> str:
    """List all bus messages awaiting human approval.

    When an agent is in supervised mode, its outbound bus messages
    are held with 'pending_approval' status until a human approves
    or rejects them. This tool shows all such held messages.
    """
    rows = await _query(
        """SELECT message_id, message_type, source_agent, target_agent,
                  subject, content, metadata, created_at
           FROM bus_messages
           WHERE status = 'pending_approval'
           ORDER BY created_at ASC"""
    )

    for row in rows:
        row["metadata"] = json.loads(row.get("metadata", "{}"))
        # Truncate long content
        content = row.get("content", "")
        if len(content) > 500:
            row["content_preview"] = content[:500] + "..."
            row["content_length"] = len(content)
            del row["content"]

    return json.dumps({
        "pending": rows,
        "count": len(rows),
        "message": f"{len(rows)} message(s) awaiting approval."
                   if rows else "No messages pending approval.",
    }, indent=2, default=str)


@mcp.tool()
async def agora_approve_message(message_id: str) -> str:
    """Approve a pending bus message for delivery.

    Transitions the message from 'pending_approval' to 'queued' status,
    making it available for the Orchestrator to deliver. Creates an
    audit trail entry recording the approval.

    Args:
        message_id: The bus message ID to approve.
    """

    # Fetch the message
    msg = await _query_one(
        "SELECT * FROM bus_messages WHERE message_id = $1",
        (message_id,),
    )
    if msg is None:
        return json.dumps({"error": f"Message not found: {message_id}"})

    if msg["status"] != "pending_approval":
        return json.dumps({
            "error": f"Message is not pending approval (status: {msg['status']})",
            "hint": "Only messages with 'pending_approval' status can be approved.",
        })

    now = datetime.now(UTC)

    # Create audit record
    audit_id = str(uuid.uuid4())
    await _execute(
        """INSERT INTO approval_audit
           (audit_id, message_id, action, original_content, reason, timestamp)
           VALUES ($1, $2, $3, $4, $5, $6)""",
        (audit_id, message_id, "approved", msg["content"], "", now),
    )

    # Transition to queued
    await _execute(
        "UPDATE bus_messages SET status = 'queued' WHERE message_id = $1",
        (message_id,),
    )

    return json.dumps({
        "success": True,
        "message_id": message_id,
        "source": msg["source_agent"],
        "target": msg["target_agent"],
        "subject": msg["subject"],
        "new_status": "queued",
        "message": f"Approved: {msg['source_agent']} → {msg['target_agent']}: "
                   f"{msg['subject']}. Message queued for delivery.",
    }, indent=2)


@mcp.tool()
async def agora_reject_message(message_id: str, reason: str = "") -> str:
    """Reject a pending bus message, preventing delivery.

    Transitions the message to 'rejected' status. The message will
    NOT be delivered to the target agent. Creates an audit trail entry.

    Args:
        message_id: The bus message ID to reject.
        reason: Optional reason for rejection (recorded in audit trail).
    """

    msg = await _query_one(
        "SELECT * FROM bus_messages WHERE message_id = $1",
        (message_id,),
    )
    if msg is None:
        return json.dumps({"error": f"Message not found: {message_id}"})

    if msg["status"] != "pending_approval":
        return json.dumps({
            "error": f"Message is not pending approval (status: {msg['status']})",
        })

    now = datetime.now(UTC)

    audit_id = str(uuid.uuid4())
    await _execute(
        """INSERT INTO approval_audit
           (audit_id, message_id, action, original_content, reason, timestamp)
           VALUES ($1, $2, $3, $4, $5, $6)""",
        (audit_id, message_id, "rejected", msg["content"], reason, now),
    )

    await _execute(
        "UPDATE bus_messages SET status = 'rejected' WHERE message_id = $1",
        (message_id,),
    )

    return json.dumps({
        "success": True,
        "message_id": message_id,
        "source": msg["source_agent"],
        "target": msg["target_agent"],
        "subject": msg["subject"],
        "new_status": "rejected",
        "reason": reason or "(no reason given)",
        "message": f"Rejected: {msg['source_agent']} → {msg['target_agent']}: "
                   f"{msg['subject']}.",
    }, indent=2)


@mcp.tool()
async def agora_edit_and_approve_message(
    message_id: str,
    new_content: str,
) -> str:
    """Edit a pending message's content, then approve it for delivery.

    Allows the human operator to modify what an agent said before
    it gets delivered to the target. Both the original and edited
    content are preserved in the audit trail.

    Args:
        message_id: The bus message ID to edit and approve.
        new_content: The replacement message content.
    """

    msg = await _query_one(
        "SELECT * FROM bus_messages WHERE message_id = $1",
        (message_id,),
    )
    if msg is None:
        return json.dumps({"error": f"Message not found: {message_id}"})

    if msg["status"] != "pending_approval":
        return json.dumps({
            "error": f"Message is not pending approval (status: {msg['status']})",
        })

    now = datetime.now(UTC)

    audit_id = str(uuid.uuid4())
    await _execute(
        """INSERT INTO approval_audit
           (audit_id, message_id, action, original_content,
            edited_content, reason, timestamp)
           VALUES ($1, $2, $3, $4, $5, $6, $7)""",
        (audit_id, message_id, "edited", msg["content"], new_content, "", now),
    )

    await _execute(
        """UPDATE bus_messages
           SET content = $1, status = 'queued'
           WHERE message_id = $2""",
        (new_content, message_id),
    )

    return json.dumps({
        "success": True,
        "message_id": message_id,
        "source": msg["source_agent"],
        "target": msg["target_agent"],
        "subject": msg["subject"],
        "new_status": "queued",
        "original_length": len(msg["content"]),
        "edited_length": len(new_content),
        "message": f"Edited & approved: {msg['source_agent']} → {msg['target_agent']}: "
                   f"{msg['subject']}. Message queued for delivery.",
    }, indent=2)


@mcp.tool()
async def agora_get_audit_trail(message_id: str) -> str:
    """Get the approval audit trail for a specific bus message.

    Shows the history of human decisions (approve, reject, edit)
    made on this message, including timestamps and any content edits.

    Args:
        message_id: The bus message ID to get the audit trail for.
    """
    rows = await _query(
        """SELECT * FROM approval_audit
           WHERE message_id = $1
           ORDER BY timestamp ASC""",
        (message_id,),
    )

    if not rows:
        return json.dumps({
            "message_id": message_id,
            "audit_entries": [],
            "count": 0,
            "message": "No audit trail found for this message.",
        }, indent=2)

    # Clean up for display
    for row in rows:
        orig = row.get("original_content", "")
        if len(orig) > 300:
            row["original_content"] = orig[:300] + "..."
        edited = row.get("edited_content")
        if edited and len(edited) > 300:
            row["edited_content"] = edited[:300] + "..."

    return json.dumps({
        "message_id": message_id,
        "audit_entries": rows,
        "count": len(rows),
    }, indent=2, default=str)


# ═══════════════════════════════════════════════════════════════════
# MCP Tools — Local Task Delegation
# ═══════════════════════════════════════════════════════════════════

@mcp.tool()
async def agora_list_local_tasks(
    status: str = "",
    agent_id: str = "",
    limit: int = 20,
) -> str:
    """List delegated local LLM tasks.

    Returns recent local tasks with their status, requesting agent,
    type, model, and timing information.

    Args:
        status: Filter by status (pending/running/completed/failed/delivered). Empty = all.
        agent_id: Filter by requesting agent ID. Empty = all agents.
        limit: Maximum number of tasks to return (default: 20).
    """
    pool = await _get_pool()
    async with pool.acquire() as conn:
        conditions = []
        params = []
        idx = 1

        if status:
            conditions.append(f"status = ${idx}")
            params.append(status)
            idx += 1
        if agent_id:
            conditions.append(f"requesting_agent = ${idx}")
            params.append(agent_id)
            idx += 1

        where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        params.append(limit)

        rows = await conn.fetch(
            f"SELECT * FROM local_tasks {where} ORDER BY created_at DESC LIMIT ${idx}",
            *params,
        )

    tasks = []
    for row in rows:
        elapsed = None
        if row["started_at"] and row["completed_at"]:
            elapsed = (row["completed_at"] - row["started_at"]).total_seconds()
        tasks.append({
            "task_id": row["task_id"],
            "requesting_agent": row["requesting_agent"],
            "task_type": row["task_type"],
            "status": row["status"],
            "model": row["model"] or None,
            "prompt_preview": row["prompt"][:100] + ("..." if len(row["prompt"]) > 100 else ""),
            "elapsed_seconds": elapsed,
            "created_at": str(row["created_at"]),
        })

    return json.dumps({"tasks": tasks, "count": len(tasks)}, indent=2, default=str)


@mcp.tool()
async def agora_get_local_task(task_id: str) -> str:
    """Get full details of a specific local task.

    Returns the complete task record including the full prompt,
    result, error details, and all timestamps.

    Args:
        task_id: The task ID (supports prefix matching).
    """
    pool = await _get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT * FROM local_tasks WHERE task_id LIKE $1 ORDER BY created_at DESC LIMIT 1",
            f"{task_id}%",
        )

    if not row:
        return json.dumps({"error": f"No task found matching '{task_id}'"})

    result = dict(row)
    # Parse JSON metadata
    if isinstance(result.get("metadata"), str):
        try:
            result["metadata"] = json.loads(result["metadata"])
        except (json.JSONDecodeError, TypeError):
            pass

    return json.dumps(result, indent=2, default=str)


@mcp.tool()
async def agora_local_task_stats() -> str:
    """Get summary statistics for the local task delegation system.

    Returns counts by status and per-agent breakdowns.
    """
    pool = await _get_pool()
    async with pool.acquire() as conn:
        # Counts by status
        status_rows = await conn.fetch(
            "SELECT status, COUNT(*) as count FROM local_tasks GROUP BY status",
        )
        by_status = {row["status"]: row["count"] for row in status_rows}

        # Per-agent counts
        agent_rows = await conn.fetch(
            """SELECT requesting_agent, COUNT(*) as total,
                      SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) as completed,
                      SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) as failed
               FROM local_tasks
               GROUP BY requesting_agent
               ORDER BY total DESC""",
        )
        by_agent = [dict(r) for r in agent_rows]

        total = sum(by_status.values())

    return json.dumps({
        "total_tasks": total,
        "by_status": by_status,
        "by_agent": by_agent,
    }, indent=2, default=str)


# ═══════════════════════════════════════════════════════════════════
# Entry point
# ═══════════════════════════════════════════════════════════════════

def main():
    """Run the Agora Admin MCP server (stdio transport)."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
    )
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
