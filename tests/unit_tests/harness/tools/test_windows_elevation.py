# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""No tests invoke the real Start-Process or request Windows privileges."""
from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.sys_operation.local.shell_operation import ShellOperation
from openjiuwen.core.sys_operation.local.windows_elevation import observed_launch
from openjiuwen.harness.tools import BashTool, PowerShellTool
from openjiuwen.harness.tools.shell import _windows_elevation

_COMMAND = "Start-Process -Verb RunAs -FilePath 'fixture.exe' -ArgumentList 'check name'"
_WAIT = _COMMAND + " -Wait -PassThru | Select-Object -ExpandProperty ExitCode"


@pytest.fixture
def operation(monkeypatch):
    monkeypatch.setattr(_windows_elevation, "sys", SimpleNamespace(platform="win32"))
    op = MagicMock(work_dir=None)
    op.shell.return_value = MagicMock(spec=ShellOperation)
    return op


def _output(stdout: str, stderr: str = "", exit_code: int = 0):
    data = SimpleNamespace(stdout=stdout, stderr=stderr, exit_code=exit_code)
    return SimpleNamespace(code=StatusCode.SUCCESS.code, message="", data=data)


@pytest.mark.parametrize("tool_class", [BashTool, PowerShellTool])
@pytest.mark.parametrize("language", ["cn", "en"])
def test_tool_card_explains_runas_wait_and_timeout(tool_class, language):
    description = tool_class(MagicMock(), language=language).card.description
    assert "Start-Process -Verb RunAs" in description
    assert "-Wait" in description
    assert "unknown" in description


@pytest.mark.parametrize("command", [
    "Get-Service", "Start-Process app", "Start-Process $program -Verb RunAs",
    "Start-Process app -Verb Open -ArgumentList '-Verb RunAs'", "Write-Output '" + _COMMAND + "'",
    _COMMAND + " | Write-Output", _COMMAND + "; other", _COMMAND + "\nother",
    _COMMAND + " -Verb RunAs", _COMMAND + " -Wait -Wait", _COMMAND + " > out",
    'Start-Process app -Verb RunAs -ArgumentList "$args"',
    """Start-Process app -Verb '"RunAs"'""", "Start-Process ' ' -Verb RunAs",
])
def test_no_rewrite_for_ordinary_or_non_literal_commands(command):
    assert observed_launch(command) is None


@pytest.mark.parametrize(("command", "parameters"), [
    (_COMMAND, "'fixture.exe', 'check name'"),
    (_WAIT, "'fixture.exe', 'check name'"),
    ('Start-Process fixture.exe -Verb "RunAs"', "'fixture.exe', ''"),
    ("""Start-Process "a'b.exe" -Verb RunAs -ArgumentList 'it''s $literal'""", "'a''b.exe', 'it''s $literal'"),
])
def test_single_literal_launch_preserves_arguments(command, parameters):
    script = observed_launch(command)
    assert script.count("[System.Diagnostics.Process]::Start($info)") == script.count("$child.WaitForExit()") == 1
    assert f"::new({parameters})" in script
    assert "$info.UseShellExecute = $true" in script and "$info.Verb = 'RunAs'" in script
    assert "Select-Object" not in script


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_class", [BashTool, PowerShellTool])
@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize(("stage", "code", "expected"), [
    ("launch", 1223, "cancelled"), ("launch", 5, "access_denied"), ("launch", 2, "launch_failed"),
    ("child", 0, "exited_ok"), ("child", 5, "command_failed"), ("child", 1223, "command_failed"),
    ("child", None, "unknown"), ("child", False, "unknown"), ("other", 0, "unknown"),
])
async def test_elevated_tool_observes_one_result(operation, tool_class, stream, stage, code, expected):
    shell = operation.shell()
    shell.execute_cmd = AsyncMock(return_value=_output(json.dumps({"stage": stage, "code": code})))
    tool = tool_class(operation)
    inputs = {"command": _WAIT, "timeout": 41}
    if stream:
        result, = [item async for item in tool.stream(inputs)]
    else:
        result = await tool.invoke(inputs)
    shell.execute_cmd.assert_awaited_once()
    args = shell.execute_cmd.await_args
    assert args.args[0] == _WAIT
    assert args.kwargs["timeout"] == 41 and args.kwargs["options"]["observe_windows_elevation"]
    assert result.success is (expected == "exited_ok")
    assert expected in (result.data["content"] if result.success else result.error)
    details = result.data["windows_elevation"]
    assert details["status"] == expected
    if expected != "unknown":
        assert details["child_exit_code"] == (code if stage == "child" else None)
        assert details["win32_error"] == (code if stage == "launch" else None)


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [
    _output(""), _output("not json"), _output('{"stage":"child","code":0}', "error"),
    _output('{"stage":"child","code":0}', exit_code=1),
    SimpleNamespace(code=-1, message="execution timeout", data=None),
])
async def test_unconfirmed_is_not_cancellation_or_success(operation, reply):
    operation.shell().execute_cmd = AsyncMock(return_value=reply)
    result = await BashTool(operation).invoke({"command": _COMMAND})
    assert not result.success
    assert result.data["windows_elevation"]["status"] == "unknown"
    operation.shell().execute_cmd.assert_awaited_once()


@pytest.mark.asyncio
async def test_cancellation_propagates_without_relaunch(operation):
    operation.shell().execute_cmd = AsyncMock(side_effect=asyncio.CancelledError)
    with pytest.raises(asyncio.CancelledError):
        await PowerShellTool(operation).invoke({"command": _COMMAND})
    operation.shell().execute_cmd.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_class", [BashTool, PowerShellTool])
async def test_no_background_or_permission_bypass(operation, monkeypatch, tool_class):
    tool = tool_class(operation)
    result = await tool.invoke({"command": _COMMAND, "background": True, "run_in_background": True})
    assert not result.success
    monkeypatch.setenv("OPENJIUWEN_BASH_STRICT", "1")
    blocked = await tool_class(operation, permission_mode="read_only").invoke({"command": _COMMAND})
    assert not blocked.success
    operation.shell().execute_cmd.assert_not_called()
    operation.shell().execute_cmd_background.assert_not_called()


@pytest.mark.asyncio
async def test_ordinary_failure_does_not_request_elevation(operation):
    shell = operation.shell()
    shell.execute_cmd_with_background_fallback = AsyncMock(
        return_value=_output("", "Access denied", 5)
    )
    result = await PowerShellTool(operation).invoke({"command": "Get-Service"})
    assert not result.success
    shell.execute_cmd_with_background_fallback.assert_awaited_once()
    shell.execute_cmd.assert_not_awaited()
    assert not shell.execute_cmd_with_background_fallback.await_args.kwargs.get("options")


@pytest.mark.parametrize(("response", "expected"), [
    ("return $null", ("child", None)),
    ("throw [System.ComponentModel.Win32Exception]::new(1223)", ("launch", 1223)),
])
def test_generated_script_against_inert_powershell_function(response, expected):
    executable = shutil.which("powershell") or shutil.which("pwsh")
    if not executable:
        pytest.skip("No PowerShell interpreter")
    script = observed_launch(_COMMAND).replace("[System.Diagnostics.Process]::Start($info)", "Test-Launch $info")
    assert "::Start(" not in script
    stub = """
function Test-Launch {
    param($Info)
    if ($Info.FileName -ne 'fixture.exe' -or $Info.Arguments -ne 'check name') {throw 'Wrong arguments'}
    if (!$Info.UseShellExecute -or $Info.Verb -ne 'RunAs') {throw 'Wrong launch settings'}
    """ + response + "\n}\n"
    output = subprocess.run(
        [executable, "-NoProfile", "-NonInteractive", "-Command", stub + script],
        capture_output=True, check=True, timeout=20,
    )
    report = json.loads(output.stdout.decode("utf-8"))
    assert (report["stage"], report["code"]) == expected


def test_native_launch_error_survives_powershell(tmp_path):
    executable = shutil.which("powershell") or shutil.which("pwsh")
    if not executable:
        pytest.skip("No PowerShell interpreter")
    missing = str(tmp_path / "missing.exe").replace("'", "''")
    script = observed_launch(f"Start-Process -Verb RunAs -FilePath '{missing}'")
    script = script.replace("$info.UseShellExecute = $true", "$info.UseShellExecute = $false")
    script = script.replace("$info.Verb = 'RunAs'", "")
    assert "RunAs" not in script and "$info.UseShellExecute = $false" in script
    output = subprocess.run(
        [executable, "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True, check=True, timeout=20,
    )
    report = json.loads(output.stdout.decode("utf-8"))
    assert report["stage"] == "launch"
    assert report["code"] == 2
    assert report["message"]
