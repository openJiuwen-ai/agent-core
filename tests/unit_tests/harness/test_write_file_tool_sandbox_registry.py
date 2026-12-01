# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""WriteFileTool 沙箱模式（远端载体）下的 pre-read 守卫与 registry 行为。

背景：远端工作区（Windows 宿主 + Linux 沙箱）下，文件在载体侧，宿主
``os.path.exists`` / ``os.stat`` 对 POSIX 路径必然失真（被解析成
``<盘符>:\\...``）。修复前 WriteFileTool 是 fs 工具里唯一没有沙箱感知的：
- 写前 ``file_exists`` 恒 False → "先读后写"守卫被整体跳过（可不读直接覆盖）；
- 写后 ``os.stat`` 失败 → ``_FILE_READ_REGISTRY.pop`` 把 ReadFileTool 刚注册
  的读状态弹掉，"读 → 写 → 编辑"被强制多一轮重读。

修复后对齐 EditFileTool 的既有降级：存在性经沙箱 fs 探测、registry 守卫照常
生效、写后用写入内容直接注册（mtime/size 按 0）。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.sys_operation import OperationMode
from openjiuwen.harness.tools import filesystem as fs_mod
from openjiuwen.harness.tools.filesystem import EditFileTool, WriteFileTool


class _FakeSandboxFs:
    def __init__(self, files: dict[str, bytes] | None = None) -> None:
        self.files = dict(files or {})
        self.write_calls: list = []

    async def read_file(self, path, mode="bytes", **kwargs):
        if path in self.files:
            # 真实 provider 的 data 带 .content 属性（见 _read_existing_text）。
            return SimpleNamespace(
                code=StatusCode.SUCCESS.code,
                message="ok",
                data=SimpleNamespace(content=self.files[path]),
            )
        return SimpleNamespace(code=StatusCode.ERROR.code, message="not found", data=None)

    async def write_file(self, path, content, **kwargs):
        self.write_calls.append((path, content))
        self.files[path] = content.encode("utf-8")
        return SimpleNamespace(code=StatusCode.SUCCESS.code, message="ok")


def _sandbox_operation(fs: _FakeSandboxFs) -> SimpleNamespace:
    return SimpleNamespace(mode=OperationMode.SANDBOX, fs=lambda: fs)


@pytest.fixture(autouse=True)
def _clean_registry():
    fs_mod._FILE_READ_REGISTRY.clear()
    yield
    fs_mod._FILE_READ_REGISTRY.clear()


def _tool(fs: _FakeSandboxFs) -> WriteFileTool:
    return WriteFileTool(_sandbox_operation(fs), "cn", "test-agent")


@pytest.mark.asyncio
async def test_sandbox_write_rejects_unread_overwrite() -> None:
    """沙箱内已存在的文件，未经 read_file 读过时，整文件覆盖必须被拒
    （修复前 file_exists 恒 False，守卫被整体跳过）。"""
    fs = _FakeSandboxFs({"/workspace/a.txt": b"original"})
    tool = _tool(fs)

    out = await tool.invoke({"file_path": "/workspace/a.txt", "content": "new"})

    assert out.success is False
    assert "File has not been read yet" in out.error
    assert fs.write_calls == []


@pytest.mark.asyncio
async def test_sandbox_write_allows_fullly_read_overwrite() -> None:
    """已读（registry 全覆盖）时覆盖成功；写后 registry 保留读状态且内容
    更新为写入内容（修复前 stat 失败会把注册弹掉）。"""
    fs = _FakeSandboxFs({"/workspace/a.txt": b"original"})
    tool = _tool(fs)
    # 模拟 ReadFileTool 已完整读过：沙箱注册（mtime/size 为 0）。
    fs_mod._FILE_READ_REGISTRY["/workspace/a.txt"] = fs_mod._FileReadState(
        mtime_ns=0,
        size_bytes=0,
        is_partial=False,
        content="original",
        total_lines=1,
        read_ranges=[(1, 1)],
    )

    out = await tool.invoke({"file_path": "/workspace/a.txt", "content": "replaced"})

    assert out.success is True, getattr(out, "error", None)
    assert fs.write_calls == [("/workspace/a.txt", "replaced")]
    state = fs_mod._FILE_READ_REGISTRY.get("/workspace/a.txt")
    assert state is not None  # 不再被写后 stat 失败弹掉
    assert state.content == "replaced"
    assert state.mtime_ns == 0  # 与 ReadFileTool 的沙箱注册口径对齐


@pytest.mark.asyncio
async def test_sandbox_write_creates_new_file_without_read() -> None:
    """沙箱内不存在的新文件：无需预读，直接创建（create 路径不受守卫影响）。"""
    fs = _FakeSandboxFs()
    tool = _tool(fs)

    out = await tool.invoke({"file_path": "/workspace/new.txt", "content": "hello"})

    assert out.success is True, getattr(out, "error", None)
    assert fs.write_calls == [("/workspace/new.txt", "hello")]
    # create 后同样注册读状态，后续编辑不再要求重读。
    assert "/workspace/new.txt" in fs_mod._FILE_READ_REGISTRY


class _BlowingFs:
    """read_file 一律抛异常：模拟网关/传输级故障（区别于结果码表达的"不存在"）。"""

    def __init__(self) -> None:
        self.write_calls: list = []

    async def read_file(self, path, mode="bytes", **kwargs):
        raise RuntimeError("sandbox gateway unreachable")

    async def write_file(self, path, content, **kwargs):
        self.write_calls.append((path, content))
        return SimpleNamespace(code=StatusCode.SUCCESS.code, message="ok")


@pytest.mark.asyncio
async def test_sandbox_write_probe_failure_rejects_write() -> None:
    """存在性探测抛异常（网关/传输故障）时不得猜"文件不存在"：守卫不能被
    绕过、更不能直接整文件覆盖——响亮失败（评审 #205582151 回归）。

    修复前：except → file_exists=False → 跳过 pre-read 守卫 →
    write_file(create_if_not_exist=True) 整文件覆盖。"""
    fs = _BlowingFs()
    tool = _tool(fs)

    out = await tool.invoke({"file_path": "/workspace/a.txt", "content": "new"})

    assert out.success is False
    assert "probe" in out.error
    assert fs.write_calls == []  # 未发生任何写入


@pytest.mark.asyncio
async def test_sandbox_edit_creates_new_file_registers_read_state() -> None:
    """CR-002（评审 #205655567）回归：EditFileTool 沙箱创建新文件后必须
    注册读状态，对齐 WriteFileTool 的沙箱注册分支。

    修复前：创建成功 → os.stat 对载体侧路径必然失败 → 被
    except OSError: pass 静默吞掉 → 注册丢失 → 紧随的编辑仍被强制先
    read_file，与 WriteFileTool 的沙箱注册行为分叉。"""
    fs = _FakeSandboxFs()
    tool = EditFileTool(_sandbox_operation(fs), "cn", "test-agent")

    out = await tool.invoke(
        {"file_path": "/workspace/new_from_edit.txt", "old_string": "", "new_string": "hello\nworld"}
    )

    assert out.success is True, getattr(out, "error", None)
    state = fs_mod._FILE_READ_REGISTRY.get("/workspace/new_from_edit.txt")
    assert state is not None  # 修复前：注册被静默跳过
    assert state.content == "hello\nworld"
    assert state.mtime_ns == 0  # 与 WriteFileTool / ReadFileTool 的沙箱注册口径一致
    assert state.read_ranges == [(1, 2)]


@pytest.mark.asyncio
async def test_sandbox_edit_chain_requires_no_re_read() -> None:
    """edit 创建 → edit 替换 → 再 edit 替换：全程不要求先 read_file。

    同时锁住两处注册分支（创建注册 + 编辑写回注册）：任一处在沙箱下丢失
    注册（stat 失败被静默吞掉 / 弹掉），下一次 edit 都会被 pre-read 守卫
    拒绝——PR 核心交付『读 → 写 → 编辑不再强制多一轮重读』必须在 edit
    工作流里闭环。"""
    fs = _FakeSandboxFs()
    tool = EditFileTool(_sandbox_operation(fs), "cn", "test-agent")

    created = await tool.invoke({"file_path": "/workspace/chain.txt", "old_string": "", "new_string": "alpha"})
    assert created.success is True, getattr(created, "error", None)

    first_edit = await tool.invoke({"file_path": "/workspace/chain.txt", "old_string": "alpha", "new_string": "beta"})
    assert first_edit.success is True, getattr(first_edit, "error", None)
    assert "must be read before editing" not in (first_edit.error or "")

    second_edit = await tool.invoke({"file_path": "/workspace/chain.txt", "old_string": "beta", "new_string": "gamma"})
    assert second_edit.success is True, getattr(second_edit, "error", None)
    assert "must be read before editing" not in (second_edit.error or "")

    state = fs_mod._FILE_READ_REGISTRY.get("/workspace/chain.txt")
    assert state is not None and state.content == "gamma"
