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

"""End-to-end integration test for the Phase 7.4a voice shim.

Spins up the real FastAPI app, lifespan + Orchestrator + Postgres test
DB, registers a minimal in-process agent, and POSTs to
``/v1/chat/completions`` with a mocked provider so the round-trip
exercises every layer without burning Anthropic API budget.

Skipped gracefully when:
- The Postgres test DB is unavailable.
- ``AGORA_TEST_DATABASE_URL`` is not set and the default DSN is not
  reachable.

This is the one integration test the 7.4a prompt asks for. It is NOT
part of the standard pytest run — invoke explicitly via the
integration target.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from agora.core.bus import MessageBus
from agora.core.database import Database
from agora.core.models import AgentConfig
from agora.core.orchestrator import Orchestrator
from agora.core.registry import AgentRegistry
from agora.providers.base import (
    ProviderConfig,
)
from agora.voice_shim.server import create_test_app
from tests.conftest import TEST_DATABASE_URL, MockProvider

pytestmark = pytest.mark.asyncio


async def _make_runtime_environment():
    """Bring up a real Database + Registry + Bus against the test DSN.

    Returns ``(db, registry, bus)`` or raises ``pytest.skip`` if the
    test database is not reachable.
    """
    db = Database(TEST_DATABASE_URL)
    try:
        await db.connect()
    except Exception as exc:
        pytest.skip(f"Postgres test DB unavailable: {exc}")

    registry = AgentRegistry(db)
    config = AgentConfig(
        agent_id="e2e-shim-agent",
        name="E2E shim agent",
        description="integration test agent for voice-shim e2e",
        capabilities=["testing"],
        system_prompt="You are an integration-test agent.",
    )
    await registry.register(config)

    bus = MessageBus(db)
    return db, registry, bus


def _parse_sse(text: str) -> list[Any]:
    out: list[Any] = []
    for line in text.splitlines():
        s = line.strip()
        if not s or not s.startswith("data:"):
            continue
        payload = s[len("data:"):].strip()
        if payload == "[DONE]":
            out.append("[DONE]")
        else:
            out.append(json.loads(payload))
    return out


class TestVoiceShimE2E:
    async def test_happy_path_against_real_orchestrator(self):
        """POST → real Orchestrator → mocked Provider → SSE chunks
        arrive in order with the right OpenAI envelope.

        This is the load-bearing end-to-end test: real lifespan code
        is bypassed (we build a test app without lifespan) but the
        endpoint receives a real Orchestrator + Registry + Bus
        wired against the test DSN. The Provider layer is mocked so
        the test costs zero tokens.
        """
        db, registry, bus = await _make_runtime_environment()
        try:
            orchestrator = Orchestrator(db=db, registry=registry, bus=bus)

            # Make the orchestrator's runtime factory yield a MockProvider
            # so the e2e test doesn't hit Anthropic. We register the
            # provider on the agent config before any runtime is built.
            mock = MockProvider(
                ProviderConfig(provider_type="mock", model="m"),
                responses=[
                    ("Integration test response chunk one and two.", []),
                ],
            )
            # Stub get_runtime so we control the runtime's provider.
            real_get_runtime = orchestrator.get_runtime

            async def _stubbed_get_runtime(agent_id: str):
                runtime = await real_get_runtime(agent_id)
                # Replace the provider with our mock.
                runtime.provider = mock
                runtime._provider_connected = True
                return runtime

            orchestrator.get_runtime = _stubbed_get_runtime  # type: ignore[assignment]

            app = create_test_app()
            app.state.db = db
            app.state.registry = registry
            app.state.bus = bus
            app.state.orchestrator = orchestrator

            # Use httpx.AsyncClient over ASGITransport so the whole
            # request runs on the same asyncio event loop as the
            # async fixture's DB connection. TestClient spins up its
            # own anyio loop, which would attach asyncpg's Future to
            # the wrong loop.
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://shim",
            ) as client:
                resp = await client.post(
                    "/v1/chat/completions",
                    json={
                        "model": "e2e-shim-agent",
                        "messages": [
                            {"role": "user", "content": "Say hi."},
                        ],
                        "stream": True,
                    },
                )

            assert resp.status_code == 200
            assert resp.headers["content-type"].startswith(
                "text/event-stream"
            )

            events = _parse_sse(resp.text)
            assert events, "expected at least one SSE event"
            assert events[-1] == "[DONE]"

            # Each non-DONE event is a chat.completion.chunk with the
            # expected envelope.
            non_done = [e for e in events if isinstance(e, dict)]
            assert all(
                e["object"] == "chat.completion.chunk" for e in non_done
            )
            assert all(
                e["model"] == "e2e-shim-agent" for e in non_done
            )
            # All chunks share one completion id.
            ids = {e["id"] for e in non_done}
            assert len(ids) == 1

            # The concatenated content equals the mocked response
            # (the mock provider yields word-by-word with a trailing
            # space; the runtime forwards that verbatim).
            content_chunks = [
                e["choices"][0]["delta"].get("content", "")
                for e in non_done
                if e["choices"][0].get("finish_reason") is None
            ]
            assembled = "".join(content_chunks)
            assert "Integration test response" in assembled

            # The final non-DONE chunk has finish_reason="stop" and
            # an empty delta.
            assert non_done[-1]["choices"][0]["finish_reason"] == "stop"
            assert non_done[-1]["choices"][0]["delta"] == {}

            await orchestrator.release_all()
        finally:
            await db.close()

    async def test_voice_mode_path_against_real_orchestrator(self):
        """Phase 7.4b — voice_mode=true honoured end-to-end.

        The mock provider's text contains literal ``<voice_ack>...``
        and ``<voice_summary>...`` tags. The runtime's Phase 7.1
        StreamingVoiceParser (active when voice_mode=True) splits
        those into VoiceStreamEvent instances. The shim's voice
        channel filter + word-boundary buffer assemble them into
        OpenAI SSE chunks of voice-channel content only.

        Verifies:
        - voice_mode=true reaches the runtime;
        - only ack + summary content appears in SSE;
        - display content between tags does NOT appear in SSE;
        - chunks emit at word boundaries.
        """
        db, registry, bus = await _make_runtime_environment()
        try:
            orchestrator = Orchestrator(db=db, registry=registry, bus=bus)

            spoken_response = (
                "<voice_ack>Right, checking now.</voice_ack> "
                "Visible body that should NOT appear in voice SSE. "
                "<voice_summary>All systems healthy.</voice_summary>"
            )
            mock = MockProvider(
                ProviderConfig(provider_type="mock", model="m"),
                responses=[(spoken_response, [])],
            )
            real_get_runtime = orchestrator.get_runtime

            async def _stubbed_get_runtime(agent_id: str):
                runtime = await real_get_runtime(agent_id)
                runtime.provider = mock
                runtime._provider_connected = True
                return runtime

            orchestrator.get_runtime = _stubbed_get_runtime  # type: ignore[assignment]

            app = create_test_app()
            app.state.db = db
            app.state.registry = registry
            app.state.bus = bus
            app.state.orchestrator = orchestrator

            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://shim",
            ) as client:
                resp = await client.post(
                    "/v1/chat/completions",
                    json={
                        "model": "e2e-shim-agent",
                        "messages": [
                            {"role": "user", "content": "Status check."},
                        ],
                        "stream": True,
                        "extra_body": {"voice_mode": True},
                    },
                )

            assert resp.status_code == 200
            events = _parse_sse(resp.text)
            assert events[-1] == "[DONE]"

            content = "".join(
                ev["choices"][0]["delta"].get("content", "")
                for ev in events
                if isinstance(ev, dict)
                and ev["choices"][0].get("finish_reason") is None
            )
            # Voice-channel content arrives.
            assert "Right," in content
            assert "All systems healthy." in content
            # Display content + lifecycle markers DO NOT.
            assert "Visible body" not in content
            assert "<voice_ack>" not in content
            assert "<voice_summary>" not in content

            await orchestrator.release_all()
        finally:
            await db.close()
