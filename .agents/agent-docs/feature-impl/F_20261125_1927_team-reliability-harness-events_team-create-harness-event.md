---
title: Team 成员 Harness 创建事件
slug: team-create-harness-event
type: F
status: implemented
author: zhanglongmin
author_email: zhanglongmin@huawei.com
created: 2026-11-25
updated: 2026-12-04
modules:
- openjiuwen/agent_teams
files:
- openjiuwen/agent_teams/extensions/events.py
- openjiuwen/agent_teams/extensions/models.py
- openjiuwen/agent_teams/extensions/matching.py
- openjiuwen/agent_teams/extensions/ops.py
- openjiuwen/agent_teams/external/cli_agent/spawn.py
- openjiuwen/agent_teams/spawn/external_cli_spawn.py
- openjiuwen/agent_teams/tools/team.py
designs: [D-20261125-1052-team-reliability-harness-events]
id: F_20261125_1927_team-create-harness-event
path_date: '2026-11-25'
path_topic: team-reliability-harness-events_team-create-harness-event
path_date_note: 原稿 .agents/agent-docs/features/F_20261125_1927_team-create-harness-event.md
  的原日期；固定 Git 来源见 migration_revision / migration_blob。
path_time: '19:27'
path_time_note: 保留原文件名中的分钟精度。
migration_previous_sources:
- migration_source: .agents/agent-docs/features/F_20261125_1927_team-create-harness-event.md
  migration_revision: 179dfeabd77309d2638b378fadb207d22ece03ac
  migration_blob: 475bb9a07d51660a0b8953d2ed2a6659ffa9e699
  migration_sha256: f4faa2664b78a23ef5e02efce43c150f7a29f371221b6f95d90e9f8ac1d1a1a7
- migration_source: .agents/agent-docs/features/F_20261125_1927_team-create-harness-event.md
  migration_revision: 2374bcfa3bd0fe608eeea38dfe1c965736b7231d
  migration_blob: 475bb9a07d51660a0b8953d2ed2a6659ffa9e699
  migration_sha256: f4faa2664b78a23ef5e02efce43c150f7a29f371221b6f95d90e9f8ac1d1a1a7
migration_source: .agents/agent-docs/features/F_20261125_1927_team-create-harness-event.md
migration_revision: 719e49cdb05c2bfa988c4ddcae158da2125cd54d
migration_blob: 475bb9a07d51660a0b8953d2ed2a6659ffa9e699
migration_sha256: f4faa2664b78a23ef5e02efce43c150f7a29f371221b6f95d90e9f8ac1d1a1a7
---

# Team 成员 Harness 创建事件（F_20261125_1927）

- 日期：2026-11-25
- 设计：[D-20261125-1052-team-reliability-harness-events](../designs/archive/D_20261125_1052_team-reliability-harness-events/design.md)
- 需求来源：插件以扩展形式供给新 Agent 种类缺少声明式入口——进程级 provider 注册不经扩展框架的 Handler 生命周期管理（卸载 / 重载后名字残留），spec 声明的插件名字也无事件可挂

## 背景

Team 扩展机制（[F_100](F_20261024_team-extension-mechanism_team-extension-wiring.md)）已交付事件订阅、协作规则改写与 Ops 查询；
可靠性检测器构建见 [F_20261125_1727](F_20261125_1727_team-reliability-harness-events_team-build-reliability-event.md)。插件供给新
Agent 种类缺少声明式入口（见需求来源）。本特性提供 `team.create_harness`：spec 声明
且无已知后端的名字经该事件由插件 Handler 供给实例；SDK / adapter / 注册 provider
三类已知后端均不经事件、本地构造为唯一路径（理由见拒绝的方案）。

## 落地内容

### 事件契约（`extensions/`）

- **`team.create_harness`**：插件来源成员（spec 声明、无已知后端的名字）创建时触发
  一次。Pattern 三字段（provider / team_name / member_name）；provider 无枚举域——
  插件名字开放。
- **Input** `TeamHarnessCreateInput`：`config` 为通用创建键集（cwd / env /
  inherit_process_env / skills / skill_conflict，配置时含 cli_path /
  system_prompt_mode）；无 model 键（无 provider 可映射，spec 模型池不自动映射）。
  `env` 只载宿主声明环境（team join 描述符 + spec `extra_env` + home），
  **不载继承的进程环境**——进程内 handler 需要时可自读 `os.environ`，事件面
  不经此泄漏凭证。团队身份、宿主权限、会话、凭证与 checkpoint 不进入该映射。
- **Output** `TeamHarnessCreateOutput`：Handler 供给的未启动实例，经校验后由成员
  装配链接管（Team 继续持有身份、工具接线、启动、恢复与停止）；实例必须暴露
  `card`（装配链挂载团队 MCP 前检查）。
- **CORE**：链尾即"无供给"的显式失败（无 creator 概念）——插件缺失 / 未加载 /
  已卸载都落在这里。

### 插件供给路径（extension 来源）

`build_cli_runtime` 按 `cli_agent` 名字**四级解析**：claude / codex（SDK 分支）→
adapter → 已注册 provider → **spec 已声明但无已知后端的插件名字**。前三类不经事件、
本地构造为唯一路径；唯插件名字触发 `team.create_harness`：

- 匹配的 Handler 直接返回未启动实例；无 bus 宿主上创建明确失败（不静默回退）；
  无 Handler 命中 / 插件已卸载（Handler 随包回滚）→ 链尾显式失败。
  `_build_provider_member_runtime` 装配链全复用（身份、Session、团队工具 stdio
  MCP、启动 / 恢复 / 停止）。
- **卸载与存量成员**：卸载只摘"未来创建"的供给——已创建成员持有 harness 实例、
  stdio MCP 子进程与 checkpoint（均为 runtime 级），后续轮次不回插件解析、继续
  运行；任何重建路径（冷恢复 / ERROR 恢复 / DORMANT 唤醒）重跑解析链、同样
  明确失败（成员进 ERROR，leader 收到失败通知，团队继续）。
- **名字优先级**：注册表永远优先于插件 Handler——插件使用命名空间名（如
  `acme.my_agent`）；成员准入不再预拒未知已声明名字（`tools/team.py` 删除
  `is_known_backend` 门），失败移至创建期、错误信息指名该名字未命中任何后端与
  Handler。
- 插件开发者契约：spec 声明名字 + 一个 `team.create_harness` Handler——无注册面、
  无 spec 判别字段；实例须暴露 `card`；spec 模型池不自动映射（无
  `ModelConfigProvider` 挂点），插件自管模型。

### 接入（`external/cli_agent/spawn.py`）

`build_cli_runtime` 新增 `extension_bus` 参数，在 **config 组装与 harness 构造之间**挂链：

| 分支 | 接入方式 |
| --- | --- |
| 插件名字（spec 声明、无已知后端） | **唯一进链分支**——Handler 供给未启动实例；无 Handler 明确失败 |
| 三方 provider | 不经链——本地直构（`resolve_provider().create` 唯一路径；创建治理见拒绝的方案与遗留） |
| Claude / Codex SDK | 不经链——本地全量构造保持唯一路径，静态声明参数（ssh / 模型 / skills / buffer / turn 超时）不开第二条部分配置通道 |
| adapter 子进程 CLI | 跳过——子进程型 CLI 无创建配置面 |

`_build_provider_member_runtime` 加 `harness_override` 参数：插件路径的供给产物经此
注入（provider / SDK 路径不传，本地构造为唯一路径，本地构造与 `_member_model_config`
惰性执行）。调用方（`external_cli_spawn`）从 `spec.build_context` 取 bus 传入。

### 链上语义

- **供给**：Handler 返回未启动实例（不调 `next_handler` 直接返回）。
- **改写**：治理 Handler 在调 `next_handler` 前改写 `input.config` 的值——改写后的
  mapping 到达后续供给 Handler（两个 Handler 组合）。改写面 = mapping 键（改值或
  加键都进 mapping，由供给 Handler 消费）。
- **失败**：链返回非法输出 / 实例缺 card 报 `AGENT_TEAM_STATE_INVALID`（构建入口
  校验）；链落 CORE（无供给）显式失败；handler 抛错沿用框架隔离语义（跳过、链落
  CORE——同样是无供给失败）。恢复约束沿用现状（`ExternalHarnessMemberRuntime` 的
  resume 逻辑不经本事件）。

## 拒绝的方案

- **把私有构建函数改成 async 并在函数内挂链**——`build_sdk_member_runtime` 被
  多处同步调用，改签名波及面大；在 async 的 `build_cli_runtime` 层挂链、经
  `harness_override` 注入产物是等效且最小的改法。
- **挂 `create_harness(manifest, ...)` manifest 工厂**——设计校准确认成员创建的收敛
  入口是 `build_cli_runtime` 的分支直构，manifest 工厂服务 template / 宿主体系。
- **Claude / Codex SDK 分支接链**——CORE 产物会替换本地全量构造，接 bus 即静默丢失
  ssh_transport / external_model_config / skills / buffer / turn 超时等静态声明参数
  （"无 bus 行为零变化"被破）；这些参数的宿主控制本就在 spec 静态声明面，为它们开
  插件通道与"启动知识静态预置"哲学相抵。SDK 成员不经链、本地构造保持唯一路径；
  需要调整 claude/codex 创建配置时扩 spec 字段而非事件。
- **provider 分支接链（创建治理）**——注册 provider 成员的改写 / 替换 / 观察无现实
  需求方（provider 作者控制 `create`、宿主控制 spec、模型走 `ModelConfigProvider`）；
  且 SDK 成员本就不在链上，"统一治理"从未完整成立。收窄为插件供给单一职责；
  需要时以加法接入并恢复 CORE creator 概念。
- **为插件 Agent 新增注册薄入口**（`register_team_harness_provider` 委托进程级
  `register_harness_provider`）——注册绕过扩展框架的 registrar 声明跟踪：插件加载
  失败中途、卸载、重载都留下脏名字，"卸载后再建明确失败"做不到；且与既有扩展模型
  （Handler / Ops 声明式、生命周期跟随包）不协调。插件供给改经事件本身。
- **拆"Provider 解析"事件**（插件返回能力声明 + 创建函数，Team 封装成 provider 再进
  create 链）——"保留 provider 体系"与"要求新 Agent 先解析成 provider"是两个要求；
  后者只有需要在创建前取得 provider 能力声明与配置映射时才成立。当前目标（插件供给
  自己的 Agent）用实例供给即足；将来真需要时以加法在解析梯上加一级，不破坏既有
  Handler 契约。
- **spec 加 `harness_source` 判别字段**——`cli_agent` 名字本就由运行期解析梯推导来源
  （SDK / adapter / provider），再加声明式判别字段是并行通道；只有"同一名字强制走
  插件而非注册 provider"的钉死场景才需要，当前不存在。

## 验证基线

- `tests/unit_tests/agent_teams/extensions/test_create_harness.py`（6 用例）：供给
  成功、无 Handler 显式失败、改写 + 供给组合、无 card 拒绝、provider Pattern
  作用域、无 bus 显式失败。
- `tests/unit_tests/agent_teams/external/test_external_cli_spawn.py` 新增 5 用例：插件
  供给全链（runtime / config / MCP 挂载）、无 bus 显式失败、无 Handler 失败、
  Handler 移除（卸载模拟）后失败、backend 专属参数拒绝。
- `test_external_backend.py`：声明未知名字改为注册成功（准入推迟）。
- 全量回归：`extensions/ + ops_build_handlers/ + reliability/ + external/`
  524 passed, 2 xfailed。

## 已知遗留

- **adapter 子进程 CLI（gemini / openclaw / hermes）不经事件**：无创建配置面；
  有真实需求时为其定义 mapping 白名单再接入。
- **swarmflow worker 路径（`build_cli_workflow_runtime`）未接链**：worker 构建与成员
  构建分属不同调用点；成员路径先行，worker 路径需要时同款挂载。
- **注册 provider 成员的创建治理未接入**：provider 分支不经链（本地直构唯一路径）；
  改写 / 替换 / 观察需要时以加法接入（provider 分支挂链 + 恢复 CORE creator 概念）。
- **供给实例的校验深度**：当前为输出类型 + card 存在性校验；能力 / 恢复兼容性校验
  未实现，需要时补齐。
- **插件来源成员无模型映射**：spec 模型池不自动映射（无 `ModelConfigProvider`
  挂点），插件自管模型；将来拆解析事件时才有挂点。
