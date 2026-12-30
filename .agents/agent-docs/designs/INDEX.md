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
| [agent-evolving](#module-agent-evolving) |
| [agent-teams](#module-agent-teams) |
| [agent_evolving](#module-agent_evolving) |
| [agent_evolving/trajectory](#module-agent_evolving-trajectory) |
| [agent_teams](#module-agent_teams) |
| [agent_teams/extensions](#module-agent_teams-extensions) |
| [agent_teams/workflow](#module-agent_teams-workflow) |
| [browser-automation](#module-browser-automation) |
| [core/context_engine](#module-core-context_engine) |
| [core/events](#module-core-events) |
| [core/extension](#module-core-extension) |
| [core/foundation/llm](#module-core-foundation-llm) |
| [core/session](#module-core-session) |
| [core/single_agent](#module-core-single_agent) |
| [events](#module-events) |
| [extension-management](#module-extension-management) |
| [extensions/observability](#module-extensions-observability) |
| [external-harness](#module-external-harness) |
| [harness](#module-harness) |
| [harness_protocol](#module-harness_protocol) |
| [harness_providers](#module-harness_providers) |
| [jiuwenswarm/agent-harness](#module-jiuwenswarm-agent-harness) |
| [jiuwenswarm/agents/swarm](#module-jiuwenswarm-agents-swarm) |
| [jiuwenswarm/code-agent](#module-jiuwenswarm-code-agent) |
| [jiuwenswarm/server/runtime](#module-jiuwenswarm-server-runtime) |
| [jiuwenswarm/symphony-integration](#module-jiuwenswarm-symphony-integration) |
| [llm](#module-llm) |
| [observability](#module-observability) |
| [persistent-agent](#module-persistent-agent) |
| [subagents](#module-subagents) |
| [swarmflow](#module-swarmflow) |
| [symphony](#module-symphony) |
| [ttse](#module-ttse) |
| [未分类](#module-unclassified) |

<a id="module-agent-evolving"></a>

## agent-evolving

### 开发后 (archive)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261110-0548-review-feedback-evolution](archive/D_20261110_0548_review-feedback-evolution/design.md) | Team 审核反馈与 Skill 演进 | shipped | henry hu | core | 2026-11-10 |

<a id="module-agent-teams"></a>

## agent-teams

### 开发中 (active)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261218-1029-swarmflow-standalone-experts](active/D-20261218-1029-swarmflow-standalone-experts/design.md) | SwarmFlow 独立专家与第三方 Harness 接入方案 | in-development | wangcan103 | core | 2026-12-25 |
| [D-20261230-1218-team-completed-trajectory](active/D-20261230-1218-team-completed-trajectory/design.md) | 团队完成事件与授权轨迹读取 | in-development | xinyang_bali | core | 2026-12-30 |

### 开发后 (archive)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261109-1431-external-harness-members](archive/D_20261109_1431_external-harness-members/design.md) | Team 外部 Harness 成员接入 | shipped | henry hu | harness | 2026-11-09 |
| [D-20261109-1431-native-harness-runtime](archive/D_20261109_1431_native-harness-runtime/design.md) | NativeHarness 执行与恢复 | shipped | henry hu | harness | 2026-11-16 |
| [D-20261109-1458-hitt-human-members](archive/D_20261109_1458_hitt-human-members/design.md) | HITT 人类成员与交互 | shipped | henry hu | messaging | 2026-11-09 |
| [D-20261109-1544-subtask-resume](archive/D_20261109_1544_subtask-resume/design.md) | 调度成员子任务与父任务恢复 | shipped | henry hu | scheduler | 2026-11-16 |
| [D-20261109-1609-member-fork](archive/D_20261109_1609_member-fork/design.md) | Team 成员 Fork 与上下文继承 | shipped | henry hu | core | 2026-11-09 |
| [D-20261109-1717-autonomous-task-board](archive/D_20261109_1717_autonomous-task-board/design.md) | 自主模式任务板与唤醒 | shipped | henry hu | scheduler | 2026-11-09 |
| [D-20261109-1735-org-task-summary](archive/D_20261109_1735_org-task-summary/design.md) | 跨团队任务协作与汇总 | shipped | henry hu | scheduler | 2026-11-09 |
| [D-20261109-2248-runtime-lifecycle](archive/D_20261109_2248_runtime-lifecycle/design.md) | Team 运行会话与生命周期 | shipped | henry hu | core | 2026-11-16 |
| [D-20261109-2306-member-stream](archive/D_20261109_2306_member-stream/design.md) | Team 成员流与诊断日志 | shipped | henry hu | core | 2026-11-09 |
| [D-20261109-2328-message-delivery](archive/D_20261109_2328_message-delivery/design.md) | Team 消息投递契约 | shipped | henry hu | messaging | 2026-11-09 |
| [D-20261109-2345-member-startup](archive/D_20261109_2345_member-startup/design.md) | Team 成员登记与启动 | shipped | henry hu | core | 2026-11-09 |
| [D-20261110-0005-member-context](archive/D_20261110_0005_member-context/design.md) | Team 成员身份与上下文投递 | shipped | henry hu | core | 2026-11-10 |
| [D-20261110-0034-inbound-rendering](archive/D_20261110_0034_inbound-rendering/design.md) | Team 入站消息渲染与时间语义 | shipped | henry hu | messaging | 2026-11-13 |
| [D-20261110-0131-member-reliability](archive/D_20261110_0131_member-reliability/design.md) | Team 成员行为异常检测与处置 | shipped | henry hu | core | 2026-11-10 |
| [D-20261110-0327-bridge-relay](archive/D_20261110_0327_bridge-relay/design.md) | Team Bridge 成员与远端文本中继 | shipped | henry hu | messaging | 2026-11-10 |
| [D-20261110-0327-external-direct-access](archive/D_20261110_0327_external-direct-access/design.md) | Team 外部直连接入 | shipped | henry hu | protocol | 2026-11-10 |
| [D-20261110-0548-review-feedback-evolution](archive/D_20261110_0548_review-feedback-evolution/design.md) | Team 审核反馈与 Skill 演进 | shipped | henry hu | core | 2026-11-10 |
| [D-20261110-0548-skill-visibility](archive/D_20261110_0548_skill-visibility/design.md) | Team Skill 单库与可见性 | shipped | henry hu | core | 2026-11-10 |
| [D-20261110-2146-tiny-agent](archive/D_20261110_2146_tiny-agent/design.md) | Team Tiny Agent 执行与生命周期 | shipped | henry hu | core | 2026-11-10 |
| [D-20261111-1704-plan-and-approval](archive/D_20261111_1704_plan-and-approval/design.md) | Team 计划与成员审批 | shipped | henry hu | core | 2026-11-11 |
| [D-20261111-1708-routed-model-identity](archive/D_20261111_1708_routed-model-identity/design.md) | 模型组实际路由模型标识 | shipped | henry hu | core | 2026-11-11 |
| [D-20261111-1712-tool-assembly-and-policy](archive/D_20261111_1712_tool-assembly-and-policy/design.md) | Team 工具装配与准则披露 | shipped | henry hu | core | 2026-11-11 |
| [D-20261113-0907-member-paths-and-deliverables](archive/D_20261113_0907_member-paths-and-deliverables/design.md) | Team 成员执行环境与交付 | shipped | henry hu | core | 2026-11-13 |
| [D-20261113-0933-monitor-message-view](archive/D_20261113_0933_monitor-message-view/design.md) | Team Monitor 消息可见性与查询投影 | shipped | henry hu | observability | 2026-11-13 |
| [D-20261113-0933-task-revision](archive/D_20261113_0933_task-revision/design.md) | Team 任务修订与过期复核 | shipped | henry hu | scheduler | 2026-11-16 |
| [D-20261109-2238-idle-completion](archive/D_20261109_2238_idle-completion/design.md) | Team 空闲、完成与自动暂停 | superseded | henry hu | core | 2026-11-13 |
| [D-20261110-0110-input-batching](archive/D_20261110_0110_input-batching/design.md) | Team 输入批次与消费配额 | superseded | henry hu | scheduler | 2026-11-13 |
| [D-20261111-1704-member-execution-boundaries](archive/D_20261111_1704_member-execution-boundaries/design.md) | Team 成员权限与执行隔离 | superseded | henry hu | core | 2026-11-13 |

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

<a id="module-browser-automation"></a>

## browser-automation

### 开发后 (archive)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261109-1247-execution-and-recovery](archive/D_20261109_1247_browser-execution-and-recovery/design.md) | 浏览器执行与恢复 | shipped | henry hu | harness | 2026-11-13 |
| [D-20261113-0933-model-usage](archive/D_20261113_0933_browser-model-usage/design.md) | 浏览器模型用量计量 | superseded | henry hu | observability | 2026-11-13 |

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

### 开发后 (archive)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261210-1020-telemetry-extension-events](archive/D-20261210-1020-telemetry-extension-events/design.md) | 遥测 Event 与 Ops 扩展设计 | shipped | zhanglongmin | observability | 2026-12-22 |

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

<a id="module-events"></a>

## events

### 开发中 (active)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261230-1218-team-completed-trajectory](active/D-20261230-1218-team-completed-trajectory/design.md) | 团队完成事件与授权轨迹读取 | in-development | xinyang_bali | core | 2026-12-30 |

<a id="module-extension-management"></a>

## extension-management

### 开发中 (active)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261230-1218-team-completed-trajectory](active/D-20261230-1218-team-completed-trajectory/design.md) | 团队完成事件与授权轨迹读取 | in-development | xinyang_bali | core | 2026-12-30 |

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

### 开发后 (archive)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261210-1020-telemetry-extension-events](archive/D-20261210-1020-telemetry-extension-events/design.md) | 遥测 Event 与 Ops 扩展设计 | shipped | zhanglongmin | observability | 2026-12-22 |

<a id="module-external-harness"></a>

## external-harness

### 开发后 (archive)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261109-1431-protocol-and-providers](archive/D_20261109_1431_harness-protocol-and-providers/design.md) | Harness 协议与 Provider 扩展 | shipped | henry hu | protocol | 2026-11-10 |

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
| [D-20261129-1937-tool-undo](active/D-20261129-1937-tool-undo/design.md) | 工具操作撤销清单设计方案 | in-development | Song Haoran | harness | 2026-12-09 |
| [D-20261204-1106-subagent-catalog-extension](active/D-20261204-1106-subagent-catalog-extension/design.md) | 扩展包增删 SubAgent 的事件扩展方案 | in-development | 聪 | harness | 2026-12-15 |
| [D-20261229-1608-subagent-execution-environment](active/D-20261229-1608-subagent-execution-environment/design.md) | Swarm 子 Agent 的工具执行环境继承 | in-development | 聪 | harness | 2026-12-29 |
| [D-20261230-1218-team-completed-trajectory](active/D-20261230-1218-team-completed-trajectory/design.md) | 团队完成事件与授权轨迹读取 | in-development | xinyang_bali | core | 2026-12-30 |
| [D-20261110-1903-team-goal-mode](active/D_20261110_1903_team-goal-mode/design.md) | Team Leader 与成员 Goal 模式设计方案 | in-development | alan_cheng | harness | 2026-11-10 |
| [D-20261112-1120-goal-assessment-isolation](active/D_20261112_1120_goal-assessment-isolation/design.md) | Goal 独立评估的轨迹与执行上下文隔离 | in-development | alan_cheng | observability | 2026-11-12 |
| [D-20261125-1725-team-prompt-event-identity](active/D_20261125_1725_team-prompt-event-identity/design.md) | Team 子 Agent Prompt 事件与复合身份恢复设计方案 | in-development | yangzequ | core | 2026-11-25 |
| [D-20261127-1102-responses-native-support](active/D_20261127_1102_responses-native-support/design.md) | Native Responses API support in agent-core (issue 2898) | in-development | AlbertYulius | core | 2026-12-09 |

### 开发后 (archive)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [SDD-0006](archive/D_20260622_native-harness-async-tool-control-and-spill/design.md) | 原生 Harness 异步工具管控框架与磁盘溢写 | shipped | @alan_cheng | harness | 2026-06-24 |
| [D-20261109-1431-protocol-and-providers](archive/D_20261109_1431_harness-protocol-and-providers/design.md) | Harness 协议与 Provider 扩展 | shipped | henry hu | protocol | 2026-11-10 |
| [D-20261109-1431-native-harness-runtime](archive/D_20261109_1431_native-harness-runtime/design.md) | NativeHarness 执行与恢复 | shipped | henry hu | harness | 2026-11-16 |
| [D-20261110-0548-review-feedback-evolution](archive/D_20261110_0548_review-feedback-evolution/design.md) | Team 审核反馈与 Skill 演进 | shipped | henry hu | core | 2026-11-10 |
| [D-20261111-1704-ttse-plugin-lifecycle](archive/D_20261111_1704_ttse-plugin-lifecycle/design.md) | TTSE 文件 Rail 装配与关闭 | shipped | henry hu | harness | 2026-11-13 |
| [D-20261111-1708-routed-model-identity](archive/D_20261111_1708_routed-model-identity/design.md) | 模型组实际路由模型标识 | shipped | henry hu | core | 2026-11-11 |
| [D-20261113-0907-web-search-dispatch](archive/D_20261113_0907_web-search-dispatch/design.md) | Harness Web 检索配置与派发 | shipped | henry hu | harness | 2026-11-13 |
| [D-20261113-0933-agent-assembly](archive/D_20261113_0933_agent-assembly/design.md) | Harness 声明式装配与可选 Rail | shipped | henry hu | harness | 2026-11-13 |
| [D-20261113-0933-deep-agent-completion](archive/D_20261113_0933_deep-agent-completion/design.md) | DeepAgent 执行收尾与结果交付 | shipped | henry hu | harness | 2026-11-13 |
| [D-20261113-0933-tool-discovery-and-results](archive/D_20261113_0933_tool-discovery-and-results/design.md) | Harness 工具发现与模型侧结果 | shipped | henry hu | harness | 2026-11-13 |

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

<a id="module-jiuwenswarm-agent-harness"></a>

## jiuwenswarm/agent-harness

### 开发中 (active)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261229-1608-subagent-execution-environment](active/D-20261229-1608-subagent-execution-environment/design.md) | Swarm 子 Agent 的工具执行环境继承 | in-development | 聪 | harness | 2026-12-29 |

<a id="module-jiuwenswarm-agents-swarm"></a>

## jiuwenswarm/agents/swarm

### 开发中 (active)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261204-1106-subagent-catalog-extension](active/D-20261204-1106-subagent-catalog-extension/design.md) | 扩展包增删 SubAgent 的事件扩展方案 | in-development | 聪 | harness | 2026-12-15 |

<a id="module-jiuwenswarm-code-agent"></a>

## jiuwenswarm/code-agent

### 开发中 (active)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261229-1608-subagent-execution-environment](active/D-20261229-1608-subagent-execution-environment/design.md) | Swarm 子 Agent 的工具执行环境继承 | in-development | 聪 | harness | 2026-12-29 |

<a id="module-jiuwenswarm-server-runtime"></a>

## jiuwenswarm/server/runtime

### 开发中 (active)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261204-1106-subagent-catalog-extension](active/D-20261204-1106-subagent-catalog-extension/design.md) | 扩展包增删 SubAgent 的事件扩展方案 | in-development | 聪 | harness | 2026-12-15 |

<a id="module-jiuwenswarm-symphony-integration"></a>

## jiuwenswarm/symphony-integration

### 开发中 (active)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261229-1608-subagent-execution-environment](active/D-20261229-1608-subagent-execution-environment/design.md) | Swarm 子 Agent 的工具执行环境继承 | in-development | 聪 | harness | 2026-12-29 |

<a id="module-llm"></a>

## llm

### 开发中 (active)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261229-1821-chat-effort-templates](active/D_20261229_1821_chat-effort-templates/design.md) | 自定义 Chat Completions 推理参数模板 | in-development | lizhiyuan | core | 2026-12-29 |

### 开发后 (archive)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261111-1708-routed-model-identity](archive/D_20261111_1708_routed-model-identity/design.md) | 模型组实际路由模型标识 | shipped | henry hu | core | 2026-11-11 |

<a id="module-observability"></a>

## observability

### 开发后 (archive)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261111-1708-routed-model-identity](archive/D_20261111_1708_routed-model-identity/design.md) | 模型组实际路由模型标识 | shipped | henry hu | core | 2026-11-11 |

<a id="module-persistent-agent"></a>

## persistent-agent

### 开发后 (archive)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261106-1641-persistent-agent-execution-and-context](archive/D_20261106_1641_persistent-agent-execution-context/design.md) | Persistent Agent 上下文、窗口与会话历史 | shipped | henry hu | harness | 2026-11-06 |
| [D-20261106-1713-persistent-agent-construction-and-isolation](archive/D_20261106_1713_persistent-agent-construction-and-isolation/design.md) | Persistent Agent 构造、协议与调用隔离 | shipped | henry hu | harness | 2026-11-06 |
| [D-20261106-1713-persistent-agent-execution-and-confirmation](archive/D_20261106_1713_persistent-agent-execution-and-confirmation/design.md) | Persistent Agent 执行入口与原生确认恢复 | shipped | henry hu | harness | 2026-11-06 |
| [D-20261106-1713-persistent-agent-execution-log-and-continuation](archive/D_20261106_1713_persistent-agent-execution-log-and-resume/design.md) | Persistent Agent 执行日志与续做 | shipped | henry hu | harness | 2026-11-06 |
| [D-20261106-1713-persistent-agent-group-participation](archive/D_20261106_1713_persistent-agent-group-participation/design.md) | Persistent Agent 群消息参与判断 | shipped | henry hu | harness | 2026-11-06 |
| [D-20261106-1713-persistent-agent-group-history-and-sharing](archive/D_20261106_1713_persistent-agent-group-search-and-share/design.md) | Persistent Agent 群历史检索与分享确认 | shipped | henry hu | harness | 2026-11-06 |
| [D-20261106-1713-persistent-agent-output-and-file-handoff](archive/D_20261106_1713_persistent-agent-result-handoff/design.md) | Persistent Agent 结果与文件交接 | shipped | henry hu | harness | 2026-11-06 |
| [D-20261106-1713-persistent-agent-workspace-and-tool-effects](archive/D_20261106_1713_persistent-agent-workspace-and-tool-effects/design.md) | Persistent Agent 工作空间访问与工具副作用 | shipped | henry hu | harness | 2026-11-06 |

<a id="module-subagents"></a>

## subagents

### 开发中 (active)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261229-1608-subagent-execution-environment](active/D-20261229-1608-subagent-execution-environment/design.md) | Swarm 子 Agent 的工具执行环境继承 | in-development | 聪 | harness | 2026-12-29 |

### 开发后 (archive)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261113-0933-desktop-delegation](archive/D_20261113_0933_desktop-delegation/design.md) | Harness 桌面委派与续跑 | shipped | henry hu | harness | 2026-11-13 |

<a id="module-swarmflow"></a>

## swarmflow

### 开发中 (active)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261218-1029-swarmflow-standalone-experts](active/D-20261218-1029-swarmflow-standalone-experts/design.md) | SwarmFlow 独立专家与第三方 Harness 接入方案 | in-development | wangcan103 | core | 2026-12-25 |

### 开发后 (archive)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261113-0933-orchestration-and-worker](archive/D_20261113_0933_orchestration-and-worker/design.md) | SwarmFlow 编排与单次 Worker 执行 | shipped | henry hu | core | 2026-11-16 |
| [D-20261111-1704-progress-events](archive/D_20261111_1704_progress-events/design.md) | SwarmFlow 验证与 Fork 进度事件 | superseded | henry hu | core | 2026-11-13 |

<a id="module-symphony"></a>

## symphony

### 开发中 (active)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261221-1454-compose-experience](active/D-20261221-1454-compose-experience/design.md) | Symphony 编排经验统一路由 | in-development | lin-xiaoyu | core | 2026-12-21 |

<a id="module-ttse"></a>

## ttse

### 开发中 (active)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261230-1218-team-completed-trajectory](active/D-20261230-1218-team-completed-trajectory/design.md) | 团队完成事件与授权轨迹读取 | in-development | xinyang_bali | core | 2026-12-30 |

### 开发后 (archive)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261111-1704-ttse-plugin-lifecycle](archive/D_20261111_1704_ttse-plugin-lifecycle/design.md) | TTSE 文件 Rail 装配与关闭 | shipped | henry hu | harness | 2026-11-13 |
| [D-20261113-0933-experience-bank](archive/D_20261113_0933_ttse-experience-bank/design.md) | TTSE 经验库写入与按需检索 | shipped | henry hu | memory | 2026-11-13 |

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
