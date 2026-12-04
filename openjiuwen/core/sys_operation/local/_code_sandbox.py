# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Runtime sandbox helpers for local CodeOperation subprocess isolation."""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import shutil
import sys
from typing import Mapping, Optional

SANDBOX_VIOLATION_PREFIX = "[OPENJIUWEN_SANDBOX_VIOLATION]"
_SANDBOX_ENV_ROOTS_KEY = "OPENJIUWEN_SANDBOX_ROOTS"
_SANDBOX_SITE_DIR = pathlib.Path(__file__).resolve().parent / "_sandbox_site"
_NODE_PROBE_TIMEOUT_SECONDS = 5

_DANGEROUS_CODE_ENV_VARS = frozenset({
    "PYTHONSTARTUP",
    "PYTHONINSPECT",
    "PYTHONBREAKPOINT",
    "PYTHONUSERBASE",
    "PYTHONHOME",
    "PYTHONPATH",
    "LD_PRELOAD",
    "LD_LIBRARY_PATH",
    "DYLD_INSERT_LIBRARIES",
    "DYLD_LIBRARY_PATH",
    "NODE_OPTIONS",
    "NODE_PATH",
})

_NODE_PERMISSION_FLAG_CACHE: dict[str, Optional[str]] = {}


def sanitize_code_env(env: Mapping[str, str]) -> dict[str, str]:
    """Return a copy of ``env`` with dangerous loader and runtime hook variables removed."""
    if os.name == "nt":
        return {k: v for k, v in env.items() if k.upper() not in _DANGEROUS_CODE_ENV_VARS}
    return {k: v for k, v in env.items() if k not in _DANGEROUS_CODE_ENV_VARS}


def prepare_sandboxed_code_env(env: Mapping[str, str], roots: list[pathlib.Path]) -> dict[str, str]:
    """Return a hardened copy of ``env`` wired to load the Python sandbox bootstrap."""
    sanitized = sanitize_code_env(env)
    sanitized["PYTHONPATH"] = str(_SANDBOX_SITE_DIR)
    sanitized[_SANDBOX_ENV_ROOTS_KEY] = json.dumps([str(r.resolve(strict=False)) for r in roots])
    return sanitized


def build_sandboxed_python_cmd(code: str, temp_path: Optional[str]) -> list[str]:
    """Build a Python subprocess command with ``-P`` safe path isolation."""
    if temp_path is not None:
        return [sys.executable, "-P", "-u", temp_path]
    return [sys.executable, "-P", "-u", "-c", code]


async def _detect_node_permission_flag(node_exe: str) -> Optional[str]:
    """Return the Node.js permission model flag supported by ``node_exe``, or None."""
    if node_exe in _NODE_PERMISSION_FLAG_CACHE:
        return _NODE_PERMISSION_FLAG_CACHE[node_exe]
    detected: Optional[str] = None
    for flag in ("--permission", "--experimental-permission"):
        try:
            proc = await asyncio.create_subprocess_exec(
                node_exe,
                flag,
                "-e",
                "process.exit(0)",
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(proc.wait(), timeout=_NODE_PROBE_TIMEOUT_SECONDS)
            if proc.returncode == 0:
                detected = flag
                break
        except (OSError, asyncio.TimeoutError):
            break
    _NODE_PERMISSION_FLAG_CACHE[node_exe] = detected
    return detected


async def build_sandboxed_js_cmd(
    code: str,
    temp_path: Optional[str],
    roots: list[pathlib.Path],
) -> tuple[Optional[list[str]], Optional[str]]:
    """Build a Node.js command restricted to ``roots``, failing closed if unsupported."""
    node_exe = shutil.which("node")
    if not node_exe:
        return None, None
    perm_flag = await _detect_node_permission_flag(node_exe)
    if not perm_flag:
        return None, (
            "JavaScript execution under restrict_to_sandbox=True requires Node.js "
            "permission model (--permission / --experimental-permission)"
        )
    cmd = [node_exe, perm_flag]
    for root in roots:
        resolved = str(root.resolve(strict=False))
        cmd.append(f"--allow-fs-read={resolved}")
        cmd.append(f"--allow-fs-write={resolved}")
    if temp_path is not None:
        cmd.append(temp_path)
    else:
        cmd.extend(["-e", code])
    return cmd, None


def extract_sandbox_violation(stderr: str) -> Optional[str]:
    """Extract a sandbox violation message from subprocess stderr, if present."""
    if not stderr:
        return None
    for line in stderr.splitlines():
        if SANDBOX_VIOLATION_PREFIX in line:
            _, detail = line.split(SANDBOX_VIOLATION_PREFIX, 1)
            return detail.strip() or "Access denied: sandbox policy violation"
        if "ERR_ACCESS_DENIED" in line:
            return f"Access denied: {line.strip()}"
    return None
