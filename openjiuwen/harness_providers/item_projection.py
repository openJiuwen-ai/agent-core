# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Validate and project provider items for todo lists, sub-agents, references, and files.

A third-party harness reports these as ``ItemLifecycleEvent`` items of type
``todo``, ``subagent``, ``file``, and ``reference``. Because their payloads cross
a process boundary, every field is validated, bounded, and rebuilt here before
:class:`~openjiuwen.harness_providers.io_adapter.HarnessIOAdapter` emits it as
an ``OutputSchema`` chunk. Host-owned fields (parent session ID, whether a
sub-agent accepts input) are never accepted from provider payloads.
"""

from __future__ import annotations

import math
import mimetypes
import os
import re
import time
from typing import Any

TODO_ITEM = "todo"
SUBAGENT_ITEM = "subagent"
FILE_ITEM = "file"
REFERENCE_ITEM = "reference"

TODO_UPDATED = "todo.updated"
SUBAGENT_UPDATED = "subagent_updated"
SUBAGENT_ACTIVITY = "subagent_activity"
FILE_DELIVERED = "file.delivered"
REFERENCES_UPDATED = "references.updated"

MAX_TODOS = 200
MAX_TEXT_CHARS = 2000
MAX_LABEL_CHARS = 256
MAX_ID_CHARS = 256
MAX_PATH_CHARS = 4096
MAX_REFERENCES = 100

_TODO_STATUSES = frozenset({"pending", "in_progress", "completed", "cancelled"})
_SUBAGENT_STATUSES = frozenset({"running", "idle", "closed"})
_TURN_OUTCOMES = frozenset({"completed", "failed", "cancelled"})
_CLOSED_REASONS = _TURN_OUTCOMES | {"manual", "evicted", "parent_ended"}
_ACTIVITY_KINDS = frozenset({"tool_call", "tool_result", "thinking", "error", "truncated"})
_MIME_TYPE = re.compile(r"^[\w.+-]+/[\w.+-]+$")
_REFERENCE_KIND = re.compile(r"^[a-z][a-z0-9_]{0,31}$")


def _text(value: Any, limit: int) -> str:
    """Truncate ``value`` to ``limit`` characters; non-strings become empty."""
    if not isinstance(value, str):
        return ""
    return value if len(value) <= limit else value[: limit - 3] + "..."


def _label(value: Any, limit: int = MAX_LABEL_CHARS) -> str:
    return _text(value.strip() if isinstance(value, str) else value, limit)


def _identifier(value: Any) -> str | None:
    """Return a non-empty bounded identifier; reject values longer than MAX_ID_CHARS."""
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text if 0 < len(text) <= MAX_ID_CHARS else None


def _choice(value: Any, allowed: frozenset[str]) -> str | None:
    return value if isinstance(value, str) and value in allowed else None


def _count(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _millis(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) and value >= 0 else None


def todo_payload(data: dict[str, Any]) -> dict[str, Any] | None:
    """Return ``{"todos": [...]}`` for a ``todo`` item, or None when invalid."""
    raw = data.get("todos")
    if not isinstance(raw, list):
        return None
    todos: list[dict[str, Any]] = []
    total_count = 0
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        todo_id = _identifier(entry.get("id"))
        if todo_id is None:
            continue
        total_count += 1
        if len(todos) == MAX_TODOS:
            continue
        content = _text(entry.get("content"), MAX_TEXT_CHARS)
        todos.append(
            {
                "id": todo_id,
                "content": content,
                "activeForm": _text(entry.get("activeForm"), MAX_TEXT_CHARS) or content,
                "status": _choice(entry.get("status"), _TODO_STATUSES) or "pending",
            }
        )
    payload: dict[str, Any] = {"todos": todos}
    if total_count > len(todos):
        payload.update(total_count=total_count, truncated=True)
    return payload


def reference_payload(data: dict[str, Any]) -> dict[str, Any] | None:
    """Return ``{"items": [...]}`` for a ``reference`` item, or None when invalid."""
    raw = data.get("items")
    if not isinstance(raw, list):
        return None
    items: list[dict[str, Any]] = []
    for entry in raw:
        if len(items) == MAX_REFERENCES:
            break
        if not isinstance(entry, dict):
            continue
        title = _label(entry.get("title"))
        if not title:
            continue
        kind = entry.get("kind")
        reference: dict[str, Any] = {
            "kind": kind if isinstance(kind, str) and _REFERENCE_KIND.match(kind) else "other",
            "title": title,
            "meta": _label(entry.get("meta")),
            "locked": entry.get("locked") is True,
        }
        reference_id = _identifier(entry.get("id"))
        if reference_id is not None:
            reference["id"] = reference_id
        items.append(reference)
    return {"items": items}


def subagent_chunk(
    data: dict[str, Any],
    *,
    parent_session_id: str,
) -> tuple[str, dict[str, Any]] | None:
    """Return ``(chunk_type, payload)`` for a ``subagent`` item, or None when malformed."""
    if "activity" in data:
        activity = data["activity"]
        if not isinstance(activity, dict):
            return None
        subagent_id = data["subagent_id"] if "subagent_id" in data else activity.get("subagent_id")
        payload = _activity(activity, subagent_id, parent_session_id)
        return None if payload is None else (SUBAGENT_ACTIVITY, {SUBAGENT_ACTIVITY: payload})
    payload = _status(data, parent_session_id)
    return None if payload is None else (SUBAGENT_UPDATED, {SUBAGENT_UPDATED: payload})


def _status(data: dict[str, Any], parent_session_id: str) -> dict[str, Any] | None:
    subagent_id = _identifier(data.get("subagent_id"))
    status = _choice(data.get("status"), _SUBAGENT_STATUSES)
    if subagent_id is None or status is None:
        return None
    updated_at = _millis(data.get("updated_at"))
    if updated_at is None:
        updated_at = time.time() * 1000
    created_at = _millis(data.get("created_at"))
    closed = status == "closed"
    closed_at = _millis(data.get("closed_at")) if closed else None
    if closed and closed_at is None:
        closed_at = updated_at
    return {
        "subagent_id": subagent_id,
        "sub_session_id": subagent_id,
        "parent_session_id": parent_session_id,
        "subagent_type": _label(data.get("subagent_type")),
        "display_name": _label(data.get("display_name")),
        "role": _label(data.get("role")),
        "task_description": _text(data.get("task_description"), MAX_TEXT_CHARS),
        "status": status,
        "turn_outcome": _choice(data.get("turn_outcome"), _TURN_OUTCOMES),
        "closed_at": closed_at,
        "closed_reason": _choice(data.get("closed_reason"), _CLOSED_REASONS) if closed else None,
        "error": _error(data.get("error")),
        "created_at": updated_at if created_at is None else created_at,
        "updated_at": updated_at,
        "revision": _count(data.get("revision")) or 0,
        "lifecycle": "closed" if closed else "live",
        "can_send_input": False,
        "needs_resume": False,
    }


def _error(value: Any) -> dict[str, str] | None:
    if not isinstance(value, dict):
        return None
    code = _label(value.get("code"))
    message = _text(value.get("message"), MAX_TEXT_CHARS)
    if not code and not message:
        return None
    return {"code": code or "ERROR", "message": message or code}


def _activity(
    activity: dict[str, Any],
    raw_id: Any,
    parent_session_id: str,
) -> dict[str, Any] | None:
    subagent_id = _identifier(raw_id)
    kind = _choice(activity.get("kind"), _ACTIVITY_KINDS)
    seq = _count(activity.get("seq"))
    if subagent_id is None or kind is None or seq is None:
        return None
    at_ms = _millis(activity.get("at_ms"))
    payload: dict[str, Any] = {
        "subagent_id": subagent_id,
        "task_id": _identifier(activity.get("task_id")) or subagent_id,
        "seq": seq,
        "kind": kind,
        "summary": _text(activity.get("summary"), MAX_TEXT_CHARS),
        "at_ms": time.time() * 1000 if at_ms is None else at_ms,
        "phase_id": _count(activity.get("phase_id")) or 0,
        "parent_session_id": parent_session_id,
    }
    tool_name = _label(activity.get("tool_name"))
    if tool_name:
        payload["tool_name"] = tool_name
    tool_call_id = _identifier(activity.get("tool_call_id"))
    if tool_call_id is not None:
        payload["tool_call_id"] = tool_call_id
    if isinstance(activity.get("ok"), bool):
        payload["ok"] = activity["ok"]
    dropped = _count(activity.get("dropped"))
    if dropped is not None:
        payload["dropped"] = dropped
    return payload


def file_payload(data: dict[str, Any], *, cwd: str | None) -> dict[str, Any] | None:
    """Return ``{path, name, size, mime_type}`` for a regular file confined inside ``cwd``."""
    raw = data.get("path")
    if (
        not cwd
        or not isinstance(raw, str)
        or not raw
        or len(raw) > MAX_PATH_CHARS
        or not os.path.isabs(raw)
    ):
        return None
    try:
        root = os.path.realpath(cwd)
        path = os.path.realpath(raw)
        if path == root or os.path.commonpath([root, path]) != root or not os.path.isfile(path):
            return None
        size = os.path.getsize(path)
    except (OSError, ValueError):
        return None
    name = os.path.basename(_label(data.get("name")).replace("\\", "/"))
    if name in ("", ".", ".."):
        name = os.path.basename(path)
    mime_type = data.get("mime_type")
    if not (
        isinstance(mime_type, str)
        and len(mime_type) <= MAX_LABEL_CHARS
        and _MIME_TYPE.match(mime_type)
    ):
        mime_type = mimetypes.guess_type(name)[0] or "application/octet-stream"
    return {"path": path, "name": name, "size": size, "mime_type": mime_type}


__all__ = [
    "FILE_DELIVERED",
    "FILE_ITEM",
    "REFERENCES_UPDATED",
    "REFERENCE_ITEM",
    "SUBAGENT_ACTIVITY",
    "SUBAGENT_ITEM",
    "SUBAGENT_UPDATED",
    "TODO_ITEM",
    "TODO_UPDATED",
    "file_payload",
    "reference_payload",
    "subagent_chunk",
    "todo_payload",
]
