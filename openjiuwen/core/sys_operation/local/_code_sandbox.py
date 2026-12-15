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

from openjiuwen.core.sys_operation.local.process_launcher import create_process

SANDBOX_VIOLATION_PREFIX = "[OPENJIUWEN_SANDBOX_VIOLATION]"
_SANDBOX_ENV_ROOTS_KEY = "OPENJIUWEN_SANDBOX_ROOTS"
_SANDBOX_ENV_REQUIRE_OS_KEY = "OPENJIUWEN_SANDBOX_REQUIRE_OS_ISOLATION"
_SANDBOX_SITE_DIR = pathlib.Path(__file__).resolve().parent / "_sandbox_site"
_SANDBOX_SITECUSTOMIZE_FILE = str((_SANDBOX_SITE_DIR / "sitecustomize.py").resolve())
_NODE_PROBE_TIMEOUT_SECONDS = 5
_PYTHON_SANDBOX_BOOTSTRAP_GUARD = (
    "import os, runpy, sys\n"
    "_sc = sys.modules.get('sitecustomize')\n"
    f"_expected = {_SANDBOX_SITECUSTOMIZE_FILE!r}\n"
    "if (\n"
    "    not getattr(_sc, '_SANDBOX_ACTIVE', False)\n"
    "    or getattr(_sc, '_SANDBOX_SITE_FILE', None) != _expected\n"
    "):\n"
    f"    sys.stderr.write('{SANDBOX_VIOLATION_PREFIX} Python sandbox bootstrap did not activate\\n')\n"
    "    sys.stderr.flush()\n"
    "    os._exit(126)\n"
    "_mode, _payload = sys.argv[1], sys.argv[2]\n"
    "sys.argv = [('<string>' if _mode == 'inline' else _payload)]\n"
    "if _mode == 'file':\n"
    "    runpy.run_path(_payload, run_name='__main__')\n"
    "else:\n"
    "    exec(compile(_payload, '<string>', 'exec'), {'__name__': '__main__'})\n"
)

DANGEROUS_CODE_ENV_VARS = frozenset({
    "PYTHONSTARTUP",
    "PYTHONINSPECT",
    "PYTHONBREAKPOINT",
    "PYTHONUSERBASE",
    "PYTHONHOME",
    "PYTHONPATH",
    "PYTHONSAFEPATH",
    "PYTHONNOUSERSITE",
    "LD_PRELOAD",
    "LD_LIBRARY_PATH",
    "DYLD_INSERT_LIBRARIES",
    "DYLD_LIBRARY_PATH",
    "NODE_OPTIONS",
    "NODE_PATH",
})

_NODE_PERMISSION_FLAG_CACHE: dict[str, Optional[str]] = {}
_PYTHON_BOOTSTRAP_VERIFIED_CACHE: dict[tuple[str, str], bool] = {}


def sanitize_code_env(env: Mapping[str, str]) -> dict[str, str]:
    """Return a copy of ``env`` with dangerous loader and runtime hook variables removed."""
    if os.name == "nt":
        return {k: v for k, v in env.items() if k.upper() not in DANGEROUS_CODE_ENV_VARS}
    return {k: v for k, v in env.items() if k not in DANGEROUS_CODE_ENV_VARS}


def prepare_sandboxed_code_env(
    env: Mapping[str, str],
    roots: list[pathlib.Path],
    *,
    require_os_sandbox: bool = False,
) -> dict[str, str]:
    """Return a hardened copy of ``env`` wired to load the Python sandbox bootstrap."""
    sanitized = sanitize_code_env(env)
    sanitized["PYTHONPATH"] = str(_SANDBOX_SITE_DIR)
    sanitized["PYTHONSAFEPATH"] = "1"
    sanitized["PYTHONNOUSERSITE"] = "1"
    sanitized[_SANDBOX_ENV_ROOTS_KEY] = json.dumps([str(r.resolve(strict=False)) for r in roots])
    if require_os_sandbox:
        sanitized[_SANDBOX_ENV_REQUIRE_OS_KEY] = "1"
    else:
        sanitized.pop(_SANDBOX_ENV_REQUIRE_OS_KEY, None)
    return sanitized


def _resolve_python_probe_paths(
    python_cmd: str,
    path_env: Optional[str],
) -> tuple[bool, Optional[str], str]:
    """Resolve sitecustomize and target Python executable synchronously off the event loop."""
    site_file = _SANDBOX_SITE_DIR / "sitecustomize.py"
    if not site_file.is_file():
        return False, None, ""
    py_exe = shutil.which(python_cmd, path=path_env)
    if not py_exe:
        return True, None, ""
    return True, os.path.realpath(py_exe), os.path.realpath(str(site_file))


async def _reap_probe_process(proc: Optional[asyncio.subprocess.Process]) -> None:
    """Force-kill and reap a probe subprocess even across repeated cancellations."""
    if proc is None or proc.returncode is not None:
        return
    try:
        proc.kill()
    except ProcessLookupError:
        return
    wait_task = asyncio.ensure_future(proc.wait())
    deadline = asyncio.get_running_loop().time() + 5.0
    while not wait_task.done():
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            break
        try:
            await asyncio.wait_for(asyncio.shield(wait_task), timeout=remaining)
            return
        except asyncio.CancelledError:
            continue
        except OSError:
            break
    if not wait_task.done():
        wait_task.cancel()


async def verify_python_sandbox_activation(
    python_cmd: str,
    exec_env: Mapping[str, str],
    cwd: pathlib.Path,
) -> Optional[str]:
    """Independently verify that ``python_cmd`` activates our sandbox ``sitecustomize``."""
    site_exists, resolved_exe, resolved_site = await asyncio.to_thread(
        _resolve_python_probe_paths,
        python_cmd,
        exec_env.get("PATH"),
    )
    if not site_exists:
        return "Python sandbox bootstrap sitecustomize.py is missing"
    if not resolved_exe:
        return f"Python executable {python_cmd!r} could not be resolved for sandbox verification"
    cache_key = (resolved_exe, resolved_site)
    cached = _PYTHON_BOOTSTRAP_VERIFIED_CACHE.get(cache_key)
    if cached is not None:
        return None if cached else f"Python sandbox bootstrap did not activate for {python_cmd!r}"

    probe_code = (
        "import sys; "
        "_sc = sys.modules.get('sitecustomize'); "
        "sys.exit(0 if ("
        "bool(getattr(_sc, '_SANDBOX_ACTIVE', False)) "
        "and bool(getattr(sys.flags, 'safe_path', False)) "
        "and getattr(_sc, '_SANDBOX_SITE_FILE', None) == sys.argv[1]"
        ") else 126)"
    )
    proc = None
    verified = False
    try:
        proc = await create_process(
            asyncio.create_subprocess_exec,
            resolved_exe,
            "-c",
            probe_code,
            resolved_site,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            env=dict(exec_env),
            cwd=str(cwd),
        )
        await asyncio.wait_for(proc.wait(), timeout=_NODE_PROBE_TIMEOUT_SECONDS)
        verified = proc.returncode == 0
    except BaseException as exc:
        await _reap_probe_process(proc)
        if isinstance(exc, OSError):
            verified = False
        else:
            raise
    _PYTHON_BOOTSTRAP_VERIFIED_CACHE[cache_key] = verified
    if not verified:
        return f"Python sandbox bootstrap did not activate for {python_cmd!r}"
    return None


def build_sandboxed_python_cmd(code: str, temp_path: Optional[str]) -> list[str]:
    """Build a Python command that verifies sandbox bootstrap activation before running code."""
    if temp_path is not None:
        return [sys.executable, "-P", "-u", "-c", _PYTHON_SANDBOX_BOOTSTRAP_GUARD, "file", temp_path]
    return [sys.executable, "-P", "-u", "-c", _PYTHON_SANDBOX_BOOTSTRAP_GUARD, "inline", code]


async def _detect_node_permission_flag(node_exe: str) -> Optional[str]:
    """Return the Node.js permission model flag supported by ``node_exe``, or None."""
    if node_exe in _NODE_PERMISSION_FLAG_CACHE:
        return _NODE_PERMISSION_FLAG_CACHE[node_exe]
    detected: Optional[str] = None
    for flag in ("--permission", "--experimental-permission"):
        proc = None
        try:
            proc = await create_process(
                asyncio.create_subprocess_exec,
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
        except BaseException as exc:
            await _reap_probe_process(proc)
            if isinstance(exc, asyncio.TimeoutError):
                continue
            if isinstance(exc, OSError):
                break
            raise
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


_MAX_STREAM_VIOLATION_LINE = 1024
_STREAM_TAIL_WINDOW = 256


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


class StreamSandboxViolationTracker:
    """Incrementally extract the first complete sandbox violation line across stderr chunks."""

    def __init__(self) -> None:
        self._tail = ""
        self._line_buf: Optional[str] = None
        self._message: Optional[str] = None

    @property
    def message(self) -> Optional[str]:
        """Return the extracted violation message, flushing an incomplete line on stream exit."""
        if self._message is not None:
            return self._message
        if self._line_buf is not None:
            return extract_sandbox_violation(self._line_buf)
        return None

    def feed(self, chunk_text: str) -> None:
        """Consume a stderr chunk and buffer the full violation line until newline or cap."""
        if self._message is not None or not chunk_text:
            return
        if self._line_buf is not None:
            self._append_violation_line(chunk_text)
            return
        combined = self._tail + chunk_text
        marker_idx = self._find_marker_index(combined)
        if marker_idx is not None:
            line_start = combined.rfind("\n", 0, marker_idx) + 1
            buf_start = max(line_start, marker_idx - 128)
            self._line_buf = ""
            self._append_violation_line(combined[buf_start:])
            return
        self._tail = combined[-_STREAM_TAIL_WINDOW:]

    @staticmethod
    def _find_marker_index(text: str) -> Optional[int]:
        indices = []
        for marker in (SANDBOX_VIOLATION_PREFIX, "ERR_ACCESS_DENIED"):
            idx = text.find(marker)
            if idx >= 0:
                indices.append(idx)
        return min(indices) if indices else None

    def _append_violation_line(self, fragment: str) -> None:
        if self._line_buf is None:
            return
        if "\n" in fragment:
            head = fragment.split("\n", 1)[0]
            remaining = _MAX_STREAM_VIOLATION_LINE - len(self._line_buf)
            if remaining > 0:
                self._line_buf += head[:remaining]
            self._message = extract_sandbox_violation(self._line_buf)
            return
        remaining = _MAX_STREAM_VIOLATION_LINE - len(self._line_buf)
        if remaining > 0:
            self._line_buf += fragment[:remaining]
        if len(self._line_buf) >= _MAX_STREAM_VIOLATION_LINE:
            self._message = extract_sandbox_violation(self._line_buf)
