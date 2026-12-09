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
def _open_windows_file(path: Path, *, access: int, sharing: int, flags: int) -> Iterator[int]:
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
    with _open_windows_file(path, access=list_directory, sharing=share_read, flags=directory_flags):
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


def replace_windows_file(source: Path, destination: Path) -> None:
    """Rename within the guarded parent without opening another directory writer."""
    import ctypes
    from ctypes import wintypes

    ntdll = ctypes.WinDLL("ntdll")
    set_information = ntdll.NtSetInformationFile
    set_information.argtypes = [
        wintypes.HANDLE, wintypes.LPVOID, wintypes.LPVOID, wintypes.ULONG, wintypes.ULONG,
    ]
    set_information.restype = wintypes.LONG
    error_code = ntdll.RtlNtStatusToDosError
    error_code.argtypes = [wintypes.LONG]
    error_code.restype = wintypes.ULONG

    class IOStatus(ctypes.Structure):
        _fields_ = [("status", ctypes.c_void_p), ("information", ctypes.c_size_t)]

    name = destination.name

    class RenameInformation(ctypes.Structure):
        _fields_ = [
            ("replace", ctypes.c_ubyte), ("root", wintypes.HANDLE),
            ("length", wintypes.ULONG), ("name", wintypes.WCHAR * (len(name) + 1)),
        ]

    # DELETE access permits rename. OPEN_REPARSE_POINT keeps the source entry itself.
    with _open_windows_file(source, access=0x00010000, sharing=7, flags=0x00200000) as handle:
        information = RenameInformation(True, None, len(name.encode("utf-16-le")), name)
        io_status = IOStatus()
        # FileRenameInformation (10), with a simple name and NULL root, stays in the same parent.
        status = set_information(handle, ctypes.byref(io_status), ctypes.byref(information),
                                 ctypes.sizeof(information), 10)
        if status < 0:
            raise ctypes.WinError(error_code(status))
