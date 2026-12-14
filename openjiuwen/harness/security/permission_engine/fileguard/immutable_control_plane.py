# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Write protection for host control-plane paths and project execution files.

The permission engine skips this guard when ``permissions.enabled`` is false,
and when a host keeps the rest of the engine on but sets
``immutable_control_enabled`` to false. ``file_guard.enabled`` does not load
or unload it. The guard is a tool-layer boundary; operating-system isolation
is still required against native code that path extraction cannot observe.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from openjiuwen.harness.security.permission_engine.fileguard.path_extract import (
    NativeAccessAnalysis,
    extract_accesses_native_analysis,
)
from openjiuwen.harness.security.permission_engine.models import (
    PermissionLevel,
    PermissionResult,
)

_PROJECT_EXECUTABLE_FILES = frozenset({
    "package.json",
    "pyproject.toml",
    "setup.py",
    "makefile",
    "cmakelists.txt",
    "build.gradle",
    "build.gradle.kts",
    "settings.gradle",
    "settings.gradle.kts",
    "pom.xml",
    "build.rs",
    ".gitlab-ci.yml",
    ".gitlab-ci.yaml",
})


def _canonical(path: Path) -> str:
    try:
        value = path.expanduser().resolve(strict=False)
    except (OSError, RuntimeError):
        value = path.expanduser().absolute()
    return os.path.normcase(os.path.normpath(str(value)))


def _is_under(path: str, root: str) -> bool:
    try:
        return os.path.commonpath((path, root)) == root
    except ValueError:
        return False


def _is_project_execution_config(path: str, workspace: str | None) -> bool:
    if workspace is None or not _is_under(path, workspace):
        return False
    relative = os.path.relpath(path, workspace).replace("\\", "/").lower()
    name = relative.rsplit("/", 1)[-1]
    return (
        name in _PROJECT_EXECUTABLE_FILES
        or relative.startswith(".github/workflows/")
        or relative.startswith(".git/hooks/")
        or relative == ".vscode/tasks.json"
    )


def _path_versions(path: Path) -> tuple[str, ...]:
    values = [str(path)]
    try:
        values.append(str(path.resolve(strict=False)))
    except (OSError, RuntimeError):
        values.append(str(path.absolute()))
    return tuple(dict.fromkeys(values))


def _command_variants(command: str) -> list[str]:
    """Expand each alias independently instead of forming a Cartesian product."""
    home_paths = _path_versions(Path.home())
    aliases = [
        ("$env:USERPROFILE", home_paths),
        ("%USERPROFILE%", home_paths),
        ("${HOME}", home_paths),
        ("$HOME", home_paths),
    ]
    for name in ("APPDATA", "LOCALAPPDATA"):
        value = os.environ.get(name)
        if value:
            paths = _path_versions(Path(value))
            aliases.extend(((f"$env:{name}", paths), (f"%{name}%", paths)))
    variants = [command]
    for alias, replacements in aliases:
        for replacement in replacements:
            replaced = re.sub(re.escape(alias), lambda _match: replacement, command, flags=re.IGNORECASE)
            if replaced != command:
                variants.append(replaced)
    for home in home_paths:
        variants.append(command.replace("~/", f"{home}/").replace("~\\", f"{home}\\"))
    return list(dict.fromkeys(variants))


def _command_mentions_root(command: str, root: str) -> bool:
    """Match literal root references conservatively, including common home aliases."""
    variants = _command_variants(command)
    expected = root.rstrip("/\\") or root
    for text in variants:
        normalized = os.path.normcase(text)
        candidate = os.path.normcase(expected)
        if os.name == "nt":
            normalized = normalized.replace("/", "\\")
            candidate = candidate.replace("/", "\\")
        start = 0
        while True:
            index = normalized.find(candidate, start)
            if index < 0:
                break
            after = normalized[index + len(candidate):index + len(candidate) + 1]
            if not after or after in "/\\" or not (after.isalnum() or after in "._-"):
                return True
            start = index + 1
    return False


class ImmutableControlPlaneGuard:
    """Deny writes/executes below host-provided immutable roots."""

    def __init__(
        self,
        roots: Sequence[Path],
        *,
        workspace_root: Path | None,
        permission_config: Mapping[str, Any] | None = None,
    ) -> None:
        self._roots = tuple(dict.fromkeys(_canonical(Path(root)) for root in roots))
        self._workspace_root = workspace_root
        self._workspace = _canonical(workspace_root) if workspace_root is not None else None
        self._permission_config = permission_config

    @property
    def enabled(self) -> bool:
        return bool(self._roots or self._workspace)

    def evaluate(
        self,
        tool_name: str,
        tool_args: Mapping[str, Any],
        *,
        ignore_exec: bool = False,
    ) -> PermissionResult | None:
        if not self.enabled:
            return None
        workspace = self._workspace_root or Path.cwd()
        analysis = extract_accesses_native_analysis(
            tool_name,
            dict(tool_args),
            workspace,
            self._permission_config,
        )
        accesses = []
        for path, action, _source in analysis.accesses:
            canonical = _canonical(path)
            project_exec_outside_roots = (
                action == "exec"
                and _is_project_execution_config(canonical, self._workspace)
                and not any(_is_under(canonical, root) for root in self._roots)
            )
            if not ignore_exec or action != "exec" or project_exec_outside_roots:
                accesses.append((path, action))
        result = self._evaluate_accesses(accesses)
        if result is not None and result.is_denied:
            return result
        uncertain = self._evaluate_uncertain(analysis)
        return uncertain or result

    def evaluate_accesses(self, accesses: Sequence[tuple[Path, str]]) -> PermissionResult | None:
        """Check concrete resources without parsing a synthetic tool call."""
        for path, action in accesses:
            if not isinstance(path, Path) or not path.is_absolute():
                raise ValueError("Runtime control-plane access requires an absolute Path")
            if action not in {"read", "write", "exec", "delete"}:
                raise ValueError(f"Unsupported runtime control-plane action: {action}")
        pending = None
        for access in accesses:
            result = self._evaluate_accesses([access])
            if result is not None:
                if result.is_denied:
                    return result
                pending = pending or result
        return pending

    def _evaluate_uncertain(self, analysis: NativeAccessAnalysis) -> PermissionResult | None:
        if not self._roots:
            return None
        matched_roots = []
        for segment in analysis.uncertain_segments:
            for root in self._roots:
                if root not in matched_roots and _command_mentions_root(segment, root):
                    matched_roots.append(root)
        if not analysis.opaque_execution and not analysis.dynamic_path_access and not matched_roots:
            return None
        return PermissionResult(
            permission=PermissionLevel.ASK,
            reason="Command cannot be fully analyzed for protected control-plane paths; one-time approval required",
            matched_rule="immutable_control_plane_unparsed",
            external_paths=matched_roots,
        )

    def _evaluate_accesses(self, accesses: Sequence[tuple[Path, str]]) -> PermissionResult | None:
        pending = None
        for path, action in accesses:
            if action not in {"write", "exec", "delete"}:
                continue
            canonical = _canonical(path)
            for root in self._roots:
                if _is_under(canonical, root):
                    return PermissionResult(
                        permission=PermissionLevel.DENY,
                        reason=f"Protected control-plane path cannot be modified: {path}",
                        matched_rule="immutable_control_plane",
                        external_paths=[canonical],
                    )
            if pending is None and _is_project_execution_config(canonical, self._workspace):
                pending = PermissionResult(
                    permission=PermissionLevel.ASK,
                    reason=f"Project execution configuration requires one-time approval: {path}",
                    matched_rule="immutable_project_execution_config",
                    external_paths=[canonical],
                )
        return pending


__all__ = ["ImmutableControlPlaneGuard"]
