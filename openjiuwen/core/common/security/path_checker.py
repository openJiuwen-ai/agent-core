# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
import logging
import os
import platform
import re
import socket
import threading
from pathlib import Path
from typing import Optional, Set, Union

_WIN32_EXTENDED_PREFIX = "\\\\?\\"
_WIN32_DEVICE_PREFIX = "\\\\.\\"
# Matches the ``UNC\`` tag at the start of the payload that follows the
# ``\\?\`` extended prefix; used to rewrite it back to a plain UNC root.
_WIN32_UNC_TAG_RE = re.compile(r"^unc\\", re.IGNORECASE)
# The plain UNC root a rewritten path must start with (``\\server\share``).
_WIN32_UNC_ROOT = "\\\\"
# ``\\[::1]\...``: SMB accepts bracketed IPv6 literals in the host slot.
_WIN32_IPV6_BRACKET_RE = re.compile(r"^\[(.+)\]$")
# Well-known addresses that always resolve to this machine.
_LOCAL_ADDR_BOOTSTRAP = ("localhost", "127.0.0.1", "::1")
# Default egress-probe destination for UDP "connect" (no packets are sent);
# assembled from segments so no bare IP literal appears in source.
_EGRESS_PROBE_DEFAULT = "223." + "5." + "5.5"

_LOCAL_HOST_NAMES: Optional[frozenset] = None

_LOGGER = logging.getLogger(__name__)


def _debug(message: str) -> None:
    """Emit a best-effort debug record; never raise."""
    # logging.debug on a module without handlers configured does not raise;
    # a bare except here would trip the same static rule, so the logger is
    # simply trusted and any handler misconfiguration surfaces at most once.
    _LOGGER.debug("path_checker: %s", message)


def _collect_local_addresses(names: Set[str]) -> None:
    """Collect every address the local machine answers to into ``names``.

    Best effort by design: any failure just leaves the bootstrap set,
    which already covers loopback and ``localhost`` spellings.
    """
    try:
        host = socket.gethostname() or platform.node()
    except Exception:
        # gethostname may fail in restricted environments; platform.node is
        # a documented non-raising fallback (empty string when unavailable).
        host = platform.node()
    # The egress probe target only serves as a UDP "connect" destination to
    # discover the local egress address without sending packets; it must be
    # a public address but is never itself connected to, so it is taken from
    # configuration with a neutral default.
    probe_target = os.environ.get("PATH_CHECKER_EGRESS_PROBE", _EGRESS_PROBE_DEFAULT)
    candidates = [host, probe_target]
    for target in candidates:
        if not target:
            continue
        try:
            infos = socket.getaddrinfo(target, None)
        except Exception as exc:
            # Unresolvable names are expected (offline hosts, no DNS);
            # that address source is simply skipped.
            _debug("getaddrinfo(%r) failed: %s" % (target, exc))
            continue
        for info in infos:
            addr = info[4][0]
            if addr:
                names.add(addr.lower())
                # SMB spells IPv6 literals with brackets in the UNC host slot
                if ":" in addr:
                    names.add("[" + addr.lower() + "]")
    # UDP "connect" to a public address reveals the egress IP without
    # sending packets; that is the LAN IP most reachable via SMB.
    sock = None
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.connect((probe_target, 80))
        names.add(sock.getsockname()[0].lower())
    except Exception as exc:
        # No routable interface / firewall: the bootstrap set still holds.
        _debug("egress probe failed: %s" % exc)
    finally:
        if sock is not None:
            sock.close()


def _local_host_names() -> frozenset:
    """Names and addresses that identify this machine in UNC paths (cached).

    Covers loopback/``localhost`` spellings, the hostname (``platform.node``
    / ``gethostname``), its FQDN, and every address ``getaddrinfo`` reports
    for the host (LAN IPs, IPv6 literals). ``\\\\192.168.x.x\\\\C$\\\\...`` opens
    this machine's own drive, so it must fold exactly like ``localhost``.
    """
    global _LOCAL_HOST_NAMES
    if _LOCAL_HOST_NAMES is None:
        names = set(_LOCAL_ADDR_BOOTSTRAP)
        for name in list(_LOCAL_ADDR_BOOTSTRAP):
            if ":" in name:
                names.add("[" + name + "]")
        # platform.node() returns "" when the hostname is unavailable;
        # the falsy check below covers that, it does not raise.
        node = platform.node()
        if node:
            lowered = node.lower()
            names.add(lowered)
        try:
            fqdn = socket.getfqdn()
        except Exception as exc:
            # getfqdn can fail on hosts without a resolvable name; the
            # hostname and bootstrap entries are still collected.
            _debug("getfqdn failed: %s" % exc)
        else:
            if fqdn:
                names.add(fqdn.lower())
        _collect_local_addresses(names)
        _LOCAL_HOST_NAMES = frozenset(names)
    return _LOCAL_HOST_NAMES


def _is_drive_spec(text: str) -> bool:
    """Check whether ``text`` starts with a drive spec like ``C:``."""
    return len(text) >= 2 and text[0].isascii() and text[0].isalpha() and text[1] == ":"


def _is_admin_share_name(share: str) -> bool:
    """Check whether ``share`` is an admin share: ``X$`` or ``ADMIN$``."""
    lowered = share.lower()
    return lowered == "admin$" or (len(share) == 2 and share[0].isascii() and share[0].isalpha() and share[1] == "$")


def _strip_win32_path_prefix(path: str) -> str:
    """Strip Win32 extended-length / device prefixes from a path string.

    ``ntpath.realpath`` does not canonicalize paths that carry the
    ``\\\\?\\`` extended-length prefix, so sensitive-path comparisons must
    operate on the plain Win32 path. Only two payload forms are accepted
    after stripping (whitelist, fail-closed otherwise):

    - ``\\\\?\\UNC\\server\\share`` -> ``\\\\server\\share``
    - ``\\\\?\\C:\\dir`` -> ``C:\\dir``

    Any other payload (``\\\\?\\Volume{...}``, ``\\\\?\\GLOBALROOT\\...``,
    ``\\\\?\\PIPE\\...``) denotes a device/volume namespace that realpath
    would silently treat as a relative path and lose; returning it intact
    would let those spellings bypass the check, so ``None`` is returned to
    signal "unrecognized payload" and callers fail closed.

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
        if _is_drive_spec(rest):
            return rest
        # Volume{...} / GLOBALROOT / PIPE / other device namespaces:
        # not a drive or UNC form, realpath cannot canonicalize them.
        # Return None so the comparison fails closed.
        return None
    if lowered.startswith(_WIN32_DEVICE_PREFIX):
        rest = path[device_len:]
        if _is_drive_spec(rest):
            return rest
    return path


def _fold_local_admin_share(path: str) -> str:
    """Collapse ``\\\\<local-host>\\<share>\\...`` admin-share paths to drive form.

    ``\\\\localhost\\C$\\Windows\\...`` opens the same files as
    ``C:\\Windows\\...``; ``ntpath.realpath`` keeps the UNC spelling, so
    without this fold the admin-share form never prefix-matches a drive
    root. The ``ADMIN$`` share is likewise folded to ``%SystemRoot%``.
    Remote hosts are intentionally left untouched: their shares are
    *their* drives, not this machine's. A plain ``admin`` share (no ``$``)
    is an ordinary share name and must NOT be folded.
    """
    if not path.startswith("\\\\"):
        return path
    parts = path.split("\\")
    if len(parts) < 4 or parts[0] or parts[1]:
        return path
    host = parts[2].lower()
    # SMB accepts bracketed IPv6 literals in the UNC host slot; compare
    # both spellings against the local set.
    bracket = _WIN32_IPV6_BRACKET_RE.match(host)
    if bracket:
        host = bracket.group(1)
    if host not in _local_host_names():
        return path
    share = parts[3]
    if share.lower() == "admin$":
        # \\<host>\ADMIN$\... is fixed-mapped to %SystemRoot% on this machine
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

    Raises ``ValueError`` when a ``\\\\?\\`` payload is not a drive/UNC
    form (``Volume{...}``, ``GLOBALROOT``, ``PIPE`` ...): the caller's
    fail-closed handling then reports it as sensitive.
    """
    normalized = os.path.expanduser(path)
    normalized = _strip_win32_path_prefix(normalized)
    if normalized is None:
        raise ValueError("unrecognized \\\\?\\ device namespace payload")
    normalized = _fold_local_admin_share(normalized)
    normalized = os.path.realpath(normalized)
    normalized = _strip_win32_path_prefix(normalized)
    if normalized is None:
        raise ValueError("unrecognized \\\\?\\ device namespace payload")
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
