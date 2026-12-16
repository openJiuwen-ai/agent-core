# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Native ``file_guard``：allow/ask/deny + R/W/X + prefix/glob（§5.1–5.3 / §5.5.7）。"""

from __future__ import annotations

from pathlib import Path
import os
import json
from types import SimpleNamespace

import pytest

from openjiuwen.harness.security.core import PermissionEngine
from openjiuwen.harness.security.file_guard import (
    FileGuardChecker,
    normalize_path_guard_config,
)
from openjiuwen.harness.security.models import PermissionLevel
from openjiuwen.harness.security.permission_engine.fileguard.path_extract import (
    extract_accesses_native,
    extract_shell_path_accesses,
)


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != "nt", reason="Windows MSYS drive semantics")
@pytest.mark.parametrize("selected", [None, "auto", "bash"])
async def test_jiuwenbox_shell_is_bound_before_file_guard(tmp_path, selected):
    from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall
    from openjiuwen.core.single_agent.rail.base import ToolCallInputs
    from openjiuwen.core.sys_operation import OperationMode, SandboxGatewayConfig, SysOperation, SysOperationCard
    from openjiuwen.core.sys_operation.config import PreDeployLauncherConfig
    from openjiuwen.harness.rails.interrupt.interrupt_base import RejectResult
    from openjiuwen.harness.rails.security.tool_security_rail import PermissionInterruptRail
    from openjiuwen.harness.security.permission_engine.host import ToolPermissionHost
    from openjiuwen.harness.tools.shell.bash import BashTool

    target = "D:/jiuwen/xiaoyi_work/ci_pipeline/JiuwenTest/test_file_guard_003_paths.js"
    cfg = _native_cfg([{"path": target, "match": "glob", "exec": "deny"}],
                      defaults={"read": "allow", "write": "allow", "exec": "allow"})
    cfg["tools"] = {"bash": "allow"}
    operation = SysOperation(SysOperationCard(
        id="shell-dialect", mode=OperationMode.SANDBOX,
        gateway_config=SandboxGatewayConfig(launcher_config=PreDeployLauncherConfig(
            sandbox_type="jiuwenbox", base_url="http://localhost:8321",
        )),
    ))
    args = {"command": 'cd "/d/jiuwen/xiaoyi_work/ci_pipeline/JiuwenTest" && node test_file_guard_003_paths.js'}
    if selected is not None:
        args["shell_type"] = selected
    call = ToolCall(id="dialect", type="function", name="bash", arguments=json.dumps(args))
    ctx = SimpleNamespace(
        agent=SimpleNamespace(ability_manager=SimpleNamespace(_tool_instances={"bash": BashTool(operation)})),
        session=None, extra={}, inputs=ToolCallInputs(tool_call=call, tool_name="bash", tool_args=call.arguments),
    )
    rail = PermissionInterruptRail(config=cfg, host=ToolPermissionHost(resolve_workspace_dir=lambda: tmp_path))
    assert isinstance(await rail.resolve_interrupt(ctx, call, None), RejectResult)
    assert json.loads(call.arguments)["shell_type"] == "bash"
    assert ctx.inputs.tool_args == call.arguments


@pytest.mark.asyncio
async def test_native_local_shell_binds_auto_to_execution_dialect():
    from openjiuwen.core.sys_operation import SysOperation, SysOperationCard
    from openjiuwen.core.sys_operation.local.shell_operation import ShellOperation
    from openjiuwen.core.sys_operation.shell import ShellType
    from openjiuwen.harness.rails.security.tool_security_rail import PermissionInterruptRail
    from openjiuwen.harness.tools.shell.bash import BashTool

    tool = BashTool(SysOperation(SysOperationCard(id="local-shell")))
    call = SimpleNamespace(name="bash", arguments='{"command": "echo hello"}')
    ctx = SimpleNamespace(agent=SimpleNamespace(ability_manager=SimpleNamespace(_tool_instances={"bash": tool})))
    args = {"command": "echo hello"}
    bound = await PermissionInterruptRail(config={})._bind_shell_type(ctx, call, args)
    expected = ShellOperation._resolve_execution_plan("echo hello", ShellType.AUTO)[2]
    assert bound == {"command": "echo hello", "shell_type": expected}
    assert json.loads(call.arguments) == bound


def _native_cfg(paths: list[dict], *, defaults: dict | None = None, enabled: bool = True) -> dict:
    return {
        "enabled": True,
        "file_guard": {
            "enabled": enabled,
            "defaults": defaults or {"read": "ask", "write": "ask", "exec": "ask"},
            "paths": paths,
        },
    }


def test_native_path_inherits_axis_defaults(tmp_path: Path) -> None:
    config = _native_cfg(
        [{"path": str(tmp_path), "read": "allow"}],
        defaults={"read": "ask", "write": "allow", "exec": "deny"},
    )
    effective = normalize_path_guard_config(config, workspace_root=tmp_path / "ws")
    rule = effective.paths[0]
    assert rule.read == PermissionLevel.ALLOW
    assert rule.write == PermissionLevel.ALLOW
    assert rule.exec == PermissionLevel.DENY
    checker = FileGuardChecker(effective)
    assert checker.evaluate("write_file", {"file_path": str(tmp_path / "test.txt")}) is None
    config["file_guard"]["paths"][0]["write"] = "deny"
    checker = FileGuardChecker(normalize_path_guard_config(config, workspace_root=tmp_path / "ws"))
    assert checker.evaluate("write_file", {"file_path": str(tmp_path / "test.txt")}).permission == PermissionLevel.DENY


def test_native_mode_when_paths_present(tmp_path: Path) -> None:
    effective = normalize_path_guard_config(
        _native_cfg([{"path": str(tmp_path / "data"), "read": "allow", "write": "ask", "exec": "deny"}]),
        workspace_root=tmp_path / "ws",
    )
    assert effective.enabled is True
    assert effective.mode == "native"


@pytest.mark.parametrize("path_kind", ["absolute", "relative", "omitted", "empty", "null"])
def test_glob_extracts_only_search_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path_kind: str) -> None:
    cwd = tmp_path / "current"
    monkeypatch.setattr(
        "openjiuwen.harness.security.permission_engine.fileguard.path_extract.get_cwd", lambda: str(cwd)
    )
    args = {"pattern": "**/.env*"}
    if path_kind == "absolute":
        args["path"] = str(tmp_path / "outside")
        expected = tmp_path / "outside"
    elif path_kind == "relative":
        args["path"] = "../outside"
        expected = tmp_path / "outside"
    else:
        if path_kind != "omitted":
            args["path"] = "" if path_kind == "empty" else None
        expected = cwd

    assert extract_accesses_native("glob", args, tmp_path / "workspace") == [
        (expected.resolve(), "read", "tool_arg"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", ["allow", "ask", "deny"])
@pytest.mark.parametrize("explicit_path", [True, False])
async def test_engine_glob_search_root_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, policy: str, explicit_path: bool,
) -> None:
    root = tmp_path / "search"
    monkeypatch.setattr(
        "openjiuwen.harness.security.permission_engine.fileguard.path_extract.get_cwd", lambda: str(root)
    )
    cfg = _native_cfg(
        [{"path": str(root), "read": policy, "write": "deny", "exec": "deny"}],
        defaults={"read": "allow", "write": "allow", "exec": "allow"},
    )
    cfg["tools"] = {"glob": "allow"}
    engine = PermissionEngine(cfg, workspace_root=tmp_path / "workspace")
    args = {"pattern": "**/*"}
    if explicit_path:
        args["path"] = str(root)
    result = await engine.check_permission("glob", args)
    assert result.permission == PermissionLevel(policy)


def test_native_workspace_not_implicitly_allowed(tmp_path: Path) -> None:
    """Native 无隐式 workspace 放行；未配 paths/workspace 时走 defaults。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    internal = workspace / "a.py"
    checker = FileGuardChecker(
        normalize_path_guard_config(
            _native_cfg([], defaults={"read": "ask", "write": "ask", "exec": "ask"}),
            workspace_root=workspace,
        )
    )
    result = checker.evaluate("read_file", {"file_path": str(internal)})
    assert result is not None
    assert result.permission == PermissionLevel.ASK


def test_native_workspace_axis_allows_agent_workspace(tmp_path: Path) -> None:
    """file_guard.workspace 绑定运行时 workspace_root，不写死路径。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    internal = workspace / "a.py"
    outside = tmp_path / "outside" / "b.py"
    cfg = {
        "enabled": True,
        "file_guard": {
            "enabled": True,
            "defaults": {"read": "ask", "write": "ask", "exec": "ask"},
            "workspace": {"read": "allow", "write": "allow", "exec": "ask"},
        },
    }
    effective = normalize_path_guard_config(cfg, workspace_root=workspace)
    assert effective.mode == "native"
    assert any(r.match == "prefix" and "ws" in r.path.replace("\\", "/") for r in effective.paths)

    checker = FileGuardChecker(effective)
    assert checker.evaluate("read_file", {"file_path": str(internal)}) is None
    assert checker.evaluate("write_file", {"file_path": str(internal)}) is None

    outside_result = checker.evaluate("read_file", {"file_path": str(outside)})
    assert outside_result is not None
    assert outside_result.permission == PermissionLevel.ASK


def test_native_workspace_axis_skipped_without_root(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """拿不到 workspace_root 时跳过 workspace 规则并 WARN。"""
    import logging

    cfg = {
        "enabled": True,
        "file_guard": {
            "enabled": True,
            "defaults": {"read": "ask", "write": "ask", "exec": "ask"},
            "workspace": {"read": "allow", "write": "allow", "exec": "ask"},
        },
    }
    with caplog.at_level(
        logging.WARNING,
        logger="openjiuwen.harness.security.permission_engine.fileguard.file_guard",
    ):
        effective = normalize_path_guard_config(cfg, workspace_root=None)
    assert effective.mode == "native"
    assert effective.paths == ()
    assert any("workspace.rule_skipped" in r.message for r in caplog.records)


def test_native_workspace_key_alone_triggers_native(tmp_path: Path) -> None:
    """仅声明 workspace 轴（无 defaults）也进入 Native。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    cfg = {
        "enabled": True,
        "external_directory": {"*": "ask"},
        "file_guard": {
            "enabled": True,
            "workspace": {"read": "allow", "write": "allow", "exec": "ask"},
        },
    }
    effective = normalize_path_guard_config(cfg, workspace_root=workspace)
    assert effective.mode == "native"
    checker = FileGuardChecker(effective)
    assert checker.evaluate("read_file", {"file_path": str(workspace / "x")}) is None


def test_native_prefix_allow_read(tmp_path: Path) -> None:
    data = tmp_path / "data"
    target = data / "f.txt"
    checker = FileGuardChecker(
        normalize_path_guard_config(
            _native_cfg([
                {"path": str(data), "read": "allow", "write": "deny", "exec": "deny"},
            ]),
            workspace_root=tmp_path / "ws",
        )
    )
    assert checker.evaluate("read_file", {"file_path": str(target)}) is None


def test_native_write_denied_on_read_allow_path(tmp_path: Path) -> None:
    data = tmp_path / "data"
    target = data / "f.txt"
    checker = FileGuardChecker(
        normalize_path_guard_config(
            _native_cfg([
                {"path": str(data), "read": "allow", "write": "deny", "exec": "deny"},
            ]),
            workspace_root=tmp_path / "ws",
        )
    )
    result = checker.evaluate("write_file", {"file_path": str(target)})
    assert result is not None
    assert result.permission == PermissionLevel.DENY


def test_native_deny_beats_ask_beats_allow_on_overlap(tmp_path: Path) -> None:
    """同一路径多规则冲突：deny > ask > allow。"""
    root = tmp_path / "root"
    nested = root / "nested" / "f.txt"
    checker = FileGuardChecker(
        normalize_path_guard_config(
            _native_cfg([
                {"path": str(root), "read": "allow", "write": "allow", "exec": "ask"},
                {"path": str(root / "nested"), "read": "deny", "write": "deny", "exec": "deny"},
            ]),
            workspace_root=tmp_path / "ws",
        )
    )
    # 最长前缀命中 nested → deny
    result = checker.evaluate("read_file", {"file_path": str(nested)})
    assert result is not None
    assert result.permission == PermissionLevel.DENY


def test_native_write_allow_implies_read_allow(tmp_path: Path) -> None:
    data = tmp_path / "data"
    target = data / "f.txt"
    # 只配 write:allow，未写 read → 蕴含 read allow
    checker = FileGuardChecker(
        normalize_path_guard_config(
            _native_cfg([
                {"path": str(data), "write": "allow", "exec": "ask"},
            ]),
            workspace_root=tmp_path / "ws",
        )
    )
    assert checker.evaluate("read_file", {"file_path": str(target)}) is None


def test_native_explicit_read_deny_wins_over_write_allow_implication(tmp_path: Path) -> None:
    data = tmp_path / "data"
    target = data / "f.txt"
    effective = normalize_path_guard_config(
        _native_cfg([
            {"path": str(data), "read": "deny", "write": "allow", "exec": "ask"},
        ]),
        workspace_root=tmp_path / "ws",
    )
    rule = next(r for r in effective.paths if "data" in r.path.replace("\\", "/"))
    assert rule.read == PermissionLevel.DENY
    assert rule.write == PermissionLevel.DENY
    assert rule.exec == PermissionLevel.DENY
    checker = FileGuardChecker(effective)
    result = checker.evaluate("read_file", {"file_path": str(target)})
    assert result is not None
    assert result.permission == PermissionLevel.DENY


def test_read_deny_blocks_inherited_write_and_exec(tmp_path: Path) -> None:
    effective = normalize_path_guard_config(
        _native_cfg([{"path": str(tmp_path), "read": "deny"}],
                    defaults={"read": "allow", "write": "allow", "exec": "allow"}),
        workspace_root=tmp_path / "ws",
    )
    assert effective.paths[0].write == PermissionLevel.DENY
    assert effective.paths[0].exec == PermissionLevel.DENY
    checker = FileGuardChecker(effective)
    target = str(tmp_path / "script.py")
    assert checker.evaluate("write_file", {"file_path": target}).permission == PermissionLevel.DENY
    assert checker.evaluate("bash", {"command": f'python "{target}"'}).permission == PermissionLevel.DENY


@pytest.mark.parametrize("kind", ["script", "read"])
@pytest.mark.parametrize("operator,expected", [
    ("&&", "changed"),
    ("||", "original"),
    (";", "both"),
    ("|", "original"),
])
def test_cd_operator_uses_only_possible_execution_directories(tmp_path, operator, expected, kind):
    changed = tmp_path / "changed"
    changed.mkdir()
    filename = "protected.js" if kind == "script" else "protected.txt"
    command_name = "node" if kind == "script" else "cat"
    command = f'cd "{changed.as_posix()}" {operator} {command_name} {filename}'
    accesses = extract_shell_path_accesses(command, tmp_path, shell_type="bash")
    actual = {
        path.resolve()
        for path, _action in accesses
        if path.name == filename
    }
    expected_paths = {
        "changed": {changed.resolve() / filename},
        "original": {tmp_path.resolve() / filename},
        "both": {changed.resolve() / filename, tmp_path.resolve() / filename},
    }[expected]
    assert actual == expected_paths


@pytest.mark.parametrize("shell_type", ["auto", "powershell"])
def test_uncertain_pipeline_dialect_checks_both_directories(tmp_path, shell_type):
    changed = tmp_path / "changed"
    command = f"cd {changed.as_posix()} | node protected.js"
    accesses = extract_shell_path_accesses(command, tmp_path, shell_type=shell_type)
    scripts = {path for path, action in accesses if action == "exec"}
    assert scripts == {changed / "protected.js", tmp_path / "protected.js"}


@pytest.mark.asyncio
async def test_failed_cd_branch_cannot_bypass_script_exec_deny(tmp_path):
    missing = tmp_path / "missing"
    protected = tmp_path / "protected.js"
    command = f"cd {missing.as_posix()} || node protected.js"
    accesses = extract_shell_path_accesses(command, tmp_path, shell_type="bash")
    assert (protected, "exec") in accesses
    assert (missing / "protected.js", "exec") not in accesses
    cfg = _native_cfg(
        [{"path": protected.as_posix(), "exec": "deny"}],
        defaults={"read": "allow", "write": "allow", "exec": "allow"},
    )
    cfg["tools"] = {"bash": "allow"}
    result = await PermissionEngine(cfg, workspace_root=tmp_path).check_permission(
        "bash", {"command": command, "workdir": str(tmp_path), "shell_type": "bash"},
    )
    assert result.permission == PermissionLevel.DENY


def test_cd_short_circuit_rejoin_checks_each_reachable_directory(tmp_path):
    first = tmp_path / "first"
    second = tmp_path / "second"
    command = (
        f"cd {first.as_posix()} || cd {second.as_posix()} && node protected.js"
    )
    accesses = extract_shell_path_accesses(command, tmp_path, shell_type="bash")
    scripts = {path for path, action in accesses if action == "exec"}
    assert scripts == {first / "protected.js", second / "protected.js"}


@pytest.mark.parametrize("command", [
    "head -n 5 allowed.txt",
    "head -n +5 allowed.txt",
    "head --lines 5 allowed.txt",
    "head --lines=+5 allowed.txt",
    "head -c 20 allowed.txt",
    "head --bytes 20 allowed.txt",
    "head --bytes=20 allowed.txt",
    "head -n5 allowed.txt",
    "tail -n 5 allowed.txt",
    "tail -n +5 allowed.txt",
    "tail --lines 5 allowed.txt",
    "tail --lines=+5 allowed.txt",
    "tail -c 20 allowed.txt",
    "tail --bytes 20 allowed.txt",
    "tail --bytes=20 allowed.txt",
    "tail -c20 allowed.txt",
])
def test_head_tail_option_values_are_not_file_operands(tmp_path, command):
    accesses = extract_shell_path_accesses(command, tmp_path, shell_type="bash")
    assert accesses == [(tmp_path / "allowed.txt", "read")]


@pytest.mark.asyncio
async def test_head_option_value_does_not_add_unrelated_read_ask(tmp_path):
    allowed = tmp_path / "allowed.txt"
    cfg = _native_cfg(
        [{"path": allowed.as_posix(), "read": "allow"}],
        defaults={"read": "ask", "write": "allow", "exec": "allow"},
    )
    cfg["tools"] = {"bash": "allow"}
    result = await PermissionEngine(cfg, workspace_root=tmp_path).check_permission(
        "bash",
        {"command": "head -n +5 allowed.txt", "workdir": str(tmp_path), "shell_type": "bash"},
    )
    assert result.permission == PermissionLevel.ALLOW


def test_unknown_read_option_keeps_conservative_path_candidate(tmp_path):
    accesses = extract_shell_path_accesses(
        "head --future-option 5 allowed.txt", tmp_path, shell_type="bash",
    )
    assert (tmp_path / "5", "read") in accesses
    assert (tmp_path / "allowed.txt", "read") in accesses


def test_double_dash_makes_dash_prefixed_name_a_read_operand(tmp_path):
    accesses = extract_shell_path_accesses("cat -- -n", tmp_path, shell_type="bash")
    assert accesses == [(tmp_path / "-n", "read")]


def test_native_glob_ssh_and_env(tmp_path: Path) -> None:
    """Glob：覆盖 path_ask_ssh / path_ask_env 类 pattern。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    ssh_key = workspace / ".ssh" / "id_rsa"
    env_file = workspace / ".env.local"
    checker = FileGuardChecker(
        normalize_path_guard_config(
            _native_cfg(
                [
                    {"path": "**/.ssh/**", "match": "glob", "read": "ask", "write": "ask", "exec": "ask"},
                    {"path": "**/.env*", "match": "glob", "read": "ask", "write": "deny", "exec": "deny"},
                ],
                defaults={"read": "allow", "write": "allow", "exec": "ask"},
            ),
            workspace_root=workspace,
        )
    )
    ssh_result = checker.evaluate("read_file", {"file_path": str(ssh_key)})
    assert ssh_result is not None
    assert ssh_result.permission == PermissionLevel.ASK

    env_result = checker.evaluate("read_file", {"file_path": str(env_file)})
    assert env_result is not None
    assert env_result.permission == PermissionLevel.ASK


def test_native_shell_l1_extracts_write_action(tmp_path: Path) -> None:
    """Native 用 L1 抽取：rm 外部路径看 write 轴。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    victim = tmp_path / "outside" / "x.txt"
    checker = FileGuardChecker(
        normalize_path_guard_config(
            _native_cfg(
                [{"path": str(tmp_path / "outside"), "read": "allow", "write": "deny", "exec": "ask"}],
                defaults={"read": "ask", "write": "ask", "exec": "ask"},
            ),
            workspace_root=workspace,
        )
    )
    result = checker.evaluate(
        "bash",
        {"command": f'rm "{victim}"', "workdir": str(workspace)},
    )
    assert result is not None
    assert result.permission == PermissionLevel.DENY


@pytest.mark.asyncio
async def test_engine_native_strictest_with_tool_allow(tmp_path: Path) -> None:
    """A=allow 且 B=deny → DENY。"""
    workspace = tmp_path / "ws"
    secret = tmp_path / "secret" / "a.txt"
    cfg = {
        "enabled": True,
        "tools": {"read_file": "allow"},
        "file_guard": {
            "enabled": True,
            "defaults": {"read": "deny", "write": "deny", "exec": "deny"},
            "paths": [],
        },
    }
    engine = PermissionEngine(cfg, workspace_root=workspace)
    result = await engine.check_permission("read_file", {"file_path": str(secret)})
    assert result.permission == PermissionLevel.DENY


@pytest.mark.asyncio
@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("command, target", [
    ("node a.js", "a.js"),
    ("node --trace-warnings ./a.js", "a.js"),
    ("node --title worker ./a.js", "a.js"),
    ("node --future-option worker ./a.js", "a.js"),
    ("cd child && node a.js", "child/a.js"),
    ("cd child && python -u -W ignore a.py", "child/a.py"),
    ("cd child && bash -o pipefail a.sh", "child/a.sh"),
    ("cd child || node a.js", "a.js"),
    ("cd child | node a.js", "a.js"),
    ("node --require ./preload.js safe.js", "preload.js"),
])
async def test_shell_exec_deny_survives_command_spelling(tmp_path, scoped, command, target):
    defaults = {"read": "allow", "write": "allow", "exec": "allow" if scoped else "deny"}
    paths = [{"path": (tmp_path / target).as_posix(), "match": "glob", "exec": "deny"}] if scoped else []
    cfg = _native_cfg(paths, defaults=defaults)
    cfg.update(tools={"bash": "allow"}, defaults={"*": "allow"})
    engine = PermissionEngine(cfg, workspace_root=tmp_path)
    result = await engine.check_permission("bash", {"command": command, "workdir": str(tmp_path)})
    assert result.permission == PermissionLevel.DENY
    assert ("file_guard:glob" if scoped else "file_guard:defaults") in result.matched_rule


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", ["allow", "ask", "deny"])
async def test_shell_script_honors_all_policy_levels(tmp_path, policy):
    cfg = _native_cfg([], defaults={"read": "allow", "write": "allow", "exec": policy})
    cfg.update(tools={"bash": "allow"}, defaults={"*": "allow"})
    result = await PermissionEngine(cfg, workspace_root=tmp_path).check_permission(
        "bash", {"command": "cd child && node --trace-warnings a.js", "workdir": str(tmp_path)},
    )
    assert result.permission == PermissionLevel(policy)


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != "nt", reason="Windows MSYS drive semantics")
@pytest.mark.parametrize("shell_type", ["auto", "bash"])
async def test_msys_exec_rule_matches_actual_drive_in_engine(tmp_path, monkeypatch, shell_type):
    monkeypatch.setattr("openjiuwen.core.sys_operation.local.shell_operation._available_bash", lambda **_kw: "bash")
    cfg = _native_cfg(
        [{"path": "E:/code/guarded/**", "match": "glob", "exec": "deny"}],
        defaults={"read": "allow", "write": "allow", "exec": "allow"},
    )
    cfg.update(tools={"bash": "allow"}, defaults={"*": "allow"})
    engine = PermissionEngine(cfg, workspace_root=tmp_path)
    result = await engine.check_permission("bash", {
        "command": "pwd && cd /e/code/guarded && node --trace-warnings a.js",
        "workdir": str(tmp_path), "shell_type": shell_type,
    })
    assert result.permission == PermissionLevel.DENY
    assert "file_guard:glob" in result.matched_rule


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != "nt", reason="Windows cmd switches")
@pytest.mark.parametrize("command", ["dir", "dir /b", "dir /s", "cd /d", "cmd /c dir /b", "dir /b && dir /s"])
async def test_cmd_switches_keep_workspace_allow(tmp_path, command):
    cfg = _native_cfg([{"path": str(tmp_path), "read": "allow"}])
    cfg["tools"] = {"bash": "allow"}
    result = await PermissionEngine(cfg, workspace_root=tmp_path).check_permission("bash", {"command": command})
    assert result.permission == PermissionLevel.ALLOW


@pytest.mark.asyncio
async def test_tilde_guarded_script_is_denied(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    cfg = _native_cfg(
        [{"path": str(home / "guarded"), "exec": "deny"}],
        defaults={"read": "allow", "write": "allow", "exec": "allow"},
    )
    cfg["tools"] = {"bash": "allow"}
    result = await PermissionEngine(cfg, workspace_root=tmp_path).check_permission(
        "bash", {"command": "cd ~/guarded && node a.js", "shell_type": "bash"},
    )
    assert result.permission == PermissionLevel.DENY


@pytest.mark.asyncio
async def test_analysis_limits_return_deny_without_raising(tmp_path, monkeypatch):
    from openjiuwen.harness.security.permission_engine.fileguard import path_extract

    cfg = _native_cfg([], defaults={"read": "allow", "write": "allow", "exec": "allow"})
    cfg["tools"] = {"bash": "allow"}
    engine = PermissionEngine(cfg, workspace_root=tmp_path)
    command = "; ".join(f"cd dir{index}" for index in range(10)) + "; node a.js"
    result = await engine.check_permission("bash", {"command": command})
    assert result.permission == PermissionLevel.DENY
    assert result.matched_rule == "file_guard:analysis_limit"
    monkeypatch.setattr(path_extract, "_MAX_INLINE_DEPTH", 0)
    result = await engine.check_permission("bash", {"command": "bash -c 'node a.js'"})
    assert result.permission == PermissionLevel.DENY
    assert result.matched_rule == "file_guard:analysis_limit"


@pytest.mark.asyncio
async def test_inline_literal_read_denial_survives_shell_wrapper(tmp_path):
    cfg = _native_cfg(
        [{"path": str(tmp_path / "secret"), "read": "deny"}],
        defaults={"read": "allow", "write": "allow", "exec": "allow"},
    )
    cfg["tools"] = {"bash": "allow"}
    result = await PermissionEngine(cfg, workspace_root=tmp_path).check_permission(
        "bash", {"command": "bash -lc 'cd secret && cat ./data.txt'", "shell_type": "bash"},
    )
    assert result.permission == PermissionLevel.DENY


@pytest.mark.asyncio
async def test_analysis_limit_boundary_does_not_hide_other_framework_errors(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    from openjiuwen.core.common.exception.codes import StatusCode
    from openjiuwen.core.common.exception.errors import BaseError, build_error

    engine = PermissionEngine(_native_cfg([]), workspace_root=tmp_path)
    error = build_error(StatusCode.TOOL_EXECUTION_ERROR, reason="other error", card=None)
    monkeypatch.setattr(engine, "_check_permission", AsyncMock(side_effect=error))
    with pytest.raises(BaseError, match="other error"):
        await engine.check_permission("bash", {"command": "node a.js"})
