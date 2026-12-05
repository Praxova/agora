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

"""Adapter manager — lifecycle wiring for source adapters.

Reads ``config/adapters/*.yaml`` at startup via ``AdapterConfigLoader``,
instantiates adapters, starts MCPManager instances for adapters that
need MCP tool access (email, discord), registers pull-mode adapters in
the Dispatcher's adapter registry, and calls ``start()`` on push-mode
adapters. On shutdown, stops push-mode adapters first, then the MCP
manager instances owned by the AdapterManager (distinct from the
agent-runtime MCPManagers the Orchestrator owns).

This manager's MCPManager instances are keyed by adapter name
(``adapter-email``, ``adapter-discord``) to avoid collisions with the
Orchestrator's per-agent MCPManager registry. They are started/stopped
only by this class.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

from agora.agents.digest_adapter import DigestAdapter
from agora.agents.discord_adapter import DiscordAdapter
from agora.agents.email_adapter import EmailAdapter, LastSeenStore
from agora.agents.webhook_adapter import EndpointConfig, WebhookAdapter
from agora.core.adapter_config import AdapterConfig, AdapterConfigLoader
from agora.core.config import ADAPTERS_CONFIG_DIR
from agora.core.database import Database
from agora.core.dispatcher import Dispatcher
from agora.core.event_adapter import SourceAdapter
from agora.core.event_log import EventLog
from agora.core.models import EventPriority, MCPServerConfig
from agora.core.notification_config import load_notification_config
from agora.core.notifications import NotificationManager
from agora.mcp.manager import MCPManager

logger = logging.getLogger(__name__)


class AdapterManager:
    """Instantiates, starts, and stops all configured source adapters."""

    def __init__(
        self,
        db: Database,
        event_log: EventLog,
        dispatcher: Dispatcher,
        *,
        config_dir: Path | None = None,
        notifications: NotificationManager | None = None,
    ) -> None:
        self.db = db
        self.event_log = event_log
        self.dispatcher = dispatcher
        self.config_dir = config_dir or ADAPTERS_CONFIG_DIR
        # The digest adapter needs direct read/write access to
        # notification_log via the NotificationManager. When the
        # orchestrator is constructed with ENABLE_NOTIFICATIONS=False,
        # ``notifications`` is None and the digest branch short-
        # circuits on instantiation (logged + skipped) — other
        # adapters are unaffected.
        self._notifications = notifications

        self._adapters: dict[str, SourceAdapter] = {}
        self._mcp_managers: dict[str, MCPManager] = {}

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def load_and_start(self) -> None:
        """Load adapter configs, instantiate, register pull, start push."""
        configs = AdapterConfigLoader().load_all(self.config_dir)
        for adapter_config in configs:
            try:
                adapter = await self._instantiate(adapter_config)
            except Exception:
                logger.exception(
                    "AdapterManager: _instantiate failed for %s (%s)",
                    adapter_config.adapter_type,
                    adapter_config.source_instance,
                )
                continue
            if adapter is None:
                continue

            self._adapters[adapter.name] = adapter
            if adapter.mode == "pull":
                # Register with the dispatcher's adapter registry so the
                # "adapter:<name>" carve-out finds it. We write to the
                # private _adapters dict because Dispatcher exposes no
                # public registration method (the registry is populated
                # at construction time for tests); production wiring
                # happens after the dispatcher is already started, so we
                # have to mutate it in place here.
                self.dispatcher._adapters[adapter.name] = adapter
            elif adapter.mode == "push":
                try:
                    await adapter.start()
                except Exception:
                    logger.exception(
                        "AdapterManager: adapter.start() failed for %s",
                        adapter.name,
                    )

        count_pull = sum(
            1 for a in self._adapters.values() if a.mode == "pull"
        )
        count_push = sum(
            1 for a in self._adapters.values() if a.mode == "push"
        )
        logger.info(
            "AdapterManager: %d adapters loaded (%d pull, %d push)",
            len(self._adapters), count_pull, count_push,
        )

    async def stop(self) -> None:
        """Stop push-mode adapters and the MCPManagers this class owns.

        Pull-mode adapters need no teardown (no loop owned). Push-mode
        adapters are stopped first so they have a chance to tear down
        cleanly before their MCPManager disappears underneath them.
        """
        for name, adapter in list(self._adapters.items()):
            if adapter.mode == "push":
                try:
                    await adapter.stop()
                except Exception:
                    logger.exception(
                        "AdapterManager: error stopping adapter %s", name,
                    )

        for name, mcp in list(self._mcp_managers.items()):
            try:
                await mcp.stop()
            except Exception:
                logger.exception(
                    "AdapterManager: error stopping MCPManager "
                    "for adapter %s", name,
                )

        # Also remove pull-mode adapters from the dispatcher's registry
        # so subsequent poll events for those adapter names route to
        # ignored(adapter_not_registered) rather than a stale handle.
        for name, adapter in self._adapters.items():
            if adapter.mode == "pull":
                self.dispatcher._adapters.pop(name, None)

        self._adapters.clear()
        self._mcp_managers.clear()
        logger.info("AdapterManager stopped")

    # ------------------------------------------------------------------
    # Status
    # ------------------------------------------------------------------

    def get_status(self) -> dict[str, Any]:
        """Summary for the CLI ``agora status`` command and the dashboard."""
        return {
            "adapters": {
                name: {
                    "mode": adapter.mode,
                    "type": type(adapter).__name__,
                    "source_instance": getattr(
                        adapter, "source_instance", None,
                    ),
                }
                for name, adapter in self._adapters.items()
            },
            "mcp_managers": {
                name: mcp.get_status()
                for name, mcp in self._mcp_managers.items()
            },
        }

    # ------------------------------------------------------------------
    # Instantiation — one branch per adapter_type
    # ------------------------------------------------------------------

    async def _instantiate(
        self, config: AdapterConfig,
    ) -> SourceAdapter | None:
        atype = config.adapter_type

        if atype == "email":
            return await self._build_email(config)
        if atype == "discord":
            return await self._build_discord(config)
        if atype == "webhook":
            return await self._build_webhook(config)
        if atype == "digest":
            return await self._build_digest(config)

        logger.warning("AdapterManager: unknown adapter_type: %s", atype)
        return None

    async def _build_email(
        self, config: AdapterConfig,
    ) -> EmailAdapter | None:
        mcp_server_config = self._extract_mcp_server_config(config, "email")
        if mcp_server_config is None:
            return None

        account_id = config.settings.get("account_id")
        if not account_id:
            logger.error(
                "Email adapter for %s: settings.account_id is required "
                "(MSAL account id for the microsoft-mcp list_emails tool)",
                config.source_instance,
            )
            return None

        mcp = MCPManager(
            agent_id="adapter-email",
            servers=[mcp_server_config],
        )
        await mcp.start()
        self._mcp_managers["email"] = mcp

        store = LastSeenStore(self.db, "email")
        return EmailAdapter(
            source_instance=config.source_instance,
            account_id=account_id,
            mcp_tool_caller=mcp.call_tool,
            last_seen_store=store,
            max_messages_per_poll=int(
                config.settings.get("max_messages_per_poll", 20),
            ),
            folder=config.settings.get("folder", "inbox"),
        )

    async def _build_discord(
        self, config: AdapterConfig,
    ) -> DiscordAdapter | None:
        mcp_server_config = self._extract_mcp_server_config(config, "discord")
        if mcp_server_config is None:
            return None

        mcp = MCPManager(
            agent_id="adapter-discord",
            servers=[mcp_server_config],
        )
        await mcp.start()
        self._mcp_managers["discord"] = mcp

        return DiscordAdapter(
            source_instance=config.source_instance,
            event_log=self.event_log,
            mcp_tool_caller=mcp.call_tool,
            poll_interval_seconds=float(
                config.settings.get("poll_interval_seconds", 5.0),
            ),
            max_messages_per_poll=int(
                config.settings.get("max_messages_per_poll", 50),
            ),
        )

    async def _build_digest(
        self, config: AdapterConfig,
    ) -> DigestAdapter | None:
        if self._notifications is None:
            logger.warning(
                "Digest adapter for %s: notifications subsystem disabled "
                "(ENABLE_NOTIFICATIONS=0); skipping",
                config.source_instance,
            )
            return None

        mcp_server_config = self._extract_mcp_server_config(config, "digest")
        if mcp_server_config is None:
            return None

        account_id = config.settings.get("account_id")
        if not account_id:
            logger.error(
                "Digest adapter for %s: settings.account_id is required "
                "(MSAL account id for microsoft-mcp send_email)",
                config.source_instance,
            )
            return None

        mcp = MCPManager(
            agent_id="adapter-digest",
            servers=[mcp_server_config],
        )
        await mcp.start()
        self._mcp_managers["digest"] = mcp

        store = LastSeenStore(self.db, "digest")
        notification_config = load_notification_config()
        return DigestAdapter(
            db=self.db,
            notifications=self._notifications,
            notification_config=notification_config,
            mcp_tool_caller=mcp.call_tool,
            account_id=account_id,
            last_sent_store=store,
        )

    async def _build_webhook(
        self, config: AdapterConfig,
    ) -> WebhookAdapter | None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            logger.error(
                "Webhook adapter: no running event loop at instantiation "
                "(must be constructed from an async context)",
            )
            return None
        endpoints = self._build_webhook_endpoints(config)
        return WebhookAdapter(
            event_log=self.event_log,
            loop=loop,
            host=config.settings.get("host", "127.0.0.1"),
            port=int(config.settings.get("port", 8765)),
            endpoints=endpoints,
        )

    # ------------------------------------------------------------------
    # Settings parsing helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _extract_mcp_server_config(
        config: AdapterConfig, adapter_label: str,
    ) -> MCPServerConfig | None:
        """Pull an ``MCPServerConfig`` out of ``settings.mcp_server``."""
        mcp_block = config.settings.get("mcp_server")
        if not mcp_block:
            logger.error(
                "%s adapter for %s: settings.mcp_server block is required",
                adapter_label.capitalize(), config.source_instance,
            )
            return None
        try:
            return MCPServerConfig(
                name=mcp_block["name"],
                command=mcp_block["command"],
                args=list(mcp_block.get("args", [])),
                env=dict(mcp_block.get("env", {})),
                transport=mcp_block.get("transport", "stdio"),
            )
        except Exception:
            logger.exception(
                "%s adapter for %s: malformed settings.mcp_server",
                adapter_label.capitalize(), config.source_instance,
            )
            return None

    @staticmethod
    def _build_webhook_endpoints(
        config: AdapterConfig,
    ) -> dict[str, EndpointConfig]:
        result: dict[str, EndpointConfig] = {}
        for ep in config.settings.get("endpoints", []) or []:
            if not isinstance(ep, dict):
                continue
            name = ep.get("source_instance")
            if not name:
                continue
            try:
                priority = EventPriority(ep.get("priority", "normal"))
            except ValueError:
                priority = EventPriority.NORMAL
            result[name] = EndpointConfig(
                source_instance=name,
                secret=ep.get("secret"),
                intended_agent=ep.get("intended_agent"),
                priority=priority,
            )
        return result
