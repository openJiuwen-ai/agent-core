# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Scan a workspace into a manifest, compare two scans, and put chosen paths back.

A tool call's file changes are the difference between the scan before it and the
scan after it. Reverting the call writes each changed path back to its entry in the
scan before, or deletes it when it did not exist then: a directory with all that is in
it by then, except kept directories; a directory that only got other permissions gets
its old permissions back.

Three kinds of directory stay out of the scans:

- dependency directories, named in ``dependency_dirs`` at any depth, and conda
  environments (a directory with ``conda-meta/history``) whatever their name; their
  package lists are kept instead;
- build outputs, named in ``build_output_dirs`` **and** ignored by git, so a
  ``build/`` that holds sources is still scanned;
- kept directories, given as paths in ``kept_dirs``, such as the agent's memory.

``.git`` is scanned like any other directory and is exempt from the size cap.
Everything here is synchronous; callers run it in a worker thread.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from openjiuwen.core.common.logging import logger
from openjiuwen.harness.revert.dependencies import is_conda_env
from openjiuwen.harness.revert.manifest import Entry, EntryKind, Manifest
from openjiuwen.harness.revert.objects import ObjectStore
from openjiuwen.core.sys_operation.anchored_directory import anchored_directory

DEFAULT_DEPENDENCY_DIRS = frozenset({"node_modules", ".venv", "venv", ".tox"})
DEFAULT_BUILD_OUTPUT_DIRS = frozenset({"dist", "build", "target", ".next"})
_GIT_TIMEOUT_S = 10


def _git(root: Path, *args: str, stdin: str | None = None) -> subprocess.CompletedProcess | None:
    executable = shutil.which("git")
    if executable is None:
        return None
    try:
        return subprocess.run(
            [os.path.abspath(executable), "-C", str(root), *args],
            input=stdin, capture_output=True, text=True, timeout=_GIT_TIMEOUT_S, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None


@dataclass
class ApplyReport:
    """What putting paths back did."""

    written: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    unrecoverable: list[str] = field(default_factory=list)
    """Paths whose earlier content was never stored (over the size cap or unreadable)."""
    failed: list[str] = field(default_factory=list)
    errors: dict[str, str] = field(default_factory=dict)


def _kind(entry: os.stat_result) -> EntryKind:
    """A link (or a Windows reparse point, such as a junction), a directory, or a file."""
    if stat.S_ISLNK(entry.st_mode) or getattr(entry, "st_file_attributes", 0) & getattr(
        stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0
    ):
        return EntryKind.LINK
    return EntryKind.DIR if stat.S_ISDIR(entry.st_mode) else EntryKind.FILE


def _depth(path: str) -> int:
    return path.count("/")


def changed_paths(before: Manifest, after: Manifest) -> dict[str, tuple[Entry | None, Entry | None]]:
    """Every path whose entry differs between two scans, with its entry in each (``None``: absent)."""
    changes: dict[str, tuple[Entry | None, Entry | None]] = {}
    for path in before.entries.keys() | after.entries.keys():
        if path in after.unreadable_dirs and path in before.dependency_dirs:
            continue
        if path in before.unreadable_dirs and path in after.dependency_dirs:
            continue
        if not before.observes(path) or not after.observes(path):
            continue
        old, new = before.entries.get(path), after.entries.get(path)
        if old is None or new is None or not old.same_content(new):
            changes[path] = (old, new)
    return dict(sorted(changes.items()))


class WorkspaceSnapshot:
    """Scans one workspace directory and writes paths back from an :class:`ObjectStore`."""

    def __init__(
        self,
        root: Path,
        objects: ObjectStore,
        *,
        dependency_dirs: frozenset[str] = DEFAULT_DEPENDENCY_DIRS,
        build_output_dirs: frozenset[str] = DEFAULT_BUILD_OUTPUT_DIRS,
        kept_dirs: frozenset[str] = frozenset(),
    ):
        self.root = root
        self.objects = objects
        self._dependency_dirs = dependency_dirs
        self._build_output_dirs = build_output_dirs
        self._kept_dirs = kept_dirs

    # --------------------------------------------------------------------- scan

    def scan(self, cache: Manifest | None) -> Manifest:
        """Record every path under the root; reuse digests whose stat ``cache`` still trusts.

        A directory whose entries cannot all be read is recorded as unreadable, and nothing
        in it is: a directory without search permission (``chmod 600``), or one holding a
        name that is not UTF-8, which the records cannot hold. A path removed while the scan
        runs is left out.
        """
        manifest = Manifest(scan_ns=time.time_ns())
        if not self.root.is_dir():
            return manifest

        def record_error(error: OSError) -> None:
            manifest.unreadable_dirs.add(Path(error.filename).relative_to(self.root).as_posix())

        for dirpath, dirnames, filenames in os.walk(self.root, followlinks=False, onerror=record_error):
            base = Path(dirpath)
            found = Manifest()
            try:
                dirnames[:] = self._scan_directory(base, dirnames, filenames, found, cache)
            except (OSError, UnicodeError) as exc:
                logger.warning("revert: cannot read the entries of %s: %s", base, exc)
                manifest.unreadable_dirs.add(base.relative_to(self.root).as_posix())
                dirnames[:] = []
                continue
            manifest.entries.update(found.entries)
            manifest.dependency_dirs.extend(found.dependency_dirs)
            manifest.unreadable_dirs |= found.unreadable_dirs
        return manifest

    def _scan_directory(
        self, base: Path, dirnames: list[str], filenames: list[str], found: Manifest, cache: Manifest | None,
    ) -> list[str]:
        """Record the entries of one directory in ``found``; return the subdirectories to scan next."""
        for name in (*dirnames, *filenames):
            name.encode("utf-8")  # A name the file system gave as bytes that are not UTF-8.
        candidates = [
            (base / name).relative_to(self.root).as_posix()
            for name in dirnames
            if name in self._build_output_dirs and not (base / name).is_symlink()
        ]
        ignored = self._git_ignored(candidates) if candidates else set()
        descend = []
        for name in dirnames:
            full = base / name
            rel = full.relative_to(self.root).as_posix()
            try:
                if full.is_symlink():
                    found.entries[rel] = self._link_entry(full)
                elif name in self._dependency_dirs or self._conda_directory(full, found, rel):
                    found.dependency_dirs.append(rel)
                elif rel in ignored or rel in self._kept_dirs:
                    continue
                else:
                    found.entries[rel] = Entry(EntryKind.DIR, mode=full.lstat().st_mode)
                    descend.append(name)
            except FileNotFoundError:
                continue  # Removed during the scan.
        for name in filenames:
            full = base / name
            rel = full.relative_to(self.root).as_posix()
            entry = self._file_entry(full, rel, cache)
            if entry is not None:
                found.entries[rel] = entry
        return descend

    @staticmethod
    def _conda_directory(full: Path, manifest: Manifest, rel: str) -> bool:
        try:
            return is_conda_env(full)
        except PermissionError:
            manifest.unreadable_dirs.add(rel)
            return False

    @staticmethod
    def _link_entry(full: Path) -> Entry:
        st = full.lstat()
        return Entry(EntryKind.LINK, size=st.st_size, mtime_ns=st.st_mtime_ns, ino=st.st_ino,
                     mode=st.st_mode, link=os.readlink(full))

    def _file_entry(self, full: Path, rel: str, cache: Manifest | None) -> Entry | None:
        try:
            st = full.lstat()
            if stat.S_ISLNK(st.st_mode):
                return self._link_entry(full)
        except FileNotFoundError:
            return None  # Removed during the scan.
        if not stat.S_ISREG(st.st_mode):
            return None  # Devices, pipes and sockets are not recorded.
        if cache is not None:
            trusted = cache.trusted(rel, st.st_size, st.st_mtime_ns, st.st_ino, st.st_mode, st.st_ctime_ns)
            if trusted is not None and (trusted.digest is None or self.objects.has(trusted.digest)):
                return trusted
        capped = not (rel == ".git" or rel.startswith(".git/"))
        try:
            digest = self.objects.put(full, st.st_size, capped=capped)
        except FileNotFoundError:
            return None
        except OSError:
            logger.warning("revert: cannot read %s; its content is not stored", rel)
            digest = None
        kind = EntryKind.FILE if digest is not None else EntryKind.SKIPPED
        return Entry(kind, digest, st.st_size, st.st_mtime_ns, st.st_ino, st.st_mode, ctime_ns=st.st_ctime_ns)

    def _git_ignored(self, paths: list[str]) -> set[str]:
        """The ``paths`` git ignores; none when this is not a git work tree."""
        completed = _git(self.root, "check-ignore", "--stdin", stdin="\n".join(p + "/" for p in paths))
        if completed is None or completed.returncode not in (0, 1):
            return set()
        return {line.rstrip("/") for line in completed.stdout.splitlines() if line}

    # -------------------------------------------------------------------- apply

    @contextmanager
    def _target(self, path: str, *, create_parent: bool = False):
        relative = Path(path)
        if not relative.parts or relative.anchor or ".." in relative.parts:
            raise PermissionError(f"invalid relative restore path: {path}")
        full = self.root / relative
        with anchored_directory(full.parent, create=create_parent) as fd:
            yield full, full.name if fd is not None else full, fd

    def apply(self, wanted: dict[str, Entry | None], *, modes: dict[str, int] | None = None) -> ApplyReport:
        """Remove descendants first, rebuild parents, restore contents, then finalize directory modes."""
        report = ApplyReport()
        final_modes = dict(modes or {})
        # Open access only on directories this plan owns, and only for descendant work.
        parents = {p.as_posix() for child in wanted.keys() | final_modes.keys() for p in Path(child).parents}
        directories = {path: stat.S_IMODE(e.mode) for path, e in wanted.items() if e and e.kind == EntryKind.DIR}
        try:
            for path in sorted(parents & (directories.keys() | final_modes.keys()), key=_depth):
                try:
                    with self._target(path) as (_, name, fd):
                        current = os.stat(name, dir_fd=fd, follow_symlinks=False)
                    if stat.S_ISDIR(current.st_mode) and current.st_mode & 0o700 != 0o700:
                        final_modes.setdefault(path, directories.get(path, stat.S_IMODE(current.st_mode)))
                        error = self.set_mode(path, stat.S_IMODE(current.st_mode) | 0o700)
                        if error:
                            report.errors[path] = error
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    report.errors[path] = str(exc)
            for path in sorted(wanted, key=_depth, reverse=True):
                if wanted[path] is None:
                    try:
                        self._remove(path)
                        report.deleted.append(path)
                    except OSError as exc:
                        report.errors[path] = str(exc)
            for path in sorted(wanted, key=_depth):
                entry = wanted[path]
                if entry is None:
                    continue
                missing_file = entry.kind == EntryKind.FILE and not self.objects.has(entry.digest)
                if entry.kind == EntryKind.SKIPPED or missing_file:
                    report.unrecoverable.append(path)
                    continue
                try:
                    with self._target(path, create_parent=True) as (full, name, fd):
                        current = self._type(name, fd)
                        if entry.kind == EntryKind.DIR:
                            if current != EntryKind.DIR:
                                if current is not None:
                                    os.unlink(name, dir_fd=fd)
                                os.mkdir(name, 0o700, dir_fd=fd)
                            final_modes[path] = stat.S_IMODE(entry.mode)
                        else:
                            if current == EntryKind.DIR:
                                self._remove(path)
                            if entry.kind == EntryKind.LINK:
                                if current not in (None, EntryKind.DIR):
                                    os.unlink(name, dir_fd=fd)
                                os.symlink(entry.link, name, dir_fd=fd)
                            else:
                                self.objects.materialize(entry.digest, full, entry.mode, parent_fd=fd)
                            report.written.append(path)
                except OSError as exc:
                    report.errors[path] = str(exc)
        finally:
            for path in sorted(final_modes, key=_depth, reverse=True):
                error = self.set_mode(path, final_modes[path])
                if error:
                    report.errors[path] = error
        report.failed.extend(report.errors)
        return report

    @staticmethod
    def _type(name, fd: int | None) -> EntryKind | None:
        try:
            entry = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            return None
        return _kind(entry)

    def set_mode(self, path: str, mode: int) -> str | None:
        """Change and verify the same directory without following a substituted link."""
        try:
            with self._target(path) as (full, name, parent_fd):
                return self.set_directory_mode_at(full, name, parent_fd, mode)
        except OSError as exc:
            return f"chmod failed: {exc.strerror or exc}"

    @staticmethod
    def set_directory_mode_at(full: Path, name: str | Path, parent_fd: int | None, mode: int) -> str | None:
        """Set the mode of a real directory beneath the caller's anchored parent."""
        try:
            original = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            if _kind(original) != EntryKind.DIR:
                return "it is no longer a directory"
            if parent_fd is None:
                with anchored_directory(full):
                    os.chmod(full, mode)
                    st = full.lstat()
            else:
                # O_PATH on Linux pins even a mode-0000 directory; Darwin supports
                # descriptor-relative, no-follow chmod without opening it for reading.
                if hasattr(os, "O_PATH"):
                    fd = os.open(name, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
                    try:
                        os.chmod(f"/proc/self/fd/{fd}", mode)
                        st = os.fstat(fd)
                    finally:
                        os.close(fd)
                else:
                    os.chmod(name, mode, dir_fd=parent_fd, follow_symlinks=False)
                    st = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        except OSError as exc:
            return f"chmod failed: {exc.strerror or exc}"
        if not os.path.samestat(original, st):
            return "the directory was replaced during chmod"
        now = stat.S_IMODE(st.st_mode)
        if now != mode:
            return f"its permissions read {now:04o} after chmod, not {mode:04o}"
        return None

    def _remove(self, path: str) -> None:
        if path in self._kept_dirs:
            return
        try:
            with self._target(path) as (full, name, parent_fd):
                current = self._type(name, parent_fd)
                if current is None:
                    return
                if current != EntryKind.DIR:
                    os.unlink(name, dir_fd=parent_fd)
                    return
                preserves_children = any(kept.startswith(path + "/") for kept in self._kept_dirs)
                if parent_fd is not None and shutil.rmtree.avoids_symlink_attacks and not preserves_children:
                    shutil.rmtree(name, dir_fd=parent_fd)
                    return
                with anchored_directory(full) as fd:
                    for child in os.listdir(fd if fd is not None else full):
                        self._remove(f"{path}/{child}")
                if not preserves_children:
                    os.rmdir(name, dir_fd=parent_fd)
        except FileNotFoundError:
            pass

    def remove_environment(self, path: str) -> str | None:
        """Remove the environment entry and verify that even a dangling link is gone."""
        try:
            self._remove(path)
            with self._target(path) as (_, name, fd):
                if self._type(name, fd) is not None:
                    return f"the environment still exists: {path}"
        except FileNotFoundError:
            pass
        except OSError as exc:
            return str(exc)
        return None
