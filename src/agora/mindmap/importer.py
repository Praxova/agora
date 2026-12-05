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

"""Freeplane ``.mm`` importer.

Freeplane stores a mind map as nested ``<node>`` elements under a
``<map>`` root. This importer walks that tree with stdlib
``xml.etree`` and rebuilds it through :class:`MindMapManager`, so the
imported map is identical in shape to a natively-created one.

What survives:
  * node text — the ``TEXT`` attribute, or a ``<richcontent TYPE="NODE">``
    HTML body flattened to plain text when the node carries formatting;
  * node notes — ``<richcontent TYPE="NOTE">`` flattened the same way;
  * sibling order.

What is dropped (counted, not silently discarded — surfaced in the
:class:`ImportReport`): folded state, icons, node styles (font/edge),
clouds, and ``<arrowlink>`` cross-links. v0 is a clean tree; the
cosmetic + graph features are out of scope.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from agora.mindmap.manager import MindMapManager

_WS_RE = re.compile(r"\s+")

# node child tags that we drop but count, keyed by the report bucket.
_DROP_TAGS: dict[str, str] = {
    "arrowlink": "arrowlinks",
    "icon": "icons",
    "cloud": "clouds",
    "font": "styles",
    "edge": "styles",
}


@dataclass
class ImportReport:
    """Summary of an import — what came in, what was dropped."""

    nodes_imported: int = 0
    notes_imported: int = 0
    dropped: dict[str, int] = field(
        default_factory=lambda: {
            "folded": 0,
            "icons": 0,
            "styles": 0,
            "clouds": 0,
            "arrowlinks": 0,
        }
    )


# ---------------------------------------------------------------------------
# Text extraction
# ---------------------------------------------------------------------------


def _flatten(elem: ET.Element) -> str:
    """Flatten an element's descendant text to a single normalized line."""
    text = "".join(elem.itertext())
    return _WS_RE.sub(" ", text).strip()


def _richcontent(node_elem: ET.Element, kind: str) -> ET.Element | None:
    """Return the direct ``<richcontent TYPE=kind>`` child, if any."""
    for child in node_elem:
        if child.tag == "richcontent" and child.get("TYPE") == kind:
            return child
    return None


def extract_node_text(node_elem: ET.Element) -> str:
    """Node display text: the ``TEXT`` attribute, else a
    ``<richcontent TYPE="NODE">`` body flattened to plain text."""
    text_attr = node_elem.get("TEXT")
    if text_attr is not None:
        return text_attr.strip()
    rc = _richcontent(node_elem, "NODE")
    if rc is not None:
        return _flatten(rc)
    return ""


def extract_node_notes(node_elem: ET.Element) -> str | None:
    """Node notes from ``<richcontent TYPE="NOTE">``, or None."""
    rc = _richcontent(node_elem, "NOTE")
    if rc is None:
        return None
    flat = _flatten(rc)
    return flat or None


def _child_node_elements(elem: ET.Element) -> list[ET.Element]:
    return [c for c in elem if c.tag == "node"]


def _count_dropped(node_elem: ET.Element, report: ImportReport) -> None:
    """Tally this node's own dropped features (direct children +
    the folded attribute). Descendant nodes are counted when they are
    themselves visited."""
    if node_elem.get("FOLDED") == "true":
        report.dropped["folded"] += 1
    for child in node_elem:
        bucket = _DROP_TAGS.get(child.tag)
        if bucket is not None:
            report.dropped[bucket] += 1


# ---------------------------------------------------------------------------
# Import
# ---------------------------------------------------------------------------


async def import_mm(
    path: str | Path,
    manager: MindMapManager,
) -> tuple[str, ImportReport]:
    """Import a Freeplane ``.mm`` file into a new map.

    Returns ``(map_id, report)``. The map title is the root node's text.
    Raises ``ValueError`` when the file has no ``<map>`` / root ``<node>``.
    """
    tree = ET.parse(str(path))
    map_elem = tree.getroot()
    if map_elem.tag != "map":
        # Some tools wrap differently; find the first <map>.
        found = map_elem.find(".//map")
        if found is None:
            raise ValueError("Not a Freeplane map: no <map> element.")
        map_elem = found

    root_elem = next(iter(_child_node_elements(map_elem)), None)
    if root_elem is None:
        raise ValueError("Freeplane map has no root <node>.")

    report = ImportReport()

    title = extract_node_text(root_elem) or "Untitled"
    mp = await manager.create_map(title)
    our_root = await manager.get_root(mp.map_id)
    assert our_root is not None  # create_map always makes a root
    report.nodes_imported += 1

    root_notes = extract_node_notes(root_elem)
    if root_notes:
        await manager.update_node(our_root.node_id, notes=root_notes)
        report.notes_imported += 1
    _count_dropped(root_elem, report)

    await _import_children(
        root_elem, our_root.node_id, mp.map_id, manager, report,
    )
    return mp.map_id, report


async def _import_children(
    parent_elem: ET.Element,
    parent_node_id: str,
    map_id: str,
    manager: MindMapManager,
    report: ImportReport,
) -> None:
    """Recursively import ``parent_elem``'s child nodes in document order."""
    for child_elem in _child_node_elements(parent_elem):
        text = extract_node_text(child_elem)
        node = await manager.add_node(map_id, parent_node_id, text)
        report.nodes_imported += 1
        notes = extract_node_notes(child_elem)
        if notes:
            await manager.update_node(node.node_id, notes=notes)
            report.notes_imported += 1
        _count_dropped(child_elem, report)
        await _import_children(
            child_elem, node.node_id, map_id, manager, report,
        )
