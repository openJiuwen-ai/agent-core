---
title: 设计文档索引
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
| [core/context_engine](#module-core-context_engine) |
| [core/events](#module-core-events) |
| [core/extension](#module-core-extension) |
| [core/foundation/llm](#module-core-foundation-llm) |
| [core/session](#module-core-session) |
| [core/single_agent](#module-core-single_agent) |
| [extensions/observability](#module-extensions-observability) |
| [harness](#module-harness) |
| [harness_protocol](#module-harness_protocol) |
| [harness_providers](#module-harness_providers) |
| [jiuwenswarm/agents/swarm](#module-jiuwenswarm-agents-swarm) |
| [jiuwenswarm/server/runtime](#module-jiuwenswarm-server-runtime) |
| [未分类](#module-unclassified) |

<a id="module-agent_evolving"></a>

## agent_evolving

### 开发前 (proposals)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [SDD-0024](proposals/D_20260915_trajectory-projection-evolution-rl/design.md) | 轨迹投影：把 OTel 标准轨迹投影为自演进与在线 AgentRL 输入 | draft | @alan_cheng | observability | 2026-09-15 |

<a id="module-agent_evolving-trajectory"></a>

## agent_evolving/trajectory

### 开发中 (active)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261112-1120-goal-assessment-isolation](active/D_20261112_1120_goal-assessment-isolation/design.md) | Goal 独立评估的轨迹与执行上下文隔离 | in-development | alan_cheng | observability | 2026-11-12 |

<a id="module-agent_teams"></a>

## agent_teams

### 开发前 (proposals)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [SDD-0015](proposals/D_20260820_agent-team-scheduled-dispatch/design.md) | AgentTeam 调度模式：任务图驱动的低通信协同与验证闭环 | draft | @alan_cheng | scheduler | 2026-08-20 |
| [SDD-0019](proposals/D_20260914_team-model-group/design.md) | Team 模式模型组接入与成员模型分配 | draft | @<huanghao> | core | 2026-09-14 |
| [SDD-0022](proposals/D_20260915_trajectory-observability-framework/design.md) | 轨迹观测框架：基于 OTel GenAI 语义约定的 Harness 与 Team 轨迹采集和处理 | draft | @alan_cheng | observability | 2026-09-15 |
| [SDD-0030](proposals/D_20261014_swarmflow-agent-group-expert-worker/design.md) | Swarmflow 专家 worker：agent_template 算子参数复用专家团成员 | draft | @chenchunzhou | core | 2026-10-15 |
| [SDD-0031](proposals/D_20261027_teammate-swarmflow-orchestration/design.md) | 集群模式teammate支持swarmflow工具 | draft | @xiajing | core | 2026-11-03 |
| [D-20261121-0832-group-member-notification](proposals/D_20261121_0832_group-member-notification/design.md) | 群聊成员通知入口设计方案 | draft | weichenhao | messaging | 2026-11-23 |

### 开发中 (active)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261110-1839-leader-external-harness](active/D_20261110_1839_leader-external-harness/design.md) | Leader 三方 Harness 插拔设计方案 | in-development | alan_cheng | harness | 2026-11-10 |
| [D-20261110-1903-team-goal-mode](active/D_20261110_1903_team-goal-mode/design.md) | Team Leader 与成员 Goal 模式设计方案 | in-development | alan_cheng | harness | 2026-11-10 |
| [D-20261125-1414-team-stopped-approval-recovery](active/D_20261125_1414_team-stopped-approval-recovery/design.md) | 恢复阻塞持久化团队完成的审批邮箱 | in-development | MaxMadMax | protocol | 2026-11-27 |
| [D-20261125-1725-team-prompt-event-identity](active/D_20261125_1725_team-prompt-event-identity/design.md) | Team 子 Agent Prompt 事件与复合身份恢复设计方案 | in-development | yangzequ | core | 2026-11-25 |
| [D-20261126-1704-team-lifecycle-boundaries](active/D_20261126_1704_team-lifecycle-boundaries/design.md) | 收敛通知关闭与审批恢复接管边界 | in-development | MaxMadMax | protocol | 2026-11-26 |

### 开发后 (archive)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [SDD-0011](archive/D_20260812_evolvable-team-workspace/design.md) | 可演进 Team 工作区 | shipped | @xiajing | core | 2026-08-20 |
| [SDD-0016](archive/D_20260821_third-party-agent-reliability/design.md) | 三方 Agent 可靠性设计 | shipped | @zhanglongmin | core | 2026-08-31 |
| [SDD-0018](archive/D_20260905_swarmflow-team-runtime-binding/design.md) | Swarmflow 启停与 Team 生命周期联动（小飞机控灯 / 恢复裁决 / 冷启动续跑） | shipped | @chenchunzhou | core | 2026-09-18 |

<a id="module-agent_teams-extensions"></a>

## agent_teams/extensions

<a id="module-agent_teams-workflow"></a>

## agent_teams/workflow

### 开发前 (proposals)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [SDD-0012](proposals/D_20260814_swarmflow-dual-layer-budget/design.md) | Swarmflow 双层 Budget（workflow 级 + session 级）撞顶逻辑 | draft | @wangcan103 | scheduler | 2026-08-18 |
| [SDD-0017](proposals/D_20260826_swarmflow-verify-primitive/design.md) | Swarmflow 验证原语 verify()：把任务验收机制抽象为可脚本调用的原语 | draft | @sodawlh | core | 2026-08-26 |
| [SDD-0020](proposals/D_20260914_swarmflow-operator-options/design.md) | Swarmflow 算子 options 参数治理（model 前置校验 + timeout 可观测性） | draft | @wangcan103 | core | 2026-09-28 |
| [SDD-0021](proposals/D_20260918_swarmflow-toolsearch-and-thirdparty-agent/design.md) | Swarmflow 渐进式工具暴露开关与三方 Agent 接入（tool_search + agent_type） | draft | @chenchunzhou | core | 2026-09-29 |
| [SDD-0030](proposals/D_20261014_swarmflow-agent-group-expert-worker/design.md) | Swarmflow 专家 worker：agent_template 算子参数复用专家团成员 | draft | @chenchunzhou | core | 2026-10-15 |
| [SDD-0031](proposals/D_20261027_teammate-swarmflow-orchestration/design.md) | 集群模式teammate支持swarmflow工具 | draft | @xiajing | core | 2026-11-03 |

### 开发中 (active)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [SDD-0014](active/D_20260817_swarmflow-session-fork/design.md) | SwarmFlow 有状态会话 fork（agent_session 上下文继承） | in-development | @sodawlh | core | 2026-08-21 |

### 开发后 (archive)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [SDD-0003](archive/D_20260608_swarmflow-interruption-recovery-and-durable-state/design.md) | SwarmFlow 中断恢复与崩溃可恢复状态持久化 | shipped | @alan_cheng | core | 2026-06-24 |
| [SDD-0002](archive/D_20260608_swarmflow-stateful-sessions-and-human/design.md) | SwarmFlow 有状态会话与人机交互编排 | shipped | @alan_cheng | core | 2026-06-24 |
| [SDD-0004](archive/D_20260616_swarmflow-nested-workflow-and-hardening/design.md) | SwarmFlow 嵌套工作流调用与执行加固 | shipped | @alan_cheng | core | 2026-06-24 |
| [SDD-0008](archive/D_20260622_swarmflow-concurrency-governor/design.md) | Swarmflow 并发治理模块（ConcurrencyGovernor） | shipped | @chenchunzhou | harness | 2026-07-18 |
| [SDD-0005](archive/D_20260622_swarmflow-script-enhancement-and-cc-alignment/design.md) | SwarmFlow 脚本定义增强与 Claude Code 工具对齐 | shipped | @alan_cheng | tooling | 2026-06-24 |
| [SDD-0007](archive/D_20260623_swarmflow-worker-decouple-from-team-db/design.md) | SwarmFlow Worker 去团队成员化与会话存储解耦 | shipped | @alan_cheng | core | 2026-06-24 |
| [SDD-0013](archive/D_20260815_swarmflow-runtime-control-intents/design.md) | Swarmflow 运行态控制意图（Early-Return / Pause-Resume / Stop） | shipped | @chenchunzhou | core | 2026-09-18 |
| [SDD-0018](archive/D_20260905_swarmflow-team-runtime-binding/design.md) | Swarmflow 启停与 Team 生命周期联动（小飞机控灯 / 恢复裁决 / 冷启动续跑） | shipped | @chenchunzhou | core | 2026-09-18 |
| [SDD-0027](archive/D_20260916_swarmflow-per-run-journal-wal-split/design.md) | Swarmflow Journal/WAL 按 run 拆分与 WAL 日志化治理 | shipped | @xiajing | core | 2026-09-16 |

<a id="module-core-context_engine"></a>

## core/context_engine

### 开发中 (active)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261127-1102-responses-native-support](active/D_20261127_1102_responses-native-support/design.md) | Native Responses API support in agent-core (issue 2898) | in-development | AlbertYulius | core | 2026-12-09 |

<a id="module-core-events"></a>

## core/events

### 开发中 (active)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261204-1106-subagent-catalog-extension](active/D-20261204-1106-subagent-catalog-extension/design.md) | 扩展包增删 SubAgent 的事件扩展方案 | in-development | 聪 | harness | 2026-12-15 |
| [D-20261125-1725-team-prompt-event-identity](active/D_20261125_1725_team-prompt-event-identity/design.md) | Team 子 Agent Prompt 事件与复合身份恢复设计方案 | in-development | yangzequ | core | 2026-11-25 |

<a id="module-core-extension"></a>

## core/extension

### 开发中 (active)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261204-1106-subagent-catalog-extension](active/D-20261204-1106-subagent-catalog-extension/design.md) | 扩展包增删 SubAgent 的事件扩展方案 | in-development | 聪 | harness | 2026-12-15 |

<a id="module-core-foundation-llm"></a>

## core/foundation/llm

### 开发中 (active)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261112-1120-goal-assessment-isolation](active/D_20261112_1120_goal-assessment-isolation/design.md) | Goal 独立评估的轨迹与执行上下文隔离 | in-development | alan_cheng | observability | 2026-11-12 |
| [D-20261127-1102-responses-native-support](active/D_20261127_1102_responses-native-support/design.md) | Native Responses API support in agent-core (issue 2898) | in-development | AlbertYulius | core | 2026-12-09 |

<a id="module-core-session"></a>

## core/session

### 开发中 (active)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261125-1725-team-prompt-event-identity](active/D_20261125_1725_team-prompt-event-identity/design.md) | Team 子 Agent Prompt 事件与复合身份恢复设计方案 | in-development | yangzequ | core | 2026-11-25 |
| [D-20261127-1102-responses-native-support](active/D_20261127_1102_responses-native-support/design.md) | Native Responses API support in agent-core (issue 2898) | in-development | AlbertYulius | core | 2026-12-09 |

<a id="module-core-single_agent"></a>

## core/single_agent

### 开发中 (active)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261125-1725-team-prompt-event-identity](active/D_20261125_1725_team-prompt-event-identity/design.md) | Team 子 Agent Prompt 事件与复合身份恢复设计方案 | in-development | yangzequ | core | 2026-11-25 |
| [D-20261127-1102-responses-native-support](active/D_20261127_1102_responses-native-support/design.md) | Native Responses API support in agent-core (issue 2898) | in-development | AlbertYulius | core | 2026-12-09 |

<a id="module-extensions-observability"></a>

## extensions/observability

### 开发前 (proposals)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [SDD-0023](proposals/D_20260915_trajectory-export-langfuse-otel/design.md) | 轨迹导出：Langfuse 适配与 OTel 兼容平台上报（含文件 WAL 与离线导入） | draft | @alan_cheng | observability | 2026-09-15 |
| [SDD-0022](proposals/D_20260915_trajectory-observability-framework/design.md) | 轨迹观测框架：基于 OTel GenAI 语义约定的 Harness 与 Team 轨迹采集和处理 | draft | @alan_cheng | observability | 2026-09-15 |

### 开发中 (active)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261112-1120-goal-assessment-isolation](active/D_20261112_1120_goal-assessment-isolation/design.md) | Goal 独立评估的轨迹与执行上下文隔离 | in-development | alan_cheng | observability | 2026-11-12 |

<a id="module-harness"></a>

## harness

### 开发前 (proposals)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [SDD-0022](proposals/D_20260915_trajectory-observability-framework/design.md) | 轨迹观测框架：基于 OTel GenAI 语义约定的 Harness 与 Team 轨迹采集和处理 | draft | @alan_cheng | observability | 2026-09-15 |
| [SDD-0024](proposals/D_20260915_trajectory-projection-evolution-rl/design.md) | 轨迹投影：把 OTel 标准轨迹投影为自演进与在线 AgentRL 输入 | draft | @alan_cheng | observability | 2026-09-15 |

### 开发中 (active)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261204-1106-subagent-catalog-extension](active/D-20261204-1106-subagent-catalog-extension/design.md) | 扩展包增删 SubAgent 的事件扩展方案 | in-development | 聪 | harness | 2026-12-15 |
| [D-20261110-1903-team-goal-mode](active/D_20261110_1903_team-goal-mode/design.md) | Team Leader 与成员 Goal 模式设计方案 | in-development | alan_cheng | harness | 2026-11-10 |
| [D-20261112-1120-goal-assessment-isolation](active/D_20261112_1120_goal-assessment-isolation/design.md) | Goal 独立评估的轨迹与执行上下文隔离 | in-development | alan_cheng | observability | 2026-11-12 |
| [D-20261125-1725-team-prompt-event-identity](active/D_20261125_1725_team-prompt-event-identity/design.md) | Team 子 Agent Prompt 事件与复合身份恢复设计方案 | in-development | yangzequ | core | 2026-11-25 |
| [D-20261127-1102-responses-native-support](active/D_20261127_1102_responses-native-support/design.md) | Native Responses API support in agent-core (issue 2898) | in-development | AlbertYulius | core | 2026-12-09 |

### 开发后 (archive)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [SDD-0006](archive/D_20260622_native-harness-async-tool-control-and-spill/design.md) | 原生 Harness 异步工具管控框架与磁盘溢写 | shipped | @alan_cheng | harness | 2026-06-24 |

<a id="module-harness_protocol"></a>

## harness_protocol

### 开发中 (active)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261127-1102-responses-native-support](active/D_20261127_1102_responses-native-support/design.md) | Native Responses API support in agent-core (issue 2898) | in-development | AlbertYulius | core | 2026-12-09 |

<a id="module-harness_providers"></a>

## harness_providers

### 开发中 (active)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261110-1839-leader-external-harness](active/D_20261110_1839_leader-external-harness/design.md) | Leader 三方 Harness 插拔设计方案 | in-development | alan_cheng | harness | 2026-11-10 |
| [D-20261127-1102-responses-native-support](active/D_20261127_1102_responses-native-support/design.md) | Native Responses API support in agent-core (issue 2898) | in-development | AlbertYulius | core | 2026-12-09 |

<a id="module-jiuwenswarm-agents-swarm"></a>

## jiuwenswarm/agents/swarm

### 开发中 (active)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261204-1106-subagent-catalog-extension](active/D-20261204-1106-subagent-catalog-extension/design.md) | 扩展包增删 SubAgent 的事件扩展方案 | in-development | 聪 | harness | 2026-12-15 |

<a id="module-jiuwenswarm-server-runtime"></a>

## jiuwenswarm/server/runtime

### 开发中 (active)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261204-1106-subagent-catalog-extension](active/D-20261204-1106-subagent-catalog-extension/design.md) | 扩展包增删 SubAgent 的事件扩展方案 | in-development | 聪 | harness | 2026-12-15 |

<a id="module-unclassified"></a>

## 未分类

### 开发前 (proposals)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [SDD-0001](proposals/D_20260615_sample-design/design.md) | 示例设计文档（脚手架自带，可删除） | draft | @your-handle | core | 2026-06-15 |

## 生命周期状态待核实

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261125-1052-team-reliability-harness-events](archive/D_20261125_1052_team-reliability-harness-events/design.md) | Team 可靠性检测器与成员 Harness 创建扩展事件 | approved | zhanglongmin | core | 2026-11-25 |
| [D-20261125-1951-team-extension-mechanism](archive/D_20261125_1951_team-extension-mechanism/design.md) | Team 扩展机制设计（事件 + Ops + 成员接入） | approved | zhanglongmin | core | 2026-11-25 |
