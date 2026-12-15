# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Native L1 path extraction：registry 通道 + shell（分段 / redirect / 解释器）。

源自 enterprise ``permissions/files/extract.py``，依赖改为 agent-core
``openjiuwen.harness.security.shell_ast``。本期不迁 L3 ``command_intent``。
"""

from __future__ import annotations

import logging
import os
import re
import shlex
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote, urlparse
from urllib.request import url2pathname

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import raise_error

from openjiuwen.core.sys_operation.cwd import get_cwd
from openjiuwen.harness.security.permission_engine.delguard.del_count import (
    split_shell_operands,
)
from openjiuwen.harness.security.permission_engine.fileguard.file_tool_specs import (
    FileToolSpec,
    lookup_file_tool_specs,
)
from openjiuwen.harness.security.permission_engine.fileguard.outbound_paths import (
    is_public_file_url,
    normalize_file_path_list,
    resolve_outbound_path,
)
from openjiuwen.harness.security.permission_engine.toolguard.command_canonicalize import (
    canonicalize_shell_command_for_permission,
)
from openjiuwen.harness.security.permission_engine.toolguard.tool_policy import _PATH_TOOLS, _iter_path_strings

logger = logging.getLogger(__name__)

FileAction = Literal["read", "write", "exec", "delete"]


@dataclass(frozen=True)
class NativeAccessAnalysis:
    """Path accesses plus shell constructs that could not be analyzed completely."""

    accesses: tuple[tuple[Path, FileAction, str], ...]
    uncertain_segments: tuple[str, ...] = ()
    opaque_execution: bool = False
    dynamic_path_access: bool = False


@dataclass
class _ExtractionUncertainty:
    segments: list[str]
    opaque_execution: bool = False
    dynamic_path_access: bool = False


@dataclass(frozen=True)
class _SpecialAccesses:
    accesses: list[tuple[Path, FileAction]]
    recognized: bool
    complete: bool
    opaque_execution: bool
    dynamic_path_access: bool = False
    inline: tuple[str, str] | None = None


_MSYS_DRIVE_RE = re.compile(r"^/([A-Za-z])(?:/|$)")
_SHELL_WORD_RE = re.compile(r'''(?:"[^"]*"|'[^']*'|[^\s<>"']+)+|>>?|<''')
_POSIX_WORD_RE = re.compile(r'''(?:"(?:\\.|[^"\\])*"|'[^']*'|\\.|[^\s<>"'\\])+|>>?|<''')
_MAX_CWD_CANDIDATES = 128
_MAX_EXTRACTION_STEPS = 1024
_MAX_INLINE_DEPTH = 4

_PATH_AWARE_COMMANDS = frozenset({
    "cd", "rm", "cp", "mv", "mkdir", "touch", "chmod", "chown", "cat",
    "ls", "dir", "type", "del", "erase", "rd", "rmdir", "copy", "move", "md",
    "head", "tail", "more", "less", "vim", "nano", "gedit", "notepad",
    "get-content", "gc",
    "set-content", "add-content", "out-file", "tee", "tee-object", "sc",
    "remove-item", "ri", "new-item", "ni",
})

_INTERPRETER_BASENAMES = frozenset({
    "python", "python3", "pythonw", "py",
    "node", "nodejs", "bash", "sh", "dash", "zsh", "fish",
    "pwsh", "powershell",
})

_WRITE_PATH_TOOLS = frozenset({
    "write_file", "edit_file", "write_text_file", "write", "search_replace",
})

_NT_CMD_SWITCH_BODY = re.compile(r"^[A-Za-z]{1,2}(?::[^\s/\\]+)?$")
_NT_CMD_SWITCH_COMMANDS = frozenset({
    "cd", "dir", "del", "erase", "copy", "move", "rd", "rmdir", "md",
    "type", "ren", "rename", "xcopy", "attrib", "cmd", "notepad",
})

_READ_CMDS = frozenset({
    "cat", "ls", "dir", "type", "head", "tail", "more", "less",
    "get-content", "gc",
})
_WRITE_CMDS = frozenset({
    "mkdir", "touch", "chmod", "chown", "md",
    "set-content", "add-content", "out-file", "tee", "tee-object", "sc",
    "new-item", "ni",
})
# 删除不是写：不触发写前备份，审批卡标 delete。file_guard 仍按 write 轴判定。
_DELETE_CMDS = frozenset({
    "rm", "del", "erase", "rd", "rmdir", "remove-item", "ri",
})
_PS_PATH_FLAGS = frozenset({"-path", "-literalpath", "-filepath"})
_FD_ALIAS_RE = re.compile(r"^&\d+$")
_UNEXPANDED_VAR_RE = re.compile(r"(?i)\$(\w+|\{[^}]+\}|env:\w+)")
_TRANSFER_CMDS = frozenset({"cp", "copy", "mv", "move"})
_WIN_ABS_RE = re.compile(r"^[A-Za-z]:[\\/]")


def _is_windows_abs_text(text: str) -> bool:
    return bool(_WIN_ABS_RE.match(str(text).strip().strip('"').strip("'")))


def _resolve_extract_path(path: Path) -> Path:
    """Resolve local paths; keep Windows drive paths intact on POSIX."""
    if os.name != "nt" and _is_windows_abs_text(str(path)):
        return path
    return path.resolve()


def _nt_cmd_exe_switch_token(stripped: str, *, cmd0: str = "") -> bool:
    """True for cmd.exe switches such as ``/b``, ``/d``, ``/s/q``.

    Linux still sees Windows ``dir /b`` / ``cd /d`` (via ``cmd //c``). Treat
    those tokens as switches for cmd builtins even when ``os.name != "nt"``.
    POSIX tools like ``ls /b`` or ``cat /tmp`` keep the token as a path.
    """
    if not stripped.startswith("/") or stripped.startswith("//"):
        return False
    if "\\" in stripped:
        return False
    parts = [part for part in stripped.split("/") if part]
    if not parts or not all(_NT_CMD_SWITCH_BODY.match(part) for part in parts):
        return False
    if os.name == "nt":
        return True
    return cmd0 in _NT_CMD_SWITCH_COMMANDS


def _looks_like_path(token: str) -> bool:
    t = token.strip().strip('"').strip("'")
    if _nt_cmd_exe_switch_token(t):
        return False
    if t in (".", ".."):
        return True
    if t.startswith(("\\\\", "./", "../")):
        return True
    if re.match(r"^[A-Za-z]:[\\/]", t):
        return True
    return "\\" in t or "/" in t


def _looks_like_redirect_target(token: str) -> bool:
    t = token.strip().strip('"').strip("'")
    if not t or _FD_ALIAS_RE.match(t):
        return False
    if t.startswith("$") or _UNEXPANDED_VAR_RE.search(t):
        return False
    return True


def _collect_ps_path_tokens(tokens: list[str]) -> list[str]:
    """返回仍带引号的原始词，方便后续按引号外逗号拆 PowerShell 列表。"""
    out: list[str] = []
    first_positional = True
    idx = 1
    while idx < len(tokens):
        raw = tokens[idx].strip()
        bare = raw.strip('"').strip("'")
        flag = bare.lower().split(":")[0]
        if flag in _PS_PATH_FLAGS:
            if idx + 1 < len(tokens):
                out.append(tokens[idx + 1].strip())
                idx += 2
                continue
        if bare.startswith("-"):
            idx += 1
            continue
        if first_positional and raw:
            out.append(raw)
            first_positional = False
        idx += 1
    return out


def _is_shell_flag_token(tok: str, *, cmd0: str = "", shell_type: str = "auto") -> bool:
    s = tok.strip().strip('"').strip("'")
    if not s:
        return True
    if s.startswith("-"):
        return True
    if os.name == "nt" and shell_type in {"bash", "sh"} and _MSYS_DRIVE_RE.match(s):
        return False
    return _nt_cmd_exe_switch_token(s, cmd0=cmd0)


def _basename_lower(cmd: str) -> str:
    base = Path(cmd.replace("\\", "/")).name.lower()
    if base.endswith(".exe"):
        base = base[:-4]
    return base


def _shell_segments(text: str, shell_type: str) -> list[tuple[str, str]]:
    """Keep literal redirects and the connector after each quoted shell segment."""
    parts: list[tuple[str, str]] = []
    buf: list[str] = []
    quote = ""
    i = 0
    while i < len(text):
        ch = text[i]
        escape = "\\" if shell_type in {"bash", "sh"} else "`" if shell_type == "powershell" else "^"
        if ch == escape and quote != "'" and i + 1 < len(text):
            buf.extend(text[i:i + 2])
            i += 2
            continue
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = ""
            i += 1
            continue
        if ch in "\"'":
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch in ";\r\n|&" and not (
            ch == "&" and (text.startswith("&>", i) or (i > 0 and text[i - 1] in "><"))
        ):
            connector = next((op for op in ("&&", "||", "|&") if text.startswith(op, i)), ch)
            i += len(connector)
            part = "".join(buf).strip()
            if part:
                parts.append((part, connector))
            buf = []
            continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        parts.append((tail, ""))
    return parts


def _segment_tokens(
    segment: str,
    shell_type: str = "auto",
    dynamic_redirects: list[tuple[str, FileAction]] | None = None,
) -> tuple[list[str], list[tuple[str, FileAction]]]:
    """Separate redirects without mistaking quoted text or fd aliases for files."""
    pattern = _POSIX_WORD_RE if shell_type in {"bash", "sh"} else _SHELL_WORD_RE
    words = list(pattern.finditer(segment))
    tokens: list[str] = []
    redirects: list[tuple[str, FileAction]] = []
    idx = 0
    while idx < len(words):
        word = words[idx].group()
        if word in {">", ">>", "<"}:
            if idx and tokens and words[idx - 1].end() == words[idx].start():
                if tokens[-1].isdigit() or tokens[-1] == "&":
                    tokens.pop()
            if idx + 1 < len(words):
                target = words[idx + 1].group()
                action = "read" if word == "<" else "write"
                if _looks_like_redirect_target(target):
                    redirects.append((target, action))
                elif dynamic_redirects is not None and _dynamic_operand(target):
                    dynamic_redirects.append((target, action))
                idx += 1
        else:
            tokens.append(word)
        idx += 1
    return tokens, redirects


def _resolve_shell_operand(tok: str, cwd: Path, shell_type: str, *, bare: bool = False) -> Path | None:
    quoted = tok.startswith(('"', "'"))
    if shell_type in {"bash", "sh"} and not _is_windows_abs_text(tok):
        try:
            tok = shlex.split(tok, posix=True)[0]
        except (ValueError, IndexError):
            return None
    tok = tok.strip().strip('"').strip("'")
    if not tok or _UNEXPANDED_VAR_RE.search(tok):
        return None
    if shell_type == "cmd" and re.search(r"%[^%\r\n]+%", tok):
        return None
    if not quoted and shell_type in {"bash", "sh"}:
        if tok == "~" or tok.startswith("~/"):
            tok = str(Path(os.environ.get("HOME") or Path.home()) / tok[2:])
    msys = _MSYS_DRIVE_RE.match(tok) if os.name == "nt" and shell_type in {"bash", "sh"} else None
    if not bare and not msys and not _looks_like_path(tok):
        return None
    if msys:
        tok = f"{msys.group(1).upper()}:/{tok[msys.end():]}"
    path = Path(tok)
    if not path.is_absolute() and not (os.name != "nt" and _is_windows_abs_text(tok)):
        path = cwd / path
    try:
        return _resolve_extract_path(path)
    except (OSError, RuntimeError):
        return None


def _interpreter_options(cmd: str) -> tuple[set[str], set[str], set[str], set[str], str] | None:
    """Return value, preload, inline and flag options for literal script calls."""
    if re.fullmatch(r"python(?:w|\d+(?:\.\d+)*)?", cmd) or cmd == "py":
        return (
            {"-W", "-X", "--check-hash-based-pycs"}, set(), {"-c", "-m"}, {"--version", "--help"},
            r"-[bBdEhiIOPqRsSuvVx?]+|-\d+(?:\.\d+)*|-V:.+",
        )
    if cmd in {"node", "nodejs"}:
        return (
            {"--title", "--stack-trace-limit", "--max-old-space-size", "--conditions", "-C"},
            {"-r", "--require", "--loader", "--experimental-loader", "--import"},
            {"-e", "--eval", "-p", "--print"},
            {"--trace-warnings", "--no-warnings", "--enable-source-maps", "--inspect", "--inspect-brk"}, r"-[iv]+",
        )
    if cmd in {"pwsh", "powershell"}:
        return (
            {"-executionpolicy", "-inputformat", "-outputformat", "-windowstyle"}, set(),
            {"-command", "-c", "-encodedcommand", "-enc"},
            {"-noprofile", "-noninteractive", "-nologo", "-noexit", "-file", "-f"}, r"(?!)",
        )
    if cmd in _INTERPRETER_BASENAMES:
        return (
            {"-o", "-O", "+o", "+O"}, set(), {"-c"}, {"--noprofile", "--norc", "--posix", "--login"},
            r"[-+][abefhkmnptuvxBCEHPT]+",
        )
    return None


def _execution_tokens(tokens: list[str]) -> list[str]:
    """Skip literal environment assignments and small execution wrappers."""
    index = 0
    if index < len(tokens) and tokens[index] == "&":
        index += 1
    while index < len(tokens) and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tokens[index]):
        index += 1
    wrapper = _basename_lower(tokens[index]) if index < len(tokens) else ""
    if wrapper in {"env", "command"}:
        index += 1
        while index < len(tokens):
            token = tokens[index]
            if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", token):
                index += 1
            elif wrapper == "env" and token in {"-i", "--ignore-environment", "-u", "--unset"}:
                # ``env -u NAME`` has one value; the other forms do not.
                index += 2 if token in {"-u", "--unset"} else 1
            else:
                break
    return tokens[index:]


def _interpreter_analysis(tokens: list[str]) -> tuple[list[str], bool, bool, bool]:
    """Return operands, interpreter recognition, completeness and inline-code presence."""
    tokens = _execution_tokens(tokens)
    if not tokens:
        return [], False, True, False
    cmd = _basename_lower(tokens[0].strip('"').strip("'"))
    options = _interpreter_options(cmd)
    if options is None:
        return [], False, True, False
    values, loads, inline, flags, short = options
    out: list[str] = []
    complete = True
    inline_code = False
    idx = 1
    while idx < len(tokens):
        tok = tokens[idx]
        if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in "\"'":
            tok = tok[1:-1]
        if tok in {"--", "-"}:
            if tok == "--" and idx + 1 < len(tokens):
                out.append(tokens[idx + 1])
            break
        option, equals, value = tok.partition("=")
        if cmd in {"powershell", "pwsh"}:
            option = option.lower()
        inline_shell = (
            cmd in {"bash", "sh", "dash", "zsh", "fish"}
            and re.fullmatch(r"-[a-zA-Z]*c[a-zA-Z]*", tok)
        )
        inline_python = cmd.startswith("py") and re.fullmatch(r"-[bBdEhiIOPqRsSuvVx]*[cm].*", tok)
        if option in inline or inline_shell or inline_python:
            complete = False
            inline_code = option != "-m" and cmd in {"bash", "sh", "dash", "zsh", "fish", "pwsh", "powershell"}
            break  # Code strings / modules are not literal script paths.
        if option in values | loads:
            if not equals:
                idx += 1
                value = tokens[idx] if idx < len(tokens) else ""
            if option in loads and value:
                out.append(value)
        elif cmd in {"python", "python3", "pythonw", "py"} and tok[:2] in {"-W", "-X"}:
            pass  # Attached option value, e.g. -Wignore or -Xutf8.
        elif cmd in {"node", "nodejs"} and tok.startswith("-r") and len(tok) > 2:
            out.append(tok[2:])
        elif option in flags or re.fullmatch(short, tok):
            pass
        elif tok.startswith("-") or ("-o" in values and tok.startswith("+")):
            complete = False
        else:
            out.append(tokens[idx])
            if complete:
                break
        idx += 1
    return out, True, complete, inline_code


def _path_aware_one_segment(
    segment: str, cwd: Path, *, include_cd_reads: bool = True, shell_type: str = "auto",
) -> tuple[list[tuple[Path, FileAction]], Path | None, bool, bool]:
    tokens, _ = _segment_tokens(segment, shell_type)
    if not tokens:
        return [], None, True, False
    cmd0 = _basename_lower(tokens[0].strip('"').strip("'"))
    if cmd0 not in _PATH_AWARE_COMMANDS:
        return [], None, False, False
    base = _resolve_extract_path(cwd)
    # Only handle a leading literal mode. Recursive chmod can also affect
    # protected descendants and must keep the normal uncertainty checks.
    if cmd0 == "chmod" and shell_type in {"bash", "sh", "auto"}:
        targets = tokens[2:]
        if targets and re.fullmatch(r"[ugoa]*\+[rwxXst]+", tokens[1]):
            writes = []
            for target in targets:
                if _dynamic_operand(target) or re.search(r"^-|[$`*?\[\]]|\{[^}]*?(?:,|\.\.)", target):
                    break
                path = _resolve_shell_operand(target, base, shell_type, bare=True)
                if path is None:
                    break
                writes.append((path, "write"))
            else:
                return writes, None, True, False

    path_tokens: list[tuple[Path, int]] = []
    dynamic_tokens: list[tuple[int, str]] = []

    def _append_path_token(tok: str, idx: int, *, require_path_shape: bool) -> None:
        nonlocal dynamic_tokens
        path = _resolve_shell_operand(tok, base, shell_type, bare=not require_path_shape)
        if path is not None:
            path_tokens.append((path, idx))
        elif _dynamic_operand(tok):
            dynamic_tokens.append((idx, tok))

    for idx, tok in enumerate(tokens[1:]):
        if cmd0 in {"dir", "ls"} and any(ch in tok for ch in "*?") and not any(ch in tok for ch in "/\\"):
            continue  # A bare listing glob reads cwd, not a fictitious literal file.
        bare_read_operand = shell_type in {"cmd", "powershell"} and cmd0 in _READ_CMDS
        # tee / Tee-Object 的目标经常是裸文件名，不要求带斜杠。
        loose_operand = bare_read_operand or cmd0 in {"cd", "tee", "tee-object"}
        pieces = [tok] if shell_type == "cmd" and cmd0 not in _NT_CMD_SWITCH_COMMANDS else split_shell_operands(
            tok, shell_type=shell_type, cmd0=cmd0,
        )
        for piece in pieces:
            if _is_shell_flag_token(piece, cmd0=cmd0, shell_type=shell_type):
                continue
            _append_path_token(piece, idx, require_path_shape=not loose_operand)

    if cmd0 in (
        "get-content", "gc", "set-content", "add-content", "out-file",
        "tee-object", "sc", "remove-item", "ri", "new-item", "ni",
    ):
        for extra in _collect_ps_path_tokens(tokens):
            for piece in split_shell_operands(extra, shell_type=shell_type, cmd0=cmd0):
                if _is_shell_flag_token(piece, cmd0=cmd0, shell_type=shell_type):
                    continue
                _append_path_token(piece, len(path_tokens), require_path_shape=False)

    results: list[tuple[Path, FileAction]] = []
    new_cwd: Path | None = None

    if cmd0 in _TRANSFER_CMDS and len(path_tokens) >= 2:
        for p, _ in path_tokens[:-1]:
            results.append((p, "read"))
            if cmd0 in {"mv", "move"}:
                # Moving removes each source; policy checks delete on the write axis.
                results.append((p, "delete"))
        results.append((path_tokens[-1][0], "write"))
    elif cmd0 in _DELETE_CMDS:
        for p, _ in path_tokens:
            results.append((p, "delete"))
    elif cmd0 in _WRITE_CMDS:
        for p, _ in path_tokens:
            results.append((p, "write"))
    elif cmd0 in _READ_CMDS:
        if not path_tokens and cmd0 in ("dir", "ls"):
            try:
                results.append((_resolve_extract_path(base), "read"))
            except (OSError, RuntimeError):
                pass
        else:
            for p, _ in path_tokens:
                results.append((p, "read"))
    elif cmd0 == "cd":
        if path_tokens:
            if include_cd_reads:
                for p, _ in path_tokens:
                    results.append((p, "read"))
            operands = [tok for tok in tokens[1:] if not _is_shell_flag_token(tok, cmd0="cd", shell_type=shell_type)]
            if len(operands) == len(path_tokens) == 1:
                new_cwd = path_tokens[0][0]
        else:
            try:
                home = Path.home().resolve()
                # No operand means home; an unresolved operand is not home.
                if len(tokens) == 1:
                    if include_cd_reads:
                        results.append((home, "read"))
                    new_cwd = home
            except (OSError, RuntimeError):
                pass
    else:
        for p, _ in path_tokens:
            results.append((p, "write"))
    dynamic_access = False
    if cmd0 in _TRANSFER_CMDS:
        if dynamic_tokens and (cmd0 in {"mv", "move"} or not path_tokens):
            dynamic_access = True
        elif path_tokens:
            destination_index = max(index for _path, index in path_tokens)
            dynamic_access = any(index > destination_index for index, _token in dynamic_tokens)
    else:
        dynamic_access = bool(dynamic_tokens) and cmd0 not in _READ_CMDS | {"cd"}
    return results, new_cwd, True, dynamic_access


def _named_command_operands(
    tokens: list[str], *, value_flags: set[str], flag_flags: set[str] = frozenset(),
) -> tuple[dict[str, list[str]], list[str], bool]:
    """Read a small PowerShell-style option grammar without guessing unknown arity."""
    tokens = _execution_tokens(tokens)
    options: dict[str, list[str]] = {}
    positional: list[str] = []
    complete = True
    idx = 1
    while idx < len(tokens):
        raw = tokens[idx]
        bare = raw.strip('"').strip("'")
        name, separator, attached = bare.partition(":")
        key = name.lower()
        if key in value_flags:
            if separator and attached:
                value = attached
            elif idx + 1 < len(tokens):
                idx += 1
                value = tokens[idx]
            else:
                complete = False
                break
            options.setdefault(key, []).append(value)
        elif key in flag_flags:
            pass
        elif bare.startswith("-"):
            complete = False
        elif raw:
            positional.append(raw)
        idx += 1
    return options, positional, complete


def _has_unquoted_expression(raw: str) -> bool:
    quote = ""
    for char in raw:
        if quote:
            if char == quote:
                quote = ""
        elif char in "\"'":
            quote = char
        elif char in "()+":
            return True
    return False


def _dynamic_operand(raw: str) -> bool:
    return bool(
        _UNEXPANDED_VAR_RE.search(raw)
        or re.search(r"%[^%\r\n]+%", raw)
        or _has_unquoted_expression(raw)
    )


def _split_ps_values(raw: str, _cmd: str) -> list[str]:
    raw = raw.strip()
    if raw.startswith("@(") and raw.endswith(")"):
        raw = raw[2:-1].strip()
    """Split comma arrays without letting shlex erase the separators first."""
    parts: list[str] = []
    buf: list[str] = []
    quote = ""
    index = 0
    while index < len(raw):
        char = raw[index]
        if quote:
            buf.append(char)
            if char == "`" and quote == '"' and index + 1 < len(raw):
                index += 1
                buf.append(raw[index])
            elif char == quote:
                if index + 1 < len(raw) and raw[index + 1] == quote:
                    index += 1
                    buf.append(raw[index])
                else:
                    quote = ""
        elif char in "\"'":
            quote = char
            buf.append(char)
        elif char == ",":
            part = "".join(buf).strip()
            if part:
                parts.append(part)
            buf = []
        else:
            buf.append(char)
        index += 1
    part = "".join(buf).strip()
    if part:
        parts.append(part)
    return parts


def _argument_list_tokens(raw_values: list[str]) -> list[str]:
    tokens: list[str] = []
    for raw in raw_values:
        for piece in _split_ps_values(raw, "start-process"):
            cleaned = piece.strip().rstrip(",")
            if cleaned:
                tokens.append(cleaned)
    return tokens


def _powershell_special_accesses(
    segment: str, tokens: list[str], cwd: Path, shell_type: str,
) -> _SpecialAccesses:
    """Cover literal PowerShell file effects and retain every uncertainty."""
    words = _execution_tokens(tokens)
    cmd = _basename_lower(words[0].strip('"').strip("'")) if words else ""
    results: list[tuple[Path, FileAction]] = []
    dynamic_access = False

    def resolve(raw: str, action: FileAction, *, expand_home: bool = False) -> bool:
        nonlocal dynamic_access
        if _dynamic_operand(raw):
            if action != "read":
                dynamic_access = True
            return False
        candidate = raw
        if expand_home:
            stripped = raw.strip().strip('"').strip("'")
            if stripped == "~" or stripped.startswith(("~/", "~\\")):
                candidate = str(Path.home() / stripped[2:])
        path = _resolve_shell_operand(candidate, cwd, shell_type, bare=True)
        if path is None:
            return False
        results.append((path, action))
        return True

    if cmd in {"invoke-webrequest", "iwr"}:
        options, _positional, complete = _named_command_operands(
            tokens, value_flags={"-outfile", "-infile", "-uri", "-body", "-credential", "-headers"},
        )
        for raw in options.get("-outfile", []):
            complete = resolve(raw, "write", expand_home=True) and complete
        for raw in options.get("-infile", []):
            complete = resolve(raw, "read", expand_home=True) and complete
        return _SpecialAccesses(results, True, complete, False, dynamic_access)

    if cmd in {"copy-item", "cpi", "move-item", "mi", "expand-archive"}:
        destination_flag = "-destinationpath" if cmd == "expand-archive" else "-destination"
        options, positional, complete = _named_command_operands(
            tokens,
            value_flags={
                "-path", "-literalpath", destination_flag, "-filter", "-include", "-exclude",
                "-credential", "-erroraction",
            },
            flag_flags={"-force", "-recurse", "-confirm", "-whatif", "-passthru"},
        )
        destinations = [
            piece for raw in options.get(destination_flag, []) for piece in _split_ps_values(raw, cmd)
        ]
        positional_values = [piece for raw in positional for piece in _split_ps_values(raw, cmd)]
        if not destinations and positional_values:
            destinations = [positional_values.pop()]
        sources = list(positional_values)
        for key in ("-path", "-literalpath"):
            for raw in options.get(key, []):
                sources.extend(_split_ps_values(raw, cmd))
        if len(destinations) != 1 or not sources:
            complete = False
        source_action: FileAction = "delete" if cmd in {"move-item", "mi"} else "read"
        for raw in sources:
            complete = resolve(raw, source_action, expand_home=True) and complete
        for raw in destinations:
            complete = resolve(raw, "write", expand_home=True) and complete
        return _SpecialAccesses(results, True, complete, False, dynamic_access)

    if cmd in {"start-process", "saps"}:
        options, positional, complete = _named_command_operands(
            tokens,
            value_flags={
                "-filepath", "-argumentlist", "-workingdirectory", "-verb", "-credential",
                "-windowstyle", "-redirectstandardinput", "-redirectstandardoutput", "-redirectstandarderror",
            },
            flag_flags={
                "-passthru", "-wait", "-nonewwindow", "-usenewenvironment", "-confirm", "-whatif",
            },
        )
        for key in ("-redirectstandardoutput", "-redirectstandarderror"):
            for raw in options.get(key, []):
                complete = resolve(raw, "write", expand_home=True) and complete
        for raw in options.get("-redirectstandardinput", []):
            complete = resolve(raw, "read", expand_home=True) and complete
        programs = options.get("-filepath", []) or positional[:1]
        argument_tokens = options.get("-argumentlist", [])
        if options.get("-filepath"):
            argument_tokens = [*argument_tokens, *positional]
        elif positional:
            argument_tokens = [*argument_tokens, *positional[1:]]
        if len(programs) != 1 or any("@(" in raw or "$(" in raw for raw in argument_tokens):
            return _SpecialAccesses(results, True, False, True, dynamic_access)
        program = programs[0]
        program_name = _basename_lower(program.strip('"').strip("'"))
        program_has_path = bool(_looks_like_path(program) or re.search(
            r"(?i)\.(?:exe|com|bat|cmd|ps1|py|js|sh)['\"]?$", program,
        ))
        program_resolved = True
        if program_has_path:
            program_resolved = resolve(program, "exec", expand_home=True)
            complete = program_resolved and complete
        nested_tokens = [program, *_argument_list_tokens(argument_tokens)]
        if program_name == "cmd":
            for index, raw in enumerate(nested_tokens[1:], 1):
                value = raw.strip().strip('"').strip("'")
                lower = value.lower()
                if lower.startswith(("/c ", "//c ")):
                    inner = value[3:].strip() if lower.startswith("//c ") else value[2:].strip()
                    return _SpecialAccesses(results, True, complete, False, dynamic_access, (inner, "cmd"))
                if lower in {"/c", "//c"} and index + 1 < len(nested_tokens):
                    inner = " ".join(nested_tokens[index + 1:]).strip()
                    if inner.startswith(('"', "'")) and inner[-1:] == inner[:1]:
                        inner = inner[1:-1]
                    return _SpecialAccesses(results, True, complete, False, dynamic_access, (inner, "cmd"))
            return _SpecialAccesses(results, True, False, True, dynamic_access)
        if program_name in {"powershell", "pwsh"}:
            nested_command = " ".join(nested_tokens)
            peeled = canonicalize_shell_command_for_permission(nested_command)
            if peeled != nested_command:
                return _SpecialAccesses(results, True, complete, False, dynamic_access, (peeled, "powershell"))
        if program_name in _INTERPRETER_BASENAMES or re.fullmatch(r"python(?:w|\d+(?:\.\d+)*)?", program_name):
            operands, _recognized, nested_complete, inline_code = _interpreter_analysis(nested_tokens)
            for raw in operands:
                complete = resolve(raw, "exec") and complete
            complete = nested_complete and complete
            return _SpecialAccesses(results, True, complete, inline_code or not program_resolved, dynamic_access)
        if not program_resolved:
            complete = False
        return _SpecialAccesses(results, True, complete, program_has_path and not program_resolved, dynamic_access)

    if cmd in {"invoke-expression", "iex"}:
        inner_words = words[1:]
        if inner_words and inner_words[0].strip('"').strip("'").lower() in {"-command", "-c"}:
            inner_words = inner_words[1:]
        inner = " ".join(inner_words).strip()
        if inner.startswith(('"', "'")) and inner[-1:] == inner[:1]:
            inner = inner[1:-1]
        if not inner or "$" in inner or "`" in inner:
            return _SpecialAccesses(results, True, False, True, dynamic_access)
        return _SpecialAccesses(results, True, True, False, dynamic_access, (inner, "powershell"))

    if cmd in {"start-job", "invoke-command"}:
        return _SpecialAccesses(results, True, False, True, dynamic_access)

    dotnet = re.match(
        r"(?i)^\s*&?\s*\[(?:system\.)?io\.(?P<kind>file|directory)\]::"
        r"(?P<method>[a-z]\w*)\s*\(\s*"
        r"(?:\"(?P<double>[^\"]*)\"|'(?P<single>[^']*)'|(?P<bare>[^,)\s]+))",
        segment,
    )
    if dotnet:
        method = dotnet.group("method").lower()
        actions = {
            "writealltext": "write", "writealllines": "write", "writeallbytes": "write",
            "appendalltext": "write", "appendalllines": "write", "create": "write", "openwrite": "write",
            "readalltext": "read", "readalllines": "read", "readallbytes": "read", "openread": "read",
            "delete": "delete",
        }
        action = actions.get(method) if dotnet.group("kind").lower() == "file" else None
        raw = next((dotnet.group(name) for name in ("double", "single", "bare") if dotnet.group(name) is not None), "")
        if action is None:
            return _SpecialAccesses(results, True, False, True, dynamic_access)
        complete = resolve(raw, action)
        opaque = action != "read" and not complete and not dynamic_access
        return _SpecialAccesses(results, True, complete, opaque, dynamic_access)

    return _SpecialAccesses(results, False, True, False, dynamic_access)


def _shell_segment_accesses(
    segment: str, cwd: Path, *, include_cd_reads: bool, shell_type: str, shell_extras: bool,
    depth: int, budget: list[int], uncertainty: _ExtractionUncertainty | None,
) -> tuple[list[tuple[Path, FileAction]], Path | None, bool]:
    """Use one entry cwd and retain whether this segment was fully understood."""
    part, new_cwd, path_recognized, dynamic_path_access = _path_aware_one_segment(
        segment, cwd, include_cd_reads=include_cd_reads, shell_type=shell_type,
    )
    dynamic_redirects: list[tuple[str, FileAction]] = []
    tokens, redirects = _segment_tokens(segment, shell_type, dynamic_redirects)
    operands, interpreter_recognized, complete, inline_code = _interpreter_analysis(tokens)
    special = _powershell_special_accesses(segment, tokens, cwd, shell_type)
    if shell_extras:
        part.extend(special.accesses)
        for tok, action in [(tok, "exec") for tok in operands] + redirects:
            path = _resolve_shell_operand(tok, cwd, shell_type, bare=True)
            if path is not None:
                part.append((path, action))
            elif action != "read" and _dynamic_operand(tok):
                dynamic_path_access = True
        if any(action != "read" for _target, action in dynamic_redirects):
            dynamic_path_access = True
    complete = complete and special.complete
    inline_code = inline_code or special.opaque_execution
    inline, child_shell = special.inline if special.inline is not None else (None, "powershell")
    if inline is None:
        inline, child_shell = _literal_shell_inline(tokens), "sh"
    if inline is None and tokens:
        launcher = _basename_lower(tokens[0].strip('"').strip("'"))
        if launcher in {"cmd", "powershell", "pwsh"}:
            peeled = canonicalize_shell_command_for_permission(segment)
            if peeled != segment:
                inline = peeled
                child_shell = "cmd" if launcher == "cmd" else "powershell"
    if inline is not None:
        if depth >= _MAX_INLINE_DEPTH:
            _raise_analysis_limit("inline shell depth limit")
        part.extend(_extract_segment_accesses(
            inline, cwd, include_cd_reads=include_cd_reads,
            shell_type=child_shell, shell_extras=shell_extras,
            depth=depth + 1, budget=budget, uncertainty=uncertainty,
        ))
        # A literal child command was analyzed instead of the opaque parent.
        complete = True
        inline_code = False
        # Each interpreter owns its cwd; only its resource effects reach the parent.
        new_cwd = None
    if inline_code and uncertainty is not None:
        uncertainty.opaque_execution = True
    if uncertainty is not None and (dynamic_path_access or special.dynamic_path_access):
        uncertainty.dynamic_path_access = True
    recognized = path_recognized or interpreter_recognized or special.recognized
    return part, new_cwd, recognized and complete


def _literal_shell_inline(tokens: list[str]) -> str | None:
    """Read only literal Bash/Sh -c bodies; the child cwd never escapes."""
    if not tokens or _basename_lower(tokens[0].strip('"').strip("'")) not in {"bash", "sh", "dash", "zsh"}:
        return None
    for index, token in enumerate(tokens[1:], 1):
        if re.fullmatch(r"-[a-zA-Z]*c[a-zA-Z]*", token) and index + 1 < len(tokens):
            raw = tokens[index + 1]
            # A single-quoted body is literal in the parent shell; variables
            # inside it are handled per operand by the recursive extractor.
            single_quoted = raw.startswith("'") and raw.endswith("'")
            if not single_quoted and (_UNEXPANDED_VAR_RE.search(raw) or "`" in raw):
                return None
            try:
                return shlex.split(raw, posix=True)[0]
            except (ValueError, IndexError):
                return None
        if not token.startswith("-"):
            break
    return None


def _raise_analysis_limit(reason: str) -> None:
    raise_error(
        StatusCode.TOOL_EXECUTION_ERROR, card=None, reason=reason,
        details={"rule_id": "file_guard:analysis_limit"},
    )


def _shell_profiles(command: str, shell_type: str) -> tuple[str, ...]:
    """Use the executor's Windows auto predicates, without launching a shell."""
    if shell_type == "auto":
        if os.name != "nt":
            return ("sh",)
        from openjiuwen.core.sys_operation.local.shell_operation import (
            _available_bash, _looks_like_posix, _looks_like_powershell, _unwrap_powershell_command,
        )
        if _unwrap_powershell_command(command) is not None or _looks_like_powershell(command):
            return ("powershell",)
        if _looks_like_posix(command) and _available_bash(allow_wsl=False):
            return ("bash",)
        return ("cmd",)
    return (shell_type,)


def _extract_segment_accesses(
    command: str, workdir: str | Path, *, include_cd_reads: bool, shell_type: str, shell_extras: bool,
    depth: int = 0, budget: list[int] | None = None, uncertainty: _ExtractionUncertainty | None = None,
) -> list[tuple[Path, FileAction]]:
    """Walk literal segments, conservatively retaining conditional cwd states."""
    results: list[tuple[Path, FileAction]] = []
    if budget is None:
        budget = [_MAX_EXTRACTION_STEPS]
    for profile in _shell_profiles(command, shell_type):
        segments = _shell_segments(command, profile)
        uncertain_cwd = any(op not in {"", "&&"} for _, op in segments)
        cwds = {_resolve_extract_path(Path(workdir))}
        for segment, _ in segments:
            next_cwds: set[Path] = set()
            for cwd in sorted(cwds, key=str):
                budget[0] -= 1
                if budget[0] < 0:
                    _raise_analysis_limit("shell path analysis work limit")
                part, new_cwd, complete = _shell_segment_accesses(
                    segment, cwd, include_cd_reads=include_cd_reads, shell_type=profile, shell_extras=shell_extras,
                    depth=depth, budget=budget, uncertainty=uncertainty,
                )
                results.extend(part)
                if uncertainty is not None and not complete and segment not in uncertainty.segments:
                    uncertainty.segments.append(segment)
                if new_cwd is not None:
                    next_cwds.add(new_cwd)
                else:
                    next_cwds.add(cwd)
            # && reaches the following command only after a successful cd.
            # Other control flow can retain an earlier directory (cd failure,
            # pipeline child, or an unexecuted branch); keep those candidates.
            cwds = cwds | next_cwds if uncertain_cwd else next_cwds
            if len(cwds) > _MAX_CWD_CANDIDATES:
                _raise_analysis_limit("shell path extraction exceeded the cwd candidate limit")
    return list(dict.fromkeys(results))


def extract_path_aware_command_accesses(
    command: str,
    workdir: str | Path,
    *,
    include_cd_reads: bool = True,
    shell_type: str = "auto",
) -> list[tuple[Path, FileAction]]:
    if not command or not isinstance(command, str):
        return []
    shell_type = _shell_profiles(command, shell_type)[0]
    return _extract_segment_accesses(
        command, workdir, include_cd_reads=include_cd_reads, shell_type=shell_type, shell_extras=False,
    )


def extract_shell_path_accesses(
    command: str,
    workdir: str | Path,
    *,
    include_cd_reads: bool = True,
    shell_type: str = "auto",
    uncertainty: _ExtractionUncertainty | None = None,
) -> list[tuple[Path, FileAction]]:
    if not command or not isinstance(command, str):
        return []
    shell_type = _shell_profiles(command, shell_type)[0]
    if shell_type == "cmd":
        # Match cmd /s /c: remove the first and last double quotes when the
        # command starts with a quote. A quoted executable followed by another
        # argument is not that wrapper and must retain its token boundaries.
        command = command.strip()
        last_quote = command.rfind('"')
        first_quote = command.find('"', 1)
        first_word = command[1:first_quote] if first_quote > 0 else ""
        quoted_program = first_quote < last_quote and _looks_like_path(first_word)
        if command.startswith('"') and last_quote > 0 and not quoted_program:
            command = command[1:last_quote] + command[last_quote + 1:]
    return _extract_segment_accesses(
        command, workdir, include_cd_reads=include_cd_reads, shell_type=shell_type, shell_extras=True,
        uncertainty=uncertainty,
    )


def _resolve_path_str(raw: str, workspace: Path) -> Path | None:
    raw = raw.strip().strip('"').strip("'")
    if not raw:
        return None
    try:
        p = Path(os.path.expandvars(os.path.expanduser(raw)))
        if not p.is_absolute():
            p = (workspace / p).resolve()
        else:
            p = p.resolve()
        return p
    except (OSError, RuntimeError):
        return None


def _specs_for_tool(tool_name: str) -> list[FileToolSpec] | None:
    return lookup_file_tool_specs(tool_name)


def _lookup_spec_arg(tool_args: Mapping[str, Any], arg_name: str) -> Any:
    """按 spec 取参数值，支持 ``outer.inner`` 点分嵌套（如 inputs.video_path）。"""
    value = tool_args.get(arg_name)
    if value is None and "." in arg_name:
        head, _, rest = arg_name.partition(".")
        nested = tool_args.get(head)
        if isinstance(nested, Mapping):
            value = nested.get(rest)
    return value


_REMOTE_URL_SCHEME_RE = re.compile(
    r"^(?:https?|wss?|ftps?|sftp)://", re.IGNORECASE
)


def _is_remote_url_value(raw: str) -> bool:
    """spec 参数值是远程 URL（http(s)/ws(s)/ftp(s)/sftp），不构成本地文件访问。

    媒体类工具的路径参数常与 URL 复用同一字段（如 ``image_path_or_url``），
    远程 URL 跳过可避免对 ``cwd/https:/...`` 伪路径误触发审批。只认远程
    scheme 白名单，不做任意 scheme 放行：

    - ``file://`` 本身就是本地文件访问（如 ``model.py`` 声明支持
      ``file://`` 前缀的本地文件路径），须剥前缀后照常进入 FileGuard
      抽取，见 :func:`_file_url_to_local_path`；
    - 单字母 scheme（``C://`` 这类 Windows 盘符写法）是合法的 Windows
      绝对路径，不得判为 URL 跳过。
    """
    return _REMOTE_URL_SCHEME_RE.match(raw.strip()) is not None


def _file_url_to_local_path(raw: str) -> str | None:
    """把 ``file://`` URL 还原为本地路径字符串；非 ``file://`` 返回 None。

    ``file:///tmp/a.png`` → ``/tmp/a.png``；Windows 下
    ``file:///C:/Users/x`` → ``C:\\Users\\x``；带 host 的
    ``file://host/share`` 还原为 UNC ``//host/share``。
    """
    text = raw.strip()
    if not text.lower().startswith("file://"):
        return None
    try:
        parsed = urlparse(text)
        local = url2pathname(unquote(parsed.path))
    except (ValueError, OSError):
        # 解析失败时退化为简单剥前缀，仍按本地路径进入抽取（fail-closed）
        return text[len("file://"):]
    if parsed.netloc and parsed.netloc.lower() != "localhost":
        local = f"//{parsed.netloc}{local}"
    return local


def shell_type_for_file_access(tool_name: str, tool_args: Mapping[str, Any]) -> str:
    if tool_name in {"powershell", "core.powershell"}:
        return "powershell"
    return str(tool_args.get("shell_type") or "auto").strip().lower()


def extract_accesses_native(
    tool_name: str,
    tool_args: Mapping[str, Any],
    workspace: Path,
    permission_config: Mapping[str, Any] | None = None,
    *,
    uncertainty: _ExtractionUncertainty | None = None,
) -> list[tuple[Path, FileAction, str]]:
    """Native 抽取：``(path, action, source)``；source 为 ``tool_arg`` / ``shlex``。"""
    if ((permission_config or {}).get("composition") or {}).get("schema_version") == 2:
        # Authorization root and execution CWD are separate in v2. Changing
        # CWD must not make a relative operand appear inside the locked root.
        workspace = Path(get_cwd()).expanduser().resolve()
    out: list[tuple[Path, FileAction, str]] = []

    if tool_name == "send_file_to_user":
        return [(resolve_outbound_path(p), "read", "tool_arg")
                for p in normalize_file_path_list(tool_args.get("abs_file_path_list"))]
    if tool_name in {"save_media_to_gallery", "save_file_to_file_manager"}:
        raw = tool_args.get("url")
        if isinstance(raw, str) and raw.strip() and not is_public_file_url(raw):
            return [(resolve_outbound_path(raw), "read", "tool_arg")]
        return []

    from openjiuwen.harness.security.permission_engine.toolguard.tool_categories import (
        is_shell_tool,
        shell_tools_from_config,
    )

    if is_shell_tool(tool_name, shell_tools_from_config(permission_config)):
        workdir = tool_args.get("workdir", "")
        try:
            workdir_resolved = (workspace / str(workdir)).resolve() if workdir else workspace
        except (OSError, RuntimeError):
            workdir_resolved = workspace
        # workdir 若已是绝对路径
        raw_wd = tool_args.get("workdir")
        if isinstance(raw_wd, str) and raw_wd.strip():
            try:
                wd_p = Path(raw_wd)
                if wd_p.is_absolute():
                    workdir_resolved = wd_p.resolve()
            except (OSError, RuntimeError):
                pass
        cmd = str(tool_args.get("command", "") or tool_args.get("cmd", ""))
        for p, act in extract_shell_path_accesses(
            cmd, workdir_resolved, shell_type=shell_type_for_file_access(tool_name, tool_args),
            uncertainty=uncertainty,
        ):
            out.append((p, act, "shlex"))
        return out

    specs = _specs_for_tool(tool_name)
    if specs:
        for spec in specs:
            raw = _lookup_spec_arg(tool_args, spec.arg_name)
            if tool_name == "glob" and spec.arg_name == "path":
                # Match GlobTool: omitted/empty path searches the agent CWD;
                # relative paths also resolve against CWD, not the workspace.
                raw = raw or "."
                if isinstance(raw, str):
                    try:
                        root = Path(get_cwd()).expanduser().resolve()
                        out.append(((root / Path(raw).expanduser()).resolve(), spec.action, "tool_arg"))
                    except (OSError, RuntimeError):
                        pass
                continue
            if not isinstance(raw, str) or not raw.strip():
                continue
            file_local = _file_url_to_local_path(raw)
            if file_local is not None:
                raw = file_local
            elif _is_remote_url_value(raw):
                continue
            rp = _resolve_path_str(raw, workspace)
            if rp is None:
                continue
            out.append((rp, spec.action, "tool_arg"))
        return out

    if tool_name in _PATH_TOOLS:
        action: FileAction = "write" if tool_name in _WRITE_PATH_TOOLS else "read"
        for s in _iter_path_strings(tool_name, tool_args):
            rp = _resolve_path_str(s, workspace)
            if rp is None:
                continue
            out.append((rp, action, "tool_arg"))
    return out


def extract_accesses_native_analysis(
    tool_name: str,
    tool_args: Mapping[str, Any],
    workspace: Path,
    permission_config: Mapping[str, Any] | None = None,
) -> NativeAccessAnalysis:
    """Retain partial-parse information for security decisions without changing the list API."""
    uncertainty = _ExtractionUncertainty(segments=[])
    accesses = extract_accesses_native(
        tool_name, tool_args, workspace, permission_config, uncertainty=uncertainty,
    )
    return NativeAccessAnalysis(
        accesses=tuple(accesses),
        uncertain_segments=tuple(uncertainty.segments),
        opaque_execution=uncertainty.opaque_execution,
        dynamic_path_access=uncertainty.dynamic_path_access,
    )
