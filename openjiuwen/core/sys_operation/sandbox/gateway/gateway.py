# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import logging
import time
from typing import Any, AsyncIterator, Dict, List, Optional

from pydantic import BaseModel

from openjiuwen.core.sys_operation.sandbox.gateway.sandbox_store import (
    InMemorySandboxStore,
    SandboxRecord,
    SandboxStatus,
)
from openjiuwen.core.sys_operation.sandbox.sandbox_registry import SandboxRegistry
from openjiuwen.core.sys_operation.config import (
    SandboxGatewayConfig,
    GatewayConfig,
    GatewayInvokeRequest,
    SandboxCreateRequest,
)
from openjiuwen.core.common.exception.codes import StatusCode

logger = logging.getLogger(__name__)


def _compute_container_config_hash(config):
    """Compute hash of container-level configuration fields."""
    import hashlib
    import json
    if config is None:
        return "none"
    container_fields = {
        "image": getattr(config, "image", None),
        "env": dict(sorted((getattr(config, "env", None) or {}).items())),
        "volumes": sorted(getattr(config, "volumes", None) or []),
        "resource_limits": getattr(config, "resource_limits", None),
        "network": getattr(config, "network", None),
        "service_port": getattr(config, "service_port", None),
    }
    payload = json.dumps(container_fields, sort_keys=True, default=str)
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


class SandboxEndpoint(BaseModel):
    base_url: str
    sandbox_id: Optional[str] = None
    isolation_key: Optional[str] = None


class GatewayResponse(BaseModel):
    code: int
    message: str
    data: Optional[Any] = None


class SandboxGateway:
    _instance: Optional["SandboxGateway"] = None

    def __init__(
            self,
            config: Optional[GatewayConfig] = None,
    ) -> None:
        self._config = config or GatewayConfig()
        self._provider_cache: Dict[str, Any] = {}
        self._store = InMemorySandboxStore()

        self._register_builtin_launchers()

    @staticmethod
    def _register_builtin_launchers():
        """注册内置的launcher"""
        from openjiuwen.core.sys_operation.sandbox.launchers.pre_deployment_launcher import PreDeploymentLauncher

        SandboxRegistry.register_launcher("pre_deploy", PreDeploymentLauncher)

    @classmethod
    def get_instance(
            cls,
            config: Optional[GatewayConfig] = None,
    ) -> "SandboxGateway":
        if cls._instance is None:
            cls._instance = cls(config=config)
        return cls._instance

    # ── Full-chain routing: handle_request / handle_stream_request ──

    async def handle_request(
            self,
            config: SandboxGatewayConfig,
            request: GatewayInvokeRequest,
    ) -> GatewayResponse:
        """Resolve endpoint → select Provider → call method → return result."""
        try:
            provider = await self._get_or_create_provider(
                config=config, isolation_key=request.isolation_key, op_type=request.op_type,
            )
            handler = getattr(provider, request.method, None)
            if handler is None:
                return GatewayResponse(code=StatusCode.ERROR.code, message=f"Method '{request.method}' "
                                                                           f"not found on provider", data=None)
            result = await handler(**request.params)
            return GatewayResponse(code=StatusCode.SUCCESS.code, message=StatusCode.SUCCESS.errmsg, data=result)
        except Exception as e:
            return GatewayResponse(code=StatusCode.ERROR.code, message=str(e), data=None)

    async def handle_stream_request(
            self,
            config: SandboxGatewayConfig,
            request: GatewayInvokeRequest,
    ) -> AsyncIterator:
        """Resolve endpoint → select Provider → call streaming method → return async iterator."""
        provider = await self._get_or_create_provider(
            config=config, isolation_key=request.isolation_key, op_type=request.op_type,
        )
        handler = getattr(provider, request.method, None)
        if handler is None:
            raise AttributeError(f"Method '{request.method}' not found on provider")
        return handler(**request.params)

    async def _get_or_create_provider(
            self,
            config: SandboxGatewayConfig,
            isolation_key: Optional[str],
            op_type: str,
    ) -> Any:
        """Get a cached provider or create one by resolving the sandbox endpoint first.

        缓存命中也要与 ``SandboxRecord`` 生命周期同步（§4.7-1/2）：刷新
        ``last_used_ts`` 以免活跃沙箱被空闲回收误删，并探测存活；沙箱已死则
        失效该 key 的 provider 缓存、走 miss 路径重建，避免"缓存永久信任一个
        已销毁的沙箱 / 钉死旧 endpoint"。
        """
        cache_key = f"{isolation_key}:{op_type}"
        if cache_key in self._provider_cache:
            record = await self._store.get(isolation_key)
            if record is not None:
                try:
                    endpoint = await self._probe_record(isolation_key, record, time.time())
                except Exception as exc:  # noqa: BLE001
                    # 探活抛异常 ≠ 沙箱已死：check_status 是瞬时探测，网络抖动 /
                    # 载体短暂无响应都会抛。此时沿用已缓存 provider，真实调用
                    # 自会给出权威结果；传播出去会把瞬时探测故障放大成整条请求
                    # 失败（评审 #205582150）。KILLED/PAUSED 的失效/恢复分支
                    # 只在探测明确返回状态时才走。
                    logger.debug(
                        "sandbox probe failed, keep cached provider (key=%s): %s",
                        isolation_key,
                        exc,
                    )
                    return self._provider_cache[cache_key]
                if endpoint is not None:
                    return self._provider_cache[cache_key]
            # record 缺失或已死（_probe_record 内部已删除 record）→ 失效缓存后重建
            self._evict_provider_cache(isolation_key)

        endpoint = await self._get_endpoint(config=config, isolation_key=isolation_key)
        provider = SandboxRegistry.create_provider(
            sandbox_type=config.launcher_config.sandbox_type,
            operation_type=op_type,
            endpoint=endpoint,
            config=config,
        )
        self._provider_cache[cache_key] = provider
        return provider

    def _evict_provider_cache(self, isolation_key: str) -> None:
        """Remove all cached providers for a given isolation_key."""
        keys_to_remove = [k for k in self._provider_cache if k.startswith(f"{isolation_key}:")]
        for k in keys_to_remove:
            del self._provider_cache[k]

    # ── Legacy endpoint-only API (kept for backward compatibility) ──

    async def get_sandbox(
            self,
            request: SandboxCreateRequest,
    ) -> GatewayResponse:
        """Gateway only resolves and returns sandbox endpoint."""

        try:
            endpoint = await self._get_endpoint(config=request.config, isolation_key=request.isolation_key)
            return GatewayResponse(code=StatusCode.SUCCESS.code, message=StatusCode.SUCCESS.errmsg, data=endpoint)
        except Exception as e:
            return GatewayResponse(code=StatusCode.ERROR.code, message=str(e), data=None)

    async def release_sandbox(self, isolation_key: str, on_stop: str = "delete") -> GatewayResponse:
        self._evict_provider_cache(isolation_key)
        record = await self._store.hdel(isolation_key)
        if not record:
            return GatewayResponse(code=StatusCode.ERROR.code, message="Sandbox record not found", data=False)
        try:
            if on_stop == "keep":
                pass  # Do nothing, sandbox stays running (externally managed)
            elif on_stop == "pause":
                await self.pause_sandbox(record)
            else:
                await self.delete_sandbox(record, isolation_key=isolation_key)
            return GatewayResponse(code=StatusCode.SUCCESS.code, message=StatusCode.SUCCESS.errmsg, data=True)
        except Exception as e:
            return GatewayResponse(code=StatusCode.ERROR.code, message=str(e), data=False)

    async def release_all_sandboxes(self) -> GatewayResponse:
        """释放进程内全部沙箱（进程退出清理用）。

        逐个经 launcher 销毁（含插件载体），并清空 store 与 provider 缓存。
        与 ``release_sandbox`` 的区别是不依赖调用方逐个传 key——当前宿主退出
        清理绕过 launcher，插件载体收不到删除通知；本入口让"释放全部"统一走
        launcher 契约（§4.6-5 / §5.5-5）。删除失败不中断其余沙箱，汇总后返回。
        """
        records = await self._store.flushdb()
        self._provider_cache.clear()
        errors: List[str] = []
        for record in records:
            try:
                await self.delete_sandbox(
                    record,
                    isolation_key=(record.metadata or {}).get("isolation_key"),
                )
            except Exception as exc:  # noqa: BLE001
                key = (record.metadata or {}).get("isolation_key") or record.sandbox_id or record.base_url
                errors.append(f"{key}: {exc}")
        if errors:
            return GatewayResponse(
                code=StatusCode.ERROR.code,
                message=(
                    f"released {len(records) - len(errors)}/{len(records)} sandboxes; errors: {'; '.join(errors)}"
                ),
                data=None,
            )
        return GatewayResponse(
            code=StatusCode.SUCCESS.code,
            message=StatusCode.SUCCESS.errmsg,
            data=len(records),
        )

    async def pause_sandbox(self, record: SandboxRecord):
        launcher = SandboxRegistry.create_launcher(record.launcher_type)
        await launcher.pause(
            record.sandbox_id,
            base_url=record.base_url,
            isolation_key=(record.metadata or {}).get("isolation_key"),
            sandbox_type=record.sandbox_type,
        )

    async def delete_sandbox(
            self,
            record: SandboxRecord,
            isolation_key: Optional[str] = None,
    ) -> None:
        launcher = SandboxRegistry.create_launcher(record.launcher_type)
        resolved_isolation_key = isolation_key or (record.metadata or {}).get("isolation_key")
        await launcher.delete(
            record.sandbox_id or "",
            isolation_key=resolved_isolation_key,
            base_url=record.base_url,
            sandbox_type=record.sandbox_type,
        )

    async def _get_endpoint(
            self,
            config: SandboxGatewayConfig,
            isolation_key: Optional[str] = None,
    ) -> SandboxEndpoint:
        """解析该 isolation_key 的沙箱 endpoint：有 record 则刷新+探活，否则建新。

        与旧实现的关键区别：不再因 ``record.status == RUNNING`` 直接短路返回——
        那样会让 ``check_status`` 永不触发、死了的沙箱被缓存永久信任（§4.7-2）。
        """
        key = isolation_key
        now = time.time()

        record = await self._store.get(key)
        if record is None:
            # legacy get_sandbox() 路径不经过 _get_or_create_provider：record 没了
            # 但 provider 缓存可能还在，重建前必须失效，否则下次 invoke 会复用
            # 旧 endpoint 的 provider。
            self._evict_provider_cache(key)
            launched = await self._create_new_sandbox(key, now, config)
            return SandboxEndpoint(
                base_url=launched.base_url,
                sandbox_id=launched.sandbox_id,
                isolation_key=isolation_key,
            )

        endpoint = await self._probe_record(key, record, now)
        if endpoint is not None:
            return endpoint

        # record 已死（_probe_record 内部已删除）→ 重建；同样先失效 provider 缓存。
        self._evict_provider_cache(key)
        launched = await self._create_new_sandbox(key, now, config)
        return SandboxEndpoint(
            base_url=launched.base_url,
            sandbox_id=launched.sandbox_id,
            isolation_key=isolation_key,
        )

    async def _probe_record(
            self,
            key: str,
            record: SandboxRecord,
            now: float,
    ) -> Optional[SandboxEndpoint]:
        """刷新 ``last_used_ts`` 并探测已有沙箱存活。

        - RUNNING → 刷新时间戳并返回 endpoint；
        - PAUSED → 先 ``resume`` 再返回 endpoint；
        - 其它（KILLED 等）→ 删除 record 并返回 None（由调用方重建）。

        用 ``record.launcher_type`` 选 launcher，与 ``delete_sandbox`` 一致：
        载体由哪个 launcher 建的，就由它探活 / 恢复。``check_status`` /
        ``resume`` 均透传 ``base_url`` / ``isolation_key`` / ``sandbox_type``，
        以便 ``sandbox_id`` 为 None（契约 A）时插件仍能定位载体（§4.7-4）。
        """
        record.last_used_ts = now
        launcher = SandboxRegistry.create_launcher(record.launcher_type)
        real_status = await launcher.check_status(
            record.sandbox_id,
            base_url=record.base_url,
            isolation_key=key,
            sandbox_type=record.sandbox_type,
        )
        if real_status == SandboxStatus.PAUSED:
            await launcher.resume(
                record.sandbox_id,
                base_url=record.base_url,
                isolation_key=key,
                sandbox_type=record.sandbox_type,
            )
            real_status = SandboxStatus.RUNNING
        if real_status == SandboxStatus.RUNNING:
            record.status = SandboxStatus.RUNNING
            await self._store.set(key, record)
            return SandboxEndpoint(
                base_url=record.base_url,
                sandbox_id=record.sandbox_id,
                isolation_key=key,
            )
        await self._store.hdel(key)
        return None

    async def _create_new_sandbox(self, key: str, now: float, config: SandboxGatewayConfig):
        await self._evict_idle(now, config)

        launcher = SandboxRegistry.create_launcher(config.launcher_config.launcher_type)
        launched = await launcher.launch(
            config.launcher_config,
            timeout_seconds=config.timeout_seconds,
            isolation_key=key,
        )
        record = SandboxRecord(
            sandbox_id=launched.sandbox_id,
            base_url=launched.base_url,
            status=SandboxStatus.RUNNING,
            launcher_type=config.launcher_config.launcher_type,
            sandbox_type=config.launcher_config.sandbox_type,
            container_config_hash=_compute_container_config_hash(config.launcher_config),
            last_used_ts=now,
            metadata={
                "lifecycle_hook": config.launcher_config.extra_params.get("lifecycle_hook"),
                "isolation_key": key,
            },
        )
        await self._store.set(key, record)
        return launched

    async def _evict_idle(self, now: float, config: SandboxGatewayConfig) -> None:
        idle_ttl = getattr(config.launcher_config, "idle_ttl_seconds", None)
        if idle_ttl is None:
            return
        for record in await self._store.evict_expired(idle_ttl, now):
            launcher = SandboxRegistry.create_launcher(record.launcher_type)
            await launcher.delete(
                record.sandbox_id or "",
                base_url=record.base_url,
                isolation_key=(record.metadata or {}).get("isolation_key"),
                sandbox_type=record.sandbox_type,
            )
            # 同步失效该 key 的 provider 缓存（§4.7-3）：否则下次命中会复用
            # 一个已销毁沙箱的旧 endpoint。
            key = (record.metadata or {}).get("isolation_key")
            if key:
                self._evict_provider_cache(key)
