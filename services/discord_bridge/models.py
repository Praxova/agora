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
Shared Pydantic models for the Agora Discord Bridge.
Used across bridge_service, bridge_api, and mcp_server.
"""

from datetime import datetime
from typing import Optional
from pydantic import BaseModel, Field, ConfigDict


class RoutingEntry(BaseModel):
    """Maps a Discord thread to an Agora agent."""
    model_config = ConfigDict(str_strip_whitespace=True)

    thread_id: int = Field(..., description="Discord thread ID")
    agent_id: str = Field(..., description="Agora agent ID that owns this thread")
    product: str = Field(..., description="Product name (e.g. 'my-product')")
    version: str = Field(..., description="Version being tested (e.g. 'v1.1-beta')")
    channel_id: int = Field(..., description="Parent Discord channel ID")
    is_bug_channel: bool = Field(default=False)
    created_at: datetime = Field(default_factory=datetime.utcnow)
    closed_at: Optional[datetime] = Field(default=None)


class SendMessageRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    thread_id: Optional[int] = Field(default=None)
    channel_id: Optional[int] = Field(default=None)
    message: str = Field(..., min_length=1, max_length=2000)
    mention_user_id: Optional[int] = Field(default=None)


class SendMessageResponse(BaseModel):
    message_id: int
    timestamp: datetime


class CreateThreadRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    agent_id: str
    product: str
    version: str
    thread_name: str = Field(..., max_length=100)
    opening_message: str
    tester_discord_ids: list[int] = Field(default_factory=list)


class CreateThreadResponse(BaseModel):
    thread_id: int
    thread_url: str


class CloseThreadRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    thread_id: int
    closing_message: str


class ActiveSession(BaseModel):
    thread_id: int
    thread_url: str
    agent_id: str
    product: str
    version: str
    channel_id: int
    created_at: datetime
    last_activity: Optional[datetime] = None


class InboundDiscordMessage(BaseModel):
    thread_id: int
    channel_id: int
    discord_message_id: int
    author_id: int
    author_name: str
    content: str
    timestamp: datetime
    agent_id: str
    product: str
    version: str
    is_bug_report: bool = False
