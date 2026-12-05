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

"""Tests for the Phase 7.4a voice-shim HTTP/SSE surface.

Covers:
- Happy-path SSE streaming with OpenAI envelope, ``[DONE]`` framing,
  ordered chunks.
- OpenAI-format error responses for unknown model, missing user
  message, and ``stream=false``.
- The load-bearing 7.4a contract: ``extra_body.voice_mode=true`` is
  PARSED and LOGGED but the runtime is invoked with
  ``voice_mode=False``.
- Auth: per-request Bearer enforcement when the env var is set; and
  the startup validator's non-loopback refusal.

Orchestrator is mocked at the ``send_message_streaming`` boundary so
the tests are headless and deterministic.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from agora.voice_shim.auth import (
    API_KEY_ENV_VAR,
    StartupConfigurationError,
    assert_startup_safe,
)
from agora.voice_shim.server import create_test_app

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _agent(agent_id: str = "test-agent"):
    """Minimal stand-in for an AgentConfig — only needs the agent_id."""
    a = MagicMock()
    a.agent_id = agent_id
    return a


def _build_mock_app(
    *,
    agent_ids: list[str] | None = None,
    chunks: list[str] | None = None,
) -> tuple[Any, MagicMock]:
    """Build a FastAPI app whose lifespan never fires.

    Returns (app, orchestrator_mock). The mock's
    ``get_runtime(...).send_message_streaming(...)`` yields the given
    chunks. The registry mock returns an agent for every agent_id in
    ``agent_ids`` and None otherwise (drives the 404 model_not_found
    path).
    """
    agent_ids = agent_ids or ["test-agent"]
    chunks = chunks or ["Hello ", "world."]

    app = create_test_app()

    # Mock orchestrator + registry — install on app.state so the
    # endpoint reads them as if lifespan had set them up.
    registry = MagicMock()
    registry.get = MagicMock(
        side_effect=lambda mid: _agent(mid) if mid in agent_ids else None,
    )
    # Phase 7.7c — `/v1/models` reads via list_agents(). Stub it from
    # the same id source so tests that exercise the new endpoint pick
    # up the agent_ids list without each test rebuilding the mock.
    registry.list_agents = MagicMock(
        return_value=[_agent(aid) for aid in agent_ids],
    )

    async def _gen():
        for ch in chunks:
            yield ch

    runtime = MagicMock()
    # Replace send_message_streaming with an AsyncMock that returns
    # the async generator. The endpoint calls it once and iterates
    # the return value with `async for`.
    runtime.send_message_streaming = MagicMock(return_value=_gen())
    # R2 Track B — U-A: the escalation path now awaits
    # ``runtime.load_history`` before ``send_message_streaming``. A
    # bare MagicMock's auto-generated attribute returns a MagicMock,
    # which is not awaitable — install an AsyncMock so every existing
    # test keeps passing while the new reload wiring is in place.
    runtime.load_history = AsyncMock(return_value=[])

    orchestrator = MagicMock()
    orchestrator.get_runtime = AsyncMock(return_value=runtime)

    app.state.registry = registry
    app.state.orchestrator = orchestrator
    return app, orchestrator


def _post_chat(
    client: TestClient,
    *,
    model: str = "test-agent",
    messages: list[dict] | None = None,
    stream: bool = True,
    extra_body: dict | None = None,
    headers: dict | None = None,
) -> Any:
    body: dict[str, Any] = {
        "model": model,
        "messages": (
            messages
            if messages is not None
            else [{"role": "user", "content": "Hello"}]
        ),
        "stream": stream,
    }
    if extra_body is not None:
        body["extra_body"] = extra_body
    return client.post(
        "/v1/chat/completions",
        json=body,
        headers=headers or {},
    )


def _parse_sse_lines(text: str) -> list[dict | str]:
    """Parse a raw SSE body into [event_payload, ...] where each item
    is a dict (decoded JSON) or the literal string ``"[DONE]"``."""
    out: list[dict | str] = []
    for line in text.splitlines():
        line = line.strip()
        if not line or not line.startswith("data:"):
            continue
        payload = line[len("data:"):].strip()
        if payload == "[DONE]":
            out.append("[DONE]")
        else:
            out.append(json.loads(payload))
    return out


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------


class TestHappyPath:
    def test_streaming_chunks_arrive_in_order(self):
        app, _ = _build_mock_app(chunks=["Hello ", "from ", "test."])
        with TestClient(app) as client:
            resp = _post_chat(client)
        assert resp.status_code == 200
        events = _parse_sse_lines(resp.text)
        deltas = [
            ev["choices"][0]["delta"].get("content", "")
            for ev in events
            if isinstance(ev, dict)
            and ev["choices"][0].get("finish_reason") is None
        ]
        assert deltas == ["Hello ", "from ", "test."]

    def test_stream_terminates_with_stop_and_done(self):
        app, _ = _build_mock_app(chunks=["x"])
        with TestClient(app) as client:
            resp = _post_chat(client)
        events = _parse_sse_lines(resp.text)
        # Last decoded chunk is a stop chunk; final line is [DONE].
        finish_chunks = [
            ev for ev in events
            if isinstance(ev, dict)
            and ev["choices"][0].get("finish_reason") == "stop"
        ]
        assert len(finish_chunks) == 1
        assert finish_chunks[0]["choices"][0]["delta"] == {}
        assert events[-1] == "[DONE]"

    def test_completion_id_is_stable_across_chunks(self):
        app, _ = _build_mock_app(chunks=["a", "b", "c"])
        with TestClient(app) as client:
            resp = _post_chat(client)
        ids = {
            ev["id"]
            for ev in _parse_sse_lines(resp.text)
            if isinstance(ev, dict)
        }
        assert len(ids) == 1
        (only_id,) = ids
        assert only_id.startswith("chatcmpl-")

    def test_latest_user_message_is_what_runtime_receives(self):
        app, orch = _build_mock_app()
        with TestClient(app) as client:
            _post_chat(
                client,
                messages=[
                    {"role": "system", "content": "you are a tester"},
                    {"role": "user", "content": "older question"},
                    {"role": "assistant", "content": "older answer"},
                    {"role": "user", "content": "the actual prompt"},
                ],
            )
        runtime = await_runtime(orch)
        args, kwargs = runtime.send_message_streaming.call_args
        assert args[0] == "the actual prompt"


def await_runtime(orch_mock: MagicMock) -> MagicMock:
    """Pull the runtime out of the AsyncMock's return — works because
    the endpoint awaits get_runtime once and reuses the result."""
    return orch_mock.get_runtime.return_value


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class TestErrors:
    def test_unknown_model_returns_404_openai_format(self):
        app, _ = _build_mock_app(agent_ids=["test-agent"])
        with TestClient(app) as client:
            resp = _post_chat(client, model="not-a-real-agent")
        assert resp.status_code == 404
        body = resp.json()
        assert "error" in body
        assert body["error"]["code"] == "model_not_found"
        assert body["error"]["type"] == "invalid_request_error"
        assert "not-a-real-agent" in body["error"]["message"]

    def test_no_user_message_returns_400_openai_format(self):
        app, _ = _build_mock_app()
        with TestClient(app) as client:
            resp = _post_chat(
                client,
                messages=[
                    {"role": "system", "content": "no users at all"},
                    {"role": "assistant", "content": "still no user"},
                ],
            )
        assert resp.status_code == 400
        body = resp.json()
        assert body["error"]["code"] == "missing_user_message"

    def test_empty_messages_returns_400(self):
        app, _ = _build_mock_app()
        with TestClient(app) as client:
            resp = _post_chat(client, messages=[])
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == "missing_user_message"

    def test_stream_false_returns_400(self):
        app, _ = _build_mock_app()
        with TestClient(app) as client:
            resp = _post_chat(client, stream=False)
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == "streaming_required"

    def test_missing_model_returns_400(self):
        app, _ = _build_mock_app()
        with TestClient(app) as client:
            resp = _post_chat(client, model="")
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == "missing_model"


# ---------------------------------------------------------------------------
# voice_mode=true is parsed-but-ignored (load-bearing 7.4a contract)
# ---------------------------------------------------------------------------


class TestVoiceModeForwarding:
    """Phase 7.4b: voice_mode is now ACTED ON, not parsed-and-ignored.
    The 7.4a contract that ``extra_body.voice_mode=true`` was downcast
    to ``False`` before reaching the runtime is explicitly lifted here.
    The 7.4a default-omitted test stays — the default is still
    ``voice_mode=False``.
    """

    def test_runtime_invoked_with_voice_mode_true_when_extra_body_says_true(
        self,
    ):
        app, orch = _build_mock_app(chunks=["ok"])
        with TestClient(app) as client:
            resp = _post_chat(
                client,
                extra_body={"voice_mode": True},
            )
        assert resp.status_code == 200
        runtime = await_runtime(orch)
        runtime.send_message_streaming.assert_called_once()
        _, kwargs = runtime.send_message_streaming.call_args
        assert kwargs.get("voice_mode") is True, (
            "Phase 7.4b contract: voice_mode=true must be forwarded "
            "to the runtime. The runtime received "
            f"voice_mode={kwargs.get('voice_mode')!r}."
        )

    def test_runtime_invoked_with_voice_mode_false_when_extra_body_omitted(
        self, monkeypatch,
    ):
        monkeypatch.delenv(
            "AGORA_VOICE_SHIM_FORCE_VOICE_MODE", raising=False,
        )
        app, orch = _build_mock_app(chunks=["ok"])
        with TestClient(app) as client:
            _post_chat(client)
        runtime = await_runtime(orch)
        _, kwargs = runtime.send_message_streaming.call_args
        assert kwargs.get("voice_mode") is False

    def test_runtime_invoked_with_voice_mode_false_when_extra_body_says_false(
        self, monkeypatch,
    ):
        monkeypatch.delenv(
            "AGORA_VOICE_SHIM_FORCE_VOICE_MODE", raising=False,
        )
        app, orch = _build_mock_app(chunks=["ok"])
        with TestClient(app) as client:
            _post_chat(client, extra_body={"voice_mode": False})
        runtime = await_runtime(orch)
        _, kwargs = runtime.send_message_streaming.call_args
        assert kwargs.get("voice_mode") is False

    def test_force_env_flag_lifts_default_when_extra_body_omitted(
        self, monkeypatch,
    ):
        """F2 (2026-06-12): the pinned Unmute commit cannot send
        extra_body.voice_mode, so the operator forces the voice-mode
        default via AGORA_VOICE_SHIM_FORCE_VOICE_MODE. Field omitted
        + flag set -> runtime gets voice_mode=True."""
        monkeypatch.setenv("AGORA_VOICE_SHIM_FORCE_VOICE_MODE", "1")
        app, orch = _build_mock_app(chunks=["ok"])
        with TestClient(app) as client:
            _post_chat(client)
        runtime = await_runtime(orch)
        _, kwargs = runtime.send_message_streaming.call_args
        assert kwargs.get("voice_mode") is True

    def test_force_env_flag_does_not_override_explicit_false(
        self, monkeypatch,
    ):
        """The flag lifts the DEFAULT; explicit client intent wins.
        Harness raw-mode runs against a force-enabled shim keep
        working by sending extra_body.voice_mode=false."""
        monkeypatch.setenv("AGORA_VOICE_SHIM_FORCE_VOICE_MODE", "1")
        app, orch = _build_mock_app(chunks=["ok"])
        with TestClient(app) as client:
            _post_chat(client, extra_body={"voice_mode": False})
        runtime = await_runtime(orch)
        _, kwargs = runtime.send_message_streaming.call_args
        assert kwargs.get("voice_mode") is False

    def test_force_env_flag_disabled_values_keep_default_false(
        self, monkeypatch,
    ):
        monkeypatch.setenv("AGORA_VOICE_SHIM_FORCE_VOICE_MODE", "0")
        app, orch = _build_mock_app(chunks=["ok"])
        with TestClient(app) as client:
            _post_chat(client)
        runtime = await_runtime(orch)
        _, kwargs = runtime.send_message_streaming.call_args
        assert kwargs.get("voice_mode") is False


# ---------------------------------------------------------------------------
# Per-request auth
# ---------------------------------------------------------------------------


class TestListModels:
    """Phase 7.7c — OpenAI-compatible `GET /v1/models` endpoint.

    Added because Unmute's Chatbot.__init__ calls openai.models.list()
    during construction; without this endpoint Unmute crashes its
    realtime WS handler at startup with a 404 from the OpenAI SDK.
    """

    def test_returns_openai_shaped_list_of_registered_agents(self):
        app, _ = _build_mock_app(agent_ids=["agent-a", "agent-b"])
        with TestClient(app) as client:
            resp = client.get("/v1/models")
        assert resp.status_code == 200
        body = resp.json()
        assert body["object"] == "list"
        ids = {m["id"] for m in body["data"]}
        assert ids == {"agent-a", "agent-b"}
        for m in body["data"]:
            assert m["object"] == "model"
            assert m["owned_by"] == "agora"

    def test_empty_registry_returns_empty_list(self):
        app, _ = _build_mock_app(agent_ids=[])
        # _build_mock_app drives `registry.get` per id but
        # `list_agents` needs to return empty too.
        app.state.registry.list_agents = MagicMock(return_value=[])
        with TestClient(app) as client:
            resp = client.get("/v1/models")
        assert resp.status_code == 200
        assert resp.json() == {"object": "list", "data": []}

    def test_models_endpoint_under_per_request_auth(self, monkeypatch):
        monkeypatch.setenv(API_KEY_ENV_VAR, "super-secret")
        app, _ = _build_mock_app(agent_ids=["agent-a"])
        with TestClient(app) as client:
            # No bearer → 401.
            resp = client.get("/v1/models")
            assert resp.status_code == 401
            # With bearer → 200.
            resp = client.get(
                "/v1/models",
                headers={"Authorization": "Bearer super-secret"},
            )
            assert resp.status_code == 200


class TestPerRequestAuth:
    def test_no_auth_when_env_var_unset(self, monkeypatch):
        monkeypatch.delenv(API_KEY_ENV_VAR, raising=False)
        app, _ = _build_mock_app()
        with TestClient(app) as client:
            resp = _post_chat(client)
        assert resp.status_code == 200

    def test_missing_header_with_env_var_set_returns_401(self, monkeypatch):
        monkeypatch.setenv(API_KEY_ENV_VAR, "super-secret")
        app, _ = _build_mock_app()
        with TestClient(app) as client:
            resp = _post_chat(client)
        assert resp.status_code == 401
        body = resp.json()
        assert body["error"]["code"] == "missing_authorization"

    def test_wrong_key_returns_401(self, monkeypatch):
        monkeypatch.setenv(API_KEY_ENV_VAR, "super-secret")
        app, _ = _build_mock_app()
        with TestClient(app) as client:
            resp = _post_chat(
                client, headers={"Authorization": "Bearer wrong-key"},
            )
        assert resp.status_code == 401
        assert resp.json()["error"]["code"] == "invalid_api_key"

    def test_correct_key_returns_200(self, monkeypatch):
        monkeypatch.setenv(API_KEY_ENV_VAR, "super-secret")
        app, _ = _build_mock_app(chunks=["yes"])
        with TestClient(app) as client:
            resp = _post_chat(
                client, headers={"Authorization": "Bearer super-secret"},
            )
        assert resp.status_code == 200

    def test_malformed_header_returns_401(self, monkeypatch):
        monkeypatch.setenv(API_KEY_ENV_VAR, "super-secret")
        app, _ = _build_mock_app()
        with TestClient(app) as client:
            resp = _post_chat(
                client, headers={"Authorization": "Basic xyz"},
            )
        assert resp.status_code == 401
        assert resp.json()["error"]["code"] == "missing_authorization"

    def test_healthz_does_not_require_auth(self, monkeypatch):
        # Liveness must work without the API key — operator-facing
        # probes and intra-container reachability checks shouldn't
        # need a credential. Added in Phase 7.5 alongside the Unmute
        # stack so scripts/voice_stack_smoke.sh has something to hit.
        monkeypatch.setenv(API_KEY_ENV_VAR, "super-secret")
        app, _ = _build_mock_app()
        with TestClient(app) as client:
            resp = client.get("/healthz")
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok"}


# ---------------------------------------------------------------------------
# Startup validator (function-level — no uvicorn launch)
# ---------------------------------------------------------------------------


class TestStartupValidator:
    @pytest.mark.parametrize(
        "host", ["127.0.0.1", "localhost", "::1"],
    )
    def test_loopback_host_no_env_var_ok(self, host):
        assert_startup_safe(host, env={})  # no env var, no API key needed

    @pytest.mark.parametrize(
        "host", ["127.0.0.1", "localhost", "::1"],
    )
    def test_loopback_host_with_env_var_ok(self, host):
        assert_startup_safe(host, env={API_KEY_ENV_VAR: "k"})

    @pytest.mark.parametrize(
        "host", ["0.0.0.0", "10.0.0.5", "192.168.1.10", "shim.example.com"],
    )
    def test_non_loopback_without_env_var_raises(self, host):
        with pytest.raises(StartupConfigurationError) as exc_info:
            assert_startup_safe(host, env={})
        assert host in str(exc_info.value) or "non-loopback" in str(
            exc_info.value
        )

    def test_non_loopback_with_env_var_ok(self):
        assert_startup_safe("0.0.0.0", env={API_KEY_ENV_VAR: "k"})

    def test_empty_env_var_treated_as_unset(self):
        # An empty string is falsy and should NOT satisfy the
        # non-loopback requirement.
        with pytest.raises(StartupConfigurationError):
            assert_startup_safe("0.0.0.0", env={API_KEY_ENV_VAR: ""})


# ---------------------------------------------------------------------------
# Phase 7.7a — auth gap closure regression guard
#
# The compose overlay must declare KYUTAI_LLM_API_KEY on the
# unmute-backend service, sourcing it from AGORA_VOICE_SHIM_API_KEY.
# This is the load-bearing closure of the §13 auth-gap flag — a
# future refactor that quietly drops the line would silently
# re-introduce the 401 problem from 7.6b-2.
# ---------------------------------------------------------------------------


class TestComposeAuthWiring:

    def _compose_path(self) -> str:
        from pathlib import Path
        # tests/unit/test_voice_shim.py → tests/unit → tests → repo root
        return str(
            Path(__file__).resolve().parents[2]
            / "docker-compose.unmute.yml"
        )

    def test_compose_declares_kyutai_llm_api_key_on_backend(self):
        """The unmute-backend service must declare KYUTAI_LLM_API_KEY
        in its environment block. Upstream Unmute reads this var and
        passes it to its OpenAI client (unmute/llm/llm_utils.py); the
        SDK then sends it as Bearer to the shim. Without this, the
        shim's `verify_request_auth` 401s every real LLM call.

        Regression guard for Phase 7.7a — closure of the §13
        auth-gap flag.
        """
        with open(self._compose_path()) as f:
            compose = f.read()
        assert "KYUTAI_LLM_API_KEY" in compose, (
            "docker-compose.unmute.yml must declare KYUTAI_LLM_API_KEY "
            "on the unmute-backend service so Unmute can authenticate "
            "to the shim (Phase 7.7a §13 closure)."
        )

    def test_compose_sources_kyutai_llm_api_key_from_shim_key(self):
        """The key on the unmute-backend side must be the SAME var
        the shim reads on its side — one secret, both endpoints
        authenticate. Verify by string-matching that the
        KYUTAI_LLM_API_KEY value is sourced from
        AGORA_VOICE_SHIM_API_KEY in the compose file."""
        with open(self._compose_path()) as f:
            compose = f.read()
        # Match against the substitution pattern; tolerate the `:?…`
        # required-form syntax.
        assert "KYUTAI_LLM_API_KEY:" in compose
        # Find the line with KYUTAI_LLM_API_KEY: and verify it
        # references AGORA_VOICE_SHIM_API_KEY.
        for line in compose.splitlines():
            if line.strip().startswith("KYUTAI_LLM_API_KEY:"):
                assert "AGORA_VOICE_SHIM_API_KEY" in line, (
                    f"Expected KYUTAI_LLM_API_KEY to source from "
                    f"AGORA_VOICE_SHIM_API_KEY; got: {line!r}"
                )
                return
        raise AssertionError(
            "KYUTAI_LLM_API_KEY line not found in compose file"
        )


# ---------------------------------------------------------------------------
# Phase 7.4b — voice-mode translation + cancellation
# ---------------------------------------------------------------------------


from agora.voice.streaming import VoiceStreamEvent  # noqa: E402
from agora.voice_shim.streaming import (  # noqa: E402
    WordBoundaryBuffer,
    voice_event_to_text,
)


def _voice_event_stream(events: list[VoiceStreamEvent]):
    """Build a mock app whose runtime yields the given VoiceStreamEvents.

    Returns (app, orchestrator_mock) matching _build_mock_app's shape.
    """
    app = create_test_app()

    registry = MagicMock()
    registry.get = MagicMock(side_effect=lambda mid: _agent(mid))

    async def _gen():
        for ev in events:
            yield ev

    runtime = MagicMock()
    runtime.send_message_streaming = MagicMock(return_value=_gen())
    # R2 Track B — U-A: same reason as ``_build_mock_app`` — the
    # escalation path awaits ``runtime.load_history`` before invoking
    # ``send_message_streaming``.
    runtime.load_history = AsyncMock(return_value=[])

    orchestrator = MagicMock()
    orchestrator.get_runtime = AsyncMock(return_value=runtime)

    app.state.registry = registry
    app.state.orchestrator = orchestrator
    return app, orchestrator


# ----- WordBoundaryBuffer ---------------------------------------------------


class TestWordBoundaryBuffer:
    def test_no_whitespace_buffers(self):
        buf = WordBoundaryBuffer()
        assert buf.add("Hel") == ""
        assert buf.add("lo") == ""
        assert buf.flush() == "Hello"

    def test_emits_up_to_last_whitespace(self):
        buf = WordBoundaryBuffer()
        assert buf.add("Hello wor") == "Hello "
        assert buf.add("ld and") == "world "
        assert buf.flush() == "and"

    def test_multiple_words_in_single_add(self):
        buf = WordBoundaryBuffer()
        out = buf.add("one two three four ")
        assert out == "one two three four "
        assert buf.flush() == ""

    def test_newline_and_tab_are_word_boundaries(self):
        buf = WordBoundaryBuffer()
        assert buf.add("line1\nline2\tend") == "line1\nline2\t"
        assert buf.flush() == "end"

    def test_empty_input_is_noop(self):
        buf = WordBoundaryBuffer()
        assert buf.add("") == ""
        assert buf.flush() == ""

    def test_concatenated_emits_equal_original(self):
        """The load-bearing invariant: no characters lost across the
        add() / flush() lifecycle, regardless of how text is sliced."""
        chunks = ["He", "llo wor", "ld. This is a tes", "t."]
        buf = WordBoundaryBuffer()
        out = "".join(buf.add(c) for c in chunks) + buf.flush()
        assert out == "Hello world. This is a test."


# ----- Voice-channel filter -------------------------------------------------


class TestVoiceEventFilter:
    @pytest.mark.parametrize(
        "event_type",
        ["ack_text", "progress_text", "summary_text"],
    )
    def test_channel_text_events_pass_through(self, event_type):
        out = voice_event_to_text(VoiceStreamEvent(event_type, "x"))
        assert out == "x"

    @pytest.mark.parametrize(
        "event_type",
        [
            "display_text",
            "ack_open", "ack_close",
            "progress_open", "progress_close",
            "summary_open", "summary_close",
        ],
    )
    def test_non_channel_events_dropped(self, event_type):
        out = voice_event_to_text(VoiceStreamEvent(event_type, "x"))
        assert out is None


# ----- Voice happy path through the shim ------------------------------------


def _collect_content(text: str) -> str:
    """Concatenate all delta.content fragments from an SSE body."""
    out = []
    for ev in _parse_sse_lines(text):
        if isinstance(ev, dict):
            content = ev["choices"][0]["delta"].get("content")
            if content:
                out.append(content)
    return "".join(out)


class TestVoiceHappyPath:
    def test_only_voice_channel_content_reaches_sse(self):
        events = [
            VoiceStreamEvent("ack_open"),
            VoiceStreamEvent("ack_text", "Right. "),
            VoiceStreamEvent("ack_close"),
            VoiceStreamEvent("display_text", "DROP_ME_DISPLAY "),
            VoiceStreamEvent("summary_open"),
            VoiceStreamEvent("summary_text", "All done."),
            VoiceStreamEvent("summary_close"),
        ]
        app, _ = _voice_event_stream(events)
        with TestClient(app) as client:
            resp = _post_chat(client, extra_body={"voice_mode": True})

        assert resp.status_code == 200
        content = _collect_content(resp.text)
        assert "Right." in content
        assert "All done." in content
        # display_text content + lifecycle events DROPPED.
        assert "DROP_ME_DISPLAY" not in content
        # Lifecycle markers never make it into delta content.
        assert "ack_open" not in resp.text
        assert "summary_close" not in resp.text

    def test_voice_content_arrives_in_order(self):
        events = [
            VoiceStreamEvent("ack_text", "First. "),
            VoiceStreamEvent("progress_text", "Middle. "),
            VoiceStreamEvent("summary_text", "Last."),
        ]
        app, _ = _voice_event_stream(events)
        with TestClient(app) as client:
            resp = _post_chat(client, extra_body={"voice_mode": True})
        content = _collect_content(resp.text)
        assert content.index("First.") < content.index("Middle.")
        assert content.index("Middle.") < content.index("Last.")


# ----- Word-boundary buffering through the shim -----------------------------


class TestWordBoundaryThroughShim:
    def test_words_split_across_events_emit_at_word_boundaries(self):
        """Worst case: a single word splits across consecutive events.
        The shim must emit at word boundaries, not event boundaries —
        otherwise TTS receives half-words and produces audible glitches."""
        events = [
            VoiceStreamEvent("ack_text", "Hel"),
            VoiceStreamEvent("ack_text", "lo wor"),
            VoiceStreamEvent("ack_text", "ld."),
        ]
        app, _ = _voice_event_stream(events)
        with TestClient(app) as client:
            resp = _post_chat(client, extra_body={"voice_mode": True})
        content = _collect_content(resp.text)
        assert content == "Hello world."

        # AND: no SSE chunk should contain a mid-word split.
        # Each non-DONE delta.content should be either empty, end in
        # whitespace, or be the final flushed remainder.
        non_done = [
            ev for ev in _parse_sse_lines(resp.text)
            if isinstance(ev, dict)
            and ev["choices"][0].get("finish_reason") is None
        ]
        deltas = [
            ev["choices"][0]["delta"].get("content", "")
            for ev in non_done
        ]
        # "Hel" never reaches the wire (still buffered when next event
        # arrives); "Hello " reaches the wire on the first whitespace;
        # "world." reaches the wire via flush at end-of-stream.
        assert "Hel" not in deltas
        # Concatenation is correct (the round-trip invariant).
        assert "".join(deltas) == "Hello world."

    def test_trailing_word_flushed_at_end_of_stream(self):
        events = [
            VoiceStreamEvent("ack_text", "complete word "),
            VoiceStreamEvent("summary_text", "trailing"),
        ]
        app, _ = _voice_event_stream(events)
        with TestClient(app) as client:
            resp = _post_chat(client, extra_body={"voice_mode": True})
        content = _collect_content(resp.text)
        assert content == "complete word trailing"


# ----- Tool-call invisibility ----------------------------------------------


class TestToolCallInvisibility:
    def test_no_tool_calls_field_anywhere_in_sse_output(self):
        """Structural guarantee: the runtime's text yield never carries
        tool-call structure; the shim's SSE envelope has no tool_calls
        field by construction. Pin it explicitly so a future refactor
        that wires tool calls into the wire (e.g., to mimic OpenAI's
        function-calling SSE shape) trips this test loudly."""
        events = [
            VoiceStreamEvent("ack_text", "Looking it up. "),
            VoiceStreamEvent("display_text", "tool round 1 internal "),
            VoiceStreamEvent("display_text", "tool round 2 internal "),
            VoiceStreamEvent("summary_text", "Done."),
        ]
        app, _ = _voice_event_stream(events)
        with TestClient(app) as client:
            resp = _post_chat(client, extra_body={"voice_mode": True})
        # Whole SSE body must contain NO "tool_calls" substring.
        assert "tool_calls" not in resp.text
        # And no "function_call" either (the OpenAI legacy shape).
        assert "function_call" not in resp.text


# ----- Cancellation --------------------------------------------------------


class _FakeRequestWithDisconnect:
    """Mock Request whose ``is_disconnected()`` returns True after a
    configured number of polls. Lets cancellation tests run headlessly
    without setting up an actual HTTP server + abort."""

    def __init__(self, polls_until_disconnect: int) -> None:
        self._polls = polls_until_disconnect
        self._count = 0

    async def is_disconnected(self) -> bool:
        self._count += 1
        return self._count > self._polls


class TestCancellation:
    """The shim wraps the runtime call in an asyncio.Task and watches
    request.is_disconnected() in a parallel task. On disconnect: cancel
    the runtime task, await with a 5-second grace, exit the request
    handler. Both modes get this behaviour."""

    async def _run_with_disconnect(
        self,
        voice_mode: bool,
        polls_until_disconnect: int = 0,
        chunks_per_emit: int = 5,
    ):
        """Drive ``stream_runtime_with_cancellation`` directly with a
        slow runtime + a fake disconnect-after-N-polls request.

        Returns the list of SSE strings yielded BEFORE the cancellation
        was detected.
        """
        from agora.voice_shim.streaming import stream_runtime_with_cancellation

        produced_chunks: list[str] = []
        runtime_cancelled = asyncio.Event()

        if voice_mode:
            async def _runtime_iter():
                try:
                    for i in range(chunks_per_emit):
                        await asyncio.sleep(0.05)
                        yield VoiceStreamEvent(
                            "ack_text", f"chunk{i} ",
                        )
                except asyncio.CancelledError:
                    runtime_cancelled.set()
                    raise
        else:
            async def _runtime_iter():
                try:
                    for i in range(chunks_per_emit):
                        await asyncio.sleep(0.05)
                        yield f"chunk{i} "
                except asyncio.CancelledError:
                    runtime_cancelled.set()
                    raise

        fake_request = _FakeRequestWithDisconnect(polls_until_disconnect)

        gen = stream_runtime_with_cancellation(
            request=fake_request,  # type: ignore[arg-type]
            runtime_call=_runtime_iter,
            voice_mode=voice_mode,
            completion_id="chatcmpl-test",
            model="test-agent",
            grace_seconds=1.0,
            poll_seconds=0.05,
        )
        async for chunk in gen:
            produced_chunks.append(chunk)

        return produced_chunks, runtime_cancelled

    async def test_voice_mode_cancels_on_disconnect(self):
        produced, cancelled = await self._run_with_disconnect(
            voice_mode=True, polls_until_disconnect=2, chunks_per_emit=20,
        )
        # Disconnect detection terminated the stream early — no stop /
        # DONE framing was emitted.
        joined = "".join(produced)
        assert "[DONE]" not in joined
        assert '"finish_reason": "stop"' not in joined
        # And the runtime task observed cancellation.
        await asyncio.sleep(0)  # give the cancellation propagation a tick
        # We can't rely on cancelled.is_set() with timing, but we can
        # assert the stream terminated before all 20 chunks arrived.
        assert len(produced) < 20

    async def test_non_voice_mode_cancels_on_disconnect(self):
        produced, _ = await self._run_with_disconnect(
            voice_mode=False, polls_until_disconnect=2, chunks_per_emit=20,
        )
        joined = "".join(produced)
        assert "[DONE]" not in joined
        assert '"finish_reason": "stop"' not in joined
        assert len(produced) < 20

    async def test_no_disconnect_completes_normally(self):
        """Control: when the fake request never disconnects, the stream
        completes with stop + [DONE] and all chunks emit."""
        produced, _ = await self._run_with_disconnect(
            voice_mode=False,
            polls_until_disconnect=10_000,  # effectively never
            chunks_per_emit=3,
        )
        joined = "".join(produced)
        assert "[DONE]" in joined
        assert '"finish_reason": "stop"' in joined


# ---------------------------------------------------------------------------
# R2 Track B — U-A: POST /history/append
# ---------------------------------------------------------------------------


def _build_history_append_app(
    *, agent_ids: list[str] | None = None,
) -> tuple[Any, MagicMock]:
    """Test app with a mock DB that records execute calls.

    Returns (app, db_mock). db_mock.execute is an AsyncMock; assert on
    its call_args to verify the INSERT was fired with the right shape.
    """
    agent_ids = agent_ids or ["test-agent"]
    app = create_test_app()

    registry = MagicMock()
    registry.get = MagicMock(
        side_effect=lambda mid: _agent(mid) if mid in agent_ids else None,
    )
    registry.list_agents = MagicMock(
        return_value=[_agent(aid) for aid in agent_ids],
    )

    db = MagicMock()
    db.execute = AsyncMock(return_value="INSERT 0 1")

    orchestrator = MagicMock()
    orchestrator.get_runtime = AsyncMock(return_value=MagicMock())

    app.state.registry = registry
    app.state.orchestrator = orchestrator
    app.state.db = db
    return app, db


class TestHistoryAppend:
    """The write surface U-B targets. Direct INSERT — must NOT invoke
    ``get_runtime``, which would boot MCP subprocesses."""

    def test_happy_path_inserts_row_with_default_metadata(self):
        app, db = _build_history_append_app()
        with TestClient(app) as client:
            r = client.post(
                "/history/append",
                json={
                    "agent": "test-agent",
                    "role": "user",
                    "content": "hello from kerux",
                },
            )
        assert r.status_code == 202
        body = r.json()
        assert body["status"] == "accepted"
        assert body["agent"] == "test-agent"
        assert body["role"] == "user"

        # Verify the SQL shape.
        db.execute.assert_awaited_once()
        args = db.execute.await_args.args
        assert "INSERT INTO conversations" in args[0]
        # args[1..5] = agent_id, role, content, metadata_json, timestamp
        assert args[1] == "test-agent"
        assert args[2] == "user"
        assert args[3] == "hello from kerux"
        assert json.loads(args[4]) == {
            "channel": "voice", "generator": "local",
        }

    def test_happy_path_uses_supplied_metadata_verbatim(self):
        """Custom metadata replaces the default — used as-given."""
        app, db = _build_history_append_app()
        with TestClient(app) as client:
            r = client.post(
                "/history/append",
                json={
                    "agent": "test-agent",
                    "role": "assistant",
                    "content": "sure thing",
                    "metadata": {
                        "channel": "typed", "generator": "local",
                        "note": "operator-authored",
                    },
                },
            )
        assert r.status_code == 202
        args = db.execute.await_args.args
        assert json.loads(args[4]) == {
            "channel": "typed", "generator": "local",
            "note": "operator-authored",
        }

    def test_unknown_agent_returns_404(self):
        app, db = _build_history_append_app(agent_ids=["known"])
        with TestClient(app) as client:
            r = client.post(
                "/history/append",
                json={
                    "agent": "unknown",
                    "role": "user",
                    "content": "hi",
                },
            )
        assert r.status_code == 404
        body = r.json()
        assert "error" in body
        assert body["error"]["code"] == "agent_not_found"
        db.execute.assert_not_awaited()

    def test_bad_role_returns_400(self):
        app, db = _build_history_append_app()
        with TestClient(app) as client:
            r = client.post(
                "/history/append",
                json={
                    "agent": "test-agent",
                    "role": "system",   # not user/assistant
                    "content": "yo",
                },
            )
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "invalid_role"
        db.execute.assert_not_awaited()

    def test_empty_content_returns_400(self):
        app, db = _build_history_append_app()
        with TestClient(app) as client:
            r = client.post(
                "/history/append",
                json={
                    "agent": "test-agent",
                    "role": "user",
                    "content": "   ",   # whitespace-only
                },
            )
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "invalid_content"
        db.execute.assert_not_awaited()

    def test_missing_agent_returns_400(self):
        app, db = _build_history_append_app()
        with TestClient(app) as client:
            r = client.post(
                "/history/append",
                json={"role": "user", "content": "hi"},
            )
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "missing_agent"

    def test_metadata_wrong_type_returns_400(self):
        """metadata must be an object when present."""
        app, db = _build_history_append_app()
        with TestClient(app) as client:
            r = client.post(
                "/history/append",
                json={
                    "agent": "test-agent",
                    "role": "user",
                    "content": "hi",
                    "metadata": "not an object",
                },
            )
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "invalid_metadata"
        db.execute.assert_not_awaited()

    def test_route_does_not_call_get_runtime(self):
        """Load-bearing: materialising a runtime just to insert one
        row would boot the agent's MCP subprocesses. Direct INSERT
        only. This test locks that contract in."""
        app, db = _build_history_append_app()
        with TestClient(app) as client:
            r = client.post(
                "/history/append",
                json={
                    "agent": "test-agent",
                    "role": "user",
                    "content": "hi",
                },
            )
        assert r.status_code == 202
        app.state.orchestrator.get_runtime.assert_not_awaited()


# ---------------------------------------------------------------------------
# R2 Track B — U-A: escalation reloads history before send_message_streaming
# ---------------------------------------------------------------------------


class TestEscalationReloadsHistory:
    """The reload is the other half of the append/reload cycle. Without
    it, Kerux's local turns land in Postgres and never reach the
    runtime's in-memory history — the escalation would see only turns
    since the shim booted."""

    def test_load_history_is_called_before_send_message_streaming(self):
        """Spy on both methods and assert the ordering."""
        app, orchestrator = _build_mock_app(chunks=["ok"])

        runtime = orchestrator.get_runtime.return_value
        # Track the order of calls across both methods.
        call_order: list[str] = []
        runtime.load_history = AsyncMock(
            side_effect=lambda: call_order.append("load_history"),
        )

        original_stream = runtime.send_message_streaming

        def _spy(*args: Any, **kwargs: Any):
            call_order.append("send_message_streaming")
            return original_stream(*args, **kwargs)

        runtime.send_message_streaming = MagicMock(side_effect=_spy)

        with TestClient(app) as client:
            r = _post_chat(client)
        assert r.status_code == 200
        assert call_order[:2] == [
            "load_history", "send_message_streaming",
        ], (
            f"expected load_history to run before "
            f"send_message_streaming; got {call_order}"
        )

    def test_runtime_without_load_history_still_works(self):
        """The ``hasattr`` guard exists for code + hybrid runtimes.
        A runtime mock WITHOUT ``load_history`` must not blow up the
        request — the reload becomes a no-op."""
        app, orchestrator = _build_mock_app(chunks=["ok"])
        # Simulate a hybrid runtime with no load_history attribute at all.
        runtime = orchestrator.get_runtime.return_value
        # spec=[] to make hasattr(runtime, 'load_history') False on
        # a MagicMock that would otherwise auto-generate the attr.
        real_runtime = MagicMock(spec=["send_message_streaming"])
        real_runtime.send_message_streaming = runtime.send_message_streaming
        orchestrator.get_runtime = AsyncMock(return_value=real_runtime)

        with TestClient(app) as client:
            r = _post_chat(client)
        assert r.status_code == 200


# ---------------------------------------------------------------------------
# R2 Track B — U-A: display_text safety-net in voice-mode streaming
# ---------------------------------------------------------------------------


class TestDisplayTextSafetyNet:
    """Voice-mode contract: an agent that emits ZERO ``<voice_*>`` tags
    (a non-voice-shaped binding) must still yield SOMETHING to the SSE
    consumer instead of a silent stream that trips Kerux's
    CONSULT_FALLBACK. Achieved by accumulating ``display_text`` and
    flushing it once at end-of-stream — only when no voice-channel
    content was seen."""

    def test_display_only_stream_reaches_sse(self):
        """No ack/progress/summary, only display_text → the display
        content is forwarded as a fallback chunk."""
        from agora.voice.streaming import VoiceStreamEvent

        events = [
            VoiceStreamEvent(type="display_text", content="Hello "),
            VoiceStreamEvent(type="display_text", content="world."),
        ]
        app, orchestrator = _build_mock_app(chunks=events)

        with TestClient(app) as client:
            r = _post_chat(client, extra_body={"voice_mode": True})
        assert r.status_code == 200
        chunks = _parse_sse_lines(r.text)
        content = "".join(
            c["choices"][0]["delta"].get("content", "")
            for c in chunks
            if isinstance(c, dict)
        )
        assert content == "Hello world."

    def test_tagged_stream_does_not_leak_display_text(self):
        """When voice-channel content IS present, display_text stays
        dropped — Kerux gets the spoken track only, unchanged."""
        from agora.voice.streaming import VoiceStreamEvent

        events = [
            VoiceStreamEvent(type="ack_text", content="Right, "),
            VoiceStreamEvent(type="ack_text", content="checking. "),
            VoiceStreamEvent(
                type="display_text",
                content="LONG DETAILED MARKDOWN\n- bullet 1\n- bullet 2 ",
            ),
            VoiceStreamEvent(type="summary_text", content="Done."),
        ]
        app, orchestrator = _build_mock_app(chunks=events)

        with TestClient(app) as client:
            r = _post_chat(client, extra_body={"voice_mode": True})
        assert r.status_code == 200
        chunks = _parse_sse_lines(r.text)
        content = "".join(
            c["choices"][0]["delta"].get("content", "")
            for c in chunks
            if isinstance(c, dict)
        )
        assert "MARKDOWN" not in content
        assert "bullet" not in content
        # And the voice-channel content DID reach.
        assert "Right," in content
        assert "checking." in content
        assert "Done." in content

    def test_non_voice_mode_stream_unaffected(self):
        """The safety-net is voice-mode-only. Non-voice mode's chunk
        emission is byte-identical to 7.4a — ``must NOT break``."""
        app, orchestrator = _build_mock_app(
            chunks=["Plain ", "text ", "response."],
        )
        with TestClient(app) as client:
            r = _post_chat(client)  # default: no extra_body → non-voice
        assert r.status_code == 200
        chunks = _parse_sse_lines(r.text)
        content = "".join(
            c["choices"][0]["delta"].get("content", "")
            for c in chunks
            if isinstance(c, dict)
        )
        assert content == "Plain text response."
