---
title: 故障修复 B索引
author: sync_documents.py
generated: true
---

# 故障修复 B索引

由 sync_documents.py 从文档 frontmatter 自动生成；请修改源文档后重新生成，不手工维护。

按模块分组；跨模块文档在各相关分组展示。

## 模块导航

| 模块 |
|---|
| [agent-evolving](#module-agent-evolving) |
| [agent-teams](#module-agent-teams) |
| [agent_teams](#module-agent_teams) |
| [agent_teams/agent](#module-agent_teams-agent) |
| [agent_teams/group_chat](#module-agent_teams-group_chat) |
| [agent_teams/harness](#module-agent_teams-harness) |
| [agent_teams/observability](#module-agent_teams-observability) |
| [agent_teams/rails](#module-agent_teams-rails) |
| [agent_teams/runtime](#module-agent_teams-runtime) |
| [agent_teams/tools](#module-agent_teams-tools) |
| [agent_teams/workflow](#module-agent_teams-workflow) |
| [context-engine](#module-context-engine) |
| [core](#module-core) |
| [core.extension](#module-core-extension) |
| [core/common/security](#module-core-common-security) |
| [core/context_engine](#module-core-context_engine) |
| [core/controller](#module-core-controller) |
| [core/events](#module-core-events) |
| [core/foundation/llm](#module-core-foundation-llm) |
| [core/foundation/llm/model_clients](#module-core-foundation-llm-model_clients) |
| [core/foundation/prompt](#module-core-foundation-prompt) |
| [core/foundation/store/kv](#module-core-foundation-store-kv) |
| [core/foundation/tool](#module-core-foundation-tool) |
| [core/graph](#module-core-graph) |
| [core/graph/store](#module-core-graph-store) |
| [core/runner](#module-core-runner) |
| [core/runner/callback](#module-core-runner-callback) |
| [core/runner/drunner/dmessage_queue](#module-core-runner-drunner-dmessage_queue) |
| [core/session](#module-core-session) |
| [core/session/checkpointer](#module-core-session-checkpointer) |
| [core/session/tracer](#module-core-session-tracer) |
| [core/single_agent](#module-core-single_agent) |
| [core/sys_operation](#module-core-sys_operation) |
| [core/workflow](#module-core-workflow) |
| [extensions](#module-extensions) |
| [extensions/a2a](#module-extensions-a2a) |
| [extensions/observability](#module-extensions-observability) |
| [extensions/sys_operation/sandbox](#module-extensions-sys_operation-sandbox) |
| [extensions/tracer_otel](#module-extensions-tracer_otel) |
| [graph/store](#module-graph-store) |
| [harness](#module-harness) |
| [harness/moa](#module-harness-moa) |
| [harness/observability](#module-harness-observability) |
| [harness/personal_context](#module-harness-personal_context) |
| [harness/prompts/tools](#module-harness-prompts-tools) |
| [harness/rails](#module-harness-rails) |
| [harness/rails/memory](#module-harness-rails-memory) |
| [harness/rails/skills](#module-harness-rails-skills) |
| [harness/security](#module-harness-security) |
| [harness/subagents](#module-harness-subagents) |
| [harness/task_loop](#module-harness-task_loop) |
| [harness/tools](#module-harness-tools) |
| [harness/tools/browser_move](#module-harness-tools-browser_move) |
| [harness/tools/browser_move/decision](#module-harness-tools-browser_move-decision) |
| [harness/tools/browser_move/playwright_runtime](#module-harness-tools-browser_move-playwright_runtime) |
| [harness/tools/shell](#module-harness-tools-shell) |
| [harness/tools/subagent](#module-harness-tools-subagent) |
| [harness/tools/worktree](#module-harness-tools-worktree) |
| [harness_providers](#module-harness_providers) |
| [observability](#module-observability) |
| [runner](#module-runner) |
| [sandbox](#module-sandbox) |
| [session](#module-session) |
| [symphony](#module-symphony) |
| [symphony/shared/fingerprint](#module-symphony-shared-fingerprint) |
| [system-operations](#module-system-operations) |
| [tests/unit_tests/agent/react_agent](#module-tests-unit_tests-agent-react_agent) |
| [tooling](#module-tooling) |
| [workflow](#module-workflow) |

<a id="module-agent-evolving"></a>

## agent-evolving

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261215_2050_ppo-cancellation-ownership](agent-evolving/B_20261215_2050_ppo-cancellation-ownership.md) | B | PPO 取消与产物及样本归属一致性 | alan_cheng | 无独立 D：修正既有取消和固定样本批次的实现，保留 Run 枚举与序列化格式。 |

<a id="module-agent-teams"></a>

## agent-teams

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261216_1145_skill-retrieval-loop](agent_teams/B_20261216_1145_skill-retrieval-loop.md) | B | 成员装配前异步准备检索目录 | lin-xiaoyu | 无独立 D：基于 JiuwenSwarm 反馈定位的跨仓缺陷，沿用现有装配接口与检索契约。 |
| [B_20261220_1541_resume-owned-team-work](agent_teams/B_20261220_1541_resume-owned-team-work.md) | B | 团队暂停恢复后原成员未续跑在手任务 | zhanglongmin | 无独立 D：本次缺陷修复没有独立 D 文档，依据现有 AgentTeams 规约和 Issue 中的修复决策。 |
| [B_20261220_1542_reassigned-work-claimable](agent_teams/B_20261220_1542_reassigned-work-claimable.md) | B | 执行中任务改派后替补未开工 | zhanglongmin | 无独立 D：本次缺陷修复没有独立 D 文档，依据现有 AgentTeams 规约和 Issue 中的修复决策。 |
| [B_20261222_1605_async-task-cancel-swarmflow-idle-deadlock](agent_teams/B_20261222_1605_async-task-cancel-swarmflow-idle-deadlock.md) | B | async_task_cancel 绕过 BackgroundTaskController 取消 swarmflow 导致未发 WORKFLOW_STOPPED、会话永久卡在处理中 | weichenhao | 无独立 D：日常明确缺陷修复，未新增工具或改变公开契约，依据现有 S_18 / S_20 与 BackgroundTaskController 三步终止契约直接进入 jw-dev 修复；宿主侧 jiuwenswarm（WorkflowMonitorHandler + TeamHelpers）核实已支持 WORKFLOW_STOPPED 收敛与释放 held_idle，无需配套改动。关联 issue：jiuwenswarm#8742。 |
| [B_20261230_1940_native-v2-pause-model-items](agent_teams/B_20261230_1940_native-v2-pause-model-items.md) | B | native_v2 暂停时关闭模型流 item 并保留已用 ID | AlbertYulius | [D-20261127-1102-responses-native-support](../designs/active/D_20261127_1102_responses-native-support/design.md) |

<a id="module-agent_teams"></a>

## agent_teams

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_01_team-root-adopts-foreign-session-root](agent_teams/B_01_team-root-adopts-foreign-session-root.md) | B | Team 根 span 误认并发会话的 root，导致整条团队轨迹丢失 | alan_cheng | 待核实 |
| [B_02_native-harness-interrupt-checkpoint-before-output](agent_teams/B_02_native-harness-interrupt-checkpoint-before-output.md) | B | NativeHarness 中断结果输出前未持久化恢复状态 | wangcan103 | 待核实 |
| [B_03_task-updated-event-stale-payload](agent_teams/B_03_task-updated-event-stale-payload.md) | B | TASK_UPDATED 事件载荷取自写前快照且不携带任务状态 | wangcan103 | 待核实 |
| [B_04_autonomous-create-task-inline-member-leak](agent_teams/B_04_autonomous-create-task-inline-member-leak.md) | B | autonomous 团队的 leader 照着共享文案向 create_task 传 `member`，字段被静默丢弃、任务无主落板 | alan_cheng | 待核实 |
| [B_04_inbound-relative-time-and-mailbox-order](agent_teams/B_04_inbound-relative-time-and-mailbox-order.md) | B | 被唤醒成员倒序读邮箱，入站消息的相对时间写死在历史里 | alan_cheng | 待核实 |
| [B_05_paused-team-rebuilt-on-every-request](agent_teams/B_05_paused-team-rebuilt-on-every-request.md) | B | 同一模型选择被判成"换模型"，paused 团队每次追问都被拆掉重建 | alan_cheng | 待核实 |
| [B_06_scheduled-reassign-active-task-handoff-gap](agent_teams/B_06_scheduled-reassign-active-task-handoff-gap.md) | B | 调度模式：改派一个已开工的任务给尚未启动的成员后，新 owner 永远收不到交接 | alan_cheng | 待核实 |
| [B_07_team-interrupt-resume-entry-and-leader-ready](agent_teams/B_07_team-interrupt-resume-entry-and-leader-ready.md) | B | 团队中断关闭流后无恢复入口：裸文本恢复静默失效，recovery 流伪造 "None" 轮次 | wangcan103 | 待核实 |
| [B_08_single-branch-worktree-startup-failure](agent_teams/B_08_single-branch-worktree-startup-failure.md) | B | 单分支仓库的 worktree 基线失效导致调查成员未启动 | MengHan18 | 待核实 |
| [B_09_all-done-prompt-stalls-remaining-work](agent_teams/B_09_all-done-prompt-stalls-remaining-work.md) | B | 看板清空的收尾提示让 leader 停止建任务，且之后再清空不再提示 | alan_cheng | 待核实 |
| [B_09_session-db-bind-delete-race](agent_teams/B_09_session-db-bind-delete-race.md) | B | Concurrent session cleanup can break another session's bind | 待确认 | 待核实 |
| [B_09_summary-source-waiting-feedback](agent_teams/B_09_summary-source-waiting-feedback.md) | B | Summary 来源待验收时误提示 Owner 结束回合等待 | 待确认 | 待核实 |
| [B_10_task-assigned-to-retired-member-stalls](agent_teams/B_10_task-assigned-to-retired-member-stalls.md) | B | 任务派给已退役的任务级成员后整夜无人执行 | alan_cheng | 待核实 |
| [B_20261031_1134_org-ddl-bypasses-write-lock](agent_teams/B_20261031_1134_org-ddl-bypasses-write-lock.md) | B | 组织表 DDL 绕过写锁导致团队激活写池耗尽 | alan_cheng | 无独立 D：普通缺陷修复，沿用 F_83（DDL 走写锁）与 tools/AGENTS.md「数据库并发」的既有契约，无独立设计 |
| [B_20261104_2030_cancellation-cause-lifecycle](core_runtime/B_20261104_2030_cancellation-cause-lifecycle.md) | B | 压缩取消一律误报 failed 及标记生命周期残留窗口缺陷 | CharlesWang2030 | 无独立 D：c4e52b7c 引入 cancellation cause 注册表属于常规缺陷修复，未归档独立设计；本次为对该提交检视发现的标记生命周期缺陷的后续修复，沿用注册表现有契约（TTL、非消费式 resolve、前缀继承）。 |
| [B_20261104_2054_recovered-context-seed-and-execution-environment](agent_teams/B_20261104_2054_recovered-context-seed-and-execution-environment.md) | B | 冷恢复后成员策略 seed 与执行环境传递修复 | alan_cheng | 无独立 D：无独立 D；修复 F_20261104_1720_tool-execution-environment / F_20261104_1721_session-execution-settings 在冷恢复与远程调用路径上的遗漏。 |
| [B_20261105_0911_swarmflow-thirdparty-trajectory](agent_teams/B_20261105_0911_swarmflow-thirdparty-trajectory.md) | B | Swarmflow 三方 Agent 轨迹未绑定成员身份 | wangcan103 | 无独立 D：小范围补齐既有 HarnessTrajectoryRecorder 的 Swarmflow 接线，不新增协议或公开 API。 |
| [B_20261109_1731_preassigned-submit-plan-cas](agent_teams/B_20261109_1731_preassigned-submit-plan-cas.md) | B | 预派 PENDING 任务提交计划被 claim_task 的 CAS 拒绝，任务永久 pending | mulderlover | 无独立 D：缺陷修复，无独立设计；按现有 plan gate 状态机补齐已分配 PENDING 分支。 |
| [B_20261117_1240_swarmflow-fork-round-boundary-attachment](agent_teams/B_20261117_1240_swarmflow-fork-round-boundary-attachment.md) | B | Swarmflow fork 轮数边界被运行时附件消息整体前移一轮 | chenchunzhou | [SDD-0014](../designs/active/D_20260817_swarmflow-session-fork/design.md) |
| [B_20261117_1626_directed-assignment-notice-dropped](agent_teams/B_20261117_1626_directed-assignment-notice-dropped.md) | B | 定向指派/改派的通知被接收端 pending 判据丢弃，新 owner 永不唤醒 | xiajing | 无独立 D：缺陷修复只改消费端投递判据，不新增契约与机制；依据见 S_03（TASK_CLAIMED 定向投递）与 jiuwenswarm 问题 |
| [B_20261118_1142_shared-templates-name-leader-only-tools](agent_teams/B_20261118_1142_shared-templates-name-leader-only-tools.md) | B | 全员共享提示词模板点名 leader 专属工具误导 teammate | zhanglongmin | 无独立 D：日常文案修复，无独立设计文档；行为依据 F_76（提示词分层与渐进式披露）、F_122（framework 建队的 <team-policy> 投递）与 prompts/AGENTS.md 编辑规则 2。 |
| [B_20261125_1733_team_stopped_approval_mail](agent_teams/B_20261125_1733_team_stopped_approval_mail.md) | B | 停止成员的审批回执阻塞持久化 Team 完成 | MaxMadMax | [D-20261125-1414-team-stopped-approval-recovery](../designs/active/D_20261125_1414_team-stopped-approval-recovery/design.md)<br>[D-20261126-1704-team-lifecycle-boundaries](../designs/active/D_20261126_1704_team-lifecycle-boundaries/design.md) |
| [B_20261128_1130_framework-team-created-event](agent_teams/B_20261128_1130_framework-team-created-event.md) | B | framework 建队事件在订阅前发布被总线丢弃，插件漏收 team_created | zhanglongmin | 无独立 D：方案在缺陷分析对话中与用户逐点确认（三类事件一起补、顺序保持 spawned→created、持留仅由 framework 调用点激活），无独立 D。机制契约依据见 S_05（注册与拉起分离）、tools/AGENTS.md（TeamBackend 事件发布路径）与 extensions/AGENTS.md（监控桥 best-effort、不重放）。关联 issue：#2440。 |
| [B_20261130_2058_leader-row-role-teammate](agent_teams/B_20261130_2058_leader-row-role-teammate.md) | B | build_team 注册 leader 行漏传 role，落库恒为 teammate，查询链全员误标 | zhanglongmin | 无独立 D：方案经对话逐点确认（定性为漏参 bug 而非设计约定、宿主侧消费面核实后再动手），无独立 D。机制契约依据见 tools/AGENTS.md（build_team 注册语义）、monitor/models.py 的 MemberInfo 契约。宿主侧（jiuwenswarm）已核实无需配套改动。关联 issue：#2459。 |
| [B_20261201_1844_team-memory-background-close](harness/B_20261201_1844_team-memory-background-close.md) | B | 团队收尾与记忆后台写入解耦 | Wang Tao | 无独立 D：按已确认的缺陷修复方案调整 Team 清理，不新增持久化队列或抽取接口。 |
| [B_20261203_1644_event-bus-stale-shutdown-sentinel](agent_teams/B_20261203_1644_event-bus-stale-shutdown-sentinel.md) | B | EventBus 停启竞态遗留 SHUTDOWN 哨兵，恢复后循环立即退出、集群第二轮对话不消费 | zhanglongmin | 无独立 D：属 S_03_coordination-protocol 不变量 12（SHUTDOWN 哨兵契约）的缺陷修复与语义扩展。上游反馈 jiuwenswarm#7655（WorkSwarm 0.2.10 全量回归用例 0271），agent-core 关联 issue #2500。 |
| [B_20261203_1742_complete-unblocked-facts](agent_teams/B_20261203_1742_complete-unblocked-facts.md) | B | 任务完成提示未携带解锁事实，依赖任务受益人为完成者时无人认领（agent-core#2502 / jiuwenswarm#7657） | zhanglongmin | 无独立 D：方案在缺陷分析对话中与用户确认（完成返回携带解锁事实；不动事件路由与 _filter_self 不变量；不动系统提示词），无独立 D。渲染形态对称复用 F_120 的 upstream 模式。关联 issue：agent-core#2502（https://gitcode.com/openJiuwen/agent-core/issues/2502）、jiuwenswarm#7657（https://gitcode.com/openJiuwen/jiuwenswarm/issues/7657）。 |
| [B_20261203_1800_bilingual-persona](harness/B_20261203_1800_bilingual-persona.md) | B | persona / instruction / AGENT 假双语导致英文会话仍注入中文人设 | cursor-agent | 无独立 D：无独立 D；契约修订见 S_13_resources-packages；关联 GitCode |
| [B_20261203_2101_external-runtime-drops-input-with-run-context](agent_teams/B_20261203_2101_external-runtime-drops-input-with-run-context.md) | B | 带 RunContext 的用户输入投给三方 harness 成员时被静默丢弃 | alan_cheng | 无独立 D：调用方按既有 MemberRuntime 协议传参，协议与 TeamHarness 契约不变，无需独立设计。 |
| [B_20261203_2116_external-leader-start-refresh-splits-turn](agent_teams/B_20261203_2116_external-leader-start-refresh-splits-turn.md) | B | 外部 Leader 启动时单独公告团队上下文，把一次请求拆成两轮 | alan_cheng | 无独立 D：收窄既有 REFRESH_TEAM_CONTEXT 公告的适用角色，F_70 的投递契约不变，无需独立设计。 |
| [B_20261203_2125_external-leader-reply-never-committed](agent_teams/B_20261203_2125_external-leader-reply-never-committed.md) | B | 外部 Leader 的回复没有收尾 answer，宿主不提交最后一段回复 | alan_cheng | 无独立 D：补齐外部 Leader 与原生 Leader 相同的回合收尾输出，协议不变，无需独立设计。 |
| [B_20261204_0954_verification-off-leader-still-told-about-reviewers](agent_teams/B_20261204_0954_verification-off-leader-still-told-about-reviewers.md) | B | 任务验证关闭后，Leader 与成员的准则和工具描述仍大段讲验证者 | alan_cheng | 无独立 D：沿用既有 capability 槽门控（编辑规则 2：能力关掉时文案跟着消失、gate 与工具同源），新增一个 gate 信号，无需独立设计。 |
| [B_20261204_1057_external-leader-runs-incompatible-pool-model](agent_teams/B_20261204_1057_external-leader-runs-incompatible-pool-model.md) | B | 三方 harness Leader 拿到协议不兼容的池模型，CLI 报模型不存在 | alan_cheng | 无独立 D：把成员侧既有的 CLI 协议过滤补到 Leader 的模型解析上，模型分配契约不变，无需独立设计。 |
| [B_20261207_1449_reliability-deferred-build-defects](agent_teams/B_20261207_1449_reliability-deferred-build-defects.md) | B | 可靠性延迟构建的发布目标 / 绑定时序 / 配置透传 / 输出校验 / 快照隔离 / 失败中止缺陷 | zhanglongmin | [D-20261125-1052-team-reliability-harness-events](../designs/archive/D_20261125_1052_team-reliability-harness-events/design.md) |
| [B_20261211_1651_meeting-mysql-longtext](agent_teams/B_20261211_1651_meeting-mysql-longtext.md) | B | Widen meeting text columns on MySQL and MariaDB | Chu Phan Hien | 无独立 D：Targeted storage fix covered by the existing agent teams schema spec. |
| [B_20261214_2030_trajectory_window_reclamation](openjiuwen/observability/B_20261214_2030_trajectory_window_reclamation.md) | B | #2691 轨迹窗口驻留与续聊恢复 | zhanglongmin | 无独立 D：本文记录 Core 轨迹窗口回收、续聊协议、OTel 导出过滤和待验证项。 |
| [B_20261215_1103_leader-model-error-feedback](agent_teams/B_20261215_1103_leader-model-error-feedback.md) | B | Leader 的模型失败告警反复触发自身调用 | weichenhao | 无独立 D：修复既有可靠性框架的模型失败反馈循环，无独立设计。 |
| [B_20261215_1713_self-unblocked-direct-notice](agent_teams/B_20261215_1713_self-unblocked-direct-notice.md) | B | 依赖任务解锁后完成者自身收不到任何投递，汇总任务永停 pending（case 0337 trace 证据） | zhanglongmin | 无独立 D：方案在缺陷分析对话中与用户确认：完成解锁指派自己的任务时经 deliver_input 直达提醒；不动 _filter_self 不变量、不经 mailbox、不做成员 finish 后查板兜底。无独立 D。 |

<a id="module-agent_teams-agent"></a>

## agent_teams/agent

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261225_1355_team-turn-root-request-id-adx-identity](agent_teams/B_20261225_1355_team-turn-root-request-id-adx-identity.md) | B | Team 周期 root 复用、请求身份缺失与 ADX 客户端身份传播修复 | yanzidi | 无独立 D：普通缺陷修复；沿用 S_14 与 AC-2/AC-3/AC-4 契约，无独立设计 |

<a id="module-agent_teams-group_chat"></a>

## agent_teams/group_chat

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261130_1717_group-mentions-reject-leader](agent_teams/B_20261130_1717_group-mentions-reject-leader.md) | B | 群聊 mentions 与 notify_group_member 禁止唤醒内部 team-leader | weichenhao | 无独立 D：无独立 D：日常明确缺陷修复，遵循群聊模式下 team-leader 为内部宿主协调者、不作为可见群成员被公开 @ 或通知唤醒的既有契约。 |

<a id="module-agent_teams-harness"></a>

## agent_teams/harness

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261201_1222_steer-settle-race](agent_teams/B_20261201_1222_steer-settle-race.md) | B | steer 晚到撞上回合收尾被滞留共享队列，报数团队永久静止（#7296） | zhanglongmin | 无独立 D：方案在缺陷分析对话中与用户逐点确认（交接复用 follow-up 准入、pause 不动、PAUSING 一律排队、abort 对称丢弃），无独立 D。队列语义依据见 openjiuwen/agent_teams/harness/AGENTS.md「输入队列」段与 S_18。关联 issue：jiuwenswarm#7296（<https://gitcode.com/openJiuwen/jiuwenswarm/issues/7296>），分析归档于 D:\issues\jiiuwenswarm\7296\analysis.md。 |

<a id="module-agent_teams-observability"></a>

## agent_teams/observability

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261225_1355_team-turn-root-request-id-adx-identity](agent_teams/B_20261225_1355_team-turn-root-request-id-adx-identity.md) | B | Team 周期 root 复用、请求身份缺失与 ADX 客户端身份传播修复 | yanzidi | 无独立 D：普通缺陷修复；沿用 S_14 与 AC-2/AC-3/AC-4 契约，无独立设计 |

<a id="module-agent_teams-rails"></a>

## agent_teams/rails

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261221_1642_skill-refresh-shared-subagent-rail](harness/B_20261221_1642_skill-refresh-shared-subagent-rail.md) | B | 子代理共享 SkillUseRail 导致 Skill 刷新失败 | william9200000 | 无独立 D：用户确认跳过独立设计，按现有 create_subagent 的 fork_for_agent 分发做最小修复。 |

<a id="module-agent_teams-runtime"></a>

## agent_teams/runtime

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261225_1355_team-turn-root-request-id-adx-identity](agent_teams/B_20261225_1355_team-turn-root-request-id-adx-identity.md) | B | Team 周期 root 复用、请求身份缺失与 ADX 客户端身份传播修复 | yanzidi | 无独立 D：普通缺陷修复；沿用 S_14 与 AC-2/AC-3/AC-4 契约，无独立设计 |

<a id="module-agent_teams-tools"></a>

## agent_teams/tools

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261130_1717_group-mentions-reject-leader](agent_teams/B_20261130_1717_group-mentions-reject-leader.md) | B | 群聊 mentions 与 notify_group_member 禁止唤醒内部 team-leader | weichenhao | 无独立 D：无独立 D：日常明确缺陷修复，遵循群聊模式下 team-leader 为内部宿主协调者、不作为可见群成员被公开 @ 或通知唤醒的既有契约。 |

<a id="module-agent_teams-workflow"></a>

## agent_teams/workflow

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261102_1120_avatar-child-session-trace-root](agent_teams/B_20261102_1120_avatar-child-session-trace-root.md) | B | Swarmflow avatar child session 找不到 Team 轨迹 root | wangcan103 | 无独立 D：普通缺陷修复；沿用 S_18 的 session 隔离契约，无独立设计 |

<a id="module-context-engine"></a>

## context-engine

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261215_2030_interrupted-round-offload](context-engine/B_20261215_2030_interrupted-round-offload.md) | B | 中断历史缺少最终回复时的旧轮卸载 | alan_cheng | 无独立 D：修复 keep_last_round 既有约束，无新增公开契约。 |

<a id="module-core"></a>

## core

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261126_2110_single-component-exception-config](core_runtime/B_20261126_2110_single-component-exception-config.md) | B | 单组件直调错误路径被 AttributeError 掩盖原始组件异常 | linghb | 无独立 D：对单组件直调路径的对齐性修复,不改变任何契约,无需独立设计。 |
| [B_20261126_2185_dashscope-connector-ownership](core_runtime/B_20261126_2185_dashscope-connector-ownership.md) | B | DashscopeEmbedding 共享 TCPConnector 被首个 ClientSession 关闭 | linghb | 无独立 D：单参数修复,不改变契约与公开接口,无需独立设计。 |
| [B_20261126_2215_log-rollover-truncate-guard](core_runtime/B_20261126_2215_log-rollover-truncate-guard.md) | B | 日志滚动备份复制失败仍截断活动文件造成日志段丢失 | linghb | 无独立 D：单点数据安全修复,不改变契约与公开接口,无需独立设计。 |

<a id="module-core-extension"></a>

## core.extension

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261125_1733_team_stopped_approval_mail](agent_teams/B_20261125_1733_team_stopped_approval_mail.md) | B | 停止成员的审批回执阻塞持久化 Team 完成 | MaxMadMax | [D-20261125-1414-team-stopped-approval-recovery](../designs/active/D_20261125_1414_team-stopped-approval-recovery/design.md)<br>[D-20261126-1704-team-lifecycle-boundaries](../designs/active/D_20261126_1704_team-lifecycle-boundaries/design.md) |

<a id="module-core-common-security"></a>

## core/common/security

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261203_0012_windows-test-env-platform-gating](core_runtime/B_20261203_0012_windows-test-env-platform-gating.md) | B | Windows 上四组单测误报：环境变量槽位、子进程探针环境、POSIX-only 特性缺 gating、git 路径分隔符 | linghb | 无独立 D：平台特定测试修复与一处返回值归一，不改变公开契约，无需独立设计。 |
| [B_20261224_1659_url-ssrf-reserved-ranges](core_runtime/B_20261224_1659_url-ssrf-reserved-ranges.md) | B | UrlUtils SSRF 内网判定漏掉 169.254.0.0/16 等保留网段，云元数据地址被放行 | fww111 | 无独立 D：常规安全判定补全，沿用既有 _ip_to_long 范围比较实现，无契约变化，无需独立设计。 |

<a id="module-core-context_engine"></a>

## core/context_engine

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261103_1050_grandocean-review-feedback](core_runtime/B_20261103_1050_grandocean-review-feedback.md) | B | grandocean 七项检视意见的兼容性修复 | alan_cheng | 无独立 D：用户明确要求按已有七条检视意见直接开发并补测试，无独立设计文档。 |
| [B_20261104_2030_cancellation-cause-lifecycle](core_runtime/B_20261104_2030_cancellation-cause-lifecycle.md) | B | 压缩取消一律误报 failed 及标记生命周期残留窗口缺陷 | CharlesWang2030 | 无独立 D：c4e52b7c 引入 cancellation cause 注册表属于常规缺陷修复，未归档独立设计；本次为对该提交检视发现的标记生命周期缺陷的后续修复，沿用注册表现有契约（TTL、非消费式 resolve、前缀继承）。 |
| [B_20261111_2314_clear-messages-window-truncation](core_runtime/B_20261111_2314_clear-messages-window-truncation.md) | B | clear_messages 因窗口截断无法清空底层缓冲导致旧消息重回模型上下文 | CharlesWang2030 | 无独立 D：契约违背的常规缺陷修复，未归档独立设计；清空语义以 context_engine/base.py 抽象方法 docstring 为唯一契约依据，修复方向为使实现回归既有契约，无新增契约或方案取舍。 |

<a id="module-core-controller"></a>

## core/controller

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261103_1050_grandocean-review-feedback](core_runtime/B_20261103_1050_grandocean-review-feedback.md) | B | grandocean 七项检视意见的兼容性修复 | alan_cheng | 无独立 D：用户明确要求按已有七条检视意见直接开发并补测试，无独立设计文档。 |

<a id="module-core-events"></a>

## core/events

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261214_1715_turn-start-tool-context](harness/B_20261214_1715_turn-start-tool-context.md) | B | turn.start 中的工具直调遗漏本轮 RunContext | zhangyaomaggie | 无独立 D：修复已有 Ops 执行入口的上下文传递，沿用 Events S_01 第 8 节的权限检查契约。 |
| [B_20261221_1946_extension-tool-call-error-replay](core_runtime/B_20261221_1946_extension-tool-call-error-replay.md) | B | 嵌套扩展 tool.call 失败被重放为 turn.step 的错误 | yangzequ | 无独立 D：问题可由现有事件契约和日志复现，无独立设计文档。 |

<a id="module-core-foundation-llm"></a>

## core/foundation/llm

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261105_1628_llm-usage-model-name-response-first](core_runtime/B_20261105_1628_llm-usage-model-name-response-first.md) | B | LLM usage.model_name 改为响应体 model 优先 | yidaaichixia | 无独立 D：语义纠错类修复；依据 GenAI 语义约定对 gen_ai.response.model 的定义（生成响应的模型名）与同文件 response_model 既有响应体优先取法，无独立方案取舍需要设计文档。 |
| [B_20261110_2112_anthropic-disabled-thinking-fallback](core_runtime/B_20261110_2112_anthropic-disabled-thinking-fallback.md) | B | Anthropic Messages 支持图谱关闭思考失败后的回退 | lin-xiaoyu | 无独立 D：补齐已有请求级关闭思考回退在 Anthropic 非流式调用中的接入。 |
| [B_20261116_1636_glm53-flash-reasoning-levels](core_runtime/B_20261116_1636_glm53-flash-reasoning-levels.md) | B | GLM-5.3-Flash 推理强度与禁用编码修复 | lizhiyuan | 无独立 D：用户已确认继续采用端点/模型族静态能力表；本次仅补齐既有 Zhipu 配置的一个模型族，无独立设计。 |
| [B_20261116_1708_symphony-temperature-fallback](core_runtime/B_20261116_1708_symphony-temperature-fallback.md) | B | Symphony 构图在模型拒绝温度参数后恢复 | lin-xiaoyu | 无独立 D：按已确认的发布线补丁方案扩展已有请求参数回退。 |
| [B_20261127_1146_browser-screenshots-reach-model](harness/B_20261127_1146_browser-screenshots-reach-model.md) | B | Browser screenshots never reached vision models | AlbertYulius | 无独立 D：No design covers this fix. The bug was found while planning the Responses API work (issue |
| [B_20261203_1653_empty-text-provider-boundary](core_runtime/B_20261203_1653_empty-text-provider-boundary.md) | B | 模型请求空文本过滤与工具空结果语义保护 | zmingh | 无独立 D：修复已有消息内容与工具结果契约，无独立设计。 |
| [B_20261204_1124_affinity-stream-usage](core_runtime/B_20261204_1124_affinity-stream-usage.md) | B | 亲和模式流式响应丢失 usage | MengHan18 | 无独立 D：修复现有 usage 传播契约；用户方案位于工作区 docs_design/D-bug/D3-261204一体机算力亲和usage/02方案/一体机亲和模式usage修复方案.md，未注册独立 D 标识。 |
| [B_20261211_2017_model-stream-cancellation-race](core_runtime/B_20261211_2017_model-stream-cancellation-race.md) | B | 模型流读取在 chunk 就绪与外部取消重叠时丢失取消 | zhanglongmin | 无独立 D：修复现有模型流的外部取消传播，沿用首个输出和空闲超时预算。 |
| [B_20261216_1309_responses-session-header](core_runtime/B_20261216_1309_responses-session-header.md) | B | Agent runs in Responses mode never sent the session id | AlbertYulius | 无独立 D：No design covers this fix. The bug was found while working on the Responses API (issue #2898), and this fix is separate from that work. |
| [B_20261224_2015_openai-loop-client-pooling](openjiuwen/core/foundation/llm/B_20261224_2015_openai-loop-client-pooling.md) | B | OpenAI 异步客户端跨事件循环复用 | yangzequ | 无独立 D：修复既有异步 HTTP 连接生命周期与事件循环归属问题，沿用 Responses 的连接身份和循环隔离设计，无独立设计文档。 |

<a id="module-core-foundation-llm-model_clients"></a>

## core/foundation/llm/model_clients

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261117_1727_anthropic-output-limit-errors](openjiuwen/core/B_20261117_1727_anthropic-output-limit-errors.md) | B | 模型输出上限截断可见错误修复 | lizhiyuan | 无独立 D：用户在本轮会话确认的 Anthropic 输出上限错误处理范围，未形成独立设计文档。 |

<a id="module-core-foundation-prompt"></a>

## core/foundation/prompt

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261224_1710_prompt-dotted-placeholder](core_runtime/B_20261224_1710_prompt-dotted-placeholder.md) | B | 点号占位符经 PromptAssembler/PromptTemplate.format 渲染抛 FrameworkError 修复 | fww111 | 无独立 D：对既有 PromptAssembler 渲染数据流的小范围实现缺陷修复，对齐 TextableVariable 既有语义，未形成独立设计文档。 |

<a id="module-core-foundation-store-kv"></a>

## core/foundation/store/kv

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261211_1635_kv-exclusive-set-plain-json-payload](core_runtime/B_20261211_1635_kv-exclusive-set-plain-json-payload.md) | B | exclusive_set 在键持有普通 JSON 值时崩溃或错误接管 | chenghui0417 | 无独立 D：对既有 exclusive_set 契约的防御性修复，与同仓 get() / ShelveStore 的既有口径对齐，无独立设计。 |

<a id="module-core-foundation-tool"></a>

## core/foundation/tool

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261118_1133_tool-enum-schema](core_runtime/B_20261118_1133_tool-enum-schema.md) | B | 工具枚举参数的 JSON 类型推断修复 | liaojunzhuo-sefonsoft | 无独立 D：单模块修复既有 Enum 类型注解的 Schema 生成错误，不新增公开接口或改变枚举合法值契约。 |
| [B_20261127_1146_browser-screenshots-reach-model](harness/B_20261127_1146_browser-screenshots-reach-model.md) | B | Browser screenshots never reached vision models | AlbertYulius | 无独立 D：No design covers this fix. The bug was found while planning the Responses API work (issue |
| [B_20261203_1653_empty-text-provider-boundary](core_runtime/B_20261203_1653_empty-text-provider-boundary.md) | B | 模型请求空文本过滤与工具空结果语义保护 | zmingh | 无独立 D：修复已有消息内容与工具结果契约，无独立设计。 |

<a id="module-core-graph"></a>

## core/graph

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261215_1459_vertex-zero-timeout-contract](core_runtime/B_20261215_1459_vertex-zero-timeout-contract.md) | B | 节点 timeout=0 被判为立即超时，与零值及负值表示不限制超时的契约不一致 | huangyuzhe | 无独立 D：实现向已文档化契约对齐的局部修复，不改变公开契约，无需独立设计。 |

<a id="module-core-graph-store"></a>

## core/graph/store

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261224_1844_restricted-unpickle-event-type](graph-store/B_20261224_1844_restricted-unpickle-event-type.md) | B | 受限反序列化白名单纳入 EventType 修复多工作流中断恢复失败 | fww111 | 无独立 D：明确的白名单缺失修复，无独立设计文档。 |

<a id="module-core-runner"></a>

## core/runner

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261210_0038_agent-stream-mode-selection](harness/B_20261210_0038_agent-stream-mode-selection.md) | B | Agent stream subscriptions returned unselected writer channels | wangjianyu | 无独立 D：Restores the existing native stream subscription contract. |
| [B_20261225_1355_team-turn-root-request-id-adx-identity](agent_teams/B_20261225_1355_team-turn-root-request-id-adx-identity.md) | B | Team 周期 root 复用、请求身份缺失与 ADX 客户端身份传播修复 | yanzidi | 无独立 D：普通缺陷修复；沿用 S_14 与 AC-2/AC-3/AC-4 契约，无独立设计 |

<a id="module-core-runner-callback"></a>

## core/runner/callback

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261127_2030_trigger-parallel-session-injection](openjiuwen/core/B_20261127_2030_trigger-parallel-session-injection.md) | B | trigger_parallel 回调会话注入串用修复 | zhangzj | 无独立 D：对既有 AsyncCallbackFramework 契约的小范围实现缺陷修复，未形成独立设计文档。 |
| [B_20261203_0832_signature-cache-pins-rails](agent_rl/B_20261203_0832_signature-cache-pins-rails.md) | B | 回调签名缓存以 bound method 为 key，钉住 rail 导致长跑 OOM | TronZhang | 无独立 D：迁移期定位到的宿主内存泄漏，与 verl 版本无关，随离线 RL 迁移一并修复。 |

<a id="module-core-runner-drunner-dmessage_queue"></a>

## core/runner/drunner/dmessage_queue

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261103_1050_grandocean-review-feedback](core_runtime/B_20261103_1050_grandocean-review-feedback.md) | B | grandocean 七项检视意见的兼容性修复 | alan_cheng | 无独立 D：用户明确要求按已有七条检视意见直接开发并补测试，无独立设计文档。 |

<a id="module-core-session"></a>

## core/session

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261103_1050_grandocean-review-feedback](core_runtime/B_20261103_1050_grandocean-review-feedback.md) | B | grandocean 七项检视意见的兼容性修复 | alan_cheng | 无独立 D：用户明确要求按已有七条检视意见直接开发并补测试，无独立设计文档。 |

<a id="module-core-session-checkpointer"></a>

## core/session/checkpointer

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261127_1537_pymilvus-dead-import](core_runtime/B_20261127_1537_pymilvus-dead-import.md) | B | 删除 inmemory checkpointer 的未使用 pymilvus 导入 | Huazijiayou | 无独立 D：单行未使用导入删除，无独立设计文档。 |
| [B_20261203_0012_windows-test-env-platform-gating](core_runtime/B_20261203_0012_windows-test-env-platform-gating.md) | B | Windows 上四组单测误报：环境变量槽位、子进程探针环境、POSIX-only 特性缺 gating、git 路径分隔符 | linghb | 无独立 D：平台特定测试修复与一处返回值归一，不改变公开契约，无需独立设计。 |

<a id="module-core-session-tracer"></a>

## core/session/tracer

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261108_2028_llm-span-model-display-name](core_runtime/B_20261108_2028_llm-span-model-display-name.md) | B | llm span 的 gen_ai.request.model 与 span 名显示网关服务 ID 而非模型名缺陷 | yidaaichixia | 无独立 D：常规缺陷修复（遥测展示层纯增量可选字段），无方案取舍与公开契约变更，未归档独立设计。 |

<a id="module-core-single_agent"></a>

## core/single_agent

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261117_1727_anthropic-output-limit-errors](openjiuwen/core/B_20261117_1727_anthropic-output-limit-errors.md) | B | 模型输出上限截断可见错误修复 | lizhiyuan | 无独立 D：用户在本轮会话确认的 Anthropic 输出上限错误处理范围，未形成独立设计文档。 |
| [B_20261127_1146_browser-screenshots-reach-model](harness/B_20261127_1146_browser-screenshots-reach-model.md) | B | Browser screenshots never reached vision models | AlbertYulius | 无独立 D：No design covers this fix. The bug was found while planning the Responses API work (issue |
| [B_20261127_1737_traced-tool-timeout](core_runtime/B_20261127_1737_traced-tool-timeout.md) | B | 调用追踪导致 Bash 自定义超时失效 | MengHan18 | 无独立 D：修复已有工具调用预算契约，无新增 API 或独立设计。 |
| [B_20261203_1653_empty-text-provider-boundary](core_runtime/B_20261203_1653_empty-text-provider-boundary.md) | B | 模型请求空文本过滤与工具空结果语义保护 | zmingh | 无独立 D：修复已有消息内容与工具结果契约，无独立设计。 |
| [B_20261204_1124_affinity-stream-usage](core_runtime/B_20261204_1124_affinity-stream-usage.md) | B | 亲和模式流式响应丢失 usage | MengHan18 | 无独立 D：修复现有 usage 传播契约；用户方案位于工作区 docs_design/D-bug/D3-261204一体机算力亲和usage/02方案/一体机亲和模式usage修复方案.md，未注册独立 D 标识。 |
| [B_20261210_0038_agent-stream-mode-selection](harness/B_20261210_0038_agent-stream-mode-selection.md) | B | Agent stream subscriptions returned unselected writer channels | wangjianyu | 无独立 D：Restores the existing native stream subscription contract. |
| [B_20261216_1309_responses-session-header](core_runtime/B_20261216_1309_responses-session-header.md) | B | Agent runs in Responses mode never sent the session id | AlbertYulius | 无独立 D：No design covers this fix. The bug was found while working on the Responses API (issue #2898), and this fix is separate from that work. |
| [B_20261221_1946_extension-tool-call-error-replay](core_runtime/B_20261221_1946_extension-tool-call-error-replay.md) | B | 嵌套扩展 tool.call 失败被重放为 turn.step 的错误 | yangzequ | 无独立 D：问题可由现有事件契约和日志复现，无独立设计文档。 |

<a id="module-core-sys_operation"></a>

## core/sys_operation

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261104_2054_recovered-context-seed-and-execution-environment](agent_teams/B_20261104_2054_recovered-context-seed-and-execution-environment.md) | B | 冷恢复后成员策略 seed 与执行环境传递修复 | alan_cheng | 无独立 D：无独立 D；修复 F_20261104_1720_tool-execution-environment / F_20261104_1721_session-execution-settings 在冷恢复与远程调用路径上的遗漏。 |
| [B_20261218_1144_windows-uac-result](harness/B_20261218_1144_windows-uac-result.md) | B | Windows 授权启动与子进程结果混淆 | ShowHsiang | 无独立 D：用户确认按现有工具和权限契约修复，无独立设计。 |
| [B_20261221_0939_posix-guardian-reaping-sandbox-procfs](core_runtime/B_20261221_0939_posix-guardian-reaping-sandbox-procfs.md) | B | OHOS 平台串未走 procfs 分支致 shell guardian 永不回收、进程配额耗尽 | dufengyang | 无独立 D：针对 _posix_members 平台路由的定向修复（平台串枚举加入 ohos），不改条目级 fail-safe 契约，日常明确修复，无独立设计。 |
| [B_20261229_1540_git-bash-discovery](core_runtime/B_20261229_1540_git-bash-discovery.md) | B | Windows 上 Git Bash 查找不全且命中 launcher | chenran (L) | 无独立 D：用户确认按现有 shell 执行契约修复，无独立设计。 |

<a id="module-core-workflow"></a>

## core/workflow

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261116_2246_subworkflow-stream-batch-mode](core_runtime/B_20261116_2246_subworkflow-stream-batch-mode.md) | B | 子工作流默认批式配置被流式边调用时 _sub_stream 必崩的缩进缺陷 | CharlesWang2030 | 无独立 D：常规缺陷修复，未归档独立设计；修复方案在 CORE-02 问题分析归档中确认（缩进修正 + 批式回退），沿用 _sub_invoke 既有批式返回契约，无新增公开 API。 |

<a id="module-extensions"></a>

## extensions

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261126_2140_aio-provider-contract](openjiuwen/B_20261126_2140_aio-provider-contract.md) | B | AIO sandbox provider 忽略 overwrite 与 cwd 契约并用 chunk_size 截断读取 | linghb | 无独立 D：对 AIO provider 与兄弟 provider 契约对齐的修复,不改变公共接口,无需独立设计。 |
| [B_20261126_2165_jiuwenbox-windows-killpg](openjiuwen/B_20261126_2165_jiuwenbox-windows-killpg.md) | B | jiuwenbox 本地超时清理在 Windows 上因 AttributeError 失效留下孤儿进程 | linghb | 无独立 D：单点异常类型修正,不改变任何契约,无需独立设计。 |

<a id="module-extensions-a2a"></a>

## extensions/a2a

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261103_1050_grandocean-review-feedback](core_runtime/B_20261103_1050_grandocean-review-feedback.md) | B | grandocean 七项检视意见的兼容性修复 | alan_cheng | 无独立 D：用户明确要求按已有七条检视意见直接开发并补测试，无独立设计文档。 |

<a id="module-extensions-observability"></a>

## extensions/observability

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261102_1120_avatar-child-session-trace-root](agent_teams/B_20261102_1120_avatar-child-session-trace-root.md) | B | Swarmflow avatar child session 找不到 Team 轨迹 root | wangcan103 | 无独立 D：普通缺陷修复；沿用 S_18 的 session 隔离契约，无独立设计 |
| [B_20261214_2030_trajectory_window_reclamation](openjiuwen/observability/B_20261214_2030_trajectory_window_reclamation.md) | B | #2691 轨迹窗口驻留与续聊恢复 | zhanglongmin | 无独立 D：本文记录 Core 轨迹窗口回收、续聊协议、OTel 导出过滤和待验证项。 |
| [B_20261225_1355_team-turn-root-request-id-adx-identity](agent_teams/B_20261225_1355_team-turn-root-request-id-adx-identity.md) | B | Team 周期 root 复用、请求身份缺失与 ADX 客户端身份传播修复 | yanzidi | 无独立 D：普通缺陷修复；沿用 S_14 与 AC-2/AC-3/AC-4 契约，无独立设计 |

<a id="module-extensions-sys_operation-sandbox"></a>

## extensions/sys_operation/sandbox

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261225_1355_team-turn-root-request-id-adx-identity](agent_teams/B_20261225_1355_team-turn-root-request-id-adx-identity.md) | B | Team 周期 root 复用、请求身份缺失与 ADX 客户端身份传播修复 | yanzidi | 无独立 D：普通缺陷修复；沿用 S_14 与 AC-2/AC-3/AC-4 契约，无独立设计 |

<a id="module-extensions-tracer_otel"></a>

## extensions/tracer_otel

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261108_2028_llm-span-model-display-name](core_runtime/B_20261108_2028_llm-span-model-display-name.md) | B | llm span 的 gen_ai.request.model 与 span 名显示网关服务 ID 而非模型名缺陷 | yidaaichixia | 无独立 D：常规缺陷修复（遥测展示层纯增量可选字段），无方案取舍与公开契约变更，未归档独立设计。 |

<a id="module-graph-store"></a>

## graph/store

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261217_2218_pickle-rce](graph-store/B_20261217_2218_pickle-rce.md) | B | Checkpoint 状态反序列化任意代码执行修复记录 | zhangzj | 无独立 D：明确的安全缺陷修复，无独立设计文档。 |

<a id="module-harness"></a>

## harness

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261104_2030_cancellation-cause-lifecycle](core_runtime/B_20261104_2030_cancellation-cause-lifecycle.md) | B | 压缩取消一律误报 failed 及标记生命周期残留窗口缺陷 | CharlesWang2030 | 无独立 D：c4e52b7c 引入 cancellation cause 注册表属于常规缺陷修复，未归档独立设计；本次为对该提交检视发现的标记生命周期缺陷的后续修复，沿用注册表现有契约（TTL、非消费式 resolve、前缀继承）。 |
| [B_20261111_2006_sandbox-shell-output](harness/B_20261111_2006_sandbox-shell-output.md) | B | 本地沙箱内回读 Shell 超长输出 | 羿寒 王 | 无独立 D：按已确认的沙箱内存储方案修复现有工具结果回读契约。 |
| [B_20261114_1107_interactive-memory-turn](harness/B_20261114_1107_interactive-memory-turn.md) | B | 交互式中断恢复后记忆丢失修复 | robin1217 | 无独立 D：本次按对话中确认的 D3 收敛方案修复，未建立独立 D 文档；外部 F08 的 D3 是决策编号，不是设计资产标识。 |
| [B_20261117_2130_subagent-type-name-variants](harness/B_20261117_2130_subagent-type-name-variants.md) | B | subagent_type 名称机械变体导致子代理委派失败 | mulderlover | 无独立 D：确定性名称归一化缺陷修复，无独立设计；只映射到已注册/已允许名称，不做模糊匹配 |
| [B_20261126_2055_lsp-client-crash-reporting](harness/B_20261126_2055_lsp-client-crash-reporting.md) | B | LSP 客户端 EOF 崩溃不上报、超时请求条目泄漏与 Windows 文件 URI 未编码 | linghb | 无独立 D：对 LSP 客户端通信层的三处确定性缺陷修复，不改变对外契约，无需独立设计。 |
| [B_20261201_1844_team-memory-background-close](harness/B_20261201_1844_team-memory-background-close.md) | B | 团队收尾与记忆后台写入解耦 | Wang Tao | 无独立 D：按已确认的缺陷修复方案调整 Team 清理，不新增持久化队列或抽取接口。 |
| [B_20261203_1800_bilingual-persona](harness/B_20261203_1800_bilingual-persona.md) | B | persona / instruction / AGENT 假双语导致英文会话仍注入中文人设 | cursor-agent | 无独立 D：无独立 D；契约修订见 S_13_resources-packages；关联 GitCode |
| [B_20261208_0104_interrupted-call-unlisted](harness/B_20261208_0104_interrupted-call-unlisted.md) | B | 返回前中断的工具调用从撤销清单中消失 | Song Haoran | [D-20261129-1937-tool-undo](../designs/active/D-20261129-1937-tool-undo/design.md) |
| [B_20261208_0123_package-revert-removes-later-install](harness/B_20261208_0123_package-revert-removes-later-install.md) | B | 撤销一次包升级，卸载了之后独立安装的包 | Song Haoran | [D-20261129-1937-tool-undo](../designs/active/D-20261129-1937-tool-undo/design.md) |
| [B_20261208_0220_revert-result-counts-kept-parts-done](harness/B_20261208_0220_revert-result-counts-kept-parts-done.md) | B | 撤销结果把留下的部分算作完成 | Song Haoran | [D-20261129-1937-tool-undo](../designs/active/D-20261129-1937-tool-undo/design.md) |
| [B_20261208_0221_revert-note-lost-before-delivery](harness/B_20261208_0221_revert-note-lost-before-delivery.md) | B | 撤销说明在送达模型前出队，下一轮出错时丢失 | Song Haoran | [D-20261129-1937-tool-undo](../designs/active/D-20261129-1937-tool-undo/design.md) |
| [B_20261208_0910_outside-file-unread-after-call-unlisted](harness/B_20261208_0910_outside-file-unread-after-call-unlisted.md) | B | 工作区外新建的文件调用后读不回，操作从撤销清单消失 | Song Haoran | [D-20261129-1937-tool-undo](../designs/active/D-20261129-1937-tool-undo/design.md) |
| [B_20261208_0911_directory-permission-revert-does-nothing](harness/B_20261208_0911_directory-permission-revert-does-nothing.md) | B | 只改了已有目录的权限，撤销报告成功但权限没有恢复 | Song Haoran | [D-20261129-1937-tool-undo](../designs/active/D-20261129-1937-tool-undo/design.md) |
| [B_20261208_1017_cron-delete-unconfirmed-reported-done](harness/B_20261208_1017_cron-delete-unconfirmed-reported-done.md) | B | 定时任务删除未成功或未确认，撤销仍报告全部完成 | Song Haoran | [D-20261129-1937-tool-undo](../designs/active/D-20261129-1937-tool-undo/design.md) |
| [B_20261208_1018_unified-cron-add-not-revertible](harness/B_20261208_1018_unified-cron-add-not-revertible.md) | B | 相同的定时任务，可否撤销取决于模型用了哪个工具入口 | Song Haoran | [D-20261129-1937-tool-undo](../designs/active/D-20261129-1937-tool-undo/design.md) |
| [B_20261208_1019_reverse-command-loses-directory](harness/B_20261208_1019_reverse-command-loses-directory.md) | B | 模型给的反向命令丢失原工作目录，可能清错项目 | Song Haoran | [D-20261129-1937-tool-undo](../designs/active/D-20261129-1937-tool-undo/design.md) |
| [B_20261208_1020_global-list-failure-and-second-manager](harness/B_20261208_1020_global-list-failure-and-second-manager.md) | B | 全局包清单读取失败时安装记录消失；一条命令用两个包管理器时只覆盖第一个 | Song Haoran | [D-20261129-1937-tool-undo](../designs/active/D-20261129-1937-tool-undo/design.md) |
| [B_20261208_1611_reverse-command-skips-wrapped-permission-rules](harness/B_20261208_1611_reverse-command-skips-wrapped-permission-rules.md) | B | 权限 rail 被宿主包装时，撤销命令不经 deny 规则复查 | Song Haoran | [D-20261129-1937-tool-undo](../designs/active/D-20261129-1937-tool-undo/design.md) |
| [B_20261208_1745_confirmed-revert-execution](harness/B_20261208_1745_confirmed-revert-execution.md) | B | 修复撤销执行的路径边界、并发和动作回执 | Song Haoran | [D-20261129-1937-tool-undo](../designs/active/D-20261129-1937-tool-undo/design.md) |
| [B_20261209_0208_call-declarations-and-reverse-commands](harness/B_20261209_0208_call-declarations-and-reverse-commands.md) | B | 调用声明与反向命令：失败调用的反向命令、漏判对外命令、未声明的调用整条不可撤 | Song Haoran | [D-20261129-1937-tool-undo](../designs/active/D-20261129-1937-tool-undo/design.md) |
| [B_20261209_0222_revert-storage-and-unreadable-scans](harness/B_20261209_0222_revert-storage-and-unreadable-scans.md) | B | 撤销存储与扫描：备份副本他人可读、一个不可进入的目录让之后所有调用被跳过 | Song Haoran | [D-20261129-1937-tool-undo](../designs/active/D-20261129-1937-tool-undo/design.md) |
| [B_20261209_0241_revert-plan-execution-and-rounds](harness/B_20261209_0241_revert-plan-execution-and-rounds.md) | B | 撤销的规划、执行与轮次：重试标错人为改动、失败挡住无关操作、取消后撤销单卡住、模型确认丢失 | Song Haoran | [D-20261129-1937-tool-undo](../designs/active/D-20261129-1937-tool-undo/design.md) |
| [B_20261209_0251_revert-cleanup-and-serial-tool](harness/B_20261209_0251_revert-cleanup-and-serial-tool.md) | B | 撤销工具可与同一步其他调用并行；撤销模块的死代码与文档遗漏 | Song Haoran | [D-20261129-1937-tool-undo](../designs/active/D-20261129-1937-tool-undo/design.md) |
| [B_20261209_0940_revert-install-sources](harness/B_20261209_0940_revert-install-sources.md) | B | 撤销重装旧版本时没有沿用原调用的包源 | Song Haoran | [D-20261129-1937-tool-undo](../designs/active/D-20261129-1937-tool-undo/design.md) |
| [B_20261209_0946_revert-action-text-in-chinese](harness/B_20261209_0946_revert-action-text-in-chinese.md) | B | 中文撤销结果里动作说明和结果消息仍是英文 | Song Haoran | [D-20261129-1937-tool-undo](../designs/active/D-20261129-1937-tool-undo/design.md) |
| [B_20261209_0954_revert-other-session-calls](harness/B_20261209_0954_revert-other-session-calls.md) | B | 共用工作区时另一个会话的文件被算进本次调用并被撤销删除 | Song Haoran | [D-20261129-1937-tool-undo](../designs/active/D-20261129-1937-tool-undo/design.md) |
| [B_20261209_1025_revert-release-during-round](harness/B_20261209_1025_revert-release-during-round.md) | B | 轮还在运行时拒绝旧确认单会让出工作区锁 | Song Haoran | [D-20261129-1937-tool-undo](../designs/active/D-20261129-1937-tool-undo/design.md) |
| [B_20261209_1029_revert-reason-list](harness/B_20261209_1029_revert-reason-list.md) | B | 中文界面里含分号的原因没有翻译，程序输出被误译 | Song Haoran | [D-20261129-1937-tool-undo](../designs/active/D-20261129-1937-tool-undo/design.md) |
| [B_20261209_1037_revert-pip-sources-by-target](harness/B_20261209_1037_revert-pip-sources-by-target.md) | B | pip 自身选项写在 install 前时包源丢失，一条命令装两个环境时包源混用 | Song Haoran | [D-20261129-1937-tool-undo](../designs/active/D-20261129-1937-tool-undo/design.md) |
| [B_20261209_1044_revert-keep-other-session-files](harness/B_20261209_1044_revert-keep-other-session-files.md) | B | 撤销父目录时仍会删掉另一个会话同时写入的文件 | Song Haoran | [D-20261129-1937-tool-undo](../designs/active/D-20261129-1937-tool-undo/design.md) |
| [B_20261210_0038_agent-stream-mode-selection](harness/B_20261210_0038_agent-stream-mode-selection.md) | B | Agent stream subscriptions returned unselected writer channels | wangjianyu | 无独立 D：Restores the existing native stream subscription contract. |
| [B_20261211_1126_extension-hot-load-cancel-rollback](harness/B_20261211_1126_extension-hot-load-cancel-rollback.md) | B | 插件热加载取消后回滚已绑定资源 | liangfuqi | 无独立 D：对现有 S_13 绑定/撤销契约内失败语义的小范围修复，未建立独立 D 文档。 |
| [B_20261214_1715_turn-start-tool-context](harness/B_20261214_1715_turn-start-tool-context.md) | B | turn.start 中的工具直调遗漏本轮 RunContext | zhangyaomaggie | 无独立 D：修复已有 Ops 执行入口的上下文传递，沿用 Events S_01 第 8 节的权限检查契约。 |
| [B_20261214_1722_subagent-hot-reload](harness/B_20261214_1722_subagent-hot-reload.md) | B | 子智能体热重载残留旧配置、能力绑定和待登记项 | 聪 | [D-20261204-1106-subagent-catalog-extension](../designs/active/D-20261204-1106-subagent-catalog-extension/design.md) |
| [B_20261214_2030_trajectory_window_reclamation](openjiuwen/observability/B_20261214_2030_trajectory_window_reclamation.md) | B | #2691 轨迹窗口驻留与续聊恢复 | zhanglongmin | 无独立 D：本文记录 Core 轨迹窗口回收、续聊协议、OTel 导出过滤和待验证项。 |
| [B_20261215_0954_powershell-grep-rg](harness/B_20261215_0954_powershell-grep-rg.md) | B | Windows PowerShell 下 GrepTool 调用 ripgrep 失败 | yangzequ | 无独立 D：明确的 Windows PowerShell 兼容性修复，属于现有 GrepTool 工具契约内的失败语义修正，未建立独立 D 文档。 |
| [B_20261216_1145_skill-retrieval-loop](agent_teams/B_20261216_1145_skill-retrieval-loop.md) | B | 成员装配前异步准备检索目录 | lin-xiaoyu | 无独立 D：基于 JiuwenSwarm 反馈定位的跨仓缺陷，沿用现有装配接口与检索契约。 |
| [B_20261220_1349_skill-frontmatter-fences](harness/B_20261220_1349_skill-frontmatter-fences.md) | B | 已安装的Skill在Harness校验或目录展示中丢失元数据 | yangchunwanwusheng | 无独立 D：修正Harness读取现有SKILL.md格式时的边界判断，沿用安装、校验和目录读取契约。 |
| [B_20261222_2213_fetch-provider-config-rebuild](harness/personal_context/B_20261222_2213_fetch-provider-config-rebuild.md) | B | Fetch 服务 time_range 热更新不生效 | g_mi | 无独立 D：无独立 D：修复 provider 配置快照不随 time_range 与 max_items_per_run 变化重建的问题，沿用既有 _create_fetch_provider 重建机制，不改 provider 接口契约。 |
| [B_20261230_1940_native-v2-pause-model-items](agent_teams/B_20261230_1940_native-v2-pause-model-items.md) | B | native_v2 暂停时关闭模型流 item 并保留已用 ID | AlbertYulius | [D-20261127-1102-responses-native-support](../designs/active/D_20261127_1102_responses-native-support/design.md) |
| [B_20261229_2127_deep-agent-overlap](harness/B_20261229_2127_deep-agent-overlap.md) | B | DeepAgent 任务循环拒绝重叠调用 | xry | 无独立 D：局部缺陷修复，沿用已有任务循环和运行时错误码，无独立设计。 |

<a id="module-harness-moa"></a>

## harness/moa

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261117_1727_anthropic-output-limit-errors](openjiuwen/core/B_20261117_1727_anthropic-output-limit-errors.md) | B | 模型输出上限截断可见错误修复 | lizhiyuan | 无独立 D：用户在本轮会话确认的 Anthropic 输出上限错误处理范围，未形成独立设计文档。 |

<a id="module-harness-observability"></a>

## harness/observability

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261225_1355_team-turn-root-request-id-adx-identity](agent_teams/B_20261225_1355_team-turn-root-request-id-adx-identity.md) | B | Team 周期 root 复用、请求身份缺失与 ADX 客户端身份传播修复 | yanzidi | 无独立 D：普通缺陷修复；沿用 S_14 与 AC-2/AC-3/AC-4 契约，无独立设计 |

<a id="module-harness-personal_context"></a>

## harness/personal_context

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261210_1429_capacity-worker-cancellation](harness/B_20261210_1429_capacity-worker-cancellation.md) | B | PersonalContext 容量维护须向调用方传播取消 | ShowHsiang | 无独立 D：恢复现有取消与子进程回收契约，不改变维护策略或浏览器任务时限。 |
| [B_20261223_0101_personal-context-fetch-limit](harness/B_20261223_0101_personal-context-fetch-limit.md) | B | PersonalContext 无法区分服务数超限和其他配置错误 | Rio Yu | 无独立 D：沿用现有服务数上限与配置错误类型，修复诊断信息丢失。 |

<a id="module-harness-prompts-tools"></a>

## harness/prompts/tools

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261218_1144_windows-uac-result](harness/B_20261218_1144_windows-uac-result.md) | B | Windows 授权启动与子进程结果混淆 | ShowHsiang | 无独立 D：用户确认按现有工具和权限契约修复，无独立设计。 |

<a id="module-harness-rails"></a>

## harness/rails

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261127_1146_browser-screenshots-reach-model](harness/B_20261127_1146_browser-screenshots-reach-model.md) | B | Browser screenshots never reached vision models | AlbertYulius | 无独立 D：No design covers this fix. The bug was found while planning the Responses API work (issue |
| [B_20261201_1604_progressive-tool-rejection-state](openjiuwen/harness/rails/B_20261201_1604_progressive-tool-rejection-state.md) | B | 渐进式工具拒绝结果显式报告失败 | ToNy_St4rk | 无独立 D：依据 jiuwenswarm Issue 7320 修复既有拒绝结果契约，无独立设计。 |

<a id="module-harness-rails-memory"></a>

## harness/rails/memory

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261127_1458_jiuwen-memory-uninit-event-loop](harness/B_20261127_1458_jiuwen-memory-uninit-event-loop.md) | B | JiuwenMemoryRail 卸载阻塞事件循环修复 | Wang Tao | 无独立 D：按已确认的最小方案修复卸载实现，补充 Work Rail 的等待收尾入口，不改变通用生命周期机制。 |

<a id="module-harness-rails-skills"></a>

## harness/rails/skills

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261221_1642_skill-refresh-shared-subagent-rail](harness/B_20261221_1642_skill-refresh-shared-subagent-rail.md) | B | 子代理共享 SkillUseRail 导致 Skill 刷新失败 | william9200000 | 无独立 D：用户确认跳过独立设计，按现有 create_subagent 的 fork_for_agent 分发做最小修复。 |

<a id="module-harness-security"></a>

## harness/security

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261203_0012_windows-test-env-platform-gating](core_runtime/B_20261203_0012_windows-test-env-platform-gating.md) | B | Windows 上四组单测误报：环境变量槽位、子进程探针环境、POSIX-only 特性缺 gating、git 路径分隔符 | linghb | 无独立 D：平台特定测试修复与一处返回值归一，不改变公开契约，无需独立设计。 |
| [B_20261216_1426_shell-registry-regex-backtracking](harness/B_20261216_1426_shell-registry-regex-backtracking.md) | B | shell_registry_delete 正则嵌套量词导致指数回溯，阻塞权限判定 | liangfuqi | 无独立 D：只修正内置命令行规则的写法，不改权限三态、规则集合、严重度或判定优先级，无独立设计。 |
| [B_20261216_1530_registry-regex-backtracking](harness/B_20261216_1530_registry-regex-backtracking.md) | B | shell_registry_delete 正则嵌套量词导致指数回溯，阻塞权限判定 | liangfuqi | 无独立 D：只修正内置命令行规则的写法，不改权限三态、规则集合、严重度或判定优先级，无独立设计。 |

<a id="module-harness-subagents"></a>

## harness/subagents

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261102_1733_browser-pr-contract-review](harness/B_20261102_1733_browser-pr-contract-review.md) | B | Browser PR budget and exception contract corrections | ShowHsiang | 无独立 D：Local corrections to the existing explicit-budget and fact-retention contracts; no new architecture or feature. |
| [B_20261127_1146_browser-screenshots-reach-model](harness/B_20261127_1146_browser-screenshots-reach-model.md) | B | Browser screenshots never reached vision models | AlbertYulius | 无独立 D：No design covers this fix. The bug was found while planning the Responses API work (issue |

<a id="module-harness-task_loop"></a>

## harness/task_loop

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261201_1222_steer-settle-race](agent_teams/B_20261201_1222_steer-settle-race.md) | B | steer 晚到撞上回合收尾被滞留共享队列，报数团队永久静止（#7296） | zhanglongmin | 无独立 D：方案在缺陷分析对话中与用户逐点确认（交接复用 follow-up 准入、pause 不动、PAUSING 一律排队、abort 对称丢弃），无独立 D。队列语义依据见 openjiuwen/agent_teams/harness/AGENTS.md「输入队列」段与 S_18。关联 issue：jiuwenswarm#7296（<https://gitcode.com/openJiuwen/jiuwenswarm/issues/7296>），分析归档于 D:\issues\jiiuwenswarm\7296\analysis.md。 |

<a id="module-harness-tools"></a>

## harness/tools

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261207_1419_windows-rg-invocation](harness/B_20261207_1419_windows-rg-invocation.md) | B | Windows 本地 grep 的 PowerShell 调用和错误识别 | NickFuryXXX | 无独立 D：修复现有 GrepTool 本地 Windows 路径和错误呈现。 |

<a id="module-harness-tools-browser_move"></a>

## harness/tools/browser_move

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261127_1146_browser-screenshots-reach-model](harness/B_20261127_1146_browser-screenshots-reach-model.md) | B | Browser screenshots never reached vision models | AlbertYulius | 无独立 D：No design covers this fix. The bug was found while planning the Responses API work (issue |

<a id="module-harness-tools-browser_move-decision"></a>

## harness/tools/browser_move/decision

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261102_1733_browser-pr-contract-review](harness/B_20261102_1733_browser-pr-contract-review.md) | B | Browser PR budget and exception contract corrections | ShowHsiang | 无独立 D：Local corrections to the existing explicit-budget and fact-retention contracts; no new architecture or feature. |

<a id="module-harness-tools-browser_move-playwright_runtime"></a>

## harness/tools/browser_move/playwright_runtime

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261130_2336_probe-cards-outside-viewport](harness/B_20261130_2336_probe-cards-outside-viewport.md) | B | browser_probe_cards hides result cards outside the viewport | Kanwal Mehreen | 无独立 D：Local correction to the coverage fields of an existing tool reply; one additive field, no new architecture. |
| [B_20261228_1020_browser-independent-queries](harness/B_20261228_1020_browser-independent-queries.md) | B | 同一轮内第二个独立浏览器查询被首个已完成任务阻断 | xhyyxl | 无独立 D：按现有工具说明和 S_05 的重复调用、定向纠正规则修复任务查找，保留原输入和返回格式。 |

<a id="module-harness-tools-shell"></a>

## harness/tools/shell

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261218_1144_windows-uac-result](harness/B_20261218_1144_windows-uac-result.md) | B | Windows 授权启动与子进程结果混淆 | ShowHsiang | 无独立 D：用户确认按现有工具和权限契约修复，无独立设计。 |

<a id="module-harness-tools-subagent"></a>

## harness/tools/subagent

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261102_1733_browser-pr-contract-review](harness/B_20261102_1733_browser-pr-contract-review.md) | B | Browser PR budget and exception contract corrections | ShowHsiang | 无独立 D：Local corrections to the existing explicit-budget and fact-retention contracts; no new architecture or feature. |
| [B_20261228_1020_browser-independent-queries](harness/B_20261228_1020_browser-independent-queries.md) | B | 同一轮内第二个独立浏览器查询被首个已完成任务阻断 | xhyyxl | 无独立 D：按现有工具说明和 S_05 的重复调用、定向纠正规则修复任务查找，保留原输入和返回格式。 |

<a id="module-harness-tools-worktree"></a>

## harness/tools/worktree

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261203_0012_windows-test-env-platform-gating](core_runtime/B_20261203_0012_windows-test-env-platform-gating.md) | B | Windows 上四组单测误报：环境变量槽位、子进程探针环境、POSIX-only 特性缺 gating、git 路径分隔符 | linghb | 无独立 D：平台特定测试修复与一处返回值归一，不改变公开契约，无需独立设计。 |

<a id="module-harness_providers"></a>

## harness_providers

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261203_2052_claude-split-assistant-duplicate-output](harness/B_20261203_2052_claude-split-assistant-duplicate-output.md) | B | Claude Code 把一条消息拆成多条 AssistantMessage 时整段文本重复输出 | alan_cheng | 无独立 D：映射层的标识修正，协议与 IO adapter 契约不变，无需独立设计。 |
| [B_20261203_2125_external-leader-reply-never-committed](agent_teams/B_20261203_2125_external-leader-reply-never-committed.md) | B | 外部 Leader 的回复没有收尾 answer，宿主不提交最后一段回复 | alan_cheng | 无独立 D：补齐外部 Leader 与原生 Leader 相同的回合收尾输出，协议不变，无需独立设计。 |

<a id="module-observability"></a>

## observability

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261212_1248_optional-otlp-exporter](observability/B_20261212_1248_optional-otlp-exporter.md) | B | 基础安装释放工作流会话时导入可选OTLP导出器 | yangchunwanwusheng | 无独立 D：修复可选依赖的加载时机，沿用现有编码格式和接口。 |

<a id="module-runner"></a>

## runner

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261229_2126_mcp-server-remove-readd](core_runtime/B_20261229_2126_mcp-server-remove-readd.md) | B | MCP 服务注销期间重新注册导致新工具丢失 | xry | 无独立 D：修复 ToolMgr 同一服务的注册与注销竞态，沿用既有接口和按服务 ID 加锁的方式。 |

<a id="module-sandbox"></a>

## sandbox

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261228_1730_jiuwenbox-gateway-idle-evict](sandbox/B_20261228_1730_jiuwenbox-gateway-idle-evict.md) | B | 网关 idle 驱逐误删仍在使用的 jiuwenbox 共享沙箱 | hanjiahui | 无独立 D：无独立设计文档。修复方案已在 issue |

<a id="module-session"></a>

## session

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261215_2040_active-step-state-commit](session/B_20261215_2040_active-step-state-commit.md) | B | 活跃步骤期间目标用量的持久化 | alan_cheng | 无独立 D：恢复 Session.commit 的既有状态持久化承诺，复用现有 step 格式，无新增公开 API。 |

<a id="module-symphony"></a>

## symphony

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261202_1123_symphony-first-graph-binding](openjiuwen/symphony/B_20261202_1123_symphony-first-graph-binding.md) | B | 首次技能图谱构建前的目录绑定 | lin-xiaoyu | 无独立 D：修复首次绑定前读取图谱快照的文件副作用，并兼容旧版本留下的目录。 |
| [B_20261214_1059_homonymous-capability-index](openjiuwen/symphony/B_20261214_1059_homonymous-capability-index.md) | B | 同名专家和技能的分类树索引构建 | lin-xiaoyu | 无独立 D：按工单确认的方案恢复既有混合分类树契约。 |
| [B_20261216_1145_skill-retrieval-loop](agent_teams/B_20261216_1145_skill-retrieval-loop.md) | B | 成员装配前异步准备检索目录 | lin-xiaoyu | 无独立 D：基于 JiuwenSwarm 反馈定位的跨仓缺陷，沿用现有装配接口与检索契约。 |

<a id="module-symphony-shared-fingerprint"></a>

## symphony/shared/fingerprint

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261109_1721_symphony-hidden-skill-scan](openjiuwen/symphony/B_20261109_1721_symphony-hidden-skill-scan.md) | B | Symphony 忽略技能归档和隐藏资产 | lin-xiaoyu | 无独立 D：技能文件夹扫描的局部修复。 |

<a id="module-system-operations"></a>

## system-operations

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261221_1957_windows-managed-shell-launcher](core_runtime/B_20261221_1957_windows-managed-shell-launcher.md) | B | Windows 宿主启动器下受管 Shell 无法启动 | Asker9527 | 无独立 D：恢复现有受管 Shell 的进程树回收契约，无独立设计。 |
| [B_20261229_1050_shell-tree-memory-limit](core_runtime/B_20261229_1050_shell-tree-memory-limit.md) | B | 本地 Shell 命令耗尽宿主机内存并连带终止共享 Worker | chenran0522 | 无独立 D：依据长稳问题分析中给出的修复方案实施，无独立设计文档。 |
| [B_20261229_1135_windows-bash-utf8-encoding](core_runtime/B_20261229_1135_windows-bash-utf8-encoding.md) | B | 中文 Windows 下 Bash 文件写成 GBK 且 UTF-8 输出乱码 | chenran0522 | 无独立 D：恢复本地 Shell 的 UTF-8 文件与输出行为，不改变公开接口，无独立设计。 |

<a id="module-tests-unit_tests-agent-react_agent"></a>

## tests/unit_tests/agent/react_agent

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261118_1219_turn-step-runtime-cleanup](core_runtime/B_20261118_1219_turn-step-runtime-cleanup.md) | B | turn.step 测试会话绑定泄漏导致 PR 门禁偶发失败 | liaojunzhuo-sefonsoft | 无独立 D：修复既有测试的资源清理与隔离，不改变生产代码或公开契约，无需独立设计。 |

<a id="module-tooling"></a>

## tooling

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261212_1414_preserve-empty-tool-inputs](tooling/B_20261212_1414_preserve-empty-tool-inputs.md) | B | 工具参数过滤None时丢失显式空容器 | yangchunwanwusheng | 无独立 D：依照现有参数校验契约修复显式空容器丢失，保留过滤None后的折叠语义。 |
| [B_20261216_1914_rest-pydantic-parameters](tooling/B_20261216_1914_rest-pydantic-parameters.md) | B | RestfulApiCard忽略Pydantic模型中的参数位置 | yangchunwanwusheng | 无独立 D：恢复RestfulApiCard已有的模型类输入支持，保留原有路径校验和请求参数校验。 |
| [B_20261218_1048_rest-parameter-aliases](tooling/B_20261218_1048_rest-parameter-aliases.md) | B | RestfulApi按输入参数名查找序列化结果时丢失或交换字段值 | yangchunwanwusheng | 无独立 D：保持现有REST输入参数约定和模型校验，按输入Schema中的字段名分派已序列化的值。 |

<a id="module-workflow"></a>

## workflow

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261218_1133_pregel-node-cancellation](workflow/B_20261218_1133_pregel-node-cancellation.md) | B | Pregel节点取消后并行任务继续运行且无法恢复 | yangchunwanwusheng | 无独立 D：沿用图执行器的失败收尾与检查点恢复机制，区分节点取消和调用方取消整张图。 |
