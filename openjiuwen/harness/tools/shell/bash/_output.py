# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Smart output truncation and large-output persistence."""
from __future__ import annotations

import getpass
import hashlib
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from openjiuwen.core.common.logging import sys_operation_logger
from openjiuwen.harness.tools.shell._output_directory import (
    get_output_root,
    open_output_directory,
    write_output_file,
)

if TYPE_CHECKING:
    from openjiuwen.core.sys_operation import SysOperation


def truncate_output(text: str, max_chars: int, *, head_ratio: float = 0.8) -> str:
    """Truncate long output while preserving both the beginning and end.

    When *text* fits within *max_chars* it is returned unchanged.
    Otherwise the first ~80 % of the budget keeps the head (context /
    setup messages) and the last ~20 % keeps the tail (typically the
    error or final status).  A gap indicator line shows how many lines
    were omitted.

    Args:
        text: Raw output text.
        max_chars: Maximum character budget. 0 means no limit.
        head_ratio: Fraction of the budget allocated to the head.

    Returns:
        The original or truncated text.
    """
    if max_chars == 0 or len(text) <= max_chars:
        return text

    head_budget = int(max_chars * head_ratio)
    tail_budget = max_chars - head_budget

    head = text[:head_budget]
    tail = text[-tail_budget:] if tail_budget > 0 else ""
    omitted = text[head_budget: len(text) - tail_budget] if tail_budget > 0 else text[head_budget:]
    omitted_lines = omitted.count("\n")

    return f"{head}\n\n... [{omitted_lines} lines omitted] ...\n\n{tail}"


# ── large output persistence ─────────────────────────────────

_OUTPUT_DIR_BASE_NAME = "openjiuwen_bash_outputs"


def _output_dir_name() -> str:
    """Return the per-user directory name for persisted command output."""
    getuid = getattr(os, "getuid", None)
    if getuid is not None:
        return f"{_OUTPUT_DIR_BASE_NAME}-{getuid()}"
    # Windows has no getuid; fall back to the login name, sanitized for path use.
    # getuser() raises where neither the environment nor the password database
    # names an account, so the persisted output would be lost to an exception
    # rather than to a permission error; one shared name is what this module
    # used before the per-user suffix.
    try:
        user = getpass.getuser()
    except (ImportError, KeyError, OSError):
        user = ""
    return f"{_OUTPUT_DIR_BASE_NAME}-{re.sub(r'[^A-Za-z0-9_.-]', '_', user or 'unknown')}"


def _output_dir(operation: SysOperation | None = None) -> Path:
    """Create or reuse the per-user directory holding persisted command output.

    Restricted local operations use an allowed .outputs directory. Other
    calls use the process temporary directory. The directory has a per-user
    name, requests mode 0700, and is created lazily on each call.
    """
    output_root = get_output_root(operation)
    directory = (output_root if output_root is not None else Path(tempfile.gettempdir()).resolve()) / _output_dir_name()
    with open_output_directory(directory) as directory_fd:
        try:
            if directory_fd is None:
                directory.chmod(0o700)
            else:
                os.fchmod(directory_fd, 0o700)
        except OSError as exc:
            sys_operation_logger.warning(
                "Failed to restrict the command output directory, output_dir=%s, error=%s",
                directory,
                exc,
            )
    return directory


def persist_large_output(
    stdout: str,
    stderr: str,
    operation: SysOperation | None = None,
) -> tuple[str, int]:
    """Write raw command output to a file for later retrieval.

    The file is named by a content hash so identical outputs reuse the
    same file.  The caller should include the returned path in the tool
    result so the model can reference it.

    Args:
        stdout: Raw standard output.
        stderr: Raw standard error.
        operation: Runtime operation carrying the local sandbox configuration.

    Returns:
        (file_path, total_bytes) of the persisted file.
    """
    combined = stdout
    if stderr:
        combined += f"\n--- stderr ---\n{stderr}"

    content_bytes = combined.encode("utf-8", errors="replace")
    digest = hashlib.sha256(content_bytes).hexdigest()[:12]

    path = write_output_file(_output_dir(operation), f"bash_{digest}.txt", content_bytes)

    return str(path), len(content_bytes)


# ── model-facing result rendering ────────────────────────────
#
# Renders command output into the Anthropic tool_result shape (a single content
# string + is_error). Standalone reimplementation -- intentionally independent
# of the anyshell engine -- covering the two paths the shell tools actually
# take: a semantic error and a normal (data) result.

_PERSISTED_OUTPUT_TAG = "<persisted-output>"
_PERSISTED_OUTPUT_CLOSING_TAG = "</persisted-output>"
_PREVIEW_SIZE_BYTES = 2000
_LEADING_BLANK_LINES = re.compile(r"^(\s*\n)+")


def _format_file_size(size_in_bytes: float) -> str:
    """Render a byte count as bytes / KB / MB / GB (trailing .0 stripped)."""
    kb = size_in_bytes / 1024
    if kb < 1:
        return f"{size_in_bytes} bytes"
    if kb < 1024:
        text = f"{kb:.1f}"
        return f"{text[:-2] if text.endswith('.0') else text}KB"
    mb = kb / 1024
    if mb < 1024:
        text = f"{mb:.1f}"
        return f"{text[:-2] if text.endswith('.0') else text}MB"
    gb = mb / 1024
    text = f"{gb:.1f}"
    return f"{text[:-2] if text.endswith('.0') else text}GB"


def _generate_preview(content: str, max_bytes: int) -> tuple[str, bool]:
    """Return (preview, has_more), cutting on a line boundary when possible."""
    if len(content) <= max_bytes:
        encoded = content.encode("utf-8", errors="replace")
        if len(encoded) <= max_bytes:
            return content, False
    else:
        encoded = content[:max_bytes].encode("utf-8", errors="replace")
    truncated = encoded[:max_bytes]
    last_newline = truncated.rfind(b"\n")
    cut = last_newline if last_newline > max_bytes * 0.5 else max_bytes
    return truncated[:cut].decode("utf-8", errors="ignore"), True


def _build_persisted_message(filepath: str, original_size: int, preview: str, has_more: bool) -> str:
    """Wrap an oversized-output preview in a <persisted-output> block."""
    msg = f"{_PERSISTED_OUTPUT_TAG}\n"
    msg += f"Output too large ({_format_file_size(original_size)}). Full output saved to: {filepath}\n\n"
    msg += f"Preview (first {_format_file_size(_PREVIEW_SIZE_BYTES)}):\n"
    msg += preview
    msg += "\n...\n" if has_more else "\n"
    msg += _PERSISTED_OUTPUT_CLOSING_TAG
    return msg


def _prepend_warning(content: str, warning: str | None) -> str:
    """Prepend a destructive-command warning to content, keeping it visible."""
    if not warning:
        return content
    return f"{warning}\n{content}" if content else warning


def _merge(first: str, second: str) -> str:
    """Join two output streams with a newline, dropping empty ones."""
    if not first:
        return second
    if not second:
        return first
    return f"{first}\n{second}"


@dataclass(frozen=True)
class CommandOutput:
    """Bundled command execution result and rendering configuration."""

    command: str
    stdout: str
    stderr: str
    exit_code: int
    warning: str | None
    max_output_chars: int
    operation: SysOperation | None = None


def render_tool_content(
    output: CommandOutput,
    is_error: bool,
) -> tuple[str, bool]:
    """Render command output into the model-facing (content, is_error) standard.

    Mirrors the bash_v2 post-processing without depending on the anyshell engine:
    stdout and stderr are merged (the error path surfaces the merged stream after
    an ``Exit code N`` header), oversized output is persisted to disk and shown as
    a ``<persisted-output>`` preview, and any destructive-command warning is
    prepended so it stays visible to the model.

    Args:
        output: Bundled command result and rendering configuration.
        is_error: Whether the exit code is semantically an error, as decided by
            the command-aware ``interpret_exit_code``.

    Returns:
        The ``(content, is_error)`` pair for the Anthropic tool_result shape.
    """
    merged = _merge(output.stdout, output.stderr)
    if output.max_output_chars > 0 and len(merged) > output.max_output_chars:
        try:
            path, size = persist_large_output(output.stdout, output.stderr, output.operation)
        except (OSError, RuntimeError, ValueError) as error:
            stdout = (
                f"Full output could not be saved ({type(error).__name__} {str(error)[:300]}).\n"
                f"{truncate_output(merged, _PREVIEW_SIZE_BYTES)}"
            )
            stderr = "(included in truncated output)" if output.stderr else "(empty)"
        else:
            preview, has_more = _generate_preview(_LEADING_BLANK_LINES.sub("", merged).rstrip(), _PREVIEW_SIZE_BYTES)
            stdout = _build_persisted_message(path, size, preview, has_more)
            stderr = "(see persisted output)" if output.stderr else "(empty)"
    else:
        stdout = _LEADING_BLANK_LINES.sub("", output.stdout).rstrip() if output.stdout else "(empty)"
        stderr = output.stderr.rstrip() if output.stderr else "(empty)"

    content = (
        f"Command: {output.command}\n"
        f"Stdout: {stdout}\n\n"
        f"Stderr: {stderr}\n"
        f"Exit Code: {output.exit_code}"
    )
    return _prepend_warning(content, output.warning), is_error


def render_partial_on_failure(
    output: CommandOutput,
    failure_message: str,
) -> str | None:
    """Render output collected before a post-launch failure (e.g. a timeout).

    The shell layer kills the process on timeout but still collects whatever was
    written before the kill. This surfaces that output to the model with the
    failure reason as a header, instead of dropping it.

    Args:
        output: Bundled command result and rendering configuration.
        failure_message: Why the command failed (e.g. the timeout message).

    Returns:
        The model-facing content string, or None when nothing was collected (the
        caller should fall back to the bare failure message).
    """
    if not output.stdout and not output.stderr:
        return None
    content, _ = render_tool_content(output, True)
    return f"{failure_message}\n{content}" if content else failure_message
