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

"""Webhook source adapter (push mode, HTTP).

A FastAPI HTTP server that receives POST requests at
``/webhook/<source_instance>`` and converts each body into an
``EventEnvelope`` via ``ingest()`` + ``EventLog.insert()``. The server
runs in a daemon thread so it never blocks Agora's asyncio event loop;
the insert call itself is dispatched back to the main loop via
``asyncio.run_coroutine_threadsafe()``.

Security (Section 11.5): endpoints can declare a pre-shared secret.
Requests arriving at a secured endpoint must include the secret in the
``X-Agora-Webhook-Secret`` header; missing or mismatched secrets result
in a ``401`` with no event written. The secret value itself is never
logged and is redacted in any header metadata the adapter persists.

Idempotence (Section 4.4): a caller can include an ``idempotency_key``
field in the JSON body. It becomes the envelope's ``source_dedup_key``
so ``EventLog``'s partial unique index catches retransmits. POSTs
without an ``idempotency_key`` are not deduplicated — each request
produces a new event.
"""

from __future__ import annotations

import asyncio
import logging
import socket
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from agora.core.event_adapter import SourceAdapter
from agora.core.event_log import EventLog
from agora.core.models import EventEnvelope, EventPriority, EventSourceType

logger = logging.getLogger(__name__)


_REDACTED_HEADER_VALUE = "[redacted]"
_RELEVANT_HEADERS = (
    "x-agora-webhook-secret",
    "content-type",
    "user-agent",
)
_SECRET_HEADER = "x-agora-webhook-secret"


# ---------------------------------------------------------------------------
# EndpointConfig
# ---------------------------------------------------------------------------


@dataclass
class EndpointConfig:
    """Per-endpoint configuration for the WebhookAdapter.

    Each configured endpoint is addressable at
    ``POST /webhook/<source_instance>`` and carries its own optional
    pre-shared secret, routing hint, and priority.
    """

    source_instance: str
    secret: str | None = None
    intended_agent: str | None = None
    priority: EventPriority = EventPriority.NORMAL


# ---------------------------------------------------------------------------
# WebhookAdapter
# ---------------------------------------------------------------------------


class WebhookAdapter(SourceAdapter):
    """Push-mode HTTP webhook adapter."""

    source_type = EventSourceType.WEBHOOK
    name = "webhook"
    mode = "push"

    _INSERT_TIMEOUT_SECONDS = 5.0

    def __init__(
        self,
        event_log: EventLog,
        loop: asyncio.AbstractEventLoop,
        *,
        endpoints: dict[str, EndpointConfig] | None = None,
        host: str = "127.0.0.1",
        port: int = 8765,
        test_mode: bool = False,
    ) -> None:
        self._event_log = event_log
        self._loop = loop
        self._endpoints: dict[str, EndpointConfig] = dict(endpoints or {})
        self.host = host
        self.port = port
        self.test_mode = test_mode

        self.app: FastAPI | None = None
        self._server_thread: threading.Thread | None = None
        self._running = False

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start(self) -> None:
        """Build the FastAPI app and (outside test_mode) spawn uvicorn."""
        if self._running:
            return

        self.app = self._build_app()
        self._running = True

        if self.test_mode:
            logger.info(
                "WebhookAdapter: started in test_mode (app exposed on self.app; "
                "no HTTP server)"
            )
            return

        # Lazy import so test collections that never instantiate the
        # adapter don't pay the startup cost of uvicorn's runtime.
        import uvicorn

        def _serve() -> None:
            try:
                uvicorn.run(
                    self.app,
                    host=self.host,
                    port=self.port,
                    log_level="warning",
                )
            except Exception:
                logger.exception(
                    "WebhookAdapter: uvicorn terminated abnormally"
                )

        self._server_thread = threading.Thread(
            target=_serve, daemon=True, name="agora-webhook",
        )
        self._server_thread.start()

        if not self._wait_for_listen(timeout=3.0):
            logger.warning(
                "WebhookAdapter: uvicorn did not accept connections on "
                "%s:%d within 3s (continuing anyway)",
                self.host, self.port,
            )
        else:
            logger.info(
                "WebhookAdapter: listening on http://%s:%d (endpoints=%s)",
                self.host, self.port, list(self._endpoints.keys()),
            )

    async def stop(self) -> None:
        """No-op for the live HTTP server (daemon thread exits with process).

        In test_mode, tears down the app reference so a follow-on start()
        rebuilds cleanly. For the real uvicorn thread we rely on
        daemon=True — uvicorn 0.40 has no clean programmatic shutdown for
        a thread-started server, and introducing a Server.should_exit
        toggle here would outweigh the benefit in this phase.
        """
        self._running = False
        if self.test_mode:
            self.app = None
            return
        logger.debug(
            "WebhookAdapter.stop(): uvicorn thread is a daemon and will "
            "exit with the process",
        )

    # ------------------------------------------------------------------
    # poll() — not applicable in push mode
    # ------------------------------------------------------------------

    async def poll(self, event_log: EventLog) -> int:  # type: ignore[override]
        raise NotImplementedError("WebhookAdapter is push-mode.")

    # ------------------------------------------------------------------
    # FastAPI app construction
    # ------------------------------------------------------------------

    def _build_app(self) -> FastAPI:
        app = FastAPI(
            title="Agora webhook adapter",
            docs_url=None,
            redoc_url=None,
            openapi_url=None,
        )

        @app.post("/webhook/{source_instance}")
        async def _receive(source_instance: str, request: Request):
            return await self._handle_post(source_instance, request)

        return app

    async def _handle_post(
        self,
        source_instance: str,
        request: Request,
    ) -> JSONResponse:
        """Shared handler: auth → parse → ingest → insert → respond."""
        endpoint = self._endpoints.get(source_instance)
        if endpoint is None:
            raise HTTPException(
                status_code=404,
                detail=f"No webhook endpoint configured for '{source_instance}'",
            )

        if endpoint.secret is not None:
            supplied = request.headers.get(_SECRET_HEADER)
            if supplied != endpoint.secret:
                # Log at warning level, but never include the actual
                # configured or supplied secret in the log line.
                logger.warning(
                    "WebhookAdapter: auth failure for endpoint '%s' "
                    "(secret missing or mismatched)",
                    source_instance,
                )
                raise HTTPException(status_code=401, detail="Unauthorized")

        try:
            body = await request.json()
        except Exception:
            raise HTTPException(status_code=400, detail="Invalid JSON body")

        if not isinstance(body, dict):
            raise HTTPException(
                status_code=400, detail="JSON body must be an object",
            )

        headers_redacted = self._redact_headers(request.headers)

        envelope = self.ingest({
            "source_instance": source_instance,
            "body": body,
            "headers": headers_redacted,
        })

        try:
            if self._is_on_adapter_loop():
                # Same-loop path (test_mode / ASGI testing): await
                # directly. Using run_coroutine_threadsafe here would
                # deadlock — the loop is already servicing this handler
                # and cannot execute a second coroutine in parallel.
                await asyncio.wait_for(
                    self._event_log.insert(envelope),
                    timeout=self._INSERT_TIMEOUT_SECONDS,
                )
            else:
                # Live HTTP server in a worker thread: schedule on the
                # main loop and block the worker thread while it runs.
                future = asyncio.run_coroutine_threadsafe(
                    self._event_log.insert(envelope), self._loop,
                )
                future.result(timeout=self._INSERT_TIMEOUT_SECONDS)
        except Exception as exc:
            logger.exception(
                "WebhookAdapter: EventLog.insert() failed for endpoint '%s'",
                source_instance,
            )
            return JSONResponse(
                status_code=500,
                content={"status": "error", "detail": str(exc)},
            )

        return JSONResponse(
            status_code=202,
            content={"status": "accepted", "event_id": envelope.event_id},
        )

    # ------------------------------------------------------------------
    # ingest()
    # ------------------------------------------------------------------

    def ingest(self, raw_payload: dict) -> EventEnvelope:
        source_instance = raw_payload["source_instance"]
        body = raw_payload.get("body") or {}
        headers = raw_payload.get("headers") or {}

        endpoint = self._endpoints.get(source_instance)
        intended_agent = endpoint.intended_agent if endpoint else None
        priority = endpoint.priority if endpoint else EventPriority.NORMAL

        idempotency_key = body.get("idempotency_key") if isinstance(body, dict) else None
        thread_key = body.get("thread_key") if isinstance(body, dict) else None

        origin_at = self._parse_origin_at(body)

        metadata: dict[str, Any] = {"headers": headers}
        if idempotency_key:
            metadata["source_dedup_key"] = str(idempotency_key)

        return EventEnvelope(
            source_type=self.source_type,
            source_instance=source_instance,
            origin_at=origin_at,
            thread_key=str(thread_key) if thread_key else None,
            intended_agent=intended_agent,
            priority=priority,
            payload=body,
            metadata=metadata,
        )

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _redact_headers(headers) -> dict[str, str]:
        """Keep only the three headers we care about; redact the secret."""
        out: dict[str, str] = {}
        for h in _RELEVANT_HEADERS:
            value = headers.get(h)
            if value is None:
                continue
            if h == _SECRET_HEADER:
                out[h] = _REDACTED_HEADER_VALUE
            else:
                out[h] = value
        return out

    @staticmethod
    def _parse_origin_at(body: Any) -> datetime | None:
        if not isinstance(body, dict):
            return None
        value = body.get("timestamp")
        if not value:
            return None
        if isinstance(value, datetime):
            return value if value.tzinfo else value.replace(tzinfo=UTC)
        if isinstance(value, str):
            try:
                dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                return None
            return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
        return None

    def _is_on_adapter_loop(self) -> bool:
        """True when the handler is running on self._loop itself.

        In production the webhook handler runs on a worker thread with
        no running loop, so this returns False and the handler dispatches
        the insert via run_coroutine_threadsafe. In ASGI-driven tests
        (test_mode) it runs on the same loop the adapter was built with,
        so the handler must await the insert directly.
        """
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            return False
        return running is self._loop

    def _wait_for_listen(self, timeout: float) -> bool:
        """Poll the configured port with a quick TCP connect."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                with socket.create_connection(
                    (self.host, self.port), timeout=0.2,
                ):
                    return True
            except OSError:
                time.sleep(0.05)
        return False
