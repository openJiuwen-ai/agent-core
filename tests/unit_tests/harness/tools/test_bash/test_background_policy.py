# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Tests for the Bash foreground timeout background policy."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.runner import Runner
from openjiuwen.harness.tools import BashTool, PowerShellTool
from openjiuwen.harness.tools.shell.background import background_capture_from_kwargs
from openjiuwen.harness.tools.shell.bash._background import is_pure_sleep_command


@pytest.fixture(autouse=True)
def _load_runner_before_bash_tool() -> None:
    assert Runner is not None


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("sleep 30", True),
        ("sleep 1.5", True),
        ("sleep 1m 30s", True),
        ("sleep 30;", True),
        ("/bin/sleep 30", True),
        ("command sleep 30", True),
        ("command /bin/sleep 30", True),
        ("cd /tmp && sleep 30", True),
        ("cd /tmp; sleep 30", True),
        ("cd /tmp || sleep 30", True),
        ('cd "/tmp with space" && sleep 30', True),
        ("cd /tmp && sleep 30;", True),
        ("sleep 30 && echo done", False),
        ("sleep 30; echo done", False),
        ("sleep 30 > /tmp/out", False),
        ("sleep 30 2>/dev/null", False),
        ("sleep 30 | cat", False),
        ("sleep 30 &", False),
        ("sudo sleep 30", False),
        ("cd /tmp && sudo sleep 30", False),
        ("sleepy 30", False),
        ("echo sleep", False),
        ("sleep", False),
        ("", False),
        ("sleep 30\necho done", False),
    ],
)
def test_is_pure_sleep_command(command: str, expected: bool) -> None:
    assert is_pure_sleep_command(command) is expected


class _FakeSleepShell:
    def __init__(self) -> None:
        self.execute_cmd_calls = 0
        self.fallback_calls = 0
        self.background_calls = 0

    async def execute_cmd(self, *_args, **_kwargs):
        self.execute_cmd_calls += 1
        return SimpleNamespace(
            code=StatusCode.SYS_OPERATION_SHELL_EXECUTION_ERROR.code,
            message="execution timeout after 1 seconds",
            data=None,
        )

    async def execute_cmd_with_background_fallback(self, *_args, **_kwargs):
        self.fallback_calls += 1
        raise AssertionError("sleep must not use the background fallback")

    async def execute_cmd_background(self, *_args, **_kwargs):
        self.background_calls += 1
        return SimpleNamespace(
            code=StatusCode.SUCCESS.code,
            message="started",
            data=SimpleNamespace(
                pid=123,
                task_id="task-123",
                stdout_path="/tmp/out.log",
                stderr_path="/tmp/err.log",
            ),
        )


@pytest.mark.asyncio
async def test_pure_sleep_timeout_is_killed_without_task() -> None:
    operation = MagicMock()
    shell = _FakeSleepShell()
    operation.shell.return_value = shell
    tool = BashTool(operation)

    result = await tool.invoke({"command": "sleep 5", "timeout": 1})

    assert result.success is False
    assert "not moved to background" in result.error
    assert shell.execute_cmd_calls == 1
    assert shell.fallback_calls == 0


@pytest.mark.asyncio
async def test_explicit_background_sleep_is_allowed() -> None:
    operation = MagicMock()
    shell = _FakeSleepShell()
    operation.shell.return_value = shell
    tool = BashTool(operation)

    result = await tool.invoke({"command": "sleep 5", "run_in_background": True})

    assert result.success is True
    assert result.data["task_id"] == "task-123"
    assert shell.background_calls == 1
    assert shell.execute_cmd_calls == 0
    assert shell.fallback_calls == 0


@pytest.mark.asyncio
async def test_pure_sleep_timeout_uses_structured_timed_out() -> None:
    class _StructuredTimeoutShell:
        async def execute_cmd(self, *_args, **_kwargs):
            return SimpleNamespace(
                code=StatusCode.SYS_OPERATION_SHELL_EXECUTION_ERROR.code,
                message="execution failed",
                data=SimpleNamespace(timed_out=True),
            )

    operation = MagicMock()
    operation.shell.return_value = _StructuredTimeoutShell()
    tool = BashTool(operation)

    result = await tool.invoke({"command": "sleep 5", "timeout": 1})

    assert result.success is False
    assert "not moved to background" in result.error


def test_model_capture_keys_are_ignored_and_host_kwargs_are_used() -> None:
    inputs = {
        "command": "echo hi",
        "_task_id": "../forged",
        "_stdout_path": "/tmp/forged.out",
        "_stderr_path": "/tmp/forged.err",
    }
    bash_parsed = BashTool._parse_inputs(inputs)
    assert bash_parsed.task_id is None
    assert bash_parsed.stdout_path is None
    assert bash_parsed.stderr_path is None

    powershell_parsed = PowerShellTool._parse_inputs(inputs)
    assert powershell_parsed.task_id is None
    assert powershell_parsed.stdout_path is None
    assert powershell_parsed.stderr_path is None

    capture = background_capture_from_kwargs({
        "_background_capture": {
            "task_id": "cmd_host",
            "stdout_path": "/tmp/host.out",
            "stderr_path": "/tmp/host.err",
        }
    })
    bash_parsed = BashTool._parse_inputs(inputs, capture=capture)
    assert bash_parsed.task_id == "cmd_host"
    assert bash_parsed.stdout_path == "/tmp/host.out"
    assert bash_parsed.stderr_path == "/tmp/host.err"

    powershell_parsed = PowerShellTool._parse_inputs(inputs, capture=capture)
    assert powershell_parsed.task_id == "cmd_host"
    assert powershell_parsed.stdout_path == "/tmp/host.out"
    assert powershell_parsed.stderr_path == "/tmp/host.err"


@pytest.mark.asyncio
async def test_bash_invoke_forwards_host_capture_kwargs() -> None:
    observed: dict = {}

    class _CaptureShell:
        async def execute_cmd_with_background_fallback(self, _command, **kwargs):
            observed.update(kwargs)
            return SimpleNamespace(
                code=StatusCode.SUCCESS.code,
                message="ok",
                data=SimpleNamespace(exit_code=0, stdout="ok", stderr=""),
            )

    operation = MagicMock()
    operation.shell.return_value = _CaptureShell()
    tool = BashTool(operation)

    result = await tool.invoke(
        {
            "command": "echo ok",
            "_task_id": "forged",
            "_stdout_path": "/tmp/forged.out",
        },
        _background_capture={
            "task_id": "cmd_host",
            "stdout_path": "/tmp/host.out",
            "stderr_path": "/tmp/host.err",
        },
    )

    assert result.success is True
    assert observed["task_id"] == "cmd_host"
    assert observed["stdout_path"] == "/tmp/host.out"
    assert observed["stderr_path"] == "/tmp/host.err"


@pytest.mark.asyncio
async def test_stream_rejects_background_shell_inputs() -> None:
    operation = MagicMock()
    bash = BashTool(operation)
    bash_items = [
        item
        async for item in bash.stream(
            {"command": "sleep 5", "run_in_background": True}
        )
    ]
    assert len(bash_items) == 1
    assert bash_items[0].success is False
    assert "streaming" in bash_items[0].error

    powershell = PowerShellTool(operation)
    powershell_items = [
        item
        async for item in powershell.stream(
            {"command": "Start-Sleep 5", "background": True}
        )
    ]
    assert len(powershell_items) == 1
    assert powershell_items[0].success is False
    assert "streaming" in powershell_items[0].error
