# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

from __future__ import annotations

import asyncio
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from openjiuwen.core.sys_operation import kill_shell_processes_for_session_async
from openjiuwen.core.sys_operation.shell_process_registry import (
    SHELL_PROCESS_REGISTRY,
    kill_shell_processes_for_session,
    set_shell_session_id,
    reset_shell_session_id,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("async_api", [True, False])
async def test_kill_tracked_asyncio_process_for_session(async_api) -> None:
    token = set_shell_session_id("sess_kill")
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-c", "import time; time.sleep(30)",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    SHELL_PROCESS_REGISTRY.register("sess_kill", proc)
    try:
        if async_api:
            killed = await kill_shell_processes_for_session_async("sess_kill")
        else:
            killed = await asyncio.to_thread(kill_shell_processes_for_session, "sess_kill")
        assert killed == 1
        await asyncio.wait_for(proc.wait(), timeout=3)
    finally:
        SHELL_PROCESS_REGISTRY.unregister("sess_kill", proc)
        SHELL_PROCESS_REGISTRY.consume_cancelled("sess_kill")
        reset_shell_session_id(token)
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


@pytest.mark.asyncio
@pytest.mark.parametrize("include_children", [False, True])
async def test_windows_cleanup_yields_while_taskkill_waits(monkeypatch, include_children):
    from openjiuwen.core.sys_operation import shell_process_registry as registry
    from openjiuwen.core.sys_operation.local.utils import AsyncProcessHandler

    tracked = registry.ShellProcessRegistry()
    root, child = (Mock(spec=asyncio.subprocess.Process) for _ in range(2))
    root.pid, child.pid = 41, 42
    root.returncode = child.returncode = None
    tracked.register("root", root)
    tracked.register("root_child", child)
    monkeypatch.setattr(registry, "SHELL_PROCESS_REGISTRY", tracked)
    monkeypatch.setattr(registry, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(AsyncProcessHandler, "_resolve_taskkill_path", lambda: "taskkill.exe")
    monkeypatch.setattr(registry.subprocess, "run", Mock(side_effect=AssertionError("blocking taskkill")))
    waiting, heartbeat = asyncio.Event(), asyncio.Event()
    pids = set()

    async def spawn(program, pid_option, pid, tree_option, force_option, **kwargs):
        assert (program, pid_option, tree_option, force_option) == ("taskkill.exe", "/PID", "/T", "/F")
        pids.add(int(pid))
        if len(pids) == (2 if include_children else 1):
            waiting.set()
        return SimpleNamespace(wait=heartbeat.wait, returncode=0)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    stop = (registry.kill_shell_processes_for_session_tree_async if include_children
            else kill_shell_processes_for_session_async)
    stopping = asyncio.create_task(stop("root"))
    try:
        await asyncio.wait_for(waiting.wait(), 2)
        assert not stopping.done()
    finally:
        heartbeat.set()
        killed = await asyncio.wait_for(stopping, 2)
    assert pids == ({41, 42} if include_children else {41})
    assert killed == len(pids)
    assert tracked.consume_cancelled("root")
    assert tracked.consume_cancelled("root_child") is include_children
    assert tracked.detach("root_child", child) is (not include_children)
