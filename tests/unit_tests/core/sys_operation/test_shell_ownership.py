# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Ownership and cancellation tests without creating operating system processes."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from openjiuwen.core.sys_operation import LocalWorkConfig, OperationMode
from openjiuwen.core.sys_operation import shell_process_registry as registry_module
from openjiuwen.core.sys_operation._process_owner import ProcessOwner
from openjiuwen.core.sys_operation.local import shell_operation as shell_module
from openjiuwen.core.sys_operation.local.process_launcher import bind_process_launcher
from openjiuwen.core.sys_operation.managed_shell import ManagedShellRun, managed_shell_scope, supports_managed_shell


def test_managed_shell_requires_builtin_local_backend():
    class CustomShell(shell_module.ShellOperation):
        pass

    operation = Mock(mode=OperationMode.SANDBOX)
    assert not supports_managed_shell(operation)
    operation.shell.assert_not_called()

    operation.mode = OperationMode.LOCAL
    config = LocalWorkConfig()
    operation.shell.return_value = CustomShell("shell", OperationMode.LOCAL, "custom", config)
    assert not supports_managed_shell(operation)
    operation.shell.return_value = shell_module.ShellOperation("shell", OperationMode.LOCAL, "local", config)
    assert supports_managed_shell(operation)


@pytest.fixture
def registry(monkeypatch):
    instance = registry_module.ShellProcessRegistry()
    instance._reaper = Mock()  # Drive reaping explicitly, without a background thread.
    monkeypatch.setattr(registry_module, "SHELL_PROCESS_REGISTRY", instance)
    return instance


def _process(returncode=0):
    process = Mock(spec=asyncio.subprocess.Process)
    process.pid = 12345
    process.returncode = returncode
    process.wait = AsyncMock(return_value=0)
    return process


def _owner():
    owner = Mock(spec=ProcessOwner)
    owner.is_empty.return_value = False
    owner.spawn_options.return_value = {}
    return owner


def _adopt(registry, sid="session", process=None, owner=None):
    process = process or _process()
    owner = owner or _owner()
    registry.adopt(registry.reserve(sid), process, owner)
    return process, owner


def test_completed_parent_retains_live_descendants_until_explicit_stop(registry):
    process, owner = _adopt(registry)
    registry.unregister("session", process)
    registry.reap_completed()
    owner.close.assert_not_called()
    assert registry.kill_session("session") == 1
    owner.close.assert_called_once()
    assert not registry._owners
    assert not registry._processes
    assert registry.kill_session("session") == 0


def test_empty_execution_is_reaped_without_waiting_for_session_stop(registry):
    _, owner = _adopt(registry)
    owner.is_empty.return_value = True
    registry.reap_completed()
    owner.close.assert_called_once()
    assert not registry._owners
    assert not registry._processes


@pytest.mark.parametrize("error", [
    OSError("enumeration unavailable"), ValueError("invalid process data"),
    UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid byte"),
])
def test_inspection_failure_preserves_preview_but_does_not_prevent_stop(registry, error):
    _, owner = _adopt(registry)
    owner.is_empty.side_effect = error
    registry.reap_completed()
    owner.close.assert_not_called()
    assert registry.kill_session("session") == 1
    owner.close.assert_called_once()
    assert not registry._owners


def test_reaper_continues_after_a_malformed_snapshot(registry, monkeypatch):
    _, owner = _adopt(registry)
    owner.is_empty.side_effect = [ValueError("invalid snapshot"), True]
    tick = Mock()
    monkeypatch.setattr(registry_module.threading, "Event", Mock(return_value=tick))
    registry._reap_loop()
    assert owner.is_empty.call_count == 2
    assert tick.wait.call_count == 2
    owner.close.assert_called_once()
    assert registry._reaper is None
    assert not registry._owners


def test_failed_close_keeps_ownership_for_retry(registry):
    _, owner = _adopt(registry)
    owner.close.side_effect = [OSError("close failed"), None]
    assert registry.kill_session("session") == 0
    assert registry._owners
    assert registry.kill_session("session") == 1
    assert not registry._owners


def test_stop_marks_only_matching_pending_spawns_and_allows_future_turn(registry):
    pending = registry.reserve("session_sub_browser")
    other = registry.reserve("session2")
    assert registry.kill_session_tree("session") == 0
    assert pending.cancelled
    assert not other.cancelled
    process, owner = _process(), _owner()
    with pytest.raises(asyncio.CancelledError):
        registry.adopt(pending, process, owner)
    owner.start.assert_not_called()
    assert not registry._owners
    registry.finish_spawn(pending)
    registry.finish_spawn(other)
    _adopt(registry, "session_sub_browser")
    assert registry.kill_session_tree("session") == 1
    assert registry.consume_cancelled("session")
    assert not registry.consume_cancelled("session")


def test_exact_stop_and_tree_stop_have_distinct_session_boundaries(registry):
    _, parent = _adopt(registry)
    _, child = _adopt(registry, "session_sub_browser")
    _, other = _adopt(registry, "session2")
    assert registry.kill_session("session") == 1
    parent.close.assert_called_once()
    child.close.assert_not_called()
    other.close.assert_not_called()
    assert registry.kill_session_tree("session") == 1
    child.close.assert_called_once()
    other.close.assert_not_called()


def test_shutdown_includes_anonymous_executions_and_pending_spawns(registry):
    _adopt(registry)
    _, anonymous = _adopt(registry, None)
    pending = registry.reserve(None)
    registry.close()
    anonymous.close.assert_called_once()
    assert pending.cancelled
    assert not registry._owners
    assert not registry._processes


def test_same_pid_does_not_confuse_distinct_os_owners(registry):
    first, first_owner = _adopt(registry)
    _, second_owner = _adopt(registry, "another_session")
    assert registry.terminate(first)
    first_owner.close.assert_called_once()
    second_owner.close.assert_not_called()


@pytest.fixture
def spawn_runtime(registry, monkeypatch):
    owner, process = _owner(), _process(returncode=None)
    shell = shell_module.ShellOperation(
        "shell", OperationMode.LOCAL, "spawn test", LocalWorkConfig(shell_allowlist=None),
    )
    monkeypatch.setattr(shell, "_resolve_execution_plan", Mock(return_value=(["unused"], False, None)))
    monkeypatch.setattr(shell_module, "create_process_owner", Mock(return_value=owner))

    def terminate_unowned(child):
        child.kill()
        return True

    monkeypatch.setattr(registry_module, "_terminate_unowned_process", terminate_unowned)
    token = registry_module.set_shell_session_id("session")
    try:
        yield shell, process, owner
    finally:
        registry_module.reset_shell_session_id(token)


@pytest.mark.asyncio
@pytest.mark.parametrize("denied", [False, True])
async def test_managed_launcher_attaches_before_host_resume(registry, spawn_runtime, monkeypatch, denied):
    shell, process, owner = spawn_runtime
    monkeypatch.setattr(shell_module, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=process))
    run = ManagedShellRun(4000)

    async def launch(factory, *args, **options):
        child = await factory(*args, **options)
        owner.attach.assert_called_once_with(child.pid)
        owner.start.assert_not_called()
        assert not registry._pending and not registry._processes and not registry._owners
        if denied:
            raise PermissionError("host denied startup")
        return child

    with managed_shell_scope(shell, run), bind_process_launcher(launch):
        if denied:
            with pytest.raises(PermissionError, match="host denied startup"):
                await shell._create_subprocess("unused", ".", {})
            owner.close.assert_called_once()
            process.kill.assert_called_once()
            process.wait.assert_awaited_once()
            assert run.owner is None
        else:
            assert await shell._create_subprocess("unused", ".", {}) is process
            owner.close.assert_not_called()
            assert run.owner is owner
    owner.start.assert_not_called()


@pytest.mark.asyncio
async def test_unmanaged_launcher_registers_before_host_resume(registry, spawn_runtime, monkeypatch):
    shell, process, owner = spawn_runtime
    monkeypatch.setattr(shell_module, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=process))

    async def launch(factory, *args, **options):
        child = await factory(*args, **options)
        assert registry._processes["session"] == {child}
        return child

    with bind_process_launcher(launch):
        assert await shell._create_subprocess("unused", ".", {}) is process
    owner.attach.assert_not_called()
    owner.start.assert_not_called()
    assert not registry._pending


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_task", [False, True])
async def test_stop_during_process_creation_reclaims_new_child(
    registry, spawn_runtime, monkeypatch, cancel_task,
):
    shell, process, owner = spawn_runtime
    creating, complete = asyncio.Event(), asyncio.Event()

    async def create(*args, **kwargs):
        creating.set()
        await complete.wait()
        return process

    monkeypatch.setattr(shell_module.asyncio, "create_subprocess_exec", create)
    task = asyncio.create_task(shell._create_subprocess("unused", ".", {}))
    await creating.wait()
    if cancel_task:
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()  # Repeated cancellation must not lose the creation task.
    else:
        registry.kill_session_tree("session")
    complete.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    owner.start.assert_not_called()
    owner.close.assert_called_once()
    process.kill.assert_called_once()
    process.wait.assert_awaited_once()
    assert not registry._pending
    assert not registry._owners


def test_unowned_process_does_not_signal_the_hosts_shared_group(monkeypatch):
    process = _process(returncode=None)
    get_group, kill_group = Mock(return_value=999), Mock()
    monkeypatch.setattr(registry_module.os, "getpgid", get_group, raising=False)
    monkeypatch.setattr(registry_module.os, "killpg", kill_group, raising=False)
    with pytest.MonkeyPatch.context() as local:
        local.setattr(registry_module.os, "name", "posix")
        assert registry_module._terminate_unowned_process(process)
    process.kill.assert_called_once()
    kill_group.assert_not_called()


def test_completed_unowned_process_is_never_signalled_by_reused_pid(monkeypatch):
    process = _process(returncode=0)
    kill_group = Mock()
    monkeypatch.setattr(registry_module.os, "killpg", kill_group, raising=False)
    assert not registry_module._terminate_unowned_process(process)
    kill_group.assert_not_called()
    process.kill.assert_not_called()


@pytest.mark.asyncio
async def test_assignment_failure_kills_suspended_unassigned_child(spawn_runtime, monkeypatch):
    shell, process, owner = spawn_runtime
    owner.attach.side_effect = OSError("job assignment failed")
    monkeypatch.setattr(shell_module.asyncio, "create_subprocess_exec", AsyncMock(return_value=process))
    with pytest.raises(OSError, match="job assignment failed"):
        await shell._create_subprocess("unused", ".", {})
    owner.close.assert_called_once()
    owner.start.assert_not_called()
    process.kill.assert_called_once()
    process.wait.assert_awaited_once()


@pytest.mark.asyncio
async def test_process_creation_failure_releases_empty_owner(registry, spawn_runtime, monkeypatch):
    shell, _, owner = spawn_runtime
    monkeypatch.setattr(
        shell_module.asyncio, "create_subprocess_exec", AsyncMock(side_effect=OSError("spawn failed")),
    )
    with pytest.raises(OSError, match="spawn failed"):
        await shell._create_subprocess("unused", ".", {})
    owner.close.assert_called_once()
    assert not registry._pending


@pytest.mark.asyncio
async def test_assignment_precedes_resume_and_registration_is_retained(registry, spawn_runtime, monkeypatch):
    shell, process, owner = spawn_runtime
    calls = Mock()
    calls.attach_mock(owner.attach, "attach")
    calls.attach_mock(owner.start, "start")
    monkeypatch.setattr(shell_module.asyncio, "create_subprocess_exec", AsyncMock(return_value=process))
    assert await shell._create_subprocess("unused", ".", {}) is process
    assert [call[0] for call in calls.mock_calls] == ["attach", "start"]
    assert registry._owners[process] is owner
    assert not registry._pending


@pytest.mark.asyncio
@pytest.mark.parametrize("use_shell", [False, True])
async def test_posix_shell_and_exec_plans_both_detach_terminal(spawn_runtime, monkeypatch, use_shell):
    shell, process, owner = spawn_runtime
    arguments = "echo 'literal $HOME ; text'" if use_shell else ["/bin/bash", "-lc", "echo hi"]
    monkeypatch.setattr(shell, "_resolve_execution_plan", Mock(return_value=(arguments, use_shell, "sh")))
    wrapped = ["python", "helper.py", "command"]
    wrapper = Mock(return_value=wrapped)
    monkeypatch.setattr(shell_module, "wrap_posix_command", wrapper)
    execute = AsyncMock(return_value=process)
    monkeypatch.setattr(shell_module.asyncio, "create_subprocess_exec", execute)
    # Pin the stdlib asyncio branch so this test does not depend on the running loop (e.g. uvloop).
    monkeypatch.setattr(shell_module, "loop_supports_process_group_kwarg", lambda: True)
    owner.spawn_options.return_value = {"process_group": 4567}
    with pytest.MonkeyPatch.context() as local:
        local.setattr(shell_module.os, "name", "posix")
        assert await shell._create_subprocess("unused", ".", {}) is process
    wrapper.assert_called_once_with(
        ["/bin/sh", "-c", arguments] if use_shell else arguments,
        process_group=4567,
    )
    assert execute.call_args.args == tuple(wrapped)
    assert execute.call_args.kwargs["process_group"] == 4567
    assert "start_new_session" not in execute.call_args.kwargs
    assert "preexec_fn" not in execute.call_args.kwargs


@pytest.mark.asyncio
@pytest.mark.parametrize("use_shell", [False, True])
async def test_uvloop_joins_the_guardian_group_without_process_group_kwarg(spawn_runtime, monkeypatch, use_shell):
    shell, process, owner = spawn_runtime
    arguments = "echo 'literal $HOME ; text'" if use_shell else ["/bin/bash", "-lc", "echo hi"]
    monkeypatch.setattr(shell, "_resolve_execution_plan", Mock(return_value=(arguments, use_shell, "sh")))
    wrapped = ["python", "helper.py", "--join-process-group", "4567", "command"]
    wrapper = Mock(return_value=wrapped)
    monkeypatch.setattr(shell_module, "wrap_posix_command", wrapper)
    monkeypatch.setattr(shell_module, "loop_supports_process_group_kwarg", lambda: False)
    execute = AsyncMock(return_value=process)
    monkeypatch.setattr(shell_module.asyncio, "create_subprocess_exec", execute)
    handoff = AsyncMock()
    monkeypatch.setattr(shell_module, "await_posix_process_group", handoff)
    owner.spawn_options.return_value = {"process_group": 4567}
    calls = Mock()
    calls.attach_mock(handoff, "handoff")
    calls.attach_mock(owner.attach, "attach")
    with pytest.MonkeyPatch.context() as local:
        local.setattr(shell_module.os, "name", "posix")
        assert await shell._create_subprocess("unused", ".", {}) is process
    wrapper.assert_called_once_with(
        ["/bin/sh", "-c", arguments] if use_shell else arguments,
        process_group=4567,
    )
    assert execute.call_args.args == tuple(wrapped)
    assert "process_group" not in execute.call_args.kwargs
    assert "start_new_session" not in execute.call_args.kwargs
    assert "preexec_fn" not in execute.call_args.kwargs
    handoff.assert_awaited_once_with(process.pid, 4567)
    assert [call[0] for call in calls.mock_calls] == ["handoff", "attach"]


@pytest.mark.asyncio
async def test_stdlib_asyncio_path_skips_process_group_handoff(spawn_runtime, monkeypatch):
    shell, process, owner = spawn_runtime
    monkeypatch.setattr(shell, "_resolve_execution_plan", Mock(return_value=(["/bin/true"], False, "sh")))
    monkeypatch.setattr(shell_module, "wrap_posix_command", Mock(side_effect=lambda args, process_group=None: args))
    monkeypatch.setattr(shell_module, "loop_supports_process_group_kwarg", lambda: True)
    monkeypatch.setattr(shell_module.asyncio, "create_subprocess_exec", AsyncMock(return_value=process))
    handoff = AsyncMock()
    monkeypatch.setattr(shell_module, "await_posix_process_group", handoff)
    owner.spawn_options.return_value = {"process_group": 4567}
    with pytest.MonkeyPatch.context() as local:
        local.setattr(shell_module.os, "name", "posix")
        assert await shell._create_subprocess("unused", ".", {}) is process
    handoff.assert_not_awaited()
    owner.attach.assert_called_once_with(process.pid)


def _uvloop_handoff_runtime(spawn_runtime, monkeypatch, handoff):
    shell, process, owner = spawn_runtime
    monkeypatch.setattr(shell_module, "loop_supports_process_group_kwarg", lambda: False)
    monkeypatch.setattr(shell_module, "wrap_posix_command", Mock(side_effect=lambda args, process_group=None: args))
    monkeypatch.setattr(shell_module.asyncio, "create_subprocess_exec", AsyncMock(return_value=process))
    monkeypatch.setattr(shell_module, "await_posix_process_group", handoff)
    owner.spawn_options.return_value = {"process_group": 4567}
    return shell, process, owner


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupt", ["cancel", "repeated_cancel", "handoff_timeout"])
async def test_uvloop_handoff_interrupted_terminates_and_reaps_untracked_child(
    registry, spawn_runtime, monkeypatch, interrupt,
):
    entered = asyncio.Event()

    async def handoff(pid, pgid, **kwargs):
        entered.set()
        if interrupt == "handoff_timeout":
            raise OSError("timed out waiting for process group")
        await asyncio.sleep(10)

    shell, process, owner = _uvloop_handoff_runtime(spawn_runtime, monkeypatch, handoff)
    reaped = []

    async def slow_wait():
        try:
            await asyncio.sleep(0.05)
        except BaseException as exc:
            reaped.append(type(exc).__name__)
            raise
        reaped.append("done")
        return 0

    process.wait = AsyncMock(side_effect=slow_wait)
    with pytest.MonkeyPatch.context() as local:
        local.setattr(shell_module.os, "name", "posix")
        task = asyncio.create_task(shell._create_subprocess("unused", ".", {}))
        await entered.wait()
        if interrupt == "handoff_timeout":
            with pytest.raises(OSError, match="timed out"):
                await task
        else:
            task.cancel()
            if interrupt == "repeated_cancel":
                await asyncio.sleep(0)
                task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    process.kill.assert_called_once()
    assert reaped == ["done"]
    owner.close.assert_called_once()
    owner.start.assert_not_called()
    assert not registry._pending
    assert not registry._owners
    assert not registry._processes
