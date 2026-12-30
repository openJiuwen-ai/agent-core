#!/usr/bin/env python
# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

"""Regression test for GitCode #2999: spawned child stderr pipe must be drained."""

import asyncio
import sys

import pytest

from openjiuwen.core.runner.spawn.process_manager import SpawnedProcessHandle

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
