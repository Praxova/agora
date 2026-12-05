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

"""Tests for the Freeplane .mm importer (Mind Map v0 brief, Unit 3).

Drives the real importer against a fixture .mm through a live-DB
MindMapManager, then asserts the rebuilt tree and the ImportReport
counts. Element-level extraction is also unit-tested with inline XML.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from agora.mindmap.importer import (
    extract_node_notes,
    extract_node_text,
    import_mm,
)
from agora.mindmap.manager import MindMapManager

_FIXTURE = Path(__file__).parent.parent / "fixtures" / "mindmap" / "sample.mm"


@pytest.fixture
def manager(db):
    return MindMapManager(db)


# ---------------------------------------------------------------------------
# Element extraction (no DB)
# ---------------------------------------------------------------------------


class TestExtraction:
    def test_text_attribute(self):
        elem = ET.fromstring('<node TEXT="Hello"/>')
        assert extract_node_text(elem) == "Hello"

    def test_richcontent_node_flattened(self):
        elem = ET.fromstring(
            '<node><richcontent TYPE="NODE"><html><body>'
            "<p>Rich <b>text</b> here</p></body></html></richcontent></node>"
        )
        assert extract_node_text(elem) == "Rich text here"

    def test_text_attribute_wins_over_richcontent(self):
        elem = ET.fromstring(
            '<node TEXT="Attr"><richcontent TYPE="NODE"><html><body>'
            "<p>Body</p></body></html></richcontent></node>"
        )
        assert extract_node_text(elem) == "Attr"

    def test_missing_text_is_empty(self):
        assert extract_node_text(ET.fromstring("<node/>")) == ""

    def test_notes_extracted(self):
        elem = ET.fromstring(
            '<node TEXT="x"><richcontent TYPE="NOTE"><html><body>'
            "<p>a note</p></body></html></richcontent></node>"
        )
        assert extract_node_notes(elem) == "a note"

    def test_no_notes_is_none(self):
        assert extract_node_notes(ET.fromstring('<node TEXT="x"/>')) is None


# ---------------------------------------------------------------------------
# Full import against the fixture
# ---------------------------------------------------------------------------


class TestImportMm:
    async def test_report_counts(self, manager):
        _map_id, report = await import_mm(_FIXTURE, manager)
        assert report.nodes_imported == 7
        assert report.notes_imported == 1
        assert report.dropped == {
            "folded": 1,       # the FOLDED="true" richcontent node
            "icons": 1,        # Deployment's <icon>
            "styles": 2,       # root <edge> + Testing <font>
            "clouds": 1,       # root's <cloud>
            "arrowlinks": 1,   # E2E tests' <arrowlink>
        }

    async def test_tree_structure_and_order(self, manager):
        map_id, _report = await import_mm(_FIXTURE, manager)
        tree = await manager.get_tree(map_id)
        assert tree["text"] == "Project Plan"
        top = [c["text"] for c in tree["children"]]
        assert top == ["Deployment", "Testing strategy"]
        deployment = tree["children"][0]
        assert [c["text"] for c in deployment["children"]] == [
            "CI pipeline", "Rollback plan",
        ]

    async def test_notes_survived(self, manager):
        map_id, _report = await import_mm(_FIXTURE, manager)
        tree = await manager.get_tree(map_id)
        ci = tree["children"][0]["children"][0]
        assert ci["text"] == "CI pipeline"
        assert ci["notes"] == "Run tests on every push"

    async def test_richcontent_node_title_flattened(self, manager):
        map_id, _report = await import_mm(_FIXTURE, manager)
        tree = await manager.get_tree(map_id)
        # The formatted node ("Testing <b>strategy</b>") flattened.
        assert tree["children"][1]["text"] == "Testing strategy"

    async def test_map_title_is_root_text(self, manager):
        map_id, _report = await import_mm(_FIXTURE, manager)
        m = await manager.get_map(map_id)
        assert m.title == "Project Plan"

    async def test_missing_map_element_raises(self, manager, tmp_path):
        bad = tmp_path / "bad.mm"
        bad.write_text("<notmap><foo/></notmap>")
        with pytest.raises(ValueError, match="no <map>"):
            await import_mm(bad, manager)

    async def test_map_without_root_node_raises(self, manager, tmp_path):
        empty = tmp_path / "empty.mm"
        empty.write_text('<map version="freeplane 1.9.13"></map>')
        with pytest.raises(ValueError, match="no root"):
            await import_mm(empty, manager)
