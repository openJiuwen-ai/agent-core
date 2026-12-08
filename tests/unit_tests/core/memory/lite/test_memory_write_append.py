# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""``write_memory_with_context`` must honour the append flag it reports.

The tool schema promises overwrite-by-default (append=false) and the result
dict echoes ``appended: append``; the fs call must match, otherwise an
overwrite write is silently turned into an unterminated append that corrupts
the memory file.
"""

from __future__ import annotations

import os
import shutil
import tempfile

import pytest
import pytest_asyncio

from openjiuwen.core.memory.lite.memory_tool_context import MemoryToolContext
from openjiuwen.core.memory.lite.memory_tool_ops import write_memory_with_context
from openjiuwen.core.runner import Runner
from openjiuwen.core.sys_operation import LocalWorkConfig, OperationMode, SysOperationCard
from openjiuwen.harness.workspace.workspace import Workspace


@pytest_asyncio.fixture
async def local_ctx():
    tmp_dir = tempfile.mkdtemp()
    await Runner.start()
    card_id = "test_memory_write_append"
    Runner.resource_mgr.add_sys_operation(
        SysOperationCard(id=card_id, mode=OperationMode.LOCAL, work_config=LocalWorkConfig()),
    )
    sys_op = Runner.resource_mgr.get_sys_operation(card_id)
    memory_dir = os.path.join(tmp_dir, "memory")
    os.makedirs(memory_dir, exist_ok=True)
    workspace = Workspace(root_path=tmp_dir, directories=[{"name": "memory", "path": "memory"}])
    try:
        yield MemoryToolContext(workspace=workspace, sys_operation=sys_op, node_name="memory"), memory_dir
    finally:
        Runner.resource_mgr.remove_sys_operation(sys_operation_id=card_id)
        await Runner.stop()
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _read_memory_file(memory_dir: str, name: str) -> str:
    with open(os.path.join(memory_dir, name), encoding="utf-8") as f:
        return f.read()


@pytest.mark.asyncio
async def test_write_existing_file_overwrites_by_default(local_ctx):
    """append=False (the documented default) must replace the file body."""
    ctx, memory_dir = local_ctx
    first = await write_memory_with_context(ctx, "notes.md", "stale fact")
    assert first["success"] is True, first
    assert first["appended"] is False

    second = await write_memory_with_context(ctx, "notes.md", "corrected fact")
    assert second["success"] is True, second
    assert second["appended"] is False
    assert _read_memory_file(memory_dir, "notes.md") == "corrected fact"


@pytest.mark.asyncio
async def test_write_explicit_append_adds_newline_separated_content(local_ctx):
    """append=True must append on a fresh line, never glue onto the last line."""
    ctx, memory_dir = local_ctx
    first = await write_memory_with_context(ctx, "notes.md", "line1")
    second = await write_memory_with_context(ctx, "notes.md", "line2", append=True)
    assert second["success"] is True, second
    assert second["appended"] is True
    assert _read_memory_file(memory_dir, "notes.md") == "line1\nline2"
