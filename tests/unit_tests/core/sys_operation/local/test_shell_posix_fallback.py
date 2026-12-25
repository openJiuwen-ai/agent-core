# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""POSIX shell resolution must work on sandboxed hosts without executable /bin/sh."""

import errno

import pytest

from openjiuwen.core.sys_operation.local import shell_operation as so
from openjiuwen.core.sys_operation.shell import ShellType


@pytest.fixture
def posix_without_shell(monkeypatch):
    monkeypatch.setattr(so, "_is_windows_host", lambda: False)
    monkeypatch.setattr(so, "_posix_shell_candidates", lambda name: [])
    monkeypatch.setattr(so.os.path, "exists", lambda path: True)
    monkeypatch.setattr(so.os, "access", lambda path, mode: False)
    return so


@pytest.fixture
def posix_with_sh(monkeypatch):
    monkeypatch.setattr(so, "_is_windows_host", lambda: False)

    def candidates(name):
        return ["/data/app/bin/sh"] if name == "sh" else []

    monkeypatch.setattr(so, "_posix_shell_candidates", candidates)
    return so


def test_auto_uses_direct_argv_when_shell_unavailable(posix_without_shell):
    plans = posix_without_shell._posix_shell_plan("echo ok", ShellType.AUTO)

    assert plans == ((['echo', 'ok'], False, 'direct'),)


@pytest.mark.parametrize(
    "command",
    [
        "echo ok | grep ok",
        "echo ok > out.txt",
        "cd /tmp && ls",
        "FOO=bar echo ok",
        "echo $HOME",
        "cd /tmp",
    ],
)
def test_auto_rejects_shell_syntax_when_no_shell(posix_without_shell, command):
    with pytest.raises(Exception) as exc_info:
        posix_without_shell._posix_shell_plan(command, ShellType.AUTO)

    message = str(exc_info.value)
    assert "No executable POSIX shell" in message
    assert "executable=false" in message


def test_auto_prefers_executable_sh_candidate(posix_with_sh):
    plans = posix_with_sh._posix_shell_plan("echo ok", ShellType.AUTO)

    assert plans[0] == (["/data/app/bin/sh", "-c", "echo ok"], False, "sh")
    assert plans[-1] == (["echo", "ok"], False, "direct")


def test_auto_keeps_direct_plan_after_shell_candidates(posix_with_sh):
    plans = posix_with_sh._posix_shell_plan("echo ok", ShellType.AUTO)

    assert [plan[2] for plan in plans] == ["sh", "direct"]


def test_explicit_sh_does_not_fall_back_to_direct(posix_without_shell):
    with pytest.raises(Exception) as exc_info:
        posix_without_shell._posix_shell_plan("echo ok", ShellType.SH)

    assert "No executable POSIX shell" in str(exc_info.value)


def test_resolve_execution_plan_returns_direct_for_simple_command(posix_without_shell):
    plan, use_shell, resolved_shell = so.ShellOperation._resolve_execution_plan("echo ok", ShellType.AUTO)

    assert plan == ["echo", "ok"]
    assert use_shell is False
    assert resolved_shell == "direct"


@pytest.mark.asyncio
async def test_create_subprocess_rotates_on_eacces(monkeypatch, tmp_path, posix_with_sh):
    op = object.__new__(so.ShellOperation)
    calls = []
    fake_process = object()

    async def fake_create_process(factory, *args, **kwargs):
        calls.append(args[0] if args else None)
        if len(calls) == 1:
            raise PermissionError(errno.EACCES, "denied", args[0])
        return fake_process

    monkeypatch.setattr(so, "create_process", fake_create_process)
    monkeypatch.setattr(
        so.ShellOperation,
        "_resolve_execution_plans",
        lambda self, command, shell_type: (
            (["/data/app/bin/sh", "-c", command], False, "sh"),
            (["/bin/bash", "-lc", command], False, "bash"),
        ),
    )

    process, resolved = await op._create_subprocess(
        "echo ok", tmp_path, {}, shell_type=ShellType.AUTO
    )

    assert process is fake_process
    assert resolved == "bash"
    assert calls == ["/data/app/bin/sh", "/bin/bash"]


@pytest.mark.asyncio
async def test_create_subprocess_does_not_use_shell_on_posix(monkeypatch, tmp_path, posix_with_sh):
    op = object.__new__(so.ShellOperation)
    factories = []

    async def fake_create_process(factory, *args, **kwargs):
        factories.append(factory)
        return object()

    monkeypatch.setattr(so, "create_process", fake_create_process)

    await op._create_subprocess("echo ok", tmp_path, {}, shell_type=ShellType.AUTO)

    assert factories == [so.asyncio.create_subprocess_exec]


def test_wrap_command_with_buffering_prefixes_argv_on_linux(monkeypatch):
    op = object.__new__(so.ShellOperation)
    monkeypatch.setattr(so.platform, "system", lambda: "Linux")
    monkeypatch.setattr(so.shutil, "which", lambda name: "/usr/bin/stdbuf" if name == "stdbuf" else None)

    wrapped = op._wrap_command_with_buffering(["/bin/sh", "-c", "echo ok"])

    assert wrapped == ["/usr/bin/stdbuf", "-oL", "-eL", "/bin/sh", "-c", "echo ok"]


def test_wrap_command_with_buffering_leaves_argv_when_stdbuf_missing(monkeypatch):
    op = object.__new__(so.ShellOperation)
    monkeypatch.setattr(so.platform, "system", lambda: "Linux")
    monkeypatch.setattr(so.shutil, "which", lambda name: None)

    argv = ["/bin/sh", "-c", "echo ok"]
    assert op._wrap_command_with_buffering(argv) == argv


def test_wrap_command_with_buffering_prefixes_argv_on_darwin(monkeypatch):
    op = object.__new__(so.ShellOperation)
    monkeypatch.setattr(so.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(so.shutil, "which", lambda name: "/usr/bin/script" if name == "script" else None)

    wrapped = op._wrap_command_with_buffering(["/bin/sh", "-c", "echo ok"])

    assert wrapped == ["/usr/bin/script", "-q", "/dev/null", "/bin/sh", "-c", "echo ok"]


@pytest.mark.asyncio
async def test_create_subprocess_rotates_from_shell_to_direct_argv(monkeypatch, tmp_path, posix_with_sh):
    op = object.__new__(so.ShellOperation)
    calls = []

    async def fake_create_process(factory, *args, **kwargs):
        calls.append(args[0] if args else None)
        if len(calls) == 1:
            raise PermissionError(errno.EACCES, "denied", args[0])
        return "process"

    monkeypatch.setattr(so, "create_process", fake_create_process)

    process, resolved = await op._create_subprocess(
        "echo ok", tmp_path, {}, shell_type=ShellType.AUTO
    )

    assert process == "process"
    assert resolved == "direct"
    assert calls == ["/data/app/bin/sh", "echo"]
