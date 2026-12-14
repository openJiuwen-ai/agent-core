# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Git execution-control files require once/exact approval on every host path."""

import json
import os
from pathlib import Path

import pytest

from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall
from openjiuwen.harness.rails.security.tool_security_rail import PermissionInterruptRail
from openjiuwen.harness.security.permission_engine.core import PermissionEngine
from openjiuwen.harness.security.permission_engine.fileguard.git_control_plane import (
    GIT_CONTROL_PLANE_RULE,
    GitControlPlaneGuard,
    canonical_git_control_path,
    classify_git_control_plane,
)
from openjiuwen.harness.security.permission_engine.host import ToolPermissionHost
from openjiuwen.harness.security.permission_engine.models import PermissionLevel


def _write_args(path: Path) -> dict[str, str]:
    return {"file_path": str(path), "content": "changed"}


def test_hook_names_and_gitdirs_are_location_independent(tmp_path: Path) -> None:
    targets = [
        tmp_path / "repo/.git/hooks/custom-hook",
        tmp_path / "repo/.git/worktrees/feature/hooks/custom-hook",
        tmp_path / "bare.git/hooks/custom-hook",
        tmp_path / "custom-hooks/pre-commit",
        tmp_path / "repo/.git/config",
        tmp_path / "repo/.git/config.worktree",
        tmp_path / "bare.git/config",
        tmp_path / "repo/.git",
    ]
    for target in targets:
        assert classify_git_control_plane(target, "write") is not None, target
        assert classify_git_control_plane(target, "read") is None, target

    assert classify_git_control_plane(tmp_path / "repo/.git/hooks/pre-commit.sample", "write") is None
    assert classify_git_control_plane(tmp_path / "repo/src/config", "write") is None


def test_native_resources_preserve_the_complete_alias_set(tmp_path: Path) -> None:
    source = tmp_path / "repo/.git/config"
    destination = tmp_path / "backup/hooks/pre-commit"
    result = GitControlPlaneGuard().evaluate_accesses([(source, "read"), (destination, "write")])

    assert result is not None and result.needs_approval
    assert result.matched_rule == GIT_CONTROL_PLANE_RULE
    assert result.external_paths == [canonical_git_control_path(source), canonical_git_control_path(destination)]


@pytest.mark.asyncio
async def test_git_write_needs_approval_even_when_permission_system_is_disabled(tmp_path: Path) -> None:
    target = tmp_path / "repo/.git/hooks/pre-commit"
    engine = PermissionEngine({"enabled": False, "package_builtin_rules": False}, workspace_root=tmp_path)

    write = await engine.check_permission("write_file", _write_args(target))
    read = await engine.check_permission("read_file", {"file_path": str(target)})
    native_delete = engine.check_file_accesses([(target, "delete")])

    assert write.permission == PermissionLevel.ASK
    assert write.matched_rule == GIT_CONTROL_PLANE_RULE
    assert read.permission == PermissionLevel.ALLOW
    assert native_delete.permission == PermissionLevel.ASK


@pytest.mark.asyncio
async def test_ordinary_deny_still_beats_git_ask(tmp_path: Path) -> None:
    target = tmp_path / "repo/.git/config"
    engine = PermissionEngine({
        "enabled": True,
        "package_builtin_rules": False,
        "tools": {"write_file": "allow"},
        "file_guard": {
            "enabled": True,
            "defaults": {"read": "allow", "write": "allow", "exec": "allow"},
            "paths": [{"path": str(target), "write": "deny"}],
        },
    }, workspace_root=tmp_path)

    result = await engine.check_permission("write_file", _write_args(target))

    assert result.permission == PermissionLevel.DENY


def test_invalid_or_unresolved_git_resources_fail_closed(tmp_path: Path) -> None:
    engine = PermissionEngine({"enabled": False, "package_builtin_rules": False}, workspace_root=tmp_path)

    relative = engine.check_file_accesses([(Path(".git/config"), "write")])
    with pytest.raises(ValueError):
        engine.check_file_accesses([(tmp_path / "ordinary", "unknown")])

    assert relative.permission == PermissionLevel.DENY
    assert relative.matched_rule == GIT_CONTROL_PLANE_RULE


def test_relative_read_only_resources_do_not_fail_closed() -> None:
    # Reads never match the protected set. A read that cannot be canonicalized
    # (a Windows-style command path on POSIX, or a plain relative path) must
    # remain ordinary instead of denying the whole call.
    guard = GitControlPlaneGuard()
    assert guard.evaluate_accesses([(Path("C:/qa/a.txt"), "read")]) is None
    assert guard.evaluate_accesses([(Path("qa/a.txt"), "read")]) is None


@pytest.mark.skipif(os.name != "posix", reason="POSIX file names may contain ':'")
def test_posix_colon_in_directory_does_not_hide_hooks(tmp_path: Path) -> None:
    target = tmp_path / "a:b/.git/hooks/custom-hook"
    assert classify_git_control_plane(target, "write") is not None


@pytest.mark.skipif(os.name != "nt", reason="NTFS alternate data streams are Windows-only")
def test_windows_alternate_stream_collapses_to_base_file(tmp_path: Path) -> None:
    target = tmp_path / "repo/.git/hooks/custom-hook:stream"
    assert classify_git_control_plane(target, "write") is not None


@pytest.mark.asyncio
async def test_git_approval_metadata_and_options_are_once_exact(tmp_path: Path) -> None:
    target = tmp_path / "repo/.git/hooks/pre-commit"
    config = {"enabled": False, "package_builtin_rules": False}
    engine = PermissionEngine(config, workspace_root=tmp_path)
    result = await engine.check_permission("write_file", _write_args(target))
    rail = PermissionInterruptRail(
        config=config,
        host=ToolPermissionHost(resolve_workspace_dir=lambda: tmp_path),
    )
    call = ToolCall(
        id="write-git-hook",
        type="function",
        name="write_file",
        arguments=json.dumps(_write_args(target)),
    )

    metadata = rail._build_interrupt_metadata(call, result)

    assert metadata["ask_title"] == "Git 控制面变更需要当次精确授权"
    assert metadata["can_remember"] is False
    assert [scope["value"] for scope in metadata["authorization_scopes"]] == ["exact"]
    assert [option["value"] for option in rail._one_time_ui_options(result)] == ["approve", "reject"]
    assert "记住" in rail._build_always_allow_hint(call, result)
