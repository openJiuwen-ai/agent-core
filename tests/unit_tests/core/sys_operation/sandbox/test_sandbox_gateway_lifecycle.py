# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""SandboxGateway 缓存 / 生命周期同步修复（§4.7）与 release_all 入口的单元测试。

覆盖四个缺陷修复：
1. 缓存命中刷新 ``last_used_ts``（活跃沙箱不被空闲回收误删）；
2. 缓存命中探测存活，沙箱死了则失效 provider 缓存并重建；
3. ``_evict_idle`` 驱逐时同步失效 provider 缓存；
4. ``check_status`` / ``pause`` / ``resume`` 透传 ``base_url`` / ``isolation_key``
   等 kwargs，供 ``sandbox_id=None``（契约 A）时定位载体。
以及 ``release_all_sandboxes`` 释放全部入口。
"""

import pytest

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.sys_operation.config import (
    GatewayInvokeRequest,
    SandboxCreateRequest,
    SandboxGatewayConfig,
    SandboxLauncherConfig,
)
from openjiuwen.core.sys_operation.sandbox.gateway.gateway import (
    GatewayResponse,
    SandboxGateway,
)
from openjiuwen.core.sys_operation.sandbox.gateway.sandbox_store import SandboxStatus
from openjiuwen.core.sys_operation.sandbox.launchers.base import (
    LaunchedSandbox,
    SandboxLauncher,
)
from openjiuwen.core.sys_operation.sandbox.sandbox_registry import SandboxRegistry

_LAUNCHER = "_test_lifecycle_launcher"
_PROVIDER = "_test_lifecycle_provider"


class _RecordingLauncher(SandboxLauncher):
    """Fake launcher：类级记录调用，返回可配置的状态与固定 base_url。"""

    launch_calls: list = []
    check_status_calls: list = []
    pause_calls: list = []
    resume_calls: list = []
    delete_calls: list = []
    status: SandboxStatus = SandboxStatus.RUNNING
    launch_result = LaunchedSandbox(base_url="http://fake:1234", sandbox_id=None)

    @classmethod
    def reset(cls):
        cls.launch_calls = []
        cls.check_status_calls = []
        cls.pause_calls = []
        cls.resume_calls = []
        cls.delete_calls = []
        cls.status = SandboxStatus.RUNNING

    async def launch(self, config, timeout_seconds, isolation_key=None):
        type(self).launch_calls.append(isolation_key)
        return type(self).launch_result

    async def check_status(self, sandbox_id, **kwargs):
        type(self).check_status_calls.append(kwargs)
        return type(self).status

    async def pause(self, sandbox_id, **kwargs):
        type(self).pause_calls.append(kwargs)

    async def resume(self, sandbox_id, **kwargs):
        type(self).resume_calls.append(kwargs)

    async def delete(self, sandbox_id, **kwargs):
        type(self).delete_calls.append(kwargs)


class _RecordingProvider:
    def __init__(self, endpoint, config=None):
        self.endpoint = endpoint
        self.config = config

    async def execute_cmd(self, **kwargs):
        return {"ok": True}


@pytest.fixture(autouse=True)
def _register_fakes():
    _RecordingLauncher.reset()
    SandboxRegistry.register_launcher(_LAUNCHER, _RecordingLauncher)
    SandboxRegistry.register_provider(_PROVIDER, "shell", _RecordingProvider)
    try:
        yield
    finally:
        SandboxRegistry.unregister_launcher(_LAUNCHER)
        SandboxRegistry.unregister_provider(_PROVIDER, "shell")


def _config(**launcher_overrides) -> SandboxGatewayConfig:
    return SandboxGatewayConfig(
        launcher_config=SandboxLauncherConfig(
            launcher_type=_LAUNCHER,
            sandbox_type=_PROVIDER,
            **launcher_overrides,
        ),
    )


@pytest.mark.asyncio
async def test_cache_hit_refreshes_last_used_ts():
    gateway = SandboxGateway()
    config = _config(idle_ttl_seconds=30)

    first = await gateway._get_or_create_provider(config, isolation_key="k1", op_type="shell")
    # 人为把 last_used_ts 拨回很久以前，模拟"被误判为空闲"的前置状态。
    record = await gateway._store.get("k1")
    record.last_used_ts = 0
    await gateway._store.set("k1", record)

    second = await gateway._get_or_create_provider(config, isolation_key="k1", op_type="shell")

    assert second is first  # 命中缓存，同一 provider 实例
    assert len(_RecordingLauncher.launch_calls) == 1  # 未重建
    refreshed = await gateway._store.get("k1")
    assert refreshed.last_used_ts > 0  # §4.7-1：last_used_ts 被刷新


@pytest.mark.asyncio
async def test_cache_hit_rebuilds_when_dead():
    gateway = SandboxGateway()
    config = _config()

    first = await gateway._get_or_create_provider(config, isolation_key="k1", op_type="shell")
    assert len(_RecordingLauncher.launch_calls) == 1

    _RecordingLauncher.status = SandboxStatus.KILLED
    second = await gateway._get_or_create_provider(config, isolation_key="k1", op_type="shell")

    assert second is not first  # §4.7-2：死了就换新 provider
    assert len(_RecordingLauncher.launch_calls) == 2  # 重建了一次
    # §4.7-4：check_status 收到 base_url / isolation_key，契约 A 下可定位载体。
    assert _RecordingLauncher.check_status_calls
    assert _RecordingLauncher.check_status_calls[0]["base_url"] == "http://fake:1234"
    assert _RecordingLauncher.check_status_calls[0]["isolation_key"] == "k1"


@pytest.mark.asyncio
async def test_cache_hit_resumes_when_paused():
    gateway = SandboxGateway()
    config = _config()

    await gateway._get_or_create_provider(config, isolation_key="k1", op_type="shell")
    _RecordingLauncher.status = SandboxStatus.PAUSED
    await gateway._get_or_create_provider(config, isolation_key="k1", op_type="shell")

    assert len(_RecordingLauncher.resume_calls) == 1
    assert _RecordingLauncher.resume_calls[0]["isolation_key"] == "k1"
    assert _RecordingLauncher.resume_calls[0]["base_url"] == "http://fake:1234"
    assert len(_RecordingLauncher.launch_calls) == 1  # resume 而非重建


@pytest.mark.asyncio
async def test_cache_hit_probe_failure_keeps_cached_provider(monkeypatch):
    """缓存命中时探活抛异常（瞬时故障）≠ 沙箱已死：沿用已缓存 provider，
    不失效、不重建，请求仍成功（评审 #205582150 回归——修复前异常沿
    handle_request 传播，缓存 provider 明明可用整条请求却失败）。"""
    gateway = SandboxGateway()
    config = _config()

    first = await gateway._get_or_create_provider(config, isolation_key="k1", op_type="shell")
    assert len(_RecordingLauncher.launch_calls) == 1

    async def _probe_blip(sandbox_id, **kwargs):
        raise RuntimeError("probe transport blip")

    monkeypatch.setattr(_RecordingLauncher, "check_status", _probe_blip)

    second = await gateway._get_or_create_provider(config, isolation_key="k1", op_type="shell")

    assert second is first  # 沿用缓存 provider
    assert len(_RecordingLauncher.launch_calls) == 1  # 不重建
    assert "k1:shell" in gateway._provider_cache  # 不失效

    request = GatewayInvokeRequest(
        op_type="shell", method="execute_cmd", params={}, isolation_key="k1",
    )
    resp = await gateway.handle_request(config, request)
    assert resp.code == StatusCode.SUCCESS.code


@pytest.mark.asyncio
async def test_evict_idle_clears_provider_cache():
    gateway = SandboxGateway()
    config = _config(idle_ttl_seconds=30)

    await gateway._get_or_create_provider(config, isolation_key="keyA", op_type="shell")
    assert "keyA:shell" in gateway._provider_cache

    rec_a = await gateway._store.get("keyA")
    rec_a.last_used_ts = 0
    await gateway._store.set("keyA", rec_a)

    # 建另一个 key 触发 _evict_idle，驱逐已过期的 keyA。
    await gateway._get_or_create_provider(config, isolation_key="keyB", op_type="shell")

    assert "keyA:shell" not in gateway._provider_cache  # §4.7-3：缓存同步失效
    assert "keyB:shell" in gateway._provider_cache
    assert any(kw.get("isolation_key") == "keyA" for kw in _RecordingLauncher.delete_calls)


@pytest.mark.asyncio
async def test_release_all_deletes_every_sandbox_via_launcher():
    gateway = SandboxGateway()
    config = _config()

    await gateway._get_or_create_provider(config, isolation_key="k1", op_type="shell")
    await gateway._get_or_create_provider(config, isolation_key="k2", op_type="shell")
    assert len(gateway._store._records) == 2

    resp = await gateway.release_all_sandboxes()

    assert resp.code == StatusCode.SUCCESS.code
    assert resp.data == 2
    assert gateway._store._records == {}
    assert gateway._provider_cache == {}
    assert sorted(kw.get("isolation_key") for kw in _RecordingLauncher.delete_calls) == ["k1", "k2"]


@pytest.mark.asyncio
async def test_pause_sandbox_receives_kwargs():
    gateway = SandboxGateway()
    config = _config()

    await gateway._get_or_create_provider(config, isolation_key="k1", op_type="shell")
    resp = await gateway.release_sandbox("k1", on_stop="pause")

    assert resp.code == StatusCode.SUCCESS.code
    assert len(_RecordingLauncher.pause_calls) == 1
    assert _RecordingLauncher.pause_calls[0]["isolation_key"] == "k1"
    assert _RecordingLauncher.pause_calls[0]["base_url"] == "http://fake:1234"


@pytest.mark.asyncio
async def test_legacy_get_sandbox_rebuild_evicts_provider_cache():
    """§4.7-3 补漏：legacy endpoint-only API 触发重建时必须失效 provider 缓存。"""
    gateway = SandboxGateway()
    config = _config()

    await gateway._get_or_create_provider(config, isolation_key="k1", op_type="shell")
    assert "k1:shell" in gateway._provider_cache

    _RecordingLauncher.status = SandboxStatus.KILLED
    resp = await gateway.get_sandbox(SandboxCreateRequest(isolation_key="k1", config=config))

    assert resp.code == StatusCode.SUCCESS.code
    assert len(_RecordingLauncher.launch_calls) == 2  # 触发了一次重建
    assert "k1:shell" not in gateway._provider_cache


@pytest.mark.asyncio
async def test_legacy_get_sandbox_missing_record_evicts_provider_cache():
    """record 被外部删除后 legacy API 重建，同样不能留下旧 provider 缓存。"""
    gateway = SandboxGateway()
    config = _config()

    await gateway._get_or_create_provider(config, isolation_key="k1", op_type="shell")
    await gateway._store.hdel("k1")
    assert "k1:shell" in gateway._provider_cache

    resp = await gateway.get_sandbox(SandboxCreateRequest(isolation_key="k1", config=config))

    assert resp.code == StatusCode.SUCCESS.code
    assert "k1:shell" not in gateway._provider_cache


# ---------------------------------------------------------------------------
# SESSION 作用域 isolation key 动态解析（会话级隔离修复）
# ---------------------------------------------------------------------------


class _CapturingGateway:
    """捕获 handle_request 收到的 isolation_key，返回固定成功响应。"""

    def __init__(self):
        self.captured: list = []

    async def handle_request(self, config, request):
        self.captured.append(request.isolation_key)
        return GatewayResponse(code=StatusCode.SUCCESS.code, message="ok", data={"ok": True})


@pytest.fixture()
def _session_id_guard():
    """测试结束后把 session ContextVar 复位，避免污染同进程其它用例。"""
    from openjiuwen.core.common.logging.utils import set_session_id

    yield
    set_session_id("default_trace_id")


@pytest.mark.asyncio
async def test_client_resolves_session_key_per_invoke(_session_id_guard):
    """SESSION 作用域：同一 client（对应被多会话复用的 SysOperation）每次
    invoke 都按当前 session_id ContextVar 解析 isolation key，不得钉死在
    创建时首个会话的 key 上（否则后续会话全部共享同一沙箱）。"""
    from openjiuwen.core.common.logging.utils import set_session_id
    from openjiuwen.core.sys_operation.sandbox.gateway.gateway_client import (
        SandboxGatewayClient,
    )
    from openjiuwen.core.sys_operation.sandbox.sandbox_mixin import (
        _resolve_isolation_key_template,
    )

    template = "session_e2b_jiuwenbox_{session_id}"
    gateway = _CapturingGateway()
    client = SandboxGatewayClient(
        config=_config(),
        gateway=gateway,
        isolation_key_resolver=lambda: _resolve_isolation_key_template(template),
    )

    set_session_id("sess_A")
    await client.invoke("shell", "execute_cmd")
    set_session_id("sess_B")
    await client.invoke("shell", "execute_cmd")

    assert gateway.captured == [
        "session_e2b_jiuwenbox_sess_A",
        "session_e2b_jiuwenbox_sess_B",
    ]


@pytest.mark.asyncio
async def test_client_fixed_key_still_supported(_session_id_guard):
    """直传 isolation_key（resolver 为 None）的旧用法保持固定 key 行为不变。"""
    from openjiuwen.core.sys_operation.sandbox.gateway.gateway_client import (
        SandboxGatewayClient,
    )

    gateway = _CapturingGateway()
    client = SandboxGatewayClient(
        config=_config(),
        isolation_key="k_fixed",
        gateway=gateway,
    )

    await client.invoke("shell", "execute_cmd")
    await client.invoke("shell", "execute_cmd")

    assert gateway.captured == ["k_fixed", "k_fixed"]


@pytest.mark.asyncio
async def test_mixin_client_key_follows_session_contextvar(_session_id_guard, monkeypatch):
    """mixin 装配的 client 使用 resolver：同一 SysOperation 在两个会话的
    ContextVar 下 invoke，发出的 isolation key 不同（会话级分槽的前提）。"""
    from openjiuwen.core.common.logging.utils import set_session_id
    from openjiuwen.core.sys_operation.sandbox.gateway.gateway import SandboxGateway
    from openjiuwen.core.sys_operation.sandbox.run_config import SandboxRunConfig
    from openjiuwen.core.sys_operation.sandbox.sandbox_mixin import BaseSandboxMixin

    template = "session_e2b_jiuwenbox_{session_id}"
    gateway = _CapturingGateway()
    monkeypatch.setattr(SandboxGateway, "get_instance", classmethod(lambda cls: gateway))

    mixin = BaseSandboxMixin()
    mixin._init_client_context(
        SandboxRunConfig(config=_config(), isolation_key_template=template),
        "shell",
    )

    set_session_id("sess_A")
    client_a = await mixin._get_gateway_client()
    await mixin.invoke("execute_cmd")
    set_session_id("sess_B")
    client_b = await mixin._get_gateway_client()
    await mixin.invoke("execute_cmd")

    assert client_a is client_b  # client 实例复用（不因会话切换重建）
    assert gateway.captured == [
        "session_e2b_jiuwenbox_sess_A",
        "session_e2b_jiuwenbox_sess_B",
    ]
