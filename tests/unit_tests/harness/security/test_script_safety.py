# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

from __future__ import annotations

import os
from pathlib import Path

import pytest

from openjiuwen.harness.security import script_safety


@pytest.fixture(name="workspace")
def workspace_fixture(tmp_path: Path) -> Path:
    return tmp_path


def _dangerous(text: str, workspace: Path) -> bool:
    return any(intent.dangerous for intent in script_safety.scan_script_text(text, workspace))


@pytest.mark.parametrize(
    "text",
    [
        'rmdir /s /q "%BUILD_DIR%"',
        'rmdir /s /q "%~f3"',
        "rd /s /q \"D:\\\"",
        "rd /s /q \"D:\\..\"",
        "Remove-Item -Recurse -Force $env:BUILD_DIR",
        'rm -rf "D:/victim"',
        "rm -rf /d/victim",
        'del /s /q "%BUILD_DIR%\\*"',
        "find D:\\ -delete",
        'shutil.rmtree("D:/victim")',
        "shutil.rmtree(build_dir)",
        'robocopy src "D:/dest" /MIR',
        'rsync -a --delete src/ "D:/dest"',
        "git -C D:\\ clean -fdx",
    ],
)
def test_recursive_deletes_with_unsafe_targets_are_dangerous(
    text: str, workspace: Path,
) -> None:
    assert _dangerous(text, workspace) is True


@pytest.mark.parametrize(
    "text",
    [
        "rmdir /s /q build",
        "rd /s /q build\\harmony",
        "rm -rf build",
        'del /s /q "build\\*"',
        'del /s /q "%TEMP%\\ilms_sign"',
        "Remove-Item -Recurse -Force .\\build",
        "find . -delete",
        "git clean -fdx",
        'shutil.rmtree("build")',
    ],
)
def test_workspace_scoped_deletes_remain_allowed(
    text: str, workspace: Path,
) -> None:
    assert _dangerous(text, workspace) is False


def test_drive_root_is_catastrophic(workspace: Path) -> None:
    intents = script_safety.scan_script_text('rmdir /s /q "D:\\"', workspace)
    assert intents
    assert intents[0].catastrophic is True


def test_parent_path_is_unresolvable(workspace: Path) -> None:
    intents = script_safety.scan_script_text('rmdir /s /q "build\\..\\.."', workspace)
    assert intents
    assert intents[0].unresolvable is True


def test_msys_drive_root_is_normalized(workspace: Path) -> None:
    intents = script_safety.scan_script_text("rm -rf /d/*", workspace)
    assert intents
    assert intents[0].dangerous is True


def test_check_generated_script_blocks_unsafe_batch(workspace: Path) -> None:
    error = script_safety.check_generated_script(
        "build.bat",
        "@echo off\nrmdir /s /q \"%BUILD_DIR%\"\n",
        workspace,
    )
    assert error is not None
    assert "[SCRIPT_SAFETY]" in error


def test_check_generated_script_allows_safe_batch(workspace: Path) -> None:
    error = script_safety.check_generated_script(
        "build.bat",
        "@echo off\nrmdir /s /q build\n",
        workspace,
    )
    assert error is None


def test_check_generated_script_ignores_non_scripts(workspace: Path) -> None:
    error = script_safety.check_generated_script(
        "notes.txt",
        "rm -rf D:\\",
        workspace,
    )
    assert error is None


def test_check_script_invocation_blocks_unsafe_script(
    workspace: Path,
) -> None:
    script = workspace / "build.bat"
    script.write_text(
        '@echo off\nset "BUILD_DIR=%~f3"\nrmdir /s /q "%BUILD_DIR%"\n',
        encoding="utf-8",
    )
    error = script_safety.check_script_invocation(
        'cmd //c build.bat X y "D:\\.."',
        workdir=workspace,
        workspace=workspace,
    )
    assert error is not None
    assert "[SCRIPT_SAFETY]" in error


def test_check_script_invocation_allows_safe_script(workspace: Path) -> None:
    script = workspace / "build.bat"
    script.write_text("@echo off\nrmdir /s /q build\n", encoding="utf-8")
    error = script_safety.check_script_invocation(
        "cmd //c build.bat",
        workdir=workspace,
        workspace=workspace,
    )
    assert error is None


def test_check_script_invocation_blocks_inline_python(workspace: Path) -> None:
    error = script_safety.check_script_invocation(
        "python -c \"import shutil; shutil.rmtree('D:/victim')\"",
        workdir=workspace,
        workspace=workspace,
    )
    assert error is not None
    assert "[SCRIPT_SAFETY]" in error


def test_check_script_invocation_allows_inline_python_print(workspace: Path) -> None:
    error = script_safety.check_script_invocation(
        "python -c \"print('hello')\"",
        workdir=workspace,
        workspace=workspace,
    )
    assert error is None


def test_prepare_batch_text_uses_crlf_and_ansi(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(script_safety, "active_code_page_encoding", lambda: "gbk")
    content, encoding = script_safety.prepare_script_text(
        "build.bat", "@echo off\nREM 中文\n", "utf-8",
    )
    assert encoding == "gbk"
    assert content == "@echo off\r\nREM 中文\r\n"
    assert "中文".encode("gbk") in content.encode("gbk")


def test_prepare_batch_text_ascii_stays_utf8() -> None:
    content, encoding = script_safety.prepare_script_text(
        "build.bat", "@echo off\necho ok\n",
    )
    assert encoding == "utf-8"
    assert content == "@echo off\r\necho ok\r\n"


def test_prepare_powershell_text_adds_bom_for_non_ascii() -> None:
    content, encoding = script_safety.prepare_script_text(
        "build.ps1", "Write-Host 你好\n",
    )
    assert encoding == "utf-8"
    assert content.startswith("\ufeff")
    assert content.encode("utf-8").startswith(b"\xef\xbb\xbf")


def test_prepare_shell_text_uses_lf() -> None:
    content, _ = script_safety.prepare_script_text(
        "build.sh", "echo a\r\necho b\r\n",
    )
    assert "\r" not in content


def test_read_script_text_detects_gbk(tmp_path: Path) -> None:
    script = tmp_path / "gbk.bat"
    script.write_bytes("@echo off\r\nREM 中文\r\n".encode("gbk"))
    text = script_safety.read_script_text(script)
    assert "中文" in text


@pytest.mark.skipif(os.name != "nt", reason="Windows path semantics")
def test_drive_relative_path_is_catastrophic(workspace: Path) -> None:
    intents = script_safety.scan_script_text('rmdir /s /q "D:"', workspace)
    assert intents
    assert intents[0].catastrophic is True


def test_check_script_invocation_blocks_cmd_inline_delete(workspace: Path) -> None:
    error = script_safety.check_script_invocation(
        'cmd /c "rmdir /s /q D:\\"',
        workdir=workspace,
        workspace=workspace,
    )
    assert error is not None
    assert "[SCRIPT_SAFETY]" in error


def test_check_script_invocation_blocks_powershell_file(workspace: Path) -> None:
    script = workspace / "clean.ps1"
    script.write_text('Remove-Item -Recurse -Force "D:/victim"\n', encoding="utf-8")
    error = script_safety.check_script_invocation(
        f'powershell -File "{script}"',
        workdir=workspace,
        workspace=workspace,
    )
    assert error is not None
    assert "[SCRIPT_SAFETY]" in error


def test_check_generated_script_leaves_python_to_execution_guard(
    workspace: Path,
) -> None:
    error = script_safety.check_generated_script(
        "cleanup.py", "import shutil\nshutil.rmtree(build_dir)\n", workspace,
    )
    assert error is None


def test_check_script_invocation_parses_quoted_script_with_args(
    workspace: Path,
) -> None:
    script = workspace / "build.bat"
    script.write_text('rmdir /s /q "%BUILD_DIR%"\n', encoding="utf-8")
    error = script_safety.check_script_invocation(
        'cmd //c "build.bat X y D:\.."',
        workdir=workspace,
        workspace=workspace,
    )
    assert error is not None
    assert "[SCRIPT_SAFETY]" in error


def test_detect_script_payload_skips_interpreter_flags() -> None:
    assert script_safety.detect_script_payload("python -u script.py") == (
        "file", "script.py",
    )
    assert script_safety.detect_script_payload("python -m pytest") is None


def test_detect_script_payload_ignores_echoed_script_name() -> None:
    assert script_safety.detect_script_payload("cmd /c echo build.bat") is None


def test_check_script_invocation_blocks_cmd_chained_delete(workspace: Path) -> None:
    error = script_safety.check_script_invocation(
        'cmd /c "safe.bat & rmdir /s /q D:\\"',
        workdir=workspace,
        workspace=workspace,
    )
    assert error is not None
    assert "[SCRIPT_SAFETY]" in error


def test_single_line_if_delete_is_detected(workspace: Path) -> None:
    assert _dangerous('if exist "D:\\" rmdir /s /q "D:\\"', workspace) is True


def test_single_line_if_echo_is_not_a_delete(workspace: Path) -> None:
    assert _dangerous('if exist "build" echo rmdir /s /q "build"', workspace) is False


def test_multiple_deletes_in_one_segment_are_all_scanned(workspace: Path) -> None:
    intents = script_safety.scan_script_text(
        'if exist "a" ( rmdir /s /q "D:\\" ) else ( rmdir /s /q "E:\\" )',
        workspace,
    )
    assert len(intents) == 2
    assert all(intent.dangerous for intent in intents)


def test_pipeline_delete_without_target_is_unresolvable(workspace: Path) -> None:
    intents = script_safety.scan_script_text(
        "Get-Item x | Remove-Item -Recurse -Force", workspace,
    )
    assert intents
    assert intents[0].unresolvable is True
    assert intents[0].dangerous is True


def test_home_target_is_unresolvable(workspace: Path) -> None:
    intents = script_safety.scan_script_text("rm -rf ~", workspace)
    assert intents
    assert intents[0].unresolvable is True


def test_recursive_delete_without_target_is_unresolvable(workspace: Path) -> None:
    intents = script_safety.scan_script_text("rmdir /s /q", workspace)
    assert intents
    assert intents[0].unresolvable is True
    assert intents[0].dangerous is True


def test_single_line_if_comparison_delete_is_detected(workspace: Path) -> None:
    assert _dangerous('if 1==1 rmdir /s /q "D:\\"', workspace) is True


@pytest.mark.parametrize(
    "text",
    [
        'cmd /c rmdir /s /q "D:\\"',
        'powershell -Command "Remove-Item -Recurse -Force D:\\\\x"',
    ],
)
def test_nested_launcher_delete_is_detected(text: str, workspace: Path) -> None:
    assert _dangerous(text, workspace) is True


def test_echoed_nested_launcher_is_not_a_delete(workspace: Path) -> None:
    assert _dangerous('echo cmd /c rmdir /s /q "D:\\"', workspace) is False
