"""SSE chunk emission helpers for the OpenAI Chat Completions wire format.

The shim emits one ``chat.completion.chunk`` per yielded text fragment
from the runtime, followed by a final stop chunk and a ``[DONE]``
sentinel. Phase 7.4a uses only the non-voice helpers below; 7.4b
extends them with voice-channel emission (word-boundary buffering,
multi-channel routing) without touching this module's contract.
"""

from __future__ import annotations

import json
import time
from typing import Any


def sse_chunk(content: str, *, completion_id: str, model: str) -> str:
    """Format one ``chat.completion.chunk`` SSE line for the given text.

    Returns the full ``data: <json>\\n\\n`` line ready to write to the
    SSE stream.
    """
    payload: dict[str, Any] = {
        "id": completion_id,
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": model,
        "choices": [
            {
                "index": 0,
                "delta": {"content": content},
                "finish_reason": None,
            }
        ],
    }
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def sse_stop_chunk(*, completion_id: str, model: str) -> str:
    """Final ``chat.completion.chunk`` with ``finish_reason='stop'``
    and an empty delta — the OpenAI end-of-stream marker before
    ``[DONE]``.
    """
    payload: dict[str, Any] = {
        "id": completion_id,
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": model,
        "choices": [
            {
                "index": 0,
                "delta": {},
                "finish_reason": "stop",
            }
        ],
    }
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def sse_done() -> str:
    """The final ``data: [DONE]`` sentinel line that closes the stream."""
    return "data: [DONE]\n\n"
