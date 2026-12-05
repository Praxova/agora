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

"""Process-global :class:`ContextRegistry` + Qt marshaling bridge.

The registry sits between two threads:

* **Qt main thread** — widgets call :meth:`ContextRegistry.register` at
  construction and :meth:`ContextRegistry.mark_dirty` whenever their
  displayed state changes. Both are lock-cheap and never marshal.
* **Server thread** — the HTTP / MCP handlers call
  :meth:`ContextRegistry.manifest` (served entirely from the cache — no
  marshal), and :meth:`ContextRegistry.run_on_qt` for anything that
  touches Qt objects (``context_serialize`` / ``context_act`` / any
  ``context_actions`` read via the marshal path).

The marshal uses ``QMetaObject.invokeMethod(..., Qt.QueuedConnection)``
against a small :class:`QtBridge` QObject parented to the Qt thread; the
submitter waits on a :class:`threading.Event` and raises
:class:`TimeoutError` when the slot does not run in time. That is the
only correct cross-thread call for a slot the QObject-affinity thread
must execute, and it never blocks the Qt event loop on a Python-side
lock the way ``BlockingQueuedConnection`` would.

Test seams:

* :func:`reset_registry_for_tests` clears the module singleton. Every
  test that touches the registry MUST call it (autouse fixture).
* :meth:`ContextRegistry.attach_qt_bridge` is optional in headless
  tests — the non-Qt half (register/dirty/manifest/focus) works
  without it. Only :meth:`run_on_qt` requires the bridge.
"""

from __future__ import annotations

import logging
import queue
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from PySide6.QtCore import QMetaObject, QObject, Qt, Slot

from agora.ui_context.protocol import ContextProvider, PanelManifestEntry

logger = logging.getLogger(__name__)


# Default marshal timeout. 3 seconds picks up a genuinely slow panel
# without pinning the server thread indefinitely on a broken provider.
DEFAULT_MARSHAL_TIMEOUT_SECONDS: float = 3.0


# ---------------------------------------------------------------------------
# QtBridge — the QueuedConnection target
# ---------------------------------------------------------------------------


class QtBridge(QObject):
    """QObject with a single slot that drains a submission queue.

    Construction MUST happen on the Qt main thread — the object's
    thread-affinity is set at construction, and that is the thread the
    slot will execute on. :meth:`ContextRegistry.attach_qt_bridge`
    handles this correctly when the caller is Qt-side.
    """

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        # Every ``run_on_qt`` call enqueues one submission; the slot
        # drains the queue on the Qt thread. Using a thread-safe
        # queue instead of a plain list means the submitter thread
        # and the Qt thread can each touch it without a lock.
        self._pending: queue.Queue[
            tuple[Callable[..., Any], tuple, dict, threading.Event, dict]
        ] = queue.Queue()

    @Slot()
    def _drain(self) -> None:
        """Run every submitted callable on this (Qt) thread.

        Each ``run_on_qt`` invocation posts one ``_drain`` slot call,
        but a slot burst may see multiple submissions if the queue
        piles up while the loop is busy — drain everything currently
        pending so no submission is left waiting on a stale event.
        """
        while True:
            try:
                fn, args, kwargs, event, holder = self._pending.get_nowait()
            except queue.Empty:
                return
            try:
                holder["result"] = fn(*args, **kwargs)
            except BaseException as exc:  # noqa: BLE001 — forwarded verbatim
                holder["error"] = exc
            finally:
                event.set()


# ---------------------------------------------------------------------------
# ContextRegistry — the process singleton
# ---------------------------------------------------------------------------


class ContextRegistry:
    """Process-global registry of :class:`ContextProvider` instances.

    Do NOT instantiate directly — call :func:`get_registry`. The
    singleton pattern keeps the wire model coherent: every process
    has exactly one manifest, and the HTTP server reads the same
    registry the widgets write to.

    Thread-safety: all state is protected by ``self._lock`` (an
    ``RLock`` — some code paths call registry methods reentrantly
    from provider callbacks). The Qt marshal is a separate concern
    handled by :class:`QtBridge`.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._providers: dict[str, ContextProvider] = {}
        self._entries: dict[str, PanelManifestEntry] = {}
        self._focus: str | None = None
        self._bridge: QtBridge | None = None

    # ── Qt-thread API — register / unregister / mark_dirty ────────────

    def register(self, provider: ContextProvider) -> None:
        """Register ``provider`` and populate its manifest entry.

        Called from the Qt thread at widget construction. Idempotent
        replace by ``context_id``: registering the same id twice
        replaces the earlier provider (typical when a widget is
        rebuilt after a config reload).

        The provider's ``context_describe`` is called synchronously
        as part of registration so the manifest entry is populated
        from the start.
        """
        panel_id = provider.context_id
        entry = PanelManifestEntry(panel_id=panel_id, title=panel_id)
        try:
            entry.describe = provider.context_describe()
        except Exception:
            logger.exception(
                "ContextRegistry: %s.context_describe raised at register",
                panel_id,
            )
            entry.describe = ""
        entry.dirty_at = _now_iso()
        entry.change_count = 1
        with self._lock:
            self._providers[panel_id] = provider
            self._entries[panel_id] = entry
            entry.focused = self._focus == panel_id
        logger.info("ContextRegistry: registered %s", panel_id)

    def unregister(self, panel_id: str) -> None:
        """Remove ``panel_id`` from the registry.

        Called from the Qt thread at widget teardown. Silent no-op
        on unknown ids so callers don't need to track registration
        state. Clears focus if the unregistered panel was the focus.
        """
        with self._lock:
            self._providers.pop(panel_id, None)
            self._entries.pop(panel_id, None)
            if self._focus == panel_id:
                self._focus = None
        logger.info("ContextRegistry: unregistered %s", panel_id)

    def mark_dirty(self, panel_id: str) -> None:
        """Refresh the manifest entry for ``panel_id``.

        Called from the Qt thread whenever the provider's displayed
        state changes (paired with every ``dataReady`` emission,
        selection change, etc.). Silent no-op if the panel is not
        registered — makes it safe to sprinkle without registration
        precondition checks.

        Calls ``context_describe`` synchronously so the cached line
        reflects the fresh state; the manifest is served from this
        cache and never marshals.
        """
        with self._lock:
            provider = self._providers.get(panel_id)
            entry = self._entries.get(panel_id)
            if provider is None or entry is None:
                return
        # ``context_describe`` runs OUTSIDE the lock — it may itself
        # touch Qt objects (already on the Qt thread here) and we
        # don't want to hold the lock across arbitrary provider code.
        try:
            desc = provider.context_describe()
        except Exception:
            logger.exception(
                "ContextRegistry: %s.context_describe raised at mark_dirty",
                panel_id,
            )
            desc = entry.describe
        with self._lock:
            fresh_entry = self._entries.get(panel_id)
            if fresh_entry is None:
                return  # unregistered mid-refresh — drop the update
            fresh_entry.describe = desc
            fresh_entry.dirty_at = _now_iso()
            fresh_entry.change_count += 1

    # ── Either-thread API — read-only cache queries + focus ─────────

    def manifest(self) -> list[PanelManifestEntry]:
        """Return a snapshot copy of every registered manifest entry.

        Served entirely from the cache — never marshals, never touches
        Qt objects — so an HTTP handler on the server thread can call
        this without any latency risk. Order is registration order
        (Python dict insertion order); callers wanting a stable sort
        should sort by ``panel_id``.
        """
        with self._lock:
            focus = self._focus
            # Deep-ish copy: rebuild each entry so a caller who
            # mutates the list can't corrupt registry state.
            snapshot = []
            for e in self._entries.values():
                snapshot.append(
                    PanelManifestEntry(
                        panel_id=e.panel_id,
                        title=e.title,
                        describe=e.describe,
                        dirty_at=e.dirty_at,
                        change_count=e.change_count,
                        focused=(e.panel_id == focus),
                    )
                )
        return snapshot

    def get_entry(self, panel_id: str) -> PanelManifestEntry | None:
        """Return one panel's cached entry, or ``None`` if unregistered.

        Like :meth:`manifest`, purely cache-served — safe from either
        thread.
        """
        with self._lock:
            e = self._entries.get(panel_id)
            if e is None:
                return None
            return PanelManifestEntry(
                panel_id=e.panel_id,
                title=e.title,
                describe=e.describe,
                dirty_at=e.dirty_at,
                change_count=e.change_count,
                focused=(e.panel_id == self._focus),
            )

    def get_provider(self, panel_id: str) -> ContextProvider | None:
        """Return the raw provider for ``panel_id``, if any.

        The server uses this to marshal ``context_serialize`` /
        ``context_act`` calls onto the Qt thread. Never touch the
        provider directly from the server thread — always go through
        :meth:`run_on_qt`.
        """
        with self._lock:
            return self._providers.get(panel_id)

    def set_focus(self, panel_id: str | None) -> PanelManifestEntry | None:
        """Set (or clear) the current-focus panel.

        Settable from either thread — same lock as everything else.
        Returns the resulting focused entry (or ``None`` when
        clearing / when the id is unknown, matching the ``ui_focus``
        tool's contract).
        """
        with self._lock:
            if panel_id is not None and panel_id not in self._entries:
                # Unknown id — refuse silently so the caller sees the
                # existing focus unchanged; the tool contract lets us
                # return ``None`` for unknowns.
                logger.info(
                    "ContextRegistry: refusing focus for unknown %s",
                    panel_id,
                )
                return None
            self._focus = panel_id
            if panel_id is None:
                return None
            e = self._entries[panel_id]
            return PanelManifestEntry(
                panel_id=e.panel_id,
                title=e.title,
                describe=e.describe,
                dirty_at=e.dirty_at,
                change_count=e.change_count,
                focused=True,
            )

    def get_focus(self) -> str | None:
        with self._lock:
            return self._focus

    # ── Qt marshaling bridge ─────────────────────────────────────────

    def attach_qt_bridge(self, parent: QObject | None = None) -> None:
        """Create the :class:`QtBridge` on the current (Qt) thread.

        Idempotent — the second call is a no-op. Must be called on
        the Qt main thread for the slot's thread-affinity to be
        correct.
        """
        with self._lock:
            if self._bridge is not None:
                return
            self._bridge = QtBridge(parent)

    def has_qt_bridge(self) -> bool:
        with self._lock:
            return self._bridge is not None

    def run_on_qt(
        self,
        fn: Callable[..., Any],
        *args: Any,
        timeout: float = DEFAULT_MARSHAL_TIMEOUT_SECONDS,
        **kwargs: Any,
    ) -> Any:
        """Marshal ``fn(*args, **kwargs)`` onto the Qt thread and
        return its result.

        Called from the server thread. Uses
        :class:`QMetaObject.invokeMethod` with
        ``Qt.QueuedConnection`` — the correct cross-thread call — and
        waits on a :class:`threading.Event` with a timeout.

        Raises:
            RuntimeError: if the Qt bridge has not been attached yet
                (i.e. the GUI hasn't finished starting).
            TimeoutError: if the slot does not complete within
                ``timeout`` seconds. Server-side handlers should catch
                this and return a clean error to the consumer rather
                than hang.
            Exception: any exception the callable raised is
                re-raised verbatim in the caller thread.
        """
        bridge = self._bridge
        if bridge is None:
            raise RuntimeError(
                "ContextRegistry.run_on_qt called before attach_qt_bridge; "
                "the GUI process must attach the bridge before serving "
                "requests"
            )
        event = threading.Event()
        holder: dict[str, Any] = {}
        bridge._pending.put((fn, args, kwargs, event, holder))
        # QueuedConnection is safe to invoke from any thread — Qt's
        # design promise. If the Qt event loop is stalled, the wait
        # below expires and we surface TimeoutError.
        QMetaObject.invokeMethod(
            bridge, "_drain", Qt.ConnectionType.QueuedConnection,
        )
        if not event.wait(timeout):
            raise TimeoutError(
                f"ContextRegistry.run_on_qt: Qt marshal did not "
                f"complete within {timeout}s"
            )
        if "error" in holder:
            raise holder["error"]
        return holder["result"]


# ---------------------------------------------------------------------------
# Module singleton
# ---------------------------------------------------------------------------


_registry: ContextRegistry | None = None
_singleton_lock = threading.Lock()


def get_registry() -> ContextRegistry:
    """Return the process-global :class:`ContextRegistry`.

    Lazily constructed on first call so importing this module has no
    side effects. All callers (widgets, server, tests) go through
    this factory.
    """
    global _registry
    with _singleton_lock:
        if _registry is None:
            _registry = ContextRegistry()
        return _registry


def reset_registry_for_tests() -> None:
    """Discard the module singleton — TEST USE ONLY.

    Production code MUST NOT call this — dropping the registry
    while widgets still hold references to it leaves the registration
    state inconsistent. Tests use it in autouse fixtures to isolate
    between cases.
    """
    global _registry
    with _singleton_lock:
        _registry = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _now_iso() -> str:
    """UTC ISO-8601 timestamp with microsecond precision.

    Microsecond granularity matters for tests that rapid-fire
    ``mark_dirty`` calls and assert the timestamp changed —
    second-precision would collapse those into a single value.
    """
    return datetime.now(UTC).isoformat(timespec="microseconds").replace(
        "+00:00", "Z",
    )
