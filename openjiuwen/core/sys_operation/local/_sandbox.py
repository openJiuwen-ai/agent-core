# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Shared fail-closed sandbox helpers for local shell and code operations."""

from __future__ import annotations

import fnmatch
import os
import pathlib
import posixpath
import re
from dataclasses import dataclass
from typing import Any, Mapping, Optional

from openjiuwen.core.sys_operation.local._sandbox_commands import (
    ENV_MUTATION_COMMANDS,
    NESTED_SHELL_NAMES,
    CommandHead,
    extract_nested_script,
    has_positional_shell_script,
    is_direct_script_command,
    is_path_like_command,
    is_protected_env_name,
    is_python_exec_command,
    is_stdin_interpreter,
    unwrap_command_head,
    validate_env_mutation_command,
    validate_interpreter_script_args,
)
from openjiuwen.core.sys_operation.local._shell_lexer import (
    SandboxSyntaxError,
    ShellToken,
    SimpleCommand,
    expand_token_fields,
    expand_token_values,
    split_commands,
    tokenize_shell,
)

_QUOTED_WINDOWS_PATH_PATTERN = re.compile(r"(?P<quote>['\"])(?P<path>[A-Za-z]:\\[^'\"]+)(?P=quote)")
_UNQUOTED_WINDOWS_PATH_PATTERN = re.compile(r"(?<![\w/])(?P<path>[A-Za-z]:\\[^\s|&;<>]+)")
_WINDOWS_DRIVE_PREFIX = re.compile(r"^[A-Za-z]:[\\/]")
_WINDOWS_UNC_PREFIX = re.compile(r"^\\\\[^\\]+\\[^\\]+")
_WINDOWS_CMD_VAR_PATTERN = re.compile(r"%[^%\s\r\n]+%")
_WINDOWS_BATCH_ARG_PATTERN = re.compile(r"%~[A-Za-z$]*[0-9*]")
_WINDOWS_DELAYED_VAR_PATTERN = re.compile(r"![A-Za-z_][A-Za-z0-9_()]*!")
_WINDOWS_PS_SCOPED_VAR_PATTERN = re.compile(
    r"(?i)\$(?:env|global|script|local|private):[A-Za-z_][A-Za-z0-9_]*"
)
_UNIX_ABS_PATH_PATTERN = re.compile(r"(?:^|[\s\"'(=,<>])(/[A-Za-z0-9_.-][^\s\"'|&;()*?<>]*)")
_EMBEDDED_UNIX_ABS_PATTERN = re.compile(r"(?:^|[\s\"'(=,<>]|file://)(/[A-Za-z0-9_.-][^\s\"'|&;()<>]*)")
_EMBEDDED_QUOTED_ROOT_PATTERN = re.compile(r"(['\"])(/|\.{2})\1")
_EMBEDDED_CHUNK_PATTERN = re.compile(r"[^\s\"'(=,<>|&;()]+")
_PATH_SEP_PATTERN = re.compile(r"[/\\]")
_MULTI_SLASH_PATTERN = re.compile(r"/+")

_STDIN_REDIRECT_OPS = frozenset({"<<<", "<<", "<<-", "<"})
_CD_COMMAND_NAMES = frozenset({"cd", "chdir", "set-location"})
_SOURCING_COMMAND_NAMES = frozenset({"source", "."})
_FORBIDDEN_VIRTUAL_ROOTS = ("/proc", "/sys")
_GLOB_CHARS = frozenset({"*", "?", "["})
_DEFAULT_IFS_CHARS = frozenset({" ", "\t", "\n"})
_MAX_CWD_STATES = 16
_MAX_NESTED_DEPTH = 4
_MAX_GLOB_CHECKS = 256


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
    python_cmds: Optional[list[str]] = None


def is_within(path: pathlib.Path, root: pathlib.Path) -> bool:
    """Return True when ``path`` is equal to or nested under ``root``."""
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _is_within_any(path: pathlib.Path, roots: list[pathlib.Path]) -> bool:
    """Return True when ``path`` falls within any configured sandbox root."""
    return any(is_within(path, root) for root in roots)


def is_sandbox_restricted(run_config: Any) -> bool:
    """Return whether ``restrict_to_sandbox`` is enabled on ``run_config``."""
    return bool(getattr(run_config, "restrict_to_sandbox", False))


def get_sandbox_roots(run_config: Any) -> Optional[list[pathlib.Path]]:
    """Return resolved sandbox roots when ``restrict_to_sandbox`` is active, else None."""
    if not is_sandbox_restricted(run_config):
        return None
    from openjiuwen.core.sys_operation.cwd import get_cwd, get_project_root, get_workspace

    configured = getattr(run_config, "sandbox_root", None)
    raw_roots = list(configured) if configured else [p for p in (get_workspace(), get_project_root(), get_cwd()) if p]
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
    if not _is_within_any(cwd_resolved, roots):
        return f"{label} {actual_cwd} is outside sandbox {[str(r) for r in roots]}"
    return None


def _is_forbidden_virtual_path(raw: str) -> bool:
    """Return True if ``raw`` resolves to ``/proc`` or ``/sys`` after POSIX normalization."""
    collapsed = _MULTI_SLASH_PATTERN.sub("/", raw)
    normalized = posixpath.normpath(collapsed)
    return any(normalized == pfx or normalized.startswith(pfx + "/") for pfx in _FORBIDDEN_VIRTUAL_ROOTS)


def _has_overridden_path(env: Mapping[str, str], *, is_windows: bool) -> bool:
    """Return True when ``env`` overrides the host process ``PATH``."""
    host_path = os.environ.get("PATH")
    for key, value in env.items():
        is_path_key = key.upper() == "PATH" if is_windows else key == "PATH"
        if is_path_key and value != host_path:
            return True
    return False


def _is_safe_dev_null(raw: str) -> bool:
    """Return True only for an exact ``/dev/null`` path without traversal."""
    return raw == "/dev/null"


def _has_custom_ifs(value: str) -> bool:
    """Return True when ``value`` contains non-whitespace IFS delimiters."""
    return any(ch not in _DEFAULT_IFS_CHARS for ch in value)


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


def _expand_tilde_strict(raw_path: str) -> pathlib.Path:
    """Expand ``~`` / ``~user``; fail closed if expansion cannot resolve."""
    expanded = os.path.expanduser(raw_path)
    if expanded.startswith("~"):
        raise SandboxSyntaxError(f"cannot resolve home directory reference {raw_path}")
    return pathlib.Path(expanded)


def _split_absolute_glob(raw_path: str) -> tuple[pathlib.Path, str]:
    """Split an absolute glob path into its deepest static anchor and relative pattern."""
    path = pathlib.Path(raw_path)
    parts = path.parts
    first_glob = next(
        (idx for idx, part in enumerate(parts) if any(ch in part for ch in _GLOB_CHARS)),
        len(parts),
    )
    if first_glob <= 0:
        return pathlib.Path(path.anchor or "/"), raw_path.lstrip("/\\")
    anchor = pathlib.Path(*parts[:first_glob])
    rel_pattern = "/".join(parts[first_glob:])
    return anchor, rel_pattern


def _iter_glob_strict(base: pathlib.Path, segments: list[str], budget: list[int]) -> list[pathlib.Path]:
    """Expand ``segments`` under ``base`` using ``os.scandir`` without swallowing ``OSError``."""
    if not segments:
        return [base]
    head, tail = segments[0], segments[1:]
    if not head or head == ".":
        return _iter_glob_strict(base, tail, budget)
    if head == "..":
        return _iter_glob_strict(base / "..", tail, budget)
    if not any(ch in head for ch in _GLOB_CHARS):
        out: list[pathlib.Path] = []
        with os.scandir(base) as entries:
            for entry in entries:
                if entry.name != head:
                    continue
                child = pathlib.Path(entry.path)
                is_link = entry.is_symlink()
                if is_link:
                    out.append(child)
                if tail and (is_link or entry.is_dir(follow_symlinks=True)):
                    out.extend(_iter_glob_strict(child, tail, budget))
                elif not tail and not is_link:
                    out.append(child)
                break
        return out

    matches: list[pathlib.Path] = []
    if head == "**":
        matches.extend(_iter_glob_strict(base, tail, budget))
        with os.scandir(base) as entries:
            for entry in entries:
                budget[0] += 1
                if budget[0] > _MAX_GLOB_CHECKS:
                    raise OverflowError("glob limit exceeded")
                entry_path = pathlib.Path(entry.path)
                if entry.is_symlink():
                    matches.append(entry_path)
                elif entry.is_dir(follow_symlinks=False):
                    matches.extend(_iter_glob_strict(entry_path, segments, budget))
                elif not tail:
                    matches.append(entry_path)
        return matches

    with os.scandir(base) as entries:
        for entry in entries:
            if not fnmatch.fnmatchcase(entry.name, head):
                continue
            budget[0] += 1
            if budget[0] > _MAX_GLOB_CHECKS:
                raise OverflowError("glob limit exceeded")
            entry_path = pathlib.Path(entry.path)
            if entry.is_symlink():
                matches.append(entry_path)
            if tail:
                if entry.is_dir(follow_symlinks=True):
                    matches.extend(_iter_glob_strict(entry_path, tail, budget))
            else:
                matches.append(entry_path)
    return matches


def _check_glob_symlinks(
    raw_path: str,
    current_cwd: pathlib.Path,
    roots: list[pathlib.Path],
) -> Optional[str]:
    """Reject globs (relative or absolute) that escape the sandbox or fail verification."""
    if not any(ch in raw_path for ch in _GLOB_CHARS):
        return None
    if os.path.isabs(raw_path):
        search_base, pattern = _split_absolute_glob(raw_path)
        if not _is_within_any(search_base.resolve(strict=False), roots):
            return f"glob pattern {raw_path} resolves outside sandbox {[str(r) for r in roots]}"
    else:
        search_base, pattern = current_cwd, raw_path
    if not pattern:
        return None
    if not search_base.is_symlink() and not search_base.exists():
        return None
    segments = [seg for seg in pattern.split("/") if seg]
    budget = [0]
    try:
        matched_paths = _iter_glob_strict(search_base, segments, budget)
    except OverflowError:
        return (
            f"glob pattern {raw_path} exceeds sandbox verification limit "
            f"({_MAX_GLOB_CHECKS} matches)"
        )
    except (OSError, ValueError):
        return f"cannot verify glob pattern {raw_path} inside sandbox"

    for matched in matched_paths:
        if not _is_within_any(matched.resolve(strict=False), roots):
            return f"glob pattern {raw_path} resolves outside sandbox {[str(r) for r in roots]}"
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


def _check_windows_drive_or_unc(
    raw_path: str,
    roots: list[pathlib.Path],
    *,
    is_windows: bool,
) -> Optional[str]:
    """Validate Windows drive/UNC paths; reject them unconditionally on POSIX."""
    if is_windows and _is_within_any(pathlib.Path(raw_path).resolve(strict=False), roots):
        return None
    return f"command references path {raw_path} outside sandbox {[str(r) for r in roots]}"


def _is_restricted_raw_path(raw_path: str, *, is_windows: bool) -> bool:
    """Return True if ``raw_path`` contains NUL bytes or targets virtual POSIX paths."""
    return "\x00" in raw_path or (not is_windows and _is_forbidden_virtual_path(raw_path))


def _is_skippable_raw_path(raw_path: str, *, is_windows: bool, allow_dev_null: bool) -> bool:
    """Return True when ``raw_path`` is empty or an explicitly allowed ``/dev/null``."""
    return not raw_path or (not is_windows and allow_dev_null and _is_safe_dev_null(raw_path))


def _is_windows_abs_raw_path(raw_path: str) -> bool:
    """Return True when ``raw_path`` starts with a Windows drive letter or UNC share."""
    return bool(_WINDOWS_DRIVE_PREFIX.match(raw_path) or _WINDOWS_UNC_PREFIX.match(raw_path))


def _has_windows_env_expansion(text: str) -> bool:
    """Return True when ``text`` uses cmd/PowerShell env syntax that cannot be statically bounded."""
    if _WINDOWS_CMD_VAR_PATTERN.search(text) or _WINDOWS_BATCH_ARG_PATTERN.search(text):
        return True
    return bool(
        _WINDOWS_DELAYED_VAR_PATTERN.search(text) or _WINDOWS_PS_SCOPED_VAR_PATTERN.search(text)
    )


def _check_raw_path_preconditions(raw_path: str, roots: list[pathlib.Path], *, is_windows: bool) -> Optional[str]:
    """Reject Windows env expansions, NUL/virtual paths, and disallowed drive/UNC paths."""
    if is_windows and _has_windows_env_expansion(raw_path):
        return f"Windows variable expansion in {raw_path!r} cannot be verified inside sandbox"
    if _is_restricted_raw_path(raw_path, is_windows=is_windows):
        return f"command references restricted path {raw_path!r} outside sandbox {[str(r) for r in roots]}"
    if _is_windows_abs_raw_path(raw_path):
        return _check_windows_drive_or_unc(raw_path, roots, is_windows=is_windows)
    return None


def _validate_resolved_path(
    raw_path: str,
    resolved: pathlib.Path,
    roots: list[pathlib.Path],
    *,
    is_windows: bool,
) -> Optional[str]:
    """Validate a resolved path against virtual-fs restrictions and sandbox roots."""
    if not is_windows and _is_forbidden_virtual_path(str(resolved)):
        return f"command references restricted path {raw_path!r} outside sandbox {[str(r) for r in roots]}"
    if not _is_within_any(resolved, roots):
        return f"command references path {raw_path} outside sandbox {[str(r) for r in roots]}"
    return None


def _validate_path_value(
    raw_path: str,
    current_cwd: pathlib.Path,
    roots: list[pathlib.Path],
    *,
    is_windows: bool,
    allow_dev_null: bool = True,
) -> Optional[str]:
    """Validate a single candidate path string against ``roots``."""
    if _is_skippable_raw_path(raw_path, is_windows=is_windows, allow_dev_null=allow_dev_null):
        return None
    pre_err = _check_raw_path_preconditions(raw_path, roots, is_windows=is_windows)
    if pre_err:
        return pre_err
    resolved = _resolve_candidate_path(raw_path, current_cwd, is_windows=is_windows)
    resolved_err = _validate_resolved_path(raw_path, resolved, roots, is_windows=is_windows)
    if resolved_err:
        return resolved_err
    normalized_sep = raw_path.replace("\\", "/") if is_windows else raw_path
    return _check_glob_symlinks(normalized_sep, current_cwd, roots)


def _extract_embedded_dotdot_paths(text: str) -> list[str]:
    """Extract path-like chunks containing a ``..`` component without regex backtracking."""
    matches: list[str] = []
    for chunk in _EMBEDDED_CHUNK_PATTERN.findall(text):
        if ("/" in chunk or "\\" in chunk) and ".." in _PATH_SEP_PATTERN.split(chunk):
            matches.append(chunk)
    return matches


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
        *_extract_embedded_dotdot_paths(text),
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
        if is_path_like_command(value):
            return _validate_path_value(value, current_cwd, roots, is_windows=is_windows, allow_dev_null=False)
        return None

    target = _extract_attached_flag_path(value)
    checked_value = target if target is not None else value
    err = _validate_path_value(checked_value, current_cwd, roots, is_windows=is_windows)
    if err:
        return err
    return _validate_embedded_paths(checked_value, current_cwd, roots, is_windows=is_windows)


def _extract_cd_operands(args: list[str]) -> list[str]:
    """Strip leading ``cd`` flags and return positional directory operands."""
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
    return operands


def _resolve_cd_target(
    args: list[str],
    current_cwd: pathlib.Path,
    roots: list[pathlib.Path],
    *,
    is_windows: bool,
) -> tuple[Optional[pathlib.Path], Optional[str]]:
    """Resolve a ``cd`` / ``pushd`` target directory and verify it stays inside ``roots``."""
    operands = _extract_cd_operands(args)
    if not operands:
        home = pathlib.Path.home().resolve(strict=False)
        if not _is_within_any(home, roots):
            return None, f"cd target {home} is outside sandbox {[str(r) for r in roots]}"
        return home, None

    target_raw = operands[0]
    if target_raw == "-":
        return None, "cd - is not allowed inside sandbox"
    err = _validate_path_value(target_raw, current_cwd, roots, is_windows=is_windows, allow_dev_null=False)
    if err:
        return None, err
    return _resolve_candidate_path(target_raw, current_cwd, is_windows=is_windows), None


def _apply_popd(ctx: _ShellEvalContext) -> Optional[str]:
    """Apply ``popd`` against ``ctx.dir_stack`` and validate the target root."""
    if not ctx.dir_stack:
        return "popd with empty directory stack is not allowed in sandbox"
    popped = ctx.dir_stack.pop()
    if not _is_within_any(popped, ctx.roots):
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
        return None
    combined = ctx.possible_cwds | next_cwds
    if len(combined) > _MAX_CWD_STATES:
        return "shell directory state complexity exceeds sandbox limit"
    ctx.possible_cwds = combined
    return None


def _validate_single_assignment(
    var_name: str,
    assign_tok: ShellToken,
    local_vars: dict[str, str],
    ctx: _ShellEvalContext,
) -> Optional[str]:
    """Validate one ``NAME=VALUE`` assignment across all tracked CWDs."""
    for cwd_item in ctx.possible_cwds:
        for candidate in expand_token_values(assign_tok, local_vars, ctx.env, cwd_item):
            rhs = candidate.split("=", 1)[1] if "=" in candidate else ""
            if var_name == "IFS" and _has_custom_ifs(rhs):
                raise SandboxSyntaxError("custom IFS value cannot be verified inside sandbox")
            if var_name != "IFS" and is_protected_env_name(var_name):
                raise SandboxSyntaxError(f"overriding {var_name} is not allowed inside sandbox")
            err = _validate_word_value(rhs, cwd_item, ctx.roots, is_windows=ctx.is_windows, is_command_name=False)
            if err:
                return err
            local_vars[var_name] = rhs
    return None


def _validate_assignments(
    cmd: SimpleCommand,
    ctx: _ShellEvalContext,
) -> tuple[dict[str, str], Optional[str]]:
    """Validate leading ``NAME=VALUE`` assignments for one simple command."""
    local_vars = dict(ctx.shell_vars)
    for var_name, assign_tok in cmd.assignments:
        err = _validate_single_assignment(var_name, assign_tok, local_vars, ctx)
        if err:
            return local_vars, err
    if not cmd.words:
        ctx.shell_vars.update(local_vars)
    return local_vars, None


def _validate_single_redirect(
    op: str,
    target_tok: ShellToken,
    local_vars: Mapping[str, str],
    ctx: _ShellEvalContext,
) -> Optional[str]:
    """Validate one redirection target across all tracked CWDs."""
    for cwd_item in ctx.possible_cwds:
        if op == "<<<":
            expand_token_values(target_tok, local_vars, ctx.env, cwd_item)
            continue
        field_groups = expand_token_fields(target_tok, local_vars, ctx.env, cwd_item)
        if len(field_groups) != 1:
            raise SandboxSyntaxError("ambiguous or empty redirection target in sandbox")
        for candidate in field_groups[0]:
            err = _validate_path_value(candidate, cwd_item, ctx.roots, is_windows=ctx.is_windows)
            if err:
                return err
    return None


def _validate_redirects(
    cmd: SimpleCommand,
    local_vars: Mapping[str, str],
    ctx: _ShellEvalContext,
) -> Optional[str]:
    """Validate all redirection targets for one simple command."""
    for op, target_tok in cmd.redirects:
        if op in {"<<", "<<-"}:
            continue
        err = _validate_single_redirect(op, target_tok, local_vars, ctx)
        if err:
            return err
    return None


def _expand_and_validate_words_for_cwd(
    words: list[ShellToken],
    local_vars: Mapping[str, str],
    cwd_item: pathlib.Path,
    ctx: _ShellEvalContext,
) -> tuple[list[list[str]], Optional[str]]:
    """Expand, field-split, and validate all words of a simple command for one CWD."""
    expanded_fields: list[list[str]] = []
    for word_tok in words:
        expanded_fields.extend(expand_token_fields(word_tok, local_vars, ctx.env, cwd_item))
    for field_idx, candidates in enumerate(expanded_fields):
        for candidate in candidates:
            err = _validate_word_value(
                candidate,
                cwd_item,
                ctx.roots,
                is_windows=ctx.is_windows,
                is_command_name=(field_idx == 0),
            )
            if err:
                return expanded_fields, err
    return expanded_fields, None


def _expand_and_validate_words(
    words: list[ShellToken],
    local_vars: Mapping[str, str],
    ctx: _ShellEvalContext,
) -> tuple[list[list[str]], Optional[str]]:
    """Expand and validate every word token of a simple command across ``ctx.possible_cwds``."""
    first_cwd = next(iter(ctx.possible_cwds))
    first_expanded: list[list[str]] = []
    for cwd_item in ctx.possible_cwds:
        cwd_fields, err = _expand_and_validate_words_for_cwd(words, local_vars, cwd_item, ctx)
        if err:
            return first_expanded, err
        if cwd_item == first_cwd:
            first_expanded = cwd_fields
    return first_expanded, None


def _validate_nested_script(nested_script: str, ctx: _ShellEvalContext) -> Optional[str]:
    """Validate a nested ``sh -c`` / ``bash -lc`` / ``eval`` script across all tracked CWDs."""
    for cwd_item in ctx.possible_cwds:
        nested_err = _validate_command_string(
            nested_script,
            cwd_item,
            ctx.roots,
            is_windows=ctx.is_windows,
            env=ctx.env,
            depth=ctx.depth + 1,
            python_cmds=ctx.python_cmds,
        )
        if nested_err:
            return nested_err
    return None


def _validate_here_string_shell(
    target_tok: ShellToken,
    local_vars: Mapping[str, str],
    ctx: _ShellEvalContext,
) -> Optional[str]:
    """Recursively validate a here-string payload executed by a nested shell."""
    for cwd_item in ctx.possible_cwds:
        for candidate in expand_token_values(target_tok, local_vars, ctx.env, cwd_item):
            err = _validate_command_string(
                candidate,
                cwd_item,
                ctx.roots,
                is_windows=ctx.is_windows,
                env=ctx.env,
                depth=ctx.depth + 1,
                python_cmds=ctx.python_cmds,
            )
            if err:
                return err
    return None


def _validate_stdin_redirects(
    cmd: SimpleCommand,
    cmd_name: str,
    local_vars: Mapping[str, str],
    ctx: _ShellEvalContext,
) -> Optional[str]:
    """Block or recursively validate stdin-fed scripts passed to shells or interpreters."""
    is_shell = cmd_name in NESTED_SHELL_NAMES
    is_interp = is_stdin_interpreter(cmd_name)
    if not is_shell and not is_interp:
        return None
    for op, target_tok in cmd.redirects:
        if op not in _STDIN_REDIRECT_OPS:
            continue
        if is_shell and op == "<<<":
            err = _validate_here_string_shell(target_tok, local_vars, ctx)
            if err:
                return err
            continue
        return f"stdin script redirection ({op}) for {cmd_name} is not allowed inside sandbox"
    return None


def _validate_nested_or_script_command(head: CommandHead, ctx: _ShellEvalContext) -> Optional[str]:
    """Validate direct script execution, nested shells, and interpreter script operands."""
    if is_direct_script_command(head.raw, head.name):
        return f"direct execution of local script/executable {head.raw!r} is not allowed inside sandbox"
    nested_script = extract_nested_script(head.name, head.args)
    if nested_script is not None:
        return _validate_nested_script(nested_script, ctx)
    if head.name in NESTED_SHELL_NAMES and has_positional_shell_script(head.name, head.args):
        return f"executing script file via {head.name} is not allowed inside sandbox"
    err = validate_interpreter_script_args(head.name, head.args)
    if err is None and ctx.python_cmds is not None and is_python_exec_command(head.name, head.args):
        if head.raw and head.raw not in ctx.python_cmds:
            ctx.python_cmds.append(head.raw)
    return err


def _dispatch_validated_command(
    cmd: SimpleCommand,
    head: CommandHead,
    local_vars: Mapping[str, str],
    ctx: _ShellEvalContext,
) -> Optional[str]:
    """Validate stdin redirections, sourcing, env mutations, directory changes, and nested scripts."""
    stdin_err = _validate_stdin_redirects(cmd, head.name, local_vars, ctx)
    if stdin_err:
        return stdin_err
    if head.name in _SOURCING_COMMAND_NAMES:
        return "shell sourcing (source/.) is not allowed inside sandbox"
    if head.name in ENV_MUTATION_COMMANDS:
        return validate_env_mutation_command(head.name, head.args)
    if head.name in _CD_COMMAND_NAMES or head.name in {"pushd", "popd"}:
        return _apply_dir_change(head.name, head.args, ctx, cmd.separator)
    return _validate_nested_or_script_command(head, ctx)


def _validate_simple_command(cmd: SimpleCommand, ctx: _ShellEvalContext) -> Optional[str]:
    """Validate one simple command against all currently possible CWDs."""
    local_vars, err = _validate_assignments(cmd, ctx)
    if err is None:
        err = _validate_redirects(cmd, local_vars, ctx)
    if err or not cmd.words:
        return err

    expanded_words, word_err = _expand_and_validate_words(cmd.words, local_vars, ctx)
    if word_err or not expanded_words:
        return word_err

    head = unwrap_command_head(expanded_words)
    return _dispatch_validated_command(cmd, head, local_vars, ctx)


def _validate_command_list(commands: list[SimpleCommand], ctx: _ShellEvalContext) -> Optional[str]:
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


def _check_command_preconditions(
    command: str,
    env: Mapping[str, str],
    *,
    is_windows: bool,
    depth: int,
) -> Optional[str]:
    """Validate nesting depth, Windows env expansions, and protected environment overrides."""
    if depth > _MAX_NESTED_DEPTH:
        return "nested shell depth exceeds sandbox limit"
    if is_windows and _has_windows_env_expansion(command):
        return "Windows shell variable expansion (%VAR% / !VAR! / $env:) is not allowed inside sandbox"
    if _has_overridden_path(env, is_windows=is_windows):
        return "overriding PATH in environment is not allowed inside sandbox"
    if "IFS" in env and _has_custom_ifs(env["IFS"]):
        return "unsafe or malformed shell syntax: custom IFS environment value cannot be verified inside sandbox"
    return None


def _validate_command_string(
    command: str,
    cwd_resolved: pathlib.Path,
    roots: list[pathlib.Path],
    *,
    is_windows: bool,
    env: Mapping[str, str],
    depth: int = 0,
    python_cmds: Optional[list[str]] = None,
) -> Optional[str]:
    """Parse and validate a shell command string recursively up to ``_MAX_NESTED_DEPTH``."""
    pre_err = _check_command_preconditions(command, env, is_windows=is_windows, depth=depth)
    if pre_err:
        return pre_err
    ctx = _ShellEvalContext(
        possible_cwds={cwd_resolved},
        dir_stack=[],
        shell_vars={},
        roots=roots,
        is_windows=is_windows,
        env=env,
        depth=depth,
        python_cmds=python_cmds,
    )
    try:
        commands = split_commands(tokenize_shell(command, is_windows=is_windows))
        return _validate_command_list(commands, ctx)
    except SandboxSyntaxError as exc:
        return f"unsafe or malformed shell syntax: {exc}"


def check_shell_sandbox(
    command: str,
    actual_cwd: pathlib.Path,
    run_config: Any,
    *,
    is_windows: Optional[bool] = None,
    env: Optional[Mapping[str, str]] = None,
    python_cmds: Optional[list[str]] = None,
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
    return _validate_command_string(
        command,
        cwd_resolved,
        roots,
        is_windows=win_mode,
        env=effective_env,
        python_cmds=python_cmds,
    )
