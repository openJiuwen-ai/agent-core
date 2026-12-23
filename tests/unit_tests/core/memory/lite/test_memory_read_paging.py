# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""``read_memory_with_context`` paging must return the requested file lines.

The tool schema promises ``offset`` is the 1-based file line to start from and
``limit`` the number of lines to return, with ``totalLines`` describing the
whole file. The read must therefore slice the file once: reading a window and
then skipping ``offset - 1`` lines inside it returns empty or shifted content
for any offset greater than one.
"""

from __future__ import annotations

import os
import shutil
import tempfile

import pytest
import pytest_asyncio

from openjiuwen.core.memory.lite.memory_tool_context import MemoryToolContext
from openjiuwen.core.memory.lite.memory_tool_ops import read_memory_with_context
from openjiuwen.core.runner import Runner
from openjiuwen.core.sys_operation import LocalWorkConfig, OperationMode, SysOperationCard
from openjiuwen.harness.workspace.workspace import Workspace

TWENTY_LINES = "\n".join(f"line{i}" for i in range(1, 21))


@pytest_asyncio.fixture
async def local_ctx():
    tmp_dir = tempfile.mkdtemp()
    await Runner.start()
    card_id = "test_memory_read_paging"
    Runner.resource_mgr.add_sys_operation(
        SysOperationCard(id=card_id, mode=OperationMode.LOCAL, work_config=LocalWorkConfig()),
    )
    sys_op = Runner.resource_mgr.get_sys_operation(card_id)
    memory_dir = os.path.join(tmp_dir, "memory")
    os.makedirs(memory_dir, exist_ok=True)
    workspace = Workspace(root_path=tmp_dir, directories=[{"name": "memory", "path": "memory"}])
    with open(os.path.join(memory_dir, "notes.md"), "w", encoding="utf-8", newline="") as f:
        f.write(TWENTY_LINES)
    try:
        yield MemoryToolContext(workspace=workspace, sys_operation=sys_op, node_name="memory"), memory_dir
    finally:
        Runner.resource_mgr.remove_sys_operation(sys_operation_id=card_id)
        await Runner.stop()
        shutil.rmtree(tmp_dir, ignore_errors=True)


@pytest.mark.asyncio
async def test_read_with_offset_returns_the_requested_file_lines(local_ctx):
    """offset=10, limit=5 must return file lines 10..14, not an empty window."""
    ctx, _memory_dir = local_ctx

    result = await read_memory_with_context(ctx, "notes.md", offset=10, limit=5)

    assert result["success"] is True, result
    assert result["content"] == "line10\nline11\nline12\nline13\nline14"
    assert result["totalLines"] == 20
    assert result["start_line"] == 10
    assert result["end_line"] == 14
    assert result["truncated"] is True


@pytest.mark.asyncio
async def test_read_without_offset_starts_at_line_one(local_ctx):
    """offset=None means the head of the file, and limit still pages from there."""
    ctx, _memory_dir = local_ctx

    result = await read_memory_with_context(ctx, "notes.md", limit=3)

    assert result["success"] is True, result
    assert result["content"] == "line1\nline2\nline3"
    assert result["totalLines"] == 20
    assert result["start_line"] == 1
    assert result["end_line"] == 3
    assert result["truncated"] is True
