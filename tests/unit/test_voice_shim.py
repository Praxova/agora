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

    async def _gen():
        for ch in chunks:
            yield ch

    runtime = MagicMock()
    # Replace send_message_streaming with an AsyncMock that returns
    # the async generator. The endpoint calls it once and iterates
    # the return value with `async for`.
    runtime.send_message_streaming = MagicMock(return_value=_gen())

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


class TestVoiceModeParsedButIgnored:
    def test_runtime_invoked_with_voice_mode_false_when_extra_body_says_true(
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
        assert kwargs.get("voice_mode") is False, (
            "Phase 7.4a contract: voice_mode=true must be parsed and "
            "logged but NOT forwarded to the runtime. The runtime "
            f"received voice_mode={kwargs.get('voice_mode')!r}."
        )

    def test_runtime_invoked_with_voice_mode_false_when_extra_body_omitted(
        self,
    ):
        app, orch = _build_mock_app(chunks=["ok"])
        with TestClient(app) as client:
            _post_chat(client)
        runtime = await_runtime(orch)
        _, kwargs = runtime.send_message_streaming.call_args
        assert kwargs.get("voice_mode") is False


# ---------------------------------------------------------------------------
# Per-request auth
# ---------------------------------------------------------------------------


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
