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


def sandbox_host_file_is_readable(sys_operation, path: str | Path) -> bool:
    """Return True when a sandbox sysop can read *path* from this host.

    JiuwenSwarm bind-mounts workspace files into the sandbox, so a regular file
    that already exists on the AgentServer host is the same bytes a sandbox
    download would return. LOCAL mode must keep using ``sys_operation`` so file
    locks and ``restrict_to_sandbox`` stay in force. Non-mount sandbox providers
    stay on ``sys_operation`` even if a same-named host file exists.
    """
    if getattr(sys_operation, "mode", None) != OperationMode.SANDBOX:
        return False
    if not _sandbox_bind_mounts_host(sys_operation):
        return False
    try:
        return Path(path).is_file()
    except OSError:
        return False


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
