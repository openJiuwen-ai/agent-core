# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Rail 判定前经 ``bind_native_accesses`` 注入宿主绑定的 shell 路径证据。

``PermissionInterruptRail`` 调 ``check_tool_permission`` 前，须把
``shell_path_call`` 作用域内与当前调用匹配的 ``current_shell_path_analysis``
证据经 ``fileguard.native_context.bind_native_accesses`` 注入判定；
无证据或不匹配时不注入，file_guard 维持命令静态提取路径。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from agent_shield.tool_permission import PermissionLevel, PermissionResult
from agent_shield.tool_permission.fileguard import native_context
from agent_shield.tool_permission.fileguard.shell_paths import (
    ShellPathAccess,
    ShellPathAnalysis,
)

import openjiuwen.harness.rails.security.tool_security_rail as tool_security_rail
from openjiuwen.harness.rails.security.tool_security_rail import PermissionInterruptRail
from openjiuwen.harness.security.shell_path_context import shell_path_call


def _analysis(
    command: str, workdir: str, accesses: tuple[ShellPathAccess, ...]
) -> ShellPathAnalysis:
    return ShellPathAnalysis(
        command=command,
        workdir=workdir,
        shell_type="sh",
        cwd=Path(workdir),
        coverage="complete",
        accesses=accesses,
    )


class _StubShellTool:
    """``scope.bind`` 只消费 ``analyze_local_paths``；跨平台注入既有分析结果。"""

    def __init__(self, analysis: ShellPathAnalysis) -> None:
        self._analysis = analysis

    def analyze_local_paths(self, inputs: dict[str, Any]) -> ShellPathAnalysis:
        return self._analysis


def _args(workdir: Path, command: str = "echo harmless") -> dict[str, Any]:
    return {"command": command, "workdir": str(workdir), "shell_type": "sh"}


def _evidence_access(path: Path) -> ShellPathAccess:
    return ShellPathAccess(
        path=path,
        action="write",
        kind="file_io",
        requires_prior_directory_change_failure=False,
    )


async def _probe(seen: list) -> Any:
    async def probe(tool_name: str, tool_args: dict, key: str | None = None, config=None):
        seen.append(native_context.native_accesses())
        return PermissionResult(PermissionLevel.ALLOW, None, "ok")

    return probe


@pytest.mark.asyncio
async def test_first_check_binds_evidence_paths_for_file_guard(tmp_path: Path) -> None:
    """绑定证据时判定收到证据路径 accesses，而非命令文本可静态提取的内容。"""
    workdir = tmp_path / "ws"
    workdir.mkdir()
    evidence = tmp_path / "outside" / "secret.txt"  # 命令文本中不出现
    args = _args(workdir)
    seen: list = []

    rail = PermissionInterruptRail()
    with (
        shell_path_call() as scope,
        patch.object(tool_security_rail, "check_tool_permission", await _probe(seen)),
    ):
        scope.bind(
            _StubShellTool(_analysis(args["command"], str(workdir), (_evidence_access(evidence),))),
            args,
        )
        result = await rail._first_permission_check("bash", "bash", args, None)

    assert result.permission == PermissionLevel.ALLOW
    assert seen == [((evidence, "write"),)]


@pytest.mark.asyncio
async def test_first_check_without_evidence_keeps_static_extraction() -> None:
    """无证据时不注入 native accesses，判定走静态提取路径。"""
    seen: list = []
    rail = PermissionInterruptRail()
    with patch.object(tool_security_rail, "check_tool_permission", await _probe(seen)):
        result = await rail._first_permission_check(
            "bash", "bash", {"command": "echo harmless"}, None
        )

    assert result.permission == PermissionLevel.ALLOW
    assert seen == [None]


@pytest.mark.asyncio
async def test_first_check_ignores_evidence_of_other_invocation(tmp_path: Path) -> None:
    """作用域内证据与当前 args 不匹配（command 不同）时不注入。"""
    workdir = tmp_path / "ws"
    workdir.mkdir()
    evidence = tmp_path / "outside" / "secret.txt"
    args = _args(workdir, command="echo harmless")
    seen: list = []

    rail = PermissionInterruptRail()
    with (
        shell_path_call() as scope,
        patch.object(tool_security_rail, "check_tool_permission", await _probe(seen)),
    ):
        scope.bind(
            _StubShellTool(_analysis("echo other", str(workdir), (_evidence_access(evidence),))),
            args,
        )
        await rail._first_permission_check("bash", "bash", args, None)

    assert seen == [None]


@pytest.mark.asyncio
async def test_file_guard_decides_on_evidence_path_not_command(tmp_path: Path) -> None:
    """端到端：file_guard 按证据路径判；同一调用无证据时静态提取无路径而放行。"""
    workdir = tmp_path / "ws"
    workdir.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    evidence = outside / "secret.txt"
    args = _args(workdir)

    rail = PermissionInterruptRail(
        config={
            "enabled": True,
            "tools": {"bash": "allow"},
            "defaults": {"*": "allow"},
            "rules": [],
            "file_guard": {
                "enabled": True,
                "defaults": {"read": "ask", "write": "ask", "exec": "ask"},
                "paths": [
                    {"path": str(outside), "read": "allow", "write": "deny", "exec": "deny"},
                ],
            },
            "runtime": {"workspace_root": str(workdir)},
        },
        permission_key="test-rail-native-binding",
    )
    try:
        with shell_path_call() as scope:
            scope.bind(
                _StubShellTool(
                    _analysis(args["command"], str(workdir), (_evidence_access(evidence),))
                ),
                args,
            )
            with_evidence = await rail._first_permission_check("bash", "bash", args, None)
        without_evidence = await rail._first_permission_check("bash", "bash", args, None)
    finally:
        rail.uninit(None)

    assert with_evidence.permission == PermissionLevel.DENY
    assert without_evidence.permission == PermissionLevel.ALLOW
