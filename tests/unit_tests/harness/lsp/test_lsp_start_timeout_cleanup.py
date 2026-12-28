# coding: utf-8
"""Cancelling LSP startup must terminate the spawned server subprocess."""

from __future__ import annotations

import asyncio

import pytest

from openjiuwen.harness.lsp.core.client import LSPClient
from openjiuwen.harness.lsp.core.instance import LSPServerInstance
from openjiuwen.harness.lsp.core.manager import LSPServerManager, ServerInstanceKey
from openjiuwen.harness.lsp.core.types import LspServerState, ScopedLspServerConfig


class _FakeStream:
    def __init__(self):
        self.closed = False

    def close(self) -> None:
        self.closed = True

    def write(self, _data: bytes) -> None:
        return None

    async def drain(self) -> None:
        return None


class _FakeProcess:
    def __init__(self):
        self.returncode = None
        self.stdin = _FakeStream()
        self.stdout = _FakeStream()
        self.stderr = _FakeStream()
        self.terminated = False
        self.killed = False

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = -15

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9

    async def wait(self) -> int:
        return self.returncode if self.returncode is not None else 0


def _patch_hanging_start(monkeypatch):
    process = _FakeProcess()

    async def fake_create_subprocess_exec(*_args, **_kwargs):
        return process

    async def hanging_initialize(_self):
        await asyncio.Event().wait()

    async def failing_rpc(*_args, **_kwargs):
        raise RuntimeError("startup not complete")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create_subprocess_exec)
    monkeypatch.setattr(LSPClient, "initialize", hanging_initialize)
    monkeypatch.setattr(LSPClient, "_rpc_request", failing_rpc)
    monkeypatch.setattr(LSPClient, "_rpc_notification", failing_rpc)
    return process


def _config(timeout_ms: int = 20) -> ScopedLspServerConfig:
    return ScopedLspServerConfig(
        server_id="slow-lsp",
        command="fake-lsp",
        workspace_folder="/tmp/ws",
        startup_timeout=timeout_ms,
    )


@pytest.mark.asyncio
async def test_instance_start_cancellation_stops_client(monkeypatch):
    process = _patch_hanging_start(monkeypatch)
    instance = LSPServerInstance(config=_config())

    task = asyncio.create_task(instance.start())
    await asyncio.sleep(0.02)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert process.terminated or process.killed
    assert instance.state is LspServerState.ERROR
    assert instance._client is None


@pytest.mark.asyncio
async def test_manager_start_timeout_cleans_process_and_cache(monkeypatch):
    process = _patch_hanging_start(monkeypatch)
    manager = LSPServerManager()
    key = ServerInstanceKey(server_id="slow-lsp", root="/tmp/ws")

    result = await manager._start_server(key, _config())

    assert result is None
    assert process.terminated or process.killed
    assert key not in manager._instances
    assert key not in manager._spawning
