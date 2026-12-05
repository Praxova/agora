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

"""FastAPI app for the Phase 7.4 voice shim — non-voice path complete.

This module builds a FastAPI application that exposes
``POST /v1/chat/completions`` and streams Agora agent responses back
in the OpenAI Chat Completions SSE format. The 7.4a iteration:

  - Resolves ``model`` → ``agent_id`` via the registry.
  - Extracts the latest user message from ``messages``.
  - Rejects ``stream=false`` (streaming-only release).
  - Parses ``extra_body.voice_mode`` for visibility but always
    invokes the runtime with ``voice_mode=False``.
  - Streams runtime ``str`` yields as OpenAI SSE chunks, ending with
    a stop chunk + ``[DONE]``.
  - Authenticates every request when ``AGORA_VOICE_SHIM_API_KEY`` is
    set; refuses to start on a non-loopback bind without the env var
    (auth module enforces this at startup, the CLI catches the
    exception).

7.4b plugs voice-mode translation into the streaming loop here
without touching the request path or auth.
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

from agora.core.bus import MessageBus
from agora.core.config import AGENTS_CONFIG_DIR, DATABASE_URL
from agora.core.database import Database
from agora.core.orchestrator import Orchestrator
from agora.core.registry import AgentRegistry
from agora.voice_shim.auth import verify_request_auth
from agora.voice_shim.streaming import stream_runtime_with_cancellation
from agora.voice_shim.translation import (
    extract_latest_user_message,
    openai_error,
    parse_voice_mode,
    require_streaming,
    resolve_agent_id,
)
from agora.voice_shim.ui_context import prepend_ui_context

logger = logging.getLogger(__name__)


def _force_voice_mode() -> bool:
    """True when the operator forces voice-mode via env.

    ``AGORA_VOICE_SHIM_FORCE_VOICE_MODE`` set to one of 1/true/yes/on
    (case-insensitive) enables it. Read per-request -- not at import --
    so tests can monkeypatch it without rebuilding the app.
    """
    return os.environ.get(
        "AGORA_VOICE_SHIM_FORCE_VOICE_MODE", ""
    ).strip().lower() in ("1", "true", "yes", "on")


def _effective_voice_mode(extra_body: dict[str, Any] | None) -> bool:
    """Resolve the request's effective ``voice_mode``.

    Explicit ``extra_body.voice_mode`` always wins. When the field is
    absent, ``AGORA_VOICE_SHIM_FORCE_VOICE_MODE`` lifts the default
    from False to True.

    Why this exists (F2, 2026-06-12): the pinned Unmute commit
    (``kyutai-labs/unmute @ 4f1e394``) has no extra-field passthrough
    on its OpenAI client -- ``unmute/llm/llm_utils.py`` issues a plain
    ``chat.completions.create`` -- so the design's
    ``extra_body.voice_mode`` signal (redesign doc section 7) can never
    arrive from the live voice stack. Without this override, Unmute
    traffic ran agents in non-voice mode: no voice instructions, no
    ack/progress/summary tags, and Unmute read entire raw replies
    aloud. Retire the flag if/when upstream Unmute gains extra-field
    passthrough.
    """
    if isinstance(extra_body, dict) and "voice_mode" in extra_body:
        return parse_voice_mode(extra_body)
    return _force_voice_mode()


# ---------------------------------------------------------------------------
# Lifespan
# ---------------------------------------------------------------------------


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Bring up one shared ``Orchestrator`` per shim process.

    Phase 7.4a locked decision Q3: the shim instantiates its own
    Orchestrator against the shared Postgres + bus. State sharing
    with the GUI / other shim processes is at the database layer
    only — each process holds its own in-memory runtime registry,
    MCP managers, etc.
    """
    db = Database(DATABASE_URL)
    await db.connect()
    registry = AgentRegistry(db)
    await registry.load_from_directory(AGENTS_CONFIG_DIR)
    bus = MessageBus(db)
    orchestrator = Orchestrator(db=db, registry=registry, bus=bus)

    app.state.db = db
    app.state.registry = registry
    app.state.bus = bus
    app.state.orchestrator = orchestrator

    logger.info(
        "voice-shim startup complete — %d agent(s) loaded",
        len(registry.list_agents()),
    )
    try:
        yield
    finally:
        logger.info("voice-shim shutting down")
        try:
            await orchestrator.release_all()
        except Exception:
            logger.exception("error releasing orchestrator")
        try:
            await db.close()
        except Exception:
            logger.exception("error closing database")


# ---------------------------------------------------------------------------
# App + endpoint
# ---------------------------------------------------------------------------


def _attach_routes(app: FastAPI) -> None:
    """Install routes + exception handler on an existing FastAPI app.

    Factored so :func:`create_app` (production, with the real
    lifespan) and :func:`create_test_app` (tests, no lifespan) share
    one route definition.
    """

    @app.exception_handler(HTTPException)
    async def _http_exception(
        request: Request, exc: HTTPException,
    ) -> JSONResponse:
        """Custom HTTPException handler that unwraps OpenAI-shaped
        detail bodies.

        FastAPI's default behaviour wraps ``detail`` in
        ``{"detail": ...}``. OpenAI clients (and Unmute) expect the
        body to be ``{"error": {...}}`` at the top level. When our
        ``openai_error()`` helper raises HTTPException with
        ``detail={"error": {...}}``, this handler returns the detail
        verbatim instead of wrapping it. Other detail shapes fall
        back to FastAPI's default envelope.
        """
        detail = exc.detail
        if isinstance(detail, dict) and "error" in detail:
            return JSONResponse(status_code=exc.status_code, content=detail)
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": detail},
            headers=getattr(exc, "headers", None),
        )

    @app.exception_handler(Exception)
    async def _unhandled(
        request: Request, exc: Exception,
    ) -> JSONResponse:
        logger.exception("voice-shim unhandled error: %s", exc)
        return JSONResponse(
            status_code=500,
            content={
                "error": {
                    "message": "Internal voice-shim error.",
                    "type": "server_error",
                    "code": "internal_error",
                }
            },
        )

    @app.post(
        "/v1/chat/completions",
        dependencies=[Depends(verify_request_auth)],
    )
    async def chat_completions(request: Request) -> Any:
        return await _handle_chat_completion(request)

    @app.get(
        "/v1/models",
        dependencies=[Depends(verify_request_auth)],
    )
    async def list_models(request: Request) -> dict[str, Any]:
        """OpenAI-compatible model list. Each registered Agora agent
        appears as a separate "model" id (matches the
        ``model: <agent_id>`` convention used by
        ``POST /v1/chat/completions``).

        Phase 7.7c — added because Unmute's ``Chatbot.__init__`` calls
        ``openai.models.list()`` during construction to autoselect a
        model name; without this endpoint Unmute crashes its realtime
        WebSocket handler at startup with a 404 from the OpenAI SDK.

        Auth follows the same rule as /v1/chat/completions: when the
        API key env var is set, a valid Bearer is required. When
        loopback-bound without the env var, all requests are
        accepted.
        """
        registry: AgentRegistry = request.app.state.registry
        # Registry exposes a synchronous list of registered AgentConfigs.
        agents = registry.list_agents()
        return {
            "object": "list",
            "data": [
                {
                    "id": a.agent_id,
                    "object": "model",
                    # Created timestamp — fixed value because the
                    # registry doesn't track per-agent creation time
                    # and the OpenAI SDK doesn't care about the value
                    # beyond it being an int.
                    "created": 0,
                    "owned_by": "agora",
                }
                for a in agents
            ],
        }

    @app.post(
        "/history/append",
        dependencies=[Depends(verify_request_auth)],
    )
    async def history_append(request: Request) -> JSONResponse:
        """Append one turn directly into ``conversations``.

        R2 Track B — U-A. Kerux writes its LOCAL voice turns here so
        subsequent escalations reload them into the runtime's
        history. The shim's ``send_message_streaming`` path already
        persists BOTH the user and assistant turn of an escalation
        via the runtime's own ``save_turn`` — Kerux must never route
        escalated turns through this endpoint or they double-write.

        Body::

            {
                "agent": "<agent_id>",
                "role": "user" | "assistant",
                "content": "<text>",
                "metadata": {...}   // optional
            }

        Behaviour:

          - ``agent`` must resolve in the registry — 404 on miss.
          - ``role`` must be ``"user"`` or ``"assistant"`` — 400 on
            miss.
          - ``content`` must be a non-empty string — 400 on miss.
          - ``metadata`` defaults to
            ``{"channel":"voice","generator":"local"}`` when absent;
            used verbatim when present.
          - Inserts DIRECTLY into ``app.state.db`` — does NOT call
            ``orchestrator.get_runtime``. Materialising a runtime
            just to write one row would boot the agent's MCP
            subprocesses, which is wasteful and fragile for a
            single-INSERT operation. The escalation reload above
            picks the row up from Postgres, so any cached runtime's
            in-memory staleness between append and reload is
            irrelevant to Kerux's protocol.

        Returns 202 with a small JSON ack.
        """
        try:
            body = await request.json()
        except Exception as exc:
            raise openai_error(
                status_code=400,
                message="Request body is not valid JSON.",
                code="invalid_json",
            ) from exc

        if not isinstance(body, dict):
            raise openai_error(
                status_code=400,
                message="Request body must be a JSON object.",
                code="invalid_request",
            )

        agent_id = body.get("agent")
        role = body.get("role")
        content = body.get("content")
        metadata = body.get("metadata")

        if not isinstance(agent_id, str) or not agent_id.strip():
            raise openai_error(
                status_code=400,
                message="'agent' is required.",
                code="missing_agent",
            )
        if role not in ("user", "assistant"):
            raise openai_error(
                status_code=400,
                message=(
                    "'role' must be either 'user' or 'assistant'."
                ),
                code="invalid_role",
            )
        if not isinstance(content, str) or not content.strip():
            raise openai_error(
                status_code=400,
                message="'content' must be a non-empty string.",
                code="invalid_content",
            )
        if metadata is not None and not isinstance(metadata, dict):
            raise openai_error(
                status_code=400,
                message="'metadata' must be an object when present.",
                code="invalid_metadata",
            )

        registry: AgentRegistry = request.app.state.registry
        if registry.get(agent_id) is None:
            raise openai_error(
                status_code=404,
                message=f"Unknown agent {agent_id!r}.",
                error_type="invalid_request_error",
                code="agent_not_found",
            )

        # Default provenance identifies Kerux-authored local turns
        # explicitly so a future audit can tell them apart from
        # runtime-authored escalation rows (which the runtime tags
        # with ``generator:"claude"``).
        if metadata is None:
            metadata = {"channel": "voice", "generator": "local"}

        db: Database = request.app.state.db
        await db.execute(
            """INSERT INTO conversations
               (agent_id, role, content, metadata, timestamp)
               VALUES ($1, $2, $3, $4, $5)""",
            agent_id, role, content,
            json.dumps(metadata), datetime.now(UTC),
        )

        logger.info(
            "voice-shim: /history/append %s / %s / %d chars",
            agent_id, role, len(content),
        )
        return JSONResponse(
            status_code=202,
            content={
                "status": "accepted",
                "agent": agent_id,
                "role": role,
            },
        )

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        # Unauthenticated liveness probe. Used by Phase 7.5's
        # voice_stack_smoke.sh and by Unmute's container reaching the
        # shim via host.docker.internal. Intentionally NOT under
        # verify_request_auth — an operator running curl against
        # localhost should not need to set the API key just to confirm
        # the process is up.
        return {"status": "ok"}


def create_app() -> FastAPI:
    """Build the production FastAPI app with the real Orchestrator
    lifespan. uvicorn imports the module-level ``app`` below, which
    invokes this factory."""
    app = FastAPI(
        title="Agora Voice Shim",
        version="0.1.0",
        lifespan=lifespan,
    )
    _attach_routes(app)
    return app


def create_test_app() -> FastAPI:
    """Build a FastAPI app WITHOUT the production lifespan.

    Tests instantiate this, then attach mocked orchestrator + registry
    via ``app.state``. No DB connection, no agent-YAML loading.
    """
    app = FastAPI(
        title="Agora Voice Shim (test)",
        version="0.1.0",
    )
    _attach_routes(app)
    return app


async def _handle_chat_completion(request: Request) -> Any:
    """Validate the incoming OpenAI request, invoke the orchestrator,
    and return a ``StreamingResponse`` of SSE chunks.

    All validation failures raise ``HTTPException`` with OpenAI-shaped
    bodies; FastAPI surfaces them with the right status code. Runtime
    errors mid-stream propagate as 500s via the global exception
    handler.
    """
    try:
        body = await request.json()
    except Exception as exc:
        logger.warning("voice-shim received malformed JSON: %s", exc)
        raise openai_error(
            status_code=400,
            message="Request body is not valid JSON.",
            code="invalid_json",
        ) from exc

    if not isinstance(body, dict):
        raise openai_error(
            status_code=400,
            message="Request body must be a JSON object.",
            code="invalid_request",
        )

    model = body.get("model", "")
    messages = body.get("messages", [])
    stream_flag = body.get("stream", False)
    extra_body = body.get("extra_body")

    require_streaming(stream_flag)
    if not isinstance(messages, list):
        raise openai_error(
            status_code=400,
            message="'messages' must be a list.",
            code="invalid_messages",
        )

    registry: AgentRegistry = request.app.state.registry
    orchestrator: Orchestrator = request.app.state.orchestrator

    agent_id = resolve_agent_id(model, registry)
    prompt = extract_latest_user_message(messages)
    voice_mode = _effective_voice_mode(extra_body)

    # UI-context prepend (Unit 5 of the ui_context_v0 brief). No-op
    # when ``AGORA_SHIM_UI_CONTEXT`` is off; silent skip on any
    # failure so the voice path never degrades because the GUI is
    # closed. Runs BEFORE runtime materialisation so the block rides
    # the runtime's user turn.
    prompt = await prepend_ui_context(prompt)

    completion_id = f"chatcmpl-{uuid.uuid4().hex}"
    logger.info(
        "voice-shim: chat completion %s → %s (%d chars prompt, "
        "voice_mode=%s)",
        completion_id, agent_id, len(prompt), voice_mode,
    )

    runtime = await orchestrator.get_runtime(agent_id)

    # R2 Track B — U-A: reload the agent's history from Postgres so
    # this escalation sees the persisted thread — including turns
    # that Kerux wrote directly via ``POST /history/append`` and any
    # older turns from before this shim process started
    # (``get_runtime`` leaves the runtime's ``_history`` as ``[]``
    # by default; without this reload an escalation only sees turns
    # written after the shim process booted). ``hasattr`` guards the
    # code / hybrid runtimes — the hybrid ``load_history`` returns
    # ``[]`` by design so calling it there is a cheap no-op.
    if hasattr(runtime, "load_history"):
        await runtime.load_history()

    # Phase 7.4b: voice_mode is now honoured. The runtime's @overload
    # narrows the yield type based on the flag; the streaming module
    # owns the branching from there (channel-filter + word-boundary
    # buffer in voice mode; verbatim str forwarding in non-voice).
    # Both modes get the cancellation hook — the only additive change
    # to the 7.4a non-voice output path.
    def _runtime_call():
        return runtime.send_message_streaming(
            prompt, voice_mode=voice_mode,
        )

    return StreamingResponse(
        stream_runtime_with_cancellation(
            request=request,
            runtime_call=_runtime_call,
            voice_mode=voice_mode,
            completion_id=completion_id,
            model=agent_id,
        ),
        media_type="text/event-stream",
    )


# ---------------------------------------------------------------------------
# Module-level app (uvicorn entry point)
# ---------------------------------------------------------------------------

# The CLI passes "agora.voice_shim.server:app" to uvicorn so the
# import is performed once at uvicorn startup, after the auth
# startup-validation check has already passed.
app = create_app()
