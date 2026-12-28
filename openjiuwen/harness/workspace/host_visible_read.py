# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Host-side reads for workspace files that a sandbox already bind-mounts."""

from __future__ import annotations

import asyncio
import itertools
from pathlib import Path
from typing import Optional

from openjiuwen.core.sys_operation.base import OperationMode

# jiuwenbox providers share host files by bind mount. Other sandbox types keep
# using sys_operation unless extra_params explicitly say preserve_file_sharing_mode=mount.
_HOST_MOUNT_SANDBOX_PREFIX = "jiuwenbox"


def _sandbox_bind_mounts_host(sys_operation) -> bool:
    """Return True when this sandbox is known to bind-mount host workspace files.

    Test doubles that only expose ``mode`` keep the host-visible heuristic.
    A real sandbox sysop is trusted only for jiuwenbox-family providers or an
    explicit ``preserve_file_sharing_mode=mount``.
    """
    gateway = getattr(sys_operation, "sandbox_gateway_config", None)
    if gateway is None:
        return True
    launcher = getattr(gateway, "launcher_config", None)
    extra = getattr(launcher, "extra_params", None) or {}
    sharing = str(extra.get("preserve_file_sharing_mode") or "").strip().lower()
    if sharing:
        return sharing == "mount"
    sandbox_type = str(getattr(launcher, "sandbox_type", "") or "").strip().lower()
    return sandbox_type.startswith(_HOST_MOUNT_SANDBOX_PREFIX)


def _as_mapping(value) -> dict:
    if isinstance(value, dict):
        return value
    return {}


def _append_host_root(roots: list[Path], raw) -> None:
    text = str(raw or "").strip()
    if not text:
        return
    try:
        roots.append(Path(text).expanduser().resolve())
    except OSError:
        return


def _collect_bind_mount_roots(extra: dict) -> list[Path]:
    """Collect resolved host roots from jiuwenbox policy and ADX-style mounts."""
    roots: list[Path] = []
    policy = _as_mapping(extra.get("policy"))
    fs_policy = _as_mapping(policy.get("filesystem_policy"))
    if not fs_policy:
        fs_policy = _as_mapping(extra.get("filesystem_policy"))
    for item in fs_policy.get("bind_mounts") or []:
        mapping = _as_mapping(item)
        _append_host_root(roots, mapping.get("host_path"))
    for item in extra.get("mounts") or []:
        mapping = _as_mapping(item)
        host = mapping.get("host_path") or mapping.get("source")
        _append_host_root(roots, host)
    conch = _as_mapping(extra.get("conch"))
    conch_policy = _as_mapping(conch.get("filesystem_policy"))
    for item in conch_policy.get("bind_mounts") or []:
        mapping = _as_mapping(item)
        _append_host_root(roots, mapping.get("host_path"))
    unique: list[Path] = []
    seen: set[str] = set()
    for root in roots:
        key = str(root)
        if key in seen:
            continue
        seen.add(key)
        unique.append(root)
    return unique


def _bind_mount_host_roots(sys_operation) -> list[Path] | None:
    """Return confirmed bind-mount host roots.

    ``None`` means a test double without gateway config. An empty list means a
    real sandbox sysop whose mount roots cannot be confirmed.
    """
    gateway = getattr(sys_operation, "sandbox_gateway_config", None)
    if gateway is None:
        return None
    launcher = getattr(gateway, "launcher_config", None)
    extra = getattr(launcher, "extra_params", None) or {}
    if not isinstance(extra, dict):
        return []
    return _collect_bind_mount_roots(extra)


def _path_is_within_root(path: Path, root: Path) -> bool:
    if path == root:
        return True
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _path_stays_within_roots(path: Path, roots: list[Path]) -> bool:
    for root in roots:
        if _path_is_within_root(path, root):
            return True
    return False


def _resolved_host_file(path: str | Path) -> tuple[Path, Path] | None:
    raw = Path(path)
    try:
        lexical = raw if raw.is_absolute() else raw.absolute()
        resolved = raw.resolve()
    except OSError:
        return None
    return lexical, resolved


def _host_path_is_safe_to_read(sys_operation, path: str | Path) -> bool:
    parsed = _resolved_host_file(path)
    if parsed is None:
        return False
    lexical, resolved = parsed
    roots = _bind_mount_host_roots(sys_operation)
    if roots is None:
        # Test doubles have no mount list. Refuse any followed symlink so a
        # workspace file cannot pull in a host path the sandbox cannot see.
        if resolved != lexical:
            return False
        try:
            return resolved.is_file()
        except OSError:
            return False
    if not roots:
        return False
    lexical_inside = _path_stays_within_roots(lexical, roots)
    resolved_inside = _path_stays_within_roots(resolved, roots)
    if not lexical_inside or not resolved_inside:
        return False
    try:
        return resolved.is_file()
    except OSError:
        return False


def sandbox_host_file_is_readable(sys_operation, path: str | Path) -> bool:
    """Return True when a sandbox sysop can read *path* from this host.

    JiuwenSwarm bind-mounts workspace files into the sandbox, so a regular file
    that already exists on the AgentServer host is the same bytes a sandbox
    download would return. LOCAL mode must keep using ``sys_operation`` so file
    locks and ``restrict_to_sandbox`` stay in force. Non-mount sandbox providers
    stay on ``sys_operation`` even if a same-named host file exists.

    Host reads stay inside confirmed bind-mount roots. A symlink is allowed
    only when the resolved target is still inside those roots; otherwise the
    caller must fall back to ``sys_operation``.
    """
    if getattr(sys_operation, "mode", None) != OperationMode.SANDBOX:
        return False
    if not _sandbox_bind_mounts_host(sys_operation):
        return False
    return _host_path_is_safe_to_read(sys_operation, path)


async def read_host_text(path: str | Path, *, head: Optional[int] = None) -> str:
    """Read UTF-8 text from a host file without going through sys_operation.

    ``head`` follows ``LocalFS.read_file``: a positive value keeps that many
    leading lines, ``0`` or ``None`` means the whole file, and a negative
    value yields no lines after the path is confirmed to be a file.
    """
    target = Path(path)

    def _read() -> str:
        if head is not None and head < 0:
            if not target.is_file():
                raise FileNotFoundError(f"read_file failed: {target}")
            return ""
        with open(target, mode="r", encoding="utf-8") as handle:
            if head is not None and head > 0:
                return "".join(itertools.islice(handle, head))
            return handle.read()

    return await asyncio.to_thread(_read)
