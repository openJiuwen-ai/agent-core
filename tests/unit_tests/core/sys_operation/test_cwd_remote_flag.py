# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""CwdState.remote 标记（远端工作区 / 模型 B）的单元测试。

远端工作区模式下 agent 的 cwd 指向沙箱机器上的路径（如 /workspace），宿主机
上不存在。``remote=True`` 打标后，本地执行类工具（宿主 Popen）据此拒绝以该
cwd 运行——Linux 宿主上若恰有同名目录会静默写穿宿主文件系统。
"""

from __future__ import annotations

import pytest

from openjiuwen.core.sys_operation.cwd import (
    get_cwd,
    get_cwd_remote,
    init_cwd,
    set_cwd,
)


@pytest.fixture(autouse=True)
def _reset_cwd_state():
    """每个用例用全新 CwdState，避免跨用例串扰。"""
    init_cwd(str(_tmp_project()), remote=False)
    yield
    init_cwd(str(_tmp_project()), remote=False)


def _tmp_project() -> object:
    import tempfile
    from pathlib import Path

    return Path(tempfile.mkdtemp(prefix="cwd_remote_test_"))


def test_remote_flag_defaults_false() -> None:
    assert get_cwd_remote() is False


def test_init_cwd_remote_true_sets_flag() -> None:
    # Windows 测试宿主上 POSIX 路径原样保留（远端语义），值不被 Path 改写。
    init_cwd("/workspace", project_root="/workspace", workspace="/workspace", remote=True)
    assert get_cwd_remote() is True
    assert get_cwd() == "/workspace"


def test_set_cwd_keeps_remote_flag() -> None:
    """会话内 cd 只更新 cwd 值，不改变远端性（同一沙箱文件系统内切换）。"""
    init_cwd("/workspace", project_root="/workspace", workspace="/workspace", remote=True)
    set_cwd("/workspace/sub")
    assert get_cwd_remote() is True
    assert get_cwd() == "/workspace/sub"


def test_reinit_without_remote_resets_flag() -> None:
    """init_cwd 创建新 CwdState：remote 不跨初始化残留。"""
    init_cwd("/workspace", remote=True)
    init_cwd(str(_tmp_project()))
    assert get_cwd_remote() is False


def test_unbound_context_reports_not_remote() -> None:
    """无绑定的裸 ContextVar 读取（新 task / 新上下文）按宿主语义处理。"""
    import asyncio

    async def _in_fresh_task() -> bool:
        # 新 task 继承 ContextVar 拷贝；这里显式清掉再读，模拟未初始化上下文。
        from openjiuwen.core.sys_operation import cwd as cwd_mod

        token = cwd_mod._cwd_state.set(None)
        try:
            return cwd_mod.get_cwd_remote()
        finally:
            cwd_mod._cwd_state.reset(token)

    assert asyncio.run(_in_fresh_task()) is False
