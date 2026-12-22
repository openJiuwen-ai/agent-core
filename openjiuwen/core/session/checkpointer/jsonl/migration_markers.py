# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Durable deletion markers shared by JSONL release and offline migration."""

import hashlib
import os
from pathlib import Path

from openjiuwen.core.session.checkpointer.jsonl.engine import _fsync_dir


def tracks_legacy_deletions(root: Path) -> bool:
    """Keep markers in roots with a legacy source or a migration ledger."""
    return (root / "checkpoint.db").is_file() or (root / ".migration").is_dir()


def deletion_marker(root: Path, session_id: str, agent_id: str | None = None) -> Path:
    digest = hashlib.sha256(os.fsencode(os.path.normcase(session_id)))
    if agent_id is not None:
        digest.update(b"\x00" + agent_id.encode("utf-8"))
    return root / ".migration" / "deleted" / digest.hexdigest()


def record_deletion(root: Path, session_id: str, agent_id: str | None = None) -> None:
    """Persist a marker under the session write lock before dropping its data."""
    marker = deletion_marker(root, session_id, agent_id)
    marker.parent.mkdir(parents=True, exist_ok=True)
    with marker.open("ab") as handle:
        os.fsync(handle.fileno())
    for directory in (marker.parent, marker.parent.parent, root):
        _fsync_dir(directory)
