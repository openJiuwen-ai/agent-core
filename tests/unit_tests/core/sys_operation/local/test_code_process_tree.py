# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Stopping a code execution must also stop the processes it started."""

import asyncio
import sys
import time
from unittest.mock import AsyncMock, Mock

import pytest

from openjiuwen.core.sys_operation import LocalWorkConfig, OperationMode, SysOperation, SysOperationCard
from openjiuwen.core.sys_operation import shell_process_registry as registry_module
from openjiuwen.core.sys_operation._process_owner import ProcessOwner, create_process_owner
from openjiuwen.core.sys_operation.local import code_operation as code_module
from openjiuwen.core.sys_operation.local.process_launcher import bind_process_launcher

# The descendant appends one byte every 50 ms and gives up by itself, so a failing run leaks nothing for long.
_DESCENDANT = """
import sys, time
for _ in range(400):
    with open(sys.argv[1], "a") as beat:
        beat.write(".")
    time.sleep(0.05)
"""


def _parent_code(heartbeat) -> str:
    return (
        "import subprocess, sys, time\n"
        f"subprocess.Popen([sys.executable, '-c', {_DESCENDANT!r}, {str(heartbeat)!r}])\n"
        "time.sleep(20)\n"
    )


def _code_operation():
    card = SysOperationCard(id="code_process_tree", mode=OperationMode.LOCAL, work_config=LocalWorkConfig())
    return SysOperation(card).code()


async def _wait_for_heartbeat(heartbeat) -> None:
    deadline = time.monotonic() + 15
    while not heartbeat.exists():
        assert time.monotonic() < deadline, "descendant process never started"
        await asyncio.sleep(0.05)


async def _assert_stopped(heartbeat) -> None:
    await asyncio.sleep(0.3)
    size = heartbeat.stat().st_size
    await asyncio.sleep(0.5)
    assert heartbeat.stat().st_size == size, "descendant process is still running"


@pytest.fixture(params=["direct", "host-launcher"])
def code_launcher(request):
    """Run the code directly, or through a host that creates it suspended and resumes it after its own checks."""
    if request.param == "direct":
        yield
        return

    # Keep the host's Job open through the assertions so only the runtime can stop the tree.
    host = create_process_owner() if sys.platform == "win32" else None

    async def launch(factory, *args, **options):
        if host is None:
            return await factory(*args, **options)
        child = await factory(*args, **options, **host.spawn_options())
        host.attach(child.pid)
        host.start()
        return child

    try:
        with bind_process_launcher(launch):
            yield
    finally:
        if host is not None:
            host.close()


@pytest.mark.usefixtures("code_launcher")
@pytest.mark.asyncio
async def test_execute_code_timeout_stops_descendants(tmp_path):
    heartbeat = tmp_path / "beat"
    started = time.monotonic()

    result = await _code_operation().execute_code(_parent_code(heartbeat), timeout=5)

    assert "timeout" in result.message
    assert heartbeat.exists(), "descendant process never started"
    # A surviving descendant keeps the output pipes open and delays the result well past the deadline.
    assert time.monotonic() - started < 12
    await _assert_stopped(heartbeat)


@pytest.mark.usefixtures("code_launcher")
@pytest.mark.asyncio
async def test_execute_code_cancel_stops_descendants(tmp_path):
    heartbeat = tmp_path / "beat"
    task = asyncio.create_task(_code_operation().execute_code(_parent_code(heartbeat), timeout=60))
    await _wait_for_heartbeat(heartbeat)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    await _assert_stopped(heartbeat)


@pytest.mark.usefixtures("code_launcher")
@pytest.mark.asyncio
async def test_session_stop_stops_descendants(tmp_path):
    heartbeat = tmp_path / "beat"
    token = registry_module.set_shell_session_id("code_process_tree")
    try:
        task = asyncio.create_task(_code_operation().execute_code(_parent_code(heartbeat), timeout=60))
        await _wait_for_heartbeat(heartbeat)

        assert registry_module.kill_shell_processes_for_session("code_process_tree") == 1

        await asyncio.wait_for(task, timeout=10)
        await _assert_stopped(heartbeat)
    finally:
        registry_module.consume_shell_session_cancelled("code_process_tree")
        registry_module.reset_shell_session_id(token)


@pytest.mark.usefixtures("code_launcher")
@pytest.mark.asyncio
async def test_execute_code_stream_timeout_stops_descendants(tmp_path):
    heartbeat = tmp_path / "beat"

    chunks = [chunk async for chunk in _code_operation().execute_code_stream(_parent_code(heartbeat), timeout=5)]

    assert "timeout" in chunks[-1].message
    assert heartbeat.exists(), "descendant process never started"
    await _assert_stopped(heartbeat)


@pytest.fixture
def spawn_runtime(monkeypatch):
    """Registry, owner and process stand-ins for start-up failures that real processes cannot reproduce reliably."""
    registry = registry_module.ShellProcessRegistry()
    registry._reaper = Mock()  # No background thread.
    monkeypatch.setattr(registry_module, "SHELL_PROCESS_REGISTRY", registry)

    owner = Mock(spec=ProcessOwner)
    owner.is_empty.return_value = False
    owner.spawn_options.return_value = {}
    monkeypatch.setattr(code_module, "create_process_owner", Mock(return_value=owner))

    process = Mock(spec=asyncio.subprocess.Process)
    process.pid = 12345
    process.returncode = None
    process.wait = AsyncMock(return_value=0)

    def terminate_unowned(child):
        child.kill()
        return True

    # The real function would signal whatever process has this pid.
    monkeypatch.setattr(registry_module, "_terminate_unowned_process", terminate_unowned)
    token = registry_module.set_shell_session_id("session")
    try:
        yield registry, owner, process
    finally:
        registry_module.reset_shell_session_id(token)


@pytest.mark.asyncio
async def test_repeated_cancel_during_process_creation_reclaims_new_process(spawn_runtime, monkeypatch):
    registry, owner, process = spawn_runtime
    creating, complete = asyncio.Event(), asyncio.Event()
    reaped = []

    async def create(*args, **kwargs):
        creating.set()
        await complete.wait()
        return process

    async def wait():
        task.cancel()  # Cancelled once more while waiting for the killed process.
        await asyncio.sleep(0)
        reaped.append(process.pid)

    process.wait = wait
    monkeypatch.setattr(code_module.asyncio, "create_subprocess_exec", create)
    task = asyncio.create_task(code_module.CodeOperation._spawn_process(["unused"], {}, None))
    await creating.wait()
    task.cancel()
    await asyncio.sleep(0)
    task.cancel()
    complete.set()

    with pytest.raises(asyncio.CancelledError):
        await task

    owner.attach.assert_not_called()
    owner.close.assert_called_once()
    process.kill.assert_called_once()
    assert reaped == [process.pid]
    assert not registry._pending


@pytest.mark.asyncio
@pytest.mark.parametrize("denied", [False, True])
async def test_launcher_process_is_owned_before_host_resume(spawn_runtime, monkeypatch, denied):
    registry, owner, process = spawn_runtime
    monkeypatch.setattr(code_module.asyncio, "create_subprocess_exec", AsyncMock(return_value=process))

    async def launch(factory, *args, **options):
        child = await factory(*args, **options)
        owner.attach.assert_called_once_with(child.pid)
        assert registry._processes == {"session": {child}}
        assert registry._owners == {child: owner}
        if denied:
            raise PermissionError("host denied startup")
        return child

    with bind_process_launcher(launch):
        if denied:
            with pytest.raises(PermissionError, match="host denied startup"):
                await code_module.CodeOperation._spawn_process(["unused"], {}, None)
            owner.close.assert_called()
            process.wait.assert_awaited_once()
            assert not registry._owners
            assert not registry._processes
        else:
            assert await code_module.CodeOperation._spawn_process(["unused"], {}, None) is process
            owner.close.assert_not_called()
    owner.start.assert_not_called()  # Only the host may resume the process.
    assert not registry._pending


@pytest.mark.asyncio
async def test_failed_start_leaves_no_registered_process(spawn_runtime, monkeypatch):
    registry, owner, process = spawn_runtime
    owner.start.side_effect = OSError("resume failed")
    monkeypatch.setattr(code_module.asyncio, "create_subprocess_exec", AsyncMock(return_value=process))

    with pytest.raises(OSError, match="resume failed"):
        await code_module.CodeOperation._spawn_process(["unused"], {}, None)

    assert not registry._owners
    assert not registry._processes
    assert not registry._pending
    owner.close.assert_called()
    process.wait.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="JW_START_NEW_SESSION only affects POSIX")
async def test_execute_code_runs_without_process_tree_ownership_when_disabled(monkeypatch):
    monkeypatch.setenv("JW_START_NEW_SESSION", "false")

    result = await _code_operation().execute_code("import os; print(os.getpgrp())")

    import os

    assert result.data.stdout.strip() == str(os.getpgrp())
