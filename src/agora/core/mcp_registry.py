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

"""MCP Server Registry — central catalog of reusable MCP server templates.

Provides CRUD operations for MCP server entries and a test-connection
facility that spawns the server, checks for tool advertisements, and
reports pass/fail.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from pathlib import Path
import threading

from agora.core.database import Database
from agora.core.models import MCPRegistryEntry, MCPServerConfig

logger = logging.getLogger(__name__)

# ${VAR} references in a config value, resolved from os.environ.
_ENV_VAR_RE = re.compile(r"\$\{(\w+)\}")


def launch_defaults() -> dict[str, str]:
    """Fallback values for ``${VAR}`` references in stdio command/args.

    ``AGORA_HOME`` resolves to ``$AGORA_PROJECT_ROOT`` when set, else the
    checkout this package is installed from (editable installs), so
    shipped agent configs need no machine-specific absolute paths.
    """
    import os

    root = os.environ.get("AGORA_PROJECT_ROOT") or str(
        Path(__file__).resolve().parents[3]
    )
    return {"AGORA_HOME": root}


def expand_env_vars(
    value: str,
    *,
    strict: bool,
    label: str = "",
    defaults: dict[str, str] | None = None,
) -> str:
    """Expand ``${VAR}`` references in ``value`` from ``os.environ``.

    When ``strict`` (used for url resolution), an unresolved ``${VAR}``
    raises ``ValueError`` naming the offenders — so a misconfigured
    server fails loudly at connect rather than silently dialing a
    literal ``${VAR}`` URL. When not strict (subprocess env merge),
    unresolved references are left as-is, matching the historical
    behaviour.
    """
    import os

    unresolved: list[str] = []

    def _sub(m: re.Match) -> str:
        name = m.group(1)
        got = os.environ.get(name)
        if got is None and defaults:
            got = defaults.get(name)
        if got is None:
            unresolved.append(name)
            return m.group(0)
        return got

    result = _ENV_VAR_RE.sub(_sub, value)
    if strict and unresolved:
        where = f" in {label}" if label else ""
        raise ValueError(
            f"Unresolved environment variable(s){where}: "
            f"{', '.join(unresolved)}"
        )
    return result


class MCPRegistry:
    """Manage the central MCP server registry.

    Usage:
        registry = MCPRegistry(db)
        await registry.add(entry)
        entries = await registry.list_all()
        result = await registry.test_server(entry)
    """

    def __init__(self, db: Database) -> None:
        self._db = db

    # ── CRUD ────────────────────────────────────────────────────────

    async def add(self, entry: MCPRegistryEntry) -> None:
        """Add a new MCP server to the registry."""
        await self._db.execute(
            """INSERT INTO mcp_registry
               (registry_id, name, description, command, args, env,
                transport, url)
               VALUES ($1, $2, $3, $4, $5, $6, $7, $8)""",
            entry.registry_id,
            entry.name,
            entry.description,
            entry.command,
            json.dumps(entry.args),
            json.dumps(entry.env),
            entry.transport,
            entry.url,
        )
        logger.info("Added MCP registry entry: %s", entry.registry_id)

    async def update(self, entry: MCPRegistryEntry) -> None:
        """Update an existing registry entry."""
        await self._db.execute(
            """UPDATE mcp_registry
               SET name = $1, description = $2, command = $3, args = $4,
                   env = $5, transport = $6, url = $7, updated_at = NOW()
               WHERE registry_id = $8""",
            entry.name,
            entry.description,
            entry.command,
            json.dumps(entry.args),
            json.dumps(entry.env),
            entry.transport,
            entry.url,
            entry.registry_id,
        )
        logger.info("Updated MCP registry entry: %s", entry.registry_id)

    async def remove(self, registry_id: str) -> None:
        """Remove an entry from the registry."""
        await self._db.execute(
            "DELETE FROM mcp_registry WHERE registry_id = $1",
            registry_id,
        )
        logger.info("Removed MCP registry entry: %s", registry_id)

    async def get(self, registry_id: str) -> MCPRegistryEntry | None:
        """Get a single registry entry by ID."""
        row = await self._db.fetchrow(
            "SELECT * FROM mcp_registry WHERE registry_id = $1",
            registry_id,
        )
        if row is None:
            return None
        return self._row_to_entry(row)

    async def list_all(self) -> list[MCPRegistryEntry]:
        """List all registry entries, sorted by name."""
        rows = await self._db.fetch("SELECT * FROM mcp_registry ORDER BY name")
        return [self._row_to_entry(row) for row in rows]

    # ── Conversion helpers ──────────────────────────────────────────

    def to_server_config(
        self,
        entry: MCPRegistryEntry,
        arg_overrides: list[str] | None = None,
        env_overrides: dict[str, str] | None = None,
        url_override: str | None = None,
    ) -> MCPServerConfig:
        """Convert a registry entry to an MCPServerConfig.

        If overrides are provided, they replace the defaults entirely.
        ``url_override`` lets a per-agent assignment point an http/sse
        server at a different endpoint than the registry default (e.g. a
        non-default port).
        """
        return MCPServerConfig(
            name=entry.registry_id,
            command=entry.command,
            args=arg_overrides if arg_overrides is not None else list(entry.args),
            env=env_overrides if env_overrides is not None else dict(entry.env),
            transport=entry.transport,
            url=url_override if url_override is not None else entry.url,
        )

    @staticmethod
    def generate_id(name: str) -> str:
        """Generate a registry_id slug from a display name."""
        slug = name.strip().lower()
        slug = re.sub(r'[^a-z0-9]+', '-', slug)
        return slug.strip('-')

    # ── Test connection ─────────────────────────────────────────────

    async def test_server(
        self,
        entry: MCPRegistryEntry,
        arg_overrides: list[str] | None = None,
        timeout: float = 30.0,
        url_override: str | None = None,
    ) -> dict:
        """Test an MCP server by connecting and listing its tools.

        stdio servers are spawned as a subprocess; http/sse servers are
        dialed with the SDK client. Under QtAsyncio (no subprocess_exec,
        and httpx-under-Qt is a landmine) the whole test runs on a
        temporary background SelectorEventLoop thread.

        Returns a dict with:
            success: bool
            tools: list[str]  (tool names discovered)
            message: str      (human-readable result)
            elapsed: float    (seconds)
        """
        if entry.transport in ("http", "sse"):
            def _factory():
                return self._test_url_impl(entry, url_override, timeout)
        else:
            def _factory():
                return self._test_server_impl(entry, arg_overrides, timeout)

        if self._needs_background_loop():
            return await self._dispatch_on_bg(_factory)
        return await _factory()

    @staticmethod
    def _needs_background_loop() -> bool:
        """Detect if we're on QtAsyncio (no subprocess support)."""
        try:
            loop = asyncio.get_running_loop()
            return type(loop).__name__ == "QAsyncioEventLoop"
        except RuntimeError:
            return False

    async def _dispatch_on_bg(self, coro_factory) -> dict:
        """Run a test coroutine on a temporary background thread with a
        SelectorEventLoop — needed under QtAsyncio for both subprocess
        spawning (stdio) and httpx (http/sse)."""
        bg_loop = asyncio.SelectorEventLoop()

        def _run():
            asyncio.set_event_loop_policy(asyncio.DefaultEventLoopPolicy())
            asyncio.set_event_loop(bg_loop)
            bg_loop.run_forever()

        thread = threading.Thread(target=_run, daemon=True, name="mcp-test")
        thread.start()

        try:
            future = asyncio.run_coroutine_threadsafe(coro_factory(), bg_loop)
            return await asyncio.wrap_future(future)
        finally:
            # Give the loop a moment to process pending transport cleanup
            # callbacks before stopping it. Without this, subprocess pipe
            # __del__ fires after the loop closes, producing noisy but
            # harmless "Event loop is closed" GC warnings.
            cleanup = asyncio.run_coroutine_threadsafe(
                asyncio.sleep(0.5), bg_loop
            )
            try:
                cleanup.result(timeout=2)
            except Exception:
                pass
            bg_loop.call_soon_threadsafe(bg_loop.stop)
            thread.join(timeout=5)

    async def _test_server_impl(
        self,
        entry: MCPRegistryEntry,
        arg_overrides: list[str] | None = None,
        timeout: float = 15.0,
    ) -> dict:
        """Actually spawn and test the MCP server (runs on a subprocess-capable loop)."""
        import os
        import time

        args = arg_overrides if arg_overrides is not None else entry.args
        cmd = [entry.command] + args

        # Merge entry env on top of the current process environment so that
        # PATH, NODE_PATH, HOME etc. are all available to the subprocess.
        # Without this, npx and other tools cannot locate their runtimes.
        merged_env = {**os.environ}
        if entry.env:
            merged_env.update(entry.env)

        start = time.monotonic()
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=merged_env,
            )

            # Send MCP initialize request
            init_request = json.dumps({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "agora-test", "version": "1.0.0"},
                },
            })
            proc.stdin.write(init_request.encode() + b"\n")
            await proc.stdin.drain()

            # Read response with timeout.
            # Some servers (e.g. mcp-discord) emit log/notification messages
            # BEFORE the initialize response. We skip any line that looks like
            # a server notification (has "method" but no "id") and keep reading
            # until we get an actual response or hit the timeout.
            tools = []
            message = ""
            stderr_text = ""
            response = None
            try:
                for _ in range(20):  # read at most 20 lines
                    raw = await asyncio.wait_for(
                        proc.stdout.readline(), timeout=timeout
                    )
                    if not raw:
                        break
                    line = raw.decode().strip()
                    if not line:
                        continue
                    try:
                        candidate = json.loads(line)
                    except json.JSONDecodeError:
                        # Non-JSON output — probably a startup log line
                        continue
                    if "method" in candidate and "id" not in candidate:
                        # Server notification (log, progress, etc.) — skip
                        continue
                    # Got a proper response
                    response = candidate
                    break

                if response is None:
                    # No response received — check stderr
                    try:
                        stderr_raw = await asyncio.wait_for(
                            proc.stderr.read(2048), timeout=2.0
                        )
                        stderr_text = stderr_raw.decode(errors="replace").strip()
                    except Exception:
                        pass
                    message = "No valid initialize response" + (
                        f" — stderr: {stderr_text[:400]}" if stderr_text else ""
                    )
                elif "result" in response:
                    # Send tools/list request
                    tools_request = json.dumps({
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/list",
                        "params": {},
                    })
                    proc.stdin.write(tools_request.encode() + b"\n")
                    await proc.stdin.drain()

                    # Read tools/list response (also skip notifications)
                    for _ in range(20):
                        raw2 = await asyncio.wait_for(
                            proc.stdout.readline(), timeout=10.0
                        )
                        if not raw2:
                            break
                        line2 = raw2.decode().strip()
                        if not line2:
                            continue
                        try:
                            resp2 = json.loads(line2)
                        except json.JSONDecodeError:
                            continue
                        if "method" in resp2 and "id" not in resp2:
                            continue
                        tool_list = resp2.get("result", {}).get("tools", [])
                        tools = [t.get("name", "?") for t in tool_list]
                        message = f"OK — {len(tools)} tool(s) available"
                        break
                    else:
                        message = "Initialized but no tools/list response"
                elif "error" in response:
                    err = response["error"]
                    message = f"Server error: {err.get('message', str(err))}"
                else:
                    message = f"Unexpected response shape: {str(response)[:200]}"

            except asyncio.TimeoutError:
                try:
                    stderr_raw = await asyncio.wait_for(
                        proc.stderr.read(2048), timeout=1.0
                    )
                    stderr_text = stderr_raw.decode(errors="replace").strip()
                except Exception:
                    pass
                message = f"Timeout after {timeout}s" + (
                    f" — stderr: {stderr_text[:300]}" if stderr_text else ""
                )

            # Clean up
            try:
                proc.terminate()
                await asyncio.wait_for(proc.wait(), timeout=3.0)
            except Exception:
                proc.kill()

            elapsed = time.monotonic() - start
            success = len(tools) > 0 or "successfully" in message

            return {
                "success": success,
                "tools": tools,
                "message": message,
                "elapsed": round(elapsed, 2),
            }

        except FileNotFoundError:
            elapsed = time.monotonic() - start
            return {
                "success": False,
                "tools": [],
                "message": f"Command not found: {entry.command}",
                "elapsed": round(elapsed, 2),
            }
        except Exception as e:
            elapsed = time.monotonic() - start
            return {
                "success": False,
                "tools": [],
                "message": f"Error: {e}",
                "elapsed": round(elapsed, 2),
            }

    async def _test_url_impl(
        self,
        entry: MCPRegistryEntry,
        url_override: str | None,
        timeout: float,
    ) -> dict:
        """Connect to an http/sse MCP server via the SDK client and list
        its tools. A server that is simply down (e.g. GUI closed) yields
        a truthful ``success=False`` with a helpful message — not a false
        FAIL from spawning an empty command."""
        import time
        from contextlib import AsyncExitStack

        from mcp import ClientSession
        from mcp.client.sse import sse_client
        from mcp.client.streamable_http import streamablehttp_client

        raw_url = url_override if url_override is not None else (entry.url or "")
        try:
            url = expand_env_vars(
                raw_url, strict=True, label=f"{entry.registry_id!r} url",
            )
        except ValueError as exc:
            return {
                "success": False, "tools": [],
                "message": str(exc), "elapsed": 0.0,
            }

        start = time.monotonic()
        try:
            async with AsyncExitStack() as stack:
                if entry.transport == "http":
                    read, write, _ = await stack.enter_async_context(
                        streamablehttp_client(url)
                    )
                else:  # sse
                    read, write = await stack.enter_async_context(
                        sse_client(url)
                    )
                session = await stack.enter_async_context(
                    ClientSession(read, write)
                )
                await asyncio.wait_for(session.initialize(), timeout=timeout)
                result = await asyncio.wait_for(
                    session.list_tools(), timeout=timeout
                )
                tools = [t.name for t in result.tools]
            return {
                "success": True,
                "tools": tools,
                "message": f"OK — {len(tools)} tool(s) at {url}",
                "elapsed": round(time.monotonic() - start, 2),
            }
        except Exception as exc:
            return {
                "success": False,
                "tools": [],
                "message": (
                    f"Could not reach {url} (is the GUI running?): {exc}"
                ),
                "elapsed": round(time.monotonic() - start, 2),
            }

    # ── Internal ────────────────────────────────────────────────────

    @staticmethod
    def _row_to_entry(row) -> MCPRegistryEntry:
        return MCPRegistryEntry(
            registry_id=row["registry_id"],
            name=row["name"],
            description=row["description"],
            # Old rows predate the url column being nullable; a NULL
            # command becomes "" so the model validator (stdio needs a
            # command) still holds for legacy stdio rows.
            command=row["command"] or "",
            args=json.loads(row["args"]),
            env=json.loads(row["env"]),
            transport=row["transport"],
            url=row["url"],
        )
