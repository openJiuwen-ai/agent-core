# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Persist the user's original request as a team-shared baseline file.

``USER_REQUEST.md`` is the acceptance / planning baseline (not a worker
work order). Written into the shared team workspace when a non-empty
``pending_user_query`` is available. Idempotent for identical text;
append-only when the user adds a later distinct message.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path

USER_REQUEST_FILENAME = "USER_REQUEST.md"

_FRONT_MATTER_RE = re.compile(r"^---\n.*?\n---\n", re.DOTALL)


def user_request_path(workspace_path: str | Path) -> Path:
    """Absolute path of ``USER_REQUEST.md`` under the team workspace."""
    return Path(workspace_path) / USER_REQUEST_FILENAME


def _strip_front_matter(text: str) -> str:
    return _FRONT_MATTER_RE.sub("", text, count=1).strip()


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


def write_user_request(
    workspace_path: str | Path | None,
    query: str | None,
    *,
    source: str = "pending_user_query",
) -> str | None:
    """Write or append the user request into the shared team workspace.

    Returns the absolute path written, or ``None`` when skipped (no workspace,
    empty query, or identical body already present).
    """
    text = (query or "").strip()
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
        if text == existing_body or text in existing_body:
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
    "write_user_request",
]
