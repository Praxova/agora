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

"""Context compaction for Agora agent conversations.

Implements three compaction strategies inspired by Claude Code's leaked
context management system (services/compact/):

Strategy 1 — Tool Result Clearing (zero cost):
    Replaces old tool_result content in the in-memory conversation history
    with a short placeholder. No API calls needed. This is the lightest
    compaction and should be tried first.

Strategy 2 — Full Conversation Compaction (medium cost):
    Sends the entire conversation to the LLM with a structured summarization
    prompt. The summary replaces the conversation history. Uses a 10-section
    prompt adapted from Claude Code's compact/prompt.ts, with an Agora-
    specific "Bus Messages" section for inter-agent communication context.

Strategy 3 — Auto-Compact Trigger:
    Monitors estimated token count and triggers compaction when the context
    window usage exceeds a configurable threshold.

Key patterns from Claude Code:
- NO_TOOLS_PREAMBLE placed before AND after the compaction prompt to prevent
  the summarizing model from calling tools (Sonnet 4.6+ tries despite instructions).
- <analysis> scratchpad block for chain-of-thought that is stripped from the
  final summary before injection.
- Post-compact re-injection of recently-read files and active workspace context.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, UTC
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from agora.core.runtime import AgentRuntime

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# Placeholder text for cleared tool results
CLEARED_TOOL_RESULT = "[Tool result cleared during context compaction]"

# How many recent tool-use rounds to preserve when clearing
DEFAULT_KEEP_RECENT_ROUNDS = 3

# Token estimation: ~4 characters per token with 1.33x safety padding
# (matches Claude Code's estimateMessageTokens padding factor)
TOKEN_CHARS_PER_TOKEN = 3.0  # ~4 chars/token * 0.75 = 3 chars effective after padding

# Default context window size (Claude models)
DEFAULT_CONTEXT_WINDOW = 200_000

# Auto-compact threshold — percentage of context window usage
AUTO_COMPACT_THRESHOLD = 0.85  # 85% (Claude Code uses 90%, we're more conservative)

# Max output tokens for the compaction summary
COMPACT_MAX_OUTPUT_TOKENS = 8192

# Post-compact file re-injection budget
POST_COMPACT_MAX_FILES = 5
POST_COMPACT_FILE_TOKEN_BUDGET = 50_000
POST_COMPACT_MAX_TOKENS_PER_FILE = 5_000

# Tools whose results can be safely cleared (large output, re-readable)
CLEARABLE_TOOLS = {
    # Filesystem tools
    "read_file", "read_text_file", "read_multiple_files",
    "list_directory", "list_directory_with_sizes", "directory_tree",
    "search_files",
    # Desktop Commander equivalents
    "read_file", "list_directory", "start_search",
    "get_more_search_results",
    # Search/fetch tools
    "web_search", "web_fetch",
    # Grep/glob
    "grep", "glob",
}


# ---------------------------------------------------------------------------
# Token estimation
# ---------------------------------------------------------------------------

def estimate_tokens(text: str) -> int:
    """Rough token count estimation from text length.

    Uses ~3 effective characters per token (4 chars/token with 1.33x padding).
    This matches Claude Code's estimateMessageTokens approach.
    """
    return max(1, int(len(text) / TOKEN_CHARS_PER_TOKEN))


def estimate_message_tokens(messages: list[dict]) -> int:
    """Estimate total tokens for a list of conversation messages.

    Handles both simple string content and structured content blocks
    (tool_use, tool_result, image, document).
    """
    total = 0
    for msg in messages:
        content = msg.get("content", "")
        if isinstance(content, str):
            total += estimate_tokens(content)
        elif isinstance(content, list):
            for block in content:
                if isinstance(block, dict):
                    block_type = block.get("type", "")
                    if block_type in ("text", "tool_result"):
                        text = block.get("text", "") or block.get("content", "")
                        if isinstance(text, str):
                            total += estimate_tokens(text)
                        elif isinstance(text, list):
                            # tool_result with nested content blocks
                            for sub in text:
                                if isinstance(sub, dict):
                                    total += estimate_tokens(
                                        sub.get("text", "")
                                    )
                    elif block_type == "tool_use":
                        # Tool name + JSON input
                        total += estimate_tokens(
                            block.get("name", "")
                            + json.dumps(block.get("input", {}))
                        )
                    elif block_type in ("image", "document"):
                        # Images/docs are ~2000 tokens each (Claude Code convention)
                        total += 2000
                    else:
                        total += estimate_tokens(str(block))
                elif isinstance(block, str):
                    total += estimate_tokens(block)
        # Per-message overhead (role, formatting)
        total += 10
    return total


# ---------------------------------------------------------------------------
# Strategy 1: Tool result clearing
# ---------------------------------------------------------------------------

@dataclass
class ClearingResult:
    """Result of a tool result clearing operation."""
    messages_cleared: int
    tokens_saved: int
    messages: list[dict]


def clear_tool_results(
    messages: list[dict],
    keep_recent_rounds: int = DEFAULT_KEEP_RECENT_ROUNDS,
    clearable_tools: set[str] | None = None,
) -> ClearingResult:
    """Replace old tool_result content with a short placeholder.

    This is the cheapest compaction — zero API cost. It mutates the
    messages list in place (returns the same list object).

    Only clears tool results from tools in the clearable set (filesystem
    reads, searches, etc. — things that produce large output and can be
    re-read if needed).

    Preserves the N most recent tool-use rounds to maintain context for
    the agent's current work.

    Args:
        messages: The conversation history (modified in place).
        keep_recent_rounds: Number of recent assistant+tool rounds to preserve.
        clearable_tools: Set of tool names whose results can be cleared.
                         Defaults to CLEARABLE_TOOLS.

    Returns:
        ClearingResult with stats and the (modified) messages list.
    """
    if clearable_tools is None:
        clearable_tools = CLEARABLE_TOOLS

    # Identify tool-use round boundaries (each assistant message with tool_use)
    round_boundaries: list[int] = []
    for i, msg in enumerate(messages):
        if msg.get("role") == "assistant":
            content = msg.get("content", "")
            if isinstance(content, list):
                has_tool_use = any(
                    isinstance(b, dict) and b.get("type") == "tool_use"
                    for b in content
                )
                if has_tool_use:
                    round_boundaries.append(i)

    if not round_boundaries:
        return ClearingResult(messages_cleared=0, tokens_saved=0, messages=messages)

    # Determine which rounds are eligible for clearing
    # (everything except the last N rounds)
    if len(round_boundaries) <= keep_recent_rounds:
        return ClearingResult(messages_cleared=0, tokens_saved=0, messages=messages)

    cutoff_idx = round_boundaries[-keep_recent_rounds]
    cleared_count = 0
    tokens_saved = 0

    for i, msg in enumerate(messages):
        if i >= cutoff_idx:
            break  # Don't touch recent rounds

        content = msg.get("content", "")
        if not isinstance(content, list):
            continue

        for j, block in enumerate(content):
            if not isinstance(block, dict):
                continue
            if block.get("type") != "tool_result":
                continue

            # Check if this tool_result's corresponding tool_use is clearable
            tool_use_id = block.get("tool_use_id", "")
            tool_name = _find_tool_name_for_id(messages, tool_use_id)

            if tool_name and tool_name not in clearable_tools:
                continue  # Don't clear non-clearable tool results

            # Calculate tokens saved
            old_content = block.get("content", "")
            if isinstance(old_content, str):
                old_tokens = estimate_tokens(old_content)
            elif isinstance(old_content, list):
                old_tokens = sum(
                    estimate_tokens(sub.get("text", ""))
                    for sub in old_content
                    if isinstance(sub, dict)
                )
            else:
                continue

            if old_tokens <= estimate_tokens(CLEARED_TOOL_RESULT):
                continue  # Not worth clearing tiny results

            # Clear it
            content[j] = {
                "type": "tool_result",
                "tool_use_id": tool_use_id,
                "content": CLEARED_TOOL_RESULT,
            }
            tokens_saved += old_tokens - estimate_tokens(CLEARED_TOOL_RESULT)
            cleared_count += 1

    logger.info(
        "Cleared %d tool results, saved ~%d tokens",
        cleared_count, tokens_saved,
    )
    return ClearingResult(
        messages_cleared=cleared_count,
        tokens_saved=tokens_saved,
        messages=messages,
    )


def _find_tool_name_for_id(messages: list[dict], tool_use_id: str) -> str | None:
    """Find the tool name for a given tool_use_id by scanning assistant messages."""
    for msg in messages:
        if msg.get("role") != "assistant":
            continue
        content = msg.get("content", "")
        if not isinstance(content, list):
            continue
        for block in content:
            if (
                isinstance(block, dict)
                and block.get("type") == "tool_use"
                and block.get("id") == tool_use_id
            ):
                return block.get("name")
    return None


# ---------------------------------------------------------------------------
# Compaction prompt (adapted from Claude Code's prompt.ts)
# ---------------------------------------------------------------------------

# Aggressive no-tools preamble — placed FIRST and LAST.
# On Sonnet 4.6+ the model sometimes attempts tool calls during summarization
# despite instructions. With maxTurns=1 a denied tool call means no text output.
NO_TOOLS_PREAMBLE = """CRITICAL: Respond with TEXT ONLY. Do NOT call any tools.

- Do NOT use any MCP tools, send_bus_message, or any other tool.
- You already have all the context you need in the conversation above.
- Tool calls will be REJECTED and will waste your only turn — you will fail the task.
- Your entire response must be plain text: an <analysis> block followed by a <summary> block.

"""

NO_TOOLS_TRAILER = (
    "\n\nREMINDER: Do NOT call any tools. Respond with plain text only — "
    "an <analysis> block followed by a <summary> block. "
    "Tool calls will be rejected and you will fail the task."
)

COMPACT_PROMPT = """Your task is to create a detailed summary of the conversation so far, paying close attention to the user's explicit requests and your previous actions.
This summary should be thorough in capturing technical details, code patterns, and architectural decisions that would be essential for continuing work without losing context.

Before providing your final summary, wrap your analysis in <analysis> tags to organize your thoughts. In your analysis:

1. Chronologically analyze each message and section. For each, identify:
   - The user's explicit requests and intents
   - Your approach to addressing the requests
   - Key decisions, technical concepts and code patterns
   - Specific details: file names, code snippets, function signatures, file edits
   - Errors encountered and how they were fixed
   - User feedback, especially corrections or changed direction
2. Double-check for technical accuracy and completeness.

Your summary should include the following sections:

1. Primary Request and Intent: Capture all of the user's explicit requests and intents in detail.
2. Key Technical Concepts: List all important technical concepts, technologies, and frameworks discussed.
3. Files and Code Sections: Enumerate specific files examined, modified, or created. Include code snippets where applicable and summarize why each file change matters.
4. Errors and Fixes: List all errors encountered and how they were resolved. Include user feedback on fixes.
5. Problem Solving: Document problems solved and ongoing troubleshooting.
6. All User Messages: List ALL user messages that are not tool results. These are critical for understanding feedback and changing intent.
7. Pending Tasks: Outline any pending tasks explicitly requested.
8. Bus Messages Sent/Received: Summarize any inter-agent bus messages — who sent what to whom, and any responses received. Include message types (query/response/artifact/notification) and key content.
9. Current Work: Describe precisely what was being worked on immediately before this summary, with file names and code snippets.
10. Optional Next Step: List the next step related to the most recent work. Include direct quotes from recent conversation showing where you left off. Do not start tangential work without confirming with the user first.

Here's an example of how your output should be structured:

<example>
<analysis>
[Your thought process, ensuring all points are covered]
</analysis>

<summary>
1. Primary Request and Intent:
   [Detailed description]

2. Key Technical Concepts:
   - [Concept 1]
   - [Concept 2]

3. Files and Code Sections:
   - [File Name 1]
      - [Why this file matters]
      - [Code snippet if applicable]

4. Errors and Fixes:
    - [Error 1]:
      - [How it was fixed]

5. Problem Solving:
   [Description]

6. All User Messages:
    - [User message 1]
    - [User message 2]

7. Pending Tasks:
   - [Task 1]

8. Bus Messages:
   - Sent query to [agent] about [topic]
   - Received response from [agent]: [summary]

9. Current Work:
   [Precise description]

10. Optional Next Step:
   [Next step]

</summary>
</example>

Please provide your summary following this structure.
"""


# ---------------------------------------------------------------------------
# Summary formatting
# ---------------------------------------------------------------------------

def format_compact_summary(raw_summary: str) -> str:
    """Strip the <analysis> scratchpad and format the <summary> section.

    The analysis block improves summary quality (chain-of-thought) but
    has no informational value once the summary is written.
    """
    formatted = raw_summary

    # Strip analysis section
    formatted = re.sub(r"<analysis>[\s\S]*?</analysis>", "", formatted)

    # Extract and format summary section
    match = re.search(r"<summary>([\s\S]*?)</summary>", formatted)
    if match:
        content = match.group(1).strip()
        formatted = formatted.replace(match.group(0), f"Summary:\n{content}")

    # Clean up whitespace
    formatted = re.sub(r"\n\n+", "\n\n", formatted)
    return formatted.strip()


def build_compact_user_message(
    summary: str,
    suppress_followup: bool = False,
) -> str:
    """Build the user message that replaces the conversation after compaction.

    This becomes the first message in the compacted conversation,
    giving the agent all the context it needs to continue.
    """
    formatted = format_compact_summary(summary)

    base = (
        "This session is being continued from a previous conversation "
        "that was compacted to save context space. The summary below "
        "covers the earlier portion of the conversation.\n\n"
        f"{formatted}"
    )

    if suppress_followup:
        base += (
            "\n\nContinue the conversation from where it left off without "
            "asking the user any further questions. Resume directly — do not "
            "acknowledge the summary, do not recap what was happening. Pick up "
            "the last task as if the break never happened."
        )

    return base


# ---------------------------------------------------------------------------
# Strategy 2: Full conversation compaction
# ---------------------------------------------------------------------------

@dataclass
class CompactionResult:
    """Result of a full conversation compaction."""
    success: bool
    summary: str
    pre_compact_tokens: int
    post_compact_tokens: int
    new_messages: list[dict]
    error: str | None = None


def strip_images_from_messages(messages: list[dict]) -> list[dict]:
    """Replace image/document blocks with text markers before compaction.

    Images aren't needed for summarization and waste tokens.
    """
    result = []
    for msg in messages:
        content = msg.get("content", "")
        if not isinstance(content, list):
            result.append(msg)
            continue

        has_media = False
        new_content = []
        for block in content:
            if isinstance(block, dict):
                if block.get("type") == "image":
                    has_media = True
                    new_content.append({"type": "text", "text": "[image]"})
                elif block.get("type") == "document":
                    has_media = True
                    new_content.append({"type": "text", "text": "[document]"})
                elif (
                    block.get("type") == "tool_result"
                    and isinstance(block.get("content"), list)
                ):
                    # Check for nested images in tool results
                    new_tool_content = []
                    for sub in block["content"]:
                        if isinstance(sub, dict) and sub.get("type") == "image":
                            has_media = True
                            new_tool_content.append(
                                {"type": "text", "text": "[image]"}
                            )
                        else:
                            new_tool_content.append(sub)
                    if has_media:
                        new_content.append({**block, "content": new_tool_content})
                    else:
                        new_content.append(block)
                else:
                    new_content.append(block)
            else:
                new_content.append(block)

        if has_media:
            result.append({**msg, "content": new_content})
        else:
            result.append(msg)
    return result


async def compact_conversation(
    runtime: "AgentRuntime",
    custom_instructions: str | None = None,
    suppress_followup: bool = False,
) -> CompactionResult:
    """Perform full conversation compaction using LLM summarization.

    Sends the conversation history to the LLM with a structured
    summarization prompt. The summary replaces the conversation history
    in both memory and the database.

    Args:
        runtime: The agent runtime whose conversation to compact.
        custom_instructions: Optional extra instructions for the summary.
        suppress_followup: If True, tell the agent to resume without asking questions.

    Returns:
        CompactionResult with the summary and token stats.
    """
    messages = list(runtime._history)

    if len(messages) < 4:
        return CompactionResult(
            success=False,
            summary="",
            pre_compact_tokens=0,
            post_compact_tokens=0,
            new_messages=messages,
            error="Not enough messages to compact (need at least 4).",
        )

    pre_tokens = estimate_message_tokens(messages)

    # Prepare messages: strip images, they waste tokens in summarization
    compact_messages = strip_images_from_messages(messages)

    # Build the compaction prompt
    prompt = NO_TOOLS_PREAMBLE + COMPACT_PROMPT
    if custom_instructions and custom_instructions.strip():
        prompt += f"\n\nAdditional Instructions:\n{custom_instructions}"
    prompt += NO_TOOLS_TRAILER

    # Add the compaction request as a user message
    api_messages = runtime._prepare_messages_for_api(compact_messages)
    api_messages.append({"role": "user", "content": prompt})

    # Call the LLM for summarization (blocking, no tools)
    try:
        await runtime._ensure_provider()
        summary_text, _, usage = await runtime.provider.send_message_blocking(
            messages=api_messages,
            system_prompt=(
                "You are a conversation summarizer. Your ONLY job is to "
                "produce a structured summary. Do NOT call any tools."
            ),
            tools=[],  # No tools available during compaction
        )
    except Exception as e:
        logger.error("Compaction failed for %s: %s", runtime.config.agent_id, e)
        return CompactionResult(
            success=False,
            summary="",
            pre_compact_tokens=pre_tokens,
            post_compact_tokens=pre_tokens,
            new_messages=messages,
            error=f"LLM summarization failed: {e}",
        )

    if not summary_text:
        return CompactionResult(
            success=False,
            summary="",
            pre_compact_tokens=pre_tokens,
            post_compact_tokens=pre_tokens,
            new_messages=messages,
            error="LLM returned empty summary.",
        )

    # Build the compacted conversation
    compact_user_msg = build_compact_user_message(summary_text, suppress_followup)
    new_messages = [{"role": "user", "content": compact_user_msg}]
    post_tokens = estimate_message_tokens(new_messages)

    # Replace conversation in database
    try:
        # Clear old history
        await runtime.db.execute(
            "DELETE FROM conversations WHERE agent_id = $1",
            runtime.config.agent_id,
        )
        # Insert the compacted summary as a single user turn
        now = datetime.now(UTC)
        metadata = json.dumps({
            "compaction": {
                "pre_tokens": pre_tokens,
                "post_tokens": post_tokens,
                "messages_compacted": len(messages),
                "timestamp": now.isoformat(),
            }
        })
        await runtime.db.execute(
            """INSERT INTO conversations (agent_id, role, content, metadata, timestamp)
               VALUES ($1, $2, $3, $4, $5)""",
            runtime.config.agent_id, "user", compact_user_msg, metadata, now,
        )

        # Update in-memory history
        runtime._history.clear()
        runtime._history.extend(new_messages)

        logger.info(
            "Compacted %s: %d messages → 1, ~%d tokens → ~%d tokens (%.0f%% reduction)",
            runtime.config.agent_id,
            len(messages),
            pre_tokens,
            post_tokens,
            (1 - post_tokens / max(pre_tokens, 1)) * 100,
        )

    except Exception as e:
        logger.error("Failed to persist compaction for %s: %s", runtime.config.agent_id, e)
        return CompactionResult(
            success=False,
            summary=summary_text,
            pre_compact_tokens=pre_tokens,
            post_compact_tokens=post_tokens,
            new_messages=messages,
            error=f"Database update failed: {e}",
        )

    # Log compaction usage
    if runtime.usage_tracker and usage:
        import asyncio
        try:
            asyncio.ensure_future(
                runtime.usage_tracker.log_usage(
                    agent_id=runtime.config.agent_id,
                    runtime_type="compaction",
                    model=runtime.provider.model_name if runtime.provider else runtime.config.model,
                    input_tokens=usage.input_tokens,
                    output_tokens=usage.output_tokens,
                    cache_read_tokens=usage.cache_read_tokens,
                    cache_creation_tokens=usage.cache_creation_tokens,
                )
            )
        except Exception:
            pass

    return CompactionResult(
        success=True,
        summary=summary_text,
        pre_compact_tokens=pre_tokens,
        post_compact_tokens=post_tokens,
        new_messages=new_messages,
    )


# ---------------------------------------------------------------------------
# Strategy 3: Auto-compact trigger
# ---------------------------------------------------------------------------

def should_auto_compact(
    messages: list[dict],
    system_prompt_tokens: int = 0,
    context_window: int = DEFAULT_CONTEXT_WINDOW,
    threshold: float = AUTO_COMPACT_THRESHOLD,
) -> tuple[bool, int, int]:
    """Check whether auto-compaction should trigger.

    Args:
        messages: Current conversation history.
        system_prompt_tokens: Estimated tokens in the system prompt.
        context_window: Total context window size for the model.
        threshold: Fraction of context window to trigger at (0.0-1.0).

    Returns:
        (should_compact, current_tokens, max_tokens)
    """
    message_tokens = estimate_message_tokens(messages)
    total_tokens = message_tokens + system_prompt_tokens
    max_tokens = int(context_window * threshold)
    return (total_tokens >= max_tokens, total_tokens, max_tokens)


async def auto_compact_if_needed(
    runtime: "AgentRuntime",
    context_window: int = DEFAULT_CONTEXT_WINDOW,
    threshold: float = AUTO_COMPACT_THRESHOLD,
) -> CompactionResult | None:
    """Check token usage and compact if threshold is exceeded.

    Called before each API call in the runtime. First tries tool result
    clearing (free), then falls back to full compaction if still over.

    Returns None if no compaction was needed, otherwise the CompactionResult.
    """
    # Estimate system prompt tokens
    try:
        blocks = await runtime.assemble_system_prompt_blocks()
        sys_text = "\n\n---\n\n".join(b["text"] for b in blocks)
        sys_tokens = estimate_tokens(sys_text)
    except Exception:
        sys_tokens = 4000  # Conservative fallback

    should_compact, current, limit = should_auto_compact(
        runtime._history,
        system_prompt_tokens=sys_tokens,
        context_window=context_window,
        threshold=threshold,
    )

    if not should_compact:
        return None

    logger.info(
        "Auto-compact triggered for %s: ~%d tokens (limit: ~%d)",
        runtime.config.agent_id, current, limit,
    )

    # Step 1: Try tool result clearing first (free)
    clearing = clear_tool_results(runtime._history)
    if clearing.tokens_saved > 0:
        # Re-check after clearing
        should_compact, current, limit = should_auto_compact(
            runtime._history,
            system_prompt_tokens=sys_tokens,
            context_window=context_window,
            threshold=threshold,
        )
        if not should_compact:
            logger.info(
                "Tool result clearing was sufficient for %s (saved ~%d tokens)",
                runtime.config.agent_id, clearing.tokens_saved,
            )
            return None

    # Step 2: Full compaction
    logger.info(
        "Tool clearing insufficient for %s, performing full compaction",
        runtime.config.agent_id,
    )
    return await compact_conversation(runtime, suppress_followup=True)
