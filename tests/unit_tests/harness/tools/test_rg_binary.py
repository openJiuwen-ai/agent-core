# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Tests for ripgrep binary resolution and GNU grep fallback quoting."""

from __future__ import annotations

import os
import shlex
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.sys_operation import OperationMode
from openjiuwen.core.sys_operation.result import ExecuteCmdData, ExecuteCmdResult
from openjiuwen.harness.tools import GrepTool
from openjiuwen.harness.tools import filesystem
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
    assert cmd.startswith("'") or cmd.startswith('"') or cmd.startswith(str(tmp_path))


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


@pytest.mark.level1
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("rg_exit", "options", "programs", "success"),
    [
        (0, {}, ["rg"], True),
        (127, {}, ["rg", "grep"], True),
        (127, {"type": "python"}, ["rg"], False),
        (2, {}, ["rg"], False),
    ],
)
async def test_sandbox_grep_resolves_search_program_on_the_sandbox(
    monkeypatch, rg_exit, options, programs, success,
) -> None:
    resolver = MagicMock(return_value="/host-tools/bin/rg")
    monkeypatch.setattr(filesystem, "resolve_rg_binary", resolver)

    async def execute(command, *, timeout, shell_type):
        assert timeout == 30
        assert shell_type == "auto"
        program = shlex.split(command)[0]
        exit_code = 0 if program == "grep" else rg_exit
        return ExecuteCmdResult(
            code=StatusCode.SUCCESS.code,
            message="ok",
            data=ExecuteCmdData(
                command=command,
                exit_code=exit_code,
                stdout="/sandbox/reports/report.txt:4:service ready" if exit_code == 0 else "",
            ),
        )

    shell = SimpleNamespace(execute_cmd=AsyncMock(side_effect=execute))
    tool = GrepTool(SimpleNamespace(mode=OperationMode.SANDBOX, shell=lambda: shell))

    output = await tool.invoke({"path": "/sandbox/reports", "pattern": "service ready", **options})

    assert [shlex.split(call.args[0])[0] for call in shell.execute_cmd.await_args_list] == programs
    assert output.success is success
    if success:
        assert output.data["content"] == "report.txt:4:service ready"
    resolver.assert_not_called()


@pytest.mark.level1
@pytest.mark.asyncio
@pytest.mark.parametrize("with_ripgrep", [True, False])
async def test_sandbox_single_file_count_uses_the_returned_filename(with_ripgrep) -> None:
    path = "/sandbox/reports/report.txt"

    async def execute(command, **kwargs):
        argv = shlex.split(command)
        if argv[0] == "rg" and not with_ripgrep:
            return ExecuteCmdResult(code=0, message="ok", data=ExecuteCmdData(command=command, exit_code=127))
        filename_flag = "--with-filename" if argv[0] == "rg" else "-H"
        stdout = f"{path}:2" if filename_flag in argv else "2"
        return ExecuteCmdResult(code=0, message="ok", data=ExecuteCmdData(command=command, exit_code=0, stdout=stdout))

    shell = SimpleNamespace(execute_cmd=execute)
    tool = GrepTool(SimpleNamespace(mode=OperationMode.SANDBOX, shell=lambda: shell))

    output = await tool.invoke({"path": path, "pattern": "service ready", "output_mode": "count"})

    assert output.success
    assert output.data["content"] == "report.txt:2"
    assert output.data["numMatches"] == 2
