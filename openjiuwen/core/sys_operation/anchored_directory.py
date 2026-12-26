# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Anchor filesystem operations to real directories on POSIX and Windows."""

from __future__ import annotations

import errno
import os
import stat
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Iterator


@contextmanager
def open_windows_file(path: Path, *, access: int, sharing: int, flags: int) -> Iterator[int]:
    """Open an existing Windows entry and release its handle on every exit path."""
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_file = ctypes.WINFUNCTYPE(
        wintypes.HANDLE, wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
        wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
        use_last_error=True,
    )(("CreateFileW", kernel32))
    close_handle = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HANDLE)(("CloseHandle", kernel32))

    handle = create_file(str(path), access, sharing, None, 3, flags, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield handle
    finally:
        close_handle(handle)


@contextmanager
def _hold_windows_directory(path: Path) -> Iterator[None]:
    """Reject reparse points and block directory mutation until the handle closes."""

    # FILE_SHARE_READ denies write handles used to set reparse points and delete/rename access.
    share_read = 0x00000001
    # FILE_LIST_DIRECTORY makes the handle participate in sharing checks.
    list_directory = 0x00000001
    # FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT opens the directory itself.
    directory_flags = 0x02000000 | 0x00200000
    with open_windows_file(path, access=list_directory, sharing=share_read, flags=directory_flags):
        entry = path.lstat()
        if not stat.S_ISDIR(entry.st_mode) or entry.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise PermissionError(f"Output directory {path} must be a real directory, not a symlink or junction")
        yield


@contextmanager
def _open_posix_directory(path: Path | str, flags: int, *, dir_fd: int | None = None) -> Iterator[int]:
    """Keep directory acquisition and release paired across every exit path."""
    descriptor = os.open(path, flags, 0o700, dir_fd=dir_fd)
    try:
        yield descriptor
    finally:
        os.close(descriptor)


@contextmanager
def anchored_child_directory(path: Path, parent_fd: int | None) -> Iterator[int | None]:
    """Open a child of an already anchored parent, without following directory links."""
    if os.name == "nt":
        with _hold_windows_directory(path):
            yield None
    else:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        with _open_posix_directory(path.name, flags, dir_fd=parent_fd) as fd:
            yield fd


@contextmanager
def anchored_directory(directory: Path, *, create: bool = False) -> Iterator[int | None]:
    """Create and anchor each directory component without following links."""
    directory = Path(os.path.abspath(directory))
    with ExitStack() as stack:
        current = Path(directory.anchor)
        directory_fd = None
        if os.name == "nt":
            stack.enter_context(_hold_windows_directory(current))
        else:
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            directory_fd = stack.enter_context(_open_posix_directory(current, flags))

        for component in directory.parts[1:]:
            current = current / component
            if create:
                try:
                    os.mkdir(current if directory_fd is None else component, 0o700, dir_fd=directory_fd)
                except FileExistsError:
                    pass
            if os.name == "nt":
                stack.enter_context(_hold_windows_directory(current))
            else:
                try:
                    directory_fd = stack.enter_context(_open_posix_directory(component, flags, dir_fd=directory_fd))
                except OSError as error:
                    if error.errno in (errno.ELOOP, errno.ENOTDIR):
                        raise PermissionError(
                            f"Output directory {current} must be a real directory, not a symlink"
                        ) from error
                    raise
        yield directory_fd
