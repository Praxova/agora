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
Agora Discord Bridge — REST API layer (port 7700).

Accepts outbound requests from the MCP server, forwards them to the
running discord.py bot. Imported and run by bridge_service.py — NOT
a standalone process. Bot and FastAPI share the same event loop.
"""

import logging
from datetime import datetime
from typing import Optional

import discord
from fastapi import FastAPI, HTTPException

from .db import BridgeDB
from .models import (
    ActiveSession, CloseThreadRequest, CreateThreadRequest,
    CreateThreadResponse, RoutingEntry, SendMessageRequest, SendMessageResponse,
)

logger = logging.getLogger(__name__)


def create_bridge_api(bot: discord.Client, db: BridgeDB, config) -> FastAPI:
    """Factory that creates the FastAPI app wired to the live discord.py bot."""

    app = FastAPI(title="Agora Discord Bridge API", version="1.0.0")

    def _thread_url(thread_id: int, channel_id: int) -> str:
        return f"https://discord.com/channels/{config.discord_server_id}/{channel_id}/{thread_id}"

    async def _resolve_target(thread_id: Optional[int], channel_id: Optional[int]):
        target_id = thread_id or channel_id
        if not target_id:
            raise HTTPException(status_code=400, detail="Either thread_id or channel_id is required")
        target = bot.get_channel(target_id)
        if target is None:
            raise HTTPException(status_code=404, detail=f"Channel/thread {target_id} not found in bot cache")
        return target

    @app.get("/health")
    async def health():
        return {"status": "ok", "bot_ready": bot.is_ready(), "bot_user": str(bot.user) if bot.user else None}

    @app.post("/send", response_model=SendMessageResponse)
    async def send_message(req: SendMessageRequest):
        target = await _resolve_target(req.thread_id, req.channel_id)
        content = f"<@{req.mention_user_id}> {req.message}" if req.mention_user_id else req.message
        try:
            msg = await target.send(content)
        except discord.DiscordException as e:
            raise HTTPException(status_code=502, detail=str(e))
        return SendMessageResponse(message_id=msg.id, timestamp=msg.created_at)

    @app.get("/messages")
    async def get_messages(thread_id: int, limit: int = 20, after_message_id: Optional[int] = None):
        thread = bot.get_channel(thread_id)
        if thread is None:
            raise HTTPException(status_code=404, detail=f"Thread {thread_id} not found")
        after = discord.Object(id=after_message_id) if after_message_id else None
        try:
            msgs = [m async for m in thread.history(limit=limit, after=after, oldest_first=False)]
        except discord.DiscordException as e:
            raise HTTPException(status_code=502, detail=str(e))
        return [
            {"message_id": m.id, "author": m.author.display_name,
             "author_id": m.author.id, "content": m.content,
             "timestamp": m.created_at.isoformat(), "is_bot": m.author.bot}
            for m in msgs
        ]

    @app.post("/create_thread", response_model=CreateThreadResponse)
    async def create_thread(req: CreateThreadRequest):
        guild = bot.get_guild(config.discord_server_id)
        if guild is None:
            raise HTTPException(status_code=404, detail="Guild not found — is the bot in this server?")
        em_channel = guild.get_channel(config.discord_em_commands_id)
        if em_channel is None:
            raise HTTPException(status_code=404, detail="#em-commands channel not found")

        mentions = " ".join(f"<@{uid}>" for uid in req.tester_discord_ids)
        opening = f"**{req.product} {req.version} — Beta Test Session**\n"
        if mentions:
            opening += f"Testers: {mentions}\n\n"
        opening += req.opening_message

        try:
            thread = await em_channel.create_thread(
                name=req.thread_name,
                type=discord.ChannelType.public_thread,
                auto_archive_duration=10080,
            )
            await thread.send(opening)
        except discord.DiscordException as e:
            raise HTTPException(status_code=502, detail=str(e))

        entry = RoutingEntry(
            thread_id=thread.id, agent_id=req.agent_id, product=req.product,
            version=req.version, channel_id=em_channel.id,
            is_bug_channel=False, created_at=datetime.utcnow(),
        )
        await db.register_thread(entry)
        logger.info("Created thread %s → agent %s (%s %s)", thread.id, req.agent_id, req.product, req.version)
        return CreateThreadResponse(thread_id=thread.id, thread_url=_thread_url(thread.id, em_channel.id))

    @app.post("/close_thread")
    async def close_thread(req: CloseThreadRequest):
        thread = bot.get_channel(req.thread_id)
        if thread is None:
            raise HTTPException(status_code=404, detail=f"Thread {req.thread_id} not found")
        try:
            await thread.send(req.closing_message)
            await thread.edit(archived=True, locked=True)
        except discord.DiscordException as e:
            raise HTTPException(status_code=502, detail=str(e))
        closed = await db.close_thread(req.thread_id)
        return {"success": True, "was_tracked": closed}

    @app.get("/threads", response_model=list[ActiveSession])
    async def list_threads(agent_id: Optional[str] = None):
        entries = await db.list_active_sessions(agent_id=agent_id)
        return [
            ActiveSession(
                thread_id=e.thread_id, thread_url=_thread_url(e.thread_id, e.channel_id),
                agent_id=e.agent_id, product=e.product, version=e.version,
                channel_id=e.channel_id, created_at=e.created_at,
            )
            for e in entries
        ]

    return app
