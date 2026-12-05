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

"""HybridRuntime — an all-local dual-mode agent (R2 Track B UG-1, rulings H1/H2).

Extends ``AgentRuntime``: conversation (``send_message_streaming`` / ``load_history``
/ ``voice_mode``) is INHERITED — that's the R6 fallback path Kerux escalates into —
and ``execute_task`` (the ``delegate_tools`` batch loop) is an *added* method that
delegates to ``hybrid.executor``. One model instance, two prompts: the agent's base
prompt (+ voice instructions) for conversation, ``LOCAL_AGENT_SYSTEM_PROMPT`` for
``execute_task``.

Replaces the old standalone ``LocalToolAgent`` — a batch-only executor whose
``send_message_streaming`` was an info-message stub and ``load_history`` returned
``[]``. Those now come *real* from ``AgentRuntime`` (streaming, history,
``clear_history``, the ``on_tool_call`` attribute), so the ChatWidget surface works
and the R6 fallback answers with Kerux's escalation context (H5).
"""

from __future__ import annotations

from typing import Any

from agora.core.runtime import AgentRuntime
from agora.hybrid.executor import LOCAL_AGENT_SYSTEM_PROMPT, execute_tool_task
from agora.hybrid.models import TaskRequest, TaskResult, TaskStatus

__all__ = ["HybridRuntime", "LOCAL_AGENT_SYSTEM_PROMPT"]


class HybridRuntime(AgentRuntime):
    """All-local dual-mode agent (ruling H1/H2): inherits conversation
    (send_message_streaming / load_history / voice_mode) for the R6 fallback,
    and adds execute_task for delegate_tools. One model instance, two prompts."""

    def __init__(self, *args: Any, max_tool_rounds: int = 50, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.max_tool_rounds = max_tool_rounds

    async def execute_task(self, request: TaskRequest) -> TaskResult:
        """Run the delegate_tools batch loop (MCP-only) via the shared executor.

        Stateless per task, separate from conversational history (H2/H5)."""
        if self.mcp_manager is None:
            return TaskResult(
                task_id=request.task_id,
                status=TaskStatus.FAILED,
                error="No MCP manager configured for this hybrid agent.",
            )
        return await execute_tool_task(
            self.provider, self.mcp_manager, request, self.max_tool_rounds
        )
