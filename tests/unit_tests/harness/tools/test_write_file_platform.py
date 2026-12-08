# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

from __future__ import annotations

from pathlib import Path

import pytest
import pytest_asyncio

from openjiuwen.core.runner import Runner
from openjiuwen.core.sys_operation import LocalWorkConfig, OperationMode, SysOperationCard
from openjiuwen.core.sys_operation.cwd import init_cwd
from openjiuwen.harness.security import script_safety
from openjiuwen.harness.tools import EditFileTool, WriteFileTool


@pytest_asyncio.fixture(name="write_env")
async def write_env_fixture(tmp_path: Path):
    await Runner.start()
    card_id = "test_write_file_platform_op"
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


def _has_lone_lf(raw: bytes) -> bool:
    return b"\n" in raw.replace(b"\r\n", b"")


@pytest.mark.asyncio
async def test_write_batch_forces_crlf(write_env) -> None:
    operation, workspace = write_env
    path = workspace / "build.bat"
    result = await WriteFileTool(operation).invoke(
        {"file_path": str(path), "content": "@echo off\necho ok\n"},
    )
    assert result.success is True
    raw = path.read_bytes()
    assert b"\r\n" in raw
    assert _has_lone_lf(raw) is False


@pytest.mark.asyncio
async def test_write_batch_uses_active_code_page(
    write_env, monkeypatch: pytest.MonkeyPatch,
) -> None:
    operation, workspace = write_env
    monkeypatch.setattr(script_safety, "active_code_page_encoding", lambda: "gbk")
    path = workspace / "build.bat"
    result = await WriteFileTool(operation).invoke(
        {"file_path": str(path), "content": "@echo off\nREM 中文\n"},
    )
    assert result.success is True
    raw = path.read_bytes()
    assert b"\r\n" in raw
    assert "中文".encode("gbk") in raw


@pytest.mark.asyncio
async def test_write_batch_rejects_unsafe_recursive_delete(write_env) -> None:
    operation, workspace = write_env
    path = workspace / "build.bat"
    result = await WriteFileTool(operation).invoke(
        {
            "file_path": str(path),
            "content": 'set "BUILD_DIR=%~f3"\nrmdir /s /q "%BUILD_DIR%"\n',
        },
    )
    assert result.success is False
    assert "[SCRIPT_SAFETY]" in (result.error or "")
    assert path.exists() is False


@pytest.mark.asyncio
async def test_write_batch_allows_workspace_scoped_delete(write_env) -> None:
    operation, workspace = write_env
    path = workspace / "build.bat"
    result = await WriteFileTool(operation).invoke(
        {"file_path": str(path), "content": "@echo off\nrmdir /s /q build\n"},
    )
    assert result.success is True
    assert path.exists() is True


@pytest.mark.asyncio
async def test_write_powershell_adds_bom_for_non_ascii(write_env) -> None:
    operation, workspace = write_env
    path = workspace / "build.ps1"
    result = await WriteFileTool(operation).invoke(
        {"file_path": str(path), "content": "Write-Host 你好\n"},
    )
    assert result.success is True
    assert path.read_bytes().startswith(b"\xef\xbb\xbf")


@pytest.mark.asyncio
async def test_write_shell_uses_lf(write_env) -> None:
    operation, workspace = write_env
    path = workspace / "build.sh"
    result = await WriteFileTool(operation).invoke(
        {"file_path": str(path), "content": "echo a\r\necho b\r\n"},
    )
    assert result.success is True
    assert b"\r" not in path.read_bytes()


@pytest.mark.asyncio
async def test_edit_new_batch_forces_crlf(write_env) -> None:
    operation, workspace = write_env
    path = workspace / "new.bat"
    result = await EditFileTool(operation).invoke(
        {"file_path": str(path), "old_string": "", "new_string": "@echo off\necho ok\n"},
    )
    assert result.success is True
    raw = path.read_bytes()
    assert b"\r\n" in raw
    assert _has_lone_lf(raw) is False


def test_detect_encoding_recognizes_gbk_batch() -> None:
    raw = "REM 中文".encode("gbk")
    assert WriteFileTool._detect_encoding(raw, "build.bat") == "gbk"
    assert WriteFileTool._detect_encoding(raw, "notes.txt") == "utf-8"


def test_detect_encoding_recognizes_utf8_bom() -> None:
    raw = b"\xef\xbb\xbfWrite-Host 1"
    assert WriteFileTool._detect_encoding(raw, "build.ps1") == "utf-8-sig"


def test_detect_encoding_falls_back_to_gbk_when_acp_cannot_decode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(script_safety, "active_code_page_encoding", lambda: "cp1252")
    raw = "REM 中文".encode("gbk")
    assert WriteFileTool._detect_encoding(raw, "build.bat") == "gbk"
