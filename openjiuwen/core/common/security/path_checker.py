# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
import os
import threading
from pathlib import Path
from typing import Optional, Set, Union

_WIN32_EXTENDED_PREFIX = "\\\\?\\"
_WIN32_EXTENDED_UNC_PREFIX = "\\\\?\\UNC\\"
_WIN32_DEVICE_PREFIX = "\\\\.\\"
_WIN32_UNC_TAG = "unc\\"


def _strip_win32_path_prefix(path: str) -> str:
    """Strip Win32 extended-length / device prefixes from a path string.

    ``ntpath.realpath`` does not canonicalize paths that carry the
    ``\\\\?\\`` extended-length prefix, so sensitive-path comparisons must
    operate on the plain Win32 path:

    - ``\\\\?\\UNC\\server\\share`` -> ``\\\\server\\share``
    - ``\\\\?\\C:\\dir`` -> ``C:\\dir``

    The ``\\\\.\\`` device prefix is stripped only when it is followed by a
    drive specification (``\\\\.\\C:\\dir``); device objects such as
    ``\\\\.\\PhysicalDrive0`` are not file-system paths and must stay intact.
    The prefix comparison is case-insensitive: the Win32 APIs accept any
    casing of the prefix.
    """
    lowered = path.lower()
    if lowered.startswith(_WIN32_EXTENDED_PREFIX):
        rest = path[len(_WIN32_EXTENDED_PREFIX) :]
        if rest[:4].lower() == _WIN32_UNC_TAG:
            return "\\\\" + rest[4:]
        return rest
    if lowered.startswith(_WIN32_DEVICE_PREFIX):
        rest = path[len(_WIN32_DEVICE_PREFIX) :]
        if len(rest) >= 2 and rest[0].isascii() and rest[0].isalpha() and rest[1] == ":":
            return rest
    return path


def _normalize_path(path: str) -> str:
    """Canonicalize a path for sensitive-path comparison.

    Strips Win32 extended/device prefixes first (realpath would otherwise
    keep them verbatim), resolves symlinks/junctions/``..`` via realpath,
    strips again for ``//?/``-style spellings that survive the first pass,
    and finally applies ``normcase`` so the comparison is
    case-insensitive on Windows.
    """
    normalized = os.path.expanduser(path)
    normalized = _strip_win32_path_prefix(normalized)
    normalized = os.path.realpath(normalized)
    normalized = _strip_win32_path_prefix(normalized)
    return os.path.normcase(normalized)


class PathChecker:
    _instance: Optional["PathChecker"] = None
    _lock = threading.Lock()
    _initialized = False

    def __new__(cls):
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = super().__new__(cls)
        return cls._instance

    def __init__(self):
        if self._initialized:
            return

        self._sensitive_paths: Set[str] = set()
        self._load_config()
        self._initialized = True

    def _load_config(self) -> None:
        self._sensitive_paths.clear()

        try:
            from openjiuwen.core.common.security.user_config import UserConfig

            sensitive_paths = UserConfig.get_sensitive_paths()
        except Exception:
            sensitive_paths = [
                "/etc/passwd",
                "/etc/shadow",
                "/etc/hosts",
                "/etc/hostname",
                "/etc/ssh/",
                "/proc/",
                "/sys/",
                "/dev/",
                "C:\\Windows\\System32\\",
                "C:\\Windows\\SysWOW64\\",
                "C:\\Windows\\System\\",
            ]

        for path in sensitive_paths:
            if not path or not isinstance(path, str):
                continue

            try:
                self._sensitive_paths.add(_normalize_path(path.strip()))
            except (OSError, ValueError):
                self._sensitive_paths.add(os.path.normcase(path.strip()))

    def is_sensitive_path(self, path: Union[str, Path, None]) -> bool:
        if not path or not isinstance(path, (str, Path)):
            return False

        try:
            normalized_path = _normalize_path(str(path))
        except (OSError, ValueError):
            return True

        for sensitive_path in self._sensitive_paths:
            if self._is_same_or_child_path(normalized_path, sensitive_path):
                return True
        return False

    @staticmethod
    def _is_same_or_child_path(target_path: str, root_path: str) -> bool:
        """Prefix match that requires a path-separator boundary.

        A bare ``startswith`` would let ``C:\\foo\\bar2`` match the root
        ``C:\\foo\\bar``; both sides are already normcase'd by
        ``_normalize_path``.
        """
        if root_path == os.sep:
            return target_path.startswith(os.sep)
        root = root_path.rstrip(os.sep)
        return target_path == root or target_path.startswith(root + os.sep)


def is_sensitive_path(path):
    """check path if sensitive"""
    return PathChecker().is_sensitive_path(path)
