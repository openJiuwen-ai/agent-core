---
title: Team 可靠性检测器构建事件
slug: team-build-reliability-event
type: F
status: implemented
author: zhanglongmin
author_email: zhanglongmin@huawei.com
created: 2026-11-25
updated: 2026-11-25
modules:
- openjiuwen/agent_teams
files:
- openjiuwen/agent_teams/extensions/events.py
- openjiuwen/agent_teams/extensions/models.py
- openjiuwen/agent_teams/extensions/matching.py
- openjiuwen/agent_teams/extensions/ops.py
- openjiuwen/agent_teams/reliability/pending_rail.py
- openjiuwen/agent_teams/reliability/factory.py
- openjiuwen/agent_teams/agent/agent_configurator.py
- openjiuwen/agent_teams/rails/elements.py
- openjiuwen/agent_teams/rails/team_context.py
- openjiuwen/extensions/ops_build_handlers/team.py
designs: [D-20261125-1052-team-reliability-harness-events]
id: F_20261125_1727_team-build-reliability-event
path_date: '2026-11-25'
path_topic: team-reliability-harness-events_team-build-reliability-event
path_date_note: 原稿 .agents/agent-docs/features/F_20261125_1727_team-build-reliability-event.md
  的原日期；固定 Git 来源见 migration_revision / migration_blob。
path_time: '17:27'
path_time_note: 保留原文件名中的分钟精度。
migration_previous_sources:
- migration_source: .agents/agent-docs/features/F_20261125_1727_team-build-reliability-event.md
  migration_revision: 179dfeabd77309d2638b378fadb207d22ece03ac
  migration_blob: 1b597b04f7b901614f78e78da28abecfd99a2ca0
  migration_sha256: ae1d065cda3decd706d513d7955d75d6cf253a9afc93982fb776e981cc5d420c
- migration_source: .agents/agent-docs/features/F_20261125_1727_team-build-reliability-event.md
  migration_revision: 2374bcfa3bd0fe608eeea38dfe1c965736b7231d
  migration_blob: 1b597b04f7b901614f78e78da28abecfd99a2ca0
  migration_sha256: ae1d065cda3decd706d513d7955d75d6cf253a9afc93982fb776e981cc5d420c
migration_source: .agents/agent-docs/features/F_20261125_1727_team-build-reliability-event.md
migration_revision: 719e49cdb05c2bfa988c4ddcae158da2125cd54d
migration_blob: 1b597b04f7b901614f78e78da28abecfd99a2ca0
migration_sha256: ae1d065cda3decd706d513d7955d75d6cf253a9afc93982fb776e981cc5d420c
---

# Team 可靠性检测器构建事件（F_20261125_1727）

- 日期：2026-11-25
- 设计：[D-20261125-1052-team-reliability-harness-events](../designs/archive/D_20261125_1052_team-reliability-harness-events/design.md)（该设计同时覆盖 `team.create_harness`，拆分自母设计 D-20261125-1951）
- 需求来源：成员可靠性检测器此前由静态 `DetectorsConfig` 配置驱动，插件无法追加或替换检测逻辑

## 背景

Team 扩展机制已交付 `team.monitor_event` / `team.build_policy` / Ops 查询
（[F_100](F_20261024_team-extension-mechanism_team-extension-wiring.md)）。成员构建链上
"可靠性检测器集合"是最后一个纯配置驱动的环节：`build_member_detectors(config.detectors)`
一比一映射配置，没有扩展点。本特性把它变成事件：`team.build_reliability`。

## 落地内容

### 事件契约（`extensions/`）

- **`team.build_reliability`**：成员可靠性组件构建或重建时触发一次；复用缓存的
  `reliability_components`（跨 rail 重建复用）不重复触发。Pattern 三字段
  （role / team_name / member_name），组合语义与 `team.build_policy` 相同。
- **Input** `TeamReliabilityBuildInput`（匹配键，非配置载体）；
  **Output** `TeamReliabilityBuildOutput`——`tuple[TeamReliabilityFactoryContribution, ...]`，
  每项 `name`（集合内唯一）+ `create(TeamDetectorContext) -> Detector`。
  传**创建函数而非实例**：Detector 有状态（窗口/历史），每成员独立实例化。
- **`TeamReliabilityContext`**（生效配置快照）经构建入口绑定（contextvar），
  `ops.team.reliability_context()` 读取；CORE 与 Handler 读同一份。字段集从
  `ReliabilityConfig` 提取：`enabled` / `monitor_roles` / `detectors` / `policy` /
  `restart_intensity`——bus 路径经 `_config_from` 重建视图时**逐字段透传**（含
  `policy.severity_actions`，不落默认）。
- **CORE 默认集**：把 `build_member_detectors(config.detectors)` 的产出包装成
  一比一贡献（预构建实例的闭包包装）——默认集与插件贡献同一契约形态。

### 惰性构建门（`reliability/pending_rail.py`）

整条成员构建链（`TeamAgent.configure` → `AgentConfigurator.setup_agent` → rail 工厂）
是**同步**的，事件链必须 await。处理方式：

| 消费点 | 接入 |
| --- | --- |
| `agent_configurator.setup_agent` | bus 存在时不构建 components，注入 `PendingReliabilityPlan`（目标 + 快照 + 工厂参数 + publish 回调）到 extras；**publish 写成员自己的解耦 extras**（成员上下文在 plan 构造前派生）——共享 spec 上下文不写（成员间互不可见），同一次写入把 pending 计划摘除（后续重建复用而非重规划） |
| `rails/elements.py` rail 工厂 | 三级分派：复用组件（跨重建）→ pending 计划 → 同步 fallback（跨进程成员等无 bus 场景，行为不变） |
| `PendingReliabilityRail` | `before_invoke`（AgentRail async 钩子，**先于一切模型/工具信号**）走链构建，之后全部钩子转发给真 rail；构建产物经 publish 写回 extras 复用槽——下一次 rail 重建直接复用（跨重建复用 detector windows 的语义保持）。**构建前到达的 leader 绑定（异常 sink / route-notice 排空）缓存在 pending rail 上、构建完成时重放**——`TeamAgent._register_reliability_local_sink` 在 setup 期绑定，早于首次 invoke，且按类型查找需同时覆盖 pending 形态（它不是 `ReliabilityRail` 子类） |

`build_reliability_components` 加 `detectors` 参数（None 走配置默认——同步路径
行为不变）。

## 设计偏差与修正

按 [决策归属](../../skills/jw-design/references/decision-records.md) 记录，均已同步设计文档修订：

1. **接入方式**（设计初稿误记 `setup_agent` 为异步）：统一为惰性构建门（`TeamPolicyRail` 的既有形态），事件链挂 `before_invoke`。
2. **Handler 异常语义**（初稿写"成员准备失败"）：框架事件链对 handler 抛错的既有
   语义是**隔离跳过、链落 CORE**（既有事件链的既定容错语义），可靠性沿用而非另造失败路径。
   构建入口自身的校验（输出类型 / 贡献重名）仍然报错上抛。

## 拒绝的方案

- **`setup_agent` 内直接 await 事件链**——整条构建链同步，改签名波及
  `TeamAgent.configure` 全链；惰性门不动构建链契约。
- **检测器传实例而非创建函数**——Detector 有状态，多成员共享实例是契约违规；
  集合级追加/去重（name 唯一性）也要求贡献是可组合的工厂。
- **handler 抛错上抛为成员失败**——框架容错语义（隔离跳过）是既定契约，
  既有事件链均如此，可靠性另造失败路径会分裂容错模型。

## 验证基线

- `tests/unit_tests/agent_teams/extensions/test_build_reliability.py`（9 用例）：
  真 bus 端到端——默认集=配置驱动、无 bus 本地构建、追加/短路、重名拒绝、
  CORE/Handler 同快照、无绑定 CORE 报错、**非贡献元素（裸字符串）报
  `AGENT_TEAM_STATE_INVALID` 而非裸 `AttributeError`**、**快照深拷贝隔离
  宿主 spec 配置**。
- `tests/unit_tests/agent_teams/extensions/test_pending_reliability_rail.py`（6 用例）：
  惰性门——首次 invoke 构建并发布（插件贡献到达 monitor 的 detector 列表）、
  构建前钩子 no-op、handler 抛错被框架隔离（链落 CORE）、**构建前绑定的
  sink / route-notice 构建后到达真 rail 的 reporter**、
  **`_config_from` 透传 policy 快照**、**坏 factory 的构建失败经真实回调
  分发以原始异常中止本轮（AbortError cause 边界转换）**。
- `tests/unit_tests/agent_teams/agent/test_agent_configurator.py` 新增 1 用例：
  **plan 的 publish 写成员解耦 extras 且摘除 pending，共享 spec 上下文零写入**。
- 全量回归：`extensions/ + ops_build_handlers/ + reliability/` 230 passed, 2 xfailed。

## 已知遗留

- **`team.create_harness`**：设计已批准待开发，见
  [D-20261125-1052](../designs/archive/D_20261125_1052_team-reliability-harness-events/design.md)。
- **跨进程 teammate 的 fallback 路径不走事件**：同步 fallback（无 bus 场景）行为
  与现状一致；跨进程成员要接事件链需统一框架的"进程分发"（与 F_100 的同项遗留）。
- **`TeamDetectorContext.signal_kinds`** 当前对进程内成员传全集（rail 生命周期信号
  + coordination 消息信号）；外部 harness 成员接入时按实际接通情况收窄。
