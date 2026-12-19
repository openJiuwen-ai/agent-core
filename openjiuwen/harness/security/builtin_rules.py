# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Package builtin permission data: command rules, sensitive paths, net URLs.

core 只持有数据（``harness/resources/builtin_rules.yaml``）与读取入口，不做
allow / ask / deny 判定——判定全部在 agent_shield。宿主把这里读到的数据经
PermissionManager 的 config 传给 agent_shield 计算。

``package_builtin_rules_enabled`` 是整份包内数据（命令规则、sensitive_paths、
net_urls）的宿主开关，缺失默认 True。每条 YAML 条目自带默认 ``action``，本模块
只复制它，不按 ``severity`` 映射。
"""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

import yaml

from openjiuwen.core.common.logging import security_logger

logger = security_logger

_COMMAND_RULES_CACHE: tuple[str, float, list[dict[str, Any]]] | None = None
_SENSITIVE_PATHS_CACHE: tuple[str, float, list[dict[str, Any]]] | None = None
_NET_URLS_CACHE: tuple[str, float, dict[str, str]] | None = None
_VALID_ACTIONS = frozenset({"ask", "deny", "allow"})
_VALID_NET_ACTIONS = frozenset({"allow", "deny"})
_FALSE_STRINGS = frozenset({"false", "0", "no", "off"})
_TRUE_STRINGS = frozenset({"true", "1", "yes", "on"})
_HOME_PREFIX = "~/"


def package_builtin_rules_enabled(permissions: dict[str, Any] | None) -> bool:
    """Whether to inject package command rules, sensitive_paths, and net_urls."""
    if not isinstance(permissions, dict):
        return True
    value = permissions.get("package_builtin_rules")
    if value is None:
        return True
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in _FALSE_STRINGS:
            return False
        if lowered in _TRUE_STRINGS:
            return True
    return True


def _package_rules_yaml_path() -> Path:
    here = Path(__file__).resolve()
    for parent in here.parents:
        if parent.name == "harness":
            return parent / "resources" / "builtin_rules.yaml"
    return here.parent.parent / "resources" / "builtin_rules.yaml"


def get_package_builtin_rules_path() -> Path:
    """Absolute path of package ``resources/builtin_rules.yaml``."""
    return _package_rules_yaml_path()


def _load_package_yaml() -> dict[str, Any]:
    path = _package_rules_yaml_path()
    if not path.is_file():
        logger.warning(
            "[PermissionEngine] permission.builtin_rules.yaml_missing package_path=%s",
            path,
        )
        return {}
    with path.open(encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    return data if isinstance(data, dict) else {}


def _yaml_action(item: dict[str, Any], *, namespace: str) -> str | None:
    action = item.get("action")
    if not (isinstance(action, str) and action.strip()):
        logger.warning(
            "[PermissionEngine] permission.%s.missing_action id=%r",
            namespace,
            item.get("id"),
        )
        return None
    action = action.strip().lower()
    if action not in _VALID_ACTIONS:
        logger.warning(
            "[PermissionEngine] permission.%s.invalid_action id=%r action=%r",
            namespace,
            item.get("id"),
            action,
        )
        return None
    if action == "allow":
        logger.warning(
            "[PermissionEngine] permission.%s.skip id=%r reason=allow_not_allowed",
            namespace,
            item.get("id"),
        )
        return None
    return action


def load_package_command_rules() -> list[dict[str, Any]]:
    """Raw package command rules (default ``action`` lives on each YAML entry)."""
    global _COMMAND_RULES_CACHE
    path = _package_rules_yaml_path()
    if not path.is_file():
        return []
    try:
        mtime = path.stat().st_mtime_ns
    except OSError:
        mtime = -1
    key = str(path.resolve())
    if _COMMAND_RULES_CACHE is not None:
        ck, mt, rules = _COMMAND_RULES_CACHE
        if ck == key and mt == mtime:
            return [dict(rule) for rule in rules]
    data = _load_package_yaml()
    rules = [r for r in (data.get("rules") or []) if isinstance(r, dict)]
    _COMMAND_RULES_CACHE = (key, mtime, rules)
    return [dict(rule) for rule in rules]


def inline_package_command_rules(
    permissions: dict[str, Any] | None,
) -> dict[str, Any]:
    """Copy package command rules into effective ``rules`` using YAML ``action``."""
    cfg = deepcopy(permissions) if isinstance(permissions, dict) else {}
    if not package_builtin_rules_enabled(cfg):
        return cfg
    existing = cfg.get("rules") if isinstance(cfg.get("rules"), list) else []
    raw_rules = load_package_command_rules()
    package_ids = {str(rule.get("id")) for rule in raw_rules if rule.get("id")}
    # 只剥离 core 注入的包内规则（幂等）；宿主自带的 layer="builtin" 规则属于 shield
    # 的 builtin override 面，原样保留。
    user_rules: list[dict[str, Any]] = []
    for r in existing:
        if not isinstance(r, dict):
            continue
        if r.get("layer") == "builtin" and str(r.get("id")) in package_ids:
            continue
        user_rules.append(dict(r))
    package_rules: list[dict[str, Any]] = []
    for raw in raw_rules:
        action = _yaml_action(raw, namespace="command_rules")
        if action is None:
            continue
        item = dict(raw)
        item["layer"] = "builtin"
        item["action"] = action
        package_rules.append(item)
    cfg["rules"] = package_rules + user_rules
    return cfg


def _expand_home_path(raw: str) -> str:
    text = str(raw or "").strip()
    if text.startswith(_HOME_PREFIX) or text == "~":
        home = Path.home().as_posix().rstrip("/")
        rest = text[1:].lstrip("/")
        return f"{home}/{rest}" if rest else home
    return text


def load_package_sensitive_paths() -> list[dict[str, Any]]:
    """file_guard path entries from package ``sensitive_paths`` (YAML ``action``)."""
    global _SENSITIVE_PATHS_CACHE
    path = _package_rules_yaml_path()
    if not path.is_file():
        return []
    try:
        mtime = path.stat().st_mtime_ns
    except OSError:
        mtime = -1
    key = str(path.resolve())
    if _SENSITIVE_PATHS_CACHE is not None:
        ck, mt, entries = _SENSITIVE_PATHS_CACHE
        if ck == key and mt == mtime:
            return [dict(e) for e in entries]
    data = _load_package_yaml()
    raw_list = data.get("sensitive_paths") or []
    out: list[dict[str, Any]] = []
    if isinstance(raw_list, list):
        for item in raw_list:
            if not isinstance(item, dict):
                continue
            raw_path = item.get("path")
            if not isinstance(raw_path, str) or not raw_path.strip():
                continue
            action = _yaml_action(item, namespace="sensitive_paths")
            if action is None:
                continue
            entry = dict(item)
            entry["path"] = _expand_home_path(raw_path)
            entry["match"] = str(item.get("match") or "glob")
            entry["read"] = action
            entry["write"] = action
            entry["exec"] = action
            entry["layer"] = "builtin"
            out.append(entry)
    _SENSITIVE_PATHS_CACHE = (key, mtime, out)
    return [dict(e) for e in out]


def _parse_net_action(value: Any) -> str | None:
    raw: Any = value
    if isinstance(value, dict):
        raw = value.get("action") if value.get("action") is not None else value.get("fetch")
    if not isinstance(raw, str) or not raw.strip():
        return None
    action = raw.strip().lower()
    if action not in _VALID_NET_ACTIONS:
        return None
    return action


def load_package_net_urls() -> dict[str, str]:
    """Package hostname/URL keys mapped to ``allow`` / ``deny``."""
    global _NET_URLS_CACHE
    path = _package_rules_yaml_path()
    if not path.is_file():
        return {}
    try:
        mtime = path.stat().st_mtime_ns
    except OSError:
        mtime = -1
    key = str(path.resolve())
    if _NET_URLS_CACHE is not None:
        ck, mt, entries = _NET_URLS_CACHE
        if ck == key and mt == mtime:
            return dict(entries)
    data = _load_package_yaml()
    raw = data.get("net_urls") or {}
    out: dict[str, str] = {}
    if isinstance(raw, dict):
        for pattern, value in raw.items():
            if not isinstance(pattern, str) or not pattern.strip():
                continue
            action = _parse_net_action(value)
            if action is None:
                logger.warning(
                    "[PermissionEngine] permission.net_urls.skip pattern=%r reason=invalid_action",
                    pattern,
                )
                continue
            out[pattern.strip()] = action
    _NET_URLS_CACHE = (key, mtime, dict(out))
    return dict(out)


__all__ = [
    "get_package_builtin_rules_path",
    "inline_package_command_rules",
    "load_package_command_rules",
    "load_package_net_urls",
    "load_package_sensitive_paths",
    "package_builtin_rules_enabled",
]
