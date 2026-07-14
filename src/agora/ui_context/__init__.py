"""``agora.ui_context`` — the ContextProvider contract + GUI-hosted MCP server.

Foveated-vision model of attention over the GUI: a cheap always-available
manifest (periphery), a budget-capped summary for the focused panel
(fovea), and scoped/full reads as deliberate attention. Every panel that
wants to be model-readable implements :class:`ContextProvider`; every
consumer speaks four verbs (``ui_list_panels`` / ``ui_read_panel`` /
``ui_act`` / ``ui_focus``).

Sub-modules:

* :mod:`agora.ui_context.protocol` — dataclasses + the
  :class:`ContextProvider` Protocol. No Qt dependency.
* :mod:`agora.ui_context.registry` — process-global registry + Qt
  marshaling bridge. Import site for Qt.
* :mod:`agora.ui_context.server` — FastMCP + REST HTTP server hosted
  in-process, streamable-HTTP on loopback.

See ``docs/sessions/ui_context_v0_brief.md`` for the design rationale.
"""

from agora.ui_context.protocol import (
    ActionResult,
    ActionSpec,
    ContextNode,
    ContextProvider,
    PanelManifestEntry,
)

__all__ = [
    "ActionResult",
    "ActionSpec",
    "ContextNode",
    "ContextProvider",
    "PanelManifestEntry",
]
