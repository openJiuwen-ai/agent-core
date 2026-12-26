# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""A startup timeout must not leak the already-spawned LSP subprocess."""
import asyncio
from dataclasses import dataclass, field

import pytest

from openjiuwen.harness.lsp.core.client import LSPClient
from openjiuwen.harness.lsp.core.manager import LSPServerManager, ServerInstanceKey
from openjiuwen.harness.lsp.core.types import ScopedLspServerConfig


class _BrokenPipe:
    def write(self, *_args):
        raise OSError("pipe closed")

    def close(self):
        pass

    async def drain(self):
        pass


class _FakeProcess:
    """Enough of asyncio.subprocess.Process for LSPClient.stop() bookkeeping."""

    def __init__(self) -> None:
        self.terminated = False
        self.killed = False
        self.returncode = None
        self.stdin = _BrokenPipe()
        self.stdout = _BrokenPipe()
        self.stderr = _BrokenPipe()

    def terminate(self) -> None:
        self.terminated = True

    def kill(self) -> None:
        self.killed = True

    async def wait(self) -> int:
        return 0


def _manager() -> LSPServerManager:
    manager = LSPServerManager.__new__(LSPServerManager)
    manager._configs = {}
    manager._instances = {}
    manager._spawning = {}
    manager._extension_map = {}
    manager._workspace_root = ""
    return manager


@pytest.mark.asyncio
async def test_startup_timeout_terminates_the_spawned_process(monkeypatch, tmp_path) -> None:
    manager = _manager()
    process = _FakeProcess()

    async def fake_exec(*_args, **_kwargs):
        return process

    async def hanging_initialize(self):
        await asyncio.sleep(3600)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(LSPClient, "initialize", hanging_initialize)

    config = ScopedLspServerConfig(
        server_id="pylsp",
        command="no-such-lsp-server",
        workspace_folder=str(tmp_path),
        startup_timeout=300,
    )
    key = ServerInstanceKey("pylsp", str(tmp_path))

    assert await manager._start_server(key, config) is None
    assert process.terminated or process.killed, "the spawned LSP subprocess was never stopped"
    assert key not in manager._instances and key not in manager._spawning
