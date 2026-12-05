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

"""Unit tests for :mod:`agora.voice_shim.ui_context` — the shim's
prompt-side prepend that pulls the GUI's UI-context block.

Coverage:

* :func:`format_context_block` shape — focused + panels list, no-focus,
  empty manifest.
* :func:`prepend_ui_context` behaviour under: flag off (no-op), flag on
  + happy path (block prepended), flag on + connection refused
  (silent skip), flag on + non-200 (silent skip), flag on + total
  timeout (silent skip).
* :func:`fetch_context` uses ``httpx.MockTransport`` so we drive the
  wire behaviour without a real server.
"""

from __future__ import annotations

import httpx
import pytest

from agora.voice_shim import ui_context as ui_ctx

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    """Every test starts with the flag OFF and default port. Tests
    that need the flag on set it explicitly."""
    monkeypatch.delenv(ui_ctx.FLAG_ENV_VAR, raising=False)
    monkeypatch.delenv(ui_ctx.PORT_ENV_VAR, raising=False)
    yield


def _mock_client(handler) -> httpx.AsyncClient:
    """Build an ``httpx.AsyncClient`` whose transport is a mock so
    tests never hit a real socket."""
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------


class TestFormatContextBlock:
    def test_returns_none_when_both_absent(self):
        assert ui_ctx.format_context_block(None, None) is None

    def test_no_focus_still_renders_when_manifest_present(self):
        manifest = {
            "focused": None,
            "panels": [{
                "panel_id": "pm_dashboard",
                "title": "PM",
                "describe": "PM gantt — 14 tasks (3 in progress)",
                "dirty_at": "2026-07-14T14:02:00Z",
                "change_count": 5,
                "focused": False,
            }],
        }
        block = ui_ctx.format_context_block(manifest, None)
        assert block is not None
        assert "[UI context]" in block
        assert "Focused: (none)" in block
        assert "pm_dashboard" in block
        assert "PM gantt" in block

    def test_focused_summary_line_includes_status_counts_and_selection(self):
        focused = {
            "id": "pm_dashboard",
            "role": "pane",
            "label": "PM Dashboard — agora-dev",
            "annotations": {
                "status_counts": {"in_progress": 3, "done": 7},
                "selection": "T-42",
            },
        }
        block = ui_ctx.format_context_block(None, focused)
        assert block is not None
        assert "pm_dashboard" in block
        assert "PM Dashboard — agora-dev" in block
        assert "in_progress:3" in block
        assert "selection=T-42" in block

    def test_truncated_flag_surfaces(self):
        focused = {
            "id": "pm_dashboard",
            "annotations": {"truncated": True},
        }
        block = ui_ctx.format_context_block(None, focused)
        assert "(truncated)" in block

    def test_empty_panels_list_annotated(self):
        block = ui_ctx.format_context_block(
            {"focused": None, "panels": []}, None,
        )
        assert "Panels: (none registered)" in block


# ---------------------------------------------------------------------------
# fetch_context
# ---------------------------------------------------------------------------


class TestFetchContext:
    async def test_happy_path_returns_both(self):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/context/manifest":
                return httpx.Response(
                    200,
                    json={"focused": "pm", "panels": [{"panel_id": "pm"}]},
                )
            if request.url.path == "/context/focused":
                return httpx.Response(
                    200,
                    json={"id": "pm", "role": "pane"},
                )
            return httpx.Response(404)

        async with _mock_client(handler) as client:
            manifest, focused = await ui_ctx.fetch_context(client=client)
        assert manifest is not None
        assert manifest["focused"] == "pm"
        assert focused is not None
        assert focused["id"] == "pm"

    async def test_204_on_focused_yields_none_but_keeps_manifest(self):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/context/manifest":
                return httpx.Response(
                    200, json={"focused": None, "panels": []},
                )
            if request.url.path == "/context/focused":
                return httpx.Response(204)
            return httpx.Response(404)

        async with _mock_client(handler) as client:
            manifest, focused = await ui_ctx.fetch_context(client=client)
        assert manifest is not None
        assert focused is None

    async def test_connect_error_returns_tuple_of_nones(self):
        """Simulates the GUI being down."""
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection refused")

        async with _mock_client(handler) as client:
            manifest, focused = await ui_ctx.fetch_context(client=client)
        assert manifest is None
        assert focused is None

    async def test_500_from_manifest_returns_nones(self):
        """Non-200 on the manifest → treat as failure."""
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(500, json={"error": "boom"})

        async with _mock_client(handler) as client:
            manifest, focused = await ui_ctx.fetch_context(client=client)
        assert manifest is None
        assert focused is None


# ---------------------------------------------------------------------------
# prepend_ui_context — the actual integration
# ---------------------------------------------------------------------------


class TestPrependUiContext:
    async def test_flag_off_is_noop(self, monkeypatch):
        # Flag not set (cleaned by autouse fixture). Even with a
        # bogus client, prepend must not fetch — it short-circuits
        # before hitting the client at all.
        def handler(request: httpx.Request) -> httpx.Response:
            raise AssertionError("must not be called when flag is off")

        async with _mock_client(handler) as client:
            out = await ui_ctx.prepend_ui_context("hello", client=client)
        assert out == "hello"

    async def test_happy_path_prepends_block(self, monkeypatch):
        monkeypatch.setenv(ui_ctx.FLAG_ENV_VAR, "1")

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/context/manifest":
                return httpx.Response(
                    200, json={
                        "focused": "pm_dashboard",
                        "panels": [{
                            "panel_id": "pm_dashboard",
                            "title": "PM",
                            "describe": "PM gantt — 14 tasks",
                            "dirty_at": "2026-07-14T14:02:00Z",
                            "change_count": 1,
                            "focused": True,
                        }],
                    },
                )
            if request.url.path == "/context/focused":
                return httpx.Response(
                    200, json={
                        "id": "pm_dashboard",
                        "label": "PM Dashboard",
                        "annotations": {
                            "status_counts": {"in_progress": 3},
                        },
                    },
                )
            return httpx.Response(404)

        async with _mock_client(handler) as client:
            out = await ui_ctx.prepend_ui_context("what's up", client=client)
        assert out.startswith("[UI context]")
        assert "pm_dashboard" in out
        assert out.endswith("what's up")
        # There's a blank line between the block and the prompt.
        assert "\n\nwhat's up" in out

    async def test_connect_error_silently_returns_prompt(self, monkeypatch):
        """The voice path must never degrade because the GUI is
        closed — this is THE requirement of the whole feature."""
        monkeypatch.setenv(ui_ctx.FLAG_ENV_VAR, "1")

        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection refused")

        async with _mock_client(handler) as client:
            out = await ui_ctx.prepend_ui_context("hi", client=client)
        assert out == "hi"

    async def test_timeout_silently_returns_prompt(self, monkeypatch):
        monkeypatch.setenv(ui_ctx.FLAG_ENV_VAR, "1")

        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("simulated timeout")

        async with _mock_client(handler) as client:
            out = await ui_ctx.prepend_ui_context("hi", client=client)
        assert out == "hi"

    async def test_no_panels_and_no_focus_returns_prompt(self, monkeypatch):
        """GUI is up but has nothing registered yet (rare — provider
        registration happens at widget construction). Skip cleanly."""
        monkeypatch.setenv(ui_ctx.FLAG_ENV_VAR, "1")

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/context/manifest":
                # An empty manifest is falsy in the `not manifest`
                # check via truthy dict test — an explicit non-empty
                # dict with no panels IS truthy. Verify the path
                # still degrades gracefully because the format
                # function short-circuits on empty-manifest +
                # no-focus by rendering the "no panels" line, which
                # is still useful signal.
                return httpx.Response(
                    200, json={"focused": None, "panels": []},
                )
            if request.url.path == "/context/focused":
                return httpx.Response(204)
            return httpx.Response(404)

        async with _mock_client(handler) as client:
            out = await ui_ctx.prepend_ui_context("hi", client=client)
        # Empty-manifest + no-focus DOES render a block (contract's
        # informational bias — an empty GUI is still information).
        assert out.startswith("[UI context]")
        assert "Panels: (none registered)" in out
