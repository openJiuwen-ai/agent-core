# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
"""General lite memory tool implementations without @tool decorator."""

from __future__ import annotations

import asyncio
import os
import posixpath
import re
import threading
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


class _PathLock:
    """Async lock that also excludes callers on other event loops/threads.

    Backed by a thread lock rather than ``asyncio.Lock``: an ``asyncio.Lock``
    binds to the loop that first contended it and cannot exclude another loop
    or thread touching the same memory file.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()

    async def __aenter__(self) -> "_PathLock":
        while not self._lock.acquire(blocking=False):
            await asyncio.sleep(0.005)
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        self._lock.release()


# One lock per resolved file path, so a read-modify-write edit and a write to
# the same memory file cannot interleave regardless of which loop/thread the
# callers run on.
_file_locks: Dict[str, _PathLock] = {}
_file_locks_init_lock = threading.Lock()


def _lock_key(path: str) -> str:
    """Fold aliases that name the same file (``./x``, Windows case).

    No realpath: sandbox paths belong to another filesystem and must not be
    resolved against this host.
    """
    return os.path.normcase(os.path.normpath(path))


async def _get_file_lock(path: str) -> _PathLock:
    key = _lock_key(path)
    with _file_locks_init_lock:
        lock = _file_locks.get(key)
        if lock is None:
            lock = _PathLock()
            _file_locks[key] = lock
    return lock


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
            # Under the same per-file lock as edit: a full overwrite racing an
            # edit (or vice versa) would otherwise silently drop one side.
            file_lock = await _get_file_lock(resolved_path)
            async with file_lock:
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
            # The whole read-replace-write runs under the per-file lock: an
            # append or overwrite landing between the read and the write would
            # otherwise be wiped out by the full-content write back.
            file_lock = await _get_file_lock(resolved_path)
            async with file_lock:
                read_result = await sys_op.fs().read_file(resolved_path)
                if read_result is None or read_result.data is None:
                    # FS backends only tell a missing file apart through the
                    # message; anything else is a read failure worth reporting.
                    if read_result is not None and _is_missing_file_message(read_result.message):
                        return {
                            "success": False,
                            "path": path,
                            "error": f"file not found: {path}",
                        }
                    message = read_result.message if read_result is not None else "empty read result"
                    logger.error(f"Edit failed reading {resolved_path}: {message}")
                    return {
                        "success": False,
                        "path": path,
                        "error": message,
                    }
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
                write_result = await sys_op.fs().write_file(
                    resolved_path,
                    content=new_content,
                    create_if_not_exist=True,
                    prepend_newline=False,
                    append_newline=False,
                )
                # FS backends report a failed write through the result code, not
                # an exception, so it must be checked before claiming success.
                if write_result.code != StatusCode.SUCCESS.code:
                    logger.error(f"Edit write failed for {resolved_path}: {write_result.message}")
                    return {
                        "success": False,
                        "path": path,
                        "error": write_result.message,
                    }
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


def _line_range_to_fs_read(
    first_line: Optional[int], line_cap: Optional[int]
) -> Optional[tuple[int, int]]:
    """Map tool offset/limit to ``read_file(line_range=...)`` (1-based file lines; ``-1`` = through EOF)."""
    if first_line is None:
        return None
    if line_cap is not None:
        return (first_line, first_line + line_cap - 1)
    return (first_line, -1)


def _view_lines(
    all_lines: list[str],
    first_line: Optional[int],
    line_cap: Optional[int],
) -> tuple[str, int, int, int, bool]:
    """``first_line`` is 1-based; returns ``(excerpt, total, start_idx, end_idx, truncated)``."""
    total = len(all_lines)
    start_idx = max(0, first_line - 1) if first_line is not None else 0
    if line_cap is None:
        end_idx = total
    else:
        end_idx = min(start_idx + line_cap, total)
    text = "\n".join(all_lines[start_idx:end_idx])
    cut = line_cap is not None and end_idx < total
    return text, total, start_idx, end_idx, cut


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
        read_result = await sys_op.fs().read_file(
            full_path,
            line_range=_line_range_to_fs_read(offset, limit),
        )
        line_list = (read_result.data.content or "").split("\n")
        body, n_total, start_idx, end_idx, truncated = _view_lines(
            line_list, offset, limit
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
