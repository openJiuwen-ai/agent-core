# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Shell lexing, command splitting, and bounded expansion for local sandbox validation."""

from __future__ import annotations

import pathlib
import re
from dataclasses import dataclass, field
from typing import Mapping, Optional

_SIMPLE_VAR_NAME_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_LEADING_VAR_NAME_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*")
_ASSIGNMENT_PATTERN = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.DOTALL)
_FD_REDIR_PATTERN = re.compile(r"^(\d+)(>>|<>|>&|<&|>\|?|<)")
_FD_DUP_TARGET_PATTERN = re.compile(r"^(\d+|-)(?=$|[\s;|&()<>])")
_OCTAL_ESCAPE_PATTERN = re.compile(r"[0-7]{1,3}")
_HEX_ESCAPE_PATTERNS = {
    "x": re.compile(r"[0-9A-Fa-f]{1,2}"),
    "u": re.compile(r"[0-9A-Fa-f]{1,4}"),
    "U": re.compile(r"[0-9A-Fa-f]{1,8}"),
}
_BRACE_GROUP_PATTERN = re.compile(r"\{([^{}]*,[^{}]*)\}")
_IFS_WHITESPACE_SPLIT_PATTERN = re.compile(r"([ \t\n]+)")

_UNVERIFIABLE_VARS = frozenset({"OLDPWD", "IFS"})
_WORD_DELIMITERS = frozenset({" ", "\t", "|", "&", ";", "(", ")", "<", ">", "\n", "\r"})
_SIMPLE_ANSI_ESCAPES = {
    "a": "\a",
    "b": "\b",
    "e": "\x1b",
    "E": "\x1b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "v": "\v",
    "\\": "\\",
    "'": "'",
    '"': '"',
}
_MULTI_CHAR_OPS = (
    ("<<<", "HERESTRING"),
    ("<<-", "HEREDOC"),
    ("<<", "HEREDOC"),
    ("&>>", "REDIR"),
    ("&>", "REDIR"),
    (">>", "REDIR"),
    ("<>", "REDIR"),
    (">|", "REDIR"),
    ("&&", "OP"),
    ("||", "OP"),
    ("|&", "OP"),
    ("<(", "PROC_SUB"),
    (">(", "PROC_SUB"),
    ("$(", "CMD_SUB"),
)
_MAX_BRACE_EXPANSIONS = 64


class SandboxSyntaxError(ValueError):
    """Raised when a shell command cannot be safely parsed under sandbox mode."""


@dataclass(frozen=True)
class WordSegment:
    """Single quoted or unquoted slice of a shell word."""

    text: str
    quote: Optional[str] = None


@dataclass(frozen=True)
class ShellToken:
    """Token produced by the sandbox shell lexer."""

    kind: str
    raw: str
    segments: tuple[WordSegment, ...] = ()

    @property
    def text(self) -> str:
        """Return joined segment text for WORD tokens or raw text otherwise."""
        if self.segments:
            return "".join(seg.text for seg in self.segments)
        return self.raw


@dataclass
class SimpleCommand:
    """Single simple command parsed from a shell token stream."""

    assignments: list[tuple[str, ShellToken]] = field(default_factory=list)
    words: list[ShellToken] = field(default_factory=list)
    redirects: list[tuple[str, ShellToken]] = field(default_factory=list)
    separator: str = ""
    opens_subshell: int = 0
    closes_subshell: int = 0


def _decode_single_ansi_escape(text: str, idx: int) -> tuple[str, int]:
    """Decode one backslash escape starting at ``idx`` inside an ANSI-C string."""
    nxt = text[idx + 1]
    if nxt in _SIMPLE_ANSI_ESCAPES:
        return _SIMPLE_ANSI_ESCAPES[nxt], idx + 2
    hex_pattern = _HEX_ESCAPE_PATTERNS.get(nxt)
    if hex_pattern is not None:
        hex_match = hex_pattern.match(text[idx + 2:])
        if not hex_match:
            raise SandboxSyntaxError("malformed hex/unicode escape in ANSI-C string")
        return chr(int(hex_match.group(0), 16)), idx + 2 + len(hex_match.group(0))
    if nxt in "01234567":
        oct_match = _OCTAL_ESCAPE_PATTERN.match(text[idx + 1:])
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


def _read_ansi_c_segment(command: str, idx: int) -> tuple[WordSegment, int]:
    """Scan an ANSI-C ``$'...'`` quoted segment starting at ``idx``."""
    idx += 2
    length = len(command)
    buf: list[str] = []
    while idx < length:
        ch = command[idx]
        if ch == "'":
            return WordSegment(_decode_ansi_c_escapes("".join(buf)), "$'"), idx + 1
        if ch == "\\" and idx + 1 < length:
            buf.append(ch)
            buf.append(command[idx + 1])
            idx += 2
            continue
        buf.append(ch)
        idx += 1
    raise SandboxSyntaxError("unterminated ANSI-C quoted string")


def _consume_double_quote_escape(command: str, idx: int) -> Optional[tuple[str, int]]:
    """Consume a double-quoted backslash escape when the next character is escapable."""
    if command[idx] != "\\" or idx + 1 >= len(command):
        return None
    nxt = command[idx + 1]
    if nxt not in {'"', "\\", "$", "`", "\n"}:
        return None
    if nxt == "\n":
        return "", idx + 2
    escaped = f"\\{nxt}" if nxt in {"$", "`"} else nxt
    return escaped, idx + 2


def _read_quoted_segment(command: str, idx: int, quote: str) -> tuple[WordSegment, int]:
    """Scan a single-quoted, double-quoted, or ANSI-C-quoted segment."""
    if quote == "$'":
        return _read_ansi_c_segment(command, idx)
    idx += 1
    length = len(command)
    buf: list[str] = []
    while idx < length:
        esc = _consume_double_quote_escape(command, idx) if quote == '"' else None
        if esc is not None:
            text_part, idx = esc
            buf.append(text_part)
            continue
        ch = command[idx]
        if ch == quote:
            return WordSegment("".join(buf), quote), idx + 1
        buf.append(ch)
        idx += 1
    raise SandboxSyntaxError(f"unterminated {quote} quote")


def _try_read_fd_redir(command: str, idx: int) -> Optional[tuple[ShellToken, int]]:
    """Read an FD-prefixed redirection such as ``2>``, ``1>&2``, or ``>&2``."""
    rest = command[idx:]
    fd_match = _FD_REDIR_PATTERN.match(rest)
    if fd_match:
        op = fd_match.group(0)
        after = idx + len(op)
    elif rest.startswith((">&", "<&")):
        op = rest[:2]
        after = idx + 2
    else:
        return None

    if op.endswith((">&", "<&")):
        dup = _FD_DUP_TARGET_PATTERN.match(command[after:])
        if dup:
            return ShellToken("REDIR_FD", op + dup.group(1)), after + len(dup.group(1))
    return ShellToken("REDIR", op), after


def _try_read_operator(command: str, idx: int) -> Optional[tuple[ShellToken, int]]:
    """Read a shell control or redirection operator starting at ``idx``."""
    fd_tok = _try_read_fd_redir(command, idx)
    if fd_tok is not None:
        return fd_tok
    rest = command[idx:]
    for op, kind in _MULTI_CHAR_OPS:
        if rest.startswith(op):
            return ShellToken(kind, op), idx + len(op)
    ch = command[idx]
    if ch in {"<", ">"}:
        return ShellToken("REDIR", ch), idx + 1
    if ch in {"|", "&", ";", "(", ")", "\n", "\r"}:
        return ShellToken("OP", ch), idx + 1
    return None


def _reject_disallowed_operator(tok: ShellToken) -> None:
    """Raise ``SandboxSyntaxError`` when ``tok`` is process or command substitution."""
    if tok.kind == "PROC_SUB":
        raise SandboxSyntaxError("process substitution is not allowed in sandbox mode")
    if tok.kind == "CMD_SUB":
        raise SandboxSyntaxError("command substitution is not allowed in sandbox mode")


def _consume_unquoted_escape(command: str, idx: int) -> tuple[str, int]:
    """Consume one backslash escape outside quotes on POSIX shells."""
    nxt = command[idx + 1]
    if nxt == "\n":
        return "", idx + 2
    return (f"\\{nxt}" if nxt in {"$", "`"} else nxt), idx + 2


def _quote_kind_at(ch: str, nxt: str) -> str:
    """Return opening quote delimiter (``$'``, ``'``, ``"``) or empty string."""
    if ch == "$" and nxt == "'":
        return "$'"
    return ch if ch in {"'", '"'} else ""


def _consume_word_piece(
    command: str,
    idx: int,
    *,
    is_windows: bool,
) -> tuple[Optional[WordSegment], Optional[str], int]:
    """Consume one quoted segment, backslash escape, or raw character inside a word."""
    ch = command[idx]
    nxt = command[idx + 1] if idx + 1 < len(command) else ""
    if ch == "`" or (ch == "$" and nxt == "("):
        raise SandboxSyntaxError("command substitution is not allowed in sandbox mode")
    quote_kind = _quote_kind_at(ch, nxt)
    if quote_kind:
        seg, next_idx = _read_quoted_segment(command, idx, quote_kind)
        return seg, None, next_idx
    if ch == "\\" and not is_windows and nxt:
        escaped, next_idx = _consume_unquoted_escape(command, idx)
        return None, escaped, next_idx
    if ch == "^" and is_windows and nxt:
        return None, nxt, idx + 2
    return None, ch, idx + 1


def _read_word_token(command: str, idx: int, *, is_windows: bool) -> tuple[ShellToken, int]:
    """Read one shell word composed of adjacent quoted and unquoted segments."""
    length = len(command)
    start = idx
    segments: list[WordSegment] = []
    unquoted_buf: list[str] = []

    while idx < length and command[idx] not in _WORD_DELIMITERS:
        quoted_seg, unquoted_part, idx = _consume_word_piece(command, idx, is_windows=is_windows)
        if quoted_seg is not None:
            if unquoted_buf:
                segments.append(WordSegment("".join(unquoted_buf), None))
                unquoted_buf.clear()
            segments.append(quoted_seg)
        elif unquoted_part:
            unquoted_buf.append(unquoted_part)

    if unquoted_buf:
        segments.append(WordSegment("".join(unquoted_buf), None))
    return ShellToken("WORD", command[start:idx], tuple(segments)), idx


def tokenize_shell(command: str, *, is_windows: bool) -> list[ShellToken]:
    """Tokenize a shell command string while preserving quoting context."""
    tokens: list[ShellToken] = []
    idx = 0
    length = len(command)
    while idx < length:
        ch = command[idx]
        if ch in {" ", "\t"}:
            idx += 1
            continue
        if ch == "#" and (not tokens or tokens[-1].kind == "OP"):
            nl = command.find("\n", idx)
            idx = length if nl == -1 else nl
            continue
        op_res = _try_read_operator(command, idx)
        if op_res is not None:
            tok, idx = op_res
            _reject_disallowed_operator(tok)
            tokens.append(tok)
            continue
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
        if text[idx] == "`" or text[idx:idx + 2] == "$(":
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
    if var_name in _UNVERIFIABLE_VARS:
        raise SandboxSyntaxError(f"${var_name} cannot be verified inside sandbox")
    if var_name in shell_vars:
        return shell_vars[var_name]
    return env.get(var_name, "")


def _consume_var_reference(
    text: str,
    idx: int,
    shell_vars: Mapping[str, str],
    env: Mapping[str, str],
    current_cwd: pathlib.Path,
) -> tuple[str, int, bool]:
    """Consume one ``$VAR`` or ``${VAR}`` reference starting at ``idx``."""
    nxt = text[idx + 1]
    if nxt == "{":
        close = text.find("}", idx + 2)
        if close == -1:
            raise SandboxSyntaxError("unterminated parameter expansion")
        inner = text[idx + 2:close]
        if not _SIMPLE_VAR_NAME_PATTERN.match(inner):
            raise SandboxSyntaxError(f"complex parameter expansion ${{{inner}}} is not allowed in sandbox")
        return _lookup_var(inner, shell_vars, env, current_cwd), close + 1, True
    name_match = _LEADING_VAR_NAME_PATTERN.match(text[idx + 1:])
    if name_match:
        var_name = name_match.group(0)
        return _lookup_var(var_name, shell_vars, env, current_cwd), idx + 1 + len(var_name), True
    return "$", idx + 1, False


def _flush_literal_buf(parts: list[tuple[str, bool]], literal_buf: list[str]) -> None:
    """Append accumulated literal text to ``parts`` and clear ``literal_buf``."""
    if literal_buf:
        parts.append(("".join(literal_buf), False))
        literal_buf.clear()


def _expand_segment_parts(
    text: str,
    shell_vars: Mapping[str, str],
    env: Mapping[str, str],
    current_cwd: pathlib.Path,
) -> list[tuple[str, bool]]:
    """Expand plain ``$VAR`` / ``${VAR}`` references, tagging pieces produced by expansion."""
    if _has_unescaped_substitution(text):
        raise SandboxSyntaxError("command substitution is not allowed in sandbox mode")
    parts: list[tuple[str, bool]] = []
    literal_buf: list[str] = []
    idx = 0
    length = len(text)
    while idx < length:
        nxt = text[idx + 1] if idx + 1 < length else ""
        if text[idx] == "\\" and nxt in {"$", "`"}:
            literal_buf.append(nxt)
            idx += 2
            continue
        if text[idx] == "$" and nxt:
            val, idx, is_var = _consume_var_reference(text, idx, shell_vars, env, current_cwd)
            if is_var:
                _flush_literal_buf(parts, literal_buf)
                parts.append((val, True))
            else:
                literal_buf.append(val)
            continue
        literal_buf.append(text[idx])
        idx += 1
    _flush_literal_buf(parts, literal_buf)
    return parts


def _expand_variables_in_segment(
    text: str,
    shell_vars: Mapping[str, str],
    env: Mapping[str, str],
    current_cwd: pathlib.Path,
) -> str:
    """Expand plain ``$VAR`` / ``${VAR}`` references into a single string."""
    return "".join(chunk for chunk, _ in _expand_segment_parts(text, shell_vars, env, current_cwd))


def _expand_braces(text: str) -> list[str]:
    """Expand bounded comma brace expressions such as ``/etc/{passwd,shadow}``."""
    match = _BRACE_GROUP_PATTERN.search(text)
    if not match:
        return [text]
    prefix = text[:match.start()]
    suffix = text[match.end():]
    results: list[str] = []
    for part in match.group(1).split(","):
        for expanded in _expand_braces(prefix + part + suffix):
            results.append(expanded)
            if len(results) > _MAX_BRACE_EXPANSIONS:
                raise SandboxSyntaxError("brace expansion exceeds sandbox limit")
    return results


def _split_unquoted_var_value(
    chunk: str,
    fields: list[list[tuple[str, bool]]],
    current: list[tuple[str, bool]],
    has_word: bool,
) -> tuple[list[tuple[str, bool]], bool]:
    """Split an unquoted variable expansion value on default IFS whitespace."""
    for sub in _IFS_WHITESPACE_SPLIT_PATTERN.split(chunk):
        if not sub:
            continue
        if sub[0] in {" ", "\t", "\n"}:
            if current or has_word:
                fields.append(current)
                current = []
                has_word = False
            continue
        current.append((sub, True))
        has_word = True
    return current, has_word


def _finalize_field_pieces(pieces: list[tuple[str, bool]]) -> list[str]:
    """Join one field's pieces and apply bounded brace expansion when unquoted braces exist."""
    has_unquoted_brace = any(unquoted and "{" in val and "," in val for val, unquoted in pieces)
    joined = "".join(val for val, _ in pieces)
    return _expand_braces(joined) if has_unquoted_brace else [joined]


def _append_unquoted_segment(
    seg_parts: list[tuple[str, bool]],
    fields: list[list[tuple[str, bool]]],
    current: list[tuple[str, bool]],
    has_word: bool,
) -> tuple[list[tuple[str, bool]], bool]:
    """Append unquoted literal and variable-expanded parts into field-split accumulators."""
    for chunk, from_var in seg_parts:
        if from_var:
            current, has_word = _split_unquoted_var_value(chunk, fields, current, has_word)
        elif chunk:
            current.append((chunk, True))
            has_word = True
    return current, has_word


def expand_token_fields(
    token: ShellToken,
    shell_vars: Mapping[str, str],
    env: Mapping[str, str],
    current_cwd: pathlib.Path,
) -> list[list[str]]:
    """Expand a word token with POSIX whitespace field splitting for unquoted variables."""
    fields: list[list[tuple[str, bool]]] = []
    current: list[tuple[str, bool]] = []
    has_word = False

    for seg in token.segments:
        if seg.quote in {"'", "$'"}:
            current.append((seg.text, False))
            has_word = True
            continue
        if seg.quote == '"':
            expanded = _expand_variables_in_segment(seg.text, shell_vars, env, current_cwd)
            current.append((expanded, False))
            has_word = True
            continue
        seg_parts = _expand_segment_parts(seg.text, shell_vars, env, current_cwd)
        current, has_word = _append_unquoted_segment(seg_parts, fields, current, has_word)

    if current or has_word:
        fields.append(current)
    return [_finalize_field_pieces(field_pieces) for field_pieces in fields]


def expand_token_values(
    token: ShellToken,
    shell_vars: Mapping[str, str],
    env: Mapping[str, str],
    current_cwd: pathlib.Path,
) -> list[str]:
    """Evaluate a word token without field splitting (for assignments and herestrings)."""
    pieces: list[tuple[str, bool]] = []
    for seg in token.segments:
        if seg.quote in {"'", "$'"}:
            pieces.append((seg.text, False))
        else:
            expanded = _expand_variables_in_segment(seg.text, shell_vars, env, current_cwd)
            pieces.append((expanded, seg.quote is None))
    return _finalize_field_pieces(pieces)


def _has_content(cmd: SimpleCommand) -> bool:
    """Return True if ``cmd`` holds any words, redirects, assignments, or subshell markers."""
    return bool(cmd.words or cmd.redirects or cmd.assignments or cmd.opens_subshell or cmd.closes_subshell)


def _apply_op_token(
    tok: ShellToken,
    cur: SimpleCommand,
    commands: list[SimpleCommand],
) -> SimpleCommand:
    """Handle one control/subshell operator token while splitting commands."""
    if tok.raw == "(":
        if cur.words or cur.redirects or cur.assignments:
            commands.append(cur)
            cur = SimpleCommand()
        cur.opens_subshell += 1
        return cur
    if tok.raw == ")":
        cur.closes_subshell += 1
    else:
        cur.separator = tok.raw
    commands.append(cur)
    return SimpleCommand()


def _append_word_or_assignment(cur: SimpleCommand, tok: ShellToken) -> None:
    """Classify a leading unquoted ``NAME=VAL`` token as an assignment or plain word."""
    has_unquoted_head = bool(tok.segments) and tok.segments[0].quote is None
    if not cur.words and has_unquoted_head and "=" in tok.segments[0].text:
        assign = _ASSIGNMENT_PATTERN.match(tok.text)
        if assign:
            cur.assignments.append((assign.group(1), tok))
            return
    cur.words.append(tok)


def split_commands(tokens: list[ShellToken]) -> list[SimpleCommand]:
    """Group shell tokens into a linear sequence of simple commands."""
    commands: list[SimpleCommand] = []
    cur = SimpleCommand()
    idx = 0
    total = len(tokens)
    while idx < total:
        tok = tokens[idx]
        if tok.kind == "OP":
            cur = _apply_op_token(tok, cur, commands)
            idx += 1
            continue
        if tok.kind == "REDIR_FD":
            idx += 1
            continue
        if tok.kind in {"REDIR", "HEREDOC", "HERESTRING"}:
            if idx + 1 >= total or tokens[idx + 1].kind != "WORD":
                raise SandboxSyntaxError(f"redirection {tok.raw} missing target")
            cur.redirects.append((tok.raw, tokens[idx + 1]))
            idx += 2
            continue
        _append_word_or_assignment(cur, tok)
        idx += 1
    if _has_content(cur):
        commands.append(cur)
    return commands
