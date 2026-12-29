---
id: B_20261228_1730_jiuwenbox-gateway-idle-evict
title: 网关 idle 驱逐误删仍在使用的 jiuwenbox 共享沙箱
type: B
author: hanjiahui
author_email: hanjiahui5@huawei.com
modules:
  - sandbox
files:
  - openjiuwen/core/sys_operation/sandbox/gateway/gateway.py
  - openjiuwen/core/sys_operation/sandbox/gateway/sandbox_store.py
  - openjiuwen/core/sys_operation/config.py
  - tests/unit_tests/core/sys_operation/sandbox/test_gateway_idle_evict.py
designs: []
design_note: 无独立设计文档。修复方案已在 issue #8740 分析中确认：停止 AgentServer 网关对 jiuwenbox 的 idle 删除，空闲回收交给 Box reaper。
---

# 网关 idle 驱逐误删仍在使用的 jiuwenbox 共享沙箱

关联 issue：GitCode openJiuwen/jiuwenswarm#8740。

## 现象与影响

企业版 soak 中，同一 profile 共享的 jiuwenbox 沙箱仍在被会话使用时进入 `deleting`，后续文件操作返回 HTTP 409。AgentServer 日志可见 `deleted sandbox`，触发点是另一个隔离键首次创建沙箱。Box reaper 没有删除这两次失败对应的沙箱。

## 关联设计与当前契约

无独立 D。当前契约见 [S_01_gateway-idle-eviction](../../specs/sandbox/S_01_gateway-idle-eviction.md)。

## 根因与修复决策

`SandboxGateway._create_new_sandbox` 会先调用 `_evict_idle`。`_evict_idle` 用进程内 `last_used_ts` 扫描全部隔离键。provider cache 命中后不再走 `_get_endpoint`，`last_used_ts` 不再刷新。因此另一个隔离键新建沙箱时，仍在使用的 jiuwenbox 共享沙箱会被当成空闲并删除。

备选方案包括修正 `last_used_ts` 刷新、以及整表关闭网关 idle 驱逐。前者仍保留一套与 Box reaper 重复且更容易误判的删除路径；后者会停掉 aio 等没有 Box reaper 的类型的网关空闲删除。本次采用：仅跳过 jiuwenbox / jiuwenbox-conch 的网关 idle 删除，保留 store 记录，继续把 `idle_ttl_seconds` 下发给 Box reaper。本次不加 409 重试。

## 回归证据与适用范围

候选包含 `release_1228` 与 `develop_1228` 移植，环境为 Windows + Python 3.13。

- `python -m pytest tests/unit_tests/core/sys_operation/sandbox/test_gateway_idle_evict.py -q -o addopts=`：4 passed。覆盖另一隔离键新建时不删除过期 jiuwenbox / jiuwenbox-conch 记录，以及 aio 仍被驱逐。
- `python -m pytest tests/unit_tests/core/sys_operation/sandbox/test_sandbox_registry.py tests/unit_tests/core/sys_operation/sandbox/test_templateid_conflict.py -q -o addopts=`：10 passed。
- 在 `develop_1228` 上重跑上述 3 个文件：14 passed。

未在本次执行企业版 soak 复测，也未跑真实 jiuwenbox 服务上的 404 重建。重验条件：部署包含本改动的 AgentServer 后，用 #8740 同类并发场景确认使用中的共享沙箱不再被网关删除。

## 防错模式与资料同步

网关 idle 删除不得只依赖可能过期的本地 `last_used_ts` 去回收由服务端 reaper 管理的共享沙箱。已同步 `idle_ttl_seconds` 字段说明、sandbox_config 中英文 API 文档，以及 sandbox_store 的 `list_expired` 说明。

## 遗留与后续

- 企业版 soak 复测待做。
- HTTP 409 `deleting` 仍不自动重试。
