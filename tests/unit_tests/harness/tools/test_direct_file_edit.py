"""Explicit opt-in exact edits preserve default pre-read and overwrite protection."""
from pathlib import Path

import pytest

from openjiuwen.harness.tools import EditFileTool, WriteFileTool
from openjiuwen.harness.tools.filesystem import _FILE_READ_REGISTRY
from tests.unit_tests.harness.tools.test_filesystem_tools import sys_op_fixture, temp_dir


class _LiteralEditWithoutRead(EditFileTool):
    """Model the explicit opt-in used by an unattended sandbox adapter."""

    def _can_edit_unread(self, path: str) -> bool:
        return True


@pytest.mark.asyncio
async def test_direct_edit_defaults_to_read_required(sys_op, temp_dir):
    path = Path(temp_dir) / "default-read-required.txt"
    path.write_text("first\nchange this\nlast\n", encoding="utf8")
    tool = EditFileTool(sys_op)
    result = await tool.invoke({"file_path": str(path), "old_string": "change this", "new_string": "updated"})
    assert not result.success
    assert "must be read" in result.error
    assert path.read_text(encoding="utf8") == "first\nchange this\nlast\n"


@pytest.mark.asyncio
async def test_direct_edit_exact_match_does_not_authorize_full_write(sys_op, temp_dir):
    path = Path(temp_dir) / "precise-unread.txt"
    path.write_text("first\nchange this\nlast\n", encoding="utf8")
    result = await _LiteralEditWithoutRead(sys_op).invoke(
        {"file_path": str(path), "old_string": "change this", "new_string": "updated"}
    )
    assert result.success, result.error
    assert path.read_text(encoding="utf8") == "first\nupdated\nlast\n"
    assert not _FILE_READ_REGISTRY[str(path)].covers_file()
    write = await WriteFileTool(sys_op).invoke({"file_path": str(path), "content": "whole replacement"})
    assert not write.success
    assert path.read_text(encoding="utf8") == "first\nupdated\nlast\n"


@pytest.mark.parametrize("old,replace_all,text", [
    ("one", False, "one one"),
    ("one", True, "one"),
    (" ", False, "one two"),
    ('"quoted"', False, "“quoted”"),
    ("&lt;tag&gt;", False, "<tag>"),
])
@pytest.mark.asyncio
async def test_direct_edit_refuses_ambiguous_or_normalized_match(sys_op, temp_dir, old, replace_all, text):
    path = Path(temp_dir) / "refuse.txt"
    path.write_text(text, encoding="utf8")
    result = await _LiteralEditWithoutRead(sys_op).invoke({
        "file_path": str(path), "old_string": old, "new_string": "replacement", "replace_all": replace_all,
    })
    assert not result.success
    assert path.read_text(encoding="utf8") == text


@pytest.mark.asyncio
async def test_direct_edit_detects_file_changed_after_read(sys_op, temp_dir, monkeypatch):
    path = Path(temp_dir) / "race.txt"
    path.write_text("change this\n", encoding="utf8")
    tool = _LiteralEditWithoutRead(sys_op)
    original = tool._read_existing_text

    async def read_and_change(file_path):
        content = await original(file_path)
        path.write_text("external content with a different size", encoding="utf8")
        return content

    monkeypatch.setattr(tool, "_read_existing_text", read_and_change)
    result = await tool.invoke({
        "file_path": str(path), "old_string": "change this", "new_string": "updated",
    })
    assert not result.success
    assert path.read_text(encoding="utf8") == "external content with a different size"

@pytest.mark.asyncio
async def test_direct_opt_in_does_not_bypass_stale_read(sys_op, temp_dir):
    from openjiuwen.harness.tools import ReadFileTool

    path = Path(temp_dir) / "previously-read.txt"
    path.write_text("old target\n", encoding="utf8")
    assert (await ReadFileTool(sys_op).invoke({"file_path": str(path)})).success
    path.write_text("external edit: new target\n", encoding="utf8")
    result = await _LiteralEditWithoutRead(sys_op).invoke({
        "file_path": str(path), "old_string": "new target", "new_string": "replacement",
    })
    assert not result.success
    assert "external edit: new target" in path.read_text(encoding="utf8")
