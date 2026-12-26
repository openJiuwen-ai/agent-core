# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Idempotent migration from legacy lite memory to independent DPAPI copies."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Union

from .dpapi_storage import (
    _DATABASE_KIND,
    _MARKDOWN_KIND,
    _decode_envelope,
    _normalize_sqlite_image_for_memory,
    _serialize_sqlite_image,
    _write_envelope_atomic,
    MemoryStorageConflictError,
    protected_file_lock,
    protected_path,
    relative_memory_path,
)

MIGRATION_MANIFEST_VERSION = 1
ProgressCallback = Callable[[str, int, int], None]
_LINEAGE_STATUSES = {"migrated", "already_migrated", "skipped", "conflict"}


@dataclass(frozen=True)
class MemoryMigrationItem:
    """Serializable migration outcome for one source file."""

    source_path: str
    protected_path: str
    kind: str
    status: str
    source_sha256: str
    content_sha256: str
    protected_sha256: Optional[str] = None
    error: Optional[str] = None
    source_wal_sha256: Optional[str] = None
    source_change_counter: Optional[int] = None

    def to_dict(self) -> Dict[str, object]:
        return {
            "source_path": self.source_path,
            "protected_path": self.protected_path,
            "kind": self.kind,
            "status": self.status,
            "source_sha256": self.source_sha256,
            "content_sha256": self.content_sha256,
            "protected_sha256": self.protected_sha256,
            "error": self.error,
            "source_wal_sha256": self.source_wal_sha256,
            "source_change_counter": self.source_change_counter,
        }


@dataclass
class MemoryLiteMigrationResult:
    """Migration result suitable for inclusion in a unified migration manifest."""

    items: List[MemoryMigrationItem] = field(default_factory=list)

    @property
    def complete(self) -> bool:
        return all(item.status in {"migrated", "already_migrated"} for item in self.items)

    @property
    def status(self) -> str:
        return "completed" if self.complete else "failed"

    def to_dict(self) -> Dict[str, object]:
        return {
            "manifest_version": MIGRATION_MANIFEST_VERSION,
            "component": "memory-lite",
            "status": self.status,
            "complete": self.complete,
            "items": [item.to_dict() for item in self.items],
        }


@dataclass(frozen=True)
class _DatabaseSourceState:
    main_sha256: str
    wal_sha256: Optional[str]
    change_counter: int

    @property
    def fingerprint(self) -> str:
        digest = hashlib.sha256()
        digest.update(b"openjiuwen.memory-lite.sqlite-source-v1\x00")
        digest.update(self.main_sha256.encode("ascii"))
        digest.update(b"\x00")
        digest.update((self.wal_sha256 or "").encode("ascii"))
        digest.update(b"\x00")
        digest.update(str(self.change_counter).encode("ascii"))
        return digest.hexdigest()


def _file_sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as source_file:
        for block in iter(lambda: source_file.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _history_by_source(history: Optional[Dict[str, object]]) -> Dict[str, Dict[str, object]]:
    if not history:
        return {}
    items = history.get("items", [])
    if not isinstance(items, list):
        return {}
    mapped = {}
    for item in items:
        if not isinstance(item, dict) or item.get("status") not in _LINEAGE_STATUSES:
            continue
        source_path = item.get("source_path")
        if source_path and item.get("source_sha256"):
            mapped[os.path.normcase(os.path.abspath(os.fspath(source_path)))] = item
    return mapped


def _source_matches_history(
    previous: Optional[Dict[str, object]],
    source_fingerprint: str,
    legacy_main_sha256: Optional[str] = None,
) -> bool:
    if previous is None:
        return False
    previous_hash = previous.get("source_sha256")
    if previous_hash == source_fingerprint:
        return True
    # Manifest versions before WAL tracking stored only the main DB hash. Accept
    # that lineage only when no WAL exists now; otherwise fail closed.
    return bool(
        legacy_main_sha256
        and previous_hash == legacy_main_sha256
        and previous.get("source_wal_sha256") is None
    )


def _existing_plaintext(source_path: str, root: str, kind: str) -> tuple[Optional[bytes], Optional[str]]:
    encrypted_path = protected_path(source_path)
    if not os.path.isfile(encrypted_path):
        return None, None
    with open(encrypted_path, "rb") as encrypted_file:
        encrypted = encrypted_file.read()
    relative_path = relative_memory_path(source_path, root)
    return _decode_envelope(encrypted, relative_path, kind), hashlib.sha256(encrypted).hexdigest()


def _migration_item(
    source_path: str,
    kind: str,
    status: str,
    source_fingerprint: str,
    content_sha256: str,
    protected_sha256: Optional[str] = None,
    error: Optional[str] = None,
    source_state: Optional[_DatabaseSourceState] = None,
) -> MemoryMigrationItem:
    return MemoryMigrationItem(
        source_path=source_path,
        protected_path=protected_path(source_path),
        kind=kind,
        status=status,
        source_sha256=source_fingerprint,
        content_sha256=content_sha256,
        protected_sha256=protected_sha256,
        error=error,
        source_wal_sha256=source_state.wal_sha256 if source_state else None,
        source_change_counter=source_state.change_counter if source_state else None,
    )


def _migrate_bytes(
    source_path: str,
    root: str,
    plaintext: bytes,
    kind: str,
    source_fingerprint: str,
    previous: Optional[Dict[str, object]],
    status_only: bool,
    source_state: Optional[_DatabaseSourceState] = None,
) -> MemoryMigrationItem:
    encrypted_path = protected_path(source_path)
    source_content_sha256 = hashlib.sha256(plaintext).hexdigest()
    legacy_main_hash = (
        source_state.main_sha256
        if source_state and source_state.wal_sha256 is None
        else source_fingerprint if source_state is None else None
    )
    try:
        has_lineage = _source_matches_history(previous, source_fingerprint, legacy_main_hash)
        if previous is not None and not has_lineage:
            return _migration_item(
                source_path,
                kind,
                "conflict",
                source_fingerprint,
                source_content_sha256,
                error="Legacy source hash changed after the recorded migration",
                source_state=source_state,
            )

        existing, existing_sha256 = _existing_plaintext(source_path, root, kind)
        if existing is not None:
            if has_lineage:
                # The source is unchanged and the new envelope authenticates. A
                # secure write is valid evolution; refresh the protected hash.
                return _migration_item(
                    source_path,
                    kind,
                    "already_migrated",
                    source_fingerprint,
                    hashlib.sha256(existing).hexdigest(),
                    protected_sha256=existing_sha256,
                    source_state=source_state,
                )
            if existing == plaintext:
                return _migration_item(
                    source_path,
                    kind,
                    "already_migrated",
                    source_fingerprint,
                    source_content_sha256,
                    protected_sha256=existing_sha256,
                    source_state=source_state,
                )
            return _migration_item(
                source_path,
                kind,
                "conflict",
                source_fingerprint,
                source_content_sha256,
                protected_sha256=existing_sha256,
                error="Protected copy differs and no matching migration lineage exists",
                source_state=source_state,
            )

        if status_only:
            return _migration_item(
                source_path,
                kind,
                "pending",
                source_fingerprint,
                source_content_sha256,
                error="Legacy source has not been migrated",
                source_state=source_state,
            )

        protected_sha256 = _write_envelope_atomic(source_path, root, plaintext, kind=kind)
        return _migration_item(
            source_path,
            kind,
            "migrated",
            source_fingerprint,
            source_content_sha256,
            protected_sha256=protected_sha256,
            source_state=source_state,
        )
    except Exception as exc:
        protected_sha256 = _file_sha256(encrypted_path) if os.path.isfile(encrypted_path) else None
        return _migration_item(
            source_path,
            kind,
            "failed",
            source_fingerprint,
            source_content_sha256,
            protected_sha256=protected_sha256,
            error=str(exc),
            source_state=source_state,
        )


def _migrate_markdown(
    source_path: str,
    root: str,
    previous: Optional[Dict[str, object]],
    status_only: bool,
) -> MemoryMigrationItem:
    with protected_file_lock(source_path):
        source_sha256 = _file_sha256(source_path)
        with open(source_path, "rb") as source_file:
            plaintext = source_file.read()
        item = _migrate_bytes(
            source_path, root, plaintext, _MARKDOWN_KIND, source_sha256, previous, status_only
        )
        if source_sha256 != _file_sha256(source_path):
            if item.status == "migrated":
                try:
                    os.unlink(protected_path(source_path))
                except FileNotFoundError:
                    pass
            return _migration_item(
                source_path,
                _MARKDOWN_KIND,
                "conflict",
                source_sha256,
                hashlib.sha256(plaintext).hexdigest(),
                protected_sha256=item.protected_sha256,
                error="Legacy Markdown changed while it was being migrated",
            )
        return item


def _database_source_state(source_path: str) -> _DatabaseSourceState:
    with open(source_path, "rb") as source_file:
        header = source_file.read(100)
    change_counter = int.from_bytes(header[24:28], "big") if len(header) >= 100 else 0
    wal_path = source_path + "-wal"
    wal_sha256 = _file_sha256(wal_path) if os.path.isfile(wal_path) else None
    return _DatabaseSourceState(
        main_sha256=_file_sha256(source_path),
        wal_sha256=wal_sha256,
        change_counter=change_counter,
    )


def _read_sqlite_image(source_path: str) -> bytes:
    uri = Path(source_path).resolve().as_uri() + "?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    try:
        connection.execute("PRAGMA query_only=ON")
        connection.execute("BEGIN")
        return _serialize_sqlite_image(connection)
    finally:
        connection.close()


def _consistent_sqlite_snapshot(source_path: str) -> tuple[bytes, _DatabaseSourceState]:
    for _ in range(3):
        before = _database_source_state(source_path)
        image = _normalize_sqlite_image_for_memory(_read_sqlite_image(source_path))
        after = _database_source_state(source_path)
        if before == after:
            return image, before
    raise MemoryStorageConflictError("SQLite source or WAL changed during snapshot")


def _migrate_database(
    source_path: str,
    root: str,
    previous: Optional[Dict[str, object]],
    status_only: bool,
) -> MemoryMigrationItem:
    with protected_file_lock(source_path):
        try:
            database_image, source_state = _consistent_sqlite_snapshot(source_path)
        except Exception as exc:
            fallback_hash = _file_sha256(source_path)
            return _migration_item(
                source_path,
                _DATABASE_KIND,
                "failed" if not isinstance(exc, MemoryStorageConflictError) else "conflict",
                fallback_hash,
                "",
                error=f"Could not read a consistent SQLite image and WAL: {exc}",
            )
        item = _migrate_bytes(
            source_path,
            root,
            database_image,
            _DATABASE_KIND,
            source_state.fingerprint,
            previous,
            status_only,
            source_state,
        )
        if _database_source_state(source_path) != source_state:
            if item.status == "migrated":
                try:
                    os.unlink(protected_path(source_path))
                except FileNotFoundError:
                    pass
            return _migration_item(
                source_path,
                _DATABASE_KIND,
                "conflict",
                source_state.fingerprint,
                hashlib.sha256(database_image).hexdigest(),
                protected_sha256=item.protected_sha256,
                error="SQLite main file, change counter, or WAL changed during migration",
                source_state=source_state,
            )
        return item


def _scan_sources(root: str) -> List[tuple[str, str]]:
    sources: List[tuple[str, str]] = []
    if not os.path.isdir(root):
        return sources
    for directory, directory_names, filenames in os.walk(root, followlinks=False):
        directory_names[:] = sorted(
            name for name in directory_names if not os.path.islink(os.path.join(directory, name))
        )
        for filename in sorted(filenames):
            source_path = os.path.join(directory, filename)
            if os.path.islink(source_path):
                continue
            if filename.endswith(".md"):
                sources.append((source_path, _MARKDOWN_KIND))
            elif filename == "memory.db":
                sources.append((source_path, _DATABASE_KIND))
    return sources


def migrate_memory_lite_to_dpapi(
    *,
    memory_root: Optional[Union[str, os.PathLike[str]]] = None,
    coding_memory_root: Optional[Union[str, os.PathLike[str]]] = None,
    user_md_path: Optional[Union[str, os.PathLike[str]]] = None,
    workspace_root: Optional[Union[str, os.PathLike[str]]] = None,
    history: Optional[Dict[str, object]] = None,
    status_only: bool = False,
    progress: Optional[ProgressCallback] = None,
) -> MemoryLiteMigrationResult:
    """Migrate or inspect Markdown and ``memory.db`` below the supplied roots.

    Matching manifest lineage allows authenticated secure writes to evolve while
    the legacy source remains unchanged. A changed source hash, or a differing
    envelope without lineage, is a conflict and is never overwritten.
    """
    if memory_root is None and coding_memory_root is None and user_md_path is None:
        raise ValueError("At least one memory, coding memory, or USER.md source is required")

    sources = []
    seen_sources = set()
    for supplied_root in (memory_root, coding_memory_root):
        if supplied_root is None:
            continue
        root = os.path.abspath(os.fspath(supplied_root))
        for source_path, kind in _scan_sources(root):
            normalized_source = os.path.normcase(os.path.abspath(source_path))
            if normalized_source not in seen_sources:
                seen_sources.add(normalized_source)
                sources.append((root, source_path, kind))
    if user_md_path is not None:
        if workspace_root is None:
            raise ValueError("workspace_root is required when migrating USER.md")
        user_path = os.path.abspath(os.fspath(user_md_path))
        if os.path.isfile(user_path) and not os.path.islink(user_path):
            normalized_source = os.path.normcase(user_path)
            if normalized_source not in seen_sources:
                seen_sources.add(normalized_source)
                sources.append((os.path.abspath(os.fspath(workspace_root)), user_path, _MARKDOWN_KIND))

    previous_by_source = _history_by_source(history)
    result = MemoryLiteMigrationResult()
    total = len(sources)
    for completed, (root, source_path, kind) in enumerate(sources, 1):
        normalized_source = os.path.normcase(os.path.abspath(source_path))
        previous = previous_by_source.get(normalized_source)
        try:
            if kind == _MARKDOWN_KIND:
                item = _migrate_markdown(source_path, root, previous, status_only)
            else:
                item = _migrate_database(source_path, root, previous, status_only)
        except Exception as exc:
            item = _migration_item(source_path, kind, "failed", "", "", error=str(exc))
        result.items.append(item)
        if progress is not None:
            progress("memory-lite", completed, total)
    return result


def _load_data_root_history(data_root: Path) -> Optional[Dict[str, object]]:
    manifest_path = data_root / "agent" / ".secure-data-migration-v1.json"
    if not manifest_path.is_file():
        return None
    with manifest_path.open("r", encoding="utf-8") as manifest_file:
        manifest = json.load(manifest_file)
    history = manifest.get("memory_lite")
    return history if isinstance(history, dict) else None


def migrate_memory_lite_data_root(
    *,
    data_root: Union[str, os.PathLike[str]],
    status_only: bool = False,
    protocol_version: int = MIGRATION_MANIFEST_VERSION,
    progress: Optional[ProgressCallback] = None,
) -> Dict[str, object]:
    """Adapt jiuwenswarm's data-root migration protocol to the root-based API."""
    if protocol_version != MIGRATION_MANIFEST_VERSION:
        raise ValueError(f"Unsupported memory-lite migration protocol: {protocol_version}")
    root = Path(data_root)
    workspace_root = root / "agent" / "workspace"
    result = migrate_memory_lite_to_dpapi(
        memory_root=workspace_root / "memory",
        coding_memory_root=workspace_root / "coding_memory",
        user_md_path=workspace_root / "USER.md",
        workspace_root=workspace_root,
        history=_load_data_root_history(root),
        status_only=status_only,
        progress=progress,
    )
    issue_codes = {
        "pending": "migration_pending",
        "conflict": "migration_conflict",
        "failed": "migration_failed",
    }
    issues = [
        {
            "code": issue_codes[item.status],
            "message": f"{item.source_path}: {item.error or item.status}",
        }
        for item in result.items
        if item.status in issue_codes
    ]
    return {
        "migrated": sum(item.status == "migrated" for item in result.items),
        "skipped": sum(item.status == "already_migrated" for item in result.items),
        "issues": issues,
        "memory_lite": result.to_dict(),
    }


__all__ = [
    "MIGRATION_MANIFEST_VERSION",
    "MemoryLiteMigrationResult",
    "MemoryMigrationItem",
    "migrate_memory_lite_data_root",
    "migrate_memory_lite_to_dpapi",
]
