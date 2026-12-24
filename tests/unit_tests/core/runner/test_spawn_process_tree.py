#!/usr/bin/env python
# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

"""The force paths of a spawned agent handle end every process the agent started."""

import asyncio
import os
import signal
import sys
from typing import Any, Optional

import pytest

from openjiuwen.core.runner.spawn import process_manager
from openjiuwen.core.runner.spawn.process_manager import (
    PosixProcessGroup,
    ProcessTreeOwner,
    SpawnedProcessHandle,
    WindowsProcessJobTree,
)
from tests.unit_tests.core.runner.process_tree_support import kill_if_running, process_is_running

# Starts a long-lived grandchild, reports its PID and keeps running.
_TREE_SCRIPT = (
    "import subprocess, sys, time\n"
    "grandchild = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
    "print(grandchild.pid, flush=True)\n"
    "time.sleep(120)\n"
)
# Same tree, but the grandchild ignores SIGTERM once it reports being ready and needs the forced kill.
_STUBBORN_TREE_SCRIPT = (
    "import subprocess, sys, time\n"
    "grandchild = subprocess.Popen(\n"
    "    [sys.executable, '-c', "
    "'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
    "print(\"ready\", flush=True); time.sleep(120)']\n"
    ")\n"
    "print(grandchild.pid, flush=True)\n"
    "time.sleep(120)\n"
)
# Starts a grandchild without inherited pipes and exits right away, leaving it behind.
_EXITING_TREE_SCRIPT = (
    "import subprocess, sys\n"
    "grandchild = subprocess.Popen(\n"
    "    [sys.executable, '-c', 'import time; time.sleep(120)'],\n"
    "    stdin=subprocess.DEVNULL,\n"
    "    stdout=subprocess.DEVNULL,\n"
    "    stderr=subprocess.DEVNULL,\n"
    ")\n"
    "print(grandchild.pid, flush=True)\n"
)


async def _spawn_tree(script: str, *, wait_for_ready: bool = False) -> tuple[SpawnedProcessHandle, int]:
    """Start a process tree through the same options and owner the spawner uses."""
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        script,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        **process_manager._subprocess_tree_kwargs(),
    )
    handle = SpawnedProcessHandle(process_id="tree_under_test", process=process)
    handle._process_tree = process_manager._adopt_process_tree(process)
    try:
        grandchild_pid = int((await asyncio.wait_for(process.stdout.readline(), timeout=30)).decode())
        if wait_for_ready:
            assert (await asyncio.wait_for(process.stdout.readline(), timeout=30)).strip() == b"ready"
    except BaseException:
        # A failed handshake must not leave the started tree behind.
        await handle.force_kill()
        raise
    return handle, grandchild_pid


class _RecordingTree:
    """Forward every call to the real owner while recording the signals it received."""

    def __init__(self, tree: ProcessTreeOwner) -> None:
        self._tree = tree
        self.signals: list[int] = []

    def signal(self, sig: int) -> None:
        self.signals.append(sig)
        self._tree.signal(sig)

    def has_live_members(self) -> bool:
        return self._tree.has_live_members()

    def release(self) -> None:
        self._tree.release()


class _FakeStdin:
    def write(self, data: bytes) -> None:
        return None

    def close(self) -> None:
        return None

    async def drain(self) -> None:
        return None


class _FakeProcess:
    """Minimal stand-in for ``asyncio.subprocess.Process`` that records how it was signalled."""

    def __init__(self, pid: int = 4242) -> None:
        self.pid = pid
        self.returncode: Optional[int] = None
        self.stdin = _FakeStdin()
        self.stdout = None
        self.stderr = None
        self.signals: list[str] = []

    def kill(self) -> None:
        self.signals.append("kill")
        self.returncode = -9

    def terminate(self) -> None:
        self.signals.append("terminate")
        self.returncode = -15

    async def wait(self) -> int:
        self.returncode = self.returncode if self.returncode is not None else 0
        return self.returncode


class _FakeJob:
    """Minimal stand-in for the Windows Job Object that ends its member when closed.

    Like a real handle that is gone, it refuses to be closed twice and to be queried
    once closed, so a second close or a late query shows up as a failure.
    """

    instances: list["_FakeJob"] = []
    fail_attach: bool = False
    member: Optional[_FakeProcess] = None

    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []
        self.closed = False
        _FakeJob.instances.append(self)

    @staticmethod
    def spawn_options() -> dict[str, Any]:
        return {"creationflags": 0x08000004}

    def attach(self, pid: int) -> None:
        self.calls.append(("attach", pid))
        if _FakeJob.fail_attach:
            raise OSError("job assignment refused")

    def start(self) -> None:
        self.calls.append(("start",))

    def is_empty(self) -> bool:
        self.calls.append(("is_empty",))
        if self.closed:
            raise OSError("job handle is already closed")
        return False

    def close(self) -> None:
        self.calls.append(("close",))
        if self.closed:
            raise OSError("job handle is already closed")
        self.closed = True
        if _FakeJob.member is not None:
            _FakeJob.member.returncode = 1


def _use_windows_job(monkeypatch: pytest.MonkeyPatch, member: _FakeProcess) -> list[_FakeJob]:
    _FakeJob.instances.clear()
    _FakeJob.fail_attach = False
    _FakeJob.member = member
    monkeypatch.setattr(process_manager, "_running_on_windows", lambda: True)
    monkeypatch.setattr(process_manager, "_windows_job_type", lambda: _FakeJob)
    return _FakeJob.instances


async def _spawn_fake_process(
    monkeypatch: pytest.MonkeyPatch,
    process: _FakeProcess,
) -> tuple[SpawnedProcessHandle, dict[str, Any]]:
    captured: dict[str, Any] = {}

    async def fake_create_subprocess_exec(*cmd: str, **kwargs: Any) -> _FakeProcess:
        captured["kwargs"] = kwargs
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create_subprocess_exec)
    handle = await process_manager.spawn_process({"agent_module": "m"}, {"query": "q"})
    return handle, captured["kwargs"]


class _UnsignalableTree:
    """Tree owner whose group cannot be signalled with the given error."""

    def __init__(self, error: OSError) -> None:
        self._error = error
        self.released = False

    def signal(self, sig: int) -> None:
        raise self._error

    def has_live_members(self) -> bool:
        return True

    def release(self) -> None:
        self.released = True


class _UninspectableTree:
    """Tree owner that ends its process but cannot tell whether members are left."""

    def __init__(self, process: _FakeProcess) -> None:
        self._process = process

    def signal(self, sig: int) -> None:
        self._process.returncode = -9

    def has_live_members(self) -> bool:
        raise OSError("procfs is unavailable")

    def release(self) -> None:
        return None


class _ReleasingTree:
    """Tree owner that is dropped by another coroutine while it is still being polled."""

    def __init__(self, handle: SpawnedProcessHandle) -> None:
        self._handle = handle
        self.polls = 0

    def signal(self, sig: int) -> None:
        self._handle.process.returncode = -9

    def has_live_members(self) -> bool:
        self.polls += 1
        self._handle._release_process_tree()
        return self.polls < 2

    def release(self) -> None:
        return None


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")
class TestForcePathsEndProcessTree:
    async def test_force_kill_ends_grandchild(self):
        handle, grandchild_pid = await _spawn_tree(_TREE_SCRIPT)
        try:
            assert process_is_running(grandchild_pid)
            assert os.getpgid(grandchild_pid) == handle.pid

            await handle.force_kill()

            assert not handle.is_alive
            assert not process_is_running(grandchild_pid)
            assert handle._process_tree is None
        finally:
            kill_if_running(grandchild_pid)
            if handle.is_alive:
                await handle.force_kill()

    async def test_shutdown_timeout_ends_grandchild(self):
        handle, grandchild_pid = await _spawn_tree(_TREE_SCRIPT)
        try:
            assert await handle.shutdown(timeout=0.5) is False

            assert not handle.is_alive
            assert not process_is_running(grandchild_pid)
        finally:
            kill_if_running(grandchild_pid)
            if handle.is_alive:
                await handle.force_kill()

    async def test_grandchild_ignoring_sigterm_gets_the_forced_kill(self, monkeypatch):
        monkeypatch.setattr(process_manager, "_TERMINATE_TIMEOUT", 0.5)
        handle, grandchild_pid = await _spawn_tree(_STUBBORN_TREE_SCRIPT, wait_for_ready=True)
        recording_tree = _RecordingTree(handle._process_tree)
        handle._process_tree = recording_tree
        try:
            assert await handle._force_terminate() is False

            assert recording_tree.signals == [signal.SIGTERM, signal.SIGKILL]
            assert not handle.is_alive
            assert not process_is_running(grandchild_pid)
        finally:
            kill_if_running(grandchild_pid)
            if handle.is_alive:
                await handle.force_kill()

    async def test_process_group_reports_live_members(self):
        handle, grandchild_pid = await _spawn_tree(_TREE_SCRIPT)
        group = handle._process_tree
        assert isinstance(group, PosixProcessGroup)
        try:
            assert group.has_live_members() is True

            await handle.force_kill()

            assert group.has_live_members() is False
        finally:
            kill_if_running(grandchild_pid)
            if handle.is_alive:
                await handle.force_kill()

    async def test_completion_releases_process_group(self):
        handle, grandchild_pid = await _spawn_tree(_EXITING_TREE_SCRIPT)
        try:
            assert await handle.wait_for_completion() == 0

            assert handle._process_tree is None
        finally:
            kill_if_running(grandchild_pid)


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")
class TestPosixSpawnOptions:
    async def test_spawn_process_starts_agent_in_own_process_group(self, monkeypatch):
        handle, kwargs = await _spawn_fake_process(monkeypatch, _FakeProcess(pid=4242))

        assert kwargs["start_new_session"] is True
        assert isinstance(handle._process_tree, PosixProcessGroup)
        assert handle._process_tree._pgid == 4242

    async def test_disabled_tree_ownership_keeps_the_agent_process_alone(self, monkeypatch):
        monkeypatch.setenv("JW_START_NEW_SESSION", "0")
        process = _FakeProcess(pid=4242)
        handle, kwargs = await _spawn_fake_process(monkeypatch, process)

        assert "start_new_session" not in kwargs
        assert handle._process_tree is None

        await handle.force_kill()

        assert process.signals == ["kill"]
        assert not handle.is_alive


@pytest.mark.asyncio
class TestWindowsJobObject:
    async def test_spawn_process_adopts_job_before_agent_runs(self, monkeypatch):
        member = _FakeProcess(pid=4242)
        jobs = _use_windows_job(monkeypatch, member)
        handle, kwargs = await _spawn_fake_process(monkeypatch, member)

        assert kwargs["creationflags"] == 0x08000004
        assert "start_new_session" not in kwargs
        assert isinstance(handle._process_tree, WindowsProcessJobTree)
        assert len(jobs) == 1
        assert jobs[0].calls == [("attach", 4242), ("start",)]

    async def test_force_kill_closes_job_with_the_agent(self, monkeypatch):
        member = _FakeProcess(pid=4242)
        jobs = _use_windows_job(monkeypatch, member)
        handle, _ = await _spawn_fake_process(monkeypatch, member)

        await handle.force_kill()

        assert not handle.is_alive
        assert handle._process_tree is None
        assert jobs[0].closed is True
        # The job is closed once and never queried again.
        assert jobs[0].calls == [("attach", 4242), ("start",), ("close",)]

    async def test_forced_terminate_closes_job_once(self, monkeypatch):
        member = _FakeProcess(pid=4242)
        jobs = _use_windows_job(monkeypatch, member)
        handle, _ = await _spawn_fake_process(monkeypatch, member)

        assert await handle._force_terminate() is False

        assert not handle.is_alive
        assert handle._process_tree is None
        assert jobs[0].calls == [("attach", 4242), ("start",), ("close",)]

    async def test_completion_releases_job(self, monkeypatch):
        member = _FakeProcess(pid=4242)
        jobs = _use_windows_job(monkeypatch, member)
        handle, _ = await _spawn_fake_process(monkeypatch, member)

        assert await handle.wait_for_completion() == 0

        assert handle._process_tree is None
        assert jobs[0].closed is True
        assert jobs[0].calls == [("attach", 4242), ("start",), ("close",)]

    async def test_refused_job_assignment_kills_suspended_agent(self, monkeypatch):
        member = _FakeProcess(pid=4242)
        jobs = _use_windows_job(monkeypatch, member)
        _FakeJob.fail_attach = True

        with pytest.raises(OSError, match="job assignment refused"):
            await _spawn_fake_process(monkeypatch, member)

        assert member.signals == ["kill"]
        assert jobs[0].closed is True
        assert jobs[0].calls == [("attach", 4242), ("close",)]


@pytest.mark.asyncio
class TestSignalFallbacks:
    async def test_unsignalable_tree_falls_back_to_agent_process(self):
        process = _FakeProcess()
        handle = SpawnedProcessHandle(process_id="fallback", process=process)
        handle._process_tree = _UnsignalableTree(PermissionError("group not signalable"))

        handle._signal_process_tree(signal.SIGTERM)

        assert process.signals == ["terminate"]

        handle._signal_process_tree(process_manager._KILL_SIGNAL)

        assert process.signals == ["terminate", "kill"]

    async def test_vanished_tree_reports_already_terminated(self):
        handle = SpawnedProcessHandle(process_id="vanished", process=_FakeProcess())
        tree = _UnsignalableTree(ProcessLookupError("group is gone"))
        handle._process_tree = tree

        await handle.force_kill()

        assert tree.released is True
        assert handle._process_tree is None

    async def test_uninspectable_tree_does_not_block_the_kill(self):
        process = _FakeProcess()
        handle = SpawnedProcessHandle(process_id="uninspectable", process=process)
        handle._process_tree = _UninspectableTree(process)

        await handle.force_kill()

        assert not handle.is_alive
        assert handle._process_tree is None

    async def test_tree_dropped_between_polls_does_not_break_the_kill(self):
        process = _FakeProcess()
        handle = SpawnedProcessHandle(process_id="concurrent", process=process)
        tree = _ReleasingTree(handle)
        handle._process_tree = tree

        await handle.force_kill()

        assert tree.polls == 2
        assert not handle.is_alive
        assert handle._process_tree is None
