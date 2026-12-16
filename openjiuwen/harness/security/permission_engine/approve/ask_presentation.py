# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Categorized HITL ASK copy: title / summary for permission dialogs.

Keep the legacy title/summary metadata while rendering intent, tool description,
all identified file operations and a static risk level. Display information does
not change the permission decision or remembered authorization scope.
"""

from __future__ import annotations

import re
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from openjiuwen.core.sys_operation.cwd import get_cwd
from openjiuwen.harness.security.permission_engine.models import PermissionResult
from openjiuwen.harness.security.permission_engine.toolguard.tool_categories import (
    is_shell_tool,
    shell_tools_from_config,
)

if TYPE_CHECKING:
    from openjiuwen.harness.security.permission_engine.fileguard.path_extract import FileAction

_FETCH_TOOLS = frozenset({"mcp_fetch_webpage", "fetch_webpage", "web_fetch_webpage"})

_PATH_ACTION = {
    "write_file": "write",
    "write_text_file": "write",
    "write": "write",
    "edit_file": "edit",
    "search_replace": "edit",
    "read_file": "read",
    "read_text_file": "read",
    "read": "read",
    "list_dir": "list",
    "list_files": "list",
    "glob_file_search": "list",
    "glob": "list",
}

_PATH_ARG_KEYS = (
    "path",
    "file_path",
    "target_file",
    "file",
    "old_path",
    "new_path",
    "source_path",
    "dest_path",
    "directory",
    "dir",
)

_FINDING_LABELS = {
    "download_and_execute": "下载并执行",
    "dynamic_or_encoded_execution": "动态或编码执行",
    "shell_risky_structure": "含重定向或命令替换等结构",
    "shell_too_complex": "命令结构过复杂",
}

_RULE_RISK_LABELS = {
    "shell_data_exfiltration": "文件外发",
    "shell_download_and_execute": "下载并执行",
    "shell_obfuscated_or_dynamic_execution": "动态或编码执行",
    "shell_reverse_shell_or_bind_shell": "反向或绑定 shell",
    "shell_privilege_escalation": "提权",
    "shell_fs_recursive_or_forced_delete": "递归或强制删除",
    "shell_ps_recursive_or_forced_delete": "递归或强制删除",
    "del_guard": "批量删除",
    "batch_delete": "批量删除",
    "shell_registry_delete": "注册表删除",
    "shell_disk_partition_or_raw_device_write": "磁盘分区或裸设备写入",
    "shell_remote_execution_or_lateral_movement": "远程执行或横向移动",
    "shell_fork_bomb_or_resource_abuse": "资源滥用",
    "shell_system_shutdown_or_reboot": "关机或重启",
    "shell_chmod_world_writable": "权限放宽为全局可写",
    "shell_ld_preload_hijack": "LD_PRELOAD 劫持",
    "shell_clear_audit_history": "清除审计记录",
    "shell_disable_firewall": "关闭防火墙",
    "shell_docker_privileged": "Docker 特权运行",
}

# Composed policies label rule hits by source; keep legacy rules[...] support.
_RULE_ID_RE = re.compile(r"(?:(?:builtin|user|cloud)(?:_group)?|rules)\[([^\]]+)\]")
_FILE_SUFFIX_RE = re.compile(r"^\.[A-Za-z0-9]{1,15}$")
_ESCALATING = frozenset({"MEDIUM", "HIGH", "CRITICAL"})
_ACTION_RANK = {"write": 0, "delete": 0, "exec": 1, "read": 2}
_ACTION_CN = {"read": "读取", "write": "写入", "exec": "执行", "access": "访问", "delete": "删除"}
_SOURCE_ORDER = {"tool_arg": 0, "shlex": 1, "llm": 2, "script_scan": 3}
_RISK_RANK = {"低": 0, "中": 1, "高": 2}
_SEVERITY_LEVEL = {"LOW": "低", "MEDIUM": "中", "HIGH": "高", "CRITICAL": "高"}
# Display-only static checks adapted from the enterprise permission checker.
_STATIC_RISK_PATTERNS = (
    ("高", r"(?i)(^|[&|;(]\s*)(rm|del|erase)\b"),
    ("高", r"(?i)(^|[&|;(]\s*)(rmdir|rd)\b[^\r\n&|;]*\s/[sq]\b"),
    ("高", r"(?i)\b(remove-item|rm)\b[^\r\n&|;]*\s-(r|recurse|force|rf)\b"),
    ("高", r"(?i)\b(reg\s+delete|format|shutdown|reboot|mkfs|dd\s+if=|>\s*/dev/)\b"),
    ("高", r"(?i)\bpowershell(?:\.exe)?\b[^\r\n&|;]*(?:-enc|-encodedcommand)\b"),
    ("高", r"(?i)\b(curl|wget|iwr|invoke-webrequest)\b[^\r\n|]*\|\s*(sh|bash|iex|powershell)\b"),
    ("中", r"(?i)\b(sudo|chmod|chown|set-executionpolicy)\b"),
    ("中", r"(?i)\b(pip\s+install|npm\s+install|pnpm\s+install|yarn\s+add)\b"),
    ("中", r"(?i)(^|[&|;(]\s*)(node|python|python3|py|ruby|perl|php|pwsh|powershell|cmd|bash|sh)\b"),
    ("中", r"(?i)(^|[&|;(]\s*)(npm|npx|pnpm|yarn)\b"),
    ("中", r"(?i)(^|[&|;(]\s*)(copy|xcopy|robocopy|move|ren|rename)\b"),
    ("中", r"(?i)\b(new-item|set-content|add-content|out-file)\b"),
    ("中", r"(?<![<>=])>(?![>=])|>>"),
)


@dataclass(frozen=True)
class PermissionAskPresentation:
    category: str
    title: str
    summary: str
    details: str = ""
    intent: str = ""
    tool_name: str = ""
    description: str = ""
    # (path, read|write|exec|access, source), in stable extraction order.
    file_operations: tuple[tuple[str, str, str], ...] = ()
    risk_level: str = ""


def permission_intent_first_line(
    tool_name: str,
    permission_config: Mapping[str, Any] | None = None,
) -> str:
    """Natural-language intent shared by interrupt and hosted approvals."""
    if is_shell_tool(tool_name, shell_tools_from_config(permission_config)) or tool_name == "exec_command":
        return "助手想要在你的设备上运行程序指令"
    if tool_name.startswith("send_file_to_user"):
        return "助手想要给你发送一个文件"
    if tool_name in {"memory_get", "read_memory"}:
        return "助手想要读取你的记忆内容"
    if tool_name in {
        "grep",
        "glob",
        "glob_file_search",
        "free_search",
        "paid_search",
        "mcp_free_search",
        "mcp_paid_search",
        "mcp_petal_search",
    }:
        return "助手想要检索网络或本地信息"
    action = _PATH_ACTION.get(tool_name)
    if action in {"read", "list"}:
        return "助手想要读取你设备上的文件"
    if action in {"write", "edit"} or tool_name == "apply_patch":
        return "助手想要修改你设备上的文件"
    if tool_name in _FETCH_TOOLS:
        return "助手想要获取网页内容"
    return "助手想要执行一项需要你授权的操作"


def _file_operations(
    name: str,
    args: dict[str, Any],
    result: PermissionResult,
    permission_config: Mapping[str, Any] | None,
    workspace: Path | None,
) -> tuple[tuple[str, str, str], ...]:
    from openjiuwen.harness.security.permission_engine.fileguard.path_extract import extract_accesses_native

    try:
        extraction_name = "mcp_exec_command" if name == "exec_command" else name
        accesses = extract_accesses_native(extraction_name, args, workspace or Path(get_cwd()), permission_config)
    except (OSError, RuntimeError, ValueError):
        accesses = []
    operations: list[tuple[str, str, str]] = [(str(path), op_action, source) for path, op_action, source in accesses]
    # 批量删除：已经抽到的目标也要标 delete，不能只给“提取漏掉”的路径打补丁。
    is_batch_delete = "del_guard" in (result.matched_rule or "")
    delete_keys = {_operation_path_key(path) for path in (result.external_paths or [])}
    if is_batch_delete:
        rewritten: list[tuple[str, str, str]] = []
        for path, op_action, source in operations:
            if delete_keys:
                if _operation_path_key(path) in delete_keys:
                    op_action = "delete"
            elif op_action == "write":
                op_action = "delete"
            rewritten.append((path, op_action, source))
        operations = rewritten
    # Never lose paths already identified by the permission decision if extraction
    # cannot reproduce them. Unknown actions are explicitly shown as access.
    known_paths = {_operation_path_key(path) for path, _, _ in operations}
    action = _PATH_ACTION.get(name, "access")
    action = {"edit": "write", "list": "read"}.get(action, action)
    fallback_action = "delete" if is_batch_delete else action
    for path in result.external_paths or []:
        if _operation_path_key(path) not in known_paths:
            operations.append((str(path), fallback_action, "tool_arg"))
    operations.sort(key=lambda item: _SOURCE_ORDER.get(item[2], len(_SOURCE_ORDER)))
    seen: set[tuple[str, str]] = set()
    unique: list[tuple[str, str, str]] = []
    for path, action, source in operations:
        key = (_operation_path_key(path), action)
        if key not in seen:
            seen.add(key)
            unique.append((path, action, source))
    return tuple(unique)


def _operation_path_key(path: str) -> str:
    if os.name == "nt" or re.match(r"^[A-Za-z]:[\\/]", path) or path.startswith("\\\\"):
        return _path_key(path)
    return path.rstrip("/")


def _risk_level(
    name: str,
    args: dict[str, Any],
    result: PermissionResult,
    permission_config: Mapping[str, Any] | None,
) -> str:
    """Static display classification; never changes ALLOW/ASK/DENY."""
    levels = ["低"]
    risk = getattr(result, "risk", None)
    if isinstance(risk, dict) and isinstance(risk.get("level"), str) and risk["level"] in _RISK_RANK:
        levels.append(risk["level"])
    if result.external_paths:
        levels.append("高")
    for finding in getattr(result, "findings", None) or []:
        level = _SEVERITY_LEVEL.get(str(getattr(finding, "severity", "")).upper())
        if level:
            levels.append(level)
    matched = result.matched_rule or ""
    if "file_guard" in matched:
        levels.append("高")
    ids = set(_RULE_ID_RE.findall(matched))
    if ids.intersection(_RULE_RISK_LABELS) or "interpreter_sink" in matched:
        levels.append("高")
    for rule in (permission_config or {}).get("rules", []) or []:
        if isinstance(rule, dict) and str(rule.get("id", "")) in ids:
            level = _SEVERITY_LEVEL.get(str(rule.get("severity", "")).upper())
            if level:
                levels.append(level)
    if "too_complex" in matched or "parse_unavailable" in matched:
        levels.append("中")
    if is_shell_tool(name, shell_tools_from_config(permission_config)) or name == "exec_command":
        command = _command_text(args)
        levels.extend(level for level, pattern in _STATIC_RISK_PATTERNS if re.search(pattern, command))
        if command.strip().startswith("$("):
            levels.append("高")
        elif "$(" in command or re.match(r"^%[^%\s]+%", command.strip()):
            levels.append("中")
    return max(levels, key=_RISK_RANK.__getitem__)


def _plain_text(text: str) -> str:
    return re.sub(r"([\\`*_{}\[\]<>#])", r"\\\1", " ".join(text.splitlines()))


def build_permission_ask_presentation(
    tool_name: str,
    tool_args: dict[str, Any] | None,
    result: PermissionResult,
    permission_config: Mapping[str, Any] | None = None,
    *,
    workspace: Path | None = None,
) -> PermissionAskPresentation:
    args = tool_args if isinstance(tool_args, dict) else {}
    name = (tool_name or "").strip() or "tool"
    category = _resolve_category(name, args, result, permission_config)
    title = _risk_title(result, category)
    summary = _summary_for_category(category, name, args, result, permission_config)

    return PermissionAskPresentation(
        category=category,
        title=title,
        summary=summary,
        details="",
        intent=permission_intent_first_line(name, permission_config),
        tool_name=name,
        description=str(args.get("description") or "").strip(),
        file_operations=_file_operations(name, args, result, permission_config, workspace),
        risk_level=_risk_level(name, args, result, permission_config),
    )


def render_ask_presentation_message(
    presentation: PermissionAskPresentation,
    *,
    always_allow_hint: str = "",
    command_details: str = "",
    supplemental_text: str = "",
) -> str:
    """Intent → tool/command → complete file list → risk → remember hint.

    Presentations constructed by older callers without an intent keep the
    legacy summary rendering. Product layers may insert display-only command
    details without modifying the original executable arguments.
    """
    if not presentation.intent:
        parts = [presentation.summary.strip()]
    else:
        parts = [f"**{_plain_text(presentation.intent)}**"]
        name = " ".join(presentation.tool_name.splitlines())
        longest = max((len(m.group()) for m in re.finditer(r"`+", name)), default=0)
        fence = "`" * max(1, longest + 1)
        tool_line = f"工具 {fence}{name}{fence} 需要授权才能执行"
        if presentation.description:
            tool_line += f"：{_plain_text(presentation.description)}"
        parts.append(tool_line)
        if command_details.strip():
            parts.append(command_details.strip())
        if presentation.file_operations:
            lines = [
                f"- {_ACTION_CN.get(action, action)} {_plain_text(path)}"
                for path, action, _ in presentation.file_operations
            ]
            parts.append("涉及的文件操作：\n\n" + "\n".join(lines))
        elif presentation.summary.strip() and not command_details.strip():
            parts.append(presentation.summary.strip())
        parts.append(f"**风险等级：{presentation.risk_level or '中'}风险**")
        if presentation.title.strip():
            parts.append(f"授权原因：{_plain_text(presentation.title.strip())}")
    if presentation.details.strip():
        parts.append(presentation.details.strip())
    if supplemental_text.strip():
        parts.append(supplemental_text.strip())
    hint = (always_allow_hint or "").strip()
    if hint:
        parts.append(hint)
    return "\n\n".join(parts).rstrip() + "\n"


def _summary_for_category(
    category: str,
    name: str,
    args: dict[str, Any],
    result: PermissionResult,
    permission_config: Mapping[str, Any] | None,
) -> str:
    if category == "path":
        return _path_summary(name, args, result, permission_config)
    if category == "network":
        return _network_summary(args) or name
    if category == "finding":
        return _shell_file_access_summary(
            name,
            args,
            result,
            permission_config,
            require_file_io=True,
        ) or _finding_summary(name, args, result)
    if category == "shell":
        return _shell_summary(name, args, result, permission_config)
    if category == "tool":
        return f"{name}（当前模式默认需确认）"
    return name


def _risk_title(result: PermissionResult, category: str) -> str:
    rule = (result.matched_rule or "").strip()
    if "del_guard" in rule:
        return "检测到批量删除，需要确认后才能执行"
    for rid in _RULE_ID_RE.findall(rule):
        label = _RULE_RISK_LABELS.get(rid)
        if label:
            return f"检测到{label}，需要确认后才能执行"
    if "interpreter_sink" in rule:
        return "检测到管道汇入解释器，需要确认后才能执行"
    if "too_complex" in rule or "parse_unavailable" in rule:
        return "检测到命令结构过复杂，需要确认后才能执行"
    finding = _finding_risk_label(result)
    if finding:
        return f"检测到{finding}，需要确认后才能执行"
    if category == "path":
        return "检测到受保护的文件路径访问，需要确认后才能执行"
    if category == "network":
        return "检测到需确认的网络访问，需要确认后才能执行"
    if category == "finding":
        return "检测到风险命令结构，需要确认后才能执行"
    if category == "shell":
        return "检测到需确认的命令执行，需要确认后才能执行"
    if category == "tool":
        return "工具需要授权后才能使用"
    return "操作需要授权"


def _finding_risk_label(result: PermissionResult) -> str:
    for item in getattr(result, "findings", None) or []:
        sev = str(getattr(item, "severity", "") or "").strip().upper()
        if sev not in _ESCALATING:
            continue
        reason = str(getattr(item, "reason", "") or "").strip()
        label = _FINDING_LABELS.get(reason)
        if label:
            return label
    return ""


def _resolve_category(
    tool_name: str,
    tool_args: dict[str, Any],
    result: PermissionResult,
    permission_config: Mapping[str, Any] | None = None,
) -> str:
    rule = (result.matched_rule or "").strip()
    parts = [p.strip() for p in rule.split("|") if p.strip()] if rule else []

    if any("file_guard" in p for p in parts) or rule.startswith("file_guard"):
        return "path"
    if _is_network_category(rule, parts, tool_name):
        return "network"
    if _has_escalating_findings(getattr(result, "findings", None)):
        return "finding"
    if is_shell_tool(tool_name, shell_tools_from_config(permission_config)) and _command_text(tool_args):
        return "shell"
    if parts or rule:
        return "tool"
    return "generic"


def _is_network_category(rule: str, parts: list[str], tool_name: str) -> bool:
    if any("net_guard" in p for p in parts):
        return True
    if any("network_guard" in p for p in parts):
        return True
    if rule.startswith("net_guard") or rule.startswith("network_guard"):
        return True
    return tool_name in _FETCH_TOOLS


def _has_escalating_findings(findings: list[Any] | None) -> bool:
    if not findings:
        return False
    for item in findings:
        sev = str(getattr(item, "severity", "") or "").strip().upper()
        if sev in _ESCALATING:
            return True
    return False


def _command_text(tool_args: dict[str, Any]) -> str:
    return str(tool_args.get("command", "") or tool_args.get("cmd", "") or "")


def _workdir(tool_args: dict[str, Any]) -> Path:
    raw = tool_args.get("workdir")
    if isinstance(raw, str) and raw.strip():
        try:
            return Path(raw).resolve()
        except (OSError, RuntimeError):
            pass
    return Path(".").resolve()


def _path_summary(
    tool_name: str,
    tool_args: dict[str, Any],
    result: PermissionResult,
    permission_config: Mapping[str, Any] | None = None,
) -> str:
    if is_shell_tool(tool_name, shell_tools_from_config(permission_config)):
        extracted = _shell_file_access_summary(
            tool_name,
            tool_args,
            result,
            permission_config,
        )
        if extracted:
            return extracted
    action = _PATH_ACTION.get(tool_name, tool_name)
    path = ""
    external = result.external_paths or []
    if external:
        path = str(external[0])
    if not path:
        path = _first_path_arg(tool_args)
    if path:
        return f"{action} {path}"
    return action


def _first_path_arg(tool_args: dict[str, Any]) -> str:
    for key in _PATH_ARG_KEYS:
        val = tool_args.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    for val in tool_args.values():
        if not isinstance(val, str) or not val.strip():
            continue
        if "/" in val or "\\" in val:
            return val.strip()
    return ""


def _network_summary(tool_args: dict[str, Any]) -> str:
    from openjiuwen.harness.security.permission_engine.netguard.net_guard import extract_fetch_url

    url = extract_fetch_url(tool_args)
    if url:
        return url
    for key in ("url", "uri", "host", "endpoint"):
        val = tool_args.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _shell_summary(
    tool_name: str,
    tool_args: dict[str, Any],
    result: PermissionResult,
    permission_config: Mapping[str, Any] | None = None,
) -> str:
    extracted = _shell_file_access_summary(
        tool_name,
        tool_args,
        result,
        permission_config,
        require_file_io=True,
    )
    if extracted:
        return extracted
    from openjiuwen.harness.security.permission_engine.toolguard.command_canonicalize import (
        canonicalize_shell_command_for_permission,
    )

    cmd = canonicalize_shell_command_for_permission(_command_text(tool_args))
    if cmd:
        return f"{tool_name}: {cmd}"
    return tool_name


def _shell_file_access_summary(
    tool_name: str,
    tool_args: dict[str, Any],
    result: PermissionResult,
    permission_config: Mapping[str, Any] | None = None,
    *,
    require_file_io: bool = False,
) -> str:
    if not is_shell_tool(tool_name, shell_tools_from_config(permission_config)):
        return ""
    cmd = _command_text(tool_args)
    if not cmd:
        return ""
    from openjiuwen.harness.security.permission_engine.fileguard.path_extract import (
        extract_shell_path_accesses,
        shell_type_for_file_access,
    )

    try:
        accesses = extract_shell_path_accesses(
            cmd,
            _workdir(tool_args),
            include_cd_reads=False,
            shell_type=shell_type_for_file_access(tool_name, tool_args),
        )
    except (OSError, RuntimeError, ValueError):
        return ""
    if require_file_io:
        accesses = [item for item in accesses if _is_file_io_access(item[0], item[1])]
    if not accesses:
        return ""
    picked = _pick_shell_access(accesses, result.external_paths or [])
    if picked is None:
        return ""
    path, action = picked
    return f"{action} {path}"


def _is_file_io_access(path: Path, action: str) -> bool:
    if action in {"write", "exec", "delete"}:
        return True
    if action != "read":
        return False
    text = str(path)
    if re.match(r"^[A-Za-z]:[\\/]", text):
        return True
    if text.startswith("/") and ":\\" in text:
        return False
    if "/" in path.suffix or "\\" in path.suffix:
        return False
    return True


def _looks_like_file_suffix(suffix: str) -> bool:
    """True for ``.txt`` / ``.docx``; false for POSIX artifacts like ``.jiuwenswarm\\agent``."""
    if not suffix or "/" in suffix or "\\" in suffix:
        return False
    return bool(_FILE_SUFFIX_RE.match(suffix))


def _pick_shell_access(
    accesses: list[tuple[Path, FileAction]],
    external_paths: list[str],
) -> tuple[Path, FileAction] | None:
    externals = [_path_key(item) for item in external_paths]
    if externals:
        for path, action in accesses:
            if _path_key(path) in externals:
                return path, action
        for path, action in accesses:
            for raw in external_paths:
                if _same_path(path, raw):
                    return path, action
    ordered = sorted(
        accesses,
        key=lambda item: _ACTION_RANK.get(item[1], 9),
    )
    path, action = ordered[0]
    return path, action


def _path_key(value: Path | str) -> str:
    text = str(value).replace("\\", "/").rstrip("/").casefold()
    return text


def _same_path(left: Path, right: str) -> bool:
    try:
        return left.resolve() == Path(right).resolve()
    except (OSError, RuntimeError):
        return _path_key(left) == _path_key(right)


def _finding_summary(tool_name: str, tool_args: dict[str, Any], result: PermissionResult) -> str:
    label = _finding_risk_label(result) or "风险命令行为"
    cmd = _command_text(tool_args)
    if cmd:
        return f"{label}: {cmd}"
    return f"{label} ({tool_name})"


__all__ = [
    "PermissionAskPresentation",
    "build_permission_ask_presentation",
    "render_ask_presentation_message",
    "permission_intent_first_line",
]
