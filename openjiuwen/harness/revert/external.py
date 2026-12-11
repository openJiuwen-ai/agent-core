# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Back up the files outside the workspace that a shell or code call declares, and put them back.

The model lists in ``external_paths`` the outside paths a call writes. Before the
call each path is backed up: file content goes to the object store and the list
of entries to the call's operation record; a path that does not exist is recorded
as absent. Right after the call the path is recorded again, by content only; when
that fails (too large, unreadable) the reason is kept, and nobody can tell later
whether someone changed the path since; it is still put back.

Reverting the call puts a path back as it was before the call, or deletes it when it
was absent, whatever it holds by then. If it no longer holds what the call left,
someone changed it since; the confirmation names that change, which the revert
overwrites. A path that is too large or unreadable is not backed up and cannot be
put back. Everything here is synchronous; callers run it in a worker thread.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Iterator

from openjiuwen.harness.revert.manifest import Entry, EntryKind, Manifest
from openjiuwen.harness.revert.models import EffectOutcome, LaterChange, PathBackup
from openjiuwen.harness.revert.objects import ObjectStore, hash_stream
from openjiuwen.harness.revert.reasons import (
    BACKUP_MISSING, CANNOT_WRITE, HOLDS_WORKSPACE, IN_STORAGE, TOO_LARGE, TOO_MANY, UNREADABLE,
)
from openjiuwen.harness.revert.workspace import WorkspaceSnapshot, changed_paths
from openjiuwen.core.sys_operation.anchored_directory import anchored_child_directory, anchored_directory

MAX_ENTRIES = 10_000
"""Most entries backed up under one declared path; a larger directory is not backed up."""

Entries = dict[str, Entry]


def resolve_paths(declared: list[str], cwd: Path) -> list[Path]:
    """Declared paths made absolute, without duplicates. A symlink adds the path it points to.

    Directories above the last component are resolved, so the path compares with
    the resolved workspace root; the last component is kept, so a symlink is backed
    up as a link.
    """
    paths: list[Path] = []
    for raw in declared:
        text = raw.strip()
        if not text:
            continue
        path = Path(os.path.expanduser(text))
        path = Path(os.path.abspath(path if path.is_absolute() else cwd / path))
        path = Path(os.path.realpath(path.parent)) / path.name if path.name else path
        found = [path]
        try:
            if path.is_symlink():
                found.append(Path(os.path.realpath(path)))  # Writing through the link changes its target.
        except OSError:
            pass  # A directory above it cannot be searched: the backup says why it cannot read the path.
        paths.extend(p for p in found if p not in paths)
    return paths


def _walk(path: Path, parent_fd: int | None, st: os.stat_result,
          restore: Entries | None, root: Path) -> Iterator[tuple[Path, int | None, os.stat_result]]:
    """Keep each ancestor anchored until its descendants have been read."""
    rel = path.relative_to(root).as_posix()
    name = path if parent_fd is None else path.name
    if stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode):
        saved = restore.get(rel) if restore is not None else None
        saved_mode = stat.S_IMODE(saved.mode) if saved is not None and saved.kind == EntryKind.DIR else None
        if saved_mode is not None and st.st_mode & 0o500 != 0o500 and stat.S_IMODE(st.st_mode) != saved_mode:
            # Only during confirmed restore, reinstate the backed-up directory's mode before enumeration.
            error = WorkspaceSnapshot.set_directory_mode_at(path, name, parent_fd, saved_mode)
            if error:
                raise PermissionError(error)
            st = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        with anchored_child_directory(path, parent_fd) as fd:
            if fd is not None and not os.path.samestat(st, os.fstat(fd)):
                raise OSError(f"directory changed while reading {path}")
            yield path, parent_fd, st
            for child in os.listdir(path if fd is None else fd):
                full = path / child
                child_stat = os.stat(full if fd is None else child, dir_fd=fd, follow_symlinks=False)
                yield from _walk(full, fd, child_stat, restore, root)
    else:
        yield path, parent_fd, st


def capture(
    path: Path, objects: ObjectStore | None, size_cap: int | None, max_entries: int | None = MAX_ENTRIES,
    *, restore: Entries | None = None,
) -> tuple[Entries | None, str | None]:
    """Read the named tree relative to anchored parents. Only a confirmed restore can repair permissions."""
    entries: Entries = {}
    total = 0
    root_seen = False
    full = path
    try:
        with anchored_directory(path.parent) as parent_fd:
            st = os.stat(path if parent_fd is None else path.name, dir_fd=parent_fd, follow_symlinks=False)
            root_seen = True
            for full, fd, item in _walk(path, parent_fd, st, restore, path.parent):
                name = full if fd is None else full.name
                rel = full.relative_to(path.parent).as_posix()
                if stat.S_ISLNK(item.st_mode):
                    entry = Entry(EntryKind.LINK, mode=item.st_mode, link=os.readlink(name, dir_fd=fd))
                elif stat.S_ISDIR(item.st_mode):
                    entry = Entry(EntryKind.DIR, mode=item.st_mode)
                elif stat.S_ISREG(item.st_mode):
                    total += item.st_size
                    if size_cap is not None and total > size_cap:
                        return None, TOO_LARGE.format(size=size_cap)
                    try:
                        digest = _read_regular(name, fd, item, objects)
                        entry = Entry(EntryKind.FILE, digest, item.st_size, item.st_mtime_ns, item.st_ino, item.st_mode)
                    except PermissionError:
                        if restore is None:
                            raise
                        entry = Entry(EntryKind.SKIPPED, mode=item.st_mode)
                else:
                    continue
                entries[rel] = entry
                if max_entries is not None and len(entries) > max_entries:
                    return None, TOO_MANY.format(count=max_entries)
    except FileNotFoundError as exc:
        if not root_seen:
            return None, None
        return None, UNREADABLE.format(path=full, error=exc)
    except (OSError, RecursionError) as exc:
        return None, UNREADABLE.format(path=full, error=str(exc))
    return entries, None


def _read_regular(name: str | Path, parent_fd: int | None, expected: os.stat_result,
                  objects: ObjectStore | None) -> str:
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(name, flags, dir_fd=parent_fd), "rb") as source:
        actual = os.fstat(source.fileno())
        if not stat.S_ISREG(actual.st_mode) or not os.path.samestat(expected, actual):
            raise OSError(f"file changed while reading {name}")
        return objects.put_stream(source, actual.st_size, capped=False) if objects is not None else hash_stream(source)


def _lists(entries: Entries | None) -> dict[str, list] | None:
    return {rel: entry.to_list() for rel, entry in entries.items()} if entries is not None else None


def _entries(lists: dict[str, list] | None) -> Entries | None:
    return {rel: Entry.from_list(raw) for rel, raw in lists.items()} if lists is not None else None


def _same(left: Entries | None, right: Entries | None) -> bool:
    if left is None or right is None:
        return left is None and right is None
    return left.keys() == right.keys() and all(entry.same_content(right[rel]) for rel, entry in left.items())


def back_up_paths(
    declared: list[str],
    cwd: Path,
    workspace_root: Path,
    storage_dir: Path,
    objects: ObjectStore,
    size_cap: int | None,
) -> list[PathBackup]:
    """Back up each declared path outside the workspace before the call writes it."""
    backups = []
    for path in resolve_paths(declared, cwd):
        if path == workspace_root or workspace_root in path.parents:
            continue  # The workspace snapshot covers it.
        if path in workspace_root.parents:
            backups.append(PathBackup(path=str(path), error=HOLDS_WORKSPACE))
        elif path == storage_dir or storage_dir in path.parents or path in storage_dir.parents:
            backups.append(PathBackup(path=str(path), error=IN_STORAGE))
        else:
            entries, error = capture(path, objects, size_cap)
            backups.append(PathBackup(path=str(path), before=_lists(entries), error=error))
    return backups


def record_after(backup: PathBackup, size_cap: int | None) -> PathBackup:
    """Note what the call left at a backed-up path, so a later change by someone else shows."""
    if backup.error is not None:
        return backup
    entries, error = capture(Path(backup.path), None, size_cap)
    if error is not None:  # Kept with the reason: a later change to it cannot be told then.
        return backup.model_copy(update={"after_error": error})
    return backup.model_copy(update={"after": _lists(entries), "after_taken": True})


def backup_changed(backup: PathBackup) -> bool:
    return backup.after_error is not None or not _same(_entries(backup.before), _entries(backup.after))


def later_change(backup: PathBackup) -> LaterChange | None:
    """How someone changed the path after the call, when putting it back overwrites that; else ``None``."""
    if backup.error is not None or not backup.after_taken:
        return None
    current, error = capture(Path(backup.path), None, None, max_entries=None)
    after = _entries(backup.after)
    if error is not None or _same(current, after):
        return None
    if current is None:  # Gone: putting it back overwrites that only when it was there before the call.
        return LaterChange.REMOVED if backup.before is not None else None
    return LaterChange.ADDED if after is None else LaterChange.CHANGED


def put_back(backup: PathBackup, objects: ObjectStore) -> tuple[EffectOutcome, str]:
    """Make ``backup.path`` hold what it held before the call, whatever it holds now; return the outcome and why."""
    path = Path(backup.path)
    before = _entries(backup.before)
    snapshot = WorkspaceSnapshot(path.parent, objects)
    current, error = capture(path, None, None, max_entries=None, restore=before or {})
    if error is not None:
        return EffectOutcome.FAILED, error
    if _same(current, before):
        return EffectOutcome.REVERTED, ""
    changes = changed_paths(Manifest(entries=current or {}), Manifest(entries=before or {}))
    wanted = {rel: entry for rel, (_now, entry) in changes.items()}
    parents = {parent.as_posix() for rel in wanted for parent in Path(rel).parents}
    modes = {rel: stat.S_IMODE(entry.mode) for rel, entry in (before or {}).items()
             if rel in parents and entry.kind == EntryKind.DIR and entry.mode & 0o700 != 0o700}
    report = snapshot.apply(wanted, modes=modes)
    restored, error = capture(path, None, None, max_entries=None)
    if error is None and _same(restored, before):
        return EffectOutcome.REVERTED, ""
    if report.unrecoverable:
        return EffectOutcome.FAILED, BACKUP_MISSING.format(paths=", ".join(report.unrecoverable[:5]))
    failed = ", ".join(sorted(set(report.failed))[:5]) or error or str(path)
    return EffectOutcome.FAILED, CANNOT_WRITE.format(paths=failed)
