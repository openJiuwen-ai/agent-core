# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Enhanced BashTool with command semantics, smart truncation, and security."""
from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass
from typing import (
    Any,
    AsyncIterator,
    Dict,
    Optional,
)

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.logging import sys_operation_logger
from openjiuwen.core.foundation.tool.base import Tool
from openjiuwen.core.session import get_current_session
from openjiuwen.core.sys_operation import OperationMode, SysOperation
from openjiuwen.harness.prompts.tools import build_tool_card
from openjiuwen.harness.tools.base_tool import ToolOutput
from openjiuwen.harness.tools.filesystem import (
    _detect_and_record_deletions,
    _parse_rm_targets,
    _record_rm_targets_before_deletion,
)
from openjiuwen.harness.tools.shell.bash._output import (
    CommandOutput,
    persist_large_output,
    render_partial_on_failure,
    render_tool_content,
    truncate_output,
)
from openjiuwen.harness.tools.shell.bash._permission import (
    PermissionConfig,
    PermissionMode,
    check_permission,
)
from openjiuwen.harness.tools.shell.bash._semantics import interpret_exit_code

# Matches sudo not already followed by -n / -En / --non-interactive
_SUDO_NEEDS_N_RE = re.compile(
    r"\bsudo\b(?!(?:\s+-[a-zA-Z]*n|\s+--non-interactive))(?=\s)"
)

_MULTILINE_EMPTY_HINT_CN = (
    "命令退出码为 0 但没有任何输出。注意：Windows 下 cmd 只执行多行命令的第一行，"
    "后续行会被静默丢弃。若预期应有输出，请先把多行脚本写入临时文件再单行执行"
    "（如 `python script.py`），或将命令改写为单行 `&&` 链。"
)

_MULTILINE_EMPTY_HINT_EN = (
    "Command exited 0 but produced no output. Note: Windows cmd only runs the "
    "first line of a multiline command and silently drops the rest. If output "
    "was expected, write the script to a temp file and run it on a single line "
    "(e.g. `python script.py`), or rewrite the command as a single `&&` chain."
)


def _multiline_empty_output_hint(command: str, language: str, resolved_shell: Optional[str]) -> Optional[str]:
    """Detect the Windows cmd truncation signature and return an actionable hint.

    ``cmd /c`` runs only up to the first newline of a command while still
    exiting 0 with empty output, which otherwise looks like a silent success
    and invites identical retries (observed as the [153001] tool-args loop).
    Only flag the exact signature: Windows host + multiline command + the
    command actually resolved to cmd. Bash runs multiline commands natively,
    and ``auto`` routes them to Git Bash when it is available.
    """
    if os.name != "nt" or "\n" not in (command or "") or resolved_shell != "cmd":
        return None
    if (language or "cn").strip().lower().startswith("en"):
        return _MULTILINE_EMPTY_HINT_EN
    return _MULTILINE_EMPTY_HINT_CN


def _make_sudo_noninteractive(command: str) -> str:
    """Inject -n into sudo calls so they fail fast instead of hanging for a password."""
    return _SUDO_NEEDS_N_RE.sub("sudo -n", command)


_VALID_SHELL_TYPES = frozenset({"auto", "cmd", "powershell", "bash", "sh"})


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
    environment: Optional[Dict[str, str]] = None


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
        self._language = language
        # Tool-local guard for call-site policy (team worktree deny patterns etc.).
        # Agent-level adjudication still lives in PermissionInterruptRail.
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
    def _parse_environment(raw_value: Any) -> Optional[Dict[str, str]]:
        """Normalize optional ``env`` / ``environment`` into a string dict.

        Accepts either key so rails and programmatic callers can inject credentials
        without depending on a single alias. Empty / invalid values are ignored.
        """
        if raw_value is None:
            return None
        if not isinstance(raw_value, dict):
            return None
        parsed: Dict[str, str] = {}
        for key, value in raw_value.items():
            if key in (None, "") or value in (None, ""):
                continue
            parsed[str(key)] = str(value)
        return parsed or None

    @staticmethod
    def _parse_inputs(inputs: Dict[str, Any]) -> _BashInputs:
        """Parse and clamp tool inputs."""
        shell_type = inputs.get("shell_type", "auto")
        if shell_type not in _VALID_SHELL_TYPES:
            shell_type = "auto"
        # Prefer explicit ``environment``; fall back to ``env`` (rail / MCP style).
        environment = BashTool._parse_environment(
            inputs.get("environment", inputs.get("env"))
        )
        return _BashInputs(
            command=_make_sudo_noninteractive((inputs.get("command") or "").strip()),
            timeout=BashTool._resolve_timeout(inputs.get("timeout", 300)),
            workdir=inputs.get("workdir", ""),
            run_in_background=bool(inputs.get("run_in_background", False)),
            max_output_chars=BashTool._resolve_max_output_chars(inputs.get("max_output_chars", 20000)),
            shell_type=shell_type,
            description=inputs.get("description", ""),
            environment=environment,
        )

    # ── invoke ────────────────────────────────────────────────

    def _build_history_path(self, session: Any) -> str:
        from openjiuwen.core.sys_operation.cwd import get_agent_history_root
        base_dir = get_agent_history_root(self._operation)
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

        p = self._parse_inputs(inputs)

        if not p.command:
            return ToolOutput(success=False, error="command cannot be empty")

        perm = check_permission(p.command, self._permission)
        if not perm.allowed:
            return ToolOutput(success=False, error=perm.reason)

        current_cwd = get_cwd()
        resolved_cwd = p.workdir or current_cwd

        # 远端工作区（E2B/WSL 载体）：workdir 是沙箱机器（Linux）上的 POSIX 绝对路径
        # （如 /workspace），Windows 宿主上用 os.path.isdir 校验必然失败（宿主无该目录）。
        # 跳过宿主 isdir 校验的判定必须感知执行 mode / 宿主平台：SANDBOX 模式的文件
        # 在载体侧（含 Linux 宿主上的远端沙箱），宿主 isdir 一律不可靠；LOCAL 模式下
        # POSIX 路径只在 Windows 宿主才可能是"远端残留"，Linux/macOS 宿主上它就是本地
        # 路径，必须照常校验（否则本地不存在的 workdir 被静默放行）。
        _cwd_str = str(resolved_cwd or "")
        _posix = _cwd_str.startswith("/") and not _cwd_str.startswith("//")
        _skip_host_isdir = (
            getattr(self._operation, "mode", None) == OperationMode.SANDBOX
            or (os.name == "nt" and _posix)
        )
        if p.workdir and not _skip_host_isdir and not os.path.isdir(resolved_cwd):
            return ToolOutput(success=False, error=f"workdir does not exist: {resolved_cwd}")

        if p.description:
            sys_operation_logger.debug("BashTool: %s — %s", p.description, p.command)

        # ── background execution ──────────────────────────────
        if p.run_in_background:
            res = await self._operation.shell().execute_cmd_background(
                p.command,
                cwd=resolved_cwd,
                environment=p.environment,
                shell_type=p.shell_type,
            )
            data = res.data
            # Keep a fallback for non-local/older shell operations that may not populate data.status.
            if data and data.status:
                status = data.status
            elif res.code == StatusCode.SUCCESS.code:
                status = "started"
            else:
                status = "exited"
            if res.code != StatusCode.SUCCESS.code:
                stdout = (data.stdout or "") if data else ""
                stderr = (data.stderr or "") if data else ""
                persisted_path: str | None = None
                persisted_size: int | None = None
                if len(stdout) + len(stderr) > p.max_output_chars:
                    persisted_path, persisted_size = persist_large_output(stdout, stderr)
                payload = {
                    "pid": data.pid if data else None,
                    "status": status,
                    "exit_code": data.exit_code if data else None,
                    "stdout": truncate_output(stdout, p.max_output_chars),
                    "stderr": truncate_output(stderr, p.max_output_chars),
                    "persisted_output_path": persisted_path,
                    "persisted_output_size": persisted_size,
                }
                err_text = payload["stderr"] or res.message
                return ToolOutput(success=False, data=payload, error=err_text)
            return ToolOutput(
                success=True,
                data={
                    "pid": data.pid if data else None,
                    "status": status,
                },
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
        res = await self._operation.shell().execute_cmd(
            p.command,
            cwd=resolved_cwd,
            timeout=p.timeout,
            environment=p.environment,
            shell_type=p.shell_type,
        )
        if res.code != StatusCode.SUCCESS.code:
            # A post-launch failure (e.g. timeout) still carries output collected
            # before the kill in res.data; surface it instead of dropping it.
            partial = None
            if res.data is not None:
                partial = render_partial_on_failure(
                    CommandOutput(
                        stdout=res.data.stdout or "",
                        stderr=res.data.stderr or "",
                        exit_code=res.data.exit_code if res.data.exit_code is not None else -1,
                        max_output_chars=p.max_output_chars,
                    ),
                    res.message,
                )
            if partial is not None:
                return ToolOutput(success=False, data={"content": partial}, error=partial)
            return ToolOutput(success=False, error=res.message)

        exit_code = res.data.exit_code if res.data else -1
        stdout = (res.data.stdout or "") if res.data else ""
        stderr = (res.data.stderr or "") if res.data else ""

        meaning = interpret_exit_code(p.command, exit_code, stdout, stderr)

        # ── post-execution: cross-reference history for missed deletions ──
        if _history_path is not None and not meaning.is_error:
            await _detect_and_record_deletions(_history_path)

        content, is_error = render_tool_content(
            CommandOutput(
                stdout=stdout,
                stderr=stderr,
                exit_code=exit_code,
                max_output_chars=p.max_output_chars,
            ),
            meaning.is_error,
        )
        if not is_error and not content:
            hint = _multiline_empty_output_hint(
                p.command,
                self._language,
                res.data.resolved_shell if res.data else None,
            )
            if hint:
                content = hint
        return ToolOutput(
            success=not is_error,
            data={"content": content},
            error=content if is_error else None,
        )

    # ── stream ────────────────────────────────────────────────

    async def stream(self, inputs: Dict[str, Any], **kwargs: Any) -> AsyncIterator[ToolOutput]:
        from openjiuwen.core.sys_operation.cwd import get_cwd

        p = self._parse_inputs(inputs)

        if not p.command:
            yield ToolOutput(success=False, error="command cannot be empty")
            return

        perm = check_permission(p.command, self._permission)
        if not perm.allowed:
            yield ToolOutput(success=False, error=perm.reason)
            return

        current_cwd = get_cwd()
        resolved_cwd = p.workdir or current_cwd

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
        resolved_shell: Optional[str] = None

        async for chunk in self._operation.shell().execute_cmd_stream(
                p.command,
                cwd=resolved_cwd,
                timeout=p.timeout,
                environment=p.environment,
                shell_type=p.shell_type,
        ):
            if chunk.code != StatusCode.SUCCESS.code:
                yield ToolOutput(success=False, error=chunk.message)
                return

            data = chunk.data
            elapsed = round(time.monotonic() - start, 2)
            resolved_shell = getattr(data, "resolved_shell", None) or resolved_shell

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
                stdout=accumulated_stdout,
                stderr=accumulated_stderr,
                exit_code=final_exit_code,
                max_output_chars=p.max_output_chars,
            ),
            meaning.is_error,
        )
        if not is_error and not content:
            hint = _multiline_empty_output_hint(p.command, self._language, resolved_shell)
            if hint:
                content = hint
        yield ToolOutput(
            success=not is_error,
            data={"content": content},
            error=content if is_error else None,
        )
