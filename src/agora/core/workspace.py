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

"""Workspace Manager — per-agent files and custom instructions.

Each agent gets its own workspace directory for context files.
Files under the injection threshold are included directly in the
agent's system prompt. Larger files remain accessible via MCP.

Custom instructions are stored in PostgreSQL and appended to the
agent's base system prompt (from YAML) at assembly time.
"""

from __future__ import annotations

import logging
import shutil
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path


def _now() -> datetime:
    """Return the current UTC time as a timezone-aware datetime object.

    asyncpg requires proper datetime objects, not ISO-format strings.
    """
    return datetime.now(timezone.utc)

from agora.core.config import CONTEXT_INJECT_MAX_SIZE, paths
from agora.core.database import Database

logger = logging.getLogger(__name__)

SHARED_AGENT_ID = "_shared"


@dataclass
class WorkspaceFile:
    """Metadata for a file in an agent's workspace."""

    file_id: str
    agent_id: str
    filename: str
    description: str
    inject_context: bool
    file_size: int
    created_at: str
    updated_at: str
    base_dir: Path = None  # Set by WorkspaceManager; falls back to default

    @property
    def path(self) -> Path:
        """Full path to the file on disk."""
        root = self.base_dir or paths.workspaces_dir
        return root / self.agent_id / "files" / self.filename


class WorkspaceManager:
    """Manages per-agent workspaces: files and custom instructions."""

    def __init__(self, db: Database, base_dir: Path | None = None):
        self.db = db
        self.base_dir = base_dir or paths.workspaces_dir

    def _file_path(self, agent_id: str, filename: str) -> Path:
        """Resolve the full path for a workspace file."""
        return self.base_dir / agent_id / "files" / filename

    # -----------------------------------------------------------------
    # Directory management
    # -----------------------------------------------------------------

    def ensure_workspace_dirs(self, agent_ids: list[str]) -> None:
        """Create workspace directories for all agents + shared."""
        for agent_id in [*agent_ids, SHARED_AGENT_ID]:
            d = self.base_dir / agent_id / "files"
            d.mkdir(parents=True, exist_ok=True)
        logger.info(
            "Ensured workspace dirs for %d agents", len(agent_ids)
        )

    def get_workspace_dir(self, agent_id: str) -> Path:
        """Get the workspace files directory for an agent."""
        d = self.base_dir / agent_id / "files"
        d.mkdir(parents=True, exist_ok=True)
        return d

    # -----------------------------------------------------------------
    # Custom instructions
    # -----------------------------------------------------------------

    async def get_instructions(self, agent_id: str) -> str:
        """Get custom instructions for an agent (empty string if none)."""
        row = await self.db.fetchrow(
            "SELECT instructions FROM agent_instructions WHERE agent_id = $1",
            agent_id,
        )
        return row["instructions"] if row else ""

    async def set_instructions(self, agent_id: str, instructions: str) -> None:
        """Set custom instructions for an agent."""
        now = _now()
        await self.db.execute(
            """INSERT INTO agent_instructions (agent_id, instructions, updated_at)
               VALUES ($1, $2, $3)
               ON CONFLICT(agent_id)
               DO UPDATE SET instructions = EXCLUDED.instructions,
                             updated_at = EXCLUDED.updated_at""",
            agent_id, instructions, now,
        )
        logger.info("Updated instructions for %s (%d chars)", agent_id, len(instructions))

    # -----------------------------------------------------------------
    # File management
    # -----------------------------------------------------------------

    async def add_file(
        self,
        agent_id: str,
        source_path: Path,
        description: str = "",
        inject: bool = True,
    ) -> WorkspaceFile:
        """Copy a file into an agent's workspace.

        If inject=True AND file is under the size threshold, it will be
        injected into the system prompt. Otherwise it's MCP-only.
        """
        source_path = Path(source_path)
        if not source_path.exists():
            raise FileNotFoundError(f"Source file not found: {source_path}")

        dest_dir = self.get_workspace_dir(agent_id)
        dest = dest_dir / source_path.name

        # Handle name collisions
        counter = 1
        while dest.exists():
            stem = source_path.stem
            suffix = source_path.suffix
            dest = dest_dir / f"{stem}_{counter}{suffix}"
            counter += 1

        shutil.copy2(source_path, dest)
        file_size = dest.stat().st_size

        # Auto-disable injection for large files
        if file_size > CONTEXT_INJECT_MAX_SIZE:
            inject = False
            logger.info(
                "File %s is %d bytes (> %d threshold) — MCP-only",
                dest.name, file_size, CONTEXT_INJECT_MAX_SIZE,
            )

        file_id = str(uuid.uuid4())
        now = _now()

        await self.db.execute(
            """INSERT INTO workspace_files
               (file_id, agent_id, filename, description,
                inject_context, file_size, created_at, updated_at)
               VALUES ($1, $2, $3, $4, $5, $6, $7, $8)""",
            file_id, agent_id, dest.name, description,
            inject, file_size, now, now,
        )

        wf = WorkspaceFile(
            file_id=file_id,
            agent_id=agent_id,
            filename=dest.name,
            description=description,
            inject_context=inject,
            file_size=file_size,
            created_at=now,
            updated_at=now,
            base_dir=self.base_dir,
        )
        logger.info("Added workspace file: %s → %s/%s", source_path.name, agent_id, dest.name)
        return wf

    async def create_file(
        self,
        agent_id: str,
        filename: str,
        content: str,
        description: str = "",
        inject: bool = True,
    ) -> WorkspaceFile:
        """Create a new text file directly in an agent's workspace."""
        dest_dir = self.get_workspace_dir(agent_id)
        dest = dest_dir / filename

        if dest.exists():
            raise FileExistsError(f"File already exists: {dest}")

        dest.write_text(content, encoding="utf-8")
        file_size = dest.stat().st_size

        if file_size > CONTEXT_INJECT_MAX_SIZE:
            inject = False

        file_id = str(uuid.uuid4())
        now = _now()

        await self.db.execute(
            """INSERT INTO workspace_files
               (file_id, agent_id, filename, description,
                inject_context, file_size, created_at, updated_at)
               VALUES ($1, $2, $3, $4, $5, $6, $7, $8)""",
            file_id, agent_id, filename, description,
            inject, file_size, now, now,
        )

        return WorkspaceFile(
            file_id=file_id, agent_id=agent_id, filename=filename,
            description=description, inject_context=inject,
            file_size=file_size, created_at=now, updated_at=now,
            base_dir=self.base_dir,
        )

    async def remove_file(self, file_id: str) -> None:
        """Remove a file from the workspace (disk + DB)."""
        wf = await self.get_file(file_id)
        if wf is None:
            return

        # Delete from disk
        if wf.path.exists():
            wf.path.unlink()

        # Delete from DB
        await self.db.execute(
            "DELETE FROM workspace_files WHERE file_id = $1", file_id,
        )
        logger.info("Removed workspace file: %s/%s", wf.agent_id, wf.filename)

    async def get_file(self, file_id: str) -> WorkspaceFile | None:
        """Get a single workspace file by ID."""
        row = await self.db.fetchrow(
            """SELECT file_id, agent_id, filename, description,
                      inject_context, file_size, created_at, updated_at
               FROM workspace_files WHERE file_id = $1""",
            file_id,
        )
        if row is None:
            return None
        return WorkspaceFile(
            file_id=row["file_id"], agent_id=row["agent_id"],
            filename=row["filename"], description=row["description"],
            inject_context=bool(row["inject_context"]),
            file_size=row["file_size"],
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
            base_dir=self.base_dir,
        )

    async def list_files(self, agent_id: str) -> list[WorkspaceFile]:
        """List all files in an agent's workspace."""
        rows = await self.db.fetch(
            """SELECT file_id, agent_id, filename, description,
                      inject_context, file_size, created_at, updated_at
               FROM workspace_files WHERE agent_id = $1
               ORDER BY filename""",
            agent_id,
        )
        return [
            WorkspaceFile(
                file_id=r["file_id"], agent_id=r["agent_id"],
                filename=r["filename"], description=r["description"],
                inject_context=bool(r["inject_context"]),
                file_size=r["file_size"],
                created_at=str(r["created_at"]),
                updated_at=str(r["updated_at"]),
                base_dir=self.base_dir,
            )
            for r in rows
        ]

    async def get_injectable_files(self, agent_id: str) -> list[WorkspaceFile]:
        """Get files that should be injected into the system prompt."""
        rows = await self.db.fetch(
            """SELECT file_id, agent_id, filename, description,
                      inject_context, file_size, created_at, updated_at
               FROM workspace_files
               WHERE agent_id = $1 AND inject_context = TRUE
               ORDER BY filename""",
            agent_id,
        )
        return [
            WorkspaceFile(
                file_id=r["file_id"], agent_id=r["agent_id"],
                filename=r["filename"], description=r["description"],
                inject_context=bool(r["inject_context"]),
                file_size=r["file_size"],
                created_at=str(r["created_at"]),
                updated_at=str(r["updated_at"]),
                base_dir=self.base_dir,
            )
            for r in rows
        ]

    async def toggle_inject(self, file_id: str, inject: bool) -> None:
        """Toggle whether a file is injected into the system prompt."""
        now = _now()
        await self.db.execute(
            """UPDATE workspace_files
               SET inject_context = $1, updated_at = $2
               WHERE file_id = $3""",
            inject, now, file_id,
        )

    async def update_file_description(
        self, file_id: str, description: str
    ) -> None:
        """Update a file's description."""
        now = _now()
        await self.db.execute(
            """UPDATE workspace_files
               SET description = $1, updated_at = $2
               WHERE file_id = $3""",
            description, now, file_id,
        )

    # -----------------------------------------------------------------
    # Context assembly helpers
    # -----------------------------------------------------------------

    async def build_context_prompt(self, agent_id: str) -> str:
        """Build the workspace portion of the system prompt.

        Returns a string containing:
        1. Custom instructions (if any)
        2. Injected file contents (for files under threshold)
        """
        sections: list[str] = []

        # Custom instructions
        instructions = await self.get_instructions(agent_id)
        if instructions.strip():
            sections.append("## Custom Instructions\n")
            sections.append(instructions.strip())
            sections.append("")

        # Injected files
        files = await self.get_injectable_files(agent_id)
        if files:
            sections.append("## Context Files\n")
            for wf in files:
                fpath = self._file_path(wf.agent_id, wf.filename)
                if fpath.exists():
                    try:
                        content = fpath.read_text(encoding="utf-8")
                        header = f"### {wf.filename}"
                        if wf.description:
                            header += f" — {wf.description}"
                        sections.append(header)
                        sections.append(f"```\n{content}\n```")
                        sections.append("")
                    except Exception:
                        logger.warning(
                            "Could not read workspace file: %s", fpath
                        )

        return "\n".join(sections) if sections else ""
