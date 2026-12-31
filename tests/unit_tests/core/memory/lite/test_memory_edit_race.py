# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Concurrent ``edit_memory`` and ``write_memory`` must not lose updates.

An edit is a read-replace-write of the whole file. When an append lands
between the edit's read and its write, the full-content write back erases the
appended line -- both sides report success and the memory is silently gone.
The per-file lock held across the whole edit (and write) serializes them, so
the final file always carries both changes.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
import threading

import pytest
import pytest_asyncio

from openjiuwen.core.memory.lite.memory_tool_context import MemoryToolContext
from openjiuwen.core.memory.lite.memory_tool_ops import (
    edit_memory_with_context,
    write_memory_with_context,
)
from openjiuwen.core.runner import Runner
from openjiuwen.core.sys_operation import LocalWorkConfig, OperationMode, SysOperationCard
from openjiuwen.harness.workspace.workspace import Workspace


@pytest_asyncio.fixture
async def local_ctx():
    tmp_dir = tempfile.mkdtemp()
    await Runner.start()
    card_id = "test_memory_edit_race"
    Runner.resource_mgr.add_sys_operation(
        SysOperationCard(id=card_id, mode=OperationMode.LOCAL, work_config=LocalWorkConfig()),
    )
    sys_op = Runner.resource_mgr.get_sys_operation(card_id)
    memory_dir = os.path.join(tmp_dir, "memory")
    os.makedirs(memory_dir, exist_ok=True)
    workspace = Workspace(root_path=tmp_dir, directories=[{"name": "memory", "path": "memory"}])
    ctx = MemoryToolContext(workspace=workspace, sys_operation=sys_op, node_name="memory")
    notes = os.path.join(memory_dir, "notes.md")
    with open(notes, "w", encoding="utf-8", newline="") as f:
        f.write("fact: original")
    try:
        yield ctx, notes
    finally:
        Runner.resource_mgr.remove_sys_operation(sys_operation_id=card_id)
        await Runner.stop()
        shutil.rmtree(tmp_dir, ignore_errors=True)


class _GatedFs:
    """Proxies the real fs, parking after the first read completes.

    The edit's read has produced its snapshot, but the write back has not
    happened yet: exactly the window in which an append used to be lost.
    """

    def __init__(self, real, gate: asyncio.Event):
        self._real = real
        self._gate = gate
        self._held = False
        self.parked = False

    def __getattr__(self, name):
        return getattr(self._real, name)

    async def read_file(self, *args, **kwargs):
        result = await self._real.read_file(*args, **kwargs)
        if not self._held:
            self._held = True
            self.parked = True
            await self._gate.wait()
        return result


class _GatedSysOp:
    """Proxies the sys operation with a gated fs (only ``fs()`` is swapped)."""

    def __init__(self, real, gated_fs):
        self._real = real
        self._gated_fs = gated_fs

    def __getattr__(self, name):
        return getattr(self._real, name)

    def fs(self):
        return self._gated_fs


@pytest.mark.asyncio
async def test_concurrent_edit_and_append_both_survive(local_ctx):
    ctx, notes = local_ctx
    gate = asyncio.Event()
    gated_fs = _GatedFs(ctx.sys_operation.fs(), gate)
    ctx.sys_operation = _GatedSysOp(ctx.sys_operation, gated_fs)

    edit_task = asyncio.create_task(
        edit_memory_with_context(ctx, "notes.md", "fact: original", "fact: corrected")
    )
    # Wait until the edit has read the file and parked right after its snapshot.
    for _ in range(500):
        if gated_fs.parked:
            break
        await asyncio.sleep(0.01)
    assert gated_fs.parked, "edit never reached its read snapshot"

    append_task = asyncio.create_task(
        write_memory_with_context(ctx, "notes.md", "appended note", append=True)
    )
    # Let the append run as far as it can: without the lock it completes here
    # and the edit's later write back erases it; with the lock it waits.
    for _ in range(500):
        if append_task.done():
            break
        await asyncio.sleep(0.01)

    gate.set()
    append_result = await append_task
    assert append_result["success"] is True, append_result
    edit_result = await edit_task
    assert edit_result["success"] is True, edit_result

    with open(notes, encoding="utf-8") as f:
        final = f.read()
    assert "fact: corrected" in final, final
    assert "appended note" in final, final


@pytest.mark.asyncio
async def test_edit_of_missing_file_reports_not_found(local_ctx):
    ctx, _notes = local_ctx

    result = await edit_memory_with_context(ctx, "missing.md", "old", "new")

    assert result["success"] is False
    assert "not found" in result["error"], result


@pytest.mark.asyncio
async def test_edit_and_append_share_a_lock_across_path_aliases():
    """Path aliases of one file must map to the same lock

    ``MEMORY.md`` and ``memory.md`` resolve differently (two branches of
    validate_memory_path) but are one file on a case-insensitive filesystem.
    """
    from openjiuwen.core.memory.lite.memory_tool_ops import _get_file_lock

    assert await _get_file_lock("memory/notes.md") is await _get_file_lock("memory/./notes.md")
    if os.path.normcase("A") == os.path.normcase("a"):
        assert await _get_file_lock("memory/MEMORY.md") is await _get_file_lock("memory/memory.md")


def test_file_lock_can_be_contended_again_in_another_event_loop():
    """A lock contended in one loop must not break the same path in a new loop.

    ``asyncio.Lock`` binds to the loop that first contended it; a single
    module-level lock then raises when the path is used from a second loop.
    """
    from openjiuwen.core.memory.lite.memory_tool_ops import _get_file_lock

    async def contend():
        lock = await _get_file_lock("memory/other.md")
        async with lock:
            await asyncio.sleep(0)

    async def contend_twice():
        await asyncio.gather(contend(), contend())

    asyncio.run(contend_twice())
    asyncio.run(contend_twice())


def test_file_lock_excludes_two_event_loops_in_separate_threads():
    """Two threads with their own loops must not edit the same path at once."""
    from openjiuwen.core.memory.lite.memory_tool_ops import _get_file_lock

    active = 0
    overlap = False
    guard = threading.Lock()
    barrier = threading.Barrier(2)

    async def hold():
        nonlocal active, overlap
        lock = await _get_file_lock("memory/cross-thread.md")
        async with lock:
            with guard:
                active += 1
                if active > 1:
                    overlap = True
            await asyncio.sleep(0.05)
            with guard:
                active -= 1

    def worker():
        barrier.wait()
        asyncio.run(hold())

    first = threading.Thread(target=worker)
    second = threading.Thread(target=worker)
    first.start()
    second.start()
    first.join()
    second.join()

    assert overlap is False
