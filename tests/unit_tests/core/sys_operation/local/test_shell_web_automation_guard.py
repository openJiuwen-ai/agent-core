# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shell execution rejects browser automation without blocking queries or HTTP."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

import openjiuwen.core.sys_operation.local.shell_operation as shell_operation_module
from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.sys_operation import LocalWorkConfig, OperationMode
from openjiuwen.core.sys_operation.local.shell_operation import ShellOperation
from openjiuwen.core.sys_operation.shell import ShellType


def _operation() -> ShellOperation:
    return ShellOperation("shell", OperationMode.LOCAL, "test", LocalWorkConfig(shell_allowlist=None))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "command,shell_type",
    [
        ("npx playwright test", ShellType.BASH),
        ("npx @playwright/mcp", ShellType.BASH),
        ("npx @playwright/test@latest", ShellType.BASH),
        ("npx puppeteer browsers install chrome", ShellType.BASH),
        ("java -jar selenium-standalone.jar", ShellType.BASH),
        ("python -m playwright test", ShellType.BASH),
        ("python -c \"import pychrome\"", ShellType.BASH),
        ("python -c \"import selenium\"", ShellType.BASH),
        ("python -c \"from browser_use import Agent\"", ShellType.BASH),
        ("python -c \"import browser_use\"", ShellType.BASH),
        ("python -c \"import pyppeteer\"", ShellType.BASH),
        ("python -c \"import importlib; p=importlib.import_module('playwright.sync_api'); p.sync_playwright().start()\"", ShellType.BASH),
        ("python -c \"p=__import__('playwright'); print(p)\"", ShellType.BASH),
        ("node -e \"import('playwright').then(p=>p.chromium.launch())\"", ShellType.BASH),
        ("python -c \"p=__import__ ('playwright'); print(p)\"", ShellType.BASH),
        ("python -c \"import importlib; p=importlib.import_module ('playwright'); print(p)\"", ShellType.BASH),
        ("node -e \"import ('playwright').then(p=>p.chromium.launch())\"", ShellType.BASH),
        ("node -e \"const p=require ('playwright'); p.chromium.launch()\"", ShellType.BASH),
        ("node -e \"require('playwright')\"", ShellType.BASH),
        ("node -e \"require('chrome-remote-interface')\"", ShellType.BASH),
        ("google-chrome --headless --dump-dom https://example.com", ShellType.BASH),
        ("chromium --remote-debugging-port=9222", ShellType.BASH),
        ("echo ok && npx playwright test", ShellType.BASH),
        ("npx playwright test", ShellType.POWERSHELL),
        ("npx chrome-devtools-mcp", ShellType.POWERSHELL),
        ("Start-Process chrome -ArgumentList '--remote-debugging-port=9222'", ShellType.POWERSHELL),
        ("Start-Process msedge -ArgumentList '--headless'", ShellType.POWERSHELL),
        ("pwsh -Command \"npx @playwright/mcp\"", ShellType.POWERSHELL),
        ("python -c \"from playwright.sync_api import sync_playwright\"", ShellType.POWERSHELL),
        ("Get-Process chrome; npx playwright test", ShellType.POWERSHELL),
        ("pip show requests & npx playwright test", ShellType.BASH),
        ("pip show $(npx playwright test)", ShellType.BASH),
        ("pip show `npx playwright test`", ShellType.BASH),
        ("pip show requests && npx playwright test", ShellType.BASH),
        ("pip show requests & npx playwright test", ShellType.POWERSHELL),
        ("pip show $(npx playwright test)", ShellType.POWERSHELL),
        ("pip show `npx playwright test`", ShellType.POWERSHELL),
        ("pip show requests && npx playwright test", ShellType.POWERSHELL),
        ("pip show requests& npx playwright test", ShellType.BASH),
        ("pip show requests &npx playwright test", ShellType.BASH),
        ("pip show requests&npx playwright test", ShellType.BASH),
        ("pip show requests& npx playwright test", ShellType.POWERSHELL),
        ("pip show requests &npx playwright test", ShellType.POWERSHELL),
        ("pip show requests&npx playwright test", ShellType.POWERSHELL),
        ("echo <(npx playwright test)", ShellType.BASH),
        ("echo >(npx playwright test)", ShellType.BASH),
        ("echo <(npx playwright test)", ShellType.POWERSHELL),
        ("echo >(npx playwright test)", ShellType.POWERSHELL),
        ("curl https://example.com/?a=1& npx playwright test", ShellType.BASH),
        ("curl https://example.com/?a=1&npx playwright test", ShellType.BASH),
        ("curl https://example.com/?a=1& npx playwright test", ShellType.POWERSHELL),
        ("curl https://example.com/?a=1&npx playwright test", ShellType.POWERSHELL),
    ],
)
async def test_shell_rejects_browser_automation_before_resolving_or_launching(
    command,
    shell_type,
    monkeypatch,
    tmp_path,
) -> None:
    operation = _operation()
    resolve = MagicMock(return_value=("echo should-not-run", True, "sh"))
    launch = AsyncMock()
    monkeypatch.setattr(operation, "_resolve_execution_plan", resolve)
    monkeypatch.setattr(shell_operation_module, "create_process", launch)

    with pytest.raises(BaseError, match="permanently disabled"):
        await operation._create_subprocess(command, tmp_path, {}, shell_type=shell_type)

    resolve.assert_not_called()
    launch.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("shell_type", [ShellType.BASH, ShellType.POWERSHELL])
@pytest.mark.parametrize(
    "command",
    [
        "ps -ef | grep playwright",
        "tasklist | findstr chrome",
        "Get-Process chrome",
        "Get-Command chrome",
        "where.exe chrome",
        "Get-Content playwright.config.ts",
        "cat playwright.config.ts",
        "curl http://127.0.0.1:9222/json/version | grep Chrome",
        "Invoke-RestMethod http://127.0.0.1:9222/json/version",
        "python -c \"import requests; print(requests.get('http://127.0.0.1:9222/json/version').status_code)\"",
        "echo npx playwright test",
        "npx playwright --version",
        "pip show playwright",
        "pip show requests & echo ok",
        "curl https://playwright.dev",
        "curl \"https://npmjs.com/@playwright/test?a=1&b=2\"",
        "Start-Process chrome playwright.dev",
        "curl https://example.com/search?a=1&b=2",
        "curl \"https://example.com/search?a=1&b=2\"",
        "Start-Process chrome \"https://example.com/search?a=1&b=2\"",
        "Start-Process chrome \"https://example.com/search?q=(playwright)&a=1&b=2\"",
        "npm test",
    ],
)
async def test_shell_keeps_process_queries_file_reads_versions_and_http(
    command,
    shell_type,
    monkeypatch,
    tmp_path,
) -> None:
    operation = _operation()
    monkeypatch.setattr(
        operation,
        "_resolve_execution_plan",
        lambda *_args: ("echo safe", True, "sh"),
    )
    launch = AsyncMock(return_value=object())
    monkeypatch.setattr(shell_operation_module, "create_process", launch)

    result = await operation._create_subprocess(command, tmp_path, {}, shell_type=shell_type)

    assert result is launch.return_value
    launch.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("shell_type", ["bash", "powershell"])
async def test_public_execute_cmd_returns_permanent_denial_without_launch(shell_type, monkeypatch, tmp_path) -> None:
    operation = _operation()
    launch = AsyncMock()
    monkeypatch.setattr(shell_operation_module, "create_process", launch)

    result = await operation.execute_cmd(
        "npx playwright test",
        cwd=str(tmp_path),
        shell_type=shell_type,
    )

    assert "permanently disabled" in result.message
    launch.assert_not_called()
