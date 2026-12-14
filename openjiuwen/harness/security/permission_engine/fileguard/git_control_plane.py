# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Location-independent, once-exact protection for Git execution control files.

The fixed hook-name floor covers custom ``core.hooksPath`` values, bare
repositories and separate GitDirs without invoking Git on an untrusted
repository. Explicit Git management paths additionally cover custom hook file
names and redirection metadata. Reads and inactive ``*.sample`` writes are not
changed by this guard.
"""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from openjiuwen.harness.security.permission_engine.fileguard.path_extract import (
    extract_accesses_native,
)
from openjiuwen.harness.security.permission_engine.models import (
    PermissionLevel,
    PermissionResult,
)

# Single source of truth for both this guard and JiuwenSwarm's hooks-disabled
# directory validation. Do not copy this list into product code.
GIT_HOOK_BASENAMES = frozenset({
    "applypatch-msg",
    "commit-msg",
    "fsmonitor-watchman",
    "p4-changelist",
    "p4-post-changelist",
    "p4-pre-submit",
    "p4-prepare-changelist",
    "post-applypatch",
    "post-checkout",
    "post-commit",
    "post-index-change",
    "post-merge",
    "post-receive",
    "post-rewrite",
    "post-update",
    "pre-applypatch",
    "pre-auto-gc",
    "pre-commit",
    "pre-merge-commit",
    "pre-push",
    "pre-rebase",
    "pre-receive",
    "prepare-commit-msg",
    "proc-receive",
    "push-to-checkout",
    "reference-transaction",
    "sendemail-validate",
    "update",
})

GIT_CONTROL_PLANE_RULE = "immutable_project_execution_config"
_MUTATING_ACTIONS = frozenset({"write", "exec", "delete"})
_REDIRECT_BASENAMES = frozenset({"config.worktree", "gitdir", "commondir"})


def canonical_git_control_path(path: Path) -> str:
    """Canonicalize an absolute path and, on Windows, collapse NTFS ADS to its base file."""
    if not isinstance(path, Path) or not path.is_absolute():
        raise ValueError("Git control-plane access requires an absolute Path")
    candidate = path.expanduser()
    # Alternate streams share the base file's hook/config policy. Keep a drive
    # or UNC anchor intact and remove only the first colon in the tail. POSIX
    # allows ':' in ordinary file names, where collapsing would hide the rest
    # of the path from the protected-set check.
    drive = candidate.drive
    if drive:
        tail = str(candidate)[len(drive):]
        candidate = Path(drive + tail.split(":", 1)[0])
    try:
        value = candidate.resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        # A failed canonicalization is not evidence that a path is ordinary.
        # Engine callers convert this to DENY; display helpers may catch it.
        raise ValueError("Git control-plane path cannot be canonicalized") from exc
    return os.path.normcase(os.path.normpath(str(value)))


def _parts(canonical: str) -> list[str]:
    return [part.lower() for part in canonical.replace("\\", "/").split("/") if part]


def _git_hooks_tree(parts: list[str]) -> bool:
    for index, part in enumerate(parts[:-1]):
        following = parts[index + 1:]
        is_git_dir = part == ".git" or part.endswith(".git")
        if is_git_dir and following[:1] == ["hooks"]:
            return True
        if part == ".git" and following:
            # Linked worktrees and submodules keep their real GitDir below the
            # containing repository's .git directory.
            if following[0] in {"modules", "worktrees"} and "hooks" in following[1:]:
                return True
    return False


def _standard_hook_name(name: str) -> bool:
    return any(name == hook or name.startswith(f"{hook}.") for hook in GIT_HOOK_BASENAMES)


def _git_config(canonical: str, parts: list[str], name: str) -> bool:
    if name == ".git" or name in _REDIRECT_BASENAMES:
        return True
    if name != "config":
        return False
    # .git/config, submodule config and the conventional bare <repo>.git/config.
    return ".git" in parts[:-1] or (len(parts) > 1 and parts[-2].endswith(".git"))


def classify_git_control_plane(path: Path, action: str) -> tuple[str, str] | None:
    """Return ``(category, canonical_path)`` for a protected mutation."""
    if action == "read":
        return None
    if action not in _MUTATING_ACTIONS:
        raise ValueError(f"Unsupported Git control-plane action: {action}")
    canonical = canonical_git_control_path(path)
    parts = _parts(canonical)
    if not parts:
        return None
    name = parts[-1]
    hooks_tree = _git_hooks_tree(parts)
    inactive_sample = name.endswith(".sample") and action in {"write", "delete"}
    if not inactive_sample and (hooks_tree or _standard_hook_name(name)):
        return "hook", canonical
    if _git_config(canonical, parts, name):
        return "redirect", canonical
    return None


def is_git_control_plane_result(result: PermissionResult) -> bool:
    """Identify Git-specific display copy without changing the legacy rule id."""
    for raw in result.external_paths or []:
        try:
            if classify_git_control_plane(Path(raw), "write") is not None:
                return True
        except (OSError, RuntimeError, ValueError):
            continue
    return False


class GitControlPlaneGuard:
    """Apply the same ASK once/exact floor to tool args and native resources."""

    def __init__(self, permission_config: Mapping[str, Any] | None = None) -> None:
        self._permission_config = permission_config

    def evaluate(
        self,
        tool_name: str,
        tool_args: Mapping[str, Any],
        workspace: Path | None = None,
    ) -> PermissionResult | None:
        accesses = extract_accesses_native(
            tool_name,
            dict(tool_args),
            workspace or Path.cwd(),
            self._permission_config,
        )
        return self.evaluate_accesses([(path, action) for path, action, _source in accesses])

    @staticmethod
    def evaluate_accesses(accesses: Sequence[tuple[Path, str]]) -> PermissionResult | None:
        if isinstance(accesses, (str, bytes)):
            raise ValueError("Invalid Git control-plane resource collection")
        canonical: list[str] = []
        matches: list[tuple[str, str, str]] = []
        for access in accesses:
            if not isinstance(access, (tuple, list)) or len(access) != 2:
                raise ValueError("Invalid Git control-plane resource")
            path, action = access
            if action not in {"read", *_MUTATING_ACTIONS}:
                raise ValueError(f"Unsupported Git control-plane action: {action}")
            if action == "read":
                # Reads never match the protected set. A read that cannot be
                # canonicalized (for example a Windows-style path on POSIX)
                # must not turn an otherwise ordinary batch into a fail-closed
                # denial; every mutating sibling is still validated below.
                try:
                    canonical.append(canonical_git_control_path(path))
                except (OSError, RuntimeError, ValueError):
                    continue
                continue
            normalized = canonical_git_control_path(path)
            canonical.append(normalized)
            match = classify_git_control_plane(path, action)
            if match is not None:
                matches.append((match[0], match[1], action))
        if not matches:
            return None
        category = "hook" if any(item[0] == "hook" for item in matches) else "redirect"
        targets = "、".join(dict.fromkeys(item[1] for item in matches))
        return PermissionResult(
            permission=PermissionLevel.ASK,
            matched_rule=GIT_CONTROL_PLANE_RULE,
            reason=(
                f"Git 控制面{category}变更需要当次精确授权：{targets}。"
                "该文件可能在今后的 checkout、commit、push 等 Git 操作中自动执行命令；"
                "不得改用其他路径、编码、脚本或重命名绕过。"
            ),
            # Preserve the complete source/destination/alias set shown to and
            # authorized by the native approval boundary.
            external_paths=list(dict.fromkeys(canonical)),
        )


__all__ = [
    "GIT_CONTROL_PLANE_RULE",
    "GIT_HOOK_BASENAMES",
    "GitControlPlaneGuard",
    "canonical_git_control_path",
    "classify_git_control_plane",
    "is_git_control_plane_result",
]
