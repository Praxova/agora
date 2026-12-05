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

"""Unit tests for :mod:`agora.ui_context.registry`.

Two layers:

* **Non-Qt** — register/unregister, mark_dirty, manifest, focus,
  get_provider. These use pure Python fake providers and exercise the
  cache-only paths. No QApplication required.
* **Qt marshal** — happy path (submit a callable, get its return
  value back on the server thread) and TimeoutError (submit a
  callable while the Qt event loop never runs). Uses a module-scoped
  ``QCoreApplication`` fixture mirroring
  ``tests/unit/test_kerux_control.py``.

The autouse ``reset_registry`` fixture is critical: the module
singleton must not leak between tests.
"""

from __future__ import annotations

import sys
import threading
import time
from typing import Any, Literal

import pytest
from PySide6.QtCore import QCoreApplication

from agora.ui_context.protocol import (
    ActionResult,
    ActionSpec,
    ContextNode,
)
from agora.ui_context.registry import (
    ContextRegistry,
    get_registry,
    reset_registry_for_tests,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def reset_registry():
    """Wipe the process singleton before AND after each test.

    Registry state persists across tests via the module singleton;
    without this fixture, a test that registers panel_id X leaks
    into any later test that assumes an empty registry.
    """
    reset_registry_for_tests()
    yield
    reset_registry_for_tests()


@pytest.fixture(scope="module")
def _qapp():
    """QCoreApplication for the marshal tests.

    Widgets not needed for the bridge — QCoreApplication runs the
    event loop and satisfies QObject's ownership needs. Mirrors
    ``tests/unit/test_kerux_control.py::_qapp``.
    """
    app = QCoreApplication.instance() or QCoreApplication(sys.argv)
    yield app


# ---------------------------------------------------------------------------
# Fake providers
# ---------------------------------------------------------------------------


class _FakePanel:
    """Minimally-conforming ContextProvider for the non-Qt tests."""

    def __init__(
        self, panel_id: str = "fake", describe_text: str = "fake panel",
    ) -> None:
        self.context_id = panel_id
        self.describe_text = describe_text
        self.describe_calls = 0
        self.serialize_calls = 0
        self.act_calls: list[tuple[str, dict[str, Any]]] = []

    def context_describe(self) -> str:
        self.describe_calls += 1
        return self.describe_text

    def context_serialize(
        self,
        detail: Literal["summary", "full"] = "summary",
        scope: str | None = None,
        since: str | None = None,
        budget_chars: int | None = None,
    ) -> ContextNode:
        self.serialize_calls += 1
        return ContextNode(
            id=self.context_id, role="pane", label=self.describe_text,
        )

    def context_actions(self) -> list[ActionSpec]:
        return [ActionSpec(name="reveal", description="reveal a thing")]

    def context_act(
        self, action: str, params: dict[str, Any],
    ) -> ActionResult:
        self.act_calls.append((action, params))
        return ActionResult(ok=True, message=f"did {action}")


# ---------------------------------------------------------------------------
# Non-Qt tests
# ---------------------------------------------------------------------------


class TestRegisterAndManifest:
    def test_get_registry_returns_singleton(self):
        r1 = get_registry()
        r2 = get_registry()
        assert r1 is r2
        assert isinstance(r1, ContextRegistry)

    def test_reset_creates_fresh_instance(self):
        """The test fixture's reset must actually make a new
        instance so tests can rely on empty starting state."""
        r1 = get_registry()
        r1.register(_FakePanel(panel_id="x"))
        assert len(r1.manifest()) == 1
        reset_registry_for_tests()
        r2 = get_registry()
        assert r2 is not r1
        assert r2.manifest() == []

    def test_register_populates_manifest_entry(self):
        r = get_registry()
        p = _FakePanel(panel_id="p1", describe_text="p1 — 3 items")
        r.register(p)
        entries = r.manifest()
        assert len(entries) == 1
        e = entries[0]
        assert e.panel_id == "p1"
        assert e.title == "p1"
        assert e.describe == "p1 — 3 items"
        assert e.dirty_at != ""  # populated on register
        assert e.change_count == 1
        assert e.focused is False

    def test_register_is_idempotent_replace(self):
        """Registering the same id twice replaces the earlier provider
        — matches how widgets rebuild on config reload."""
        r = get_registry()
        p1 = _FakePanel(panel_id="dup", describe_text="first")
        p2 = _FakePanel(panel_id="dup", describe_text="second")
        r.register(p1)
        r.register(p2)
        assert r.get_provider("dup") is p2
        assert r.get_entry("dup").describe == "second"
        # Still only one entry.
        assert len(r.manifest()) == 1

    def test_unregister_removes_entry_and_clears_focus(self):
        r = get_registry()
        r.register(_FakePanel(panel_id="p1"))
        r.set_focus("p1")
        assert r.get_focus() == "p1"
        r.unregister("p1")
        assert r.manifest() == []
        assert r.get_provider("p1") is None
        assert r.get_focus() is None

    def test_unregister_unknown_is_silent_noop(self):
        r = get_registry()
        r.unregister("never-registered")  # must not raise

    def test_describe_failure_at_register_captured(self):
        """A provider whose ``context_describe`` raises still lands
        in the registry — we just record an empty describe rather
        than crashing the widget construction path."""
        class _Broken(_FakePanel):
            def context_describe(self) -> str:
                raise RuntimeError("boom")

        r = get_registry()
        r.register(_Broken(panel_id="broken"))
        e = r.get_entry("broken")
        assert e is not None
        assert e.describe == ""

    def test_manifest_returns_snapshot_not_live_ref(self):
        """Mutating the returned list / entries must not touch
        registry state."""
        r = get_registry()
        r.register(_FakePanel(panel_id="p1", describe_text="v1"))
        snap = r.manifest()
        snap[0].describe = "MUTATED"
        snap.clear()
        assert r.get_entry("p1").describe == "v1"
        assert len(r.manifest()) == 1


class TestMarkDirty:
    def test_mark_dirty_refreshes_describe_and_bumps_count(self):
        r = get_registry()
        p = _FakePanel(panel_id="p1", describe_text="v1")
        r.register(p)
        # register() already called context_describe once — reset the
        # counter so the assertion below reflects mark_dirty alone.
        p.describe_calls = 0
        p.describe_text = "v2"
        first_dirty = r.get_entry("p1").dirty_at
        # ``_now_iso`` uses microsecond precision so back-to-back
        # calls tick — no sleep needed.
        r.mark_dirty("p1")
        e = r.get_entry("p1")
        assert e.describe == "v2"
        assert e.change_count == 2
        assert e.dirty_at != first_dirty
        assert p.describe_calls == 1

    def test_mark_dirty_unknown_is_silent_noop(self):
        r = get_registry()
        r.mark_dirty("never-registered")  # must not raise

    def test_describe_failure_at_mark_dirty_keeps_old_describe(self):
        """Provider raises mid-refresh — the entry retains its previous
        describe so the manifest doesn't flicker to empty on a
        transient error."""
        p = _FakePanel(panel_id="p1", describe_text="v1")
        r = get_registry()
        r.register(p)

        def _boom() -> str:
            raise RuntimeError("boom")

        p.context_describe = _boom  # type: ignore[assignment]
        r.mark_dirty("p1")
        e = r.get_entry("p1")
        assert e.describe == "v1"  # unchanged
        # change_count still bumps — a caller polling counts still
        # sees "something happened", they just can't rely on
        # describe reflecting it.
        assert e.change_count == 2


class TestFocus:
    def test_set_focus_returns_focused_entry(self):
        r = get_registry()
        r.register(_FakePanel(panel_id="p1", describe_text="p1"))
        entry = r.set_focus("p1")
        assert entry is not None
        assert entry.panel_id == "p1"
        assert entry.focused is True
        assert r.get_focus() == "p1"

    def test_clear_focus_returns_none(self):
        r = get_registry()
        r.register(_FakePanel(panel_id="p1"))
        r.set_focus("p1")
        result = r.set_focus(None)
        assert result is None
        assert r.get_focus() is None

    def test_set_focus_on_unknown_is_silent_noop(self):
        r = get_registry()
        result = r.set_focus("nope")
        assert result is None
        assert r.get_focus() is None

    def test_manifest_marks_focused_entry(self):
        r = get_registry()
        r.register(_FakePanel(panel_id="a"))
        r.register(_FakePanel(panel_id="b"))
        r.set_focus("b")
        by_id = {e.panel_id: e for e in r.manifest()}
        assert by_id["a"].focused is False
        assert by_id["b"].focused is True


# ---------------------------------------------------------------------------
# Qt marshal tests — require the QCoreApplication event loop
# ---------------------------------------------------------------------------


def _pump_until(app: QCoreApplication, cond, timeout: float = 2.0) -> None:
    """Pump Qt events on the main thread until ``cond()`` is truthy
    or ``timeout`` seconds elapse.

    Used to keep the Qt event loop turning while a background thread
    calls into the registry's marshal — without this the queued slot
    never runs and every marshal times out.
    """
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        app.processEvents()
        if cond():
            return
        time.sleep(0.005)


class TestQtMarshal:
    def test_run_on_qt_before_attach_raises_runtime_error(self, _qapp):
        r = get_registry()
        with pytest.raises(RuntimeError, match="attach_qt_bridge"):
            r.run_on_qt(lambda: 1)

    def test_run_on_qt_happy_path(self, _qapp):
        """Background thread submits a callable; the Qt event loop
        drains it; the caller thread gets the return value."""
        r = get_registry()
        r.attach_qt_bridge()
        assert r.has_qt_bridge()

        # The callable runs on the Qt thread — record which thread
        # it saw, and return a payload.
        qt_thread_id = threading.get_ident()

        def _on_qt() -> dict:
            return {
                "thread": threading.get_ident(),
                "payload": [1, 2, 3],
            }

        result_holder: dict = {}
        error_holder: dict = {}

        def _worker() -> None:
            try:
                result_holder["r"] = r.run_on_qt(_on_qt, timeout=2.0)
            except BaseException as e:
                error_holder["e"] = e

        t = threading.Thread(target=_worker)
        t.start()
        _pump_until(_qapp, lambda: not t.is_alive(), timeout=2.0)
        t.join(timeout=2.0)

        assert "e" not in error_holder, error_holder.get("e")
        r_val = result_holder["r"]
        assert r_val["payload"] == [1, 2, 3]
        # The callable ran on the main (Qt) thread — not the worker.
        assert r_val["thread"] == qt_thread_id

    def test_run_on_qt_re_raises_provider_exception(self, _qapp):
        """If the marshalled callable raises, the exception is
        re-raised verbatim in the caller thread."""
        r = get_registry()
        r.attach_qt_bridge()

        def _boom() -> None:
            raise ValueError("provider blew up")

        error_holder: dict = {}

        def _worker() -> None:
            try:
                r.run_on_qt(_boom, timeout=2.0)
            except BaseException as e:
                error_holder["e"] = e

        t = threading.Thread(target=_worker)
        t.start()
        _pump_until(_qapp, lambda: not t.is_alive(), timeout=2.0)
        t.join(timeout=2.0)

        assert isinstance(error_holder.get("e"), ValueError)
        assert str(error_holder["e"]) == "provider blew up"

    def test_run_on_qt_times_out_when_event_loop_is_stalled(self, _qapp):
        """The marshal's TimeoutError fires when the slot never runs
        — simulate this by NOT pumping the Qt event loop from the
        main thread. The submission sits in the queue; the worker's
        Event.wait() expires; TimeoutError is raised.

        This is the failure mode a slow / deadlocked panel produces
        in production: the server thread must NEVER hang waiting on
        a broken Qt-side callback."""
        r = get_registry()
        r.attach_qt_bridge()

        error_holder: dict = {}

        def _worker() -> None:
            try:
                r.run_on_qt(lambda: 42, timeout=0.2)
            except BaseException as e:
                error_holder["e"] = e

        t = threading.Thread(target=_worker)
        t.start()
        # Deliberately DO NOT pump the event loop — the queued slot
        # never fires.
        t.join(timeout=1.0)

        assert isinstance(error_holder.get("e"), TimeoutError)

    def test_attach_qt_bridge_is_idempotent(self, _qapp):
        r = get_registry()
        r.attach_qt_bridge()
        bridge1 = r._bridge
        r.attach_qt_bridge()
        bridge2 = r._bridge
        assert bridge1 is bridge2
