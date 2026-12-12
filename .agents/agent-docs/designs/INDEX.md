---
title: 设计文档索引
author: sync_documents.py
generated: true
---

<!-- 本文件由 .agents/skills/jw-design/scripts/generate_index.py 自动生成，请勿手改。重新生成：python .agents/skills/jw-design/scripts/generate_index.py -->

# 设计文档索引 (INDEX)

按模块目录分组，组内按生命周期展示；跨模块设计在各相关模块下列出。

## 模块目录

| 模块 |
|---|
| [agent_evolving](#module-agent_evolving) |
| [agent_evolving/trajectory](#module-agent_evolving-trajectory) |
| [agent_teams](#module-agent_teams) |
| [agent_teams/extensions](#module-agent_teams-extensions) |
| [agent_teams/workflow](#module-agent_teams-workflow) |
| [core/events](#module-core-events) |
| [core/foundation/llm](#module-core-foundation-llm) |
| [core/session](#module-core-session) |
| [core/single_agent](#module-core-single_agent) |
| [extensions/observability](#module-extensions-observability) |
| [extensions/semantic_cache](#module-extensions-semantic_cache) |
| [harness](#module-harness) |
| [harness_providers](#module-harness_providers) |
| [未分类](#module-unclassified) |

<a id="module-agent_evolving"></a>

## agent_evolving

### 开发前 (proposals)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [SDD-0024](proposals/SDD-0024-trajectory-projection-evolution-rl/design.md) | 轨迹投影：把 OTel 标准轨迹投影为自演进与在线 AgentRL 输入 | draft | @alan_cheng | observability | 2026-09-15 |

<a id="module-agent_evolving-trajectory"></a>

## agent_evolving/trajectory

### 开发中 (active)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261112-1120-goal-assessment-isolation](active/D-20261112-1120-goal-assessment-isolation/design.md) | Goal 独立评估的轨迹与执行上下文隔离 | in-development | alan_cheng | observability | 2026-11-12 |

<a id="module-agent_teams"></a>

## agent_teams

### 开发前 (proposals)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261121-0832-group-member-notification](proposals/D-20261121-0832-group-member-notification/design.md) | 群聊成员通知入口设计方案 | draft | weichenhao | messaging | 2026-11-23 |
| [SDD-0015](proposals/SDD-0015-agent-team-scheduled-dispatch/design.md) | AgentTeam 调度模式：任务图驱动的低通信协同与验证闭环 | draft | @alan_cheng | scheduler | 2026-08-20 |
| [SDD-0019](proposals/SDD-0019-team-model-group/design.md) | Team 模式模型组接入与成员模型分配 | draft | @<huanghao> | core | 2026-09-14 |
| [SDD-0022](proposals/SDD-0022-trajectory-observability-framework/design.md) | 轨迹观测框架：基于 OTel GenAI 语义约定的 Harness 与 Team 轨迹采集和处理 | draft | @alan_cheng | observability | 2026-09-15 |
| [SDD-0030](proposals/SDD-0030-swarmflow-agent-group-expert-worker/design.md) | Swarmflow 专家 worker：agent_template 算子参数复用专家团成员 | draft | @chenchunzhou | core | 2026-10-15 |
| [SDD-0031](proposals/SDD-0031-teammate-swarmflow-orchestration/design.md) | 集群模式teammate支持swarmflow工具 | draft | @xiajing | core | 2026-11-03 |

### 开发中 (active)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261110-1839-leader-external-harness](active/D-20261110-1839-leader-external-harness/design.md) | Leader 三方 Harness 插拔设计方案 | in-development | alan_cheng | harness | 2026-11-10 |
| [D-20261110-1903-team-goal-mode](active/D-20261110-1903-team-goal-mode/design.md) | Team Leader 与成员 Goal 模式设计方案 | in-development | alan_cheng | harness | 2026-11-10 |
| [D-20261125-1414-team-stopped-approval-recovery](active/D-20261125-1414-team-stopped-approval-recovery/design.md) | 恢复阻塞持久化团队完成的审批邮箱 | in-development | MaxMadMax | protocol | 2026-11-27 |
| [D-20261125-1725-team-prompt-event-identity](active/D-20261125-1725-team-prompt-event-identity/design.md) | Team 子 Agent Prompt 事件与复合身份恢复设计方案 | in-development | yangzequ | core | 2026-11-25 |
| [D-20261126-1704-team-lifecycle-boundaries](active/D-20261126-1704-team-lifecycle-boundaries/design.md) | 收敛通知关闭与审批恢复接管边界 | in-development | MaxMadMax | protocol | 2026-11-26 |

### 开发后 (archive)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [SDD-0011](archive/SDD-0011-evolvable-team-workspace/design.md) | 可演进 Team 工作区 | shipped | @xiajing | core | 2026-08-20 |
| [SDD-0016](archive/SDD-0016-third-party-agent-reliability/design.md) | 三方 Agent 可靠性设计 | shipped | @zhanglongmin | core | 2026-08-31 |
| [SDD-0018](archive/SDD-0018-swarmflow-team-runtime-binding/design.md) | Swarmflow 启停与 Team 生命周期联动（小飞机控灯 / 恢复裁决 / 冷启动续跑） | shipped | @chenchunzhou | core | 2026-09-18 |

<a id="module-agent_teams-extensions"></a>

## agent_teams/extensions

<a id="module-agent_teams-workflow"></a>

## agent_teams/workflow

### 开发前 (proposals)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [SDD-0012](proposals/SDD-0012-swarmflow-dual-layer-budget/design.md) | Swarmflow 双层 Budget（workflow 级 + session 级）撞顶逻辑 | draft | @wangcan103 | scheduler | 2026-08-18 |
| [SDD-0017](proposals/SDD-0017-swarmflow-verify-primitive/design.md) | Swarmflow 验证原语 verify()：把任务验收机制抽象为可脚本调用的原语 | draft | @sodawlh | core | 2026-08-26 |
| [SDD-0020](proposals/SDD-0020-swarmflow-operator-options/design.md) | Swarmflow 算子 options 参数治理（model 前置校验 + timeout 可观测性） | draft | @wangcan103 | core | 2026-09-28 |
| [SDD-0021](proposals/SDD-0021-swarmflow-toolsearch-and-thirdparty-agent/design.md) | Swarmflow 渐进式工具暴露开关与三方 Agent 接入（tool_search + agent_type） | draft | @chenchunzhou | core | 2026-09-29 |
| [SDD-0030](proposals/SDD-0030-swarmflow-agent-group-expert-worker/design.md) | Swarmflow 专家 worker：agent_template 算子参数复用专家团成员 | draft | @chenchunzhou | core | 2026-10-15 |
| [SDD-0031](proposals/SDD-0031-teammate-swarmflow-orchestration/design.md) | 集群模式teammate支持swarmflow工具 | draft | @xiajing | core | 2026-11-03 |

### 开发中 (active)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [SDD-0014](active/SDD-0014-swarmflow-session-fork/design.md) | SwarmFlow 有状态会话 fork（agent_session 上下文继承） | in-development | @sodawlh | core | 2026-08-21 |

### 开发后 (archive)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [SDD-0002](archive/SDD-0002-swarmflow-stateful-sessions-and-human/design.md) | SwarmFlow 有状态会话与人机交互编排 | shipped | @alan_cheng | core | 2026-06-24 |
| [SDD-0003](archive/SDD-0003-swarmflow-interruption-recovery-and-durable-state/design.md) | SwarmFlow 中断恢复与崩溃可恢复状态持久化 | shipped | @alan_cheng | core | 2026-06-24 |
| [SDD-0004](archive/SDD-0004-swarmflow-nested-workflow-and-hardening/design.md) | SwarmFlow 嵌套工作流调用与执行加固 | shipped | @alan_cheng | core | 2026-06-24 |
| [SDD-0005](archive/SDD-0005-swarmflow-script-enhancement-and-cc-alignment/design.md) | SwarmFlow 脚本定义增强与 Claude Code 工具对齐 | shipped | @alan_cheng | tooling | 2026-06-24 |
| [SDD-0007](archive/SDD-0007-swarmflow-worker-decouple-from-team-db/design.md) | SwarmFlow Worker 去团队成员化与会话存储解耦 | shipped | @alan_cheng | core | 2026-06-24 |
| [SDD-0008](archive/SDD-0008-swarmflow-concurrency-governor/design.md) | Swarmflow 并发治理模块（ConcurrencyGovernor） | shipped | @chenchunzhou | harness | 2026-07-18 |
| [SDD-0013](archive/SDD-0013-swarmflow-runtime-control-intents/design.md) | Swarmflow 运行态控制意图（Early-Return / Pause-Resume / Stop） | shipped | @chenchunzhou | core | 2026-09-18 |
| [SDD-0018](archive/SDD-0018-swarmflow-team-runtime-binding/design.md) | Swarmflow 启停与 Team 生命周期联动（小飞机控灯 / 恢复裁决 / 冷启动续跑） | shipped | @chenchunzhou | core | 2026-09-18 |
| [SDD-0027](archive/SDD-0027-swarmflow-per-run-journal-wal-split/design.md) | Swarmflow Journal/WAL 按 run 拆分与 WAL 日志化治理 | shipped | @xiajing | core | 2026-09-16 |

<a id="module-core-events"></a>

## core/events

### 开发中 (active)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261125-1725-team-prompt-event-identity](active/D-20261125-1725-team-prompt-event-identity/design.md) | Team 子 Agent Prompt 事件与复合身份恢复设计方案 | in-development | yangzequ | core | 2026-11-25 |

<a id="module-core-foundation-llm"></a>

## core/foundation/llm

### 开发中 (active)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261112-1120-goal-assessment-isolation](active/D-20261112-1120-goal-assessment-isolation/design.md) | Goal 独立评估的轨迹与执行上下文隔离 | in-development | alan_cheng | observability | 2026-11-12 |

<a id="module-core-session"></a>

## core/session

### 开发中 (active)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261125-1725-team-prompt-event-identity](active/D-20261125-1725-team-prompt-event-identity/design.md) | Team 子 Agent Prompt 事件与复合身份恢复设计方案 | in-development | yangzequ | core | 2026-11-25 |

<a id="module-core-single_agent"></a>

## core/single_agent

### 开发中 (active)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261125-1725-team-prompt-event-identity](active/D-20261125-1725-team-prompt-event-identity/design.md) | Team 子 Agent Prompt 事件与复合身份恢复设计方案 | in-development | yangzequ | core | 2026-11-25 |

<a id="module-extensions-observability"></a>

## extensions/observability

### 开发前 (proposals)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [SDD-0022](proposals/SDD-0022-trajectory-observability-framework/design.md) | 轨迹观测框架：基于 OTel GenAI 语义约定的 Harness 与 Team 轨迹采集和处理 | draft | @alan_cheng | observability | 2026-09-15 |
| [SDD-0023](proposals/SDD-0023-trajectory-export-langfuse-otel/design.md) | 轨迹导出：Langfuse 适配与 OTel 兼容平台上报（含文件 WAL 与离线导入） | draft | @alan_cheng | observability | 2026-09-15 |

### 开发中 (active)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261112-1120-goal-assessment-isolation](active/D-20261112-1120-goal-assessment-isolation/design.md) | Goal 独立评估的轨迹与执行上下文隔离 | in-development | alan_cheng | observability | 2026-11-12 |

<a id="module-extensions-semantic_cache"></a>

## extensions/semantic_cache

### 开发前 (proposals)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261120-2155-semantic-response-cache](proposals/D-20261120-2155-semantic-response-cache/design.md) | 可选 RedisVL 语义响应缓存扩展设计方案 | draft | Liuchenbing-2026 | core | 2026-11-20 |

<a id="module-harness"></a>

## harness

### 开发前 (proposals)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [SDD-0022](proposals/SDD-0022-trajectory-observability-framework/design.md) | 轨迹观测框架：基于 OTel GenAI 语义约定的 Harness 与 Team 轨迹采集和处理 | draft | @alan_cheng | observability | 2026-09-15 |
| [SDD-0024](proposals/SDD-0024-trajectory-projection-evolution-rl/design.md) | 轨迹投影：把 OTel 标准轨迹投影为自演进与在线 AgentRL 输入 | draft | @alan_cheng | observability | 2026-09-15 |

### 开发中 (active)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261110-1903-team-goal-mode](active/D-20261110-1903-team-goal-mode/design.md) | Team Leader 与成员 Goal 模式设计方案 | in-development | alan_cheng | harness | 2026-11-10 |
| [D-20261112-1120-goal-assessment-isolation](active/D-20261112-1120-goal-assessment-isolation/design.md) | Goal 独立评估的轨迹与执行上下文隔离 | in-development | alan_cheng | observability | 2026-11-12 |
| [D-20261125-1725-team-prompt-event-identity](active/D-20261125-1725-team-prompt-event-identity/design.md) | Team 子 Agent Prompt 事件与复合身份恢复设计方案 | in-development | yangzequ | core | 2026-11-25 |

### 开发后 (archive)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [SDD-0006](archive/SDD-0006-native-harness-async-tool-control-and-spill/design.md) | 原生 Harness 异步工具管控框架与磁盘溢写 | shipped | @alan_cheng | harness | 2026-06-24 |

<a id="module-harness_providers"></a>

## harness_providers

### 开发中 (active)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261110-1839-leader-external-harness](active/D-20261110-1839-leader-external-harness/design.md) | Leader 三方 Harness 插拔设计方案 | in-development | alan_cheng | harness | 2026-11-10 |

<a id="module-unclassified"></a>

## 未分类

### 开发前 (proposals)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [SDD-0001](proposals/SDD-0001-sample-design/design.md) | 示例设计文档（脚手架自带，可删除） | draft | @your-handle | core | 2026-06-15 |
