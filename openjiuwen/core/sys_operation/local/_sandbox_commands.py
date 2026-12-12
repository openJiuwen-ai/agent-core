# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Command-head unwrapping, nested-shell extraction, and interpreter guards for local sandbox."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

from openjiuwen.core.sys_operation.local._code_sandbox import DANGEROUS_CODE_ENV_VARS
from openjiuwen.core.sys_operation.local._shell_lexer import SandboxSyntaxError

_WINDOWS_DRIVE_PREFIX = re.compile(r"^[A-Za-z]:[\\/]")
_VERSIONED_PYTHON_PATTERN = re.compile(r"^python(?:\d+(?:\.\d+)*|w)?$")

_POSIX_SHELL_NAMES = frozenset({"sh", "bash", "dash", "zsh", "ksh", "ash", "csh", "tcsh", "fish"})
_POWERSHELL_SHELL_NAMES = frozenset({"powershell", "pwsh"})
NESTED_SHELL_NAMES = _POSIX_SHELL_NAMES | _POWERSHELL_SHELL_NAMES | frozenset({"cmd"})
_SCRIPT_INTERPRETER_NAMES = frozenset({"node", "perl", "ruby", "php", "lua"})
_STDIN_INTERPRETER_NAMES = _SCRIPT_INTERPRETER_NAMES | frozenset({"python", "python3", "awk", "gawk", "eval"})
_FILE_FLAG_INTERPRETER_NAMES = frozenset({"awk", "gawk"})
_DIRECT_SCRIPT_EXTENSIONS = (".sh", ".bash", ".zsh", ".bat", ".cmd", ".ps1", ".vbs", ".py", ".js")
_SHELL_OPT_WITH_ARG = frozenset({"-o", "+o", "-O", "+O", "--rcfile", "--init-file"})
_POWERSHELL_BLOCKED_FLAGS = frozenset({"-f", "-file", "-e", "-ec", "-enc", "-encodedcommand"})
_POWERSHELL_CMD_FLAGS = frozenset({"-c", "-command"})
_PYTHON_SANDBOX_BYPASS_FLAGS = frozenset({"I", "E", "S"})
_PYTHON_VALUE_FLAGS = frozenset({"-W", "-X", "--check-hash-based-pycs"})
PROTECTED_SANDBOX_ENV_VARS = DANGEROUS_CODE_ENV_VARS | frozenset({"PATH", "IFS", "OPENJIUWEN_SANDBOX_ROOTS"})
ENV_MUTATION_COMMANDS = frozenset({"unset", "export", "declare", "typeset", "local"})

_INTERP_INLINE_FLAGS: dict[str, frozenset[str]] = {
    "node": frozenset({"-e", "--eval", "-p", "--print"}),
    "perl": frozenset({"-e", "-E"}),
    "ruby": frozenset({"-e"}),
    "php": frozenset({"-r"}),
    "lua": frozenset({"-e"}),
}
_INTERP_FILE_FLAGS: dict[str, frozenset[str]] = {
    "node": frozenset({"-r", "--require", "--import", "--loader", "--experimental-loader"}),
    "perl": frozenset({"-M", "-m"}),
    "ruby": frozenset({"-r"}),
    "php": frozenset({"-f", "--file"}),
    "lua": frozenset({"-l"}),
}
_OPTION_WRAPPER_NAMES = frozenset({"command", "builtin", "time"})
_CMD_WRAPPER_NAMES = frozenset({
    "builtin",
    "command",
    "exec",
    "nohup",
    "time",
    "!",
    "{",
    "if",
    "then",
    "elif",
    "else",
    "while",
    "until",
    "do",
})


@dataclass(frozen=True)
class CommandHead:
    """Unwrapped executable head and argument vector of a simple command."""

    raw: str
    name: str
    args: list[str]


def is_path_like_command(value: str) -> bool:
    """Return True when a command token references a filesystem path."""
    return (
        value.startswith(("/", "~"))
        or "/" in value
        or "\\" in value
        or value == ".."
        or bool(_WINDOWS_DRIVE_PREFIX.match(value))
    )


def normalize_cmd_name(raw_cmd: str) -> str:
    """Return lowercase basename of a command token, stripping ``.exe``/``.com`` suffixes."""
    base = raw_cmd.rsplit("/", 1)[-1].rsplit("\\", 1)[-1].lower()
    if base.endswith((".exe", ".com")):
        return base[:-4]
    return base


def _interpreter_family(cmd_name: str) -> Optional[str]:
    """Map an interpreter command name (including versioned python) to its family key."""
    if _VERSIONED_PYTHON_PATTERN.match(cmd_name):
        return "python"
    return cmd_name if cmd_name in _SCRIPT_INTERPRETER_NAMES else None


def is_stdin_interpreter(cmd_name: str) -> bool:
    """Return True when ``cmd_name`` can execute code supplied via stdin."""
    return cmd_name in _STDIN_INTERPRETER_NAMES or _interpreter_family(cmd_name) is not None


def is_direct_script_command(raw_cmd: str, cmd_name: str) -> bool:
    """Return True when a command directly executes a local path or script file."""
    return is_path_like_command(raw_cmd) or cmd_name.endswith(_DIRECT_SCRIPT_EXTENSIONS)


def is_protected_env_name(name: str) -> bool:
    """Return True when ``name`` is a sandbox-critical loader or runtime env variable."""
    return name.upper() in PROTECTED_SANDBOX_ENV_VARS


def _extract_env_unset_target(opt: str, flat_args: list[str]) -> Optional[str]:
    """Extract target variable name from ``env -u`` / ``env --unset`` options."""
    if opt in {"-u", "--unset"}:
        return flat_args.pop(0) if flat_args else ""
    if opt.startswith("--unset="):
        return opt.split("=", 1)[1]
    if opt.startswith("-u") and len(opt) > 2:
        return opt[2:]
    return None


def _skip_env_wrapper_options(flat_args: list[str]) -> None:
    """Pop ``env`` options and assignments while rejecting sandbox env tampering."""
    while flat_args and (flat_args[0].startswith("-") or "=" in flat_args[0]):
        opt = flat_args.pop(0)
        if opt in {"-", "-i", "--ignore-environment"}:
            raise SandboxSyntaxError(f"env {opt} clears sandbox environment and is not allowed inside sandbox")
        if opt in {"-S", "--split-string"} or opt.startswith("--split-string="):
            raise SandboxSyntaxError("env -S/--split-string is not allowed inside sandbox")
        unset_target = _extract_env_unset_target(opt, flat_args)
        if unset_target is not None:
            if is_protected_env_name(unset_target):
                raise SandboxSyntaxError(f"unsetting {unset_target} via env is not allowed inside sandbox")
            continue
        if "=" in opt and is_protected_env_name(opt.split("=", 1)[0]):
            raise SandboxSyntaxError(f"overriding {opt.split('=', 1)[0]} is not allowed inside sandbox")


def _skip_wrapper_options(cmd_name: str, flat_args: list[str]) -> None:
    """Pop option/assignment prefixes accepted by wrappers such as ``env`` or ``builtin``."""
    if cmd_name == "env":
        _skip_env_wrapper_options(flat_args)
        return
    if cmd_name in _OPTION_WRAPPER_NAMES:
        while flat_args and flat_args[0].startswith("-"):
            opt = flat_args.pop(0)
            if opt == "--":
                break


def _is_wrapper_cmd(cmd_name: str) -> bool:
    """Return True when ``cmd_name`` is a shell wrapper or compound-command keyword."""
    return cmd_name in _CMD_WRAPPER_NAMES or cmd_name == "env"


def unwrap_command_head(expanded_words: list[list[str]]) -> CommandHead:
    """Strip shell keyword/wrapper prefixes and return the unwrapped command head."""
    raw_cmd = expanded_words[0][0] if expanded_words and expanded_words[0] else ""
    cmd_name = normalize_cmd_name(raw_cmd)
    flat_args = [item for group in expanded_words[1:] for item in group]
    while flat_args and _is_wrapper_cmd(cmd_name):
        _skip_wrapper_options(cmd_name, flat_args)
        if not flat_args:
            return CommandHead("", "", [])
        raw_cmd = flat_args.pop(0)
        cmd_name = normalize_cmd_name(raw_cmd)
    if flat_args and flat_args[-1] == "}":
        flat_args = flat_args[:-1]
    return CommandHead(raw_cmd, cmd_name, flat_args)


def _is_posix_c_flag(arg: str) -> bool:
    """Return True when ``arg`` is a POSIX shell ``-c`` / ``-lc`` / ``--command`` flag."""
    if arg.startswith("--"):
        return arg == "--command"
    return arg.startswith("-") and "c" in arg[1:]


def _extract_posix_shell_script(cmd_name: str, args: list[str]) -> Optional[str]:
    """Extract inline script text from POSIX shell flags such as ``sh -c`` or ``bash -lc``."""
    idx = 0
    total = len(args)
    while idx < total:
        arg = args[idx]
        if arg == "--" or not arg.startswith(("-", "+")):
            break
        if arg in _SHELL_OPT_WITH_ARG:
            idx += 2
            continue
        if _is_posix_c_flag(arg):
            if idx + 1 >= total:
                raise SandboxSyntaxError(f"{cmd_name} {arg} missing script operand")
            return args[idx + 1]
        idx += 1
    return None


def _extract_windows_shell_script(cmd_name: str, args: list[str]) -> Optional[str]:
    """Extract inline script text from ``cmd /c`` or ``powershell -Command`` invocations."""
    for idx, arg in enumerate(args):
        low = arg.lower()
        if cmd_name == "cmd":
            if low in {"/c", "/k"}:
                if idx + 1 >= len(args):
                    raise SandboxSyntaxError(f"{cmd_name} {arg} missing script operand")
                return " ".join(args[idx + 1:])
            if not arg.startswith("/"):
                break
        elif low in _POWERSHELL_BLOCKED_FLAGS:
            raise SandboxSyntaxError(f"{cmd_name} {arg} script execution is not allowed inside sandbox")
        elif low in _POWERSHELL_CMD_FLAGS:
            if idx + 1 >= len(args):
                raise SandboxSyntaxError(f"{cmd_name} {arg} missing script operand")
            return " ".join(args[idx + 1:])
        elif not arg.startswith("-"):
            break
    return None


def extract_nested_script(cmd_name: str, args: list[str]) -> Optional[str]:
    """Return nested shell script text for ``sh -c`` / ``bash -lc`` / ``cmd /c`` / ``eval``."""
    if cmd_name == "eval":
        return " ".join(args)
    if cmd_name in _POSIX_SHELL_NAMES:
        return _extract_posix_shell_script(cmd_name, args)
    if cmd_name in NESTED_SHELL_NAMES:
        return _extract_windows_shell_script(cmd_name, args)
    return None


def has_positional_shell_script(cmd_name: str, args: list[str]) -> bool:
    """Return True when a nested shell invocation receives a positional script file operand."""
    idx = 0
    total = len(args)
    while idx < total:
        arg = args[idx]
        if arg == "--":
            return idx + 1 < total
        if arg in _SHELL_OPT_WITH_ARG:
            idx += 2
            continue
        is_cmd_opt = cmd_name == "cmd" and arg.startswith("/")
        is_dash_opt = arg.startswith(("-", "+")) and arg != "-"
        if is_cmd_opt or is_dash_opt:
            idx += 1
            continue
        return True
    return False


def _matches_blocked_interp_flag(arg: str, blocked_flags: frozenset[str]) -> bool:
    """Return True when ``arg`` matches a module/file-executing interpreter option."""
    if arg in blocked_flags:
        return True
    for flag in blocked_flags:
        if flag.startswith("--") and arg.startswith(flag + "="):
            return True
        if len(flag) == 2 and arg.startswith(flag):
            return True
    return False


def _validate_awk_file_flags(cmd_name: str, args: list[str]) -> Optional[str]:
    """Block ``awk`` / ``gawk`` external script file options (``-f`` / ``--file``)."""
    for arg in args:
        if arg == "--":
            break
        if arg in {"-f", "--file"} or arg.startswith(("-f", "--file=")):
            return f"executing external script file via {cmd_name} is not allowed inside sandbox"
    return None


def _validate_python_args(cmd_name: str, args: list[str]) -> Optional[str]:
    """Allow sandboxed Python scripts while blocking flags that disable ``sitecustomize`` hooks."""
    idx = 0
    total = len(args)
    while idx < total:
        arg = args[idx]
        if arg in {"--", "-c", "-m", "-"} or not arg.startswith("-"):
            break
        if arg.startswith(("-c", "-m")):
            break
        if arg in _PYTHON_VALUE_FLAGS:
            idx += 2
            continue
        if not arg.startswith("--") and any(ch in arg[1:] for ch in _PYTHON_SANDBOX_BYPASS_FLAGS):
            return f"{cmd_name} option {arg!r} disables sandbox hooks and is not allowed inside sandbox"
        idx += 1
    return None


def validate_env_mutation_command(cmd_name: str, args: list[str]) -> Optional[str]:
    """Block ``unset`` / ``export`` / ``declare`` tampering with sandbox-protected variables."""
    for arg in args:
        if arg == "--" or arg.startswith("-"):
            continue
        var_name = arg.split("=", 1)[0]
        if is_protected_env_name(var_name):
            return f"{cmd_name} on protected variable {var_name!r} is not allowed inside sandbox"
    return None


def _find_interpreter_script_error(cmd_name: str, family: str, args: list[str]) -> Optional[str]:
    """Scan non-Python interpreter args and return an error when executing a script file or module."""
    inline_flags = _INTERP_INLINE_FLAGS.get(family, frozenset())
    blocked_flags = _INTERP_FILE_FLAGS.get(family, frozenset())
    idx = 0
    total = len(args)
    while idx < total:
        arg = args[idx]
        if arg in inline_flags:
            break
        if arg == "--":
            return f"executing script file via {cmd_name} is not allowed inside sandbox" if idx + 1 < total else None
        if _matches_blocked_interp_flag(arg, blocked_flags):
            return f"executing module or script file ({arg}) via {cmd_name} is not allowed inside sandbox"
        if arg.startswith("-") and arg != "-":
            idx += 1
        else:
            return f"executing script file via {cmd_name} is not allowed inside sandbox"
    return None


def validate_interpreter_script_args(cmd_name: str, args: list[str]) -> Optional[str]:
    """Validate interpreter args: enforce Python hook flags and block non-Python script files."""
    if cmd_name in _FILE_FLAG_INTERPRETER_NAMES:
        return _validate_awk_file_flags(cmd_name, args)
    family = _interpreter_family(cmd_name)
    if family is None:
        return None
    if family == "python":
        return _validate_python_args(cmd_name, args)
    return _find_interpreter_script_error(cmd_name, family, args)
