# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
from typing import Any, Dict, Optional, AsyncIterator, Literal

from openjiuwen.core.sys_operation.shell import BaseShellOperation
from openjiuwen.core.sys_operation.execution_environment import execution_environment_overlay
from openjiuwen.core.sys_operation.registry import operation
from openjiuwen.core.sys_operation.base import OperationMode
from openjiuwen.core.sys_operation.sandbox.run_config import SandboxRunConfig
from openjiuwen.core.sys_operation.sandbox.sandbox_mixin import BaseSandboxMixin
from openjiuwen.core.sys_operation.result import (
    ExecuteCmdResult,
    ExecuteCmdStreamResult,
    ExecuteCmdBackgroundResult,
)


@operation(name="shell", mode=OperationMode.SANDBOX, description="Sandbox shell execution operation")
class ShellOperation(BaseShellOperation, BaseSandboxMixin):
    """Sandbox mode shell operation"""

    # Sandbox mode does not implement foreground-timeout detach: BashTool and
    # PowerShellTool degrade to execute_cmd, so timeout kills the command.
    supports_background_fallback = False

    def __init__(self, name: str, mode: OperationMode, description: str, run_config: SandboxRunConfig):
        super().__init__(name, mode, description, run_config)
        self._init_sandbox_context(run_config, op_type="shell")

    async def execute_cmd(
            self,
            command: str,
            *,
            cwd: Optional[str] = None,
            timeout: Optional[int] = 300,
            environment: dict[str, str | None] | None = None,
            options: Optional[Dict[str, Any]] = None,
            shell_type: Literal["auto", "cmd", "powershell", "bash", "sh"] = "auto",
    ) -> ExecuteCmdResult:
        raw = await self.invoke(
            "execute_cmd", command=command, cwd=cwd,
            timeout=timeout, environment=execution_environment_overlay(environment),
            options=options, shell_type=shell_type,
        )
        return raw if isinstance(raw, ExecuteCmdResult) else ExecuteCmdResult(**raw)

    async def execute_cmd_stream(
            self,
            command: str,
            *,
            cwd: Optional[str] = None,
            timeout: Optional[int] = 300,
            environment: dict[str, str | None] | None = None,
            options: Optional[Dict[str, Any]] = None,
            shell_type: Literal["auto", "cmd", "powershell", "bash", "sh"] = "auto",
    ) -> AsyncIterator[ExecuteCmdStreamResult]:
        async for item in self.invoke_stream(
            "execute_cmd_stream", command=command, cwd=cwd,
            timeout=timeout, environment=execution_environment_overlay(environment),
            options=options, shell_type=shell_type,
        ):
            yield ExecuteCmdStreamResult(**item) if isinstance(item, dict) else item

    async def execute_cmd_background(
            self,
            command: str,
            *,
            cwd: Optional[str] = None,
            environment: dict[str, str | None] | None = None,
            grace: float = 3.0,
            shell_type: Literal["auto", "cmd", "powershell", "bash", "sh"] = "auto",
            task_id: Optional[str] = None,
            stdout_path: Optional[str] = None,
            stderr_path: Optional[str] = None,
    ) -> ExecuteCmdBackgroundResult:
        raw = await self.invoke(
            "execute_cmd_background",
            command=command,
            cwd=cwd,
            environment=execution_environment_overlay(environment),
            grace=grace,
            shell_type=shell_type,
            task_id=task_id,
            stdout_path=stdout_path,
            stderr_path=stderr_path,
        )
        return raw if isinstance(raw, ExecuteCmdBackgroundResult) else ExecuteCmdBackgroundResult(**raw)
