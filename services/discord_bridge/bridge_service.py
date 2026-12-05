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
Agora Discord Bridge — Main Service

Persistent systemd service. Two async components share one event loop:
  1. discord.py bot  — gateway websocket, listens for tester messages
  2. FastAPI/uvicorn — REST API on port 7700 for outbound agent messages

Inbound:  tester posts in thread → lookup agent → POST to Agora bus as 'query'
Outbound: agent calls MCP tool → MCP POSTs to bridge_api → bot.send()
"""

import asyncio
import logging
import sys

import discord
import uvicorn
from dotenv import load_dotenv

from .bridge_api import create_bridge_api
from .config import load_config
from .db import BridgeDB

logging.basicConfig(
    stream=sys.stderr, level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("discord_bridge")


class BridgeBot(discord.Client):
    """Routes inbound tester Discord messages to the Agora message bus."""

    def __init__(self, db: BridgeDB, config, **kwargs):
        intents = discord.Intents.default()
        intents.message_content = True
        intents.guilds = True
        intents.guild_messages = True
        super().__init__(intents=intents, **kwargs)
        self.db = db
        self.config = config

    async def setup_hook(self) -> None:
        pass  # reserved for future setup

    async def on_ready(self):
        logger.info("Bridge bot ready — %s (ID: %s)", self.user, self.user.id)
        guild = self.get_guild(self.config.discord_server_id)
        if guild:
            logger.info("Connected to guild: %s", guild.name)
        else:
            logger.warning("Guild %s not found — check bot invite", self.config.discord_server_id)

    async def on_message(self, message: discord.Message):
        if message.author.bot:
            return
        if not message.guild or message.guild.id != self.config.discord_server_id:
            return
        if not isinstance(message.channel, discord.Thread):
            return

        parent_id = message.channel.parent_id
        is_feedback = parent_id == self.config.discord_tester_feedback_id
        is_bug = parent_id == self.config.discord_bug_reports_id
        if not (is_feedback or is_bug):
            return

        entry = await self.db.lookup_thread(message.channel.id)

        if entry is None:
            logger.warning("Unrouted message in thread %s from %s", message.channel.id, message.author)
            em = self.get_channel(self.config.discord_em_commands_id)
            if em:
                await em.send(
                    f"⚠️ **Unrouted tester message** — no active session for "
                    f"<#{message.channel.id}> (from <@{message.author.id}>).\n"
                    f"Preview: {message.content[:200]}"
                )
            return

        await self._route_to_agora(message, entry, is_bug_report=is_bug)

    async def _route_to_agora(self, message: discord.Message, entry, is_bug_report: bool) -> None:
        tag = "[BUG REPORT] " if is_bug_report else ""
        content = (
            f"[Discord Tester Message — {entry.product} {entry.version}]\n"
            f"{tag}From: {message.author.display_name} (@{message.author.name})\n"
            f"Discord user ID: {message.author.id}\n"
            f"Thread: {message.channel.name} (ID: {message.channel.id})\n\n"
            f"{message.content}"
        )
        metadata = {
            "discord_thread_id": str(message.channel.id),
            "discord_message_id": str(message.id),
            "discord_author_id": str(message.author.id),
            "discord_author_name": message.author.display_name,
            "product": entry.product,
            "version": entry.version,
            "is_bug_report": is_bug_report,
        }
        try:
            # V1: Direct DB write into Agora bus_messages table.
            # V2 (future): Replace with POST to Agora REST API for multi-node deployments.
            await self.db.publish_to_bus(
                source_agent="discord-bridge",
                target_agent=entry.agent_id,
                subject=f"Tester feedback — {entry.product} {entry.version}",
                content=content,
                metadata=metadata,
                message_type="query",
            )
            logger.info("Routed %s → agent %s", message.author.name, entry.agent_id)
        except Exception as e:
            logger.error("Failed to write to Agora bus: %s", e)
            try:
                await message.add_reaction("⚠️")
                await message.reply(
                    "Your message was received but routing failed internally. The team will follow up."
                )
            except discord.DiscordException:
                pass


async def main():
    load_dotenv()
    config = load_config()

    db = BridgeDB(config.agora_db_url)
    await db.connect()

    bot = BridgeBot(db=db, config=config)
    api = create_bridge_api(bot=bot, db=db, config=config)

    uvicorn_config = uvicorn.Config(
        app=api, host=config.bridge_api_host,
        port=config.bridge_api_port, log_level="warning", access_log=False,
    )
    server = uvicorn.Server(uvicorn_config)

    logger.info("Starting Discord bridge (API on %s:%s)", config.bridge_api_host, config.bridge_api_port)
    try:
        async with asyncio.TaskGroup() as tg:
            tg.create_task(bot.start(config.discord_bot_token))
            tg.create_task(server.serve())
    except* KeyboardInterrupt:
        pass
    finally:
        logger.info("Shutting down")
        await bot.close()
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
