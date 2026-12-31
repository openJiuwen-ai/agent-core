# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Shell resource limit contracts, without real cgroups, jobs or processes."""

import asyncio
import errno
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic import ValidationError

from openjiuwen.core.sys_operation import LocalWorkConfig, OperationMode, ShellResourceLimits
from openjiuwen.core.sys_operation import _memory_cgroup as cgroup_module
from openjiuwen.core.sys_operation import _posix_command as command_module
from openjiuwen.core.sys_operation import _process_owner as owner_module
from openjiuwen.core.sys_operation import _windows_process_job as job_module
from openjiuwen.core.sys_operation import shell_process_registry as registry_module
from openjiuwen.core.sys_operation._process_owner import ProcessOwner
from openjiuwen.core.sys_operation.local import shell_operation as shell_module
from openjiuwen.core.sys_operation.local.process_launcher import bind_process_launcher
from openjiuwen.core.sys_operation.local.utils import InvokeData, StreamEvent, StreamEventType
from openjiuwen.core.sys_operation.managed_shell import ManagedShellRun

MIB = 1 << 20
V1_FILES = ("memory.limit_in_bytes", "memory.memsw.limit_in_bytes", "memory.oom_control", "cgroup.procs")
V2_FILES = ("memory.max", "memory.swap.max", "memory.oom.group", "memory.events", "cgroup.procs")


def test_limits_are_optional_and_reject_invalid_policy():
    assert LocalWorkConfig().shell_resource_limits is None
    for policy in ({"tree_memory_bytes": 0}, {"process_address_space_bytes": -1}, {"tree_memory": 1}):
        with pytest.raises(ValidationError):
            ShellResourceLimits(**policy)


@pytest.fixture
def cgroupfs(monkeypatch, tmp_path):
    """Populate control files on mkdir and drop them on rmdir, as the kernel does."""
    real_mkdir, real_rmdir = Path.mkdir, Path.rmdir

    def setup(version):
        names = V1_FILES if version == 1 else V2_FILES
        if version == 1:
            (tmp_path / "memory.limit_in_bytes").write_text("max")
        else:
            (tmp_path / "cgroup.subtree_control").write_text("cpu memory pids\n")

        def mkdir(path, *args, **kwargs):
            real_mkdir(path, *args, **kwargs)
            for name in names:
                (path / name).write_text("")

        def rmdir(path):
            if (path / "cgroup.procs").read_text().split() or any(item.is_dir() for item in path.iterdir()):
                raise OSError(errno.EBUSY, "busy")
            for name in names:
                (path / name).unlink()
            real_rmdir(path)

        monkeypatch.setattr(Path, "mkdir", mkdir)
        monkeypatch.setattr(Path, "rmdir", rmdir)
        return tmp_path

    monkeypatch.setattr(cgroup_module.signal, "SIGKILL", 9, raising=False)
    return setup


@pytest.mark.parametrize("version, expected", [
    (1, {"memory.limit_in_bytes": "1048576", "memory.memsw.limit_in_bytes": "1048576"}),
    (2, {"memory.max": "1048576", "memory.swap.max": "0", "memory.oom.group": "1"}),
])
def test_cgroup_limits_memory_and_swap_before_any_member_joins(cgroupfs, version, expected):
    root = cgroupfs(version)
    group = cgroup_module.MemoryCgroup(str(root), MIB)
    path = Path(group.procs_path).parent
    assert path.parent == root
    assert {name: (path / name).read_text() for name in expected} == expected
    assert group.members() == set()


def test_undelegated_parent_is_reported_and_leaves_nothing_behind(tmp_path):
    (tmp_path / "cgroup.subtree_control").write_text("cpu pids")
    with pytest.raises(OSError, match="not delegated"):
        cgroup_module.MemoryCgroup(str(tmp_path), MIB)
    with pytest.raises(OSError, match="absolute"):
        cgroup_module.MemoryCgroup("relative", MIB)
    assert [item.name for item in tmp_path.iterdir()] == ["cgroup.subtree_control"]


@pytest.mark.parametrize("version, events", [
    (1, "oom_kill_disable 0\nunder_oom 0\noom_kill 1\n"),
    (2, "low 0\nmax 9\noom 1\noom_kill 2\noom_group_kill 1\n"),
])
def test_oom_event_survives_group_removal(cgroupfs, version, events):
    group = cgroup_module.MemoryCgroup(str(cgroupfs(version)), MIB)
    path = Path(group.procs_path).parent
    assert not group.oom_killed()
    (path / ("memory.oom_control" if version == 1 else "memory.events")).write_text(events)
    group.kill_and_remove(timeout=1)
    assert not path.exists()
    assert group.oom_killed()


def test_reclaim_without_a_kill_is_not_reported_as_limit_exceeded(cgroupfs):
    group = cgroup_module.MemoryCgroup(str(cgroupfs(2)), MIB)
    (Path(group.procs_path).parent / "memory.events").write_text("max 50\noom 0\noom_kill 0\n")
    assert not group.oom_killed()


def test_removal_kills_every_member_and_can_be_retried(cgroupfs, monkeypatch):
    group = cgroup_module.MemoryCgroup(str(cgroupfs(2)), MIB)
    procs = Path(group.procs_path)
    procs.write_text("0\n41\n42\n")
    kill = Mock()
    monkeypatch.setattr(cgroup_module.os, "kill", kill)
    with pytest.raises(TimeoutError):
        group.kill_and_remove(timeout=0)
    assert {call.args for call in kill.call_args_list} == {(41, 9), (42, 9)}

    kill.side_effect = lambda pid, sig: procs.write_text("")
    group.kill_and_remove(timeout=1)
    group.kill_and_remove(timeout=1)
    assert not procs.parent.exists()


def test_members_in_nested_groups_are_owned_and_removed(cgroupfs, monkeypatch):
    group = cgroup_module.MemoryCgroup(str(cgroupfs(1)), MIB)
    top = Path(group.procs_path).parent
    nested = top / "a" / "b"
    (top / "a").mkdir()
    nested.mkdir()
    (nested / "cgroup.procs").write_text("43\n")
    assert group.members() == {43}

    kill = Mock(side_effect=lambda pid, sig: (nested / "cgroup.procs").write_text(""))
    monkeypatch.setattr(cgroup_module.os, "kill", kill)
    group.kill_and_remove(timeout=1)
    kill.assert_called_once_with(43, 9)
    assert not top.exists()


@pytest.mark.parametrize("code, ignored", [
    (errno.ENODEV, True), (errno.EOPNOTSUPP, True), (errno.EACCES, False),
])
def test_only_removed_or_threaded_nested_groups_are_skipped(cgroupfs, monkeypatch, code, ignored):
    group = cgroup_module.MemoryCgroup(str(cgroupfs(2)), MIB)
    procs = Path(group.procs_path)
    procs.write_text("41\n")
    nested = procs.parent / "sub"
    nested.mkdir()
    real_read = Path.read_text

    def read_text(path, *args, **kwargs):
        if path == nested / "cgroup.procs":
            raise OSError(code, "nested")
        return real_read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)
    if ignored:
        assert group.members() == {41}
    else:
        with pytest.raises(OSError, match="nested"):
            group.members()


def test_group_removed_by_others_counts_as_empty_and_closed(cgroupfs):
    group = cgroup_module.MemoryCgroup(str(cgroupfs(2)), MIB)
    Path(group.procs_path).parent.rmdir()
    assert group.members() == set()
    assert not group.oom_killed()
    group.kill_and_remove(timeout=0)


def test_missing_control_file_of_an_existing_group_is_not_treated_as_empty(cgroupfs):
    group = cgroup_module.MemoryCgroup(str(cgroupfs(2)), MIB)
    Path(group.procs_path).unlink()
    with pytest.raises(FileNotFoundError):
        group.members()


@pytest.fixture
def owned_group(monkeypatch):
    guardian = Mock(pid=4567)
    monkeypatch.setattr(owner_module.subprocess, "Popen", Mock(return_value=guardian))
    monkeypatch.setattr(owner_module.os, "killpg", Mock(), raising=False)
    monkeypatch.setattr(owner_module.signal, "SIGKILL", 9, raising=False)
    group = Mock(spec=cgroup_module.MemoryCgroup)
    group.oom_killed.return_value = False
    return owner_module.PosixProcessOwner(group), guardian, group


def test_owner_retains_limit_for_members_outside_the_process_group(owned_group, monkeypatch):
    owner, guardian, group = owned_group
    monkeypatch.setattr(owner_module, "_posix_members", lambda _: {guardian.pid})
    monkeypatch.setattr(owner_module.time, "monotonic", Mock(side_effect=[0, 2]))
    group.members.return_value = {99}
    assert not owner.is_empty()
    group.members.return_value = set()
    assert not owner.is_empty()
    assert owner.is_empty()


def test_failed_group_removal_keeps_guardian_for_a_safe_retry(owned_group):
    owner, guardian, group = owned_group
    group.kill_and_remove.side_effect = TimeoutError("busy")
    with pytest.raises(TimeoutError):
        owner.close()
    guardian.wait.assert_not_called()
    group.kill_and_remove.side_effect = None
    owner.close()
    guardian.wait.assert_called_once()


@pytest.mark.parametrize("platform, limits, message", [
    ("darwin", {"process_address_space_bytes": 1}, "only supported on Linux"),
    ("darwin", {"tree_memory_bytes": 1}, "only supported on Linux and Windows"),
    ("linux", {"tree_memory_bytes": 1}, "requires cgroup_parent"),
])
def test_unenforceable_limit_is_an_error(monkeypatch, platform, limits, message):
    monkeypatch.setattr(owner_module, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(owner_module, "os", SimpleNamespace(name="posix"))
    with pytest.raises(OSError, match=message):
        owner_module.check_resource_limits_supported(ShellResourceLimits(**limits))


def test_tree_limit_creates_an_owner_even_when_ownership_is_disabled(monkeypatch):
    monkeypatch.setattr(owner_module, "os", SimpleNamespace(name="posix", getenv=lambda *_: "false"))
    group = Mock()
    monkeypatch.setattr(owner_module, "MemoryCgroup", Mock(return_value=group))
    posix = Mock(side_effect=OSError("no guardian"))
    monkeypatch.setattr(owner_module, "PosixProcessOwner", posix)
    limits = ShellResourceLimits(tree_memory_bytes=MIB, cgroup_parent="/cg")
    with pytest.raises(OSError, match="no guardian"):
        owner_module.create_process_owner(limits)
    group.kill_and_remove.assert_called_once()
    posix.side_effect = None
    assert owner_module.create_process_owner(limits) is posix.return_value
    assert owner_module.create_process_owner() is None


@pytest.fixture
def helper(monkeypatch):
    order = Mock()
    order.resource.RLIM_INFINITY = -1
    order.resource.RLIMIT_AS = 9
    order.resource.getrlimit.return_value = (-1, -1)
    monkeypatch.setitem(command_module.sys.modules, "resource", order.resource)
    monkeypatch.setattr(command_module.os, "setpgid", order.setpgid, raising=False)
    monkeypatch.setattr(command_module.os, "execv", order.execv)
    monkeypatch.setattr(command_module, "detach_terminal", order.detach)
    monkeypatch.setattr(command_module.signal, "signal", Mock())

    def run(*arguments, **options):
        wrapped = owner_module.wrap_posix_command(list(arguments), **options)
        monkeypatch.setattr(command_module.sys, "argv", wrapped[3:])
        run.exit_code = command_module.main()
        return order

    run.order = order
    return run


def test_helper_applies_both_limits_before_exec(helper, tmp_path):
    procs = tmp_path / "cgroup.procs"
    order = helper("/bin/sh", "-c", "x", process_group=7, cgroup_procs=str(procs), address_space_bytes=MIB)
    assert procs.read_text() == "0"
    order.resource.setrlimit.assert_called_once_with(9, (MIB, MIB))
    names = [call[0] for call in order.mock_calls]
    assert names == ["setpgid", "detach", "resource.getrlimit", "resource.setrlimit", "execv"]
    order.execv.assert_called_once_with("/bin/sh", ["/bin/sh", "-c", "x"])


def test_helper_keeps_a_stricter_inherited_limit_and_the_terminal(helper):
    helper.order.resource.getrlimit.return_value = (100, 100)
    order = helper("/bin/sh", address_space_bytes=MIB, keep_terminal=True)
    order.resource.setrlimit.assert_called_once_with(9, (100, 100))
    order.detach.assert_not_called()


def test_helper_does_not_run_the_command_when_a_limit_fails(helper, tmp_path, caplog):
    helper("/bin/sh", cgroup_procs=str(tmp_path / "missing" / "cgroup.procs"))
    assert helper.exit_code == 126
    assert "command was not started" in caplog.text
    helper.order.execv.assert_not_called()


def test_windows_job_limits_total_commit_and_reports_the_event_after_close(monkeypatch):
    kernel = Mock()
    kernel.CreateIoCompletionPort.return_value = 500
    messages = [10, 4]

    def next_message(port, message, *_):
        if not messages:
            return False
        message._obj.value = messages.pop()
        return True

    kernel.GetQueuedCompletionStatus.side_effect = next_message
    monkeypatch.setattr(job_module, "_kernel32", Mock(return_value=kernel))
    job = job_module.WindowsProcessJob(MIB)
    limits = kernel.SetInformationJobObject.call_args_list[0].args[2]._obj
    assert limits.BasicLimitInformation.LimitFlags == 0x2200
    assert limits.JobMemoryLimit == MIB
    assert limits.ProcessMemoryLimit == 0
    job.close()
    assert job.memory_limit_exceeded()
    assert [call.args[0] for call in kernel.CloseHandle.call_args_list].count(500) == 1


@pytest.fixture
def limited_shell(monkeypatch):
    registry = registry_module.ShellProcessRegistry()
    registry._reaper = Mock()
    monkeypatch.setattr(registry_module, "SHELL_PROCESS_REGISTRY", registry)
    owner = Mock(spec=ProcessOwner, cgroup_procs="/cg/x/cgroup.procs")
    owner.spawn_options.return_value = {}
    owner.memory_limit_exceeded.return_value = True
    process = Mock(spec=asyncio.subprocess.Process, pid=12345, returncode=None)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=process))
    monkeypatch.setattr(shell_module, "create_process_owner", Mock(return_value=owner))
    monkeypatch.setattr(shell_module, "check_resource_limits_supported", Mock())

    def build(**limits):
        shell = shell_module.ShellOperation("shell", OperationMode.LOCAL, "limits", LocalWorkConfig(
            shell_allowlist=None, shell_resource_limits=ShellResourceLimits(**limits),
        ))
        monkeypatch.setattr(shell, "_resolve_execution_plan", Mock(return_value=(["cmd"], False, None)))
        return shell, process, owner

    return build


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", [{}, {"stream": True}, {"background": True}])
async def test_every_posix_mode_passes_both_limits_to_the_helper(limited_shell, monkeypatch, mode):
    shell, process, _ = limited_shell(tree_memory_bytes=MIB, process_address_space_bytes=2, cgroup_parent="/cg")
    monkeypatch.setattr(shell_module, "os", SimpleNamespace(name="posix"))
    wrap = Mock(return_value=["wrapped"])
    monkeypatch.setattr(shell_module, "wrap_posix_command", wrap)
    assert await shell._create_subprocess("x", ".", {}, **mode) is process
    wrap.assert_called_once_with(
        ["cmd"], process_group=None, address_space_bytes=2, keep_terminal=False,
        cgroup_procs="/cg/x/cgroup.procs",
    )


@pytest.mark.asyncio
async def test_address_space_limit_applies_without_process_ownership(limited_shell, monkeypatch):
    shell, _, _ = limited_shell(process_address_space_bytes=2)
    monkeypatch.setattr(shell_module, "os", SimpleNamespace(name="posix"))
    monkeypatch.setattr(shell_module, "create_process_owner", Mock(return_value=None))
    wrap = Mock(return_value=["wrapped"])
    monkeypatch.setattr(shell_module, "wrap_posix_command", wrap)
    await shell._create_subprocess("x", ".", {})
    wrap.assert_called_once_with(["cmd"], process_group=None, address_space_bytes=2, keep_terminal=True)


@pytest.mark.asyncio
async def test_unmanaged_windows_launcher_is_limited_but_resumed_only_by_the_host(limited_shell, monkeypatch):
    shell, process, owner = limited_shell(tree_memory_bytes=MIB)
    monkeypatch.setattr(shell_module, "os", SimpleNamespace(name="nt"))

    async def launch(factory, *args, **options):
        child = await factory(*args, **options)
        owner.attach.assert_called_once_with(child.pid)
        return child

    with bind_process_launcher(launch):
        assert await shell._create_subprocess("x", ".", {}) is process
    owner.start.assert_not_called()
    assert registry_module.SHELL_PROCESS_REGISTRY._owners[process] is owner


def _handler(events):
    async def stream():
        for event in events:
            yield event

    return Mock(
        invoke=AsyncMock(side_effect=lambda: InvokeData(stdout="partial", stderr="", exit_code=0)), stream=stream,
    )


@pytest.mark.asyncio
async def test_limit_event_is_explained_even_when_the_command_exits_zero(limited_shell, monkeypatch, tmp_path):
    shell, process, owner = limited_shell(tree_memory_bytes=MIB, cgroup_parent="/cg")
    monkeypatch.setattr(shell, "_create_subprocess", AsyncMock(return_value=process))
    monkeypatch.setitem(shell_module._memory_limited, process, owner)
    monkeypatch.setattr(shell_module.OperationUtils, "create_handler", Mock(return_value=_handler([
        StreamEvent(type=StreamEventType.EXIT, data=0),
    ])))
    result = await shell.execute_cmd("x", cwd=str(tmp_path))
    assert result.data.memory_limit_exceeded
    assert result.data.exit_code == 0
    assert "memory limit exceeded" in result.data.stderr

    process.returncode = 0
    chunks = [chunk.data async for chunk in shell.execute_cmd_stream("x", cwd=str(tmp_path))]
    assert [(chunk.type, chunk.exit_code, chunk.chunk_index) for chunk in chunks] == [
        ("stderr", None, 0), (None, 0, 1),
    ]
    assert "memory limit exceeded" in chunks[0].text

    owner.memory_limit_exceeded.return_value = False
    result = await shell.execute_cmd("x", cwd=str(tmp_path))
    assert not result.data.memory_limit_exceeded
    assert result.data.stderr == ""


@pytest.mark.asyncio
async def test_notice_reaches_a_result_rendered_after_handoff():
    run = ManagedShellRun(40, keep_foreground_output=True)
    run.append_stderr("notice")
    assert run.result_output() == ("", "notice")
    run.discard_foreground_output()
    assert run.excerpt()[0] == "notice"


@pytest.mark.asyncio
async def test_notice_that_drops_earlier_output_marks_the_tail_truncated():
    run = ManagedShellRun(10)
    run.append_stderr("12345")
    run.append_stderr("67890")
    assert run.excerpt() == ("1234567890", False)
    run.append_stderr("x")
    assert run.excerpt() == ("234567890x", True)
