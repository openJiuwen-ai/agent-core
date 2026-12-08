# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""``merge_permission_results`` 委托 security 引擎合并的回归（检视「重叠收敛」）。

旧的自实现合并会丢 ``risk_level`` / ``path_hits``，并在 ``permission is None``
时 ``_RANK[None]`` 直接 ``KeyError``；现在薄委托 ``PermissionEngine.merge_results``
（公开静态方法），排序与字段合并语义以 security 仓为准。
"""

from __future__ import annotations

from agent_shield.tool_permission import PermissionLevel, PermissionResult, RiskLevel
from openjiuwen.harness.security.permission_checks import merge_permission_results


def test_merge_keeps_strongest_decision_and_risk_level():
    merged = merge_permission_results(
        [
            PermissionResult(PermissionLevel.ALLOW, "a", "allow rule", risk_level=RiskLevel.NONE),
            PermissionResult(PermissionLevel.ASK, "b", "ask rule", risk_level=RiskLevel.HIGH),
        ]
    )

    assert merged.permission == PermissionLevel.ASK
    assert merged.matched_rule == "b"
    assert merged.risk_level == RiskLevel.HIGH
    assert merged.warnings == []


def test_merge_survives_none_permission_without_key_error():
    """组件只给了部分结论（permission=None）时不再 KeyError，回落 ASK。"""
    merged = merge_permission_results(
        [
            PermissionResult(None, None, "partial component verdict"),
            PermissionResult(PermissionLevel.ALLOW, "a", "allow rule"),
        ]
    )

    assert merged.permission == PermissionLevel.ALLOW


def test_merge_union_of_warnings_and_ask_accesses():
    merged = merge_permission_results(
        [
            PermissionResult(
                PermissionLevel.ALLOW, "a", "allow", warnings=["w1"], ask_accesses=[("/tmp/a", "read")]
            ),
            PermissionResult(
                PermissionLevel.ALLOW, "b", "allow", warnings=["w1", "w2"], ask_accesses=[("/tmp/b", "write")]
            ),
        ]
    )

    assert merged.warnings == ["w1", "w2"]
    assert sorted(merged.ask_accesses) == [("/tmp/a", "read"), ("/tmp/b", "write")]
