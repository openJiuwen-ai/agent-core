# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Team-mode permission narrowing must import after the permission_engine split."""

from __future__ import annotations

import copy

import pytest

from openjiuwen.agent_teams.security.narrowing import (
    format_base_permissions_for_desc,
    narrow_permissions,
)
from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import BaseError


def test_narrow_permissions_import_and_tighten() -> None:
    from openjiuwen.agent_teams.security.narrowing import narrow_permissions

    narrowed = narrow_permissions(
        {"tools": {"bash": "allow"}, "defaults": {"*": "allow"}},
        {"bash": "ask"},
    )
    assert narrowed["tools"]["bash"] == "ask"

@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("base_level", ["allow", "ask", "deny"])
@pytest.mark.parametrize("override", ["allow", "ask", "deny"])
def test_scalar_and_legacy_base_have_identical_strictest_results(legacy, base_level, override):
    base = {
        "enabled": True,
        "tools": {"write_file": {"*": base_level, "/ignored": "allow"} if legacy else base_level,
                  "read_file": "allow"},
        "defaults": {"*": "allow"},
        "rules": [{"tool": "write_file", "decision": "deny"}],
        "file_guard": {"allow": ["workspace/**"]},
    }
    before = copy.deepcopy(base)
    result = narrow_permissions(base, {"write_file": override})
    order = ["allow", "ask", "deny"]
    expected = max([base_level, override], key=order.index)
    if legacy:
        assert result["tools"]["write_file"]["*"] == expected
        assert result["tools"]["write_file"]["/ignored"] == max(["allow", override], key=order.index)
    else:
        assert result["tools"]["write_file"] == expected
    assert base == before
    assert result["rules"] == before["rules"] and result["file_guard"] == before["file_guard"]
    assert result["tools"]["read_file"] == "allow"


def test_legacy_path_deny_survives_allow_override():
    result = narrow_permissions(
        {"tools": {"write_file": {"*": "allow", "/etc/passwd": "deny", "/etc/**": "deny"}}},
        {"write_file": "allow"},
    )
    assert result["tools"]["write_file"] == {
        "*": "allow",
        "/etc/passwd": "deny",
        "/etc/**": "deny",
    }


@pytest.mark.parametrize("tools", [{}, {"write_file": None}])
@pytest.mark.parametrize("defaults, expected", [
    ({"write_file": "deny", "*": "allow"}, "deny"),
    ({"*": "deny"}, "deny"),
    ({}, "ask"),
])
def test_missing_and_none_base_retain_original_default_precedence(tools, defaults, expected):
    result = narrow_permissions({"tools": tools, "defaults": defaults}, {"write_file": "allow"})
    assert result["tools"]["write_file"] == expected


@pytest.mark.parametrize("value", ["invalid", {}, {"path": "deny"}, {"*": "invalid"}, {"*": False}, 0, False])
def test_invalid_explicit_base_cannot_fall_back_to_allow(value):
    with pytest.raises(BaseError) as raised:
        narrow_permissions({"tools": {"write_file": value}, "defaults": {"*": "allow"}},
                           {"write_file": "allow"})
    assert raised.value.status == StatusCode.AGENT_TEAM_CONFIG_INVALID


def test_no_override_preserves_legacy_base_unchanged():
    base = {"tools": {"write_file": {"*": "ask"}}, "defaults": {"*": "allow"}}
    result = narrow_permissions(base, {})
    assert result == base and result is not base


def test_strictest_handles_undetermined_without_key_error():
    """排序表补 UNDETERMINED（与 agent_shield tiered _STRICTNESS 对齐），配置
    出现 ``undetermined`` 基线时不再 KeyError。"""
    from agent_shield.tool_permission import PermissionLevel

    from openjiuwen.agent_teams.security.narrowing import strictest

    assert strictest(PermissionLevel.UNDETERMINED, PermissionLevel.ALLOW) == PermissionLevel.UNDETERMINED
    assert strictest(PermissionLevel.DENY, PermissionLevel.UNDETERMINED) == PermissionLevel.DENY

    result = narrow_permissions(
        {"tools": {"write_file": "undetermined"}, "defaults": {"*": "allow"}},
        {"write_file": "allow"},
    )
    assert result["tools"]["write_file"] == "undetermined"


@pytest.mark.parametrize("base", [{}, {"tools": {"write_file": "allow"}}])
def test_override_rejects_undetermined_three_value_surface(base):
    """override 是 spawn_teammate.permissions 用户面，只收三值；
    ``undetermined`` 仅允许作为基线直通，作为 override 显式拒绝。"""
    with pytest.raises(BaseError) as raised:
        narrow_permissions(base, {"write_file": "undetermined"})
    assert raised.value.status == StatusCode.AGENT_TEAM_CONFIG_INVALID


@pytest.mark.parametrize(
    ("base_config", "override", "expected_tools"),
    [
        ({"tools": None, "defaults": {"*": "allow"}}, {"bash": "ask"}, {"bash": "ask"}),
        ({"tools": None, "defaults": {"*": "deny"}}, {"bash": "allow"}, {"bash": "deny"}),
        ({"tools": {"read_file": "allow"}, "defaults": None}, {"bash": "allow"}, {"read_file": "allow", "bash": "ask"}),
        ({"tools": None, "defaults": None}, {"bash": "allow"}, {"bash": "ask"}),
        ({"tools": None, "defaults": {"*": "allow"}}, {}, {}),
    ],
)
def test_narrow_permissions_handles_null_tools_and_defaults(base_config, override, expected_tools):
    """YAML empty mappings (null) for tools/defaults fall back to empty dicts without AttributeError."""
    result = narrow_permissions(base_config, override)
    assert result["tools"] == expected_tools


def test_format_base_permissions_handles_null_tools_and_defaults():
    """format_base_permissions_for_desc treats None tools/defaults identically to empty dicts."""
    desc_null_tools = format_base_permissions_for_desc(
        {"tools": None, "defaults": {"*": "ask"}},
        lang="en",
    )
    assert desc_null_tools == format_base_permissions_for_desc(
        {"tools": {}, "defaults": {"*": "ask"}},
        lang="en",
    )
    assert "Other tools not listed above: ask" in desc_null_tools

    desc_null_defaults = format_base_permissions_for_desc(
        {"tools": {"read_file": "allow"}, "defaults": None},
        lang="en",
    )
    assert desc_null_defaults == format_base_permissions_for_desc(
        {"tools": {"read_file": "allow"}, "defaults": {}},
        lang="en",
    )
    assert "- read_file: allow" in desc_null_defaults

    assert format_base_permissions_for_desc({"tools": None, "defaults": None}, lang="en") == ""
    assert format_base_permissions_for_desc({"tools": None, "defaults": None}, lang="cn") == ""


def test_format_base_permissions_lists_per_tool_defaults_before_wildcard():
    config = {"tools": {"read_file": "allow"}, "defaults": {"*": "ask", "grep": "deny"}}
    desc = format_base_permissions_for_desc(config, lang="en")

    assert "- grep: deny (defaults fallback)" in desc
    assert "- Other tools not listed above: ask (defaults fallback)" in desc
    assert desc.index("- grep: deny") < desc.index("- Other tools not listed above")
    assert narrow_permissions(config, {"grep": "allow"})["tools"]["grep"] == "deny"


def test_format_base_permissions_shows_defaults_only_tool_in_cn():
    desc = format_base_permissions_for_desc(
        {"tools": {"read_file": "allow"}, "defaults": {"grep": "deny"}},
        lang="cn",
    )

    assert "- grep: deny (defaults 兜底)" in desc
    assert "其他未列出的工具" not in desc
