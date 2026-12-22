---
author: sync_documents.py
title: 实施与决策 F索引
generated: true
---

# 实施与决策 F索引

由 sync_documents.py 从文档 frontmatter 自动生成；请修改源文档后重新生成，不手工维护。

按模块分组；跨模块文档在各相关分组展示。

## 模块导航

| 模块 |
|---|
| [agent_evolving/trajectory](#module-agent_evolving-trajectory) |
| [agent_evolving/ttse](#module-agent_evolving-ttse) |
| [agent_teams](#module-agent_teams) |
| [agent_teams/harness](#module-agent_teams-harness) |
| [agent_teams/memory](#module-agent_teams-memory) |
| [agent_teams/observability](#module-agent_teams-observability) |
| [agent_teams/rails](#module-agent_teams-rails) |
| [agent_teams/security](#module-agent_teams-security) |
| [core.runner.resources_manager](#module-core-runner-resources_manager) |
| [core.session.tracer](#module-core-session-tracer) |
| [core/common/logging](#module-core-common-logging) |
| [core/context_engine](#module-core-context_engine) |
| [core/events](#module-core-events) |
| [core/foundation/llm](#module-core-foundation-llm) |
| [core/foundation/tool](#module-core-foundation-tool) |
| [core/foundation/tool/mcp](#module-core-foundation-tool-mcp) |
| [core/runner](#module-core-runner) |
| [core/session](#module-core-session) |
| [core/session/checkpointer](#module-core-session-checkpointer) |
| [core/single_agent](#module-core-single_agent) |
| [core/single_agent/agents](#module-core-single_agent-agents) |
| [core/sys_operation](#module-core-sys_operation) |
| [extension-management](#module-extension-management) |
| [extensions.tracer_otel](#module-extensions-tracer_otel) |
| [extensions/observability](#module-extensions-observability) |
| [extensions/tracer_otel](#module-extensions-tracer_otel) |
| [harness](#module-harness) |
| [harness/moa](#module-harness-moa) |
| [harness/observability](#module-harness-observability) |
| [harness/rails](#module-harness-rails) |
| [harness/rails/evolution](#module-harness-rails-evolution) |
| [harness/rails/security](#module-harness-rails-security) |
| [harness/rails/skills](#module-harness-rails-skills) |
| [harness/security](#module-harness-security) |
| [harness/subagents](#module-harness-subagents) |
| [harness/tools/browser_move](#module-harness-tools-browser_move) |
| [harness/tools/browser_move/playwright_runtime](#module-harness-tools-browser_move-playwright_runtime) |
| [harness/tools/shell](#module-harness-tools-shell) |
| [harness/tools/shell/bash](#module-harness-tools-shell-bash) |
| [harness_providers](#module-harness_providers) |
| [jiuwenswarm/agents/harness](#module-jiuwenswarm-agents-harness) |
| [jiuwenswarm/extensions_v2/management](#module-jiuwenswarm-extensions_v2-management) |
| [jiuwenswarm/server/runtime/agent_adapter](#module-jiuwenswarm-server-runtime-agent_adapter) |
| [persistent-agent](#module-persistent-agent) |
| [rsi/harness_rsi/evaluator](#module-rsi-harness_rsi-evaluator) |
| [symphony](#module-symphony) |
| [未分类](#module-unclassified) |

<a id="module-agent_evolving-trajectory"></a>

## agent_evolving/trajectory

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261112_1120_goal-assessment-isolation](F_20261112_1120_goal-assessment-isolation.md) | F | Goal 评估调用的观测隔离实施 | alan_cheng | [D-20261112-1120-goal-assessment-isolation](../designs/active/D_20261112_1120_goal-assessment-isolation/design.md) |
| [F_20261123_1139_trajectory-sequence-store](F_20261123_1139_trajectory-sequence-store.md) | F | 演进轨迹消息序列共享 | zhangzhongteng | 无独立 D：依据用户在本次任务中提供并要求执行的方案，无独立 D 文件。 |

<a id="module-agent_evolving-ttse"></a>

## agent_evolving/ttse

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261029_1036_ttse-consult-prerequisites](F_20261029_1036_ttse-consult-prerequisites.md) | F | TTSE 经验检索前置提示词约束 | xinyang_bali | 无独立 D：根据用户明确要求加强复杂任务及使用 skill 前的经验检索提示词，属于局部提示词调整，无独立设计。 |
| [F_20261031_1022_ttse-unbounded-bank](F_20261031_1022_ttse-unbounded-bank.md) | F | 移除 TTSE 经验库条数上限 | xinyang_bali | 无独立 D：用户明确要求取消 max_facts 和 max_tips 上限，属于局部配置和写入策略调整，无独立设计。 |

<a id="module-agent_teams"></a>

## agent_teams

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_01_coordination-protocol-cleanup](F_20260509_coordination-protocol-cleanup.md) | F | Coordination Protocol Cleanup | alan_cheng | 待核实 |
| [F_02_member-attributed-streaming](F_20260509_member-attributed-streaming.md) | F | Member-Attributed Streaming | alan_cheng | 待核实 |
| [F_03_drop-factory-lifecycle-wrappers](F_20260509_drop-factory-lifecycle-wrappers.md) | F | Drop factory.py: lifecycle wrappers fold into runtime/ | alan_cheng | 待核实 |
| [F_04_hitt-human-in-the-team](F_20260512_hitt-human-in-the-team.md) | F | HITT — Human in the Team | alan_cheng | 待核实 |
| [F_05_lifecycle-finalize-relocation](F_20260512_lifecycle-finalize-relocation.md) | F | Lifecycle Finalize Relocation: kernel → runtime manager + warm-path removal | alan_cheng | 待核实 |
| [F_06_name-old-session-recover](F_20260513_name-old-session-recover.md) | F | run_agent_team* input contract collapse to `spec+new_session` / `name+old_session` | alan_cheng | 待核实 |
| [F_07_bridge-agent](F_20260513_bridge-agent.md) | F | Bridge Agent — 桥接外部独立 Agent | 待确认 | 待核实 |
| [F_07_team-completion-events](F_20260514_team-completion-events.md) | F | Team Completion Events | alan_cheng | 待核实 |
| [F_08_default-team-mode-hybrid](F_20260514_default-team-mode-hybrid.md) | F | 默认 team_mode 从 predefined 改为 hybrid | alan_cheng | 待核实 |
| [F_09_team-stream-logging](F_20260515_team-stream-logging.md) | F | Team Stream Logging | alan_cheng | 待核实 |
| [F_100_harness-system-prompt-modes](F_20260911_harness-system-prompt-modes.md) | F | Codex / DSH 系统提示词保留与替换模式 | alan_cheng | 待核实 |
| [F_100_swarmflow-verify-fork-progress-events](F_20260918_swarmflow-verify-fork-progress-events.md) | F | Swarmflow verify/fork 结构化进度事件（VERIFY_STARTED/COMPLETED + fork 父标识） | hwxiajing | 待核实 |
| [F_100_team-extension-wiring](F_20261024_team-extension-mechanism_team-extension-wiring.md) | F | Team 扩展机制接入（契约层 + 成员侧接线） | zhanglongmin | [D-20261125-1951-team-extension-mechanism](../designs/archive/D_20261125_1951_team-extension-mechanism/design.md) |
| [F_101_portable-skills-for-external-harnesses](F_20260911_portable-skills-for-external-harnesses.md) | F | 三方 Harness 的 Portable Skills | alan_cheng | 待核实 |
| [F_109_send-message-recipient-parameter-split](F_20260901_send-message-recipient-parameter-split.md) | F | `send_message` 收件参数分离 | alan_cheng | 待核实 |
| [F_10_temporary-leader-clean-team-stream-end](F_20260514_temporary-leader-clean-team-stream-end.md) | F | 临时团队 leader clean_team 后确定性结束自身 stream | alan_cheng | 待核实 |
| [F_110_genai-semconv-canonicalization](F_20260903_genai-semconv-canonicalization.md) | F | GenAI Semantic Conventions 全链路统一 | alan_cheng | 待核实 |
| [F_110_swarmflow-team-runtime-binding](F_20260907_swarmflow-team-runtime-binding.md) | F | Swarmflow stop_all 与 progress script_path（team runtime binding 的 agent-core 侧） | chenchunzhou | 待核实 |
| [F_111_passive-human-member](F_20260911_passive-human-member.md) | F | F_111 — 被动人类成员与 tool call 透传协议 | alan_cheng | 待核实 |
| [F_112_group-conversation-and-delegation](F_20260917_group-conversation-and-delegation.md) | F | 群消息文件归档与成员通知 | openJiuwen-bot | 待核实 |
| [F_112_harness-protocol-trajectory-observation](F_20260917_harness-protocol-trajectory-observation.md) | F | F_112 三方 harness 成员的轨迹观测：协议事件驱动 | alan_cheng | 待核实 |
| [F_112_swarmflow-live-worker-activity](F_20260917_swarmflow-live-worker-activity.md) | F | Swarmflow 单轮 worker 实时活动（agent_activity） | openJiuwen-bot | 待核实 |
| [F_113_external-harness-builtin-model-selection](F_20260918_external-harness-builtin-model-selection.md) | F | F_113 三方 harness 成员的内置模型切换与 effort 调整 | alan_cheng | 待核实 |
| [F_113_swarmflow-worker-progressive-tool](F_20260920_swarmflow-worker-progressive-tool.md) | F | Swarmflow worker 渐进式工具暴露（team 级 opt-in） | chenchunzhou | 待核实 |
| [F_114_swarmflow-thirdparty-agent](F_20260921_swarmflow-thirdparty-agent.md) | F | Swarmflow 三方 Agent 接入（`options.agent_type` → Claude Code / Codex） | chenchunzhou | 待核实 |
| [F_114_team-tool-namespace-declaration](F_20260922_team-tool-namespace-declaration.md) | F | F_114 团队工具的命名空间声明：裸名归谁 | alan_cheng | 待核实 |
| [F_115_external-session-fork](F_20260921_external-session-fork.md) | F | 外部 swarmflow 会话的 fork（provider 原生分支） | chenchunzhou | 待核实 |
| [F_115_swarmflow-model-hint-fail-fast](F_20260929_swarmflow-model-hint-fail-fast.md) | F | Swarmflow Model Hint Fail-Fast（options-bag 值治理） | wangcan103 | 待核实 |
| [F_115_team-organization-develop-integration](F_20261007_team-organization-develop-integration.md) | F | Team Organization 合入 develop | ZezeChang | 待核实 |
| [F_116_summary-submission-closeout](F_20261008_summary-submission-closeout.md) | F | Summary Submission Closeout | ZezeChang | 待核实 |
| [F_116_swarmflow-thirdparty-model-source](F_20261008_swarmflow-thirdparty-model-source.md) | F | Swarmflow 三方节点的模型来源解析（`model` / `builtin_model` / `effort`，无回退） | chenchunzhou | 待核实 |
| [F_117_third-party-harness-provider-members](F_20261012_third-party-harness-provider-members.md) | F | F_117 三方 harness provider 作为团队外部成员 | alan_cheng | 待核实 |
| [F_118_swarmflow-agent-template-expert-worker](F_20261014_swarmflow-agent-template-expert-worker.md) | F | Swarmflow 专家 worker：`agent_template` 复用专家团成员 | chenchunzhou | 待核实 |
| [F_118_task-scoped-member-lifetime](F_20261013_task-scoped-member-lifetime.md) | F | 调度模式：任务内联成员与成员退场策略（短生命周期成员） | alan_cheng | 待核实 |
| [F_119_scheduled-completion-handoff-via-note](F_20261014_scheduled-completion-handoff-via-note.md) | F | 调度模式完成交接改走任务行：成员不再汇报完成，完成说明拆为摘要与详情 | alan_cheng | 待核实 |
| [F_11_leader-member-status-tracking](F_20260514_leader-member-status-tracking.md) | F | Leader Member Status Tracking | alan_cheng | 待核实 |
| [F_120_autonomous-completion-summary-and-note](F_20261014_autonomous-completion-summary-and-note.md) | F | 自主模式接入完成摘要与详情，两种模式统一取消完成汇报 | alan_cheng | 待核实 |
| [F_121_autonomous-leader-quiet-board-events](F_20261014_autonomous-leader-quiet-board-events.md) | F | 自主模式 leader 只为需要它决策的看板事件醒来 | alan_cheng | 待核实 |
| [F_122_framework-bootstrapped-generic-team](F_20261015_framework-bootstrapped-generic-team.md) | F | 调度模式：会话启动即由框架建队（通用团队，任务驱动组员） | alan_cheng | 待核实 |
| [F_123_team-tools-direct-under-progressive-exposure](F_20261015_team-tools-direct-under-progressive-exposure.md) | F | 团队协作工具在渐进式工具暴露下保持直达 | alan_cheng | 待核实 |
| [F_124_monitor-message-template-meta](F_20261016_monitor-message-template-meta.md) | F | Monitor 透出框架模板消息的 meta | alan_cheng | 待核实 |
| [F_125_team-expert-catalog-and-spawn](F_20261020_team-expert-catalog-and-spawn.md) | F | Team 专家目录与按模板拉起专家成员 | alan_cheng | 待核实 |
| [F_126_scheduled-member-peer-messaging](F_20261022_scheduled-member-peer-messaging.md) | F | 调度模式：可配置的成员间通信 | alan_cheng | 待核实 |
| [F_127_merge-spawn-external-cli-into-spawn-teammate](F_20261022_merge-spawn-external-cli-into-spawn-teammate.md) | F | `spawn_external_cli` 并入 `spawn_teammate` | alan_cheng | 待核实 |
| [F_128_scheduled-member-subtasks](F_20261023_scheduled-member-subtasks.md) | F | 调度模式：成员拆分子任务（父任务挂起 / 恢复） | alan_cheng | 待核实 |
| [F_129_task-revision-and-staleness](F_20261025_task-revision-and-staleness.md) | F | 任务版本与过期感知：任务被修改后，执行者一定能知道 | alan_cheng | 待核实 |
| [F_12_multicast-full-roster-rejection](F_20260515_multicast-full-roster-rejection.md) | F | 禁止覆盖全员的组播，强制改用广播 | alan_cheng | 待核实 |
| [F_13_human-agent-send-message](F_20260515_human-agent-send-message.md) | F | Human Agent — User-Driven `send_message` Relay | alan_cheng | 待核实 |
| [F_14_human-agent-team-event-rendering](F_20260516_human-agent-team-event-rendering.md) | F | Human Agent — Role-Aware Team Event Rendering | alan_cheng | 待核实 |
| [F_15_human-agent-role-persistence](F_20260516_human-agent-role-persistence.md) | F | Human Agent — Persist Role on Member Row | alan_cheng | 待核实 |
| [F_16_by-model-name-allocator-list-serialisation](F_20260516_by-model-name-allocator-list-serialisation.md) | F | ByModelNameAllocator List Serialisation | alan_cheng | 待核实 |
| [F_17_spawn-member-visibility-contract](F_20260516_spawn-member-visibility-contract.md) | F | spawn_member — Public / Private Visibility Contract in Tool Description | alan_cheng | 待核实 |
| [F_18_hide-human-agent-role-from-teammate](F_20260516_hide-human-agent-role-from-teammate.md) | F | Hide Human-Agent Role from Teammate Prompts (Switchable) | alan_cheng | 待核实 |
| [F_19_monitor-hide-dm-switch](F_20260517_monitor-hide-dm-switch.md) | F | Monitor `hide_dm` Switch | alan_cheng | 待核实 |
| [F_20261022_2319_inline-member-worktree-isolation](F_20261022_2319_inline-member-worktree-isolation.md) | F | 调度模式内联成员支持 worktree 隔离 | alan_cheng | 无独立 D：对 F_118 内联成员参数遗漏的小范围补齐，复用既有 `isolation` 契约，无独立设计 |
| [F_20261030_2012_teammate-swarmflow-orchestration](F_20261030_2012_teammate-swarmflow-orchestration.md) | F | 集群模式teammate支持swarmflow工具（agent-core 侧实现） | @xiajing | [SDD-0031](../designs/proposals/D_20261027_teammate-swarmflow-orchestration/design.md) |
| [F_20261103_0928_model-group-routed-model](F_20261103_0928_model-group-routed-model.md) | F | 模型组路由模型的全程命名与可观测 | hh0205 | 无独立 D：issue |
| [F_20261104_1721_session-execution-settings](F_20261104_1721_session-execution-settings.md) | F | 成员执行环境与会话设置持久化 | alan_cheng | 无独立 D：无独立 D；在现有 harness 工具调用与 team 会话存储契约上的小范围扩展。 |
| [F_20261106_1222_meeting-audio-queue](F_20261106_1222_meeting-audio-queue.md) | F | Meeting audio queue and host publication controls | Chu Phan Hien | 无独立 D：The meeting RFC is tracked in agent-core issue 1951. The feature record describes the SDK implementation and the agreed host publication boundary. |
| [F_20261110_1851_leader-external-harness](F_20261110_1851_leader-external-harness.md) | F | Leader 三方 Harness 插拔实施与决策归档 | alan_cheng | [D-20261110-1839-leader-external-harness](../designs/active/D_20261110_1839_leader-external-harness/design.md) |
| [F_20261110_1912_view-task-names-the-assignee-and-its-status](F_20261110_1912_view-task-names-the-assignee-and-its-status.md) | F | view_task 点名负责人及其成员状态 | alan_cheng | 无独立 D：小范围渲染与读取增强，方案在会话中与需求方确认，未单独立 D 文档 |
| [F_20261110_1922_team-goal-mode](F_20261110_1922_team-goal-mode.md) | F | Team Leader 与成员 Goal 模式实施与决策归档 | alan_cheng | [D-20261110-1903-team-goal-mode](../designs/active/D_20261110_1903_team-goal-mode/design.md) |
| [F_20261117_1752_host-managed-group-member](F_20261117_1752_host-managed-group-member.md) | F | 宿主管理群成员角色 | weichenhao | jiuwenclaw/D-20261116-1201-colleague-swarmchat-membership（非本仓或待定位） |
| [F_20261121_0906_group-member-notification](F_20261121_0906_group-member-notification.md) | F | 群聊成员通知入口实施记录 | weichenhao | [D-20261121-0832-group-member-notification](../designs/proposals/D_20261121_0832_group-member-notification/design.md) |
| [F_20261123_1059_external-member-execution-environment](F_20261123_1059_external-member-execution-environment.md) | F | 三方 harness 成员的执行环境注入 | alan_cheng | 无独立 D：无独立 D；把 F_20261104_1720 的成员执行环境扩展到三方 harness 成员，沿用既有 BuildContext 扩展点与 HarnessContext.env 协议字段。 |
| [F_20261125_1727_team-build-reliability-event](F_20261125_1727_team-reliability-harness-events_team-build-reliability-event.md) | F | Team 可靠性检测器构建事件 | zhanglongmin | [D-20261125-1052-team-reliability-harness-events](../designs/archive/D_20261125_1052_team-reliability-harness-events/design.md) |
| [F_20261125_1828_team-prompt-event-identity](F_20261125_1828_team-prompt-event-identity.md) | F | Team 成员 Prompt 事件的身份隔离 | yangzequ | [D-20261125-1725-team-prompt-event-identity](../designs/active/D_20261125_1725_team-prompt-event-identity/design.md) |
| [F_20261125_1927_team-create-harness-event](F_20261125_1927_team-reliability-harness-events_team-create-harness-event.md) | F | Team 成员 Harness 创建事件 | zhanglongmin | [D-20261125-1052-team-reliability-harness-events](../designs/archive/D_20261125_1052_team-reliability-harness-events/design.md) |
| [F_20261203_2023_external-leader-native-fork](F_20261203_2023_leader-external-harness_external-leader-native-fork.md) | F | 外部 Leader 下从原生队友 fork | alan_cheng | [D-20261110-1839-leader-external-harness](../designs/active/D_20261110_1839_leader-external-harness/design.md) |
| [F_20261205_1806_spawn-cli-agent-enum](F_20261205_1806_spawn-cli-agent-enum.md) | F | spawn_teammate 与内联成员的 cli_agent 枚举 | zhanglongmin | 无独立 D：设计在本特性对话内定稿（enum vs 动态描述行 vs STRINGS 插值的取舍见拒绝方案），动机源于 F_20261125_1927 的插件供给场景，无独立设计文档。 |
| [F_20261221_1706_team-session-model-switch](F_20261221_1706_team-session-model-switch.md) | F | 团队跟随本次请求的会话模型：重建时换模型、原地替换、失败告警不再循环 | hh0205 | 无独立 D：方案已在工作区外的设计文档中由需求方逐项确认（集群模式切换模型 设计方案，2026-12-14），未在本仓库登记独立设计；本记录归档 agent-core 侧的实际实施与决策。 |
| [F_20_human-agent-mailbox-unread-flip](F_20260517_human-agent-mailbox-unread-flip.md) | F | Human-Agent Mailbox: Flip Auto-Read Off | alan_cheng | 待核实 |
| [F_21_external-agent-access](F_20260520_external-agent-access.md) | F | External Agent Access: skill+cli / mcp Wrappers | alan_cheng | 待核实 |
| [F_21_team-completion-auto-pause](F_20260522_team-completion-auto-pause.md) | F | Team Completion Auto-Pause | alan_cheng | 待核实 |
| [F_21_team-plan](F_20260527_team-plan.md) | F | Team.plan 团队计划模式 | weichenhao | 待核实 |
| [F_22_external-cli-spawn-member-and-mcp-injection](F_20260525_external-cli-spawn-member-and-mcp-injection.md) | F | External-CLI as a spawn_member Role + Static Spec Config + MCP Auto-Injection | alan_cheng | 待核实 |
| [F_23_strict-recipient-match-fold-unknown-mentions](F_20260526_strict-recipient-match-fold-unknown-mentions.md) | F | Strict ``@<member>`` Recipient Matching + Fold Unknown Mentions Back to Text | alan_cheng | 待核实 |
| [F_24_agent-time-awareness](F_20260527_agent-time-awareness.md) | F | Agent Time Awareness — Inject Absolute + Relative Time into Agent-Facing Rendering | alan_cheng | 待核实 |
| [F_25_external-cli-hardening-and-gemini](F_20260527_external-cli-hardening-and-gemini.md) | F | External CLI Member Hardening, Team-Rail System Prompt, Gemini, and Live Output Surfacing | alan_cheng | 待核实 |
| [F_26_external-access-operator-member-scopes](F_20260527_external-access-operator-member-scopes.md) | F | External Access Splits Into operator / member Scopes; member Reuses Real TeamTools | alan_cheng | 待核实 |
| [F_26_spawn-tools-split-by-role](F_20260601_spawn-tools-split-by-role.md) | F | Split `spawn_member` into Four Role-Specific Tools | alan_cheng | 待核实 |
| [F_27_native-harness-task-loop](F_20260602_native-harness-task-loop.md) | F | F_27 NativeHarness over the full DeepAgent task loop | alan_cheng | 待核实 |
| [F_27_swarmflow-workflow-orchestration](F_20260602_swarmflow-workflow-orchestration.md) | F | Swarmflow 多 Agent 工作流编排 | alan_cheng | 待核实 |
| [F_28_native-harness-team-adoption](F_20260603_native-harness-team-adoption.md) | F | F_28 NativeHarness 收编 TeamHarness / StreamController | alan_cheng | 待核实 |
| [F_29_reliability-framework](F_20260602_reliability-framework.md) | F | F_29 Reliability framework (member health monitoring + remediation) | alan_cheng | 待核实 |
| [F_30_reliability-self-monitor-and-result-aware-repeat](F_20260603_reliability-self-monitor-and-result-aware-repeat.md) | F | F_30 Reliability follow-ups: leader self-monitor + result-aware repeat | alan_cheng | 待核实 |
| [F_31_swarmflow-per-call-model-routing](F_20260603_swarmflow-per-call-model-routing.md) | F | Swarmflow Per-Call Model 路由 | alan_cheng | 待核实 |
| [F_32_declarative-harness-assembly](F_20260604_declarative-harness-assembly.md) | F | DeepAgent 装配体系归一到纯声明式 manifest | alan_cheng | 待核实 |
| [F_33_spawn-first-start-message-injection](F_20260605_spawn-first-start-message-injection.md) | F | spawn 只在首启注入初始消息，recover/resume 不再自动 send | alan_cheng | 待核实 |
| [F_34_swarmflow-import-alias-simplification](F_20260605_swarmflow-import-alias-simplification.md) | F | Swarmflow Import 别名机制简化 | alan_cheng | 待核实 |
| [F_35_native-harness-async-tool-framework](F_20260626_native-harness-async-tool-framework.md) | F | NativeHarness 异步工具框架（起步版）+ swarmflow 接入 | alan_cheng | 待核实 |
| [F_36_swarmflow-worker-teamharness-and-run-once](F_20260605_swarmflow-worker-teamharness-and-run-once.md) | F | F_36 swarmflow worker 改用 TeamHarness + TeamHarness.run_once 非流式接口 | alan_cheng | 待核实 |
| [F_37_observability-otel-trace](F_20260723_observability-otel-trace.md) | F | F_37: Observability OTel Trace | hwxiajing | 待核实 |
| [F_37_swarmflow-stateful-sessions-and-human](F_20260608_swarmflow-stateful-sessions-and-human.md) | F | Swarmflow 有状态会话（agent_session / human_session）与 human 参与点 | alan_cheng | 待核实 |
| [F_38_swarmflow-journal-persistence](F_20260608_swarmflow-journal-persistence.md) | F | Swarmflow Resume Journal 落盘接线与 sessions/workflows 目录布局 | alan_cheng | 待核实 |
| [F_38_team-permission-system](F_20260617_team-permission-system.md) | F | Team Permission System — leader-mediated ASK resolution | zhanglongmin | 待核实 |
| [F_38_team-teammate-worktree-isolation-agenttool](F_20260617_team-teammate-worktree-isolation-agenttool.md) | F | Team teammate worktree 隔离对齐 AgentTool isolation | openJiuwen-bot | 待核实 |
| [F_39_swarmflow-agent-worktree-isolation](F_20260622_swarmflow-agent-worktree-isolation.md) | F | SwarmFlow agent 支持 worktree isolation | openJiuwen-bot | 待核实 |
| [F_39_swarmflow-e2e-hardening](F_20260616_swarmflow-e2e-hardening.md) | F | Swarmflow 端到端验证与四项健壮性修复 | alan_cheng | 待核实 |
| [F_40_swarmflow-journal-wal-and-program-order](F_20260617_swarmflow-journal-wal-and-program-order.md) | F | Swarmflow Journal:program-order 落盘 + 崩溃durable WAL + 原子/异步 I/O | alan_cheng | 待核实 |
| [F_41_async-tool-control-and-spill](F_20260622_async-tool-control-and-spill.md) | F | 异步工具框架路线一：统一 ID + 管控工具 + 磁盘溢写（DAB） | alan_cheng | 待核实 |
| [F_42_swarmflow-tool-claude-code-alignment](F_20260622_swarmflow-tool-claude-code-alignment.md) | F | Swarmflow 工具对齐 Claude Code:提示词集中化 + 接口扩展 | alan_cheng | 待核实 |
| [F_43_swarmflow-pause-resume](F_20260623_swarmflow-pause-resume.md) | F | Swarmflow 真实 pause/resume 中断恢复 | alan_cheng | 待核实 |
| [F_44_swarmflow-worker-not-teammate-no-db](F_20260623_swarmflow-worker-not-teammate-no-db.md) | F | Swarmflow Worker 不是 Teammate：移除 DB roster 写入与 team_backend 注入 | alan_cheng | 待核实 |
| [F_45_tiny-agent](F_20260624_tiny-agent.md) | F | Tiny Agent：随时唤起的极简 native harness | alan_cheng | 待核实 |
| [F_46_info-layering-attachment-and-inbound-xml](F_20260625_info-layering-attachment-and-inbound-xml.md) | F | 信息分层优化：动态 section 改挂 attachment + 入站消息 XML 化 | alan_cheng | 待核实 |
| [F_47_swarmflow-concurrency-governor](F_20260626_swarmflow-concurrency-governor.md) | F | Swarmflow 三层并发治理（ConcurrencyGovernor） | chenchunzhou | 待核实 |
| [F_48_swarmflow-inline-script-execution](F_20260701_swarmflow-inline-script-execution.md) | F | Swarmflow 内联 script 执行 | alan_cheng | 待核实 |
| [F_49_member-desc-prompt-split-and-spec-unification](F_20260703_member-desc-prompt-split-and-spec-unification.md) | F | 成员 desc/prompt 二分与 spec 归一 | alan_cheng | 待核实 |
| [F_50_hitt-contract-roster-split-and-finish-md-externalization](F_20260703_hitt-contract-roster-split-and-finish-md-externalization.md) | F | HITT 契约/名册按生命周期拆分 + 补完 HITT/Bridge 外置化 | alan_cheng | 待核实 |
| [F_51_external-cli-inbound-xml-and-tag-notice-relocation](F_20260706_external-cli-inbound-xml-and-tag-notice-relocation.md) | F | 外部 CLI 入站渲染统一为 XML + tag 说明就近归属 build_team_static_sections | alan_cheng | 待核实 |
| [F_52_unify-member-roster-and-static-sections](F_20260706_unify-member-roster-and-static-sections.md) | F | 统一成员名册 + 团队 section 全静态化 | alan_cheng | 待核实 |
| [F_53_self-only-stale-nudge-minimal-and-append](F_20260707_self-only-stale-nudge-minimal-and-append.md) | F | Self-Only Stale-Task Nudge：收敛渲染、精简载荷、接续投递 | alan_cheng | 待核实 |
| [F_54_reassign-via-revoke-event-and-one-active-claim](F_20260707_reassign-via-revoke-event-and-one-active-claim.md) | F | 基于 TASK_REVOKED 事件的任务改派 + 一成员一活跃认领 | alan_cheng | 待核实 |
| [F_55_create-task-atomic-graph-and-depended-by-contract](F_20260708_create-task-atomic-graph-and-depended-by-contract.md) | F | create_task 原子图创建 + depended_by 仅指已有任务的契约 | alan_cheng | 待核实 |
| [F_56_task-level-signals-replace-member-cancel](F_20260708_task-level-signals-replace-member-cancel.md) | F | 任务级信号取代 member 级 cancel（改派原子化 + 取消/编辑轻量化） | alan_cheng | 待核实 |
| [F_57_tool-variants-and-templated-descriptions](F_20260708_tool-variants-and-templated-descriptions.md) | F | Tool Variants + Templated Descriptions（dispatch_mode 进入工具装配） | alan_cheng | 待核实 |
| [F_59_condition-named-task-state-machine-with-verify-gate](F_20260709_condition-named-task-state-machine-with-verify-gate.md) | F | 条件命名任务状态机 + 验证闸（设计稿，待评审） | alan_cheng | 待核实 |
| [F_60_native-harness-pause-abort-resume](F_20260709_native-harness-pause-abort-resume.md) | F | F_60 NativeHarness pause / abort / resume：iteration 级语义与原地续跑 | alan_cheng | 待核实 |
| [F_61_cold-resume-across-stop-start](F_20260709_cold-resume-across-stop-start.md) | F | F_61 pause → stop → start 的冷恢复续跑 | alan_cheng | 待核实 |
| [F_62_scheduled-dispatch-runtime-and-review-voting](F_20260710_scheduled-dispatch-runtime-and-review-voting.md) | F | 调度模式 runtime + 评审投票 | alan_cheng | 待核实 |
| [F_63_scheduler-message-templating-and-delivery-render](F_20260714_scheduler-message-templating-and-delivery-render.md) | F | 调度器消息模板 + 投递时渲染 | alan_cheng | 待核实 |
| [F_64_message-channel-policy-and-content-size-guard](F_20260716_message-channel-policy-and-content-size-guard.md) | F | 消息通道纪律：按内容形态分流 + `content` 硬上限 | alan_cheng | 待核实 |
| [F_65_runtime-idle-clock-stall-nudge](F_20260716_runtime-idle-clock-stall-nudge.md) | F | 运行时 idle 计时驱动的停滞唤醒（autonomous） | alan_cheng | 待核实 |
| [F_66_swarmflow-real-token-budget-enforcement](F_20260716_swarmflow-real-token-budget-enforcement.md) | F | Swarmflow token budget：真实用量 + 硬约束落地 | alan_cheng | 待核实 |
| [F_67_intelli-router-allocation-strategy](F_20260717_intelli-router-allocation-strategy.md) | F | IntelliRouter Allocation Strategy | alan_cheng | 待核实 |
| [F_68_member-identity-out-of-prompt-prefix](F_20260728_member-identity-out-of-prompt-prefix.md) | F | per-member 内容移出系统提示词前缀（team_identity attachment） | 待确认 | 待核实 |
| [F_69_cwd-workspace-project-root-separation](F_20260728_cwd-workspace-project-root-separation.md) | F | cwd / workspace / project_root 三层解绑 | alan_cheng | 待核实 |
| [F_69_stale-sweep-covers-assigned-unstarted-tasks](F_20260728_stale-sweep-covers-assigned-unstarted-tasks.md) | F | 已指派未开工的任务：自催扫描面覆盖 + 首启板巡视 | alan_cheng | 待核实 |
| [F_70_team-context-into-history](F_20260729_team-context-into-history.md) | F | 团队上下文改走对话历史：数据产生时插入，只插不删，基线持久化 | alan_cheng | 待核实 |
| [F_71_input-batch-hook-and-superseded-board-drop](F_20260731_input-batch-hook-and-superseded-board-drop.md) | F | F_71 输入批次钩子与被覆盖看板的剔除 | alan_cheng | 待核实 |
| [F_72_nested-team-note-inside-annotated-block](F_20260731_nested-team-note-inside-annotated-block.md) | F | 入站 XML 层级化：`<team-note>` 嵌进它所修饰的块 | alan_cheng | 待核实 |
| [F_73_avatar-controller-channel-separation](F_20260805_avatar-controller-channel-separation.md) | F | Avatar 的控制者通道与团队 `user` 分离 | alan_cheng | 待核实 |
| [F_73_reviewer-feedback-skill-evolution-boundaries](F_20260806_reviewer-feedback-skill-evolution-boundaries.md) | F | Reviewer Feedback 驱动的 Skill 演进边界 | 2401_87256159 | 待核实 |
| [F_73_reviewer-role-split-and-flexible-verification](F_20260807_reviewer-role-split-and-flexible-verification.md) | F | 判断者角色拆分与弹性验证 | openJiuwen-bot | 待核实 |
| [F_74_leader-member-activity-and-team-idle](F_20260805_leader-member-activity-and-team-idle.md) | F | F_74 Leader 侧成员活动登记与 team-idle 信号 | alan_cheng | 待核实 |
| [F_75_fork-context-inheritance](F_20260806_fork-context-inheritance.md) | F | 团队 Fork 上下文继承 | dunphy1 | 待核实 |
| [F_76_fork-checkpoint-persistence](F_20260810_fork-checkpoint-persistence.md) | F | Checkpoint 持久化 | dunphy1 | 待核实 |
| [F_76_leader-progressive-policy-disclosure](F_20260808_leader-progressive-policy-disclosure.md) | F | Leader 协同准则的渐进式披露 | alan_cheng | 待核实 |
| [F_77_team-idle-requires-a-settled-task-board](F_20260810_team-idle-requires-a-settled-task-board.md) | F | F_77 team.idle 追加任务板条件 | alan_cheng | 待核实 |
| [F_78_steering-batch-quota-hook](F_20260811_steering-batch-quota-hook.md) | F | F_78 steering 消费配额钩子：每次 drain 取多少由 rail 现场决定 | alan_cheng | 待核实 |
| [F_79_team-scoped-skill-library-and-visibility](F_20260812_team-scoped-skill-library-and-visibility.md) | F | Team 场景 Skill 单点化：一份库 + 可见性声明 | alan_cheng | 待核实 |
| [F_80_fork-identity-conversion](F_20260813_fork-identity-conversion.md) | F | Fork 身份转换：继承上下文后显式声明当前身份 | sodawlh | 待核实 |
| [F_80_task-loop-timeout-contract](F_20260813_task-loop-timeout-contract.md) | F | F_80 Task-loop timeout contract | ldstyle8 | 待核实 |
| [F_81_agent-template-snapshot-loading](F_20260819_agent-template-snapshot-loading.md) | F | F_81 AgentTemplate 快照加载 | openJiuwen-bot | 待核实 |
| [F_81_disband-requires-explicit-intent](F_20260815_disband-requires-explicit-intent.md) | F | 解散团队只认显式意图 | alan_cheng | 待核实 |
| [F_81_session-file-data-store](F_20260813_session-file-data-store.md) | F | Session 文件数据存储（message/task 正文外置） | hwxiajing | 待核实 |
| [F_81_swarmflow-session-fork](F_20260821_swarmflow-session-fork.md) | F | SwarmFlow 有状态会话 fork（`agent_session` 上下文继承） | sodawlh | 待核实 |
| [F_82_evolvable-workspace](F_20260824_evolvable-workspace.md) | F | 可演进 workspace（A 提示词 / B DB 值 / C tool 描述 三类文本演进） | hwxiajing | 待核实 |
| [F_82_reassign-before-a-task-starts](F_20260815_reassign-before-a-task-starts.md) | F | 未开工的任务也能改派 | alan_cheng | 待核实 |
| [F_83_agent-tier-rail-split](F_20260817_agent-tier-rail-split.md) | F | agent 层 span 与 team 增量拆成两个独立 rail | alan_cheng | 待核实 |
| [F_83_session-ddl-under-write-lock](F_20260819_session-ddl-under-write-lock.md) | F | Session 动态表 DDL 收编进 DbSessions 写锁 | hwxiajing | 待核实 |
| [F_84_task-creation-starts-members](F_20260817_task-creation-starts-members.md) | F | 创建任务即拉起成员，round-idle 再对账一次 | alan_cheng | 待核实 |
| [F_85_block-c-member-directory-linker](F_20260820_block-c-member-directory-linker.md) | F | Block C：成员目录链接器（member-directory linker） | hwxiajing | 待核实 |
| [F_86_swarmflow-verify-primitive](F_20260826_swarmflow-verify-primitive.md) | F | Swarmflow 验证原语 verify()：把任务验收机制抽象为可脚本调用的原语 | sodawlh | 待核实 |
| [F_87_swarmflow-run-id-isolation-and-dual-budget](F_20260828_swarmflow-run-id-isolation-and-dual-budget.md) | F | Swarmflow run_id 隔离、缓存重建与双层 Budget | chenchunzhou | 待核实 |
| [F_88_swarmflow-relaunch-kind-and-seal-pause-semantics](F_20260828_swarmflow-relaunch-kind-and-seal-pause-semantics.md) | F | Swarmflow relaunch_kind 信号与 seal/pause 终态语义 | chenchunzhou | 待核实 |
| [F_89_team-shared-deliverables-outputs](F_20260901_team-shared-deliverables-outputs.md) | F | F_89：团队共享产物目录（outputs）与 .team 路由废止 | hwxiajing | 待核实 |
| [F_94_external-harness-protocol](F_20260820_external-harness-protocol.md) | F | Third-party Agent Harness Protocol | alan_cheng | 待核实 |
| [F_95_dsh-external-harness-adapter](F_20260820_dsh-external-harness-adapter.md) | F | DSH External Harness Adapter | 待确认 | 待核实 |
| [F_96_protocol-harness-providers-and-member-migration](F_20260909_protocol-harness-providers-and-member-migration.md) | F | Protocol Harness Providers 与 Claude Code / Codex 成员迁移 | alan_cheng | 待核实 |
| [F_96_swarmflow-worker-name-stability-and-isolation-sig](F_20260911_swarmflow-worker-name-stability-and-isolation-sig.md) | F | Swarmflow worker 成员名稳定化与 isolation 入签名 | hwxiajing | 待核实 |
| [F_97_native-harness-protocol-adapter](F_20260910_native-harness-protocol-adapter.md) | F | NativeHarness 公共协议适配 | alan_cheng | 待核实 |
| [F_98_native-checkpoint-and-endpoint-recovery](F_20260911_native-checkpoint-and-endpoint-recovery.md) | F | NativeHarness 冷恢复与原端点重连恢复 | alan_cheng | 待核实 |
| [F_99_dsh-composition-capabilities](F_20260911_dsh-composition-capabilities.md) | F | DSH 启动能力适配与 SDK 升级 | alan_cheng | 待核实 |

<a id="module-agent_teams-harness"></a>

## agent_teams/harness

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F-20261118-1150-team-document-memory](F_20261118_1150_team-document-memory.md) | F | Team 接入 Jiuwen 文档记忆 | Wang Tao | 无独立 D：依据 D-20261113-2017-jiuwen-memory-team-upgrade 及已确认的跨仓 Team 方案。 |

<a id="module-agent_teams-memory"></a>

## agent_teams/memory

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F-20261118-1150-team-document-memory](F_20261118_1150_team-document-memory.md) | F | Team 接入 Jiuwen 文档记忆 | Wang Tao | 无独立 D：依据 D-20261113-2017-jiuwen-memory-team-upgrade 及已确认的跨仓 Team 方案。 |

<a id="module-agent_teams-observability"></a>

## agent_teams/observability

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261123_1804_observability-export-gate](F_20261123_1804_observability-export-gate.md) | F | 采集需求与导出需求拆分：observability 导出闸门 | hh0205 | 无独立 D：落实 GitCode jiuwenswarm issue 4327 第 3 条（trajectory_ui 不能影响 observability 功能）的 Core 侧能力，无独立 D 文档。 |

<a id="module-agent_teams-rails"></a>

## agent_teams/rails

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261204_0218_permission-rail-shield-cutover](F_20261204_0218_permission-rail-shield-cutover.md) | F | core 权限判定面切换 agent_shield manager（P2 第二批） | GYHHelloworld | 无独立 D：无独立 D：方案与裁决以外部文档《shield整合-任务规划.md》第 6/8 章硬约束与《P1-shield整合设计.md》§0/§4.2（P1-4 小设计，2026-12-03 评审通过）为依据，属 P2 阶段既定方案实施。 |

<a id="module-agent_teams-security"></a>

## agent_teams/security

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261204_0218_permission-rail-shield-cutover](F_20261204_0218_permission-rail-shield-cutover.md) | F | core 权限判定面切换 agent_shield manager（P2 第二批） | GYHHelloworld | 无独立 D：无独立 D：方案与裁决以外部文档《shield整合-任务规划.md》第 6/8 章硬约束与《P1-shield整合设计.md》§0/§4.2（P1-4 小设计，2026-12-03 评审通过）为依据，属 P2 阶段既定方案实施。 |

<a id="module-core-runner-resources_manager"></a>

## core.runner.resources_manager

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261105_1405_otel-decorator-llm-telemetry](F_20261105_1405_otel-decorator-llm-telemetry.md) | F | 装饰器 llm span 遥测纯新增（弃外保内） | yidaaichixia | 无独立 D：方案在遥测重构评审讨论与 GitCode PR 线程（!3570/!3571 撤回后重做为纯新增线）中确认，无独立 D 文档。 |

<a id="module-core-session-tracer"></a>

## core.session.tracer

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261105_1405_otel-decorator-llm-telemetry](F_20261105_1405_otel-decorator-llm-telemetry.md) | F | 装饰器 llm span 遥测纯新增（弃外保内） | yidaaichixia | 无独立 D：方案在遥测重构评审讨论与 GitCode PR 线程（!3570/!3571 撤回后重做为纯新增线）中确认，无独立 D 文档。 |

<a id="module-core-common-logging"></a>

## core/common/logging

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261208_0105_log-category-file-and-multi-process-rotation](F_20261208_0105_log-category-file-and-multi-process-rotation.md) | F | 日志类别独立文件、多进程安全写入与统一行格式 | hh0205 | 无独立 D：按 JiuwenSwarm 仓库的《日志整改方案-第一二步》实施（用户已确认的方案，未在本仓登记设计文档），无独立设计。 |

<a id="module-core-context_engine"></a>

## core/context_engine

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261217_0952_responses-shared-building-blocks](F_20261217_0952_responses-native-support_responses-shared-building-blocks.md) | F | Responses phase 2: complete streams, saved reply items and provider settings | AlbertYulius | [D-20261127-1102-responses-native-support](../designs/active/D_20261127_1102_responses-native-support/design.md) |

<a id="module-core-events"></a>

## core/events

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261125_1828_team-prompt-event-identity](F_20261125_1828_team-prompt-event-identity.md) | F | Team 成员 Prompt 事件的身份隔离 | yangzequ | [D-20261125-1725-team-prompt-event-identity](../designs/active/D_20261125_1725_team-prompt-event-identity/design.md) |
| [F_20261209_1010_subagent-compose-extension](F_20261209_1010_subagent-catalog-extension_subagent-compose-extension.md) | F | 扩展包通过 subagent.dispose 和 subagent.register 管理子代理 | 聪 | [D-20261204-1106-subagent-catalog-extension](../designs/active/D-20261204-1106-subagent-catalog-extension/design.md) |
| [F_20261212_1818_telemetry-extension-events](F_20261212_1818_telemetry-extension-events.md) | F | 遥测 Event 与 Ops 扩展实施 | zhanglongmin | [D-20261210-1020-telemetry-extension-events](../designs/active/D-20261210-1020-telemetry-extension-events/design.md) |

<a id="module-core-foundation-llm"></a>

## core/foundation/llm

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261103_0928_model-group-routed-model](F_20261103_0928_model-group-routed-model.md) | F | 模型组路由模型的全程命名与可观测 | hh0205 | 无独立 D：issue |
| [F_20261112_1120_goal-assessment-isolation](F_20261112_1120_goal-assessment-isolation.md) | F | Goal 评估调用的观测隔离实施 | alan_cheng | [D-20261112-1120-goal-assessment-isolation](../designs/active/D_20261112_1120_goal-assessment-isolation/design.md) |
| [F_20261215_1306_responses-separate-connector](F_20261215_1306_responses-native-support_responses-separate-connector.md) | F | Responses phase 1: a separate ResponsesModelClient | AlbertYulius | [D-20261127-1102-responses-native-support](../designs/active/D_20261127_1102_responses-native-support/design.md) |
| [F_20261217_0952_responses-shared-building-blocks](F_20261217_0952_responses-native-support_responses-shared-building-blocks.md) | F | Responses phase 2: complete streams, saved reply items and provider settings | AlbertYulius | [D-20261127-1102-responses-native-support](../designs/active/D_20261127_1102_responses-native-support/design.md) |

<a id="module-core-foundation-tool"></a>

## core/foundation/tool

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261204_1150_tool-call-timeout](F_20261204_1150_tool-call-timeout.md) | F | 显式工具超时与父子 agent 配置继承 | lizhiyuan | 无独立 D：依据用户桌面 design.md 第二部分与本会话确认的增量要求实施；未新建仓内设计文档。 |
| [F_20261208_0936_background-tool-execution](F_20261208_0936_background-tool-execution.md) | F | 后台工具执行实施记录 | dingchi | 无独立 D：依据跨仓开发稿《后台工具执行与会话通知详细设计方案》v1.0；未登记正式 D 编号。 |
| [F_20261209_1900_browser-query-deadlines](F_20261209_1900_browser-query-deadlines.md) | F | 浏览器 Query 的分档与共享截止时间 | ShowHsiang | 无独立 D：两仓按已确认方案直接实施，无独立设计文档。 |

<a id="module-core-foundation-tool-mcp"></a>

## core/foundation/tool/mcp

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261204_1654_mcp-server-tls](F_20261204_1654_mcp-server-tls.md) | F | MCP 传输按服务校验证书 | hemxzp | 无独立 D：按公仓 issue 7795 确认的范围直接实施。 |

<a id="module-core-runner"></a>

## core/runner

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261221_1706_team-session-model-switch](F_20261221_1706_team-session-model-switch.md) | F | 团队跟随本次请求的会话模型：重建时换模型、原地替换、失败告警不再循环 | hh0205 | 无独立 D：方案已在工作区外的设计文档中由需求方逐项确认（集群模式切换模型 设计方案，2026-12-14），未在本仓库登记独立设计；本记录归档 agent-core 侧的实际实施与决策。 |

<a id="module-core-session"></a>

## core/session

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261124_1707_checkpoint-step-resume-develop](F_20261124_1707_checkpoint-step-resume-develop.md) | F | 单 Agent 按 Step 断点续跑移植到 develop | n993577028 | 无独立 D：core 侧正式落地的方案先在 dev-stable 实现并评审（agent-core |
| [F_20261217_0952_responses-shared-building-blocks](F_20261217_0952_responses-native-support_responses-shared-building-blocks.md) | F | Responses phase 2: complete streams, saved reply items and provider settings | AlbertYulius | [D-20261127-1102-responses-native-support](../designs/active/D_20261127_1102_responses-native-support/design.md) |

<a id="module-core-session-checkpointer"></a>

## core/session/checkpointer

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261124_1707_checkpoint-step-resume-develop](F_20261124_1707_checkpoint-step-resume-develop.md) | F | 单 Agent 按 Step 断点续跑移植到 develop | n993577028 | 无独立 D：core 侧正式落地的方案先在 dev-stable 实现并评审（agent-core |

<a id="module-core-single_agent"></a>

## core/single_agent

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261125_1828_team-prompt-event-identity](F_20261125_1828_team-prompt-event-identity.md) | F | Team 成员 Prompt 事件的身份隔离 | yangzequ | [D-20261125-1725-team-prompt-event-identity](../designs/active/D_20261125_1725_team-prompt-event-identity/design.md) |
| [F_20261204_1150_tool-call-timeout](F_20261204_1150_tool-call-timeout.md) | F | 显式工具超时与父子 agent 配置继承 | lizhiyuan | 无独立 D：依据用户桌面 design.md 第二部分与本会话确认的增量要求实施；未新建仓内设计文档。 |
| [F_20261208_0936_background-tool-execution](F_20261208_0936_background-tool-execution.md) | F | 后台工具执行实施记录 | dingchi | 无独立 D：依据跨仓开发稿《后台工具执行与会话通知详细设计方案》v1.0；未登记正式 D 编号。 |
| [F_20261215_1306_responses-separate-connector](F_20261215_1306_responses-native-support_responses-separate-connector.md) | F | Responses phase 1: a separate ResponsesModelClient | AlbertYulius | [D-20261127-1102-responses-native-support](../designs/active/D_20261127_1102_responses-native-support/design.md) |
| [F_20261217_0952_responses-shared-building-blocks](F_20261217_0952_responses-native-support_responses-shared-building-blocks.md) | F | Responses phase 2: complete streams, saved reply items and provider settings | AlbertYulius | [D-20261127-1102-responses-native-support](../designs/active/D_20261127_1102_responses-native-support/design.md) |

<a id="module-core-single_agent-agents"></a>

## core/single_agent/agents

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261124_1707_checkpoint-step-resume-develop](F_20261124_1707_checkpoint-step-resume-develop.md) | F | 单 Agent 按 Step 断点续跑移植到 develop | n993577028 | 无独立 D：core 侧正式落地的方案先在 dev-stable 实现并评审（agent-core |

<a id="module-core-sys_operation"></a>

## core/sys_operation

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261104_1720_tool-execution-environment](F_20261104_1720_tool-execution-environment.md) | F | 工具执行环境作用域 | alan_cheng | 无独立 D：无独立 D；在现有 harness 工具调用与 team 会话存储契约上的小范围扩展。 |
| [F_20261208_0936_background-tool-execution](F_20261208_0936_background-tool-execution.md) | F | 后台工具执行实施记录 | dingchi | 无独立 D：依据跨仓开发稿《后台工具执行与会话通知详细设计方案》v1.0；未登记正式 D 编号。 |

<a id="module-extension-management"></a>

## extension-management

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261215_2310_builtin_system_plugins](F_20261215_2310_builtin-system-plugins.md) | F | 系统插件开关与只读安装目录 | lizhiyuan | 无独立 D：依据已确认的仓外《内置系统插件设计》，本仓没有单独的设计编号。 |

<a id="module-extensions-tracer_otel"></a>

## extensions.tracer_otel

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261105_1405_otel-decorator-llm-telemetry](F_20261105_1405_otel-decorator-llm-telemetry.md) | F | 装饰器 llm span 遥测纯新增（弃外保内） | yidaaichixia | 无独立 D：方案在遥测重构评审讨论与 GitCode PR 线程（!3570/!3571 撤回后重做为纯新增线）中确认，无独立 D 文档。 |

<a id="module-extensions-observability"></a>

## extensions/observability

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261103_0928_model-group-routed-model](F_20261103_0928_model-group-routed-model.md) | F | 模型组路由模型的全程命名与可观测 | hh0205 | 无独立 D：issue |
| [F_20261104_1638_drop-llm-span-cost-attrs](F_20261104_1638_drop-llm-span-cost-attrs.md) | F | LLM span 去掉 usage cost 属性（openjiuwen.gen_ai.usage.*_cost） | weixin_39960157 | 无独立 D：纯删减类变更（去掉一处已定属性的发射），无方案级取舍需要独立设计；键的引入背景与命名迁移见 |
| [F_20261112_1120_goal-assessment-isolation](F_20261112_1120_goal-assessment-isolation.md) | F | Goal 评估调用的观测隔离实施 | alan_cheng | [D-20261112-1120-goal-assessment-isolation](../designs/active/D_20261112_1120_goal-assessment-isolation/design.md) |
| [F_20261123_1139_trajectory-sequence-store](F_20261123_1139_trajectory-sequence-store.md) | F | 演进轨迹消息序列共享 | zhangzhongteng | 无独立 D：依据用户在本次任务中提供并要求执行的方案，无独立 D 文件。 |
| [F_20261123_1804_observability-export-gate](F_20261123_1804_observability-export-gate.md) | F | 采集需求与导出需求拆分：observability 导出闸门 | hh0205 | 无独立 D：落实 GitCode jiuwenswarm issue 4327 第 3 条（trajectory_ui 不能影响 observability 功能）的 Core 侧能力，无独立 D 文档。 |
| [F_20261212_1818_telemetry-extension-events](F_20261212_1818_telemetry-extension-events.md) | F | 遥测 Event 与 Ops 扩展实施 | zhanglongmin | [D-20261210-1020-telemetry-extension-events](../designs/active/D-20261210-1020-telemetry-extension-events/design.md) |
| [F_20261217_0952_responses-shared-building-blocks](F_20261217_0952_responses-native-support_responses-shared-building-blocks.md) | F | Responses phase 2: complete streams, saved reply items and provider settings | AlbertYulius | [D-20261127-1102-responses-native-support](../designs/active/D_20261127_1102_responses-native-support/design.md) |

<a id="module-extensions-tracer_otel"></a>

## extensions/tracer_otel

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261104_1638_drop-llm-span-cost-attrs](F_20261104_1638_drop-llm-span-cost-attrs.md) | F | LLM span 去掉 usage cost 属性（openjiuwen.gen_ai.usage.*_cost） | weixin_39960157 | 无独立 D：纯删减类变更（去掉一处已定属性的发射），无方案级取舍需要独立设计；键的引入背景与命名迁移见 |
| [F_20261104_2034_converge-tpot-attr-key](F_20261104_2034_converge-tpot-attr-key.md) | F | TPOT 属性键收敛（inter_token_latency_ms → tpot_ms） | weixin_39960157 | 无独立 D：键名纠错类变更；"one fact, one key / no reader fallback chain" 的规范依据为 observability/semconv.py 成文评注（b0134c30d 引入、544ea2838 重申），无独立方案取舍需要设计文档。 |

<a id="module-harness"></a>

## harness

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_01_ask-user-otel-events](F_20260901_ask-user-otel-events.md) | F | F_01 ask_user 跨中断 OTel 事件 | alan_cheng | 待核实 |
| [F_01_task-scoped-web-research](F_20260908_task-scoped-web-research.md) | F | F_01 任务级 Web 检索配置 | l_x_d | 待核实 |
| [F_02_configured-paid-search](F_20260909_configured-paid-search.md) | F | F_02 Configured Paid Search | m056838700 | 待核实 |
| [F_02_genai-semconv-tool-spans](F_20260903_genai-semconv-tool-spans.md) | F | GenAI 工具 Span 标准化 | alan_cheng | 待核实 |
| [F_03_harness-providers-and-manifest-factory](F_20260909_harness-providers-and-manifest-factory.md) | F | Harness Providers、DeepAgent IO Adapter 与 Manifest 工厂 | alan_cheng | 待核实 |
| [F_04_authoritative-terminal-stream](F_20260915_authoritative-terminal-stream.md) | F | F_04 Authoritative Terminal Stream | m056838700 | 待核实 |
| [F_04_tool-result-llm-rendering](F_20260916_tool-result-llm-rendering.md) | F | 工具结果面向模型的纯文本渲染 | alan_cheng | 待核实 |
| [F_05_browser-task-integrity](F_20260916_browser-task-integrity.md) | F | F_05 Browser Task Integrity | m056838700 | 待核实 |
| [F_05_claude-turn-boundary-from-delivery-receipts](F_20260921_claude-turn-boundary-from-delivery-receipts.md) | F | F_05 Claude Turn Boundaries from Delivery Receipts | alan_cheng | 待核实 |
| [F_06_browser-execution-and-completion](F_20260922_browser-execution-and-completion.md) | F | Browser Execution and Completion Boundaries | m056838700 | 待核实 |
| [F_06_opt-in-stream-task-lifecycle](F_20260928_persistent-agent-construction-and-isolation_opt-in-stream-task-lifecycle.md) | F | F_06 可选流式后台任务生命周期 | 待确认 | 待核实 |
| [F_07_browser-jev-policy](F_20260923_browser-jev-policy.md) | F | Browser Jev Policy with LLM Fallback | 待确认 | 待核实 |
| [F_07_session-checkpointer-injection](F_20261007_persistent-agent-execution-and-confirmation_harness-session-checkpointer-injection.md) | F | F_07 Session 级 checkpointer 注入 | 待确认 | 待核实 |
| [F_07_third-party-harness-provider-packages](F_20261010_third-party-harness-provider-packages.md) | F | 第三方 Harness Provider 包：entry point 发现与生成 skill | alan_cheng | 待核实 |
| [F_08_browser-jev-handover](F_20260923_browser-jev-handover.md) | F | Browser Jev Segmented Handover | 待确认 | 待核实 |
| [F_08_provider-owned-model-config](F_20261012_provider-owned-model-config.md) | F | Provider 自有的模型映射：`ModelChoice` + `model_config` | alan_cheng | 待核实 |
| [F_09_auth-fallback-as-a-protocol-capability](F_20261013_auth-fallback-as-a-protocol-capability.md) | F | 认证回退做成协议能力：`AUTH_FALLBACK` + 骨架统一流程 | alan_cheng | 待核实 |
| [F_09_browser-runtime-phase-contract](F_20260924_browser-runtime-phase-contract.md) | F | Browser runtime phase contracts and verified handover | 待确认 | 待核实 |
| [F_10_browser-runtime-simplification](F_20260924_browser-runtime-simplification.md) | F | Browser runtime simplification and shared execution facts | 待确认 | 待核实 |
| [F_10_hot-replacing-installed-providers](F_20261013_hot-replacing-installed-providers.md) | F | 已安装 provider 的热替换：按 RECORD 指纹重新导入 | alan_cheng | 待核实 |
| [F_11_browser-p0-closure](F_20260924_browser-p0-closure.md) | F | Browser P0 closure after runtime simplification | 待确认 | 待核实 |
| [F_12_browser-jev-shared-observation](F_20260924_browser-jev-shared-observation.md) | F | Shared observation and bounded Jev coverage after September 24 replay | 待确认 | 待核实 |
| [F_13_browser-local-decision-loop](F_20260925_browser-local-decision-loop.md) | F | Browser local decision loop and shared observation lifecycle | 待确认 | 待核实 |
| [F_14_browser-model-usage-summary](F_20260925_browser-model-usage-summary.md) | F | Browser model usage at task completion | 待确认 | 待核实 |
| [F_15_browser-jev-decision-context](F_20260929_browser-jev-decision-context.md) | F | Browser Jev decision context and handover repairs | 待确认 | 待核实 |
| [F_16_browser-lean-guards](F_20260929_browser-lean-guards.md) | F | Browser lean guards: general guarantees instead of special cases | 待确认 | 待核实 |
| [F_17_browser-runtime-reduction](F_20261007_browser-runtime-reduction.md) | F | Browser runtime reduction | 待确认 | 待核实 |
| [F_18_browser-receipts-and-local-continuity](F_20261008_browser-receipts-and-local-continuity.md) | F | Browser receipts, observation reuse and local continuity | 待确认 | 待核实 |
| [F_19_browser-observation-first-results](F_20261008_browser-observation-first-results.md) | F | Browser observation-first results | 待确认 | 待核实 |
| [F_20261027_1810_ttse-plugin-runtime](F_20261027_1810_ttse-plugin-runtime.md) | F | TTSE 插件构造上下文与关闭生命周期 | xinyang_bali | 无独立 D：用户确认执行外部 TTSE Rail 插件适配方案，原文位于 D:/files/自演进/方案/ttse适配code agent。 |
| [F_20261103_0928_model-group-routed-model](F_20261103_0928_model-group-routed-model.md) | F | 模型组路由模型的全程命名与可观测 | hh0205 | 无独立 D：issue |
| [F_20261104_1720_tool-execution-environment](F_20261104_1720_tool-execution-environment.md) | F | 工具执行环境作用域 | alan_cheng | 无独立 D：无独立 D；在现有 harness 工具调用与 team 会话存储契约上的小范围扩展。 |
| [F_20261110_1922_team-goal-mode](F_20261110_1922_team-goal-mode.md) | F | Team Leader 与成员 Goal 模式实施与决策归档 | alan_cheng | [D-20261110-1903-team-goal-mode](../designs/active/D_20261110_1903_team-goal-mode/design.md) |
| [F_20261112_1120_goal-assessment-isolation](F_20261112_1120_goal-assessment-isolation.md) | F | Goal 评估调用的观测隔离实施 | alan_cheng | [D-20261112-1120-goal-assessment-isolation](../designs/active/D_20261112_1120_goal-assessment-isolation/design.md) |
| [F_20261125_1828_team-prompt-event-identity](F_20261125_1828_team-prompt-event-identity.md) | F | Team 成员 Prompt 事件的身份隔离 | yangzequ | [D-20261125-1725-team-prompt-event-identity](../designs/active/D_20261125_1725_team-prompt-event-identity/design.md) |
| [F_20261126_1111_minimal-read-file](F_20261126_1111_minimal-read-file.md) | F | Minimal 复用 read_file 的分页与图片修复 | MengHan18 | 无独立 D：依据跨仓 docs_design/F-极简模式开发/02_方案/01_JiuwenSwarm极简模式方案.md v2，未另分配仓内 D 编号。 |
| [F_20261130_0350_tool-undo](F_20261130_0350_tool-undo.md) | F | 工具操作撤销清单实施与决策归档 | Song Haoran | [D-20261129-1937-tool-undo](../designs/active/D-20261129-1937-tool-undo/design.md) |
| [F_20261204_1150_tool-call-timeout](F_20261204_1150_tool-call-timeout.md) | F | 显式工具超时与父子 agent 配置继承 | lizhiyuan | 无独立 D：依据用户桌面 design.md 第二部分与本会话确认的增量要求实施；未新建仓内设计文档。 |
| [F_20261208_1655_revert-session-purge](F_20261208_1655_revert-session-purge.md) | F | 按会话持有和回收撤销数据 | Song Haoran | [D-20261129-1937-tool-undo](../designs/active/D-20261129-1937-tool-undo/design.md) |
| [F_20261209_1010_subagent-compose-extension](F_20261209_1010_subagent-catalog-extension_subagent-compose-extension.md) | F | 扩展包通过 subagent.dispose 和 subagent.register 管理子代理 | 聪 | [D-20261204-1106-subagent-catalog-extension](../designs/active/D-20261204-1106-subagent-catalog-extension/design.md) |
| [F_20261209_1900_browser-query-deadlines](F_20261209_1900_browser-query-deadlines.md) | F | 浏览器 Query 的分档与共享截止时间 | ShowHsiang | 无独立 D：两仓按已确认方案直接实施，无独立设计文档。 |
| [F_20_react-iteration-limit](F_20261011_react-iteration-limit.md) | F | F_20 ReAct 迭代耗尽后的结构化结果 | openJiuwen-bot | 待核实 |
| [F_21_browser-decision-observation-handoff](F_20261013_browser-decision-observation-handoff.md) | F | Browser decision observation and local handoff | 待确认 | 待核实 |
| [F_21_cua-desktop-subagent](F_20261014_cua-desktop-subagent.md) | F | cua_agent desktop subagent | kwangyyinc | 待核实 |
| [F_22_agent-template-card-and-async-loader](F_20261020_agent-template-card-and-async-loader.md) | F | AgentTemplate 卡片与异步加载器 | alan_cheng | 待核实 |
| [F_22_browser-receipts-and-local-recovery](F_20261013_browser-receipts-and-local-recovery.md) | F | Browser receipts and local recovery | 待确认 | 待核实 |
| [F_22_cli-jiuwen-memory-rail-mount-and-switch](F_20261015_cli-jiuwen-memory-rail-mount-and-switch.md) | F | F_22 CLI 挂载 JiuwenMemoryRail 与启用开关 | huangyuzhe | 待核实 |
| [F_23_browser-reader-admission-and-stale-recovery](F_20261013_browser-reader-admission-and-stale-recovery.md) | F | Browser reader admission and stale observation recovery | 待确认 | 待核实 |
| [F_23_progressive-tool-discovery-metadata](F_20261027_progressive-tool-discovery-metadata.md) | F | 渐进式工具发现元数据 | MengHan18 | 无独立 D：复用现有渐进式工具发现架构，仅增加向后兼容的卡片元数据扩展点 |
| [F_24_browser-dispatch-facts-and-local-recovery](F_20261013_browser-dispatch-facts-and-local-recovery.md) | F | Browser dispatch facts and local recovery | 待确认 | 待核实 |
| [F_25_browser-local-capabilities-and-recovery](F_20261013_browser-local-capabilities-and-recovery.md) | F | Browser local capabilities and recovery | 待确认 | 待核实 |
| [F_26_browser-fact-handoff-and-stream-diagnostics](F_20261014_browser-fact-handoff-and-stream-diagnostics.md) | F | Browser fact handoff and stream diagnostics | ShowHsiang | 待核实 |
| [F_26_prompt-attachment-event-agent-loop](F_20261107_prompt-attachment-event-agent-loop.md) | F | Prompt Attachment Agent Loop 事件接入 | yangzequ | 待核实 |
| [F_27_browser-local-intent-and-reader-decisions](F_20261014_browser-local-intent-and-reader-decisions.md) | F | Browser local intent continuity and reader decisions | ShowHsiang | 待核实 |
| [F_27_tool-registration-event-bridge](F_20261111_tool-registration-event-bridge.md) | F | tool.register 启动工具登记桥接 | 待确认 | 待核实 |
| [F_28_browser-source-and-local-continuity](F_20261016_browser-source-and-local-continuity.md) | F | Browser source retention and local continuity after develop integration | ShowHsiang | 待核实 |
| [F_28_subagent-registration-event-bridge](F_20261112_subagent-registration-event-bridge.md) | F | agent.register 启动 SubAgent 登记桥接 | 待确认 | 待核实 |
| [F_29_browser-shared-state-and-source-delivery](F_20261021_browser-shared-state-and-source-delivery.md) | F | Browser shared-state lifecycle and complete retained-source delivery | ShowHsiang | 待核实 |
| [F_30_browser-output-and-dispatch-contracts](F_20261022_browser-output-and-dispatch-contracts.md) | F | Browser output limits and local dispatch contracts | ShowHsiang | 无独立 D：Implements the approved multiversion analysis section 19 using existing browser contracts. |

<a id="module-harness-moa"></a>

## harness/moa

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261217_0952_responses-shared-building-blocks](F_20261217_0952_responses-native-support_responses-shared-building-blocks.md) | F | Responses phase 2: complete streams, saved reply items and provider settings | AlbertYulius | [D-20261127-1102-responses-native-support](../designs/active/D_20261127_1102_responses-native-support/design.md) |

<a id="module-harness-observability"></a>

## harness/observability

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261123_1804_observability-export-gate](F_20261123_1804_observability-export-gate.md) | F | 采集需求与导出需求拆分：observability 导出闸门 | hh0205 | 无独立 D：落实 GitCode jiuwenswarm issue 4327 第 3 条（trajectory_ui 不能影响 observability 功能）的 Core 侧能力，无独立 D 文档。 |

<a id="module-harness-rails"></a>

## harness/rails

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F-20261107-1700-coding-document-memory](F_20261107_1700_coding-document-memory.md) | F | Coding 文档记忆 Rail | Wang Tao | 无独立 D：依据本会话已确认的跨仓 Coding 文档记忆方案及后续交互轮次复用决定；AutoMemory 保留宿主原有开关。 |
| [F-20261118-1150-team-document-memory](F_20261118_1150_team-document-memory.md) | F | Team 接入 Jiuwen 文档记忆 | Wang Tao | 无独立 D：依据 D-20261113-2017-jiuwen-memory-team-upgrade 及已确认的跨仓 Team 方案。 |
| [F_20261124_1707_checkpoint-step-resume-develop](F_20261124_1707_checkpoint-step-resume-develop.md) | F | 单 Agent 按 Step 断点续跑移植到 develop | n993577028 | 无独立 D：core 侧正式落地的方案先在 dev-stable 实现并评审（agent-core |
| [F_20261217_0952_responses-shared-building-blocks](F_20261217_0952_responses-native-support_responses-shared-building-blocks.md) | F | Responses phase 2: complete streams, saved reply items and provider settings | AlbertYulius | [D-20261127-1102-responses-native-support](../designs/active/D_20261127_1102_responses-native-support/design.md) |

<a id="module-harness-rails-evolution"></a>

## harness/rails/evolution

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261123_1139_trajectory-sequence-store](F_20261123_1139_trajectory-sequence-store.md) | F | 演进轨迹消息序列共享 | zhangzhongteng | 无独立 D：依据用户在本次任务中提供并要求执行的方案，无独立 D 文件。 |

<a id="module-harness-rails-security"></a>

## harness/rails/security

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261204_0218_permission-rail-shield-cutover](F_20261204_0218_permission-rail-shield-cutover.md) | F | core 权限判定面切换 agent_shield manager（P2 第二批） | GYHHelloworld | 无独立 D：无独立 D：方案与裁决以外部文档《shield整合-任务规划.md》第 6/8 章硬约束与《P1-shield整合设计.md》§0/§4.2（P1-4 小设计，2026-12-03 评审通过）为依据，属 P2 阶段既定方案实施。 |
| [F_20261204_1224_permission-engine-p4-final-removal](F_20261204_1224_permission-engine-p4-final-removal.md) | F | P4 第二批收尾：ask_presentation 宿主化与 permission_engine 整目录删除 | GYHHelloworld | 无独立 D：无独立 D：主 agent 裁决走方案 a（ask_presentation 原样迁宿主侧换 shield 数据源），延续 F_20261204_1005 的既定删除清单。 |
| [F_20261212_1936_builtin-permission-data-back-to-core](F_20261212_1936_builtin-permission-data-back-to-core.md) | F | 内置权限数据归回 core：loader 恢复与发布副本附带 | GYHHelloworld | 无独立 D：无独立 D：用户口头确认架构定位——agent_shield 只做计算，内置权限数据与读取入口留在 core，宿主经 PermissionManager 的 config 传数据取结果。 |

<a id="module-harness-rails-skills"></a>

## harness/rails/skills

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261204_0218_permission-rail-shield-cutover](F_20261204_0218_permission-rail-shield-cutover.md) | F | core 权限判定面切换 agent_shield manager（P2 第二批） | GYHHelloworld | 无独立 D：无独立 D：方案与裁决以外部文档《shield整合-任务规划.md》第 6/8 章硬约束与《P1-shield整合设计.md》§0/§4.2（P1-4 小设计，2026-12-03 评审通过）为依据，属 P2 阶段既定方案实施。 |

<a id="module-harness-security"></a>

## harness/security

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261204_0218_permission-rail-shield-cutover](F_20261204_0218_permission-rail-shield-cutover.md) | F | core 权限判定面切换 agent_shield manager（P2 第二批） | GYHHelloworld | 无独立 D：无独立 D：方案与裁决以外部文档《shield整合-任务规划.md》第 6/8 章硬约束与《P1-shield整合设计.md》§0/§4.2（P1-4 小设计，2026-12-03 评审通过）为依据，属 P2 阶段既定方案实施。 |
| [F_20261204_1005_permission-engine-p4-partial-removal](F_20261204_1005_permission-engine-p4-partial-removal.md) | F | P4 第二批删除旧内嵌权限引擎（部分完成，两处存活调用方停批） | GYHHelloworld | 无独立 D：无独立 D：删除范围与裁决依据外部文档《shield整合-任务规划.md》P4 表 / 3.3 节完成标准 / 第 6 章硬约束与《P1-shield整合设计.md》§4.2 目标布局，属 P4 既定方案实施。 |
| [F_20261204_1224_permission-engine-p4-final-removal](F_20261204_1224_permission-engine-p4-final-removal.md) | F | P4 第二批收尾：ask_presentation 宿主化与 permission_engine 整目录删除 | GYHHelloworld | 无独立 D：无独立 D：主 agent 裁决走方案 a（ask_presentation 原样迁宿主侧换 shield 数据源），延续 F_20261204_1005 的既定删除清单。 |
| [F_20261212_1936_builtin-permission-data-back-to-core](F_20261212_1936_builtin-permission-data-back-to-core.md) | F | 内置权限数据归回 core：loader 恢复与发布副本附带 | GYHHelloworld | 无独立 D：无独立 D：用户口头确认架构定位——agent_shield 只做计算，内置权限数据与读取入口留在 core，宿主经 PermissionManager 的 config 传数据取结果。 |

<a id="module-harness-subagents"></a>

## harness/subagents

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261029_1852_optional-handoff-and-resume](F_20261029_1852_optional-handoff-and-resume.md) | F | Optional browser handoff recovery and invocation-exit lifecycle | ShowHsiang | 无独立 D：Implements the approved consolidated multiversion report section 22 using existing browser contracts. |
| [F_20261208_1357_browser-tool-ownership](F_20261208_1357_browser-tool-ownership.md) | F | 并发浏览器子代理工具所有权隔离 | ShowHsiang | 无独立 D：按用户确认的 jiuwenswarm issue 14233 现场分析修复现有所有权与任务清理契约，无独立设计。 |

<a id="module-harness-tools-browser_move"></a>

## harness/tools/browser_move

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261029_1852_optional-handoff-and-resume](F_20261029_1852_optional-handoff-and-resume.md) | F | Optional browser handoff recovery and invocation-exit lifecycle | ShowHsiang | 无独立 D：Implements the approved consolidated multiversion report section 22 using existing browser contracts. |

<a id="module-harness-tools-browser_move-playwright_runtime"></a>

## harness/tools/browser_move/playwright_runtime

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261208_1357_browser-tool-ownership](F_20261208_1357_browser-tool-ownership.md) | F | 并发浏览器子代理工具所有权隔离 | ShowHsiang | 无独立 D：按用户确认的 jiuwenswarm issue 14233 现场分析修复现有所有权与任务清理契约，无独立设计。 |

<a id="module-harness-tools-shell"></a>

## harness/tools/shell

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261208_0936_background-tool-execution](F_20261208_0936_background-tool-execution.md) | F | 后台工具执行实施记录 | dingchi | 无独立 D：依据跨仓开发稿《后台工具执行与会话通知详细设计方案》v1.0；未登记正式 D 编号。 |

<a id="module-harness-tools-shell-bash"></a>

## harness/tools/shell/bash

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261204_0218_permission-rail-shield-cutover](F_20261204_0218_permission-rail-shield-cutover.md) | F | core 权限判定面切换 agent_shield manager（P2 第二批） | GYHHelloworld | 无独立 D：无独立 D：方案与裁决以外部文档《shield整合-任务规划.md》第 6/8 章硬约束与《P1-shield整合设计.md》§0/§4.2（P1-4 小设计，2026-12-03 评审通过）为依据，属 P2 阶段既定方案实施。 |

<a id="module-harness_providers"></a>

## harness_providers

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261104_1638_drop-llm-span-cost-attrs](F_20261104_1638_drop-llm-span-cost-attrs.md) | F | LLM span 去掉 usage cost 属性（openjiuwen.gen_ai.usage.*_cost） | weixin_39960157 | 无独立 D：纯删减类变更（去掉一处已定属性的发射），无方案级取舍需要独立设计；键的引入背景与命名迁移见 |

<a id="module-jiuwenswarm-agents-harness"></a>

## jiuwenswarm/agents/harness

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261209_1010_subagent-compose-extension](F_20261209_1010_subagent-catalog-extension_subagent-compose-extension.md) | F | 扩展包通过 subagent.dispose 和 subagent.register 管理子代理 | 聪 | [D-20261204-1106-subagent-catalog-extension](../designs/active/D-20261204-1106-subagent-catalog-extension/design.md) |

<a id="module-jiuwenswarm-extensions_v2-management"></a>

## jiuwenswarm/extensions_v2/management

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261209_1010_subagent-compose-extension](F_20261209_1010_subagent-catalog-extension_subagent-compose-extension.md) | F | 扩展包通过 subagent.dispose 和 subagent.register 管理子代理 | 聪 | [D-20261204-1106-subagent-catalog-extension](../designs/active/D-20261204-1106-subagent-catalog-extension/design.md) |

<a id="module-jiuwenswarm-server-runtime-agent_adapter"></a>

## jiuwenswarm/server/runtime/agent_adapter

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261209_1010_subagent-compose-extension](F_20261209_1010_subagent-catalog-extension_subagent-compose-extension.md) | F | 扩展包通过 subagent.dispose 和 subagent.register 管理子代理 | 聪 | [D-20261204-1106-subagent-catalog-extension](../designs/active/D-20261204-1106-subagent-catalog-extension/design.md) |

<a id="module-persistent-agent"></a>

## persistent-agent

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261107_1732_persistent-agent-continuation](F_20261015_persistent-agent-execution-log-and-resume_continuation.md) | F | F_20 Persistent Agent 崩溃续做与非确认暂停后继续：实施与决策记录 | LasVie | [D-20261106-1713-persistent-agent-execution-log-and-continuation](../designs/archive/D_20261106_1713_persistent-agent-execution-log-and-resume/design.md) |
| [F_20261107_1732_persistent-agent-contract-convergence](F_20261007_persistent-agent-construction-and-isolation_contract-convergence.md) | F | F_04 Persistent Agent 契约收敛：实施与决策记录 | LasVie | [D-20261106-1713-persistent-agent-construction-and-isolation](../designs/archive/D_20261106_1713_persistent-agent-construction-and-isolation/design.md) |
| [F_20261107_1732_persistent-agent-execution-entries](F_20261008_persistent-agent-execution-and-confirmation_execution-entries.md) | F | F_05 Persistent Agent 执行、确认恢复与控制入口：实施与决策记录 | LasVie | [D-20261106-1713-persistent-agent-execution-and-confirmation](../designs/archive/D_20261106_1713_persistent-agent-execution-and-confirmation/design.md) |
| [F_20261107_1732_persistent-agent-execution-log-record](F_20261015_persistent-agent-execution-log-and-resume_execution-log-record.md) | F | F_19 Persistent Agent 执行日志的读取与整理：实施与决策记录 | LasVie | [D-20261106-1713-persistent-agent-execution-log-and-continuation](../designs/archive/D_20261106_1713_persistent-agent-execution-log-and-resume/design.md) |
| [F_20261107_1732_persistent-agent-execution-protocol](F_20260929_persistent-agent-construction-and-isolation_execution-protocol.md) | F | F_02 Persistent Agent 执行事件与宿主端口结果协议：实施与决策记录 | yan_zj | [D-20261106-1713-persistent-agent-construction-and-isolation](../designs/archive/D_20261106_1713_persistent-agent-construction-and-isolation/design.md) |
| [F_20261107_1732_persistent-agent-group-chat-history-retrieval](F_20261016_persistent-agent-group-search-and-share_group-chat-history-retrieval.md) | F | F_23 Persistent Agent 群聊历史读取与跨群检索：实施与决策记录 | yan_zj | [D-20261106-1713-persistent-agent-group-history-and-sharing](../designs/archive/D_20261106_1713_persistent-agent-group-search-and-share/design.md) |
| [F_20261107_1732_persistent-agent-group-participation](F_20261009_persistent-agent-group-participation_group-participation.md) | F | F_07 Persistent Agent 群消息参与判断：实施与决策记录 | cycong_1 | [D-20261106-1713-persistent-agent-group-participation](../designs/archive/D_20261106_1713_persistent-agent-group-participation/design.md) |
| [F_20261107_1732_persistent-agent-group-sharing-confirmation](F_20261028_persistent-agent-group-search-and-share_group-sharing-confirmation.md) | F | F_25 Persistent Agent 跨群分享原生确认与等待现场结清：实施与决策记录 | yan_zj | [D-20261106-1713-persistent-agent-group-history-and-sharing](../designs/archive/D_20261106_1713_persistent-agent-group-search-and-share/design.md) |
| [F_20261107_1732_persistent-agent-invocation-binding-and-isolation](F_20260929_persistent-agent-construction-and-isolation_invocation-binding-and-isolation.md) | F | F_03 Persistent Agent 执行绑定与调用隔离：实施与决策记录 | yan_zj | [D-20261106-1713-persistent-agent-construction-and-isolation](../designs/archive/D_20261106_1713_persistent-agent-construction-and-isolation/design.md) |
| [F_20261107_1732_persistent-agent-output-handoff](F_20261014_persistent-agent-result-handoff_output-handoff.md) | F | F_18 Persistent Agent 候选回复与文件结果的可靠交接：实施与决策记录 | LasVie | [D-20261106-1713-persistent-agent-output-and-file-handoff](../designs/archive/D_20261106_1713_persistent-agent-result-handoff/design.md) |
| [F_20261107_1732_persistent-agent-permission-confirmation](F_20261024_persistent-agent-execution-and-confirmation_permission-confirmation.md) | F | F_24 Persistent Agent 员工权限与确认恢复：实施与决策记录 | cycong_1 | [D-20261106-1713-persistent-agent-execution-and-confirmation](../designs/archive/D_20261106_1713_persistent-agent-execution-and-confirmation/design.md) |
| [F_20261107_1732_persistent-agent-session-history-search](F_20261018_persistent-agent-execution-context_session-history-search.md) | F | F_12 Persistent Agent Session 历史窗口检索：实施与决策记录 | yan_zj | [D-20261106-1641-persistent-agent-execution-and-context](../designs/archive/D_20261106_1641_persistent-agent-execution-context/design.md) |
| [F_20261107_1732_persistent-agent-session-state-record](F_20261013_persistent-agent-execution-context_session-state-record.md) | F | F_17 Persistent Agent 会话状态记录的加载与保存：实施与决策记录 | LasVie | [D-20261106-1641-persistent-agent-execution-and-context](../designs/archive/D_20261106_1641_persistent-agent-execution-context/design.md) |
| [F_20261107_1732_persistent-agent-spec-and-deep-agent-construction](F_20261012_persistent-agent-construction-and-isolation_spec-and-deep-agent-construction.md) | F | F_01 Persistent Agent Spec 与 DeepAgent 装配接入：实施与决策记录 | yan_zj | [D-20261106-1713-persistent-agent-construction-and-isolation](../designs/archive/D_20261106_1713_persistent-agent-construction-and-isolation/design.md) |
| [F_20261107_1732_persistent-agent-tool-intent-before-side-effect](F_20261010_persistent-agent-workspace-and-tool-effects_tool-intent-before-side-effect.md) | F | F_15 Persistent Agent 写操作执行前同步记账意图：实施与决策记录 | yan_zj | [D-20261106-1713-persistent-agent-workspace-and-tool-effects](../designs/archive/D_20261106_1713_persistent-agent-workspace-and-tool-effects/design.md) |
| [F_20261107_1732_persistent-agent-window-assembly](F_20261009_persistent-agent-execution-context_window-assembly.md) | F | F_06 Persistent Agent 按 Execution 组装窗口：实施与决策记录 | LasVie | [D-20261106-1641-persistent-agent-execution-and-context](../designs/archive/D_20261106_1641_persistent-agent-execution-context/design.md) |
| [F_20261107_1732_persistent-agent-window-management](F_20261013_persistent-agent-execution-context_window-management.md) | F | F_11 Persistent Agent 上下文窗口管理：实施与决策记录 | yan_zj | [D-20261106-1641-persistent-agent-execution-and-context](../designs/archive/D_20261106_1641_persistent-agent-execution-context/design.md) |
| [F_20261107_1732_persistent-agent-workspace-file-read](F_20261009_persistent-agent-workspace-and-tool-effects_workspace-file-read.md) | F | F_14 Persistent Agent 按调用授权读取办公空间文件：实施与决策记录 | yan_zj | [D-20261106-1713-persistent-agent-workspace-and-tool-effects](../designs/archive/D_20261106_1713_persistent-agent-workspace-and-tool-effects/design.md) |
| [F_20261107_1732_persistent-agent-workspace-file-write](F_20261012_persistent-agent-workspace-and-tool-effects_workspace-file-write.md) | F | F_16 Persistent Agent 按调用授权修改办公空间文件：实施与决策记录 | yan_zj | [D-20261106-1713-persistent-agent-workspace-and-tool-effects](../designs/archive/D_20261106_1713_persistent-agent-workspace-and-tool-effects/design.md) |

<a id="module-rsi-harness_rsi-evaluator"></a>

## rsi/harness_rsi/evaluator

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261204_0218_permission-rail-shield-cutover](F_20261204_0218_permission-rail-shield-cutover.md) | F | core 权限判定面切换 agent_shield manager（P2 第二批） | GYHHelloworld | 无独立 D：无独立 D：方案与裁决以外部文档《shield整合-任务规划.md》第 6/8 章硬约束与《P1-shield整合设计.md》§0/§4.2（P1-4 小设计，2026-12-03 评审通过）为依据，属 P2 阶段既定方案实施。 |

<a id="module-symphony"></a>

## symphony

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261221_1520_compose-experience](F_20261221_1520_compose-experience.md) | F | 编排经验与普通策略共用一次路由 | lin-xiaoyu | [D-20261221-1454-compose-experience](../designs/active/D-20261221-1454-compose-experience/design.md) |

<a id="module-unclassified"></a>

## 未分类

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261019_events_ev01-public-contract](F_20261019_events_ev01-public-contract.md) | F | EV-08 公共契约与接口基线设计方案 | 待确认 | 待核实 |
| [F_20261019_extension_package-source](F_20261019_extension_package-source.md) | F | EX-01 包声明、安装目录与依赖定序 | 待确认 | 待核实 |
| [F_20261019_extension_plan-runtime](F_20261019_extension_plan-runtime.md) | F | EX-02 单包 Plan、candidate 与生效记录 | 待确认 | 待核实 |
| [F_20261020_events_ev03-builder-ops](F_20261020_events_ev03-builder-ops.md) | F | EV-03 Builder/Ops 设计方案 | 待确认 | 待核实 |
| [F_20261021_extension_bus-wiring](F_20261021_extension_bus-wiring.md) | F | EX-04 candidate 发布与 Runtime–Bus 接线 | 待确认 | 待核实 |
| [F_20261021_extension_registry](F_20261021_extension_registry.md) | F | EX-03 Registry 管理入口 | 待确认 | 待核实 |
| [F_20261030_events_ops-package](F_20261030_events_ops-package.md) | F | ops.package 包信息读取能力设计方案 | 待确认 | 待核实 |
| [F_20261031_events_team-build-policy](F_20261031_events_team-build-policy.md) | F | team.build_policy 团队协作规则构建事件契约设计方案 | 待确认 | 待核实 |
| [F_20261031_events_team-monitor-event](F_20261031_events_team-monitor-event.md) | F | team.monitor_event 团队监控事件契约设计方案 | 待确认 | 待核实 |
| [F_20261102_events_ev10-agent-register-ops](F_20261102_events_ev10-agent-register-ops.md) | F | `ops.agent.register` / `agent.register` 特性设计 | 待确认 | 待核实 |
| [F_20261102_events_ops-store](F_20261102_events_ops-store.md) | F | store 持久化能力设计方案 | 待确认 | 待核实 |
| [F_20261103_events_ops-state](F_20261103_events_ops-state.md) | F | State 持久化与构建依赖设计方案 | 待确认 | 待核实 |
| [F_20261107_events_prompt-compose-event](F_20261107_events_prompt-compose-event.md) | F | `prompt.compose` 事件与 `ops.prompt.compose` 特性设计 | 待确认 | 待核实 |
| [F_20261107_events_prompt-section-event](F_20261107_events_prompt-section-event.md) | F | `prompt.section` 事件特性设计 | 待确认 | 待核实 |
| [F_20261108_extension_package-enable](F_20261108_extension_package-enable.md) | F | 扩展包启用状态 | 待确认 | 待核实 |
| [F_events_ev02-event-bus-engine](F_events_ev02-event-bus-engine.md) | F | EV-02 EventBus 注册与执行引擎设计方案 | 待确认 | 待核实 |
| [F_events_ev04-event-bus-integration](F_events_ev04-event-bus-integration.md) | F | EV-04 EventBus Build 与业务调用集成设计方案 | 待确认 | 待核实 |
| [F_events_ev05-handler-fault-tolerance](F_events_ev05-handler-fault-tolerance.md) | F | EV-05 扩展 Handler 容错机制设计方案 | 待确认 | 待核实 |
| [F_events_ev07-agent-runtime-business-events](F_events_ev07-agent-runtime-business-events.md) | F | EV-07 业务事件、嵌套触发与 AgentRuntime 集成设计方案 | 待确认 | 待核实 |
| [F_events_ev11-tool-register-ops](F_events_ev11-tool-register-ops.md) | F | `ops.tool.register` / `tool.register` 特性设计 | 待确认 | 待核实 |
| [F_events_fs-ops-events](F_events_fs-ops-events.md) | F | EV-12 FS 事件与 `ops.fs` 能力 | 待确认 | 待核实 |
| [F_events_handler-selection](F_events_handler-selection.md) | F | EventBus handler_ids 限定派发历史方案（已撤回） | 待确认 | 待核实 |
| [F_events_mcp-ops-events](F_events_mcp-ops-events.md) | F | EV-13 MCP 事件与 `ops.mcp` 能力 | 待确认 | 待核实 |
| [F_events_prompt-attachment-event](F_events_prompt-attachment-event.md) | F | `prompt.attachment` Agent Loop 事件特性设计 | 待确认 | 待核实 |
| [F_extension_domain-install-report](F_extension_domain-install-report.md) | F | 按域加载与共享安装报告 | 待确认 | 待核实 |
