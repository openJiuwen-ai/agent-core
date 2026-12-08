# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Workspace manifests: what every path held at one scan.

A manifest maps a workspace-relative POSIX path to an :class:`Entry`. Files are
named by the sha256 of their content in the object store. The stat fields let the
next scan reuse a digest without reading the file again, the way the git index
does.

The latest scan is stored as a :class:`ManifestRecord` so the next process reuses
its digests; a call's own changes are stored with the call.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import build_error
from openjiuwen.harness.revert.models import SCHEMA_VERSION

RACY_WINDOW_NS = 2_000_000_000
"""A file modified this close to a scan may change again within the same mtime tick."""


class EntryKind(str, Enum):
    FILE = "f"
    LINK = "l"
    DIR = "d"
    SKIPPED = "s"
    """A regular file over the size cap: present, but its content is not stored."""


@dataclass(frozen=True)
class Entry:
    kind: EntryKind
    digest: str | None = None
    size: int = 0
    mtime_ns: int = 0
    ino: int = 0
    mode: int = 0
    link: str | None = None
    ctime_ns: int = 0
    """When the inode last changed. Unlike ``mtime_ns`` no tool can set it back; ``0`` in records made before it was kept."""

    def same_content(self, other: "Entry | None") -> bool:
        """Same thing at this path, ignoring when it was last touched.

        The permissions of a link do not count: Linux gives every link 0777, and on macOS a
        link takes the umask of whoever made it, so a link put back may read differently.
        """
        if other is None or self.kind != other.kind:
            return False
        if self.kind != EntryKind.LINK and (self.mode & 0o7777) != (other.mode & 0o7777):
            return False
        if self.kind == EntryKind.FILE:
            return self.digest == other.digest
        if self.kind == EntryKind.LINK:
            return self.link == other.link
        if self.kind == EntryKind.SKIPPED:
            return (self.size, self.mtime_ns, self.ino) == (other.size, other.mtime_ns, other.ino)
        return True

    def to_list(self) -> list:
        return [self.kind.value, self.digest, self.size, self.mtime_ns, self.ino, self.mode, self.link, self.ctime_ns]

    @classmethod
    def from_list(cls, raw: list) -> "Entry":
        kind, digest, size, mtime_ns, ino, mode, link, *rest = raw
        return cls(EntryKind(kind), digest, size, mtime_ns, ino, mode, link, rest[0] if rest else 0)


@dataclass
class Manifest:
    entries: dict[str, Entry] = field(default_factory=dict)
    scan_ns: int = 0
    """When the scan that produced this manifest started."""
    build_outputs: list[str] = field(default_factory=list)
    """Build output directories seen by the scan; they are not in ``entries``."""
    dependency_dirs: list[str] = field(default_factory=list)
    """Dependency directories seen by the scan; their package lists are kept instead."""

    unreadable_dirs: set[str] = field(default_factory=set)

    def observes(self, path: str) -> bool:
        """Whether the scan reached the parent of this entry."""
        if not self.unreadable_dirs:
            return True
        return not any(parent.as_posix() in self.unreadable_dirs for parent in Path(path).parents)

    def trusted(self, path: str, size: int, mtime_ns: int, ino: int, mode: int, ctime_ns: int) -> Entry | None:
        """The cached entry for ``path`` when its stat still matches and is not racy.

        ``ctime_ns`` catches a rewrite that kept the size and set the old mtime back (``touch -r``, ``cp -p``).
        """
        entry = self.entries.get(path)
        if entry is None or entry.kind not in (EntryKind.FILE, EntryKind.SKIPPED):
            return None
        if (entry.size, entry.mtime_ns, entry.ino, entry.mode, entry.ctime_ns) != (size, mtime_ns, ino, mode, ctime_ns):
            return None
        if entry.mtime_ns >= self.scan_ns - RACY_WINDOW_NS:
            return None
        return entry

    def same_content(self, other: "Manifest") -> bool:
        if self.entries.keys() != other.entries.keys():
            return False
        return all(entry.same_content(other.entries[path]) for path, entry in self.entries.items())

    def skipped(self) -> list[str]:
        return sorted(path for path, entry in self.entries.items() if entry.kind == EntryKind.SKIPPED)


@dataclass(frozen=True)
class ManifestRecord:
    """Full snapshot used as the next scan's stat cache."""

    scan_ns: int
    entries: dict[str, list]

    @classmethod
    def from_manifest(cls, manifest: Manifest) -> "ManifestRecord":
        return cls(manifest.scan_ns, {path: entry.to_list() for path, entry in manifest.entries.items()})

    def to_manifest(self) -> Manifest:
        return Manifest(entries={path: Entry.from_list(raw) for path, raw in self.entries.items()}, scan_ns=self.scan_ns)

    def to_json(self) -> str:
        return json.dumps({
            "schema_version": SCHEMA_VERSION,
            "scan_ns": self.scan_ns,
            "entries": self.entries,
        }, separators=(",", ":"))

    @classmethod
    def from_json(cls, raw: str | bytes) -> "ManifestRecord":
        data = json.loads(raw)
        if data.get("schema_version") != SCHEMA_VERSION:
            raise build_error(
                StatusCode.DEEPAGENT_RUNTIME_ERROR,
                error_msg=f"unknown manifest schema_version {data.get('schema_version')}",
            )
        return cls(data["scan_ns"], data["entries"])
