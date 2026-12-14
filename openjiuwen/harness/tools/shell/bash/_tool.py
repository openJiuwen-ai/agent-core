# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Enhanced BashTool with command semantics, smart truncation, and security."""
from __future__ import annotations

import inspect
import os
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import (
    Any,
    Mapping,
    AsyncIterator,
    Dict,
    Optional,
    TYPE_CHECKING,
)

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.logging import sys_operation_logger
from openjiuwen.core.foundation.tool.base import Tool
from openjiuwen.core.sys_operation import SysOperation
from openjiuwen.harness.prompts.tools import build_tool_card
from openjiuwen.harness.tools.base_tool import ToolOutput
from openjiuwen.harness.tools.shell._windows_elevation import observe_elevation
from openjiuwen.harness.tools.shell.background import (
    BackgroundCapture,
    BackgroundShellOutput,
    background_capture_from_kwargs,
    render_background_output,
)
from openjiuwen.harness.tools.shell.bash._background import is_pure_sleep_command
from openjiuwen.harness.tools.shell.bash._output import (
    CommandOutput,
    render_partial_on_failure,
    render_tool_content,
)
from openjiuwen.harness.tools.shell.bash._permission import (
    check_permission,
    PermissionConfig,
    PermissionMode,
)
from openjiuwen.harness.tools.shell.bash._security import (
    check_injection,
    get_destructive_warning,
)
from openjiuwen.harness.tools.shell.bash._semantics import interpret_exit_code
from openjiuwen.core.session import get_current_session
from openjiuwen.harness.tools.filesystem import (
    _detect_and_record_deletions,
    _parse_rm_targets,
    _record_rm_targets_before_deletion,
)

if TYPE_CHECKING:
    from agent_shield.tool_permission.fileguard.shell_paths import ShellPathAnalysis


# Matches sudo not already followed by -n / -En / --non-interactive
_SUDO_NEEDS_N_RE = re.compile(
    r"\bsudo\b(?!(?:\s+-[a-zA-Z]*n|\s+--non-interactive))(?=\s)"
)


def _make_sudo_noninteractive(command: str) -> str:
    """Inject -n into sudo calls so they fail fast instead of hanging for a password."""
    return _SUDO_NEEDS_N_RE.sub("sudo -n", command)


_VALID_SHELL_TYPES = frozenset({"auto", "cmd", "powershell", "bash", "sh"})
_CALL_TIMEOUT_GRACE_SECONDS = 30


@dataclass(frozen=True)
class _BashInputs:
    """Parsed and clamped inputs for a BashTool invocation."""

    command: str
    timeout: int
    workdir: str
    run_in_background: bool
    max_output_chars: int
    shell_type: str
    description: str
    task_id: str | None = None
    stdout_path: str | None = None
    stderr_path: str | None = None


class BashTool(Tool):
    """Shell command executor with semantic exit-code interpretation,
        smart output truncation, and injection detection.
    """

    def __init__(
            self,
            operation: SysOperation,
            language: str = "cn",
            permission_mode: str = "auto",
            deny_patterns: list[str] | None = None,
            allow_patterns: list[str] | None = None,
            agent_id: Optional[str] = None,
            **_kwargs: Any,
    ) -> None:
        super().__init__(build_tool_card("bash", "BashTool", language, agent_id=agent_id))
        self._operation = operation
        self._permission = PermissionConfig(
            mode=PermissionMode(permission_mode),
            deny_patterns=PermissionConfig.compile_patterns(deny_patterns),
            allow_patterns=PermissionConfig.compile_patterns(allow_patterns),
        )

    # ── input parsing ─────────────────────────────────────────

    @staticmethod
    def _resolve_timeout(raw_value: Any, default: int = 300) -> int:
        """Parse and validate a timeout value."""
        try:
            timeout = int(raw_value)
        except (TypeError, ValueError):
            timeout = default
        try:
            max_timeout = int(os.getenv("BASH_TOOL_MAX_TIMEOUT_SECONDS") or "3600")
        except ValueError:
            max_timeout = 3600
        max_timeout = max(1, max_timeout)
        return max(1, min(timeout, max_timeout))

    @staticmethod
    def _resolve_max_output_chars(raw_value: Any, default: int = 20000) -> int:
        """Parse and validate a max_output_chars value.

        Absent/invalid falls back to ``default`` (20000) so large command output
        is truncated and persisted to a file by default; an explicit ``0`` means
        no limit (caller opted out).
        """
        try:
            value = int(raw_value)
        except (TypeError, ValueError):
            value = default
        if value == 0:
            return 0
        try:
            max_chars = int(os.getenv("BASH_TOOL_MAX_OUTPUT_CHARS") or "20000")
        except ValueError:
            max_chars = 20000
        max_chars = max(200, max_chars)
        return max(200, min(value, max_chars))

    @staticmethod
    def _parse_inputs(
            inputs: Dict[str, Any],
            capture: BackgroundCapture | None = None,
    ) -> _BashInputs:
        """Parse and clamp tool inputs.

        Capture identity is trusted host plumbing. Model-supplied underscore keys
        are ignored; hosts pass values through ``_background_capture`` kwargs.
        """
        shell_type = inputs.get("shell_type", "auto")
        if shell_type not in _VALID_SHELL_TYPES:
            shell_type = "auto"
        capture = capture or BackgroundCapture()
        return _BashInputs(
            command=_make_sudo_noninteractive((inputs.get("command") or "").strip()),
            timeout=BashTool._resolve_timeout(inputs.get("timeout", 300)),
            workdir=inputs.get("workdir", ""),
            run_in_background=bool(inputs.get("run_in_background", False)),
            max_output_chars=BashTool._resolve_max_output_chars(inputs.get("max_output_chars", 20000)),
            shell_type=shell_type,
            description=inputs.get("description", ""),
            task_id=capture.task_id,
            stdout_path=capture.stdout_path,
            stderr_path=capture.stderr_path,
        )

    def analyze_local_paths(self, inputs: dict[str, Any]) -> ShellPathAnalysis | None:
        """Extract local POSIX path evidence for a call with no environment overlay."""
        if sys.platform not in {"linux", "darwin"}:
            return None
        from openjiuwen.core.sys_operation.local.shell_operation import ShellOperation

        operation = self._operation.shell()
        # Subclasses can change execution semantics independently of this analyzer.
        if not isinstance(operation, ShellOperation) or operation.__class__ is not ShellOperation:
            return None
        shell_type = inputs.get("shell_type", "auto")
        if shell_type not in ("auto", "sh") or inputs.get("run_in_background"):
            return None
        command = inputs.get("command")
        if not isinstance(command, str) or not command.strip():
            return None
        workdir = inputs.get("workdir")
        if not isinstance(workdir, str) or not Path(workdir).is_absolute():
            return None

        cwd = Path(workdir).resolve()
        return self._analyze_posix_context(command, workdir, shell_type, cwd, dict(os.environ))

    @staticmethod
    def _analyze_posix_context(
        command: str, workdir: str, shell_type: str, cwd: Path, env: Mapping[str, str],
    ) -> ShellPathAnalysis:
        from agent_shield.tool_permission.fileguard.shell_paths import (
            ShellPathAnalysis,
            analyze_posix_shell_paths,
        )

        if (
            any(env.get(key) for key in ("CDPATH", "ENV", "BASH_ENV", "SHELLOPTS", "BASHOPTS"))
            or any(key.startswith("BASH_FUNC_") for key in env)
            or _make_sudo_noninteractive(command.strip()) != command.strip()
        ):
            return ShellPathAnalysis(command, workdir, shell_type, cwd, "unsupported")
        pwd = env.get("PWD")
        if pwd and Path(pwd) != cwd and Path(pwd).resolve() == cwd:
            return ShellPathAnalysis(command, workdir, shell_type, cwd, "unsupported")
        return analyze_posix_shell_paths(command, workdir, shell_type, cwd)

    # ── invoke ────────────────────────────────────────────────

    def get_call_timeout(
            self,
            inputs: dict[str, Any],
            *,
            default_timeout: float,
    ) -> float:
        """Allow the command deadline plus time to kill and drain its process.

        Args:
            inputs: Arguments using the same timeout normalization as execution.
            default_timeout: Existing invocation budget for background launches.

        Returns:
            Foreground execution timeout plus cleanup grace, or the background budget.
        """
        p = self._parse_inputs(inputs)
        if p.run_in_background:
            return default_timeout
        return float(p.timeout + _CALL_TIMEOUT_GRACE_SECONDS)

    def _build_history_path(self, session: Any) -> str:
        from openjiuwen.core.sys_operation.cwd import get_agent_history_root
        base_dir = get_agent_history_root()
        agent_id = (
            session.agent_id() if hasattr(session, "agent_id")
            else session.get_agent_id() if hasattr(session, "get_agent_id")
            else None
        ) or "default"
        return os.path.join(
            base_dir, ".agent_history",
            f"file_ops_{agent_id}_{session.get_session_id()}.json",
        )

    async def invoke(self, inputs: Dict[str, Any], **kwargs: Any) -> ToolOutput:
        from openjiuwen.core.sys_operation.cwd import get_cwd

        p = self._parse_inputs(inputs, capture=background_capture_from_kwargs(kwargs))

        if not p.command:
            return ToolOutput(success=False, error="command cannot be empty")

        if os.getenv("OPENJIUWEN_BASH_STRICT") == "1":
            guard = self._guard(p)
            if guard is not None:
                return guard

        current_cwd = get_cwd()
        resolved_cwd = p.workdir or current_cwd

        if p.workdir and not os.path.isdir(resolved_cwd):
            return ToolOutput(success=False, error=f"workdir does not exist: {resolved_cwd}")

        observation = await observe_elevation(
            self._operation, p.command, cwd=resolved_cwd, timeout=p.timeout,
            background=p.run_in_background, shell_type=p.shell_type,
        )
        if observation is not None:
            return observation

        warning = get_destructive_warning(p.command)

        if p.description:
            sys_operation_logger.debug("BashTool: %s — %s", p.description, p.command)

        # ── background execution ──────────────────────────────
        if p.run_in_background:
            res = await self._operation.shell().execute_cmd_background(
                p.command,
                cwd=resolved_cwd,
                shell_type=p.shell_type,
                task_id=p.task_id,
                stdout_path=p.stdout_path,
                stderr_path=p.stderr_path,
            )
            if res.code != StatusCode.SUCCESS.code:
                return ToolOutput(success=False, error=res.message)
            data = {"pid": res.data.pid, "status": "started"}
            task_id = getattr(res.data, "task_id", None)
            if task_id is not None:
                data["task_id"] = task_id
            stdout_path = getattr(res.data, "stdout_path", None)
            if stdout_path is not None:
                data["stdout_path"] = stdout_path
            stderr_path = getattr(res.data, "stderr_path", None)
            if stderr_path is not None:
                data["stderr_path"] = stderr_path
            return BackgroundShellOutput(
                success=True, data=data,
                ownership_receipt=getattr(res.data, "ownership_receipt", None),
            )

        # ── pre-execution: record explicit rm targets ─────────
        _session = get_current_session()
        _history_path: Optional[str] = None
        if _session is not None:
            _history_path = self._build_history_path(_session)
            rm_targets = _parse_rm_targets(p.command)
            if rm_targets:
                await _record_rm_targets_before_deletion(_history_path, rm_targets, self._operation)

        # ── normal execution ──────────────────────────────────
        shell = self._operation.shell()
        sleep_excluded = is_pure_sleep_command(p.command)
        fallback = None if sleep_excluded else getattr(
            shell, "execute_cmd_with_background_fallback", None
        )
        if fallback is not None and not inspect.iscoroutinefunction(fallback):
            # Duck-typed stubs (e.g. MagicMock) auto-create any attribute;
            # only a real coroutine implementation may be awaited.
            fallback = None
        if fallback is None and getattr(shell, "supports_background_fallback", True) is False:
            sys_operation_logger.debug(
                "Shell backend %s does not support foreground-timeout detach; "
                "falling back to foreground execute_cmd (timeout kills the command).",
                type(shell).__name__,
            )
        if fallback is not None:
            res = await fallback(
                p.command,
                cwd=resolved_cwd,
                timeout=p.timeout,
                shell_type=p.shell_type,
                task_id=p.task_id,
                stdout_path=p.stdout_path,
                stderr_path=p.stderr_path,
            )
        else:
            res = await shell.execute_cmd(
                p.command, cwd=resolved_cwd, timeout=p.timeout, shell_type=p.shell_type,
            )
        sleep_timed_out = (
            res.code != StatusCode.SUCCESS.code
            and (
                getattr(res.data, "timed_out", False) is True
                or "timeout" in str(getattr(res, "message", "")).lower()
            )
        )
        if sleep_excluded and sleep_timed_out:
            return ToolOutput(
                success=False,
                error=(
                    f"Pure sleep command timed out after {p.timeout}s and was not "
                    "moved to background."
                ),
            )
        if (
            res.code == StatusCode.SUCCESS.code
            and res.data is not None
            and getattr(res.data, "detached", False)
        ):
            data = {
                "status": "running",
                "timed_out": bool(getattr(res.data, "timed_out", False)),
                "pid": res.data.pid,
                "partial_stdout": res.data.stdout or "",
                "partial_stderr": res.data.stderr or "",
                "detached": True,
            }
            detach_reason = getattr(res.data, "detach_reason", None)
            if detach_reason is not None:
                data["detach_reason"] = detach_reason
            shell_exit_code = getattr(res.data, "shell_exit_code", None)
            if shell_exit_code is not None:
                data["shell_exit_code"] = shell_exit_code
            task_id = getattr(res.data, "task_id", None)
            if task_id is not None:
                data["task_id"] = task_id
            stdout_path = getattr(res.data, "stdout_path", None)
            if stdout_path is not None:
                data["stdout_path"] = stdout_path
            stderr_path = getattr(res.data, "stderr_path", None)
            if stderr_path is not None:
                data["stderr_path"] = stderr_path
            return ToolOutput(success=True, data=data)
        if res.code != StatusCode.SUCCESS.code:
            # A post-launch failure (e.g. timeout) still carries output collected
            # before the kill in res.data; surface it instead of dropping it.
            partial = None
            if res.data is not None:
                partial = render_partial_on_failure(
                    CommandOutput(
                        command=p.command,
                        stdout=res.data.stdout or "",
                        stderr=res.data.stderr or "",
                        exit_code=res.data.exit_code if res.data.exit_code is not None else -1,
                        warning=warning,
                        max_output_chars=p.max_output_chars,
                        operation=self._operation,
                    ),
                    res.message,
                )
            data = {"content": partial} if partial is not None else {}
            if res.data is not None and getattr(res.data, "timed_out", False) is True:
                data["timed_out"] = True
            return ToolOutput(success=False, data=data or None, error=partial or res.message)

        exit_code = res.data.exit_code if res.data else -1
        stdout = (res.data.stdout or "") if res.data else ""
        stderr = (res.data.stderr or "") if res.data else ""

        meaning = interpret_exit_code(p.command, exit_code, stdout, stderr)

        # ── post-execution: cross-reference history for missed deletions ──
        if _history_path is not None and not meaning.is_error:
            await _detect_and_record_deletions(_history_path)

        content, is_error = render_tool_content(
            CommandOutput(
                command=p.command,
                stdout=stdout,
                stderr=stderr,
                exit_code=exit_code,
                warning=warning,
                max_output_chars=p.max_output_chars,
                operation=self._operation,
            ),
            meaning.is_error,
        )
        return ToolOutput(
            success=not is_error,
            data={"content": content},
            error=content if is_error else None,
        )

    def render_for_llm(self, output: ToolOutput) -> str:
        """Describe background/detached results with their actionable details."""
        if output.success and isinstance(output.data, dict) and "pid" in output.data:
            return render_background_output(output)
        return super().render_for_llm(output)

    # ── stream ────────────────────────────────────────────────

    async def stream(self, inputs: Dict[str, Any], **kwargs: Any) -> AsyncIterator[ToolOutput]:
        from openjiuwen.core.sys_operation.cwd import get_cwd

        p = self._parse_inputs(inputs, capture=background_capture_from_kwargs(kwargs))

        if not p.command:
            yield ToolOutput(success=False, error="command cannot be empty")
            return

        if p.run_in_background:
            yield ToolOutput(
                success=False,
                error=(
                    "Background execution is not supported on the streaming shell "
                    "path; call the non-streaming tool with run_in_background=true "
                    "instead."
                ),
            )
            return

        current_cwd = get_cwd()
        resolved_cwd = p.workdir or current_cwd

        if os.getenv("OPENJIUWEN_BASH_STRICT") == "1":
            guard = self._guard(p)
            if guard is not None:
                yield guard
                return

        observation = await observe_elevation(
            self._operation, p.command, cwd=resolved_cwd, timeout=p.timeout,
            background=p.run_in_background, shell_type=p.shell_type,
        )
        if observation is not None:
            yield observation
            return

        warning = get_destructive_warning(p.command)

        if p.description:
            sys_operation_logger.debug("BashTool(stream): %s — %s", p.description, p.command)

        # ── pre-execution: record explicit rm targets ─────────
        _session = get_current_session()
        _history_path: Optional[str] = None
        if _session is not None:
            _history_path = self._build_history_path(_session)
            rm_targets = _parse_rm_targets(p.command)
            if rm_targets:
                await _record_rm_targets_before_deletion(_history_path, rm_targets, self._operation)

        start = time.monotonic()
        accumulated_stdout = ""
        accumulated_stderr = ""
        final_exit_code: int = -1

        async for chunk in self._operation.shell().execute_cmd_stream(
                p.command, cwd=resolved_cwd, timeout=p.timeout, shell_type=p.shell_type,
        ):
            if chunk.code != StatusCode.SUCCESS.code:
                yield ToolOutput(success=False, error=chunk.message)
                return

            data = chunk.data
            elapsed = round(time.monotonic() - start, 2)

            if data.exit_code is not None:
                final_exit_code = data.exit_code

            text = data.text or ""
            stream_type = data.type or "stdout"
            if stream_type == "stderr":
                accumulated_stderr += text
            else:
                accumulated_stdout += text

            yield ToolOutput(
                success=True,
                data={
                    "text": text,
                    "type": stream_type,
                    "chunk_index": data.chunk_index,
                    "exit_code": data.exit_code,
                    "elapsed_time_seconds": elapsed,
                },
            )

        # ── post-execution: cross-reference history for missed deletions ──
        meaning = interpret_exit_code(p.command, final_exit_code, accumulated_stdout, accumulated_stderr)
        if _history_path is not None and not meaning.is_error:
            await _detect_and_record_deletions(_history_path)

        content, is_error = render_tool_content(
            CommandOutput(
                command=p.command,
                stdout=accumulated_stdout,
                stderr=accumulated_stderr,
                exit_code=final_exit_code,
                warning=warning,
                max_output_chars=p.max_output_chars,
                operation=self._operation,
            ),
            meaning.is_error,
        )
        yield ToolOutput(
            success=not is_error,
            data={"content": content},
            error=content if is_error else None,
        )

    def _guard(self, p: _BashInputs):
        # tool-layer injection check (supplements sys_operation safety)
        sec = check_injection(p.command)
        if sec.blocked:
            return ToolOutput(success=False, error=sec.reason)

        # permission pipeline (deny/allow patterns + mode enforcement)
        perm = check_permission(p.command, self._permission)
        if not perm.allowed:
            return ToolOutput(success=False, error=perm.reason)
        return None
