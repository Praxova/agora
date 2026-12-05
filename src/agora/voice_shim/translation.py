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

"""Request translation between OpenAI Chat Completions and Agora.

Phase 7.4a does the mechanical mapping only:
  - ``model`` → ``agent_id`` (registry lookup; 404 on miss).
  - ``messages`` → latest user message (Q2 — orchestrator owns its
    own conversation history, so older turns are ignored).
  - ``stream`` must be true (7.4a is streaming-only).
  - ``extra_body.voice_mode`` is parsed and logged; never acted on
    here (7.4a contract).
  - Error responses follow the OpenAI shape:
    ``{"error": {"message": ..., "type": ..., "code": ...}}``.

Voice translation (filtering events to the spoken-channel content
only) lands in 7.4b; this module deliberately does not anticipate it.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import HTTPException

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Error helpers
# ---------------------------------------------------------------------------


def openai_error(
    *,
    status_code: int,
    message: str,
    error_type: str = "invalid_request_error",
    code: str | None = None,
) -> HTTPException:
    """Build a FastAPI HTTPException with an OpenAI-shaped error body.

    The body shape matches what the OpenAI SDK and Unmute expect::

        {"error": {"message": "...", "type": "...", "code": "..."}}
    """
    error_body: dict[str, Any] = {
        "message": message,
        "type": error_type,
    }
    if code is not None:
        error_body["code"] = code
    return HTTPException(
        status_code=status_code,
        detail={"error": error_body},
    )


# ---------------------------------------------------------------------------
# Request parsing
# ---------------------------------------------------------------------------


def extract_latest_user_message(messages: list[dict[str, Any]]) -> str:
    """Return the most recent user-role message content.

    Per design Q2 — the orchestrator owns conversation history, so the
    shim only forwards the latest user turn. Prior messages in the
    request are intentionally ignored.

    Raises:
        HTTPException: 400 + OpenAI-format error if no user message
            is present or the list is empty.
    """
    if not messages:
        raise openai_error(
            status_code=400,
            message="'messages' must contain at least one user message.",
            code="missing_user_message",
        )

    for entry in reversed(messages):
        if not isinstance(entry, dict):
            continue
        if entry.get("role") != "user":
            continue
        content = entry.get("content", "")
        if isinstance(content, str):
            text = content.strip()
            if text:
                return text
        elif isinstance(content, list):
            # OpenAI's content-blocks shape: [{"type": "text",
            # "text": "..."}, ...]. Concatenate the text parts.
            parts: list[str] = []
            for block in content:
                if (
                    isinstance(block, dict)
                    and block.get("type") == "text"
                    and isinstance(block.get("text"), str)
                ):
                    parts.append(block["text"])
            text = " ".join(parts).strip()
            if text:
                return text

    raise openai_error(
        status_code=400,
        message=(
            "No user message found in 'messages'. Expected at least one "
            "entry with role='user' and non-empty content."
        ),
        code="missing_user_message",
    )


def resolve_agent_id(model: str, registry) -> str:
    """Map an OpenAI ``model`` string to an Agora ``agent_id``.

    The mapping in 7.4a is direct: ``model`` IS the ``agent_id``. The
    registry is consulted to verify the agent exists; unknown → 404
    with OpenAI's ``model_not_found`` code.
    """
    if not isinstance(model, str) or not model.strip():
        raise openai_error(
            status_code=400,
            message="'model' is required.",
            code="missing_model",
        )
    agent = registry.get(model)
    if agent is None:
        raise openai_error(
            status_code=404,
            message=f"Model {model!r} not found.",
            error_type="invalid_request_error",
            code="model_not_found",
        )
    return model


def parse_voice_mode(extra_body: dict[str, Any] | None) -> bool:
    """Extract the (truthiness of the) ``voice_mode`` flag.

    Phase 7.4a parses and returns the flag so the server can LOG it,
    but the server downcasts to ``False`` before invoking the runtime.
    7.4b will start honouring it.
    """
    if not isinstance(extra_body, dict):
        return False
    return bool(extra_body.get("voice_mode", False))


def require_streaming(stream_flag: Any) -> None:
    """Phase 7.4a is streaming-only. Reject non-streaming requests
    with an OpenAI-format 400."""
    if stream_flag is not True:
        raise openai_error(
            status_code=400,
            message=(
                "voice-shim requires 'stream': true. Non-streaming "
                "responses are not supported in this release."
            ),
            code="streaming_required",
        )
