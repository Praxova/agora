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

"""Tests for WorkspaceManager — per-agent files and instructions."""

from __future__ import annotations

import pytest

from agora.core.workspace import WorkspaceManager, SHARED_AGENT_ID


# db fixture inherited from conftest.py


@pytest.fixture
async def workspace(db, tmp_path):
    return WorkspaceManager(db, base_dir=tmp_path / "workspaces")


# -----------------------------------------------------------------
# Custom instructions
# -----------------------------------------------------------------

class TestInstructions:
    async def test_empty_by_default(self, workspace):
        result = await workspace.get_instructions("agent-a")
        assert result == ""

    async def test_set_and_get(self, workspace):
        await workspace.set_instructions("agent-a", "Be concise.")
        result = await workspace.get_instructions("agent-a")
        assert result == "Be concise."

    async def test_update_existing(self, workspace):
        await workspace.set_instructions("agent-a", "First version")
        await workspace.set_instructions("agent-a", "Updated version")
        result = await workspace.get_instructions("agent-a")
        assert result == "Updated version"

    async def test_per_agent_isolation(self, workspace):
        await workspace.set_instructions("agent-a", "Instructions A")
        await workspace.set_instructions("agent-b", "Instructions B")
        assert await workspace.get_instructions("agent-a") == "Instructions A"
        assert await workspace.get_instructions("agent-b") == "Instructions B"


# -----------------------------------------------------------------
# Workspace directories
# -----------------------------------------------------------------

class TestDirectories:
    def test_ensure_dirs_creates_structure(self, workspace):
        workspace.ensure_workspace_dirs(["agent-a", "agent-b"])
        for agent_id in ["agent-a", "agent-b", SHARED_AGENT_ID]:
            d = workspace.base_dir / agent_id / "files"
            assert d.exists()

    def test_get_workspace_dir_creates_on_demand(self, workspace):
        d = workspace.get_workspace_dir("new-agent")
        assert d.exists()
        assert d.name == "files"


# -----------------------------------------------------------------
# File management
# -----------------------------------------------------------------

class TestFileManagement:
    async def test_add_file(self, workspace, tmp_path):
        source = tmp_path / "readme.md"
        source.write_text("# Hello")

        wf = await workspace.add_file("agent-a", source, description="Readme")
        assert wf.filename == "readme.md"
        assert wf.agent_id == "agent-a"
        assert wf.description == "Readme"
        assert wf.inject_context is True
        assert wf.file_size == 7
        assert wf.path.exists()

    async def test_add_file_name_collision(self, workspace, tmp_path):
        source = tmp_path / "readme.md"
        source.write_text("# First")
        await workspace.add_file("agent-a", source)

        source.write_text("# Second")
        wf2 = await workspace.add_file("agent-a", source)
        assert wf2.filename == "readme_1.md"

    async def test_add_large_file_disables_inject(self, workspace, tmp_path):
        source = tmp_path / "big.txt"
        source.write_text("x" * 11_000)  # Over 10KB threshold

        wf = await workspace.add_file("agent-a", source, inject=True)
        assert wf.inject_context is False

    async def test_create_file(self, workspace):
        wf = await workspace.create_file(
            "agent-a", "notes.txt", "Some notes", description="My notes"
        )
        assert wf.filename == "notes.txt"
        assert wf.path.exists()
        assert wf.path.read_text() == "Some notes"

    async def test_create_file_duplicate_raises(self, workspace):
        await workspace.create_file("agent-a", "notes.txt", "First")
        with pytest.raises(FileExistsError):
            await workspace.create_file("agent-a", "notes.txt", "Second")

    async def test_remove_file(self, workspace, tmp_path):
        source = tmp_path / "temp.txt"
        source.write_text("temp")
        wf = await workspace.add_file("agent-a", source)
        assert wf.path.exists()

        await workspace.remove_file(wf.file_id)
        assert not wf.path.exists()
        assert await workspace.get_file(wf.file_id) is None

    async def test_list_files(self, workspace):
        await workspace.create_file("agent-a", "a.txt", "aaa")
        await workspace.create_file("agent-a", "b.txt", "bbb")
        await workspace.create_file("agent-b", "c.txt", "ccc")

        files_a = await workspace.list_files("agent-a")
        assert len(files_a) == 2
        assert {f.filename for f in files_a} == {"a.txt", "b.txt"}

        files_b = await workspace.list_files("agent-b")
        assert len(files_b) == 1

    async def test_toggle_inject(self, workspace):
        wf = await workspace.create_file("agent-a", "test.txt", "data")
        assert wf.inject_context is True

        await workspace.toggle_inject(wf.file_id, False)
        updated = await workspace.get_file(wf.file_id)
        assert updated.inject_context is False

    async def test_update_description(self, workspace):
        wf = await workspace.create_file("agent-a", "test.txt", "data")
        await workspace.update_file_description(wf.file_id, "Updated desc")
        updated = await workspace.get_file(wf.file_id)
        assert updated.description == "Updated desc"


# -----------------------------------------------------------------
# Injectable files
# -----------------------------------------------------------------

class TestInjectableFiles:
    async def test_get_injectable_files(self, workspace):
        wf1 = await workspace.create_file("agent-a", "inject.txt", "data1")
        wf2 = await workspace.create_file("agent-a", "no_inject.txt", "data2")
        await workspace.toggle_inject(wf2.file_id, False)

        injectable = await workspace.get_injectable_files("agent-a")
        assert len(injectable) == 1
        assert injectable[0].filename == "inject.txt"


# -----------------------------------------------------------------
# Context prompt assembly
# -----------------------------------------------------------------

class TestContextPrompt:
    async def test_empty_workspace_returns_empty(self, workspace):
        result = await workspace.build_context_prompt("agent-a")
        assert result == ""

    async def test_instructions_only(self, workspace):
        await workspace.set_instructions("agent-a", "Be helpful.")
        result = await workspace.build_context_prompt("agent-a")
        assert "Custom Instructions" in result
        assert "Be helpful." in result

    async def test_files_only(self, workspace):
        await workspace.create_file("agent-a", "ref.txt", "Reference data")
        result = await workspace.build_context_prompt("agent-a")
        assert "Context Files" in result
        assert "ref.txt" in result
        assert "Reference data" in result

    async def test_instructions_and_files(self, workspace):
        await workspace.set_instructions("agent-a", "Be concise.")
        await workspace.create_file("agent-a", "spec.md", "# Spec")
        result = await workspace.build_context_prompt("agent-a")
        assert "Custom Instructions" in result
        assert "Be concise." in result
        assert "Context Files" in result
        assert "spec.md" in result

    async def test_non_injectable_files_excluded(self, workspace):
        wf = await workspace.create_file("agent-a", "big.txt", "data")
        await workspace.toggle_inject(wf.file_id, False)
        result = await workspace.build_context_prompt("agent-a")
        assert "big.txt" not in result

    async def test_file_description_in_header(self, workspace):
        await workspace.create_file(
            "agent-a", "api.md", "# API", description="API reference"
        )
        result = await workspace.build_context_prompt("agent-a")
        assert "api.md — API reference" in result
