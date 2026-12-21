# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""POSIX group ownership contracts, also runnable on Windows without processes."""

import asyncio
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from openjiuwen.core.sys_operation import _process_owner as module


@pytest.fixture
def guardian(monkeypatch):
    child = Mock(pid=4567)
    monkeypatch.setattr(module.subprocess, "Popen", Mock(return_value=child))
    monkeypatch.setattr(module.os, "killpg", Mock(), raising=False)
    monkeypatch.setattr(module.signal, "SIGKILL", 9, raising=False)
    return child


def test_posix_group_is_anchored_until_after_signalling(guardian):
    order = Mock()
    order.attach_mock(module.os.killpg, "signal")
    order.attach_mock(guardian.wait, "reap")
    owner = module.PosixProcessOwner()
    assert owner.spawn_options() == {"process_group": guardian.pid}
    owner.attach(6789)
    owner.start()
    owner.close()
    owner.close()
    assert [call[0] for call in order.mock_calls] == ["signal", "reap"]
    module.os.killpg.assert_called_once_with(guardian.pid, signal.SIGKILL)
    guardian.poll.assert_not_called()
    guardian.stdin.close.assert_called_once()


@pytest.mark.parametrize("members", [set(), {4567}])
def test_denied_final_signal_only_reaps_an_empty_group(guardian, monkeypatch, members):
    owner = module.PosixProcessOwner()
    module.os.killpg.side_effect = PermissionError("denied")
    monkeypatch.setattr(module, "_posix_members", lambda _: members)
    if members:
        with pytest.raises(PermissionError):
            owner.close()
        guardian.wait.assert_not_called()
    else:
        owner.close()
        guardian.wait.assert_called_once()
        guardian.stdin.close.assert_called_once()


def test_empty_posix_group_requires_stable_observation(guardian, monkeypatch):
    members = Mock(side_effect=[{4567}, {4567, 6789}, {4567}, {4567}])
    monkeypatch.setattr(module, "_posix_members", members)
    monkeypatch.setattr(module.time, "monotonic", Mock(side_effect=[0, 2, 3.1]))
    owner = module.PosixProcessOwner()
    assert not owner.is_empty()
    assert not owner.is_empty()
    assert not owner.is_empty()
    assert owner.is_empty()
    module.os.killpg.assert_not_called()


def test_missing_group_is_reaped_without_signalling_another_pid(guardian):
    owner = module.PosixProcessOwner()
    module.os.killpg.side_effect = ProcessLookupError
    owner.close()
    guardian.wait.assert_called_once_with(timeout=3)
    guardian.poll.assert_not_called()


def test_posix_enumeration_failure_is_not_treated_as_empty(guardian, monkeypatch):
    monkeypatch.setattr(module, "_posix_members", Mock(side_effect=PermissionError("unavailable")))
    with pytest.raises(PermissionError):
        module.PosixProcessOwner().is_empty()
    module.os.killpg.assert_not_called()


def test_linux_procfs_ignores_zombies_and_handles_parentheses(monkeypatch):
    entries = [SimpleNamespace(name=str(pid), path=f"/proc/{pid}") for pid in range(10, 15)]
    scan = MagicMock()
    scan.__enter__.return_value = entries
    monkeypatch.setattr(module.os, "scandir", Mock(return_value=scan))
    monkeypatch.setattr(module.sys, "platform", "linux")
    monkeypatch.setattr(module.Path, "read_bytes", Mock(side_effect=[
        b"10 (name with ) parens\xff) S 1 45 10", b"11 (zombie) Z 1 45 10",
        b"12 (other group) S 1 46 10", FileNotFoundError(), b"14 (live) R 1 45 10",
    ]))
    assert module._posix_members(45) == {10, 14}


def test_macos_group_enumeration_uses_only_numeric_fields(monkeypatch):
    monkeypatch.setattr(module.sys, "platform", "darwin")
    query = Mock(return_value="10 45 S\n11 45 Z\n12 46 S\n14 45 R\n")
    monkeypatch.setattr(module.subprocess, "check_output", query)
    assert module._posix_members(45) == {10, 14}
    query.assert_called_once_with(
        ["/bin/ps", "-axo", "pid=,pgid=,stat="], text=True, encoding="ascii", timeout=2,
    )


@pytest.mark.parametrize("stat", [b"truncated", b"10 (name) S 1 invalid"])
def test_linux_unknown_membership_does_not_produce_an_empty_snapshot(monkeypatch, stat):
    scan = MagicMock()
    scan.__enter__.return_value = [SimpleNamespace(name="10", path="/proc/10")]
    monkeypatch.setattr(module.os, "scandir", Mock(return_value=scan))
    monkeypatch.setattr(module.sys, "platform", "linux")
    monkeypatch.setattr(module.Path, "read_bytes", Mock(side_effect=[stat]))
    with pytest.raises(OSError):
        module._posix_members(45)


def test_linux_procfs_skips_unreadable_foreign_processes(monkeypatch):
    """Sandboxed procfs lists foreign processes whose stat read is denied.

    Such an entry cannot be a member of the guardian's group (members are
    same-uid descendants whose stat is always readable), so the scan must
    skip it instead of failing, which would disable reaping forever.
    """
    entries = [
        SimpleNamespace(name="10", path="/proc/10"),
        SimpleNamespace(name="999", path="/proc/999"),
    ]
    scan = MagicMock()
    scan.__enter__.return_value = entries
    monkeypatch.setattr(module.os, "scandir", Mock(return_value=scan))
    monkeypatch.setattr(module.sys, "platform", "linux")
    monkeypatch.setattr(module.Path, "read_bytes", Mock(side_effect=[
        b"10 (live) R 1 45 10",
        PermissionError(13, "Permission denied (sandboxed procfs)"),
    ]))
    assert module._posix_members(45) == {10}


@pytest.mark.parametrize("output", ["", "10 45", "10 invalid S", "invalid 45 S", "10 45 S extra"])
def test_macos_malformed_rows_invalidate_the_snapshot(monkeypatch, output):
    monkeypatch.setattr(module.sys, "platform", "darwin")
    monkeypatch.setattr(module.subprocess, "check_output", Mock(return_value=output))
    with pytest.raises(OSError, match="invalid ps output"):
        module._posix_members(45)


def test_macos_decode_failure_invalidates_the_snapshot(monkeypatch):
    monkeypatch.setattr(module.sys, "platform", "darwin")
    error = UnicodeDecodeError("ascii", b"\xff", 0, 1, "invalid byte")
    monkeypatch.setattr(module.subprocess, "check_output", Mock(side_effect=error))
    with pytest.raises(OSError, match="invalid ps output"):
        module._posix_members(45)


def test_failed_observation_restarts_the_empty_group_quiet_interval(guardian, monkeypatch):
    members = Mock(side_effect=[{4567}, OSError("scan failed"), {4567}, {4567}])
    monkeypatch.setattr(module, "_posix_members", members)
    monkeypatch.setattr(module.time, "monotonic", Mock(side_effect=[0, 5, 6.1]))
    owner = module.PosixProcessOwner()
    assert not owner.is_empty()
    with pytest.raises(OSError, match="scan failed"):
        owner.is_empty()
    assert not owner.is_empty()
    assert owner.is_empty()


def test_posix_exec_wrapper_preserves_argv_and_uses_a_standalone_helper():
    arguments = ["/bin/sh", "-c", "printf '%s' 'spaces; $HOME'"]
    wrapped = module.wrap_posix_command(arguments)
    assert wrapped[:3] == [module.sys.executable, "-I", "-S"]
    assert Path(wrapped[3]).is_absolute()
    assert Path(wrapped[3]).name == "_posix_command.py"
    assert wrapped[4:] == arguments


def test_posix_exec_wrapper_passes_process_group_to_the_helper():
    arguments = ["/bin/sh", "-c", "printf '%s' 'spaces; $HOME'"]
    wrapped = module.wrap_posix_command(arguments, process_group=4567)
    assert wrapped[:3] == [module.sys.executable, "-I", "-S"]
    assert Path(wrapped[3]).name == "_posix_command.py"
    assert wrapped[4:6] == ["--join-process-group", "4567"]
    assert wrapped[6:] == arguments


def test_loop_supports_process_group_kwarg_for_stdlib_asyncio(monkeypatch):
    class StdLoop:
        pass
    StdLoop.__module__ = "asyncio.unix_events"
    monkeypatch.setattr(module.asyncio, "get_running_loop", lambda: StdLoop())
    assert module.loop_supports_process_group_kwarg() is True


def test_loop_rejects_process_group_kwarg_under_uvloop(monkeypatch):
    class UvLoop:
        pass
    UvLoop.__module__ = "uvloop"
    monkeypatch.setattr(module.asyncio, "get_running_loop", lambda: UvLoop())
    assert module.loop_supports_process_group_kwarg() is False


@pytest.mark.skipif(os.name == "nt", reason="POSIX process groups")
def test_posix_helper_joins_the_guardian_process_group():
    guardian = subprocess.Popen(
        ["/bin/sh", "-c", "IFS= read -r _"],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        process_group=0,
    )
    try:
        helper = Path(module.__file__).resolve().with_name("_posix_command.py")
        completed = subprocess.run(
            [
                sys.executable, "-I", "-S", str(helper),
                "--join-process-group", str(guardian.pid),
                sys.executable, "-c", "import os; print(os.getpgid(0), flush=True)",
            ],
            capture_output=True, text=True, timeout=10,
        )
        assert completed.returncode == 0, completed.stderr
        assert int(completed.stdout.strip()) == guardian.pid
    finally:
        guardian.kill()
        guardian.wait(timeout=3)


@pytest.mark.parametrize("value", ["false", "0", "no", "off"])
def test_posix_explicit_isolation_opt_out_remains_available(monkeypatch, value):
    monkeypatch.setenv("JW_START_NEW_SESSION", value)
    factory = Mock()
    monkeypatch.setattr(module, "PosixProcessOwner", factory)
    with pytest.MonkeyPatch.context() as local:
        local.setattr(module.os, "name", "posix")
        assert module.create_process_owner() is None
    factory.assert_not_called()


@pytest.mark.asyncio
async def test_await_posix_process_group_returns_once_membership_is_visible(monkeypatch):
    getpgid = Mock(side_effect=[1111, 4567])
    setpgid = Mock()
    monkeypatch.setattr(module.os, "getpgid", getpgid)
    monkeypatch.setattr(module.os, "setpgid", setpgid)
    sleep = AsyncMock()
    monkeypatch.setattr(module.asyncio, "sleep", sleep)
    await module.await_posix_process_group(12345, 4567)
    setpgid.assert_called_once_with(12345, 4567)
    assert getpgid.call_args_list == [((12345,),), ((12345,),)]
    sleep.assert_not_awaited()


@pytest.mark.asyncio
async def test_await_posix_process_group_accepts_child_established_membership(monkeypatch):
    # Helper already joined before the parent looks.
    monkeypatch.setattr(module.os, "getpgid", Mock(return_value=4567))
    setpgid = Mock()
    monkeypatch.setattr(module.os, "setpgid", setpgid)
    sleep = AsyncMock()
    monkeypatch.setattr(module.asyncio, "sleep", sleep)
    await module.await_posix_process_group(12345, 4567)
    setpgid.assert_not_called()
    sleep.assert_not_awaited()


@pytest.mark.asyncio
async def test_await_posix_process_group_retries_after_parent_setpgid_eacces(monkeypatch):
    # Parent setpgid hits EACCES because the helper already joined; next getpgid confirms.
    getpgid = Mock(side_effect=[1111, 4567])
    setpgid = Mock(side_effect=PermissionError("already joined"))
    monkeypatch.setattr(module.os, "getpgid", getpgid)
    monkeypatch.setattr(module.os, "setpgid", setpgid)
    sleep = AsyncMock()
    monkeypatch.setattr(module.asyncio, "sleep", sleep)
    await module.await_posix_process_group(12345, 4567)
    setpgid.assert_called_once_with(12345, 4567)
    assert getpgid.call_count == 2
    sleep.assert_awaited_once_with(0)


@pytest.mark.asyncio
async def test_await_posix_process_group_treats_exited_child_as_closed_handoff(monkeypatch):
    monkeypatch.setattr(module.os, "getpgid", Mock(side_effect=ProcessLookupError))
    setpgid = Mock()
    monkeypatch.setattr(module.os, "setpgid", setpgid)
    await module.await_posix_process_group(12345, 4567)
    setpgid.assert_not_called()


@pytest.mark.asyncio
async def test_await_posix_process_group_times_out_while_outside_group(monkeypatch):
    monkeypatch.setattr(module.os, "getpgid", Mock(return_value=1111))
    monkeypatch.setattr(module.os, "setpgid", Mock(side_effect=PermissionError("denied")))
    monkeypatch.setattr(module.asyncio, "sleep", AsyncMock())
    with pytest.raises(OSError, match="timed out"):
        await module.await_posix_process_group(12345, 4567, timeout=0)


@pytest.mark.skipif(os.name == "nt", reason="POSIX process groups")
@pytest.mark.asyncio
async def test_parent_setpgid_establishes_membership_before_child_exec():
    """Parent can move a not-yet-exec'd child; this is the uvloop handoff race closer."""
    guardian = subprocess.Popen(
        ["/bin/sh", "-c", "IFS= read -r _"],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        process_group=0,
    )
    child_pid = 0
    try:
        child_pid = os.fork()
        if child_pid == 0:
            module.time.sleep(30)
            os._exit(0)
        assert os.getpgid(child_pid) != guardian.pid
        await module.await_posix_process_group(child_pid, guardian.pid)
        assert os.getpgid(child_pid) == guardian.pid
    finally:
        if child_pid > 0:
            try:
                os.kill(child_pid, signal.SIGKILL)
                os.waitpid(child_pid, 0)
            except ChildProcessError:
                pass
        guardian.kill()
        guardian.wait(timeout=3)


@pytest.mark.skipif(os.name == "nt", reason="POSIX process groups")
@pytest.mark.asyncio
async def test_await_confirms_membership_after_helper_joins():
    guardian = subprocess.Popen(
        ["/bin/sh", "-c", "IFS= read -r _"],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        process_group=0,
    )
    child = None
    try:
        helper = Path(module.__file__).resolve().with_name("_posix_command.py")
        child = subprocess.Popen(
            [
                sys.executable, "-I", "-S", str(helper),
                "--join-process-group", str(guardian.pid),
                sys.executable, "-c", "import time; time.sleep(30)",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
        await module.await_posix_process_group(child.pid, guardian.pid)
        assert os.getpgid(child.pid) == guardian.pid
    finally:
        if child is not None and child.poll() is None:
            child.kill()
            child.wait(timeout=3)
        guardian.kill()
        guardian.wait(timeout=3)


@pytest.mark.skipif(os.name == "nt", reason="POSIX process groups")
def test_guardian_is_reaped_while_foreign_stat_reads_are_denied(monkeypatch):
    """Device regression: sandboxed procfs denies foreign stat reads.

    A real guardian plus an injected unreadable foreign /proc entry must not
    block the empty-group observation; before the fix every is_empty() call
    raised PermissionError and the reaper skipped this owner forever,
    leaking one guardian per shell invocation (pids cgroup exhaustion).
    """
    owner = module.PosixProcessOwner()
    real_scandir = module.os.scandir
    real_read_bytes = Path.read_bytes

    class _ForeignEntry:
        name = "999999"
        path = "/proc/999999"

    class _ChainedEntries:
        def __init__(self, entries):
            self._entries = entries

        def __enter__(self):
            return self

        def __exit__(self, *exc_info):
            return False

        def __iter__(self):
            return iter(self._entries)

    def scandir_with_foreign(path):
        if path != "/proc":
            return real_scandir(path)
        return _ChainedEntries(list(real_scandir(path)) + [_ForeignEntry()])

    def read_bytes_unless_foreign(self):
        if str(self) == "/proc/999999/stat":
            raise PermissionError(13, "Permission denied (sandboxed procfs)")
        return real_read_bytes(self)

    monkeypatch.setattr(module.os, "scandir", scandir_with_foreign)
    monkeypatch.setattr(module.Path, "read_bytes", read_bytes_unless_foreign)
    try:
        deadline = time.monotonic() + 5
        while not owner.is_empty():
            if time.monotonic() >= deadline:
                pytest.fail("owner never became empty while foreign stat reads are denied")
            time.sleep(0.1)
    finally:
        owner.close()
