# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""GitCode issue #7658: Chinese text through Git Bash on a cp936 Windows host."""

import locale
import os
import sys
from pathlib import Path

import pytest

from openjiuwen.core.sys_operation import LocalWorkConfig, OperationMode
from openjiuwen.core.sys_operation.local import shell_operation as shell_module
from openjiuwen.core.sys_operation.local.shell_operation import ShellOperation
from openjiuwen.core.sys_operation.managed_shell import ManagedShellRun, managed_shell_scope

TEXT = "# 项目周报\n## 本周进展\n- 完成中文文档写作测试\n"
HEREDOC = f"cat > report.md <<'EOF'\n{TEXT}EOF\ncat report.md"
LOCALE_NAMES = ("LC_ALL", "LC_CTYPE", "LANG")

windows_git_bash = pytest.mark.skipif(
    os.name != "nt" or shell_module._available_git_bash() is None, reason="requires Git Bash on Windows",
)

code_page_936 = pytest.mark.skipif(
    os.name != "nt" or locale.getencoding() != "cp936", reason="requires Windows with code page 936",
)


@pytest.fixture(name="shell")
def shell_fixture(monkeypatch: pytest.MonkeyPatch) -> ShellOperation:
    for name in LOCALE_NAMES:
        monkeypatch.delenv(name, raising=False)
    # Keep the test meaningful on hosts with another code page or Python UTF-8 mode.
    monkeypatch.setattr(shell_module.locale, "getencoding", lambda: "cp936")
    return ShellOperation(
        name="shell", mode=OperationMode.LOCAL, description="", run_config=LocalWorkConfig(shell_allowlist=None),
    )


async def _run(shell: ShellOperation, command: str, cwd: Path, entry: str, shell_type: str = "bash") -> str:
    if entry == "stream":
        chunks = [chunk async for chunk in shell.execute_cmd_stream(command, cwd=str(cwd), shell_type=shell_type,
                                                                   options={"chunk_size": 5})]
        return "".join(chunk.data.text or "" for chunk in chunks if chunk.data.type == "stdout")
    if entry == "managed":
        run = ManagedShellRun(10_000)
        with managed_shell_scope(shell, run):
            await shell.execute_cmd(command, cwd=str(cwd), shell_type=shell_type)
        return run.stdout
    result = await shell.execute_cmd(command, cwd=str(cwd), shell_type=shell_type)
    return result.data.stdout


@windows_git_bash
@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["invoke", "stream", "managed"])
@pytest.mark.parametrize("inherited", [{}, {"LANG": "C.GBK"}, {"LC_ALL": "zh_CN.GBK"}])
async def test_heredoc_is_stored_as_utf8(
        shell: ShellOperation, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: str, inherited: dict[str, str],
) -> None:
    for name, value in inherited.items():
        monkeypatch.setenv(name, value)
    output = await _run(shell, HEREDOC, tmp_path, entry)
    assert (tmp_path / "report.md").read_bytes().decode("utf-8") == TEXT
    assert output == TEXT


@windows_git_bash
@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["invoke", "stream", "managed"])
async def test_utf8_file_and_code_page_program_in_one_command(
        shell: ShellOperation, tmp_path: Path, entry: str,
) -> None:
    (tmp_path / "utf8.md").write_bytes(TEXT.encode("utf-8"))
    (tmp_path / "native.py").write_bytes(b"import sys\nsys.stdout.buffer.write('\\u4e2d\\u6587\\n'.encode('gbk'))\n")
    python = Path(sys.executable).as_posix()
    output = await _run(shell, f"cat utf8.md; '{python}' native.py", tmp_path, entry)
    assert output == TEXT + "中文\n"


@windows_git_bash
@pytest.mark.asyncio
async def test_background_heredoc_and_early_error(shell: ShellOperation, tmp_path: Path,
                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LANG", "C.GBK")
    result = await shell.execute_cmd_background(
        f"cat > report.md <<'EOF'\n{TEXT}EOF\nprintf '\\xd6\\xd0\\xce\\xc4' >&2; exit 3",
        cwd=str(tmp_path), shell_type="bash", grace=10,
    )
    assert (tmp_path / "report.md").read_bytes().decode("utf-8") == TEXT
    assert "中文" in result.message


# The GBK bytes of this word are also valid UTF-8, so trying UTF-8 first would garble it.
AMBIGUOUS = "目录"


@code_page_936
@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["invoke", "stream", "managed"])
@pytest.mark.parametrize(("shell_type", "command"), [
    ("cmd", f"echo {AMBIGUOUS}"),
    ("powershell", f"Write-Output '{AMBIGUOUS}'"),
    ("auto", f"echo {AMBIGUOUS}"),
    ("auto", f"powershell -Command \"Write-Output '{AMBIGUOUS}'\""),
])
async def test_cmd_and_powershell_output_uses_the_code_page(
        shell: ShellOperation, tmp_path: Path, entry: str, shell_type: str, command: str,
) -> None:
    assert (await _run(shell, command, tmp_path, entry, shell_type)).strip() == AMBIGUOUS


@code_page_936
@pytest.mark.asyncio
@pytest.mark.parametrize(("shell_type", "command"), [
    ("cmd", f"echo {AMBIGUOUS}>&2& exit 3"),
    ("powershell", f"[Console]::Error.WriteLine('{AMBIGUOUS}'); exit 3"),
])
async def test_cmd_and_powershell_background_error_uses_the_code_page(
        shell: ShellOperation, tmp_path: Path, shell_type: str, command: str,
) -> None:
    result = await shell.execute_cmd_background(command, cwd=str(tmp_path), shell_type=shell_type, grace=10)
    assert AMBIGUOUS in result.message


@windows_git_bash
@code_page_936
@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["invoke", "stream", "managed"])
async def test_git_bash_started_from_cmd_matches_the_code_page(
        shell: ShellOperation, tmp_path: Path, entry: str,
) -> None:
    command = f'"{shell_module._available_git_bash()}" -c "echo 中文"'
    assert await _run(shell, command, tmp_path, entry, "cmd") == "中文\n"


@windows_git_bash
@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["invoke", "stream", "managed"])
async def test_auto_selected_bash_uses_utf8(shell: ShellOperation, tmp_path: Path, entry: str) -> None:
    assert await _run(shell, HEREDOC, tmp_path, entry, "auto") == TEXT
    assert (tmp_path / "report.md").read_bytes().decode("utf-8") == TEXT


@pytest.mark.parametrize(("env", "explicit", "expected"), [
    ({}, None, {"LANG": "C.UTF-8"}),
    ({"LANG": "C.GBK", "LC_ALL": "C.GBK", "LC_CTYPE": "C"}, None, {"LANG": "C.UTF-8"}),
    ({"LANG": "zh_CN.UTF-8", "LC_ALL": "en_US.utf8"}, None, {"LANG": "zh_CN.UTF-8", "LC_ALL": "en_US.utf8"}),
    ({"LANG": "C.GBK"}, {"LANG": "C.GBK"}, {"LANG": "C.GBK"}),
    ({}, {"LANG": None}, {}),
])
def test_only_inherited_legacy_locales_are_replaced(
        monkeypatch: pytest.MonkeyPatch, env: dict[str, str], explicit: dict[str, str | None] | None,
        expected: dict[str, str],
) -> None:
    monkeypatch.setattr(shell_module.os, "name", "nt")
    ShellOperation._set_windows_locale(env, explicit, code_page=False)
    assert env == expected


def test_requested_output_encoding_wins() -> None:
    for code_page in (True, False):
        assert ShellOperation._output_encodings({"encoding": "gbk"}, code_page) == ("gbk", None)


@pytest.mark.parametrize(("explicit", "expected"), [(None, "C.GBK"), ({"LANG": "C.UTF-8"}, "C.UTF-8")])
def test_code_page_shells_get_a_matching_locale(
        monkeypatch: pytest.MonkeyPatch, explicit: dict[str, str | None] | None, expected: str,
) -> None:
    monkeypatch.setattr(shell_module.os, "name", "nt")
    monkeypatch.setattr(shell_module.locale, "getencoding", lambda: "cp936")
    env = {"LANG": "C.UTF-8"}
    ShellOperation._set_windows_locale(env, explicit, code_page=True)
    assert env == {"LANG": expected}
