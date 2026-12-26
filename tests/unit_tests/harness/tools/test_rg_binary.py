# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Tests for ripgrep binary resolution and GNU grep fallback quoting."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from openjiuwen.harness.tools import GrepTool
from openjiuwen.harness.tools import filesystem as filesystem_mod
from openjiuwen.harness.tools import rg_binary as rg_mod


@pytest.fixture(autouse=True)
def _clear_cache(monkeypatch: pytest.MonkeyPatch):
    rg_mod.clear_rg_binary_cache()
    monkeypatch.delenv("OPENJIUWEN_RG", raising=False)
    monkeypatch.delenv("ICODE_RG", raising=False)
    yield
    rg_mod.clear_rg_binary_cache()


def test_resolve_rg_binary_prefers_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = tmp_path / "rg"
    fake.write_text("#!/bin/sh\n", encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("OPENJIUWEN_RG", str(fake))
    rg_mod.clear_rg_binary_cache()
    assert rg_mod.resolve_rg_binary() == str(fake.resolve())


def test_sandbox_rg_candidates_preserve_secondary_paths(tmp_path, monkeypatch) -> None:
    first = tmp_path / "rg-a"
    second = tmp_path / "rg-b"
    for path in (first, second):
        path.write_text("rg", encoding="utf-8")
        path.chmod(0o755)
    monkeypatch.setenv("OPENJIUWEN_RG", str(first))
    monkeypatch.setenv("ICODE_RG", str(second))
    monkeypatch.setattr(rg_mod, "_from_icode_vendor", lambda: str(first.resolve()))
    monkeypatch.setattr(rg_mod.shutil, "which", lambda _: "path-rg")

    assert rg_mod.resolve_rg_binary_candidates() == (
        str(first.resolve()), str(second.resolve()), "path-rg",
    )


def test_build_grep_command_uses_dash_e_and_end_of_options() -> None:
    tool = GrepTool(MagicMock())
    cmd = tool._build_grep_command(
        pattern="--config",
        path="/workspace/ruff",
        glob="*.rs",
        output_mode="content",
        context_before=2,
        context_after=2,
        context_c=None,
        context=None,
        show_line_numbers=True,
        case_insensitive=False,
        multiline=False,
    )
    assert cmd is not None
    assert " -H " in cmd
    assert " -e " in cmd
    assert " -- " in cmd
    assert "grep: unrecognized option" not in cmd
    # Pattern must not appear as a bare argv that grep could treat as a flag.
    assert " -e '--config' -- " in cmd or ' -e "--config" -- ' in cmd or " -e --config -- " in cmd


def test_build_rg_command_quotes_custom_binary_path(tmp_path: Path) -> None:
    tool = GrepTool(MagicMock())
    rg = tmp_path / "my rg"
    rg.write_text("x", encoding="utf-8")
    cmd = tool._build_rg_command(
        pattern="foo",
        path="/tmp",
        glob=None,
        output_mode="content",
        context_before=None,
        context_after=None,
        context_c=None,
        context=None,
        show_line_numbers=True,
        case_insensitive=False,
        file_type=None,
        multiline=False,
        rg_path=str(rg),
    )
    assert str(rg) in cmd or "my rg" in cmd
    command = cmd.removeprefix("& ")
    assert command.startswith("'") or command.startswith('"') or command.startswith(str(tmp_path))


@pytest.mark.parametrize(
    ("platform_name", "prefix"),
    [("nt", "& "), ("posix", "")],
)
def test_build_rg_command_uses_platform_command_invocation(
    monkeypatch: pytest.MonkeyPatch, platform_name: str, prefix: str,
) -> None:
    tool = GrepTool(MagicMock())
    monkeypatch.setattr(filesystem_mod.os, "name", platform_name)

    cmd = tool._build_rg_command(
        pattern="foo",
        path="/tmp",
        glob=None,
        output_mode="content",
        context_before=None,
        context_after=None,
        context_c=None,
        context=None,
        show_line_numbers=True,
        case_insensitive=False,
        file_type=None,
        multiline=False,
        rg_path=r"C:\\Tools\\rg.exe",
    )

    assert cmd.startswith(prefix)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stdout", "stderr", "expected_success"),
    [("", "", True), ("", "rg: regex parse error", False)],
)
async def test_invoke_distinguishes_no_match_from_exit_code_one_error(
    tmp_path: Path,
    stdout: str,
    stderr: str,
    expected_success: bool,
) -> None:
    shell = MagicMock()
    shell.execute_cmd = AsyncMock(return_value=SimpleNamespace(
        code=filesystem_mod.StatusCode.SUCCESS.code,
        message="",
        data=SimpleNamespace(stdout=stdout, stderr=stderr, exit_code=1),
    ))
    operation = MagicMock()
    operation.shell.return_value = shell
    tool = GrepTool(operation)

    with patch.object(filesystem_mod, "resolve_rg_binary", return_value="rg"):
        result = await tool.invoke({"pattern": "foo", "path": str(tmp_path)})

    assert result.success is expected_success
    assert result.error == (stderr if not expected_success else None)


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell invocation")
@pytest.mark.parametrize("exit_code, stderr, expected_success, expected_exit_code", [
    (GrepTool._POWERSHELL_RG_NO_MATCH, "", True, 1),
    (GrepTool._POWERSHELL_RG_NO_MATCH, "rg: warning", True, 1),
    (1, "PowerShell ParserError: UnexpectedToken", False, 1),
    (2, "rg: regex parse error", False, 2),
])
async def test_powershell_rg_distinguishes_no_matches_from_errors(
    tmp_path, monkeypatch, exit_code, stderr, expected_success, expected_exit_code,
) -> None:
    operation = MagicMock(sandbox_gateway_config=None)
    operation.shell.return_value.execute_cmd = AsyncMock(return_value=SimpleNamespace(
        code=0, data=SimpleNamespace(stdout="", stderr=stderr, exit_code=exit_code),
    ))
    monkeypatch.setattr(filesystem_mod, "resolve_rg_binary", lambda: "rg")
    tool = GrepTool(operation)

    result = await tool.invoke({"pattern": "hello", "path": str(tmp_path)})

    assert result.success is expected_success
    assert result.data["exit_code"] == expected_exit_code
    assert result.data["stderr"] == stderr
    expected_text = "No matches found." if expected_success else stderr or f"Search failed with exit code {exit_code}."
    assert tool.render_for_llm(result) == expected_text


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("rs", "rust"),
        (".rs", "rust"),
        ("Rust", "rust"),
        ("py", "py"),
        ("python", "py"),
        ("ts", "ts"),
        ("tsx", "ts"),
        (".tsx", "ts"),
        ("jsx", "js"),
        ("javascript", "js"),
        ("unknownlang", "unknownlang"),
        ("MyType", "MyType"),
        (".CustomType", ".CustomType"),
        ("", None),
        (None, None),
    ],
)
def test_normalize_rg_file_type(raw: str | None, expected: str | None) -> None:
    assert GrepTool._normalize_rg_file_type(raw) == expected


def test_resolve_rg_binary_picks_up_runtime_env_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = tmp_path / "rg-a"
    second = tmp_path / "rg-b"
    for path in (first, second):
        path.write_text("#!/bin/sh\n", encoding="utf-8")
        path.chmod(0o755)

    monkeypatch.setenv("OPENJIUWEN_RG", str(first))
    assert rg_mod.resolve_rg_binary() == str(first.resolve())

    monkeypatch.setenv("OPENJIUWEN_RG", str(second))
    assert rg_mod.resolve_rg_binary() == str(second.resolve())

    monkeypatch.delenv("OPENJIUWEN_RG", raising=False)
    # Falls through to PATH / vendor; just ensure env clear is observed.
    assert rg_mod.resolve_rg_binary() != str(second.resolve())


def test_build_rg_command_uses_normalized_rust_type() -> None:
    tool = GrepTool(MagicMock())
    normalized = GrepTool._normalize_rg_file_type("rs")
    cmd = tool._build_rg_command(
        pattern="--config",
        path="/workspace/ruff",
        glob="*.rs",
        output_mode="content",
        context_before=2,
        context_after=2,
        context_c=None,
        context=None,
        show_line_numbers=True,
        case_insensitive=False,
        file_type=normalized,
        multiline=False,
        rg_path="rg",
    )
    assert "--type rust" in cmd or "--type 'rust'" in cmd or '--type "rust"' in cmd
    assert "--type rs" not in cmd
