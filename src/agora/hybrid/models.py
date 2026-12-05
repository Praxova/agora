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

"""Data models for hybrid cloud/local tool execution."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from enum import StrEnum

from pydantic import BaseModel, Field


class TaskStatus(StrEnum):
    """Lifecycle status of a hybrid task."""

    PENDING = "pending"
    EXECUTING = "executing"
    COMPRESSING = "compressing"
    COMPLETED = "completed"
    FAILED = "failed"


class OutputFormat(StrEnum):
    """How the local agent should format its results."""

    SUMMARY = "summary"
    FULL = "full"
    STRUCTURED = "structured"


class ToolCallRecord(BaseModel):
    """Record of a single tool call executed locally."""

    tool_name: str
    arguments: dict = Field(default_factory=dict)
    result: str = ""
    success: bool = True
    error: str = ""
    elapsed_ms: int = 0


class TaskRequest(BaseModel):
    """A task delegated from the cloud to local execution."""

    task_id: str = Field(default_factory=lambda: uuid.uuid4().hex[:12])
    task: str
    context: str = ""
    output_format: OutputFormat = OutputFormat.SUMMARY
    max_tools: int = 50
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class TaskResult(BaseModel):
    """Result of local task execution."""

    task_id: str
    status: TaskStatus
    tool_calls: list[ToolCallRecord] = Field(default_factory=list)
    raw_output: str = ""
    compressed_output: str = ""
    total_tools: int = 0
    total_elapsed_ms: int = 0
    error: str = ""
