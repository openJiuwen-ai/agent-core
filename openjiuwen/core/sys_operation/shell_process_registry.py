# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Track in-flight shell subprocesses so callers can kill them on user interrupt."""

from __future__ import annotations

import asyncio
import contextvars
import os
import signal
import subprocess
import threading
from contextvars import Token
from typing import Any, Union

from openjiuwen.core.common.logging import sys_operation_logger

ProcessHandle = Union[subprocess.Popen[Any], asyncio.subprocess.Process]

_shell_session_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "shell_session_id",
    default=None,
)


def set_shell_session_id(session_id: str | None) -> Token[str | None]:
    """Bind the conversation session id for subsequent shell executions in this context."""
    return _shell_session_id.set(session_id)


def reset_shell_session_id(token: Token[str | None]) -> None:
    _shell_session_id.reset(token)


def get_shell_session_id() -> str | None:
    return _shell_session_id.get()


def resolve_shell_session_id() -> str | None:
    """Resolve session id for shell process tracking."""
    sid = (get_shell_session_id() or "").strip()
    if sid:
        return sid
    try:
        from openjiuwen.core.common.logging.utils import get_session_id
    except ImportError:
        return None

    trace = (get_session_id() or "").strip()
    if trace and trace != "default_trace_id":
        return trace
    return None


class ShellProcessRegistry:
    """Session-scoped registry of in-flight shell processes."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._processes: dict[str, set[ProcessHandle]] = {}
        self._cancelled_sessions: set[str] = set()

    def register(self, session_id: str, proc: ProcessHandle) -> None:
        sid = (session_id or "").strip()
        if not sid:
            return
        with self._lock:
            self._processes.setdefault(sid, set()).add(proc)

    def unregister(self, session_id: str, proc: ProcessHandle) -> None:
        self.detach(session_id, proc)

    def detach(self, session_id: str, proc: ProcessHandle) -> bool:
        """Claim process ownership unless a concurrent foreground abort already took it."""
        sid = (session_id or "").strip()
        if not sid:
            return False
        with self._lock:
            bucket = self._processes.get(sid)
            if not bucket or proc not in bucket:
                return False
            bucket.remove(proc)
            if not bucket:
                self._processes.pop(sid, None)
            return True

    def kill_session(self, session_id: str) -> int:
        return sum(terminate_shell_process(proc) for proc in self._take_processes(session_id))

    async def kill_session_async(self, session_id: str) -> int:
        return await _terminate_all_async(self._take_processes(session_id))

    def kill_session_tree(self, session_id: str) -> int:
        """Kill tracked shell processes for *session_id* and child session keys."""
        return sum(terminate_shell_process(proc) for proc in self._take_processes(session_id, include_children=True))

    async def kill_session_tree_async(self, session_id: str) -> int:
        return await _terminate_all_async(self._take_processes(session_id, include_children=True))

    def _take_processes(self, session_id: str, *, include_children: bool = False) -> list[ProcessHandle]:
        sid = (session_id or "").strip()
        if not sid:
            return []
        with self._lock:
            if not include_children:
                self._cancelled_sessions.add(sid)
                return list(self._processes.pop(sid, ()))
            prefix = f"{sid}_"
            matching_keys = [key for key in self._processes if key == sid or key.startswith(prefix)]
            self._cancelled_sessions.update(matching_keys)
            return [proc for key in matching_keys for proc in self._processes.pop(key)]

    def consume_cancelled(self, session_id: str) -> bool:
        sid = (session_id or "").strip()
        if not sid:
            return False
        with self._lock:
            if sid not in self._cancelled_sessions:
                return False
            self._cancelled_sessions.discard(sid)
            return True


SHELL_PROCESS_REGISTRY = ShellProcessRegistry()


def register_shell_process(session_id: str, proc: ProcessHandle) -> None:
    SHELL_PROCESS_REGISTRY.register(session_id, proc)


def unregister_shell_process(session_id: str, proc: ProcessHandle) -> None:
    SHELL_PROCESS_REGISTRY.unregister(session_id, proc)


def kill_shell_processes_for_session(session_id: str) -> int:
    """Synchronously kill processes for one session. Use the async variant on an event loop."""
    return SHELL_PROCESS_REGISTRY.kill_session(session_id)


async def kill_shell_processes_for_session_async(session_id: str) -> int:
    """Kill processes owned by this session and yield while waiting for termination."""
    return await SHELL_PROCESS_REGISTRY.kill_session_async(session_id)


def kill_shell_processes_for_session_tree(session_id: str) -> int:
    """Kill shell processes for *session_id* and sub-agent session keys."""
    return SHELL_PROCESS_REGISTRY.kill_session_tree(session_id)


def consume_shell_session_cancelled(session_id: str) -> bool:
    return SHELL_PROCESS_REGISTRY.consume_cancelled(session_id)


def terminate_windows_process_tree(pid: int) -> bool:
    """Terminate a local Windows shell and its children while it still owns its PID."""
    program = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "taskkill.exe")
    try:
        result = subprocess.run([program, "/PID", str(pid), "/T", "/F"], check=False, timeout=5,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


async def kill_shell_processes_for_session_tree_async(session_id: str) -> int:
    return await SHELL_PROCESS_REGISTRY.kill_session_tree_async(session_id)


async def _terminate_all_async(procs: list[ProcessHandle]) -> int:
    return sum(await asyncio.gather(*(terminate_shell_process_async(proc) for proc in procs)))


async def terminate_shell_process_async(proc: ProcessHandle) -> bool:
    if not isinstance(proc, asyncio.subprocess.Process):
        return await asyncio.to_thread(terminate_shell_process, proc)
    if os.name != "nt":
        return terminate_shell_process(proc)
    if proc.returncode is not None or proc.pid is None:
        return False
    from openjiuwen.core.sys_operation.local.utils import AsyncProcessHandler

    if not await AsyncProcessHandler.kill_process_tree_windows(proc.pid):
        try:
            proc.kill()
        except ProcessLookupError:
            return False
    return True


def terminate_shell_process(proc: ProcessHandle) -> bool:
    if isinstance(proc, asyncio.subprocess.Process):
        if proc.returncode is not None:
            return False
        pid = proc.pid
        if pid is None:
            return False
        try:
            if os.name != "nt":
                os.killpg(pid, signal.SIGKILL)
            elif not terminate_windows_process_tree(pid):
                proc.kill()
        except OSError:
            try:
                proc.kill()
            except ProcessLookupError:
                return False
        return True

    if proc.poll() is not None:
        return False
    try:
        if os.name != "nt":
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        else:
            proc.terminate()
    except OSError:
        return False
    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        try:
            if os.name != "nt":
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            else:
                proc.kill()
        except OSError as e:
            sys_operation_logger.warning(f"Failed to kill shell process {proc.pid}: {e}")
        try:
            proc.wait(timeout=1)
        except subprocess.TimeoutExpired as e:
            sys_operation_logger.warning(
                f"Timeout expired waiting for shell process {proc.pid} termination: {e}"
            )
    return True
