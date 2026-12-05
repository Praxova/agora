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

"""Unit tests for :mod:`agora.ui_context.server`.

Three layers:

* **Tool handlers** — call each ``@mcp.tool`` function directly with a
  registry populated by fake providers. ``registry.run_on_qt`` is
  monkey-patched to execute synchronously so tool tests exercise the
  tool contract, not the Qt marshal (that's tested in
  ``test_ui_context_registry.py``).
* **REST convenience routes** — hit them via Starlette's TestClient.
* **HTTP smoke** — start the daemon thread on a random loopback port,
  hit ``/context/manifest``, shut down cleanly. Verifies uvicorn+thread
  lifecycle end-to-end.
"""

from __future__ import annotations

import contextlib
import socket
import time
from typing import Any, Literal

import httpx
import pytest
from starlette.testclient import TestClient

from agora.ui_context import server as server_module
from agora.ui_context.protocol import (
    ActionResult,
    ActionSpec,
    ContextNode,
)
from agora.ui_context.registry import (
    get_registry,
    reset_registry_for_tests,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def reset_registry_and_server():
    """Clear registry + server thread state before AND after each test.

    Test isolation is critical here: a lingering server thread from a
    previous test would keep the port bound and every subsequent
    ``start_ui_context_server`` call would go silent (already-running
    branch) instead of restarting.
    """
    server_module.stop_ui_context_server(timeout=2.0)
    reset_registry_for_tests()
    yield
    server_module.stop_ui_context_server(timeout=2.0)
    reset_registry_for_tests()


@pytest.fixture
def synchronous_marshal(monkeypatch):
    """Bypass the Qt marshal so tool tests run without a QApplication.

    The registry singleton needs to exist first — request it, then
    monkey-patch its bound method. Any test using this fixture is
    validating tool logic, not marshal correctness.
    """
    reg = get_registry()

    def _sync_run(fn, *args, timeout=None, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(reg, "run_on_qt", _sync_run)
    return reg


# ---------------------------------------------------------------------------
# Fake providers (same shape as the registry-test fake)
# ---------------------------------------------------------------------------


class _FakePanel:
    def __init__(
        self,
        panel_id: str = "fake",
        describe_text: str = "fake panel",
        actions: list[ActionSpec] | None = None,
    ) -> None:
        self.context_id = panel_id
        self.describe_text = describe_text
        self._actions = actions or []
        self.act_calls: list[tuple[str, dict[str, Any]]] = []
        self.serialize_calls: list[dict[str, Any]] = []

    def context_describe(self) -> str:
        return self.describe_text

    def context_serialize(
        self,
        detail: Literal["summary", "full"] = "summary",
        scope: str | None = None,
        since: str | None = None,
        budget_chars: int | None = None,
    ) -> ContextNode:
        self.serialize_calls.append({
            "detail": detail,
            "scope": scope,
            "since": since,
            "budget_chars": budget_chars,
        })
        return ContextNode(
            id=self.context_id,
            role="pane",
            label=self.describe_text,
            annotations={"view_mode": "gantt"},
        )

    def context_actions(self) -> list[ActionSpec]:
        return list(self._actions)

    def context_act(
        self, action: str, params: dict[str, Any],
    ) -> ActionResult:
        self.act_calls.append((action, params))
        if action == "boom":
            raise RuntimeError("provider blew up")
        return ActionResult(
            ok=True, message=f"did {action}", data={"received": params},
        )


class _SlowPanel(_FakePanel):
    """Serialise blocks forever — exercises the timeout branch."""

    def context_serialize(
        self,
        detail: Literal["summary", "full"] = "summary",
        scope: str | None = None,
        since: str | None = None,
        budget_chars: int | None = None,
    ) -> ContextNode:
        time.sleep(5.0)
        return ContextNode(id="never", role="pane")


# ---------------------------------------------------------------------------
# Tool tests
# ---------------------------------------------------------------------------


class TestUiListPanels:
    async def test_empty(self, synchronous_marshal):
        result = await server_module.ui_list_panels()
        assert result == {"focused": None, "panels": []}

    async def test_populated_shape(self, synchronous_marshal):
        synchronous_marshal.register(
            _FakePanel(panel_id="p1", describe_text="p1 — 3 tasks"),
        )
        synchronous_marshal.register(_FakePanel(panel_id="p2"))
        synchronous_marshal.set_focus("p1")

        result = await server_module.ui_list_panels()
        assert result["focused"] == "p1"
        ids = [p["panel_id"] for p in result["panels"]]
        assert ids == ["p1", "p2"]
        p1 = next(p for p in result["panels"] if p["panel_id"] == "p1")
        assert p1["describe"] == "p1 — 3 tasks"
        assert p1["focused"] is True


class TestUiReadPanel:
    async def test_summary_includes_actions_in_annotations(
        self, synchronous_marshal,
    ):
        """Actions ride the summary read — that IS the discovery
        mechanism. Verify the spec appears under
        ``annotations["actions"]``."""
        spec = ActionSpec(
            name="reveal",
            description="reveal a task",
            params={"task_id": {"type": "string"}},
        )
        synchronous_marshal.register(
            _FakePanel(panel_id="p1", actions=[spec]),
        )
        result = await server_module.ui_read_panel("p1", detail="summary")
        assert "annotations" in result
        actions_meta = result["annotations"]["actions"]
        assert actions_meta == [spec.to_dict()]
        # Provider's existing annotation preserved.
        assert result["annotations"]["view_mode"] == "gantt"

    async def test_full_omits_actions(self, synchronous_marshal):
        """Actions belong in the summary read only — the full read is
        already at the biggest budget and callers already know what
        actions exist by that point."""
        spec = ActionSpec(name="reveal", description="reveal")
        synchronous_marshal.register(
            _FakePanel(panel_id="p1", actions=[spec]),
        )
        result = await server_module.ui_read_panel("p1", detail="full")
        assert "annotations" in result
        assert "actions" not in result["annotations"]

    async def test_unknown_panel_raises(self, synchronous_marshal):
        with pytest.raises(ValueError, match="Unknown panel"):
            await server_module.ui_read_panel("nope")

    async def test_invalid_detail_raises(self, synchronous_marshal):
        synchronous_marshal.register(_FakePanel(panel_id="p1"))
        with pytest.raises(ValueError, match="detail must be"):
            await server_module.ui_read_panel("p1", detail="deep")

    async def test_scope_and_budget_propagate_to_provider(
        self, synchronous_marshal,
    ):
        p = _FakePanel(panel_id="p1")
        synchronous_marshal.register(p)
        await server_module.ui_read_panel(
            "p1", detail="summary", scope="task:T-42", budget_chars=500,
        )
        call = p.serialize_calls[0]
        assert call["scope"] == "task:T-42"
        assert call["budget_chars"] == 500
        assert call["detail"] == "summary"

    async def test_default_budget_matches_detail(self, synchronous_marshal):
        """When ``budget_chars`` is omitted the tool passes the
        detail's default (2000 for summary, 80000 for full)."""
        p = _FakePanel(panel_id="p1")
        synchronous_marshal.register(p)
        await server_module.ui_read_panel("p1", detail="summary")
        await server_module.ui_read_panel("p1", detail="full")
        assert p.serialize_calls[0]["budget_chars"] == 2000
        assert p.serialize_calls[1]["budget_chars"] == 80_000

    async def test_marshal_timeout_becomes_runtime_error(self):
        """A stuck panel → clean ``RuntimeError``, not a hang. The
        registry's real marshal is exercised here — no monkeypatch
        — but we can't easily assert a TimeoutError from a synchronous
        stand-in. Instead, force ``run_on_qt`` to raise
        ``TimeoutError`` and verify the tool wraps it correctly.
        """
        reg = get_registry()

        def _stuck(fn, *args, timeout=None, **kwargs):
            raise TimeoutError("simulated marshal timeout")

        reg.run_on_qt = _stuck  # type: ignore[assignment]
        reg.register(_FakePanel(panel_id="p1"))

        with pytest.raises(RuntimeError, match="did not respond within"):
            await server_module.ui_read_panel("p1")


class TestUiAct:
    async def test_happy_path(self, synchronous_marshal):
        p = _FakePanel(panel_id="p1")
        synchronous_marshal.register(p)
        result = await server_module.ui_act(
            "p1", "reveal", {"task_id": "T-42"},
        )
        assert result["ok"] is True
        assert result["message"] == "did reveal"
        assert result["data"] == {"received": {"task_id": "T-42"}}
        assert p.act_calls == [("reveal", {"task_id": "T-42"})]

    async def test_none_params_treated_as_empty_dict(
        self, synchronous_marshal,
    ):
        p = _FakePanel(panel_id="p1")
        synchronous_marshal.register(p)
        await server_module.ui_act("p1", "reveal", None)
        assert p.act_calls == [("reveal", {})]

    async def test_unknown_panel_raises(self, synchronous_marshal):
        with pytest.raises(ValueError, match="Unknown panel"):
            await server_module.ui_act("nope", "reveal")


class TestUiFocus:
    async def test_set_focus_returns_entry(self, synchronous_marshal):
        synchronous_marshal.register(_FakePanel(panel_id="p1"))
        result = await server_module.ui_focus("p1")
        assert result["focused"] is not None
        assert result["focused"]["panel_id"] == "p1"
        assert result["focused"]["focused"] is True

    async def test_clear_focus_returns_null(self, synchronous_marshal):
        synchronous_marshal.register(_FakePanel(panel_id="p1"))
        synchronous_marshal.set_focus("p1")
        result = await server_module.ui_focus(None)
        assert result == {"focused": None}

    async def test_focus_on_unknown_returns_null(self, synchronous_marshal):
        # Tool matches the registry's soft-fail — unknown ids return
        # ``{focused: null}`` rather than erroring.
        result = await server_module.ui_focus("nope")
        assert result == {"focused": None}


# ---------------------------------------------------------------------------
# REST route tests via Starlette TestClient
# ---------------------------------------------------------------------------


class TestRestManifest:
    def test_manifest_empty(self, synchronous_marshal):
        client = TestClient(server_module.build_app())
        r = client.get("/context/manifest")
        assert r.status_code == 200
        assert r.json() == {"focused": None, "panels": []}

    def test_manifest_populated(self, synchronous_marshal):
        synchronous_marshal.register(
            _FakePanel(panel_id="p1", describe_text="p1 — 3 tasks"),
        )
        synchronous_marshal.set_focus("p1")
        client = TestClient(server_module.build_app())
        r = client.get("/context/manifest")
        assert r.status_code == 200
        body = r.json()
        assert body["focused"] == "p1"
        assert body["panels"][0]["describe"] == "p1 — 3 tasks"
        assert body["panels"][0]["focused"] is True


class TestRestFocused:
    def test_204_when_no_focus(self, synchronous_marshal):
        client = TestClient(server_module.build_app())
        r = client.get("/context/focused")
        assert r.status_code == 204

    def test_focused_returns_summary(self, synchronous_marshal):
        spec = ActionSpec(name="reveal", description="reveal")
        synchronous_marshal.register(
            _FakePanel(
                panel_id="p1", describe_text="p1 — data", actions=[spec],
            ),
        )
        synchronous_marshal.set_focus("p1")
        client = TestClient(server_module.build_app())
        r = client.get("/context/focused")
        assert r.status_code == 200
        body = r.json()
        assert body["id"] == "p1"
        assert body["annotations"]["actions"] == [spec.to_dict()]

    def test_204_when_focus_unregistered_mid_flight(
        self, synchronous_marshal,
    ):
        """Focus pointing at an id whose provider was removed —
        should degrade to 204, not 500. Simulates the race where a
        widget teardown fires between the focus set and the read."""
        synchronous_marshal.register(_FakePanel(panel_id="p1"))
        synchronous_marshal.set_focus("p1")
        # Remove the provider WITHOUT clearing focus (simulates the
        # ordering bug we're guarding against).
        synchronous_marshal._providers.pop("p1", None)
        client = TestClient(server_module.build_app())
        r = client.get("/context/focused")
        assert r.status_code == 204

    def test_marshal_timeout_returns_503(self):
        reg = get_registry()

        def _stuck(fn, *args, timeout=None, **kwargs):
            raise TimeoutError("simulated marshal timeout")

        reg.run_on_qt = _stuck  # type: ignore[assignment]
        reg.register(_FakePanel(panel_id="p1"))
        reg.set_focus("p1")
        client = TestClient(server_module.build_app())
        r = client.get("/context/focused")
        assert r.status_code == 503


# ---------------------------------------------------------------------------
# Startup safety
# ---------------------------------------------------------------------------


class TestStartupSafety:
    def test_flag_off_is_no_op(self, monkeypatch):
        monkeypatch.delenv(server_module.FLAG_ENV_VAR, raising=False)
        assert server_module.start_ui_context_server() is False
        assert not server_module.is_running()

    def test_non_loopback_bind_refused(self, monkeypatch):
        monkeypatch.setenv(server_module.FLAG_ENV_VAR, "1")
        with pytest.raises(
            server_module.UIContextStartupError, match="loopback"
        ):
            server_module.start_ui_context_server(host="0.0.0.0")


# ---------------------------------------------------------------------------
# HTTP smoke test — real threaded uvicorn
# ---------------------------------------------------------------------------


def _pick_free_port() -> int:
    """Grab a free loopback port. Small race window between close and
    bind is acceptable for a single-run test."""
    with contextlib.closing(
        socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    ) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_until_up(port: int, timeout: float = 5.0) -> None:
    """Poll the manifest route until it answers or the timeout expires."""
    end = time.monotonic() + timeout
    last_err: Exception | None = None
    while time.monotonic() < end:
        try:
            r = httpx.get(
                f"http://127.0.0.1:{port}/context/manifest", timeout=0.5,
            )
            if r.status_code == 200:
                return
        except Exception as e:
            last_err = e
        time.sleep(0.05)
    raise TimeoutError(
        f"agora-ui context server did not come up on port {port} within "
        f"{timeout}s (last error: {last_err})"
    )


class TestHttpSmoke:
    def test_thread_start_serve_and_stop(self, synchronous_marshal, monkeypatch):
        """Full lifecycle: enable flag, start the daemon thread, hit
        the REST manifest route, stop cleanly. The port is picked
        randomly so parallel test runs don't collide."""
        # Marshal isn't hit here — the manifest route reads from the
        # cache — but synchronous_marshal seeds the registry singleton
        # and clears it after the test.
        synchronous_marshal.register(
            _FakePanel(
                panel_id="smoke_panel", describe_text="smoke test panel",
            ),
        )
        port = _pick_free_port()

        # Ensure a clean env — the flag must be on for start to work.
        monkeypatch.setenv(server_module.FLAG_ENV_VAR, "1")

        started = server_module.start_ui_context_server(port=port)
        assert started is True

        try:
            _wait_until_up(port, timeout=5.0)

            r = httpx.get(
                f"http://127.0.0.1:{port}/context/manifest", timeout=2.0,
            )
            assert r.status_code == 200
            body = r.json()
            assert any(
                p["panel_id"] == "smoke_panel" for p in body["panels"]
            )
        finally:
            server_module.stop_ui_context_server(timeout=5.0)

        # After stop: the port is free and the flag reads false when
        # cleared.
        assert not server_module.is_running()


