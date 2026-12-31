#!/usr/bin/env python
# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

"""Regression test for GitCode #2999: spawned child stderr pipe must be drained."""

import asyncio
import sys
from unittest.mock import AsyncMock, patch

import pytest

from openjiuwen.core.runner.spawn import process_manager as pm
from openjiuwen.core.runner.spawn.process_manager import SpawnedProcessHandle, spawn_process

_CHILD_CODE = (
    "import sys\n"
    "for _ in range(200):\n"
    "    sys.stderr.write('x' * 1024 + '\\n')\n"
    "    sys.stderr.flush()\n"
    "print('ok')\n"
)


@pytest.mark.asyncio
async def test_spawned_process_drains_stderr_pipe():
    """A child writing >64KB to stderr must finish instead of blocking on a full pipe."""
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-u", "-c", _CHILD_CODE,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    handle = SpawnedProcessHandle(process_id="stderr-drain-test", process=proc)
    handle.start_stderr_drain()
    try:
        exit_code = await asyncio.wait_for(handle.wait_for_completion(), timeout=10)
        assert exit_code == 0
        assert (await proc.stdout.read()).strip() == b"ok"
        assert handle._stderr_drain_task is None
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
        await handle.stop_stderr_drain()


@pytest.mark.asyncio
async def test_spawn_process_real_send_message_failure_logs_traceback_tail(caplog):
    """Real send_message failure runs kill-before-EOF ordering and logs tail."""
    events = []
    real_stop = pm.SpawnedProcessHandle.stop_stderr_drain
    real_kill = pm.SpawnedProcessHandle.force_kill

    async def _broken_send(self, message):
        events.append("send")
        raise BrokenPipeError("child exited before reading init_message")

    async def _recording_kill(self):
        events.append("force_kill")
        return await real_kill(self)

    async def _recording_stop(self, *, wait_for_eof=False, eof_timeout=1.0):
        events.append(f"stop_drain(eof={wait_for_eof})")
        return await real_stop(self, wait_for_eof=wait_for_eof, eof_timeout=eof_timeout)

    with patch.object(pm.SpawnedProcessHandle, "send_message", _broken_send), \
         patch.object(pm.SpawnedProcessHandle, "force_kill", _recording_kill), \
         patch.object(pm.SpawnedProcessHandle, "stop_stderr_drain", _recording_stop):
        with caplog.at_level("INFO"):
            with pytest.raises(BrokenPipeError):
                await spawn_process({"agent_config": {}}, {"inputs": {}})
    assert events[:3] == ["send", "force_kill", "stop_drain(eof=True)"]
    assert "Force killed process" in caplog.text


@pytest.mark.asyncio
async def test_shutdown_requested_downgrades_stderr_tail_to_info(caplog):
    """Intentional force_kill during cleanup must not emit a failure WARNING."""
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-u", "-c", _CHILD_CODE,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    handle = SpawnedProcessHandle(process_id="intentional-kill", process=proc)
    handle.start_stderr_drain()
    try:
        await asyncio.sleep(0.1)  # let child write some stderr
        handle._shutdown_requested = True
        await handle.stop_stderr_drain()
        handle._stderr_tail.extend(["normal log line", "another line"])
        with caplog.at_level("INFO"):
            handle._log_stderr_tail_on_abnormal_exit(-9)
        assert "stderr tail" in caplog.text
        assert not any(r.levelname == "WARNING" and "stderr tail" in r.message for r in caplog.records)
    finally:
        await handle.stop_stderr_drain()
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


@pytest.mark.asyncio
async def test_spawn_process_starts_stderr_drain_and_logs_tail_on_failure(caplog):
    """spawn_process starts drain already-exited path emits warning tail via wait_for_completion."""
    captured = {}

    async def fake_send_message(self, message):
        captured["drain_task"] = self._stderr_drain_task
        return None

    with patch.object(pm.SpawnedProcessHandle, "send_message", fake_send_message):
        handle = await spawn_process({"agent_config": {}}, {"inputs": {}})
    try:
        assert captured["drain_task"] is not None
        # Simulate a child that crashed before wait_for_completion was called
        # (import failure), with buffered stderr tail already drained.
        handle.process.kill()
        await handle.process.wait()
        handle._stderr_tail.extend(["Traceback (most recent call last):", "ImportError: boom"])
        with caplog.at_level("WARNING"):
            code = await handle.wait_for_completion()
        assert code == handle.process.returncode
        assert "ImportError: boom" in caplog.text
        # Tail is consumed once: a second wait_for_completion must not repeat it.
        caplog.clear()
        with caplog.at_level("WARNING"):
            await handle.wait_for_completion()
        assert "ImportError: boom" not in caplog.text
    finally:
        await handle.stop_stderr_drain()
        if handle.process.returncode is None:
            handle.process.kill()
            await handle.process.wait()


@pytest.mark.asyncio
async def test_real_child_stderr_tail_is_captured_on_abnormal_exit(caplog):
    """A real child's final stderr lines must survive EOF wait after process.wait()."""
    code = (
        "import sys\n"
        "for _ in range(30):\n"
        "    sys.stderr.write('log line\\n')\n"
        "    sys.stderr.flush()\n"
        "sys.stderr.write('FATAL: final traceback line\\n')\n"
        "sys.stderr.flush()\n"
        "sys.exit(2)\n"
    )
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-u", "-c", code,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    handle = SpawnedProcessHandle(process_id="stderr-tail-real", process=proc)
    handle.start_stderr_drain()
    try:
        with caplog.at_level("WARNING"):
            exit_code = await handle.wait_for_completion()
        assert exit_code == 2
        assert "FATAL: final traceback line" in caplog.text
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
        await handle.stop_stderr_drain()


@pytest.mark.asyncio
async def test_stop_stderr_drain_propagates_caller_cancellation():
    """Cancellation during EOF wait must propagate to the caller."""
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-u", "-c", "import time; time.sleep(5)",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    handle = SpawnedProcessHandle(process_id="stderr-tail-cancel", process=proc)
    handle.start_stderr_drain()
    try:
        stop_task = asyncio.create_task(
            handle.stop_stderr_drain(wait_for_eof=True, eof_timeout=5.0)
        )
        await asyncio.sleep(0.05)
        stop_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await stop_task
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
        await handle.stop_stderr_drain()
