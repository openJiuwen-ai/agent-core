# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""批量删除计数估算器（Pipeline D，删除数量防护）。

在 shell 类工具执行前，对命令里的删除目标做静态解析 + 文件系统递归计数，
用于把「一次调用删除大量文件」抬升为 ASK。

计数语义（对齐设计文档 §4.2）：

- 普通文件 / 符号链接 / 目录连接点（junction）：计 1（不追踪指向，指向目录也按 1 计）。
  POSIX 下操作数带尾部分隔符时按目录解析并跟随链接。Windows PowerShell 5.1
  已验证只删除链接本体；其它 PowerShell 版本无法证明时返回不完整状态。
- 目录：不统计目录节点自身，递归统计其内部的「文件 + 链接 + 子目录内容」。
- 空目录：计 0。
- 同一调用内多条删除命令的计数累加，并按绝对路径去重。路径只做规范化和拼接，
  不调用 ``resolve()``：解析会把链接替换成目标，导致链接身份丢失。
- 任何解析、展开、遍历或执行器语义上限都以 ``complete=False`` 传出。权限层必须
  对此请求确认，不能把部分结果当成零个或精确的删除数量。
"""

from __future__ import annotations

import glob as _glob
import os
import re
import shlex
import shutil
import stat as _stat
from collections.abc import Iterable
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from openjiuwen.harness.security.permission_engine.toolguard.command_canonicalize import (
    canonicalize_shell_command_for_permission,
)
from openjiuwen.harness.security.permission_engine.toolguard.shell_ast import (
    parse_shell_for_permission,
)

# 删除命令按 shell 归类。
_BASH_DELETE_CMDS = frozenset({"rm", "unlink"})
_CMD_DELETE_CMDS = frozenset({"del", "erase", "rd", "rmdir"})
_PS_DELETE_CMDS = frozenset({"remove-item", "ri", "rm", "del", "erase", "rd", "rmdir"})

# 改变后续命令工作目录的命令。``cd a && rm x`` 的 x 必须按 a 解析。
_BASH_CD_CMDS = frozenset({"cd"})
_CMD_CD_CMDS = frozenset({"cd", "chdir"})
_PS_CD_CMDS = frozenset({"cd", "chdir", "set-location", "sl"})

# 所有上限都失败为「不完整」，由 DeletionGuard 抬升为 ASK。
_MAX_CWD_CANDIDATES = 8
_MAX_COMMAND_SEGMENTS = 256
_MAX_ANALYSIS_STEPS = 4096
_MAX_DIRECTORY_DEPTH = 64
_MAX_DIRECTORY_ENTRIES = 100_000

# ReFS/NTFS 属性必须从不跟随目标的 lstat 结果读取。
_FILE_ATTRIBUTE_REPARSE_POINT = getattr(_stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_FILE_ATTRIBUTE_HIDDEN = getattr(_stat, "FILE_ATTRIBUTE_HIDDEN", 0x2)

# 未展开变量外壳（例如 ``$x`` / ``${x}`` / ``%VAR%``）。
_UNEXPANDED_VAR_RE = re.compile(r"\$(\w+|\{[^}]+\})|%\w+%")
_DELETE_HINT_RE = re.compile(r"(?i)\b(?:rm|unlink|del|erase|rd|rmdir|remove-item|ri)\b")

# ``'a','b'`` / ``"a","b"``：引号之间的逗号才是 PowerShell 列表分隔，引号内逗号不是。
_QUOTED_LIST_GAP_RE = re.compile(r"""['"]\s*,\s*['"]""")


@dataclass(frozen=True)
class DeletionCountAnalysis:
    """A count only when complete, otherwise a reason that consent is required."""

    count: int
    hit_paths: tuple[str, ...]
    complete: bool
    reason: str | None = None


class _IncompleteDeletionAnalysis(Exception):
    """The current command cannot be counted without guessing at its effects."""


def _basename_lower(cmd: str) -> str:
    base = Path(cmd.replace("\\", "/")).name.lower()
    if base.endswith(".exe"):
        base = base[:-4]
    return base


def _delete_cmds_for(shell_type: str) -> frozenset[str]:
    st = (shell_type or "auto").strip().lower()
    if st in {"cmd", "dos"}:
        return _CMD_DELETE_CMDS
    if st in {"powershell", "pwsh", "ps"}:
        return _PS_DELETE_CMDS
    return _BASH_DELETE_CMDS | _CMD_DELETE_CMDS | _PS_DELETE_CMDS


def _cd_cmds_for(shell_type: str) -> frozenset[str]:
    st = (shell_type or "auto").strip().lower()
    if st in {"cmd", "dos"}:
        return _CMD_CD_CMDS
    if st in {"powershell", "pwsh", "ps"}:
        return _PS_CD_CMDS
    return _BASH_CD_CMDS | _CMD_CD_CMDS | _PS_CD_CMDS


def _executor_shell_type(command: str, shell_type: str) -> str:
    """Infer only a dialect proven by the command; never guess from the host OS."""
    st = (shell_type or "auto").strip().lower()
    if st in {"powershell", "pwsh", "ps"}:
        return "powershell"
    if st in {"cmd", "dos"}:
        return "cmd"
    if st in {"bash", "sh"}:
        return st

    # Remove-Item and Set-Location are unambiguous PowerShell command names.
    # Shared aliases need the auto executor's command-specific selection below.
    try:
        segments, complete = _segments(command, st)
        if not complete:
            return "auto"
        saw_rm = False
        for segment in segments:
            tokens = _split_tokens(segment, st)
            if not tokens:
                continue
            cmd0 = _basename_lower(tokens[0].strip('"').strip("'"))
            if cmd0 in {"remove-item", "set-location"}:
                return "powershell"
            # The auto executor selects a POSIX shell for rm; PowerShellTool
            # always passes an explicit PowerShell dialect for its rm alias.
            saw_rm = saw_rm or cmd0 == "rm"
        return "sh" if saw_rm else "auto"
    except _IncompleteDeletionAnalysis:
        return "auto"


def _fallback_segments(text: str, shell_type: str) -> tuple[list[str], bool]:
    """Split commands while preserving quoted and escaped separators."""
    parts: list[str] = []
    buf: list[str] = []
    quote = ""
    complete = True
    st = (shell_type or "auto").strip().lower()
    escapes = (
        {"\\"}
        if st in {"bash", "sh"}
        else {"`"}
        if st in {"powershell", "pwsh", "ps"}
        else {"^"}
        if st in {"cmd", "dos"}
        else {"\\", "`", "^"}
    )
    index = 0
    while index < len(text):
        char = text[index]
        if char in escapes and index + 1 < len(text) and quote != "'":
            escaped_end = index + 2
            buf.extend(text[index:escaped_end])
            index = escaped_end
            continue
        if char in escapes and index + 1 == len(text) and st not in {"cmd", "dos"}:
            complete = False
            buf.append(char)
            index += 1
            continue
        if quote:
            buf.append(char)
            if char == quote:
                if st in {"powershell", "pwsh", "ps", "auto"} and index + 1 < len(text) and text[index + 1] == quote:
                    buf.append(text[index + 1])
                    index += 2
                    continue
                quote = ""
            index += 1
            continue
        if char in {"'", '"'}:
            quote = char
            buf.append(char)
            index += 1
            continue
        connector = next((operator for operator in ("&&", "||") if text.startswith(operator, index)), None)
        if connector is None and char in {";", "|", "\n", "\r"}:
            connector = char
        if connector is not None:
            part = "".join(buf).strip()
            if part:
                parts.append(part)
            buf = []
            index += len(connector)
            continue
        buf.append(char)
        index += 1
    if quote:
        complete = False
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    if len(parts) > _MAX_COMMAND_SEGMENTS:
        raise _IncompleteDeletionAnalysis("command segment limit exceeded")
    return parts, complete


def _segments(command: str, shell_type: str) -> tuple[list[str], bool]:
    """Trust a successful AST; never overwrite it with a blind regex split."""
    text = canonicalize_shell_command_for_permission((command or "").strip())
    if not text:
        return [], True
    parsed = parse_shell_for_permission(text)
    subcommands = [sc.text.strip() for sc in (parsed.subcommands or ()) if sc.text and sc.text.strip()]
    if parsed.kind == "simple" and subcommands:
        if len(subcommands) > _MAX_COMMAND_SEGMENTS:
            raise _IncompleteDeletionAnalysis("command segment limit exceeded")
        return subcommands, True
    return _fallback_segments(text, shell_type)


def _split_tokens(segment: str, shell_type: str) -> list[str]:
    try:
        posix = shell_type in {"bash", "sh"} or shell_type == "auto" and os.name != "nt"
        if os.name == "nt" and re.search(r"[A-Za-z]:[\\/]", segment):
            posix = False  # Keep Windows drive paths intact for the native test/host adapters.
        return shlex.split(segment.strip(), posix=posix)
    except ValueError as exc:
        raise _IncompleteDeletionAnalysis("shell tokenization is incomplete") from exc


def _is_flag(token: str, *, shell_type: str = "") -> bool:
    """``-r`` / ``--force`` 始终是旗标；CMD 才额外识别 ``/f`` 等开关。"""
    value = token.strip().strip('"').strip("'")
    if not value:
        return True
    if value.startswith("-"):
        return True
    if (shell_type or "").strip().lower() in {"cmd", "dos"} and re.match(r"^/[A-Za-z][A-Za-z0-9]*$", value):
        return True
    return False


def _peel_shlex_comma(token: str) -> str:
    """去掉 ``shlex(posix=False)`` 粘在下一参数上的前导逗号（``,'b'``）。"""
    raw = token.strip()
    while raw.startswith(","):
        nxt = raw[1:].lstrip()
        if not nxt:
            return ""
        if nxt[0] in "\"'" or re.match(r"^[A-Za-z]:[\\/]", nxt) or nxt.startswith(("\\\\", "./", "../", "/", "\\")):
            raw = nxt
            continue
        break
    return raw


def _split_unquoted_commas(token: str) -> list[str]:
    """按引号外的逗号拆分；引号内逗号保留（``'foo,bar.txt'`` 仍是一个路径）。"""
    parts: list[str] = []
    buf: list[str] = []
    quote = ""
    index = 0
    while index < len(token):
        char = token[index]
        if quote:
            if quote == "'" and token.startswith("''", index):
                buf.append("'")
                index += 2
                continue
            buf.append(char)
            if char == quote:
                quote = ""
            index += 1
            continue
        if char in "\"'":
            quote = char
            buf.append(char)
            index += 1
            continue
        if char == ",":
            part = "".join(buf).strip()
            if part:
                parts.append(part)
            buf = []
            index += 1
            continue
        buf.append(char)
        index += 1
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def split_shell_operands(token: str, *, shell_type: str, cmd0: str) -> list[str]:
    """把一个 shell 词展开成删除/路径操作数。"""
    if _is_flag(token, shell_type=shell_type):
        return []
    peeled = _peel_shlex_comma(token)
    if not peeled or _is_flag(peeled, shell_type=shell_type):
        return []
    st = (shell_type or "auto").strip().lower()
    split = (
        st in {"powershell", "pwsh", "ps"} or cmd0 in {"remove-item", "ri"} or bool(_QUOTED_LIST_GAP_RE.search(peeled))
    )
    if split and "," in peeled:
        return [part for part in _split_unquoted_commas(peeled) if part and not _is_flag(part, shell_type=shell_type)]
    return [peeled]


def _absolute_path(raw: str, base: Path, execution_shell: str) -> Path:
    """把操作数拼成绝对路径。只做规范化，不解析链接。"""
    expanded = os.path.expandvars(os.path.expanduser(raw))
    if execution_shell in {"powershell", "cmd"}:
        # PowerShell/CMD accept '\\' as a separator even when analysis runs on POSIX.
        expanded = expanded.replace("\\", "/")
    path = Path(expanded)
    candidate = path if path.is_absolute() else base / path
    return Path(os.path.normpath(os.path.abspath(str(candidate))))


def _is_link_like(path: str | os.PathLike[str], info: os.stat_result | None = None) -> bool:
    """符号链接 / 目录连接点判定。不跟随目标；悬空链接也返回 True。"""
    try:
        info = info if info is not None else os.lstat(path)
    except OSError:
        return False
    if _stat.S_ISLNK(info.st_mode):
        return True
    return bool(getattr(info, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT)


def _is_hidden(info: os.stat_result) -> bool:
    return bool(getattr(info, "st_file_attributes", 0) & _FILE_ATTRIBUTE_HIDDEN)


@lru_cache(maxsize=1)
def _windows_powershell_version() -> tuple[int, int] | None:
    """Read the system Windows PowerShell version without starting a process."""
    if os.name != "nt":
        return None
    try:
        from openjiuwen.core.sys_operation.local.shell_operation import _available_powershell

        executable = _available_powershell()
        resolved = shutil.which(executable) if not Path(executable).is_absolute() else executable
        system_root = Path(os.environ.get("SystemRoot") or os.environ.get("WINDIR") or r"C:\Windows")
        system_powershell = system_root / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
        if not resolved or Path(resolved).resolve() != system_powershell.resolve() or not system_powershell.is_file():
            return None
        import winreg

        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\PowerShell\3\PowerShellEngine") as key:
            raw = winreg.QueryValueEx(key, "PowerShellVersion")[0]
        major, minor = str(raw).split(".")[:2]
        return int(major), int(minor)
    except (AttributeError, ImportError, OSError, RuntimeError, TypeError, ValueError):
        return None


def _has_force_flag(tokens: list[str]) -> bool:
    return any(token.strip().strip('"').strip("'").lower() == "-force" for token in tokens[1:])


def _expand_target(raw: str, base: Path, execution_shell: str, force: bool) -> list[Path]:
    """展开一个操作数；任何方言或文件系统不确定性都显式抛出。"""
    raw = raw.strip().strip('"').strip("'")
    if not raw:
        return []
    if _UNEXPANDED_VAR_RE.search(raw):
        raise _IncompleteDeletionAnalysis("unexpanded deletion operand")
    trailing_sep = raw.endswith(("/", "\\"))
    expanded = os.path.expandvars(os.path.expanduser(raw))
    has_glob = any(char in expanded for char in ("*", "?", "["))
    try:
        candidate = _absolute_path(expanded, base, execution_shell)
    except (OSError, ValueError) as exc:
        raise _IncompleteDeletionAnalysis("deletion path cannot be normalized") from exc

    if not has_glob:
        try:
            info = os.lstat(candidate)
        except FileNotFoundError:
            return []
        except OSError as exc:
            raise _IncompleteDeletionAnalysis("deletion target is not accessible") from exc
        if trailing_sep and _is_link_like(candidate, info):
            if execution_shell == "powershell":
                # Windows PowerShell 5.1 removes only the junction/link itself.
                # Other versions must not display a made-up recursive count.
                if _windows_powershell_version() == (5, 1):
                    return [candidate]
                raise _IncompleteDeletionAnalysis("unverified PowerShell junction semantics")
            if execution_shell not in {"bash", "sh"}:
                raise _IncompleteDeletionAnalysis("unknown trailing-separator link semantics")
            try:
                return [Path(os.path.realpath(candidate))]
            except OSError as exc:
                raise _IncompleteDeletionAnalysis("link target cannot be resolved") from exc
        return [candidate]

    if execution_shell == "auto":
        raise _IncompleteDeletionAnalysis("unknown shell wildcard semantics")
    try:
        # PowerShell and CMD match dot-prefixed names with '*'; POSIX glob does not.
        include_hidden = execution_shell in {"powershell", "cmd"}
        matches = _glob.glob(str(candidate), recursive=True, include_hidden=include_hidden)
        out: list[Path] = []
        for match in matches:
            path = Path(os.path.normpath(os.path.abspath(match)))
            if execution_shell == "powershell" and not force and _is_hidden(os.lstat(path)):
                raise _IncompleteDeletionAnalysis("PowerShell hidden-file semantics require Force analysis")
            out.append(path)
        return out
    except _IncompleteDeletionAnalysis:
        raise
    except Exception as exc:  # noqa: BLE001 - partial glob results are not authoritative
        raise _IncompleteDeletionAnalysis("wildcard expansion is incomplete") from exc


def _entry_cost(
    path: Path,
    *,
    execution_shell: str = "",
    force: bool = False,
    budget: list[int] | None = None,
    depth: int = 0,
) -> int:
    """递归计数；不可读、超深或超工作量的树不能按部分数量返回。"""
    if budget is None:
        budget = [_MAX_DIRECTORY_ENTRIES]
    budget[0] -= 1
    if budget[0] < 0:
        raise _IncompleteDeletionAnalysis("directory entry work limit exceeded")
    try:
        info = os.lstat(path)
    except OSError as exc:
        raise _IncompleteDeletionAnalysis("directory entry is not accessible") from exc
    if execution_shell == "powershell" and not force and _is_hidden(info):
        raise _IncompleteDeletionAnalysis("PowerShell hidden-entry semantics are incomplete")
    if _is_link_like(path, info):
        return 1
    if _stat.S_ISREG(info.st_mode):
        return 1
    if not _stat.S_ISDIR(info.st_mode):
        return 0
    if depth >= _MAX_DIRECTORY_DEPTH:
        raise _IncompleteDeletionAnalysis("directory nesting limit exceeded")
    cost = 0
    try:
        with os.scandir(path) as entries:
            for entry in entries:
                child = Path(entry.path)
                cost += _entry_cost(
                    child,
                    execution_shell=execution_shell,
                    force=force,
                    budget=budget,
                    depth=depth + 1,
                )
    except OSError as exc:
        raise _IncompleteDeletionAnalysis("directory traversal is incomplete") from exc
    return cost


def _extend_cwds(
    cwds: set[Path],
    tokens: list[str],
    shell_type: str,
    cd_cmds: frozenset[str],
    execution_shell: str,
) -> None:
    """加入可证明的 cd 目标；候选上限绝不能静默丢弃真实目录。"""
    cmd0 = _basename_lower(tokens[0].strip('"').strip("'"))
    if cmd0 not in cd_cmds:
        return
    operands = [token for token in tokens[1:] if not _is_flag(token, shell_type=shell_type)]
    if len(operands) != 1:
        return
    raw = operands[0].strip().strip('"').strip("'")
    if not raw or _UNEXPANDED_VAR_RE.search(raw):
        raise _IncompleteDeletionAnalysis("working directory cannot be determined")
    for cwd in list(cwds):
        try:
            target = _absolute_path(raw, cwd, execution_shell)
        except (OSError, ValueError) as exc:
            raise _IncompleteDeletionAnalysis("working directory cannot be normalized") from exc
        if target in cwds or not target.is_dir():
            continue
        if len(cwds) >= _MAX_CWD_CANDIDATES:
            raise _IncompleteDeletionAnalysis("working-directory candidate limit exceeded")
        cwds.add(target)


def _consume_step(budget: list[int]) -> None:
    budget[0] -= 1
    if budget[0] < 0:
        raise _IncompleteDeletionAnalysis("deletion analysis work limit exceeded")


def analyze_deletion_targets(
    command: str,
    shell_type: str,
    workdir: str | Path | None,
) -> DeletionCountAnalysis:
    """Return a complete count, or an explicit incomplete result requiring ASK."""
    try:
        if not command or not isinstance(command, str):
            return DeletionCountAnalysis(0, (), True)
        try:
            base = Path(workdir).resolve() if workdir else Path.cwd().resolve()
        except (OSError, RuntimeError, ValueError) as exc:
            raise _IncompleteDeletionAnalysis("initial working directory is unavailable") from exc
        execution_shell = _executor_shell_type(command, shell_type)
        delete_cmds = _delete_cmds_for(shell_type)
        cd_cmds = _cd_cmds_for(shell_type)
        segments, split_complete = _segments(command, shell_type)
        if not split_complete:
            if _DELETE_HINT_RE.search(command):
                raise _IncompleteDeletionAnalysis("command segmentation is incomplete")
            return DeletionCountAnalysis(0, (), True)
        seen: set[str] = set()
        hit_paths: list[str] = []
        hit_force: dict[str, bool] = {}
        cwds: set[Path] = {base}
        budget = [_MAX_ANALYSIS_STEPS]
        for segment in segments:
            _consume_step(budget)
            try:
                tokens = _split_tokens(segment, execution_shell)
            except _IncompleteDeletionAnalysis:
                if _DELETE_HINT_RE.search(segment):
                    raise
                continue
            if not tokens:
                continue
            cmd0 = _basename_lower(tokens[0].strip('"').strip("'"))
            if cmd0 in cd_cmds:
                _extend_cwds(cwds, tokens, shell_type, cd_cmds, execution_shell)
                continue
            if cmd0 not in delete_cmds:
                continue
            if execution_shell == "auto":
                raise _IncompleteDeletionAnalysis("unknown shell dialect for deletion")
            force = execution_shell == "powershell" and _has_force_flag(tokens)
            operands: list[str] = []
            for token in tokens[1:]:
                operands.extend(split_shell_operands(token, shell_type=shell_type, cmd0=cmd0))
            for token in operands:
                for cwd in sorted(cwds, key=str):
                    _consume_step(budget)
                    for candidate in _expand_target(token, cwd, execution_shell, force):
                        _consume_step(budget)
                        key = os.path.normcase(os.path.normpath(str(candidate)))
                        if key in seen:
                            hit_force[key] = hit_force[key] and force
                            continue
                        seen.add(key)
                        hit_paths.append(str(candidate))
                        hit_force[key] = force

        count = 0
        entry_budget = [_MAX_DIRECTORY_ENTRIES]
        for key in hit_paths:
            normalized_key = os.path.normcase(os.path.normpath(key))
            count += _entry_cost(
                Path(key),
                execution_shell=execution_shell,
                force=hit_force[normalized_key],
                budget=entry_budget,
            )
        return DeletionCountAnalysis(count, tuple(hit_paths), True)
    except _IncompleteDeletionAnalysis as exc:
        return DeletionCountAnalysis(0, (), False, str(exc))
    except Exception as exc:  # noqa: BLE001 - unexpected partial analysis must also fail to ASK
        return DeletionCountAnalysis(0, (), False, f"deletion analysis failed: {type(exc).__name__}")


def count_deletion_targets(
    command: str,
    shell_type: str,
    workdir: str | Path | None,
) -> tuple[int, list[str]]:
    """Compatibility wrapper; permission decisions must use the status-aware API."""
    analysis = analyze_deletion_targets(command, shell_type, workdir)
    return analysis.count, list(analysis.hit_paths)


__all__ = ["DeletionCountAnalysis", "analyze_deletion_targets", "count_deletion_targets", "_entry_cost"]


def _iter_flags_for_tests() -> Iterable[Any]:
    """测试辅助：暴露内部常量供单测断言覆盖。"""
    return (_BASH_DELETE_CMDS, _CMD_DELETE_CMDS, _PS_DELETE_CMDS)
