# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

import asyncio
import codecs
import errno
import locale
import os
import platform
import re
import shlex
import shutil
from typing import Optional, Dict, Any, AsyncIterator, Callable, List, Literal, Tuple, Sequence

import pathlib
from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.logging import LogEventType, sys_operation_logger
from openjiuwen.core.sys_operation.local import _path_safety
from openjiuwen.core.sys_operation.local.process_launcher import create_process
from openjiuwen.core.sys_operation.local.utils import OperationUtils, StreamEvent, StreamEventType
from openjiuwen.core.common.exception.errors import build_error
from openjiuwen.core.sys_operation.result.base_result import build_operation_error_result
from openjiuwen.core.sys_operation.shell import BaseShellOperation, ShellType
from openjiuwen.core.sys_operation.base import OperationMode
from openjiuwen.core.sys_operation.registry import operation
from openjiuwen.core.sys_operation.result import (
    ExecuteCmdResult, ExecuteCmdStreamResult, ExecuteCmdData, ExecuteCmdChunkData,
    ExecuteCmdBackgroundData, ExecuteCmdBackgroundResult
)
from openjiuwen.core.sys_operation.shell_process_registry import (
    register_shell_process,
    resolve_shell_session_id,
    unregister_shell_process,
)


_POWERSHELL_TOKENS = (
    "powershell ", "powershell.exe ", "pwsh ", "pwsh.exe ",
    "get-childitem", "set-location", "remove-item", "test-path",
    "join-path", "select-object", "where-object", "foreach-object",
    "invoke-webrequest", "invoke-restmethod", "out-file", "start-process",
    "$env:", "$psversiontable", "$null", "$true", "$false",
)

_PS_VARIABLE_PATTERN = re.compile(r"(^|[\s;(])\$[A-Za-z_][A-Za-z0-9_]*")
_POWERSHELL_EXECUTABLE_PATTERN = re.compile(r"^\s*(?:powershell(?:\.exe)?|pwsh(?:\.exe)?)\b", re.IGNORECASE)
_POWERSHELL_COMMAND_ARG_PATTERN = re.compile(r"(?is)(?:^|\s)-(?:command|c)\s+(?P<script>.+)\s*$")
_POWERSHELL_CANDIDATES = ("pwsh", "powershell", "powershell.exe")
_BG_PIPE_MAX_BYTES = 512 * 1024
_DEFAULT_BACKGROUND_GRACE_SECONDS = 5.0
_BACKGROUND_PIPE_DISCARD_TASKS: set[asyncio.Task[None]] = set()


def _resolve_background_grace_seconds(grace: Optional[float]) -> float:
    if grace is not None and grace > 0:
        return grace
    try:
        raw = os.getenv("BASH_BACKGROUND_GRACE_SECONDS")
        if raw is not None and raw.strip():
            return max(1.0, float(raw))
    except ValueError:
        pass
    return _DEFAULT_BACKGROUND_GRACE_SECONDS


def _close_pipe_reader(stream: Optional[asyncio.StreamReader], *, context: str) -> None:
    """Best-effort close; log failure type only (no exception message/stack)."""
    if stream is None:
        return
    try:
        stream.close()
    except Exception as e:
        sys_operation_logger.debug(
            "Failed to close subprocess pipe reader",
            event_type=LogEventType.SYS_OP_ERROR,
            metadata={"context": context, "error_type": type(e).__name__},
        )


async def _read_pipe_text(stream: Optional[asyncio.StreamReader]) -> str:
    """Drain a pipe into memory; truncation is handled by harness tools."""
    if stream is None:
        return ""
    chunks: list[bytes] = []
    total = 0
    try:
        while total < _BG_PIPE_MAX_BYTES:
            try:
                chunk = await asyncio.wait_for(stream.read(8192), timeout=2.0)
            except asyncio.TimeoutError:
                break
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
    finally:
        _close_pipe_reader(stream, context="read_pipe_text")
    return b"".join(chunks).decode("utf-8", errors="replace")


async def _collect_exited_pipe_output(process: asyncio.subprocess.Process) -> Dict[str, str]:
    stdout, stderr = await asyncio.gather(
        _read_pipe_text(process.stdout),
        _read_pipe_text(process.stderr),
    )
    return {"stdout": stdout, "stderr": stderr}


def _start_background_pipe_discard(process: asyncio.subprocess.Process) -> None:
    async def _discard(stream: Optional[asyncio.StreamReader]) -> None:
        if stream is None:
            return
        try:
            while await stream.read(65536):
                pass
        except Exception as e:
            sys_operation_logger.debug(
                "Background pipe discard interrupted",
                event_type=LogEventType.SYS_OP_ERROR,
                metadata={"error_type": type(e).__name__},
            )
        finally:
            _close_pipe_reader(stream, context="background pipe discard")

    if process.stdout is not None:
        task = asyncio.create_task(_discard(process.stdout), name=f"bg-discard-stdout-{process.pid}")
        _BACKGROUND_PIPE_DISCARD_TASKS.add(task)
        task.add_done_callback(_BACKGROUND_PIPE_DISCARD_TASKS.discard)
    if process.stderr is not None:
        task = asyncio.create_task(_discard(process.stderr), name=f"bg-discard-stderr-{process.pid}")
        _BACKGROUND_PIPE_DISCARD_TASKS.add(task)
        task.add_done_callback(_BACKGROUND_PIPE_DISCARD_TASKS.discard)


_POSIX_COMMANDS = frozenset({
    "ls", "grep", "egrep", "fgrep", "cat", "head", "tail", "find", "rm",
    "cp", "mv", "touch", "chmod", "chown", "sed", "awk", "gawk", "cut",
    "sort", "uniq", "wc", "du", "df", "pwd", "which", "mkdir", "printf",
})
_QUOTED_WINDOWS_PATH_PATTERN = re.compile(r"(?P<quote>['\"])(?P<path>[A-Za-z]:\\[^'\"]+)(?P=quote)")
_UNQUOTED_WINDOWS_PATH_PATTERN = re.compile(r"(?<![\w/])(?P<path>[A-Za-z]:\\[^\s|&;]+)")

# POSIX-only syntax: cmd / PowerShell 5 have no equivalent, so a match must run
# under a POSIX shell; otherwise the command fails with a misleading
# "not recognized" error inside the wrong shell.
_POSIX_SYNTAX_PATTERNS = (
    re.compile(r"(^|[\s;&|(])[A-Za-z_][A-Za-z0-9_]*="),  # VAR=value prefix
    re.compile(r"<<-?\s*['\"]?[A-Za-z_]"),                # heredoc
    re.compile(r"/dev/null\b"),
    re.compile(r"\$\("),                                   # command substitution
    re.compile(r"(^|\s)/[A-Za-z]/"),                       # MSYS drive path /e/code/...
    re.compile(r"(^|[\s;&|])export\s+[A-Za-z_]"),
)

# cmd-style redirects to the Windows null device, e.g. ">nul", "2>nul", ">>nul",
# "&>nul", "1>nul" (case-insensitive, optional spaces). The trailing negative
# lookahead requires `nul` to be a complete shell token, so filename continuations
# like `nul.txt`/`nul/foo`/`nul-foo` are NOT matched (only the bare null device is).
# MSYS/Git Bash does not treat `nul` as a device — `>nul` would create a real 0-byte
# file named `nul` (a Windows reserved name that resists deletion via the normal Win32
# API). Rather than silently rewriting the command (a regex rewriter cannot reliably
# tell a real redirect from `>nul` inside heredocs, `[[ ]]` tests, command substitution,
# or quoted search patterns), we *detect* CMD-style `>nul` redirects with this pattern
# and reject the command up front via `_reject_cmd_null_redirect_for_bash`, pointing the
# caller at `/dev/null` or `shell_type='cmd'`. The negative lookahead `(?![\w./\\-])`
# restricts the match to a complete shell token so `nul.txt`/`nul/foo`/`nul-foo`
# (filename continuations, not the bare null device) are not flagged.
_NUL_REDIRECT_PATTERN = re.compile(r"(?i)([12&]?>>?)(\s*)\bnul\b(?![\w./\\-])")

# cmd-only syntax that POSIX shells cannot express at all. `mkdir`/`ls` exist in
# cmd too, but `dir /b`, `%VAR%`, `if exist` and `set NAME=value` only work there.
# These are unambiguous, so they may win over POSIX command names; the ambiguous
# `>nul` redirect is handled separately (see _resolve_execution_plan) because it
# also appears in genuine POSIX commands as a user mistake.
#
# `%VAR%` needs boundary guards: without them `date +%Y%m%d`, URL escapes such as
# `%E4%B8%AD` and adjacent printf formats would look like cmd variable expansion.
# `dir /b` is anchored to the start of a command so an operand named `dir` in
# `cp -r dir /backup` does not look like a flag.
# `set NAME=value` must be claimed for cmd before the POSIX `VAR=value` prefix
# rule, which would otherwise match the ` NAME=` tail and route `set` to Git Bash,
# where it silently rebinds positional parameters instead of exporting env vars.
_CMD_NON_NULL_PATTERNS = (
    re.compile(r"(?<![%+\w])%[A-Za-z_][A-Za-z0-9_]*%(?![\w%])"),
    re.compile(r"(^|[;&|\n])\s*dir\s+/[A-Za-z]", re.IGNORECASE),
    re.compile(r"(^|[\s;&|])if\s+exist\b", re.IGNORECASE),
    re.compile(r"(^|[\s;&|])set(\s+/[a-z])?\s+[A-Za-z_][A-Za-z0-9_]*=", re.IGNORECASE),
)
# Unix-style absolute paths (/some/path). Requires ≥1 non-separator char after '/' so bare '/'
# and short escape sequences (/n, /t …) are excluded.
_UNIX_ABS_PATH_PATTERN = re.compile(r"(?:^|[\s\"'(=,])(/[a-zA-Z0-9_.][^\s\"'|&;()*?]*)")


# ── Windows `timeout /t N` stdin rewrite ──────────────────────────────────────
# Subprocesses are spawned with ``stdin=DEVNULL`` (see _create_subprocess), so that
# an interactive command can never block on a pipe nobody drains. The Windows
# ``timeout`` utility refuses to run in that situation and exits immediately:
#
#     ERROR: Input redirection is not supported, exiting the process immediately.
#
# A command like `timeout /t 590 /nobreak >nul & <probe>` therefore returns in
# ~0.2s instead of waiting 590s. Callers that use it to pace polling loops — the
# common "wait then check the artifact again" pattern — spin at full speed, and
# worse, conclude the watched process is hung because "10 minutes" elapsed in
# under a minute. Rewrite the wait to `ping -n` (packet count, does not read
# stdin) so the declared delay actually happens.
_TIMEOUT_T_REDIRECT = re.compile(r"\s*/?(?:nobreak|nobrk)\b", re.IGNORECASE)

# Merged redirects (`2>&1`) must be re-emitted: the replacement's null device
# does not reproduce "send stderr into stdout". Plain `>nul` / `/dev/null` are
# covered by the null device itself and are simply dropped.
_TIMEOUT_STREAM_REDIRECT = re.compile(r"[12]?\s*>\s*&\s*[12]\b", re.IGNORECASE)
# Plain null-device redirect (cmd `>nul`, posix `>/dev/null`), optionally fd-prefixed.
_TIMEOUT_NULL_REDIRECT = re.compile(r"[12]?\s*>\s*(?:nul\b|/dev/null\b)", re.IGNORECASE)
# The half of a merged redirect that survives after the separator stop: when
# `_CMD_TIMEOUT_WAIT` ends at `2>`, the `&1` is still sitting in the source.
_MERGED_REDIRECT_SPILL = re.compile(r"^&\s*[12]\b")
# A redirection left truncated at the end of the matched tail (`2>` with its
# target never consumed). Recognising it keeps the tail "understood".
_TIMEOUT_TRUNCATED_REDIRECT = re.compile(r"^[12]?>$")
# A bare fd number left over after a cut at `&` (the "2" of "2>&1").
_TIMEOUT_BARE_FD = re.compile(r"^[12]$")

# Anchored on a command boundary so a path fragment is not rewritten. The
# argument list is consumed up to the next separator.
_CMD_TIMEOUT_WAIT = re.compile(
    r"""(^|[\s;&|(])timeout\s+/t\s+(\d+)(?P<rest>(?:[^;&|\n])*)""",
    re.IGNORECASE,
)
# Verbs that only *print* their argument. `echo timeout /t 5` must stay literal;
# turning it into a real 5s wait would corrupt output and test expectations.
# A fixed-width lookbehind cannot express this (verb lengths differ), so the verb
# is matched as part of the pattern and re-emitted verbatim.
_PRINT_ONLY_VERB = re.compile(
    r"""(?P<verb>\b(?:echo|type|rem|findstr|find)\s+)(?P<literal>timeout\s+/t\s+\d+[^;&|\n]*)""",
    re.IGNORECASE,
)


def _timeout_tail_is_understood(rest: str) -> tuple[bool, list[str]]:
    """Does *rest* consist only of known ``timeout`` arguments and redirections?

    Returns ``(understood, surviving_redirections)``. Redirections are returned
    so the caller can re-emit them after the replacement — dropping them would
    change where the surrounding command's stdout/stderr go.

    ``rest`` was cut at ``&`` by ``_CMD_TIMEOUT_WAIT``, so ``2>&1`` arrives as a
    trailing ``" 2"``. The following ``>1`` lives *after* the cut, which is why
    this reports the redirection as ``2>&1`` instead of trying to re-parse it:
    the trailing bare fd number *is* the evidence of a split ``2>&1``.
    """
    remaining = rest.strip()
    kept: list[str] = []
    while remaining:
        # Check the truncated form FIRST: `_CMD_TIMEOUT_WAIT` cuts at `&`, so a
        # trailing `2>` is the surviving half of `2>&1`. Letting the full
        # redirect pattern match it first would consume only `2>` and leave a
        # stray `1` that the bare-fd rule then turns into a second `>&1`.
        match = _TIMEOUT_TRUNCATED_REDIRECT.match(remaining)
        if match:
            kept.append(f"{remaining[0]}>&1")
            remaining = ""
            continue
        match = _TIMEOUT_STREAM_REDIRECT.match(remaining)
        if match:
            kept.append(match.group(0).replace(" ", ""))
            remaining = remaining[match.end():].strip()
            continue
        match = _TIMEOUT_NULL_REDIRECT.match(remaining)
        if match:
            remaining = remaining[match.end():].strip()
            continue
        match = _TIMEOUT_T_REDIRECT.match(remaining)
        if match:
            remaining = remaining[match.end():].strip()
            continue
        if _TIMEOUT_BARE_FD.match(remaining):
            # Split "2>&1"/"1>&2": the fd number survived, the ">N" did not.
            kept.append(f"{remaining}>&1")
            remaining = ""
            continue
        return False, []
    return True, kept


def _rewrite_windows_stdin_waits(command: str, *, null_device: str = ">nul") -> tuple[str, list[int]]:
    """Replace ``timeout /t N`` with a stdin-free wait so it really sleeps.

    Returns the rewritten command and the list of delays (seconds) that were
    substituted, so callers/tests can tell whether a rewrite happened.

    ``null_device`` is the redirection used to silence ``ping``. It must match
    the shell the command will actually run under: injecting a cmd ``>nul`` into
    a command that ends up routed to bash would trip
    ``_reject_cmd_null_redirect_for_bash`` and fail the whole command with an
    error the user cannot act on (their own text had no ``>nul``).
    """
    if "timeout" not in command.lower():
        return command, []
    delays: list[int] = []

    # Mask print-only occurrences with a placeholder so the rewrite below cannot
    # see them, then restore verbatim. Placeholders carry no separators, so they
    # never affect the command structure.
    literals: list[str] = []

    def mask(match: re.Match[str]) -> str:
        literals.append(match.group(0))
        return f"\x00{len(literals) - 1}\x00"

    masked = _PRINT_ONLY_VERB.sub(mask, command)

    rewritten_parts: list[str] = []
    cursor = 0

    for match in _CMD_TIMEOUT_WAIT.finditer(masked):
        if match.start() < cursor:
            continue
        head, raw_seconds, rest = match.group(1), match.group(2), match.group(3) or ""
        replacement = match.group(0)
        # A merged redirect split by the separator stop leaves `&N` in the source
        # right after the match (`2>` matched, `&1` still unread). Pull it into
        # `rest` so the tail parser sees the whole `2>&1` and the rewritten text
        # does not grow a stray `&1`.
        consumed_end = match.end()
        spill = _MERGED_REDIRECT_SPILL.match(masked[consumed_end:])
        if spill:
            rest += spill.group(0)
            consumed_end = spill.end() + match.end()

        understood, kept_redirects = _timeout_tail_is_understood(rest)
        seconds = int(raw_seconds)
        if understood and seconds > 0:
            delays.append(seconds)
            # ping sends N packets one second apart; N+1 packets ≈ N seconds.
            #
            # The replacement already silences itself with ``null_device``, so a
            # plain ``>nul``/``/dev/null`` in the original tail is covered —
            # re-emitting it would produce ``>nul >nul``. Only a *merged*
            # redirect (``2>&1``) carries information the null device does not,
            # so only those are re-emitted. The trailing space keeps
            # `cmd & next` spacing intact.
            merged = [r for r in kept_redirects if ">&" in r]
            suffix = (" " + " ".join(merged)) if merged else ""
            replacement = f"{head}ping -n {seconds + 1} 127.0.0.1 {null_device}{suffix} "

        rewritten_parts.append(masked[cursor:match.start()])
        rewritten_parts.append(replacement)
        cursor = consumed_end

    rewritten_parts.append(masked[cursor:])
    rewritten = "".join(rewritten_parts)
    for index, literal in enumerate(literals):
        rewritten = rewritten.replace(f"\x00{index}\x00", literal)
    return rewritten, delays


def _track_shell_process(proc: asyncio.subprocess.Process) -> str | None:
    sid = resolve_shell_session_id()
    if sid:
        register_shell_process(sid, proc)
    return sid


def _untrack_shell_process(session_id: str | None, proc: asyncio.subprocess.Process) -> None:
    if session_id:
        unregister_shell_process(session_id, proc)


def _looks_like_powershell(command: str) -> bool:
    lowered = (command or "").strip().lower()
    if not lowered:
        return False
    if any(token in lowered for token in _POWERSHELL_TOKENS):
        return True
    if "@'" in command or '@"' in command:
        return True
    if _PS_VARIABLE_PATTERN.search(command):
        return True
    return False


def _available_powershell() -> str:
    if os.name == "nt":
        system_root = os.environ.get("SystemRoot") or os.environ.get("WINDIR") or r"C:\Windows"
        system_powershell = pathlib.Path(system_root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
        if system_powershell.exists():
            return str(system_powershell)

    for candidate in _POWERSHELL_CANDIDATES:
        resolved = shutil.which(candidate)
        if resolved:
            return resolved
    return "powershell"


def _is_wsl_bash_path(path: str) -> bool:
    normalized = os.path.normcase(os.path.normpath(path))
    system_root = os.path.normcase(os.path.normpath(os.environ.get("SystemRoot") or r"C:\Windows"))
    return normalized == os.path.join(system_root, "system32", "bash.exe") or (
        "\\microsoft\\windowsapps\\bash.exe" in normalized
    )


def _git_bash_candidates() -> list[pathlib.Path]:
    candidates: list[pathlib.Path] = []
    env_path = os.environ.get("GIT_BASH") or os.environ.get("GIT_BASH_PATH")
    if env_path:
        candidates.append(pathlib.Path(env_path))

    for root in (
        os.environ.get("ProgramFiles"),
        os.environ.get("ProgramFiles(x86)"),
        os.environ.get("LocalAppData") and str(pathlib.Path(os.environ["LocalAppData"]) / "Programs"),
    ):
        if root:
            candidates.append(pathlib.Path(root) / "Git" / "bin" / "bash.exe")

    git_path = shutil.which("git")
    if git_path:
        git_exe = pathlib.Path(git_path)
        # Typical layout: C:\Program Files\Git\cmd\git.exe -> ..\bin\bash.exe
        candidates.append(git_exe.parent.parent / "bin" / "bash.exe")

    return candidates


def _available_git_bash() -> str | None:
    if os.name != "nt":
        return None
    for candidate in _git_bash_candidates():
        if candidate.exists():
            return str(candidate)
    return None


def _available_bash(*, allow_wsl: bool = True) -> str | None:
    if os.name == "nt":
        git_bash = _available_git_bash()
        if git_bash:
            return git_bash
    resolved = shutil.which("bash")
    if resolved and (allow_wsl or not _is_wsl_bash_path(resolved)):
        return resolved
    return None


def _is_windows_host() -> bool:
    return os.name == "nt"


def _available_sh() -> str | None:
    if os.name == "nt":
        for bash_path in (_available_git_bash(),):
            if bash_path:
                sh_path = pathlib.Path(bash_path).parent.parent / "usr" / "bin" / "sh.exe"
                if sh_path.exists():
                    return str(sh_path)
    return shutil.which("sh")


_POSIX_SHELL_FALLBACK_DIRS = ("/data/app/bin", "/usr/local/bin", "/usr/bin", "/bin")
_POSIX_SHELL_METACHARACTERS = frozenset("|&;<>()$`\\*?[]{}~!\n\r")
_POSIX_SHELL_BUILTINS = frozenset(
    {
        ".", "alias", "bg", "break", "cd", "continue", "eval", "exec", "exit",
        "export", "fg", "for", "function", "if", "jobs", "return", "set",
        "shift", "source", "then", "else", "elif", "fi", "do", "done", "case",
        "esac", "trap", "ulimit", "umask", "unset", "until", "wait", "while",
    }
)
_POSIX_SHELL_ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def _is_executable_file(path: str) -> bool:
    try:
        return bool(path) and os.path.isfile(path) and os.access(path, os.X_OK)
    except OSError:
        return False


def _posix_shell_probe_paths(name: str) -> list[str]:
    """Ordered probe list for a POSIX shell name; the env override applies to sh."""
    paths: list[str] = []
    if name == "sh":
        override = (os.environ.get("JIUWEN_SHELL_PATH") or "").strip()
        if override:
            paths.append(override)
    resolved = shutil.which(name)
    if resolved:
        paths.append(resolved)
    for directory in _POSIX_SHELL_FALLBACK_DIRS:
        paths.append(f"{directory.rstrip('/')}/{name}")

    deduped: list[str] = []
    seen: set[str] = set()
    for path in paths:
        if path not in seen:
            seen.add(path)
            deduped.append(path)
    return deduped


def _posix_shell_candidates(name: str) -> list[str]:
    return [path for path in _posix_shell_probe_paths(name) if _is_executable_file(path)]


def _posix_shell_not_found_message(names: Sequence[str]) -> str:
    probed: list[str] = []
    for name in names:
        for path in _posix_shell_probe_paths(name):
            exists = os.path.exists(path)
            executable = _is_executable_file(path)
            probed.append(f"{path}(exists={str(exists).lower()}, executable={str(executable).lower()})")
    return (
        "No executable POSIX shell is available on this system. "
        f"Probed: {', '.join(probed) or 'none'}. "
        "Provide an executable shell in the app-executable tree (for OHOS, /data/app/bin) "
        "or use a simple command that can run without a shell."
    )


def _has_unquoted_shell_metacharacter(command: str) -> bool:
    quote: str | None = None
    index = 0
    while index < len(command):
        char = command[index]
        if quote is not None:
            if char == "\\" and quote == '"':
                index += 2
                continue
            if char == quote:
                quote = None
            elif quote == '"' and char in {"$", "`"}:
                return True
            index += 1
            continue
        if char in {"'", '"'}:
            quote = char
            index += 1
            continue
        if char == "\\":
            # Unquoted backslash is shell escaping; direct exec would change semantics.
            return True
        if char in _POSIX_SHELL_METACHARACTERS:
            return True
        index += 1
    return False


def _direct_exec_argv(command: str) -> list[str] | None:
    """Return argv for a conservative shell-free simple command, else None."""
    if not command or _has_unquoted_shell_metacharacter(command):
        return None
    try:
        argv = shlex.split(command)
    except ValueError:
        return None
    if not argv:
        return None
    first = argv[0]
    if _POSIX_SHELL_ASSIGNMENT_RE.match(first):
        return None
    base = first.rsplit("/", maxsplit=1)[-1].lower()
    if base.endswith(".exe"):
        base = base[:-4]
    if base in _POSIX_SHELL_BUILTINS:
        return None
    return argv


def _posix_shell_plan(
    command: str,
    shell_type: ShellType,
) -> tuple[tuple[list[str] | str, bool, str], ...]:
    """Return ordered executable plans for POSIX auto/bash/sh without /bin/sh fallback."""
    if shell_type == ShellType.AUTO:
        plans: list[tuple[list[str] | str, bool, str]] = []
        for name in ("sh", "bash"):
            for candidate in _posix_shell_candidates(name):
                plans.append(([candidate, "-c", command], False, name))
        # Keep the direct argv plan as the last fallback: X_OK can pass while
        # execve is still denied (OHOS sandbox EACCES/EPERM), so a present but
        # unexecutable shell candidate must still rotate to direct argv.
        argv = _direct_exec_argv(command)
        if argv is not None:
            plans.append((argv, False, "direct"))
        if plans:
            return tuple(plans)
        raise build_error(
            StatusCode.SYS_OPERATION_SHELL_EXECUTION_ERROR,
            execution="_resolve_execution_plan",
            error_msg=_posix_shell_not_found_message(("sh", "bash")),
        )
    if shell_type == ShellType.SH:
        plans = [([candidate, "-c", command], False, "sh") for candidate in _posix_shell_candidates("sh")]
        if plans:
            return tuple(plans)
        raise build_error(
            StatusCode.SYS_OPERATION_SHELL_EXECUTION_ERROR,
            execution="_resolve_execution_plan",
            error_msg=_posix_shell_not_found_message(("sh",)),
        )
    if shell_type == ShellType.BASH:
        plans = [([candidate, "-lc", command], False, "bash") for candidate in _posix_shell_candidates("bash")]
        if plans:
            return tuple(plans)
        raise build_error(
            StatusCode.SYS_OPERATION_SHELL_EXECUTION_ERROR,
            execution="_resolve_execution_plan",
            error_msg=_posix_shell_not_found_message(("bash",)),
        )
    return ()


def _strip_matching_quotes(value: str) -> str:
    stripped = value.strip()
    if len(stripped) >= 2 and stripped[0] == stripped[-1] and stripped[0] in {'"', "'"}:
        return stripped[1:-1]
    return stripped


def _strip_quoted_text(command: str) -> str:
    """Blank out quoted segments so literals are not read as shell syntax.

    Syntax detection must ignore text a user is merely passing through, e.g.
    ``grep -rn '>nul' src/`` or ``cp -r "dir /backup" x``. Quoted runs are
    replaced with spaces rather than removed so token boundaries stay intact
    for the anchored patterns.
    """
    out: list[str] = []
    quote: str | None = None
    for char in command or "":
        if quote is None:
            if char in {'"', "'"}:
                quote = char
                out.append(" ")
                continue
            out.append(char)
            continue
        if char == quote:
            quote = None
        out.append(" ")
    return "".join(out)


def _unwrap_powershell_command(command: str) -> str | None:
    """Extract the script from an explicit powershell -Command wrapper.

    Agents often emit commands such as ``powershell -Command "Get-Item ..."``.
    When the local shell runner has already selected PowerShell, executing that
    wrapper would start a nested PowerShell process and load the user's profile.
    On Windows machines with broken Conda profile hooks this fails before the
    intended script runs, so we execute the inner script directly.
    """
    if not _POWERSHELL_EXECUTABLE_PATTERN.match(command or ""):
        return None
    remainder = _POWERSHELL_EXECUTABLE_PATTERN.sub("", command, count=1).strip()
    match = _POWERSHELL_COMMAND_ARG_PATTERN.search(remainder)
    if not match:
        return None
    script = _strip_matching_quotes(match.group("script"))
    return script or None


def _split_shell_segments(command: str) -> list[str]:
    segments: list[str] = []
    current: list[str] = []
    quote: str | None = None
    index = 0
    while index < len(command):
        char = command[index]
        if char in {'"', "'"}:
            quote = None if quote == char else char if quote is None else quote
        if quote is None and command.startswith(("&&", "||"), index):
            segment = "".join(current).strip()
            if segment:
                segments.append(segment)
            current = []
            index += 2
            continue
        if quote is None and char in {"|", ";", "\n", "\r"}:
            segment = "".join(current).strip()
            if segment:
                segments.append(segment)
            current = []
            index += 1
            continue
        current.append(char)
        index += 1
    segment = "".join(current).strip()
    if segment:
        segments.append(segment)
    return segments


def _segment_base_command(segment: str) -> str:
    try:
        tokens = shlex.split(segment, posix=False)
    except ValueError:
        return ""
    if not tokens:
        return ""
    base = _strip_matching_quotes(tokens[0]).rsplit("/", maxsplit=1)[-1].rsplit("\\", maxsplit=1)[-1].lower()
    return base[:-4] if base.endswith(".exe") else base


def _looks_like_posix(command: str) -> bool:
    return any(_segment_base_command(segment) in _POSIX_COMMANDS for segment in _split_shell_segments(command or ""))


def _has_posix_syntax(command: str) -> bool:
    """True when the command uses POSIX-only syntax (no cmd/PowerShell 5 equivalent)."""
    return any(pattern.search(command or "") for pattern in _POSIX_SYNTAX_PATTERNS)


def _has_unambiguous_cmd_syntax(command: str) -> bool:
    """True for cmd-only signals with no POSIX reading (%VAR%, dir /x, if exist, set NAME=value).

    Quoted literals are ignored first: ``grep -rn '>nul' src/`` passes ``>nul``
    as data, not as a redirect, so it must stay on the POSIX path.
    """
    unquoted = _strip_quoted_text(command)
    return any(pattern.search(unquoted) for pattern in _CMD_NON_NULL_PATTERNS)


def _has_unquoted_null_redirect(command: str) -> bool:
    return _NUL_REDIRECT_PATTERN.search(_strip_quoted_text(command)) is not None


def _contains_multiline_payload(command: str) -> bool:
    """True when the command embeds newline characters.

    ``cmd /c`` executes only up to the first newline and silently drops the
    remaining lines while still exiting 0 (e.g. ``cd "E:/w" && python -c
    "<newline>print('hi')<newline>"``). Such commands must be routed to a
    shell that accepts a multiline command string (Git Bash ``-lc``).
    """
    return "\n" in (command or "")


def _reject_cmd_null_redirect_for_bash(command: str) -> None:
    """Reject CMD-style null redirects before running a command under bash/sh.

    MSYS/Git Bash does not treat `nul` as a device, so `>nul`/`2>nul`/... would create
    a real, hard-to-delete `nul` file. Rather than silently rewriting the command —
    which a regex-based rewriter cannot do safely, since it cannot distinguish a real
    redirect from `>nul` inside heredoc bodies, ``[[ ]]`` test expressions, command
    substitution, or quoted search patterns — raise a clear error directing the caller
    to use ``/dev/null`` (the bash null device) or to run with ``shell_type='cmd'``,
    where ``>nul`` is the correct null device.

    Detection uses `_NUL_REDIRECT_PATTERN`, which requires ``nul`` to be a complete
    shell token (``nul.txt``/``nul/foo``/``nul-foo`` are filename continuations and are
    not flagged). Occurrences of ``>nul`` inside quotes, after a backslash escape, or
    in heredoc/``[[ ]]`` bodies may also trigger this error; that is the accepted,
    recoverable failure mode (a loud, actionable error is preferable to silently
    rewriting the command and changing its meaning). The BashTool prompt steers command
    generation toward ``/dev/null`` so this branch is reached only rarely.
    """
    if _NUL_REDIRECT_PATTERN.search(command):
        raise build_error(
            StatusCode.SYS_OPERATION_SHELL_EXECUTION_ERROR,
            execution="_reject_cmd_null_redirect_for_bash",
            error_msg=(
                "CMD-style redirect target 'nul' cannot be used as the null device in "
                "bash/sh (Git Bash treats it as a real, undeletable reserved-name file). "
                "Use '/dev/null' instead, or execute the command with shell_type='cmd' "
                "where '>nul' is the correct null device."
            ),
        )


def _normalize_windows_paths_for_bash(command: str) -> str:
    def replace_path(match: re.Match[str]) -> str:
        value = match.group("path").replace("\\", "/")
        quote = match.groupdict().get("quote")
        return f"{quote}{value}{quote}" if quote else value

    normalized = _QUOTED_WINDOWS_PATH_PATTERN.sub(replace_path, command)
    normalized = _UNQUOTED_WINDOWS_PATH_PATTERN.sub(replace_path, normalized)
    return normalized


@operation(name="shell", mode=OperationMode.LOCAL, description="local shell operation")
class ShellOperation(BaseShellOperation):
    """Shell operation"""

    @staticmethod
    def _inject_ps_utf8(command: str) -> str:
        """Set UTF-8 console output encoding for Windows PowerShell subprocesses.

        Sets $OutputEncoding and [Console]::OutputEncoding to UTF-8 so all
        PowerShell stdout/stderr output is UTF-8 regardless of the file's
        original encoding. This solves garbled output in the Python subprocess
        pipe, while leaving file-read encoding up to the caller (guided by
        prompt instructions).
        """
        prefix = "$OutputEncoding = [Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
        return prefix + command

    # 已知在无 TTY 环境下会挂死的命令模式。
    # 每个条目: (pattern, description, auto_env_overrides | None)
    # auto_env_overrides 会在检测到时自动注入环境变量，降低挂死概率。
    _TUI_COMMAND_PATTERNS: List[Tuple[re.Pattern, str, Optional[Dict[str, str]]]] = [
        (re.compile(r"\b(npx\s+)?playwright\s+test\b", re.IGNORECASE),
         "Playwright test runner may require TTY", {"CI": "true"}),
        (re.compile(r"\b(npm|npx|yarn|pnpm)\s+(run\s+)?test\b", re.IGNORECASE),
         "Test runner (npm/pnpm/yarn) may require TTY", {"CI": "true"}),
        (re.compile(r"\bvitest\b.*(--watch|--ui)", re.IGNORECASE),
         "Vitest watch/UI mode requires TTY", {"CI": "true"}),
        (re.compile(r"\b(top|htop|vim|vi|nano|less|more)\b", re.IGNORECASE),
         "Interactive TUI program will hang without TTY", None),
    ]

    _BUFFERING_WRAPPERS: Dict[str, Callable[[str], str]] = {
        "windows": lambda cmd: cmd,
        "linux": lambda cmd: f"stdbuf -oL -eL sh -c {shlex.quote(cmd)}",
        "darwin": lambda cmd: f"script -q /dev/null sh -c {shlex.quote(cmd)}",
    }

    def _resolve_execution_plans(
        self, command: str, shell_type: ShellType
    ) -> tuple[tuple[list[str] | str, bool, str], ...]:
        """Resolve ordered execution plans; a tuple lets launch rotate on EACCES."""
        is_windows = _is_windows_host()

        # Windows and non-POSIX request types keep the existing plan (and honor
        # instance-level _resolve_execution_plan overrides used by tests/hosts).
        if is_windows or shell_type in {ShellType.POWERSHELL, ShellType.CMD}:
            return (self._resolve_execution_plan(command, shell_type),)

        if shell_type in {ShellType.AUTO, ShellType.SH, ShellType.BASH}:
            return _posix_shell_plan(command, shell_type)
        raise build_error(StatusCode.SYS_OPERATION_SHELL_EXECUTION_ERROR,
                          execution="_resolve_execution_plan",
                          error_msg=f"unsupported shell_type: {shell_type.value}")

    @staticmethod
    def _resolve_execution_plan(command: str, shell_type: ShellType) -> tuple[list[str] | str, bool, str]:
        """Resolve command execution plan based on shell_type.

        Returns:
            (args_or_cmd, use_shell, resolved_shell_name):
            - args_or_cmd: arg list for create_subprocess_exec, or str for create_subprocess_shell
            - use_shell: True → create_subprocess_shell, False → create_subprocess_exec
            - resolved_shell_name: resolved shell name (for logging)
        """
        is_windows = _is_windows_host()

        if is_windows:
            if shell_type == ShellType.AUTO:
                powershell_command = _unwrap_powershell_command(command)
                if powershell_command is not None:
                    exe = _available_powershell()
                    powershell_command = ShellOperation._inject_ps_utf8(powershell_command)
                    return [exe, "-NoProfile", "-NonInteractive", "-Command", powershell_command], False, "powershell"
                if _looks_like_powershell(command):
                    exe = _available_powershell()
                    command = ShellOperation._inject_ps_utf8(command)
                    return [exe, "-NoProfile", "-NonInteractive", "-Command", command], False, "powershell"
                # Unambiguous cmd syntax (dir /x, %VAR%, if exist, set NAME=value)
                # wins over POSIX command names: mkdir/ls exist in both shells, but
                # these constructs only work in cmd.
                if _has_unambiguous_cmd_syntax(command):
                    return command, True, "cmd"
                # `>nul` is ambiguous: it is cmd-only, but also shows up in genuine
                # POSIX commands as a user mistake. Pair it with a POSIX command and
                # the intent is unknowable, so surface the actionable error instead
                # of silently switching shells and failing with "'ls' is not
                # recognized" — that was the pre-existing contract for this case.
                uses_posix = (
                    _looks_like_posix(command)
                    or _has_posix_syntax(command)
                    or _contains_multiline_payload(command)
                )
                if uses_posix:
                    if _has_unquoted_null_redirect(command):
                        _reject_cmd_null_redirect_for_bash(command)
                    exe = _available_bash(allow_wsl=False)
                    if exe:
                        return [exe, "-lc", _normalize_windows_paths_for_bash(command)], False, "bash"
                # Pure cmd intent: either a bare `>nul` with no POSIX reading, or
                # nothing recognisable at all.
                return command, True, "cmd"
            if shell_type == ShellType.POWERSHELL:
                exe = _available_powershell()
                command = _unwrap_powershell_command(command) or command
                command = ShellOperation._inject_ps_utf8(command)
                return [exe, "-NoProfile", "-NonInteractive", "-Command", command], False, "powershell"
            if shell_type == ShellType.CMD:
                return command, True, "cmd"
            if shell_type in {ShellType.BASH, ShellType.SH}:
                exe = _available_bash() if shell_type == ShellType.BASH else _available_sh()
                if not exe:
                    raise build_error(StatusCode.SYS_OPERATION_SHELL_EXECUTION_ERROR,
                                      execution="_resolve_execution_plan",
                                      error_msg=f"shell '{shell_type.value}' is not available on this system")
                _reject_cmd_null_redirect_for_bash(command)
                return [exe, "-lc" if shell_type == ShellType.BASH else "-c",
                        _normalize_windows_paths_for_bash(command)], False, shell_type.value
            raise build_error(StatusCode.SYS_OPERATION_SHELL_EXECUTION_ERROR,
                              execution="_resolve_execution_plan",
                              error_msg=f"unsupported shell_type for Windows: {shell_type.value}")

        # Non-Windows: resolve the first executable plan; execution uses
        # _resolve_execution_plans directly so shell candidates can rotate.
        if shell_type in {ShellType.AUTO, ShellType.SH, ShellType.BASH}:
            return _posix_shell_plan(command, shell_type)[0]
        if shell_type == ShellType.POWERSHELL:
            exe = shutil.which("pwsh") or shutil.which("powershell")
            if not exe:
                raise build_error(StatusCode.SYS_OPERATION_SHELL_EXECUTION_ERROR,
                                  execution="_resolve_execution_plan",
                                  error_msg="shell 'powershell' is not available on this system")
            command = ShellOperation._inject_ps_utf8(command)
            return [exe, "-NoProfile", "-NonInteractive", "-Command", command], False, "powershell"
        if shell_type == ShellType.CMD:
            raise build_error(StatusCode.SYS_OPERATION_SHELL_EXECUTION_ERROR,
                              execution="_resolve_execution_plan",
                              error_msg="shell_type 'cmd' is only supported on Windows")
        raise build_error(StatusCode.SYS_OPERATION_SHELL_EXECUTION_ERROR,
                          execution="_resolve_execution_plan",
                          error_msg=f"unsupported shell_type: {shell_type.value}")

    async def _create_subprocess(
        self,
        command: str,
        cwd: pathlib.Path,
        env: Dict[str, str],
        *,
        shell_type: ShellType = ShellType.AUTO,
        background: bool = False,
        stream: bool = False,
    ) -> tuple[asyncio.subprocess.Process, str]:
        """Create an asyncio subprocess with the appropriate shell.

        Args:
            command: Shell command to execute.
            cwd: Working directory.
            env: Environment variables.
            shell_type: Shell selection (auto/cmd/powershell/bash/sh).
            background: If True, capture stdout/stderr during grace only; discard after success.
            stream: If True, apply OS-specific buffering wrapper for
                real-time line output (e.g. ``script`` on macOS).  Only
                meaningful for streaming execution; one-shot
                ``execute_cmd`` should pass False to avoid PTY side
                effects such as git launching a pager.

        Returns:
            (process, resolved_shell_name): the spawned process and the shell
            that actually ran the command, so callers can tell cmd-specific
            semantics apart from bash/sh/powershell ones.
        """
        plans = self._resolve_execution_plans(command, shell_type)
        # POSIX shell candidates are tried in order: X_OK can pass while execve
        # is still denied by the sandbox (EACCES/EPERM), so rotate on launch
        # failure. A direct argv plan is the last fallback for simple commands.
        last_exec_error: OSError | None = None
        for plan_index, (args, use_shell, resolved_shell) in enumerate(plans):
            # Windows `timeout /t N` reads stdin, but this method always spawns with
            # stdin=DEVNULL, so it exits after ~0.2s and silently breaks every
            # "wait then re-check" polling loop.
            #
            # Rewrite AFTER routing on purpose. The replacement silences itself with a
            # null-device redirect, and a hard-coded cmd `>nul` injected before
            # `_resolve_execution_plan` would make a POSIX-routed command (one that
            # merely mentions `tail`/`ls`/`/dev/null`/`$(...)`) trip
            # `_reject_cmd_null_redirect_for_bash` and fail outright — with an error
            # about a `>nul` the user never wrote. Routing the original text keeps the
            # shell decision on what the caller actually asked for, and
            # `null_device` then matches the shell that was chosen.
            if _is_windows_host() and use_shell and "timeout" in command.lower():
                null_device = ">/dev/null" if resolved_shell != "cmd" else ">nul"
                command, rewritten_waits = _rewrite_windows_stdin_waits(command, null_device=null_device)
                if rewritten_waits:
                    sys_operation_logger.info(
                        f"Rewrote Windows stdin-bound waits to stdin-free equivalents: "
                        f"delays_seconds={rewritten_waits} shell={resolved_shell}"
                    )
                    args, use_shell, resolved_shell = self._resolve_execution_plan(command, shell_type)

            # 进程组隔离：创建新 session，后续可用 os.killpg() 清理整棵进程树。
            # 仅 POSIX 生效；Windows 通过 CREATE_NEW_PROCESS_GROUP 但语义不同，
            # 此处保持 _kill_process_tree 的 fallback 路径。
            subprocess_kw: dict[str, Any] = {}
            if not _is_windows_host():
                _jw_start_new_session = os.getenv("JW_START_NEW_SESSION", "true").strip().lower()
                if _jw_start_new_session not in ("0", "false", "no", "off"):
                    subprocess_kw["start_new_session"] = True

            stdout = asyncio.subprocess.PIPE
            stderr = asyncio.subprocess.PIPE
            stdin = asyncio.subprocess.DEVNULL
            try:
                if use_shell:
                    cmd = self._wrap_command_with_buffering(args) if (stream and not background) else args
                    process = await create_process(
                        asyncio.create_subprocess_shell,
                        cmd,
                        cwd=str(cwd),
                        env=env,
                        stdin=stdin,
                        stdout=stdout,
                        stderr=stderr,
                        **subprocess_kw,
                    )
                else:
                    exec_args = list(args)
                    if stream and not background:
                        exec_args = list(self._wrap_command_with_buffering(exec_args))
                    process = await create_process(
                        asyncio.create_subprocess_exec,
                        *exec_args,
                        cwd=str(cwd),
                        env=env,
                        stdin=asyncio.subprocess.DEVNULL,
                        stdout=stdout,
                        stderr=stderr,
                        **subprocess_kw,
                    )
            except OSError as exc:
                last_exec_error = exc
                if _is_windows_host() or exc.errno not in (errno.EACCES, errno.EPERM, errno.ENOENT):
                    raise
                if plan_index + 1 < len(plans):
                    continue
                break
            return process, resolved_shell

        raise build_error(
            StatusCode.SYS_OPERATION_SHELL_EXECUTION_ERROR,
            execution="_create_subprocess",
            error_msg=str(last_exec_error) if last_exec_error else "no executable shell candidate",
        )

    async def execute_cmd(
            self,
            command: str,
            *,
            cwd: Optional[str] = None,
            timeout: Optional[int] = 300,
            environment: Optional[Dict[str, str]] = None,
            options: Optional[Dict[str, Any]] = None,
            shell_type: Literal["auto", "cmd", "powershell", "bash", "sh"] = "auto",
    ) -> ExecuteCmdResult:
        """
        Asynchronously execute a command(shell mode only).

        Args:
            command: Command to execute.
            cwd: Working directory for command execution (default: current directory).
            timeout: Command execution timeout in seconds (default: 300 seconds).
            environment: Key-value dict of custom environment variables.
            options: Additional execution configuration options.
            shell_type: Shell to use, one of "auto"/"cmd"/"powershell"/"bash"/"sh" (default: "auto").

        Returns:
            ExecuteCmdResult: Execution result.
        """
        shell_type_enum = ShellType.from_str(shell_type)
        method_name = self.execute_cmd.__name__
        method_params = locals().copy()
        method_params.pop('self', None)

        start_time = asyncio.get_event_loop().time()
        sys_operation_logger.info("Start to execute cmd", event=self._create_sys_operation_event(
            event_type=LogEventType.SYS_OP_START,
            method_name=method_name,
            method_params=method_params
        ))

        def _create_exec_cmd_err(error_msg: str, data: Optional[ExecuteCmdData] = None) -> ExecuteCmdResult:
            """Create standard error result for cmd execution"""
            if data and hasattr(data, "exit_code") and data.exit_code is None:
                data.exit_code = -1
            err_result = build_operation_error_result(
                error_type=StatusCode.SYS_OPERATION_SHELL_EXECUTION_ERROR,
                msg_format_kwargs={"execution": "execute_cmd", "error_msg": error_msg},
                result_cls=ExecuteCmdResult,
                data=data
            )
            sys_operation_logger.error("Failed to execute cmd", event=self._create_sys_operation_event(
                event_type=LogEventType.SYS_OP_ERROR,
                method_name=method_name,
                method_params=method_params,
                method_result=self._safe_model_dump(err_result),
                method_exec_time_ms=(asyncio.get_event_loop().time() - start_time) * 1000
            ))
            return err_result

        if not command or not command.strip():
            return _create_exec_cmd_err(error_msg="command can not be empty")

        actual_cwd = None
        resolved_shell: Optional[str] = None
        try:
            # Resolve CWD
            actual_cwd = self._resolve_cwd(cwd)
            if not self._check_allowlist(command):
                return _create_exec_cmd_err(error_msg="command not allowed by allowlist",
                                            data=ExecuteCmdData(command=command, cwd=str(actual_cwd)))

            sandbox_err = self._check_shell_sandbox(command, actual_cwd)
            if sandbox_err:
                return _create_exec_cmd_err(
                    error_msg=f"Access denied: {sandbox_err}",
                    data=ExecuteCmdData(command=command, cwd=str(actual_cwd)),
                )

            # 框架层超时上限，防止 LLM 设置过长 timeout 导致 agent 长时间无响应
            _max_exec_cmd_timeout = int(os.getenv("JW_EXECUTE_CMD_MAX_TIMEOUT", "600"))
            timeout = min(timeout or 300, _max_exec_cmd_timeout)

            exec_env = OperationUtils.prepare_environment(environment)
            is_tui, tui_warning = self._detect_and_mitigate_tui(command, exec_env)
            if is_tui and tui_warning:
                sys_operation_logger.warning(
                    tui_warning,
                    event_type=LogEventType.SYS_OP_ERROR,
                    metadata={"command": command[:200]},
                )
            if os.name == "nt":
                system_encoding = self._detect_shell_encoding()
                if system_encoding and system_encoding.lower() not in ("utf-8", "utf8"):
                    lang_encoding = self._get_lang_encoding(system_encoding)
                    exec_env["LANG"] = f"C.{lang_encoding}"
            proc, resolved_shell = await self._create_subprocess(
                command, actual_cwd, exec_env, shell_type=shell_type_enum,
            )
            track_sid = _track_shell_process(proc)

            encoding = (options or {}).get("encoding", self._detect_shell_encoding())
            process_handler = OperationUtils.create_handler(process=proc, encoding=encoding, timeout=timeout)
            try:
                invoke_data = await process_handler.invoke()
            finally:
                _untrack_shell_process(track_sid, proc)
            invoke_exception = getattr(invoke_data, "exception", None)
            if isinstance(invoke_exception, asyncio.TimeoutError):
                return _create_exec_cmd_err(f"execution timeout after {timeout} seconds",
                                            data=ExecuteCmdData(
                                                command=command,
                                                cwd=str(actual_cwd),
                                                exit_code=invoke_data.exit_code,
                                                stdout=invoke_data.stdout,
                                                stderr=invoke_data.stderr,
                                                resolved_shell=resolved_shell,
                                            ))
            success_result = ExecuteCmdResult(
                code=StatusCode.SUCCESS.code,
                message="Command executed successfully",
                data=ExecuteCmdData(
                    command=command,
                    cwd=str(actual_cwd),
                    exit_code=invoke_data.exit_code,
                    stdout=invoke_data.stdout,
                    stderr=invoke_data.stderr,
                    resolved_shell=resolved_shell,
                )
            )
            sys_operation_logger.info("End to execute cmd", event=self._create_sys_operation_event(
                event_type=LogEventType.SYS_OP_END,
                method_name=method_name,
                method_params=method_params,
                method_result=self._safe_model_dump(success_result),
                method_exec_time_ms=(asyncio.get_event_loop().time() - start_time) * 1000,
            ))
            return success_result

        except Exception as e:
            return _create_exec_cmd_err(error_msg=f"unexpected error: {str(e)}",
                                        data=ExecuteCmdData(command=command, cwd=str(actual_cwd)))

    async def execute_cmd_stream(
            self,
            command: str,
            *,
            cwd: Optional[str] = None,
            timeout: Optional[int] = 300,
            environment: Optional[Dict[str, str]] = None,
            options: Optional[Dict[str, Any]] = None,
            shell_type: Literal["auto", "cmd", "powershell", "bash", "sh"] = "auto",
    ) -> AsyncIterator[ExecuteCmdStreamResult]:
        """
        Asynchronously execute a command streaming(shell mode only).

        Args:
            command: Command to execute.
            cwd: Working directory for command execution (default: current directory).
            timeout: Command execution timeout in seconds (default: 300 seconds).
            environment: Key-value dict of custom environment variables.
            options: Additional execution configuration options.
            shell_type: Shell to use, one of "auto"/"cmd"/"powershell"/"bash"/"sh" (default: "auto").

        Returns:
            AsyncIterator[ExecuteCmdStreamResult]: Streaming structured results.
        """
        shell_type_enum = ShellType.from_str(shell_type)
        method_name = self.execute_cmd_stream.__name__
        method_params = locals().copy()
        method_params.pop('self', None)

        start_time = asyncio.get_event_loop().time()
        sys_operation_logger.info("Start to execute cmd streaming", event=self._create_sys_operation_event(
            event_type=LogEventType.SYS_OP_START,
            method_name=method_name,
            method_params=method_params
        ))

        def _create_exec_cmd_stream_err(error_msg: str,
                                        data: Optional[ExecuteCmdChunkData] = None) -> ExecuteCmdStreamResult:
            """Create standardized error result for streaming command execution"""
            if data and hasattr(data, "exit_code") and data.exit_code is None:
                data.exit_code = -1
            err_result = build_operation_error_result(
                error_type=StatusCode.SYS_OPERATION_SHELL_EXECUTION_ERROR,
                msg_format_kwargs={"execution": "execute_cmd_stream", "error_msg": error_msg},
                result_cls=ExecuteCmdStreamResult,
                data=data
            )
            sys_operation_logger.error("Failed to execute cmd streaming", event=self._create_sys_operation_event(
                event_type=LogEventType.SYS_OP_ERROR,
                method_name=method_name,
                method_params=method_params,
                method_result=self._safe_model_dump(err_result),
                method_exec_time_ms=(asyncio.get_event_loop().time() - start_time) * 1000
            ))
            return err_result

        chunk_index = 0

        if not command or not command.strip():
            yield _create_exec_cmd_stream_err(
                error_msg="command can not be empty",
                data=ExecuteCmdChunkData(chunk_index=chunk_index, exit_code=-1)
            )
            return

        actual_cwd = None
        resolved_shell: Optional[str] = None
        try:
            actual_cwd = self._resolve_cwd(cwd)
            if not self._check_allowlist(command):
                yield _create_exec_cmd_stream_err(
                    error_msg="command not allowed by allowlist",
                    data=ExecuteCmdChunkData(chunk_index=chunk_index, exit_code=-1))
                return

            sandbox_err = self._check_shell_sandbox(command, actual_cwd)
            if sandbox_err:
                yield _create_exec_cmd_stream_err(
                    error_msg=f"Access denied: {sandbox_err}",
                    data=ExecuteCmdChunkData(chunk_index=chunk_index, exit_code=-1),
                )
                return

            # 框架层超时上限，防止 LLM 设置过长 timeout 导致 agent 长时间无响应
            _max_exec_cmd_timeout = int(os.getenv("JW_EXECUTE_CMD_MAX_TIMEOUT", "600"))
            timeout = min(timeout or 300, _max_exec_cmd_timeout)

            exec_env = OperationUtils.prepare_environment(environment)
            is_tui, tui_warning = self._detect_and_mitigate_tui(command, exec_env)
            if is_tui and tui_warning:
                sys_operation_logger.warning(
                    tui_warning,
                    event_type=LogEventType.SYS_OP_ERROR,
                    metadata={"command": command[:200]},
                )
            if os.name == "nt":
                system_encoding = self._detect_shell_encoding()
                if system_encoding and system_encoding.lower() not in ("utf-8", "utf8"):
                    lang_encoding = self._get_lang_encoding(system_encoding)
                    exec_env["LANG"] = f"C.{lang_encoding}"
            process, resolved_shell = await self._create_subprocess(
                command, actual_cwd, exec_env, shell_type=shell_type_enum, stream=True,
            )
            track_sid = _track_shell_process(process)

            chunk_size = (options or {}).get("chunk_size", 1024)
            encoding = (options or {}).get("encoding", self._detect_shell_encoding())
            process_handler = OperationUtils.create_handler(process=process, chunk_size=chunk_size, encoding=encoding,
                                                            timeout=timeout)

            def _stream_event_trans(stream_event_data: StreamEvent, data_idx: int) -> Optional[ExecuteCmdStreamResult]:
                """Transform raw StreamEvent to structured ExecuteCmdStreamResult"""

                def _handle_std_out_err(event: StreamEvent, idx: int) -> ExecuteCmdStreamResult:
                    """Handle STDOUT/STDERR stream events"""
                    chunk_data = ExecuteCmdChunkData(
                        text=event.data,
                        type=event.type.value,
                        chunk_index=idx,
                        resolved_shell=resolved_shell,
                    )
                    stream_result = ExecuteCmdStreamResult(
                        code=StatusCode.SUCCESS.code,
                        message=f"Get {chunk_data.type} stream successfully",
                        data=chunk_data
                    )
                    sys_operation_logger.debug("Receive execute cmd stream", event=self._create_sys_operation_event(
                        event_type=LogEventType.SYS_OP_STREAM,
                        method_name=method_name,
                        method_params=method_params,
                        method_result=self._safe_model_dump(stream_result),
                        method_exec_time_ms=(asyncio.get_event_loop().time() - start_time) * 1000
                    ))
                    return stream_result

                def _handle_exec_error(event: StreamEvent, idx: int) -> ExecuteCmdStreamResult:
                    """Handle execution error events"""
                    chunk_data = ExecuteCmdChunkData(chunk_index=idx, exit_code=-1, resolved_shell=resolved_shell)
                    error_msg = f"execution receive error: {event.data}"
                    return _create_exec_cmd_stream_err(error_msg, chunk_data)

                def _handle_process_exit(event: StreamEvent, idx: int) -> ExecuteCmdStreamResult:
                    """Handle process exit event (final chunk)"""
                    exit_code = event.data
                    chunk_data = ExecuteCmdChunkData(
                        chunk_index=idx,
                        exit_code=exit_code,
                        resolved_shell=resolved_shell,
                    )
                    exit_result = ExecuteCmdStreamResult(
                        code=StatusCode.SUCCESS.code,
                        message="Command executed successfully",
                        data=chunk_data
                    )
                    sys_operation_logger.info("End to execute cmd streaming", event=self._create_sys_operation_event(
                        event_type=LogEventType.SYS_OP_END,
                        method_name=method_name,
                        method_params=method_params,
                        method_result=self._safe_model_dump(exit_result),
                        method_exec_time_ms=(asyncio.get_event_loop().time() - start_time) * 1000,
                    ))
                    return exit_result

                event_handler_map: dict[StreamEventType, Any] = {
                    StreamEventType.STDOUT: _handle_std_out_err,
                    StreamEventType.STDERR: _handle_std_out_err,
                    StreamEventType.ERROR: _handle_exec_error,
                    StreamEventType.EXIT: _handle_process_exit
                }
                handler = event_handler_map.get(stream_event_data.type)
                if handler is None:
                    sys_operation_logger.warning("Failed to get event handler", event=self._create_sys_operation_event(
                        event_type=LogEventType.SYS_OP_ERROR,
                        method_name=method_name,
                        metadata={"stream_type": stream_event_data.type.value}
                    ))
                    return None
                else:
                    return handler(stream_event_data, data_idx)

            try:
                async for chunk in process_handler.stream():
                    modify_data = _stream_event_trans(chunk, chunk_index)
                    if modify_data:
                        yield modify_data
                        chunk_index += 1
                    if chunk.type in (StreamEventType.ERROR, StreamEventType.EXIT):
                        return
            finally:
                _untrack_shell_process(track_sid, process)

        except Exception as e:
            yield _create_exec_cmd_stream_err(error_msg=f"unexpected error: {str(e)}",
                                              data=ExecuteCmdChunkData(chunk_index=chunk_index, exit_code=-1))
            return

    async def execute_cmd_background(
            self,
            command: str,
            *,
            cwd: Optional[str] = None,
            environment: Optional[Dict[str, str]] = None,
            grace: Optional[float] = None,
            shell_type: Literal["auto", "cmd", "powershell", "bash", "sh"] = "auto",
    ) -> ExecuteCmdBackgroundResult:
        """
        Launch a command in the background and return immediately with its PID.

        Args:
            command: Command to execute.
            cwd: Working directory for command execution (default: current directory).
            environment: Key-value dict of custom environment variables.
            grace: Seconds to wait for early failure detection. When omitted, uses
                ``BASH_BACKGROUND_GRACE_SECONDS`` or 5.0 seconds.
            shell_type: Shell to use, one of "auto"/"cmd"/"powershell"/"bash"/"sh" (default: "auto").

        Returns:
            ExecuteCmdBackgroundResult: Result containing the process PID.
        """
        shell_type_enum = ShellType.from_str(shell_type)
        method_name = self.execute_cmd_background.__name__
        method_params = locals().copy()
        method_params.pop('self', None)

        start_time = asyncio.get_event_loop().time()
        sys_operation_logger.info("Start to execute cmd background", event=self._create_sys_operation_event(
            event_type=LogEventType.SYS_OP_START,
            method_name=method_name,
            method_params=method_params
        ))

        def _create_exec_cmd_background_err(
                error_msg: str,
                data: Optional[ExecuteCmdBackgroundData] = None
        ) -> ExecuteCmdBackgroundResult:
            err_result = build_operation_error_result(
                error_type=StatusCode.SYS_OPERATION_SHELL_EXECUTION_ERROR,
                msg_format_kwargs={"execution": "execute_cmd_background", "error_msg": error_msg},
                result_cls=ExecuteCmdBackgroundResult,
                data=data
            )
            sys_operation_logger.error("Failed to execute cmd background", event=self._create_sys_operation_event(
                event_type=LogEventType.SYS_OP_ERROR,
                method_name=method_name,
                method_params=method_params,
                method_result=self._safe_model_dump(err_result),
                method_exec_time_ms=(asyncio.get_event_loop().time() - start_time) * 1000
            ))
            return err_result

        if not command or not command.strip():
            return _create_exec_cmd_background_err(error_msg="command can not be empty")

        actual_cwd = None
        try:
            actual_cwd = self._resolve_cwd(cwd)
            if not self._check_allowlist(command):
                return _create_exec_cmd_background_err(
                    error_msg="command not allowed by allowlist",
                    data=ExecuteCmdBackgroundData(command=command, cwd=str(actual_cwd)))

            sandbox_err = self._check_shell_sandbox(command, actual_cwd)
            if sandbox_err:
                return _create_exec_cmd_background_err(
                    error_msg=f"Access denied: {sandbox_err}",
                    data=ExecuteCmdBackgroundData(command=command, cwd=str(actual_cwd)),
                )

            exec_env = OperationUtils.prepare_environment(environment)
            grace = _resolve_background_grace_seconds(grace)
            process, _ = await self._create_subprocess(
                command, actual_cwd, exec_env, shell_type=shell_type_enum, background=True
            )
            track_sid = _track_shell_process(process)

            process_handler = OperationUtils.create_handler(process=process)
            pid, err = await process_handler.background(grace=grace)
            if err:
                _untrack_shell_process(track_sid, process)
                pipe_out = await _collect_exited_pipe_output(process)
                return _create_exec_cmd_background_err(
                    error_msg=f"background command failed: {err}",
                    data=ExecuteCmdBackgroundData(
                        command=command,
                        cwd=str(actual_cwd),
                        pid=pid,
                        stdout=pipe_out["stdout"],
                        stderr=pipe_out["stderr"],
                        exit_code=process.returncode,
                        status="exited",
                    ))

            _start_background_pipe_discard(process)
            success_result = ExecuteCmdBackgroundResult(
                code=StatusCode.SUCCESS.code,
                message="Background command started successfully",
                data=ExecuteCmdBackgroundData(
                    command=command,
                    cwd=str(actual_cwd),
                    pid=pid,
                    status="started",
                )
            )
            sys_operation_logger.info("End to execute cmd background", event=self._create_sys_operation_event(
                event_type=LogEventType.SYS_OP_END,
                method_name=method_name,
                method_params=method_params,
                method_result=self._safe_model_dump(success_result),
                method_exec_time_ms=(asyncio.get_event_loop().time() - start_time) * 1000
            ))
            return success_result

        except Exception as e:
            return _create_exec_cmd_background_err(
                error_msg=f"unexpected error: {str(e)}",
                data=ExecuteCmdBackgroundData(command=command, cwd=str(actual_cwd)) if actual_cwd else None)

    def _check_allowlist(self, command: str) -> bool:
        """Check if command is in allowlist."""
        if not hasattr(self._run_config, 'shell_allowlist') or not self._run_config.shell_allowlist:
            return True

        cmd_prefix = command.split()[0] if command.strip() else ""
        return any(cmd_prefix == allowed or cmd_prefix.endswith(os.sep + allowed)
                   for allowed in self._run_config.shell_allowlist)

    def _resolve_cwd(self, cwd: Optional[str]) -> pathlib.Path:
        """Resolve CWD: explicit param -> ContextVar -> os.getcwd()."""
        from openjiuwen.core.sys_operation.cwd import get_cwd

        if not cwd:
            return pathlib.Path(get_cwd())

        target = pathlib.Path(cwd).expanduser()
        if not target.is_absolute():
            target = pathlib.Path(get_cwd()) / target
        # Process cwd needs only lexical normalization: the canonical view for
        # containment is derived by _check_shell_sandbox (is_within_resolved)
        # from the candidate itself.  Keeping native resolution out of this
        # per-command path removes one more place a filter-driver filesystem
        # can block or raise WinError 998.
        return _path_safety.lexical_path(target)

    def _detect_and_mitigate_tui(self, command: str, exec_env: Dict[str, str]) -> Tuple[bool, Optional[str]]:
        """检测 TUI/PTY 依赖命令并注入缓解环境变量。

        Returns:
            (is_tui_detected, warning_message_or_None)
        """
        if os.getenv("JW_TUI_DETECTION_ENABLED", "true").strip().lower() in ("0", "false", "no", "off"):
            return False, None
        for pattern, description, auto_env in self._TUI_COMMAND_PATTERNS:
            if pattern.search(command):
                if auto_env:
                    for key, value in auto_env.items():
                        if key not in exec_env:
                            exec_env[key] = value
                return True, f"TUI command detected: {description} (auto-mitigated)"
        return False, None

    # ── sandbox helpers ───────────────────────────────────────

    @staticmethod
    def _is_within(path: pathlib.Path, root: pathlib.Path) -> bool:
        """Return True when path is equal to or nested under root."""
        return _path_safety.is_within(path, root)

    def _get_sandbox_roots(self) -> list[pathlib.Path] | None:
        """Return resolved sandbox roots when restrict_to_sandbox is active, else None."""
        if not getattr(self._run_config, "restrict_to_sandbox", False):
            return None
        from openjiuwen.core.sys_operation.cwd import get_cwd, get_project_root, get_workspace

        configured = getattr(self._run_config, "sandbox_root", None)
        if configured:
            raw_roots = list(configured)
        else:
            # cwd is its own root: the three layers are independent, so a
            # member running in the project dir (or a worktree) with a private
            # workspace elsewhere would otherwise be locked out of its own cwd.
            raw_roots = [p for p in (get_workspace(), get_project_root(), get_cwd()) if p]
        resolved = [_path_safety.safe_resolve(r) for r in raw_roots]
        return resolved or None

    def _get_lexical_sandbox_roots(self) -> list[pathlib.Path]:
        """Return the configured sandbox roots as configured (unresolved).

        Used only by the degraded containment branch: when the candidate could
        not be resolved, a symlinked root (macOS ``/var``, a workspace
        junction) must still accept its own lexical children.
        """
        if not getattr(self._run_config, "restrict_to_sandbox", False):
            return []
        from openjiuwen.core.sys_operation.cwd import get_cwd, get_project_root, get_workspace

        configured = getattr(self._run_config, "sandbox_root", None)
        if configured:
            raw_roots = list(configured)
        else:
            raw_roots = [p for p in (get_workspace(), get_project_root(), get_cwd()) if p]
        return [_path_safety.lexical_path(r) for r in raw_roots]

    def _extract_abs_paths(self, command: str) -> list[pathlib.PurePath]:
        """Extract absolute filesystem paths explicitly referenced in a shell command string.

        Covers Windows-style (``D:\\…``) and, on non-Windows hosts, Unix-style (``/…``)
        absolute paths.  Variable-interpolated paths (``$var``) are not detected by
        design — static analysis of shell variables is out of scope.
        """
        results: list[pathlib.PurePath] = []
        for m in _QUOTED_WINDOWS_PATH_PATTERN.finditer(command):
            # Use PureWindowsPath (cross-platform) to avoid WindowsPath instantiation on non-Windows hosts.
            results.append(pathlib.PureWindowsPath(m.group("path")))
        for m in _UNQUOTED_WINDOWS_PATH_PATTERN.finditer(command):
            results.append(pathlib.PureWindowsPath(m.group("path")))
        if os.name != "nt":
            # Skip well-known virtual/system paths that are never real data dirs.
            system_prefixes = ("/dev/", "/proc/", "/sys/")
            for m in _UNIX_ABS_PATH_PATTERN.finditer(command):
                raw = m.group(1)
                if not any(raw.startswith(pfx) for pfx in system_prefixes):
                    results.append(pathlib.Path(raw))
        return results

    def _check_shell_sandbox(self, command: str, actual_cwd: pathlib.Path) -> str | None:
        """Return an error string when the command or cwd violates the sandbox, else None.

        Checks two things:
        1. The working directory (``actual_cwd``) must be within a sandbox root.
        2. Every absolute path explicitly referenced in ``command`` must also be within
           a sandbox root.
        """
        roots = self._get_sandbox_roots()
        if not roots:
            return None
        lexical_roots = self._get_lexical_sandbox_roots()

        # Containment decides from the resolved view when available, and
        # falls back to the lexical view only when resolution failed.  The
        # two candidate views are never OR-ed: accepting either would let a
        # symlink inside the sandbox reach a target outside it.  In the
        # fallback the configured (lexical) roots are consulted too, so a
        # symlinked root does not reject its own children.
        if not _path_safety.is_within_resolved(
            pathlib.Path(actual_cwd), roots, lexical_roots=lexical_roots
        ):
            return (
                f"shell workdir {actual_cwd} is outside sandbox "
                f"{[str(r) for r in roots]}"
            )

        for abs_path in self._extract_abs_paths(command):
            if not _path_safety.is_within_resolved(
                pathlib.Path(abs_path), roots, lexical_roots=lexical_roots
            ):
                return (
                    f"command references path {abs_path} outside sandbox "
                    f"{[str(r) for r in roots]}"
                )

        return None

    def _wrap_command_with_buffering(self, command: str | list[str]) -> str | list[str]:
        """Wrap a command with OS-specific line-buffering, preserving argv form.

        Exec-form argv cannot be passed through a shell string (that would
        reintroduce the /bin/sh dependency this module is removing), so for
        POSIX argv plans the buffering tool is prefixed as argv instead.
        """
        os_name = platform.system().lower()
        if isinstance(command, str):
            wrapper = self._BUFFERING_WRAPPERS.get(os_name)
            return wrapper(command) if wrapper else command
        if os_name == "linux":
            stdbuf = shutil.which("stdbuf")
            if stdbuf:
                return [stdbuf, "-oL", "-eL", *command]
        elif os_name == "darwin":
            script = shutil.which("script")
            if script:
                return [script, "-q", "/dev/null", *command]
        return command

    @staticmethod
    def _detect_shell_encoding() -> str:
        """Detect the shell output encoding for the current system.
        """

        try:
            encoding = locale.getpreferredencoding(False)
            return encoding if encoding else "utf-8"
        except Exception:
            return "utf-8"

    @staticmethod
    def _get_lang_encoding(encoding: str) -> str:
        """Convert encoding name to LANG-style encoding name using Python's codec registry.

        Args:
            encoding: Python encoding name (e.g., 'cp936', 'gbk', 'utf-8')

        Returns:
            LANG-style encoding name (e.g., 'GBK', 'UTF-8')
        """
        try:
            info = codecs.lookup(encoding)
            return info.name.upper()
        except LookupError:
            return encoding.upper()
