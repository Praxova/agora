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

"""Result Compressor — summarizes raw tool outputs for the cloud agent.

After the local agent executes N tool calls, the raw results are often
verbose (full file contents, search results with context, directory
listings). The compressor uses the same local LLM to produce a concise
summary that captures what the cloud agent needs to reason over.

Compression strategies by output format:
- summary:    Natural language via LLM, ~500-2000 tokens
- structured: JSON with per-tool status and key findings
- full:       Raw outputs concatenated (no compression)
"""

from __future__ import annotations

import json
import logging
from typing import Any

from agora.hybrid.models import OutputFormat, TaskRequest, TaskResult
from agora.providers.base import LLMProvider

logger = logging.getLogger(__name__)


class ResultCompressor:
    """Compresses raw tool execution results for the cloud agent.

    For 'summary' format, uses the local LLM to produce a natural
    language summary. For 'structured' and 'full', uses deterministic
    formatting (no LLM call needed).
    """

    def __init__(self, provider: LLMProvider, token_budget: int = 2000):
        """Initialize the compressor.

        Args:
            provider: LLM provider for summary compression. Can be the
                     same Ollama provider used by the LocalToolAgent.
            token_budget: Target token budget for summary compression.
        """
        self.provider = provider
        self.token_budget = token_budget

    async def compress(self, request: TaskRequest, result: TaskResult) -> str:
        """Compress raw tool output into a summary.

        Args:
            request: The original task request (for context and format).
            result: The completed task result with raw output.

        Returns:
            Compressed result string ready to send back to the cloud agent.
        """
        if request.output_format == OutputFormat.FULL:
            return result.raw_output

        if request.output_format == OutputFormat.STRUCTURED:
            return self._build_structured(result)

        # Summary mode — use LLM
        return await self._llm_compress(request, result)

    def _build_structured(self, result: TaskResult) -> str:
        """Build the 'structured' output format — JSON with per-tool results."""
        structured: dict[str, Any] = {
            "task_id": result.task_id,
            "status": result.status.value,
            "total_tools": result.total_tools,
            "total_elapsed_ms": result.total_elapsed_ms,
            "tools": [],
        }

        for rec in result.tool_calls:
            entry: dict[str, Any] = {
                "tool": rec.tool_name,
                "success": rec.success,
                "elapsed_ms": rec.elapsed_ms,
            }
            if rec.success:
                # Truncate long results in structured mode
                if len(rec.result) > 1000:
                    entry["result_preview"] = rec.result[:1000] + "..."
                    entry["result_length"] = len(rec.result)
                else:
                    entry["result"] = rec.result
            else:
                entry["error"] = rec.error

            structured["tools"].append(entry)

        if result.error:
            structured["error"] = result.error

        return json.dumps(structured, indent=2)

    async def _llm_compress(self, request: TaskRequest, result: TaskResult) -> str:
        """Use the local LLM to compress raw results into a summary."""
        raw_output = result.raw_output

        # Truncate raw output if absurdly long (>50KB) to fit context window
        if len(raw_output) > 50_000:
            raw_output = raw_output[:50_000] + "\n\n[... truncated ...]"

        prompt = (
            f'You have executed {result.total_tools} tool calls for this task: "{request.task}"\n\n'
            f"Here are the raw results:\n{raw_output}\n\n"
            f"Compress these results into a summary that answers the original task.\n"
            f"Include: key findings, relevant code/text excerpts (keep short), file paths, errors.\n"
            f"Exclude: boilerplate, empty results, directory listings of unrelated files.\n"
            f"Target: under {self.token_budget} tokens. Be concise."
        )

        messages = [{"role": "user", "content": prompt}]
        system = "You are a concise technical summarizer. Output only the summary, no preamble."

        try:
            text, _, _ = await self.provider.send_message_blocking(
                messages=messages,
                system_prompt=system,
                tools=None,
            )
            return text.strip()
        except Exception as e:
            logger.error("LLM compression failed, returning raw output: %s", e)
            return result.raw_output
