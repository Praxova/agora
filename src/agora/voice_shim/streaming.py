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

"""SSE emission helpers + voice-mode buffering + cancellable runtime driver.

Phase 7.4a shipped only the SSE chunk formatters
(:func:`sse_chunk` / :func:`sse_stop_chunk` / :func:`sse_done`).
Phase 7.4b layers on:

  - :class:`WordBoundaryBuffer`: accumulate voice-channel text and
    flush at whitespace boundaries so TTS never receives partial
    words across event boundaries (Phase 7.1 parser already chunks
    by word, but a single word can split across consecutive
    ``ack_text`` events when the LLM tokeniser disagrees with whitespace).
  - :func:`voice_event_to_text`: channel filter — drop ``display_text``
    and all lifecycle events at the shim boundary; forward only
    ``ack_text`` / ``progress_text`` / ``summary_text`` content (Q1).
  - :func:`stream_runtime_with_cancellation`: the SSE generator that
    wraps the runtime call in an :class:`asyncio.Task`, watches for
    client disconnect, and cancels the task with a 5-second grace
    window. Used for BOTH voice and non-voice modes — the non-voice
    branch's chunk emission is byte-identical to 7.4a, the only
    addition is the disconnect hook.

Disconnect-detection choice
---------------------------

We poll ``request.is_disconnected()`` from a parallel task every
500 ms, rather than awaiting ``request.receive()`` for an
``http.disconnect`` message. Two reasons:

1. **Robust during silent periods.** Voice mode goes silent during
   long tool-call rounds (no events flow for seconds at a time).
   Polling detects disconnect within 500 ms regardless; the
   chunk-emission cadence is irrelevant.
2. **No ASGI receive-channel interleaving.** ``StreamingResponse``
   doesn't formally guarantee the receive channel stays usable after
   the response starts. ``request.is_disconnected()`` is the
   Starlette-blessed API for exactly this use case and works
   correctly through the response lifecycle.

The 500 ms poll interval is the compromise between disconnect
latency and idle CPU cost. The 5 s grace window after cancellation
gives the runtime's tool loop time to settle any in-flight tool
call without committing its result (the runtime's
``try/finally`` records the execution as ``FAILED`` and tears down
cleanly — verified against the 7.3a runtime code).

This module is consumed by :mod:`agora.voice_shim.server`; nothing
in the wider codebase imports it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

from starlette.requests import Request

from agora.voice.streaming import VoiceStreamEvent

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# SSE chunk formatters (unchanged from 7.4a)
# ---------------------------------------------------------------------------


def sse_chunk(content: str, *, completion_id: str, model: str) -> str:
    """Format one ``chat.completion.chunk`` SSE line for the given text."""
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
    """Final ``chat.completion.chunk`` with ``finish_reason='stop'``."""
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
    """Final ``data: [DONE]`` sentinel line that closes the stream."""
    return "data: [DONE]\n\n"


# ---------------------------------------------------------------------------
# Voice-mode channel filter (Q1)
# ---------------------------------------------------------------------------


# The three event types whose content reaches the spoken channel.
# Everything else (display_text + lifecycle *_open / *_close) is
# dropped at the shim boundary.
VOICE_CHANNEL_EVENT_TYPES: frozenset[str] = frozenset({
    "ack_text", "progress_text", "summary_text",
})


def voice_event_to_text(event: VoiceStreamEvent) -> str | None:
    """Return the text fragment to forward for a voice-mode event.

    Returns ``None`` for any event that should NOT reach the SSE
    consumer — display content (the chat-widget's job), lifecycle
    markers, anything else.
    """
    if event.type in VOICE_CHANNEL_EVENT_TYPES:
        return event.content
    return None


# ---------------------------------------------------------------------------
# Word-boundary buffer (Q4 — voice mode only)
# ---------------------------------------------------------------------------


_WHITESPACE_CHARS: frozenset[str] = frozenset({" ", "\n", "\t", "\r"})


class WordBoundaryBuffer:
    """Accumulate voice-channel text and emit at whitespace boundaries.

    The Phase 7.1 parser already chunks ``*_text`` events at word
    boundaries when it sees whitespace in the model's stream. This
    buffer is the safety net for the case where a single word arrives
    split across two events (e.g. parser emits ``ack_text("Hel")``
    and ``ack_text("lo ")``) — half-words would otherwise reach TTS
    and produce audible glitches.

    Usage::

        buf = WordBoundaryBuffer()
        for chunk in incoming:
            emit = buf.add(chunk)
            if emit:
                send(emit)
        remainder = buf.flush()  # at end-of-stream
        if remainder:
            send(remainder)

    Semantics: :meth:`add` returns the prefix up to and including the
    last whitespace character; the suffix without whitespace stays
    buffered. :meth:`flush` returns whatever's left and clears the
    buffer.
    """

    def __init__(self) -> None:
        self._buf = ""

    def add(self, text: str) -> str:
        """Append ``text``; return any complete-words prefix to emit."""
        if not text:
            return ""
        self._buf += text
        last_ws = -1
        for ch in _WHITESPACE_CHARS:
            idx = self._buf.rfind(ch)
            if idx > last_ws:
                last_ws = idx
        if last_ws < 0:
            return ""
        emit = self._buf[: last_ws + 1]
        self._buf = self._buf[last_ws + 1:]
        return emit

    def flush(self) -> str:
        """Return any remaining buffered text and clear the buffer."""
        out = self._buf
        self._buf = ""
        return out


# ---------------------------------------------------------------------------
# Cancellable runtime driver — the SSE generator both modes use
# ---------------------------------------------------------------------------


# Sentinel pushed onto the chunk queue by the producer to signal
# "runtime iteration finished normally". Using a class so it's
# distinguishable from any str chunk.
class _Sentinel:
    pass


_PRODUCER_DONE = _Sentinel()

# Grace period the runtime task gets after cancellation to let any
# in-flight tool call settle. 5 seconds is the design spec; longer
# would defeat the point of "cancel on disconnect", shorter risks
# leaving partial tool side effects in inconsistent state.
DEFAULT_GRACE_SECONDS: float = 5.0

# Poll interval for the disconnect watcher. 500 ms is the compromise
# between disconnect latency and idle CPU.
DISCONNECT_POLL_SECONDS: float = 0.5


# A "runtime call" is a zero-arg callable that returns the runtime's
# async iterator (either ``AsyncIterator[str]`` for non-voice or
# ``AsyncIterator[VoiceStreamEvent]`` for voice).
RuntimeCall = Callable[[], AsyncIterator[Any] | Awaitable[AsyncIterator[Any]]]


async def stream_runtime_with_cancellation(
    *,
    request: Request,
    runtime_call: RuntimeCall,
    voice_mode: bool,
    completion_id: str,
    model: str,
    grace_seconds: float = DEFAULT_GRACE_SECONDS,
    poll_seconds: float = DISCONNECT_POLL_SECONDS,
) -> AsyncIterator[str]:
    """Drive ``runtime_call`` and yield OpenAI SSE lines, handling
    client disconnect by cancelling the runtime task with a grace
    window.

    Args:
        request: The incoming Starlette ``Request`` — polled for
            disconnect via :meth:`Request.is_disconnected`.
        runtime_call: Zero-arg callable that returns the runtime's
            async iterator. Wrapped here so we can drive it on a
            separate task and cancel cleanly on disconnect.
        voice_mode: When True, the runtime yields
            :class:`VoiceStreamEvent`; we channel-filter to
            ack/progress/summary text and word-boundary buffer
            before emitting SSE. When False, the runtime yields
            ``str`` chunks which we forward verbatim — byte-identical
            to 7.4a's output shape.
        completion_id: Stable ``chatcmpl-...`` id used across all
            chunks for this response.
        model: Agent id surfaced as the OpenAI ``model`` field.
        grace_seconds: Seconds to wait for the runtime task to
            finish after cancellation. Default 5.
        poll_seconds: Disconnect-poll cadence. Default 0.5.

    Yields:
        OpenAI SSE lines, ending with a ``finish_reason=stop`` chunk
        and ``data: [DONE]``. On disconnect: yields what was already
        emitted up to detection, then returns without sending the
        stop / done framing (the client is gone).
    """
    chunk_queue: asyncio.Queue[Any] = asyncio.Queue()

    async def _producer() -> None:
        """Drive the runtime iterator and feed the chunk queue."""
        try:
            buffer = WordBoundaryBuffer() if voice_mode else None
            # R2 Track B — U-A safety-net (voice mode only). If the
            # agent emits NO ``<voice_*>`` tags (a non-voice-shaped
            # binding) the channel filter drops everything and Kerux
            # would silently fall back to CONSULT_FALLBACK. We
            # accumulate ``display_text`` here; only flush it AFTER
            # the stream if zero voice-channel content was seen. A
            # voice-shaped agent (emits ≥ one ack/progress/summary)
            # never triggers this path — its display text stays
            # dropped, unchanged.
            display_accum: list[str] = []
            saw_voice_channel = False
            raw = runtime_call()
            # runtime_call may return either an async iterator directly
            # or a coroutine that resolves to one — depends on whether
            # the caller wrapped it.
            iterator: AsyncIterator[Any]
            if asyncio.iscoroutine(raw):
                iterator = await raw
            else:
                iterator = raw  # type: ignore[assignment]
            async for item in iterator:
                if voice_mode:
                    text = voice_event_to_text(item)
                    if text is None:
                        # Not a voice-channel event. Salvage
                        # display_text content in case the whole
                        # stream turns out to be tag-less. Every
                        # other event type (lifecycle open/close,
                        # anything unknown) is still dropped.
                        if getattr(item, "type", None) == "display_text":
                            content = getattr(item, "content", None)
                            if isinstance(content, str) and content:
                                display_accum.append(content)
                        continue
                    saw_voice_channel = True
                    assert buffer is not None
                    emit = buffer.add(text)
                    if emit:
                        await chunk_queue.put(emit)
                else:
                    if isinstance(item, str) and item:
                        await chunk_queue.put(item)
            if buffer is not None:
                remainder = buffer.flush()
                if remainder:
                    await chunk_queue.put(remainder)
            # Safety-net flush: agent emitted zero voice-channel
            # content but did emit display_text. Forward it as one
            # chunk so Kerux gets SOMETHING rather than a silent
            # stream. Kerux rechunks to words downstream.
            if (
                voice_mode
                and not saw_voice_channel
                and display_accum
            ):
                await chunk_queue.put("".join(display_accum))
        finally:
            await chunk_queue.put(_PRODUCER_DONE)

    disconnect_event = asyncio.Event()

    async def _watch_disconnect() -> None:
        """Poll request.is_disconnected() every poll_seconds."""
        try:
            while not disconnect_event.is_set():
                try:
                    if await request.is_disconnected():
                        disconnect_event.set()
                        return
                except Exception:
                    # Some ASGI servers raise on is_disconnected after
                    # response close — treat as disconnect.
                    disconnect_event.set()
                    return
                await asyncio.sleep(poll_seconds)
        except asyncio.CancelledError:
            return

    producer_task = asyncio.create_task(
        _producer(), name=f"voice-shim-producer-{completion_id}",
    )
    watcher_task = asyncio.create_task(
        _watch_disconnect(), name=f"voice-shim-watcher-{completion_id}",
    )

    try:
        while True:
            get_task = asyncio.create_task(chunk_queue.get())
            disconnect_task = asyncio.create_task(disconnect_event.wait())
            done, _ = await asyncio.wait(
                {get_task, disconnect_task},
                return_when=asyncio.FIRST_COMPLETED,
            )

            # Cancel the loser without leaving an orphan task.
            for t in (get_task, disconnect_task):
                if t not in done:
                    t.cancel()

            if disconnect_task in done and disconnect_event.is_set():
                logger.info(
                    "voice-shim: client disconnected mid-stream (%s); "
                    "cancelling runtime task",
                    completion_id,
                )
                producer_task.cancel()
                try:
                    await asyncio.wait_for(
                        producer_task, timeout=grace_seconds,
                    )
                except (TimeoutError, asyncio.CancelledError):
                    logger.info(
                        "voice-shim: runtime task settled after "
                        "cancellation (%s)", completion_id,
                    )
                return

            chunk = get_task.result()
            if isinstance(chunk, _Sentinel):
                break
            yield sse_chunk(
                chunk, completion_id=completion_id, model=model,
            )

        # Producer finished cleanly — emit normal end-of-stream framing.
        yield sse_stop_chunk(
            completion_id=completion_id, model=model,
        )
        yield sse_done()
    finally:
        if not watcher_task.done():
            watcher_task.cancel()
        if not producer_task.done():
            producer_task.cancel()
