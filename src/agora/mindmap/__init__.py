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

"""``agora.mindmap`` — Postgres-backed brainstorm mind map.

The brainstorming surface that retires MindManager / Freeplane: a mind
map stored in Postgres (``mind_maps`` + ``mind_map_nodes``), rendered in
the GUI as a vis-network tree, and readable + WRITABLE by the model via
both ContextProvider #3 and a stdio MCP server. Every consumer — GUI,
provider, MCP — funnels through one :class:`MindMapManager`; the DB is
the single source of truth, the canvas is a view.

Sub-modules:

* :mod:`agora.mindmap.manager` — dataclasses + the async manager.
* :mod:`agora.mindmap.importer` — Freeplane ``.mm`` importer.
* :mod:`agora.mindmap.mcp_server` — stdio MCP server (``agora-mindmap``).
"""

from agora.mindmap.manager import MindMap, MindMapManager, MindMapNode

__all__ = ["MindMap", "MindMapManager", "MindMapNode"]
