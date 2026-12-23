# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
"""General lite memory tool implementations without @tool decorator."""

from __future__ import annotations

import os
import posixpath
import re
from typing import Any, Dict, Optional, TYPE_CHECKING

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.logging import memory_logger as logger
from openjiuwen.core.memory.lite.memory_tool_context import MemoryToolContext

if TYPE_CHECKING:
    from openjiuwen.core.sys_operation import SysOperation
    from openjiuwen.harness.workspace.workspace import Workspace

# FS backends share one error code for every read failure and only tell a
# missing file apart through the message, so match the known phrasings.
_MISSING_FILE_MARKERS = (
    "file not found:",
    "file does not exist:",
    "no such file or directory",
    "[winerror 2]",
)


def _is_missing_file_message(message: Any) -> bool:
    lowered = str(message).lower()
    return any(marker in lowered for marker in _MISSING_FILE_MARKERS)


async def _probe_file_existed(sys_op: "SysOperation", path: str) -> Optional[bool]:
    """Report whether ``path`` exists before a write.

    Returns ``True`` when the file can be read, ``False`` only when the backend
    says it is missing, and ``None`` when the read failed for another reason
    (encoding, lock timeout, sandbox denial), since that says nothing about
    whether the file is new. Reads a single line so large memory files are not
    loaded in full.
    """
    try:
        probe = await sys_op.fs().read_file(path, head=1)
    except FileNotFoundError:
        return False
    except Exception as probe_error:
        logger.warning(f"Memory write existence probe failed for {path}: {probe_error}")
        return None
    if probe.code == StatusCode.SUCCESS.code:
        return True
    if _is_missing_file_message(probe.message):
        return False
    logger.warning(f"Memory write existence probe failed for {path}: {probe.message}")
    return None


def _posix_join(*parts: Any) -> Optional[str]:
    """Join path segments with POSIX separators.

    Memory paths are consumed by sandbox ``sys_operation`` backends where the
    filesystem is POSIX. ``os.path.join`` on a Windows host emits ``\\``
    separators, which POSIX treats as filename characters and corrupts every
    memory write. Forward slashes remain valid for local Windows file IO.
    """
    normalized = []
    first = True
    for part in parts:
        if not part:
            continue
        segment = str(part).replace("\\", "/")
        if not first and segment.startswith("/"):
            # A leading slash makes posixpath.join discard everything before
            # it, so a segment like "/etc/evil.md" would escape the memory
            # root entirely; strip it to keep the result under the root.
            segment = segment.lstrip("/")
        normalized.append(segment)
        first = False
    if not normalized:
        return None
    return posixpath.join(*normalized)


def validate_memory_path(path: str, workspace: "Workspace") -> tuple[bool, str]:
    """Validate that path is within the memory directory. ``workspace`` is required."""
    if workspace is None:
        return (False, "Workspace not initialized")
    # Normalise separators up front: a backslash-absolute path such as
    # "\etc\evil.md" must hit the same traversal guard as "/etc/evil.md", and
    # os.path.basename is host-dependent ("\etc\x.md" survives basename intact
    # on POSIX hosts, where "\" is not a separator).
    path = str(path).replace("\\", "/")
    if ".." in path or path.startswith("/"):
        return (False, "Invalid path: directory traversal not allowed")
    basename = os.path.basename(path)
    memory_dir = workspace.get_node_path("memory")
    if basename == "USER.md":
        node_path = workspace.get_node_path("USER.md")
        resolved_path = str(node_path).replace("\\", "/") if node_path is not None else None
    elif basename == "MEMORY.md":
        memory_rel = workspace.get_directory("MEMORY.md")
        resolved_path = _posix_join(memory_dir, memory_rel) if memory_dir and memory_rel else None
    elif re.match(r"^\d{4}-\d{2}-\d{2}\.md$", basename):
        daily_rel = workspace.get_directory("daily_memory")
        resolved_path = _posix_join(memory_dir, daily_rel, basename) if memory_dir and daily_rel else None
    else:
        resolved_path = _posix_join(memory_dir, basename) if memory_dir else None
    if resolved_path is None:
        return (False, f"Cannot resolve path: {path}")
    return (True, str(resolved_path))


async def memory_search_with_context(
    ctx: Optional[MemoryToolContext],
    query: str,
    max_results: Optional[int] = None,
    min_score: Optional[float] = None,
    session_key: Optional[str] = None,
) -> Dict[str, Any]:
    if ctx is None:
        return {
            "results": [],
            "disabled": True,
            "error": "Memory manager not available",
        }
    if not await ctx.ensure_manager():
        return {
            "results": [],
            "disabled": True,
            "error": "Memory manager not available",
        }
    if not ctx.manager:
        return {
            "results": [],
            "disabled": True,
            "error": "Memory manager not initialized",
        }
    try:
        opts: Dict[str, Any] = {}
        if max_results is not None:
            opts["max_results"] = max_results
        if min_score is not None:
            opts["min_score"] = min_score
        if session_key is not None:
            opts["session_key"] = session_key
        results = await ctx.manager.search(query, opts=opts if opts else None)
        for r in results:
            if r["start_line"] == r["end_line"]:
                r["citation"] = f"{r['path']}#L{r['start_line']}"
            else:
                r["citation"] = f"{r['path']}#L{r['start_line']}-L{r['end_line']}"
        status = ctx.manager.status()
        return {
            "results": results,
            "provider": status.get("provider"),
            "model": status.get("model"),
            "search_mode": "semantic" if status.get("embedding", {}).get("available") else "keyword_only",
            "embedding_available": bool(status.get("embedding", {}).get("available")),
            "embedding_error": status.get("embedding", {}).get("error"),
            "disabled": False,
        }
    except Exception as e:
        logger.error(f"Memory search failed: {e}")
        return {"results": [], "disabled": True, "error": str(e)}


async def memory_get_with_context(
    ctx: Optional[MemoryToolContext],
    path: str,
    from_line: Optional[int] = None,
    lines: Optional[int] = None,
) -> Dict[str, Any]:
    ws = ctx.workspace if ctx else None
    if ws is None:
        return {"path": path, "text": "", "disabled": True, "error": "Workspace not initialized"}
    is_valid, result = validate_memory_path(path, ws)
    if not is_valid:
        return {"path": path, "text": "", "disabled": True, "error": result}
    resolved_path = result
    if ctx is None:
        return {"path": resolved_path, "text": "", "disabled": True, "error": "Memory manager not available"}
    if not await ctx.ensure_manager():
        return {"path": resolved_path, "text": "", "disabled": True, "error": "Memory manager not available"}
    if not ctx.manager:
        return {"path": resolved_path, "text": "", "disabled": True, "error": "Memory manager not initialized"}
    try:
        rf = await ctx.manager.read_file(
            rel_path=resolved_path, from_line=from_line, lines=lines
        )
        return {**rf, "disabled": False}
    except Exception as e:
        logger.error(f"Memory get failed: {e}")
        return {"path": resolved_path, "text": "", "disabled": True, "error": str(e)}


async def write_memory_with_context(
    ctx: Optional[MemoryToolContext],
    path: str,
    content: str,
    append: bool = False,
) -> Dict[str, Any]:
    try:
        if ctx is None:
            return {"success": False, "path": path, "error": "Workspace not initialized"}
        ws = ctx.workspace if ctx else None
        if ws is None:
            return {"success": False, "path": path, "error": "Workspace not initialized"}
        is_valid, result = validate_memory_path(path, ws)
        if not is_valid:
            return {"success": False, "path": path, "error": result}
        resolved_path = result
        sys_op = ctx.sys_operation if ctx else None
        if sys_op:
            # fs().write_file() reports the number of bytes written, not the
            # file size after the write, so it cannot tell whether the target
            # already existed. Probe before writing instead.
            file_existed = await _probe_file_existed(sys_op, resolved_path)
            write_result = await sys_op.fs().write_file(
                resolved_path,
                content=content,
                create_if_not_exist=True,
                prepend_newline=append,
                append=append,
            )
            # FS backends report a failed write through the result code, not
            # an exception, so it must be checked before claiming success.
            if write_result.code != StatusCode.SUCCESS.code:
                logger.error(f"Memory write failed for {resolved_path}: {write_result.message}")
                return {"success": False, "path": resolved_path, "error": write_result.message}
            logger.info(f"{'Appended to' if append else 'Wrote'} file: {resolved_path}")
            return {
                "success": True,
                "path": resolved_path,
                "fullPath": resolved_path,
                "appended": append,
                "fileExisted": file_existed,
            }
        logger.error("Memory write failed, no available sys_operation")
    except Exception as e:
        logger.error(f"Write failed: {e}")
        return {"success": False, "path": path, "error": str(e)}
    return {"success": False, "path": path, "error": "Memory write failed, no available sys_operation"}


async def edit_memory_with_context(
    ctx: Optional[MemoryToolContext],
    path: str,
    old_text: str,
    new_text: str,
) -> Dict[str, Any]:
    try:
        ws = ctx.workspace if ctx else None
        if ws is None:
            return {"success": False, "path": path, "error": "Workspace not initialized"}
        is_valid, result = validate_memory_path(path, ws)
        if not is_valid:
            return {"success": False, "path": path, "error": result}
        resolved_path = result
        sys_op = ctx.sys_operation if ctx else None
        if sys_op:
            read_result = await sys_op.fs().read_file(resolved_path)
            content = read_result.data.content
            if old_text not in content:
                return {
                    "success": False,
                    "path": path,
                    "error": "old_text not found in file. Use read_memory tool to check exact content.",
                }
            occurrences = content.count(old_text)
            if occurrences > 1:
                return {
                    "success": False,
                    "path": path,
                    "error": f"old_text appears {occurrences} times in file. Be more specific.",
                }
            new_content = content.replace(old_text, new_text, 1)
            await sys_op.fs().write_file(
                resolved_path,
                content=new_content,
                create_if_not_exist=True,
                prepend_newline=False,
                append_newline=False,
            )
            logger.info(f"Edited file: {resolved_path}")
            return {
                "success": True,
                "path": resolved_path,
                "replaced": old_text,
                "new_text": new_text,
            }
        logger.error("Edit failed, no available sys_operation")
        return {
            "success": False,
            "path": path,
            "error": "Edit failed, no available sys_operation.",
        }
    except Exception as e:
        logger.error(f"Edit failed: {e}")
        return {"success": False, "path": path, "error": str(e)}


async def _read_lines_window(
    fs: Any,
    path: str,
    first_line: Optional[int],
    line_cap: Optional[int],
) -> tuple[str, int, int, int, bool]:
    """Stream ``path`` once and keep only the requested line window.

    ``total`` matches the number of entries ``content.split("\\n")`` yields, so
    ``totalLines`` and ``truncated`` still describe the whole file without
    loading it into memory.
    """
    start_idx = max(0, first_line - 1) if first_line is not None else 0
    limit_idx = None if line_cap is None else start_idx + line_cap
    kept: list[str] = []
    total = 0

    def keep(line: str) -> None:
        if total >= start_idx and (limit_idx is None or total < limit_idx):
            kept.append(line)

    pending = ""
    saw_text = False
    ends_with_newline = False
    async for chunk in fs.read_file_stream(path):
        data = getattr(chunk, "data", None)
        if data is None:
            raise RuntimeError(getattr(chunk, "message", "") or "read failed")
        text = data.chunk_content or ""
        if not text:
            continue
        saw_text = True
        ends_with_newline = text.endswith("\n")
        pending += text
        parts = pending.split("\n")
        pending = parts.pop()
        for line in parts:
            keep(line)
            total += 1

    keep(pending if saw_text and not ends_with_newline else "")
    total += 1
    end_idx = total if limit_idx is None else min(limit_idx, total)
    cut = limit_idx is not None and end_idx < total
    return "\n".join(kept), total, start_idx, end_idx, cut


async def read_memory_with_context(
    ctx: Optional[MemoryToolContext],
    path: str,
    offset: Optional[int] = None,
    limit: Optional[int] = None,
) -> Dict[str, Any]:
    try:
        ws = ctx.workspace if ctx else None
        if ws is None:
            return {"success": False, "path": path, "content": "", "error": "Workspace not initialized"}
        is_valid, result = validate_memory_path(path, ws)
        if not is_valid:
            return {"success": False, "path": path, "content": "", "error": result}
        full_path = result
        sys_op = ctx.sys_operation if ctx else None
        if not sys_op:
            logger.error("Read memory failed, no available sys_operation")
            return {"success": False, "path": path, "error": "Read failed, no available sys_operation."}
        # Stream the file to count every line while retaining only the
        # requested window: totalLines/truncated describe the whole file, and
        # slicing the requested page once keeps offsets past the first page
        # correct.
        body, n_total, start_idx, end_idx, truncated = await _read_lines_window(
            sys_op.fs(), full_path, offset, limit
        )
        return {
            "success": True,
            "path": full_path,
            "content": body,
            "totalLines": n_total,
            "start_line": start_idx + 1,
            "end_line": end_idx,
            "truncated": truncated,
        }
    except Exception as e:
        logger.error(f"Read failed: {e}")
        return {"success": False, "path": path, "content": "", "error": str(e)}


__all__ = [
    "validate_memory_path",
    "memory_search_with_context",
    "memory_get_with_context",
    "write_memory_with_context",
    "edit_memory_with_context",
    "read_memory_with_context",
]
