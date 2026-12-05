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

"""Tests for WebhookAdapter (Phase 4, Prompt 4).

The adapter is constructed with ``test_mode=True`` so no HTTP server is
bound; HTTPX drives the FastAPI app directly via its ASGI transport.
Test DB: postgresql://agora:agora_dev@localhost:5433/agora_test
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import AsyncIterator

import httpx
import pytest

from agora.agents.webhook_adapter import EndpointConfig, WebhookAdapter
from agora.core.event_log import EventLog
from agora.core.models import EventPriority, EventSourceType


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def event_log(db):
    return EventLog(db)


@pytest.fixture
async def adapter(event_log):
    """Build an adapter with a no-auth and a secret endpoint, in test_mode."""
    loop = asyncio.get_running_loop()
    endpoints = {
        "no-auth": EndpointConfig(source_instance="no-auth"),
        "secured": EndpointConfig(
            source_instance="secured",
            secret="mysecret",
            intended_agent="triage",
        ),
    }
    a = WebhookAdapter(
        event_log=event_log,
        loop=loop,
        endpoints=endpoints,
        test_mode=True,
    )
    await a.start()
    try:
        yield a
    finally:
        await a.stop()


async def _client(adapter: WebhookAdapter) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=adapter.app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://test",
    ) as client:
        yield client


# ---------------------------------------------------------------------------
# ingest()
# ---------------------------------------------------------------------------


class TestIngest:
    def test_basic_payload(self, event_log):
        loop = asyncio.new_event_loop()
        try:
            adapter = WebhookAdapter(
                event_log=event_log,
                loop=loop,
                endpoints={"ci": EndpointConfig(source_instance="ci")},
                test_mode=True,
            )
            raw = {
                "source_instance": "ci",
                "body": {"event": "push", "repo": "agora"},
                "headers": {},
            }
            env = adapter.ingest(raw)
            assert env.source_type == EventSourceType.WEBHOOK
            assert env.source_instance == "ci"
            assert env.payload == {"event": "push", "repo": "agora"}
            assert env.source_dedup_key is None
            assert env.thread_key is None
        finally:
            loop.close()

    def test_idempotency_key_becomes_dedup_key(self, event_log):
        loop = asyncio.new_event_loop()
        try:
            adapter = WebhookAdapter(
                event_log=event_log, loop=loop,
                endpoints={"ci": EndpointConfig(source_instance="ci")},
                test_mode=True,
            )
            env = adapter.ingest({
                "source_instance": "ci",
                "body": {"idempotency_key": "build-42", "event": "push"},
                "headers": {},
            })
            assert env.metadata["source_dedup_key"] == "build-42"
        finally:
            loop.close()

    def test_thread_key_from_body(self, event_log):
        loop = asyncio.new_event_loop()
        try:
            adapter = WebhookAdapter(
                event_log=event_log, loop=loop,
                endpoints={"ci": EndpointConfig(source_instance="ci")},
                test_mode=True,
            )
            env = adapter.ingest({
                "source_instance": "ci",
                "body": {"thread_key": "issue-99", "event": "comment"},
                "headers": {},
            })
            assert env.thread_key == "issue-99"
        finally:
            loop.close()

    def test_intended_agent_and_priority_from_endpoint(self, event_log):
        loop = asyncio.new_event_loop()
        try:
            adapter = WebhookAdapter(
                event_log=event_log, loop=loop,
                endpoints={
                    "routed": EndpointConfig(
                        source_instance="routed",
                        intended_agent="engineering-manager",
                        priority=EventPriority.HIGH,
                    ),
                },
                test_mode=True,
            )
            env = adapter.ingest({
                "source_instance": "routed",
                "body": {"event": "ping"},
                "headers": {},
            })
            assert env.intended_agent == "engineering-manager"
            assert env.priority == EventPriority.HIGH
        finally:
            loop.close()


# ---------------------------------------------------------------------------
# HTTP endpoint behaviour
# ---------------------------------------------------------------------------


class TestHttpEndpoint:
    async def test_valid_post_no_auth(self, db, adapter):
        async for client in _client(adapter):
            resp = await client.post(
                "/webhook/no-auth", json={"event": "ping"},
            )
            break
        assert resp.status_code == 202
        data = resp.json()
        assert data["status"] == "accepted"
        assert "event_id" in data

        rows = await db.fetch(
            "SELECT * FROM event_log WHERE source_type = 'webhook'",
        )
        assert len(rows) == 1

    async def test_correct_secret(self, db, adapter):
        async for client in _client(adapter):
            resp = await client.post(
                "/webhook/secured",
                json={"event": "ping"},
                headers={"X-Agora-Webhook-Secret": "mysecret"},
            )
            break
        assert resp.status_code == 202
        count = await db.fetchval(
            "SELECT COUNT(*) FROM event_log WHERE source_type = 'webhook'",
        )
        assert count == 1

    async def test_wrong_secret_rejected(self, db, adapter):
        async for client in _client(adapter):
            resp = await client.post(
                "/webhook/secured",
                json={"event": "ping"},
                headers={"X-Agora-Webhook-Secret": "wrongsecret"},
            )
            break
        assert resp.status_code == 401
        count = await db.fetchval(
            "SELECT COUNT(*) FROM event_log WHERE source_type = 'webhook'",
        )
        assert count == 0

    async def test_missing_secret_rejected(self, db, adapter):
        async for client in _client(adapter):
            resp = await client.post(
                "/webhook/secured", json={"event": "ping"},
            )
            break
        assert resp.status_code == 401
        count = await db.fetchval(
            "SELECT COUNT(*) FROM event_log WHERE source_type = 'webhook'",
        )
        assert count == 0

    async def test_unknown_source_instance(self, db, adapter):
        async for client in _client(adapter):
            resp = await client.post(
                "/webhook/nonexistent", json={"event": "ping"},
            )
            break
        assert resp.status_code == 404

    async def test_invalid_json(self, db, adapter):
        async for client in _client(adapter):
            resp = await client.post(
                "/webhook/no-auth",
                content=b"not json",
                headers={"Content-Type": "application/json"},
            )
            break
        assert resp.status_code == 400

    async def test_non_object_body_rejected(self, db, adapter):
        async for client in _client(adapter):
            resp = await client.post(
                "/webhook/no-auth", json=[1, 2, 3],
            )
            break
        assert resp.status_code == 400


# ---------------------------------------------------------------------------
# Idempotency via EventLog dedup
# ---------------------------------------------------------------------------


class TestIdempotency:
    async def test_same_idempotency_key_twice_produces_one_event(
        self, db, adapter,
    ):
        body = {"idempotency_key": "build-42", "event": "push"}
        async for client in _client(adapter):
            r1 = await client.post("/webhook/no-auth", json=body)
            r2 = await client.post("/webhook/no-auth", json=body)
            break
        # Both requests return 202 — the adapter does not error on dedup
        # collisions.
        assert r1.status_code == 202
        assert r2.status_code == 202
        count = await db.fetchval(
            "SELECT COUNT(*) FROM event_log "
            "WHERE source_type = 'webhook' AND source_dedup_key = $1",
            "build-42",
        )
        assert count == 1


# ---------------------------------------------------------------------------
# Secret hygiene — never logged, never stored
# ---------------------------------------------------------------------------


class TestSecretHygiene:
    async def test_secret_not_in_event_metadata_or_payload(
        self, db, adapter, event_log,
    ):
        body = {"event": "ping"}
        async for client in _client(adapter):
            resp = await client.post(
                "/webhook/secured",
                json=body,
                headers={"X-Agora-Webhook-Secret": "mysecret"},
            )
            break
        assert resp.status_code == 202
        event_id = resp.json()["event_id"]
        env = await event_log.get_by_id(event_id)
        assert env is not None
        assert "mysecret" not in json.dumps(env.metadata)
        assert "mysecret" not in json.dumps(env.payload)
        # The redacted placeholder must be present in the header copy.
        headers_meta = env.metadata.get("headers", {})
        assert headers_meta.get("x-agora-webhook-secret") == "[redacted]"

    async def test_secret_not_logged_on_success(
        self, db, adapter, caplog,
    ):
        with caplog.at_level(logging.DEBUG):
            async for client in _client(adapter):
                resp = await client.post(
                    "/webhook/secured",
                    json={"event": "ping"},
                    headers={"X-Agora-Webhook-Secret": "mysecret"},
                )
                break
        assert resp.status_code == 202
        joined = "\n".join(r.getMessage() for r in caplog.records)
        assert "mysecret" not in joined

    async def test_secret_not_logged_on_failure(
        self, db, adapter, caplog,
    ):
        with caplog.at_level(logging.DEBUG):
            async for client in _client(adapter):
                resp = await client.post(
                    "/webhook/secured",
                    json={"event": "ping"},
                    headers={"X-Agora-Webhook-Secret": "wrongsecret"},
                )
                break
        assert resp.status_code == 401
        joined = "\n".join(r.getMessage() for r in caplog.records)
        assert "mysecret" not in joined
        assert "wrongsecret" not in joined


# ---------------------------------------------------------------------------
# poll() not applicable
# ---------------------------------------------------------------------------


class TestPollNotSupported:
    async def test_poll_raises(self, event_log):
        loop = asyncio.get_running_loop()
        adapter = WebhookAdapter(
            event_log=event_log, loop=loop,
            endpoints={}, test_mode=True,
        )
        with pytest.raises(NotImplementedError):
            await adapter.poll(event_log)
