# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Permission narrowing: merge a tool-level override into the base config.

The override can only *tighten* (restrict) permissions — never *loosen* them.
For each tool listed in the override, the effective permission level is the
``strictest()`` of the base level and the override level.
"""

from __future__ import annotations

import copy
from typing import Any

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import raise_error
from openjiuwen.core.common.logging import team_logger
from openjiuwen.harness.security.models import PermissionLevel

logger = team_logger

# strictest 排序与 agent_shield tiered ``_STRICTNESS`` 一致（DENY 数值最小 = 最严；
# UNDETERMINED 介于 ASK 与 ALLOW 之间）。配置里出现 ``undetermined`` 时不再 KeyError。
_STRICT_ORDER = {
    PermissionLevel.DENY: 0,
    PermissionLevel.ASK: 1,
    PermissionLevel.UNDETERMINED: 2,
    PermissionLevel.ALLOW: 3,
}


def _parse_level(value: str) -> PermissionLevel:
    v = (value or "").strip().lower()
    return PermissionLevel(v)


def strictest(*levels: PermissionLevel) -> PermissionLevel:
    if not levels:
        return PermissionLevel.ASK
    return min(levels, key=lambda p: _STRICT_ORDER[p])


def _baseline_level(
    tools_cfg: dict[str, Any], tool_name: str,
) -> tuple[PermissionLevel | None, str | None]:
    if tool_name not in tools_cfg:
        return None, None
    raw = tools_cfg[tool_name]
    if isinstance(raw, str):
        try:
            return _parse_level(raw), f"tools.{tool_name}"
        except ValueError:
            logger.warning(
                "[PermissionEngine] permission.tiered_policy.invalid_tool_level tool=%s value=%r",
                tool_name,
                raw,
            )
            return None, None
    if isinstance(raw, dict) and isinstance(raw.get("*"), str):
        try:
            logger.warning(
                "[PermissionEngine] permission.tiered_policy.tools_dict_non_scalar tool=%s using=asterisk_only",
                tool_name,
            )
            return _parse_level(raw["*"]), f"tools.{tool_name}.*"
        except ValueError:
            return None, None
    logger.warning(
        "[PermissionEngine] permission.tiered_policy.invalid_tool_baseline tool=%s reason=non_scalar_level",
        tool_name,
    )
    return None, None


def narrow_permissions(
    base_config: dict[str, Any],
    tools_override: dict[str, str],
) -> dict[str, Any]:
    """Narrow base permissions by applying tool-level overrides.

    For each tool in ``tools_override``, the result level is
    ``strictest(base_level, override_level)``.  For tools not listed in the
    base ``tools`` dict, the effective base level is resolved from ``defaults``
    (per-key → wildcard ``"*"`` → fallback ``ASK``) before applying
    ``strictest()``.

    This guarantees the result is never less restrictive than either input.
    All other fields (``defaults``, ``rules``, ``approval_overrides`,
    ``permission_mode``, etc.) are preserved unchanged.

    Args:
        base_config: Full permission config dict (as consumed by PermissionEngine).
            Tool baselines support scalar levels and legacy dictionaries with
            a valid string "*" level. A legacy dictionary keeps its path
            rules. Each string level in that dictionary is replaced by
            ``strictest`` of itself and the override, so a path deny is not
            folded away. Invalid explicit baselines are rejected; only
            missing or None baselines use the existing defaults fallback.
        tools_override: Flat ``{tool_name: level_string}`` dict.
            Only ``"allow"`` / ``"ask"`` / ``"deny"`` are valid values;
            ``"undetermined"`` is rejected because the override is a
            user-facing surface (spawn_teammate permissions) with
            three-value semantics. Base levels may still be
            ``"undetermined"`` (engine output) and pass through untouched.

    Returns:
        Deep-copied config dict with the ``tools`` field narrowed.
    """
    narrowed = copy.deepcopy(base_config)
    base_tools = narrowed.get("tools") or {}
    defaults = narrowed.get("defaults") or {}

    for tool_name, override_level_str in tools_override.items():
        override_level = PermissionLevel(override_level_str)
        if override_level is PermissionLevel.UNDETERMINED:
            raise_error(
                StatusCode.AGENT_TEAM_CONFIG_INVALID,
                reason=(
                    f"Override level for tool {tool_name} must be "
                    f"allow, ask or deny, got {override_level_str!r}"
                ),
            )
        base_level_str = base_tools.get(tool_name)

        if isinstance(base_level_str, dict):
            base_level, _ = _baseline_level(base_tools, tool_name)
            if base_level is None:
                raise_error(
                    StatusCode.AGENT_TEAM_CONFIG_INVALID,
                    reason=f"Invalid base permission level for tool {tool_name}",
                )
            kept = dict(base_level_str)
            for key, raw_level in list(kept.items()):
                if not isinstance(raw_level, str):
                    continue
                try:
                    parsed_level = _parse_level(raw_level)
                except ValueError:
                    if key == "*":
                        raise_error(
                            StatusCode.AGENT_TEAM_CONFIG_INVALID,
                            reason=f"Invalid base permission level for tool {tool_name}",
                        )
                    continue
                kept[key] = strictest(parsed_level, override_level).value
            base_tools[tool_name] = kept
            continue
        if base_level_str is not None:
            base_level, _ = _baseline_level(base_tools, tool_name)
            if base_level is None:
                raise_error(
                    StatusCode.AGENT_TEAM_CONFIG_INVALID,
                    reason=f"Invalid base permission level for tool {tool_name}",
                )
            narrowed_level = strictest(base_level, override_level)
        else:
            # Resolve effective base level from defaults.
            default_str = defaults.get(tool_name) or defaults.get("*")
            default_level = _parse_level(default_str) if default_str else PermissionLevel.ASK
            narrowed_level = strictest(default_level, override_level)

        base_tools[tool_name] = narrowed_level.value

    narrowed["tools"] = base_tools
    return narrowed


def format_base_permissions_for_desc(
    config: dict[str, Any],
    *,
    lang: str = "en",
) -> str:
    """Format base permission rules as readable text.

    Generates a multi-line description of the current base permission
    configuration (explicit tool rules + defaults fallback) and the
    narrowing constraints, suitable for injection into prompts or
    tool descriptions where the caller needs to understand what
    permissions are in effect and what narrowing is allowed.

    Args:
        config: Full permission config dict (as consumed by PermissionEngine).
        lang: ``"en"`` or ``"cn"`` for bilingual output.

    Returns:
        Multi-line string describing current base permissions and narrowing
        rules.  Returns empty string if both ``tools`` and ``defaults`` are
        empty or missing.
    """
    tools = config.get("tools") or {}
    defaults = config.get("defaults") or {}
    if not tools and not defaults:
        return ""

    lines: list[str] = []

    if lang == "cn":
        lines.append("当前 teammate 的基础权限规则：")
    else:
        lines.append("Current teammate base permissions:")

    # List explicit tool rules first.
    for tool, level in sorted(tools.items()):
        lines.append(f"- {tool}: {level}")

    # List per-tool defaults that are not shadowed by an explicit rule above.
    # narrow_permissions resolves defaults[tool] before defaults["*"], so the
    # description must expose the same precedence.
    for tool, level in sorted(defaults.items()):
        if tool == "*" or tools.get(tool) is not None:
            continue
        if lang == "cn":
            lines.append(f"- {tool}: {level} (defaults 兜底)")
        else:
            lines.append(f"- {tool}: {level} (defaults fallback)")

    # Show the default wildcard if present (tools not listed above follow this).
    wildcard = defaults.get("*")
    if wildcard:
        if lang == "cn":
            lines.append(f"- 其他未列出的工具: {wildcard} (defaults 兜底)")
        else:
            lines.append(f"- Other tools not listed above: {wildcard} (defaults fallback)")

    # Narrowing rules explanation.
    if lang == "cn":
        lines.append("")
        lines.append(
            "创建成员的时候，你可以根据任务风险设置更严格的工具权限；"
            "例如对只读分析任务禁用写入类工具，或将高风险执行类工具从 allow 收紧为 ask/deny。"
            "不得授予比上述基础权限更宽的权限。"
        )
        lines.append("收窄规则：只能收紧，不能放宽。")
        lines.append("ask → deny ✓  |  allow → ask/deny ✓  |  deny → allow/ask ✗ (自动修正)")
    else:
        lines.append("")
        lines.append(
            "When creating a member, you may set stricter tool permissions based on task risk; for example, "
            "disable write tools for read-only analysis tasks, or narrow high-risk execution tools from allow "
            "to ask/deny. You must not grant permissions broader than the base permissions above."
        )
        lines.append("Narrowing rules: only tightening, never loosening.")
        lines.append("ask → deny ✓  |  allow → ask/deny ✓  |  deny → allow/ask ✗ (auto-corrected)")

    return "\n".join(lines)


__all__ = [
    "format_base_permissions_for_desc",
    "narrow_permissions",
]
