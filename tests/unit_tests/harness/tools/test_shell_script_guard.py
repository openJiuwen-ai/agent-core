# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

from __future__ import annotations

from pathlib import Path

import pytest
import pytest_asyncio

from openjiuwen.core.runner import Runner
from openjiuwen.core.sys_operation import LocalWorkConfig, OperationMode, SysOperationCard
from openjiuwen.core.sys_operation.cwd import init_cwd
from openjiuwen.harness.tools import BashTool, PowerShellTool


@pytest_asyncio.fixture(name="bash_env")
async def bash_env_fixture(tmp_path: Path):
    await Runner.start()
    card_id = "test_shell_script_guard_op"
    card = SysOperationCard(
        id=card_id,
        mode=OperationMode.LOCAL,
        work_config=LocalWorkConfig(shell_allowlist=[]),
    )
    Runner.resource_mgr.add_sys_operation(card)
    operation = Runner.resource_mgr.get_sys_operation(card_id)
    init_cwd(str(tmp_path))
    yield operation, tmp_path
    Runner.resource_mgr.remove_sys_operation(sys_operation_id=card_id)
    await Runner.stop()


@pytest.mark.asyncio
async def test_bash_blocks_inline_python_recursive_delete(bash_env) -> None:
    operation, _workspace = bash_env
    result = await BashTool(operation).invoke(
        {"command": "python -c \"import shutil; shutil.rmtree('D:/victim')\""},
    )
    assert result.success is False
    assert "[SCRIPT_SAFETY]" in (result.error or "")


@pytest.mark.asyncio
async def test_bash_blocks_unsafe_batch_script(bash_env) -> None:
    operation, workspace = bash_env
    script = workspace / "build.bat"
    script.write_text(
        '@echo off\nset "BUILD_DIR=%~f3"\nrmdir /s /q "%BUILD_DIR%"\n',
        encoding="utf-8",
    )
    result = await BashTool(operation).invoke(
        {"command": 'cmd //c build.bat X y "D:\\.."'},
    )
    assert result.success is False
    assert "[SCRIPT_SAFETY]" in (result.error or "")


@pytest.mark.asyncio
async def test_bash_allows_ordinary_command(bash_env) -> None:
    operation, _workspace = bash_env
    result = await BashTool(operation).invoke({"command": "echo ok"})
    assert result.success is True
    assert "ok" in result.data["content"]


@pytest.mark.asyncio
async def test_powershell_blocks_unsafe_script(bash_env) -> None:
    operation, workspace = bash_env
    script = workspace / "clean.ps1"
    script.write_text(
        "Remove-Item -Recurse -Force $env:BUILD_DIR\n", encoding="utf-8",
    )
    result = await PowerShellTool(operation).invoke(
        {"command": f'powershell -File "{script}"'},
    )
    assert result.success is False
    assert "[SCRIPT_SAFETY]" in (result.error or "")


@pytest.mark.asyncio
async def test_bash_stream_blocks_inline_python_recursive_delete(bash_env) -> None:
    operation, _workspace = bash_env
    tool = BashTool(operation)
    outputs = [
        chunk
        async for chunk in tool.stream(
            {"command": "python -c \"import shutil; shutil.rmtree('D:/victim')\""},
        )
    ]
    assert outputs
    assert outputs[0].success is False
    assert "[SCRIPT_SAFETY]" in (outputs[0].error or "")


@pytest.mark.asyncio
async def test_powershell_stream_blocks_unsafe_script(bash_env) -> None:
    operation, workspace = bash_env
    script = workspace / "clean_stream.ps1"
    script.write_text(
        "Remove-Item -Recurse -Force $env:BUILD_DIR\n", encoding="utf-8",
    )
    tool = PowerShellTool(operation)
    outputs = [
        chunk
        async for chunk in tool.stream(
            {"command": f'powershell -File "{script}"'},
        )
    ]
    assert outputs
    assert outputs[0].success is False
    assert "[SCRIPT_SAFETY]" in (outputs[0].error or "")
