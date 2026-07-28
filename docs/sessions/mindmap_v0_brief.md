# Mind Map v0 — brainstorm canvas + provider #3 (session brief)

**Repo:** agora, branch `main`. **Touches:** NEW package
`src/agora/mindmap/` (manager.py, importer.py, mcp_server.py), schema
DDL (two tables, house pattern), NEW
`ui/widgets/mindmap_widget.py`, `ui/main_window.py` (lazy
construction + toolbar action), tests, README.
**Does NOT touch:** ui_context package (if the contract pinches,
STOP and surface — that rule carried its weight last brief),
pm/ package, Kerux repo.

## Context (the rulings)

The brainstorming surface that retires the MindManager subscription
and stale Freeplane: a Postgres-backed mind map rendered in the GUI,
readable and WRITABLE by the model. The design lesson from the PM
timeline applies verbatim — data first, rendered second. The DB is
the single source of truth; the canvas is a view; every consumer
(GUI, provider, MCP) funnels through one manager.

Revised ruling on rendering (2026-07-15): vis-network in a
QWebEngineView + QWebChannel bridge — the proven house pattern from
pm_dashboard_widget.py, which already renders a vis-network graph.
NOT QGraphicsScene. Mirror the PMBridge idiom exactly (Slots from
JS, Signals to JS, cached last payload).

Tree-only in v0. A mind map IS a tree, and its natural provider
serialization is an indented outline — the strongest
serialize-don't-screenshot case in the whole GUI.

Why a stdio MCP server ships in v0 (Unit 6): the bound agent's tools
come from stdio-only MCPManager, so a DB-direct `agora-mindmap`
stdio server makes VOICE-driven brainstorming work TODAY — "add a
risks branch under deployment," spoken, escalated, acted, rendered —
without waiting for mcp_http_client. The provider actions and the
MCP tools deliberately share one vocabulary and one manager, so the
two paths cannot drift.

## Unit 1 — schema + models

Two tables, following the existing DDL-list pattern (check whether
pm's tables live in core/database.py's list or a pm-local schema
init, and put these wherever pm's went):

```sql
CREATE TABLE IF NOT EXISTS mind_maps (
    map_id      TEXT PRIMARY KEY,
    title       TEXT NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL,
    updated_at  TIMESTAMPTZ NOT NULL,
    metadata    JSONB NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS mind_map_nodes (
    node_id     TEXT PRIMARY KEY,
    map_id      TEXT NOT NULL REFERENCES mind_maps(map_id)
                ON DELETE CASCADE,
    parent_id   TEXT REFERENCES mind_map_nodes(node_id)
                ON DELETE CASCADE,
    position    INTEGER NOT NULL,
    text        TEXT NOT NULL,
    notes       TEXT,
    style       JSONB,
    created_at  TIMESTAMPTZ NOT NULL,
    updated_at  TIMESTAMPTZ NOT NULL
);
```

Plus an index on (map_id, parent_id). `parent_id IS NULL` = the
map's root node (enforce exactly one root per map in the manager,
not the schema). Dataclasses colocated per pm's precedent — check
where PMManager's models live and mirror.

## Unit 2 — MindMapManager (`mindmap/manager.py`)

Async, house style, every mutation bumps the map's `updated_at`:

- Maps: `create_map(title)` (creates the root node with the same
  text), `list_maps()`, `get_map(map_id)`, `rename_map`,
  `delete_map` (cascade).
- Nodes: `add_node(map_id, parent_id, text, position=None)` →
  appended at end when position is None, siblings renumbered when
  inserted; `update_node(node_id, text=None, notes=None)`;
  `move_node(node_id, new_parent_id, position=None)` with a CYCLE
  CHECK (walk new parent's ancestry; moving under one's own
  descendant is a ValueError) and root-immovability;
  `delete_node(node_id)` → returns the deleted subtree count
  (cascade does the work; count first).
- Reads: `get_tree(map_id)` → nested dict (id, text, notes?,
  children ordered by position); `count_nodes(map_id)`;
  `find_nodes(map_id, text_query)` (ILIKE, for forgiving
  resolution).

## Unit 3 — Freeplane importer (`mindmap/importer.py`)

`.mm` is XML: nested `<node>` elements under `<map>`. stdlib
xml.etree only.

- Node text: `TEXT` attribute, or `<richcontent TYPE="NODE">` html
  flattened to plain text via itertext (Freeplane uses richcontent
  when formatting exists).
- `<richcontent TYPE="NOTE">` → the node's `notes`, flattened the
  same way.
- Sibling order preserved. `FOLDED`, icons, styles, clouds, and
  `<arrowlink>` cross-links are DROPPED — counted, not silently:
  return an `ImportReport(nodes_imported, notes_imported,
  dropped: dict[str, int])` surfaced to the user after import.
- `import_mm(path, manager) -> (map_id, ImportReport)`; map title
  from the root node text.
- Test with a fixture .mm exercising all of the above.

## Unit 4 — the widget (`ui/widgets/mindmap_widget.py`)

QWebEngineView + QWebChannel, mirroring pm_dashboard_widget.py's
bridge idiom. vis-network, hierarchical layout, direction LR
(Freeplane feel), physics OFF, all nodes rendered (no
folding in v0 — brainstorm scale).

- Toolbar: map selector combo, New Map, Import .mm (file dialog →
  importer → show the ImportReport), manual refresh.
- Editing (all through the manager, then reload payload):
  double-click = rename inline; Tab = add child of selection;
  Enter = add sibling; Del = delete (confirm dialog showing subtree
  count when children exist); context menu = "Move under..." with a
  simple parent picker dialog. Freeplane muscle memory is the spec:
  Tab/Enter must feel right.
- Notes: side pane shows/edits the selected node's notes.
- Refresh timer, 5s while visible: this is how agent/MCP edits
  appear "live" on canvas (reload payload when the map's updated_at
  moved; cheap query). No LISTEN/NOTIFY in v0.
- Cache `_last_payload` at every render — the provider reads the
  cache + selection, never the DB (the ui_context promise: what the
  user sees).
- main_window: lazy construction + toolbar action, mirroring the
  Mission Control site.

## Unit 5 — ContextProvider #3 (the rich write path)

- `context_id = "mindmap"`. `context_describe()`: "Mind map —
  '{title}': {n} nodes, selection={text or none}".
- Summary: root ContextNode, children as `tree_item` nodes
  (id=node_id, label=text, `annotations.has_notes` when true),
  nested to mirror the tree. Budget compression collapses the
  DEEPEST subtrees first into "(+N nodes)" annotations on their
  parents. Scopes: `"subtree:<node_id>"`, `"node:<id>"` (includes
  notes verbatim), `"selection"`.
- Actions (one vocabulary, shared with Unit 6; params use node_ids —
  they're right there in the summary tree):
  - `add_node {parent_id, text, position?}` → returns new node_id
  - `rename_node {node_id, text}`
  - `set_notes {node_id, notes}`
  - `move_node {node_id, new_parent_id, position?}` (cycle error
    surfaces as ActionResult ok=false)
  - `delete_node {node_id, force?}` — when the node has children,
    require `force: true`; otherwise return ok=false with the
    subtree count in the message. Agent-oops insurance.
  - `reveal {node_id}` (vis-network focus+select)
  - `create_map {title}`, `switch_map {map: "<title-or-id>"}`
    (name-first resolution — the ratified house pattern).
- `mark_dirty` on every mutation, map switch, and refresh that
  found changes.

## Unit 6 — stdio MCP server (`mindmap/mcp_server.py`)

Mirror pm/mcp_server.py structurally (FastMCP, own DB access,
runnable as `python -m agora.mindmap.mcp_server`). Tools = the same
vocabulary as the provider actions plus reads:
`list_maps`, `get_outline(map, subtree_of=None)` (indented text —
token-cheap), `add_node`, `rename_node`, `set_notes`, `move_node`,
`delete_node(force)`, `create_map`. All through MindMapManager; no
logic in the tool layer. `reveal` is GUI-only and NOT here.

README: how to add it to an agent's MCP config (this is what makes
the voice flow work before mcp_http lands), plus a note that the
GUI's 5s refresh is what surfaces external edits on canvas.

Register it in the central MCP registry so agent assignment is one
operation instead of YAML surgery: an idempotent
`ensure_registered(registry)` helper (add-or-update by name) behind
a `python -m agora.mindmap.mcp_server --register` argv branch.
Entry: name `agora-mindmap`, command = the venv python, args =
`["-m", "agora.mindmap.mcp_server"]`, env = {} (DB URL via the same
default the pm server uses), transport `"stdio"`, one-line
description. Smoke it with the registry's own `test_server()`.
Scope-adjacent and pre-approved: if agora-pm has no registry entry
either, register it the same way while you're in there. Also README
the direct Claude Code line for headless testing:
`claude mcp add agora-mindmap -- <venv python> -m
agora.mindmap.mcp_server`.

## Tests

- Manager: tree round-trip, sibling ordering + insertion, cycle
  rejection, root immovability, cascade counts, find_nodes.
- Importer: fixture .mm (TEXT + richcontent nodes, notes, dropped
  arrowlink/icons counted).
- Provider: outline serialize + budget collapse order, scope forms,
  every action happy path + delete-without-force refusal + cycle
  error surfacing.
- MCP server: tool smoke at whatever depth pm/mcp_server.py is
  covered — mirror, don't exceed.
- Widget: bridge/payload shaping with mocked manager.
- Suite green before and after; known 12+3 baseline unchanged.

## Acceptance (operator, at the headset — the payoff run)

1. Import a real Freeplane .mm from the archive. ImportReport counts
   match expectations; outline structure and notes survived.
2. Claude Code over agora-ui: `ui_read_panel mindmap` → the outline;
   `ui_act add_node` under a real node → the node appears on canvas
   within the 5s refresh; `reveal` zooms to it.
3. THE MARKER MOMENT: `--register` the server, assign it to the
   bound agent from the registry (MCPRegistryPanel or agora-admin's
   assign tool), restart the agent, then by voice: "add a branch called risks
   under deployment, with a couple of ideas under it." Escalation →
   tool calls → watch the canvas grow. That sentence rendering as
   nodes is this track's original thesis, verified.
4. Tab/Enter/Del/double-click editing feels like Freeplane.

## Scope out (relitigation guards)

- No arrowlinks/cross-links, no styles/icons/clouds, no
  folding/collapse, no drag-to-reparent (Move-under picker only).
- No .mm EXPORT (revisit only if roundtrip is ever wanted).
- No LISTEN/NOTIFY (5s timer is v0). No CLI. No MindManager-native
  import (its .mm export covers migration).
- No ui_context changes — pinch → stop and surface.

## Session start checklist

1. Clean tree on `main`; suite baseline recorded.
2. Read before editing: pm/manager.py + pm/mcp_server.py (structure
   to mirror), pm_dashboard_widget.py (bridge idiom + vis-network
   usage), the Mission Control provider (freshest action pattern),
   the DDL site where pm's tables live.
3. Units 1→6, commit per unit, `mindmap:` prefix. Natural split
   point after Unit 3 (headless core) or Unit 5 if the session runs
   long — Unit 6 is a clean second-session start.

**Effort:** ~2 sessions. Care points: cycle check, sibling
renumbering under concurrent agent edits (transactions), budget
collapse choosing deepest-first, and Tab/Enter feeling like home.
