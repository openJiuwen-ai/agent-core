# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""filesystem 工具在远端工作区（Windows 宿主 + POSIX cwd）下的路径解析回归。

背景（#6746 远端工作区配套，双证据链）：c6d5ccbbe 给 ``_resolve_tool_file_path``
的**入参**加了 POSIX 保护（``/workspace/test.txt`` 原样透传），但漏了
**cwd 基路径**——Windows 宿主上 ``pathlib.Path("/workspace").resolve()`` 会补
当前盘符，相对路径被拼成 ``C:\\workspace\\test.txt`` 转发给 Linux 载体。现网
活证据：``write_file("hwj.txt")`` 实际发出
``POST .../upload?sandbox_path=C%3A%5Cworkspace%5Chwj.txt``。

修复后：
- 远端 cwd（remote 标记或 Windows 宿主 + POSIX cwd 启发式，同 ``cwd._resolve``
  / BashTool 口径）下相对路径改用 ``posixpath`` 拼接，保证字节级沙箱路径；
- 第二道防线：远端模式下盘符路径（含盘符相对形式 ``C:foo`` / 裸 ``C:``）与
  UNC 路径（宿主机路径）响亮报错指路沙箱内路径，不再原样透传给载体；
- Glob/Grep 的默认搜索根同款保护（远端 cwd 不再被 ``Path.resolve()`` 补盘符）；
- list_files 同款接入（评审 CR-003）：缺省 "." / 相对路径经
  ``_resolve_tool_file_path`` 解析，远端落点跟随 agent 侧 cwd，宿主机路径
  拒绝收敛为失败 ToolOutput；本地语义与 local fs op 的基准等价不变。
"""

from __future__ import annotations

import os
import pathlib
from types import SimpleNamespace

import pytest

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.sys_operation import OperationMode
from openjiuwen.core.sys_operation.cwd import init_cwd
from openjiuwen.harness.tools import filesystem as fs_mod
from openjiuwen.harness.tools.filesystem import GlobTool, GrepTool, ListDirTool, WriteFileTool


@pytest.fixture(autouse=True)
def _reset_cwd_state(tmp_path):
    """每个用例用全新 CwdState，避免跨用例 / 跨文件串扰。"""
    init_cwd(str(tmp_path / "neutral"), workspace=str(tmp_path))
    yield
    init_cwd(str(tmp_path / "teardown"), workspace=str(tmp_path))


def _sandbox_operation(fs) -> SimpleNamespace:
    return SimpleNamespace(mode=OperationMode.SANDBOX, fs=lambda: fs)


class _FakeSandboxFs:
    """沙箱载体侧 fs 的最小假件：write_file 记录字节级 sandbox_path，
    list_files / list_directories 记录收到的路径。"""

    def __init__(self) -> None:
        self.write_calls: list = []
        self.list_paths: list = []

    async def read_file(self, path, mode="bytes", **kwargs):
        # 结果码语义：文件不存在（pre-read 探测据此走 create 分支）。
        return SimpleNamespace(code=StatusCode.ERROR.code, message="not found", data=None)

    async def write_file(self, path, content, **kwargs):
        self.write_calls.append((path, content))
        return SimpleNamespace(code=StatusCode.SUCCESS.code, message="ok")

    async def list_files(self, path, **kwargs):
        self.list_paths.append(path)
        return SimpleNamespace(
            code=StatusCode.SUCCESS.code,
            message="ok",
            data=SimpleNamespace(list_items=[]),
        )

    async def list_directories(self, path, **kwargs):
        self.list_paths.append(path)
        return SimpleNamespace(
            code=StatusCode.SUCCESS.code,
            message="ok",
            data=SimpleNamespace(list_items=[]),
        )


# ---------------------------------------------------------------------------
# 字节级主断言：相对路径 → 沙箱内 POSIX 路径，不得出现盘符
# ---------------------------------------------------------------------------


def test_relative_path_in_remote_cwd_stays_posix(monkeypatch) -> None:
    """Windows 宿主 + cwd=/workspace（无 remote 标记——现网装配现状，修复只
    靠 nt+POSIX 启发式）+ 相对路径 → 必须 ``/workspace/hwj.txt``。

    修复前：``Path("/workspace").resolve()`` 补盘符 → ``C:\\workspace\\hwj.txt``。
    monkeypatch ``os.name`` 使 Windows 分支在任何测试宿主上都被真实执行。"""
    monkeypatch.setattr(fs_mod.os, "name", "nt", raising=False)
    init_cwd("/workspace", project_root="/workspace", workspace="/workspace", remote=False)

    assert fs_mod._resolve_tool_file_path(None, "hwj.txt") == "/workspace/hwj.txt"


def test_remote_flag_relative_join_posix() -> None:
    """remote 标记（宿主显式打标）路径：posixpath 拼接 + normpath 折叠 ../，跨宿主确定。"""
    init_cwd("/workspace/team-a", remote=True)

    assert fs_mod._resolve_tool_file_path(None, "hwj.txt") == "/workspace/team-a/hwj.txt"
    assert fs_mod._resolve_tool_file_path(None, "../shared/./x.txt") == "/workspace/shared/x.txt"


def test_remote_cwd_backslash_separator_normalized(monkeypatch) -> None:
    """远端分支反斜杠归一化（评审 #205881333 回归）：Windows 宿主上模型常给出
    ``sub\\hwj.txt``——posixpath 不把 ``\\`` 当分隔符，不归一化会在载体侧得到
    名为 ``sub\\hwj.txt`` 的单层文件（写成功但静默错位）；本地 ``pathlib``
    分支在 Windows 上本就把 ``\\`` 归一化，两分支必须一致。"""
    monkeypatch.setattr(fs_mod.os, "name", "nt", raising=False)
    init_cwd("/workspace/team-a", remote=False)

    assert fs_mod._resolve_tool_file_path(None, "sub\\hwj.txt") == "/workspace/team-a/sub/hwj.txt"
    assert fs_mod._resolve_tool_file_path(None, "..\\shared\\hwj.txt") == "/workspace/shared/hwj.txt"


def test_posix_absolute_input_returned_unchanged(monkeypatch) -> None:
    """① 处既有保护回归：POSIX 绝对路径原样透传，不进任何拼接分支。"""
    monkeypatch.setattr(fs_mod.os, "name", "nt", raising=False)
    init_cwd("/workspace")

    assert fs_mod._resolve_tool_file_path(None, "/workspace/abs.txt") == "/workspace/abs.txt"


# ---------------------------------------------------------------------------
# 第二道防线：远端模式下盘符路径响亮报错
# ---------------------------------------------------------------------------


def test_drive_path_rejected_in_remote_cwd(monkeypatch) -> None:
    """远端 cwd 下盘符路径是宿主机路径：ValueError 指路沙箱内路径，不透传。"""
    monkeypatch.setattr(fs_mod.os, "name", "nt", raising=False)
    init_cwd("/workspace", remote=False)

    with pytest.raises(ValueError) as exc_info:
        fs_mod._resolve_tool_file_path(None, "C:\\Users\\huawei\\secret.txt")

    message = str(exc_info.value)
    assert "C:\\Users\\huawei\\secret.txt" in message
    assert "请使用沙箱内路径" in message


def test_drive_path_with_forward_slash_rejected_in_remote_cwd(monkeypatch) -> None:
    """正斜杠盘符（``D:/x``）同属宿主机路径；远端标记口径下一并拒绝。"""
    monkeypatch.setattr(fs_mod.os, "name", "nt", raising=False)
    init_cwd("/workspace", remote=True)

    with pytest.raises(ValueError):
        fs_mod._resolve_tool_file_path(None, "D:/host/file.txt")


def test_unc_path_rejected_in_remote_cwd(monkeypatch) -> None:
    """远端 cwd 下 UNC（``\\\\server\\share``）同属宿主机路径：ValueError 指路
    沙箱内路径，不透传（评审 #205928846 回归：原实现漏拦 UNC，``\\`` 转发到
    Linux 载体被当普通文件名字符，文件静默落在错误位置）。"""
    monkeypatch.setattr(fs_mod.os, "name", "nt", raising=False)
    init_cwd("/workspace", remote=False)

    with pytest.raises(ValueError) as exc_info:
        fs_mod._resolve_tool_file_path(None, "\\\\server\\share\\secret.txt")

    message = str(exc_info.value)
    assert "\\\\server\\share\\secret.txt" in message
    assert "请使用沙箱内路径" in message


def test_unc_forward_slash_form_rejected_in_remote_cwd() -> None:
    """``//server/share`` 形式 UNC 同属宿主机路径；remote 标记口径下一并拒绝。"""
    init_cwd("/workspace", remote=True)

    with pytest.raises(ValueError):
        fs_mod._resolve_tool_file_path(None, "//server/share/file.txt")


def test_drive_relative_form_rejected_in_remote_cwd(monkeypatch) -> None:
    """盘符相对形式（``C:foo``，不带分隔符）曾绕过盘符/UNC 判定，远端被静默
    拼成 ``/workspace/C:foo``（评审 #206041151 回归）；必须与盘符路径一并
    拒绝。本地 ``pathlib`` 分支在 Windows 上同样把 ``C:foo`` 解析为盘符
    相对路径，两分支口径一致。"""
    monkeypatch.setattr(fs_mod.os, "name", "nt", raising=False)
    init_cwd("/workspace", remote=False)

    with pytest.raises(ValueError) as exc_info:
        fs_mod._resolve_tool_file_path(None, "C:sub\\file.txt")

    message = str(exc_info.value)
    assert "C:sub\\file.txt" in message
    assert "请使用沙箱内路径" in message


def test_bare_drive_letter_rejected_in_remote_cwd() -> None:
    """裸盘符（``C:``）同属宿主机路径引用；remote 标记口径下拒绝并指路。"""
    init_cwd("/workspace", remote=True)

    with pytest.raises(ValueError):
        fs_mod._resolve_tool_file_path(None, "C:")


def test_local_unc_path_still_accepted(tmp_path) -> None:
    """不过度拦截：本地（非远端）语境下 UNC 原样返回——既有行为，前缀判定是
    纯字符串检查，与宿主平台无关。"""
    init_cwd(str(tmp_path), remote=False)

    assert fs_mod._resolve_tool_file_path(None, "\\\\server\\share\\ok.txt") == "\\\\server\\share\\ok.txt"


@pytest.mark.skipif(os.name != "nt", reason="expanduser 展开语义随宿主绑定：只有 Windows 宿主上 ~ 才展开成盘符路径")
def test_home_expansion_rejected_in_remote_cwd(monkeypatch) -> None:
    """``~/x`` 在远端模式下展开成宿主 home（盘符路径）→ 同样拒绝并指路。"""
    monkeypatch.setattr(fs_mod.os, "name", "nt", raising=False)
    init_cwd("/workspace", remote=True)

    with pytest.raises(ValueError) as exc_info:
        fs_mod._resolve_tool_file_path(None, "~/notes.txt")

    assert "请使用沙箱内路径" in str(exc_info.value)


@pytest.mark.skipif(os.name != "nt", reason="本地盘符路径的宿主语义只在 Windows 上成立")
def test_local_windows_drive_path_still_accepted(tmp_path) -> None:
    """不过度拦截：本地（非远端）Windows 语境下盘符路径是合法路径，原样返回。"""
    init_cwd(str(tmp_path), remote=False)

    assert fs_mod._resolve_tool_file_path(None, "C:\\Users\\huawei\\ok.txt") == "C:\\Users\\huawei\\ok.txt"


def test_local_relative_resolution_unchanged(tmp_path) -> None:
    """不过度矫正：本地 cwd 语义不变，仍走 pathlib 规范化。"""
    init_cwd(str(tmp_path), remote=False)

    resolved = fs_mod._resolve_tool_file_path(None, "hwj.txt")
    assert resolved == str((pathlib.Path(str(tmp_path)).expanduser().resolve() / "hwj.txt").resolve())


# ---------------------------------------------------------------------------
# Glob / Grep 默认搜索根同款保护
# ---------------------------------------------------------------------------


def test_glob_default_search_root_stays_posix(monkeypatch) -> None:
    """远端 cwd 下不带 path 参数的 glob：默认搜索根必须是沙箱内 POSIX 路径。"""
    monkeypatch.setattr(fs_mod.os, "name", "nt", raising=False)
    init_cwd("/workspace")
    tool = GlobTool(SimpleNamespace(mode=OperationMode.SANDBOX), "cn")

    assert tool._resolve_search_path(None) == "/workspace"


def test_grep_default_search_root_stays_posix(monkeypatch) -> None:
    """远端 cwd 下不带 path 参数的 grep：默认搜索根同款保护。"""
    monkeypatch.setattr(fs_mod.os, "name", "nt", raising=False)
    init_cwd("/workspace")
    tool = GrepTool(SimpleNamespace(mode=OperationMode.SANDBOX), "cn")

    assert tool._resolve_search_path(None) == "/workspace"


def test_search_default_root_local_unchanged(tmp_path) -> None:
    """本地 cwd：glob/grep 默认搜索根仍走 pathlib 规范化。"""
    init_cwd(str(tmp_path), remote=False)
    tool = GlobTool(SimpleNamespace(mode=OperationMode.LOCAL), "cn")

    assert tool._resolve_search_path(None) == str(pathlib.Path(str(tmp_path)).expanduser().resolve())


# ---------------------------------------------------------------------------
# 端到端字节级断言：write_file 相对路径 → 载体收到的 sandbox_path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_write_file_relative_path_carrier_bytes() -> None:
    """remote 标记 + 相对路径：载体 fs 收到的写入路径必须字节级等于
    ``/workspace/hwj.txt``（该字符串经 FsOperation → provider → upload?sandbox_path
    原样下发）。"""
    init_cwd("/workspace", remote=True)
    fs = _FakeSandboxFs()
    tool = WriteFileTool(_sandbox_operation(fs), "cn", "test-agent")

    out = await tool.invoke({"file_path": "hwj.txt", "content": "hello"})

    assert out.success, getattr(out, "error", None)
    assert fs.write_calls == [("/workspace/hwj.txt", "hello")]


@pytest.mark.skipif(os.name != "nt", reason="复现现网证据要求真实 Windows 宿主（nt+POSIX 启发式）")
@pytest.mark.asyncio
async def test_write_file_relative_path_windows_host_heuristic() -> None:
    """现网证据场景原样复现：Windows 宿主 + cwd=/workspace（无 remote 标记）
    + ``write_file("hwj.txt")`` → 载体 sandbox_path 必须是 ``/workspace/hwj.txt``。
    修复前此断言失败，载体收到 ``C:\\workspace\\hwj.txt``。"""
    init_cwd("/workspace", project_root="/workspace", workspace="/workspace", remote=False)
    fs = _FakeSandboxFs()
    tool = WriteFileTool(_sandbox_operation(fs), "cn", "test-agent")

    out = await tool.invoke({"file_path": "hwj.txt", "content": "hello"})

    assert out.success, getattr(out, "error", None)
    assert fs.write_calls == [("/workspace/hwj.txt", "hello")]


# ---------------------------------------------------------------------------
# list_files 同款接入（评审 CR-003：缺省 "." / 相对路径跟随 agent 侧 cwd）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_dir_default_root_follows_remote_cwd() -> None:
    """远端 cwd 下 list_files() 缺省 path：载体收到的必须是 agent 侧推进后的
    ``/workspace/sub``（list_files 与 list_directories 各一次），而不是 "."——
    原样转发时落点取决于载体 sidecar 进程自身 cwd，与 agent 侧 get_cwd()
    脱钩，导致 cd sub 后列目录与 read/write/glob 口径分叉。"""
    init_cwd("/workspace/sub", remote=True)
    fs = _FakeSandboxFs()
    tool = ListDirTool(_sandbox_operation(fs), "cn")

    out = await tool.invoke({})

    assert out.success, getattr(out, "error", None)
    assert fs.list_paths == ["/workspace/sub", "/workspace/sub"]


@pytest.mark.asyncio
async def test_list_dir_relative_path_resolved_remote() -> None:
    """远端 cwd 下显式相对路径 ``sub2``：载体收到 ``/workspace/sub/sub2``。"""
    init_cwd("/workspace/sub", remote=True)
    fs = _FakeSandboxFs()
    tool = ListDirTool(_sandbox_operation(fs), "cn")

    out = await tool.invoke({"path": "sub2"})

    assert out.success, getattr(out, "error", None)
    assert fs.list_paths == ["/workspace/sub/sub2", "/workspace/sub/sub2"]


@pytest.mark.asyncio
async def test_list_dir_host_path_rejected_remote() -> None:
    """远端 cwd 下 list_files 给宿主机路径：失败 ToolOutput 指路沙箱内路径，
    不透传载体。"""
    init_cwd("/workspace", remote=True)
    fs = _FakeSandboxFs()
    tool = ListDirTool(_sandbox_operation(fs), "cn")

    out = await tool.invoke({"path": "C:\\host\\file.txt"})

    assert out.success is False
    assert "请使用沙箱内路径" in out.error
    assert fs.list_paths == []


@pytest.mark.asyncio
async def test_list_dir_local_default_root_unchanged(tmp_path) -> None:
    """本地语义不变：缺省 path 解析为本地 cwd 的绝对路径（local fs op 的
    ``_resolve_path`` 以 get_cwd() 为基解析 "."，两者等价）。"""
    init_cwd(str(tmp_path), remote=False)
    fs = _FakeSandboxFs()
    tool = ListDirTool(SimpleNamespace(mode=OperationMode.LOCAL, fs=lambda: fs), "cn")

    out = await tool.invoke({})

    expected = str(pathlib.Path(str(tmp_path)).expanduser().resolve())
    assert out.success, getattr(out, "error", None)
    assert fs.list_paths == [expected, expected]
