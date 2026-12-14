# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

import asyncio
import codecs
import locale
import os
import platform
import re
import shlex
import shutil
import tempfile
import uuid
from typing import Optional, Dict, Any, AsyncIterator, Callable, List, Literal, Tuple

import pathlib
from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.logging import LogEventType, sys_operation_logger
from openjiuwen.core.sys_operation.local.utils import OperationUtils, StreamEvent, StreamEventType
from openjiuwen.core.sys_operation.local.output_encoding import decode_command_output
from openjiuwen.core.sys_operation.local.windows_elevation import observed_launch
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
    SHELL_PROCESS_REGISTRY,
    adopt_shell_process,
    finish_shell_spawn,
    register_shell_process,
    reserve_shell_spawn,
    resolve_shell_session_id,
    terminate_shell_process,
    unregister_shell_process,
)
from openjiuwen.core.sys_operation._process_owner import (
    await_posix_process_group,
    create_process_owner,
    loop_supports_process_group_kwarg,
    wrap_posix_command,
)


_POWERSHELL_TOKENS = (
    "powershell ", "powershell.exe ", "pwsh ", "pwsh.exe ",
    "get-childitem", "set-location", "remove-item", "test-path",
    "join-path", "select-object", "where-object", "foreach-object",
    "invoke-webrequest", "invoke-restmethod", "out-file", "start-process",
    "$env:", "$psversiontable", "$null", "$true", "$false",
)

_PS_VARIABLE_PATTERN = re.compile(r"(^|[\s;(])\$[A-Za-z_][A-Za-z0-9_]*")
# `$name = ...` assignments are PowerShell-only; bash assigns without the `$` sigil.
_PS_ASSIGNMENT_PATTERN = re.compile(r"(^|[\s;(])\$[A-Za-z_][A-Za-z0-9_]*\s*[-+*/]?=(?!=)")
_POWERSHELL_EXECUTABLE_PATTERN = re.compile(r"^\s*(?:powershell(?:\.exe)?|pwsh(?:\.exe)?)\b", re.IGNORECASE)
_POWERSHELL_COMMAND_ARG_PATTERN = re.compile(r"(?is)(?:^|\s)-(?:command|c)\s+(?P<script>.+)\s*$")
_POWERSHELL_CANDIDATES = ("pwsh", "powershell", "powershell.exe")
_POSIX_COMMANDS = frozenset({
    "ls", "grep", "egrep", "fgrep", "cat", "head", "tail", "find", "rm",
    "cp", "mv", "touch", "chmod", "chown", "sed", "awk", "gawk", "cut",
    "sort", "uniq", "wc", "du", "df", "pwd", "which", "mkdir",
})
_BASH_CONTROL_FLOW_PATTERNS = (
    re.compile(
        r"(?is)(?:^|[;\r\n])\s*for\s+(?:[A-Za-z_][A-Za-z0-9_]*\s+in\b|\(\().*?"
        r"(?:;|[\r\n])\s*do\b.*?(?:;|[\r\n])\s*done\b"
    ),
    re.compile(
        r"(?is)(?:^|[;\r\n])\s*(?:while|until)\b.*?"
        r"(?:;|[\r\n])\s*do\b.*?(?:;|[\r\n])\s*done\b"
    ),
    re.compile(
        r"(?is)(?:^|[;\r\n])\s*if\b.*?"
        r"(?:;|[\r\n])\s*then\b.*?(?:;|[\r\n])\s*fi\b"
    ),
)
_QUOTED_WINDOWS_PATH_PATTERN = re.compile(r"(?P<quote>['\"])(?P<path>[A-Za-z]:\\[^'\"]+)(?P=quote)")
_UNQUOTED_WINDOWS_PATH_PATTERN = re.compile(r"(?<![\w/])(?P<path>[A-Za-z]:\\[^\s|&;]+)")
# Unix-style absolute paths (/some/path). Requires ≥1 non-separator char after '/' so bare '/'
# and short escape sequences (/n, /t …) are excluded.
_UNIX_ABS_PATH_PATTERN = re.compile(r"(?:^|[\s\"'(=,])(/[a-zA-Z0-9_.][^\s\"'|&;()*?]*)")


def _track_shell_process(proc: asyncio.subprocess.Process) -> str | None:
    sid = resolve_shell_session_id()
    if sid:
        register_shell_process(sid, proc)
    return sid


def _untrack_shell_process(session_id: str | None, proc: asyncio.subprocess.Process) -> None:
    if session_id:
        unregister_shell_process(session_id, proc)


_MAX_CAPTURE_BYTES = 1_000_000
_CAPTURE_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def _validate_capture_task_id(task_id: str) -> Optional[str]:
    if not task_id or not _CAPTURE_TASK_ID_RE.fullmatch(task_id):
        return "invalid task_id: only letters, digits, '.', '_' and '-' are allowed"
    return None


def _validate_capture_path(path: Optional[str], label: str) -> Optional[str]:
    if path is None:
        return None
    if not isinstance(path, str) or not path.strip() or "\x00" in path:
        return f"invalid {label}"
    candidate = pathlib.Path(path)
    if not candidate.is_absolute():
        return f"{label} must be an absolute path"
    if ".." in candidate.parts:
        return f"{label} must not contain '..'"
    return None


def _read_capture(
        path: Optional[str],
        encoding: Optional[str] = None,
        max_bytes: Optional[int] = None,
) -> str:
    """Read a captured output file and decode it.

    Without an explicit encoding the bytes go through the UTF-8-first
    heuristic from output_encoding.decode_command_output — the same decoder
    the PIPE path uses — so UTF-8 output is not mangled on hosts whose
    locale is GBK/cp936.  max_bytes=None reads the whole capture (old-path
    equivalence); a cap is only used for the partial preview of detached
    commands.
    """
    if not path:
        return ""
    try:
        with open(path, "rb") as handle:
            data = handle.read(max_bytes)
    except OSError:
        return ""
    return decode_command_output(data, encoding)


def _open_capture_file(path: str):
    """Create parent directories and open a binary capture file for background output."""
    pathlib.Path(path).parent.mkdir(parents=True, exist_ok=True)
    return open(path, "wb")


def _cleanup_capture(
        stdout_path: Optional[str],
        stderr_path: Optional[str],
        temp_dir: Optional[pathlib.Path],
) -> None:
    if temp_dir is None:
        # The capture paths were provided by the caller: they are not ours
        # to delete (e.g. a host runtime may still need to read them).
        return
    temp_root = temp_dir.resolve()
    for path in (stdout_path, stderr_path):
        if not path:
            continue
        try:
            # In mixed-call cases only one path lives in our temp_dir; a
            # caller-supplied path must survive the cleanup.
            if pathlib.Path(path).resolve().parent != temp_root:
                continue
            os.remove(path)
        except OSError:
            pass
    try:
        os.rmdir(temp_dir)
    except OSError:
        pass


def _looks_like_powershell(command: str) -> bool:
    lowered = (command or "").strip().lower()
    if not lowered:
        return False
    if any(token in lowered for token in _POWERSHELL_TOKENS):
        return True
    if "@'" in command or '@"' in command:
        return True
    if _PS_ASSIGNMENT_PATTERN.search(command):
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


def _available_sh() -> str | None:
    if os.name == "nt":
        for bash_path in (_available_git_bash(),):
            if bash_path:
                sh_path = pathlib.Path(bash_path).parent.parent / "usr" / "bin" / "sh.exe"
                if sh_path.exists():
                    return str(sh_path)
    return shutil.which("sh")


def _strip_matching_quotes(value: str) -> str:
    stripped = value.strip()
    if len(stripped) >= 2 and stripped[0] == stripped[-1] and stripped[0] in {'"', "'"}:
        return stripped[1:-1]
    return stripped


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
    command = command or ""
    if any(pattern.search(command) for pattern in _BASH_CONTROL_FLOW_PATTERNS):
        return True
    return any(_segment_base_command(segment) in _POSIX_COMMANDS for segment in _split_shell_segments(command))


def _normalize_windows_paths_for_bash(command: str) -> str:
    def replace_path(match: re.Match[str]) -> str:
        value = match.group("path").replace("\\", "/")
        quote = match.groupdict().get("quote")
        return f"{quote}{value}{quote}" if quote else value

    normalized = _QUOTED_WINDOWS_PATH_PATTERN.sub(replace_path, command)
    return _UNQUOTED_WINDOWS_PATH_PATTERN.sub(replace_path, normalized)


async def _reap_despite_cancellation(process: asyncio.subprocess.Process) -> None:
    """Wait for *process* to exit without letting cancellation abandon the reap.

    A cancelled task raises CancelledError at every await until the cancellation
    is handled, so a plain ``await process.wait()`` in a cleanup path can be cut
    short by a second cancel. Shield the wait and keep retrying until it finishes
    or the 5s reap budget elapses; the caller re-raises the original error afterwards.
    """
    reap = asyncio.ensure_future(process.wait())
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 5.0
    while not reap.done():
        remaining = deadline - loop.time()
        if remaining <= 0:
            break
        try:
            await asyncio.wait_for(asyncio.shield(reap), timeout=remaining)
        except asyncio.CancelledError:
            continue
        except Exception:  # noqa: BLE001 - cleanup must not mask the original spawn error
            break
    if not reap.done():
        reap.cancel()
    elif not reap.cancelled():
        reap.exception()  # Retrieve a failed wait so it is not reported as unhandled.


@operation(name="shell", mode=OperationMode.LOCAL, description="local shell operation")
class ShellOperation(BaseShellOperation):
    """Shell operation"""

    supports_background_fallback = True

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

    # Overlapping shell danger checks live in PermissionEngine builtin rules.
    # Keep this table empty; only honor host-supplied run_config.dangerous_patterns.
    _DANGEROUS_PATTERNS: List[Tuple[re.Pattern, str]] = []

    _BUFFERING_WRAPPERS: Dict[str, Callable[[str], str]] = {
        "windows": lambda cmd: cmd,
        "linux": lambda cmd: f"stdbuf -oL -eL /bin/sh -c {shlex.quote(cmd)}",
        "darwin": lambda cmd: f"script -q /dev/null /bin/sh -c {shlex.quote(cmd)}",
    }

    @staticmethod
    def _resolve_execution_plan(command: str, shell_type: ShellType) -> tuple[list[str] | str, bool, str]:
        """Resolve command execution plan based on shell_type.

        Returns:
            (args_or_cmd, use_shell, resolved_shell_name):
            - args_or_cmd: arg list for create_subprocess_exec, or str for create_subprocess_shell
            - use_shell: True → create_subprocess_shell, False → create_subprocess_exec
            - resolved_shell_name: resolved shell name (for logging)
        """
        is_windows = os.name == "nt"

        if is_windows:
            if shell_type == ShellType.AUTO:
                powershell_command = _unwrap_powershell_command(command)
                if powershell_command is not None:
                    exe = _available_powershell()
                    return [exe, "-NoProfile", "-NonInteractive", "-Command", powershell_command], False, "powershell"
                if _looks_like_powershell(command):
                    exe = _available_powershell()
                    return [exe, "-NoProfile", "-NonInteractive", "-Command", command], False, "powershell"
                if _looks_like_posix(command):
                    exe = _available_bash(allow_wsl=False)
                    if exe:
                        return [exe, "-lc", _normalize_windows_paths_for_bash(command)], False, "bash"
                # A bare `$name` is shared by bash and PowerShell, so only use it after POSIX detection.
                if _PS_VARIABLE_PATTERN.search(command):
                    exe = _available_powershell()
                    return [exe, "-NoProfile", "-NonInteractive", "-Command", command], False, "powershell"
                return command, True, "cmd"
            if shell_type == ShellType.POWERSHELL:
                exe = _available_powershell()
                command = _unwrap_powershell_command(command) or command
                return [exe, "-NoProfile", "-NonInteractive", "-Command", command], False, "powershell"
            if shell_type == ShellType.CMD:
                return command, True, "cmd"
            if shell_type in {ShellType.BASH, ShellType.SH}:
                exe = _available_bash() if shell_type == ShellType.BASH else _available_sh()
                if not exe:
                    raise build_error(StatusCode.SYS_OPERATION_SHELL_EXECUTION_ERROR,
                                      execution="_resolve_execution_plan",
                                      error_msg=f"shell '{shell_type.value}' is not available on this system")
                return [exe, "-lc" if shell_type == ShellType.BASH else "-c",
                        _normalize_windows_paths_for_bash(command)], False, shell_type.value
            raise build_error(StatusCode.SYS_OPERATION_SHELL_EXECUTION_ERROR,
                              execution="_resolve_execution_plan",
                              error_msg=f"unsupported shell_type for Windows: {shell_type.value}")

        # Non-Windows: auto and sh both use create_subprocess_shell (OS default /bin/sh)
        if shell_type in {ShellType.AUTO, ShellType.SH}:
            return command, True, "sh"
        if shell_type == ShellType.BASH:
            exe = shutil.which("bash") or "/bin/bash"
            return [exe, "-lc", command], False, "bash"
        if shell_type == ShellType.POWERSHELL:
            exe = shutil.which("pwsh") or shutil.which("powershell")
            if not exe:
                raise build_error(StatusCode.SYS_OPERATION_SHELL_EXECUTION_ERROR,
                                  execution="_resolve_execution_plan",
                                  error_msg="shell 'powershell' is not available on this system")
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
        stdout_path: Optional[str] = None,
        stderr_path: Optional[str] = None,
    ) -> asyncio.subprocess.Process:
        """Create an asyncio subprocess with the appropriate shell.

        Args:
            command: Shell command to execute.
            cwd: Working directory.
            env: Environment variables.
            shell_type: Shell selection (auto/cmd/powershell/bash/sh).
            background: If True, detach I/O from the parent.
            stream: If True, apply OS-specific buffering wrapper for
                real-time line output (e.g. ``script`` on macOS).  Only
                meaningful for streaming execution; one-shot
                ``execute_cmd`` should pass False to avoid PTY side
                effects such as git launching a pager.
            stdout_path: Optional file path that receives background stdout.
            stderr_path: Optional file path that receives background stderr.

        Returns:
            asyncio.subprocess.Process
        """
        args, use_shell, _ = self._resolve_execution_plan(command, shell_type)

        stdout_handle = None
        stderr_handle = None
        if background:
            stdin = asyncio.subprocess.DEVNULL
            if stdout_path:
                stdout_handle = _open_capture_file(stdout_path)
                stdout = stdout_handle
            else:
                stdout = asyncio.subprocess.DEVNULL
            if stderr_path:
                stderr_handle = _open_capture_file(stderr_path)
                stderr = stderr_handle
            else:
                # Keep stderr readable during early-failure detection. AsyncProcessHandler
                # drains it after the grace period too, so verbose long-running processes
                # cannot block on a full pipe.
                stderr = asyncio.subprocess.PIPE
        else:
            stdout = asyncio.subprocess.PIPE
            stderr = asyncio.subprocess.PIPE
            stdin = asyncio.subprocess.DEVNULL

        ticket = reserve_shell_spawn()
        owner = None
        creation = None
        process = None
        try:
            from openjiuwen.core.sys_operation.local.process_launcher import get_process_launcher

            launcher = get_process_launcher()
            if launcher is not None and os.name == "nt":
                async def spawn_before_resume(*_argv, **options):
                    nonlocal creation, process
                    if use_shell:
                        spawn = asyncio.create_subprocess_shell(args, **options)
                    else:
                        spawn = asyncio.create_subprocess_exec(*args, **options)
                    creation = asyncio.create_task(spawn)
                    process = await asyncio.shield(creation)
                    # The launcher owns the Job and resumes the suspended child.
                    # Register it before returning control to the launcher.
                    adopt_shell_process(ticket, process, None)
                    return process

                argv = ("cmd.exe", "/c", args) if use_shell else args
                return await launcher(
                    spawn_before_resume, *argv, cwd=str(cwd), env=env, stdin=stdin, stdout=stdout, stderr=stderr,
                )
            owner = create_process_owner()
            subprocess_kw = owner.spawn_options() if owner is not None else {}
            if use_shell:
                args = self._wrap_command_with_buffering(args) if (stream and not background) else args
            pending_process_group = None
            if owner is not None and os.name != "nt":
                # Joining a guardian in another session would fail with EPERM.
                # Detach only the command's tty, then exec in the anchored group.
                process_group = subprocess_kw.get("process_group")
                args = wrap_posix_command(
                    ["/bin/sh", "-c", args] if use_shell else args,
                    process_group=process_group,
                )
                use_shell = False
                # uvloop rejects process_group; the POSIX helper joins the group.
                # Keep membership confirmation pending until after spawn returns.
                if process_group is not None and not loop_supports_process_group_kwarg():
                    subprocess_kw = {key: value for key, value in subprocess_kw.items() if key != "process_group"}
                    pending_process_group = process_group
            if use_shell:
                creation = asyncio.create_task(asyncio.create_subprocess_shell(
                    args, cwd=str(cwd), env=env, stdin=stdin, stdout=stdout, stderr=stderr, **subprocess_kw,
                ))
            else:
                creation = asyncio.create_task(asyncio.create_subprocess_exec(
                    *args, cwd=str(cwd), env=env, stdin=stdin, stdout=stdout, stderr=stderr, **subprocess_kw,
                ))
            # Cancellation must not lose a newly created process before it can
            # be assigned to its owner (especially a suspended Windows process).
            process = await asyncio.shield(creation)
            if pending_process_group is not None:
                # Close the uvloop-only race: do not treat the spawn as owned
                # until group membership is established or confirmed.
                await await_posix_process_group(process.pid, pending_process_group)
            if owner is not None:
                owner.attach(process.pid)
            adopt_shell_process(ticket, process, owner)
            return process
        except BaseException:
            if creation is not None and process is None:
                while not creation.done():
                    try:
                        await asyncio.shield(creation)
                    except asyncio.CancelledError:
                        continue  # Complete ownership cleanup even after repeated cancellation.
                    except Exception:
                        break  # The original spawn error is re-raised below.
                if not creation.cancelled() and creation.exception() is None:
                    process = creation.result()
            try:
                if owner is not None:
                    owner.close()
            finally:
                # An unassigned Windows child is suspended, so closing an empty
                # Job alone cannot stop it after an assignment failure.
                if process is not None:
                    terminate_shell_process(process)
                    # Reap even under repeated cancellation, so a child spawned
                    # before ownership (e.g. during the uvloop group handoff)
                    # is fully cleaned up before the error propagates.
                    await _reap_despite_cancellation(process)
            raise
        finally:
            finish_shell_spawn(ticket)
            if stdout_handle is not None:
                stdout_handle.close()
            if stderr_handle is not None:
                stderr_handle.close()

    async def execute_cmd(
            self,
            command: str,
            *,
            cwd: Optional[str] = None,
            timeout: Optional[int] = 300,
            environment: dict[str, str | None] | None = None,
            options: Optional[Dict[str, Any]] = None,
            shell_type: Literal["auto", "cmd", "powershell", "bash", "sh"] = "auto",
    ) -> ExecuteCmdResult:
        """
        Asynchronously execute a command(shell mode only).

        Args:
            command: Command to execute.
            cwd: Working directory for command execution (default: current directory).
            timeout: Command execution timeout in seconds (default: 300 seconds).
                Explicit budgets are not shortened by an additional local shell cap.
            environment: Variable overrides; null values remove inherited variables.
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
        try:
            # Resolve CWD
            actual_cwd = self._resolve_cwd(cwd)
            blocked = self._check_command_safety(command)
            if blocked:
                return _create_exec_cmd_err(error_msg=f"command rejected for safety: {blocked}",
                                            data=ExecuteCmdData(command=command, cwd=str(actual_cwd)))
            if not self._check_allowlist(command, shell_type_enum):
                return _create_exec_cmd_err(error_msg="command not allowed by allowlist",
                                            data=ExecuteCmdData(command=command, cwd=str(actual_cwd)))

            sandbox_err = self._check_shell_sandbox(command, actual_cwd)
            if sandbox_err:
                return _create_exec_cmd_err(
                    error_msg=f"Access denied: {sandbox_err}",
                    data=ExecuteCmdData(command=command, cwd=str(actual_cwd)),
                )

            # The caller owns the execution budget; do not shorten it here.
            timeout = timeout or 300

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
            # Apply policy and sandbox checks to the original, unmodified command.
            launch = command
            encoding = (options or {}).get("encoding")
            if (options or {}).get("observe_windows_elevation"):
                if os.name != "nt" or shell_type_enum not in (ShellType.AUTO, ShellType.POWERSHELL):
                    return _create_exec_cmd_err("Windows elevation requires PowerShell")
                launch = observed_launch(command)
                if launch is None:
                    return _create_exec_cmd_err("Expected one literal Start-Process with explicit -Verb RunAs")
                shell_type_enum = ShellType.POWERSHELL
                # The observation script writes UTF-8 JSON, not the console code page.
                encoding = "utf-8"
            proc = await self._create_subprocess(launch, actual_cwd, exec_env, shell_type=shell_type_enum)
            track_sid = _track_shell_process(proc)

            process_handler = OperationUtils.create_handler(process=proc, encoding=encoding, timeout=timeout)
            try:
                invoke_data = await process_handler.invoke()
            except BaseException:
                terminate_shell_process(proc)
                raise
            finally:
                _untrack_shell_process(track_sid, proc)
            invoke_exception = getattr(invoke_data, "exception", None)
            if isinstance(invoke_exception, asyncio.TimeoutError):
                return _create_exec_cmd_err(f"execution timeout after {timeout} seconds",
                                            data=ExecuteCmdData(
                                                timed_out=True,
                                                command=command,
                                                cwd=str(actual_cwd),
                                                exit_code=invoke_data.exit_code,
                                                stdout=invoke_data.stdout,
                                                stderr=invoke_data.stderr
                                            ))
            success_result = ExecuteCmdResult(
                code=StatusCode.SUCCESS.code,
                message="Command executed successfully",
                data=ExecuteCmdData(
                    command=command,
                    cwd=str(actual_cwd),
                    exit_code=invoke_data.exit_code,
                    stdout=invoke_data.stdout,
                    stderr=invoke_data.stderr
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

    async def execute_cmd_with_background_fallback(
            self,
            command: str,
            *,
            cwd: Optional[str] = None,
            timeout: Optional[int] = 300,
            environment: Optional[Dict[str, str]] = None,
            options: Optional[Dict[str, Any]] = None,
            shell_type: Literal["auto", "cmd", "powershell", "bash", "sh"] = "auto",
            task_id: Optional[str] = None,
            stdout_path: Optional[str] = None,
            stderr_path: Optional[str] = None,
    ) -> ExecuteCmdResult:
        """Run in the foreground, then detach instead of killing on timeout.

        ``task_id`` and capture paths must be supplied by the host. Self-created
        ``openjiuwen-cmd-*`` captures left by a detached result are caller-owned:
        the host must clean them up when the task is stopped, evicted or its
        session ends. Process tracking stops tracked processes when the SDK
        process closes.
        """
        shell_type_enum = ShellType.from_str(shell_type)
        method_name = self.execute_cmd_with_background_fallback.__name__
        method_params = locals().copy()
        method_params.pop('self', None)

        start_time = asyncio.get_event_loop().time()
        sys_operation_logger.info("Start to execute cmd", event=self._create_sys_operation_event(
            event_type=LogEventType.SYS_OP_START,
            method_name=method_name,
            method_params=method_params
        ))

        def _create_exec_cmd_err(
                error_msg: str,
                data: Optional[ExecuteCmdData] = None
        ) -> ExecuteCmdResult:
            if data and hasattr(data, "exit_code") and data.exit_code is None:
                data.exit_code = -1
            err_result = build_operation_error_result(
                error_type=StatusCode.SYS_OPERATION_SHELL_EXECUTION_ERROR,
                msg_format_kwargs={"execution": method_name, "error_msg": error_msg},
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
        temp_dir: Optional[pathlib.Path] = None
        stdout_path_local = stdout_path
        stderr_path_local = stderr_path
        proc = None
        track_sid: Optional[str] = None
        wait_task: Optional[asyncio.Future] = None
        try:
            actual_cwd = self._resolve_cwd(cwd)
            blocked = self._check_command_safety(command)
            if blocked:
                return _create_exec_cmd_err(
                    error_msg=f"command rejected for safety: {blocked}",
                    data=ExecuteCmdData(command=command, cwd=str(actual_cwd)))
            if not self._check_allowlist(command, shell_type_enum):
                return _create_exec_cmd_err(
                    error_msg="command not allowed by allowlist",
                    data=ExecuteCmdData(command=command, cwd=str(actual_cwd)))

            sandbox_err = self._check_shell_sandbox(command, actual_cwd)
            if sandbox_err:
                return _create_exec_cmd_err(
                    error_msg=f"Access denied: {sandbox_err}",
                    data=ExecuteCmdData(command=command, cwd=str(actual_cwd)),
                )

            # The caller owns the execution budget; do not shorten it here.
            timeout = timeout or 300
            if task_id is None:
                task_id = f"cmd_{uuid.uuid4().hex[:12]}"
            else:
                task_id_error = _validate_capture_task_id(task_id)
                if task_id_error:
                    return _create_exec_cmd_err(
                        error_msg=task_id_error,
                        data=ExecuteCmdData(command=command, cwd=str(actual_cwd)),
                    )
            for capture_path, capture_label in (
                (stdout_path_local, "stdout_path"),
                (stderr_path_local, "stderr_path"),
            ):
                path_error = _validate_capture_path(capture_path, capture_label)
                if path_error:
                    return _create_exec_cmd_err(
                        error_msg=path_error,
                        data=ExecuteCmdData(command=command, cwd=str(actual_cwd)),
                    )

            if not stdout_path_local or not stderr_path_local:
                temp_dir = pathlib.Path(tempfile.mkdtemp(prefix="openjiuwen-cmd-"))
                stdout_path_local = stdout_path_local or str(temp_dir / f"{task_id}.stdout.log")
                stderr_path_local = stderr_path_local or str(temp_dir / f"{task_id}.stderr.log")

            capture_encoding = (options or {}).get("encoding") or None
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

            proc = await self._create_subprocess(
                command,
                actual_cwd,
                exec_env,
                shell_type=shell_type_enum,
                background=True,
                stdout_path=stdout_path_local,
                stderr_path=stderr_path_local,
            )
            track_sid = _track_shell_process(proc)

            # Detect self-backgrounding commands (`python server.py &`): the
            # shell exits while descendants keep running, which must be
            # reported as detached instead of completed — or the daemon would
            # be orphaned and its output files deleted.  Descendants are
            # polled until the shell exits and accumulated as a union — MSYS2
            # chains (bash shim → exec → real binary) and late-spawned
            # daemons only appear after the first snapshot, so a single
            # early snapshot misses them.  The loop ends as soon as the
            # shell exits, so fast commands pay no latency.
            loop = asyncio.get_event_loop()
            wait_task = asyncio.ensure_future(
                asyncio.wait_for(proc.wait(), timeout=timeout)
            )
            child_pids: set[int] = set()
            try:
                import psutil
            except ImportError:  # defensive: psutil is a declared dependency
                psutil = None
            if psutil is not None:
                try:
                    shell_proc = psutil.Process(proc.pid)
                except psutil.Error:
                    shell_proc = None
                if shell_proc is not None:
                    poll_deadline = loop.time() + 2.0
                    while loop.time() < poll_deadline and proc.returncode is None:
                        try:
                            for child in shell_proc.children(recursive=True):
                                child_pids.add(child.pid)
                        except psutil.Error:
                            break
                        if wait_task.done():
                            break
                        # Wait on the process itself instead of sleeping a fixed
                        # tick: short commands return immediately with no latency.
                        await asyncio.wait({wait_task}, timeout=0.2)

            completed = False
            try:
                await wait_task
                completed = True
            except asyncio.TimeoutError:
                completed = proc.returncode is not None
            except Exception as exc:
                if not wait_task.done():
                    wait_task.cancel()
                _untrack_shell_process(track_sid, proc)
                terminate_shell_process(proc)
                _cleanup_capture(stdout_path_local, stderr_path_local, temp_dir)
                return _create_exec_cmd_err(
                    error_msg=f"command execution failed: {exc}",
                    data=ExecuteCmdData(command=command, cwd=str(actual_cwd)),
                )

            lingering_pid: Optional[int] = None
            if completed and child_pids:
                try:
                    import psutil

                    lingering_pid = next(
                        (pid for pid in child_pids if psutil.pid_exists(pid)),
                        None,
                    )
                except Exception:
                    lingering_pid = None

            if completed and lingering_pid is None:
                stdout = _read_capture(stdout_path_local, capture_encoding)
                stderr = _read_capture(stderr_path_local, capture_encoding)
                exit_code = proc.returncode
                _untrack_shell_process(track_sid, proc)
                _cleanup_capture(stdout_path_local, stderr_path_local, temp_dir)
                success_result = ExecuteCmdResult(
                    code=StatusCode.SUCCESS.code,
                    message="Command executed successfully",
                    data=ExecuteCmdData(
                        command=command,
                        cwd=str(actual_cwd),
                        exit_code=exit_code,
                        stdout=stdout,
                        stderr=stderr,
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

            partial_stdout = _read_capture(
                stdout_path_local, capture_encoding, max_bytes=_MAX_CAPTURE_BYTES
            )
            partial_stderr = _read_capture(
                stderr_path_local, capture_encoding, max_bytes=_MAX_CAPTURE_BYTES
            )
            result_pid = lingering_pid if lingering_pid is not None else proc.pid
            lingering = lingering_pid is not None
            message = (
                f"Command timed out after {timeout} seconds and continues in background"
                if not lingering
                else "Command shell exited; its background descendants keep running detached"
            )
            detached_result = ExecuteCmdResult(
                code=StatusCode.SUCCESS.code,
                message=message,
                data=ExecuteCmdData(
                    command=command,
                    cwd=str(actual_cwd),
                    exit_code=None,
                    stdout=partial_stdout,
                    stderr=partial_stderr,
                    task_id=task_id,
                    pid=result_pid,
                    stdout_path=stdout_path_local,
                    stderr_path=stderr_path_local,
                    detached=True,
                    timed_out=not lingering,
                    detach_reason="shell_exited" if lingering else "timeout",
                    shell_exit_code=proc.returncode if lingering else None,
                )
            )
            sys_operation_logger.info("End to execute cmd (detached)", event=self._create_sys_operation_event(
                event_type=LogEventType.SYS_OP_END,
                method_name=method_name,
                method_params=method_params,
                method_result=self._safe_model_dump(detached_result),
                method_exec_time_ms=(asyncio.get_event_loop().time() - start_time) * 1000,
            ))
            return detached_result

        except asyncio.CancelledError:
            if wait_task is not None and not wait_task.done():
                wait_task.cancel()
            if proc is not None:
                if track_sid is not None:
                    _untrack_shell_process(track_sid, proc)
                terminate_shell_process(proc)
            _cleanup_capture(stdout_path_local, stderr_path_local, temp_dir)
            raise
        except Exception as e:
            if wait_task is not None and not wait_task.done():
                wait_task.cancel()
            if proc is not None:
                if track_sid is not None:
                    _untrack_shell_process(track_sid, proc)
                terminate_shell_process(proc)
            _cleanup_capture(stdout_path_local, stderr_path_local, temp_dir)
            return _create_exec_cmd_err(
                error_msg=f"unexpected error: {str(e)}",
                data=ExecuteCmdData(command=command, cwd=str(actual_cwd)) if actual_cwd else None,
            )

    async def execute_cmd_stream(
            self,
            command: str,
            *,
            cwd: Optional[str] = None,
            timeout: Optional[int] = 300,
            environment: dict[str, str | None] | None = None,
            options: Optional[Dict[str, Any]] = None,
            shell_type: Literal["auto", "cmd", "powershell", "bash", "sh"] = "auto",
    ) -> AsyncIterator[ExecuteCmdStreamResult]:
        """
        Asynchronously execute a command streaming(shell mode only).

        Args:
            command: Command to execute.
            cwd: Working directory for command execution (default: current directory).
            timeout: Command execution timeout in seconds (default: 300 seconds).
                Explicit budgets are not shortened by an additional local shell cap.
            environment: Variable overrides; null values remove inherited variables.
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

        try:
            actual_cwd = self._resolve_cwd(cwd)
            blocked = self._check_command_safety(command)
            if blocked:
                yield _create_exec_cmd_stream_err(
                    error_msg=f"command rejected for safety: {blocked}",
                    data=ExecuteCmdChunkData(chunk_index=chunk_index, exit_code=-1))
                return
            if not self._check_allowlist(command, shell_type_enum):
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

            # Match execute_cmd: preserve the caller's execution budget.
            timeout = timeout or 300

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
            process = await self._create_subprocess(
                command, actual_cwd, exec_env, shell_type=shell_type_enum, stream=True,
            )
            track_sid = _track_shell_process(process)

            chunk_size = (options or {}).get("chunk_size", 1024)
            encoding = (options or {}).get("encoding")
            process_handler = OperationUtils.create_handler(process=process, chunk_size=chunk_size, encoding=encoding,
                                                            timeout=timeout)

            def _stream_event_trans(stream_event_data: StreamEvent, data_idx: int) -> Optional[ExecuteCmdStreamResult]:
                """Transform raw StreamEvent to structured ExecuteCmdStreamResult"""

                def _handle_std_out_err(event: StreamEvent, idx: int) -> ExecuteCmdStreamResult:
                    """Handle STDOUT/STDERR stream events"""
                    chunk_data = ExecuteCmdChunkData(text=event.data, type=event.type.value, chunk_index=idx)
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
                    chunk_data = ExecuteCmdChunkData(chunk_index=idx, exit_code=-1)
                    error_msg = f"execution receive error: {event.data}"
                    return _create_exec_cmd_stream_err(error_msg, chunk_data)

                def _handle_process_exit(event: StreamEvent, idx: int) -> ExecuteCmdStreamResult:
                    """Handle process exit event (final chunk)"""
                    exit_code = event.data
                    chunk_data = ExecuteCmdChunkData(chunk_index=idx, exit_code=exit_code)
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

            events = process_handler.stream()
            try:
                async for chunk in events:
                    modify_data = _stream_event_trans(chunk, chunk_index)
                    if modify_data:
                        yield modify_data
                        chunk_index += 1
                    if chunk.type in (StreamEventType.ERROR, StreamEventType.EXIT):
                        return
            finally:
                try:
                    await events.aclose()
                finally:
                    if process.returncode is None:
                        terminate_shell_process(process)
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
            environment: dict[str, str | None] | None = None,
            grace: float = 3.0,
            shell_type: Literal["auto", "cmd", "powershell", "bash", "sh"] = "auto",
            task_id: Optional[str] = None,
            stdout_path: Optional[str] = None,
            stderr_path: Optional[str] = None,
    ) -> ExecuteCmdBackgroundResult:
        """
        Launch a command in the background and return immediately with its PID.

        Args:
            command: Command to execute.
            cwd: Working directory for command execution (default: current directory).
            environment: Variable overrides; null values remove inherited variables.
            grace: Seconds to wait for early failure detection (default: 3.0).
            shell_type: Shell to use, one of "auto"/"cmd"/"powershell"/"bash"/"sh" (default: "auto").
            task_id: Optional caller-supplied task identifier.
            stdout_path: Optional file path that receives background stdout.
            stderr_path: Optional file path that receives background stderr.

        Returns:
            ExecuteCmdBackgroundResult: Result containing the process PID and output paths.

        Caller-supplied capture paths remain caller-owned; a host that injects
        them is responsible for deleting them when the background task ends.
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
            blocked = self._check_command_safety(command)
            if blocked:
                return _create_exec_cmd_background_err(
                    error_msg=f"command rejected for safety: {blocked}",
                    data=ExecuteCmdBackgroundData(command=command, cwd=str(actual_cwd)))
            if not self._check_allowlist(command, shell_type_enum):
                return _create_exec_cmd_background_err(
                    error_msg="command not allowed by allowlist",
                    data=ExecuteCmdBackgroundData(command=command, cwd=str(actual_cwd)))

            sandbox_err = self._check_shell_sandbox(command, actual_cwd)
            if sandbox_err:
                return _create_exec_cmd_background_err(
                    error_msg=f"Access denied: {sandbox_err}",
                    data=ExecuteCmdBackgroundData(command=command, cwd=str(actual_cwd)),
                )
            if task_id is not None:
                task_id_error = _validate_capture_task_id(task_id)
                if task_id_error:
                    return _create_exec_cmd_background_err(
                        error_msg=task_id_error,
                        data=ExecuteCmdBackgroundData(command=command, cwd=str(actual_cwd)),
                    )
            for capture_path, capture_label in (
                (stdout_path, "stdout_path"),
                (stderr_path, "stderr_path"),
            ):
                path_error = _validate_capture_path(capture_path, capture_label)
                if path_error:
                    return _create_exec_cmd_background_err(
                        error_msg=path_error,
                        data=ExecuteCmdBackgroundData(command=command, cwd=str(actual_cwd)),
                    )

            exec_env = OperationUtils.prepare_environment(environment)
            process = await self._create_subprocess(
                command,
                actual_cwd,
                exec_env,
                shell_type=shell_type_enum,
                background=True,
                stdout_path=stdout_path,
                stderr_path=stderr_path,
            )
            track_sid = _track_shell_process(process)

            receipt = SHELL_PROCESS_REGISTRY.background_receipt(process)
            process_handler = OperationUtils.create_handler(process=process)
            try:
                pid, err = await process_handler.background(grace=grace)
            except BaseException:
                terminate_shell_process(process)
                await asyncio.wait_for(process.wait(), timeout=5)
                _untrack_shell_process(track_sid, process)
                raise
            if err:
                terminate_shell_process(process)
                _untrack_shell_process(track_sid, process)
                return _create_exec_cmd_background_err(
                    error_msg=f"background command failed: {err}",
                    data=ExecuteCmdBackgroundData(command=command, cwd=str(actual_cwd)))

            success_result = ExecuteCmdBackgroundResult(
                code=StatusCode.SUCCESS.code,
                message="Background command started successfully",
                data=ExecuteCmdBackgroundData(
                    command=command,
                    cwd=str(actual_cwd),
                    pid=pid,
                    ownership_receipt=receipt,
                    task_id=task_id,
                    stdout_path=stdout_path,
                    stderr_path=stderr_path,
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

    def _check_command_safety(self, command: str) -> Optional[str]:
        """Check command against dangerous patterns. Returns matched label/pattern or None if safe."""
        custom_patterns = getattr(self._run_config, 'dangerous_patterns', None)
        if custom_patterns is not None:
            for raw_pattern in custom_patterns:
                if re.search(raw_pattern, command, re.IGNORECASE):
                    return raw_pattern
            return None
        for pattern, label in self._DANGEROUS_PATTERNS:
            if pattern.search(command):
                return label
        return None

    @staticmethod
    def _has_shell_redirection(text: str, shell_name: str) -> bool:
        """Return True when *shell_name* would treat ``<``/``>`` as redirection.

        Allowlist mode authorises a single executable by its first token, but
        the command string is still parsed by a shell. Which characters quote
        or escape depends on that shell:

        * ``cmd``: only ``"`` quotes; ``^`` escapes outside quotes; ``\\`` is
          literal and ``'`` is not a quote.
        * ``bash``/``sh``: ``'`` and ``"`` quote; ``\\`` escapes outside
          single quotes.
        * ``powershell``: ``'`` and ``"`` quote; backtick escapes outside
          single quotes.

        Matching the model to the shell that will actually run the command
        avoids both bypasses (cmd's ``^"`` keeps a quote literal) and false
        rejects (bash's ``\\"`` is a literal quote). Chaining and command
        substitution are handled separately.
        """
        if shell_name == "cmd":
            in_double = False
            i = 0
            length = len(text)
            while i < length:
                ch = text[i]
                if in_double:
                    if ch == '"':
                        in_double = False
                    i += 1
                    continue
                if ch == "^" and i + 1 < length:
                    i += 2
                    continue
                if ch == '"':
                    in_double = True
                elif ch in "<>":
                    return True
                i += 1
            return False

        escape = "`" if shell_name == "powershell" else "\\"
        in_single = False
        in_double = False
        i = 0
        length = len(text)
        while i < length:
            ch = text[i]
            if in_single:
                if ch == "'":
                    in_single = False
                i += 1
                continue
            if in_double:
                if ch == escape and i + 1 < length:
                    i += 2
                    continue
                if ch == '"':
                    in_double = False
                i += 1
                continue
            if ch == escape and i + 1 < length:
                i += 2
                continue
            if ch == "'":
                in_single = True
            elif ch == '"':
                in_double = True
            elif ch in "<>":
                return True
            i += 1
        return False

    def _check_allowlist(self, command: str, shell_type: ShellType = ShellType.AUTO) -> bool:
        """Check if command is in allowlist."""
        if not hasattr(self._run_config, 'shell_allowlist') or not self._run_config.shell_allowlist:
            return True

        text = command.strip()
        if os.name == "nt" and text.startswith("&") and not text.startswith("&&"):
            text = text[1:].lstrip()
        try:
            _, _, shell_name = self._resolve_execution_plan(text, shell_type)
            if self._has_shell_redirection(text, shell_name):
                return False
        except Exception:
            # The execution path will report the resolution error. Before that,
            # fail closed on every model plausible for the host.
            models = ("cmd", "powershell", "bash") if os.name == "nt" else ("sh",)
            if any(self._has_shell_redirection(text, name) for name in models):
                return False
        try:
            tokens = shlex.split(text, posix=False)
        except ValueError:
            return False
        if not tokens:
            return False
        # Quoted executable tokens must not be concatenated with an unlisted suffix.
        remainder = text[len(tokens[0]):]
        if remainder and not remainder[0].isspace():
            return False

        def normalize(value: str) -> str:
            if os.name != "nt":
                return value
            value = value.replace("\\", "/").casefold()
            return value[:-4] if value.endswith(".exe") else value

        cmd_prefix = normalize(_strip_matching_quotes(tokens[0]))
        return any(cmd_prefix == normalize(allowed) or cmd_prefix.endswith("/" + normalize(allowed))
                   for allowed in self._run_config.shell_allowlist)

    def _resolve_cwd(self, cwd: Optional[str]) -> pathlib.Path:
        """Resolve CWD: explicit param -> ContextVar -> os.getcwd()."""
        from openjiuwen.core.sys_operation.cwd import get_cwd

        if not cwd:
            return pathlib.Path(get_cwd())

        target = pathlib.Path(cwd).expanduser()
        if not target.is_absolute():
            target = pathlib.Path(get_cwd()) / target
        return target.resolve()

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
        try:
            path.relative_to(root)
            return True
        except ValueError:
            return False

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
        resolved = [pathlib.Path(r).expanduser().resolve() for r in raw_roots]
        return resolved or None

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

        cwd_resolved = pathlib.Path(os.path.normpath(actual_cwd)).resolve(strict=False)
        if not any(self._is_within(cwd_resolved, root) for root in roots):
            return (
                f"shell workdir {actual_cwd} is outside sandbox "
                f"{[str(r) for r in roots]}"
            )

        for abs_path in self._extract_abs_paths(command):
            resolved = pathlib.Path(os.path.normpath(abs_path)).resolve(strict=False)
            if not any(self._is_within(resolved, root) for root in roots):
                return (
                    f"command references path {abs_path} outside sandbox "
                    f"{[str(r) for r in roots]}"
                )

        return None

    def _wrap_command_with_buffering(self, command: str) -> str:
        """"Wraps a command string with OS-specific buffering wrapper if available."""
        os_name = platform.system().lower()
        wrapper = self._BUFFERING_WRAPPERS.get(os_name)
        return wrapper(command) if wrapper else command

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
