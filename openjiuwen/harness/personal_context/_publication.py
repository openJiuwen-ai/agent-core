# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""A bounded undo record for one PCS publication under context_update.lock."""

from __future__ import annotations

import json
import shutil
from contextlib import suppress
from collections.abc import Callable, Mapping
from pathlib import Path


def recover_publication(home: Path, *, retry_pending: bool = True) -> None:
    """Undo an interrupted write, or discard the journal of a committed write.

    No model, sandbox or current strategy setting is consulted during recovery.
    The caller holds the same lock used for publication and retirement.
    """
    from .context_pipeline import (
        _assert_no_symlinks, _assert_path_chain_no_symlinks, _atomic_write,
        _remove_empty_directories, _validated_relative_path,
    )

    journal = home / "state" / "context-publication"
    _assert_path_chain_no_symlinks(journal)
    if not journal.exists():
        return
    _assert_no_symlinks(journal)
    manifest = journal / "manifest.json"
    if manifest.exists():
        record = json.loads(manifest.read_text(encoding="utf-8"))
        if record.get("version") != 1 or not isinstance(record.get("files"), list):
            raise ValueError("invalid PCS publication record")
        if record.get("committed") is not True:
            for item in record["files"]:
                relative = _validated_relative_path(item["path"], name="publication recovery path")
                if not (
                    item["path"].startswith("workspace/context/")
                    or item["path"].startswith("workspace/source-meta/")
                    or item["path"] == "state/context_levels.json"
                    or item["path"] == "state/knowledge_maintenance.json"
                    or item["path"].startswith("state/cursors/")
                ):
                    raise ValueError("publication recovery path is outside its owned files")
                target = home / relative
                _assert_path_chain_no_symlinks(target)
                expected = item.get("expected")
                if expected is not None:
                    if not isinstance(expected, str) or not expected.isdecimal():
                        raise ValueError("invalid publication metadata snapshot")
                    if not target.exists() or target.read_bytes() != (journal / expected).read_bytes():
                        continue
                previous = item.get("retry", item["before"]) if retry_pending else item["before"]
                if previous is None:
                    target.unlink(missing_ok=True)
                else:
                    if not isinstance(previous, str) or not previous.isdecimal():
                        raise ValueError("invalid publication backup")
                    _atomic_write(target, (journal / previous).read_bytes())
            _remove_empty_directories(home / "workspace" / "context")
    # A directory without a manifest contains only preparation; no public
    # file has changed yet. Failed recovery leaves its record for the next try.
    shutil.rmtree(journal)


def commit_publication(
    home: Path, *, changed_paths: set[str], levels: Mapping[str, str],
    publish: Callable[[], None], cursor: tuple[str, bytes] | None = None,
    source_metadata: Mapping[str, tuple[bytes, bytes]] | None = None,
    retry_cursor: tuple[str, bytes] | None = None,
    maintenance_state: bytes | None = None,
) -> None:
    """Commit content, its sandbox levels and optional cursor, or restore all."""
    from .context_pipeline import _assert_path_chain_no_symlinks, _atomic_write
    from .context_levels import write_levels
    from .source_metadata import _SOURCE_ID

    recover_publication(home)
    journal = home / "state" / "context-publication"
    journal.mkdir(parents=True)
    targets = {"workspace/context/" + path for path in changed_paths}
    targets.add("state/context_levels.json")
    if maintenance_state is not None:
        targets.add("state/knowledge_maintenance.json")
    if cursor is not None:
        targets.add(cursor[0])
    files = []
    for relative in sorted(targets):
        target = home / relative
        _assert_path_chain_no_symlinks(target)
        previous = str(len(files)) if target.exists() else None
        if previous is not None:
            _atomic_write(journal / previous, target.read_bytes())
        files.append({"path": relative, "before": previous})
    for source_id, (before, written) in (source_metadata or {}).items():
        if _SOURCE_ID.fullmatch(source_id) is None:
            raise ValueError("invalid publication source ID")
        relative = f"workspace/source-meta/{source_id}.md"
        target = home / relative
        _assert_path_chain_no_symlinks(target)
        if not target.exists() or target.read_bytes() != written:
            continue
        previous, expected = str(len(files) * 2), str(len(files) * 2 + 1)
        _atomic_write(journal / previous, before)
        _atomic_write(journal / expected, written)
        files.append({"path": relative, "before": previous, "expected": expected})
    if retry_cursor is not None:
        if cursor is None or retry_cursor[0] != cursor[0]:
            raise ValueError("publication retry cursor must match its committed cursor")
        retry_backup = str(len(files) * 2)
        _atomic_write(journal / retry_backup, retry_cursor[1])
        for item in files:
            if item["path"] == cursor[0]:
                item["retry"] = retry_backup
    record = {"version": 1, "files": files, "committed": False}
    manifest = journal / "manifest.json"
    _atomic_write(manifest, json.dumps(record, ensure_ascii=False).encode("utf-8"))
    try:
        publish()
        write_levels(home, levels)
        if maintenance_state is not None:
            _atomic_write(home / "state/knowledge_maintenance.json", maintenance_state)
        if cursor is not None:
            _atomic_write(home / cursor[0], cursor[1])
        record["committed"] = True
        _atomic_write(manifest, json.dumps(record, ensure_ascii=False).encode("utf-8"))
    except BaseException:
        recover_publication(home, retry_pending=False)
        raise
    with suppress(OSError):
        recover_publication(home)
