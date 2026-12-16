# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Git execution-control files require once/exact approval on every host path."""

import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall
from openjiuwen.core.single_agent.schema.agent_card import AgentCard
from openjiuwen.harness.deep_agent import DeepAgent
from openjiuwen.harness.rails.interrupt.interrupt_base import ApproveResult, InterruptResult
from openjiuwen.harness.rails.security.tool_security_rail import PermissionInterruptRail
from openjiuwen.harness.schema.config import DeepAgentConfig
from openjiuwen.harness.security.permission_engine.approve import operation_grants
from openjiuwen.harness.security.permission_engine.approve.operation_grants import build_operation_grants
from openjiuwen.harness.security.permission_engine.core import (
    PermissionEngine,
    build_permission_interrupt_rail,
)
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


def _git_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    (path / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (path / "objects").mkdir(exist_ok=True)
    (path / "refs").mkdir(exist_ok=True)
    (path / "config").write_text("", encoding="utf-8")
    return path


def _repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git_dir(path / ".git")
    return path


def _config(*, enabled: bool = True) -> dict:
    return {
        "enabled": enabled,
        "package_builtin_rules": False,
        "tools": {"write_file": "allow", "read_file": "allow", "bash": "allow"},
        "file_guard": {"enabled": False},
    }


def _tool_call(tool: str, args: dict, call_id: str = "call") -> ToolCall:
    return ToolCall(id=call_id, type="function", name=tool, arguments=json.dumps(args))


def _ctx() -> SimpleNamespace:
    return SimpleNamespace(session=None, extra={})


def _link_directory(target: Path, link: Path) -> None:
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True)
    else:
        link.symlink_to(target, target_is_directory=True)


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
    engine = PermissionEngine(
        {
            "enabled": True,
            "package_builtin_rules": False,
            "tools": {"write_file": "allow"},
            "file_guard": {
                "enabled": True,
                "defaults": {"read": "allow", "write": "allow", "exec": "allow"},
                "paths": [{"path": str(target), "write": "deny"}],
            },
        },
        workspace_root=tmp_path,
    )

    result = await engine.check_permission("write_file", _write_args(target))

    assert result.permission == PermissionLevel.DENY


@pytest.mark.asyncio
async def test_remembered_operation_grant_does_not_bypass_git_ask(tmp_path: Path) -> None:
    target = tmp_path / "repo/.git/hooks/pre-commit"
    args = _write_args(target)
    config: dict = {
        "enabled": True,
        "package_builtin_rules": False,
        "tools": {"write_file": "ask"},
        "file_guard": {"enabled": False},
    }
    config["approval_overrides"] = build_operation_grants("write_file", args, config, tmp_path)
    engine = PermissionEngine(config, workspace_root=tmp_path)

    result = await engine.check_permission("write_file", args)

    assert result.permission == PermissionLevel.ASK
    assert result.matched_rule == GIT_CONTROL_PLANE_RULE


def test_invalid_or_unresolved_git_resources_fail_closed(tmp_path: Path) -> None:
    engine = PermissionEngine({"enabled": False, "package_builtin_rules": False}, workspace_root=tmp_path)

    relative = engine.check_file_accesses([(Path(".git/config"), "write")])
    with pytest.raises(ValueError):
        engine.check_file_accesses([(tmp_path / "ordinary", "unknown")])

    assert relative.permission == PermissionLevel.DENY
    assert relative.matched_rule == GIT_CONTROL_PLANE_RULE


@pytest.mark.parametrize("raw_path", ["C:/qa/a.txt", "relative.txt"])
def test_read_resources_do_not_require_a_platform_native_absolute_path(raw_path: str) -> None:
    result = GitControlPlaneGuard().evaluate_accesses([(Path(raw_path), "read")])

    assert result is None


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


@pytest.mark.asyncio
async def test_disabled_factory_rail_skips_ordinary_scene_and_history(tmp_path: Path) -> None:
    scene_calls = []
    evaluation_calls = []

    async def reject_scene(_request):
        scene_calls.append("scene")
        return ("reject", "ordinary policy must not run")

    async def observe(_request):
        evaluation_calls.append("evaluation")
        raise AssertionError("disabled permissions must skip ordinary host evaluation")

    host = ToolPermissionHost(
        resolve_workspace_dir=lambda: tmp_path,
        permission_scene_hook=reject_scene,
        on_permission_evaluated=observe,
    )
    config = _config(enabled=False)
    config["tools"]["write_file"] = "deny"
    rail = build_permission_interrupt_rail(
        permissions=config,
        host=host,
        workspace_root=tmp_path,
    )
    assert isinstance(rail, PermissionInterruptRail)
    assert build_permission_interrupt_rail(permissions={}) is None

    ordinary = _tool_call("write_file", _write_args(tmp_path / "ordinary.txt"), "ordinary")
    ordinary_key = rail._get_auto_confirm_key(ordinary)
    ordinary_decision = await rail.resolve_interrupt(
        _ctx(),
        ordinary,
        None,
        {ordinary_key: True},
    )
    assert isinstance(ordinary_decision, ApproveResult)

    protected = _tool_call("write_file", _write_args(tmp_path / ".git/config"), "protected")
    protected_key = rail._get_auto_confirm_key(protected)
    protected_decision = await rail.resolve_interrupt(
        _ctx(),
        protected,
        None,
        {protected_key: True},
    )
    assert isinstance(protected_decision, InterruptResult)
    assert protected_decision.request.metadata["can_remember"] is False
    assert scene_calls == []
    assert evaluation_calls == []


@pytest.mark.asyncio
async def test_deep_agent_mounts_git_only_rail_when_permissions_are_disabled(tmp_path: Path) -> None:
    async def reject_scene(_request):
        raise AssertionError("disabled permissions must skip scene approval")

    agent = DeepAgent(AgentCard(name="disabled-git-floor")).configure(
        DeepAgentConfig(
            permissions=_config(enabled=False),
            permission_host=ToolPermissionHost(
                resolve_workspace_dir=lambda: tmp_path,
                permission_scene_hook=reject_scene,
            ),
            auto_create_workspace=False,
        )
    )
    rails = agent.find_rails_by_type((PermissionInterruptRail,))
    assert len(rails) == 1

    decision = await rails[0].resolve_interrupt(
        _ctx(),
        _tool_call("write_file", _write_args(tmp_path / ".git/hooks/pre-commit")),
        None,
    )
    assert isinstance(decision, InterruptResult)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("git config core.sshCommand payload", "local"),
        ("git config set --local core.sshCommand payload", "local"),
        ("git config --local --unset core.sshCommand", "local"),
        ("git config --worktree --add safe.directory elsewhere", "worktree"),
        ("git config --global --unset core.sshCommand", "global"),
        ("git config unset --system --all core.sshCommand", "system"),
        ("git config rename-section --file custom.cfg old new", "file"),
        ("git config --file custom.cfg --remove-section old", "file"),
    ],
)
async def test_git_config_writes_cover_actions_and_scopes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    expected: str,
) -> None:
    repo = _repo(tmp_path / "repo")
    targets = {
        "local": repo / ".git/config",
        "worktree": repo / ".git/config.worktree",
        "global": tmp_path / "global-target",
        "system": tmp_path / "system-target",
        "file": repo / "custom.cfg",
    }
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(targets["global"]))
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(targets["system"]))
    monkeypatch.delenv("GIT_DIR", raising=False)
    monkeypatch.delenv("GIT_COMMON_DIR", raising=False)
    monkeypatch.delenv("GIT_CONFIG", raising=False)
    args = {"command": command, "workdir": str(repo), "shell_type": "bash"}

    result = await PermissionEngine(_config(), workspace_root=repo).check_permission("bash", args)

    assert result.needs_approval
    assert result.matched_rule == GIT_CONTROL_PLANE_RULE
    assert canonical_git_control_path(targets[expected]) in (result.external_paths or [])


@pytest.mark.asyncio
async def test_git_config_local_and_worktree_use_linked_common_git_dir(tmp_path: Path) -> None:
    common = _git_dir(tmp_path / "common-control")
    worktree_git_dir = tmp_path / "worktree-control"
    worktree_git_dir.mkdir()
    (worktree_git_dir / "HEAD").write_text("ref: refs/heads/topic\n", encoding="utf-8")
    (worktree_git_dir / "commondir").write_text(str(common), encoding="utf-8")
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").write_text(f"gitdir: {worktree_git_dir}\n", encoding="utf-8")
    engine = PermissionEngine(_config(), workspace_root=repo)

    local = await engine.check_permission(
        "bash",
        {
            "command": "git config set core.sshCommand payload",
            "workdir": str(repo),
            "shell_type": "bash",
        },
    )
    worktree = await engine.check_permission(
        "bash",
        {
            "command": "git config --worktree --add safe.directory elsewhere",
            "workdir": str(repo),
            "shell_type": "bash",
        },
    )

    assert canonical_git_control_path(common / "config") in (local.external_paths or [])
    assert canonical_git_control_path(worktree_git_dir / "config.worktree") in (worktree.external_paths or [])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "command",
    [
        "git config --get core.sshCommand",
        "git config get core.sshCommand",
        "git config --list",
        "git config list",
        "git config --file custom.cfg --get core.sshCommand",
    ],
)
async def test_git_config_reads_keep_ordinary_allow_semantics(tmp_path: Path, command: str) -> None:
    repo = _repo(tmp_path / "repo")
    result = await PermissionEngine(_config(), workspace_root=repo).check_permission(
        "bash",
        {
            "command": command,
            "workdir": str(repo),
            "shell_type": "bash",
        },
    )
    assert result.is_allowed
    assert result.matched_rule == "tools.bash"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "command",
    [
        "git config --mystery value",
        "git config --worktree --add safe.directory elsewhere",
    ],
)
async def test_git_config_uncertain_target_or_action_is_conservative_ask(tmp_path: Path, command: str) -> None:
    result = await PermissionEngine(_config(), workspace_root=tmp_path).check_permission(
        "bash",
        {
            "command": command,
            "workdir": str(tmp_path),
            "shell_type": "bash",
        },
    )
    assert result.needs_approval
    assert result.matched_rule == GIT_CONTROL_PLANE_RULE


def test_arbitrary_git_dirs_and_environment_config_paths_are_protected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bare = _git_dir(tmp_path / "bare-without-suffix")
    separate = _git_dir(tmp_path / "separate-control")
    global_target = tmp_path / "global-any-name"
    system_target = tmp_path / "system-any-name"
    xdg_target = tmp_path / "xdg/git/config"
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_target))
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(system_target))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_target.parent.parent))

    for target in (bare / "config", separate / "config", global_target, system_target, xdg_target):
        assert classify_git_control_plane(target, "write") is not None
        assert classify_git_control_plane(target, "read") is None


@pytest.mark.asyncio
async def test_repository_include_graph_covers_nested_and_conditional_paths(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "repo")
    shared = repo / "shared.cfg"
    nested = repo / "nested.cfg"
    conditional = repo / "conditional.cfg"
    (repo / ".git/config").write_text(
        '[include]\n    path = ../shared.cfg\n[includeIf "gitdir:/does-not-match"]\n    path = ../conditional.cfg\n',
        encoding="utf-8",
    )
    shared.write_text("[include]\n    path = nested.cfg\n", encoding="utf-8")
    nested.write_text("[core]\n    sshCommand = payload\n", encoding="utf-8")
    conditional.write_text("", encoding="utf-8")
    engine = PermissionEngine(_config(), workspace_root=repo)

    for target in (shared, nested, conditional):
        result = await engine.check_permission("write_file", _write_args(target))
        assert result.needs_approval, target
        assert result.matched_rule == GIT_CONTROL_PLANE_RULE
    assert (await engine.check_permission("write_file", _write_args(repo / "ordinary.txt"))).is_allowed


@pytest.mark.asyncio
async def test_global_include_graph_covers_arbitrary_file_names(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "global-root"
    included = tmp_path / "includes/included-any-name"
    included.parent.mkdir()
    root.write_text("[include]\n    path = includes/included-any-name\n", encoding="utf-8")
    included.write_text("[core]\n    sshCommand = payload\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(root))
    engine = PermissionEngine(_config(), workspace_root=tmp_path)

    protected = await engine.check_permission("write_file", _write_args(included))
    ordinary = await engine.check_permission("write_file", _write_args(tmp_path / "ordinary.txt"))
    read = await engine.check_permission("read_file", {"file_path": str(included)})

    assert protected.needs_approval
    assert ordinary.is_allowed
    assert read.is_allowed


@pytest.mark.asyncio
async def test_explicit_file_include_is_found_beside_an_arbitrary_target(tmp_path: Path) -> None:
    root = tmp_path / "root.cfg"
    included = tmp_path / "include-me"
    root.write_text("[include]\n    path = include-me\n", encoding="utf-8")
    included.write_text("[core]\n    sshCommand = payload\n", encoding="utf-8")

    assert classify_git_control_plane(included, "write") is not None
    result = await PermissionEngine(_config(), workspace_root=tmp_path).check_permission(
        "write_file",
        _write_args(included),
    )
    ordinary = await PermissionEngine(_config(), workspace_root=tmp_path).check_permission(
        "write_file",
        _write_args(tmp_path / "ordinary.txt"),
    )
    assert result.needs_approval
    assert ordinary.is_allowed


@pytest.mark.asyncio
async def test_broken_repository_context_and_include_graph_fail_closed(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").write_text("not a gitdir redirection", encoding="utf-8")
    engine = PermissionEngine(_config(), workspace_root=repo)
    assert (await engine.check_permission("write_file", _write_args(repo / "ordinary.txt"))).needs_approval
    assert (await engine.check_permission("read_file", {"file_path": str(repo / "ordinary.txt")})).is_allowed

    valid_repo = _repo(tmp_path / "valid")
    (valid_repo / ".git/config").write_text('[include]\n    path = "unterminated\n', encoding="utf-8")
    malformed = PermissionEngine(_config(), workspace_root=valid_repo)
    assert (await malformed.check_permission("write_file", _write_args(valid_repo / "ordinary.txt"))).needs_approval

    partial = tmp_path / "partial-git-dir"
    (partial / "objects").mkdir(parents=True)
    incomplete = PermissionEngine(_config(), workspace_root=partial)
    assert (await incomplete.check_permission("write_file", _write_args(partial / "ordinary.txt"))).needs_approval


@pytest.mark.asyncio
async def test_include_depth_limit_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "config-0"
    for index in range(10):
        path = tmp_path / f"config-{index}"
        path.write_text(f"[include]\n    path = config-{index + 1}\n", encoding="utf-8")
    (tmp_path / "config-10").write_text("", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(root))

    result = await PermissionEngine(_config(), workspace_root=tmp_path).check_permission(
        "write_file",
        _write_args(tmp_path / "ordinary.txt"),
    )
    assert result.needs_approval
    assert "无法安全判定" in (result.reason or "")


def test_linked_git_dir_preserves_lexical_and_resolved_aliases(tmp_path: Path) -> None:
    real_git_dir = _git_dir(tmp_path / "real-control")
    repo = tmp_path / "repo"
    repo.mkdir()
    _link_directory(real_git_dir, repo / ".git")
    target = repo / ".git/config"

    result = GitControlPlaneGuard(workspace_root=repo).evaluate_accesses([(target, "write")], workspace=repo)

    lexical = os.path.normcase(os.path.normpath(os.path.abspath(str(target))))
    resolved = canonical_git_control_path(target)
    assert result is not None and result.needs_approval
    assert lexical in (result.external_paths or [])
    assert resolved in (result.external_paths or [])
    assert lexical != resolved
    assert classify_git_control_plane(target, "write") is not None


@pytest.mark.asyncio
async def test_scene_approval_uses_command_identity_resources(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _repo(tmp_path / "repo")
    identity = {
        "version": 2,
        "exe": "opaque-program",
        "dialect": "bash",
        "name": "",
        "schema": "test:1",
        "argv": [["literal", "write-config"]],
        "accesses": [(str(repo / ".git/config"), "write")],
    }
    subject = {
        "kind": "command",
        "cwd": str(repo),
        "shell_type": "bash",
        "command": "opaque-program write-config",
        "command_identity": identity,
    }
    monkeypatch.setattr(operation_grants, "operation_subject", lambda *_: subject)
    args = {"command": subject["command"], "workdir": str(repo), "shell_type": "bash"}
    assert (await PermissionEngine(_config(), workspace_root=repo).check_permission("bash", args)).needs_approval

    async def approve(_request):
        return ("approve",)

    rail = PermissionInterruptRail(
        config=_config(),
        host=ToolPermissionHost(
            resolve_workspace_dir=lambda: repo,
            resolve_shell_type=lambda *_: "bash",
            permission_scene_hook=approve,
        ),
    )
    decision = await rail.resolve_interrupt(_ctx(), _tool_call("bash", args), None)
    assert isinstance(decision, InterruptResult)


@pytest.mark.asyncio
async def test_scene_approval_uses_host_attested_resources(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "repo")

    async def approve(_request):
        return ("approve",)

    rail = PermissionInterruptRail(
        config=_config(),
        host=ToolPermissionHost(resolve_workspace_dir=lambda: repo, permission_scene_hook=approve),
    )
    decision = await rail.resolve_interrupt(
        _ctx(),
        _tool_call("write_file", _write_args(repo / "ordinary.txt")),
        None,
        file_accesses=[(repo / ".git/config", "write")],
    )
    assert isinstance(decision, InterruptResult)


@pytest.mark.asyncio
async def test_scene_wait_keeps_snapshot_workspace_for_decision_and_card(tmp_path: Path) -> None:
    fixed = _git_dir(tmp_path / "fixed.git")
    other = tmp_path / "other"
    other.mkdir()
    current = [fixed]

    async def approve_after_workspace_change(_request):
        current[0] = other
        return ("approve",)

    rail = PermissionInterruptRail(
        config=_config(),
        host=ToolPermissionHost(
            resolve_workspace_dir=lambda: current[0],
            permission_scene_hook=approve_after_workspace_change,
        ),
    )
    args = {"file_path": "config", "content": "changed"}
    decision = await rail.resolve_interrupt(_ctx(), _tool_call("write_file", args), None)

    assert isinstance(decision, InterruptResult)
    paths = {item["path"] for item in decision.request.metadata["file_operations"]}
    assert str(fixed / "config") in paths
    assert str(other / "config") not in paths
