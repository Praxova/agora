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

"""
Agora Discord Bridge — MCP Server (stdio)

FastMCP server giving Agora agents Discord interaction tools.
Talks to the bridge service REST API at localhost:7700.
"""

import json
import logging
import os
import sys
from datetime import datetime
from typing import Optional

import httpx
from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, Field, ConfigDict

logging.basicConfig(stream=sys.stderr, level=logging.WARNING)
logger = logging.getLogger("discord_bridge_mcp")

BRIDGE_API_URL = os.environ.get("BRIDGE_API_URL", "http://127.0.0.1:7700")
DISCORD_SERVER_ID = int(os.environ.get("DISCORD_SERVER_ID", "0"))
DISCORD_BUILDS_ID = int(os.environ.get("DISCORD_BUILDS_ID", "0"))

mcp = FastMCP("discord_bridge_mcp")


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url=BRIDGE_API_URL, timeout=15.0)


def _err(e: Exception) -> str:
    if isinstance(e, httpx.ConnectError):
        return "Error: Cannot reach Discord bridge service at localhost:7700. Run: systemctl status discord-bridge"
    if isinstance(e, httpx.HTTPStatusError):
        return f"Error: Bridge API returned {e.response.status_code}: {e.response.text}"
    if isinstance(e, httpx.TimeoutException):
        return "Error: Bridge API request timed out."
    return f"Error: {type(e).__name__}: {e}"


# --- Input models ---

class StartSessionInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    agent_id: str = Field(..., description="Your Agora agent ID (e.g. 'my-product-engineer')")
    product: str = Field(..., description="Product name (e.g. 'MyProduct')", max_length=50)
    version: str = Field(..., description="Version string (e.g. 'v1.1-beta')", max_length=30)
    install_url: str = Field(..., description="URL for testers to install the build")
    test_instructions: str = Field(..., description="Plain-English instructions for testers", max_length=1500)
    tester_discord_ids: list[int] = Field(default_factory=list, description="Discord user IDs to mention")


class SendMsgInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    thread_id: int = Field(..., description="Discord thread ID from discord_start_test_session")
    message: str = Field(..., description="Message text (max 2000 chars)", max_length=2000)
    mention_user_id: Optional[int] = Field(default=None, description="Discord user ID to @mention")


class GetMsgsInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    thread_id: int = Field(..., description="Discord thread ID to read")
    limit: int = Field(default=20, ge=1, le=100)
    after_message_id: Optional[int] = Field(default=None, description="Pagination cursor — only return messages after this ID")


class PostBuildInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    product: str = Field(..., max_length=50)
    version: str = Field(..., max_length=30)
    branch: str = Field(..., description="Git branch name (e.g. 'beta')", max_length=100)
    install_url: str
    changelog: str = Field(..., max_length=1000)
    test_focus: list[str] = Field(default_factory=list)


class CloseSessionInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    thread_id: int
    summary: str = Field(..., max_length=1000)
    issues_found: list[str] = Field(default_factory=list)
    issues_resolved: list[str] = Field(default_factory=list)


class ListSessionsInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    agent_id: Optional[str] = Field(default=None, description="Filter by agent ID. Empty = all agents.")


# --- Tools ---

@mcp.tool(name="discord_start_test_session", annotations={
    "title": "Start Discord Beta Test Session",
    "readOnlyHint": False, "destructiveHint": False,
    "idempotentHint": False, "openWorldHint": True,
})
async def discord_start_test_session(params: StartSessionInput) -> str:
    """
    Create a Discord thread for a beta test session and register it in the routing table.

    Creates a thread in #em-commands, mentions testers, posts install URL and
    test instructions. Also posts to #builds. Returns thread_id for follow-up calls.

    Args:
        params (StartSessionInput): agent_id, product, version, install_url,
            test_instructions, tester_discord_ids

    Returns:
        str: JSON with thread_id, thread_url, confirmation message
    """
    opening = (
        f"**Install:** {params.install_url}\n\n"
        f"**Test Instructions:**\n{params.test_instructions}\n\n"
        f"Post feedback, questions, and bugs here. Bug reports also welcome in #bug-reports."
    )
    payload = {
        "agent_id": params.agent_id, "product": params.product, "version": params.version,
        "thread_name": f"{params.product} {params.version} Beta Test",
        "opening_message": opening, "tester_discord_ids": params.tester_discord_ids,
    }
    try:
        async with _client() as c:
            resp = await c.post("/create_thread", json=payload)
            resp.raise_for_status()
            result = resp.json()

            # Also announce in #builds
            build_msg = (
                f"🚀 **{params.product} {params.version}** — Beta Test Started\n"
                f"**Install:** {params.install_url}"
            )
            await c.post("/send", json={"channel_id": DISCORD_BUILDS_ID, "message": build_msg})

        return json.dumps({
            "success": True, "thread_id": result["thread_id"],
            "thread_url": result["thread_url"],
            "message": f"Test session created. Use thread_id {result['thread_id']} for discord_send_message.",
        }, indent=2)
    except Exception as e:
        return _err(e)


@mcp.tool(name="discord_send_message", annotations={
    "title": "Send Message to Discord Thread",
    "readOnlyHint": False, "destructiveHint": False,
    "idempotentHint": False, "openWorldHint": True,
})
async def discord_send_message(params: SendMsgInput) -> str:
    """
    Post a message to a Discord test session thread.

    Use to respond to tester feedback, ask follow-up questions, or send updates.
    When responding to a specific tester, pass their Discord user ID as mention_user_id.

    Args:
        params (SendMsgInput): thread_id, message, mention_user_id (optional)

    Returns:
        str: JSON with message_id and timestamp
    """
    try:
        async with _client() as c:
            resp = await c.post("/send", json={
                "thread_id": params.thread_id,
                "message": params.message,
                "mention_user_id": params.mention_user_id,
            })
            resp.raise_for_status()
            return json.dumps({"success": True, **resp.json()}, indent=2)
    except Exception as e:
        return _err(e)


@mcp.tool(name="discord_get_messages", annotations={
    "title": "Read Messages from Discord Thread",
    "readOnlyHint": True, "destructiveHint": False,
    "idempotentHint": True, "openWorldHint": True,
})
async def discord_get_messages(params: GetMsgsInput) -> str:
    """
    Read recent messages from a Discord test session thread.

    Use on startup to catch up on feedback that arrived while the agent
    was inactive, or to review history before responding.

    Args:
        params (GetMsgsInput): thread_id, limit (default 20), after_message_id (optional)

    Returns:
        str: JSON with messages array (author, content, timestamp, is_bot)
    """
    query: dict = {"thread_id": params.thread_id, "limit": params.limit}
    if params.after_message_id:
        query["after_message_id"] = params.after_message_id
    try:
        async with _client() as c:
            resp = await c.get("/messages", params=query)
            resp.raise_for_status()
            msgs = resp.json()
        return json.dumps({"thread_id": params.thread_id, "count": len(msgs), "messages": msgs}, indent=2)
    except Exception as e:
        return _err(e)


@mcp.tool(name="discord_post_build", annotations={
    "title": "Post Build Announcement to Discord",
    "readOnlyHint": False, "destructiveHint": False,
    "idempotentHint": False, "openWorldHint": True,
})
async def discord_post_build(params: PostBuildInput) -> str:
    """
    Post a formatted build announcement to the #builds Discord channel.

    Use when pushing a new beta build. Includes version, changelog,
    install URL, and test focus areas.

    Args:
        params (PostBuildInput): product, version, branch, install_url, changelog, test_focus

    Returns:
        str: JSON with message_id confirming post
    """
    focus = "\n".join(f"• {f}" for f in params.test_focus) if params.test_focus else "General testing"
    message = (
        f"🚀 **{params.product} {params.version}** — New Beta Build\n"
        f"Branch: `{params.branch}`  |  **Install:** {params.install_url}\n\n"
        f"**What's new:**\n{params.changelog}\n\n"
        f"**Test focus:**\n{focus}"
    )
    try:
        async with _client() as c:
            resp = await c.post("/send", json={"channel_id": DISCORD_BUILDS_ID, "message": message})
            resp.raise_for_status()
            return json.dumps({"success": True, **resp.json()}, indent=2)
    except Exception as e:
        return _err(e)


@mcp.tool(name="discord_close_test_session", annotations={
    "title": "Close Discord Test Session",
    "readOnlyHint": False, "destructiveHint": True,
    "idempotentHint": False, "openWorldHint": True,
})
async def discord_close_test_session(params: CloseSessionInput) -> str:
    """
    Close a beta test session: post summary, archive thread, remove routing entry.

    After this call the thread is archived and locked. Tester messages will
    no longer route to the agent.

    Args:
        params (CloseSessionInput): thread_id, summary, issues_found, issues_resolved

    Returns:
        str: JSON confirming closure
    """
    found = "\n".join(f"• {i}" for i in params.issues_found) or "None"
    resolved = "\n".join(f"• {i}" for i in params.issues_resolved) or "None"
    closing = (
        f"**Test Session Complete — {datetime.utcnow().strftime('%Y-%m-%d')}**\n\n"
        f"{params.summary}\n\n"
        f"**Issues Found:**\n{found}\n\n**Issues Resolved:**\n{resolved}\n\n"
        f"_This thread is now archived. Thank you for testing!_ 🙏"
    )
    try:
        async with _client() as c:
            resp = await c.post("/close_thread", json={"thread_id": params.thread_id, "closing_message": closing})
            resp.raise_for_status()
            return json.dumps({"success": True, **resp.json()}, indent=2)
    except Exception as e:
        return _err(e)


@mcp.tool(name="discord_list_active_sessions", annotations={
    "title": "List Active Discord Test Sessions",
    "readOnlyHint": True, "destructiveHint": False,
    "idempotentHint": True, "openWorldHint": False,
})
async def discord_list_active_sessions(params: ListSessionsInput) -> str:
    """
    List active Discord test sessions, optionally filtered by agent.

    Use on startup to check for open threads needing attention,
    or to find a thread_id for an ongoing session.

    Args:
        params (ListSessionsInput): agent_id (optional — empty returns all agents)

    Returns:
        str: JSON list of sessions with thread_id, product, version, thread_url
    """
    query: dict = {}
    if params.agent_id:
        query["agent_id"] = params.agent_id
    try:
        async with _client() as c:
            resp = await c.get("/threads", params=query)
            resp.raise_for_status()
            sessions = resp.json()
        return json.dumps({"count": len(sessions), "sessions": sessions}, indent=2)
    except Exception as e:
        return _err(e)


if __name__ == "__main__":
    mcp.run()
