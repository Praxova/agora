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
Configuration for the Agora Discord Bridge service.
All settings loaded from environment variables.
"""

import os
from dataclasses import dataclass


@dataclass
class Config:
    # Discord
    discord_bot_token: str
    discord_server_id: int
    discord_em_commands_id: int
    discord_tester_feedback_id: int
    discord_bug_reports_id: int
    discord_builds_id: int

    # Agora
    agora_db_url: str
    agora_bus_url: str

    # Bridge service
    bridge_api_port: int
    bridge_api_host: str


def load_config() -> Config:
    """Load and validate configuration from environment variables."""

    def require(key: str) -> str:
        val = os.environ.get(key)
        if not val:
            raise RuntimeError(f"Required environment variable missing: {key}")
        return val

    def require_int(key: str) -> int:
        return int(require(key))

    return Config(
        discord_bot_token=require("DISCORD_BOT_TOKEN"),
        discord_server_id=require_int("DISCORD_SERVER_ID"),
        discord_em_commands_id=require_int("DISCORD_EM_COMMANDS_ID"),
        discord_tester_feedback_id=require_int("DISCORD_TESTER_FEEDBACK_ID"),
        discord_bug_reports_id=require_int("DISCORD_BUG_REPORTS_ID"),
        discord_builds_id=require_int("DISCORD_BUILDS_ID"),
        agora_db_url=require("AGORA_DB_URL"),
        agora_bus_url=os.environ.get("AGORA_BUS_URL", "http://localhost:8000"),
        bridge_api_port=int(os.environ.get("BRIDGE_API_PORT", "7700")),
        bridge_api_host=os.environ.get("BRIDGE_API_HOST", "127.0.0.1"),
    )
