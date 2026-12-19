# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""core 只持有包内内置权限数据，判定在 agent_shield。

覆盖数据读取入口（命令规则 / sensitive_paths / net_urls）以及 rail 发布副本
上附带内置数据的契约：宿主快照不回流、开关关闭时不附带、URL 底线不被放宽。
"""

from __future__ import annotations

import re
import time

from openjiuwen.harness.rails.security.tool_security_rail import _with_package_builtin_data
from openjiuwen.harness.security.builtin_rules import (
    get_package_builtin_rules_path,
    inline_package_command_rules,
    load_package_command_rules,
    load_package_net_urls,
    load_package_sensitive_paths,
    package_builtin_rules_enabled,
)


def test_package_builtin_rules_enabled_defaults_to_true() -> None:
    assert package_builtin_rules_enabled(None) is True
    assert package_builtin_rules_enabled({}) is True
    assert package_builtin_rules_enabled({"package_builtin_rules": True}) is True
    assert package_builtin_rules_enabled({"package_builtin_rules": "false"}) is False
    assert package_builtin_rules_enabled({"package_builtin_rules": False}) is False


def test_package_rules_yaml_ships_with_core() -> None:
    assert get_package_builtin_rules_path().is_file()


def test_load_package_command_rules_carries_yaml_action() -> None:
    rules = load_package_command_rules()
    assert rules
    assert all(isinstance(rule.get("action"), str) for rule in rules)
    assert all("layer" not in rule for rule in rules)


def test_inline_package_command_rules_puts_builtin_first() -> None:
    user_rule = {"id": "user-1", "tools": ["shell"], "pattern": "re:ls", "action": "ask"}
    merged = inline_package_command_rules({"rules": [user_rule]})
    rules = merged["rules"]
    assert rules[-1] == user_rule
    assert all(rule.get("layer") == "builtin" for rule in rules[:-1])
    assert len(rules) - 1 == len(load_package_command_rules())


def test_inline_package_command_rules_respects_switch() -> None:
    user_rule = {"id": "user-1", "tools": ["shell"], "pattern": "re:ls", "action": "ask"}
    merged = inline_package_command_rules(
        {"rules": [user_rule], "package_builtin_rules": False}
    )
    assert merged["rules"] == [user_rule]


def test_inline_package_command_rules_is_idempotent() -> None:
    once = inline_package_command_rules({"rules": []})
    twice = inline_package_command_rules(once)
    assert twice["rules"] == once["rules"]


def test_load_package_sensitive_paths_expands_home_and_axes() -> None:
    entries = load_package_sensitive_paths()
    assert entries
    for entry in entries:
        assert entry["layer"] == "builtin"
        assert entry["read"] == entry["write"] == entry["exec"]
        assert entry["read"] in {"ask", "deny"}
        assert not entry["path"].startswith("~/")


def test_load_package_net_urls_only_allow_or_deny() -> None:
    urls = load_package_net_urls()
    assert urls
    assert set(urls.values()) <= {"allow", "deny"}


def test_published_config_carries_package_data_without_touching_host_snapshot() -> None:
    host = {
        "package_builtin_rules": True,
        "rules": [{"id": "user-1", "tools": ["shell"], "pattern": "re:ls", "action": "ask"}],
        "file_guard": {"enabled": True, "paths": []},
        "net_guard": {"enabled": True, "urls": {"169.254.169.254": "allow"}},
    }
    published = _with_package_builtin_data(host)

    assert any(rule.get("layer") == "builtin" for rule in published["rules"])
    assert published["rules"][-1]["id"] == "user-1"
    assert published["builtin"]["sensitive_paths"] == load_package_sensitive_paths()
    # URL 底线走 builtin.net_urls 显式通道，宿主的 net_guard.urls 不被改写。
    assert published["builtin"]["net_urls"] == load_package_net_urls()
    assert published["net_guard"]["urls"] == {"169.254.169.254": "allow"}
    # 宿主快照保持原样：内置数据不回落到落盘与控制面。
    assert host["rules"][0]["id"] == "user-1"
    assert "builtin" not in host
    assert host["net_guard"]["urls"] == {"169.254.169.254": "allow"}


def test_published_config_skips_package_data_when_switch_off() -> None:
    host = {"package_builtin_rules": False, "rules": [], "net_guard": {"enabled": True}}
    assert _with_package_builtin_data(host) == host


def test_published_config_keeps_net_guard_absent() -> None:
    published = _with_package_builtin_data({"package_builtin_rules": True, "rules": []})
    assert "net_guard" not in published


def test_inline_package_command_rules_keeps_host_builtin_layer_rules() -> None:
    host_builtin = {
        "id": "host-builtin-1",
        "tools": ["shell"],
        "pattern": "re:mkfs",
        "action": "deny",
        "layer": "builtin",
    }
    merged = inline_package_command_rules({"rules": [host_builtin]})
    assert host_builtin in merged["rules"]


def test_published_config_keeps_host_builtin_sensitive_paths() -> None:
    package = load_package_sensitive_paths()
    host_entry = {"path": "**/host-secret/**", "match": "glob", "read": "deny"}
    # 同路径的宿主条目不得放宽包内底线。
    shadowed = {"path": package[0]["path"], "match": "glob", "read": "ask"}
    published = _with_package_builtin_data(
        {
            "package_builtin_rules": True,
            "rules": [],
            "builtin": {"sensitive_paths": [host_entry, shadowed]},
        }
    )
    paths = published["builtin"]["sensitive_paths"]
    assert host_entry in paths
    assert shadowed not in paths
    assert paths[-len(package):] == package


def test_registered_config_reads_back_host_policy_only() -> None:
    """持久化/回滚路径读回的配置不得带上注入的内置数据。"""
    from agent_shield.tool_permission import get_permission_manager
    from openjiuwen.harness.rails.security.tool_security_rail import PermissionInterruptRail

    key = "test-builtin-registered-config"
    host = {
        "package_builtin_rules": True,
        "rules": [{"id": "user-1", "tools": ["shell"], "pattern": "re:ls", "action": "ask"}],
        "net_guard": {"enabled": True, "urls": {}},
    }
    rail = PermissionInterruptRail(config=host, permission_key=key)
    try:
        registered = rail._registered_config()
        assert "builtin" not in registered
        assert [rule["id"] for rule in registered["rules"]] == ["user-1"]
        assert registered["net_guard"]["urls"] == {}

        published = dict(get_permission_manager().get_config(key))
        assert "builtin" in published
        assert any(rule.get("layer") == "builtin" for rule in published["rules"])
    finally:
        get_permission_manager().remove_config(key)


def _registry_rule_pattern() -> str:
    rules = [rule for rule in load_package_command_rules() if rule.get("id") == "shell_registry_delete"]
    assert rules, "package builtin_rules.yaml must ship shell_registry_delete"
    pattern = rules[0]["pattern"]
    assert pattern.startswith("re:")
    return pattern[3:].strip()


def test_registry_delete_rule_matches_variants_and_respects_separators() -> None:
    """注册表删除规则的命中面必须稳定，且不跨命令分隔符误命中。

    见 B_20261216_1530_registry-regex-backtracking。core 只持有数据、判定在
    agent_shield，所以这里直接对包内 pattern 断言；规则失去覆盖后 YAML 仍然合法，
    只会静默放行。
    """
    pattern = _registry_rule_pattern()
    denied = (
        "reg delete HKLM\\Software\\Foo /f",
        "Remove-Item HKCU:\\Software\\Foo -Recurse",
        "Remove-Item -LiteralPath HKLM:\\SOFTWARE\\Vendor -Recurse -Force",
        "Remove-ItemProperty -Path HKLM:\\Software\\X -Name Y",
        "ri   'HKCC:\\x'",
        "Remove-Item -Path Registry::HKEY_LOCAL_MACHINE\\Software\\Foo",
        "remove-item hklm:\\x",
    )
    allowed = (
        "Remove-Item .\\notes.txt",
        "Remove-Item a | echo HKLM:",
        "Remove-Item a; echo HKLM:",
        "Remove-Item a && echo HKLM:",
    )
    for command in denied:
        assert re.search(pattern, command, re.IGNORECASE), command
    for command in allowed:
        assert not re.search(pattern, command, re.IGNORECASE), command


def test_registry_delete_rule_long_input_stays_fast() -> None:
    """长输入不得让注册表规则回溯爆炸。

    旧写法（``(?:\\s[^\\n\\r;|&]*?)+?`` 嵌套量词）在 22 个 token 上实测 2.2 秒，
    200 个 token 起超出可等待范围；新写法在毫秒以下。阈值 100 ms 只用于区分两种
    量级，不约束机器快慢。规模取 22 是为了在没有 pytest-timeout 时也能几秒内失败。
    """
    pattern = _registry_rule_pattern()
    command = "Remove-Item " + " ".join(["a"] * 22) + " notregistry"
    started = time.perf_counter()
    matched = re.search(pattern, command, re.IGNORECASE)
    elapsed_ms = (time.perf_counter() - started) * 1000
    assert matched is None, command
    assert elapsed_ms < 100, f"{elapsed_ms:.1f} ms for {len(command)} chars"
