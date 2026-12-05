#!/usr/bin/env python3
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

"""Populate the MCP registry from the canonical server definitions.

This script re-creates the mcp_registry table contents from the known set of
MCP servers used across all Agora agents.  Run it after a database wipe to
restore the registry.

Usage:
    cd /path/to/agora
    source .venv/bin/activate
    python scripts/populate_mcp_registry.py

The script is idempotent — it skips entries that already exist.
"""

import asyncio
import json
import sys
from pathlib import Path

# ---------------------------------------------------------------------------
# Registry catalog — one entry per unique MCP server template.
# The 'args' listed here are sensible defaults.  Per-agent path overrides
# (e.g. filesystem scopes) are handled when assigning to a specific agent.
# ---------------------------------------------------------------------------
REGISTRY: list[dict] = [
    {
        "registry_id": "agora-admin",
        "name": "Agora Admin",
        "description": (
            "Agora's own MCP server.  Provides send_bus_message, agent registry "
            "queries, and platform management tools.  Required by all agents that "
            "need inter-agent communication."
        ),
        "command": "${AGORA_HOME}/.venv/bin/python",
        "args": ["-m", "agora.mcp.admin_server"],
        "env": {},
        "transport": "stdio",
    },
    {
        "registry_id": "agora-pm",
        "name": "Agora PM",
        "description": (
            "Project management MCP server.  Exposes pm_create_task, pm_move_task, "
            "pm_dashboard, and related tools for milestone/task tracking across all "
            "Praxova projects."
        ),
        "command": "${AGORA_HOME}/.venv/bin/python",
        "args": ["-m", "agora.pm.mcp_server"],
        "env": {},
        "transport": "stdio",
    },
    {
        "registry_id": "filesystem",
        "name": "Filesystem",
        "description": (
            "Standard filesystem MCP server (@modelcontextprotocol/server-filesystem). "
            "Provides read/write access to directories passed as arguments.  "
            "Override args when assigning to scope the agent's access appropriately."
        ),
        "command": "npx",
        "args": ["-y", "@modelcontextprotocol/server-filesystem"],
        "env": {},
        "transport": "stdio",
    },
    {
        "registry_id": "desktop-commander",
        "name": "Desktop Commander",
        "description": (
            "Full shell access MCP server (@wonderwhy-er/desktop-commander).  "
            "Provides bash execution, file operations, and process management.  "
            "Assign to programmers and DevOps agents; use filesystem for read-only access."
        ),
        "command": "npx",
        "args": ["@wonderwhy-er/desktop-commander@latest"],
        "env": {},
        "transport": "stdio",
    },
    {
        "registry_id": "discord",
        "name": "Discord",
        "description": (
            "Discord MCP server (mcp-discord).  Provides send message, read channel, "
            "and server management tools.  Requires DISCORD_TOKEN environment variable."
        ),
        "command": "npx",
        "args": ["-y", "mcp-discord"],
        "env": {"DISCORD_TOKEN": "${DISCORD_TOKEN}"},
        "transport": "stdio",
    },
    {
        "registry_id": "github",
        "name": "GitHub",
        "description": (
            "GitHub MCP server (@modelcontextprotocol/server-github).  Provides "
            "repository management, PR/issue CRUD, branch operations, and file access.  "
            "Requires GITHUB_PERSONAL_ACCESS_TOKEN environment variable."
        ),
        "command": "npx",
        "args": ["-y", "@modelcontextprotocol/server-github"],
        "env": {"GITHUB_PERSONAL_ACCESS_TOKEN": "${GITHUB_PERSONAL_ACCESS_TOKEN}"},
        "transport": "stdio",
    },
    {
        "registry_id": "imagegen",
        "name": "Image Generation",
        "description": (
            "DALL-E 3 image generation MCP server via wrapper script.  Saves generated "
            "images to the agent's workspace.  Requires OPENAI_API_KEY and SAVE_DIR "
            "environment variables."
        ),
        "command": "${AGORA_HOME}/scripts/imagegen-mcp-wrapper.sh",
        "args": [],
        "env": {
            "OPENAI_API_KEY": "${OPENAI_API_KEY}",
            "SAVE_DIR": "${SAVE_DIR}",
        },
        "transport": "stdio",
    },
    {
        "registry_id": "cloudflare-workers",
        "name": "Cloudflare Workers",
        "description": (
            "Cloudflare Workers MCP server via mcp-remote.  Provides deployment, "
            "KV storage, D1 database, and Workers management tools.  "
            "Used by DevOps and backend agents for Cloudflare infrastructure."
        ),
        "command": "npx",
        "args": ["mcp-remote", "https://bindings.mcp.cloudflare.com/mcp"],
        "env": {},
        "transport": "stdio",
    },
]


async def main() -> None:
    # Add src to path so we can import agora modules
    project_root = Path(__file__).parent.parent
    sys.path.insert(0, str(project_root / "src"))

    from agora.core.config import paths
    from agora.core.database import Database

    print(f"Connecting to database at {paths.database_url}...")
    db = Database(paths.database_url)
    await db.connect()
    print("Connected.\n")

    inserted = 0
    skipped = 0

    for entry in REGISTRY:
        rid = entry["registry_id"]
        existing = await db.fetchrow(
            "SELECT registry_id FROM mcp_registry WHERE registry_id = $1", rid
        )
        if existing:
            print(f"  SKIP   {rid} (already exists)")
            skipped += 1
            continue

        await db.execute(
            """INSERT INTO mcp_registry
               (registry_id, name, description, command, args, env, transport)
               VALUES ($1, $2, $3, $4, $5, $6, $7)""",
            rid,
            entry["name"],
            entry["description"],
            entry["command"],
            json.dumps(entry["args"]),
            json.dumps(entry["env"]),
            entry["transport"],
        )
        print(f"  INSERT {rid} — {entry['name']}")
        inserted += 1

    await db.close()
    print(f"\nDone. {inserted} inserted, {skipped} skipped.")

    if inserted > 0:
        print("\nOpen the Registry panel in Agora to verify.")


if __name__ == "__main__":
    asyncio.run(main())
