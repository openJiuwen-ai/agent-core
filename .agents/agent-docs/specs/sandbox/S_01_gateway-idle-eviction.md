---
id: S_01_gateway-idle-eviction
title: 沙箱网关空闲驱逐规约
type: S
author: hanjiahui
author_email: hanjiahui5@huawei.com
modules:
  - sandbox
files:
  - openjiuwen/core/sys_operation/sandbox/gateway/gateway.py
  - openjiuwen/core/sys_operation/sandbox/gateway/sandbox_store.py
  - openjiuwen/core/sys_operation/config.py
---

# 沙箱网关空闲驱逐规约

## 元信息

| 项 | 值 |
| --- | --- |
| 类型 | spec |
| 编号 / slug | S_01 / gateway-idle-eviction |
| 关联模块 | sandbox |
| 最近一次修订日期 | 2026-12-28 |
| 关联 feature | — |
| 设计依据 | 无独立设计；依据 GitCode issue #8740 已确认修复方案 |

本规约定义 `SandboxGateway` 在新建沙箱前如何处理空闲记录，以及 `idle_ttl_seconds` 对 jiuwenbox 与其它沙箱类型的不同含义。

## 1. 范围、术语与适用条件

### 1.1 责任范围

- **本规约管：** 进程内沙箱网关的 idle 扫描、是否删除远端沙箱、以及 store 记录是否保留。
- **本规约不管：** jiuwenbox Box reaper 的忙闲判定、session adapter 空闲回收、Runtime session TTL、显式 `release_sandbox` / `force_recreate` 删除。

### 1.2 术语与适用条件

- **idle_ttl_seconds：** `SandboxLauncherConfig` 上的空闲超时秒数。`None` 表示网关不做 idle 扫描。
- **jiuwenbox 类型：** `sandbox_type` 为 `jiuwenbox` 或 `jiuwenbox-conch`。
- **适用条件：** 仅当某隔离键首次创建沙箱、从而进入 `_create_new_sandbox` 时，网关才会扫描 idle 记录。

## 2. 数据结构与事实归属

| 对象 | 含义与作用域 | 事实权威 / 持有者 | 修改入口 |
| --- | --- | --- | --- |
| `SandboxRecord` | 某隔离键对应的网关沙箱记录，进程内 | `InMemorySandboxStore` | `_create_new_sandbox`、`release_sandbox`、非 jiuwenbox idle 驱逐 |
| `last_used_ts` | 网关记录的最近使用时间 | store 中的记录 | `_get_endpoint` 在未命中 provider cache 时更新 |
| Box `last_active_at` | jiuwenbox 侧最近活动时间 | jiuwenbox server | Box API 与 reaper |

## 3. 不变量

1. **I-1 jiuwenbox 网关不删：** 当 `idle_ttl_seconds` 有值时，`_evict_idle` 不得对 `sandbox_type` 为 `jiuwenbox` 或 `jiuwenbox-conch` 的记录调用 launcher.delete，也不得从 store 移除这些记录。
2. **I-2 其它类型仍驱逐：** 非 jiuwenbox 类型在 `(now - last_used_ts) > idle_ttl_seconds` 时，网关从 store 删除该记录并调用 launcher.delete。
3. **I-3 TTL 仍下发 Box：** jiuwenbox provider 继续把 `idle_ttl_seconds` / `idle_check_interval` 通过 `PUT /api/v1/timeout` 写到 Box 根 policy。空闲 jiuwenbox 沙箱由 Box reaper 回收。
4. **I-4 显式删除保留：** `release_sandbox` 与 `force_recreate_jiuwenbox_sandbox` 仍可删除 jiuwenbox 沙箱。

## 4. 接口契约

### 4.1 `_evict_idle`

- **入口与形态：** `SandboxGateway._evict_idle`，由 `_create_new_sandbox` 调用。
- **输入：** 当前时间与本次新建所用的 launcher config。
- **成功结果：** 无返回值。jiuwenbox 过期记录仍留在 store；其它过期记录被移除且远端删除被调用。
- **失败：** launcher.delete 的异常向上传播。

### 4.2 `list_expired`

- **入口与形态：** `AbstractSandboxStore.list_expired(idle_ttl_seconds, now)`。
- **成功结果：** 返回过期 `(key, record)` 列表，不修改 store。
- **与 `evict_expired` 的关系：** `evict_expired` 仍表示列出并移除全部过期记录。网关 idle 路径使用 `list_expired`，再按类型决定是否 `hdel`。

## 5. 状态与生命周期

1. 某隔离键首次需要沙箱时，网关先扫描 idle 记录。
2. jiuwenbox 过期记录保持 RUNNING 记录，后续同隔离键请求继续复用该记录。
3. Box reaper 删除真正空闲的 jiuwenbox 沙箱后，下一次操作走现有 sandbox-not-found 404 重建。

## 6. 适用限制与兼容性

- 网关 store 中的 jiuwenbox 记录会保留到显式释放或进程结束。真正占资源的沙箱由 Box reaper 回收。
- provider cache 命中时仍不刷新 `last_used_ts`。该字段不再驱动 jiuwenbox 删除。
- 本次不把 HTTP 409 `deleting` 纳入自动重试。

## 7. 关联规约与验证索引

- 回归：`tests/unit_tests/core/sys_operation/sandbox/test_gateway_idle_evict.py`
- 故障记录：`B_20261228_1730_jiuwenbox-gateway-idle-evict`
