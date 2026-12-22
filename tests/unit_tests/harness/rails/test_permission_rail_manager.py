# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""PermissionInterruptRail owns registration under its permission key."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from agent_shield.tool_permission import PermissionLevel, get_permission_manager

from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext
from openjiuwen.harness.rails.interrupt.interrupt_base import ApproveResult, RejectResult
from openjiuwen.harness.rails.security.tool_security_rail import PermissionInterruptRail
from openjiuwen.harness.security.host import ToolPermissionHost
from openjiuwen.harness.security.permission_key import DEFAULT_KEY

_KEY = "test-rail-manager"
_CONFIG = {
    "enabled": True,
    "schema": "tiered_policy",
    "permission_mode": "normal",
    "defaults": {"*": "ask"},
    "tools": {"bash": "allow"},
    "rules": [],
    "approval_overrides": [],
}


@pytest.fixture(autouse=True)
def _clean_key():
    yield
    manager = get_permission_manager()
    if manager.has_config(_KEY):
        manager.remove_config(_KEY)


def _call(command: str) -> ToolCall:
    return ToolCall(id="c1", type="function", name="bash", arguments=json.dumps({"command": command}))


def _ctx() -> AgentCallbackContext:
    return AgentCallbackContext(agent=MagicMock(), extra={})


def test_rail_defaults_to_default_key() -> None:
    assert PermissionInterruptRail().permission_key == DEFAULT_KEY


@pytest.mark.parametrize("bad", ["", "  ", 1])
def test_rail_rejects_invalid_key(bad) -> None:
    with pytest.raises(ValueError):
        PermissionInterruptRail(permission_key=bad)


def test_rail_registers_on_construct() -> None:
    PermissionInterruptRail(config=_CONFIG, permission_key=_KEY)
    assert get_permission_manager().has_config(_KEY)
    assert get_permission_manager().get_config(_KEY)["tools"]["bash"] == "allow"


@pytest.mark.asyncio
async def test_decides_with_config_registered_at_construct() -> None:
    rail = PermissionInterruptRail(config=_CONFIG, permission_key=_KEY)

    decision = await rail.resolve_interrupt(_ctx(), _call("ls"), None, {})

    assert isinstance(decision, ApproveResult)


@pytest.mark.asyncio
async def test_update_config_applies_to_next_decision() -> None:
    rail = PermissionInterruptRail(config=_CONFIG, permission_key=_KEY)
    deny = {**_CONFIG, "tools": {"bash": "deny"}}

    rail.update_config(deny)
    decision = await rail.resolve_interrupt(_ctx(), _call("ls"), None, {})

    assert isinstance(decision, RejectResult)


@pytest.mark.asyncio
async def test_unregistered_key_fails_closed_with_key_error() -> None:
    rail = PermissionInterruptRail(permission_key=_KEY)

    with pytest.raises(KeyError):
        await rail.resolve_interrupt(_ctx(), _call("ls"), None, {})


@pytest.mark.asyncio
async def test_unregistered_key_aborts_the_actual_callback_chain() -> None:
    from openjiuwen.core.runner.callback.errors import AbortError
    from openjiuwen.core.runner.callback.framework import AsyncCallbackFramework
    from openjiuwen.core.single_agent.rail.base import ToolCallInputs

    rail = PermissionInterruptRail(permission_key=_KEY)
    ctx = _ctx()
    ctx.inputs = ToolCallInputs(tool_call=_call("ls"), tool_name="bash")
    framework = AsyncCallbackFramework(enable_logging=False)
    await framework.register("before_tool", rail.before_tool_call)
    with pytest.raises(AbortError):
        await framework.trigger("before_tool", ctx)


@pytest.mark.asyncio
async def test_inactive_checks_hook_skips_decision() -> None:
    rail = PermissionInterruptRail(
        permission_key=_KEY,
        host=ToolPermissionHost(tool_permission_checks_active=lambda: False),
    )

    decision = await rail.resolve_interrupt(_ctx(), _call("ls"), None, {})

    assert isinstance(decision, ApproveResult)


def test_uninit_releases_only_for_owner() -> None:
    rail = PermissionInterruptRail(config=_CONFIG, permission_key=_KEY)
    owner = MagicMock(name="owner")
    child = MagicMock(name="subagent")

    rail.init(owner)
    rail.init(child)  # shared inherit: second init must not steal ownership

    rail.uninit(child)
    assert get_permission_manager().has_config(_KEY)

    rail.uninit(owner)
    assert not get_permission_manager().has_config(_KEY)

    # Idempotent: a second owner uninit must not raise.
    rail.uninit(owner)


_ASK_BASH = {**_CONFIG, "tools": {"bash": "ask"}}


def test_persist_through_host_callback_requires_host_to_update_rail() -> None:
    """1B: host persists; host must call rail.update_config (rail does not)."""
    manager = get_permission_manager()
    seen: list[dict] = []
    rail_box: dict = {}

    def persist(cfg: dict) -> bool:
        seen.append(cfg)
        rail_box["rail"].update_config(cfg)
        return True

    rail = PermissionInterruptRail(
        config=_ASK_BASH,
        permission_key=_KEY,
        host=ToolPermissionHost(persist_allow_rule=persist),
    )
    rail_box["rail"] = rail

    assert rail._persist_allow_always("bash", {"command": "echo hi"}) is True
    assert seen
    assert manager.get_config(_KEY)["approval_overrides"]


def test_persist_by_rail_publishes_after_successful_yaml_write(tmp_path: Path) -> None:
    yaml_path = tmp_path / "config.yaml"
    rail = PermissionInterruptRail(
        config={**_ASK_BASH, "runtime": {"workspace_root": str(tmp_path)}},
        permission_key=_KEY,
        host=ToolPermissionHost(permission_yaml_path=yaml_path),
    )

    assert rail._persist_allow_always("bash", {"command": "echo hi"}) is True

    published = get_permission_manager().get_config(_KEY)
    assert published["approval_overrides"]
    assert published["runtime"] == {"workspace_root": str(tmp_path)}
    assert yaml_path.exists()


def test_failed_persist_publishes_nothing() -> None:
    rail = PermissionInterruptRail(
        config=_ASK_BASH,
        permission_key=_KEY,
        host=ToolPermissionHost(persist_allow_rule=lambda cfg: False),
    )

    assert rail._persist_allow_always("bash", {"command": "echo hi"}) is False
    assert get_permission_manager().get_config(_KEY) == _ASK_BASH


_HIGH_RISK_PATTERNS = [r"\brm\s+-[^\s]*[rf][^\s]*[rf]\b", r"\brm\s+.*--force\b"]


def test_sparse_update_config_keeps_always_on_components() -> None:
    """Sparse snapshots (hot patches / yaml publish) must not silently drop the
    disabled-mode guard floor: keep_keys preserves ``always_on_components``."""
    base = {**_CONFIG, "always_on_components": ["host_guard"]}
    rail = PermissionInterruptRail(config=base, permission_key=_KEY)

    rail.update_config({"enabled": False})

    published = get_permission_manager().get_config(_KEY)
    assert published["enabled"] is False
    assert published["always_on_components"] == ["host_guard"]
    assert rail._static_config["always_on_components"] == ["host_guard"]


@pytest.mark.asyncio
async def test_disabled_with_always_on_publishes_active_policy() -> None:
    """disabled + always_on: the rail publishes a policy the engine still judges.

    Transport-level pin (rail → manager → engine): a whitelisted-component hit
    keeps ASK under ``enabled: false``; a miss is allowed. Component judgment
    semantics are covered by agent-security's own tests.
    """
    cfg = {
        "enabled": False,
        "always_on_components": ["high_risk_command"],
        "package_builtin_rules": False,
        "high_risk_command": {"enabled": True, "patterns": list(_HIGH_RISK_PATTERNS)},
        "defaults": {"*": "allow"},
        "tools": {"bash": "allow"},
        "rules": [],
    }
    rail = PermissionInterruptRail(config=cfg, permission_key=_KEY)
    assert rail.enabled is False

    manager = get_permission_manager()
    miss = await manager.check_permission("bash", {"command": "ls"}, _KEY)
    hit = await manager.check_permission("bash", {"command": "rm -rf /tmp/x"}, _KEY)

    assert miss.permission is PermissionLevel.ALLOW
    assert hit.permission is PermissionLevel.ASK


def _count_publishes(monkeypatch) -> list[str]:
    manager = get_permission_manager()
    calls: list[str] = []
    original = manager.update_config

    def counting(config, key=None):
        calls.append(key)
        return original(config, key)

    monkeypatch.setattr(manager, "update_config", counting)
    return calls


def test_identical_runtime_patch_does_not_rebuild_engine(monkeypatch, tmp_path) -> None:
    rail = PermissionInterruptRail(config=dict(_CONFIG), permission_key=_KEY)
    rail.set_trusted_dirs([str(tmp_path)])
    rail.set_workspace_root(tmp_path)
    calls = _count_publishes(monkeypatch)

    rail.set_trusted_dirs([str(tmp_path)])
    rail.set_workspace_root(tmp_path)
    rail.update_config(dict(rail._static_config))

    assert calls == []
    assert get_permission_manager().get_config(_KEY)["runtime"]["trusted_dirs"] == [
        str(Path(tmp_path).resolve())
    ]


def test_changed_runtime_patch_still_publishes(monkeypatch, tmp_path) -> None:
    rail = PermissionInterruptRail(config=dict(_CONFIG), permission_key=_KEY)
    rail.set_trusted_dirs([str(tmp_path)])
    calls = _count_publishes(monkeypatch)

    other = tmp_path / "other"
    other.mkdir()
    rail.set_trusted_dirs([str(other)])

    assert calls == [_KEY]


def test_republishes_when_manager_config_replaced_elsewhere(monkeypatch) -> None:
    rail = PermissionInterruptRail(config=dict(_CONFIG), permission_key=_KEY)
    get_permission_manager().update_config({**_CONFIG, "tools": {"bash": "deny"}}, _KEY)
    calls = _count_publishes(monkeypatch)

    rail.update_config(dict(rail._static_config))

    assert calls == [_KEY]
    assert get_permission_manager().get_config(_KEY)["tools"]["bash"] == "allow"


def test_republishes_after_release() -> None:
    rail = PermissionInterruptRail(config=dict(_CONFIG), permission_key=_KEY)
    rail.uninit(MagicMock())
    assert not get_permission_manager().has_config(_KEY)

    rail.update_config(dict(rail._static_config))

    assert get_permission_manager().has_config(_KEY)


def _link_dir(target: Path, link: Path) -> None:
    """Directory symlink, or a junction on Windows without symlink privilege."""
    try:
        link.symlink_to(target, target_is_directory=True)
        return
    except OSError:
        pass
    try:
        import _winapi
    except ImportError:
        pytest.skip("cannot create directory links here")
    _winapi.CreateJunction(str(target), str(link))


def _repoint(link: Path, target: Path) -> None:
    if link.is_symlink():
        link.unlink()
    else:
        link.rmdir()  # junction: rmdir removes the link, not the target
    _link_dir(target, link)


@pytest.mark.asyncio
async def test_relinked_workspace_republishes_file_guard(tmp_path) -> None:
    """Same workspace_root text, link moved from A to B: B gets workspace rules, A does not."""
    first, second = tmp_path / "A", tmp_path / "B"
    for folder in (first, second):
        folder.mkdir()
        (folder / "x.txt").write_text("x")
    link = tmp_path / "workspace-link"
    _link_dir(first, link)
    config = {
        **_CONFIG,
        "tools": {"read_file": "allow"},
        "file_guard": {
            "enabled": True,
            "defaults": {"read": "ask", "write": "ask", "exec": "ask"},
            "workspace": {"read": "allow", "write": "allow", "exec": "allow"},
        },
    }
    rail = PermissionInterruptRail(config=config, permission_key=_KEY)
    manager = get_permission_manager()

    async def level(folder: Path) -> PermissionLevel:
        result = await manager.check_permission("read_file", {"file_path": str(folder / "x.txt")}, _KEY)
        return result.permission

    rail.set_workspace_root(link)
    assert (await level(first), await level(second)) == (PermissionLevel.ALLOW, PermissionLevel.ASK)

    _repoint(link, second)
    rail.set_workspace_root(link)
    assert (await level(first), await level(second)) == (PermissionLevel.ASK, PermissionLevel.ALLOW)


def test_relinked_rule_path_republishes(monkeypatch, tmp_path) -> None:
    first, second = tmp_path / "A", tmp_path / "B"
    first.mkdir()
    second.mkdir()
    link = tmp_path / "rule-link"
    _link_dir(first, link)
    config = {**_CONFIG, "file_guard": {"enabled": True, "paths": [{"path": str(link), "read": "allow"}]}}
    rail = PermissionInterruptRail(config=config, permission_key=_KEY)
    calls = _count_publishes(monkeypatch)

    rail.update_config(dict(rail._static_config))
    assert calls == []

    _repoint(link, second)
    rail.update_config(dict(rail._static_config))
    assert calls == [_KEY]
