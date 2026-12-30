# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

import os
import shutil
from pathlib import Path

import pytest

from openjiuwen.core.sys_operation import LocalWorkConfig, OperationMode, SysOperation, SysOperationCard
from openjiuwen.core.sys_operation import shell_discovery as module

REAL_BASH = "usr/bin/bash.exe"
LAUNCHER = "bin/bash.exe"
SH = "usr/bin/sh.exe"


def _install(root: Path, *files: str) -> Path:
    for name in files or (REAL_BASH, LAUNCHER, SH, "cmd/git.exe", "mingw64/bin/git.exe"):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    return root


@pytest.fixture
def windows(monkeypatch):
    """A Windows host without any Git; returns the executables found on PATH."""
    for name in ("GIT_BASH", "GIT_BASH_PATH", "ProgramFiles", "ProgramFiles(x86)", "LocalAppData"):
        monkeypatch.delenv(name, raising=False)
    on_path: dict[str, str] = {}
    monkeypatch.setattr(module, "_is_windows", lambda: True)
    monkeypatch.setattr(module.shutil, "which", on_path.get)
    return on_path


@pytest.mark.parametrize(("variable", "directory"), [
    ("ProgramFiles", "Git"),
    ("ProgramFiles(x86)", "Git"),
    ("LocalAppData", "Programs/Git"),
])
def test_standard_locations_are_found_without_git_on_path(windows, monkeypatch, tmp_path, variable, directory):
    root = _install(tmp_path / directory)
    monkeypatch.setenv(variable, str(tmp_path))
    assert module.available_bash(allow_wsl=False) == str(root / REAL_BASH)
    assert module.available_sh() == str(root / SH)


@pytest.mark.parametrize("git", [
    "cmd/git.exe", "bin/git.exe", "mingw64/bin/git.exe", "mingw64/libexec/git-core/git.exe",
])
@pytest.mark.parametrize("directory", ["Git", "CustomTools"])
def test_installation_is_inferred_from_git(windows, tmp_path, git, directory):
    root = _install(tmp_path / directory)
    windows["git"] = str(root / git)
    assert module.available_git_bash() == str(root / REAL_BASH)
    assert module.available_sh() == str(root / SH)


def test_drive_root_is_never_probed(windows, tmp_path):
    git = Path(tmp_path.anchor, "cmd", "git.exe")
    windows["git"] = str(git)
    assert list(module.git_bash_candidates()) == []


def test_launcher_is_used_only_without_the_real_shell(windows, tmp_path):
    root = _install(tmp_path / "Git", LAUNCHER, "bin/sh.exe")
    windows["git"] = str(root / "cmd/git.exe")
    assert module.available_git_bash() == str(root / LAUNCHER)
    assert module.available_sh() == str(root / "bin/sh.exe")


@pytest.mark.parametrize("variable", ["GIT_BASH", "GIT_BASH_PATH"])
def test_configured_launcher_resolves_to_its_real_shell(windows, monkeypatch, tmp_path, variable):
    configured = _install(tmp_path / "Configured")
    monkeypatch.setenv("ProgramFiles", str(_install(tmp_path / "Git").parent))
    monkeypatch.setenv(variable, f'"{configured / LAUNCHER}"')
    assert module.available_git_bash() == str(configured / REAL_BASH)


def test_missing_configured_path_falls_through(windows, monkeypatch, tmp_path):
    root = _install(tmp_path / "Git")
    monkeypatch.setenv("GIT_BASH", str(tmp_path / "missing.exe"))
    monkeypatch.setenv("ProgramFiles", str(tmp_path))
    assert module.available_git_bash() == str(root / REAL_BASH)


@pytest.mark.parametrize(("path", "expected"), [
    (r"C:\Windows\System32\bash.exe", True),
    ("c:/windows/system32/BASH.EXE", True),
    (r"C:\Windows\Sysnative\bash.exe", True),
    (r"C:\Users\u\AppData\Local\Microsoft\WindowsApps\bash.exe", True),
    (r"C:\Program Files\Git\usr\bin\bash.exe", False),
    (r"C:\msys64\usr\bin\bash.exe", False),
])
def test_wsl_stubs_are_recognised(path, expected):
    assert module.is_wsl_bash_path(path) is expected


@pytest.mark.parametrize("directory", ["System32", "Sysnative", "WindowsApps"])
def test_wsl_is_never_reported_as_git_bash(windows, monkeypatch, tmp_path, directory):
    stub = str(_install(tmp_path / directory, "bash.exe") / "bash.exe")
    monkeypatch.setenv("GIT_BASH", stub)
    windows["bash"] = stub
    assert module.available_git_bash() is None
    assert module.available_bash(allow_wsl=False) is None
    assert module.available_bash() == stub


def test_launcher_on_path_resolves_to_its_real_shell(windows, tmp_path):
    root = _install(tmp_path / "CustomTools")
    windows["bash"] = str(root / LAUNCHER)
    assert module.available_bash(allow_wsl=False) == str(root / REAL_BASH)


def test_other_platforms_use_path_only(monkeypatch, tmp_path):
    monkeypatch.setattr(module, "_is_windows", lambda: False)
    monkeypatch.setenv("ProgramFiles", str(_install(tmp_path / "Git").parent))
    monkeypatch.setattr(module.shutil, "which", {"bash": "/bin/bash", "sh": "/bin/sh"}.get)
    assert module.available_git_bash() is None
    assert module.available_bash(allow_wsl=False) == "/bin/bash"
    assert module.available_sh() == "/bin/sh"
    assert module.git_bash_environment("/usr/bin/bash") == {}


@pytest.mark.parametrize(("directory", "msystem"), [
    ("mingw64", "MINGW64"), ("mingw32", "MINGW32"), ("clangarm64", "CLANGARM64"),
])
def test_bypassed_launcher_environment_matches_the_toolchain(windows, tmp_path, directory, msystem):
    root = _install(tmp_path / "Git", REAL_BASH, LAUNCHER, "cmd/git.exe", f"{directory}/bin/git.exe")
    assert module.git_bash_environment(str(root / REAL_BASH)) == {"MSYSTEM": msystem}
    assert module.git_bash_environment(str(root / LAUNCHER)) == {}


def test_git_for_windows_without_a_launcher_gets_its_environment(windows, tmp_path):
    root = _install(tmp_path / "Git", REAL_BASH, "cmd/git.exe", "mingw64/bin/git.exe")
    assert module.git_bash_environment(str(root / REAL_BASH)) == {"MSYSTEM": "MINGW64"}


def test_other_bash_builds_keep_their_own_environment(windows, tmp_path):
    msys2 = _install(tmp_path / "msys64", REAL_BASH, "mingw64/bin/gcc.exe")
    assert module.git_bash_environment(str(msys2 / REAL_BASH)) == {}


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != "nt" or module.available_git_bash() is None, reason="requires Git Bash on Windows")
async def test_git_bash_finds_its_tools_when_git_is_not_on_path(tmp_path):
    system = Path(os.environ["SystemRoot"], "System32")
    assert shutil.which("git", path=str(system)) is None
    operation = SysOperation(SysOperationCard(
        id="git-bash-discovery", mode=OperationMode.LOCAL,
        work_config=LocalWorkConfig(work_dir=str(tmp_path), shell_allowlist=None),
    ))
    result = await operation.shell().execute_cmd(
        "for tool in git ls grep; do command -v $tool || exit 1; done; pwd -W",
        # MSYSTEM is inherited when the tests themselves run in Git Bash.
        cwd=str(tmp_path), environment={"PATH": str(system), "MSYSTEM": None}, shell_type="bash",
    )
    assert result.data is not None and result.data.exit_code == 0, result
    # A login shell must still start in the requested directory.
    assert Path(result.data.stdout.splitlines()[-1]).samefile(tmp_path)
