# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Gateway idle eviction must skip jiuwenbox sandboxes and keep other types."""

import time
from typing import Any, Dict, List, Optional

import pytest

from openjiuwen.core.sys_operation.config import PreDeployLauncherConfig, SandboxGatewayConfig
from openjiuwen.core.sys_operation.sandbox.gateway.gateway import SandboxGateway
from openjiuwen.core.sys_operation.sandbox.gateway.sandbox_store import SandboxRecord, SandboxStatus
from openjiuwen.core.sys_operation.sandbox.launchers.base import LaunchedSandbox
from openjiuwen.core.sys_operation.sandbox.sandbox_registry import SandboxRegistry


class _RecordingLauncher:
    def __init__(self) -> None:
        self.deleted: List[Dict[str, Any]] = []
        self.launched_keys: List[Optional[str]] = []

    async def launch(self, config, timeout_seconds, isolation_key=None) -> LaunchedSandbox:
        self.launched_keys.append(isolation_key)
        return LaunchedSandbox(base_url=config.base_url, sandbox_id=f"new-{isolation_key}")

    async def delete(self, sandbox_id: str, **kwargs) -> None:
        self.deleted.append({"sandbox_id": sandbox_id, **kwargs})


def _record(
        *,
        isolation_key: str,
        sandbox_type: str,
        last_used_ts: float,
        sandbox_id: str,
) -> SandboxRecord:
    return SandboxRecord(
        sandbox_id=sandbox_id,
        base_url="http://sandbox.example",
        status=SandboxStatus.RUNNING,
        launcher_type="pre_deploy",
        sandbox_type=sandbox_type,
        container_config_hash="hash",
        last_used_ts=last_used_ts,
        metadata={"isolation_key": isolation_key},
    )


def _gateway_config(sandbox_type: str, idle_ttl_seconds: Optional[int]) -> SandboxGatewayConfig:
    return SandboxGatewayConfig(
        launcher_config=PreDeployLauncherConfig(
            base_url="http://sandbox.example",
            sandbox_type=sandbox_type,
            idle_ttl_seconds=idle_ttl_seconds,
        ),
        timeout_seconds=30,
    )


@pytest.fixture
def gateway_and_launcher(monkeypatch):
    launcher = _RecordingLauncher()
    monkeypatch.setattr(SandboxRegistry, "create_launcher", classmethod(lambda cls, _launcher_type: launcher))
    gateway = SandboxGateway()
    return gateway, launcher


@pytest.mark.asyncio
async def test_creating_another_isolation_key_does_not_delete_expired_jiuwenbox(gateway_and_launcher):
    gateway, launcher = gateway_and_launcher
    now = time.time()
    await gateway._store.set(
        "profile-a",
        _record(isolation_key="profile-a", sandbox_type="jiuwenbox", last_used_ts=now - 10, sandbox_id="box-a"),
    )

    await gateway._create_new_sandbox("profile-b", now, _gateway_config("jiuwenbox", idle_ttl_seconds=1))

    kept = await gateway._store.get("profile-a")
    assert kept is not None
    assert kept.sandbox_id == "box-a"
    assert launcher.deleted == []
    assert await gateway._store.get("profile-b") is not None


@pytest.mark.asyncio
async def test_creating_another_isolation_key_does_not_delete_expired_jiuwenbox_conch(gateway_and_launcher):
    gateway, launcher = gateway_and_launcher
    now = time.time()
    await gateway._store.set(
        "profile-a",
        _record(
            isolation_key="profile-a",
            sandbox_type="jiuwenbox-conch",
            last_used_ts=now - 10,
            sandbox_id="conch-a",
        ),
    )

    await gateway._create_new_sandbox("profile-b", now, _gateway_config("jiuwenbox", idle_ttl_seconds=1))

    kept = await gateway._store.get("profile-a")
    assert kept is not None
    assert kept.sandbox_id == "conch-a"
    assert launcher.deleted == []


@pytest.mark.asyncio
async def test_non_jiuwenbox_idle_sandbox_is_still_evicted(gateway_and_launcher):
    gateway, launcher = gateway_and_launcher
    now = time.time()
    await gateway._store.set(
        "aio-old",
        _record(isolation_key="aio-old", sandbox_type="aio", last_used_ts=now - 10, sandbox_id="aio-1"),
    )

    await gateway._create_new_sandbox("aio-new", now, _gateway_config("aio", idle_ttl_seconds=1))

    assert await gateway._store.get("aio-old") is None
    assert launcher.deleted == [
        {
            "sandbox_id": "aio-1",
            "base_url": "http://sandbox.example",
            "isolation_key": "aio-old",
            "sandbox_type": "aio",
        }
    ]


@pytest.mark.asyncio
async def test_mixed_store_evicts_only_non_jiuwenbox(gateway_and_launcher):
    gateway, launcher = gateway_and_launcher
    now = time.time()
    await gateway._store.set(
        "profile-a",
        _record(isolation_key="profile-a", sandbox_type="jiuwenbox", last_used_ts=now - 10, sandbox_id="box-a"),
    )
    await gateway._store.set(
        "aio-old",
        _record(isolation_key="aio-old", sandbox_type="aio", last_used_ts=now - 10, sandbox_id="aio-1"),
    )

    await gateway._create_new_sandbox("profile-b", now, _gateway_config("jiuwenbox", idle_ttl_seconds=1))

    kept = await gateway._store.get("profile-a")
    assert kept is not None
    assert kept.sandbox_id == "box-a"
    assert await gateway._store.get("aio-old") is None
    assert [item["sandbox_id"] for item in launcher.deleted] == ["aio-1"]
