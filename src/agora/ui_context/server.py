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

"""GUI-hosted MCP + REST server for the UI Context contract.

Runs the four verbs (:func:`ui_list_panels` / :func:`ui_read_panel` /
:func:`ui_act` / :func:`ui_focus`) plus two REST convenience routes
(``/context/manifest``, ``/context/focused``) on a single Starlette app,
served by uvicorn in a daemon thread with its own event loop.

**Threading model**

The server thread NEVER touches Qt objects directly. Cache-only paths
(manifest, focus) read/write the :class:`ContextRegistry` under its own
lock. Anything that calls into a provider — ``context_serialize``,
``context_actions``, ``context_act`` — goes through
:meth:`ContextRegistry.run_on_qt`, which posts a queued call to a Qt
slot with a timeout. A slow / stuck panel produces a clean 503, never
a deadlock.

**Startup safety**

* Loopback-only bind (127.0.0.1). Non-loopback bind refused at startup,
  mirroring :func:`agora.voice_shim.auth.assert_startup_safe`. There is
  no ``--insecure`` override — the model of trust is "any process on
  this box that can reach loopback:8005 already runs as this user."
* :func:`start_ui_context_server` is a no-op unless
  ``AGORA_ENABLE_UI_MCP=1`` — the flag gate matches the house pattern
  for the daemon subsystems in :mod:`agora.core.orchestrator`.

**Lifecycle**

Called from :mod:`agora.ui.app` after the main window is constructed
(so :meth:`ContextRegistry.attach_qt_bridge` runs on the Qt thread and
the registry is populated). Stopped in the GUI shutdown path BEFORE
orchestrator release via :func:`stop_ui_context_server`, which sets
``server.should_exit`` and joins the thread with a timeout.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import threading
from typing import Any

import uvicorn
from mcp.server.fastmcp import FastMCP
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from agora.ui_context.protocol import (
    DEFAULT_FULL_BUDGET_CHARS,
    DEFAULT_SUMMARY_BUDGET_CHARS,
    ActionResult,
    ContextNode,
    ContextProvider,
)
from agora.ui_context.registry import (
    DEFAULT_MARSHAL_TIMEOUT_SECONDS,
    ContextRegistry,
    get_registry,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Env / defaults
# ---------------------------------------------------------------------------

DEFAULT_PORT: int = 8005
FLAG_ENV_VAR = "AGORA_ENABLE_UI_MCP"
PORT_ENV_VAR = "AGORA_UI_MCP_PORT"
LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})


class UIContextStartupError(RuntimeError):
    """Raised at :func:`start_ui_context_server` for configurations that
    would expose the server to the network unauthenticated (v0 has no
    auth; we simply refuse non-loopback binds)."""


# ---------------------------------------------------------------------------
# FastMCP app + tools
# ---------------------------------------------------------------------------


mcp = FastMCP(
    "agora-ui",
    instructions=(
        "Read the current state of the Agora GUI. Four verbs: "
        "ui_list_panels for the periphery; ui_read_panel for a panel's "
        "summary or full tree (actions are surfaced in the summary's "
        "annotations.actions); ui_focus to declare which panel you're "
        "attending to; ui_act to run one of the panel's actions."
    ),
)


def _panel_or_error(panel_id: str) -> ContextProvider:
    """Look up the provider for ``panel_id`` or raise ``ValueError``.

    FastMCP surfaces the raised message as the tool's error payload,
    which is exactly what the model needs to see for a bad panel id.
    """
    provider = get_registry().get_provider(panel_id)
    if provider is None:
        raise ValueError(
            f"Unknown panel {panel_id!r}. "
            f"Call ui_list_panels to see registered panel ids."
        )
    return provider


def _node_to_dict_with_actions(
    node: ContextNode, actions: list[dict[str, Any]] | None,
) -> dict[str, Any]:
    """Serialise ``node`` and, when ``actions`` are given, splice them
    into the root's ``annotations["actions"]`` list.

    Splicing rather than overwriting: providers may already set
    unrelated annotations; we preserve them and only add / replace
    the ``actions`` key.
    """
    d = node.to_dict()
    if actions is not None:
        anns = dict(d.get("annotations") or {})
        anns["actions"] = actions
        d["annotations"] = anns
    return d


@mcp.tool()
async def ui_list_panels() -> dict[str, Any]:
    """Return the periphery — every registered panel's manifest entry.

    Cheap and always-safe: served entirely from the registry cache,
    never marshals onto the Qt thread, never touches provider code.
    Call this first when you don't yet know what panels the GUI has
    open or which one is focused.

    Returns:
        A dict with ``focused`` (the panel id currently focused, or
        ``None``) and ``panels`` (a list of manifest entries in
        registration order — panel_id, title, describe, dirty_at,
        change_count, focused).
    """
    reg = get_registry()
    entries = [e.to_dict() for e in reg.manifest()]
    return {"focused": reg.get_focus(), "panels": entries}


@mcp.tool()
async def ui_read_panel(
    panel_id: str,
    detail: str = "summary",
    scope: str | None = None,
    since: str | None = None,
    budget_chars: int | None = None,
) -> dict[str, Any]:
    """Read one panel's context tree.

    Summary responses include the panel's actions in
    ``annotations["actions"]`` — that is the ONLY discovery
    mechanism for actions (they are never registered as top-level
    MCP tools). Focus and read the panel to see what you can do
    with it.

    Args:
        panel_id: One of the ids from :func:`ui_list_panels`.
        detail: ``"summary"`` (cheap, budget-constrained) or
            ``"full"`` (all visible content). Anything else raises.
        scope: Optional provider-specific scope selector — e.g.
            ``"task:T-042"`` on the PM dashboard yields that task's
            subtree; ``"selection"`` yields the current selection.
        since: Optional ISO-8601 timestamp for delta reads. v0
            providers may ignore this.
        budget_chars: Optional character budget override. Defaults
            to 2000 for summary, 80000 for full.

    Returns:
        The provider's :class:`ContextNode` serialised to a dict.
    """
    if detail not in ("summary", "full"):
        raise ValueError(
            f"detail must be 'summary' or 'full', got {detail!r}"
        )
    provider = _panel_or_error(panel_id)
    effective_budget = budget_chars if budget_chars is not None else (
        DEFAULT_SUMMARY_BUDGET_CHARS
        if detail == "summary"
        else DEFAULT_FULL_BUDGET_CHARS
    )
    reg = get_registry()
    # Marshal both the tree AND the actions in one Qt-thread hop so a
    # panel with a slow serializer only pays one round-trip.
    def _on_qt() -> tuple[ContextNode, list[dict[str, Any]] | None]:
        node = provider.context_serialize(
            detail=detail,  # type: ignore[arg-type]
            scope=scope,
            since=since,
            budget_chars=effective_budget,
        )
        actions_list: list[dict[str, Any]] | None = None
        if detail == "summary":
            actions_list = [a.to_dict() for a in provider.context_actions()]
        return node, actions_list

    try:
        node, actions_list = reg.run_on_qt(
            _on_qt, timeout=DEFAULT_MARSHAL_TIMEOUT_SECONDS,
        )
    except TimeoutError as exc:
        logger.warning(
            "ui_read_panel: Qt marshal timed out for %s (%s / %s)",
            panel_id, detail, scope,
        )
        raise RuntimeError(
            f"Panel {panel_id!r} did not respond within "
            f"{DEFAULT_MARSHAL_TIMEOUT_SECONDS}s"
        ) from exc
    return _node_to_dict_with_actions(node, actions_list)


@mcp.tool()
async def ui_act(
    panel_id: str,
    action: str,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run one of a panel's actions.

    Discover the panel's available actions by focusing it and reading
    the summary — actions ride the summary tree under
    ``annotations["actions"]``.

    Args:
        panel_id: The panel exposing the action.
        action: Action name from the panel's action list.
        params: Action params, matching the ``params`` schema in the
            action spec. ``None`` means "no params" (equivalent to
            ``{}``).

    Returns:
        The provider's :class:`ActionResult` serialised to a dict —
        always includes ``ok`` (bool); ``message`` and ``data`` are
        present only when set.
    """
    provider = _panel_or_error(panel_id)
    reg = get_registry()
    effective_params = params or {}

    def _on_qt() -> ActionResult:
        return provider.context_act(action, effective_params)

    try:
        result = reg.run_on_qt(
            _on_qt, timeout=DEFAULT_MARSHAL_TIMEOUT_SECONDS,
        )
    except TimeoutError as exc:
        logger.warning(
            "ui_act: Qt marshal timed out for %s.%s",
            panel_id, action,
        )
        raise RuntimeError(
            f"Action {panel_id!r}.{action!r} did not respond within "
            f"{DEFAULT_MARSHAL_TIMEOUT_SECONDS}s"
        ) from exc
    return result.to_dict()


@mcp.tool()
async def ui_focus(
    panel_id: str | None = None,
) -> dict[str, Any]:
    """Set or clear the current-focus panel.

    Focus is process-wide; there is one focused panel at a time. Pass
    ``None`` (or omit the argument) to clear focus.

    Returns:
        ``{"focused": <manifest entry dict>}`` when focus was set to
        a known panel, or ``{"focused": None}`` when focus was
        cleared or the id was unknown.
    """
    reg = get_registry()
    entry = reg.set_focus(panel_id)
    return {"focused": entry.to_dict() if entry is not None else None}


# ---------------------------------------------------------------------------
# REST convenience routes for the voice shim
# ---------------------------------------------------------------------------


async def _rest_manifest(request: Request) -> Response:  # noqa: ARG001
    """GET /context/manifest — the same payload as ``ui_list_panels``.

    No MCP framing — plain JSON. Used by the voice shim (which
    doesn't want to spin an MCP client just to fetch the manifest per
    request) and by any curl-style probe.
    """
    reg = get_registry()
    entries = [e.to_dict() for e in reg.manifest()]
    return JSONResponse(
        {"focused": reg.get_focus(), "panels": entries}
    )


async def _rest_focused(request: Request) -> Response:  # noqa: ARG001
    """GET /context/focused — the focused panel's summary at the
    default budget. Returns 204 when there is no focused panel."""
    reg = get_registry()
    focus = reg.get_focus()
    if focus is None:
        return Response(status_code=204)
    provider = reg.get_provider(focus)
    if provider is None:
        # Focus points at an id that has just been unregistered —
        # treat as "no focus" from the wire's point of view.
        return Response(status_code=204)

    def _on_qt() -> tuple[ContextNode, list[dict[str, Any]]]:
        node = provider.context_serialize(
            detail="summary",
            budget_chars=DEFAULT_SUMMARY_BUDGET_CHARS,
        )
        actions = [a.to_dict() for a in provider.context_actions()]
        return node, actions

    try:
        node, actions_list = reg.run_on_qt(
            _on_qt, timeout=DEFAULT_MARSHAL_TIMEOUT_SECONDS,
        )
    except TimeoutError:
        # Timeout on the focused panel: return 503 so the shim's
        # silent-skip covers us — better a missed context turn than
        # a hung voice request.
        logger.warning(
            "REST /context/focused: Qt marshal timed out for %s", focus,
        )
        return JSONResponse(
            status_code=503,
            content={"error": "focused panel did not respond in time"},
        )
    return JSONResponse(_node_to_dict_with_actions(node, actions_list))


# ---------------------------------------------------------------------------
# App assembly
# ---------------------------------------------------------------------------


def build_app() -> Starlette:
    """Return the fully-wired Starlette app.

    Exposes both the MCP endpoint (``/mcp``, streamable-HTTP) and the
    two REST convenience routes. Factored out for testability — a
    smoke test can build the app + hit it without owning the
    threaded uvicorn lifecycle.
    """
    app = mcp.streamable_http_app()
    app.add_route(
        "/context/manifest", _rest_manifest, methods=["GET"],
    )
    app.add_route(
        "/context/focused", _rest_focused, methods=["GET"],
    )
    return app


# ---------------------------------------------------------------------------
# Threaded uvicorn lifecycle
# ---------------------------------------------------------------------------


_server: uvicorn.Server | None = None
_thread: threading.Thread | None = None
_lifecycle_lock = threading.Lock()


def _flag_enabled() -> bool:
    """Read ``AGORA_ENABLE_UI_MCP`` at call time (not import time) so
    the operator can toggle the flag without restarting tests."""
    return os.environ.get(FLAG_ENV_VAR, "").strip() in ("1", "true", "yes", "on")


def _resolve_port() -> int:
    raw = os.environ.get(PORT_ENV_VAR, "").strip()
    if not raw:
        return DEFAULT_PORT
    try:
        return int(raw)
    except ValueError:
        logger.warning(
            "%s=%r is not an integer; falling back to %d",
            PORT_ENV_VAR, raw, DEFAULT_PORT,
        )
        return DEFAULT_PORT


def _assert_loopback(host: str) -> None:
    if host not in LOOPBACK_HOSTS:
        raise UIContextStartupError(
            f"agora-ui refusing to bind to non-loopback host {host!r}. "
            f"v0 has no auth; loopback bind is the only safe form. "
            f"There is no --insecure override."
        )


def start_ui_context_server(
    *,
    registry: ContextRegistry | None = None,
    host: str = "127.0.0.1",
    port: int | None = None,
    parent: Any = None,
) -> bool:
    """Start the server in a daemon thread if the flag is on.

    Called from :mod:`agora.ui.app` after ``MainWindow.__init__``
    returns (so widgets have had a chance to register). Attaches the
    Qt bridge to ``registry`` (must be called on the Qt thread) so
    the marshal is usable before uvicorn accepts its first request.

    Args:
        registry: Optional registry override — production always
            uses the module singleton.
        host: Bind host. Must be loopback.
        port: Bind port. ``None`` reads :data:`PORT_ENV_VAR`.
        parent: Optional ``QObject`` to parent the QtBridge to.
            Recommended: pass the main window so the bridge is
            garbage-collected with the GUI.

    Returns:
        True if the server was started, False if the flag was off.
        Raises :class:`UIContextStartupError` on non-loopback bind.
    """
    global _server, _thread
    if not _flag_enabled():
        logger.info(
            "agora-ui context server: %s not set — skipping start",
            FLAG_ENV_VAR,
        )
        return False

    reg = registry if registry is not None else get_registry()
    reg.attach_qt_bridge(parent=parent)

    _assert_loopback(host)
    effective_port = port if port is not None else _resolve_port()

    with _lifecycle_lock:
        if _server is not None:
            logger.info("agora-ui context server: already running")
            return True

        config = uvicorn.Config(
            app=build_app(),
            host=host,
            port=effective_port,
            log_level="info",
            access_log=False,
        )
        _server = uvicorn.Server(config)
        # Signal handlers can only be installed on the main thread —
        # skip them since we're running in a daemon thread.
        _server.install_signal_handlers = False

        def _run() -> None:
            # Own event loop per thread — never share Qt's or the
            # main thread's.
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                loop.run_until_complete(_server.serve())
            except Exception:
                logger.exception(
                    "agora-ui context server: serve loop crashed"
                )
            finally:
                loop.close()

        _thread = threading.Thread(
            target=_run, name="agora-ui-context-server", daemon=True,
        )
        _thread.start()
        logger.info(
            "agora-ui context server started on http://%s:%d "
            "(MCP at /mcp, REST at /context/*)",
            host, effective_port,
        )
        return True


def stop_ui_context_server(*, timeout: float = 5.0) -> None:
    """Stop the server thread if running.

    Sets ``server.should_exit`` (uvicorn's blessed shutdown signal)
    and joins the thread with a timeout. Called from the GUI
    shutdown path BEFORE orchestrator release — a stuck HTTP handler
    should not hold up backend teardown.
    """
    global _server, _thread
    with _lifecycle_lock:
        if _server is None:
            return
        _server.should_exit = True
        thread = _thread
        _server = None
        _thread = None
    if thread is not None:
        thread.join(timeout=timeout)
        if thread.is_alive():
            logger.warning(
                "agora-ui context server thread did not exit within %.1fs",
                timeout,
            )
        else:
            logger.info("agora-ui context server stopped")


def is_running() -> bool:
    """True iff the server thread is currently alive."""
    with _lifecycle_lock:
        return _thread is not None and _thread.is_alive()


# ---------------------------------------------------------------------------
# Central registry seeding (mcp-http Unit 4)
#
# Unlike the stdio servers, agora-ui is GUI-hosted and has no main() of
# its own — so the ensure_registered + --register helper lives here and
# is invoked via `python -m agora.ui_context.server --register`. Mirrors
# mindmap/mcp_server.py's pattern, but the entry is url-shaped (http).
# ---------------------------------------------------------------------------

REGISTRY_ID = "agora-ui"
REGISTRY_NAME = "Agora UI Context"
REGISTRY_DESCRIPTION = (
    "Read + steer the running Agora GUI: ui_list_panels, ui_read_panel, "
    "ui_act, ui_focus. Streamable-HTTP, loopback-only. The GUI must be "
    "running with AGORA_ENABLE_UI_MCP=1 for this server to answer — an "
    "agent assigned this server simply starts without the ui_* tools "
    "when the GUI is closed."
)
# ${VAR} is deliberate — Unit 2's connect-time expansion resolves it, so
# a non-default AGORA_UI_MCP_PORT needs no re-registration.
REGISTRY_URL = "http://127.0.0.1:${AGORA_UI_MCP_PORT}/mcp"


def build_registry_entry() -> Any:
    """The url-shaped ``agora-ui`` registry entry (transport=http)."""
    from agora.core.models import MCPRegistryEntry
    return MCPRegistryEntry(
        registry_id=REGISTRY_ID,
        name=REGISTRY_NAME,
        description=REGISTRY_DESCRIPTION,
        command="",
        args=[],
        env={},
        transport="http",
        url=REGISTRY_URL,
    )


async def ensure_registered(registry: Any) -> Any:
    """Idempotently add-or-update the ``agora-ui`` registry entry
    (keyed on registry_id). Returns the entry."""
    entry = build_registry_entry()
    existing = await registry.get(entry.registry_id)
    if existing is None:
        await registry.add(entry)
        logger.info("Registered %s in the MCP registry.", entry.registry_id)
    else:
        await registry.update(entry)
        logger.info("Updated %s in the MCP registry.", entry.registry_id)
    return entry


async def _register_cli() -> int:
    """``--register`` flow: seed agora-ui, then smoke it via
    registry.test_server() (which will report the GUI being down as a
    truthful failure — registration itself still succeeds). Returns a
    process exit code (0 = registered; the smoke result never fails the
    exit, since --register is typically run without the GUI up)."""
    from agora.core.database import Database
    from agora.core.mcp_registry import MCPRegistry

    dsn = os.environ.get(
        "AGORA_DATABASE_URL",
        "postgresql://agora:agora_dev@localhost:5433/agora",
    )
    db = Database(dsn)
    await db.connect()
    try:
        registry = MCPRegistry(db)
        entry = await ensure_registered(registry)
        print(f"Registered {entry.registry_id} in the MCP registry.")
        print(
            "Assign it to an agent from the 🗄️ MCP Registry panel, then "
            "restart the agent. The GUI must be running with "
            "AGORA_ENABLE_UI_MCP=1 for the ui_* tools to appear."
        )
        result = await registry.test_server(entry)
        status = "reachable" if result.get("success") else "not reachable"
        print(f"Smoke: {status} — {result.get('message', '')}")
        return 0
    finally:
        await db.close()


def main() -> None:
    """Entry point for ``python -m agora.ui_context.server``.

    Only ``--register`` is supported (the server itself is GUI-hosted and
    started from ``agora.ui.app``, not standalone)."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
    )
    if "--register" in sys.argv[1:]:
        raise SystemExit(asyncio.run(_register_cli()))
    print(
        "agora-ui context server is GUI-hosted; it starts with the GUI "
        "when AGORA_ENABLE_UI_MCP=1.\n"
        "Use --register to add it to the central MCP registry."
    )


if __name__ == "__main__":
    main()
