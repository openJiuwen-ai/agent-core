# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Locate bash and sh, so that prompts and command execution agree on what is available."""

import os
import shutil
from collections.abc import Iterator
from pathlib import Path

_WSL_BASH_SUFFIXES = (
    "\\system32\\bash.exe",
    "\\sysnative\\bash.exe",
    "\\windowsapps\\bash.exe",
)
# git.exe is at most this deep below the installation: mingw64/libexec/git-core/git.exe.
_MAX_GIT_DEPTH = 3
# Toolchain directory of a Git for Windows build and the MSYSTEM its launcher sets.
_GIT_TOOLCHAINS = (("clangarm64", "CLANGARM64"), ("mingw64", "MINGW64"), ("mingw32", "MINGW32"))


def _is_windows() -> bool:
    return os.name == "nt"


def is_wsl_bash_path(path: str) -> bool:
    """Whether the path is a Windows stub that starts bash inside WSL."""
    return path.replace("/", "\\").lower().endswith(_WSL_BASH_SUFFIXES)


def _installation_root(bash: Path) -> Path:
    """Return the installation of ``<root>/usr/bin/bash.exe`` or ``<root>/bin/bash.exe``."""
    root = bash.parent.parent
    return root.parent if root.name.lower() == "usr" else root


def _bash_in(root: Path) -> tuple[Path, Path]:
    # bin/bash.exe only launches usr/bin/bash.exe. Killing the launcher leaves the
    # real shell running with the inherited output pipes, so it is the second choice.
    return root / "usr" / "bin" / "bash.exe", root / "bin" / "bash.exe"


def _without_launcher(bash: Path) -> Path:
    """Replace a Git for Windows launcher with the shell it would start."""
    real = _bash_in(_installation_root(bash))[0]
    return real if bash.name.lower() == "bash.exe" and os.path.isfile(real) else bash


def git_bash_candidates() -> Iterator[Path]:
    """Yield possible Git Bash executables, best first; they need not exist."""
    for name in ("GIT_BASH", "GIT_BASH_PATH"):
        configured = os.environ.get(name, "").strip().strip('"')
        if configured:
            yield _without_launcher(Path(os.path.expandvars(configured)).expanduser())

    for name, parts in (
        ("ProgramFiles", ("Git",)),
        ("ProgramFiles(x86)", ("Git",)),
        ("LocalAppData", ("Programs", "Git")),
    ):
        base = os.environ.get(name)
        if base:
            yield from _bash_in(Path(base, *parts))

    git = shutil.which("git")
    if git:
        # The depth differs between cmd/git.exe, bin/git.exe and mingw64/bin/git.exe.
        for root in Path(git).parents[1:_MAX_GIT_DEPTH + 1]:
            if root != root.parent:  # Never probe a drive root such as C:\usr\bin.
                yield from _bash_in(root)


def available_git_bash() -> str | None:
    """Return the Git Bash executable on Windows, never a WSL stub."""
    if not _is_windows():
        return None
    for candidate in git_bash_candidates():
        # Unlike Path.is_file(), isfile() is also False for an inaccessible location.
        if os.path.isfile(candidate) and not is_wsl_bash_path(str(candidate)):
            return str(candidate)
    return None


def available_bash(*, allow_wsl: bool = True) -> str | None:
    """Return bash, preferring Git Bash on Windows; WSL is only a last resort."""
    git_bash = available_git_bash()
    if git_bash:
        return git_bash
    resolved = shutil.which("bash")
    if not resolved or not _is_windows():
        return resolved
    if is_wsl_bash_path(resolved):
        return resolved if allow_wsl else None
    return str(_without_launcher(Path(resolved)))


def available_sh() -> str | None:
    """Return sh, preferring the one that belongs to Git Bash on Windows."""
    git_bash = available_git_bash()
    if git_bash:
        bash = Path(git_bash)
        for candidate in (_installation_root(bash) / "usr" / "bin" / "sh.exe", bash.with_name("sh.exe")):
            if os.path.isfile(candidate):
                return str(candidate)
    return shutil.which("sh")


def git_bash_environment(bash: str) -> dict[str, str]:
    """Return the variables a login shell needs when the launcher is bypassed.

    The launcher sets MSYSTEM, from which /etc/profile derives PATH. Without it
    the shell cannot find the git it was installed with. cmd/git.exe identifies
    Git for Windows even if the launcher is missing; other bash builds, such as
    MSYS2, keep their own default although they may have the same toolchains.
    """
    path = Path(bash)
    root = _installation_root(path)
    if not _is_windows() or path != _bash_in(root)[0] or not os.path.isfile(root / "cmd" / "git.exe"):
        return {}
    for directory, msystem in _GIT_TOOLCHAINS:
        if os.path.isdir(root / directory / "bin"):
            return {"MSYSTEM": msystem}
    return {}
