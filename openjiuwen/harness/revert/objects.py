# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Content-addressed file store for workspace snapshots.

Each stored file is named by the sha256 of its content, so identical content is
stored once. On file systems that support clones (APFS, btrfs, XFS) a file is
cloned: both copies share blocks until one changes. Elsewhere it is copied, and
files over the size cap are not stored. Stored files are readable by their owner
only, in directories only the owner can enter: they may be copies of secrets.
Everything here is synchronous; callers run it in a worker thread.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import errno
import hashlib
import os
import shutil
import stat
import sys
import uuid
from pathlib import Path
from typing import BinaryIO

_CHUNK = 1 << 20
_FICLONE = 0x40049409  # Linux ioctl: reflink the whole file.

_NO_CLONES = frozenset({errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS, errno.ENOTTY})
"""Errors that say the file system cannot clone at all, unlike one file on another volume (``EXDEV``)."""

_libc = None
if sys.platform == "darwin":
    _libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)


def make_private_dir(path: Path) -> None:
    """Create ``path`` and its missing parents for this user only; an existing directory keeps its mode."""
    if path.is_dir():
        return
    if path.parent != path:
        make_private_dir(path.parent)
    try:
        path.mkdir(mode=0o700)
    except FileExistsError:
        if not path.is_dir():
            raise


def _writable_again(function, name, _error) -> None:
    """Clear the read-only flag that keeps Windows from deleting a stored file, and try again."""
    os.chmod(name, stat.S_IWRITE)
    function(name)


def remove_tree(path: Path) -> None:
    """Delete a directory of stored files, which are read-only."""
    if os.name != "nt":
        shutil.rmtree(path)
    elif sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_writable_again)
    else:
        shutil.rmtree(path, onerror=_writable_again)


def clone_file(source: BinaryIO, dst: Path) -> int:
    """Clone the open source without resolving its pathname again; ``0``, or the error number of the failure."""
    try:
        if _libc is not None:
            parent = os.open(dst.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                if _libc.fclonefileat(source.fileno(), parent, os.fsencode(dst.name), 0) == 0:
                    return 0
                return ctypes.get_errno() or errno.EIO
            finally:
                os.close(parent)
        if sys.platform.startswith("linux"):
            import fcntl

            with dst.open("xb") as target:
                fcntl.ioctl(target.fileno(), _FICLONE, source.fileno())
            return 0
    except OSError as exc:
        dst.unlink(missing_ok=True)
        return exc.errno or errno.EIO
    return errno.ENOTSUP


def hash_stream(source: BinaryIO, target: BinaryIO | None = None) -> str:
    digest = hashlib.sha256()
    while chunk := source.read(_CHUNK):
        digest.update(chunk)
        if target is not None:
            target.write(chunk)
    return digest.hexdigest()


class ObjectStore:
    """Stores and materializes file content under ``root``.

    Args:
        root: Directory of this workspace's objects. Must be on the workspace's
            volume for clones to work; otherwise files are copied.
        size_cap: Largest file stored when cloning is unavailable; ``None`` for no cap.
        use_clones: Try file clones before copying.
    """

    def __init__(self, root: Path, *, size_cap: int | None, use_clones: bool = True):
        self._root = root
        self._tmp = root / "tmp"
        self._size_cap = size_cap
        self._clones = use_clones
        self.added_bytes = 0
        """Size of the objects this instance stored, so the total can be kept without walking the store."""

    @property
    def root(self) -> Path:
        return self._root

    def _objects(self):
        """Every stored object as ``(digest, path, size)``."""
        if not self._root.is_dir():
            return
        for prefix in os.scandir(self._root):
            if prefix.name == self._tmp.name or not prefix.is_dir(follow_symlinks=False):
                continue
            for item in os.scandir(prefix.path):
                if item.is_file(follow_symlinks=False):
                    yield prefix.name + item.name, Path(item.path), item.stat(follow_symlinks=False).st_size

    def usage(self) -> int:
        """Total size of the stored objects. Clones may share blocks, so the disk may hold less."""
        return sum(size for _, _, size in self._objects())

    def unused_bytes(self, live: set[str]) -> int:
        """Size of the objects not in ``live``: what :meth:`sweep` would free."""
        return sum(size for digest, _, size in self._objects() if digest not in live)

    def sweep(self, live: set[str]) -> int:
        """Delete the objects not in ``live``; return the bytes freed.

        Only call it while nothing is being stored: an object stored but not yet
        referenced by a record would look unused.
        """
        freed = 0
        for digest, path, size in list(self._objects()):
            if digest not in live:
                path.unlink(missing_ok=True)
                freed += size
        return freed

    def path(self, digest: str) -> Path:
        return self._root / digest[:2] / digest[2:]

    def has(self, digest: str) -> bool:
        return self.path(digest).is_file()

    def put(self, src: Path, size: int, *, capped: bool = True) -> str | None:
        """Store ``src``; return its digest, or ``None`` when it is over the cap."""
        with src.open("rb") as source:
            return self.put_stream(source, size, capped=capped)

    def put_stream(self, source: BinaryIO, size: int, *, capped: bool) -> str | None:
        """Store bytes from the caller's already opened regular file."""
        make_private_dir(self._tmp)
        tmp = self._tmp / uuid.uuid4().hex
        try:
            error = clone_file(source, tmp) if self._clones else errno.ENOTSUP
            if not error:
                with tmp.open("rb") as cloned:
                    digest = hash_stream(cloned)
            else:
                if error in _NO_CLONES:
                    self._clones = False  # Another file on another volume may still clone.
                if capped and self._size_cap is not None and size > self._size_cap:
                    return None
                with tmp.open("wb") as target:
                    digest = hash_stream(source, target)
            final = self.path(digest)
            if final.exists():
                tmp.unlink()
            else:
                final.parent.mkdir(exist_ok=True)
                os.chmod(tmp, 0o400)
                os.replace(tmp, final)
                self.added_bytes += size
            return digest
        finally:
            tmp.unlink(missing_ok=True)

    def materialize(self, digest: str, dst: Path, mode: int, *, parent_fd: int | None = None) -> None:
        """Publish the stored bytes atomically within the caller's guarded directory."""
        from openjiuwen.core.sys_operation.anchored_directory import replace_windows_file

        tmp = dst.with_name(f".revert-{uuid.uuid4().hex}")
        name = tmp.name if parent_fd is not None else tmp
        flags = os.O_EXCL | os.O_CREAT | os.O_WRONLY | getattr(os, "O_BINARY", 0)
        with self.path(digest).open("rb") as source:
            cloned = bool(self._clones and _libc is not None and parent_fd is not None
                          and _libc.fclonefileat(source.fileno(), parent_fd, os.fsencode(name), 0) == 0)
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW if cloned else flags, 0o600, dir_fd=parent_fd)
            try:
                with os.fdopen(fd, "rb" if cloned else "wb") as target:
                    if self._clones and sys.platform.startswith("linux"):
                        import fcntl
                        try:
                            fcntl.ioctl(fd, _FICLONE, source.fileno())
                            cloned = True
                        except OSError:
                            pass
                    if not cloned:
                        shutil.copyfileobj(source, target, _CHUNK)
                    if os.name != "nt":
                        os.fchmod(fd, mode & 0o7777)
                if os.name == "nt":
                    os.chmod(tmp, mode & 0o7777)
                    replace_windows_file(tmp, dst)
                else:
                    os.replace(name, dst.name if parent_fd is not None else dst,
                               src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
            finally:
                try:
                    os.unlink(name, dir_fd=parent_fd)
                except FileNotFoundError:
                    pass
