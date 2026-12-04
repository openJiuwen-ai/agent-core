# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
import os
import platform
import re
import threading
from pathlib import Path
from typing import Optional, Set, Union

_WIN32_EXTENDED_PREFIX = "\\\\?\\"
_WIN32_EXTENDED_UNC_PREFIX = "\\\\?\\UNC\\"
_WIN32_DEVICE_PREFIX = "\\\\.\\"
_WIN32_UNC_TAG = "unc\\"
# Matches the ``UNC\`` tag at the start of the payload that follows the
# ``\\?\`` extended prefix; used to rewrite it back to a plain UNC root.
_WIN32_UNC_TAG_RE = re.compile(r"^unc\\", re.IGNORECASE)
# The plain UNC root a rewritten path must start with (``\\server\share``).
_WIN32_UNC_ROOT = "\\\\"

_LOCAL_HOST_NAMES: Optional[frozenset] = None


def _local_host_names() -> frozenset:
    """Names that identify this machine in UNC paths (cached)."""
    global _LOCAL_HOST_NAMES
    if _LOCAL_HOST_NAMES is None:
        # platform.node() returns "" when the hostname is unavailable,
        # which the falsy check below already covers; it does not raise.
        node = platform.node()
        names = {"localhost", "127.0.0.1", "::1"}
        if node:
            names.add(node.lower())
        _LOCAL_HOST_NAMES = frozenset(names)
    return _LOCAL_HOST_NAMES


def _is_drive_spec(text: str) -> bool:
    """Check whether ``text`` starts with a drive spec like ``C:``."""
    return len(text) >= 2 and text[0].isascii() and text[0].isalpha() and text[1] == ":"


def _is_admin_share_name(share: str) -> bool:
    """Check whether ``share`` is a drive-letter admin share like ``C$``."""
    return len(share) == 2 and share[0].isascii() and share[0].isalpha() and share[1] == "$"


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
    extended_len = len(_WIN32_EXTENDED_PREFIX)
    device_len = len(_WIN32_DEVICE_PREFIX)
    if lowered.startswith(_WIN32_EXTENDED_PREFIX):
        rest = path[extended_len:]
        if _WIN32_UNC_TAG_RE.match(rest):
            # \\?\UNC\server\share -> \\server\share: rewrite the UNC tag
            # back to the two leading separators the prefix consumed
            return _WIN32_UNC_ROOT + _WIN32_UNC_TAG_RE.sub("", rest, count=1)
        return rest
    if lowered.startswith(_WIN32_DEVICE_PREFIX):
        rest = path[device_len:]
        if _is_drive_spec(rest):
            return rest
    return path


def _fold_local_admin_share(path: str) -> str:
    """Collapse ``\\\\<local-host>\\<drive>$\\...`` admin-share paths to drive form.

    ``\\\\localhost\\C$\\Windows\\...`` opens the same files as
    ``C:\\Windows\\...``; ``ntpath.realpath`` keeps the UNC spelling, so
    without this fold the admin-share form never prefix-matches a drive
    root. The ``admin`` share (``\\\\localhost\\admin\\...``) is likewise
    folded to ``%SystemRoot%``. Remote hosts are intentionally left
    untouched: their shares are *their* drives, not this machine's.
    """
    if not path.startswith("\\\\"):
        return path
    parts = path.split("\\")
    if len(parts) < 4 or parts[0] or parts[1]:
        return path
    if parts[2].lower() not in _local_host_names():
        return path
    share = parts[3]
    if share.lower() == "admin":
        # \\<host>\admin\... is fixed-mapped to %SystemRoot% on this machine
        return os.path.join(os.environ.get("SystemRoot", "C:\\Windows"), *parts[4:])
    if _is_admin_share_name(share):
        # drive letter must carry a separator, or os.path.join yields a
        # drive-relative path ("C:Windows") instead of an absolute one
        return os.path.join(share[0].upper() + ":" + os.sep, *parts[4:])
    return path


def _normalize_path(path: str) -> str:
    """Canonicalize a path for sensitive-path comparison.

    Strips Win32 extended/device prefixes first (realpath would otherwise
    keep them verbatim), folds local admin-share UNC forms, resolves
    symlinks/junctions/``..`` via realpath, then strips/folds again for
    spellings that survive the first pass, and finally applies
    ``normcase`` so the comparison is case-insensitive on Windows.
    """
    normalized = os.path.expanduser(path)
    normalized = _strip_win32_path_prefix(normalized)
    normalized = _fold_local_admin_share(normalized)
    normalized = os.path.realpath(normalized)
    normalized = _strip_win32_path_prefix(normalized)
    normalized = _fold_local_admin_share(normalized)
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
                    cls._instance._sensitive_paths: Set[str] = set()
        return cls._instance

    def __init__(self):
        if self._initialized:
            return
        with PathChecker._lock:
            if self._initialized:
                return
            # Build the full set locally and assign once, so concurrent
            # readers never observe a partially filled collection.
            self._sensitive_paths = self._load_config()
            self._initialized = True

    @staticmethod
    def _load_config() -> Set[str]:
        sensitive_paths_set: Set[str] = set()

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
                sensitive_paths_set.add(_normalize_path(path.strip()))
            except Exception:
                # Keep the configured value on any normalization failure so
                # the root stays in the set (fail-closed, never dropped).
                sensitive_paths_set.add(os.path.normcase(path.strip()))

        return sensitive_paths_set

    def is_sensitive_path(self, path: Union[str, Path, None]) -> bool:
        if not path or not isinstance(path, (str, Path)):
            return False

        if not self._initialized:
            # Another thread is still loading the config; fail closed
            # instead of matching against an empty set.
            return True

        try:
            normalized_path = _normalize_path(str(path))
        except Exception:
            # A path that cannot be canonicalized must not slip through.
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
        ``_normalize_path``. Backslashes are unified to ``os.sep`` on both
        sides first: on POSIX a configured ``C:\\Windows\\...`` root keeps
        its backslashes after realpath, which would otherwise never match
        the input it used to match.
        """
        target = target_path.replace("\\", os.sep).replace("/", os.sep)
        root = root_path.replace("\\", os.sep).replace("/", os.sep)
        if root == os.sep:
            return target.startswith(os.sep)
        root = root.rstrip(os.sep)
        if not root:
            return False
        return target == root or target.startswith(root + os.sep)


def is_sensitive_path(path):
    """check path if sensitive"""
    return PathChecker().is_sensitive_path(path)
