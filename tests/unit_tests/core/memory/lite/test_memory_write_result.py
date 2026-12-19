# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Result reporting of ``write_memory_with_context``: success, fileExisted and failures."""

from __future__ import annotations

import os
import shutil
import tempfile
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest
import pytest_asyncio

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.memory.lite.memory_tool_context import MemoryToolContext
from openjiuwen.core.memory.lite.memory_tool_ops import write_memory_with_context
from openjiuwen.core.runner import Runner
from openjiuwen.core.sys_operation import LocalWorkConfig, OperationMode, SysOperationCard
from openjiuwen.harness.workspace.workspace import Workspace

_FS_ERROR_CODE = StatusCode.SYS_OPERATION_FS_EXECUTION_ERROR.code
_SUCCESS_CODE = StatusCode.SUCCESS.code


@pytest_asyncio.fixture
async def local_ctx():
    tmp_dir = tempfile.mkdtemp()
    await Runner.start()
    card_id = "test_memory_write_result"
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


class _FakeFs:
    """FS stub returning canned read/write results and recording read kwargs."""

    def __init__(
        self,
        *,
        read_result: Any = None,
        read_error: Optional[Exception] = None,
        write_result: Any = None,
    ) -> None:
        self.read_result = read_result
        self.read_error = read_error
        self.write_result = write_result
        self.read_calls: List[Dict[str, Any]] = []

    async def read_file(self, path: str, **kwargs: Any) -> Any:
        self.read_calls.append({"path": path, **kwargs})
        if self.read_error is not None:
            raise self.read_error
        return self.read_result

    async def write_file(self, path: str, **kwargs: Any) -> Any:
        return self.write_result


def _fake_ctx(fs: _FakeFs) -> MemoryToolContext:
    return MemoryToolContext(
        workspace=SimpleNamespace(get_node_path=lambda _: "/workspace"),
        sys_operation=SimpleNamespace(fs=lambda: fs),
    )


def _result(code: int, message: str = "", data: Any = None) -> SimpleNamespace:
    return SimpleNamespace(code=code, message=message, data=data)


def _write_ok() -> SimpleNamespace:
    return _result(_SUCCESS_CODE, "success", SimpleNamespace(size=5))


@pytest.mark.asyncio
async def test_write_new_file_reports_not_existed(local_ctx):
    ctx, memory_dir = local_ctx
    result = await write_memory_with_context(ctx, "fresh.md", "hello")
    assert result["success"] is True, result
    assert result["fileExisted"] is False
    with open(os.path.join(memory_dir, "fresh.md"), encoding="utf-8") as f:
        assert f.read() == "hello"


@pytest.mark.asyncio
async def test_write_existing_file_reports_existed(local_ctx):
    ctx, memory_dir = local_ctx
    first = await write_memory_with_context(ctx, "notes.md", "line1\nline2")
    assert first["fileExisted"] is False
    second = await write_memory_with_context(ctx, "notes.md", "line3", append=True)
    assert second["success"] is True, second
    assert second["fileExisted"] is True
    with open(os.path.join(memory_dir, "notes.md"), encoding="utf-8") as f:
        assert f.read() == "line1\nline2\nline3"


@pytest.mark.asyncio
async def test_write_existing_empty_file_reports_existed(local_ctx):
    ctx, memory_dir = local_ctx
    open(os.path.join(memory_dir, "empty.md"), "w", encoding="utf-8").close()
    result = await write_memory_with_context(ctx, "empty.md", "body")
    assert result["success"] is True, result
    assert result["fileExisted"] is True


@pytest.mark.asyncio
async def test_write_failure_returns_error_instead_of_success():
    fs = _FakeFs(
        read_result=_result(_FS_ERROR_CODE, "read_file failed: File not found: /workspace/x.md"),
        write_result=_result(_FS_ERROR_CODE, "write_file failed: Permission denied"),
    )
    result = await write_memory_with_context(_fake_ctx(fs), "x.md", "body")
    assert result["success"] is False
    assert result["path"] == "/workspace/x.md"
    assert result["error"] == "write_file failed: Permission denied"
    assert "fileExisted" not in result


@pytest.mark.asyncio
async def test_probe_reads_only_first_line():
    fs = _FakeFs(read_result=_result(_SUCCESS_CODE, "success"), write_result=_write_ok())
    result = await write_memory_with_context(_fake_ctx(fs), "x.md", "body", append=True)
    assert result["fileExisted"] is True
    assert fs.read_calls == [{"path": "/workspace/x.md", "head": 1}]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message",
    [
        "read_file failed: File not found: /workspace/x.md",
        "read_file failed: [Errno 2] No such file or directory: '/workspace/x.md'",
    ],
)
async def test_probe_missing_file_message_reports_not_existed(message):
    fs = _FakeFs(read_result=_result(_FS_ERROR_CODE, message), write_result=_write_ok())
    result = await write_memory_with_context(_fake_ctx(fs), "x.md", "body")
    assert result["success"] is True, result
    assert result["fileExisted"] is False


@pytest.mark.asyncio
async def test_probe_file_not_found_exception_reports_not_existed():
    fs = _FakeFs(read_error=FileNotFoundError("/workspace/x.md"), write_result=_write_ok())
    result = await write_memory_with_context(_fake_ctx(fs), "x.md", "body")
    assert result["success"] is True, result
    assert result["fileExisted"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message",
    [
        "read_file failed: Timeout acquiring read lock for /workspace/x.md",
        "read_file failed: sandbox denied access to /workspace/x.md",
    ],
)
async def test_probe_other_read_error_does_not_claim_new_file(message):
    fs = _FakeFs(read_result=_result(_FS_ERROR_CODE, message), write_result=_write_ok())
    result = await write_memory_with_context(_fake_ctx(fs), "x.md", "body")
    assert result["success"] is True, result
    assert result["fileExisted"] is None


@pytest.mark.asyncio
async def test_probe_exception_does_not_claim_new_file():
    fs = _FakeFs(read_error=TimeoutError("lock timeout"), write_result=_write_ok())
    result = await write_memory_with_context(_fake_ctx(fs), "x.md", "body")
    assert result["success"] is True, result
    assert result["fileExisted"] is None


@pytest.mark.asyncio
async def test_probe_undecodable_existing_file_does_not_claim_new_file(local_ctx):
    ctx, memory_dir = local_ctx
    with open(os.path.join(memory_dir, "binary.md"), "wb") as f:
        f.write(b"\xff\xfe\xfa not utf-8\n")
    result = await write_memory_with_context(ctx, "binary.md", "tail", append=True)
    assert result["success"] is True, result
    assert result["fileExisted"] is None
