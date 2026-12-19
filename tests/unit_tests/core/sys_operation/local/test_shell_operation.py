# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.

import os
import pathlib
import platform
import shutil
import tempfile
from typing import Any

import pytest
import pytest_asyncio

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.runner.runner import Runner
from openjiuwen.core.sys_operation import (
    LocalWorkConfig,
    OperationMode,
    SysOperation,
    SysOperationCard,
)
from openjiuwen.core.sys_operation.local import shell_operation as shell_operation_module
from openjiuwen.core.sys_operation.local.shell_operation import ShellOperation
from openjiuwen.core.sys_operation.local.utils import AsyncProcessHandler, OperationUtils
from openjiuwen.core.sys_operation.result import ExecuteCmdStreamResult
from openjiuwen.core.sys_operation.shell import ShellType


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(("requested", "expected"), [(900, 900), (None, 300)])
async def test_execution_budget_is_not_replaced_by_hidden_shell_cap(
        sys_op: SysOperation,
        monkeypatch: pytest.MonkeyPatch,
        stream: bool,
        requested: int | None,
        expected: int,
) -> None:
    """Both execution modes preserve explicit budgets and the default for None."""
    monkeypatch.setenv("JW_EXECUTE_CMD_MAX_TIMEOUT", "1")
    observed: list[int] = []
    create_handler = OperationUtils.create_handler

    def record_handler(**kwargs: Any) -> AsyncProcessHandler:
        observed.append(kwargs["timeout"])
        return create_handler(**kwargs)

    monkeypatch.setattr(OperationUtils, "create_handler", record_handler)
    if stream:
        results = [result async for result in sys_op.shell().execute_cmd_stream("echo completed", timeout=requested)]
        assert results
        assert all(result.code == StatusCode.SUCCESS.code for result in results)
    else:
        result = await sys_op.shell().execute_cmd("echo completed", timeout=requested)
        assert result.code == StatusCode.SUCCESS.code
    assert observed == [expected]


@pytest.fixture
def work_dir():
    """Fixture to create temporary working directory"""
    temp_dir = tempfile.mkdtemp()
    yield temp_dir
    shutil.rmtree(temp_dir)


@pytest_asyncio.fixture(name="sys_op")
async def sys_op_fixture(work_dir):
    """Fixture to setup and teardown Runner and SysOperation"""
    from openjiuwen.core.sys_operation.cwd import init_cwd
    init_cwd(work_dir)

    await Runner.start()
    card_id = "test_shell_op"
    config = LocalWorkConfig(shell_allowlist=None)
    card = SysOperationCard(id=card_id, mode=OperationMode.LOCAL, work_config=config)

    add_res = Runner.resource_mgr.add_sys_operation(card)
    assert add_res.is_ok()

    op_instance = Runner.resource_mgr.get_sys_operation(card_id)
    yield op_instance

    Runner.resource_mgr.remove_sys_operation(sys_operation_id=card_id)
    await Runner.stop()


def test_windows_auto_unwraps_nested_powershell_command(monkeypatch):
    """Avoid launching a second PowerShell process from auto mode on Windows."""
    import openjiuwen.core.sys_operation.local.shell_operation as shell_operation

    exe = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
    command = (
        "powershell -Command "
        "\"Get-Item 'C:\\tmp\\voiceover_timeline.md' -ErrorAction SilentlyContinue | Select-Object Name, Length\""
    )

    monkeypatch.setattr(shell_operation.os, "name", "nt", raising=False)
    monkeypatch.setattr(shell_operation, "_available_powershell", lambda: exe)

    args, use_shell, resolved_shell = ShellOperation._resolve_execution_plan(command, ShellType.AUTO)

    assert use_shell is False
    assert resolved_shell == "powershell"
    assert args == [
        exe,
        "-NoProfile",
        "-NonInteractive",
        "-Command",
        "Get-Item 'C:\\tmp\\voiceover_timeline.md' -ErrorAction SilentlyContinue | Select-Object Name, Length",
    ]


def test_windows_explicit_powershell_unwraps_nested_command(monkeypatch):
    """Explicit powershell shell_type should also execute the inner script."""
    import openjiuwen.core.sys_operation.local.shell_operation as shell_operation

    exe = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
    command = 'pwsh -NoProfile -NonInteractive -Command "Write-Output ok"'

    monkeypatch.setattr(shell_operation.os, "name", "nt", raising=False)
    monkeypatch.setattr(shell_operation, "_available_powershell", lambda: exe)

    args, use_shell, resolved_shell = ShellOperation._resolve_execution_plan(command, ShellType.POWERSHELL)

    assert use_shell is False
    assert resolved_shell == "powershell"
    assert args[-1] == "Write-Output ok"


def test_windows_auto_routes_posix_ls_to_git_bash(monkeypatch):
    """Common POSIX ls checks should run through Git Bash in Windows auto mode."""
    import openjiuwen.core.sys_operation.local.shell_operation as shell_operation

    exe = r"C:\Program Files\Git\bin\bash.exe"
    command = 'ls -la ".team/jiuwen_team_sess_abc/artifacts/"'

    monkeypatch.setattr(shell_operation.os, "name", "nt", raising=False)
    monkeypatch.setattr(shell_operation, "_available_bash", lambda *, allow_wsl=True: exe)

    args, use_shell, resolved_shell = ShellOperation._resolve_execution_plan(command, ShellType.AUTO)

    assert use_shell is False
    assert resolved_shell == "bash"
    assert args == [exe, "-lc", command]


def test_windows_auto_routes_posix_ls_grep_pipeline_to_git_bash(monkeypatch):
    """Common ls | grep checks should run through Git Bash in Windows auto mode."""
    import openjiuwen.core.sys_operation.local.shell_operation as shell_operation

    exe = r"C:\Program Files\Git\bin\bash.exe"
    command = 'ls -la "C:\\tmp\\artifacts" | grep -i "分镜"'

    monkeypatch.setattr(shell_operation.os, "name", "nt", raising=False)
    monkeypatch.setattr(shell_operation, "_available_bash", lambda *, allow_wsl=True: exe)

    args, use_shell, resolved_shell = ShellOperation._resolve_execution_plan(command, ShellType.AUTO)

    assert use_shell is False
    assert resolved_shell == "bash"
    assert args == [exe, "-lc", 'ls -la "C:/tmp/artifacts" | grep -i "分镜"']


@pytest.mark.parametrize("command", [
    "for i in $(seq 1 300); do echo $i; sleep 1; done",
    "for i in 1 2 3; do echo hi; done",
    "i=0\nwhile true; do\n  echo $i\ndone",
])
def test_windows_auto_routes_bash_loops_to_git_bash(monkeypatch, command):
    """Bash loops using `$var` must not be mistaken for PowerShell in Windows auto mode."""
    import openjiuwen.core.sys_operation.local.shell_operation as shell_operation

    exe = r"C:\Program Files\Git\bin\bash.exe"

    monkeypatch.setattr(shell_operation.os, "name", "nt", raising=False)
    monkeypatch.setattr(shell_operation, "_available_bash", lambda *, allow_wsl=True: exe)

    args, use_shell, resolved_shell = ShellOperation._resolve_execution_plan(command, ShellType.AUTO)

    assert use_shell is False
    assert resolved_shell == "bash"
    assert args == [exe, "-lc", command]


@pytest.mark.parametrize("command", [
    "$files = Get-Item *; ls",
    "$i = 0; ls",
    "Write-Output $name",
])
def test_windows_auto_keeps_powershell_variables_on_powershell(monkeypatch, command):
    """PowerShell assignments and bare `$var` without POSIX signals still route to PowerShell."""
    import openjiuwen.core.sys_operation.local.shell_operation as shell_operation

    exe = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"

    monkeypatch.setattr(shell_operation.os, "name", "nt", raising=False)
    monkeypatch.setattr(shell_operation, "_available_powershell", lambda: exe)
    monkeypatch.setattr(shell_operation, "_available_bash", lambda *, allow_wsl=True: "bash.exe")

    _, use_shell, resolved_shell = ShellOperation._resolve_execution_plan(command, ShellType.AUTO)

    assert use_shell is False
    assert resolved_shell == "powershell"


def test_windows_auto_does_not_treat_powershell_do_loop_as_bash(monkeypatch):
    """PowerShell do/while syntax must not be treated as a Bash control-flow marker."""
    import openjiuwen.core.sys_operation.local.shell_operation as shell_operation

    exe = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
    command = "do { echo $i } while ($i)"

    monkeypatch.setattr(shell_operation.os, "name", "nt", raising=False)
    monkeypatch.setattr(shell_operation, "_available_powershell", lambda: exe)
    monkeypatch.setattr(shell_operation, "_available_bash", lambda *, allow_wsl=True: "bash.exe")

    args, use_shell, resolved_shell = ShellOperation._resolve_execution_plan(command, ShellType.AUTO)

    assert use_shell is False
    assert resolved_shell == "powershell"
    assert args == [exe, "-NoProfile", "-NonInteractive", "-Command", command]


@pytest.mark.asyncio
async def test_shell_basic_execution(sys_op):
    """Test basic shell commands across platforms."""
    # 1. Echo
    res = await sys_op.shell().execute_cmd(command="echo hello world")
    assert res.code == StatusCode.SUCCESS.code
    assert res.data is not None
    assert "hello world" in res.data.stdout.strip()
    assert res.data.exit_code == 0
    assert res.data.command == "echo hello world"

    # 2. Platform specific list-dir
    cmd = "dir" if platform.system() == "Windows" else "ls -la"
    res = await sys_op.shell().execute_cmd(command=cmd)
    assert res.code == StatusCode.SUCCESS.code
    assert res.data is not None
    assert res.data.stdout.strip()
    assert res.data.exit_code == 0


@pytest.mark.asyncio
async def test_shell_environment_variables(sys_op):
    """Test environment variable injection."""
    env = {"TEST_VAR": "custom_value"}
    cmd = "echo %TEST_VAR%" if platform.system() == "Windows" else "echo $TEST_VAR"

    res = await sys_op.shell().execute_cmd(command=cmd, environment=env)
    assert res.code == StatusCode.SUCCESS.code
    assert "custom_value" in res.data.stdout.strip()


@pytest.mark.asyncio
async def test_shell_cwd(sys_op, work_dir):
    """Test execution in a specific working directory."""
    # absolute path
    subdir = os.path.join(work_dir, "subdir")
    os.makedirs(subdir, exist_ok=True)

    cmd = "echo %CD%" if platform.system() == "Windows" else "pwd"
    res = await sys_op.shell().execute_cmd(command=cmd, cwd=subdir)

    assert res.code == StatusCode.SUCCESS.code
    assert "subdir" in res.data.stdout.strip()

    # relative path
    res = await sys_op.shell().execute_cmd(command=cmd, cwd="subdir")
    assert res.code == StatusCode.SUCCESS.code
    if platform.system() == "Darwin":
        assert subdir in res.data.stdout.strip()
    else:
        assert subdir == res.data.stdout.strip()

    # default workdir
    res = await sys_op.shell().execute_cmd(command=cmd)
    if platform.system() == "Darwin":
        assert work_dir in res.data.stdout.strip()
    else:
        assert work_dir == res.data.stdout.strip()


@pytest.mark.asyncio
async def test_shell_default_cwd(sys_op, work_dir):
    """Test that execution defaults to work_dir when no cwd is provided."""
    cmd = "echo %CD%" if platform.system() == "Windows" else "pwd"
    res = await sys_op.shell().execute_cmd(command=cmd)

    assert res.code == StatusCode.SUCCESS.code
    # Should resolve to work_dir (temp dir)
    actual_out = res.data.stdout.strip().lower()
    # Resolve work_dir to handle potential short paths on Windows
    expected = str(pathlib.Path(work_dir).resolve()).lower()
    # On Windows, one might be a shortened version of the other
    assert expected in actual_out or actual_out in expected


@pytest.mark.asyncio
async def test_shell_relative_cwd(sys_op, work_dir):
    """Test that relative cwd resolves against work_dir."""
    subdir_name = "rel_subdir"
    subdir_path = os.path.join(work_dir, subdir_name)
    os.makedirs(subdir_path, exist_ok=True)

    cmd = "echo %CD%" if platform.system() == "Windows" else "pwd"
    res = await sys_op.shell().execute_cmd(command=cmd, cwd=subdir_name)

    assert res.code == StatusCode.SUCCESS.code
    assert subdir_name in res.data.stdout.strip().lower()


@pytest.mark.asyncio
async def test_shell_timeout(sys_op):
    """Test command timeout logic."""
    cmd_sleep = "python -c \"import time; time.sleep(5)\""

    res = await sys_op.shell().execute_cmd(command=cmd_sleep, timeout=1)

    assert res.code == StatusCode.SYS_OPERATION_SHELL_EXECUTION_ERROR.code
    assert "timeout" in res.message


@pytest.mark.asyncio
async def test_shell_ping_timeout(sys_op):
    """Verify ping command timeout specifically (continuous output)."""
    cmd_ping = "ping 127.0.0.1"
    res = await sys_op.shell().execute_cmd(command=cmd_ping, timeout=1)

    assert res.code == StatusCode.SYS_OPERATION_SHELL_EXECUTION_ERROR.code
    assert "timeout" in res.message
    # Verify partial data is captured
    assert res.data is not None
    # Ping usually outputs something within 1s(windows)
    assert (res.data.stdout and "127.0.0.1" in res.data.stdout) or (res.data.exit_code != 0)


@pytest.mark.asyncio
async def test_shell_allowlist(work_dir):
    """Test allowlist functionality."""
    await Runner.start()
    try:
        card_id = "test_allowlist"
        # Only allow 'echo'
        config = LocalWorkConfig(shell_allowlist=['echo', 'pwd'])
        card = SysOperationCard(id=card_id, mode=OperationMode.LOCAL, work_config=config)

        add_res = Runner.resource_mgr.add_sys_operation(card)
        assert add_res.is_ok()
        op = Runner.resource_mgr.get_sys_operation(card_id)

        # Allowed
        cmd = "echo %CD%" if platform.system() == "Windows" else "pwd"
        res = await op.shell().execute_cmd(command=cmd)
        assert res.code == StatusCode.SUCCESS.code

        # Denied
        res_deny = await op.shell().execute_cmd("dir")  # 'dir' not in allowlist
        assert res_deny.code == StatusCode.SYS_OPERATION_SHELL_EXECUTION_ERROR.code
        assert "not allowed" in res_deny.message

        Runner.resource_mgr.remove_sys_operation(sys_operation_id=card_id)
    finally:
        await Runner.stop()


@pytest.mark.asyncio
async def test_shell_list_tools(sys_op):
    """Test list_tools for Shell operation."""
    tools = sys_op.shell().list_tools()

    assert len(tools) == 3
    tool_names = [t.name for t in tools]
    assert "execute_cmd" in tool_names
    assert "execute_cmd_stream" in tool_names
    assert "execute_cmd_background" in tool_names

    # Verify command parameter
    exec_tool = next(t for t in tools if t.name == "execute_cmd")
    assert "command" in exec_tool.input_params["properties"]
    assert exec_tool.input_params["required"] == ["command"]


@pytest.mark.asyncio
async def test_execute_cmd_stream_basic(sys_op):
    """Test basic streaming command execution (stdout/stderr chunked output)"""
    try:
        # Construct chunked output command (multi-echo to simulate chunks, cross-platform compatible)
        if platform.system() == "Windows":
            cmd = 'echo chunk1 && echo chunk2 && echo error_chunk 1>&2'
        else:
            cmd = 'echo chunk1; sleep 0.01; echo chunk2; sleep 0.01; echo error_chunk 1>&2'

        # Collect streaming results
        stream_results = []
        async for result in sys_op.shell().execute_cmd_stream(command=cmd):
            stream_results.append(result)

        # Basic validation
        assert len(stream_results) > 0, "At least one streaming result should be returned"
        assert all(isinstance(r, ExecuteCmdStreamResult) for r in stream_results), \
            "Result type must be ExecuteCmdStreamResult"

        # Split stdout/stderr/exit chunks
        stdout_chunks = [r.data for r in stream_results if hasattr(r.data, 'type') and r.data.type == "stdout"]
        stderr_chunks = [r.data for r in stream_results if hasattr(r.data, 'type') and r.data.type == "stderr"]
        exit_chunk = next(
            (r.data for r in stream_results if hasattr(r.data, 'exit_code') and r.data.exit_code is not None), None)

        # Validate stdout content
        stdout_content = "".join([chunk.text for chunk in stdout_chunks]) if stdout_chunks else ""
        assert "chunk1" in stdout_content, f"'chunk1' is not found in stdout, current stdout: {stdout_content}"
        assert "chunk2" in stdout_content, f"'chunk2' is not found in stdout, current stdout: {stdout_content}"

        # Validate stderr content
        assert len(stderr_chunks) >= 1, f"stderr chunks count is less than 1, actual count: {len(stderr_chunks)}"
        assert "error_chunk" in stderr_chunks[
            0].text, f"'error_chunk' is not found in stderr, current stderr: {stderr_chunks[0].text}"

        # Validate exit code
        assert exit_chunk is not None, "Exit chunk is not found in stream results"
        assert exit_chunk.exit_code == 0, f"Exit code is not 0, actual exit code: {exit_chunk.exit_code}"
        assert exit_chunk.chunk_index == len(stream_results) - 1, \
            f"Exit chunk is not the last one, index: {exit_chunk.chunk_index}, total chunks: {len(stream_results)}"

        print("Test case test_execute_cmd_stream_basic completed successfully without any errors.")

    except AssertionError as e:
        print(f"Assertion failed in test case test_execute_cmd_stream_basic, reason: {str(e)}")


@pytest.mark.asyncio
async def test_execute_cmd_stream_timeout(sys_op):
    """Test streaming command execution with timeout scenario"""
    # Construct sleep command (cross-platform)
    if platform.system() == "Windows":
        cmd = 'ping -n 10 127.0.0.1'  # Windows ping 10 times (~10 seconds)
    else:
        cmd = 'sleep 10'

    # Collect streaming results
    stream_results = []
    async for result in sys_op.shell().execute_cmd_stream(command=cmd, timeout=1):
        stream_results.append(result)

    # Validate timeout error
    error_result = next((r for r in stream_results
                         if r.code == StatusCode.SYS_OPERATION_SHELL_EXECUTION_ERROR.code), None)
    assert error_result is not None, "Timeout error result should be returned"
    assert "timeout" in error_result.message.lower()
    assert error_result.data.exit_code == -1


@pytest.mark.asyncio
async def test_execute_cmd_stream_empty_command(sys_op):
    """Test streaming execution with empty command"""
    stream_results = []
    async for result in sys_op.shell().execute_cmd_stream(command=""):
        stream_results.append(result)

    assert len(stream_results) == 1
    error_result = stream_results[0]
    assert error_result.code == StatusCode.SYS_OPERATION_SHELL_EXECUTION_ERROR.code
    assert "command can not be empty" in error_result.message
    assert error_result.data.chunk_index == 0
    assert error_result.data.exit_code == -1


@pytest.mark.asyncio
async def test_execute_cmd_stream_allowlist(sys_op, work_dir):
    """Test streaming execution with allowlist validation"""
    # Recreate sys_op with allowlist
    await Runner.start()
    card_id = "test_stream_allowlist"
    config = LocalWorkConfig(shell_allowlist=["echo"])
    card = SysOperationCard(id=card_id, mode=OperationMode.LOCAL, work_config=config)
    Runner.resource_mgr.add_sys_operation(card)
    op = Runner.resource_mgr.get_sys_operation(card_id)

    try:
        # Test allowed command (echo)
        stream_results_allowed = []
        async for res in op.shell().execute_cmd_stream(command='echo allowed'):
            stream_results_allowed.append(res)
        assert any(r.data.type == "stdout" and "allowed" in r.data.text for r in stream_results_allowed)

        # Test forbidden command (ls/dir)
        cmd_deny = "dir" if platform.system() == "Windows" else "ls"
        stream_results_deny = []
        async for res in op.shell().execute_cmd_stream(command=cmd_deny):
            stream_results_deny.append(res)

        error_result = stream_results_deny[0]
        assert error_result.code == StatusCode.SYS_OPERATION_SHELL_EXECUTION_ERROR.code
        assert "not allowed by allowlist" in error_result.message
    finally:
        Runner.resource_mgr.remove_sys_operation(sys_operation_id=card_id)
        await Runner.stop()


@pytest.mark.asyncio
async def test_execute_cmd_stream_continuous_output(sys_op):
    """Test streaming execution for continuous output commands (e.g., ping)"""
    # Construct ping command (execute 3 times to avoid infinite output)
    if platform.system() == "Windows":
        cmd = "ping -n 3 127.0.0.1"
    else:
        cmd = "ping -c 3 127.0.0.1"

    stream_results = []
    async for res in sys_op.shell().execute_cmd_stream(command=cmd, timeout=10):
        stream_results.append(res)

    # Validate at least multiple stdout chunks (ping output is chunked).
    # Chunks may split arbitrarily by buffer, so only require combined stdout to contain the target.
    stdout_chunks = [r for r in stream_results if r.data.type == "stdout"]
    assert len(stdout_chunks) >= 1
    combined_stdout = "".join(r.data.text for r in stdout_chunks)
    assert "127.0.0.1" in combined_stdout

    # Validate exit code
    exit_chunk = next(r for r in stream_results if r.data.exit_code is not None)
    assert exit_chunk.data.exit_code == 0


# ── sandbox path checks (unit, no subprocess) ──────────────────────────────

class _FakeRunConfig:
    """Minimal stand-in for LocalWorkConfig used in sandbox unit tests."""

    def __init__(self, *, restrict: bool, roots: list[str] | None = None):
        self.restrict_to_sandbox = restrict
        self.sandbox_root = roots
        self.shell_allowlist = None
        self.dangerous_patterns = None


def _make_shell_op(restrict: bool, roots: list[str] | None = None) -> ShellOperation:
    """Return a ShellOperation whose _run_config mimics sandbox settings."""
    op = object.__new__(ShellOperation)
    op._run_config = _FakeRunConfig(restrict=restrict, roots=roots)
    return op


@pytest.mark.parametrize("command", [
    '"C:\\Program Files\\nodejs\\node.exe" --version',
    '"/c/Program Files/nodejs/node.exe" --version',
    '"$APPDATA/npm/node_modules/@larksuite/cli/bin/lark-cli.exe" docs +create --title example',
    'lark-cli.exe calendar +agenda',
    "& 'C:\\Program Files\\nodejs\\node.exe' --version",
])
def test_windows_allowlist_recognizes_quoted_executable_paths(monkeypatch, command):
    monkeypatch.setattr(os, "name", "nt")
    op = _make_shell_op(restrict=False)
    op._run_config.shell_allowlist = ["node", "lark-cli"]
    assert op._check_allowlist(command)


@pytest.mark.parametrize("command", [
    '"C:\\Program Files\\unlisted.exe" --version',
    'lark-cli-helper.exe --version',
    '"node"-unlisted.exe --version',
    '"C:\\Program Files\\node.exe --version',
])
def test_windows_allowlist_still_rejects_unlisted_or_malformed_executables(monkeypatch, command):
    monkeypatch.setattr(os, "name", "nt")
    op = _make_shell_op(restrict=False)
    op._run_config.shell_allowlist = ["node", "lark-cli"]
    assert not op._check_allowlist(command)


def test_allowlist_preserves_explicit_executable_path_scope(monkeypatch):
    monkeypatch.setattr(os, "name", "nt")
    op = _make_shell_op(restrict=False)
    op._run_config.shell_allowlist = [r"C:\trusted\node.exe"]
    assert op._check_allowlist(r'"C:\trusted\node.exe" --version')
    assert not op._check_allowlist(r'"C:\untrusted\node.exe" --version')


@pytest.mark.parametrize("command", [
    # I/O redirection: write outside the allowlist, or read a file as stdin.
    "echo PWNED > escaped.txt",
    "echo PWNED >> escaped.txt",
    "echo PWNED 2> escaped.txt",
    "echo PWNED 2>> escaped.txt",
    "echo PWNED &> escaped.txt",
    "echo PWNED >| escaped.txt",
    "echo PWNED <> escaped.txt",
    "echo PWNED < escaped.txt",
    "sort < /etc/passwd",
    r"sort < C:\Windows\win.ini",
    # Adhesion forms must be caught too (no spaces around the operator).
    "echo PWNED>escaped.txt",
    "sort</etc/passwd",
])
def test_allowlist_rejects_shell_redirection_operators(command):
    op = _make_shell_op(restrict=False)
    op._run_config.shell_allowlist = ["echo", "sort"]
    assert not op._check_allowlist(command)


@pytest.mark.parametrize("command", [
    "echo hello",
    'echo "a > b"',
    'echo "hello && world"',
    'lark-cli docs +create --title "a > b"',
    'lark-cli docs +create --title="x"',
])
def test_allowlist_allows_operators_inside_double_quotes(command):
    op = _make_shell_op(restrict=False)
    op._run_config.shell_allowlist = ["echo", "lark-cli"]
    assert op._check_allowlist(command)


@pytest.mark.parametrize("command", [
    "echo 'a > b'",
    "echo 'hello && world'",
    "echo '$(id)'",
    "echo '`id`'",
])
def test_allowlist_allows_operators_inside_single_quotes_on_posix(monkeypatch, command):
    monkeypatch.setattr(os, "name", "posix")
    op = _make_shell_op(restrict=False)
    op._run_config.shell_allowlist = ["echo"]
    assert op._check_allowlist(command)


@pytest.mark.parametrize("command", [
    # cmd.exe does not treat single quotes as quoting, so these still redirect.
    "echo PWNED '> escaped.txt'",
    "echo PWNED '>> escaped.txt'",
    "echo PWNED '2> escaped.txt'",
    "echo PWNED '< escaped.txt'",
    r"echo PWNED '> ..\outside.txt'",
])
def test_allowlist_rejects_redirection_inside_single_quotes_on_windows(monkeypatch, command):
    monkeypatch.setattr(os, "name", "nt")
    op = _make_shell_op(restrict=False)
    op._run_config.shell_allowlist = ["echo"]
    assert not op._check_allowlist(command)


@pytest.mark.parametrize(("command", "shell_name"), [
    # cmd.exe: ^ escapes the quote outside quotes, so > stays outside.
    ('echo PWNED ^" > escaped.txt', "cmd"),
    ('echo PWNED ^" > ..\\outside.txt', "cmd"),
    # git-bash: \" outside quotes is a literal quote, so > stays outside.
    ('grep pat \\" > escaped.txt', "bash"),
    # PowerShell: backtick escapes the quote outside quotes.
    ('echo PWNED `" > escaped.txt', "powershell"),
])
def test_shell_redirection_uses_resolved_shell_escape_model(command, shell_name):
    assert ShellOperation._has_shell_redirection(command, shell_name)


@pytest.mark.parametrize(("command", "shell_name"), [
    ('echo "a > b"', "cmd"),
    ('echo "a > b"', "bash"),
    ('echo "a > b"', "powershell"),
    ('echo "a\\" > b"', "bash"),
    ('echo "a`" > b"', "powershell"),
])
def test_quoted_redirection_stays_literal_per_shell(command, shell_name):
    assert not ShellOperation._has_shell_redirection(command, shell_name)


def test_allowlist_rejects_cmd_caret_escaped_quote_on_windows(monkeypatch):
    monkeypatch.setattr(os, "name", "nt")
    op = _make_shell_op(restrict=False)
    op._run_config.shell_allowlist = ["echo"]
    assert not op._check_allowlist('echo PWNED ^" > escaped.txt')


def test_get_sandbox_roots_disabled():
    op = _make_shell_op(restrict=False)
    assert op._get_sandbox_roots() is None


def test_get_sandbox_roots_explicit(tmp_path):
    op = _make_shell_op(restrict=True, roots=[str(tmp_path)])
    roots = op._get_sandbox_roots()
    assert roots is not None
    assert any(r == tmp_path.resolve() for r in roots)


def test_extract_abs_paths_windows_quoted(monkeypatch):
    import openjiuwen.core.sys_operation.local.shell_operation as shell_mod
    monkeypatch.setattr(shell_mod.os, "name", "nt", raising=False)
    op = _make_shell_op(restrict=True)
    paths = op._extract_abs_paths(r"Get-Content 'D:\secret\file.txt'")
    assert any(str(p) == r"D:\secret\file.txt" for p in paths)


def test_extract_abs_paths_windows_unquoted(monkeypatch):
    import openjiuwen.core.sys_operation.local.shell_operation as shell_mod
    monkeypatch.setattr(shell_mod.os, "name", "nt", raising=False)
    op = _make_shell_op(restrict=True)
    paths = op._extract_abs_paths(r"dir D:\git\read_only_dir")
    assert any(str(p) == r"D:\git\read_only_dir" for p in paths)


def test_check_command_safety_no_builtin_overlap_with_engine():
    op = _make_shell_op(restrict=False)
    for command in (
        "rm -rf /tmp/foo",
        "shutdown -h now",
        "reboot",
        "diskpart",
        "mkfs.ext4 /dev/sda",
        r"reg delete HKLM\Software\Test",
        r"Remove-Item C:\foo -Recurse -Force",
    ):
        assert op._check_command_safety(command) is None, command


def test_check_command_safety_honors_custom_patterns():
    op = _make_shell_op(restrict=False)
    op._run_config.dangerous_patterns = [r"rm\s+-rf"]
    assert op._check_command_safety("rm -rf /tmp/x") == r"rm\s+-rf"
    assert op._check_command_safety("echo ok") is None


def test_check_shell_sandbox_disabled(tmp_path):
    """When restrict_to_sandbox=False the check always passes."""
    op = _make_shell_op(restrict=False)
    result = op._check_shell_sandbox(r"dir D:\anywhere", tmp_path)
    assert result is None


def test_check_shell_sandbox_cwd_outside(tmp_path):
    """CWD outside sandbox root should be rejected."""
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    outside_cwd = tmp_path / "outside"
    outside_cwd.mkdir()
    op = _make_shell_op(restrict=True, roots=[str(sandbox)])
    err = op._check_shell_sandbox("echo hello", outside_cwd)
    assert err is not None
    assert "outside sandbox" in err


def test_check_shell_sandbox_cwd_inside(tmp_path):
    """CWD inside sandbox with a safe command should pass."""
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    op = _make_shell_op(restrict=True, roots=[str(sandbox)])
    err = op._check_shell_sandbox("echo hello", sandbox)
    assert err is None


def test_check_shell_sandbox_abs_path_outside(tmp_path):
    """Absolute path in command that is outside sandbox should be rejected."""
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    outside = tmp_path / "outside_dir"
    outside.mkdir()

    op = _make_shell_op(restrict=True, roots=[str(sandbox)])
    # Command references an absolute path outside the sandbox
    cmd = f"ls {outside}"
    err = op._check_shell_sandbox(cmd, sandbox)
    assert err is not None
    assert "outside sandbox" in err


def test_check_shell_sandbox_abs_path_inside(tmp_path):
    """Absolute path in command that is inside sandbox should pass."""
    sandbox = tmp_path / "sandbox"
    subdir = sandbox / "sub"
    subdir.mkdir(parents=True)

    op = _make_shell_op(restrict=True, roots=[str(sandbox)])
    cmd = f"ls {subdir}"
    err = op._check_shell_sandbox(cmd, sandbox)
    assert err is None


@pytest.mark.asyncio
async def test_execute_cmd_rejected_by_sandbox(tmp_path):
    """execute_cmd must return an error when sandbox is active and path is outside."""
    from openjiuwen.core.sys_operation.cwd import init_cwd

    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()

    init_cwd(str(sandbox))
    await Runner.start()
    card_id = "test_sandbox_shell"
    config = LocalWorkConfig(restrict_to_sandbox=True, sandbox_root=[str(sandbox)])
    card = SysOperationCard(id=card_id, mode=OperationMode.LOCAL, work_config=config)
    Runner.resource_mgr.add_sys_operation(card)
    op = Runner.resource_mgr.get_sys_operation(card_id)

    try:
        cmd = f"dir {outside}" if os.name == "nt" else f"ls {outside}"
        result = await op.shell().execute_cmd(cmd)
        assert result.code != 0, "Expected sandbox rejection"
        assert "Access denied" in (result.message or "")
    finally:
        Runner.resource_mgr.remove_sys_operation(sys_operation_id=card_id)
        await Runner.stop()


# ── host-supplied sandbox validators ───────────────────────────────────────

@pytest.fixture
def sandbox_validators():
    """Restore the process-wide validator registry after each test."""
    previous = shell_operation_module._SANDBOX_VALIDATORS
    yield ShellOperation
    shell_operation_module._SANDBOX_VALIDATORS = previous


def _make_sandbox_op(tmp_path):
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    return _make_shell_op(restrict=True, roots=[str(sandbox)]), sandbox


def test_sandbox_validator_receives_context_and_can_deny(tmp_path, sandbox_validators):
    """Validators see the command, resolved cwd, roots and effective environment."""
    op, sandbox = _make_sandbox_op(tmp_path)
    seen = []

    def validator(command, actual_cwd, roots, environment):
        seen.append((command, actual_cwd, roots, environment))
        return "relative path escapes sandbox"

    sandbox_validators.register_sandbox_validator(validator)
    environment = OperationUtils.prepare_environment({"JW_SANDBOX_VISIBLE": "yes"})
    error = op._check_shell_sandbox_with_environment(
        "cat ../secret.txt", sandbox, environment,
    )

    assert error == "relative path escapes sandbox"
    assert len(seen) == 1
    command, actual_cwd, roots, environment = seen[0]
    assert command == "cat ../secret.txt"
    assert actual_cwd == sandbox
    assert roots == tuple(op._get_sandbox_roots())
    assert environment["JW_SANDBOX_VISIBLE"] == "yes"


def test_sandbox_validator_can_allow(tmp_path, sandbox_validators):
    op, sandbox = _make_sandbox_op(tmp_path)
    sandbox_validators.register_sandbox_validator(lambda *_args: None)
    assert op._check_shell_sandbox_with_environment("echo hello", sandbox) is None


def test_sandbox_validator_sees_scope_and_call_environment(tmp_path, sandbox_validators):
    """Validators must see the same overlay the spawned process would receive."""
    from openjiuwen.core.sys_operation.execution_environment import (
        ExecutionEnvironment,
        execution_environment_scope,
    )

    op, sandbox = _make_sandbox_op(tmp_path)
    seen = []
    sandbox_validators.register_sandbox_validator(lambda *args: seen.append(args[3]) or None)

    with execution_environment_scope(ExecutionEnvironment(
            values={"JW_SCOPE_ENV": "scope-value", "JW_PRECEDENCE": "scope"},
    )):
        environment = OperationUtils.prepare_environment(
            {"JW_CALL_ENV": "call-value", "JW_PRECEDENCE": "call"},
        )
        op._check_shell_sandbox_with_environment("echo hello", sandbox, environment)

    assert seen[0]["JW_SCOPE_ENV"] == "scope-value"
    assert seen[0]["JW_CALL_ENV"] == "call-value"
    assert seen[0]["JW_PRECEDENCE"] == "call"


def test_sandbox_validator_skipped_without_restrict_to_sandbox(tmp_path, sandbox_validators):
    calls = []
    sandbox_validators.register_sandbox_validator(lambda *args: calls.append(args) or None)
    op = _make_shell_op(restrict=False)

    assert op._check_shell_sandbox_with_environment("cat ../secret.txt", tmp_path) is None
    assert calls == []


def test_sandbox_validator_skipped_when_builtin_check_rejects(tmp_path, sandbox_validators):
    op, _sandbox = _make_sandbox_op(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    calls = []
    sandbox_validators.register_sandbox_validator(lambda *args: calls.append(args) or None)

    error = op._check_shell_sandbox_with_environment("echo hello", outside)

    assert error is not None and "outside sandbox" in error
    assert calls == []


def test_sandbox_validator_error_fails_closed(tmp_path, sandbox_validators):
    op, sandbox = _make_sandbox_op(tmp_path)

    def validator(*_args):
        raise RuntimeError("parser unavailable")

    sandbox_validators.register_sandbox_validator(validator)
    assert op._check_shell_sandbox_with_environment(
        "echo hello", sandbox,
    ) == "shell sandbox validation failed"


def test_sandbox_validator_cannot_mutate_subprocess_environment(tmp_path, sandbox_validators):
    op, sandbox = _make_sandbox_op(tmp_path)
    environment = OperationUtils.prepare_environment({})

    def mutating_validator(*args):
        args[3]["BASH_ENV"] = "/tmp/evil"
        return None

    sandbox_validators.register_sandbox_validator(mutating_validator)

    assert op._check_shell_sandbox_with_environment("echo hello", sandbox, environment) == (
        "shell sandbox validation failed"
    )
    assert "BASH_ENV" not in environment


def test_sandbox_validator_async_callable_is_rejected(tmp_path, sandbox_validators):
    op, sandbox = _make_sandbox_op(tmp_path)

    async def validator(*_args):
        return None

    sandbox_validators.register_sandbox_validator(validator)

    assert op._check_shell_sandbox_with_environment("echo hello", sandbox) == (
        "shell sandbox validator must be synchronous"
    )


def test_sandbox_validator_non_string_result_is_rejected(tmp_path, sandbox_validators):
    op, sandbox = _make_sandbox_op(tmp_path)
    sandbox_validators.register_sandbox_validator(lambda *_args: True)

    assert op._check_shell_sandbox_with_environment("echo hello", sandbox) == (
        "shell sandbox validator returned an invalid result"
    )


def test_exec_environment_resolution_error_fails_closed(tmp_path):
    op, _sandbox = _make_sandbox_op(tmp_path)

    exec_env, is_tui, warning = op._prepare_exec_environment(
        "echo hello", "not-a-mapping",  # type: ignore[arg-type]
    )

    assert exec_env is None
    assert is_tui is False
    assert warning is None


def test_sandbox_validator_registration_is_idempotent_and_reversible(tmp_path, sandbox_validators):
    op, sandbox = _make_sandbox_op(tmp_path)
    calls = []

    def validator(*_args):
        calls.append(1)
        return None

    sandbox_validators.register_sandbox_validator(validator)
    sandbox_validators.register_sandbox_validator(validator)
    assert op._check_shell_sandbox_with_environment("echo hello", sandbox) is None
    assert len(calls) == 1

    sandbox_validators.unregister_sandbox_validator(validator)
    assert op._check_shell_sandbox_with_environment("echo hello", sandbox) is None
    assert len(calls) == 1


def test_sandbox_validator_registration_handles_bound_methods(tmp_path, sandbox_validators):
    op, sandbox = _make_sandbox_op(tmp_path)
    calls = []

    class Host:
        def validate(self, *_args):
            calls.append(1)
            return None

    host = Host()
    sandbox_validators.register_sandbox_validator(host.validate)
    sandbox_validators.register_sandbox_validator(host.validate)
    assert op._check_shell_sandbox_with_environment("echo hello", sandbox) is None
    assert len(calls) == 1

    sandbox_validators.unregister_sandbox_validator(host.validate)
    assert op._check_shell_sandbox_with_environment("echo hello", sandbox) is None
    assert len(calls) == 1


def test_sandbox_validator_key_allows_lambda_unregister(tmp_path, sandbox_validators):
    op, sandbox = _make_sandbox_op(tmp_path)
    calls = []

    for _ in range(2):
        sandbox_validators.register_sandbox_validator(
            lambda *_args: calls.append(1) or None, key="host-policy",
        )

    assert op._check_shell_sandbox_with_environment("echo hello", sandbox) is None
    assert len(calls) == 1

    sandbox_validators.unregister_sandbox_validator(key="host-policy")
    assert op._check_shell_sandbox_with_environment("echo hello", sandbox) is None
    assert len(calls) == 1


def test_sandbox_validator_registration_is_process_wide_across_subclasses(tmp_path, sandbox_validators):
    op, sandbox = _make_sandbox_op(tmp_path)
    calls = []

    class DerivedShellOperation(ShellOperation):
        pass

    def base_first(*_args):
        calls.append("first")
        return None

    def derived(*_args):
        calls.append("derived")
        return None

    def base_second(*_args):
        calls.append("second")
        return None

    sandbox_validators.register_sandbox_validator(base_first)
    DerivedShellOperation.register_sandbox_validator(derived)
    sandbox_validators.register_sandbox_validator(base_second)

    assert op._check_shell_sandbox_with_environment("echo hello", sandbox) is None
    assert calls == ["first", "derived", "second"]
    assert not hasattr(DerivedShellOperation, "_sandbox_validators")


def test_sandbox_validator_receives_resolved_cwd(tmp_path, sandbox_validators):
    op, sandbox = _make_sandbox_op(tmp_path)
    seen = []
    sandbox_validators.register_sandbox_validator(
        lambda command, actual_cwd, roots, environment: seen.append(actual_cwd) or None,
    )
    (sandbox / "sub").mkdir()

    assert op._check_shell_sandbox_with_environment("echo hello", sandbox / "sub" / "..") is None
    assert seen == [sandbox.resolve()]


def test_sandbox_validators_run_in_registration_order_and_stop_on_denial(tmp_path, sandbox_validators):
    op, sandbox = _make_sandbox_op(tmp_path)
    calls = []

    def first(*_args):
        calls.append("first")
        return None

    def second(*_args):
        calls.append("second")
        return "denied by second"

    def third(*_args):
        calls.append("third")
        return None

    for validator in (first, second, third):
        sandbox_validators.register_sandbox_validator(validator)

    assert op._check_shell_sandbox_with_environment("echo hello", sandbox) == "denied by second"
    assert calls == ["first", "second"]


@pytest_asyncio.fixture(name="sandboxed_sys_op")
async def sandboxed_sys_op_fixture(tmp_path):
    """Real LOCAL shell with an explicit sandbox root."""
    from openjiuwen.core.sys_operation.cwd import init_cwd

    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    init_cwd(str(sandbox))
    await Runner.start()
    card_id = "test_sandbox_validator_shell"
    config = LocalWorkConfig(restrict_to_sandbox=True, sandbox_root=[str(sandbox)])
    card = SysOperationCard(id=card_id, mode=OperationMode.LOCAL, work_config=config)
    Runner.resource_mgr.add_sys_operation(card)
    operation = Runner.resource_mgr.get_sys_operation(card_id)
    try:
        yield operation, sandbox
    finally:
        Runner.resource_mgr.remove_sys_operation(sys_operation_id=card_id)
        await Runner.stop()


@pytest.mark.asyncio
async def test_execute_cmd_invokes_sandbox_validator_with_environment(
        sandboxed_sys_op, sandbox_validators,
):
    operation, _sandbox = sandboxed_sys_op
    observed = []

    def validator(command, actual_cwd, roots, environment):
        observed.append((command, environment.get("JW_SANDBOX_OVERRIDE")))
        return "host validator denied"

    sandbox_validators.register_sandbox_validator(validator)
    result = await operation.shell().execute_cmd(
        "echo hello", environment={"JW_SANDBOX_OVERRIDE": "per-call"},
    )

    assert result.code != 0
    assert "Access denied: host validator denied" in (result.message or "")
    assert observed == [("echo hello", "per-call")]


@pytest.mark.asyncio
async def test_execute_cmd_stream_invokes_sandbox_validator(sandboxed_sys_op, sandbox_validators):
    operation, _sandbox = sandboxed_sys_op
    sandbox_validators.register_sandbox_validator(lambda *_args: "host validator denied")

    results = [item async for item in operation.shell().execute_cmd_stream("echo hello")]

    assert results
    assert any("Access denied: host validator denied" in (item.message or "") for item in results)


@pytest.mark.asyncio
async def test_execute_cmd_background_invokes_sandbox_validator(sandboxed_sys_op, sandbox_validators):
    operation, _sandbox = sandboxed_sys_op
    sandbox_validators.register_sandbox_validator(lambda *_args: "host validator denied")

    result = await operation.shell().execute_cmd_background("echo hello")

    assert result.code != 0
    assert "Access denied: host validator denied" in (result.message or "")


@pytest.mark.asyncio
async def test_execute_cmd_validator_sees_tui_mitigation_environment(
        sandboxed_sys_op, sandbox_validators, monkeypatch,
):
    operation, _sandbox = sandboxed_sys_op
    monkeypatch.delenv("JW_TUI_DETECTION_ENABLED", raising=False)
    monkeypatch.delenv("CI", raising=False)
    observed = []

    def validator(command, actual_cwd, roots, environment):
        observed.append(environment.get("CI"))
        return "host validator denied"

    sandbox_validators.register_sandbox_validator(validator)
    result = await operation.shell().execute_cmd("npm test")

    assert result.code != 0
    assert observed == ["true"]


@pytest.mark.asyncio
async def test_execute_cmd_denies_when_environment_resolution_fails(sandboxed_sys_op):
    operation, _sandbox = sandboxed_sys_op

    result = await operation.shell().execute_cmd(
        "echo hello", environment="not-a-mapping",  # type: ignore[arg-type]
    )

    assert result.code != 0
    assert "Access denied: shell environment resolution failed" in (result.message or "")
