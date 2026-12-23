# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Persist the user's original request as a team-shared baseline file.

``USER_REQUEST.md`` is the acceptance / planning baseline (not a worker
work order). Written into the shared team workspace when a non-empty
``pending_user_query`` is available. Idempotent only for an exact match of
the full body or a previously recorded segment; otherwise append a
Follow-up section (never skip on mere substring containment).
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path

USER_REQUEST_FILENAME = "USER_REQUEST.md"

_FRONT_MATTER_RE = re.compile(r"^---\n.*?\n---\n", re.DOTALL)
# Split recorded segments after the first write (original + Follow-up bodies).
_FOLLOW_UP_SPLIT_RE = re.compile(r"\n## Follow-up \([^)]+\)\n\n")
# Swarm injects this block into the leader query. It is not the user's request.
_SOP_BLOCK_RE = re.compile(
    r"\[Team collaboration SOP\].*?\[/Team collaboration SOP\]\s*",
    re.DOTALL,
)


def strip_collaboration_sop(query: str | None) -> str:
    """Drop Swarm SOP blocks so they are not stored as the user's words."""
    return _SOP_BLOCK_RE.sub("", query or "").strip()


def user_request_path(workspace_path: str | Path) -> Path:
    """Absolute path of ``USER_REQUEST.md`` under the team workspace."""
    return Path(workspace_path) / USER_REQUEST_FILENAME


def strip_front_matter(text: str | None) -> str:
    """Drop one leading ``---`` block. The rest is the user's words."""
    return _FRONT_MATTER_RE.sub("", text or "", count=1).strip()


def _strip_front_matter(text: str) -> str:
    return strip_front_matter(text)


def _compose(body: str, *, source: str) -> str:
    captured = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    front = (
        "---\n"
        f"source: {source}\n"
        f"captured_at: {captured}\n"
        "role: acceptance-baseline\n"
        "---\n\n"
    )
    return front + body.strip() + "\n"


def _recorded_segments(existing_body: str) -> list[str]:
    """Return original + each Follow-up body (exact prior messages)."""
    body = existing_body.strip()
    if not body:
        return []
    return [part.strip() for part in _FOLLOW_UP_SPLIT_RE.split(body) if part.strip()]


def _already_recorded(existing_body: str, text: str) -> bool:
    """True only when ``text`` equals the full body or one recorded segment."""
    if text == existing_body.strip():
        return True
    return text in _recorded_segments(existing_body)


def write_user_request(
    workspace_path: str | Path | None,
    query: str | None,
    *,
    source: str = "pending_user_query",
) -> str | None:
    """Write or append the user request into the shared team workspace.

    Returns the absolute path written, or ``None`` when skipped (no workspace,
    empty query, or an exact duplicate of the full body / a prior segment).
    Substring containment alone never skips — short confirmations like
    「可以」must still become Follow-up sections.
    """
    text = strip_collaboration_sop(query)
    if not text or not workspace_path:
        return None

    root = Path(workspace_path)
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None

    path = user_request_path(root)
    if path.exists():
        try:
            existing = path.read_text(encoding="utf-8")
        except OSError:
            return None
        existing_body = _strip_front_matter(existing)
        if _already_recorded(existing_body, text):
            return str(path.resolve())
        # User follow-up: append a dated section, keep prior baseline.
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        addition = f"\n\n## Follow-up ({stamp})\n\n{text}\n"
        try:
            path.write_text(existing.rstrip() + addition, encoding="utf-8")
        except OSError:
            return None
        return str(path.resolve())

    try:
        path.write_text(_compose(text, source=source), encoding="utf-8")
    except OSError:
        return None
    return str(path.resolve())


__all__ = [
    "USER_REQUEST_FILENAME",
    "user_request_path",
    "strip_collaboration_sop",
    "strip_front_matter",
    "write_user_request",
]
