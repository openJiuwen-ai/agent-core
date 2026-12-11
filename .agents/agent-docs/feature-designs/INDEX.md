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
| [agent-evolving](#module-agent-evolving) |
| [agent-teams](#module-agent-teams) |
| [browser-automation](#module-browser-automation) |
| [context-engine](#module-context-engine) |
| [events](#module-events) |
| [external-harness](#module-external-harness) |
| [harness](#module-harness) |
| [llm](#module-llm) |
| [observability](#module-observability) |
| [persistent-agent](#module-persistent-agent) |
| [session](#module-session) |
| [single-agent](#module-single-agent) |
| [subagents](#module-subagents) |
| [swarmflow](#module-swarmflow) |
| [ttse](#module-ttse) |
| [未分类](#module-unclassified) |

<a id="module-agent-evolving"></a>

## agent-evolving

### 开发中 (active)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261112-1120-goal-assessment-isolation](active/D_20261112_1120_goal-assessment-isolation/design.md) | Goal 独立评估的轨迹与执行上下文隔离 | in-development | alan_cheng | observability | 2026-11-12 |

### 开发后 (archive)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261107-1635-trajectory-projection-evolution-rl](archive/D_20260915_trajectory-projection/design.md) | 轨迹投影：把 OTel 标准轨迹投影为自演进与在线 AgentRL 输入 | shipped | @alan_cheng | observability | 2026-09-15 |
| [D-20261110-0548-review-feedback-evolution](archive/D_review-feedback-evolution/design.md) | Team 审核反馈与 Skill 演进 | shipped | henry hu | core | 2026-11-10 |

<a id="module-agent-teams"></a>

## agent-teams

### 开发前 (proposals)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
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
| [D-20261107-1635-native-harness-async-tool-control-and-spill](archive/D_20260622_native-harness-async-tool-control-and-spill/design.md) | NativeHarness 异步工具管控与结果溢写 | shipped | @alan_cheng | harness | 2026-06-24 |
| [D-20261107-1635-evolvable-team-workspace](archive/D_20260812_team-workspace-evolution/design.md) | 可演进 Team 工作区 | shipped | @xiajing | core | 2026-08-20 |
| [D-20261107-1635-agent-team-scheduled-dispatch](archive/D_20260820_team-task-graph-scheduling/design.md) | Team 任务图调度与验证闭环 | shipped | @alan_cheng | scheduler | 2026-11-09 |
| [D-20261107-1635-third-party-agent-reliability](archive/D_20260821_external-sdk-reliability/design.md) | Team 外部 SDK 成员可靠性 | shipped | @zhanglongmin | core | 2026-08-31 |
| [D-20261107-1635-swarmflow-team-runtime-binding](archive/D_20260905_swarmflow-team-lifecycle/design.md) | SwarmFlow 启停与 Team 生命周期联动 | shipped | @chenchunzhou | core | 2026-09-18 |
| [D-20261107-1635-team-model-group](archive/D_20260914_team-model-group-allocation/design.md) | Team 模式模型组接入与成员模型分配 | shipped | @<huanghao> | core | 2026-09-14 |
| [D-20261107-1635-trajectory-observability-framework](archive/D_20260915_otel-trajectory-collection/design.md) | 轨迹观测框架：基于 OTel GenAI 语义约定的 Harness 与 Team 轨迹采集和处理 | shipped | @alan_cheng | observability | 2026-09-15 |
| [D-20261107-1635-swarmchat-design](archive/D_20260930_swarmchat-group-chat/design.md) | Team 群聊设计 | shipped | 待确认 | — | 2026-09-30 |
| [D-20261107-1635-teammate-swarmflow-orchestration](archive/D_20261027_teammate-swarmflow/design.md) | Team 成员 SwarmFlow 工具接入 | shipped | @xiajing | core | 2026-11-13 |
| [D-20261125-1052-team-reliability-harness-events](archive/D_20261125_1052_team-reliability-harness-events/design.md) | Team 可靠性检测器与成员 Harness 创建扩展事件 | shipped | zhanglongmin | core | 2026-11-25 |
| [D-20261125-1951-team-extension-mechanism](archive/D_20261125_1951_team-extension-mechanism/design.md) | Team 扩展机制设计（事件 + Ops + 成员接入） | shipped | zhanglongmin | core | 2026-11-25 |
| [D-20261109-1717-autonomous-task-board](archive/D_autonomous-task-board/design.md) | 自主模式任务板与唤醒 | shipped | henry hu | scheduler | 2026-11-09 |
| [D-20261110-0327-bridge-relay](archive/D_bridge-relay/design.md) | Team Bridge 成员与远端文本中继 | shipped | henry hu | messaging | 2026-11-10 |
| [D-20261110-0327-external-direct-access](archive/D_external-direct-access/design.md) | Team 外部直连接入 | shipped | henry hu | protocol | 2026-11-10 |
| [D-20261109-1431-external-harness-members](archive/D_external-harness-members/design.md) | Team 外部 Harness 成员接入 | shipped | henry hu | harness | 2026-11-09 |
| [D-20261109-1458-hitt-human-members](archive/D_hitt-human-members/design.md) | HITT 人类成员与交互 | shipped | henry hu | messaging | 2026-11-09 |
| [D-20261110-0034-inbound-rendering](archive/D_inbound-rendering/design.md) | Team 入站消息渲染与时间语义 | shipped | henry hu | messaging | 2026-11-13 |
| [D-20261110-0005-member-context](archive/D_member-context/design.md) | Team 成员身份与上下文投递 | shipped | henry hu | core | 2026-11-10 |
| [D-20261109-1609-member-fork](archive/D_member-fork/design.md) | Team 成员 Fork 与上下文继承 | shipped | henry hu | core | 2026-11-09 |
| [D-20261113-0907-member-paths-and-deliverables](archive/D_member-paths-and-deliverables/design.md) | Team 成员执行环境与交付 | shipped | henry hu | core | 2026-11-13 |
| [D-20261110-0131-member-reliability](archive/D_member-reliability/design.md) | Team 成员行为异常检测与处置 | shipped | henry hu | core | 2026-11-10 |
| [D-20261109-2345-member-startup](archive/D_member-startup/design.md) | Team 成员登记与启动 | shipped | henry hu | core | 2026-11-09 |
| [D-20261109-2306-member-stream](archive/D_member-stream/design.md) | Team 成员流与诊断日志 | shipped | henry hu | core | 2026-11-09 |
| [D-20261109-2328-message-delivery](archive/D_message-delivery/design.md) | Team 消息投递契约 | shipped | henry hu | messaging | 2026-11-09 |
| [D-20261113-0933-monitor-message-view](archive/D_monitor-message-view/design.md) | Team Monitor 消息可见性与查询投影 | shipped | henry hu | observability | 2026-11-13 |
| [D-20261109-1431-native-harness-runtime](archive/D_native-harness-runtime/design.md) | NativeHarness 执行与恢复 | shipped | henry hu | harness | 2026-11-16 |
| [D-20261109-1735-org-task-summary](archive/D_org-task-summary/design.md) | 跨团队任务协作与汇总 | shipped | henry hu | scheduler | 2026-11-09 |
| [D-20261111-1704-plan-and-approval](archive/D_plan-and-approval/design.md) | Team 计划与成员审批 | shipped | henry hu | core | 2026-11-11 |
| [D-20261110-0548-review-feedback-evolution](archive/D_review-feedback-evolution/design.md) | Team 审核反馈与 Skill 演进 | shipped | henry hu | core | 2026-11-10 |
| [D-20261111-1708-routed-model-identity](archive/D_routed-model-identity/design.md) | 模型组实际路由模型标识 | shipped | henry hu | core | 2026-11-11 |
| [D-20261109-2248-runtime-lifecycle](archive/D_runtime-lifecycle/design.md) | Team 运行会话与生命周期 | shipped | henry hu | core | 2026-11-16 |
| [D-20261110-0548-skill-visibility](archive/D_skill-visibility/design.md) | Team Skill 单库与可见性 | shipped | henry hu | core | 2026-11-10 |
| [D-20261109-1544-subtask-resume](archive/D_subtask-resume/design.md) | 调度成员子任务与父任务恢复 | shipped | henry hu | scheduler | 2026-11-16 |
| [D-20261113-0933-task-revision](archive/D_task-revision/design.md) | Team 任务修订与过期复核 | shipped | henry hu | scheduler | 2026-11-16 |
| [D-20261110-2146-tiny-agent](archive/D_tiny-agent/design.md) | Team Tiny Agent 执行与生命周期 | shipped | henry hu | core | 2026-11-10 |
| [D-20261111-1712-tool-assembly-and-policy](archive/D_tool-assembly-and-policy/design.md) | Team 工具装配与准则披露 | shipped | henry hu | core | 2026-11-11 |
| [D-20261107-1635-swarmflow-agent-group-expert-worker](archive/D_20261014_swarmflow-expert-template-worker/design.md) | SwarmFlow 专家模板 Worker | superseded | @chenchunzhou | core | 2026-11-16 |
| [D-20261109-2238-idle-completion](archive/D_idle-completion/design.md) | Team 空闲、完成与自动暂停 | superseded | henry hu | core | 2026-11-13 |
| [D-20261110-0110-input-batching](archive/D_input-batching/design.md) | Team 输入批次与消费配额 | superseded | henry hu | scheduler | 2026-11-13 |
| [D-20261111-1704-member-execution-boundaries](archive/D_member-execution-boundaries/design.md) | Team 成员权限与执行隔离 | superseded | henry hu | core | 2026-11-13 |

<a id="module-browser-automation"></a>

## browser-automation

### 开发后 (archive)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261109-1247-execution-and-recovery](archive/D_browser-execution-and-recovery/design.md) | 浏览器执行与恢复 | shipped | henry hu | harness | 2026-11-13 |
| [D-20261113-0933-model-usage](archive/D_browser-model-usage/design.md) | 浏览器模型用量计量 | superseded | henry hu | observability | 2026-11-13 |

<a id="module-context-engine"></a>

## context-engine

### 开发中 (active)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261127-1102-responses-native-support](active/D_20261127_1102_responses-native-support/design.md) | Native Responses API support in agent-core (issue 2898) | in-development | AlbertYulius | core | 2026-12-09 |

### 开发后 (archive)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261107-1635-trajectory-observability-framework](archive/D_20260915_otel-trajectory-collection/design.md) | 轨迹观测框架：基于 OTel GenAI 语义约定的 Harness 与 Team 轨迹采集和处理 | shipped | @alan_cheng | observability | 2026-09-15 |

<a id="module-events"></a>

## events

### 开发中 (active)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261125-1725-team-prompt-event-identity](active/D_20261125_1725_team-prompt-event-identity/design.md) | Team 子 Agent Prompt 事件与复合身份恢复设计方案 | in-development | yangzequ | core | 2026-11-25 |

<a id="module-external-harness"></a>

## external-harness

### 开发中 (active)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261110-1839-leader-external-harness](active/D_20261110_1839_leader-external-harness/design.md) | Leader 三方 Harness 插拔设计方案 | in-development | alan_cheng | harness | 2026-11-10 |

### 开发后 (archive)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261107-1635-third-party-agent-reliability](archive/D_20260821_external-sdk-reliability/design.md) | Team 外部 SDK 成员可靠性 | shipped | @zhanglongmin | core | 2026-08-31 |
| [D-20261109-1431-protocol-and-providers](archive/D_harness-protocol-and-providers/design.md) | Harness 协议与 Provider 扩展 | shipped | henry hu | protocol | 2026-11-10 |

<a id="module-harness"></a>

## harness

### 开发中 (active)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261110-1839-leader-external-harness](active/D_20261110_1839_leader-external-harness/design.md) | Leader 三方 Harness 插拔设计方案 | in-development | alan_cheng | harness | 2026-11-10 |
| [D-20261110-1903-team-goal-mode](active/D_20261110_1903_team-goal-mode/design.md) | Team Leader 与成员 Goal 模式设计方案 | in-development | alan_cheng | harness | 2026-11-10 |
| [D-20261112-1120-goal-assessment-isolation](active/D_20261112_1120_goal-assessment-isolation/design.md) | Goal 独立评估的轨迹与执行上下文隔离 | in-development | alan_cheng | observability | 2026-11-12 |
| [D-20261125-1725-team-prompt-event-identity](active/D_20261125_1725_team-prompt-event-identity/design.md) | Team 子 Agent Prompt 事件与复合身份恢复设计方案 | in-development | yangzequ | core | 2026-11-25 |
| [D-20261127-1102-responses-native-support](active/D_20261127_1102_responses-native-support/design.md) | Native Responses API support in agent-core (issue 2898) | in-development | AlbertYulius | core | 2026-12-09 |

### 开发后 (archive)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261107-1635-native-harness-async-tool-control-and-spill](archive/D_20260622_native-harness-async-tool-control-and-spill/design.md) | NativeHarness 异步工具管控与结果溢写 | shipped | @alan_cheng | harness | 2026-06-24 |
| [D-20261107-1635-trajectory-observability-framework](archive/D_20260915_otel-trajectory-collection/design.md) | 轨迹观测框架：基于 OTel GenAI 语义约定的 Harness 与 Team 轨迹采集和处理 | shipped | @alan_cheng | observability | 2026-09-15 |
| [D-20261107-1635-trajectory-projection-evolution-rl](archive/D_20260915_trajectory-projection/design.md) | 轨迹投影：把 OTel 标准轨迹投影为自演进与在线 AgentRL 输入 | shipped | @alan_cheng | observability | 2026-09-15 |
| [D-20261113-0933-agent-assembly](archive/D_agent-assembly/design.md) | Harness 声明式装配与可选 Rail | shipped | henry hu | harness | 2026-11-13 |
| [D-20261113-0933-deep-agent-completion](archive/D_deep-agent-completion/design.md) | DeepAgent 执行收尾与结果交付 | shipped | henry hu | harness | 2026-11-13 |
| [D-20261109-1431-protocol-and-providers](archive/D_harness-protocol-and-providers/design.md) | Harness 协议与 Provider 扩展 | shipped | henry hu | protocol | 2026-11-10 |
| [D-20261109-1431-native-harness-runtime](archive/D_native-harness-runtime/design.md) | NativeHarness 执行与恢复 | shipped | henry hu | harness | 2026-11-16 |
| [D-20261110-0548-review-feedback-evolution](archive/D_review-feedback-evolution/design.md) | Team 审核反馈与 Skill 演进 | shipped | henry hu | core | 2026-11-10 |
| [D-20261111-1708-routed-model-identity](archive/D_routed-model-identity/design.md) | 模型组实际路由模型标识 | shipped | henry hu | core | 2026-11-11 |
| [D-20261113-0933-tool-discovery-and-results](archive/D_tool-discovery-and-results/design.md) | Harness 工具发现与模型侧结果 | shipped | henry hu | harness | 2026-11-13 |
| [D-20261111-1704-ttse-plugin-lifecycle](archive/D_ttse-plugin-lifecycle/design.md) | TTSE 文件 Rail 装配与关闭 | shipped | henry hu | harness | 2026-11-13 |
| [D-20261113-0907-web-search-dispatch](archive/D_web-search-dispatch/design.md) | Harness Web 检索配置与派发 | shipped | henry hu | harness | 2026-11-13 |

<a id="module-llm"></a>

## llm

### 开发中 (active)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261112-1120-goal-assessment-isolation](active/D_20261112_1120_goal-assessment-isolation/design.md) | Goal 独立评估的轨迹与执行上下文隔离 | in-development | alan_cheng | observability | 2026-11-12 |
| [D-20261127-1102-responses-native-support](active/D_20261127_1102_responses-native-support/design.md) | Native Responses API support in agent-core (issue 2898) | in-development | AlbertYulius | core | 2026-12-09 |

### 开发后 (archive)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261107-1635-trajectory-observability-framework](archive/D_20260915_otel-trajectory-collection/design.md) | 轨迹观测框架：基于 OTel GenAI 语义约定的 Harness 与 Team 轨迹采集和处理 | shipped | @alan_cheng | observability | 2026-09-15 |
| [D-20261111-1708-routed-model-identity](archive/D_routed-model-identity/design.md) | 模型组实际路由模型标识 | shipped | henry hu | core | 2026-11-11 |

<a id="module-observability"></a>

## observability

### 开发中 (active)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261112-1120-goal-assessment-isolation](active/D_20261112_1120_goal-assessment-isolation/design.md) | Goal 独立评估的轨迹与执行上下文隔离 | in-development | alan_cheng | observability | 2026-11-12 |

### 开发后 (archive)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261107-1635-trajectory-observability-framework](archive/D_20260915_otel-trajectory-collection/design.md) | 轨迹观测框架：基于 OTel GenAI 语义约定的 Harness 与 Team 轨迹采集和处理 | shipped | @alan_cheng | observability | 2026-09-15 |
| [D-20261107-1635-trajectory-export-langfuse-otel](archive/D_20260915_trajectory-langfuse-and-otlp-export/design.md) | 轨迹导出：Langfuse 适配与 OTel 兼容平台上报（含文件 WAL 与离线导入） | shipped | @alan_cheng | observability | 2026-09-15 |
| [D-20261111-1708-routed-model-identity](archive/D_routed-model-identity/design.md) | 模型组实际路由模型标识 | shipped | henry hu | core | 2026-11-11 |

<a id="module-persistent-agent"></a>

## persistent-agent

### 开发后 (archive)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261106-1713-persistent-agent-group-participation](archive/D_20261009_persistent-agent-group-participation/design.md) | Persistent Agent 群消息参与判断 | shipped | henry hu | harness | 2026-11-06 |
| [D-20261106-1713-persistent-agent-output-and-file-handoff](archive/D_20261014_persistent-agent-result-handoff/design.md) | Persistent Agent 结果与文件交接 | shipped | henry hu | harness | 2026-11-06 |
| [D-20261106-1713-persistent-agent-execution-log-and-continuation](archive/D_20261015_persistent-agent-execution-log-and-resume/design.md) | Persistent Agent 执行日志与续做 | shipped | henry hu | harness | 2026-11-06 |
| [D-20261106-1713-persistent-agent-construction-and-isolation](archive/D_persistent-agent-construction-and-isolation/design.md) | Persistent Agent 构造、协议与调用隔离 | shipped | henry hu | harness | 2026-11-06 |
| [D-20261106-1713-persistent-agent-execution-and-confirmation](archive/D_persistent-agent-execution-and-confirmation/design.md) | Persistent Agent 执行入口与原生确认恢复 | shipped | henry hu | harness | 2026-11-06 |
| [D-20261106-1641-persistent-agent-execution-and-context](archive/D_persistent-agent-execution-context/design.md) | Persistent Agent 上下文、窗口与会话历史 | shipped | henry hu | harness | 2026-11-06 |
| [D-20261106-1713-persistent-agent-group-history-and-sharing](archive/D_persistent-agent-group-search-and-share/design.md) | Persistent Agent 群历史检索与分享确认 | shipped | henry hu | harness | 2026-11-06 |
| [D-20261106-1713-persistent-agent-workspace-and-tool-effects](archive/D_persistent-agent-workspace-and-tool-effects/design.md) | Persistent Agent 工作空间访问与工具副作用 | shipped | henry hu | harness | 2026-11-06 |

<a id="module-session"></a>

## session

### 开发中 (active)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261125-1725-team-prompt-event-identity](active/D_20261125_1725_team-prompt-event-identity/design.md) | Team 子 Agent Prompt 事件与复合身份恢复设计方案 | in-development | yangzequ | core | 2026-11-25 |
| [D-20261127-1102-responses-native-support](active/D_20261127_1102_responses-native-support/design.md) | Native Responses API support in agent-core (issue 2898) | in-development | AlbertYulius | core | 2026-12-09 |

<a id="module-single-agent"></a>

## single-agent

### 开发中 (active)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261125-1725-team-prompt-event-identity](active/D_20261125_1725_team-prompt-event-identity/design.md) | Team 子 Agent Prompt 事件与复合身份恢复设计方案 | in-development | yangzequ | core | 2026-11-25 |
| [D-20261127-1102-responses-native-support](active/D_20261127_1102_responses-native-support/design.md) | Native Responses API support in agent-core (issue 2898) | in-development | AlbertYulius | core | 2026-12-09 |

<a id="module-subagents"></a>

## subagents

### 开发后 (archive)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261113-0933-desktop-delegation](archive/D_desktop-delegation/design.md) | Harness 桌面委派与续跑 | shipped | henry hu | harness | 2026-11-13 |

<a id="module-swarmflow"></a>

## swarmflow

### 开发后 (archive)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261107-1635-swarmflow-interruption-recovery-and-durable-state](archive/D_20260608_swarmflow-durable-run-recovery/design.md) | SwarmFlow 中断恢复与崩溃可恢复状态持久化 | shipped | @alan_cheng | core | 2026-11-16 |
| [D-20261107-1635-swarmflow-stateful-sessions-and-human](archive/D_20260608_swarmflow-sessions-and-human-input/design.md) | SwarmFlow 有状态会话与人机交互编排 | shipped | @alan_cheng | core | 2026-06-24 |
| [D-20261107-1635-swarmflow-nested-workflow-and-hardening](archive/D_20260616_swarmflow-nested-workflow-guards/design.md) | SwarmFlow 嵌套工作流调用与执行加固 | shipped | @alan_cheng | core | 2026-06-24 |
| [D-20261107-1635-swarmflow-concurrency-governor](archive/D_20260622_swarmflow-concurrency-governor/design.md) | SwarmFlow 并发治理 | shipped | @chenchunzhou | harness | 2026-07-18 |
| [D-20261107-1635-swarmflow-script-enhancement-and-cc-alignment](archive/D_20260622_swarmflow-script-api-and-guards/design.md) | SwarmFlow 脚本定义增强与 Claude Code 工具对齐 | shipped | @alan_cheng | tooling | 2026-06-24 |
| [D-20261107-1635-swarmflow-worker-decouple-from-team-db](archive/D_20260623_swarmflow-worker-db-decoupling/design.md) | SwarmFlow Worker 去团队成员化与会话存储解耦 | shipped | @alan_cheng | core | 2026-06-24 |
| [D-20261107-1635-swarmflow-dual-layer-budget](archive/D_20260814_swarmflow-dual-layer-budget/design.md) | SwarmFlow 双层预算与耗尽处理 | shipped | @wangcan103 | scheduler | 2026-08-18 |
| [D-20261107-1635-swarmflow-runtime-control-intents](archive/D_20260815_swarmflow-runtime-control-intents/design.md) | SwarmFlow 运行态控制意图 | shipped | @chenchunzhou | core | 2026-11-16 |
| [D-20261107-1635-swarmflow-session-fork](archive/D_20260817_swarmflow-session-fork/design.md) | SwarmFlow 有状态会话 fork（agent_session 上下文继承） | shipped | @sodawlh | core | 2026-08-21 |
| [D-20261107-1635-swarmflow-verify-primitive](archive/D_20260826_swarmflow-verify-primitive/design.md) | SwarmFlow 验证原语与结果结算 | shipped | @sodawlh | core | 2026-08-26 |
| [D-20261107-1635-swarmflow-team-runtime-binding](archive/D_20260905_swarmflow-team-lifecycle/design.md) | SwarmFlow 启停与 Team 生命周期联动 | shipped | @chenchunzhou | core | 2026-09-18 |
| [D-20261107-1635-swarmflow-operator-options](archive/D_20260914_swarmflow-operator-options/design.md) | SwarmFlow 算子选项校验与超时观测 | shipped | @wangcan103 | core | 2026-09-28 |
| [D-20261107-1635-swarmflow-toolsearch-and-thirdparty-agent](archive/D_20260918_swarmflow-tool-search-and-agent-type/design.md) | SwarmFlow 渐进工具暴露与三方 Agent 接入 | shipped | @chenchunzhou | core | 2026-09-29 |
| [D-20261107-1635-teammate-swarmflow-orchestration](archive/D_20261027_teammate-swarmflow/design.md) | Team 成员 SwarmFlow 工具接入 | shipped | @xiajing | core | 2026-11-13 |
| [D-20261113-0933-orchestration-and-worker](archive/D_orchestration-and-worker/design.md) | SwarmFlow 编排与单次 Worker 执行 | shipped | henry hu | core | 2026-11-16 |
| [D-20261107-1635-swarmflow-per-run-journal-wal-split](archive/D_20260916_swarmflow-per-run-journal-wal/design.md) | SwarmFlow Journal/WAL 按运行隔离 | superseded | @xiajing | core | 2026-09-16 |
| [D-20261107-1635-swarmflow-agent-group-expert-worker](archive/D_20261014_swarmflow-expert-template-worker/design.md) | SwarmFlow 专家模板 Worker | superseded | @chenchunzhou | core | 2026-11-16 |
| [D-20261111-1704-progress-events](archive/D_progress-events/design.md) | SwarmFlow 验证与 Fork 进度事件 | superseded | henry hu | core | 2026-11-13 |

<a id="module-ttse"></a>

## ttse

### 开发后 (archive)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261113-0933-experience-bank](archive/D_ttse-experience-bank/design.md) | TTSE 经验库写入与按需检索 | shipped | henry hu | memory | 2026-11-13 |
| [D-20261111-1704-ttse-plugin-lifecycle](archive/D_ttse-plugin-lifecycle/design.md) | TTSE 文件 Rail 装配与关闭 | shipped | henry hu | harness | 2026-11-13 |

<a id="module-unclassified"></a>

## 未分类

### 开发前 (proposals)

| ID | 标题 | 状态 | 作者 | 领域 | 更新日期 |
|---|---|---|---|---|---|
| [D-20261107-1635-sample-design](proposals/D_20260615_sample-design/design.md) | 示例设计文档（脚手架自带，可删除） | draft | @your-handle | core | 2026-06-15 |
