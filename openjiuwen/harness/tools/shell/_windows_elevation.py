# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""One foreground completion contract for the Bash and PowerShell tools."""
from __future__ import annotations

import json
import sys

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.sys_operation import SysOperation
from openjiuwen.core.sys_operation.local.windows_elevation import observed_launch
from openjiuwen.harness.tools.base_tool import ToolOutput


def _outcome(status: str, message: str, *, child_exit_code: int | None = None,
             win32_error: int | None = None) -> ToolOutput:
    content = f"Windows elevation: {status}. {message}"
    details = {"status": status, "child_exit_code": child_exit_code, "win32_error": win32_error}
    return ToolOutput(
        success=status == "exited_ok",
        data={"content": content, "windows_elevation": details},
        error=None if status == "exited_ok" else content,
    )


def _decode_launch(stdout: str) -> ToolOutput:
    try:
        report = json.loads(stdout)
    except (ValueError, TypeError):
        report = None
    if not isinstance(report, dict):
        return _outcome("unknown", "No reliable exit status. Check the target read-only; do not retry.")
    code = report.get("code")
    if type(code) is not int:
        detail = str(report.get("message") or "")[:512] if report.get("stage") == "launch" else ""
        return _outcome("unknown", f"No reliable status. Verify without retrying. {detail}")
    if report.get("stage") == "launch":
        if code == 1223:
            return _outcome("cancelled", "Windows cancelled the launch. Stop; do not retry.", win32_error=code)
        status = "access_denied" if code == 5 else "launch_failed"
        detail = str(report.get("message") or "")[:512]
        return _outcome(status, f"Win32 error {code}: {detail}", win32_error=code)
    if report.get("stage") != "child":
        return _outcome("unknown", "Missing child status. Verify before taking further action.")
    # A child's integer exit code belongs to that application, not ShellExecute.
    if code != 0:
        return _outcome("command_failed", f"Child exit code {code}. Verify state, not consent.", child_exit_code=code)
    return _outcome("exited_ok", "Child exit code 0. Verify the target state read-only.", child_exit_code=0)


async def observe_elevation(
    operation: SysOperation, command: str, *, cwd: str, timeout: int, background: bool, shell_type: str,
) -> ToolOutput | None:
    """Handle only an explicit local RunAs call, through the existing shell's controls."""
    if sys.platform != "win32" or shell_type not in {"auto", "powershell"}:
        return None
    if observed_launch(command) is None:
        return None
    from openjiuwen.core.sys_operation.local.shell_operation import ShellOperation

    shell = operation.shell()
    if not isinstance(shell, ShellOperation):
        return None
    if background:
        return _outcome("not_started", "RunAs needs a foreground call to observe completion.")
    result = await shell.execute_cmd(
        command, cwd=cwd, timeout=timeout, shell_type=shell_type, options={"observe_windows_elevation": True},
    )
    if result.code != StatusCode.SUCCESS.code:
        return _outcome("unknown", f"{result.message}. Do not retry; verify the target read-only.")
    data = result.data
    if data is None or data.exit_code != 0 or data.stderr:
        detail = str(data.stderr or "")[:512] if data else ""
        return _outcome("unknown", f"No reliable child status. Verify without retrying. {detail}")
    return _decode_launch(data.stdout)
