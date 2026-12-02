# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Shared fail-closed sandbox helpers for local shell and code operations."""

from __future__ import annotations

import os
import pathlib
import re
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional

_QUOTED_WINDOWS_PATH_PATTERN = re.compile(r"(?P<quote>['\"])(?P<path>[A-Za-z]:\\[^'\"]+)(?P=quote)")
_UNQUOTED_WINDOWS_PATH_PATTERN = re.compile(r"(?<![\w/])(?P<path>[A-Za-z]:\\[^\s|&;<>]+)")
_WINDOWS_DRIVE_PREFIX = re.compile(r"^[A-Za-z]:[\\/]")
_WINDOWS_UNC_PREFIX = re.compile(r"^\\\\[^\\]+\\[^\\]+")
_UNIX_ABS_PATH_PATTERN = re.compile(r"(?:^|[\s\"'(=,<>])(/[A-Za-z0-9_.-][^\s\"'|&;()*?<>]*)")
_EMBEDDED_UNIX_ABS_PATTERN = re.compile(r"(?:^|[\s\"'(=,<>]|file://)(/[A-Za-z0-9_.-][^\s\"'|&;()<>]*)")
_EMBEDDED_QUOTED_ROOT_PATTERN = re.compile(r"(['\"])(/|\.{2})\1")
_EMBEDDED_REL_DOTDOT_PATTERN = re.compile(
    r"(?:^|[\s\"'(=,<>])((?:\.{2}[\\/][^\s\"'|&;()<>]*)|(?:[^\s\"'|&;()<>]*[\\/]\.{2}(?:[\\/][^\s\"'|&;()<>]*)?))"
)
_SIMPLE_VAR_NAME_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_ASSIGNMENT_PATTERN = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.DOTALL)
_NESTED_SHELL_NAMES = frozenset({"sh", "bash", "dash", "zsh", "ksh"})
_CD_COMMAND_NAMES = frozenset({"cd", "chdir", "set-location"})
_CMD_WRAPPER_NAMES = frozenset({
    "command", "exec", "nohup", "time", "!", "{",
    "if", "then", "elif", "else", "while", "until", "do",
})
_FORBIDDEN_VIRTUAL_ROOTS = ("/proc", "/sys")
_GLOB_CHARS = frozenset({"*", "?", "["})
_SIMPLE_ANSI_ESCAPES = {
    "a": "\a", "b": "\b", "e": "\x1b", "E": "\x1b", "f": "\f",
    "n": "\n", "r": "\r", "t": "\t", "v": "\v", "\\": "\\", "'": "'", '"': '"',
}
_MULTI_CHAR_OPS = (
    ("<<<", "HERESTRING"), ("<<-", "HEREDOC"), ("<<", "HEREDOC"),
    ("&>>", "REDIR"), ("&>", "REDIR"), (">>", "REDIR"),
    ("<>", "REDIR"), (">|", "REDIR"), ("&&", "OP"), ("||", "OP"),
    ("|&", "OP"), ("<(", "PROC_SUB"), (">(", "PROC_SUB"), ("$(", "CMD_SUB"),
)
_MAX_BRACE_EXPANSIONS = 64
_MAX_CWD_STATES = 16
_MAX_NESTED_DEPTH = 4
_MAX_GLOB_CHECKS = 256


class _SandboxSyntaxError(ValueError):
    """Raised when a shell command cannot be safely parsed under sandbox mode."""


@dataclass(frozen=True)
class _WordSegment:
    """Single quoted or unquoted slice of a shell word."""

    text: str
    quote: Optional[str] = None


@dataclass(frozen=True)
class _ShellToken:
    """Token produced by the sandbox shell lexer."""

    kind: str
    raw: str
    segments: tuple[_WordSegment, ...] = ()

    @property
    def text(self) -> str:
        """Return joined segment text for WORD tokens or raw text otherwise."""
        if self.segments:
            return "".join(seg.text for seg in self.segments)
        return self.raw


@dataclass
class _SimpleCommand:
    """Single simple command parsed from a shell token stream."""

    assignments: list[tuple[str, _ShellToken]] = field(default_factory=list)
    words: list[_ShellToken] = field(default_factory=list)
    redirects: list[tuple[str, _ShellToken]] = field(default_factory=list)
    separator: str = ""
    opens_subshell: int = 0
    closes_subshell: int = 0


@dataclass
class _ShellEvalContext:
    """Mutable directory and variable state tracked across a shell command chain."""

    possible_cwds: set[pathlib.Path]
    dir_stack: list[pathlib.Path]
    shell_vars: dict[str, str]
    roots: list[pathlib.Path]
    is_windows: bool
    env: Mapping[str, str]
    depth: int = 0


def is_within(path: pathlib.Path, root: pathlib.Path) -> bool:
    """Return True when ``path`` is equal to or nested under ``root``."""
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def is_sandbox_restricted(run_config: Any) -> bool:
    """Return whether ``restrict_to_sandbox`` is enabled on ``run_config``."""
    return bool(getattr(run_config, "restrict_to_sandbox", False))


def get_sandbox_roots(run_config: Any) -> Optional[list[pathlib.Path]]:
    """Return resolved sandbox roots when ``restrict_to_sandbox`` is active, else None."""
    if not is_sandbox_restricted(run_config):
        return None
    from openjiuwen.core.sys_operation.cwd import get_cwd, get_project_root, get_workspace

    configured = getattr(run_config, "sandbox_root", None)
    if configured:
        raw_roots = list(configured)
    else:
        raw_roots = [p for p in (get_workspace(), get_project_root(), get_cwd()) if p]
    resolved = [pathlib.Path(r).expanduser().resolve(strict=False) for r in raw_roots]
    return resolved or None


def resolve_cwd(cwd: Optional[str]) -> pathlib.Path:
    """Resolve an explicit or ContextVar working directory to a canonical path."""
    from openjiuwen.core.sys_operation.cwd import get_cwd

    if not cwd:
        return pathlib.Path(get_cwd()).expanduser().resolve(strict=False)
    target = pathlib.Path(cwd).expanduser()
    if not target.is_absolute():
        target = pathlib.Path(get_cwd()) / target
    return target.resolve(strict=False)


def check_cwd_in_sandbox(
    actual_cwd: pathlib.Path,
    roots: list[pathlib.Path],
    *,
    label: str = "workdir",
) -> Optional[str]:
    """Return an error string if ``actual_cwd`` resolves outside ``roots``."""
    cwd_resolved = pathlib.Path(actual_cwd).expanduser().resolve(strict=False)
    if not any(is_within(cwd_resolved, root) for root in roots):
        return f"{label} {actual_cwd} is outside sandbox {[str(r) for r in roots]}"
    return None


def _is_forbidden_virtual_path(raw: str) -> bool:
    """Return True if ``raw`` targets ``/proc`` or ``/sys``."""
    collapsed = re.sub(r"/+", "/", raw)
    return any(collapsed == pfx or collapsed.startswith(pfx + "/") for pfx in _FORBIDDEN_VIRTUAL_ROOTS)


def _is_safe_dev_null(raw: str) -> bool:
    """Return True only for an exact ``/dev/null`` path without traversal."""
    return raw == "/dev/null"


def extract_abs_paths(command: str, *, is_windows: Optional[bool] = None) -> list[pathlib.PurePath]:
    """Extract absolute filesystem paths explicitly referenced in a shell command."""
    win_mode = (os.name == "nt") if is_windows is None else is_windows
    results: list[pathlib.PurePath] = []
    for match in _QUOTED_WINDOWS_PATH_PATTERN.finditer(command):
        results.append(pathlib.PureWindowsPath(match.group("path")))
    for match in _UNQUOTED_WINDOWS_PATH_PATTERN.finditer(command):
        results.append(pathlib.PureWindowsPath(match.group("path")))
    if not win_mode:
        for match in _UNIX_ABS_PATH_PATTERN.finditer(command):
            raw = match.group(1)
            if not _is_safe_dev_null(raw):
                results.append(pathlib.Path(raw))
    return results


def _decode_single_ansi_escape(text: str, idx: int) -> tuple[str, int]:
    """Decode one backslash escape starting at ``idx`` inside an ANSI-C string."""
    nxt = text[idx + 1]
    if nxt in _SIMPLE_ANSI_ESCAPES:
        return _SIMPLE_ANSI_ESCAPES[nxt], idx + 2
    if nxt in {"x", "u", "U"}:
        width = 2 if nxt == "x" else (4 if nxt == "u" else 8)
        hex_match = re.match(rf"[0-9A-Fa-f]{{1,{width}}}", text[idx + 2:])
        if not hex_match:
            raise _SandboxSyntaxError("malformed hex/unicode escape in ANSI-C string")
        return chr(int(hex_match.group(0), 16)), idx + 2 + len(hex_match.group(0))
    if nxt in "01234567":
        oct_match = re.match(r"[0-7]{1,3}", text[idx + 1:])
        if oct_match:
            return chr(int(oct_match.group(0), 8)), idx + 1 + len(oct_match.group(0))
    return nxt, idx + 2


def _decode_ansi_c_escapes(text: str) -> str:
    """Decode POSIX ANSI-C ``$'...'`` escape sequences into literal characters."""
    out: list[str] = []
    idx = 0
    length = len(text)
    while idx < length:
        if text[idx] != "\\" or idx + 1 >= length:
            out.append(text[idx])
            idx += 1
        else:
            decoded, idx = _decode_single_ansi_escape(text, idx)
            out.append(decoded)
    return "".join(out)


def _read_ansi_c_segment(command: str, idx: int) -> tuple[_WordSegment, int]:
    """Scan an ANSI-C ``$'...'`` quoted segment starting at ``idx``."""
    idx += 2
    length = len(command)
    buf: list[str] = []
    while idx < length:
        ch = command[idx]
        if ch == "\\" and idx + 1 < length:
            buf.append(ch)
            buf.append(command[idx + 1])
            idx += 2
        elif ch == "'":
            return _WordSegment(_decode_ansi_c_escapes("".join(buf)), "$'"), idx + 1
        else:
            buf.append(ch)
            idx += 1
    raise _SandboxSyntaxError("unterminated ANSI-C quoted string")


def _read_quoted_segment(command: str, idx: int, quote: str) -> tuple[_WordSegment, int]:
    """Scan a single-quoted, double-quoted, or ANSI-C-quoted segment."""
    if quote == "$'":
        return _read_ansi_c_segment(command, idx)
    idx += 1
    length = len(command)
    buf: list[str] = []
    while idx < length:
        ch = command[idx]
        if quote == '"' and ch == "\\" and idx + 1 < length:
            nxt = command[idx + 1]
            if nxt in {'"', "\\", "$", "`", "\n"}:
                if nxt != "\n":
                    buf.append(nxt if nxt not in {"$", "`"} else f"\\{nxt}")
                idx += 2
                continue
        if ch == quote:
            return _WordSegment("".join(buf), quote), idx + 1
        buf.append(ch)
        idx += 1
    raise _SandboxSyntaxError(f"unterminated {quote} quote")


def _try_read_fd_redir(command: str, idx: int) -> Optional[tuple[_ShellToken, int]]:
    """Read an FD-prefixed redirection such as ``2>``, ``1>&2``, or ``>&2``."""
    rest = command[idx:]
    fd_match = re.match(r"^(\d+)(>>|<>|>&|<&|>\|?|<)", rest)
    if fd_match:
        op = fd_match.group(0)
        after = idx + len(op)
    elif rest.startswith((">&", "<&")):
        op = rest[:2]
        after = idx + 2
    else:
        return None

    if op.endswith((">&", "<&")):
        dup = re.match(r"^(\d+|-)(?=$|[\s;|&()<>])", command[after:])
        if dup:
            return _ShellToken("REDIR_FD", op + dup.group(1)), after + len(dup.group(1))
    return _ShellToken("REDIR", op), after


def _try_read_operator(command: str, idx: int) -> Optional[tuple[_ShellToken, int]]:
    """Read a shell control or redirection operator starting at ``idx``."""
    fd_tok = _try_read_fd_redir(command, idx)
    if fd_tok is not None:
        return fd_tok
    rest = command[idx:]
    for op, kind in _MULTI_CHAR_OPS:
        if rest.startswith(op):
            return _ShellToken(kind, op), idx + len(op)
    ch = command[idx]
    if ch in {"<", ">"}:
        return _ShellToken("REDIR", ch), idx + 1
    if ch in {"|", "&", ";", "(", ")", "\n", "\r"}:
        return _ShellToken("OP", ch), idx + 1
    return None


def _read_word_token(command: str, idx: int, *, is_windows: bool) -> tuple[_ShellToken, int]:
    """Read one shell word composed of adjacent quoted and unquoted segments."""
    length = len(command)
    start = idx
    segments: list[_WordSegment] = []
    unquoted_buf: list[str] = []

    def _flush_unquoted() -> None:
        if unquoted_buf:
            segments.append(_WordSegment("".join(unquoted_buf), None))
            unquoted_buf.clear()

    while idx < length and command[idx] not in {" ", "\t", "|", "&", ";", "(", ")", "<", ">", "\n", "\r"}:
        ch = command[idx]
        if ch == "`" or (ch == "$" and idx + 1 < length and command[idx + 1] == "("):
            raise _SandboxSyntaxError("command substitution is not allowed in sandbox mode")
        if ch == "$" and idx + 1 < length and command[idx + 1] == "'":
            _flush_unquoted()
            seg, idx = _read_quoted_segment(command, idx, "$'")
            segments.append(seg)
        elif ch in {"'", '"'}:
            _flush_unquoted()
            seg, idx = _read_quoted_segment(command, idx, ch)
            segments.append(seg)
        elif ch == "\\" and not is_windows and idx + 1 < length:
            nxt = command[idx + 1]
            if nxt != "\n":
                unquoted_buf.append(nxt if nxt not in {"$", "`"} else f"\\{nxt}")
            idx += 2
        else:
            unquoted_buf.append(ch)
            idx += 1

    _flush_unquoted()
    return _ShellToken("WORD", command[start:idx], tuple(segments)), idx


def _tokenize_shell(command: str, *, is_windows: bool) -> list[_ShellToken]:
    """Tokenize a shell command string while preserving quoting context."""
    tokens: list[_ShellToken] = []
    idx = 0
    length = len(command)
    while idx < length:
        ch = command[idx]
        if ch in {" ", "\t"}:
            idx += 1
        elif ch == "#" and (not tokens or tokens[-1].kind == "OP"):
            nl = command.find("\n", idx)
            idx = length if nl == -1 else nl
        else:
            op_res = _try_read_operator(command, idx)
            if op_res is not None:
                tok, idx = op_res
                if tok.kind == "PROC_SUB":
                    raise _SandboxSyntaxError("process substitution is not allowed in sandbox mode")
                if tok.kind == "CMD_SUB":
                    raise _SandboxSyntaxError("command substitution is not allowed in sandbox mode")
                tokens.append(tok)
            else:
                tok, idx = _read_word_token(command, idx, is_windows=is_windows)
                tokens.append(tok)
    return tokens


def _has_unescaped_substitution(text: str) -> bool:
    """Return True if ``text`` contains unescaped ``$(`` or backticks."""
    idx = 0
    length = len(text)
    while idx < length:
        if text[idx] == "\\" and idx + 1 < length:
            idx += 2
            continue
        if text[idx] == "`" or (text[idx] == "$" and idx + 1 < length and text[idx + 1] == "("):
            return True
        idx += 1
    return False


def _lookup_var(
    var_name: str,
    shell_vars: Mapping[str, str],
    env: Mapping[str, str],
    current_cwd: pathlib.Path,
) -> str:
    """Resolve a variable name against tracked vars, PWD, and environment."""
    if var_name == "PWD":
        return str(current_cwd)
    if var_name == "OLDPWD":
        raise _SandboxSyntaxError("$OLDPWD cannot be verified inside sandbox")
    if var_name in shell_vars:
        return shell_vars[var_name]
    return env.get(var_name, "")


def _consume_var_reference(
    text: str,
    idx: int,
    shell_vars: Mapping[str, str],
    env: Mapping[str, str],
    current_cwd: pathlib.Path,
) -> tuple[str, int]:
    """Consume one ``$VAR`` or ``${VAR}`` reference starting at ``idx``."""
    nxt = text[idx + 1]
    if nxt == "{":
        close = text.find("}", idx + 2)
        if close == -1:
            raise _SandboxSyntaxError("unterminated parameter expansion")
        inner = text[idx + 2:close]
        if not _SIMPLE_VAR_NAME_PATTERN.match(inner):
            raise _SandboxSyntaxError(f"complex parameter expansion ${{{inner}}} is not allowed in sandbox")
        return _lookup_var(inner, shell_vars, env, current_cwd), close + 1
    name_match = re.match(r"^[A-Za-z_][A-Za-z0-9_]*", text[idx + 1:])
    if name_match:
        var_name = name_match.group(0)
        return _lookup_var(var_name, shell_vars, env, current_cwd), idx + 1 + len(var_name)
    return "$", idx + 1


def _expand_variables_in_segment(
    text: str,
    shell_vars: Mapping[str, str],
    env: Mapping[str, str],
    current_cwd: pathlib.Path,
) -> str:
    """Expand plain ``$VAR`` / ``${VAR}`` references; reject dynamic forms."""
    if _has_unescaped_substitution(text):
        raise _SandboxSyntaxError("command substitution is not allowed in sandbox mode")
    out: list[str] = []
    idx = 0
    length = len(text)
    while idx < length:
        if text[idx] == "\\" and idx + 1 < length and text[idx + 1] in {"$", "`"}:
            out.append(text[idx + 1])
            idx += 2
        elif text[idx] == "$" and idx + 1 < length:
            val, idx = _consume_var_reference(text, idx, shell_vars, env, current_cwd)
            out.append(val)
        else:
            out.append(text[idx])
            idx += 1
    return "".join(out)


def _expand_braces(text: str) -> list[str]:
    """Expand bounded comma brace expressions such as ``/etc/{passwd,shadow}``."""
    match = re.search(r"\{([^{}]*,[^{}]*)\}", text)
    if not match:
        return [text]
    prefix = text[:match.start()]
    suffix = text[match.end():]
    results: list[str] = []
    for part in match.group(1).split(","):
        for expanded in _expand_braces(prefix + part + suffix):
            results.append(expanded)
            if len(results) > _MAX_BRACE_EXPANSIONS:
                raise _SandboxSyntaxError("brace expansion exceeds sandbox limit")
    return results


def _expand_token_values(
    token: _ShellToken,
    shell_vars: Mapping[str, str],
    env: Mapping[str, str],
    current_cwd: pathlib.Path,
) -> list[str]:
    """Evaluate a word token into concrete candidate strings for path checking."""
    pieces: list[tuple[str, bool]] = []
    for seg in token.segments:
        if seg.quote in {"'", "$'"}:
            pieces.append((seg.text, False))
        else:
            expanded = _expand_variables_in_segment(seg.text, shell_vars, env, current_cwd)
            pieces.append((expanded, seg.quote is None))

    has_unquoted_brace = any(unquoted and "{" in val and "," in val for val, unquoted in pieces)
    joined = "".join(val for val, _ in pieces)
    if has_unquoted_brace:
        return _expand_braces(joined)
    return [joined]


def _has_content(cmd: _SimpleCommand) -> bool:
    """Return True if ``cmd`` holds any words, redirects, assignments, or subshell markers."""
    return bool(cmd.words or cmd.redirects or cmd.assignments or cmd.opens_subshell or cmd.closes_subshell)


def _apply_op_token(
    tok: _ShellToken,
    cur: _SimpleCommand,
    commands: list[_SimpleCommand],
) -> _SimpleCommand:
    """Handle one control/subshell operator token while splitting commands."""
    if tok.raw == "(":
        if cur.words or cur.redirects or cur.assignments:
            commands.append(cur)
            cur = _SimpleCommand()
        cur.opens_subshell += 1
        return cur
    if tok.raw == ")":
        cur.closes_subshell += 1
    else:
        cur.separator = tok.raw
    commands.append(cur)
    return _SimpleCommand()


def _append_word_or_assignment(cur: _SimpleCommand, tok: _ShellToken) -> None:
    """Classify a leading unquoted ``NAME=VAL`` token as an assignment or plain word."""
    if not cur.words and tok.segments and tok.segments[0].quote is None and "=" in tok.segments[0].text:
        assign = _ASSIGNMENT_PATTERN.match(tok.text)
        if assign:
            cur.assignments.append((assign.group(1), tok))
            return
    cur.words.append(tok)


def _split_commands(tokens: list[_ShellToken]) -> list[_SimpleCommand]:
    """Group shell tokens into a linear sequence of simple commands."""
    commands: list[_SimpleCommand] = []
    cur = _SimpleCommand()
    idx = 0
    total = len(tokens)
    while idx < total:
        tok = tokens[idx]
        if tok.kind == "OP":
            cur = _apply_op_token(tok, cur, commands)
            idx += 1
        elif tok.kind == "REDIR_FD":
            idx += 1
        elif tok.kind in {"REDIR", "HEREDOC", "HERESTRING"}:
            if idx + 1 >= total or tokens[idx + 1].kind != "WORD":
                raise _SandboxSyntaxError(f"redirection {tok.raw} missing target")
            cur.redirects.append((tok.raw, tokens[idx + 1]))
            idx += 2
        else:
            _append_word_or_assignment(cur, tok)
            idx += 1
    if _has_content(cur):
        commands.append(cur)
    return commands


def _expand_tilde_strict(raw_path: str) -> pathlib.Path:
    """Expand ``~`` / ``~user``; fail closed if expansion cannot resolve."""
    expanded = os.path.expanduser(raw_path)
    if expanded.startswith("~"):
        raise _SandboxSyntaxError(f"cannot resolve home directory reference {raw_path}")
    return pathlib.Path(expanded)


def _check_glob_symlinks(
    raw_path: str,
    current_cwd: pathlib.Path,
    roots: list[pathlib.Path],
) -> Optional[str]:
    """Reject globs that match symlinks resolving outside the sandbox."""
    if os.path.isabs(raw_path) or not any(ch in raw_path for ch in _GLOB_CHARS):
        return None
    checked = 0
    try:
        for matched in current_cwd.glob(raw_path):
            checked += 1
            resolved = matched.resolve(strict=False)
            if not any(is_within(resolved, root) for root in roots):
                return f"glob pattern {raw_path} resolves outside sandbox {[str(r) for r in roots]}"
            if checked >= _MAX_GLOB_CHECKS:
                break
    except (OSError, ValueError):
        return None
    return None


def _resolve_candidate_path(raw_path: str, current_cwd: pathlib.Path, *, is_windows: bool) -> pathlib.Path:
    """Resolve ``raw_path`` relative to ``current_cwd`` without pre-collapsing symlinks."""
    normalized = raw_path.replace("\\", "/") if is_windows else raw_path
    if normalized.startswith("~"):
        candidate = _expand_tilde_strict(normalized)
    elif normalized.startswith("/"):
        candidate = pathlib.Path(normalized)
    else:
        candidate = current_cwd / normalized
    return candidate.resolve(strict=False)


def _validate_path_value(
    raw_path: str,
    current_cwd: pathlib.Path,
    roots: list[pathlib.Path],
    *,
    is_windows: bool,
    allow_dev_null: bool = True,
) -> Optional[str]:
    """Validate a single candidate path string against ``roots``."""
    if not raw_path or (not is_windows and allow_dev_null and _is_safe_dev_null(raw_path)):
        return None
    if "\x00" in raw_path or (not is_windows and _is_forbidden_virtual_path(raw_path)):
        return f"command references restricted path {raw_path!r} outside sandbox {[str(r) for r in roots]}"

    if _WINDOWS_DRIVE_PREFIX.match(raw_path) or _WINDOWS_UNC_PREFIX.match(raw_path):
        in_win_root = is_windows and any(is_within(pathlib.Path(raw_path).resolve(strict=False), r) for r in roots)
        return None if in_win_root else (
            f"command references path {raw_path} outside sandbox {[str(r) for r in roots]}"
        )

    resolved = _resolve_candidate_path(raw_path, current_cwd, is_windows=is_windows)
    if not any(is_within(resolved, root) for root in roots):
        return f"command references path {raw_path} outside sandbox {[str(r) for r in roots]}"
    normalized_sep = raw_path.replace("\\", "/") if is_windows else raw_path
    return _check_glob_symlinks(normalized_sep, current_cwd, roots)


def _validate_embedded_paths(
    text: str,
    current_cwd: pathlib.Path,
    roots: list[pathlib.Path],
    *,
    is_windows: bool,
) -> Optional[str]:
    """Scan compound strings (e.g. ``python -c "..."``) for embedded outside paths."""
    candidates: list[str] = [
        *(m.group("path") for m in _QUOTED_WINDOWS_PATH_PATTERN.finditer(text)),
        *(m.group("path") for m in _UNQUOTED_WINDOWS_PATH_PATTERN.finditer(text)),
        *(m.group(1) for m in _EMBEDDED_REL_DOTDOT_PATTERN.finditer(text)),
    ]
    if not is_windows:
        candidates.extend(m.group(1) for m in _EMBEDDED_UNIX_ABS_PATTERN.finditer(text))
        candidates.extend(m.group(2) for m in _EMBEDDED_QUOTED_ROOT_PATTERN.finditer(text))
    for item in candidates:
        err = _validate_path_value(item, current_cwd, roots, is_windows=is_windows)
        if err:
            return err
    return None


def _extract_attached_flag_path(value: str) -> Optional[str]:
    """Extract an attached path from ``--opt=VAL`` or ``-f/path`` / ``-C..``."""
    if value.startswith("-") and "=" in value:
        return value.split("=", 1)[1]
    if len(value) > 2 and value[0] == "-" and value[1] != "-":
        tail = value[2:]
        if tail.startswith(("/", "~", "../", "..\\", "./", ".\\")) or tail == "..":
            return tail
    return None


def _validate_word_value(
    value: str,
    current_cwd: pathlib.Path,
    roots: list[pathlib.Path],
    *,
    is_windows: bool,
    is_command_name: bool,
) -> Optional[str]:
    """Validate one expanded word value against sandbox roots."""
    if not value:
        return None
    if is_command_name:
        needs_check = (
            value.startswith(("/", "~"))
            or "/" in value
            or "\\" in value
            or value == ".."
            or bool(_WINDOWS_DRIVE_PREFIX.match(value))
        )
        if needs_check:
            return _validate_path_value(value, current_cwd, roots, is_windows=is_windows, allow_dev_null=False)
        return None

    target = _extract_attached_flag_path(value)
    checked_value = target if target is not None else value
    err = _validate_path_value(checked_value, current_cwd, roots, is_windows=is_windows)
    if err:
        return err
    return _validate_embedded_paths(checked_value, current_cwd, roots, is_windows=is_windows)


def _resolve_cd_target(
    args: list[str],
    current_cwd: pathlib.Path,
    roots: list[pathlib.Path],
    *,
    is_windows: bool,
) -> tuple[Optional[pathlib.Path], Optional[str]]:
    """Resolve a ``cd`` / ``pushd`` target directory and verify it stays inside ``roots``."""
    operands: list[str] = []
    parsing_opts = True
    for arg in args:
        if parsing_opts and arg == "--":
            parsing_opts = False
            continue
        if parsing_opts and arg in {"-L", "-P", "-e", "-@"}:
            continue
        parsing_opts = False
        operands.append(arg)

    if not operands:
        home = pathlib.Path.home().resolve(strict=False)
        if not any(is_within(home, root) for root in roots):
            return None, f"cd target {home} is outside sandbox {[str(r) for r in roots]}"
        return home, None

    target_raw = operands[0]
    if target_raw == "-":
        return None, "cd - is not allowed inside sandbox"
    err = _validate_path_value(target_raw, current_cwd, roots, is_windows=is_windows, allow_dev_null=False)
    if err:
        return None, err
    return _resolve_candidate_path(target_raw, current_cwd, is_windows=is_windows), None


def _unwrap_command_head(expanded_words: list[list[str]]) -> tuple[str, list[str]]:
    """Strip shell keyword/wrapper prefixes (``{``, ``env``, ``command``, etc.)."""
    raw_cmd = expanded_words[0][0] if expanded_words and expanded_words[0] else ""
    cmd_name = raw_cmd.rsplit("/", 1)[-1].rsplit("\\", 1)[-1].lower()
    flat_args = [item for group in expanded_words[1:] for item in group]
    while flat_args and (cmd_name in _CMD_WRAPPER_NAMES or cmd_name == "env"):
        if cmd_name == "env":
            while flat_args and (flat_args[0].startswith("-") or "=" in flat_args[0]):
                flat_args.pop(0)
            if not flat_args:
                return "", []
        raw_cmd = flat_args.pop(0)
        cmd_name = raw_cmd.rsplit("/", 1)[-1].rsplit("\\", 1)[-1].lower()
    if flat_args and flat_args[-1] == "}":
        flat_args = flat_args[:-1]
    return cmd_name, flat_args


def _extract_nested_script(cmd_name: str, args: list[str]) -> Optional[str]:
    """Return nested shell script text for ``sh -c ...`` / ``bash -lc ...`` / ``eval ...``."""
    if cmd_name == "eval":
        return " ".join(args)
    if cmd_name not in _NESTED_SHELL_NAMES:
        return None
    for idx, arg in enumerate(args):
        if arg == "--" or not arg.startswith("-"):
            break
        if "c" in arg[1:]:
            if idx + 1 >= len(args):
                raise _SandboxSyntaxError(f"{cmd_name} {arg} missing script operand")
            return args[idx + 1]
    return None


def _apply_popd(ctx: _ShellEvalContext) -> Optional[str]:
    """Apply ``popd`` against ``ctx.dir_stack`` and validate the target root."""
    if not ctx.dir_stack:
        return "popd with empty directory stack is not allowed in sandbox"
    popped = ctx.dir_stack.pop()
    if not any(is_within(popped, root) for root in ctx.roots):
        return f"popd target {popped} is outside sandbox {[str(r) for r in ctx.roots]}"
    ctx.possible_cwds = {popped}
    return None


def _apply_dir_change(
    cmd_name: str,
    args: list[str],
    ctx: _ShellEvalContext,
    separator: str,
) -> Optional[str]:
    """Apply ``cd`` / ``pushd`` / ``popd`` to ``ctx.possible_cwds``."""
    if cmd_name == "popd":
        return _apply_popd(ctx)

    next_cwds: set[pathlib.Path] = set()
    for cwd_item in ctx.possible_cwds:
        resolved, err = _resolve_cd_target(args, cwd_item, ctx.roots, is_windows=ctx.is_windows)
        if err or resolved is None:
            return err
        if cmd_name == "pushd":
            ctx.dir_stack.append(cwd_item)
        next_cwds.add(resolved)

    if separator == "&&":
        ctx.possible_cwds = next_cwds
    elif separator != "||":
        combined = ctx.possible_cwds | next_cwds
        if len(combined) > _MAX_CWD_STATES:
            return "shell directory state complexity exceeds sandbox limit"
        ctx.possible_cwds = combined
    return None


def _validate_assignments(
    cmd: _SimpleCommand,
    ctx: _ShellEvalContext,
) -> tuple[dict[str, str], Optional[str]]:
    """Validate leading ``NAME=VALUE`` assignments for one simple command."""
    local_vars = dict(ctx.shell_vars)
    for var_name, assign_tok in cmd.assignments:
        for cwd_item in ctx.possible_cwds:
            for candidate in _expand_token_values(assign_tok, local_vars, ctx.env, cwd_item):
                rhs = candidate.split("=", 1)[1] if "=" in candidate else ""
                err = _validate_word_value(rhs, cwd_item, ctx.roots, is_windows=ctx.is_windows, is_command_name=False)
                if err:
                    return local_vars, err
                local_vars[var_name] = rhs
    if not cmd.words:
        ctx.shell_vars.update(local_vars)
    return local_vars, None


def _validate_redirects(
    cmd: _SimpleCommand,
    local_vars: Mapping[str, str],
    ctx: _ShellEvalContext,
) -> Optional[str]:
    """Validate all redirection targets for one simple command."""
    for op, target_tok in cmd.redirects:
        if op in {"<<", "<<-"}:
            continue
        for cwd_item in ctx.possible_cwds:
            candidates = _expand_token_values(target_tok, local_vars, ctx.env, cwd_item)
            if op == "<<<":
                continue
            for candidate in candidates:
                err = _validate_path_value(candidate, cwd_item, ctx.roots, is_windows=ctx.is_windows)
                if err:
                    return err
    return None


def _expand_and_validate_words(
    words: list[_ShellToken],
    local_vars: Mapping[str, str],
    ctx: _ShellEvalContext,
) -> tuple[list[list[str]], Optional[str]]:
    """Expand and validate every word token of a simple command across ``ctx.possible_cwds``."""
    first_cwd = next(iter(ctx.possible_cwds))
    expanded_words: list[list[str]] = []
    for word_idx, word_tok in enumerate(words):
        first_candidates: list[str] = []
        for cwd_item in ctx.possible_cwds:
            candidates = _expand_token_values(word_tok, local_vars, ctx.env, cwd_item)
            for candidate in candidates:
                err = _validate_word_value(
                    candidate, cwd_item, ctx.roots,
                    is_windows=ctx.is_windows, is_command_name=(word_idx == 0),
                )
                if err:
                    return expanded_words, err
            if cwd_item == first_cwd:
                first_candidates = candidates
        expanded_words.append(first_candidates)
    return expanded_words, None


def _validate_simple_command(cmd: _SimpleCommand, ctx: _ShellEvalContext) -> Optional[str]:
    """Validate one simple command against all currently possible CWDs."""
    local_vars, err = _validate_assignments(cmd, ctx)
    if err is None:
        err = _validate_redirects(cmd, local_vars, ctx)
    if err or not cmd.words:
        return err

    expanded_words, word_err = _expand_and_validate_words(cmd.words, local_vars, ctx)
    if word_err:
        return word_err

    cmd_name, flat_args = _unwrap_command_head(expanded_words)
    if cmd_name in _CD_COMMAND_NAMES or cmd_name in {"pushd", "popd"}:
        return _apply_dir_change(cmd_name, flat_args, ctx, cmd.separator)

    nested_script = _extract_nested_script(cmd_name, flat_args)
    if nested_script is not None:
        for cwd_item in ctx.possible_cwds:
            nested_err = _validate_command_string(
                nested_script, cwd_item, ctx.roots,
                is_windows=ctx.is_windows, env=ctx.env, depth=ctx.depth + 1,
            )
            if nested_err:
                return nested_err
    return None


def _validate_command_list(commands: list[_SimpleCommand], ctx: _ShellEvalContext) -> Optional[str]:
    """Evaluate a parsed list of simple commands while tracking subshell scopes."""
    scope_stack: list[tuple[set[pathlib.Path], list[pathlib.Path], dict[str, str]]] = []
    for cmd in commands:
        for _ in range(cmd.opens_subshell):
            scope_stack.append((set(ctx.possible_cwds), list(ctx.dir_stack), dict(ctx.shell_vars)))
        err = _validate_simple_command(cmd, ctx)
        if err:
            return err
        for _ in range(cmd.closes_subshell):
            if not scope_stack:
                return "unbalanced subshell parenthesis in sandbox mode"
            ctx.possible_cwds, ctx.dir_stack, ctx.shell_vars = scope_stack.pop()
    return "unclosed subshell parenthesis in sandbox mode" if scope_stack else None


def _validate_command_string(
    command: str,
    cwd_resolved: pathlib.Path,
    roots: list[pathlib.Path],
    *,
    is_windows: bool,
    env: Mapping[str, str],
    depth: int = 0,
) -> Optional[str]:
    """Parse and validate a shell command string recursively up to ``_MAX_NESTED_DEPTH``."""
    if depth > _MAX_NESTED_DEPTH:
        return "nested shell depth exceeds sandbox limit"
    ctx = _ShellEvalContext(
        possible_cwds={cwd_resolved},
        dir_stack=[],
        shell_vars={},
        roots=roots,
        is_windows=is_windows,
        env=env,
        depth=depth,
    )
    try:
        commands = _split_commands(_tokenize_shell(command, is_windows=is_windows))
        return _validate_command_list(commands, ctx)
    except _SandboxSyntaxError as exc:
        return f"unsafe or malformed shell syntax: {exc}"


def check_shell_sandbox(
    command: str,
    actual_cwd: pathlib.Path,
    run_config: Any,
    *,
    is_windows: Optional[bool] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Optional[str]:
    """Return an error string when ``command`` or ``actual_cwd`` violates the sandbox."""
    if not is_sandbox_restricted(run_config):
        return None
    roots = get_sandbox_roots(run_config)
    if not roots:
        return "no valid sandbox_root configured"

    cwd_err = check_cwd_in_sandbox(actual_cwd, roots, label="shell workdir")
    if cwd_err:
        return cwd_err

    win_mode = (os.name == "nt") if is_windows is None else is_windows
    cwd_resolved = pathlib.Path(actual_cwd).expanduser().resolve(strict=False)
    effective_env = os.environ if env is None else env
    return _validate_command_string(command, cwd_resolved, roots, is_windows=win_mode, env=effective_env)
