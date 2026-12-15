# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

import json
from pathlib import Path

import pytest

from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall
from openjiuwen.core.single_agent.interrupt.state import INTERRUPT_AUTO_CONFIRM_KEY
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext
from openjiuwen.harness.rails.interrupt.interrupt_base import ApproveResult
from openjiuwen.harness.rails.security.tool_security_rail import PermissionInterruptRail
from openjiuwen.harness.security.permission_engine.core import PermissionEngine
from openjiuwen.harness.security.permission_engine.host import ToolPermissionHost
from openjiuwen.harness.security.permission_engine.models import (
    PermissionConfirmResponse,
    PermissionLevel,
)


def _engine(
    workspace: Path,
    protected: Path,
    *,
    enabled: bool = False,
    file_guard_enabled: bool | None = None,
    immutable_control_enabled: bool | None = None,
) -> PermissionEngine:
    config: dict = {"enabled": enabled, "package_builtin_rules": False}
    if file_guard_enabled is not None:
        config["file_guard"] = {"enabled": file_guard_enabled}
    if immutable_control_enabled is not None:
        config["immutable_control_enabled"] = immutable_control_enabled
    return PermissionEngine(
        config,
        workspace_root=workspace,
        immutable_control_roots=[protected],
    )


@pytest.mark.asyncio
async def test_control_plane_write_follows_the_master_switch(tmp_path):
    protected = tmp_path / "control"
    protected.mkdir()
    target = protected / "config.yaml"
    payload = {"file_path": str(target), "content": "permissions:\n  enabled: false\n"}

    disabled = await _engine(
        tmp_path, protected, enabled=False, file_guard_enabled=True,
    ).check_permission("write_file", payload)
    assert disabled.permission == PermissionLevel.ALLOW
    assert disabled.reason == "Permission system is disabled"
    assert disabled.matched_rule != "immutable_control_plane"

    protected_on = await _engine(
        tmp_path, protected, enabled=True, file_guard_enabled=False,
    ).check_permission("write_file", payload)
    assert protected_on.permission == PermissionLevel.DENY
    assert protected_on.matched_rule == "immutable_control_plane"

    host_off = PermissionEngine(
        {
            "enabled": True,
            "package_builtin_rules": False,
            "immutable_control_enabled": False,
            "tools": {"write_file": "allow"},
            "file_guard": {
                "enabled": True,
                "defaults": {"read": "allow", "write": "allow", "exec": "allow"},
            },
        },
        workspace_root=tmp_path,
        immutable_control_roots=[protected],
    )
    host_result = await host_off.check_permission("write_file", payload)
    assert host_result.permission == PermissionLevel.ALLOW
    assert host_result.matched_rule != "immutable_control_plane"


@pytest.mark.asyncio
async def test_protected_read_remains_allowed_in_full_access(tmp_path):
    protected = tmp_path / "control"
    protected.mkdir()
    target = protected / "config.yaml"
    target.write_text("safe", encoding="utf-8")
    engine = _engine(tmp_path, protected, enabled=False)

    result = await engine.check_permission("read_file", {"file_path": str(target)})

    assert result.permission == PermissionLevel.ALLOW


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["powershell", "bash"])
async def test_shell_write_to_protected_root_is_denied(tmp_path, tool_name):
    protected = tmp_path / "control"
    protected.mkdir()
    target = protected / "config.yaml"
    engine = _engine(tmp_path, protected, enabled=True, file_guard_enabled=False)
    command = (
        f'Set-Content -Path "{target}" -Value disabled'
        if tool_name == "powershell"
        else f'echo disabled > "{target}"'
    )

    result = await engine.check_permission(
        tool_name,
        {"command": command, "workdir": str(tmp_path)},
    )

    assert result.permission == PermissionLevel.DENY
    assert result.matched_rule == "immutable_control_plane"


@pytest.mark.asyncio
async def test_shell_write_to_protected_root_is_allowed_when_master_switch_is_off(tmp_path):
    protected = tmp_path / "control"
    protected.mkdir()
    target = protected / "config.yaml"
    engine = _engine(tmp_path, protected, enabled=False, file_guard_enabled=True)

    result = await engine.check_permission(
        "powershell",
        {"command": f'Set-Content -Path "{target}" -Value disabled', "workdir": str(tmp_path)},
    )

    assert result.permission == PermissionLevel.ALLOW
    assert result.reason == "Permission system is disabled"


@pytest.mark.asyncio
async def test_write_outside_protected_root_keeps_normal_full_access_behavior(tmp_path):
    protected = tmp_path / "control"
    protected.mkdir()
    target = tmp_path / "project" / "main.py"
    engine = _engine(tmp_path, protected, enabled=False)

    result = await engine.check_permission(
        "write_file",
        {"file_path": str(target), "content": "print('ok')"},
    )

    assert result.permission == PermissionLevel.ALLOW


@pytest.mark.asyncio
@pytest.mark.parametrize("relative", [
    "package.json",
    "pyproject.toml",
    ".github/workflows/release.yml",
    ".git/hooks/pre-commit",
    ".vscode/tasks.json",
])
async def test_project_execution_config_requires_one_time_approval_when_master_switch_is_on(
    tmp_path, relative,
):
    protected = tmp_path / "control"
    protected.mkdir()
    target = tmp_path / relative
    engine = _engine(tmp_path, protected, enabled=True, file_guard_enabled=False)

    result = await engine.check_permission(
        "write_file",
        {"file_path": str(target), "content": "changed"},
    )

    assert result.permission == PermissionLevel.ASK
    assert result.matched_rule == "immutable_project_execution_config"


@pytest.mark.asyncio
async def test_project_execution_config_is_not_asked_when_master_switch_is_off(tmp_path):
    protected = tmp_path / "control"
    protected.mkdir()
    engine = _engine(tmp_path, protected, enabled=False, file_guard_enabled=True)

    result = await engine.check_permission(
        "write_file",
        {"file_path": str(tmp_path / "package.json"), "content": "changed"},
    )

    assert result.permission == PermissionLevel.ALLOW
    assert result.reason == "Permission system is disabled"
    assert result.matched_rule != "immutable_project_execution_config"


@pytest.mark.asyncio
async def test_unparsed_protected_command_requires_one_time_approval(tmp_path):
    protected = tmp_path / "control"
    target = protected / "settings.yaml"
    engine = _allow_shell_engine(tmp_path, protected)

    empty = await engine.check_permission(
        "powershell", {"command": f'Do-Something -Target "{target}"'},
    )
    partial = await engine.check_permission(
        "powershell",
        {"command": f'Set-Content -Path "{tmp_path / "safe.txt"}" -Value x; Do-Something -Target "{target}"'},
    )

    assert empty.permission == PermissionLevel.ASK
    assert empty.matched_rule == "immutable_control_plane_unparsed"
    assert partial.permission == PermissionLevel.ASK
    assert partial.matched_rule == "immutable_control_plane_unparsed"


@pytest.mark.asyncio
async def test_unparsed_command_without_protected_root_keeps_normal_allow(tmp_path):
    protected = tmp_path / "control"
    engine = _allow_shell_engine(tmp_path, protected)

    ordinary = await engine.check_permission(
        "powershell", {"command": f'Do-Something -Target "{tmp_path / "ordinary.txt"}"'},
    )
    sibling = await engine.check_permission(
        "powershell", {"command": f'Do-Something -Target "{tmp_path / "control_backup" / "ordinary.txt"}"'},
    )
    read = await engine.check_permission(
        "powershell", {"command": f'Get-Content -Path "{protected / "settings.yaml"}"'},
    )

    assert ordinary.permission == PermissionLevel.ALLOW
    assert sibling.permission == PermissionLevel.ALLOW
    assert read.permission == PermissionLevel.ALLOW


@pytest.mark.asyncio
@pytest.mark.parametrize("command", [
    'Copy-Item "./source.txt" -Destination "$target\\settings.yaml"',
    "Copy-Item './source.txt' -Destination ('C:\\work\\con'+'fig\\settings.yaml')",
    'cp ./source.txt $destination',
    'mv $source ./archive',
    'move $source ./archive',
    'Set-Content -Path "$target\\settings.yaml" -Value x',
    'echo x > $target',
])
async def test_dynamic_write_target_fails_closed_without_literal_root(tmp_path, command):
    engine = _allow_shell_engine(tmp_path, tmp_path / "control")

    result = await engine.check_permission("powershell", {"command": command})

    assert result.permission == PermissionLevel.ASK
    assert result.matched_rule == "immutable_control_plane_unparsed"


@pytest.mark.asyncio
@pytest.mark.parametrize("args", [
    "+x ./ordinary.txt", "u+x ordinary.txt", "a+rx ./dir", '+x "./temp.{abc}/space name.txt"',
])
async def test_chmod_literal_mode_preserves_normal_shell_approval(tmp_path, args):
    engine = PermissionEngine(
        {"enabled": True, "package_builtin_rules": False, "tools": {"bash": "ask"},
         "file_guard": {"enabled": False}},
        workspace_root=tmp_path, immutable_control_roots=[tmp_path / "control"],
    )
    result = await engine.check_permission("bash", {"command": f"chmod {args}"})
    assert result.permission == PermissionLevel.ASK
    assert result.matched_rule == "tools.bash"
    assert not PermissionInterruptRail._requires_one_time_approval(result)


@pytest.mark.asyncio
@pytest.mark.parametrize("args", ["-R +x .", "-R a+rx ./dir"])
async def test_recursive_chmod_of_control_ancestor_requires_one_time_approval(tmp_path, args):
    engine = _allow_shell_engine(tmp_path, tmp_path / "dir" / "control")
    result = await engine.check_permission("bash", {"command": f"chmod {args}"})
    assert result.permission == PermissionLevel.ASK
    assert result.matched_rule == "immutable_control_plane_unparsed"
    assert PermissionInterruptRail._requires_one_time_approval(result)


@pytest.mark.asyncio
async def test_chmod_mode_does_not_exempt_protected_or_dynamic_targets(tmp_path):
    engine = _allow_shell_engine(tmp_path, tmp_path / "control")
    protected = await engine.check_permission("bash", {"command": "chmod +x ordinary.txt ./control/config.yaml"})
    assert protected.permission == PermissionLevel.DENY
    recursive = await engine.check_permission("bash", {"command": "chmod -R +x ./control"})
    assert recursive.permission == PermissionLevel.DENY
    for command in (
        "chmod +x $target", "chmod +x ./ordinary.txt $target", "chmod $mode ./ordinary.txt",
        "chmod +x ./files/*", "chmod +x ./ordinary.txt > $target", "chmod +x ./{a,b}",
    ):
        result = await engine.check_permission("bash", {"command": command})
        assert result.matched_rule == "immutable_control_plane_unparsed"


def test_dynamic_read_target_does_not_trigger_control_plane_approval(tmp_path):
    engine = _allow_shell_engine(tmp_path, tmp_path / "control")

    cmdlet = engine._immutable_control_guard.evaluate("powershell", {"command": "Get-Content $path"})
    dotnet = engine._immutable_control_guard.evaluate("powershell", {"command": "[IO.File]::ReadAllText($path)"})

    assert cmdlet is None
    assert dotnet is None


@pytest.mark.asyncio
@pytest.mark.parametrize("command", [
    "Write-Output '> $notARedirect'",
    "cp $source './safe-destination.txt'",
])
async def test_quoted_text_and_dynamic_read_source_keep_normal_allow(tmp_path, command):
    engine = _allow_shell_engine(tmp_path, tmp_path / "control")

    direct = engine._immutable_control_guard.evaluate("powershell", {"command": command})
    result = await engine.check_permission("powershell", {"command": command})

    assert direct is None
    if command.startswith("Write-Output"):
        assert result.permission == PermissionLevel.ALLOW
    else:
        # The ordinary shell parser may still ask about expansion; the new
        # control-plane fallback must not be what introduces that prompt.
        assert result.matched_rule != "immutable_control_plane_unparsed"


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ['python -c "print(1)"', 'node -e "console.log(1)"'])
async def test_inline_code_without_protected_reference_keeps_normal_allow(tmp_path, command):
    engine = _allow_shell_engine(tmp_path, tmp_path / "control")

    direct = engine._immutable_control_guard.evaluate("bash", {"command": command})
    result = await engine.check_permission("bash", {"command": command})

    assert direct is None
    assert result.permission == PermissionLevel.ALLOW


def test_home_alias_matches_the_resolved_protected_root(tmp_path, monkeypatch):
    home = tmp_path / "linked" / ".." / "home"
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: home))
    engine = _allow_shell_engine(tmp_path, tmp_path / "home" / "control")

    result = engine._immutable_control_guard.evaluate(
        "powershell", {"command": 'Do-Something -Target "~/control/settings.yaml"'},
    )

    assert result.permission == PermissionLevel.ASK
    assert result.matched_rule == "immutable_control_plane_unparsed"


@pytest.mark.parametrize("alias,name", [("$env:APPDATA", "APPDATA"), ("%LOCALAPPDATA%", "LOCALAPPDATA")])
def test_appdata_aliases_match_protected_root(tmp_path, monkeypatch, alias, name):
    base = tmp_path / "app-data"
    monkeypatch.setenv(name, str(base))
    engine = _allow_shell_engine(tmp_path, base / "control")

    result = engine._immutable_control_guard.evaluate(
        "powershell", {"command": f'Do-Something -Target "{alias}/control/settings.yaml"'},
    )

    assert result.permission == PermissionLevel.ASK
    assert result.matched_rule == "immutable_control_plane_unparsed"


def test_alias_expansion_is_bounded_for_mixed_aliases(tmp_path, monkeypatch):
    from openjiuwen.harness.security.permission_engine.fileguard.immutable_control_plane import (
        _command_variants,
    )

    monkeypatch.setattr(
        Path, "home", classmethod(lambda _cls: tmp_path / "linked" / ".." / "home"),
    )
    monkeypatch.setenv("APPDATA", str(tmp_path / "roaming-link" / ".." / "roaming"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local-link" / ".." / "local"))
    command = (
        "$env:APPDATA/control/a $env:USERPROFILE/control/b $HOME/control/c "
        "%USERPROFILE%/control/d ${HOME}/control/e %LOCALAPPDATA%/control/f ~/control/g"
    )

    variants = _command_variants(command)

    assert len(variants) <= 19


@pytest.mark.asyncio
async def test_opaque_execution_asks_even_without_a_literal_protected_path(tmp_path):
    engine = _allow_shell_engine(tmp_path, tmp_path / "control")

    result = await engine.check_permission("powershell", {"command": "Invoke-Expression $payload"})

    assert result.permission == PermissionLevel.ASK
    assert result.matched_rule == "immutable_control_plane_unparsed"


@pytest.mark.asyncio
@pytest.mark.parametrize("protected_first", [False, True])
async def test_protected_deny_beats_project_ask_in_either_order(tmp_path, protected_first):
    protected = tmp_path / "control"
    engine = _allow_shell_engine(tmp_path, protected)
    project = f'python "{tmp_path / "setup.py"}"'
    denied = f'python "{protected / "evil.py"}"'
    command = f"{denied}; {project}" if protected_first else f"{project}; {denied}"

    result = await engine.check_permission("bash", {"command": command})

    assert result.permission == PermissionLevel.DENY
    assert result.matched_rule == "immutable_control_plane"


@pytest.mark.asyncio
async def test_initial_control_ask_does_not_hide_identity_deny(tmp_path, monkeypatch):
    from openjiuwen.harness.security.permission_engine.approve import operation_grants
    from openjiuwen.harness.security.permission_engine.models import PermissionResult

    protected = tmp_path / "control"
    target = protected / "evil.py"
    engine = _allow_shell_engine(tmp_path, protected)
    monkeypatch.setattr(
        engine._immutable_control_guard,
        "evaluate",
        lambda *_args, **_kwargs: PermissionResult(
            permission=PermissionLevel.ASK,
            matched_rule="immutable_project_execution_config",
        ),
    )
    identity = {
        "version": 2,
        "exe": "opaque-program",
        "dialect": "bash",
        "name": "",
        "schema": "test:1",
        "argv": [["literal", "write-config"]],
        "accesses": [(str(target), "write")],
    }
    subject = {
        "kind": "command",
        "cwd": str(tmp_path),
        "shell_type": "bash",
        "command": "opaque-program write-config",
        "command_identity": identity,
    }
    monkeypatch.setattr(operation_grants, "operation_subject", lambda *_: subject)
    args = {"command": subject["command"], "workdir": str(tmp_path), "shell_type": "bash"}

    result = await engine.check_permission("bash", args)

    assert result.permission == PermissionLevel.DENY
    assert result.matched_rule == "immutable_control_plane"


class _Session:
    def __init__(self) -> None:
        self.state: dict = {}

    def get_state(self, key):
        return self.state.get(key)

    def update_state(self, state: dict) -> None:
        self.state.update(state)


def _one_time_approval_rail(tmp_path, *, hosted_confirmation=None, protected: Path | None = None):
    persisted: list[str] = []
    config = {"enabled": True, "package_builtin_rules": False, "file_guard": {"enabled": False}}
    host = ToolPermissionHost(
        get_permissions_snapshot=lambda: dict(config),
        persist_allow_rule=lambda _cfg: persisted.append("permanent") or True,
        persist_session_allow_rule=lambda _cfg: persisted.append("session") or True,
        resolve_workspace_dir=lambda: tmp_path,
        request_permission_confirmation=hosted_confirmation,
    )
    engine = PermissionEngine(
        config, workspace_root=tmp_path, immutable_control_roots=[protected] if protected else [],
    ) if protected else None
    return PermissionInterruptRail(config=config, engine=engine, host=host), persisted


def _allow_shell_engine(workspace: Path, protected: Path) -> PermissionEngine:
    return PermissionEngine(
        {
            "enabled": True,
            "package_builtin_rules": False,
            "tools": {"bash": "allow", "powershell": "allow"},
            "file_guard": {"enabled": False},
        },
        workspace_root=workspace,
        immutable_control_roots=[protected],
    )



@pytest.mark.asyncio
@pytest.mark.parametrize("persist_allow", [False, True])
async def test_project_execution_config_remember_choice_becomes_one_time_on_resume(
    tmp_path, persist_allow,
):
    rail, persisted = _one_time_approval_rail(tmp_path)
    session = _Session()
    ctx = AgentCallbackContext(agent=object(), session=session)
    call = ToolCall(
        id="write-package",
        type="function",
        name="write_file",
        arguments='{"file_path": "%s", "content": "{}"}'
        % str(tmp_path / "package.json").replace("\\", "\\\\"),
    )

    decision = await rail.resolve_interrupt(
        ctx,
        call,
        {"approved": True, "auto_confirm": True, "persist_allow": persist_allow},
    )

    assert isinstance(decision, ApproveResult)
    assert persisted == []
    assert INTERRUPT_AUTO_CONFIRM_KEY not in session.state


@pytest.mark.asyncio
async def test_project_execution_config_hosted_remember_choice_becomes_one_time(tmp_path):
    async def confirm(_request):
        return PermissionConfirmResponse(
            approved=True,
            auto_confirm=True,
            persist_allow=True,
        )

    rail, persisted = _one_time_approval_rail(
        tmp_path,
        hosted_confirmation=confirm,
    )
    session = _Session()
    ctx = AgentCallbackContext(agent=object(), session=session)
    call = ToolCall(
        id="write-package",
        type="function",
        name="write_file",
        arguments='{"file_path": "%s", "content": "{}"}'
        % str(tmp_path / "package.json").replace("\\", "\\\\"),
    )

    decision = await rail.resolve_interrupt(ctx, call, user_input=None)

    assert isinstance(decision, ApproveResult)
    assert persisted == []
    assert INTERRUPT_AUTO_CONFIRM_KEY not in session.state


@pytest.mark.asyncio
async def test_unparsed_control_plane_approval_is_never_remembered(tmp_path):
    protected = tmp_path / "control"
    rail, persisted = _one_time_approval_rail(tmp_path, protected=protected)
    session = _Session()
    ctx = AgentCallbackContext(agent=object(), session=session)
    call = ToolCall(
        id="unparsed-control-plane",
        type="function",
        name="powershell",
        arguments=json.dumps({"command": f'Do-Something -Target "{protected / "settings.yaml"}"'}),
    )

    decision = await rail.resolve_interrupt(
        ctx, call, {"approved": True, "auto_confirm": True, "persist_allow": True},
    )

    assert isinstance(decision, ApproveResult)
    assert persisted == []
    assert INTERRUPT_AUTO_CONFIRM_KEY not in session.state
