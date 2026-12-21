# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Background shell result with host-only ownership evidence."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from pydantic import Field

from openjiuwen.core.foundation.tool.schema import ToolOutput

BACKGROUND_CAPTURE_KWARG = "_background_capture"


@dataclass(frozen=True)
class BackgroundCapture:
    """Host-injected capture identity, passed through invoke kwargs rather than model inputs."""

    task_id: str | None = None
    stdout_path: str | None = None
    stderr_path: str | None = None


def background_capture_from_kwargs(kwargs: Mapping[str, Any]) -> BackgroundCapture:
    """Read the trusted capture binding from call kwargs; ignore anything malformed."""
    raw = kwargs.get(BACKGROUND_CAPTURE_KWARG)
    if raw is None:
        return BackgroundCapture()
    if isinstance(raw, BackgroundCapture):
        return raw
    if not isinstance(raw, Mapping):
        return BackgroundCapture()

    def _text(value: Any) -> str | None:
        return value if isinstance(value, str) and value else None

    return BackgroundCapture(
        task_id=_text(raw.get("task_id")),
        stdout_path=_text(raw.get("stdout_path")),
        stderr_path=_text(raw.get("stderr_path")),
    )


class BackgroundShellOutput(ToolOutput):
    """The receipt survives in-process delivery; normal shell output still contains only pid and status."""

    ownership_receipt: str | None = Field(default=None, exclude=True, repr=False)


_PARTIAL_RENDER_LIMIT = 4000


def _render_partial(label: str, content: str) -> str:
    if not content:
        return ""
    if len(content) > _PARTIAL_RENDER_LIMIT:
        content = f"{content[:_PARTIAL_RENDER_LIMIT]}\n...[truncated]"
    return f"{label}:\n{content}"


def render_background_output(output: ToolOutput) -> str:
    """Render an explicit background launch or detached timeout for the model.

    The text must keep the information the model needs to act: task_id, output
    paths, and the partial output collected before a foreground timeout.
    """
    data = output.data if isinstance(output.data, dict) else {}
    pid = data.get("pid")
    task_id = data.get("task_id")
    stdout_path = data.get("stdout_path")
    stderr_path = data.get("stderr_path")
    detach_reason = data.get("detach_reason")
    timed_out = bool(data.get("timed_out"))
    detached = bool(
        data.get("detached")
        or detach_reason
        or timed_out
        or data.get("status") == "detached"
    )

    if detached:
        if detach_reason == "shell_exited":
            header = (
                "Command shell exited; its background descendants keep running "
                f"detached (pid {pid})."
            )
        elif timed_out:
            header = (
                f"Command timed out after the foreground wait and continues in "
                f"background (pid {pid})."
            )
        else:
            header = f"Command continues in background (pid {pid})."
        lines = [header]
        if task_id:
            lines.append(f"task_id: {task_id}")
        if detach_reason:
            lines.append(f"detach_reason: {detach_reason}")
        shell_exit_code = data.get("shell_exit_code")
        if shell_exit_code is not None:
            lines.append(f"shell_exit_code: {shell_exit_code}")
        if stdout_path:
            lines.append(f"stdout_path: {stdout_path}")
        if stderr_path:
            lines.append(f"stderr_path: {stderr_path}")
        for label, key in (
            ("Partial stdout", "partial_stdout"),
            ("Partial stderr", "partial_stderr"),
        ):
            rendered = _render_partial(label, str(data.get(key) or ""))
            if rendered:
                lines.append(rendered)
        if task_id:
            lines.append(
                f"Use bash_output(task_id={task_id!r}) to read later output; "
                f"bash_kill(task_id={task_id!r}) to stop it."
            )
        return "\n".join(lines)

    header = f"Command started in background (pid {pid})."
    if not task_id and not stdout_path and not stderr_path:
        return header
    lines = [header]
    if task_id:
        lines.append(f"task_id: {task_id}")
    if stdout_path:
        lines.append(f"stdout_path: {stdout_path}")
    if stderr_path:
        lines.append(f"stderr_path: {stderr_path}")
    if task_id:
        lines.append(f"Use bash_output(task_id={task_id!r}) to read its output.")
    return "\n".join(lines)
