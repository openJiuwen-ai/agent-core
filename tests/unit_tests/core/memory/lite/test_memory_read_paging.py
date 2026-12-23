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


class _StreamOnlyFs:
    """Fails when a paged read loads the whole file instead of streaming it."""

    def __init__(self, real):
        self._real = real

    def __getattr__(self, name):
        return getattr(self._real, name)

    async def read_file(self, *args, **kwargs):
        raise AssertionError("paged read must not call read_file")

    def read_file_stream(self, *args, **kwargs):
        return self._real.read_file_stream(*args, **kwargs)


class _StreamOnlySysOp:
    def __init__(self, real, fs):
        self._real = real
        self._fs = fs

    def __getattr__(self, name):
        return getattr(self._real, name)

    def fs(self):
        return self._fs


@pytest.mark.asyncio
async def test_read_pages_a_large_file_through_the_stream(local_ctx):
    """A small page from a big file streams the lines and keeps only the window."""
    ctx, memory_dir = local_ctx
    total = 20000
    big_path = os.path.join(memory_dir, "big.md")
    with open(big_path, "w", encoding="utf-8", newline="") as f:
        f.write("\n".join(f"row{i}" for i in range(1, total + 1)))
    ctx.sys_operation = _StreamOnlySysOp(
        ctx.sys_operation, _StreamOnlyFs(ctx.sys_operation.fs())
    )

    result = await read_memory_with_context(ctx, "big.md", offset=15000, limit=3)

    assert result["success"] is True, result
    assert result["content"] == "row15000\nrow15001\nrow15002"
    assert result["totalLines"] == total
    assert result["start_line"] == 15000
    assert result["end_line"] == 15002
    assert result["truncated"] is True


@pytest.mark.asyncio
async def test_read_counts_a_trailing_newline_as_its_own_line(local_ctx):
    """A file ending in a newline keeps the same line count as ``split("\\n")``."""
    ctx, memory_dir = local_ctx
    with open(os.path.join(memory_dir, "trailing.md"), "w", encoding="utf-8", newline="") as f:
        f.write("alpha\nbeta\n")

    paged = await read_memory_with_context(ctx, "trailing.md", offset=1, limit=2)
    assert paged["success"] is True, paged
    assert paged["content"] == "alpha\nbeta"
    assert paged["totalLines"] == 3
    assert paged["truncated"] is True

    full = await read_memory_with_context(ctx, "trailing.md")
    assert full["success"] is True, full
    assert full["content"] == "alpha\nbeta\n"
    assert full["totalLines"] == 3
    assert full["truncated"] is False
