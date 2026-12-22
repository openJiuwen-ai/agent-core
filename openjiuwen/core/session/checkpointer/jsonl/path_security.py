# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

"""Session id validation and on-disk file naming for the JSONL checkpointer.

``session_id`` is the only caller-controlled component that reaches the file
system, so it is validated against a strict whitelist *and* every derived path
is re-checked to stay inside the resolved ``root`` (defence in depth).

Per-session file set (all directly under ``root``)::

    <session_id>.jsonl                      active segment
    <session_id>.YYYYMMDD_HHMMSS[_N].jsonl  archived (rotated) segments, UTC
    <session_id>.snapshot.tmp               rotation temp file
    <session_id>.lock                       single-writer lock file

Because the whitelist forbids ``.`` inside ``session_id`` the suffix after the
first ``.`` is unambiguous, so archives can be matched with an exact regex.
"""

import os
import re
import stat
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

_SESSION_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,128}")

_WINDOWS_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"} | {f"COM{i}" for i in range(1, 10)} | {f"LPT{i}" for i in range(1, 10)}
)

ACTIVE_SUFFIX = ".jsonl"
LOCK_SUFFIX = ".lock"
SNAPSHOT_TMP_SUFFIX = ".snapshot.tmp"
ARCHIVE_STAMP_FORMAT = "%Y%m%d_%H%M%S"


def validate_session_id(session_id: str) -> None:
    """Validate ``session_id``; raise ``ValueError`` when it is unsafe.

    Rules: non-empty ``str`` fully matching ``[A-Za-z0-9_-]{1,128}`` (this
    already excludes ``.``/``..``, path separators, NUL and control
    characters, spaces and non-ASCII text) and not a Windows reserved device
    name (case-insensitive). No sanitising or silent fallback is performed.
    """
    if not isinstance(session_id, str) or not session_id:
        raise ValueError("session_id must be a non-empty string")
    # ``fullmatch`` (not ``$``) so a trailing "\n" cannot slip through.
    if _SESSION_ID_PATTERN.fullmatch(session_id) is None:
        raise ValueError(f"invalid session_id {session_id!r}: must match [A-Za-z0-9_-]{{1,128}}")
    if session_id.upper() in _WINDOWS_RESERVED_NAMES:
        raise ValueError(f"invalid session_id {session_id!r}: reserved device name")


@dataclass(frozen=True)
class SessionFilePaths:
    """Resolved file set of one session. Construct via :func:`resolve_session_files`."""

    root: Path
    session_id: str
    active: Path
    snapshot_tmp: Path
    lock: Path

    def archive_path(self, stamp: str, index: int = 0) -> Path:
        """Return the archive path for ``stamp`` (``index`` > 0 adds ``_<index>``), root-checked."""
        suffix = f"_{index}" if index > 0 else ""
        return _checked(self.root, self.root / f"{self.session_id}.{stamp}{suffix}{ACTIVE_SUFFIX}")

    def list_archives(self) -> list[Path]:
        """Return existing archive segments sorted oldest -> newest by ``(timestamp, suffix_index)``."""
        pattern = re.compile(rf"^{re.escape(self.session_id)}\.(\d{{8}}_\d{{6}})(?:_(\d+))?\.jsonl$")
        found: list[tuple[str, int, Path]] = []
        try:
            entries = os.scandir(self.root)
        except (FileNotFoundError, NotADirectoryError):
            return []
        with entries:
            for entry in entries:
                match = pattern.match(entry.name)
                if match is None or not entry.is_file():
                    continue
                try:
                    path = _checked(self.root, Path(entry.path))
                except ValueError:
                    # Symlinked archive pointing outside root: never read or trust it.
                    continue
                found.append((match.group(1), int(match.group(2) or 0), path))
        found.sort(key=lambda item: (item[0], item[1]))
        return [item[2] for item in found]

    def next_archive_path(self, now: datetime | None = None) -> Path:
        """Return a not-yet-existing archive path for ``now`` (UTC), probing ``_1``, ``_2`` ... on collision."""
        moment = now if now is not None else datetime.now(UTC)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        stamp = moment.astimezone(UTC).strftime(ARCHIVE_STAMP_FORMAT)
        index = 0
        while True:
            candidate = self.archive_path(stamp, index)
            if not candidate.exists():
                return candidate
            index += 1


def _checked(root_resolved: Path, target: Path) -> Path:
    """Ensure ``target`` stays inside ``root_resolved`` after resolution; return it."""
    try:
        target.resolve(strict=False).relative_to(root_resolved)
    except ValueError as exc:
        raise ValueError(f"path {target} escapes root {root_resolved}") from exc
    return target


def _session_child(root: Path, name: str) -> Path:
    """Check one validated basename without resolving its ancestors for every sibling."""
    target = root / name
    if os.name == "posix":
        try:
            mode = target.lstat().st_mode
        except FileNotFoundError:
            return target
        if not stat.S_ISLNK(mode):
            return target
    # Keep full resolution for links (including dangling ones) and Windows reparse points.
    return _checked(root, target)


def resolve_session_files(root: Path, session_id: str) -> SessionFilePaths:
    """Validate ``session_id`` and build its file set under ``root``.

    Reads path metadata but never creates files. Raises
    ``ValueError`` for an invalid ``session_id`` or any path escaping ``root``.
    """
    validate_session_id(session_id)
    root_resolved = Path(root).resolve(strict=False)
    paths = SessionFilePaths(
        root=root_resolved,
        session_id=session_id,
        active=_session_child(root_resolved, f"{session_id}{ACTIVE_SUFFIX}"),
        snapshot_tmp=_session_child(root_resolved, f"{session_id}{SNAPSHOT_TMP_SUFFIX}"),
        lock=_session_child(root_resolved, f"{session_id}{LOCK_SUFFIX}"),
    )
    if os.name == "posix" and root_resolved.resolve(strict=False) != root_resolved:
        raise ValueError("JSONL root changed during path validation")
    return paths
