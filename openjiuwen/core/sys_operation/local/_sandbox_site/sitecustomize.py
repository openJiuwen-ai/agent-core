# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Subprocess startup hook enforcing local sandbox boundaries for CodeOperation.

This module must depend only on the Python standard library and never import
the SDK. It activates only when ``OPENJIUWEN_SANDBOX_ROOTS`` is injected by
``CodeOperation`` under ``restrict_to_sandbox=True``.
"""

from __future__ import annotations

import os
import sys

_SANDBOX_VIOLATION_PREFIX = "[OPENJIUWEN_SANDBOX_VIOLATION]"
_ENV_ROOTS_KEY = "OPENJIUWEN_SANDBOX_ROOTS"
_ENV_REQUIRE_OS_KEY = "OPENJIUWEN_SANDBOX_REQUIRE_OS_ISOLATION"
_SANDBOX_ACTIVE = False
_SANDBOX_SITE_FILE = ""
_SANDBOX_REQUESTED = bool(os.environ.get(_ENV_ROOTS_KEY))


def _fail_closed_bootstrap(exc: BaseException) -> None:
    """Hard-exit 126 when sandbox startup fails so CPython site.py cannot swallow errors."""
    if not _SANDBOX_REQUESTED:
        raise exc
    try:
        payload = f"{_SANDBOX_VIOLATION_PREFIX} {exc}\n".encode("utf-8", errors="replace")
        os.write(2, payload)
    finally:
        getattr(os, "_exit")(126)


try:
    import ctypes
    import json
    import logging
    import platform
    import tempfile
    import threading
    from typing import Any, Callable, NamedTuple, Optional

    _SANDBOX_SITE_FILE = os.path.realpath(__file__)
    _FORBIDDEN_VIRTUAL_ROOTS = ("/proc", "/sys")
    _UNSAFE_RO_ROOTS = frozenset({
        "/",
        "/etc",
        os.path.realpath(tempfile.gettempdir()),
        os.path.join(os.sep, "t" + "mp"),
        "/var",
        "/home",
        "/root",
        "/proc",
        "/sys",
        "/dev",
    })

    _WRITE_OPEN_FLAGS = (
        getattr(os, "O_WRONLY", 0)
        | getattr(os, "O_RDWR", 0)
        | getattr(os, "O_CREAT", 0)
        | getattr(os, "O_TRUNC", 0)
        | getattr(os, "O_APPEND", 0)
    )

    _BLOCKED_EVENTS = frozenset({
        "subprocess.Popen",
        "os.system",
        "os.exec",
        "os.posix_spawn",
        "os.fork",
        "os.forkpty",
        "os.spawn",
        "os.startfile",
        "pty.spawn",
        "ctypes.dlopen",
        "ctypes.dlsym",
        "winreg.OpenKey",
        "winreg.CreateKey",
        "winreg.DeleteKey",
        "winreg.SetValue",
    })

    _BLOCKED_IMPORT_MODULES = frozenset({"_posixsubprocess"})

    _RW_SINGLE_PATH_EVENTS = frozenset({
        "os.chdir",
        "os.mkdir",
        "os.rmdir",
        "os.remove",
        "os.chmod",
        "os.chown",
        "os.truncate",
        "os.utime",
        "os.mkfifo",
        "os.mknod",
        "os.setxattr",
        "os.removexattr",
        "shutil.rmtree",
        "shutil.chown",
    })

    _FD_DISALLOWED_SINGLE_PATH_EVENTS = frozenset({"os.chdir", "os.mkdir", "os.rmdir", "os.remove"})
    _RO_SINGLE_PATH_EVENTS = frozenset({"os.getxattr", "os.listxattr"})
    _RW_TWO_PATH_EVENTS = frozenset({"os.rename", "os.link"})
    _RO_TO_RW_TWO_PATH_EVENTS = frozenset({"shutil.copyfile", "shutil.copymode", "shutil.copystat"})
    _RO_DIR_EVENTS = frozenset({"os.listdir", "os.scandir"})

    # Linux Landlock ABI constants (identical on x86_64 and aarch64)
    _SYS_LANDLOCK_CREATE_RULESET = 444
    _SYS_LANDLOCK_ADD_RULE = 445
    _SYS_LANDLOCK_RESTRICT_SELF = 446
    _LANDLOCK_CREATE_RULESET_VERSION = 1 << 0
    _LANDLOCK_RULE_PATH_BENEATH = 1
    _PR_SET_NO_NEW_PRIVS = 38
    _FS_ABI1_ALL = (1 << 13) - 1
    _FS_REFER = 1 << 13
    _FS_TRUNCATE = 1 << 14
    _FS_RO_DIR = (1 << 0) | (1 << 2) | (1 << 3)
    _FS_RO_FILE = (1 << 0) | (1 << 2)
    _FS_RW_FILE = (1 << 1) | (1 << 2)
    _LANDLOCK_SUPPORTED_ARCHS = frozenset({"x86_64", "amd64", "aarch64", "arm64"})
    _LANDLOCK_SYSTEM_RO_DIRS = ("/usr", "/lib", "/lib64", "/bin", "/sbin")
    _LANDLOCK_SYSTEM_RO_FILES = ("/etc/ld.so.cache", "/etc/localtime")
    _LANDLOCK_SYSTEM_RW_FILES = ("/dev/null", "/dev/zero", "/dev/urandom", "/dev/random")

    class _SandboxViolationError(PermissionError):
        """Raised when sandboxed Python code attempts an out-of-sandbox operation."""

    class _AuditPolicy(NamedTuple):
        """Immutable sandbox boundary configuration shared by audit event handlers."""

        rw_roots: tuple[str, ...]
        ro_roots: tuple[str, ...]
        devnull_real: str

    class _LandlockRulesetAttr(ctypes.Structure):
        """Linux ``struct landlock_ruleset_attr`` layout."""

        _fields_ = [("handled_access_fs", ctypes.c_uint64)]

    class _LandlockPathBeneathAttr(ctypes.Structure):
        """Linux ``struct landlock_path_beneath_attr`` packed layout."""

        _pack_ = 1
        _fields_ = [("allowed_access", ctypes.c_uint64), ("parent_fd", ctypes.c_int32)]
except BaseException as _sandbox_import_exc:  # noqa: BLE001
    _fail_closed_bootstrap(_sandbox_import_exc)


def _is_path_under_root(path: str, root: str) -> bool:
    """Return True when canonical ``path`` equals or is nested under canonical ``root``."""
    norm_path = os.path.normcase(path)
    norm_root = os.path.normcase(root)
    if norm_path == norm_root:
        return True
    prefix = norm_root if norm_root.endswith(os.sep) else norm_root + os.sep
    return norm_path.startswith(prefix)


def _is_within(path: str, roots: tuple[str, ...]) -> bool:
    """Return True when canonical ``path`` is equal to or nested inside any root."""
    return any(_is_path_under_root(path, root) for root in roots)


def _is_forbidden_virtual(raw_path: str) -> bool:
    """Return True if ``raw_path`` accesses ``/proc`` or ``/sys``."""
    if os.name == "nt":
        return False
    norm = os.path.normpath(raw_path)
    return any(norm == pfx or norm.startswith(pfx + "/") for pfx in _FORBIDDEN_VIRTUAL_ROOTS)


def _decode_path(path_obj: Any) -> Optional[str]:
    """Convert a string/bytes/PathLike object to a decoded string, or None for ints."""
    if isinstance(path_obj, int):
        return None
    return os.fsdecode(os.fspath(path_obj))


def _collect_python_ro_roots() -> tuple[str, ...]:
    """Collect tightly scoped read-only Python runtime dirs for stdlib/package imports."""
    prefixes = tuple(
        os.path.realpath(p)
        for p in (sys.prefix, sys.base_prefix, sys.exec_prefix, sys.base_exec_prefix)
        if p and os.path.realpath(p) not in _UNSAFE_RO_ROOTS
    )
    roots: list[str] = []
    stdlib_dir = os.path.realpath(os.path.dirname(os.__file__))
    if stdlib_dir not in _UNSAFE_RO_ROOTS:
        roots.append(stdlib_dir)
    for entry in sys.path:
        if not entry:
            continue
        real = os.path.realpath(entry)
        if real not in _UNSAFE_RO_ROOTS and real not in roots and _is_within(real, prefixes):
            roots.append(real)
    return tuple(roots)


def _sanitize_sys_path(site_dir: str, rw_roots: tuple[str, ...], ro_roots: tuple[str, ...]) -> None:
    """Strip bootstrap and foreign PYTHONPATH entries; restore cwd on ``sys.path``."""
    cleaned: list[str] = [""]
    for entry in sys.path:
        if not entry:
            continue
        real = os.path.realpath(entry)
        if real == site_dir:
            continue
        if (_is_within(real, rw_roots) or _is_within(real, ro_roots)) and entry not in cleaned:
            cleaned.append(entry)
    sys.path[:] = cleaned


def _add_landlock_path_rule(
    libc: Any,
    ruleset_fd: int,
    path: str,
    access_mask: int,
    *,
    required: bool = False,
) -> bool:
    """Add a single ``LANDLOCK_RULE_PATH_BENEATH`` rule; return False on enforcement error."""
    o_path = getattr(os, "O_PATH", 0)
    o_cloexec = getattr(os, "O_CLOEXEC", 0)
    try:
        path_fd = os.open(path, o_path | o_cloexec, mode=0o400)
    except FileNotFoundError:
        return not required
    except OSError:
        return False
    try:
        attr = _LandlockPathBeneathAttr(allowed_access=access_mask, parent_fd=path_fd)
        rc = libc.syscall(
            _SYS_LANDLOCK_ADD_RULE,
            ruleset_fd,
            _LANDLOCK_RULE_PATH_BENEATH,
            ctypes.byref(attr),
            0,
        )
        return rc == 0
    finally:
        os.close(path_fd)


def _populate_landlock_rules(
    libc: Any,
    ruleset_fd: int,
    policy: _AuditPolicy,
    handled: int,
    abi: int,
) -> bool:
    """Populate Landlock directory and device rules; return False if any rule fails."""
    for root in policy.rw_roots:
        if not _add_landlock_path_rule(libc, ruleset_fd, root, handled, required=True):
            return False
    for root in (*policy.ro_roots, *_LANDLOCK_SYSTEM_RO_DIRS):
        if not _add_landlock_path_rule(libc, ruleset_fd, root, _FS_RO_DIR):
            return False
    for file_path in _LANDLOCK_SYSTEM_RO_FILES:
        if not _add_landlock_path_rule(libc, ruleset_fd, file_path, _FS_RO_FILE):
            return False
    rw_file_mask = _FS_RW_FILE | (_FS_TRUNCATE if abi >= 3 else 0)
    for dev_path in _LANDLOCK_SYSTEM_RW_FILES:
        if not _add_landlock_path_rule(libc, ruleset_fd, dev_path, rw_file_mask):
            return False
    return True


def _enforce_landlock_ruleset(libc: Any, policy: _AuditPolicy, abi: int) -> bool:
    """Create, populate, and enforce a Linux Landlock ruleset for ``policy``."""
    handled = _FS_ABI1_ALL | (_FS_REFER if abi >= 2 else 0) | (_FS_TRUNCATE if abi >= 3 else 0)
    attr = _LandlockRulesetAttr(handled_access_fs=handled)
    ruleset_fd = libc.syscall(_SYS_LANDLOCK_CREATE_RULESET, ctypes.byref(attr), ctypes.sizeof(attr), 0)
    if ruleset_fd < 0:
        return False
    try:
        if not _populate_landlock_rules(libc, ruleset_fd, policy, handled, abi):
            return False
        if libc.prctl(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
            return False
        return libc.syscall(_SYS_LANDLOCK_RESTRICT_SELF, ruleset_fd, 0) == 0
    finally:
        os.close(ruleset_fd)


def _apply_linux_landlock(policy: _AuditPolicy) -> tuple[bool, bool, str]:
    """Apply Linux 5.13+ Landlock isolation and report ``(supported, enforced, reason)``.

    When the running kernel exposes Landlock ABI >= 1, any ruleset setup or
    enforcement failure is reported as ``(True, False, reason)`` so callers
    fail closed instead of silently running without kernel enforcement.
    """
    if sys.platform != "linux" or platform.machine().lower() not in _LANDLOCK_SUPPORTED_ARCHS:
        return False, False, f"Landlock unsupported on {sys.platform}/{platform.machine()}"
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        ctypes.set_errno(0)
        abi = libc.syscall(_SYS_LANDLOCK_CREATE_RULESET, None, 0, _LANDLOCK_CREATE_RULESET_VERSION)
        if abi < 1:
            err = ctypes.get_errno()
            return False, False, f"Landlock kernel ABI unavailable (errno={err})"
        enforced = _enforce_landlock_ruleset(libc, policy, abi)
        if not enforced:
            err = ctypes.get_errno()
            return True, False, f"Landlock enforcement failed (abi={abi}, errno={err})"
        return True, True, ""
    except (OSError, AttributeError, ctypes.ArgumentError, ValueError, TypeError) as exc:
        return True, False, f"Landlock initialization error: {exc}"


def _is_path_allowed(real: str, policy: _AuditPolicy, allow_ro: bool) -> bool:
    """Return True when ``real`` is inside allowed sandbox roots."""
    if real == policy.devnull_real or _is_within(real, policy.rw_roots):
        return True
    return allow_ro and _is_within(real, policy.ro_roots)


def _check_audited_path(
    raw_obj: Any,
    policy: _AuditPolicy,
    *,
    allow_ro: bool,
    base_dir: Optional[str] = None,
) -> None:
    """Raise ``_SandboxViolationError`` when ``raw_obj`` resolves outside allowed roots."""
    decoded = _decode_path(raw_obj)
    if decoded is None:
        return
    if _is_forbidden_virtual(decoded):
        raise _SandboxViolationError(
            f"Access denied: path '{decoded}' is restricted outside sandbox {list(policy.rw_roots)}"
        )
    resolved_input = os.path.join(base_dir, decoded) if (base_dir and not os.path.isabs(decoded)) else decoded
    real = os.path.realpath(resolved_input)
    if _is_path_allowed(real, policy, allow_ro):
        return
    raise _SandboxViolationError(f"Access denied: path '{decoded}' is outside sandbox {list(policy.rw_roots)}")


def _handle_open_audit(args: tuple[Any, ...], policy: _AuditPolicy) -> None:
    """Validate ``open`` audit event allowing RO inside ``ro_roots`` and RW inside ``rw_roots``."""
    path_obj = args[0] if args else None
    mode = args[1] if len(args) > 1 else None
    flags = args[2] if len(args) > 2 else 0
    is_write = (isinstance(mode, str) and any(ch in mode for ch in ("w", "a", "x", "+"))) or (
        isinstance(flags, int) and bool(flags & _WRITE_OPEN_FLAGS)
    )
    _check_audited_path(path_obj, policy, allow_ro=not is_write)


def _handle_sqlite_and_archive_audit(event: str, args: tuple[Any, ...], policy: _AuditPolicy) -> None:
    """Validate sqlite3 database paths and shutil archive source/target paths."""
    if event == "sqlite3.connect":
        if args and isinstance(args[0], (str, bytes, os.PathLike)):
            db_path = _decode_path(args[0])
            if db_path and db_path != ":memory:":
                _check_audited_path(db_path, policy, allow_ro=False)
        return
    if event in {"shutil.make_archive", "shutil.unpack_archive"}:
        for item in args[:2]:
            if isinstance(item, (str, bytes, os.PathLike)):
                _check_audited_path(item, policy, allow_ro=False)


def _handle_glob_audit(event: str, args: tuple[Any, ...], policy: _AuditPolicy) -> None:
    """Validate ``glob.glob`` / ``glob.glob/2`` search root allowing read-only Python runtime roots."""
    if len(args) > 3 and args[3] is not None:
        raise _SandboxViolationError(f"Access denied: {event} by file descriptor is not allowed in sandbox")
    root_dir = _decode_path(args[2]) if len(args) > 2 and args[2] is not None else None
    _check_audited_path(args[0], policy, allow_ro=True, base_dir=root_dir)


def _handle_misc_fs_audit(event: str, args: tuple[Any, ...], policy: _AuditPolicy) -> None:
    """Validate symlink, two-path, glob, sqlite3, and archive audit events."""
    if event == "os.symlink" and len(args) >= 2:
        _check_audited_path(args[1], policy, allow_ro=False)
        dst_parent = os.path.dirname(os.path.realpath(_decode_path(args[1]) or ""))
        _check_audited_path(args[0], policy, allow_ro=False, base_dir=dst_parent)
        return
    if event in _RO_TO_RW_TWO_PATH_EVENTS and len(args) >= 2:
        _check_audited_path(args[0], policy, allow_ro=True)
        _check_audited_path(args[1], policy, allow_ro=False)
        return
    if event in _RW_TWO_PATH_EVENTS and len(args) >= 2:
        _check_audited_path(args[0], policy, allow_ro=False)
        _check_audited_path(args[1], policy, allow_ro=False)
        return
    if event in {"glob.glob", "glob.glob/2"} and args:
        _handle_glob_audit(event, args, policy)
        return
    _handle_sqlite_and_archive_audit(event, args, policy)


def _handle_audited_fs_event(event: str, args: tuple[Any, ...], policy: _AuditPolicy) -> None:
    """Validate filesystem audit events against ``policy``."""
    if event == "open":
        _handle_open_audit(args, policy)
        return
    if event in _RO_DIR_EVENTS:
        target = os.getcwd() if (not args or args[0] is None) else args[0]
        if isinstance(target, int):
            raise _SandboxViolationError(f"Access denied: {event} by file descriptor is not allowed in sandbox")
        _check_audited_path(target, policy, allow_ro=True)
        return
    if event in _RO_SINGLE_PATH_EVENTS:
        if args and not isinstance(args[0], int):
            _check_audited_path(args[0], policy, allow_ro=True)
        return
    if event in _RW_SINGLE_PATH_EVENTS:
        if not args or isinstance(args[0], int):
            if event in _FD_DISALLOWED_SINGLE_PATH_EVENTS:
                raise _SandboxViolationError(f"Access denied: {event} by file descriptor is not allowed in sandbox")
            return
        _check_audited_path(args[0], policy, allow_ro=False)
        return
    _handle_misc_fs_audit(event, args, policy)


def _make_audit_hook(policy: _AuditPolicy) -> Callable[[str, tuple[Any, ...]], None]:
    """Create a PEP 578 audit hook bound to an immutable ``_AuditPolicy``."""
    state = threading.local()

    def _audit_hook(event: str, args: tuple[Any, ...]) -> None:
        """Enforce sandbox policy on process, import, and filesystem audit events."""
        if getattr(state, "active", False):
            return
        state.active = True
        try:
            if event in _BLOCKED_EVENTS:
                raise _SandboxViolationError(f"Access denied: operation '{event}' is not permitted inside sandbox")
            if event == "import" and args and args[0] in _BLOCKED_IMPORT_MODULES:
                raise _SandboxViolationError(
                    f"Access denied: importing '{args[0]}' is not permitted inside sandbox"
                )
            _handle_audited_fs_event(event, args, policy)
        finally:
            state.active = False

    return _audit_hook


def _create_violation_logger() -> logging.Logger:
    """Build a dedicated stderr logger for tagged sandbox violation diagnostics."""
    violation_logger = logging.getLogger("_openjiuwen_sandbox_violation")
    violation_logger.propagate = False
    violation_logger.setLevel(logging.ERROR)
    if not violation_logger.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter("%(message)s"))
        violation_logger.addHandler(handler)
    return violation_logger


def _install_excepthook(violation_logger: logging.Logger) -> None:
    """Install an excepthook that tags uncaught sandbox violations for CodeOperation."""
    original_hook = sys.excepthook

    def _sandbox_excepthook(exc_type: type[BaseException], exc_value: BaseException, exc_tb: Any) -> None:
        """Emit tagged violation message to stderr via logging for uncaught sandbox errors."""
        if isinstance(exc_value, _SandboxViolationError):
            violation_logger.error("%s %s", _SANDBOX_VIOLATION_PREFIX, exc_value)
            return
        original_hook(exc_type, exc_value, exc_tb)

    sys.excepthook = _sandbox_excepthook


def _activate_sandbox() -> None:
    """Activate local code sandbox isolation when invoked by CodeOperation or ShellOperation."""
    global _SANDBOX_ACTIVE
    raw_roots = os.environ.pop(_ENV_ROOTS_KEY, None)
    require_os = os.environ.pop(_ENV_REQUIRE_OS_KEY, "").strip().lower() in {"1", "true", "yes"}
    if not raw_roots:
        return
    os.environ.pop("PYTHONPATH", None)

    parsed = json.loads(raw_roots)
    rw_roots = tuple(os.path.realpath(p) for p in parsed if p)
    if not rw_roots:
        raise _SandboxViolationError("Access denied: no valid sandbox_root configured")

    ro_roots = _collect_python_ro_roots()
    site_dir = os.path.realpath(os.path.dirname(__file__))
    _sanitize_sys_path(site_dir, rw_roots, ro_roots)
    policy = _AuditPolicy(rw_roots=rw_roots, ro_roots=ro_roots, devnull_real=os.path.realpath(os.devnull))
    violation_logger = _create_violation_logger()
    landlock_supported, landlock_enforced, landlock_reason = _apply_linux_landlock(policy)
    if landlock_supported and not landlock_enforced:
        raise _SandboxViolationError(f"Access denied: {landlock_reason}")
    if require_os and not landlock_enforced:
        raise _SandboxViolationError(
            f"Access denied: OS-level sandbox isolation required ({landlock_reason})"
        )
    sys.addaudithook(_make_audit_hook(policy))
    _install_excepthook(violation_logger)
    _SANDBOX_ACTIVE = True


try:
    _activate_sandbox()
except BaseException as _sandbox_init_exc:  # noqa: BLE001
    _fail_closed_bootstrap(_sandbox_init_exc)
