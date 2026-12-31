---
title: 文档总索引
author: sync_documents.py
generated: true
legacy_module_anchors:
- module-harness-rails-security
- module-harness-rails-skills
- module-harness-tools
---

# 文档总索引

由 sync_documents.py 从源文档元数据自动生成；请修改源文档后重新生成，不手工维护。

逻辑模块来自 modules，代码范围来自 files。历史模块声明保留旧名称或路径，不代表已核实的当前代码范围；待映射不按目录推断归属。

每篇文档仅列一次，多模块与多路径表示该文档的关联范围，不推导路径的唯一所属模块。

## 文档映射

旧声明的明确关系复用[历史登记映射](architecture/DOCUMENT_MODULE_MAP.yaml)，保留固定 Git 来源、原登记依据与歧义候选；不代表当前代码归属。 文档级关联、补充关联、不适用与外仓引用按具体文档记录，保留原文、代码路径及历史声明；源文档变化后需重新核对，不推广为目录全局别名。外仓未提供模块登记时只注明来源范围；跨仓新模块仅兼容已核实的旧登记版本。

| 逻辑模块 | 代码路径及来源 | ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|---|---|
| <a id="module-agent-teams"></a><a id="module-agent_teams"></a>`agent-teams` | `openjiuwen/agent_teams`（历史模块声明） | [architecture_cn](architecture/agent-teams/architecture.md) | architecture | AgentTeam 架构文档 | alan_cheng | — |
| `agent-teams` | `openjiuwen/agent_teams`（历史模块声明） | [agent_swarm_overview](architecture/agent-teams/overview.md) | overview | Agent Swarm（Agent Team）特性文档 | alan_cheng | — |
| <a id="module-persistent-agent"></a><a id="module-harness-persistent_agent"></a>`harness/persistent-agent` | `openjiuwen/harness/persistent_agent`（历史模块声明） | [persistent-agent-architecture](architecture/harness/persistent-agent/architecture.md) | architecture | Persistent Agent 详细架构设计 | henry hu | — |
| `harness/persistent-agent` | `openjiuwen/harness/persistent_agent`（历史模块声明） | [persistent-agent-overview](architecture/harness/persistent-agent/overview.md) | overview | Persistent Agent 设计概览 | henry hu | — |
| <a id="module-agent-evolving"></a>`agent-evolving` | `openjiuwen/agent_evolving/agent_rl/online/backends/rl/ppo_engine.py`（files）<br>`openjiuwen/agent_evolving/agent_rl/online/backends/rl/trainer.py`（files）<br>`openjiuwen/agent_evolving/agent_rl/online/training_runner.py`（files）<br>`tests/unit_tests/agent_evolving/agent_rl/online/test_ppo_cancellation_lifecycle.py`（files） | [B_20261215_2050_ppo-cancellation-ownership](bugfix/agent-evolving/B_20261215_2050_ppo-cancellation-ownership.md) | B | PPO 取消与产物及样本归属一致性 | alan_cheng | 无独立 D：修正既有取消和固定样本批次的实现，保留 Run 枚举与序列化格式。 |
| <a id="module-core-runner-callback"></a>`agent-foundation/runner-callback`（文档级关联） | `openjiuwen/core/runner/callback/framework.py`（files）<br>`openjiuwen/core/runner/callback/decorator.py`（files）<br>`tests/unit_tests/core/runner/callback/test_signature_cache_no_retention.py`（files）<br>`openjiuwen/core/runner/callback`（历史模块声明） | [B_20261203_0832_signature-cache-pins-rails](bugfix/agent_rl/B_20261203_0832_signature-cache-pins-rails.md) | B | 回调签名缓存以 bound method 为 key，钉住 rail 导致长跑 OOM | TronZhang | 无独立 D：迁移期定位到的宿主内存泄漏，与 verl 版本无关，随离线 RL 迁移一并修复。 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [B_01_team-root-adopts-foreign-session-root](bugfix/agent_teams/B_01_team-root-adopts-foreign-session-root.md) | B | Team 根 span 误认并发会话的 root，导致整条团队轨迹丢失 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [B_02_native-harness-interrupt-checkpoint-before-output](bugfix/agent_teams/B_02_native-harness-interrupt-checkpoint-before-output.md) | B | NativeHarness 中断结果输出前未持久化恢复状态 | wangcan103 | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [B_03_task-updated-event-stale-payload](bugfix/agent_teams/B_03_task-updated-event-stale-payload.md) | B | TASK_UPDATED 事件载荷取自写前快照且不携带任务状态 | wangcan103 | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [B_04_autonomous-create-task-inline-member-leak](bugfix/agent_teams/B_04_autonomous-create-task-inline-member-leak.md) | B | autonomous 团队的 leader 照着共享文案向 create_task 传 `member`，字段被静默丢弃、任务无主落板 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [B_04_inbound-relative-time-and-mailbox-order](bugfix/agent_teams/B_04_inbound-relative-time-and-mailbox-order.md) | B | 被唤醒成员倒序读邮箱，入站消息的相对时间写死在历史里 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [B_05_paused-team-rebuilt-on-every-request](bugfix/agent_teams/B_05_paused-team-rebuilt-on-every-request.md) | B | 同一模型选择被判成"换模型"，paused 团队每次追问都被拆掉重建 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [B_06_scheduled-reassign-active-task-handoff-gap](bugfix/agent_teams/B_06_scheduled-reassign-active-task-handoff-gap.md) | B | 调度模式：改派一个已开工的任务给尚未启动的成员后，新 owner 永远收不到交接 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [B_07_team-interrupt-resume-entry-and-leader-ready](bugfix/agent_teams/B_07_team-interrupt-resume-entry-and-leader-ready.md) | B | 团队中断关闭流后无恢复入口：裸文本恢复静默失效，recovery 流伪造 "None" 轮次 | wangcan103 | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [B_08_single-branch-worktree-startup-failure](bugfix/agent_teams/B_08_single-branch-worktree-startup-failure.md) | B | 单分支仓库的 worktree 基线失效导致调查成员未启动 | MengHan18 | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [B_09_all-done-prompt-stalls-remaining-work](bugfix/agent_teams/B_09_all-done-prompt-stalls-remaining-work.md) | B | 看板清空的收尾提示让 leader 停止建任务，且之后再清空不再提示 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [B_09_session-db-bind-delete-race](bugfix/agent_teams/B_09_session-db-bind-delete-race.md) | B | Concurrent session cleanup can break another session's bind | 待确认 | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [B_09_summary-source-waiting-feedback](bugfix/agent_teams/B_09_summary-source-waiting-feedback.md) | B | Summary 来源待验收时误提示 Owner 结束回合等待 | 待确认 | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [B_10_task-assigned-to-retired-member-stalls](bugfix/agent_teams/B_10_task-assigned-to-retired-member-stalls.md) | B | 任务派给已退役的任务级成员后整夜无人执行 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams/organization/db.py`（files）<br>`openjiuwen/agent_teams/tools/database/__init__.py`（files）<br>`openjiuwen/agent_teams/tools/database/engine.py`（files）<br>`openjiuwen/agent_teams/spawn/shared_resources.py`（files）<br>`tests/unit_tests/agent_teams/organization/test_org_db.py`（files）<br>`tests/unit_tests/agent_teams/test_database_concurrency.py`（files）<br>`tests/unit_tests/agent_teams/test_shared_resources.py`（files）<br>`openjiuwen/agent_teams`（历史模块声明） | [B_20261031_1134_org-ddl-bypasses-write-lock](bugfix/agent_teams/B_20261031_1134_org-ddl-bypasses-write-lock.md) | B | 组织表 DDL 绕过写锁导致团队激活写池耗尽 | alan_cheng | 无独立 D：普通缺陷修复，沿用 F_83（DDL 走写锁）与 tools/AGENTS.md「数据库并发」的既有契约，无独立设计 |
| <a id="module-agent_teams-workflow"></a><a id="module-extensions-observability"></a>`agent-teams/swarmflow`（历史登记映射）<br>`observability`（历史登记映射） | `openjiuwen/agent_teams/workflow/backends/avatar_session_backend.py`（files）<br>`openjiuwen/extensions/observability/span_context.py`（files）<br>`tests/unit_tests/agent_teams/workflow/test_avatar_session_backend.py`（files）<br>`tests/unit_tests/extensions/observability/test_span_context.py`（files）<br>`openjiuwen/agent_teams/workflow`（历史模块声明）<br>`openjiuwen/extensions/observability`（历史模块声明） | [B_20261102_1120_avatar-child-session-trace-root](bugfix/agent_teams/B_20261102_1120_avatar-child-session-trace-root.md) | B | Swarmflow avatar child session 找不到 Team 轨迹 root | wangcan103 | 无独立 D：普通缺陷修复；沿用 S_18 的 session 隔离契约，无独立设计 |
| <a id="module-core-sys_operation"></a>`agent-teams`（历史登记映射）<br>`agent-foundation/system-operations`（文档级关联） | `openjiuwen/agent_teams/agent/team_agent.py`（files）<br>`openjiuwen/core/sys_operation/execution_environment.py`（files）<br>`openjiuwen/core/sys_operation/sandbox/providers/base_provider.py`（files）<br>`openjiuwen/core/sys_operation/sandbox/code_operation.py`（files）<br>`openjiuwen/core/sys_operation/local/code_operation.py`（files）<br>`agent_teams`（历史模块声明）<br>`core/sys_operation`（历史模块声明） | [B_20261104_2054_recovered-context-seed-and-execution-environment](bugfix/agent_teams/B_20261104_2054_recovered-context-seed-and-execution-environment.md) | B | 冷恢复后成员策略 seed 与执行环境传递修复 | alan_cheng | 无独立 D：无独立 D；修复 F_20261104_1720_tool-execution-environment / F_20261104_1721_session-execution-settings 在冷恢复与远程调用路径上的遗漏。 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams/external/member_runtime.py`（files）<br>`openjiuwen/agent_teams/spawn/external_cli_spawn.py`（files）<br>`openjiuwen/agent_teams/workflow/backends/team_worker_backend.py`（files）<br>`openjiuwen/agent_teams/workflow/backends/avatar_session_backend.py`（files）<br>`tests/unit_tests/agent_teams/external/test_member_runtime.py`（files）<br>`tests/unit_tests/agent_teams/workflow/test_worker_backend.py`（files）<br>`tests/unit_tests/agent_teams/workflow/test_avatar_session_backend.py`（files）<br>`openjiuwen/agent_teams`（历史模块声明） | [B_20261105_0911_swarmflow-thirdparty-trajectory](bugfix/agent_teams/B_20261105_0911_swarmflow-thirdparty-trajectory.md) | B | Swarmflow 三方 Agent 轨迹未绑定成员身份 | wangcan103 | 无独立 D：小范围补齐既有 HarnessTrajectoryRecorder 的 Swarmflow 接线，不新增协议或公开 API。 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams/tools/task_manager.py`（files）<br>`tests/unit_tests/agent_teams/test_task_manager.py`（files）<br>`openjiuwen/agent_teams`（历史模块声明） | [B_20261109_1731_preassigned-submit-plan-cas](bugfix/agent_teams/B_20261109_1731_preassigned-submit-plan-cas.md) | B | 预派 PENDING 任务提交计划被 claim_task 的 CAS 拒绝，任务永久 pending | mulderlover | 无独立 D：缺陷修复，无独立设计；按现有 plan gate 状态机补齐已分配 PENDING 分支。 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams/workflow/backends/avatar_session_backend.py`（files）<br>`tests/unit_tests/agent_teams/workflow/test_avatar_session_backend.py`（files）<br>`openjiuwen/agent_teams`（历史模块声明） | [B_20261117_1240_swarmflow-fork-round-boundary-attachment](bugfix/agent_teams/B_20261117_1240_swarmflow-fork-round-boundary-attachment.md) | B | Swarmflow fork 轮数边界被运行时附件消息整体前移一轮 | chenchunzhou | [SDD-0014](designs/active/D_20260817_swarmflow-session-fork/design.md) |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams/agent/coordination/handlers/task_board.py`（files）<br>`tests/unit_tests/agent_teams/agent/test_directed_assignment_notice.py`（files）<br>`openjiuwen/agent_teams`（历史模块声明） | [B_20261117_1626_directed-assignment-notice-dropped](bugfix/agent_teams/B_20261117_1626_directed-assignment-notice-dropped.md) | B | 定向指派/改派的通知被接收端 pending 判据丢弃，新 owner 永不唤醒 | xiajing | 无独立 D：缺陷修复只改消费端投递判据，不新增契约与机制；依据见 S_03（TASK_CLAIMED 定向投递）与 jiuwenswarm 问题 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams/prompts/cn/inbound_tags.md`（files）<br>`openjiuwen/agent_teams/prompts/en/inbound_tags.md`（files）<br>`openjiuwen/agent_teams/prompts/cn/hitt_teammate_anonymous.md`（files）<br>`openjiuwen/agent_teams/prompts/en/hitt_teammate_anonymous.md`（files）<br>`openjiuwen/agent_teams/prompts/cn/tool_namespace.md`（files）<br>`openjiuwen/agent_teams/prompts/en/tool_namespace.md`（files）<br>`tests/unit_tests/agent_teams/prompts/test_shared_template_tool_names.py`（files）<br>`openjiuwen/agent_teams`（历史模块声明） | [B_20261118_1142_shared-templates-name-leader-only-tools](bugfix/agent_teams/B_20261118_1142_shared-templates-name-leader-only-tools.md) | B | 全员共享提示词模板点名 leader 专属工具误导 teammate | zhanglongmin | 无独立 D：日常文案修复，无独立设计文档；行为依据 F_76（提示词分层与渐进式披露）、F_122（framework 建队的 <team-policy> 投递）与 prompts/AGENTS.md 编辑规则 2。 |
| <a id="module-core-extension"></a>`agent-teams`（历史登记映射）<br>`agent-foundation/extension-management`（文档级关联） | `openjiuwen/agent_teams/agent/recovery_manager.py`（files）<br>`openjiuwen/agent_teams/agent/spawn_manager.py`（files）<br>`openjiuwen/agent_teams/harness/team_harness.py`（files）<br>`tests/unit_tests/agent_teams/test_stopped_approval_recovery.py`（files）<br>`openjiuwen/agent_teams/group_chat/message_handler.py`（files）<br>`openjiuwen/agent_teams/agent/coordination/kernel.py`（files）<br>`tests/unit_tests/agent_teams/test_group_chat_integration.py`（files）<br>`tests/unit_tests/agent_teams/test_coordination_lifecycle.py`（files）<br>`openjiuwen/agent_teams/tools/database/__init__.py`（files）<br>`openjiuwen/agent_teams/tools/database/member_dao.py`（files）<br>`openjiuwen/agent_teams/tools/database/message_dao.py`（files）<br>`tests/unit_tests/core/extension/test_install_report.py`（files）<br>`tests/unit_tests/agent_teams/test_team_agent_coordination.py`（files）<br>`agent_teams`（历史模块声明）<br>`core.extension`（历史模块声明） | [B_20261125_1733_team_stopped_approval_mail](bugfix/agent_teams/B_20261125_1733_team_stopped_approval_mail.md) | B | 停止成员的审批回执阻塞持久化 Team 完成 | MaxMadMax | [D-20261125-1414-team-stopped-approval-recovery](designs/active/D_20261125_1414_team-stopped-approval-recovery/design.md)<br>[D-20261126-1704-team-lifecycle-boundaries](designs/active/D_20261126_1704_team-lifecycle-boundaries/design.md) |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams/tools/team.py`（files）<br>`openjiuwen/agent_teams/agent/coordination/kernel.py`（files）<br>`tests/unit_tests/agent_teams/test_host_managed.py`（files）<br>`tests/unit_tests/agent_teams/test_coordination_lifecycle.py`（files）<br>`openjiuwen/agent_teams`（历史模块声明） | [B_20261128_1130_framework-team-created-event](bugfix/agent_teams/B_20261128_1130_framework-team-created-event.md) | B | framework 建队事件在订阅前发布被总线丢弃，插件漏收 team_created | zhanglongmin | 无独立 D：方案在缺陷分析对话中与用户逐点确认（三类事件一起补、顺序保持 spawned→created、持留仅由 framework 调用点激活），无独立 D。机制契约依据见 S_05（注册与拉起分离）、tools/AGENTS.md（TeamBackend 事件发布路径）与 extensions/AGENTS.md（监控桥 best-effort、不重放）。关联 issue：#2440。 |
| <a id="module-agent_teams-group_chat"></a><a id="module-agent_teams-tools"></a>`agent-teams`（历史登记映射） | `openjiuwen/agent_teams/group_chat/handler.py`（files）<br>`openjiuwen/agent_teams/tools/team.py`（files）<br>`tests/unit_tests/agent_teams/test_group_conversation.py`（files）<br>`tests/unit_tests/agent_teams/test_group_notification.py`（files）<br>`openjiuwen/agent_teams/group_chat`（历史模块声明）<br>`openjiuwen/agent_teams/tools`（历史模块声明） | [B_20261130_1717_group-mentions-reject-leader](bugfix/agent_teams/B_20261130_1717_group-mentions-reject-leader.md) | B | 群聊 mentions 与 notify_group_member 禁止唤醒内部 team-leader | weichenhao | 无独立 D：无独立 D：日常明确缺陷修复，遵循群聊模式下 team-leader 为内部宿主协调者、不作为可见群成员被公开 @ 或通知唤醒的既有契约。 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams/tools/team.py`（files）<br>`openjiuwen/agent_teams/monitor/models.py`（files）<br>`tests/unit_tests/agent_teams/agent/test_lookup_role_db.py`（files）<br>`openjiuwen/agent_teams`（历史模块声明） | [B_20261130_2058_leader-row-role-teammate](bugfix/agent_teams/B_20261130_2058_leader-row-role-teammate.md) | B | build_team 注册 leader 行漏传 role，落库恒为 teammate，查询链全员误标 | zhanglongmin | 无独立 D：方案经对话逐点确认（定性为漏参 bug 而非设计约定、宿主侧消费面核实后再动手），无独立 D。机制契约依据见 tools/AGENTS.md（build_team 注册语义）、monitor/models.py 的 MemberInfo 契约。宿主侧（jiuwenswarm）已核实无需配套改动。关联 issue：#2459。 |
| <a id="module-agent_teams-harness"></a><a id="module-harness-task_loop"></a>`agent-teams`（历史登记映射）<br>`harness`（历史登记映射） | `openjiuwen/agent_teams/harness/native_harness.py`（files）<br>`openjiuwen/harness/task_loop/task_loop_controller.py`（files）<br>`tests/unit_tests/agent_teams/harness/test_steer_settle_rescue.py`（files）<br>`openjiuwen/agent_teams/harness`（历史模块声明）<br>`openjiuwen/harness/task_loop`（历史模块声明） | [B_20261201_1222_steer-settle-race](bugfix/agent_teams/B_20261201_1222_steer-settle-race.md) | B | steer 晚到撞上回合收尾被滞留共享队列，报数团队永久静止（#7296） | zhanglongmin | 无独立 D：方案在缺陷分析对话中与用户逐点确认（交接复用 follow-up 准入、pause 不动、PAUSING 一律排队、abort 对称丢弃），无独立 D。队列语义依据见 openjiuwen/agent_teams/harness/AGENTS.md「输入队列」段与 S_18。关联 issue：jiuwenswarm#7296（<https://gitcode.com/openJiuwen/jiuwenswarm/issues/7296>），分析归档于 D:\issues\jiiuwenswarm\7296\analysis.md。 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams/agent/coordination/event_bus.py`（files）<br>`tests/unit_tests/agent_teams/test_coordination_loop.py`（files）<br>`openjiuwen/agent_teams`（历史模块声明） | [B_20261203_1644_event-bus-stale-shutdown-sentinel](bugfix/agent_teams/B_20261203_1644_event-bus-stale-shutdown-sentinel.md) | B | EventBus 停启竞态遗留 SHUTDOWN 哨兵，恢复后循环立即退出、集群第二轮对话不消费 | zhanglongmin | 无独立 D：属 S_03_coordination-protocol 不变量 12（SHUTDOWN 哨兵契约）的缺陷修复与语义扩展。上游反馈 jiuwenswarm#7655（WorkSwarm 0.2.10 全量回归用例 0271），agent-core 关联 issue #2500。 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams/message_template.py`（files）<br>`openjiuwen/agent_teams/tools/task_manager.py`（files）<br>`openjiuwen/agent_teams/tools/tool_task.py`（files）<br>`openjiuwen/agent_teams/tools/locales/cn.py`（files）<br>`openjiuwen/agent_teams/tools/locales/en.py`（files）<br>`tests/unit_tests/agent_teams/tools/test_claim_task_completion.py`（files）<br>`openjiuwen/agent_teams`（历史模块声明） | [B_20261203_1742_complete-unblocked-facts](bugfix/agent_teams/B_20261203_1742_complete-unblocked-facts.md) | B | 任务完成提示未携带解锁事实，依赖任务受益人为完成者时无人认领（agent-core#2502 / jiuwenswarm#7657） | zhanglongmin | 无独立 D：方案在缺陷分析对话中与用户确认（完成返回携带解锁事实；不动事件路由与 _filter_self 不变量；不动系统提示词），无独立 D。渲染形态对称复用 F_120 的 upstream 模式。关联 issue：agent-core#2502（https://gitcode.com/openJiuwen/agent-core/issues/2502）、jiuwenswarm#7657（https://gitcode.com/openJiuwen/jiuwenswarm/issues/7657）。 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams/agent/team_agent.py`（files）<br>`tests/unit_tests/agent_teams/external/test_external_leader.py`（files）<br>`openjiuwen/agent_teams`（历史模块声明） | [B_20261203_2101_external-runtime-drops-input-with-run-context](bugfix/agent_teams/B_20261203_2101_external-runtime-drops-input-with-run-context.md) | B | 带 RunContext 的用户输入投给三方 harness 成员时被静默丢弃 | alan_cheng | 无独立 D：调用方按既有 MemberRuntime 协议传参，协议与 TeamHarness 契约不变，无需独立设计。 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams/agent/coordination/handlers/member.py`（files）<br>`tests/unit_tests/agent_teams/test_team_agent_coordination.py`（files）<br>`openjiuwen/agent_teams`（历史模块声明） | [B_20261203_2116_external-leader-start-refresh-splits-turn](bugfix/agent_teams/B_20261203_2116_external-leader-start-refresh-splits-turn.md) | B | 外部 Leader 启动时单独公告团队上下文，把一次请求拆成两轮 | alan_cheng | 无独立 D：收窄既有 REFRESH_TEAM_CONTEXT 公告的适用角色，F_70 的投递契约不变，无需独立设计。 |
| <a id="module-harness_providers"></a>`harness`（文档级关联）<br>`agent-teams`（历史登记映射） | `openjiuwen/harness_providers/io_adapter.py`（files）<br>`openjiuwen/agent_teams/external/member_runtime.py`（files）<br>`tests/unit_tests/agent_teams/external/test_member_runtime.py`（files）<br>`openjiuwen/harness_providers`（历史模块声明）<br>`openjiuwen/agent_teams`（历史模块声明） | [B_20261203_2125_external-leader-reply-never-committed](bugfix/agent_teams/B_20261203_2125_external-leader-reply-never-committed.md) | B | 外部 Leader 的回复没有收尾 answer，宿主不提交最后一段回复 | alan_cheng | 无独立 D：补齐外部 Leader 与原生 Leader 相同的回合收尾输出，协议不变，无需独立设计。 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams/prompts/sections.py`（files）<br>`openjiuwen/agent_teams/prompts/cn/dispatch_scheduled_leader.md`（files）<br>`openjiuwen/agent_teams/prompts/en/dispatch_scheduled_leader.md`（files）<br>`openjiuwen/agent_teams/prompts/cn/task_state_scheduled_unreviewed.md`（files）<br>`openjiuwen/agent_teams/prompts/en/task_state_scheduled_unreviewed.md`（files）<br>`openjiuwen/agent_teams/tools/tool_task.py`（files）<br>`openjiuwen/agent_teams/tools/tool_team.py`（files）<br>`openjiuwen/agent_teams/tools/locales/descs/cn/task/create_task_scheduled.md`（files）<br>`openjiuwen/agent_teams/tools/locales/descs/en/task/create_task_scheduled.md`（files）<br>`openjiuwen/agent_teams/rails/team_policy_rail.py`（files）<br>`openjiuwen/agent_teams/spawn/external_leader.py`（files）<br>`openjiuwen/agent_teams/extensions/policy.py`（files）<br>`openjiuwen/agent_teams/extensions/models.py`（files）<br>`openjiuwen/agent_teams/prompts/cn/teammate_policy.md`（files）<br>`openjiuwen/agent_teams/prompts/cn/teammate_policy_external.md`（files）<br>`openjiuwen/agent_teams/prompts/cn/dispatch_scheduled_teammate.md`（files）<br>`openjiuwen/agent_teams/prompts/cn/human_agent_policy.md`（files）<br>`openjiuwen/agent_teams/tools/tool_factory.py`（files）<br>`openjiuwen/agent_teams/schema/team.py`（files）<br>`openjiuwen/agent_teams/schema/blueprint.py`（files）<br>`openjiuwen/agent_teams/external/descriptor.py`（files）<br>`openjiuwen/agent_teams/external/client.py`（files）<br>`openjiuwen/agent_teams/external/cli_agent/spawn.py`（files）<br>`openjiuwen/agent_teams/spawn/external_cli_spawn.py`（files）<br>`openjiuwen/agent_teams/agent/spawn_manager.py`（files）<br>`openjiuwen/agent_teams/agent/agent_configurator.py`（files）<br>`tests/unit_tests/agent_teams/test_spawn_manager_worktree.py`（files）<br>`openjiuwen/agent_teams/message_template.py`（files）<br>`openjiuwen/agent_teams/prompts/cn/scheduler_task_start.md`（files）<br>`openjiuwen/agent_teams/prompts/cn/scheduler_task_resume.md`（files）<br>`openjiuwen/agent_teams/prompts/cn/passive_task_assigned.md`（files）<br>`tests/unit_tests/agent_teams/test_message_template.py`（files）<br>`tests/unit_tests/agent_teams/test_team_policy_rail.py`（files）<br>`tests/unit_tests/agent_teams/tools/test_tool_variants.py`（files）<br>`openjiuwen/agent_teams`（历史模块声明） | [B_20261204_0954_verification-off-leader-still-told-about-reviewers](bugfix/agent_teams/B_20261204_0954_verification-off-leader-still-told-about-reviewers.md) | B | 任务验证关闭后，Leader 与成员的准则和工具描述仍大段讲验证者 | alan_cheng | 无独立 D：沿用既有 capability 槽门控（编辑规则 2：能力关掉时文案跟着消失、gate 与工具同源），新增一个 gate 信号，无需独立设计。 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams/spawn/external_cli_spawn.py`（files）<br>`tests/unit_tests/agent_teams/external/test_external_cli_model_provider.py`（files）<br>`openjiuwen/agent_teams`（历史模块声明） | [B_20261204_1057_external-leader-runs-incompatible-pool-model](bugfix/agent_teams/B_20261204_1057_external-leader-runs-incompatible-pool-model.md) | B | 三方 harness Leader 拿到协议不兼容的池模型，CLI 报模型不存在 | alan_cheng | 无独立 D：把成员侧既有的 CLI 协议过滤补到 Leader 的模型解析上，模型分配契约不变，无需独立设计。 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams/agent/agent_configurator.py`（files）<br>`openjiuwen/agent_teams/agent/team_agent.py`（files）<br>`openjiuwen/agent_teams/reliability/pending_rail.py`（files）<br>`openjiuwen/agent_teams/extensions/events.py`（files）<br>`openjiuwen/agent_teams/extensions/models.py`（files）<br>`openjiuwen/agent_teams`（历史模块声明） | [B_20261207_1449_reliability-deferred-build-defects](bugfix/agent_teams/B_20261207_1449_reliability-deferred-build-defects.md) | B | 可靠性延迟构建的发布目标 / 绑定时序 / 配置透传 / 输出校验 / 快照隔离 / 失败中止缺陷 | zhanglongmin | [D-20261125-1052-team-reliability-harness-events](designs/archive/D_20261125_1052_team-reliability-harness-events/design.md) |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams/tools/models.py`（files）<br>`tests/unit_tests/agent_teams/test_database.py`（files）<br>`tests/unit_tests/agent_teams/test_meeting_publication_ids.py`（files）<br>`openjiuwen/agent_teams`（历史模块声明） | [B_20261211_1651_meeting-mysql-longtext](bugfix/agent_teams/B_20261211_1651_meeting-mysql-longtext.md) | B | Widen meeting text columns on MySQL and MariaDB | Chu Phan Hien | 无独立 D：Targeted storage fix covered by the existing agent teams schema spec. |
| <a id="module-harness"></a><a id="module-symphony"></a>`agent-teams`<br>`harness`<br>`symphony` | `openjiuwen/agent_teams/_member_io.py`（files）<br>`openjiuwen/agent_teams/agent/agent_configurator.py`（files）<br>`openjiuwen/agent_teams/agent/team_agent.py`（files）<br>`openjiuwen/agent_teams/harness/native_harness.py`（files）<br>`openjiuwen/agent_teams/harness/team_harness.py`（files）<br>`openjiuwen/agent_teams/runtime/manager.py`（files）<br>`openjiuwen/agent_teams/schema/blueprint.py`（files）<br>`openjiuwen/agent_teams/spawn/inprocess_spawn.py`（files）<br>`openjiuwen/agent_teams/tools/team.py`（files）<br>`openjiuwen/harness/rails/skills/skill_use_rail.py`（files）<br>`openjiuwen/harness/schema/deep_agent_spec.py`（files）<br>`openjiuwen/symphony/discovery/directory_toolkit.py`（files）<br>`openjiuwen/symphony/discovery/skillfs.py`（files）<br>`openjiuwen/symphony/inventory.py`（files）<br>`openjiuwen/symphony/tree_engine.py`（files）<br>`tests/unit_tests/agent_teams/extensions/test_inprocess_member_wiring.py`（files）<br>`tests/unit_tests/agent_teams/test_team.py`（files）<br>`tests/unit_tests/harness/test_skill_mount.py`（files）<br>`tests/unit_tests/symphony/test_runtime_config_integration.py`（files） | [B_20261216_1145_skill-retrieval-loop](bugfix/agent_teams/B_20261216_1145_skill-retrieval-loop.md) | B | 成员装配前异步准备检索目录 | lin-xiaoyu | 无独立 D：基于 JiuwenSwarm 反馈定位的跨仓缺陷，沿用现有装配接口与检索契约。 |
| `agent-teams` | `openjiuwen/agent_teams/tools/task_manager.py`（files）<br>`openjiuwen/agent_teams/tools/database/task_dao.py`（files）<br>`openjiuwen/agent_teams/tools/tool_task.py`（files）<br>`tests/unit_tests/agent_teams/agent/test_directed_assignment_notice.py`（files）<br>`tests/unit_tests/agent_teams/agent/test_team_scheduler.py`（files）<br>`tests/unit_tests/agent_teams/test_task_manager.py`（files）<br>`tests/unit_tests/agent_teams/test_hitt.py`（files） | [B_20261220_1542_reassigned-work-claimable](bugfix/agent_teams/B_20261220_1542_reassigned-work-claimable.md) | B | 执行中任务改派后替补未开工 | zhanglongmin | 无独立 D：本次缺陷修复没有独立 D 文档，依据现有 AgentTeams 规约和 Issue 中的修复决策。 |
| [B_20261226_1710_round-crash-failure-to-leader](bugfix/agent_teams/B_20261226_1710_round-crash-failure-to-leader.md) | B | 重名装配失败后团队假死且 leader 无感 | zhanglongmin | [] |
| `agent-teams` | `openjiuwen/agent_teams/agent/coordination/kernel.py`（files）<br>`openjiuwen/agent_teams/agent/coordination/handlers/task_board.py`（files）<br>`openjiuwen/agent_teams/i18n.py`（files）<br>`openjiuwen/agent_teams/tools/task_manager.py`（files）<br>`tests/unit_tests/agent_teams/agent/test_directed_assignment_notice.py`（files） | [B_20261220_1541_resume-owned-team-work](bugfix/agent_teams/B_20261220_1541_resume-owned-team-work.md) | B | 团队暂停恢复后原成员未续跑在手任务 | zhanglongmin | 无独立 D：本次缺陷修复没有独立 D 文档，依据现有 AgentTeams 规约和 Issue 中的修复决策。 |
| `agent-teams` | `openjiuwen/agent_teams/runtime/background_task_controller.py`（files）<br>`openjiuwen/agent_teams/tools/tool_async.py`（files）<br>`openjiuwen/agent_teams/workflow/tool_swarmflow.py`（files）<br>`openjiuwen/agent_teams/workflow/engine/runner.py`（files）<br>`openjiuwen/agent_teams/workflow/engine/runtime.py`（files）<br>`tests/unit_tests/agent_teams/runtime/test_background_task_controller.py`（files）<br>`tests/unit_tests/agent_teams/tools/test_tool_async.py`（files）<br>`tests/unit_tests/agent_teams/workflow/test_swarmflow_abort_branch.py`（files）<br>`tests/unit_tests/agent_teams/workflow/test_pause_resume.py`（files） | [B_20261222_1605_async-task-cancel-swarmflow-idle-deadlock](bugfix/agent_teams/B_20261222_1605_async-task-cancel-swarmflow-idle-deadlock.md) | B | async_task_cancel 绕过 BackgroundTaskController 取消 swarmflow 导致未发 WORKFLOW_STOPPED、会话永久卡在处理中 | weichenhao | 无独立 D：日常明确缺陷修复，未新增工具或改变公开契约，依据现有 S_18 / S_20 与 BackgroundTaskController 三步终止契约直接进入 jw-dev 修复；宿主侧 jiuwenswarm（WorkflowMonitorHandler + TeamHelpers）核实已支持 WORKFLOW_STOPPED 收敛与释放 held_idle，无需配套改动。关联 issue：jiuwenswarm#8742。 |
| <a id="module-context-engine"></a>`agent-foundation/context-engine` | `openjiuwen/core/context_engine/context/context_utils.py`（files）<br>`openjiuwen/core/context_engine/processor/offloader/message_offloader.py`（files）<br>`tests/unit_tests/core/context_engine/test_message_offloader.py`（files） | [B_20261215_2030_interrupted-round-offload](bugfix/context-engine/B_20261215_2030_interrupted-round-offload.md) | B | 中断历史缺少最终回复时的旧轮卸载 | alan_cheng | 无独立 D：修复 keep_last_round 既有约束，无新增公开契约。 |
| <a id="module-core-session"></a><a id="module-core-context_engine"></a><a id="module-core-controller"></a><a id="module-core-runner-drunner-dmessage_queue"></a><a id="module-extensions-a2a"></a>`agent-foundation/session`（历史登记映射）<br>`agent-foundation/context-engine`（历史登记映射）<br>`agent-foundation/controller`（历史登记映射）<br>`agent-foundation/message-queue`（历史登记映射）<br>`a2a`（历史登记映射） | `openjiuwen/core/session/session_controller/scope.py`（files）<br>`openjiuwen/core/session/session_controller/chain_session.py`（files）<br>`openjiuwen/core/session/vcs/models.py`（files）<br>`openjiuwen/core/session/vcs/delta.py`（files）<br>`openjiuwen/core/session/vcs/adapter.py`（files）<br>`openjiuwen/core/context_engine/context_engine.py`（files）<br>`openjiuwen/core/controller/modules/intent_recognizer.py`（files）<br>`openjiuwen/core/runner/drunner/dmessage_queue/message_serializer.py`（files）<br>`openjiuwen/core/runner/runner_config.py`（files）<br>`openjiuwen/core/runner/drunner/dmessage_queue/message_queue_factory.py`（files）<br>`openjiuwen/core/runner/drunner/dmessage_queue/message_queue_fake.py`（files）<br>`openjiuwen/extensions/message_queue/message_queue_pulsar.py`（files）<br>`openjiuwen/extensions/a2a/a2a_agent_executor.py`（files）<br>`openjiuwen/core/session`（历史模块声明）<br>`openjiuwen/core/context_engine`（历史模块声明）<br>`openjiuwen/core/controller`（历史模块声明）<br>`openjiuwen/core/runner/drunner/dmessage_queue`（历史模块声明）<br>`openjiuwen/extensions/a2a`（历史模块声明） | [B_20261103_1050_grandocean-review-feedback](bugfix/core_runtime/B_20261103_1050_grandocean-review-feedback.md) | B | grandocean 七项检视意见的兼容性修复 | alan_cheng | 无独立 D：用户明确要求按已有七条检视意见直接开发并补测试，无独立设计文档。 |
| `agent-foundation/context-engine`（历史登记映射）<br>`harness`（历史登记映射）<br>`agent-teams`（历史登记映射） | `openjiuwen/core/context_engine/context/cancellation.py`（files）<br>`openjiuwen/core/context_engine/context/context.py`（files）<br>`openjiuwen/core/context_engine/context/processor_state_recorder.py`（files）<br>`openjiuwen/core/context_engine/context/context_state.py`（files）<br>`openjiuwen/core/context_engine/context_engine/__init__.py`（files）<br>`openjiuwen/harness/deep_agent.py`（files）<br>`openjiuwen/agent_teams/harness/native_harness.py`（files）<br>`openjiuwen/agent_teams/runtime/manager.py`（files）<br>`openjiuwen/extensions/observability/runtime.py`（files）<br>`tests/unit_tests/core/context_engine/test_cancellation_cause.py`（files）<br>`tests/unit_tests/core/context_engine/test_context_compression_state_stream.py`（files）<br>`tests/unit_tests/harness/test_deep_agent_abort_cancellation_cause.py`（files）<br>`tests/unit_tests/agent_teams/runtime/test_manager.py`（files）<br>`tests/unit_tests/agent_teams/harness/test_abort.py`（files）<br>`openjiuwen/core/context_engine`（历史模块声明）<br>`openjiuwen/harness`（历史模块声明）<br>`openjiuwen/agent_teams`（历史模块声明） | [B_20261104_2030_cancellation-cause-lifecycle](bugfix/core_runtime/B_20261104_2030_cancellation-cause-lifecycle.md) | B | 压缩取消一律误报 failed 及标记生命周期残留窗口缺陷 | CharlesWang2030 | 无独立 D：c4e52b7c 引入 cancellation cause 注册表属于常规缺陷修复，未归档独立设计；本次为对该提交检视发现的标记生命周期缺陷的后续修复，沿用注册表现有契约（TTL、非消费式 resolve、前缀继承）。 |
| <a id="module-core-foundation-llm"></a>`agent-foundation/llm`（历史登记映射） | `openjiuwen/core/foundation/llm/model_clients/openai_model_client.py`（files）<br>`openjiuwen/core/foundation/llm/model_clients/anthropic_model_client.py`（files）<br>`tests/unit_tests/core/foundation/llm/test_openai_model_client.py`（files）<br>`tests/unit_tests/core/foundation/llm/test_anthropic_model_client.py`（files）<br>`openjiuwen/core/foundation/llm`（历史模块声明） | [B_20261105_1628_llm-usage-model-name-response-first](bugfix/core_runtime/B_20261105_1628_llm-usage-model-name-response-first.md) | B | LLM usage.model_name 改为响应体 model 优先 | yidaaichixia | 无独立 D：语义纠错类修复；依据 GenAI 语义约定对 gen_ai.response.model 的定义（生成响应的模型名）与同文件 response_model 既有响应体优先取法，无独立方案取舍需要设计文档。 |
| <a id="module-extensions-tracer_otel"></a><a id="module-core-session-tracer"></a>`observability/legacy-tracing`（文档级关联）<br>`agent-foundation/session`（历史登记映射） | `openjiuwen/extensions/tracer_otel/otel_rail.py`（files）<br>`openjiuwen/core/session/tracer/decorator.py`（files）<br>`tests/unit_tests/extensions/tracer_otel/test_otel_rail.py`（files）<br>`tests/unit_tests/core/session/tracer/test_decorator.py`（files）<br>`openjiuwen/extensions/tracer_otel`（历史模块声明）<br>`openjiuwen/core/session/tracer`（历史模块声明） | [B_20261108_2028_llm-span-model-display-name](bugfix/core_runtime/B_20261108_2028_llm-span-model-display-name.md) | B | llm span 的 gen_ai.request.model 与 span 名显示网关服务 ID 而非模型名缺陷 | yidaaichixia | 无独立 D：常规缺陷修复（遥测展示层纯增量可选字段），无方案取舍与公开契约变更，未归档独立设计。 |
| `agent-foundation/llm`（历史登记映射） | `openjiuwen/core/foundation/llm/model_clients/_disabled_thinking.py`（files）<br>`openjiuwen/core/foundation/llm/model_clients/anthropic_model_client.py`（files）<br>`openjiuwen/core/foundation/llm/model_clients/openai_model_client.py`（files）<br>`tests/unit_tests/core/foundation/llm/test_anthropic_model_client.py`（files）<br>`openjiuwen/core/foundation/llm`（历史模块声明） | [B_20261110_2112_anthropic-disabled-thinking-fallback](bugfix/core_runtime/B_20261110_2112_anthropic-disabled-thinking-fallback.md) | B | Anthropic Messages 支持图谱关闭思考失败后的回退 | lin-xiaoyu | 无独立 D：补齐已有请求级关闭思考回退在 Anthropic 非流式调用中的接入。 |
| `agent-foundation/context-engine`（历史登记映射） | `openjiuwen/core/context_engine/context/message_buffer.py`（files）<br>`openjiuwen/core/context_engine/context/context.py`（files）<br>`tests/unit_tests/core/context_engine/test_context_model.py`（files）<br>`openjiuwen/core/context_engine`（历史模块声明） | [B_20261111_2314_clear-messages-window-truncation](bugfix/core_runtime/B_20261111_2314_clear-messages-window-truncation.md) | B | clear_messages 因窗口截断无法清空底层缓冲导致旧消息重回模型上下文 | CharlesWang2030 | 无独立 D：契约违背的常规缺陷修复，未归档独立设计；清空语义以 context_engine/base.py 抽象方法 docstring 为唯一契约依据，修复方向为使实现回归既有契约，无新增契约或方案取舍。 |
| `agent-foundation/llm`（历史登记映射） | `openjiuwen/core/foundation/llm/reasoning_profiles.py`（files）<br>`openjiuwen/core/foundation/llm/reasoning.py`（files）<br>`tests/unit_tests/core/foundation/llm/test_reasoning_profiles.py`（files）<br>`tests/unit_tests/core/foundation/llm/test_reasoning_resolver.py`（files）<br>`core/foundation/llm`（历史模块声明） | [B_20261116_1636_glm53-flash-reasoning-levels](bugfix/core_runtime/B_20261116_1636_glm53-flash-reasoning-levels.md) | B | GLM-5.3-Flash 推理强度与禁用编码修复 | lizhiyuan | 无独立 D：用户已确认继续采用端点/模型族静态能力表；本次仅补齐既有 Zhipu 配置的一个模型族，无独立设计。 |
| `agent-foundation/llm`（历史登记映射） | `openjiuwen/core/foundation/llm/request_context.py`（files）<br>`openjiuwen/core/foundation/llm/model_clients/anthropic_model_client.py`（files）<br>`openjiuwen/core/foundation/llm/model_clients/openai_model_client.py`（files）<br>`openjiuwen/core/foundation/llm/model_clients/openai_account_model_client.py`（files）<br>`openjiuwen/core/foundation/llm/utils/request_parameter_fallback.py`（files）<br>`openjiuwen/core/foundation/llm/utils/responses_transport.py`（files）<br>`openjiuwen/core/foundation/llm/utils/responses_utils.py`（files）<br>`openjiuwen/symphony/README.md`（files）<br>`tests/unit_tests/symphony/test_model_temperature_fallback.py`（files）<br>`openjiuwen/core/foundation/llm`（历史模块声明） | [B_20261116_1708_symphony-temperature-fallback](bugfix/core_runtime/B_20261116_1708_symphony-temperature-fallback.md) | B | Symphony 构图在模型拒绝温度参数后恢复 | lin-xiaoyu | 无独立 D：按已确认的发布线补丁方案扩展已有请求参数回退。 |
| <a id="module-core-workflow"></a>`workflow`（文档级关联） | `openjiuwen/core/workflow/workflow.py`（files）<br>`tests/unit_tests/core/component/test_sub_workflow_comp.py`（files）<br>`openjiuwen/core/workflow`（历史模块声明） | [B_20261116_2246_subworkflow-stream-batch-mode](bugfix/core_runtime/B_20261116_2246_subworkflow-stream-batch-mode.md) | B | 子工作流默认批式配置被流式边调用时 _sub_stream 必崩的缩进缺陷 | CharlesWang2030 | 无独立 D：常规缺陷修复，未归档独立设计；修复方案在 CORE-02 问题分析归档中确认（缩进修正 + 批式回退），沿用 _sub_invoke 既有批式返回契约，无新增公开 API。 |
| <a id="module-core-foundation-tool"></a>待映射（原声明：`openjiuwen/core/foundation/tool`） | `openjiuwen/core/foundation/tool/utils/callable_schema_extractor.py`（files）<br>`tests/unit_tests/core/foundation/tool/test_enum_schema.py`（files）<br>`openjiuwen/core/foundation/tool`（历史模块声明） | [B_20261118_1133_tool-enum-schema](bugfix/core_runtime/B_20261118_1133_tool-enum-schema.md) | B | 工具枚举参数的 JSON 类型推断修复 | liaojunzhuo-sefonsoft | 无独立 D：单模块修复既有 Enum 类型注解的 Schema 生成错误，不新增公开接口或改变枚举合法值契约。 |
| <a id="module-tests-unit_tests-agent-react_agent"></a>不适用（辅助/治理范围） | `tests/unit_tests/agent/react_agent/test_turn_step_event_integration.py`（files）<br>`tests/unit_tests/agent/react_agent`（历史模块声明） | [B_20261118_1219_turn-step-runtime-cleanup](bugfix/core_runtime/B_20261118_1219_turn-step-runtime-cleanup.md) | B | turn.step 测试会话绑定泄漏导致 PR 门禁偶发失败 | liaojunzhuo-sefonsoft | 无独立 D：修复既有测试的资源清理与隔离，不改变生产代码或公开契约，无需独立设计。 |
| <a id="module-core"></a>`workflow`（文档级关联） | `openjiuwen/core/workflow/_workflow.py`（files）<br>`tests/unit_tests/core/workflow/test_workflow.py`（files）<br>`openjiuwen/core`（历史模块声明） | [B_20261126_2110_single-component-exception-config](bugfix/core_runtime/B_20261126_2110_single-component-exception-config.md) | B | 单组件直调错误路径被 AttributeError 掩盖原始组件异常 | linghb | 无独立 D：对单组件直调路径的对齐性修复,不改变任何契约,无需独立设计。 |
| `retrieval`（文档级关联） | `openjiuwen/core/retrieval/embedding/dashscope_embedding.py`（files）<br>`tests/unit_tests/core/retrieval/embedding/test_dashscope_embedding.py`（files）<br>`openjiuwen/core`（历史模块声明） | [B_20261126_2185_dashscope-connector-ownership](bugfix/core_runtime/B_20261126_2185_dashscope-connector-ownership.md) | B | DashscopeEmbedding 共享 TCPConnector 被首个 ClientSession 关闭 | linghb | 无独立 D：单参数修复,不改变契约与公开接口,无需独立设计。 |
| `agent-foundation/logging`（文档级关联） | `openjiuwen/core/common/logging/default/default_impl.py`（files）<br>`tests/unit_tests/core/common/log/test_safe_rotating_handler.py`（files）<br>`openjiuwen/core`（历史模块声明） | [B_20261126_2215_log-rollover-truncate-guard](bugfix/core_runtime/B_20261126_2215_log-rollover-truncate-guard.md) | B | 日志滚动备份复制失败仍截断活动文件造成日志段丢失 | linghb | 无独立 D：单点数据安全修复,不改变契约与公开接口,无需独立设计。 |
| <a id="module-core-session-checkpointer"></a>`agent-foundation/session`（历史登记映射） | `openjiuwen/core/session/checkpointer/inmemory.py`（files）<br>`openjiuwen/core/session/checkpointer`（历史模块声明） | [B_20261127_1537_pymilvus-dead-import](bugfix/core_runtime/B_20261127_1537_pymilvus-dead-import.md) | B | 删除 inmemory checkpointer 的未使用 pymilvus 导入 | Huazijiayou | 无独立 D：单行未使用导入删除，无独立设计文档。 |
| <a id="module-core-single_agent"></a>`single-agent`（文档级关联） | `openjiuwen/core/single_agent/ability_manager.py`（files）<br>`tests/unit_tests/core/single_agent/test_ability_call_timeout.py`（files）<br>`openjiuwen/core/single_agent`（历史模块声明） | [B_20261127_1737_traced-tool-timeout](bugfix/core_runtime/B_20261127_1737_traced-tool-timeout.md) | B | 调用追踪导致 Bash 自定义超时失效 | MengHan18 | 无独立 D：修复已有工具调用预算契约，无新增 API 或独立设计。 |
| <a id="module-core-common-security"></a><a id="module-harness-security"></a><a id="module-harness-tools-worktree"></a>`agent-foundation/common-security`（文档级关联）<br>`agent-foundation/session`（历史登记映射）<br>`harness`（历史登记映射） | `tests/unit_tests/core/common/security/test_security_url_utils.py`（files）<br>`tests/unit_tests/core/session/checkpointer/test_inmemory_checkpointer.py`（files）<br>`tests/unit_tests/harness/security/test_literal_shell_permissions.py`（files）<br>`tests/unit_tests/harness/tools/worktree/test_backend.py`（files）<br>`tests/unit_tests/harness/tools/worktree/test_manager.py`（files）<br>`openjiuwen/harness/tools/worktree/git.py`（files）<br>`openjiuwen/core/common/security`（历史模块声明）<br>`openjiuwen/core/session/checkpointer`（历史模块声明）<br>`openjiuwen/harness/security`（历史模块声明）<br>`openjiuwen/harness/tools/worktree`（历史模块声明） | [B_20261203_0012_windows-test-env-platform-gating](bugfix/core_runtime/B_20261203_0012_windows-test-env-platform-gating.md) | B | Windows 上四组单测误报：环境变量槽位、子进程探针环境、POSIX-only 特性缺 gating、git 路径分隔符 | linghb | 无独立 D：平台特定测试修复与一处返回值归一，不改变公开契约，无需独立设计。 |
| `agent-foundation/llm`（历史登记映射）<br>`agent-foundation/tooling`（文档级关联）<br>`single-agent`（文档级关联） | `openjiuwen/core/foundation/llm/utils/request_sanitizer.py`（files）<br>`openjiuwen/core/foundation/llm/utils/responses_utils.py`（files）<br>`openjiuwen/core/foundation/llm/model_clients/anthropic_model_client.py`（files）<br>`openjiuwen/core/foundation/tool/base.py`（files）<br>`openjiuwen/core/foundation/tool/mcp/base.py`（files）<br>`openjiuwen/core/single_agent/ability_manager.py`（files）<br>`openjiuwen/core/foundation/llm`（历史模块声明）<br>`openjiuwen/core/foundation/tool`（历史模块声明）<br>`openjiuwen/core/single_agent`（历史模块声明） | [B_20261203_1653_empty-text-provider-boundary](bugfix/core_runtime/B_20261203_1653_empty-text-provider-boundary.md) | B | 模型请求空文本过滤与工具空结果语义保护 | zmingh | 无独立 D：修复已有消息内容与工具结果契约，无独立设计。 |
| `agent-foundation/llm`（历史登记映射）<br>`single-agent`（文档级关联） | `openjiuwen/core/foundation/llm/model_clients/base_model_client.py`（files）<br>`openjiuwen/core/foundation/llm/model_clients/openai_model_client.py`（files）<br>`tests/unit_tests/core/foundation/llm/test_openai_affinity_gateway.py`（files）<br>`tests/unit_tests/core/single_agent/test_context_usage_events.py`（files）<br>`openjiuwen/core/foundation/llm`（历史模块声明）<br>`openjiuwen/core/single_agent`（历史模块声明） | [B_20261204_1124_affinity-stream-usage](bugfix/core_runtime/B_20261204_1124_affinity-stream-usage.md) | B | 亲和模式流式响应丢失 usage | MengHan18 | 无独立 D：修复现有 usage 传播契约；用户方案位于工作区 docs_design/D-bug/D3-261204一体机算力亲和usage/02方案/一体机亲和模式usage修复方案.md，未注册独立 D 标识。 |
| <a id="module-core-foundation-store-kv"></a>待映射（原声明：`openjiuwen/core/foundation/store/kv`） | `openjiuwen/core/foundation/store/kv/db_based_kv_store.py`（files）<br>`tests/unit_tests/core/foundation/store/kv/test_db_based_kv_store.py`（files）<br>`openjiuwen/core/foundation/store/kv`（历史模块声明） | [B_20261211_1635_kv-exclusive-set-plain-json-payload](bugfix/core_runtime/B_20261211_1635_kv-exclusive-set-plain-json-payload.md) | B | exclusive_set 在键持有普通 JSON 值时崩溃或错误接管 | chenghui0417 | 无独立 D：对既有 exclusive_set 契约的防御性修复，与同仓 get() / ShelveStore 的既有口径对齐，无独立设计。 |
| <a id="module-graph-store"></a>待映射（原声明：`graph/store`） | `openjiuwen/core/graph/store/serde.py`（files）<br>`openjiuwen/core/graph/store/__init__.py`（files）<br>`openjiuwen/core/session/checkpointer/persistence.py`（files）<br>`openjiuwen/core/session/checkpointer/step_storage.py`（files）<br>`openjiuwen/core/session/checkpointer/inmemory.py`（files）<br>`openjiuwen/extensions/checkpointer/redis/storage.py`（files）<br>`tests/unit_tests/core/graph/test_serde.py`（files）<br>`tests/unit_tests/core/session/checkpointer/test_restricted_unpickling_recovery.py`（files）<br>`graph/store`（历史模块声明） | [B_20261217_2218_pickle-rce](bugfix/graph-store/B_20261217_2218_pickle-rce.md) | B | Checkpoint 状态反序列化任意代码执行修复记录 | zhangzj | 无独立 D：明确的安全缺陷修复，无独立设计文档。 |
| <a id="module-core-graph"></a>待映射（原声明：`openjiuwen/core/graph`） | `openjiuwen/core/graph/vertex.py`（files）<br>`tests/unit_tests/core/graph/test_vertex_retry.py`（files）<br>`docs/zh/2.开发指南/工作流/构建工作流.md`（files）<br>`openjiuwen/core/graph`（历史模块声明） | [B_20261215_1459_vertex-zero-timeout-contract](bugfix/core_runtime/B_20261215_1459_vertex-zero-timeout-contract.md) | B | 节点 timeout=0 被判为立即超时，与零值及负值表示不限制超时的契约不一致 | huangyuzhe | 无独立 D：实现向已文档化契约对齐的局部修复，不改变公开契约，无需独立设计。 |
| 待映射（原声明：`openjiuwen/core/single_agent`）<br>`agent-foundation/llm`（历史登记映射） | `openjiuwen/core/single_agent/agents/react_agent.py`（files）<br>`openjiuwen/core/foundation/llm/model_clients/__init__.py`（files）<br>`tests/unit_tests/agent/react_agent/test_react_agent_session_header.py`（files）<br>`openjiuwen/core/single_agent`（历史模块声明）<br>`openjiuwen/core/foundation/llm`（历史模块声明） | [B_20261216_1309_responses-session-header](bugfix/core_runtime/B_20261216_1309_responses-session-header.md) | B | Agent runs in Responses mode never sent the session id | AlbertYulius | 无独立 D：No design covers this fix. The bug was found while working on the Responses API (issue #2898), and this fix is separate from that work. |
| 待映射（原声明：`openjiuwen/core/sys_operation`） | `openjiuwen/core/sys_operation/_process_owner.py`（files）<br>`tests/unit_tests/core/sys_operation/test_process_owner.py`（files）<br>`openjiuwen/core/sys_operation`（历史模块声明） | [B_20261221_0939_posix-guardian-reaping-sandbox-procfs](bugfix/core_runtime/B_20261221_0939_posix-guardian-reaping-sandbox-procfs.md) | B | OHOS 平台串未走 procfs 分支致 shell guardian 永不回收、进程配额耗尽 | dufengyang | 无独立 D：针对 _posix_members 平台路由的定向修复（平台串枚举加入 ohos），不改条目级 fail-safe 契约，日常明确修复，无独立设计。 |
| <a id="module-system-operations"></a>`agent-foundation/system-operations` | `openjiuwen/core/sys_operation/local/shell_operation.py`（files）<br>`tests/unit_tests/core/sys_operation/test_shell_ownership.py`（files）<br>`tests/unit_tests/harness/tools/test_bash_background_runtime.py`（files） | [B_20261221_1957_windows-managed-shell-launcher](bugfix/core_runtime/B_20261221_1957_windows-managed-shell-launcher.md) | B | Windows 宿主启动器下受管 Shell 无法启动 | Asker9527 | 无独立 D：恢复现有受管 Shell 的进程树回收契约，无独立设计。 |
| <a id="module-harness-subagents"></a><a id="module-harness-tools-subagent"></a><a id="module-harness-tools-browser_move-decision"></a>`harness/subagents`（历史登记映射）<br>`harness/browser-automation`（历史登记映射） | `openjiuwen/harness/subagents/browser_agent.py`（files）<br>`openjiuwen/harness/tools/subagent/task_tool.py`（files）<br>`tests/unit_tests/harness/test_deep_agent_terminal_stream.py`（files）<br>`tests/unit_tests/harness/tools/browser_move/test_browser_fact_handoff.py`（files）<br>`tests/unit_tests/harness/tools/browser_move/test_browser_shared_state_delivery.py`（files）<br>`tests/unit_tests/harness/tools/browser_move/test_browser_local_intent_readers.py`（files）<br>`openjiuwen/harness/subagents`（历史模块声明）<br>`openjiuwen/harness/tools/subagent`（历史模块声明）<br>`openjiuwen/harness/tools/browser_move/decision`（历史模块声明） | [B_20261102_1733_browser-pr-contract-review](bugfix/harness/B_20261102_1733_browser-pr-contract-review.md) | B | Browser PR budget and exception contract corrections | ShowHsiang | 无独立 D：Local corrections to the existing explicit-budget and fact-retention contracts; no new architecture or feature. |
| `harness`（历史登记映射） | `openjiuwen/core/sys_operation/sys_operation.py`（files）<br>`openjiuwen/harness/tools/shell/_output_directory.py`（files）<br>`openjiuwen/harness/tools/shell/bash/_output.py`（files）<br>`openjiuwen/harness/tools/shell/bash/_tool.py`（files）<br>`openjiuwen/harness/tools/shell/powershell/_output.py`（files）<br>`openjiuwen/harness/tools/shell/powershell/_tool.py`（files）<br>`tests/unit_tests/harness/tools/test_shell_output_sandbox.py`（files）<br>`tests/unit_tests/harness/tools/test_bash/test_output.py`（files）<br>`tests/unit_tests/harness/tools/test_powershell/test_output.py`（files）<br>`tests/unit_tests/core/sys_operation/test_sys_operation.py`（files）<br>`openjiuwen/harness`（历史模块声明） | [B_20261111_2006_sandbox-shell-output](bugfix/harness/B_20261111_2006_sandbox-shell-output.md) | B | 本地沙箱内回读 Shell 超长输出 | 羿寒 王 | 无独立 D：按已确认的沙箱内存储方案修复现有工具结果回读契约。 |
| `harness`（历史登记映射） | `openjiuwen/harness/rails/memory/jiuwen_memory_rail.py`（files）<br>`tests/unit_tests/harness/rails/test_jiuwen_memory_rail.py`（files）<br>`tests/unit_tests/harness/rails/test_jiuwen_memory_interrupts.py`（files）<br>`openjiuwen/harness`（历史模块声明） | [B_20261114_1107_interactive-memory-turn](bugfix/harness/B_20261114_1107_interactive-memory-turn.md) | B | 交互式中断恢复后记忆丢失修复 | robin1217 | 无独立 D：本次按对话中确认的 D3 收敛方案修复，未建立独立 D 文档；外部 F08 的 D3 是决策编号，不是设计资产标识。 |
| `harness`（历史登记映射） | `openjiuwen/harness/subagent_type.py`（files）<br>`openjiuwen/harness/deep_agent.py`（files）<br>`openjiuwen/harness/tools/subagent/task_tool.py`（files）<br>`openjiuwen/harness/tools/subagent/subagent_tools.py`（files）<br>`openjiuwen/harness/tools/subagent/session_tools.py`（files）<br>`openjiuwen/harness/subagent_runtime/control.py`（files）<br>`tests/unit_tests/harness/test_subagent_type.py`（files）<br>`openjiuwen/harness`（历史模块声明） | [B_20261117_2130_subagent-type-name-variants](bugfix/harness/B_20261117_2130_subagent-type-name-variants.md) | B | subagent_type 名称机械变体导致子代理委派失败 | mulderlover | 无独立 D：确定性名称归一化缺陷修复，无独立设计；只映射到已注册/已允许名称，不做模糊匹配 |
| `harness`（历史登记映射） | `openjiuwen/harness/lsp/core/client.py`（files）<br>`openjiuwen/harness/lsp/core/utils/file_uri.py`（files）<br>`tests/unit_tests/harness/lsp/test_lsp_client.py`（files）<br>`openjiuwen/harness`（历史模块声明） | [B_20261126_2055_lsp-client-crash-reporting](bugfix/harness/B_20261126_2055_lsp-client-crash-reporting.md) | B | LSP 客户端 EOF 崩溃不上报、超时请求条目泄漏与 Windows 文件 URI 未编码 | linghb | 无独立 D：对 LSP 客户端通信层的三处确定性缺陷修复，不改变对外契约，无需独立设计。 |
| <a id="module-harness-tools-browser_move"></a><a id="module-harness-rails"></a>`harness/browser-automation`（历史登记映射）<br>`harness`（历史登记映射）<br>`harness/subagents`（历史登记映射）<br>待映射（原声明：`openjiuwen/core/single_agent`）<br>待映射（原声明：`openjiuwen/core/foundation/tool`）<br>`agent-foundation/llm`（历史登记映射） | `openjiuwen/harness/tools/browser_move/clients/result_content.py`（files）<br>`openjiuwen/harness/tools/browser_move/clients/stdio_client.py`（files）<br>`openjiuwen/harness/tools/browser_move/clients/streamable_http_client.py`（files）<br>`openjiuwen/harness/tools/browser_move/playwright_runtime/agents.py`（files）<br>`openjiuwen/harness/tools/browser_move/playwright_runtime/browser_working_context.py`（files）<br>`openjiuwen/harness/tools/browser_move/playwright_runtime/config.py`（files）<br>`openjiuwen/harness/tools/browser_move/playwright_runtime/runtime.py`（files）<br>`openjiuwen/harness/tools/browser_move/playwright_runtime/runtime_tools.py`（files）<br>`openjiuwen/harness/tools/browser_move/playwright_runtime/service.py`（files）<br>`openjiuwen/harness/rails/multimodal_context_summarizer_rail.py`（files）<br>`openjiuwen/harness/subagents/browser_agent.py`（files）<br>`openjiuwen/core/single_agent/agents/react_agent.py`（files）<br>`openjiuwen/core/foundation/tool/base.py`（files）<br>`openjiuwen/core/foundation/llm/schema/message.py`（files）<br>`openjiuwen/core/foundation/llm/__init__.py`（files）<br>`tests/unit_tests/harness/tools/browser_move/test_config.py`（files）<br>`tests/unit_tests/harness/tools/browser_move/test_browser_runtime_tools.py`（files）<br>`tests/unit_tests/harness/tools/browser_move/test_browser_runtime_rail.py`（files）<br>`tests/unit_tests/harness/tools/browser_move/test_create_browser_agent.py`（files）<br>`tests/unit_tests/harness/tools/browser_move/test_service.py`（files）<br>`tests/unit_tests/harness/tools/browser_move/test_browser_worker_allowlist.py`（files）<br>`tests/unit_tests/harness/test_deep_agent_terminal_stream.py`（files）<br>`tests/unit_tests/harness/rails/test_multimodal_context_summarizer_rail.py`（files）<br>`tests/unit_tests/agent/react_agent/test_multimodal_tool_results.py`（files）<br>`tests/unit_tests/core/foundation/tool/test_tool_render_for_llm.py`（files）<br>`openjiuwen/harness/tools/browser_move`（历史模块声明）<br>`openjiuwen/harness/rails`（历史模块声明）<br>`openjiuwen/harness/subagents`（历史模块声明）<br>`openjiuwen/core/single_agent`（历史模块声明）<br>`openjiuwen/core/foundation/tool`（历史模块声明）<br>`openjiuwen/core/foundation/llm`（历史模块声明） | [B_20261127_1146_browser-screenshots-reach-model](bugfix/harness/B_20261127_1146_browser-screenshots-reach-model.md) | B | Browser screenshots never reached vision models | AlbertYulius | 无独立 D：No design covers this fix. The bug was found while planning the Responses API work (issue |
| <a id="module-harness-rails-memory"></a>`harness`（历史登记映射） | `openjiuwen/harness/rails/memory/jiuwen_memory_rail.py`（files）<br>`tests/unit_tests/harness/rails/test_jiuwen_memory_rail.py`（files）<br>`openjiuwen/harness/rails/memory`（历史模块声明） | [B_20261127_1458_jiuwen-memory-uninit-event-loop](bugfix/harness/B_20261127_1458_jiuwen-memory-uninit-event-loop.md) | B | JiuwenMemoryRail 卸载阻塞事件循环修复 | Wang Tao | 无独立 D：按已确认的最小方案修复卸载实现，补充 Work Rail 的等待收尾入口，不改变通用生命周期机制。 |
| <a id="module-harness-tools-browser_move-playwright_runtime"></a>`harness/browser-automation`（历史登记映射） | `openjiuwen/harness/tools/browser_move/playwright_runtime/probes.py`（files）<br>`openjiuwen/harness/tools/browser_move/playwright_runtime/runtime.py`（files）<br>`openjiuwen/harness/tools/browser_move/playwright_runtime/runtime_tools.py`（files）<br>`tests/unit_tests/harness/tools/browser_move/test_browser_probe_cards.py`（files）<br>`openjiuwen/harness/tools/browser_move/playwright_runtime`（历史模块声明） | [B_20261130_2336_probe-cards-outside-viewport](bugfix/harness/B_20261130_2336_probe-cards-outside-viewport.md) | B | browser_probe_cards hides result cards outside the viewport | Kanwal Mehreen | 无独立 D：Local correction to the coverage fields of an existing tool reply; one additive field, no new architecture. |
| `harness`（历史登记映射）<br>`agent-teams`（历史登记映射） | `openjiuwen/harness/rails/memory/jiuwen_team_memory_rail.py`（files）<br>`openjiuwen/agent_teams/harness/native_harness.py`（files）<br>`openjiuwen/agent_teams/agent/coordination/kernel.py`（files）<br>`openjiuwen/agent_teams/memory/jiuwen.py`（files）<br>`openjiuwen/harness`（历史模块声明）<br>`openjiuwen/agent_teams`（历史模块声明） | [B_20261201_1844_team-memory-background-close](bugfix/harness/B_20261201_1844_team-memory-background-close.md) | B | 团队收尾与记忆后台写入解耦 | Wang Tao | 无独立 D：按已确认的缺陷修复方案调整 Team 清理，不新增持久化队列或抽取接口。 |
| `harness`（历史登记映射）<br>`agent-teams`（历史登记映射） | `openjiuwen/harness/resources/extension_loader.py`（files）<br>`openjiuwen/agent_teams/experts/agent_group.py`（files）<br>`tests/unit_tests/harness/resources/test_persona_i18n.py`（files）<br>`tests/unit_tests/agent_teams/experts/test_agent_group.py`（files）<br>`tests/unit_tests/rsi/test_checkpoint_plugin_manifest.py`（files）<br>`tests/unit_tests/rsi/test_plugin_manifest.py`（files）<br>`tests/unit_tests/rsi/test_final_harness_publication.py`（files）<br>`tests/unit_tests/rsi/test_diagnosis_harness_context.py`（files）<br>`openjiuwen/harness`（历史模块声明）<br>`openjiuwen/agent_teams`（历史模块声明） | [B_20261203_1800_bilingual-persona](bugfix/harness/B_20261203_1800_bilingual-persona.md) | B | persona / instruction / AGENT 假双语导致英文会话仍注入中文人设 | cursor-agent | 无独立 D：无独立 D；契约修订见 S_13_resources-packages；关联 GitCode |
| `external-harness`（文档级关联） | `openjiuwen/harness_providers/claudecode/mapping.py`（files）<br>`tests/unit_tests/harness_providers/test_claudecode.py`（files）<br>`openjiuwen/harness_providers`（历史模块声明） | [B_20261203_2052_claude-split-assistant-duplicate-output](bugfix/harness/B_20261203_2052_claude-split-assistant-duplicate-output.md) | B | Claude Code 把一条消息拆成多条 AssistantMessage 时整段文本重复输出 | alan_cheng | 无独立 D：映射层的标识修正，协议与 IO adapter 契约不变，无需独立设计。 |
| <a id="module-harness-tools"></a>待映射（原声明：`openjiuwen/harness/tools`） | `openjiuwen/harness/tools/filesystem.py`（files）<br>`tests/unit_tests/harness/tools/test_rg_binary.py`（files）<br>`tests/unit_tests/harness/tools/test_filesystem_tools.py`（files）<br>`openjiuwen/harness/tools`（历史模块声明） | [B_20261207_1419_windows-rg-invocation](bugfix/harness/B_20261207_1419_windows-rg-invocation.md) | B | Windows 本地 grep 的 PowerShell 调用和错误识别 | NickFuryXXX | 无独立 D：修复现有 GrepTool 本地 Windows 路径和错误呈现。 |
| `harness`（历史登记映射） | `openjiuwen/harness/revert/planning.py`（files）<br>`openjiuwen/harness/revert/manager.py`（files）<br>`openjiuwen/harness/revert/models.py`（files）<br>`tests/unit_tests/harness/revert/test_revert_files.py`（files）<br>`tests/unit_tests/harness/revert/test_planning.py`（files）<br>`openjiuwen/harness`（历史模块声明） | [B_20261208_0104_interrupted-call-unlisted](bugfix/harness/B_20261208_0104_interrupted-call-unlisted.md) | B | 返回前中断的工具调用从撤销清单中消失 | Song Haoran | [D-20261129-1937-tool-undo](designs/active/D-20261129-1937-tool-undo/design.md) |
| `harness`（历史登记映射） | `openjiuwen/harness/revert/dependencies.py`（files）<br>`openjiuwen/harness/revert/planning.py`（files）<br>`openjiuwen/harness/revert/manager.py`（files）<br>`tests/unit_tests/harness/revert/test_revert_effects.py`（files）<br>`openjiuwen/harness`（历史模块声明） | [B_20261208_0123_package-revert-removes-later-install](bugfix/harness/B_20261208_0123_package-revert-removes-later-install.md) | B | 撤销一次包升级，卸载了之后独立安装的包 | Song Haoran | [D-20261129-1937-tool-undo](designs/active/D-20261129-1937-tool-undo/design.md) |
| `harness`（历史登记映射） | `openjiuwen/harness/revert/workspace.py`（files）<br>`openjiuwen/harness/revert/planning.py`（files）<br>`openjiuwen/harness/revert/models.py`（files）<br>`openjiuwen/harness/revert/manager.py`（files）<br>`tests/unit_tests/harness/revert/test_revert_results.py`（files）<br>`tests/unit_tests/harness/revert/test_revert_files.py`（files）<br>`openjiuwen/harness`（历史模块声明） | [B_20261208_0220_revert-result-counts-kept-parts-done](bugfix/harness/B_20261208_0220_revert-result-counts-kept-parts-done.md) | B | 撤销结果把留下的部分算作完成 | Song Haoran | [D-20261129-1937-tool-undo](designs/active/D-20261129-1937-tool-undo/design.md) |
| `harness`（历史登记映射） | `openjiuwen/harness/revert/store.py`（files）<br>`openjiuwen/harness/revert/manager.py`（files）<br>`openjiuwen/harness/revert/rail.py`（files）<br>`tests/unit_tests/harness/revert/test_revert_results.py`（files）<br>`openjiuwen/harness`（历史模块声明） | [B_20261208_0221_revert-note-lost-before-delivery](bugfix/harness/B_20261208_0221_revert-note-lost-before-delivery.md) | B | 撤销说明在送达模型前出队，下一轮出错时丢失 | Song Haoran | [D-20261129-1937-tool-undo](designs/active/D-20261129-1937-tool-undo/design.md) |
| `harness`（历史登记映射） | `openjiuwen/harness/revert/models.py`（files）<br>`openjiuwen/harness/revert/external.py`（files）<br>`openjiuwen/harness/revert/manager.py`（files）<br>`openjiuwen/harness/revert/planning.py`（files）<br>`tests/unit_tests/harness/revert/test_revert_capture_and_permissions.py`（files）<br>`openjiuwen/harness`（历史模块声明） | [B_20261208_0910_outside-file-unread-after-call-unlisted](bugfix/harness/B_20261208_0910_outside-file-unread-after-call-unlisted.md) | B | 工作区外新建的文件调用后读不回，操作从撤销清单消失 | Song Haoran | [D-20261129-1937-tool-undo](designs/active/D-20261129-1937-tool-undo/design.md) |
| `harness`（历史登记映射） | `openjiuwen/harness/revert/models.py`（files）<br>`openjiuwen/harness/revert/planning.py`（files）<br>`openjiuwen/harness/revert/workspace.py`（files）<br>`openjiuwen/harness/revert/manager.py`（files）<br>`tests/unit_tests/harness/revert/test_revert_capture_and_permissions.py`（files）<br>`openjiuwen/harness`（历史模块声明） | [B_20261208_0911_directory-permission-revert-does-nothing](bugfix/harness/B_20261208_0911_directory-permission-revert-does-nothing.md) | B | 只改了已有目录的权限，撤销报告成功但权限没有恢复 | Song Haoran | [D-20261129-1937-tool-undo](designs/active/D-20261129-1937-tool-undo/design.md) |
| `harness`（历史登记映射） | `openjiuwen/harness/revert/effects.py`（files）<br>`openjiuwen/harness/revert/models.py`（files）<br>`openjiuwen/harness/revert/manager.py`（files）<br>`openjiuwen/harness/tools/cron.py`（files）<br>`tests/unit_tests/harness/revert/test_revert_cron.py`（files）<br>`openjiuwen/harness`（历史模块声明） | [B_20261208_1017_cron-delete-unconfirmed-reported-done](bugfix/harness/B_20261208_1017_cron-delete-unconfirmed-reported-done.md) | B | 定时任务删除未成功或未确认，撤销仍报告全部完成 | Song Haoran | [D-20261129-1937-tool-undo](designs/active/D-20261129-1937-tool-undo/design.md) |
| `harness`（历史登记映射） | `openjiuwen/harness/revert/effects.py`（files）<br>`openjiuwen/harness/revert/manager.py`（files）<br>`tests/unit_tests/harness/revert/test_revert_cron.py`（files）<br>`openjiuwen/harness`（历史模块声明） | [B_20261208_1018_unified-cron-add-not-revertible](bugfix/harness/B_20261208_1018_unified-cron-add-not-revertible.md) | B | 相同的定时任务，可否撤销取决于模型用了哪个工具入口 | Song Haoran | [D-20261129-1937-tool-undo](designs/active/D-20261129-1937-tool-undo/design.md) |
| `harness`（历史登记映射） | `openjiuwen/harness/revert/models.py`（files）<br>`openjiuwen/harness/revert/manager.py`（files）<br>`tests/unit_tests/harness/revert/test_revert_reverse_command_dir.py`（files）<br>`openjiuwen/harness`（历史模块声明） | [B_20261208_1019_reverse-command-loses-directory](bugfix/harness/B_20261208_1019_reverse-command-loses-directory.md) | B | 模型给的反向命令丢失原工作目录，可能清错项目 | Song Haoran | [D-20261129-1937-tool-undo](designs/active/D-20261129-1937-tool-undo/design.md) |
| `harness`（历史登记映射） | `openjiuwen/harness/revert/dependencies.py`（files）<br>`openjiuwen/harness/revert/manager.py`（files）<br>`openjiuwen/harness/revert/planning.py`（files）<br>`openjiuwen/harness/revert/tool.py`（files）<br>`tests/unit_tests/harness/revert/test_revert_global_lists.py`（files）<br>`openjiuwen/harness`（历史模块声明） | [B_20261208_1020_global-list-failure-and-second-manager](bugfix/harness/B_20261208_1020_global-list-failure-and-second-manager.md) | B | 全局包清单读取失败时安装记录消失；一条命令用两个包管理器时只覆盖第一个 | Song Haoran | [D-20261129-1937-tool-undo](designs/active/D-20261129-1937-tool-undo/design.md) |
| `harness`（历史登记映射） | `openjiuwen/harness/rails/security/tool_security_rail.py`（files）<br>`openjiuwen/harness/revert/manager.py`（files）<br>`tests/unit_tests/harness/revert/test_mcp_and_policy.py`（files）<br>`openjiuwen/harness`（历史模块声明） | [B_20261208_1611_reverse-command-skips-wrapped-permission-rules](bugfix/harness/B_20261208_1611_reverse-command-skips-wrapped-permission-rules.md) | B | 权限 rail 被宿主包装时，撤销命令不经 deny 规则复查 | Song Haoran | [D-20261129-1937-tool-undo](designs/active/D-20261129-1937-tool-undo/design.md) |
| `harness`（历史登记映射） | `openjiuwen/core/sys_operation/_process_owner.py`（files）<br>`tests/unit_tests/core/sys_operation/test_process_owner.py`（files）<br>`openjiuwen/harness/revert/manager.py`（files）<br>`openjiuwen/harness/revert/models.py`（files）<br>`openjiuwen/harness/revert/planning.py`（files）<br>`openjiuwen/harness/revert/workspace.py`（files）<br>`openjiuwen/harness/revert/objects.py`（files）<br>`openjiuwen/harness/revert/external.py`（files）<br>`openjiuwen/core/sys_operation/shell_process_registry.py`（files）<br>`openjiuwen/harness/tools/shell/_output_directory.py`（files）<br>`tests/unit_tests/harness/revert/test_revert_execution.py`（files）<br>`tests/unit_tests/harness/revert/test_revert_capture_and_permissions.py`（files）<br>`tests/unit_tests/harness/revert/test_revert_confirmation_flow.py`（files）<br>`openjiuwen/harness/revert/tool.py`（files）<br>`openjiuwen/harness/revert/rail.py`（files）<br>`openjiuwen/core/sys_operation/anchored_directory.py`（files）<br>`openjiuwen/core/sys_operation/local/shell_operation.py`（files）<br>`openjiuwen/core/sys_operation/result/shell_operation_result.py`（files）<br>`openjiuwen/harness/tools/shell/bash/_tool.py`（files）<br>`openjiuwen/harness/tools/cron.py`（files）<br>`openjiuwen/harness/prompts/tools/cron.py`（files）<br>`tests/unit_tests/harness/revert/test_revert_cron.py`（files）<br>`tests/unit_tests/harness/revert/test_revert_global_lists.py`（files）<br>`openjiuwen/harness`（历史模块声明） | [B_20261208_1745_confirmed-revert-execution](bugfix/harness/B_20261208_1745_confirmed-revert-execution.md) | B | 修复撤销执行的路径边界、并发和动作回执 | Song Haoran | [D-20261129-1937-tool-undo](designs/active/D-20261129-1937-tool-undo/design.md) |
| `harness`（历史登记映射） | `openjiuwen/harness/revert/effects.py`（files）<br>`openjiuwen/harness/revert/reasons.py`（files）<br>`openjiuwen/harness/revert/models.py`（files）<br>`openjiuwen/harness/revert/dependencies.py`（files）<br>`openjiuwen/harness/revert/manager.py`（files）<br>`openjiuwen/harness/revert/planning.py`（files）<br>`openjiuwen/harness/revert/rail.py`（files）<br>`tests/unit_tests/harness/revert/test_revert_call_declarations.py`（files）<br>`tests/unit_tests/harness/revert/test_model_revert.py`（files）<br>`tests/unit_tests/harness/revert/test_revert_global_lists.py`（files）<br>`tests/unit_tests/harness/revert/test_revert_reverse_command_dir.py`（files）<br>`openjiuwen/harness`（历史模块声明） | [B_20261209_0208_call-declarations-and-reverse-commands](bugfix/harness/B_20261209_0208_call-declarations-and-reverse-commands.md) | B | 调用声明与反向命令：失败调用的反向命令、漏判对外命令、未声明的调用整条不可撤 | Song Haoran | [D-20261129-1937-tool-undo](designs/active/D-20261129-1937-tool-undo/design.md) |
| `harness`（历史登记映射） | `openjiuwen/harness/revert/objects.py`（files）<br>`openjiuwen/harness/revert/workspace.py`（files）<br>`openjiuwen/harness/revert/manifest.py`（files）<br>`openjiuwen/harness/revert/lock.py`（files）<br>`openjiuwen/harness/revert/external.py`（files）<br>`openjiuwen/harness/revert/manager.py`（files）<br>`tests/unit_tests/harness/revert/test_revert_storage_and_scan.py`（files）<br>`tests/unit_tests/harness/revert/test_revert_host.py`（files）<br>`openjiuwen/harness`（历史模块声明） | [B_20261209_0222_revert-storage-and-unreadable-scans](bugfix/harness/B_20261209_0222_revert-storage-and-unreadable-scans.md) | B | 撤销存储与扫描：备份副本他人可读、一个不可进入的目录让之后所有调用被跳过 | Song Haoran | [D-20261129-1937-tool-undo](designs/active/D-20261129-1937-tool-undo/design.md) |
| `harness`（历史登记映射） | `openjiuwen/harness/revert/manager.py`（files）<br>`openjiuwen/harness/revert/planning.py`（files）<br>`openjiuwen/harness/revert/store.py`（files）<br>`openjiuwen/harness/revert/tool.py`（files）<br>`tests/unit_tests/harness/revert/test_revert_plan_execution.py`（files）<br>`tests/unit_tests/harness/revert/test_revert_effects.py`（files）<br>`openjiuwen/harness`（历史模块声明） | [B_20261209_0241_revert-plan-execution-and-rounds](bugfix/harness/B_20261209_0241_revert-plan-execution-and-rounds.md) | B | 撤销的规划、执行与轮次：重试标错人为改动、失败挡住无关操作、取消后撤销单卡住、模型确认丢失 | Song Haoran | [D-20261129-1937-tool-undo](designs/active/D-20261129-1937-tool-undo/design.md) |
| `harness`（历史登记映射） | `openjiuwen/harness/revert/tool.py`（files）<br>`openjiuwen/harness/revert/manager.py`（files）<br>`openjiuwen/harness/revert/objects.py`（files）<br>`openjiuwen/harness/revert/manifest.py`（files）<br>`openjiuwen/harness/revert/workspace.py`（files）<br>`openjiuwen/harness/revert/models.py`（files）<br>`openjiuwen/harness/AGENTS.md`（files）<br>`tests/unit_tests/harness/revert/test_model_revert.py`（files）<br>`tests/unit_tests/harness/revert/test_revert_effects.py`（files）<br>`tests/unit_tests/harness/revert/test_revert_storage_and_scan.py`（files）<br>`openjiuwen/harness`（历史模块声明） | [B_20261209_0251_revert-cleanup-and-serial-tool](bugfix/harness/B_20261209_0251_revert-cleanup-and-serial-tool.md) | B | 撤销工具可与同一步其他调用并行；撤销模块的死代码与文档遗漏 | Song Haoran | [D-20261129-1937-tool-undo](designs/active/D-20261129-1937-tool-undo/design.md) |
| `harness`（历史登记映射） | `openjiuwen/harness/revert/dependencies.py`（files）<br>`openjiuwen/harness/revert/manager.py`（files）<br>`openjiuwen/harness/revert/models.py`（files）<br>`tests/unit_tests/harness/revert/test_revert_install_sources.py`（files）<br>`openjiuwen/harness`（历史模块声明） | [B_20261209_0940_revert-install-sources](bugfix/harness/B_20261209_0940_revert-install-sources.md) | B | 撤销重装旧版本时没有沿用原调用的包源 | Song Haoran | [D-20261129-1937-tool-undo](designs/active/D-20261129-1937-tool-undo/design.md) |
| `harness`（历史登记映射） | `openjiuwen/harness/revert/presentation.py`（files）<br>`openjiuwen/harness/revert/reasons.py`（files）<br>`openjiuwen/harness/revert/manager.py`（files）<br>`openjiuwen/harness/revert/dependencies.py`（files）<br>`openjiuwen/harness/revert/external.py`（files）<br>`tests/unit_tests/harness/revert/test_revert_shown_text.py`（files）<br>`openjiuwen/harness`（历史模块声明） | [B_20261209_0946_revert-action-text-in-chinese](bugfix/harness/B_20261209_0946_revert-action-text-in-chinese.md) | B | 中文撤销结果里动作说明和结果消息仍是英文 | Song Haoran | [D-20261129-1937-tool-undo](designs/active/D-20261129-1937-tool-undo/design.md) |
| `harness`（历史登记映射） | `openjiuwen/harness/revert/lock.py`（files）<br>`openjiuwen/harness/revert/manager.py`（files）<br>`openjiuwen/harness/revert/models.py`（files）<br>`openjiuwen/harness/revert/planning.py`（files）<br>`openjiuwen/harness/revert/reasons.py`（files）<br>`tests/unit_tests/harness/revert/test_revert_other_sessions.py`（files）<br>`openjiuwen/harness`（历史模块声明） | [B_20261209_0954_revert-other-session-calls](bugfix/harness/B_20261209_0954_revert-other-session-calls.md) | B | 共用工作区时另一个会话的文件被算进本次调用并被撤销删除 | Song Haoran | [D-20261129-1937-tool-undo](designs/active/D-20261129-1937-tool-undo/design.md) |
| `harness`（历史登记映射） | `openjiuwen/harness/revert/manager.py`（files）<br>`tests/unit_tests/harness/revert/test_revert_host.py`（files）<br>`tests/unit_tests/harness/revert/test_revert_files.py`（files）<br>`openjiuwen/harness`（历史模块声明） | [B_20261209_1025_revert-release-during-round](bugfix/harness/B_20261209_1025_revert-release-during-round.md) | B | 轮还在运行时拒绝旧确认单会让出工作区锁 | Song Haoran | [D-20261129-1937-tool-undo](designs/active/D-20261129-1937-tool-undo/design.md) |
| `harness`（历史登记映射） | `openjiuwen/harness/revert/manager.py`（files）<br>`openjiuwen/harness/revert/models.py`（files）<br>`openjiuwen/harness/revert/reasons.py`（files）<br>`tests/unit_tests/harness/revert/test_revert_reasons.py`（files）<br>`tests/unit_tests/harness/revert/test_revert_shown_text.py`（files）<br>`openjiuwen/harness`（历史模块声明） | [B_20261209_1029_revert-reason-list](bugfix/harness/B_20261209_1029_revert-reason-list.md) | B | 中文界面里含分号的原因没有翻译，程序输出被误译 | Song Haoran | [D-20261129-1937-tool-undo](designs/active/D-20261129-1937-tool-undo/design.md) |
| `harness`（历史登记映射） | `openjiuwen/harness/revert/dependencies.py`（files）<br>`openjiuwen/harness/revert/manager.py`（files）<br>`openjiuwen/harness/revert/models.py`（files）<br>`tests/unit_tests/harness/revert/test_revert_install_sources.py`（files）<br>`openjiuwen/harness`（历史模块声明） | [B_20261209_1037_revert-pip-sources-by-target](bugfix/harness/B_20261209_1037_revert-pip-sources-by-target.md) | B | pip 自身选项写在 install 前时包源丢失，一条命令装两个环境时包源混用 | Song Haoran | [D-20261129-1937-tool-undo](designs/active/D-20261129-1937-tool-undo/design.md) |
| `harness`（历史登记映射） | `openjiuwen/harness/revert/manager.py`（files）<br>`openjiuwen/harness/revert/planning.py`（files）<br>`openjiuwen/harness/revert/reasons.py`（files）<br>`tests/unit_tests/harness/revert/test_revert_other_sessions.py`（files）<br>`openjiuwen/harness`（历史模块声明） | [B_20261209_1044_revert-keep-other-session-files](bugfix/harness/B_20261209_1044_revert-keep-other-session-files.md) | B | 撤销父目录时仍会删掉另一个会话同时写入的文件 | Song Haoran | [D-20261129-1937-tool-undo](designs/active/D-20261129-1937-tool-undo/design.md) |
| <a id="module-core-runner"></a>`harness`（历史登记映射）<br>待映射（原声明：`openjiuwen/core/runner`）<br>待映射（原声明：`openjiuwen/core/single_agent`） | `openjiuwen/harness/deep_agent.py`（files）<br>`openjiuwen/core/runner/runner.py`（files）<br>`openjiuwen/core/session/stream/base.py`（files）<br>`openjiuwen/core/single_agent/agents/react_agent.py`（files）<br>`tests/unit_tests/harness/test_agent_stream_modes.py`（files）<br>`openjiuwen/harness`（历史模块声明）<br>`openjiuwen/core/runner`（历史模块声明）<br>`openjiuwen/core/single_agent`（历史模块声明） | [B_20261210_0038_agent-stream-mode-selection](bugfix/harness/B_20261210_0038_agent-stream-mode-selection.md) | B | Agent stream subscriptions returned unselected writer channels | wangjianyu | 无独立 D：Restores the existing native stream subscription contract. |
| <a id="module-harness-personal_context"></a>待映射（原声明：`openjiuwen/harness/personal_context`） | `openjiuwen/harness/personal_context/context_capacity.py`（files）<br>`tests/unit_tests/harness/personal_context/test_capacity_worker_recovery.py`（files）<br>`openjiuwen/harness/personal_context`（历史模块声明） | [B_20261210_1429_capacity-worker-cancellation](bugfix/harness/B_20261210_1429_capacity-worker-cancellation.md) | B | PersonalContext 容量维护须向调用方传播取消 | ShowHsiang | 无独立 D：恢复现有取消与子进程回收契约，不改变维护策略或浏览器任务时限。 |
| `harness`（历史登记映射） | `openjiuwen/harness/extension_binder.py`（files）<br>`tests/unit_tests/harness/test_extension_binder_cancellation.py`（files）<br>`openjiuwen/harness`（历史模块声明） | [B_20261211_1126_extension-hot-load-cancel-rollback](bugfix/harness/B_20261211_1126_extension-hot-load-cancel-rollback.md) | B | 插件热加载取消后回滚已绑定资源 | liangfuqi | 无独立 D：对现有 S_13 绑定/撤销契约内失败语义的小范围修复，未建立独立 D 文档。 |
| `harness`（历史登记映射） | `openjiuwen/harness/deep_agent.py`（files）<br>`openjiuwen/harness/manifest/meta_elements.py`（files）<br>`openjiuwen/harness/subagent_compose.py`（files）<br>`openjiuwen/harness/schema/config.py`（files）<br>`openjiuwen/harness/schema/deep_agent_spec.py`（files）<br>`openjiuwen/harness/rails/sys_operation_rail.py`（files）<br>`tests/unit_tests/harness/test_subagent_compose.py`（files）<br>`openjiuwen/harness`（历史模块声明） | [B_20261214_1722_subagent-hot-reload](bugfix/harness/B_20261214_1722_subagent-hot-reload.md) | B | 子智能体热重载残留旧配置、能力绑定和待登记项 | 聪 | [D-20261204-1106-subagent-catalog-extension](designs/active/D-20261204-1106-subagent-catalog-extension/design.md) |
| `harness`（历史登记映射） | `openjiuwen/harness/tools/filesystem.py`（files）<br>`tests/unit_tests/harness/tools/test_rg_binary.py`（files）<br>`openjiuwen/harness`（历史模块声明） | [B_20261215_0954_powershell-grep-rg](bugfix/harness/B_20261215_0954_powershell-grep-rg.md) | B | Windows PowerShell 下 GrepTool 调用 ripgrep 失败 | yangzequ | 无独立 D：明确的 Windows PowerShell 兼容性修复，属于现有 GrepTool 工具契约内的失败语义修正，未建立独立 D 文档。 |
| `harness`（历史登记映射） | `openjiuwen/harness/resources/builtin_rules.yaml`（files）<br>`tests/unit_tests/harness/security/test_builtin_rules.py`（files）<br>`openjiuwen/harness/security`（历史模块声明） | [B_20261216_1530_registry-regex-backtracking](bugfix/harness/B_20261216_1530_registry-regex-backtracking.md) | B | shell_registry_delete 正则嵌套量词导致指数回溯，阻塞权限判定 | liangfuqi | 无独立 D：只修正内置命令行规则的写法，不改权限三态、规则集合、严重度或判定优先级，无独立设计。 |
| `harness`（历史登记映射） | `openjiuwen/harness/skills/mount.py`（files）<br>`openjiuwen/harness/rails/skills/skill_use_rail.py`（files）<br>`tests/unit_tests/harness/test_skill_mount.py`（files）<br>`openjiuwen/harness`（历史模块声明） | [B_20261220_1349_skill-frontmatter-fences](bugfix/harness/B_20261220_1349_skill-frontmatter-fences.md) | B | 已安装的Skill在Harness校验或目录展示中丢失元数据 | yangchunwanwusheng | 无独立 D：修正Harness读取现有SKILL.md格式时的边界判断，沿用安装、校验和目录读取契约。 |
| `harness` | `openjiuwen/harness/deep_agent.py`（files）<br>`openjiuwen/harness/goal/manager.py`（files）<br>`openjiuwen/harness/schema/interaction.py`（files）<br>`tests/unit_tests/harness/goal/test_goal_start_lifecycle.py`（files） | [B_20261231_1134_goal-resume-output](bugfix/harness/B_20261231_1134_goal-resume-output.md) | B | Goal 恢复时旧输出流结束导致下一轮无人执行 | lizhiyuan | 无独立 D：按既有单读者与目标续跑契约修复竞态，无独立设计。 |
| <a id="module-observability"></a>`observability` | `openjiuwen/extensions/observability/otlp_codec.py`（files）<br>`tests/unit_tests/extensions/observability/test_import_boundary.py`（files） | [B_20261212_1248_optional-otlp-exporter](bugfix/observability/B_20261212_1248_optional-otlp-exporter.md) | B | 基础安装释放工作流会话时导入可选OTLP导出器 | yangchunwanwusheng | 无独立 D：修复可选依赖的加载时机，沿用现有编码格式和接口。 |
| <a id="module-extensions"></a>`agent-foundation/sandbox`（文档级关联） | `openjiuwen/extensions/sys_operation/sandbox/providers/aio.py`（files）<br>`tests/unit_tests/core/sys_operation/sandbox/test_aio_provider_contract.py`（files）<br>`openjiuwen/extensions`（历史模块声明） | [B_20261126_2140_aio-provider-contract](bugfix/openjiuwen/B_20261126_2140_aio-provider-contract.md) | B | AIO sandbox provider 忽略 overwrite 与 cwd 契约并用 chunk_size 截断读取 | linghb | 无独立 D：对 AIO provider 与兄弟 provider 契约对齐的修复,不改变公共接口,无需独立设计。 |
| `agent-foundation/sandbox`（文档级关联） | `openjiuwen/extensions/sys_operation/sandbox/providers/jiuwenbox.py`（files）<br>`tests/unit_tests/extensions/sys_operation/sandbox/test_jiuwenbox_kill_process_group.py`（files）<br>`openjiuwen/extensions`（历史模块声明） | [B_20261126_2165_jiuwenbox-windows-killpg](bugfix/openjiuwen/B_20261126_2165_jiuwenbox-windows-killpg.md) | B | jiuwenbox 本地超时清理在 Windows 上因 AttributeError 失效留下孤儿进程 | linghb | 无独立 D：单点异常类型修正,不改变任何契约,无需独立设计。 |
| <a id="module-core-foundation-llm-model_clients"></a><a id="module-harness-moa"></a>`agent-foundation/llm`（历史登记映射）<br>`single-agent`（文档级关联）<br>`harness`（历史登记映射） | `openjiuwen/core/foundation/llm/model_clients/anthropic_model_client.py`（files）<br>`openjiuwen/core/single_agent/agents/react_agent.py`（files）<br>`openjiuwen/harness/moa/proposal.py`（files）<br>`tests/unit_tests/core/foundation/llm/test_anthropic_model_client.py`（files）<br>`tests/unit_tests/agent/react_agent/test_react_agent_provider_error.py`（files）<br>`tests/unit_tests/agent/react_agent/test_react_agent_streaming.py`（files）<br>`tests/unit_tests/core/foundation/llm/test_reasoning_resolver.py`（files）<br>`tests/unit_tests/harness/moa/test_moa_proposal.py`（files）<br>`core/foundation/llm/model_clients`（历史模块声明）<br>`core/single_agent`（历史模块声明）<br>`harness/moa`（历史模块声明） | [B_20261117_1727_anthropic-output-limit-errors](bugfix/openjiuwen/core/B_20261117_1727_anthropic-output-limit-errors.md) | B | 模型输出上限截断可见错误修复 | lizhiyuan | 无独立 D：用户在本轮会话确认的 Anthropic 输出上限错误处理范围，未形成独立设计文档。 |
| `agent-foundation/runner-callback`（文档级关联） | `openjiuwen/core/runner/callback/framework.py`（files）<br>`tests/unit_tests/core/runner/callback/test_framework_triggers.py`（files）<br>`core/runner/callback`（历史模块声明） | [B_20261127_2030_trigger-parallel-session-injection](bugfix/openjiuwen/core/B_20261127_2030_trigger-parallel-session-injection.md) | B | trigger_parallel 回调会话注入串用修复 | zhangzj | 无独立 D：对既有 AsyncCallbackFramework 契约的小范围实现缺陷修复，未形成独立设计文档。 |
| `harness`（历史登记映射） | `openjiuwen/harness/rails/progressive_tool_rail.py`（files）<br>`tests/unit_tests/harness/test_progressive_tool_rail.py`（files）<br>`openjiuwen/harness/rails`（历史模块声明） | [B_20261201_1604_progressive-tool-rejection-state](bugfix/openjiuwen/harness/rails/B_20261201_1604_progressive-tool-rejection-state.md) | B | 渐进式工具拒绝结果显式报告失败 | ToNy_St4rk | 无独立 D：依据 jiuwenswarm Issue 7320 修复既有拒绝结果契约，无独立设计。 |
| `observability`（历史登记映射）<br>`harness`<br>`agent-teams`（历史登记映射） | `openjiuwen/extensions/observability/span_context.py`（files）<br>`openjiuwen/extensions/observability/trajectory_events.py`（files）<br>`openjiuwen/extensions/observability/runtime.py`（files）<br>`openjiuwen/harness/observability/run_span.py`（files）<br>`openjiuwen/harness_providers/trajectory.py`（files）<br>`openjiuwen/agent_teams/runtime/manager.py`（files）<br>`openjiuwen/core/controller/modules/task_scheduler.py`（files）<br>`tests/unit_tests/core/controller/test_task_scheduler_race.py`（files）<br>`extensions/observability`（历史模块声明）<br>`agent_teams`（历史模块声明） | [B_20261214_2030_trajectory_window_reclamation](bugfix/openjiuwen/observability/B_20261214_2030_trajectory_window_reclamation.md) | B | #2691 轨迹窗口驻留与续聊恢复 | zhanglongmin | 无独立 D：本文记录 Core 轨迹窗口回收、续聊协议、OTel 导出过滤和待验证项。 |
| <a id="module-symphony-shared-fingerprint"></a>`symphony`（文档级关联） | `openjiuwen/symphony/shared/fingerprint/scanner.py`（files）<br>`tests/unit_tests/symphony/test_scanner.py`（files）<br>`openjiuwen/symphony/shared/fingerprint`（历史模块声明） | [B_20261109_1721_symphony-hidden-skill-scan](bugfix/openjiuwen/symphony/B_20261109_1721_symphony-hidden-skill-scan.md) | B | Symphony 忽略技能归档和隐藏资产 | lin-xiaoyu | 无独立 D：技能文件夹扫描的局部修复。 |
| `symphony`（文档级关联） | `openjiuwen/symphony/inventory.py`（files）<br>`openjiuwen/symphony/observation/service.py`（files）<br>`tests/unit_tests/symphony/test_runtime_config_integration.py`（files）<br>`openjiuwen/symphony`（历史模块声明） | [B_20261202_1123_symphony-first-graph-binding](bugfix/openjiuwen/symphony/B_20261202_1123_symphony-first-graph-binding.md) | B | 首次技能图谱构建前的目录绑定 | lin-xiaoyu | 无独立 D：修复首次绑定前读取图谱快照的文件副作用，并兼容旧版本留下的目录。 |
| <a id="module-session"></a>`agent-foundation/session` | `openjiuwen/core/session/checkpointer/persistence.py`（files）<br>`openjiuwen/core/session/checkpointer/step_storage.py`（files）<br>`tests/unit_tests/harness/goal/test_goal_manager.py`（files）<br>`tests/unit_tests/core/session/checkpointer/test_persistence_step_checkpoint.py`（files）<br>`openjiuwen/core/single_agent/agents/react_agent.py`（files）<br>`tests/unit_tests/core/single_agent/agents/test_react_agent_step_resume.py`（files） | [B_20261215_2040_active-step-state-commit](bugfix/session/B_20261215_2040_active-step-state-commit.md) | B | 活跃步骤期间目标用量的持久化 | alan_cheng | 无独立 D：恢复 Session.commit 的既有状态持久化承诺，复用现有 step 格式，无新增公开 API。 |
| <a id="module-tooling"></a>`agent-foundation/tooling` | `openjiuwen/core/common/utils/schema_utils.py`（files）<br>`tests/unit_tests/core/common/utils/test_schema_utils.py`（files）<br>`tests/unit_tests/core/component/test_tool_comp.py`（files） | [B_20261212_1414_preserve-empty-tool-inputs](bugfix/tooling/B_20261212_1414_preserve-empty-tool-inputs.md) | B | 工具参数过滤None时丢失显式空容器 | yangchunwanwusheng | 无独立 D：依照现有参数校验契约修复显式空容器丢失，保留过滤None后的折叠语义。 |
| `agent-foundation/tooling` | `openjiuwen/core/foundation/tool/service_api/restful_api.py`（files）<br>`tests/unit_tests/core/foundation/tool/test_restfulapi.py`（files） | [B_20261216_1914_rest-pydantic-parameters](bugfix/tooling/B_20261216_1914_rest-pydantic-parameters.md) | B | RestfulApiCard忽略Pydantic模型中的参数位置 | yangchunwanwusheng | 无独立 D：恢复RestfulApiCard已有的模型类输入支持，保留原有路径校验和请求参数校验。 |
| `agent-foundation/tooling` | `openjiuwen/core/foundation/tool/service_api/restful_api.py`（files）<br>`tests/unit_tests/core/foundation/tool/test_restfulapi.py`（files） | [B_20261218_1048_rest-parameter-aliases](bugfix/tooling/B_20261218_1048_rest-parameter-aliases.md) | B | RestfulApi按输入参数名查找序列化结果时丢失或交换字段值 | yangchunwanwusheng | 无独立 D：保持现有REST输入参数约定和模型校验，按输入Schema中的字段名分派已序列化的值。 |
| <a id="module-workflow"></a>`workflow` | `openjiuwen/core/graph/pregel/task.py`（files）<br>`openjiuwen/core/graph/pregel/engine.py`（files）<br>`openjiuwen/core/graph/graph.py`（files）<br>`tests/unit_tests/core/graph/test_task.py`（files）<br>`tests/unit_tests/core/graph/test_pregel.py`（files） | [B_20261218_1133_pregel-node-cancellation](bugfix/workflow/B_20261218_1133_pregel-node-cancellation.md) | B | Pregel节点取消后并行任务继续运行且无法恢复 | yangchunwanwusheng | 无独立 D：沿用图执行器的失败收尾与检查点恢复机制，区分节点取消和调用方取消整张图。 |
| `harness` | —（未声明） | [D-20261129-1937-tool-undo](designs/active/D-20261129-1937-tool-undo/design.md) | D | 工具操作撤销清单设计方案 | Song Haoran | — |
| <a id="module-core-events"></a><a id="module-jiuwenswarm-server-runtime"></a><a id="module-jiuwenswarm-agents-swarm"></a>待映射（原声明：`core/events`）<br>待映射（原声明：`core/extension`）<br>`harness`<br>待映射（原声明：`jiuwenswarm/server/runtime`）<br>待映射（原声明：`jiuwenswarm/agents/swarm`） | `core/events`（历史模块声明）<br>`core/extension`（历史模块声明）<br>`jiuwenswarm/server/runtime`（历史模块声明）<br>`jiuwenswarm/agents/swarm`（历史模块声明） | [D-20261204-1106-subagent-catalog-extension](designs/active/D-20261204-1106-subagent-catalog-extension/design.md) | D | 扩展包增删 SubAgent 的事件扩展方案 | 聪 | — |
| `symphony` | `openjiuwen/symphony/graph_engine.py`（files）<br>`openjiuwen/symphony/orchestration/contracts.py`（files）<br>`openjiuwen/symphony/orchestration/routing.py`（files）<br>`openjiuwen/symphony/orchestration/service.py`（files） | [D-20261221-1454-compose-experience](designs/active/D-20261221-1454-compose-experience/design.md) | D | Symphony 编排经验统一路由 | lin-xiaoyu | — |
| `agent-teams/swarmflow`（历史登记映射） | `agent_teams/workflow`（历史模块声明） | [SDD-0014](designs/active/D_20260817_swarmflow-session-fork/design.md) | D | SwarmFlow 有状态会话 fork（agent_session 上下文继承） | @sodawlh | — |
| `agent-teams`（历史登记映射）<br>`harness`（文档级关联）<br>`external-harness`（文档级关联） | `agent_teams`（历史模块声明）<br>`harness_providers`（历史模块声明） | [D-20261110-1839-leader-external-harness](designs/active/D_20261110_1839_leader-external-harness/design.md) | D | Leader 三方 Harness 插拔设计方案 | alan_cheng | — |
| `agent-teams`（历史登记映射）<br>`harness` | `agent_teams`（历史模块声明） | [D-20261110-1903-team-goal-mode](designs/active/D_20261110_1903_team-goal-mode/design.md) | D | Team Leader 与成员 Goal 模式设计方案 | alan_cheng | — |
| <a id="module-agent_evolving-trajectory"></a>`agent-foundation/llm`（历史登记映射）<br>`observability`（历史登记映射）<br>`harness`<br>`agent-evolving`（历史登记映射） | `core/foundation/llm`（历史模块声明）<br>`extensions/observability`（历史模块声明）<br>`agent_evolving/trajectory`（历史模块声明） | [D-20261112-1120-goal-assessment-isolation](designs/active/D_20261112_1120_goal-assessment-isolation/design.md) | D | Goal 独立评估的轨迹与执行上下文隔离 | alan_cheng | — |
| `agent-teams`（历史登记映射） | `agent_teams`（历史模块声明） | [D-20261125-1414-team-stopped-approval-recovery](designs/active/D_20261125_1414_team-stopped-approval-recovery/design.md) | D | 恢复阻塞持久化团队完成的审批邮箱 | MaxMadMax | — |
| `agent-foundation/events`（文档级关联）<br>`agent-foundation/session`（历史登记映射）<br>`single-agent`（文档级关联）<br>`harness`<br>`agent-teams`（历史登记映射） | `core/events`（历史模块声明）<br>`core/session`（历史模块声明）<br>`core/single_agent`（历史模块声明）<br>`agent_teams`（历史模块声明） | [D-20261125-1725-team-prompt-event-identity](designs/active/D_20261125_1725_team-prompt-event-identity/design.md) | D | Team 子 Agent Prompt 事件与复合身份恢复设计方案 | yangzequ | — |
| `agent-teams`（历史登记映射） | `agent_teams`（历史模块声明） | [D-20261126-1704-team-lifecycle-boundaries](designs/active/D_20261126_1704_team-lifecycle-boundaries/design.md) | D | 收敛通知关闭与审批恢复接管边界 | MaxMadMax | — |
| <a id="module-harness_protocol"></a>`agent-foundation/llm`（历史登记映射）<br>待映射（原声明：`core/single_agent`）<br>`agent-foundation/context-engine`（历史登记映射）<br>`agent-foundation/session`（历史登记映射）<br>`harness`<br>待映射（原声明：`harness_protocol`）<br>待映射（原声明：`harness_providers`） | `core/foundation/llm`（历史模块声明）<br>`core/single_agent`（历史模块声明）<br>`core/context_engine`（历史模块声明）<br>`core/session`（历史模块声明）<br>`harness_protocol`（历史模块声明）<br>`harness_providers`（历史模块声明） | [D-20261127-1102-responses-native-support](designs/active/D_20261127_1102_responses-native-support/design.md) | D | Native Responses API support in agent-core (issue 2898) | AlbertYulius | — |
| <a id="module-llm"></a>`agent-foundation/llm` | `openjiuwen/core/foundation/llm/reasoning.py`（files） | [D-20261229-1821-chat-effort-templates](designs/active/D_20261229_1821_chat-effort-templates/design.md) | D | 自定义 Chat Completions 推理参数模板 | lizhiyuan | — |
| `agent-teams/swarmflow`（历史登记映射） | `agent_teams/workflow`（历史模块声明） | [SDD-0003](designs/archive/D_20260608_swarmflow-interruption-recovery-and-durable-state/design.md) | D | SwarmFlow 中断恢复与崩溃可恢复状态持久化 | @alan_cheng | — |
| `agent-teams/swarmflow`（历史登记映射） | `agent_teams/workflow`（历史模块声明） | [SDD-0002](designs/archive/D_20260608_swarmflow-stateful-sessions-and-human/design.md) | D | SwarmFlow 有状态会话与人机交互编排 | @alan_cheng | — |
| `agent-teams/swarmflow`（历史登记映射） | `agent_teams/workflow`（历史模块声明） | [SDD-0004](designs/archive/D_20260616_swarmflow-nested-workflow-and-hardening/design.md) | D | SwarmFlow 嵌套工作流调用与执行加固 | @alan_cheng | — |
| `harness` | —（未声明） | [SDD-0006](designs/archive/D_20260622_native-harness-async-tool-control-and-spill/design.md) | D | 原生 Harness 异步工具管控框架与磁盘溢写 | @alan_cheng | — |
| `agent-teams/swarmflow`（历史登记映射） | `agent_teams/workflow`（历史模块声明） | [SDD-0008](designs/archive/D_20260622_swarmflow-concurrency-governor/design.md) | D | Swarmflow 并发治理模块（ConcurrencyGovernor） | @chenchunzhou | — |
| `agent-teams/swarmflow`（历史登记映射） | `agent_teams/workflow`（历史模块声明） | [SDD-0005](designs/archive/D_20260622_swarmflow-script-enhancement-and-cc-alignment/design.md) | D | SwarmFlow 脚本定义增强与 Claude Code 工具对齐 | @alan_cheng | — |
| `agent-teams/swarmflow`（历史登记映射） | `agent_teams/workflow`（历史模块声明） | [SDD-0007](designs/archive/D_20260623_swarmflow-worker-decouple-from-team-db/design.md) | D | SwarmFlow Worker 去团队成员化与会话存储解耦 | @alan_cheng | — |
| `agent-teams`（历史登记映射） | `agent_teams`（历史模块声明） | [SDD-0011](designs/archive/D_20260812_evolvable-team-workspace/design.md) | D | 可演进 Team 工作区 | @xiajing | — |
| `agent-teams/swarmflow`（历史登记映射） | `agent_teams/workflow`（历史模块声明） | [SDD-0013](designs/archive/D_20260815_swarmflow-runtime-control-intents/design.md) | D | Swarmflow 运行态控制意图（Early-Return / Pause-Resume / Stop） | @chenchunzhou | — |
| `agent-teams`（历史登记映射） | `agent_teams`（历史模块声明） | [SDD-0016](designs/archive/D_20260821_third-party-agent-reliability/design.md) | D | 三方 Agent 可靠性设计 | @zhanglongmin | — |
| `agent-teams/swarmflow`（历史登记映射）<br>`agent-teams`（历史登记映射） | `agent_teams/workflow`（历史模块声明）<br>`agent_teams`（历史模块声明） | [SDD-0018](designs/archive/D_20260905_swarmflow-team-runtime-binding/design.md) | D | Swarmflow 启停与 Team 生命周期联动（小飞机控灯 / 恢复裁决 / 冷启动续跑） | @chenchunzhou | — |
| `agent-teams/swarmflow`（历史登记映射） | `agent_teams/workflow`（历史模块声明） | [SDD-0027](designs/archive/D_20260916_swarmflow-per-run-journal-wal-split/design.md) | D | Swarmflow Journal/WAL 按 run 拆分与 WAL 日志化治理 | @xiajing | — |
| `harness/persistent-agent` | `openjiuwen/harness/persistent_agent`（历史模块声明） | [D-20261106-1641-persistent-agent-execution-and-context](designs/archive/D_20261106_1641_persistent-agent-execution-context/design.md) | D | Persistent Agent 上下文、窗口与会话历史 | henry hu | — |
| `harness/persistent-agent` | `openjiuwen/harness/persistent_agent`（历史模块声明） | [D-20261106-1713-persistent-agent-construction-and-isolation](designs/archive/D_20261106_1713_persistent-agent-construction-and-isolation/design.md) | D | Persistent Agent 构造、协议与调用隔离 | henry hu | — |
| `harness/persistent-agent` | `openjiuwen/harness/persistent_agent`（历史模块声明） | [D-20261106-1713-persistent-agent-execution-and-confirmation](designs/archive/D_20261106_1713_persistent-agent-execution-and-confirmation/design.md) | D | Persistent Agent 执行入口与原生确认恢复 | henry hu | — |
| `harness/persistent-agent` | `openjiuwen/harness/persistent_agent`（历史模块声明） | [D-20261106-1713-persistent-agent-execution-log-and-continuation](designs/archive/D_20261106_1713_persistent-agent-execution-log-and-resume/design.md) | D | Persistent Agent 执行日志与续做 | henry hu | — |
| `harness/persistent-agent` | `openjiuwen/harness/persistent_agent`（历史模块声明） | [D-20261106-1713-persistent-agent-group-participation](designs/archive/D_20261106_1713_persistent-agent-group-participation/design.md) | D | Persistent Agent 群消息参与判断 | henry hu | — |
| `harness/persistent-agent` | `openjiuwen/harness/persistent_agent`（历史模块声明） | [D-20261106-1713-persistent-agent-group-history-and-sharing](designs/archive/D_20261106_1713_persistent-agent-group-search-and-share/design.md) | D | Persistent Agent 群历史检索与分享确认 | henry hu | — |
| `harness/persistent-agent` | `openjiuwen/harness/persistent_agent`（历史模块声明） | [D-20261106-1713-persistent-agent-output-and-file-handoff](designs/archive/D_20261106_1713_persistent-agent-result-handoff/design.md) | D | Persistent Agent 结果与文件交接 | henry hu | — |
| `harness/persistent-agent` | `openjiuwen/harness/persistent_agent`（历史模块声明） | [D-20261106-1713-persistent-agent-workspace-and-tool-effects](designs/archive/D_20261106_1713_persistent-agent-workspace-and-tool-effects/design.md) | D | Persistent Agent 工作空间访问与工具副作用 | henry hu | — |
| <a id="module-browser-automation"></a>`harness/browser-automation` | —（未声明） | [D-20261109-1247-execution-and-recovery](designs/archive/D_20261109_1247_browser-execution-and-recovery/design.md) | D | 浏览器执行与恢复 | henry hu | — |
| `agent-teams` | —（未声明） | [D-20261109-1431-external-harness-members](designs/archive/D_20261109_1431_external-harness-members/design.md) | D | Team 外部 Harness 成员接入 | henry hu | — |
| <a id="module-external-harness"></a>`harness`<br>`external-harness` | `harness`（历史模块声明） | [D-20261109-1431-protocol-and-providers](designs/archive/D_20261109_1431_harness-protocol-and-providers/design.md) | D | Harness 协议与 Provider 扩展 | henry hu | — |
| `agent-teams`<br>`harness` | `agent-teams`（历史模块声明） | [D-20261109-1431-native-harness-runtime](designs/archive/D_20261109_1431_native-harness-runtime/design.md) | D | NativeHarness 执行与恢复 | henry hu | — |
| `agent-teams` | —（未声明） | [D-20261109-1458-hitt-human-members](designs/archive/D_20261109_1458_hitt-human-members/design.md) | D | HITT 人类成员与交互 | henry hu | — |
| `agent-teams` | —（未声明） | [D-20261109-1544-subtask-resume](designs/archive/D_20261109_1544_subtask-resume/design.md) | D | 调度成员子任务与父任务恢复 | henry hu | — |
| `agent-teams` | —（未声明） | [D-20261109-1609-member-fork](designs/archive/D_20261109_1609_member-fork/design.md) | D | Team 成员 Fork 与上下文继承 | henry hu | — |
| `agent-teams` | —（未声明） | [D-20261109-1717-autonomous-task-board](designs/archive/D_20261109_1717_autonomous-task-board/design.md) | D | 自主模式任务板与唤醒 | henry hu | — |
| `agent-teams` | —（未声明） | [D-20261109-1735-org-task-summary](designs/archive/D_20261109_1735_org-task-summary/design.md) | D | 跨团队任务协作与汇总 | henry hu | — |
| `agent-teams` | —（未声明） | [D-20261109-2238-idle-completion](designs/archive/D_20261109_2238_idle-completion/design.md) | D | Team 空闲、完成与自动暂停 | henry hu | — |
| `agent-teams` | —（未声明） | [D-20261109-2248-runtime-lifecycle](designs/archive/D_20261109_2248_runtime-lifecycle/design.md) | D | Team 运行会话与生命周期 | henry hu | — |
| `agent-teams` | —（未声明） | [D-20261109-2306-member-stream](designs/archive/D_20261109_2306_member-stream/design.md) | D | Team 成员流与诊断日志 | henry hu | — |
| `agent-teams` | —（未声明） | [D-20261109-2328-message-delivery](designs/archive/D_20261109_2328_message-delivery/design.md) | D | Team 消息投递契约 | henry hu | — |
| `agent-teams` | —（未声明） | [D-20261109-2345-member-startup](designs/archive/D_20261109_2345_member-startup/design.md) | D | Team 成员登记与启动 | henry hu | — |
| `agent-teams` | —（未声明） | [D-20261110-0005-member-context](designs/archive/D_20261110_0005_member-context/design.md) | D | Team 成员身份与上下文投递 | henry hu | — |
| `agent-teams` | —（未声明） | [D-20261110-0034-inbound-rendering](designs/archive/D_20261110_0034_inbound-rendering/design.md) | D | Team 入站消息渲染与时间语义 | henry hu | — |
| `agent-teams` | —（未声明） | [D-20261110-0110-input-batching](designs/archive/D_20261110_0110_input-batching/design.md) | D | Team 输入批次与消费配额 | henry hu | — |
| `agent-teams` | —（未声明） | [D-20261110-0131-member-reliability](designs/archive/D_20261110_0131_member-reliability/design.md) | D | Team 成员行为异常检测与处置 | henry hu | — |
| `agent-teams` | —（未声明） | [D-20261110-0327-bridge-relay](designs/archive/D_20261110_0327_bridge-relay/design.md) | D | Team Bridge 成员与远端文本中继 | henry hu | — |
| `agent-teams` | —（未声明） | [D-20261110-0327-external-direct-access](designs/archive/D_20261110_0327_external-direct-access/design.md) | D | Team 外部直连接入 | henry hu | — |
| `agent-teams`<br>`agent-evolving`<br>`harness` | —（未声明） | [D-20261110-0548-review-feedback-evolution](designs/archive/D_20261110_0548_review-feedback-evolution/design.md) | D | Team 审核反馈与 Skill 演进 | henry hu | — |
| `agent-teams` | —（未声明） | [D-20261110-0548-skill-visibility](designs/archive/D_20261110_0548_skill-visibility/design.md) | D | Team Skill 单库与可见性 | henry hu | — |
| `agent-teams` | —（未声明） | [D-20261110-2146-tiny-agent](designs/archive/D_20261110_2146_tiny-agent/design.md) | D | Team Tiny Agent 执行与生命周期 | henry hu | — |
| `agent-teams` | —（未声明） | [D-20261111-1704-member-execution-boundaries](designs/archive/D_20261111_1704_member-execution-boundaries/design.md) | D | Team 成员权限与执行隔离 | henry hu | — |
| `agent-teams` | —（未声明） | [D-20261111-1704-plan-and-approval](designs/archive/D_20261111_1704_plan-and-approval/design.md) | D | Team 计划与成员审批 | henry hu | — |
| <a id="module-swarmflow"></a>`agent-teams/swarmflow` | —（未声明） | [D-20261111-1704-progress-events](designs/archive/D_20261111_1704_progress-events/design.md) | D | SwarmFlow 验证与 Fork 进度事件 | henry hu | — |
| <a id="module-ttse"></a>`harness`<br>`agent-evolving/ttse` | —（未声明） | [D-20261111-1704-ttse-plugin-lifecycle](designs/archive/D_20261111_1704_ttse-plugin-lifecycle/design.md) | D | TTSE 文件 Rail 装配与关闭 | henry hu | — |
| `agent-foundation/llm`<br>`agent-teams`<br>`observability`<br>`harness` | —（未声明） | [D-20261111-1708-routed-model-identity](designs/archive/D_20261111_1708_routed-model-identity/design.md) | D | 模型组实际路由模型标识 | henry hu | — |
| `agent-teams` | —（未声明） | [D-20261111-1712-tool-assembly-and-policy](designs/archive/D_20261111_1712_tool-assembly-and-policy/design.md) | D | Team 工具装配与准则披露 | henry hu | — |
| `agent-teams` | `openjiuwen/agent_teams/agent/agent_configurator.py`（files）<br>`openjiuwen/agent_teams/team_workspace/rails.py`（files）<br>`openjiuwen/agent_teams/team_context.py`（files）<br>`openjiuwen/agent_teams/spawn/external_cli_spawn.py`（files）<br>`openjiuwen/harness/schema/build_context.py`（files）<br>`openjiuwen/harness/deep_agent.py`（files）<br>`openjiuwen/agent_teams/worktree/lifecycle.py`（files）<br>`openjiuwen/agent_teams/rails/team_permission_rail.py`（files）<br>`openjiuwen/agent_teams/security/narrowing.py`（files）<br>`openjiuwen/agent_teams/tools/tool_member.py`（files）<br>`openjiuwen/agent_teams/tools/team.py`（files）<br>`openjiuwen/agent_teams/agent/coordination/handlers/message.py`（files） | [D-20261113-0907-member-paths-and-deliverables](designs/archive/D_20261113_0907_member-paths-and-deliverables/design.md) | D | Team 成员执行环境与交付 | henry hu | — |
| `harness` | `openjiuwen/harness/tools/web`（files）<br>`openjiuwen/harness/deep_agent.py`（files） | [D-20261113-0907-web-search-dispatch](designs/archive/D_20261113_0907_web-search-dispatch/design.md) | D | Harness Web 检索配置与派发 | henry hu | — |
| `harness` | `openjiuwen/harness/schema/deep_agent_spec.py`（files）<br>`openjiuwen/harness/factory.py`（files）<br>`openjiuwen/agent_teams/harness/native_harness.py`（files）<br>`openjiuwen/harness/cli/agent/factory.py`（files）<br>`openjiuwen/harness/rails/memory/jiuwen_memory_rail.py`（files） | [D-20261113-0933-agent-assembly](designs/archive/D_20261113_0933_agent-assembly/design.md) | D | Harness 声明式装配与可选 Rail | henry hu | — |
| `harness/browser-automation` | `openjiuwen/harness/tools/browser_move/playwright_runtime/model_usage.py`（files）<br>`openjiuwen/harness/tools/browser_move/playwright_runtime/status_logging.py`（files） | [D-20261113-0933-model-usage](designs/archive/D_20261113_0933_browser-model-usage/design.md) | D | 浏览器模型用量计量 | henry hu | — |
| `harness` | `openjiuwen/core/single_agent/agents/react_agent.py`（files）<br>`openjiuwen/harness/task_loop/task_loop_event_handler.py`（files）<br>`openjiuwen/agent_teams/harness/native_harness.py`（files）<br>`openjiuwen/harness/deep_agent.py`（files）<br>`openjiuwen/harness/tools/subagent/task_tool.py`（files） | [D-20261113-0933-deep-agent-completion](designs/archive/D_20261113_0933_deep-agent-completion/design.md) | D | DeepAgent 执行收尾与结果交付 | henry hu | — |
| <a id="module-subagents"></a>`harness/subagents` | `openjiuwen/harness/tools/subagent/task_tool.py`（files）<br>`openjiuwen/harness/subagents/cua_agent.py`（files）<br>`openjiuwen/harness/tools/cua/desktop_tools.py`（files）<br>`openjiuwen/harness/tools/cua/rails.py`（files）<br>`openjiuwen/harness/security/permission_engine/core.py`（files） | [D-20261113-0933-desktop-delegation](designs/archive/D_20261113_0933_desktop-delegation/design.md) | D | Harness 桌面委派与续跑 | henry hu | — |
| `agent-teams` | `openjiuwen/agent_teams/monitor/team_monitor.py`（files）<br>`openjiuwen/agent_teams/runtime/manager.py`（files）<br>`openjiuwen/agent_teams/monitor/models.py`（files）<br>`openjiuwen/agent_teams/message_template.py`（files） | [D-20261113-0933-monitor-message-view](designs/archive/D_20261113_0933_monitor-message-view/design.md) | D | Team Monitor 消息可见性与查询投影 | henry hu | — |
| `agent-teams/swarmflow` | `openjiuwen/agent_teams/workflow/tool_swarmflow.py`（files）<br>`openjiuwen/agent_teams/workflow/runner.py`（files）<br>`openjiuwen/agent_teams/workflow/backends/team_worker_backend.py`（files）<br>`openjiuwen/agent_teams/workflow/backends/expert_specs.py`（files）<br>`openjiuwen/agent_teams/workflow/backends/avatar_session_backend.py`（files）<br>`openjiuwen/agent_teams/workflow/engine/journal.py`（files）<br>`openjiuwen/agent_teams/harness/team_harness.py`（files）<br>`openjiuwen/agent_teams/harness/async_tools.py`（files）<br>`openjiuwen/agent_teams/workflow/worktree.py`（files）<br>`openjiuwen/agent_teams/workspace_layout.py`（files）<br>`openjiuwen/core/session/agent_team.py`（files）<br>`openjiuwen/agent_teams/workflow/engine/primitives.py`（files）<br>`openjiuwen/agent_teams/workflow/engine/progress.py`（files）<br>`openjiuwen/agent_teams/schema/events.py`（files） | [D-20261113-0933-orchestration-and-worker](designs/archive/D_20261113_0933_orchestration-and-worker/design.md) | D | SwarmFlow 编排与单次 Worker 执行 | henry hu | — |
| `agent-teams` | `openjiuwen/agent_teams/tools/task_manager.py`（files）<br>`openjiuwen/agent_teams/tools/database/task_dao.py`（files）<br>`openjiuwen/agent_teams/tools/tool_task.py`（files）<br>`openjiuwen/agent_teams/team_context.py`（files）<br>`openjiuwen/agent_teams/agent/scheduling/scheduler.py`（files） | [D-20261113-0933-task-revision](designs/archive/D_20261113_0933_task-revision/design.md) | D | Team 任务修订与过期复核 | henry hu | — |
| `harness` | `openjiuwen/harness/tools/tool_discovery/bm25.py`（files）<br>`openjiuwen/harness/rails/progressive_tool_rail.py`（files）<br>`openjiuwen/core/foundation/tool/base.py`（files）<br>`openjiuwen/core/single_agent/ability_manager.py`（files）<br>`openjiuwen/harness/tools/tool_discovery/tool_call.py`（files）<br>`openjiuwen/harness/cli/rails/tool_tracker.py`（files） | [D-20261113-0933-tool-discovery-and-results](designs/archive/D_20261113_0933_tool-discovery-and-results/design.md) | D | Harness 工具发现与模型侧结果 | henry hu | — |
| `agent-evolving/ttse` | `openjiuwen/agent_evolving/ttse/stores.py`（files）<br>`openjiuwen/agent_evolving/ttse/config.py`（files）<br>`openjiuwen/agent_evolving/ttse/render.py`（files）<br>`openjiuwen/agent_evolving/ttse/consult.py`（files）<br>`openjiuwen/harness/rails/evolution/ttse_rail.py`（files） | [D-20261113-0933-experience-bank](designs/archive/D_20261113_0933_ttse-experience-bank/design.md) | D | TTSE 经验库写入与按需检索 | henry hu | — |
| `agent-teams`（历史登记映射） | `agent_teams`（历史模块声明） | [D-20261125-1052-team-reliability-harness-events](designs/archive/D_20261125_1052_team-reliability-harness-events/design.md) | D | Team 可靠性检测器与成员 Harness 创建扩展事件 | zhanglongmin | — |
| <a id="module-agent_teams-extensions"></a>`agent-teams`（历史登记映射） | `agent_teams/extensions`（历史模块声明） | [D-20261125-1951-team-extension-mechanism](designs/archive/D_20261125_1951_team-extension-mechanism/design.md) | D | Team 扩展机制设计（事件 + Ops + 成员接入） | zhanglongmin | — |
| <a id="module-unclassified"></a>`agent-teams`（文档级关联） | —（未声明） | [swarmchat_design](designs/archive/SSD-0012-swarmchat-design/swarmchat_design.md) | D | 群聊设计 | 待确认 | — |
| 不适用（辅助/治理范围） | —（未声明） | [SDD-0001](designs/proposals/D_20260615_sample-design/design.md) | D | 示例设计文档（脚手架自带，可删除） | @your-handle | — |
| `agent-teams/swarmflow`（历史登记映射） | `agent_teams/workflow`（历史模块声明） | [SDD-0012](designs/proposals/D_20260814_swarmflow-dual-layer-budget/design.md) | D | Swarmflow 双层 Budget（workflow 级 + session 级）撞顶逻辑 | @wangcan103 | — |
| `agent-teams`（历史登记映射） | `agent_teams`（历史模块声明） | [SDD-0015](designs/proposals/D_20260820_agent-team-scheduled-dispatch/design.md) | D | AgentTeam 调度模式：任务图驱动的低通信协同与验证闭环 | @alan_cheng | — |
| `agent-teams/swarmflow`（历史登记映射） | `agent_teams/workflow`（历史模块声明） | [SDD-0017](designs/proposals/D_20260826_swarmflow-verify-primitive/design.md) | D | Swarmflow 验证原语 verify()：把任务验收机制抽象为可脚本调用的原语 | @sodawlh | — |
| `agent-teams/swarmflow`（历史登记映射） | `agent_teams/workflow`（历史模块声明） | [SDD-0020](designs/proposals/D_20260914_swarmflow-operator-options/design.md) | D | Swarmflow 算子 options 参数治理（model 前置校验 + timeout 可观测性） | @wangcan103 | — |
| `agent-teams`（历史登记映射） | `agent_teams`（历史模块声明） | [SDD-0019](designs/proposals/D_20260914_team-model-group/design.md) | D | Team 模式模型组接入与成员模型分配 | @<huanghao> | — |
| `observability`（历史登记映射） | `extensions/observability`（历史模块声明） | [SDD-0023](designs/proposals/D_20260915_trajectory-export-langfuse-otel/design.md) | D | 轨迹导出：Langfuse 适配与 OTel 兼容平台上报（含文件 WAL 与离线导入） | @alan_cheng | — |
| `observability`（历史登记映射）<br>`harness`<br>`agent-teams`（历史登记映射） | `extensions/observability`（历史模块声明）<br>`agent_teams`（历史模块声明） | [SDD-0022](designs/proposals/D_20260915_trajectory-observability-framework/design.md) | D | 轨迹观测框架：基于 OTel GenAI 语义约定的 Harness 与 Team 轨迹采集和处理 | @alan_cheng | — |
| <a id="module-agent_evolving"></a>`agent-evolving`（历史登记映射）<br>`harness` | `agent_evolving`（历史模块声明） | [SDD-0024](designs/proposals/D_20260915_trajectory-projection-evolution-rl/design.md) | D | 轨迹投影：把 OTel 标准轨迹投影为自演进与在线 AgentRL 输入 | @alan_cheng | — |
| `agent-teams/swarmflow`（历史登记映射） | `agent_teams/workflow`（历史模块声明） | [SDD-0021](designs/proposals/D_20260918_swarmflow-toolsearch-and-thirdparty-agent/design.md) | D | Swarmflow 渐进式工具暴露开关与三方 Agent 接入（tool_search + agent_type） | @chenchunzhou | — |
| `agent-teams/swarmflow`（历史登记映射）<br>`agent-teams`（历史登记映射） | `agent_teams/workflow`（历史模块声明）<br>`agent_teams`（历史模块声明） | [SDD-0030](designs/proposals/D_20261014_swarmflow-agent-group-expert-worker/design.md) | D | Swarmflow 专家 worker：agent_template 算子参数复用专家团成员 | @chenchunzhou | — |
| `agent-teams`（历史登记映射）<br>`agent-teams/swarmflow`（历史登记映射） | `agent_teams`（历史模块声明）<br>`agent_teams/workflow`（历史模块声明） | [SDD-0031](designs/proposals/D_20261027_teammate-swarmflow-orchestration/design.md) | D | 集群模式teammate支持swarmflow工具 | @xiajing | — |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [D-20261121-0832-group-member-notification](designs/proposals/D_20261121_0832_group-member-notification/design.md) | D | 群聊成员通知入口设计方案 | weichenhao | — |
| `agent-foundation/llm` | `openjiuwen/core/foundation/llm/reasoning.py`（files）<br>`openjiuwen/core/foundation/llm/__init__.py`（files）<br>`tests/unit_tests/core/foundation/llm/test_reasoning_resolver.py`（files）<br>`tests/unit_tests/core/foundation/llm/test_openai_request_encoding.py`（files） | [F_20261229_1821_chat-effort-templates](feature-impl/F_20261229_1821_chat-effort-templates.md) | F | 自定义 Chat 推理模板的实现与验证 | lizhiyuan | [D-20261229-1821-chat-effort-templates](designs/active/D_20261229_1821_chat-effort-templates/design.md) |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams/tools/tool_task.py`（files）<br>`openjiuwen/agent_teams/tools/locales/cn.py`（files）<br>`openjiuwen/agent_teams/tools/locales/en.py`（files）<br>`openjiuwen/agent_teams/tools/locales/descs/cn/fragments/create_task_inline_member.md`（files）<br>`openjiuwen/agent_teams/tools/locales/descs/en/fragments/create_task_inline_member.md`（files）<br>`openjiuwen/agent_teams`（历史模块声明） | [F_20261022_2319_inline-member-worktree-isolation](features/F_20261022_2319_inline-member-worktree-isolation.md) | F | 调度模式内联成员支持 worktree 隔离 | alan_cheng | 无独立 D：对 F_118 内联成员参数遗漏的小范围补齐，复用既有 `isolation` 契约，无独立设计 |
| `harness`（历史登记映射） | `openjiuwen/harness/manifest/meta_elements.py`（files）<br>`openjiuwen/harness/extension_binder.py`（files）<br>`openjiuwen/harness/rails/evolution/ttse_rail.py`（files）<br>`openjiuwen/harness`（历史模块声明） | [F_20261027_1810_ttse-plugin-runtime](features/F_20261027_1810_ttse-plugin-runtime.md) | F | TTSE 插件构造上下文与关闭生命周期 | xinyang_bali | 无独立 D：用户确认执行外部 TTSE Rail 插件适配方案，原文位于 D:/files/自演进/方案/ttse适配code agent。 |
| <a id="module-agent_evolving-ttse"></a>`agent-evolving/ttse`（历史登记映射） | `openjiuwen/agent_evolving/ttse/render.py`（files）<br>`openjiuwen/agent_evolving/ttse/consult.py`（files）<br>`openjiuwen/agent_evolving/ttse`（历史模块声明） | [F_20261029_1036_ttse-consult-prerequisites](features/F_20261029_1036_ttse-consult-prerequisites.md) | F | TTSE 经验检索前置提示词约束 | xinyang_bali | 无独立 D：根据用户明确要求加强复杂任务及使用 skill 前的经验检索提示词，属于局部提示词调整，无独立设计。 |
| `harness/subagents`（历史登记映射）<br>`harness/browser-automation`（历史登记映射） | `openjiuwen/harness/subagents/browser_agent.py`（files）<br>`openjiuwen/harness/tools/browser_move/decision/policy_model.py`（files）<br>`openjiuwen/harness/tools/browser_move/playwright_runtime/phase_contract.py`（files）<br>`openjiuwen/harness/tools/browser_move/playwright_runtime/runtime.py`（files）<br>`openjiuwen/harness/tools/browser_move/controllers/action.py`（files）<br>`openjiuwen/harness/tools/browser_move/playwright_runtime/execution_journal.py`（files）<br>`openjiuwen/harness/tools/browser_move/playwright_runtime/browser_logging.py`（files）<br>`tests/unit_tests/harness/tools/browser_move/test_browser_optional_handoff_recovery.py`（files）<br>`tests/unit_tests/harness/tools/browser_move/test_browser_receipt_diagnostics.py`（files）<br>`tests/unit_tests/harness/tools/browser_move/test_browser_decision_observation_handoff.py`（files）<br>`openjiuwen/harness/subagents`（历史模块声明）<br>`openjiuwen/harness/tools/browser_move`（历史模块声明） | [F_20261029_1852_optional-handoff-and-resume](features/F_20261029_1852_optional-handoff-and-resume.md) | F | Optional browser handoff recovery and invocation-exit lifecycle | ShowHsiang | 无独立 D：Implements the approved consolidated multiversion report section 22 using existing browser contracts. |
| `agent-evolving/ttse`（历史登记映射） | `openjiuwen/agent_evolving/ttse/config.py`（files）<br>`openjiuwen/agent_evolving/ttse/stores.py`（files）<br>`openjiuwen/agent_evolving/ttse/index.py`（files）<br>`tests/unit_tests/agent_evolving/ttse/test_ttse_core.py`（files）<br>`tests/unit_tests/agent_evolving/ttse/test_ttse_dream.py`（files）<br>`tests/unit_tests/harness/rails/evolution/test_ttse_rail.py`（files）<br>`openjiuwen/agent_evolving/ttse`（历史模块声明） | [F_20261031_1022_ttse-unbounded-bank](features/F_20261031_1022_ttse-unbounded-bank.md) | F | 移除 TTSE 经验库条数上限 | xinyang_bali | 无独立 D：用户明确要求取消 max_facts 和 max_tips 上限，属于局部配置和写入策略调整，无独立设计。 |
| `agent-teams`（历史登记映射）<br>`agent-foundation/llm`（历史登记映射）<br>`observability`（历史登记映射）<br>`harness`（历史登记映射） | `openjiuwen/core/foundation/llm/model_clients/intelli_router_model_client.py`（files）<br>`openjiuwen/core/foundation/llm/routing/intelli_router_errors.py`（files）<br>`openjiuwen/core/runner/callback/events.py`（files）<br>`openjiuwen/extensions/observability/callback_handler.py`（files）<br>`openjiuwen/harness/image_modality_probe.py`（files）<br>`openjiuwen/agent_teams/agent/stream_controller.py`（files）<br>`openjiuwen/agent_teams/agent/team_agent.py`（files）<br>`openjiuwen/agent_teams/reliability/handler.py`（files）<br>`openjiuwen/agent_teams/reliability/rail.py`（files）<br>`openjiuwen/agent_teams/reliability/reporter.py`（files）<br>`openjiuwen/agent_teams/prompts/messages.py`（files）<br>`openjiuwen/agent_teams/team_context.py`（files）<br>`openjiuwen/agent_teams`（历史模块声明）<br>`openjiuwen/core/foundation/llm`（历史模块声明）<br>`openjiuwen/extensions/observability`（历史模块声明）<br>`openjiuwen/harness`（历史模块声明） | [F_20261103_0928_model-group-routed-model](features/F_20261103_0928_model-group-routed-model.md) | F | 模型组路由模型的全程命名与可观测 | hh0205 | 无独立 D：issue |
| `observability/legacy-tracing`（文档级关联）<br>`observability`（历史登记映射）<br>`harness`（文档级关联） | `openjiuwen/extensions/tracer_otel/handler.py`（files）<br>`openjiuwen/extensions/tracer_otel/semconv.py`（files）<br>`openjiuwen/extensions/observability/callback_handler.py`（files）<br>`openjiuwen/extensions/observability/semconv.py`（files）<br>`openjiuwen/harness_providers/trajectory.py`（files）<br>`tests/unit_tests/extensions/tracer_otel/test_handler.py`（files）<br>`tests/unit_tests/extensions/tracer_otel/test_otel_rail.py`（files）<br>`tests/unit_tests/extensions/observability/test_callback_handler.py`（files）<br>`openjiuwen/extensions/tracer_otel`（历史模块声明）<br>`openjiuwen/extensions/observability`（历史模块声明）<br>`openjiuwen/harness_providers`（历史模块声明） | [F_20261104_1638_drop-llm-span-cost-attrs](features/F_20261104_1638_drop-llm-span-cost-attrs.md) | F | LLM span 去掉 usage cost 属性（openjiuwen.gen_ai.usage.*_cost） | weixin_39960157 | 无独立 D：纯删减类变更（去掉一处已定属性的发射），无方案级取舍需要独立设计；键的引入背景与命名迁移见 |
| `agent-foundation/system-operations`（文档级关联）<br>`harness` | `openjiuwen/core/sys_operation/execution_environment.py`（files）<br>`openjiuwen/core/single_agent/ability_manager.py`（files）<br>`openjiuwen/harness/schema/build_context.py`（files）<br>`openjiuwen/core/sys_operation/local/shell_operation.py`（files）<br>`openjiuwen/core/sys_operation/sandbox/shell_operation.py`（files）<br>`core/sys_operation`（历史模块声明） | [F_20261104_1720_tool-execution-environment](features/F_20261104_1720_tool-execution-environment.md) | F | 工具执行环境作用域 | alan_cheng | 无独立 D：无独立 D；在现有 harness 工具调用与 team 会话存储契约上的小范围扩展。 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams/tools/database/session_settings_dao.py`（files）<br>`openjiuwen/agent_teams/tools/database/__init__.py`（files）<br>`openjiuwen/agent_teams/harness/native_harness.py`（files）<br>`agent_teams`（历史模块声明） | [F_20261104_1721_session-execution-settings](features/F_20261104_1721_session-execution-settings.md) | F | 成员执行环境与会话设置持久化 | alan_cheng | 无独立 D：无独立 D；在现有 harness 工具调用与 team 会话存储契约上的小范围扩展。 |
| `observability/legacy-tracing`（文档级关联） | `openjiuwen/extensions/tracer_otel/handler.py`（files）<br>`openjiuwen/extensions/tracer_otel/semconv.py`（files）<br>`openjiuwen/extensions/tracer_otel/AGENTS.md`（files）<br>`tests/unit_tests/extensions/tracer_otel/test_handler.py`（files）<br>`openjiuwen/extensions/tracer_otel`（历史模块声明） | [F_20261104_2034_converge-tpot-attr-key](features/F_20261104_2034_converge-tpot-attr-key.md) | F | TPOT 属性键收敛（inter_token_latency_ms → tpot_ms） | weixin_39960157 | 无独立 D：键名纠错类变更；"one fact, one key / no reader fallback chain" 的规范依据为 observability/semconv.py 成文评注（b0134c30d 引入、544ea2838 重申），无独立方案取舍需要设计文档。 |
| <a id="module-core-runner-resources_manager"></a>`agent-foundation/session`（文档级关联）<br>`agent-foundation/resource-management`（文档级关联）<br>`observability/legacy-tracing`（文档级关联） | `openjiuwen/core/session/tracer/decorator.py`（files）<br>`openjiuwen/core/runner/resources_manager/model_manager.py`（files）<br>`openjiuwen/core/runner/resources_manager/resource_manager.py`（files）<br>`openjiuwen/extensions/tracer_otel/handler.py`（files）<br>`tests/unit_tests/core/session/tracer/test_decorator.py`（files）<br>`tests/unit_tests/core/runner/resources_manager/test_model_manager.py`（files）<br>`tests/unit_tests/extensions/tracer_otel/test_handler.py`（files）<br>`core.session.tracer`（历史模块声明）<br>`core.runner.resources_manager`（历史模块声明）<br>`extensions.tracer_otel`（历史模块声明） | [F_20261105_1405_otel-decorator-llm-telemetry](features/F_20261105_1405_otel-decorator-llm-telemetry.md) | F | 装饰器 llm span 遥测纯新增（弃外保内） | yidaaichixia | 无独立 D：方案在遥测重构评审讨论与 GitCode PR 线程（!3570/!3571 撤回后重做为纯新增线）中确认，无独立 D 文档。 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams/schema/meeting.py`（files）<br>`openjiuwen/agent_teams/meeting/coordinator.py`（files）<br>`openjiuwen/agent_teams/meeting/member.py`（files）<br>`openjiuwen/agent_teams/meeting/tools.py`（files）<br>`openjiuwen/agent_teams/tools/database/meeting_dao.py`（files）<br>`openjiuwen/agent_teams/tools/message_manager.py`（files）<br>`openjiuwen/agent_teams/tools/models.py`（files）<br>`openjiuwen/agent_teams/tools/team.py`（files）<br>`openjiuwen/agent_teams/external/client.py`（files）<br>`openjiuwen/agent_teams`（历史模块声明） | [F_20261106_1222_meeting-audio-queue](features/F_20261106_1222_meeting-audio-queue.md) | F | Meeting audio queue and host publication controls | Chu Phan Hien | 无独立 D：The meeting RFC is tracked in agent-core issue 1951. The feature record describes the SDK implementation and the agreed host publication boundary. |
| `harness`（历史登记映射） | `openjiuwen/harness/rails/memory/jiuwen_memory_coding_rail.py`（files）<br>`openjiuwen/harness/rails/memory/jiuwen_memory_rail.py`（files）<br>`openjiuwen/harness/rails/memory/memory_turn.py`（files）<br>`openjiuwen/harness/rails`（历史模块声明） | [F-20261107-1700-coding-document-memory](features/F_20261107_1700_coding-document-memory.md) | F | Coding 文档记忆 Rail | Wang Tao | 无独立 D：依据本会话已确认的跨仓 Coding 文档记忆方案及后续交互轮次复用决定；AutoMemory 保留宿主原有开关。 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams/spawn/external_leader.py`（files）<br>`openjiuwen/agent_teams/spawn/external_cli_spawn.py`（files）<br>`openjiuwen/agent_teams/external/member_runtime.py`（files）<br>`openjiuwen/agent_teams/external/cli_agent/spawn.py`（files）<br>`openjiuwen/agent_teams/external/tool_gateway.py`（files）<br>`openjiuwen/agent_teams/external/cli_agent/claude/sdk_mcp.py`（files）<br>`openjiuwen/agent_teams/agent/agent_configurator.py`（files）<br>`openjiuwen/agent_teams/agent/team_agent.py`（files）<br>`openjiuwen/agent_teams/prompts/sections.py`（files）<br>`openjiuwen/agent_teams/rails/team_policy_rail.py`（files）<br>`openjiuwen/agent_teams/schema/blueprint.py`（files）<br>`openjiuwen/agent_teams/schema/team.py`（files）<br>`agent_teams`（历史模块声明） | [F_20261110_1851_leader-external-harness](features/F_20261110_1851_leader-external-harness.md) | F | Leader 三方 Harness 插拔实施与决策归档 | alan_cheng | [D-20261110-1839-leader-external-harness](designs/active/D_20261110_1839_leader-external-harness/design.md) |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams/tools/tool_task.py`（files）<br>`openjiuwen/agent_teams/tools/task_manager.py`（files）<br>`openjiuwen/agent_teams/schema/task.py`（files）<br>`openjiuwen/agent_teams/tools/locales/descs/cn/task/view_task.md`（files）<br>`openjiuwen/agent_teams/tools/locales/descs/en/task/view_task.md`（files）<br>`agent_teams`（历史模块声明） | [F_20261110_1912_view-task-names-the-assignee-and-its-status](features/F_20261110_1912_view-task-names-the-assignee-and-its-status.md) | F | view_task 点名负责人及其成员状态 | alan_cheng | 无独立 D：小范围渲染与读取增强，方案在会话中与需求方确认，未单独立 D 文档 |
| `agent-teams`（历史登记映射）<br>`harness` | `openjiuwen/agent_teams/goal.py`（files）<br>`openjiuwen/agent_teams/agent/goal_coordinator.py`（files）<br>`openjiuwen/agent_teams/rails/team_goal_rail.py`（files）<br>`openjiuwen/agent_teams/rails/elements.py`（files）<br>`openjiuwen/agent_teams/harness/native_harness.py`（files）<br>`openjiuwen/agent_teams/harness/team_harness.py`（files）<br>`openjiuwen/agent_teams/harness/control.py`（files）<br>`openjiuwen/agent_teams/harness/state.py`（files）<br>`openjiuwen/agent_teams/agent/team_agent.py`（files）<br>`openjiuwen/agent_teams/agent/agent_configurator.py`（files）<br>`openjiuwen/agent_teams/agent/stream_controller.py`（files）<br>`openjiuwen/agent_teams/agent/member_activity.py`（files）<br>`openjiuwen/agent_teams/agent/spawn_manager.py`（files）<br>`openjiuwen/agent_teams/agent/coordination/handlers/agent_lifecycle.py`（files）<br>`openjiuwen/agent_teams/agent/coordination/handlers/team_completion.py`（files）<br>`openjiuwen/agent_teams/schema/team.py`（files）<br>`openjiuwen/agent_teams/schema/blueprint.py`（files）<br>`openjiuwen/agent_teams/tools/member_options.py`（files）<br>`openjiuwen/agent_teams/tools/team.py`（files）<br>`openjiuwen/agent_teams/tools/tool_member.py`（files）<br>`openjiuwen/agent_teams/i18n.py`（files）<br>`openjiuwen/harness/rails/task_completion_rail.py`（files）<br>`tests/system_tests/agent_swarm/goal/agent_team_goal_mode_e2e.py`（files）<br>`agent_teams`（历史模块声明） | [F_20261110_1922_team-goal-mode](features/F_20261110_1922_team-goal-mode.md) | F | Team Leader 与成员 Goal 模式实施与决策归档 | alan_cheng | [D-20261110-1903-team-goal-mode](designs/active/D_20261110_1903_team-goal-mode/design.md) |
| `agent-foundation/llm`（历史登记映射）<br>`observability`（历史登记映射）<br>`harness`<br>`agent-evolving`（历史登记映射） | `openjiuwen/core/foundation/llm/call_scope.py`（files）<br>`openjiuwen/extensions/observability/callback_handler.py`（files）<br>`openjiuwen/extensions/observability/semconv.py`（files）<br>`openjiuwen/extensions/observability/trajectory_events.py`（files）<br>`openjiuwen/harness/rails/task_completion_rail.py`（files）<br>`openjiuwen/harness/observability/rail.py`（files）<br>`openjiuwen/agent_evolving/trajectory/messages.py`（files）<br>`openjiuwen/agent_evolving/trajectory/spans.py`（files）<br>`core/foundation/llm`（历史模块声明）<br>`extensions/observability`（历史模块声明）<br>`agent_evolving/trajectory`（历史模块声明） | [F_20261112_1120_goal-assessment-isolation](features/F_20261112_1120_goal-assessment-isolation.md) | F | Goal 评估调用的观测隔离实施 | alan_cheng | [D-20261112-1120-goal-assessment-isolation](designs/active/D_20261112_1120_goal-assessment-isolation/design.md) |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams/tools/team.py`（files）<br>`openjiuwen/agent_teams/group_chat/message_handler.py`（files）<br>`openjiuwen/agent_teams/schema/team.py`（files）<br>`openjiuwen/agent_teams`（历史模块声明） | [F_20261117_1752_host-managed-group-member](features/F_20261117_1752_host-managed-group-member.md) | F | 宿主管理群成员角色 | weichenhao | jiuwenclaw/D-20261116-1201-colleague-swarmchat-membership（非本仓或待定位） |
| <a id="module-agent_teams-memory"></a>`harness`（历史登记映射）<br>`agent-teams`（历史登记映射） | `openjiuwen/harness/rails`（历史模块声明）<br>`openjiuwen/agent_teams/memory`（历史模块声明）<br>`openjiuwen/agent_teams/harness`（历史模块声明） | [F-20261118-1150-team-document-memory](features/F_20261118_1150_team-document-memory.md) | F | Team 接入 Jiuwen 文档记忆 | Wang Tao | 无独立 D：依据 D-20261113-2017-jiuwen-memory-team-upgrade 及已确认的跨仓 Team 方案。 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams/tools/team.py`（files）<br>`openjiuwen/agent_teams/tools/database/message_dao.py`（files）<br>`openjiuwen/agent_teams/tools/models.py`（files）<br>`openjiuwen/agent_teams/tools/database/engine.py`（files）<br>`openjiuwen/agent_teams/schema/conversation.py`（files）<br>`openjiuwen/agent_teams`（历史模块声明） | [F_20261121_0906_group-member-notification](features/F_20261121_0906_group-member-notification.md) | F | 群聊成员通知入口实施记录 | weichenhao | [D-20261121-0832-group-member-notification](designs/proposals/D_20261121_0832_group-member-notification/design.md) |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams/external/member_runtime.py`（files）<br>`openjiuwen/agent_teams/agent/agent_configurator.py`（files）<br>`agent_teams`（历史模块声明） | [F_20261123_1059_external-member-execution-environment](features/F_20261123_1059_external-member-execution-environment.md) | F | 三方 harness 成员的执行环境注入 | alan_cheng | 无独立 D：无独立 D；把 F_20261104_1720 的成员执行环境扩展到三方 harness 成员，沿用既有 BuildContext 扩展点与 HarnessContext.env 协议字段。 |
| <a id="module-harness-rails-evolution"></a>`agent-evolving`（历史登记映射）<br>`harness`（历史登记映射）<br>`observability`（历史登记映射） | `openjiuwen/extensions/observability/content_addressing.py`（files）<br>`openjiuwen/extensions/observability/sequence_registry.py`（files）<br>`openjiuwen/agent_evolving/trajectory/processor.py`（files）<br>`openjiuwen/agent_evolving/trajectory/model.py`（files）<br>`openjiuwen/agent_evolving/trajectory/serialization.py`（files）<br>`openjiuwen/agent_evolving/trajectory/spans.py`（files）<br>`openjiuwen/agent_evolving/trajectory/windows.py`（files）<br>`openjiuwen/agent_evolving/trajectory/messages.py`（files）<br>`openjiuwen/agent_evolving/trajectory/team.py`（files）<br>`openjiuwen/agent_evolving/trajectory/store.py`（files）<br>`openjiuwen/harness/rails/evolution/evolution_rail.py`（files）<br>`openjiuwen/harness/rails/evolution/team_skill_evolution_rail.py`（files）<br>`openjiuwen/harness/rails/evolution/trajectory_rail.py`（files）<br>`openjiuwen/harness/rails/evolution/symphony_execution_fragments.py`（files）<br>`openjiuwen/harness/rails/evolution/symphony_edge_evidence.py`（files）<br>`openjiuwen/harness/rails/evolution/symphony_graph_evolution_rail.py`（files）<br>`openjiuwen/harness/rails/evolution/review/runtime.py`（files）<br>`openjiuwen/agent_evolving/trajectory`（历史模块声明）<br>`openjiuwen/harness/rails/evolution`（历史模块声明）<br>`openjiuwen/extensions/observability`（历史模块声明） | [F_20261123_1139_trajectory-sequence-store](features/F_20261123_1139_trajectory-sequence-store.md) | F | 演进轨迹消息序列共享 | zhangzhongteng | 无独立 D：依据用户在本次任务中提供并要求执行的方案，无独立 D 文件。 |
| <a id="module-harness-observability"></a><a id="module-agent_teams-observability"></a>`observability`（历史登记映射）<br>`harness`（历史登记映射）<br>`agent-teams`（历史登记映射） | `openjiuwen/extensions/observability/demand.py`（files）<br>`openjiuwen/extensions/observability/runtime.py`（files）<br>`openjiuwen/extensions/observability/AGENTS.md`（files）<br>`openjiuwen/harness/observability/setup.py`（files）<br>`openjiuwen/agent_teams/observability/setup.py`（files）<br>`tests/unit_tests/extensions/observability/test_demand.py`（files）<br>`tests/unit_tests/extensions/observability/test_runtime.py`（files）<br>`docs/zh/2.开发指南/API文档/openjiuwen.harness/rails/evolution/trajectory_rail.md`（files）<br>`docs/en/2.Development Guide/API Docs/openjiuwen.harness/rails/evolution/trajectory_rail.md`（files）<br>`openjiuwen/extensions/observability`（历史模块声明）<br>`openjiuwen/harness/observability`（历史模块声明）<br>`openjiuwen/agent_teams/observability`（历史模块声明） | [F_20261123_1804_observability-export-gate](features/F_20261123_1804_observability-export-gate.md) | F | 采集需求与导出需求拆分：observability 导出闸门 | hh0205 | 无独立 D：落实 GitCode jiuwenswarm issue 4327 第 3 条（trajectory_ui 不能影响 observability 功能）的 Core 侧能力，无独立 D 文档。 |
| <a id="module-core-single_agent-agents"></a>`agent-foundation/session`（历史登记映射）<br>`single-agent`（文档级关联）<br>`harness`（历史登记映射） | `openjiuwen/core/session/checkpointer/step_delta.py`（files）<br>`openjiuwen/core/session/checkpointer/step_storage.py`（files）<br>`openjiuwen/core/session/checkpointer/base.py`（files）<br>`openjiuwen/core/session/checkpointer/persistence.py`（files）<br>`openjiuwen/core/session/agent.py`（files）<br>`openjiuwen/core/single_agent/agents/react_agent.py`（files）<br>`openjiuwen/harness/rails/task_planning_rail.py`（files）<br>`tests/unit_tests/core/session/checkpointer/test_step_delta.py`（files）<br>`tests/unit_tests/core/session/checkpointer/test_step_storage.py`（files）<br>`tests/unit_tests/core/session/checkpointer/test_persistence_step_checkpoint.py`（files）<br>`tests/unit_tests/core/session/checkpointer/test_step_resume_e2e.py`（files）<br>`tests/unit_tests/core/single_agent/agents/test_react_agent_step_resume.py`（files）<br>`tests/unit_tests/harness/rails/test_task_planning_step_todo.py`（files）<br>`openjiuwen/core/session/checkpointer`（历史模块声明）<br>`openjiuwen/core/session`（历史模块声明）<br>`openjiuwen/core/single_agent/agents`（历史模块声明）<br>`openjiuwen/harness/rails`（历史模块声明） | [F_20261124_1707_checkpoint-step-resume-develop](features/F_20261124_1707_checkpoint-step-resume-develop.md) | F | 单 Agent 按 Step 断点续跑移植到 develop | n993577028 | 无独立 D：core 侧正式落地的方案先在 dev-stable 实现并评审（agent-core |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams/extensions/events.py`（files）<br>`openjiuwen/agent_teams/extensions/models.py`（files）<br>`openjiuwen/agent_teams/extensions/matching.py`（files）<br>`openjiuwen/agent_teams/extensions/ops.py`（files）<br>`openjiuwen/agent_teams/reliability/pending_rail.py`（files）<br>`openjiuwen/agent_teams/reliability/factory.py`（files）<br>`openjiuwen/agent_teams/agent/agent_configurator.py`（files）<br>`openjiuwen/agent_teams/rails/elements.py`（files）<br>`openjiuwen/agent_teams/rails/team_context.py`（files）<br>`openjiuwen/extensions/ops_build_handlers/team.py`（files）<br>`openjiuwen/agent_teams`（历史模块声明） | [F_20261125_1727_team-build-reliability-event](features/F_20261125_1727_team-build-reliability-event.md) | F | Team 可靠性检测器构建事件 | zhanglongmin | [D-20261125-1052-team-reliability-harness-events](designs/archive/D_20261125_1052_team-reliability-harness-events/design.md) |
| `agent-foundation/events`（文档级关联）<br>`single-agent`（文档级关联）<br>`harness`<br>`agent-teams`（历史登记映射） | `openjiuwen/core/events/builtins/event_types/prompt_compose.py`（files）<br>`openjiuwen/core/single_agent/agents/react_agent.py`（files）<br>`openjiuwen/harness/prompts/prompt_attachment_manager.py`（files）<br>`openjiuwen/agent_teams/harness/native_harness.py`（files）<br>`openjiuwen/agent_teams/harness/team_harness.py`（files）<br>`core/events`（历史模块声明）<br>`core/single_agent`（历史模块声明）<br>`agent_teams`（历史模块声明） | [F_20261125_1828_team-prompt-event-identity](features/F_20261125_1828_team-prompt-event-identity.md) | F | Team 成员 Prompt 事件的身份隔离 | yangzequ | [D-20261125-1725-team-prompt-event-identity](designs/active/D_20261125_1725_team-prompt-event-identity/design.md) |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams/extensions/events.py`（files）<br>`openjiuwen/agent_teams/extensions/models.py`（files）<br>`openjiuwen/agent_teams/extensions/matching.py`（files）<br>`openjiuwen/agent_teams/extensions/ops.py`（files）<br>`openjiuwen/agent_teams/external/cli_agent/spawn.py`（files）<br>`openjiuwen/agent_teams/spawn/external_cli_spawn.py`（files）<br>`openjiuwen/agent_teams/tools/team.py`（files）<br>`openjiuwen/agent_teams`（历史模块声明） | [F_20261125_1927_team-create-harness-event](features/F_20261125_1927_team-create-harness-event.md) | F | Team 成员 Harness 创建事件 | zhanglongmin | [D-20261125-1052-team-reliability-harness-events](designs/archive/D_20261125_1052_team-reliability-harness-events/design.md) |
| `harness`（历史登记映射） | `openjiuwen/harness/tools/filesystem.py`（files）<br>`openjiuwen/harness/prompts/tools/filesystem.py`（files）<br>`openjiuwen/harness/schema/deep_agent_spec.py`（files）<br>`openjiuwen/harness`（历史模块声明） | [F_20261126_1111_minimal-read-file](features/F_20261126_1111_minimal-read-file.md) | F | Minimal 复用 read_file 的分页与图片修复 | MengHan18 | 无独立 D：依据跨仓 docs_design/F-极简模式开发/02_方案/01_JiuwenSwarm极简模式方案.md v2，未另分配仓内 D 编号。 |
| `harness`（历史登记映射） | `openjiuwen/harness/revert/__init__.py`（files）<br>`openjiuwen/harness/revert/manager.py`（files）<br>`openjiuwen/harness/revert/rail.py`（files）<br>`openjiuwen/harness/revert/planning.py`（files）<br>`openjiuwen/harness/revert/models.py`（files）<br>`openjiuwen/harness/revert/store.py`（files）<br>`openjiuwen/harness/revert/workspace.py`（files）<br>`openjiuwen/harness/revert/manifest.py`（files）<br>`openjiuwen/harness/revert/objects.py`（files）<br>`openjiuwen/harness/revert/effects.py`（files）<br>`openjiuwen/harness/revert/dependencies.py`（files）<br>`openjiuwen/harness/revert/external.py`（files）<br>`openjiuwen/core/sys_operation/shell_process_registry.py`（files）<br>`openjiuwen/harness/revert/lock.py`（files）<br>`openjiuwen/harness/revert/tool.py`（files）<br>`openjiuwen/harness/revert/presentation.py`（files）<br>`openjiuwen/harness/revert/reasons.py`（files）<br>`openjiuwen/core/foundation/tool/mcp/base.py`（files）<br>`openjiuwen/core/foundation/tool/mcp/client/stdio_client.py`（files）<br>`openjiuwen/core/foundation/tool/mcp/client/sse_client.py`（files）<br>`openjiuwen/core/foundation/tool/mcp/client/playwright_client.py`（files）<br>`openjiuwen/core/foundation/tool/mcp/client/streamable_http_client.py`（files）<br>`openjiuwen/harness/rails/security/tool_security_rail.py`（files）<br>`openjiuwen/harness`（历史模块声明） | [F_20261130_0350_tool-undo](features/F_20261130_0350_tool-undo.md) | F | 工具操作撤销清单实施与决策归档 | Song Haoran | [D-20261129-1937-tool-undo](designs/active/D-20261129-1937-tool-undo/design.md) |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams/schema/blueprint.py`（files）<br>`openjiuwen/agent_teams/tools/team.py`（files）<br>`openjiuwen/agent_teams/tools/tool_member.py`（files）<br>`openjiuwen/agent_teams/tools/tool_expert.py`（files）<br>`openjiuwen/agent_teams/spawn/external_leader.py`（files）<br>`openjiuwen/agent_teams/agent/agent_configurator.py`（files）<br>`openjiuwen/agent_teams/tools/locales/`（files）<br>`agent_teams`（历史模块声明） | [F_20261203_2023_external-leader-native-fork](features/F_20261203_2023_external-leader-native-fork.md) | F | 外部 Leader 下从原生队友 fork | alan_cheng | [D-20261110-1839-leader-external-harness](designs/active/D_20261110_1839_leader-external-harness/design.md) |
| <a id="module-harness-rails-security"></a><a id="module-harness-rails-skills"></a><a id="module-agent_teams-security"></a><a id="module-agent_teams-rails"></a><a id="module-harness-tools-shell-bash"></a><a id="module-rsi-harness_rsi-evaluator"></a>`harness`（历史登记映射）<br>待映射（原声明：`openjiuwen/harness/rails/security`）<br>待映射（原声明：`openjiuwen/harness/rails/skills`）<br>待映射（原声明：`openjiuwen/agent_teams/security`）<br>待映射（原声明：`openjiuwen/agent_teams/rails`）<br>待映射（原声明：`openjiuwen/harness/tools/shell/bash`）<br>待映射（原声明：`openjiuwen/rsi/harness_rsi/evaluator`） | `openjiuwen/harness/rails/security/tool_security_rail.py`（files）<br>`openjiuwen/harness/security/models.py`（files）<br>`openjiuwen/harness/security/host.py`（files）<br>`openjiuwen/harness/security/shell_path_context.py`（files）<br>`openjiuwen/harness/security/permission_engine/shell_path_context.py`（files）<br>`openjiuwen/harness/security/__init__.py`（files）<br>`openjiuwen/harness/rails/skills/skill_authorization_rail.py`（files）<br>`openjiuwen/agent_teams/security/narrowing.py`（files）<br>`openjiuwen/agent_teams/rails/team_permission_rail.py`（files）<br>`openjiuwen/agent_teams/rails/confirm_payload.py`（files）<br>`openjiuwen/harness/security/literal_shell.py`（files）<br>`openjiuwen/harness/security/skill_authorization/composer.py`（files）<br>`openjiuwen/harness/tools/shell/bash/_tool.py`（files）<br>`openjiuwen/rsi/harness_rsi/evaluator/harness_input_rail.py`（files）<br>`openjiuwen/harness/security`（历史模块声明）<br>`openjiuwen/harness/rails/security`（历史模块声明）<br>`openjiuwen/harness/rails/skills`（历史模块声明）<br>`openjiuwen/agent_teams/security`（历史模块声明）<br>`openjiuwen/agent_teams/rails`（历史模块声明）<br>`openjiuwen/harness/tools/shell/bash`（历史模块声明）<br>`openjiuwen/rsi/harness_rsi/evaluator`（历史模块声明） | [F_20261204_0218_permission-rail-shield-cutover](features/F_20261204_0218_permission-rail-shield-cutover.md) | F | core 权限判定面切换 agent_shield manager（P2 第二批） | GYHHelloworld | 无独立 D：无独立 D：方案与裁决以外部文档《shield整合-任务规划.md》第 6/8 章硬约束与《P1-shield整合设计.md》§0/§4.2（P1-4 小设计，2026-12-03 评审通过）为依据，属 P2 阶段既定方案实施。 |
| `harness`（历史登记映射） | `openjiuwen/harness/security/factory.py`（files）<br>`openjiuwen/harness/security/__init__.py`（files）<br>`openjiuwen/harness/security/models.py`（files）<br>`openjiuwen/harness/security`（历史模块声明） | [F_20261204_1005_permission-engine-p4-partial-removal](features/F_20261204_1005_permission-engine-p4-partial-removal.md) | F | P4 第二批删除旧内嵌权限引擎（部分完成，两处存活调用方停批） | GYHHelloworld | 无独立 D：无独立 D：删除范围与裁决依据外部文档《shield整合-任务规划.md》P4 表 / 3.3 节完成标准 / 第 6 章硬约束与《P1-shield整合设计.md》§4.2 目标布局，属 P4 既定方案实施。 |
| `agent-foundation/tooling`（文档级关联）<br>`single-agent`（文档级关联）<br>`harness`（历史登记映射） | `openjiuwen/core/foundation/tool/base.py`（files）<br>`openjiuwen/core/foundation/tool/timeout.py`（files）<br>`openjiuwen/core/single_agent/ability_manager.py`（files）<br>`openjiuwen/harness/deep_agent.py`（files）<br>`openjiuwen/harness/tools/subagent/task_tool.py`（files）<br>`openjiuwen/harness/tools/subagent/subagent_tools.py`（files）<br>`openjiuwen/harness/subagent_runtime/session_manager.py`（files）<br>`openjiuwen/core/foundation/tool`（历史模块声明）<br>`openjiuwen/core/single_agent`（历史模块声明）<br>`openjiuwen/harness`（历史模块声明） | [F_20261204_1150_tool-call-timeout](features/F_20261204_1150_tool-call-timeout.md) | F | 显式工具超时与父子 agent 配置继承 | lizhiyuan | 无独立 D：依据用户桌面 design.md 第二部分与本会话确认的增量要求实施；未新建仓内设计文档。 |
| `harness`（历史登记映射）<br>待映射（原声明：`openjiuwen/harness/rails/security`） | `openjiuwen/harness/security/ask_presentation.py`（files）<br>`openjiuwen/harness/security/__init__.py`（files）<br>`openjiuwen/harness/security/patterns.py`（files）<br>`openjiuwen/harness/security/host.py`（files）<br>`openjiuwen/harness/rails/security/tool_security_rail.py`（files）<br>`openjiuwen/harness/security`（历史模块声明）<br>`openjiuwen/harness/rails/security`（历史模块声明） | [F_20261204_1224_permission-engine-p4-final-removal](features/F_20261204_1224_permission-engine-p4-final-removal.md) | F | P4 第二批收尾：ask_presentation 宿主化与 permission_engine 整目录删除 | GYHHelloworld | 无独立 D：无独立 D：主 agent 裁决走方案 a（ask_presentation 原样迁宿主侧换 shield 数据源），延续 F_20261204_1005 的既定删除清单。 |
| <a id="module-core-foundation-tool-mcp"></a>`agent-foundation/tooling/mcp`（文档级关联） | `openjiuwen/core/foundation/tool/mcp/client/mcp_client.py`（files）<br>`openjiuwen/core/foundation/tool/mcp`（历史模块声明） | [F_20261204_1654_mcp-server-tls](features/F_20261204_1654_mcp-server-tls.md) | F | MCP 传输按服务校验证书 | hemxzp | 无独立 D：按公仓 issue 7795 确认的范围直接实施。 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams/tools/tool_member.py`（files）<br>`openjiuwen/agent_teams/tools/tool_task.py`（files）<br>`openjiuwen/agent_teams`（历史模块声明） | [F_20261205_1806_spawn-cli-agent-enum](features/F_20261205_1806_spawn-cli-agent-enum.md) | F | spawn_teammate 与内联成员的 cli_agent 枚举 | zhanglongmin | 无独立 D：设计在本特性对话内定稿（enum vs 动态描述行 vs STRINGS 插值的取舍见拒绝方案），动机源于 F_20261125_1927 的插件供给场景，无独立设计文档。 |
| 待映射（原声明：`openjiuwen/core/foundation/tool`）<br>待映射（原声明：`openjiuwen/core/single_agent`）<br>待映射（原声明：`openjiuwen/core/sys_operation`）<br>待映射（原声明：`openjiuwen/harness/tools/shell`） | `openjiuwen/core/single_agent/tool_registry.py`（files）<br>`openjiuwen/core/single_agent/tool_runtime.py`（files）<br>`openjiuwen/core/single_agent/ability_manager.py`（files）<br>`openjiuwen/core/single_agent/background_notices.py`（files）<br>`openjiuwen/core/single_agent/agents/react_agent.py`（files）<br>`openjiuwen/harness/deep_agent.py`（files）<br>`openjiuwen/harness/schema/config.py`（files）<br>`openjiuwen/harness/schema/interaction.py`（files）<br>`openjiuwen/core/sys_operation/managed_shell.py`（files）<br>`openjiuwen/core/sys_operation/local/shell_operation.py`（files）<br>`openjiuwen/harness/tools/shell/bash/_tool.py`（files）<br>`openjiuwen/harness/prompts/tools/bash.py`（files）<br>`openjiuwen/harness/tools/shell/powershell/_tool.py`（files）<br>`openjiuwen/harness/prompts/tools/powershell.py`（files）<br>`openjiuwen/core/foundation/tool`（历史模块声明）<br>`openjiuwen/core/single_agent`（历史模块声明）<br>`openjiuwen/core/sys_operation`（历史模块声明）<br>`openjiuwen/harness/tools/shell`（历史模块声明） | [F_20261208_0936_background-tool-execution](features/F_20261208_0936_background-tool-execution.md) | F | 后台工具执行实施记录 | dingchi | 无独立 D：依据跨仓开发稿《后台工具执行与会话通知详细设计方案》v1.0；未登记正式 D 编号。 |
| <a id="module-core-common-logging"></a>待映射（原声明：`openjiuwen/core/common/logging`） | `openjiuwen/core/common/logging/default/config_provider.py`（files）<br>`openjiuwen/core/common/logging/default/default_impl.py`（files）<br>`openjiuwen/core/common/logging/default/constant.py`（files）<br>`openjiuwen/core/common/logging/CLAUDE.md`（files）<br>`tests/unit_tests/core/common/log/test_logger.py`（files）<br>`tests/unit_tests/core/common/log/test_safe_rotating_handler.py`（files）<br>`tests/unit_tests/core/common/log/test_log_line_format.py`（files）<br>`tests/unit_tests/core/common/log/test_multi_process_rotation.py`（files）<br>`openjiuwen/core/common/logging`（历史模块声明） | [F_20261208_0105_log-category-file-and-multi-process-rotation](features/F_20261208_0105_log-category-file-and-multi-process-rotation.md) | F | 日志类别独立文件、多进程安全写入与统一行格式 | hh0205 | 无独立 D：按 JiuwenSwarm 仓库的《日志整改方案-第一二步》实施（用户已确认的方案，未在本仓登记设计文档），无独立设计。 |
| `harness/subagents`（历史登记映射）<br>`harness/browser-automation`（历史登记映射） | `openjiuwen/harness/subagents/browser_agent.py`（files）<br>`openjiuwen/harness/tools/browser_move/playwright_runtime/runtime.py`（files）<br>`tests/unit_tests/harness/tools/browser_move/test_browser_jev_integration.py`（files）<br>`tests/unit_tests/harness/tools/browser_move/test_browser_tool_ownership.py`（files）<br>`tests/unit_tests/harness/tools/browser_move/test_create_browser_agent.py`（files）<br>`openjiuwen/harness/subagents`（历史模块声明）<br>`openjiuwen/harness/tools/browser_move/playwright_runtime`（历史模块声明） | [F_20261208_1357_browser-tool-ownership](features/F_20261208_1357_browser-tool-ownership.md) | F | 并发浏览器子代理工具所有权隔离 | ShowHsiang | 无独立 D：按用户确认的 jiuwenswarm issue 14233 现场分析修复现有所有权与任务清理契约，无独立设计。 |
| `harness`（历史登记映射） | `openjiuwen/harness/revert/manager.py`（files）<br>`openjiuwen/harness/revert/store.py`（files）<br>`tests/unit_tests/harness/revert/test_session_purge.py`（files）<br>`openjiuwen/harness`（历史模块声明） | [F_20261208_1655_revert-session-purge](features/F_20261208_1655_revert-session-purge.md) | F | 按会话持有和回收撤销数据 | Song Haoran | [D-20261129-1937-tool-undo](designs/active/D-20261129-1937-tool-undo/design.md) |
| <a id="module-jiuwenswarm-agents-harness"></a><a id="module-jiuwenswarm-server-runtime-agent_adapter"></a><a id="module-jiuwenswarm-extensions_v2-management"></a>待映射（原声明：`openjiuwen/core/events`）<br>`harness`（历史登记映射）<br>待映射（原声明：`jiuwenswarm/agents/harness`）<br>待映射（原声明：`jiuwenswarm/server/runtime/agent_adapter`）<br>待映射（原声明：`jiuwenswarm/extensions_v2/management`） | `openjiuwen/core/events/builtins/event_types/subagent_events.py`（files）<br>`openjiuwen/harness/deep_agent.py`（files）<br>`openjiuwen/harness/rails/sys_operation_rail.py`（files）<br>`openjiuwen/harness/subagent_compose.py`（files）<br>`openjiuwen/harness/schema/deep_agent_spec.py`（files）<br>`openjiuwen/harness/schema/config.py`（files）<br>`openjiuwen/harness/extension_binder.py`（files）<br>`openjiuwen/harness/resources/extension_resolver.py`（files）<br>`openjiuwen/harness/resources/extension_loader.py`（files）<br>`openjiuwen/harness/manifest/meta_elements.py`（files）<br>`openjiuwen/harness/manifest/builtin_elements.py`（files）<br>`openjiuwen/harness/rails/skills/package_skill_rail.py`（files）<br>`tests/unit_tests/harness/test_subagent_compose.py`（files）<br>`openjiuwen/core/events`（历史模块声明）<br>`openjiuwen/harness`（历史模块声明）<br>`jiuwenswarm/agents/harness`（历史模块声明）<br>`jiuwenswarm/server/runtime/agent_adapter`（历史模块声明）<br>`jiuwenswarm/extensions_v2/management`（历史模块声明） | [F_20261209_1010_subagent-compose-extension](features/F_20261209_1010_subagent-compose-extension.md) | F | 扩展包通过 subagent.dispose 和 subagent.register 管理子代理 | 聪 | [D-20261204-1106-subagent-catalog-extension](designs/active/D-20261204-1106-subagent-catalog-extension/design.md) |
| `harness`（历史登记映射）<br>待映射（原声明：`openjiuwen/core/foundation/tool`） | `openjiuwen/core/foundation/tool/timeout.py`（files）<br>`openjiuwen/harness/browser_task_deadline.py`（files）<br>`openjiuwen/harness/tools/subagent/task_tool.py`（files）<br>`openjiuwen/harness/tools/browser_move/playwright_runtime/runtime.py`（files）<br>`openjiuwen/harness`（历史模块声明）<br>`openjiuwen/core/foundation/tool`（历史模块声明） | [F_20261209_1900_browser-query-deadlines](features/F_20261209_1900_browser-query-deadlines.md) | F | 浏览器 Query 的分档与共享截止时间 | ShowHsiang | 无独立 D：两仓按已确认方案直接实施，无独立设计文档。 |
| `harness`（历史登记映射）<br>待映射（原声明：`openjiuwen/harness/rails/security`） | `openjiuwen/harness/security/builtin_rules.py`（files）<br>`openjiuwen/harness/rails/security/tool_security_rail.py`（files）<br>`tests/unit_tests/harness/security/test_builtin_rules.py`（files）<br>`.agents/agent-docs/specs/harness/S_08_security-engine.md`（files）<br>`openjiuwen/harness/security`（历史模块声明）<br>`openjiuwen/harness/rails/security`（历史模块声明） | [F_20261212_1936_builtin-permission-data-back-to-core](features/F_20261212_1936_builtin-permission-data-back-to-core.md) | F | 内置权限数据归回 core：loader 恢复与发布副本附带 | GYHHelloworld | 无独立 D：无独立 D：用户口头确认架构定位——agent_shield 只做计算，内置权限数据与读取入口留在 core，宿主经 PermissionManager 的 config 传数据取结果。 |
| `agent-foundation/llm`（历史登记映射）<br>待映射（原声明：`openjiuwen/core/single_agent`） | `openjiuwen/core/foundation/llm/__init__.py`（files）<br>`openjiuwen/core/foundation/llm/model.py`（files）<br>`openjiuwen/core/foundation/llm/model_clients/__init__.py`（files）<br>`openjiuwen/core/foundation/llm/model_clients/base_model_client.py`（files）<br>`openjiuwen/core/foundation/llm/model_clients/dashscope_media.py`（files）<br>`openjiuwen/core/foundation/llm/model_clients/intelli_router_model_client.py`（files）<br>`openjiuwen/core/foundation/llm/model_clients/openai_account_model_client.py`（files）<br>`openjiuwen/core/foundation/llm/model_clients/openai_model_client.py`（files）<br>`openjiuwen/core/foundation/llm/model_clients/responses_model_client.py`（files）<br>`openjiuwen/core/foundation/llm/utils/openai_urls.py`（files）<br>`openjiuwen/core/foundation/llm/utils/provider_utils.py`（files）<br>`openjiuwen/core/foundation/llm/utils/responses_transport.py`（files）<br>`openjiuwen/core/foundation/llm/utils/responses_utils.py`（files）<br>`openjiuwen/core/foundation/llm/utils/stream_closing.py`（files）<br>`openjiuwen/core/single_agent/agents/react_agent.py`（files）<br>`tests/unit_tests/fixtures/fake_llm_servers.py`（files）<br>`tests/unit_tests/conftest.py`（files）<br>`openjiuwen/core/foundation/llm`（历史模块声明）<br>`openjiuwen/core/single_agent`（历史模块声明） | [F_20261215_1306_responses-separate-connector](features/F_20261215_1306_responses-separate-connector.md) | F | Responses phase 1: a separate ResponsesModelClient | AlbertYulius | [D-20261127-1102-responses-native-support](designs/active/D_20261127_1102_responses-native-support/design.md) |
| <a id="module-extension-management"></a>`agent-foundation/extension-management` | `openjiuwen/core/extension/__init__.py`（files）<br>`openjiuwen/core/extension/conflicts.py`（files）<br>`openjiuwen/core/extension/docs/specs/S_01_package-loading.md`（files）<br>`openjiuwen/core/extension/docs/specs/S_02_registry-and-bus.md`（files）<br>`openjiuwen/core/extension/install_report.py`（files）<br>`openjiuwen/core/extension/install_state.py`（files）<br>`openjiuwen/core/extension/management/handlers.py`（files）<br>`openjiuwen/core/extension/management/types.py`（files）<br>`openjiuwen/core/extension/package_manager.py`（files）<br>`tests/unit_tests/core/extension/test_install_state.py`（files） | [F_20261215_2310_builtin_system_plugins](features/F_20261215_2310_builtin_system_plugins.md) | F | 系统插件开关与只读安装目录 | lizhiyuan | 无独立 D：依据已确认的仓外《内置系统插件设计》，本仓没有单独的设计编号。 |
| `agent-foundation/llm`（历史登记映射）<br>待映射（原声明：`openjiuwen/core/single_agent`）<br>`agent-foundation/context-engine`（历史登记映射）<br>`agent-foundation/session`（历史登记映射）<br>`observability`（历史登记映射）<br>`harness`（历史登记映射）<br>待映射（原声明：`openjiuwen/harness/moa`） | `openjiuwen/core/foundation/llm/model_clients/base_model_client.py`（files）<br>`openjiuwen/core/foundation/llm/model_clients/openai_account_model_client.py`（files）<br>`openjiuwen/core/foundation/llm/model_clients/openai_model_client.py`（files）<br>`openjiuwen/core/foundation/llm/model_clients/responses_model_client.py`（files）<br>`openjiuwen/core/foundation/llm/reasoning.py`（files）<br>`openjiuwen/core/foundation/llm/reasoning_profiles.py`（files）<br>`openjiuwen/core/foundation/llm/schema/config.py`（files）<br>`openjiuwen/core/foundation/llm/schema/message_chunk.py`（files）<br>`openjiuwen/core/foundation/llm/utils/__init__.py`（files）<br>`openjiuwen/core/foundation/llm/utils/endpoint_profiles.py`（files）<br>`openjiuwen/core/foundation/llm/utils/request_parameter_fallback.py`（files）<br>`openjiuwen/core/foundation/llm/utils/responses_items.py`（files）<br>`openjiuwen/core/foundation/llm/utils/responses_plan.py`（files）<br>`openjiuwen/core/foundation/llm/utils/responses_settings.py`（files）<br>`openjiuwen/core/foundation/llm/utils/responses_transport.py`（files）<br>`openjiuwen/core/foundation/llm/utils/responses_utils.py`（files）<br>`openjiuwen/core/single_agent/agents/react_agent.py`（files）<br>`openjiuwen/core/context_engine/processor/compressor/current_round_compressor.py`（files）<br>`openjiuwen/core/session/tracer/handler.py`（files）<br>`openjiuwen/extensions/observability/callback_handler.py`（files）<br>`openjiuwen/harness/rails/model_anomaly_detection_rail.py`（files）<br>`openjiuwen/harness/moa/proposal.py`（files）<br>`openjiuwen/core/foundation/llm`（历史模块声明）<br>`openjiuwen/core/single_agent`（历史模块声明）<br>`openjiuwen/core/context_engine`（历史模块声明）<br>`openjiuwen/core/session`（历史模块声明）<br>`openjiuwen/extensions/observability`（历史模块声明）<br>`openjiuwen/harness/rails`（历史模块声明）<br>`openjiuwen/harness/moa`（历史模块声明） | [F_20261217_0952_responses-shared-building-blocks](features/F_20261217_0952_responses-shared-building-blocks.md) | F | Responses phase 2: complete streams, saved reply items and provider settings | AlbertYulius | [D-20261127-1102-responses-native-support](designs/active/D_20261127_1102_responses-native-support/design.md) |
| `symphony` | `openjiuwen/symphony/__init__.py`（files）<br>`openjiuwen/symphony/graph_engine.py`（files）<br>`openjiuwen/symphony/orchestration/__init__.py`（files）<br>`openjiuwen/symphony/orchestration/contracts.py`（files）<br>`openjiuwen/symphony/orchestration/routing.py`（files）<br>`openjiuwen/symphony/orchestration/service.py`（files）<br>`tests/unit_tests/symphony/test_task_tier_routing.py`（files）<br>`openjiuwen/symphony/README.md`（files） | [F_20261221_1520_compose-experience](features/F_20261221_1520_compose-experience.md) | F | 编排经验与普通策略共用一次路由 | lin-xiaoyu | [D-20261221-1454-compose-experience](designs/active/D-20261221-1454-compose-experience/design.md) |
| `agent-teams`（历史登记映射）<br>待映射（原声明：`openjiuwen/core/runner`） | `openjiuwen/agent_teams/agent/team_agent.py`（files）<br>`openjiuwen/agent_teams/agent/recovery_manager.py`（files）<br>`openjiuwen/agent_teams/agent/coordination/kernel.py`（files）<br>`openjiuwen/agent_teams/runtime/manager.py`（files）<br>`openjiuwen/agent_teams/runtime/metadata.py`（files）<br>`openjiuwen/agent_teams/harness/team_harness.py`（files）<br>`openjiuwen/agent_teams/harness/native_harness.py`（files）<br>`openjiuwen/agent_teams/reliability/rail.py`（files）<br>`openjiuwen/agent_teams/tools/member_options.py`（files）<br>`openjiuwen/agent_teams/tools/database/member_dao.py`（files）<br>`openjiuwen/core/runner/team_runner.py`（files）<br>`tests/unit_tests/agent_teams/test_session_model_switch.py`（files）<br>`tests/unit_tests/agent_teams/harness/test_replace_model.py`（files）<br>`tests/unit_tests/agent_teams/reliability/test_rail_lifecycle.py`（files）<br>`openjiuwen/agent_teams`（历史模块声明）<br>`openjiuwen/core/runner`（历史模块声明） | [F_20261221_1706_team-session-model-switch](features/F_20261221_1706_team-session-model-switch.md) | F | 团队跟随本次请求的会话模型：重建时换模型、原地替换、失败告警不再循环 | hh0205 | 无独立 D：方案已在工作区外的设计文档中由需求方逐项确认（集群模式切换模型 设计方案，2026-12-14），未在本仓库登记独立设计；本记录归档 agent-core 侧的实际实施与决策。 |
| `harness`（历史登记映射） | `openjiuwen/harness/subagents/browser_agent.py`（files）<br>`openjiuwen/harness/tools/browser_move/decision/policy_model.py`（files）<br>`openjiuwen/harness/tools/browser_move/playwright_runtime/runtime.py`（files）<br>`openjiuwen/harness/tools/browser_move/playwright_runtime/phase_contract.py`（files）<br>`openjiuwen/harness/tools/browser_move/playwright_runtime/policy_page_action.py`（files）<br>`tests/unit_tests/harness/tools/browser_move/test_browser_contract_compatibility.py`（files）<br>`openjiuwen/harness`（历史模块声明） | [F_30_browser-output-and-dispatch-contracts](features/F_30_browser-output-and-dispatch-contracts.md) | F | Browser output limits and local dispatch contracts | ShowHsiang | 无独立 D：Implements the approved multiversion analysis section 19 using existing browser contracts. |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_01_coordination-protocol-cleanup](features/agent_teams/F_01_coordination-protocol-cleanup.md) | F | Coordination Protocol Cleanup | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_02_member-attributed-streaming](features/agent_teams/F_02_member-attributed-streaming.md) | F | Member-Attributed Streaming | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_03_drop-factory-lifecycle-wrappers](features/agent_teams/F_03_drop-factory-lifecycle-wrappers.md) | F | Drop factory.py: lifecycle wrappers fold into runtime/ | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_04_hitt-human-in-the-team](features/agent_teams/F_04_hitt-human-in-the-team.md) | F | HITT — Human in the Team | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_05_lifecycle-finalize-relocation](features/agent_teams/F_05_lifecycle-finalize-relocation.md) | F | Lifecycle Finalize Relocation: kernel → runtime manager + warm-path removal | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_06_name-old-session-recover](features/agent_teams/F_06_name-old-session-recover.md) | F | run_agent_team* input contract collapse to `spec+new_session` / `name+old_session` | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_07_bridge-agent](features/agent_teams/F_07_bridge-agent.md) | F | Bridge Agent — 桥接外部独立 Agent | 待确认 | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_07_team-completion-events](features/agent_teams/F_07_team-completion-events.md) | F | Team Completion Events | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_08_default-team-mode-hybrid](features/agent_teams/F_08_default-team-mode-hybrid.md) | F | 默认 team_mode 从 predefined 改为 hybrid | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_09_team-stream-logging](features/agent_teams/F_09_team-stream-logging.md) | F | Team Stream Logging | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_100_harness-system-prompt-modes](features/agent_teams/F_100_harness-system-prompt-modes.md) | F | Codex / DSH 系统提示词保留与替换模式 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_100_swarmflow-verify-fork-progress-events](features/agent_teams/F_100_swarmflow-verify-fork-progress-events.md) | F | Swarmflow verify/fork 结构化进度事件（VERIFY_STARTED/COMPLETED + fork 父标识） | hwxiajing | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_100_team-extension-wiring](features/agent_teams/F_100_team-extension-wiring.md) | F | Team 扩展机制接入（契约层 + 成员侧接线） | zhanglongmin | [D-20261125-1951-team-extension-mechanism](designs/archive/D_20261125_1951_team-extension-mechanism/design.md) |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_101_portable-skills-for-external-harnesses](features/agent_teams/F_101_portable-skills-for-external-harnesses.md) | F | 三方 Harness 的 Portable Skills | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_109_send-message-recipient-parameter-split](features/agent_teams/F_109_send-message-recipient-parameter-split.md) | F | `send_message` 收件参数分离 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_10_temporary-leader-clean-team-stream-end](features/agent_teams/F_10_temporary-leader-clean-team-stream-end.md) | F | 临时团队 leader clean_team 后确定性结束自身 stream | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_110_genai-semconv-canonicalization](features/agent_teams/F_110_genai-semconv-canonicalization.md) | F | GenAI Semantic Conventions 全链路统一 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_110_swarmflow-team-runtime-binding](features/agent_teams/F_110_swarmflow-team-runtime-binding.md) | F | Swarmflow stop_all 与 progress script_path（team runtime binding 的 agent-core 侧） | chenchunzhou | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_111_passive-human-member](features/agent_teams/F_111_passive-human-member.md) | F | F_111 — 被动人类成员与 tool call 透传协议 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_112_group-conversation-and-delegation](features/agent_teams/F_112_group-conversation-and-delegation.md) | F | 群消息文件归档与成员通知 | openJiuwen-bot | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_112_harness-protocol-trajectory-observation](features/agent_teams/F_112_harness-protocol-trajectory-observation.md) | F | F_112 三方 harness 成员的轨迹观测：协议事件驱动 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_112_swarmflow-live-worker-activity](features/agent_teams/F_112_swarmflow-live-worker-activity.md) | F | Swarmflow 单轮 worker 实时活动（agent_activity） | openJiuwen-bot | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_113_external-harness-builtin-model-selection](features/agent_teams/F_113_external-harness-builtin-model-selection.md) | F | F_113 三方 harness 成员的内置模型切换与 effort 调整 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_113_swarmflow-worker-progressive-tool](features/agent_teams/F_113_swarmflow-worker-progressive-tool.md) | F | Swarmflow worker 渐进式工具暴露（team 级 opt-in） | chenchunzhou | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_114_swarmflow-thirdparty-agent](features/agent_teams/F_114_swarmflow-thirdparty-agent.md) | F | Swarmflow 三方 Agent 接入（`options.agent_type` → Claude Code / Codex） | chenchunzhou | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_114_team-tool-namespace-declaration](features/agent_teams/F_114_team-tool-namespace-declaration.md) | F | F_114 团队工具的命名空间声明：裸名归谁 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_115_external-session-fork](features/agent_teams/F_115_external-session-fork.md) | F | 外部 swarmflow 会话的 fork（provider 原生分支） | chenchunzhou | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_115_swarmflow-model-hint-fail-fast](features/agent_teams/F_115_swarmflow-model-hint-fail-fast.md) | F | Swarmflow Model Hint Fail-Fast（options-bag 值治理） | wangcan103 | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_115_team-organization-develop-integration](features/agent_teams/F_115_team-organization-develop-integration.md) | F | Team Organization 合入 develop | ZezeChang | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_116_summary-submission-closeout](features/agent_teams/F_116_summary-submission-closeout.md) | F | Summary Submission Closeout | ZezeChang | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_116_swarmflow-thirdparty-model-source](features/agent_teams/F_116_swarmflow-thirdparty-model-source.md) | F | Swarmflow 三方节点的模型来源解析（`model` / `builtin_model` / `effort`，无回退） | chenchunzhou | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_117_third-party-harness-provider-members](features/agent_teams/F_117_third-party-harness-provider-members.md) | F | F_117 三方 harness provider 作为团队外部成员 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_118_swarmflow-agent-template-expert-worker](features/agent_teams/F_118_swarmflow-agent-template-expert-worker.md) | F | Swarmflow 专家 worker：`agent_template` 复用专家团成员 | chenchunzhou | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_118_task-scoped-member-lifetime](features/agent_teams/F_118_task-scoped-member-lifetime.md) | F | 调度模式：任务内联成员与成员退场策略（短生命周期成员） | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_119_scheduled-completion-handoff-via-note](features/agent_teams/F_119_scheduled-completion-handoff-via-note.md) | F | 调度模式完成交接改走任务行：成员不再汇报完成，完成说明拆为摘要与详情 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_11_leader-member-status-tracking](features/agent_teams/F_11_leader-member-status-tracking.md) | F | Leader Member Status Tracking | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_120_autonomous-completion-summary-and-note](features/agent_teams/F_120_autonomous-completion-summary-and-note.md) | F | 自主模式接入完成摘要与详情，两种模式统一取消完成汇报 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_121_autonomous-leader-quiet-board-events](features/agent_teams/F_121_autonomous-leader-quiet-board-events.md) | F | 自主模式 leader 只为需要它决策的看板事件醒来 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_122_framework-bootstrapped-generic-team](features/agent_teams/F_122_framework-bootstrapped-generic-team.md) | F | 调度模式：会话启动即由框架建队（通用团队，任务驱动组员） | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_123_team-tools-direct-under-progressive-exposure](features/agent_teams/F_123_team-tools-direct-under-progressive-exposure.md) | F | 团队协作工具在渐进式工具暴露下保持直达 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_124_monitor-message-template-meta](features/agent_teams/F_124_monitor-message-template-meta.md) | F | Monitor 透出框架模板消息的 meta | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_125_team-expert-catalog-and-spawn](features/agent_teams/F_125_team-expert-catalog-and-spawn.md) | F | Team 专家目录与按模板拉起专家成员 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_126_scheduled-member-peer-messaging](features/agent_teams/F_126_scheduled-member-peer-messaging.md) | F | 调度模式：可配置的成员间通信 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_127_merge-spawn-external-cli-into-spawn-teammate](features/agent_teams/F_127_merge-spawn-external-cli-into-spawn-teammate.md) | F | `spawn_external_cli` 并入 `spawn_teammate` | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_128_scheduled-member-subtasks](features/agent_teams/F_128_scheduled-member-subtasks.md) | F | 调度模式：成员拆分子任务（父任务挂起 / 恢复） | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_129_task-revision-and-staleness](features/agent_teams/F_129_task-revision-and-staleness.md) | F | 任务版本与过期感知：任务被修改后，执行者一定能知道 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_12_multicast-full-roster-rejection](features/agent_teams/F_12_multicast-full-roster-rejection.md) | F | 禁止覆盖全员的组播，强制改用广播 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_13_human-agent-send-message](features/agent_teams/F_13_human-agent-send-message.md) | F | Human Agent — User-Driven `send_message` Relay | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_14_human-agent-team-event-rendering](features/agent_teams/F_14_human-agent-team-event-rendering.md) | F | Human Agent — Role-Aware Team Event Rendering | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_15_human-agent-role-persistence](features/agent_teams/F_15_human-agent-role-persistence.md) | F | Human Agent — Persist Role on Member Row | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_16_by-model-name-allocator-list-serialisation](features/agent_teams/F_16_by-model-name-allocator-list-serialisation.md) | F | ByModelNameAllocator List Serialisation | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_17_spawn-member-visibility-contract](features/agent_teams/F_17_spawn-member-visibility-contract.md) | F | spawn_member — Public / Private Visibility Contract in Tool Description | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_18_hide-human-agent-role-from-teammate](features/agent_teams/F_18_hide-human-agent-role-from-teammate.md) | F | Hide Human-Agent Role from Teammate Prompts (Switchable) | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_19_monitor-hide-dm-switch](features/agent_teams/F_19_monitor-hide-dm-switch.md) | F | Monitor `hide_dm` Switch | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams/workflow/swarmflow_infra.py`（files）<br>`openjiuwen/agent_teams/workflow/tool_swarmflow.py`（files）<br>`openjiuwen/agent_teams`（历史模块声明） | [F_20261030_2012_teammate-swarmflow-orchestration](features/agent_teams/F_20261030_2012_teammate-swarmflow-orchestration.md) | F | 集群模式teammate支持swarmflow工具（agent-core 侧实现） | @xiajing | [SDD-0031](designs/proposals/D_20261027_teammate-swarmflow-orchestration/design.md) |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_20_human-agent-mailbox-unread-flip](features/agent_teams/F_20_human-agent-mailbox-unread-flip.md) | F | Human-Agent Mailbox: Flip Auto-Read Off | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_21_external-agent-access](features/agent_teams/F_21_external-agent-access.md) | F | External Agent Access: skill+cli / mcp Wrappers | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_21_team-completion-auto-pause](features/agent_teams/F_21_team-completion-auto-pause.md) | F | Team Completion Auto-Pause | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_21_team-plan](features/agent_teams/F_21_team-plan.md) | F | Team.plan 团队计划模式 | weichenhao | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_22_external-cli-spawn-member-and-mcp-injection](features/agent_teams/F_22_external-cli-spawn-member-and-mcp-injection.md) | F | External-CLI as a spawn_member Role + Static Spec Config + MCP Auto-Injection | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_23_strict-recipient-match-fold-unknown-mentions](features/agent_teams/F_23_strict-recipient-match-fold-unknown-mentions.md) | F | Strict ``@<member>`` Recipient Matching + Fold Unknown Mentions Back to Text | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_24_agent-time-awareness](features/agent_teams/F_24_agent-time-awareness.md) | F | Agent Time Awareness — Inject Absolute + Relative Time into Agent-Facing Rendering | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_25_external-cli-hardening-and-gemini](features/agent_teams/F_25_external-cli-hardening-and-gemini.md) | F | External CLI Member Hardening, Team-Rail System Prompt, Gemini, and Live Output Surfacing | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_26_external-access-operator-member-scopes](features/agent_teams/F_26_external-access-operator-member-scopes.md) | F | External Access Splits Into operator / member Scopes; member Reuses Real TeamTools | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_26_spawn-tools-split-by-role](features/agent_teams/F_26_spawn-tools-split-by-role.md) | F | Split `spawn_member` into Four Role-Specific Tools | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_27_native-harness-task-loop](features/agent_teams/F_27_native-harness-task-loop.md) | F | F_27 NativeHarness over the full DeepAgent task loop | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_27_swarmflow-workflow-orchestration](features/agent_teams/F_27_swarmflow-workflow-orchestration.md) | F | Swarmflow 多 Agent 工作流编排 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_28_native-harness-team-adoption](features/agent_teams/F_28_native-harness-team-adoption.md) | F | F_28 NativeHarness 收编 TeamHarness / StreamController | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_29_reliability-framework](features/agent_teams/F_29_reliability-framework.md) | F | F_29 Reliability framework (member health monitoring + remediation) | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_30_reliability-self-monitor-and-result-aware-repeat](features/agent_teams/F_30_reliability-self-monitor-and-result-aware-repeat.md) | F | F_30 Reliability follow-ups: leader self-monitor + result-aware repeat | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_31_swarmflow-per-call-model-routing](features/agent_teams/F_31_swarmflow-per-call-model-routing.md) | F | Swarmflow Per-Call Model 路由 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_32_declarative-harness-assembly](features/agent_teams/F_32_declarative-harness-assembly.md) | F | DeepAgent 装配体系归一到纯声明式 manifest | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_33_spawn-first-start-message-injection](features/agent_teams/F_33_spawn-first-start-message-injection.md) | F | spawn 只在首启注入初始消息，recover/resume 不再自动 send | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_34_swarmflow-import-alias-simplification](features/agent_teams/F_34_swarmflow-import-alias-simplification.md) | F | Swarmflow Import 别名机制简化 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_35_native-harness-async-tool-framework](features/agent_teams/F_35_native-harness-async-tool-framework.md) | F | NativeHarness 异步工具框架（起步版）+ swarmflow 接入 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_36_swarmflow-worker-teamharness-and-run-once](features/agent_teams/F_36_swarmflow-worker-teamharness-and-run-once.md) | F | F_36 swarmflow worker 改用 TeamHarness + TeamHarness.run_once 非流式接口 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_37_observability-otel-trace](features/agent_teams/F_37_observability-otel-trace.md) | F | F_37: Observability OTel Trace | hwxiajing | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_37_swarmflow-stateful-sessions-and-human](features/agent_teams/F_37_swarmflow-stateful-sessions-and-human.md) | F | Swarmflow 有状态会话（agent_session / human_session）与 human 参与点 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_38_swarmflow-journal-persistence](features/agent_teams/F_38_swarmflow-journal-persistence.md) | F | Swarmflow Resume Journal 落盘接线与 sessions/workflows 目录布局 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_38_team-permission-system](features/agent_teams/F_38_team-permission-system.md) | F | Team Permission System — leader-mediated ASK resolution | zhanglongmin | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_38_team-teammate-worktree-isolation-agenttool](features/agent_teams/F_38_team-teammate-worktree-isolation-agenttool.md) | F | Team teammate worktree 隔离对齐 AgentTool isolation | openJiuwen-bot | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_39_swarmflow-agent-worktree-isolation](features/agent_teams/F_39_swarmflow-agent-worktree-isolation.md) | F | SwarmFlow agent 支持 worktree isolation | openJiuwen-bot | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_39_swarmflow-e2e-hardening](features/agent_teams/F_39_swarmflow-e2e-hardening.md) | F | Swarmflow 端到端验证与四项健壮性修复 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_40_swarmflow-journal-wal-and-program-order](features/agent_teams/F_40_swarmflow-journal-wal-and-program-order.md) | F | Swarmflow Journal:program-order 落盘 + 崩溃durable WAL + 原子/异步 I/O | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_41_async-tool-control-and-spill](features/agent_teams/F_41_async-tool-control-and-spill.md) | F | 异步工具框架路线一：统一 ID + 管控工具 + 磁盘溢写（DAB） | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_42_swarmflow-tool-claude-code-alignment](features/agent_teams/F_42_swarmflow-tool-claude-code-alignment.md) | F | Swarmflow 工具对齐 Claude Code:提示词集中化 + 接口扩展 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_43_swarmflow-pause-resume](features/agent_teams/F_43_swarmflow-pause-resume.md) | F | Swarmflow 真实 pause/resume 中断恢复 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_44_swarmflow-worker-not-teammate-no-db](features/agent_teams/F_44_swarmflow-worker-not-teammate-no-db.md) | F | Swarmflow Worker 不是 Teammate：移除 DB roster 写入与 team_backend 注入 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_45_tiny-agent](features/agent_teams/F_45_tiny-agent.md) | F | Tiny Agent：随时唤起的极简 native harness | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_46_info-layering-attachment-and-inbound-xml](features/agent_teams/F_46_info-layering-attachment-and-inbound-xml.md) | F | 信息分层优化：动态 section 改挂 attachment + 入站消息 XML 化 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_47_swarmflow-concurrency-governor](features/agent_teams/F_47_swarmflow-concurrency-governor.md) | F | Swarmflow 三层并发治理（ConcurrencyGovernor） | chenchunzhou | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_48_swarmflow-inline-script-execution](features/agent_teams/F_48_swarmflow-inline-script-execution.md) | F | Swarmflow 内联 script 执行 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_49_member-desc-prompt-split-and-spec-unification](features/agent_teams/F_49_member-desc-prompt-split-and-spec-unification.md) | F | 成员 desc/prompt 二分与 spec 归一 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_50_hitt-contract-roster-split-and-finish-md-externalization](features/agent_teams/F_50_hitt-contract-roster-split-and-finish-md-externalization.md) | F | HITT 契约/名册按生命周期拆分 + 补完 HITT/Bridge 外置化 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_51_external-cli-inbound-xml-and-tag-notice-relocation](features/agent_teams/F_51_external-cli-inbound-xml-and-tag-notice-relocation.md) | F | 外部 CLI 入站渲染统一为 XML + tag 说明就近归属 build_team_static_sections | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_52_unify-member-roster-and-static-sections](features/agent_teams/F_52_unify-member-roster-and-static-sections.md) | F | 统一成员名册 + 团队 section 全静态化 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_53_self-only-stale-nudge-minimal-and-append](features/agent_teams/F_53_self-only-stale-nudge-minimal-and-append.md) | F | Self-Only Stale-Task Nudge：收敛渲染、精简载荷、接续投递 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_54_reassign-via-revoke-event-and-one-active-claim](features/agent_teams/F_54_reassign-via-revoke-event-and-one-active-claim.md) | F | 基于 TASK_REVOKED 事件的任务改派 + 一成员一活跃认领 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_55_create-task-atomic-graph-and-depended-by-contract](features/agent_teams/F_55_create-task-atomic-graph-and-depended-by-contract.md) | F | create_task 原子图创建 + depended_by 仅指已有任务的契约 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_56_task-level-signals-replace-member-cancel](features/agent_teams/F_56_task-level-signals-replace-member-cancel.md) | F | 任务级信号取代 member 级 cancel（改派原子化 + 取消/编辑轻量化） | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_57_tool-variants-and-templated-descriptions](features/agent_teams/F_57_tool-variants-and-templated-descriptions.md) | F | Tool Variants + Templated Descriptions（dispatch_mode 进入工具装配） | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_59_condition-named-task-state-machine-with-verify-gate](features/agent_teams/F_59_condition-named-task-state-machine-with-verify-gate.md) | F | 条件命名任务状态机 + 验证闸（设计稿，待评审） | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_60_native-harness-pause-abort-resume](features/agent_teams/F_60_native-harness-pause-abort-resume.md) | F | F_60 NativeHarness pause / abort / resume：iteration 级语义与原地续跑 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_61_cold-resume-across-stop-start](features/agent_teams/F_61_cold-resume-across-stop-start.md) | F | F_61 pause → stop → start 的冷恢复续跑 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_62_scheduled-dispatch-runtime-and-review-voting](features/agent_teams/F_62_scheduled-dispatch-runtime-and-review-voting.md) | F | 调度模式 runtime + 评审投票 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_63_scheduler-message-templating-and-delivery-render](features/agent_teams/F_63_scheduler-message-templating-and-delivery-render.md) | F | 调度器消息模板 + 投递时渲染 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_64_message-channel-policy-and-content-size-guard](features/agent_teams/F_64_message-channel-policy-and-content-size-guard.md) | F | 消息通道纪律：按内容形态分流 + `content` 硬上限 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_65_runtime-idle-clock-stall-nudge](features/agent_teams/F_65_runtime-idle-clock-stall-nudge.md) | F | 运行时 idle 计时驱动的停滞唤醒（autonomous） | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_66_swarmflow-real-token-budget-enforcement](features/agent_teams/F_66_swarmflow-real-token-budget-enforcement.md) | F | Swarmflow token budget：真实用量 + 硬约束落地 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_67_intelli-router-allocation-strategy](features/agent_teams/F_67_intelli-router-allocation-strategy.md) | F | IntelliRouter Allocation Strategy | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_68_member-identity-out-of-prompt-prefix](features/agent_teams/F_68_member-identity-out-of-prompt-prefix.md) | F | per-member 内容移出系统提示词前缀（team_identity attachment） | 待确认 | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_69_cwd-workspace-project-root-separation](features/agent_teams/F_69_cwd-workspace-project-root-separation.md) | F | cwd / workspace / project_root 三层解绑 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_69_stale-sweep-covers-assigned-unstarted-tasks](features/agent_teams/F_69_stale-sweep-covers-assigned-unstarted-tasks.md) | F | 已指派未开工的任务：自催扫描面覆盖 + 首启板巡视 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_70_team-context-into-history](features/agent_teams/F_70_team-context-into-history.md) | F | 团队上下文改走对话历史：数据产生时插入，只插不删，基线持久化 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_71_input-batch-hook-and-superseded-board-drop](features/agent_teams/F_71_input-batch-hook-and-superseded-board-drop.md) | F | F_71 输入批次钩子与被覆盖看板的剔除 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_72_nested-team-note-inside-annotated-block](features/agent_teams/F_72_nested-team-note-inside-annotated-block.md) | F | 入站 XML 层级化：`<team-note>` 嵌进它所修饰的块 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_73_avatar-controller-channel-separation](features/agent_teams/F_73_avatar-controller-channel-separation.md) | F | Avatar 的控制者通道与团队 `user` 分离 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_73_reviewer-feedback-skill-evolution-boundaries](features/agent_teams/F_73_reviewer-feedback-skill-evolution-boundaries.md) | F | Reviewer Feedback 驱动的 Skill 演进边界 | 2401_87256159 | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_73_reviewer-role-split-and-flexible-verification](features/agent_teams/F_73_reviewer-role-split-and-flexible-verification.md) | F | 判断者角色拆分与弹性验证 | openJiuwen-bot | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_74_leader-member-activity-and-team-idle](features/agent_teams/F_74_leader-member-activity-and-team-idle.md) | F | F_74 Leader 侧成员活动登记与 team-idle 信号 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_75_fork-context-inheritance](features/agent_teams/F_75_fork-context-inheritance.md) | F | 团队 Fork 上下文继承 | dunphy1 | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_76_fork-checkpoint-persistence](features/agent_teams/F_76_fork-checkpoint-persistence.md) | F | Checkpoint 持久化 | dunphy1 | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_76_leader-progressive-policy-disclosure](features/agent_teams/F_76_leader-progressive-policy-disclosure.md) | F | Leader 协同准则的渐进式披露 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_77_team-idle-requires-a-settled-task-board](features/agent_teams/F_77_team-idle-requires-a-settled-task-board.md) | F | F_77 team.idle 追加任务板条件 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_78_steering-batch-quota-hook](features/agent_teams/F_78_steering-batch-quota-hook.md) | F | F_78 steering 消费配额钩子：每次 drain 取多少由 rail 现场决定 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_79_team-scoped-skill-library-and-visibility](features/agent_teams/F_79_team-scoped-skill-library-and-visibility.md) | F | Team 场景 Skill 单点化：一份库 + 可见性声明 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_80_fork-identity-conversion](features/agent_teams/F_80_fork-identity-conversion.md) | F | Fork 身份转换：继承上下文后显式声明当前身份 | sodawlh | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_80_task-loop-timeout-contract](features/agent_teams/F_80_task-loop-timeout-contract.md) | F | F_80 Task-loop timeout contract | ldstyle8 | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_81_agent-template-snapshot-loading](features/agent_teams/F_81_agent-template-snapshot-loading.md) | F | F_81 AgentTemplate 快照加载 | openJiuwen-bot | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_81_disband-requires-explicit-intent](features/agent_teams/F_81_disband-requires-explicit-intent.md) | F | 解散团队只认显式意图 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_81_session-file-data-store](features/agent_teams/F_81_session-file-data-store.md) | F | Session 文件数据存储（message/task 正文外置） | hwxiajing | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_81_swarmflow-session-fork](features/agent_teams/F_81_swarmflow-session-fork.md) | F | SwarmFlow 有状态会话 fork（`agent_session` 上下文继承） | sodawlh | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_82_evolvable-workspace](features/agent_teams/F_82_evolvable-workspace.md) | F | 可演进 workspace（A 提示词 / B DB 值 / C tool 描述 三类文本演进） | hwxiajing | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_82_reassign-before-a-task-starts](features/agent_teams/F_82_reassign-before-a-task-starts.md) | F | 未开工的任务也能改派 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_83_agent-tier-rail-split](features/agent_teams/F_83_agent-tier-rail-split.md) | F | agent 层 span 与 team 增量拆成两个独立 rail | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_83_session-ddl-under-write-lock](features/agent_teams/F_83_session-ddl-under-write-lock.md) | F | Session 动态表 DDL 收编进 DbSessions 写锁 | hwxiajing | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_84_task-creation-starts-members](features/agent_teams/F_84_task-creation-starts-members.md) | F | 创建任务即拉起成员，round-idle 再对账一次 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_85_block-c-member-directory-linker](features/agent_teams/F_85_block-c-member-directory-linker.md) | F | Block C：成员目录链接器（member-directory linker） | hwxiajing | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_86_swarmflow-verify-primitive](features/agent_teams/F_86_swarmflow-verify-primitive.md) | F | Swarmflow 验证原语 verify()：把任务验收机制抽象为可脚本调用的原语 | sodawlh | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_87_swarmflow-run-id-isolation-and-dual-budget](features/agent_teams/F_87_swarmflow-run-id-isolation-and-dual-budget.md) | F | Swarmflow run_id 隔离、缓存重建与双层 Budget | chenchunzhou | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_88_swarmflow-relaunch-kind-and-seal-pause-semantics](features/agent_teams/F_88_swarmflow-relaunch-kind-and-seal-pause-semantics.md) | F | Swarmflow relaunch_kind 信号与 seal/pause 终态语义 | chenchunzhou | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_89_team-shared-deliverables-outputs](features/agent_teams/F_89_team-shared-deliverables-outputs.md) | F | F_89：团队共享产物目录（outputs）与 .team 路由废止 | hwxiajing | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_94_external-harness-protocol](features/agent_teams/F_94_external-harness-protocol.md) | F | Third-party Agent Harness Protocol | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_95_dsh-external-harness-adapter](features/agent_teams/F_95_dsh-external-harness-adapter.md) | F | DSH External Harness Adapter | 待确认 | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_96_protocol-harness-providers-and-member-migration](features/agent_teams/F_96_protocol-harness-providers-and-member-migration.md) | F | Protocol Harness Providers 与 Claude Code / Codex 成员迁移 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_96_swarmflow-worker-name-stability-and-isolation-sig](features/agent_teams/F_96_swarmflow-worker-name-stability-and-isolation-sig.md) | F | Swarmflow worker 成员名稳定化与 isolation 入签名 | hwxiajing | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_97_native-harness-protocol-adapter](features/agent_teams/F_97_native-harness-protocol-adapter.md) | F | NativeHarness 公共协议适配 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_98_native-checkpoint-and-endpoint-recovery](features/agent_teams/F_98_native-checkpoint-and-endpoint-recovery.md) | F | NativeHarness 冷恢复与原端点重连恢复 | alan_cheng | 待核实 |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [F_99_dsh-composition-capabilities](features/agent_teams/F_99_dsh-composition-capabilities.md) | F | DSH 启动能力适配与 SDK 升级 | alan_cheng | 待核实 |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [F_01_ask-user-otel-events](features/harness/F_01_ask-user-otel-events.md) | F | F_01 ask_user 跨中断 OTel 事件 | alan_cheng | 待核实 |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [F_01_task-scoped-web-research](features/harness/F_01_task-scoped-web-research.md) | F | F_01 任务级 Web 检索配置 | l_x_d | 待核实 |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [F_02_configured-paid-search](features/harness/F_02_configured-paid-search.md) | F | F_02 Configured Paid Search | m056838700 | 待核实 |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [F_02_genai-semconv-tool-spans](features/harness/F_02_genai-semconv-tool-spans.md) | F | GenAI 工具 Span 标准化 | alan_cheng | 待核实 |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [F_03_harness-providers-and-manifest-factory](features/harness/F_03_harness-providers-and-manifest-factory.md) | F | Harness Providers、DeepAgent IO Adapter 与 Manifest 工厂 | alan_cheng | 待核实 |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [F_04_authoritative-terminal-stream](features/harness/F_04_authoritative-terminal-stream.md) | F | F_04 Authoritative Terminal Stream | m056838700 | 待核实 |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [F_04_tool-result-llm-rendering](features/harness/F_04_tool-result-llm-rendering.md) | F | 工具结果面向模型的纯文本渲染 | alan_cheng | 待核实 |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [F_05_browser-task-integrity](features/harness/F_05_browser-task-integrity.md) | F | F_05 Browser Task Integrity | m056838700 | 待核实 |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [F_05_claude-turn-boundary-from-delivery-receipts](features/harness/F_05_claude-turn-boundary-from-delivery-receipts.md) | F | F_05 Claude Turn Boundaries from Delivery Receipts | alan_cheng | 待核实 |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [F_06_browser-execution-and-completion](features/harness/F_06_browser-execution-and-completion.md) | F | Browser Execution and Completion Boundaries | m056838700 | 待核实 |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [F_06_opt-in-stream-task-lifecycle](features/harness/F_06_opt-in-stream-task-lifecycle.md) | F | F_06 可选流式后台任务生命周期 | 待确认 | 待核实 |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [F_07_browser-jev-policy](features/harness/F_07_browser-jev-policy.md) | F | Browser Jev Policy with LLM Fallback | 待确认 | 待核实 |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [F_07_session-checkpointer-injection](features/harness/F_07_session-checkpointer-injection.md) | F | F_07 Session 级 checkpointer 注入 | 待确认 | 待核实 |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [F_07_third-party-harness-provider-packages](features/harness/F_07_third-party-harness-provider-packages.md) | F | 第三方 Harness Provider 包：entry point 发现与生成 skill | alan_cheng | 待核实 |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [F_08_browser-jev-handover](features/harness/F_08_browser-jev-handover.md) | F | Browser Jev Segmented Handover | 待确认 | 待核实 |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [F_08_provider-owned-model-config](features/harness/F_08_provider-owned-model-config.md) | F | Provider 自有的模型映射：`ModelChoice` + `model_config` | alan_cheng | 待核实 |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [F_09_auth-fallback-as-a-protocol-capability](features/harness/F_09_auth-fallback-as-a-protocol-capability.md) | F | 认证回退做成协议能力：`AUTH_FALLBACK` + 骨架统一流程 | alan_cheng | 待核实 |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [F_09_browser-runtime-phase-contract](features/harness/F_09_browser-runtime-phase-contract.md) | F | Browser runtime phase contracts and verified handover | 待确认 | 待核实 |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [F_10_browser-runtime-simplification](features/harness/F_10_browser-runtime-simplification.md) | F | Browser runtime simplification and shared execution facts | 待确认 | 待核实 |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [F_10_hot-replacing-installed-providers](features/harness/F_10_hot-replacing-installed-providers.md) | F | 已安装 provider 的热替换：按 RECORD 指纹重新导入 | alan_cheng | 待核实 |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [F_11_browser-p0-closure](features/harness/F_11_browser-p0-closure.md) | F | Browser P0 closure after runtime simplification | 待确认 | 待核实 |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [F_12_browser-jev-shared-observation](features/harness/F_12_browser-jev-shared-observation.md) | F | Shared observation and bounded Jev coverage after September 24 replay | 待确认 | 待核实 |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [F_13_browser-local-decision-loop](features/harness/F_13_browser-local-decision-loop.md) | F | Browser local decision loop and shared observation lifecycle | 待确认 | 待核实 |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [F_14_browser-model-usage-summary](features/harness/F_14_browser-model-usage-summary.md) | F | Browser model usage at task completion | 待确认 | 待核实 |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [F_15_browser-jev-decision-context](features/harness/F_15_browser-jev-decision-context.md) | F | Browser Jev decision context and handover repairs | 待确认 | 待核实 |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [F_16_browser-lean-guards](features/harness/F_16_browser-lean-guards.md) | F | Browser lean guards: general guarantees instead of special cases | 待确认 | 待核实 |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [F_17_browser-runtime-reduction](features/harness/F_17_browser-runtime-reduction.md) | F | Browser runtime reduction | 待确认 | 待核实 |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [F_18_browser-receipts-and-local-continuity](features/harness/F_18_browser-receipts-and-local-continuity.md) | F | Browser receipts, observation reuse and local continuity | 待确认 | 待核实 |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [F_19_browser-observation-first-results](features/harness/F_19_browser-observation-first-results.md) | F | Browser observation-first results | 待确认 | 待核实 |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [F_20_react-iteration-limit](features/harness/F_20_react-iteration-limit.md) | F | F_20 ReAct 迭代耗尽后的结构化结果 | openJiuwen-bot | 待核实 |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [F_21_browser-decision-observation-handoff](features/harness/F_21_browser-decision-observation-handoff.md) | F | Browser decision observation and local handoff | 待确认 | 待核实 |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [F_21_cua-desktop-subagent](features/harness/F_21_cua-desktop-subagent.md) | F | cua_agent desktop subagent | kwangyyinc | 待核实 |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [F_22_agent-template-card-and-async-loader](features/harness/F_22_agent-template-card-and-async-loader.md) | F | AgentTemplate 卡片与异步加载器 | alan_cheng | 待核实 |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [F_22_browser-receipts-and-local-recovery](features/harness/F_22_browser-receipts-and-local-recovery.md) | F | Browser receipts and local recovery | 待确认 | 待核实 |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [F_22_cli-jiuwen-memory-rail-mount-and-switch](features/harness/F_22_cli-jiuwen-memory-rail-mount-and-switch.md) | F | F_22 CLI 挂载 JiuwenMemoryRail 与启用开关 | huangyuzhe | 待核实 |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [F_23_browser-reader-admission-and-stale-recovery](features/harness/F_23_browser-reader-admission-and-stale-recovery.md) | F | Browser reader admission and stale observation recovery | 待确认 | 待核实 |
| `harness`（历史登记映射） | `openjiuwen/harness/tools/tool_discovery/bm25.py`（files）<br>`openjiuwen/harness/rails/progressive_tool_rail.py`（files）<br>`openjiuwen/harness`（历史模块声明） | [F_23_progressive-tool-discovery-metadata](features/harness/F_23_progressive-tool-discovery-metadata.md) | F | 渐进式工具发现元数据 | MengHan18 | 无独立 D：复用现有渐进式工具发现架构，仅增加向后兼容的卡片元数据扩展点 |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [F_24_browser-dispatch-facts-and-local-recovery](features/harness/F_24_browser-dispatch-facts-and-local-recovery.md) | F | Browser dispatch facts and local recovery | 待确认 | 待核实 |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [F_25_browser-local-capabilities-and-recovery](features/harness/F_25_browser-local-capabilities-and-recovery.md) | F | Browser local capabilities and recovery | 待确认 | 待核实 |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [F_26_browser-fact-handoff-and-stream-diagnostics](features/harness/F_26_browser-fact-handoff-and-stream-diagnostics.md) | F | Browser fact handoff and stream diagnostics | ShowHsiang | 待核实 |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [F_26_prompt-attachment-event-agent-loop](features/harness/F_26_prompt-attachment-event-agent-loop.md) | F | Prompt Attachment Agent Loop 事件接入 | yangzequ | 待核实 |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [F_27_browser-local-intent-and-reader-decisions](features/harness/F_27_browser-local-intent-and-reader-decisions.md) | F | Browser local intent continuity and reader decisions | ShowHsiang | 待核实 |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [F_27_tool-registration-event-bridge](features/harness/F_27_tool-registration-event-bridge.md) | F | tool.register 启动工具登记桥接 | 待确认 | 待核实 |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [F_28_browser-source-and-local-continuity](features/harness/F_28_browser-source-and-local-continuity.md) | F | Browser source retention and local continuity after develop integration | ShowHsiang | 待核实 |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [F_28_subagent-registration-event-bridge](features/harness/F_28_subagent-registration-event-bridge.md) | F | agent.register 启动 SubAgent 登记桥接 | 待确认 | 待核实 |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [F_29_browser-shared-state-and-source-delivery](features/harness/F_29_browser-shared-state-and-source-delivery.md) | F | Browser shared-state lifecycle and complete retained-source delivery | ShowHsiang | 待核实 |
| `agent-evolving/ttse`（历史登记映射） | `openjiuwen/agent_evolving/ttse/config.py`（files）<br>`openjiuwen/agent_evolving/ttse/stores.py`（files）<br>`openjiuwen/agent_evolving/ttse/index.py`（files）<br>`openjiuwen/agent_evolving/ttse`（历史模块声明） | [S_01_ttse-bank](specs/agent_evolving/S_01_ttse-bank.md) | S | TTSE 经验库容量与写入契约 | xinyang_bali | — |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [S_01_public-api-and-spec-flow](specs/agent_teams/S_01_public-api-and-spec-flow.md) | S | S_01 公开 API 表面与 Spec 流 | alan_cheng | — |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [S_02_team-agent-architecture](specs/agent_teams/S_02_team-agent-architecture.md) | S | TeamAgent 架构规约 | alan_cheng | — |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [S_03_coordination-protocol](specs/agent_teams/S_03_coordination-protocol.md) | S | Coordination Protocol | alan_cheng | — |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [S_04_session-and-recovery](specs/agent_teams/S_04_session-and-recovery.md) | S | Session and Recovery | alan_cheng | — |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [S_05_member-spawn-and-stream](specs/agent_teams/S_05_member-spawn-and-stream.md) | S | Member Spawn 与 Stream 控制 | alan_cheng | — |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [S_06_runtime-pool-dispatch](specs/agent_teams/S_06_runtime-pool-dispatch.md) | S | Runtime Pool & Dispatch | alan_cheng | — |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [S_07_interaction-views-and-hitt](specs/agent_teams/S_07_interaction-views-and-hitt.md) | S | Interaction Views and HITT Runtime Surface | alan_cheng | — |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [S_08_team-tools-contract](specs/agent_teams/S_08_team-tools-contract.md) | S | Team Tools Contract | alan_cheng | — |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [S_09_prompts-and-rails](specs/agent_teams/S_09_prompts-and-rails.md) | S | Prompts 与 Team Rails | alan_cheng | — |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [S_10_messager-transport](specs/agent_teams/S_10_messager-transport.md) | S | S_10 Messager 传输层与注册表 | alan_cheng | — |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [S_11_models-pool-and-allocation](specs/agent_teams/S_11_models-pool-and-allocation.md) | S | Models Pool and Allocation | alan_cheng | — |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [S_12_schema-data-models](specs/agent_teams/S_12_schema-data-models.md) | S | Schema Data Models | alan_cheng | — |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [S_13_team-workspace](specs/agent_teams/S_13_team-workspace.md) | S | Team Workspace | alan_cheng | — |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [S_14_monitor-and-observability](specs/agent_teams/S_14_monitor-and-observability.md) | S | Monitor and Observability | alan_cheng | — |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [S_15_cli-tui](specs/agent_teams/S_15_cli-tui.md) | S | Agent Teams CLI / TUI Spec | alan_cheng | — |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [S_16_top-level-utilities](specs/agent_teams/S_16_top-level-utilities.md) | S | Top-level Utilities | alan_cheng | — |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [S_17_team-plan](specs/agent_teams/S_17_team-plan.md) | S | Team.plan 运行时规约 | weichenhao | — |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [S_18_harness-interaction-contract](specs/agent_teams/S_18_harness-interaction-contract.md) | S | S_18 Harness 交互契约（HarnessProtocol / MemberRuntime） | alan_cheng | — |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [S_18_swarmflow-engine-and-worker](specs/agent_teams/S_18_swarmflow-engine-and-worker.md) | S | Swarmflow 引擎与 Worker 运行时规约 | alan_cheng | — |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [S_19_reliability-framework](specs/agent_teams/S_19_reliability-framework.md) | S | S_19 Reliability framework | alan_cheng | — |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [S_20_native-harness-async-tool-framework](specs/agent_teams/S_20_native-harness-async-tool-framework.md) | S | NativeHarness 异步工具框架运行时规约 | alan_cheng | — |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [S_21_swarmflow-concurrency-governor](specs/agent_teams/S_21_swarmflow-concurrency-governor.md) | S | Swarmflow 并发治理运行时规约 | chenchunzhou | — |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [S_22_scheduling-runtime](specs/agent_teams/S_22_scheduling-runtime.md) | S | Scheduling Runtime（调度模式运行时） | alan_cheng | — |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [S_23_agent-template-snapshot-loading](specs/agent_teams/S_23_agent-template-snapshot-loading.md) | S | S_23 AgentTemplate 快照加载 | openJiuwen-bot | — |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [S_23_session-file-data-store](specs/agent_teams/S_23_session-file-data-store.md) | S | Session 文件数据存储（message/task 正文外置） | hwxiajing | — |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [S_24_evolvable-workspace](specs/agent_teams/S_24_evolvable-workspace.md) | S | 可演进 workspace（A/B/C 三类文本演进机制） | hwxiajing | — |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [S_25_swarmflow-verify](specs/agent_teams/S_25_swarmflow-verify.md) | S | Swarmflow verify 原语规约 | sodawlh | — |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [S_26_team-shared-deliverables](specs/agent_teams/S_26_team-shared-deliverables.md) | S | 团队共享产物目录（Team Shared Deliverables） | hwxiajing | — |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [S_27_external-harness-member-runtime](specs/agent_teams/S_27_external-harness-member-runtime.md) | S | S_27 External Harness Member Runtime | alan_cheng | — |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [S_28_group-conversation-and-delegation](specs/agent_teams/S_28_group-conversation-and-delegation.md) | S | S_28 群聊输入与文件归档 | openJiuwen-bot | — |
| `agent-teams`（历史登记映射） | `openjiuwen/agent_teams`（历史模块声明） | [S_29_team-organization](specs/agent_teams/S_29_team-organization.md) | S | Team Organization | ZezeChang | — |
| `agent-foundation/session`（历史登记映射）<br>`agent-foundation/context-engine`（历史登记映射）<br>`agent-foundation/controller`（历史登记映射）<br>`agent-foundation/message-queue`（历史登记映射）<br>`a2a`（历史登记映射） | `openjiuwen/core/session/session_controller/scope.py`（files）<br>`openjiuwen/core/session/session_controller/chain_session.py`（files）<br>`openjiuwen/core/session/vcs/models.py`（files）<br>`openjiuwen/core/session/vcs/delta.py`（files）<br>`openjiuwen/core/session/vcs/adapter.py`（files）<br>`openjiuwen/core/context_engine/context_engine.py`（files）<br>`openjiuwen/core/controller/modules/intent_recognizer.py`（files）<br>`openjiuwen/core/runner/drunner/dmessage_queue/message_serializer.py`（files）<br>`openjiuwen/core/runner/runner_config.py`（files）<br>`openjiuwen/core/runner/drunner/dmessage_queue/message_queue_factory.py`（files）<br>`openjiuwen/core/runner/drunner/dmessage_queue/message_queue_fake.py`（files）<br>`openjiuwen/extensions/message_queue/message_queue_pulsar.py`（files）<br>`openjiuwen/extensions/a2a/a2a_agent_executor.py`（files）<br>`openjiuwen/core/session`（历史模块声明）<br>`openjiuwen/core/context_engine`（历史模块声明）<br>`openjiuwen/core/controller`（历史模块声明）<br>`openjiuwen/core/runner/drunner/dmessage_queue`（历史模块声明）<br>`openjiuwen/extensions/a2a`（历史模块声明） | [S_01_runtime-data-compatibility](specs/core_runtime/S_01_runtime-data-compatibility.md) | S | 运行时身份、持久化与流式结束兼容规约 | alan_cheng | — |
| `agent-foundation/session`（历史登记映射）<br>`single-agent`（文档级关联）<br>`harness`（历史登记映射） | `openjiuwen/core/session/checkpointer/step_delta.py`（files）<br>`openjiuwen/core/session/checkpointer/step_storage.py`（files）<br>`openjiuwen/core/session/checkpointer/base.py`（files）<br>`openjiuwen/core/session/checkpointer/persistence.py`（files）<br>`openjiuwen/core/session/agent.py`（files）<br>`openjiuwen/core/single_agent/agents/react_agent.py`（files）<br>`openjiuwen/harness/rails/task_planning_rail.py`（files）<br>`openjiuwen/core/session/checkpointer`（历史模块声明）<br>`openjiuwen/core/session`（历史模块声明）<br>`openjiuwen/core/single_agent/agents`（历史模块声明）<br>`openjiuwen/harness/rails`（历史模块声明） | [S_02_session-step-checkpoints](specs/core_runtime/S_02_session-step-checkpoints.md) | S | S_02 单 Agent 按 Step 断点续跑 | n993577028 | — |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [S_01_public-api-and-construction](specs/harness/S_01_public-api-and-construction.md) | S | S_01 公开 API 表面与构造流 | yangzequ | — |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [S_02_deep-agent-architecture](specs/harness/S_02_deep-agent-architecture.md) | S | S_02 DeepAgent 架构 | yangzequ | — |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [S_03_task-loop](specs/harness/S_03_task-loop.md) | S | S_03 TaskLoop 事件体系 | yangzequ | — |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [S_04_rails-contract](specs/harness/S_04_rails-contract.md) | S | S_04 Rails 契约 | yangzequ | — |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [S_05_tools-contract](specs/harness/S_05_tools-contract.md) | S | S_05 工具契约 | yangzequ | — |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [S_06_prompts-and-l10n](specs/harness/S_06_prompts-and-l10n.md) | S | S_06 Prompts 与 i18n | yangzequ | — |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [S_07_skill-library-state](specs/harness/S_07_skill-library-state.md) | S | S_07 Skill 库开关状态 | yangzequ | — |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [S_08_security-engine](specs/harness/S_08_security-engine.md) | S | S_08 安全引擎 | yangzequ | — |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [S_09_workspace](specs/harness/S_09_workspace.md) | S | S_09 Workspace | yangzequ | — |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [S_10_subagent-runtime](specs/harness/S_10_subagent-runtime.md) | S | S_10 SubAgent 运行时 | yangzequ | — |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [S_11_goal-and-evaluation](specs/harness/S_11_goal-and-evaluation.md) | S | S_11 Goal 与评估 | yangzequ | — |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [S_12_manifest-declarative-assembly](specs/harness/S_12_manifest-declarative-assembly.md) | S | S_12 Manifest 声明式装配 | yangzequ | — |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [S_13_resources-packages](specs/harness/S_13_resources-packages.md) | S | S_13 资源包加载（Plugin / AgentTemplate） | yangzequ | — |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [S_14_lsp-integration](specs/harness/S_14_lsp-integration.md) | S | S_14 LSP 集成 | yangzequ | — |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [S_15_cli-and-config](specs/harness/S_15_cli-and-config.md) | S | S_15 CLI 与配置 | yangzequ | — |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [S_16_kv-cache-subagent-lifecycle](specs/harness/S_16_kv-cache-subagent-lifecycle.md) | S | S_16 KV Cache 子代理生命周期 | MengHan18 | — |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [S_17_personal-context](specs/harness/S_17_personal-context.md) | S | S_17 Personal Context | yangzequ | — |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [S_18_subagents-and-lifecycle](specs/harness/S_18_subagents-and-lifecycle.md) | S | S_18 SubAgent 预设与生命周期 | yangzequ | — |
| `harness`（历史登记映射） | `openjiuwen/harness`（历史模块声明） | [S_19_harness-providers](specs/harness/S_19_harness-providers.md) | S | S_19 Harness Providers（协议实现、IO Adapter 与 Manifest 工厂） | alan_cheng | — |
| `harness`（历史登记映射） | `openjiuwen/harness/revert/manager.py`（files）<br>`openjiuwen/harness/revert/rail.py`（files）<br>`openjiuwen/harness/revert/planning.py`（files）<br>`openjiuwen/harness/revert/models.py`（files）<br>`openjiuwen/harness/revert/store.py`（files）<br>`openjiuwen/harness/revert/tool.py`（files）<br>`openjiuwen/harness/revert/dependencies.py`（files）<br>`openjiuwen/harness/revert/workspace.py`（files）<br>`openjiuwen/harness/revert/external.py`（files）<br>`openjiuwen/harness/revert/manifest.py`（files）<br>`openjiuwen/harness/revert/objects.py`（files）<br>`openjiuwen/harness/revert/effects.py`（files）<br>`openjiuwen/harness/revert/lock.py`（files）<br>`openjiuwen/harness/revert/presentation.py`（files）<br>`openjiuwen/harness/revert/reasons.py`（files）<br>`openjiuwen/harness`（历史模块声明） | [S_20_tool-undo](specs/harness/S_20_tool-undo.md) | S | S_20 工具操作撤销（记录、撤销单与确认后执行） | Song Haoran | — |
| `agent-foundation/llm` | `openjiuwen/core/foundation/llm/reasoning.py`（files） | [S_01_chat-effort-templates](specs/llm/S_01_chat-effort-templates.md) | S | 自定义 Chat 推理参数编码契约 | lizhiyuan | — |
| `symphony` | `openjiuwen/symphony/tree_engine.py`（files）<br>`openjiuwen/symphony/discovery/skillfs.py`（files） | [S_01_taxonomy-build-budget](specs/symphony/S_01_taxonomy-build-budget.md) | S | 分类索引构建预算 | lin-xiaoyu | — |
| `symphony` | `openjiuwen/symphony/__init__.py`（files）<br>`openjiuwen/symphony/graph_engine.py`（files）<br>`openjiuwen/symphony/orchestration/__init__.py`（files）<br>`openjiuwen/symphony/orchestration/contracts.py`（files）<br>`openjiuwen/symphony/orchestration/routing.py`（files）<br>`openjiuwen/symphony/orchestration/service.py`（files）<br>`tests/unit_tests/symphony/test_task_tier_routing.py`（files）<br>`openjiuwen/symphony/README.md`（files） | [S_02_compose-experience](specs/symphony/S_02_compose-experience.md) | S | 自动路由中的编排经验与请求内续规划 | lin-xiaoyu | — |

[模块概览与架构](architecture/INDEX.md)
# D/F/B/S 文档总索引

由 sync_documents.py 从文档 frontmatter 自动生成；请修改源文档后重新生成，不手工维护。

按模块分组；跨模块文档在各相关分组展示。

## 模块导航

| 模块 |
|---|
| [agent-teams](#module-agent-teams) |
| [agent_evolving](#module-agent_evolving) |
| [agent_evolving/trajectory](#module-agent_evolving-trajectory) |
| [agent_evolving/ttse](#module-agent_evolving-ttse) |
| [agent_teams](#module-agent_teams) |
| [agent_teams/workflow](#module-agent_teams-workflow) |
| [core.runner.resources_manager](#module-core-runner-resources_manager) |
| [core.session.tracer](#module-core-session-tracer) |
| [core/context_engine](#module-core-context_engine) |
| [core/controller](#module-core-controller) |
| [core/foundation/llm](#module-core-foundation-llm) |
| [core/foundation/llm/model_clients](#module-core-foundation-llm-model_clients) |
| [core/foundation/tool](#module-core-foundation-tool) |
| [core/runner/drunner/dmessage_queue](#module-core-runner-drunner-dmessage_queue) |
| [core/session](#module-core-session) |
| [core/session/tracer](#module-core-session-tracer) |
| [core/single_agent](#module-core-single_agent) |
| [core/sys_operation](#module-core-sys_operation) |
| [core/workflow](#module-core-workflow) |
| [agent_teams/extensions](#module-agent_teams-extensions) |
| [agent_teams/group_chat](#module-agent_teams-group_chat) |
| [agent_teams/harness](#module-agent_teams-harness) |
| [agent_teams/memory](#module-agent_teams-memory) |
| [agent_teams/observability](#module-agent_teams-observability) |
| [agent_teams/rails](#module-agent_teams-rails) |
| [agent_teams/tools](#module-agent_teams-tools) |
| [agent_teams/workflow](#module-agent_teams-workflow) |
| [core](#module-core) |
| [core.extension](#module-core-extension) |
| [core.runner.resources_manager](#module-core-runner-resources_manager) |
| [core.session.tracer](#module-core-session-tracer) |
| [core/common/security](#module-core-common-security) |
| [core/context_engine](#module-core-context_engine) |
| [core/controller](#module-core-controller) |
| [core/events](#module-core-events) |
| [core/foundation/llm](#module-core-foundation-llm) |
| [core/foundation/llm/model_clients](#module-core-foundation-llm-model_clients) |
| [core/foundation/tool](#module-core-foundation-tool) |
| [core/foundation/tool/mcp](#module-core-foundation-tool-mcp) |
| [core/runner/callback](#module-core-runner-callback) |
| [core/runner/drunner/dmessage_queue](#module-core-runner-drunner-dmessage_queue) |
| [core/session](#module-core-session) |
| [core/session/checkpointer](#module-core-session-checkpointer) |
| [core/session/tracer](#module-core-session-tracer) |
| [core/single_agent](#module-core-single_agent) |
| [core/single_agent/agents](#module-core-single_agent-agents) |
| [core/sys_operation](#module-core-sys_operation) |
| [core/workflow](#module-core-workflow) |
| [extensions](#module-extensions) |
| [extensions.tracer_otel](#module-extensions-tracer_otel) |
| [extensions/a2a](#module-extensions-a2a) |
| [extensions/observability](#module-extensions-observability) |
| [extensions/tracer_otel](#module-extensions-tracer_otel) |
| [harness](#module-harness) |
| [harness/moa](#module-harness-moa) |
| [harness/observability](#module-harness-observability) |
| [harness/personal_context](#module-harness-personal_context) |
| [harness/prompts/tools](#module-harness-prompts-tools) |
| [harness/rails](#module-harness-rails) |
| [harness/subagents](#module-harness-subagents) |
| [harness/tools/browser_move](#module-harness-tools-browser_move) |
| [harness/tools/browser_move/decision](#module-harness-tools-browser_move-decision) |
| [harness/tools/browser_move/playwright_runtime](#module-harness-tools-browser_move-playwright_runtime) |
| [harness/tools/shell](#module-harness-tools-shell) |
| [harness/tools/subagent](#module-harness-tools-subagent) |
| [harness_providers](#module-harness_providers) |
| [symphony/shared/fingerprint](#module-symphony-shared-fingerprint) |
| [harness/observability](#module-harness-observability) |
| [harness/rails](#module-harness-rails) |
| [harness/rails/evolution](#module-harness-rails-evolution) |
| [harness/rails/memory](#module-harness-rails-memory) |
| [harness/rails/skills](#module-harness-rails-skills) |
| [harness/security](#module-harness-security) |
| [harness/subagents](#module-harness-subagents) |
| [harness/task_loop](#module-harness-task_loop) |
| [harness/tools/browser_move](#module-harness-tools-browser_move) |
| [harness/tools/browser_move/decision](#module-harness-tools-browser_move-decision) |
| [harness/tools/browser_move/playwright_runtime](#module-harness-tools-browser_move-playwright_runtime) |
| [harness/tools/subagent](#module-harness-tools-subagent) |
| [harness/tools/worktree](#module-harness-tools-worktree) |
| [harness_providers](#module-harness_providers) |
| [symphony](#module-symphony) |
| [symphony/shared/fingerprint](#module-symphony-shared-fingerprint) |
| [tests/unit_tests/agent/react_agent](#module-tests-unit_tests-agent-react_agent) |
| [未分类](#module-unclassified) |

<a id="module-agent-teams"></a>

## agent-teams

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261216_1145_skill-retrieval-loop](bugfix/agent_teams/B_20261216_1145_skill-retrieval-loop.md) | B | 成员装配前异步准备检索目录 | lin-xiaoyu | 无独立 D：基于 JiuwenSwarm 反馈定位的跨仓缺陷，沿用现有装配接口与检索契约。 |

<a id="module-agent_evolving"></a>

## agent_evolving

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [SDD-0024](designs/proposals/SDD-0024-trajectory-projection-evolution-rl/design.md) | D | 轨迹投影：把 OTel 标准轨迹投影为自演进与在线 AgentRL 输入 | @alan_cheng | — |

<a id="module-agent_evolving-trajectory"></a>

## agent_evolving/trajectory

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [D-20261112-1120-goal-assessment-isolation](designs/active/D-20261112-1120-goal-assessment-isolation/design.md) | D | Goal 独立评估的轨迹与执行上下文隔离 | alan_cheng | — |
| [F_20261112_1120_goal-assessment-isolation](features/F_20261112_1120_goal-assessment-isolation.md) | F | Goal 评估调用的观测隔离实施 | alan_cheng | [D-20261112-1120-goal-assessment-isolation](designs/active/D-20261112-1120-goal-assessment-isolation/design.md) |
| [F_20261123_1139_trajectory-sequence-store](features/F_20261123_1139_trajectory-sequence-store.md) | F | 演进轨迹消息序列共享 | zhangzhongteng | 无独立 D：依据用户在本次任务中提供并要求执行的方案，无独立 D 文件。 |

<a id="module-agent_evolving-ttse"></a>

## agent_evolving/ttse

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261029_1036_ttse-consult-prerequisites](features/F_20261029_1036_ttse-consult-prerequisites.md) | F | TTSE 经验检索前置提示词约束 | xinyang_bali | 无独立 D：根据用户明确要求加强复杂任务及使用 skill 前的经验检索提示词，属于局部提示词调整，无独立设计。 |
| [F_20261031_1022_ttse-unbounded-bank](features/F_20261031_1022_ttse-unbounded-bank.md) | F | 移除 TTSE 经验库条数上限 | xinyang_bali | 无独立 D：用户明确要求取消 max_facts 和 max_tips 上限，属于局部配置和写入策略调整，无独立设计。 |
| [S_01_ttse-bank](specs/agent_evolving/S_01_ttse-bank.md) | S | TTSE 经验库容量与写入契约 | xinyang_bali | — |

<a id="module-agent_teams"></a>

## agent_teams

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [D-20261110-1839-leader-external-harness](designs/active/D-20261110-1839-leader-external-harness/design.md) | D | Leader 三方 Harness 插拔设计方案 | alan_cheng | — |
| [D-20261110-1903-team-goal-mode](designs/active/D-20261110-1903-team-goal-mode/design.md) | D | Team Leader 与成员 Goal 模式设计方案 | alan_cheng | — |
| [D-20261121-0832-group-member-notification](designs/proposals/D-20261121-0832-group-member-notification/design.md) | D | 群聊成员通知入口设计方案 | weichenhao | — |
| [D-20261125-1052-team-reliability-harness-events](designs/archive/D-20261125-1052-team-reliability-harness-events/design.md) | D | Team 可靠性检测器与成员 Harness 创建扩展事件 | zhanglongmin | — |
| [D-20261125-1414-team-stopped-approval-recovery](designs/active/D-20261125-1414-team-stopped-approval-recovery/design.md) | D | 恢复阻塞持久化团队完成的审批邮箱 | MaxMadMax | — |
| [D-20261125-1725-team-prompt-event-identity](designs/active/D-20261125-1725-team-prompt-event-identity/design.md) | D | Team 子 Agent Prompt 事件与复合身份恢复设计方案 | yangzequ | — |
| [D-20261126-1704-team-lifecycle-boundaries](designs/active/D-20261126-1704-team-lifecycle-boundaries/design.md) | D | 收敛通知关闭与审批恢复接管边界 | MaxMadMax | — |
| [SDD-0011](designs/archive/SDD-0011-evolvable-team-workspace/design.md) | D | 可演进 Team 工作区 | @xiajing | — |
| [SDD-0015](designs/proposals/SDD-0015-agent-team-scheduled-dispatch/design.md) | D | AgentTeam 调度模式：任务图驱动的低通信协同与验证闭环 | @alan_cheng | — |
| [SDD-0016](designs/archive/SDD-0016-third-party-agent-reliability/design.md) | D | 三方 Agent 可靠性设计 | @zhanglongmin | — |
| [SDD-0018](designs/archive/SDD-0018-swarmflow-team-runtime-binding/design.md) | D | Swarmflow 启停与 Team 生命周期联动（小飞机控灯 / 恢复裁决 / 冷启动续跑） | @chenchunzhou | — |
| [SDD-0019](designs/proposals/SDD-0019-team-model-group/design.md) | D | Team 模式模型组接入与成员模型分配 | @<huanghao> | — |
| [SDD-0022](designs/proposals/SDD-0022-trajectory-observability-framework/design.md) | D | 轨迹观测框架：基于 OTel GenAI 语义约定的 Harness 与 Team 轨迹采集和处理 | @alan_cheng | — |
| [SDD-0030](designs/proposals/SDD-0030-swarmflow-agent-group-expert-worker/design.md) | D | Swarmflow 专家 worker：agent_template 算子参数复用专家团成员 | @chenchunzhou | — |
| [SDD-0031](designs/proposals/SDD-0031-teammate-swarmflow-orchestration/design.md) | D | 集群模式teammate支持swarmflow工具 | @xiajing | — |
| [agent_swarm_overview](designs/agent_teams/agent_swarm_overview.md) | D | Agent Swarm（Agent Team）特性文档 | alan_cheng | — |
| [architecture_cn](designs/agent_teams/architecture_cn.md) | D | AgentTeam 架构文档 | alan_cheng | — |
| [F_01_coordination-protocol-cleanup](features/agent_teams/F_01_coordination-protocol-cleanup.md) | F | Coordination Protocol Cleanup | alan_cheng | 待核实 |
| [F_02_member-attributed-streaming](features/agent_teams/F_02_member-attributed-streaming.md) | F | Member-Attributed Streaming | alan_cheng | 待核实 |
| [F_03_drop-factory-lifecycle-wrappers](features/agent_teams/F_03_drop-factory-lifecycle-wrappers.md) | F | Drop factory.py: lifecycle wrappers fold into runtime/ | alan_cheng | 待核实 |
| [F_04_hitt-human-in-the-team](features/agent_teams/F_04_hitt-human-in-the-team.md) | F | HITT — Human in the Team | alan_cheng | 待核实 |
| [F_05_lifecycle-finalize-relocation](features/agent_teams/F_05_lifecycle-finalize-relocation.md) | F | Lifecycle Finalize Relocation: kernel → runtime manager + warm-path removal | alan_cheng | 待核实 |
| [F_06_name-old-session-recover](features/agent_teams/F_06_name-old-session-recover.md) | F | run_agent_team* input contract collapse to `spec+new_session` / `name+old_session` | alan_cheng | 待核实 |
| [F_07_bridge-agent](features/agent_teams/F_07_bridge-agent.md) | F | Bridge Agent — 桥接外部独立 Agent | 待确认 | 待核实 |
| [F_07_team-completion-events](features/agent_teams/F_07_team-completion-events.md) | F | Team Completion Events | alan_cheng | 待核实 |
| [F_08_default-team-mode-hybrid](features/agent_teams/F_08_default-team-mode-hybrid.md) | F | 默认 team_mode 从 predefined 改为 hybrid | alan_cheng | 待核实 |
| [F_09_team-stream-logging](features/agent_teams/F_09_team-stream-logging.md) | F | Team Stream Logging | alan_cheng | 待核实 |
| [F_100_harness-system-prompt-modes](features/agent_teams/F_100_harness-system-prompt-modes.md) | F | Codex / DSH 系统提示词保留与替换模式 | alan_cheng | 待核实 |
| [F_100_swarmflow-verify-fork-progress-events](features/agent_teams/F_100_swarmflow-verify-fork-progress-events.md) | F | Swarmflow verify/fork 结构化进度事件（VERIFY_STARTED/COMPLETED + fork 父标识） | hwxiajing | 待核实 |
| [F_100_team-extension-wiring](features/agent_teams/F_100_team-extension-wiring.md) | F | Team 扩展机制接入（契约层 + 成员侧接线） | zhanglongmin | 待核实 |
| [F_100_team-extension-wiring](features/agent_teams/F_100_team-extension-wiring.md) | F | Team 扩展机制接入（契约层 + 成员侧接线） | zhanglongmin | [D-20261125-1951-team-extension-mechanism](designs/archive/D-20261125-1951-team-extension-mechanism/design.md) |
| [F_101_portable-skills-for-external-harnesses](features/agent_teams/F_101_portable-skills-for-external-harnesses.md) | F | 三方 Harness 的 Portable Skills | alan_cheng | 待核实 |
| [F_109_send-message-recipient-parameter-split](features/agent_teams/F_109_send-message-recipient-parameter-split.md) | F | `send_message` 收件参数分离 | alan_cheng | 待核实 |
| [F_10_temporary-leader-clean-team-stream-end](features/agent_teams/F_10_temporary-leader-clean-team-stream-end.md) | F | 临时团队 leader clean_team 后确定性结束自身 stream | alan_cheng | 待核实 |
| [F_110_genai-semconv-canonicalization](features/agent_teams/F_110_genai-semconv-canonicalization.md) | F | GenAI Semantic Conventions 全链路统一 | alan_cheng | 待核实 |
| [F_110_swarmflow-team-runtime-binding](features/agent_teams/F_110_swarmflow-team-runtime-binding.md) | F | Swarmflow stop_all 与 progress script_path（team runtime binding 的 agent-core 侧） | chenchunzhou | 待核实 |
| [F_111_passive-human-member](features/agent_teams/F_111_passive-human-member.md) | F | F_111 — 被动人类成员与 tool call 透传协议 | alan_cheng | 待核实 |
| [F_112_group-conversation-and-delegation](features/agent_teams/F_112_group-conversation-and-delegation.md) | F | 群消息文件归档与成员通知 | openJiuwen-bot | 待核实 |
| [F_112_harness-protocol-trajectory-observation](features/agent_teams/F_112_harness-protocol-trajectory-observation.md) | F | F_112 三方 harness 成员的轨迹观测：协议事件驱动 | alan_cheng | 待核实 |
| [F_112_swarmflow-live-worker-activity](features/agent_teams/F_112_swarmflow-live-worker-activity.md) | F | Swarmflow 单轮 worker 实时活动（agent_activity） | openJiuwen-bot | 待核实 |
| [F_113_external-harness-builtin-model-selection](features/agent_teams/F_113_external-harness-builtin-model-selection.md) | F | F_113 三方 harness 成员的内置模型切换与 effort 调整 | alan_cheng | 待核实 |
| [F_113_swarmflow-worker-progressive-tool](features/agent_teams/F_113_swarmflow-worker-progressive-tool.md) | F | Swarmflow worker 渐进式工具暴露（team 级 opt-in） | chenchunzhou | 待核实 |
| [F_114_swarmflow-thirdparty-agent](features/agent_teams/F_114_swarmflow-thirdparty-agent.md) | F | Swarmflow 三方 Agent 接入（`options.agent_type` → Claude Code / Codex） | chenchunzhou | 待核实 |
| [F_114_team-tool-namespace-declaration](features/agent_teams/F_114_team-tool-namespace-declaration.md) | F | F_114 团队工具的命名空间声明：裸名归谁 | alan_cheng | 待核实 |
| [F_115_external-session-fork](features/agent_teams/F_115_external-session-fork.md) | F | 外部 swarmflow 会话的 fork（provider 原生分支） | chenchunzhou | 待核实 |
| [F_115_swarmflow-model-hint-fail-fast](features/agent_teams/F_115_swarmflow-model-hint-fail-fast.md) | F | Swarmflow Model Hint Fail-Fast（options-bag 值治理） | wangcan103 | 待核实 |
| [F_115_team-organization-develop-integration](features/agent_teams/F_115_team-organization-develop-integration.md) | F | Team Organization 合入 develop | ZezeChang | 待核实 |
| [F_116_summary-submission-closeout](features/agent_teams/F_116_summary-submission-closeout.md) | F | Summary Submission Closeout | ZezeChang | 待核实 |
| [F_116_swarmflow-thirdparty-model-source](features/agent_teams/F_116_swarmflow-thirdparty-model-source.md) | F | Swarmflow 三方节点的模型来源解析（`model` / `builtin_model` / `effort`，无回退） | chenchunzhou | 待核实 |
| [F_117_third-party-harness-provider-members](features/agent_teams/F_117_third-party-harness-provider-members.md) | F | F_117 三方 harness provider 作为团队外部成员 | alan_cheng | 待核实 |
| [F_118_swarmflow-agent-template-expert-worker](features/agent_teams/F_118_swarmflow-agent-template-expert-worker.md) | F | Swarmflow 专家 worker：`agent_template` 复用专家团成员 | chenchunzhou | 待核实 |
| [F_118_task-scoped-member-lifetime](features/agent_teams/F_118_task-scoped-member-lifetime.md) | F | 调度模式：任务内联成员与成员退场策略（短生命周期成员） | alan_cheng | 待核实 |
| [F_119_scheduled-completion-handoff-via-note](features/agent_teams/F_119_scheduled-completion-handoff-via-note.md) | F | 调度模式完成交接改走任务行：成员不再汇报完成，完成说明拆为摘要与详情 | alan_cheng | 待核实 |
| [F_11_leader-member-status-tracking](features/agent_teams/F_11_leader-member-status-tracking.md) | F | Leader Member Status Tracking | alan_cheng | 待核实 |
| [F_120_autonomous-completion-summary-and-note](features/agent_teams/F_120_autonomous-completion-summary-and-note.md) | F | 自主模式接入完成摘要与详情，两种模式统一取消完成汇报 | alan_cheng | 待核实 |
| [F_121_autonomous-leader-quiet-board-events](features/agent_teams/F_121_autonomous-leader-quiet-board-events.md) | F | 自主模式 leader 只为需要它决策的看板事件醒来 | alan_cheng | 待核实 |
| [F_122_framework-bootstrapped-generic-team](features/agent_teams/F_122_framework-bootstrapped-generic-team.md) | F | 调度模式：会话启动即由框架建队（通用团队，任务驱动组员） | alan_cheng | 待核实 |
| [F_123_team-tools-direct-under-progressive-exposure](features/agent_teams/F_123_team-tools-direct-under-progressive-exposure.md) | F | 团队协作工具在渐进式工具暴露下保持直达 | alan_cheng | 待核实 |
| [F_124_monitor-message-template-meta](features/agent_teams/F_124_monitor-message-template-meta.md) | F | Monitor 透出框架模板消息的 meta | alan_cheng | 待核实 |
| [F_125_team-expert-catalog-and-spawn](features/agent_teams/F_125_team-expert-catalog-and-spawn.md) | F | Team 专家目录与按模板拉起专家成员 | alan_cheng | 待核实 |
| [F_126_scheduled-member-peer-messaging](features/agent_teams/F_126_scheduled-member-peer-messaging.md) | F | 调度模式：可配置的成员间通信 | alan_cheng | 待核实 |
| [F_127_merge-spawn-external-cli-into-spawn-teammate](features/agent_teams/F_127_merge-spawn-external-cli-into-spawn-teammate.md) | F | `spawn_external_cli` 并入 `spawn_teammate` | alan_cheng | 待核实 |
| [F_128_scheduled-member-subtasks](features/agent_teams/F_128_scheduled-member-subtasks.md) | F | 调度模式：成员拆分子任务（父任务挂起 / 恢复） | alan_cheng | 待核实 |
| [F_129_task-revision-and-staleness](features/agent_teams/F_129_task-revision-and-staleness.md) | F | 任务版本与过期感知：任务被修改后，执行者一定能知道 | alan_cheng | 待核实 |
| [F_12_multicast-full-roster-rejection](features/agent_teams/F_12_multicast-full-roster-rejection.md) | F | 禁止覆盖全员的组播，强制改用广播 | alan_cheng | 待核实 |
| [F_13_human-agent-send-message](features/agent_teams/F_13_human-agent-send-message.md) | F | Human Agent — User-Driven `send_message` Relay | alan_cheng | 待核实 |
| [F_14_human-agent-team-event-rendering](features/agent_teams/F_14_human-agent-team-event-rendering.md) | F | Human Agent — Role-Aware Team Event Rendering | alan_cheng | 待核实 |
| [F_15_human-agent-role-persistence](features/agent_teams/F_15_human-agent-role-persistence.md) | F | Human Agent — Persist Role on Member Row | alan_cheng | 待核实 |
| [F_16_by-model-name-allocator-list-serialisation](features/agent_teams/F_16_by-model-name-allocator-list-serialisation.md) | F | ByModelNameAllocator List Serialisation | alan_cheng | 待核实 |
| [F_17_spawn-member-visibility-contract](features/agent_teams/F_17_spawn-member-visibility-contract.md) | F | spawn_member — Public / Private Visibility Contract in Tool Description | alan_cheng | 待核实 |
| [F_18_hide-human-agent-role-from-teammate](features/agent_teams/F_18_hide-human-agent-role-from-teammate.md) | F | Hide Human-Agent Role from Teammate Prompts (Switchable) | alan_cheng | 待核实 |
| [F_19_monitor-hide-dm-switch](features/agent_teams/F_19_monitor-hide-dm-switch.md) | F | Monitor `hide_dm` Switch | alan_cheng | 待核实 |
| [F_20261022_2319_inline-member-worktree-isolation](features/F_20261022_2319_inline-member-worktree-isolation.md) | F | 调度模式内联成员支持 worktree 隔离 | alan_cheng | 无独立 D：对 F_118 内联成员参数遗漏的小范围补齐，复用既有 `isolation` 契约，无独立设计 |
| [F_20261030_2012_teammate-swarmflow-orchestration](features/agent_teams/F_20261030_2012_teammate-swarmflow-orchestration.md) | F | 集群模式teammate支持swarmflow工具（agent-core 侧实现） | @xiajing | [SDD-0031](designs/proposals/SDD-0031-teammate-swarmflow-orchestration/design.md) |
| [F_20261103_0928_model-group-routed-model](features/F_20261103_0928_model-group-routed-model.md) | F | 模型组路由模型的全程命名与可观测 | hh0205 | 无独立 D：issue |
| [F_20261104_1721_session-execution-settings](features/F_20261104_1721_session-execution-settings.md) | F | 成员执行环境与会话设置持久化 | alan_cheng | 无独立 D：无独立 D；在现有 harness 工具调用与 team 会话存储契约上的小范围扩展。 |
| [F_20261110_1851_leader-external-harness](features/F_20261110_1851_leader-external-harness.md) | F | Leader 三方 Harness 插拔实施与决策归档 | alan_cheng | [D-20261110-1839-leader-external-harness](designs/active/D-20261110-1839-leader-external-harness/design.md) |
| [F_20261110_1912_view-task-names-the-assignee-and-its-status](features/F_20261110_1912_view-task-names-the-assignee-and-its-status.md) | F | view_task 点名负责人及其成员状态 | alan_cheng | 无独立 D：小范围渲染与读取增强，方案在会话中与需求方确认，未单独立 D 文档 |
| [F_20261110_1922_team-goal-mode](features/F_20261110_1922_team-goal-mode.md) | F | Team Leader 与成员 Goal 模式实施与决策归档 | alan_cheng | [D-20261110-1903-team-goal-mode](designs/active/D-20261110-1903-team-goal-mode/design.md) |
| [F_20261117_1752_host-managed-group-member](features/F_20261117_1752_host-managed-group-member.md) | F | 宿主管理群成员角色 | weichenhao | jiuwenclaw/D-20261116-1201-colleague-swarmchat-membership（非本仓或待定位） |
| [F_20261121_0906_group-member-notification](features/F_20261121_0906_group-member-notification.md) | F | 群聊成员通知入口实施记录 | weichenhao | [D-20261121-0832-group-member-notification](designs/proposals/D-20261121-0832-group-member-notification/design.md) |
| [F_20261123_1059_external-member-execution-environment](features/F_20261123_1059_external-member-execution-environment.md) | F | 三方 harness 成员的执行环境注入 | alan_cheng | 无独立 D：无独立 D；把 F_20261104_1720 的成员执行环境扩展到三方 harness 成员，沿用既有 BuildContext 扩展点与 HarnessContext.env 协议字段。 |
| [F_20261125_1727_team-build-reliability-event](features/F_20261125_1727_team-build-reliability-event.md) | F | Team 可靠性检测器构建事件 | zhanglongmin | [D-20261125-1052-team-reliability-harness-events](designs/archive/D-20261125-1052-team-reliability-harness-events/design.md) |
| [F_20261125_1828_team-prompt-event-identity](features/F_20261125_1828_team-prompt-event-identity.md) | F | Team 成员 Prompt 事件的身份隔离 | yangzequ | [D-20261125-1725-team-prompt-event-identity](designs/active/D-20261125-1725-team-prompt-event-identity/design.md) |
| [F_20261125_1927_team-create-harness-event](features/F_20261125_1927_team-create-harness-event.md) | F | Team 成员 Harness 创建事件 | zhanglongmin | [D-20261125-1052-team-reliability-harness-events](designs/archive/D-20261125-1052-team-reliability-harness-events/design.md) |
| [F_20261203_2023_external-leader-native-fork](features/F_20261203_2023_external-leader-native-fork.md) | F | 外部 Leader 下从原生队友 fork | alan_cheng | [D-20261110-1839-leader-external-harness](designs/active/D-20261110-1839-leader-external-harness/design.md) |
| [F_20261205_1806_spawn-cli-agent-enum](features/F_20261205_1806_spawn-cli-agent-enum.md) | F | spawn_teammate 与内联成员的 cli_agent 枚举 | zhanglongmin | 无独立 D：设计在本特性对话内定稿（enum vs 动态描述行 vs STRINGS 插值的取舍见拒绝方案），动机源于 F_20261125_1927 的插件供给场景，无独立设计文档。 |
| [F_20_human-agent-mailbox-unread-flip](features/agent_teams/F_20_human-agent-mailbox-unread-flip.md) | F | Human-Agent Mailbox: Flip Auto-Read Off | alan_cheng | 待核实 |
| [F_21_external-agent-access](features/agent_teams/F_21_external-agent-access.md) | F | External Agent Access: skill+cli / mcp Wrappers | alan_cheng | 待核实 |
| [F_21_team-completion-auto-pause](features/agent_teams/F_21_team-completion-auto-pause.md) | F | Team Completion Auto-Pause | alan_cheng | 待核实 |
| [F_21_team-plan](features/agent_teams/F_21_team-plan.md) | F | Team.plan 团队计划模式 | weichenhao | 待核实 |
| [F_22_external-cli-spawn-member-and-mcp-injection](features/agent_teams/F_22_external-cli-spawn-member-and-mcp-injection.md) | F | External-CLI as a spawn_member Role + Static Spec Config + MCP Auto-Injection | alan_cheng | 待核实 |
| [F_23_strict-recipient-match-fold-unknown-mentions](features/agent_teams/F_23_strict-recipient-match-fold-unknown-mentions.md) | F | Strict ``@<member>`` Recipient Matching + Fold Unknown Mentions Back to Text | alan_cheng | 待核实 |
| [F_24_agent-time-awareness](features/agent_teams/F_24_agent-time-awareness.md) | F | Agent Time Awareness — Inject Absolute + Relative Time into Agent-Facing Rendering | alan_cheng | 待核实 |
| [F_25_external-cli-hardening-and-gemini](features/agent_teams/F_25_external-cli-hardening-and-gemini.md) | F | External CLI Member Hardening, Team-Rail System Prompt, Gemini, and Live Output Surfacing | alan_cheng | 待核实 |
| [F_26_external-access-operator-member-scopes](features/agent_teams/F_26_external-access-operator-member-scopes.md) | F | External Access Splits Into operator / member Scopes; member Reuses Real TeamTools | alan_cheng | 待核实 |
| [F_26_spawn-tools-split-by-role](features/agent_teams/F_26_spawn-tools-split-by-role.md) | F | Split `spawn_member` into Four Role-Specific Tools | alan_cheng | 待核实 |
| [F_27_native-harness-task-loop](features/agent_teams/F_27_native-harness-task-loop.md) | F | F_27 NativeHarness over the full DeepAgent task loop | alan_cheng | 待核实 |
| [F_27_swarmflow-workflow-orchestration](features/agent_teams/F_27_swarmflow-workflow-orchestration.md) | F | Swarmflow 多 Agent 工作流编排 | alan_cheng | 待核实 |
| [F_28_native-harness-team-adoption](features/agent_teams/F_28_native-harness-team-adoption.md) | F | F_28 NativeHarness 收编 TeamHarness / StreamController | alan_cheng | 待核实 |
| [F_29_reliability-framework](features/agent_teams/F_29_reliability-framework.md) | F | F_29 Reliability framework (member health monitoring + remediation) | alan_cheng | 待核实 |
| [F_30_reliability-self-monitor-and-result-aware-repeat](features/agent_teams/F_30_reliability-self-monitor-and-result-aware-repeat.md) | F | F_30 Reliability follow-ups: leader self-monitor + result-aware repeat | alan_cheng | 待核实 |
| [F_31_swarmflow-per-call-model-routing](features/agent_teams/F_31_swarmflow-per-call-model-routing.md) | F | Swarmflow Per-Call Model 路由 | alan_cheng | 待核实 |
| [F_32_declarative-harness-assembly](features/agent_teams/F_32_declarative-harness-assembly.md) | F | DeepAgent 装配体系归一到纯声明式 manifest | alan_cheng | 待核实 |
| [F_33_spawn-first-start-message-injection](features/agent_teams/F_33_spawn-first-start-message-injection.md) | F | spawn 只在首启注入初始消息，recover/resume 不再自动 send | alan_cheng | 待核实 |
| [F_34_swarmflow-import-alias-simplification](features/agent_teams/F_34_swarmflow-import-alias-simplification.md) | F | Swarmflow Import 别名机制简化 | alan_cheng | 待核实 |
| [F_35_native-harness-async-tool-framework](features/agent_teams/F_35_native-harness-async-tool-framework.md) | F | NativeHarness 异步工具框架（起步版）+ swarmflow 接入 | alan_cheng | 待核实 |
| [F_36_swarmflow-worker-teamharness-and-run-once](features/agent_teams/F_36_swarmflow-worker-teamharness-and-run-once.md) | F | F_36 swarmflow worker 改用 TeamHarness + TeamHarness.run_once 非流式接口 | alan_cheng | 待核实 |
| [F_37_observability-otel-trace](features/agent_teams/F_37_observability-otel-trace.md) | F | F_37: Observability OTel Trace | hwxiajing | 待核实 |
| [F_37_swarmflow-stateful-sessions-and-human](features/agent_teams/F_37_swarmflow-stateful-sessions-and-human.md) | F | Swarmflow 有状态会话（agent_session / human_session）与 human 参与点 | alan_cheng | 待核实 |
| [F_38_swarmflow-journal-persistence](features/agent_teams/F_38_swarmflow-journal-persistence.md) | F | Swarmflow Resume Journal 落盘接线与 sessions/workflows 目录布局 | alan_cheng | 待核实 |
| [F_38_team-permission-system](features/agent_teams/F_38_team-permission-system.md) | F | Team Permission System — leader-mediated ASK resolution | zhanglongmin | 待核实 |
| [F_38_team-teammate-worktree-isolation-agenttool](features/agent_teams/F_38_team-teammate-worktree-isolation-agenttool.md) | F | Team teammate worktree 隔离对齐 AgentTool isolation | openJiuwen-bot | 待核实 |
| [F_39_swarmflow-agent-worktree-isolation](features/agent_teams/F_39_swarmflow-agent-worktree-isolation.md) | F | SwarmFlow agent 支持 worktree isolation | openJiuwen-bot | 待核实 |
| [F_39_swarmflow-e2e-hardening](features/agent_teams/F_39_swarmflow-e2e-hardening.md) | F | Swarmflow 端到端验证与四项健壮性修复 | alan_cheng | 待核实 |
| [F_40_swarmflow-journal-wal-and-program-order](features/agent_teams/F_40_swarmflow-journal-wal-and-program-order.md) | F | Swarmflow Journal:program-order 落盘 + 崩溃durable WAL + 原子/异步 I/O | alan_cheng | 待核实 |
| [F_41_async-tool-control-and-spill](features/agent_teams/F_41_async-tool-control-and-spill.md) | F | 异步工具框架路线一：统一 ID + 管控工具 + 磁盘溢写（DAB） | alan_cheng | 待核实 |
| [F_42_swarmflow-tool-claude-code-alignment](features/agent_teams/F_42_swarmflow-tool-claude-code-alignment.md) | F | Swarmflow 工具对齐 Claude Code:提示词集中化 + 接口扩展 | alan_cheng | 待核实 |
| [F_43_swarmflow-pause-resume](features/agent_teams/F_43_swarmflow-pause-resume.md) | F | Swarmflow 真实 pause/resume 中断恢复 | alan_cheng | 待核实 |
| [F_44_swarmflow-worker-not-teammate-no-db](features/agent_teams/F_44_swarmflow-worker-not-teammate-no-db.md) | F | Swarmflow Worker 不是 Teammate：移除 DB roster 写入与 team_backend 注入 | alan_cheng | 待核实 |
| [F_45_tiny-agent](features/agent_teams/F_45_tiny-agent.md) | F | Tiny Agent：随时唤起的极简 native harness | alan_cheng | 待核实 |
| [F_46_info-layering-attachment-and-inbound-xml](features/agent_teams/F_46_info-layering-attachment-and-inbound-xml.md) | F | 信息分层优化：动态 section 改挂 attachment + 入站消息 XML 化 | alan_cheng | 待核实 |
| [F_47_swarmflow-concurrency-governor](features/agent_teams/F_47_swarmflow-concurrency-governor.md) | F | Swarmflow 三层并发治理（ConcurrencyGovernor） | chenchunzhou | 待核实 |
| [F_48_swarmflow-inline-script-execution](features/agent_teams/F_48_swarmflow-inline-script-execution.md) | F | Swarmflow 内联 script 执行 | alan_cheng | 待核实 |
| [F_49_member-desc-prompt-split-and-spec-unification](features/agent_teams/F_49_member-desc-prompt-split-and-spec-unification.md) | F | 成员 desc/prompt 二分与 spec 归一 | alan_cheng | 待核实 |
| [F_50_hitt-contract-roster-split-and-finish-md-externalization](features/agent_teams/F_50_hitt-contract-roster-split-and-finish-md-externalization.md) | F | HITT 契约/名册按生命周期拆分 + 补完 HITT/Bridge 外置化 | alan_cheng | 待核实 |
| [F_51_external-cli-inbound-xml-and-tag-notice-relocation](features/agent_teams/F_51_external-cli-inbound-xml-and-tag-notice-relocation.md) | F | 外部 CLI 入站渲染统一为 XML + tag 说明就近归属 build_team_static_sections | alan_cheng | 待核实 |
| [F_52_unify-member-roster-and-static-sections](features/agent_teams/F_52_unify-member-roster-and-static-sections.md) | F | 统一成员名册 + 团队 section 全静态化 | alan_cheng | 待核实 |
| [F_53_self-only-stale-nudge-minimal-and-append](features/agent_teams/F_53_self-only-stale-nudge-minimal-and-append.md) | F | Self-Only Stale-Task Nudge：收敛渲染、精简载荷、接续投递 | alan_cheng | 待核实 |
| [F_54_reassign-via-revoke-event-and-one-active-claim](features/agent_teams/F_54_reassign-via-revoke-event-and-one-active-claim.md) | F | 基于 TASK_REVOKED 事件的任务改派 + 一成员一活跃认领 | alan_cheng | 待核实 |
| [F_55_create-task-atomic-graph-and-depended-by-contract](features/agent_teams/F_55_create-task-atomic-graph-and-depended-by-contract.md) | F | create_task 原子图创建 + depended_by 仅指已有任务的契约 | alan_cheng | 待核实 |
| [F_56_task-level-signals-replace-member-cancel](features/agent_teams/F_56_task-level-signals-replace-member-cancel.md) | F | 任务级信号取代 member 级 cancel（改派原子化 + 取消/编辑轻量化） | alan_cheng | 待核实 |
| [F_57_tool-variants-and-templated-descriptions](features/agent_teams/F_57_tool-variants-and-templated-descriptions.md) | F | Tool Variants + Templated Descriptions（dispatch_mode 进入工具装配） | alan_cheng | 待核实 |
| [F_59_condition-named-task-state-machine-with-verify-gate](features/agent_teams/F_59_condition-named-task-state-machine-with-verify-gate.md) | F | 条件命名任务状态机 + 验证闸（设计稿，待评审） | alan_cheng | 待核实 |
| [F_60_native-harness-pause-abort-resume](features/agent_teams/F_60_native-harness-pause-abort-resume.md) | F | F_60 NativeHarness pause / abort / resume：iteration 级语义与原地续跑 | alan_cheng | 待核实 |
| [F_61_cold-resume-across-stop-start](features/agent_teams/F_61_cold-resume-across-stop-start.md) | F | F_61 pause → stop → start 的冷恢复续跑 | alan_cheng | 待核实 |
| [F_62_scheduled-dispatch-runtime-and-review-voting](features/agent_teams/F_62_scheduled-dispatch-runtime-and-review-voting.md) | F | 调度模式 runtime + 评审投票 | alan_cheng | 待核实 |
| [F_63_scheduler-message-templating-and-delivery-render](features/agent_teams/F_63_scheduler-message-templating-and-delivery-render.md) | F | 调度器消息模板 + 投递时渲染 | alan_cheng | 待核实 |
| [F_64_message-channel-policy-and-content-size-guard](features/agent_teams/F_64_message-channel-policy-and-content-size-guard.md) | F | 消息通道纪律：按内容形态分流 + `content` 硬上限 | alan_cheng | 待核实 |
| [F_65_runtime-idle-clock-stall-nudge](features/agent_teams/F_65_runtime-idle-clock-stall-nudge.md) | F | 运行时 idle 计时驱动的停滞唤醒（autonomous） | alan_cheng | 待核实 |
| [F_66_swarmflow-real-token-budget-enforcement](features/agent_teams/F_66_swarmflow-real-token-budget-enforcement.md) | F | Swarmflow token budget：真实用量 + 硬约束落地 | alan_cheng | 待核实 |
| [F_67_intelli-router-allocation-strategy](features/agent_teams/F_67_intelli-router-allocation-strategy.md) | F | IntelliRouter Allocation Strategy | alan_cheng | 待核实 |
| [F_68_member-identity-out-of-prompt-prefix](features/agent_teams/F_68_member-identity-out-of-prompt-prefix.md) | F | per-member 内容移出系统提示词前缀（team_identity attachment） | 待确认 | 待核实 |
| [F_69_cwd-workspace-project-root-separation](features/agent_teams/F_69_cwd-workspace-project-root-separation.md) | F | cwd / workspace / project_root 三层解绑 | alan_cheng | 待核实 |
| [F_69_stale-sweep-covers-assigned-unstarted-tasks](features/agent_teams/F_69_stale-sweep-covers-assigned-unstarted-tasks.md) | F | 已指派未开工的任务：自催扫描面覆盖 + 首启板巡视 | alan_cheng | 待核实 |
| [F_70_team-context-into-history](features/agent_teams/F_70_team-context-into-history.md) | F | 团队上下文改走对话历史：数据产生时插入，只插不删，基线持久化 | alan_cheng | 待核实 |
| [F_71_input-batch-hook-and-superseded-board-drop](features/agent_teams/F_71_input-batch-hook-and-superseded-board-drop.md) | F | F_71 输入批次钩子与被覆盖看板的剔除 | alan_cheng | 待核实 |
| [F_72_nested-team-note-inside-annotated-block](features/agent_teams/F_72_nested-team-note-inside-annotated-block.md) | F | 入站 XML 层级化：`<team-note>` 嵌进它所修饰的块 | alan_cheng | 待核实 |
| [F_73_avatar-controller-channel-separation](features/agent_teams/F_73_avatar-controller-channel-separation.md) | F | Avatar 的控制者通道与团队 `user` 分离 | alan_cheng | 待核实 |
| [F_73_reviewer-feedback-skill-evolution-boundaries](features/agent_teams/F_73_reviewer-feedback-skill-evolution-boundaries.md) | F | Reviewer Feedback 驱动的 Skill 演进边界 | 2401_87256159 | 待核实 |
| [F_73_reviewer-role-split-and-flexible-verification](features/agent_teams/F_73_reviewer-role-split-and-flexible-verification.md) | F | 判断者角色拆分与弹性验证 | openJiuwen-bot | 待核实 |
| [F_74_leader-member-activity-and-team-idle](features/agent_teams/F_74_leader-member-activity-and-team-idle.md) | F | F_74 Leader 侧成员活动登记与 team-idle 信号 | alan_cheng | 待核实 |
| [F_75_fork-context-inheritance](features/agent_teams/F_75_fork-context-inheritance.md) | F | 团队 Fork 上下文继承 | dunphy1 | 待核实 |
| [F_76_fork-checkpoint-persistence](features/agent_teams/F_76_fork-checkpoint-persistence.md) | F | Checkpoint 持久化 | dunphy1 | 待核实 |
| [F_76_leader-progressive-policy-disclosure](features/agent_teams/F_76_leader-progressive-policy-disclosure.md) | F | Leader 协同准则的渐进式披露 | alan_cheng | 待核实 |
| [F_77_team-idle-requires-a-settled-task-board](features/agent_teams/F_77_team-idle-requires-a-settled-task-board.md) | F | F_77 team.idle 追加任务板条件 | alan_cheng | 待核实 |
| [F_78_steering-batch-quota-hook](features/agent_teams/F_78_steering-batch-quota-hook.md) | F | F_78 steering 消费配额钩子：每次 drain 取多少由 rail 现场决定 | alan_cheng | 待核实 |
| [F_79_team-scoped-skill-library-and-visibility](features/agent_teams/F_79_team-scoped-skill-library-and-visibility.md) | F | Team 场景 Skill 单点化：一份库 + 可见性声明 | alan_cheng | 待核实 |
| [F_80_fork-identity-conversion](features/agent_teams/F_80_fork-identity-conversion.md) | F | Fork 身份转换：继承上下文后显式声明当前身份 | sodawlh | 待核实 |
| [F_80_task-loop-timeout-contract](features/agent_teams/F_80_task-loop-timeout-contract.md) | F | F_80 Task-loop timeout contract | ldstyle8 | 待核实 |
| [F_81_agent-template-snapshot-loading](features/agent_teams/F_81_agent-template-snapshot-loading.md) | F | F_81 AgentTemplate 快照加载 | openJiuwen-bot | 待核实 |
| [F_81_disband-requires-explicit-intent](features/agent_teams/F_81_disband-requires-explicit-intent.md) | F | 解散团队只认显式意图 | alan_cheng | 待核实 |
| [F_81_session-file-data-store](features/agent_teams/F_81_session-file-data-store.md) | F | Session 文件数据存储（message/task 正文外置） | hwxiajing | 待核实 |
| [F_81_swarmflow-session-fork](features/agent_teams/F_81_swarmflow-session-fork.md) | F | SwarmFlow 有状态会话 fork（`agent_session` 上下文继承） | sodawlh | 待核实 |
| [F_82_evolvable-workspace](features/agent_teams/F_82_evolvable-workspace.md) | F | 可演进 workspace（A 提示词 / B DB 值 / C tool 描述 三类文本演进） | hwxiajing | 待核实 |
| [F_82_reassign-before-a-task-starts](features/agent_teams/F_82_reassign-before-a-task-starts.md) | F | 未开工的任务也能改派 | alan_cheng | 待核实 |
| [F_83_agent-tier-rail-split](features/agent_teams/F_83_agent-tier-rail-split.md) | F | agent 层 span 与 team 增量拆成两个独立 rail | alan_cheng | 待核实 |
| [F_83_session-ddl-under-write-lock](features/agent_teams/F_83_session-ddl-under-write-lock.md) | F | Session 动态表 DDL 收编进 DbSessions 写锁 | hwxiajing | 待核实 |
| [F_84_task-creation-starts-members](features/agent_teams/F_84_task-creation-starts-members.md) | F | 创建任务即拉起成员，round-idle 再对账一次 | alan_cheng | 待核实 |
| [F_85_block-c-member-directory-linker](features/agent_teams/F_85_block-c-member-directory-linker.md) | F | Block C：成员目录链接器（member-directory linker） | hwxiajing | 待核实 |
| [F_86_swarmflow-verify-primitive](features/agent_teams/F_86_swarmflow-verify-primitive.md) | F | Swarmflow 验证原语 verify()：把任务验收机制抽象为可脚本调用的原语 | sodawlh | 待核实 |
| [F_87_swarmflow-run-id-isolation-and-dual-budget](features/agent_teams/F_87_swarmflow-run-id-isolation-and-dual-budget.md) | F | Swarmflow run_id 隔离、缓存重建与双层 Budget | chenchunzhou | 待核实 |
| [F_88_swarmflow-relaunch-kind-and-seal-pause-semantics](features/agent_teams/F_88_swarmflow-relaunch-kind-and-seal-pause-semantics.md) | F | Swarmflow relaunch_kind 信号与 seal/pause 终态语义 | chenchunzhou | 待核实 |
| [F_89_team-shared-deliverables-outputs](features/agent_teams/F_89_team-shared-deliverables-outputs.md) | F | F_89：团队共享产物目录（outputs）与 .team 路由废止 | hwxiajing | 待核实 |
| [F_94_external-harness-protocol](features/agent_teams/F_94_external-harness-protocol.md) | F | Third-party Agent Harness Protocol | alan_cheng | 待核实 |
| [F_95_dsh-external-harness-adapter](features/agent_teams/F_95_dsh-external-harness-adapter.md) | F | DSH External Harness Adapter | 待确认 | 待核实 |
| [F_96_protocol-harness-providers-and-member-migration](features/agent_teams/F_96_protocol-harness-providers-and-member-migration.md) | F | Protocol Harness Providers 与 Claude Code / Codex 成员迁移 | alan_cheng | 待核实 |
| [F_96_swarmflow-worker-name-stability-and-isolation-sig](features/agent_teams/F_96_swarmflow-worker-name-stability-and-isolation-sig.md) | F | Swarmflow worker 成员名稳定化与 isolation 入签名 | hwxiajing | 待核实 |
| [F_97_native-harness-protocol-adapter](features/agent_teams/F_97_native-harness-protocol-adapter.md) | F | NativeHarness 公共协议适配 | alan_cheng | 待核实 |
| [F_98_native-checkpoint-and-endpoint-recovery](features/agent_teams/F_98_native-checkpoint-and-endpoint-recovery.md) | F | NativeHarness 冷恢复与原端点重连恢复 | alan_cheng | 待核实 |
| [F_99_dsh-composition-capabilities](features/agent_teams/F_99_dsh-composition-capabilities.md) | F | DSH 启动能力适配与 SDK 升级 | alan_cheng | 待核实 |
| [B_01_team-root-adopts-foreign-session-root](bugfix/agent_teams/B_01_team-root-adopts-foreign-session-root.md) | B | Team 根 span 误认并发会话的 root，导致整条团队轨迹丢失 | alan_cheng | 待核实 |
| [B_02_native-harness-interrupt-checkpoint-before-output](bugfix/agent_teams/B_02_native-harness-interrupt-checkpoint-before-output.md) | B | NativeHarness 中断结果输出前未持久化恢复状态 | wangcan103 | 待核实 |
| [B_03_task-updated-event-stale-payload](bugfix/agent_teams/B_03_task-updated-event-stale-payload.md) | B | TASK_UPDATED 事件载荷取自写前快照且不携带任务状态 | wangcan103 | 待核实 |
| [B_04_autonomous-create-task-inline-member-leak](bugfix/agent_teams/B_04_autonomous-create-task-inline-member-leak.md) | B | autonomous 团队的 leader 照着共享文案向 create_task 传 `member`，字段被静默丢弃、任务无主落板 | alan_cheng | 待核实 |
| [B_04_inbound-relative-time-and-mailbox-order](bugfix/agent_teams/B_04_inbound-relative-time-and-mailbox-order.md) | B | 被唤醒成员倒序读邮箱，入站消息的相对时间写死在历史里 | alan_cheng | 待核实 |
| [B_05_paused-team-rebuilt-on-every-request](bugfix/agent_teams/B_05_paused-team-rebuilt-on-every-request.md) | B | 同一模型选择被判成"换模型"，paused 团队每次追问都被拆掉重建 | alan_cheng | 待核实 |
| [B_06_scheduled-reassign-active-task-handoff-gap](bugfix/agent_teams/B_06_scheduled-reassign-active-task-handoff-gap.md) | B | 调度模式：改派一个已开工的任务给尚未启动的成员后，新 owner 永远收不到交接 | alan_cheng | 待核实 |
| [B_07_team-interrupt-resume-entry-and-leader-ready](bugfix/agent_teams/B_07_team-interrupt-resume-entry-and-leader-ready.md) | B | 团队中断关闭流后无恢复入口：裸文本恢复静默失效，recovery 流伪造 "None" 轮次 | wangcan103 | 待核实 |
| [B_08_single-branch-worktree-startup-failure](bugfix/agent_teams/B_08_single-branch-worktree-startup-failure.md) | B | 单分支仓库的 worktree 基线失效导致调查成员未启动 | MengHan18 | 待核实 |
| [B_09_all-done-prompt-stalls-remaining-work](bugfix/agent_teams/B_09_all-done-prompt-stalls-remaining-work.md) | B | 看板清空的收尾提示让 leader 停止建任务，且之后再清空不再提示 | alan_cheng | 待核实 |
| [B_09_session-db-bind-delete-race](bugfix/agent_teams/B_09_session-db-bind-delete-race.md) | B | Concurrent session cleanup can break another session's bind | 待确认 | 待核实 |
| [B_09_summary-source-waiting-feedback](bugfix/agent_teams/B_09_summary-source-waiting-feedback.md) | B | Summary 来源待验收时误提示 Owner 结束回合等待 | 待确认 | 待核实 |
| [B_10_task-assigned-to-retired-member-stalls](bugfix/agent_teams/B_10_task-assigned-to-retired-member-stalls.md) | B | 任务派给已退役的任务级成员后整夜无人执行 | alan_cheng | 待核实 |
| [B_20261031_1134_org-ddl-bypasses-write-lock](bugfix/agent_teams/B_20261031_1134_org-ddl-bypasses-write-lock.md) | B | 组织表 DDL 绕过写锁导致团队激活写池耗尽 | alan_cheng | 无独立 D：普通缺陷修复，沿用 F_83（DDL 走写锁）与 tools/AGENTS.md「数据库并发」的既有契约，无独立设计 |
| [B_20261104_2030_cancellation-cause-lifecycle](bugfix/core_runtime/B_20261104_2030_cancellation-cause-lifecycle.md) | B | 压缩取消一律误报 failed 及标记生命周期残留窗口缺陷 | CharlesWang2030 | 无独立 D：c4e52b7c 引入 cancellation cause 注册表属于常规缺陷修复，未归档独立设计；本次为对该提交检视发现的标记生命周期缺陷的后续修复，沿用注册表现有契约（TTL、非消费式 resolve、前缀继承）。 |
| [B_20261104_2054_recovered-context-seed-and-execution-environment](bugfix/agent_teams/B_20261104_2054_recovered-context-seed-and-execution-environment.md) | B | 冷恢复后成员策略 seed 与执行环境传递修复 | alan_cheng | 无独立 D：无独立 D；修复 F_20261104_1720_tool-execution-environment / F_20261104_1721_session-execution-settings 在冷恢复与远程调用路径上的遗漏。 |
| [B_20261105_0911_swarmflow-thirdparty-trajectory](bugfix/agent_teams/B_20261105_0911_swarmflow-thirdparty-trajectory.md) | B | Swarmflow 三方 Agent 轨迹未绑定成员身份 | wangcan103 | 无独立 D：小范围补齐既有 HarnessTrajectoryRecorder 的 Swarmflow 接线，不新增协议或公开 API。 |
| [B_20261117_1240_swarmflow-fork-round-boundary-attachment](bugfix/agent_teams/B_20261117_1240_swarmflow-fork-round-boundary-attachment.md) | B | Swarmflow fork 轮数边界被运行时附件消息整体前移一轮 | chenchunzhou | [SDD-0014](designs/active/SDD-0014-swarmflow-session-fork/design.md) |
| [B_20261117_1626_directed-assignment-notice-dropped](bugfix/agent_teams/B_20261117_1626_directed-assignment-notice-dropped.md) | B | 定向指派/改派的通知被接收端 pending 判据丢弃，新 owner 永不唤醒 | xiajing | 无独立 D：缺陷修复只改消费端投递判据，不新增契约与机制；依据见 S_03（TASK_CLAIMED 定向投递）与 jiuwenswarm 问题 |
| [B_20261118_1142_shared-templates-name-leader-only-tools](bugfix/agent_teams/B_20261118_1142_shared-templates-name-leader-only-tools.md) | B | 全员共享提示词模板点名 leader 专属工具误导 teammate | zhanglongmin | 无独立 D：日常文案修复，无独立设计文档；行为依据 F_76（提示词分层与渐进式披露）、F_122（framework 建队的 <team-policy> 投递）与 prompts/AGENTS.md 编辑规则 2。 |
| [B_20261109_1731_preassigned-submit-plan-cas](bugfix/agent_teams/B_20261109_1731_preassigned-submit-plan-cas.md) | B | 预派 PENDING 任务提交计划被 claim_task 的 CAS 拒绝，任务永久 pending | mulderlover | 无独立 D：缺陷修复，无独立设计；按现有 plan gate 状态机补齐已分配 PENDING 分支。 |
| [B_20261117_1240_swarmflow-fork-round-boundary-attachment](bugfix/agent_teams/B_20261117_1240_swarmflow-fork-round-boundary-attachment.md) | B | Swarmflow fork 轮数边界被运行时附件消息整体前移一轮 | chenchunzhou | [SDD-0014](designs/active/SDD-0014-swarmflow-session-fork/design.md) |
| [B_20261117_1626_directed-assignment-notice-dropped](bugfix/agent_teams/B_20261117_1626_directed-assignment-notice-dropped.md) | B | 定向指派/改派的通知被接收端 pending 判据丢弃，新 owner 永不唤醒 | xiajing | 无独立 D：缺陷修复只改消费端投递判据，不新增契约与机制；依据见 S_03（TASK_CLAIMED 定向投递）与 jiuwenswarm 问题 |
| [B_20261118_1142_shared-templates-name-leader-only-tools](bugfix/agent_teams/B_20261118_1142_shared-templates-name-leader-only-tools.md) | B | 全员共享提示词模板点名 leader 专属工具误导 teammate | zhanglongmin | 无独立 D：日常文案修复，无独立设计文档；行为依据 F_76（提示词分层与渐进式披露）、F_122（framework 建队的 <team-policy> 投递）与 prompts/AGENTS.md 编辑规则 2。 |
| [B_20261125_1733_team_stopped_approval_mail](bugfix/agent_teams/B_20261125_1733_team_stopped_approval_mail.md) | B | 停止成员的审批回执阻塞持久化 Team 完成 | MaxMadMax | [D-20261125-1414-team-stopped-approval-recovery](designs/active/D-20261125-1414-team-stopped-approval-recovery/design.md)<br>[D-20261126-1704-team-lifecycle-boundaries](designs/active/D-20261126-1704-team-lifecycle-boundaries/design.md) |
| [B_20261128_1130_framework-team-created-event](bugfix/agent_teams/B_20261128_1130_framework-team-created-event.md) | B | framework 建队事件在订阅前发布被总线丢弃，插件漏收 team_created | zhanglongmin | 无独立 D：方案在缺陷分析对话中与用户逐点确认（三类事件一起补、顺序保持 spawned→created、持留仅由 framework 调用点激活），无独立 D。机制契约依据见 S_05（注册与拉起分离）、tools/AGENTS.md（TeamBackend 事件发布路径）与 extensions/AGENTS.md（监控桥 best-effort、不重放）。关联 issue：#2440。 |
| [B_20261130_2058_leader-row-role-teammate](bugfix/agent_teams/B_20261130_2058_leader-row-role-teammate.md) | B | build_team 注册 leader 行漏传 role，落库恒为 teammate，查询链全员误标 | zhanglongmin | 无独立 D：方案经对话逐点确认（定性为漏参 bug 而非设计约定、宿主侧消费面核实后再动手），无独立 D。机制契约依据见 tools/AGENTS.md（build_team 注册语义）、monitor/models.py 的 MemberInfo 契约。宿主侧（jiuwenswarm）已核实无需配套改动。关联 issue：#2459。 |
| [B_20261201_1844_team-memory-background-close](bugfix/harness/B_20261201_1844_team-memory-background-close.md) | B | 团队收尾与记忆后台写入解耦 | Wang Tao | 无独立 D：按已确认的缺陷修复方案调整 Team 清理，不新增持久化队列或抽取接口。 |
| [B_20261203_1644_event-bus-stale-shutdown-sentinel](bugfix/agent_teams/B_20261203_1644_event-bus-stale-shutdown-sentinel.md) | B | EventBus 停启竞态遗留 SHUTDOWN 哨兵，恢复后循环立即退出、集群第二轮对话不消费 | zhanglongmin | 无独立 D：属 S_03_coordination-protocol 不变量 12（SHUTDOWN 哨兵契约）的缺陷修复与语义扩展。上游反馈 jiuwenswarm#7655（WorkSwarm 0.2.10 全量回归用例 0271），agent-core 关联 issue #2500。 |
| [B_20261203_1742_complete-unblocked-facts](bugfix/agent_teams/B_20261203_1742_complete-unblocked-facts.md) | B | 任务完成提示未携带解锁事实，依赖任务受益人为完成者时无人认领（agent-core#2502 / jiuwenswarm#7657） | zhanglongmin | 无独立 D：方案在缺陷分析对话中与用户确认（完成返回携带解锁事实；不动事件路由与 _filter_self 不变量；不动系统提示词），无独立 D。渲染形态对称复用 F_120 的 upstream 模式。关联 issue：agent-core#2502（https://gitcode.com/openJiuwen/agent-core/issues/2502）、jiuwenswarm#7657（https://gitcode.com/openJiuwen/jiuwenswarm/issues/7657）。 |
| [B_20261203_1800_bilingual-persona](bugfix/harness/B_20261203_1800_bilingual-persona.md) | B | persona / instruction / AGENT 假双语导致英文会话仍注入中文人设 | cursor-agent | 无独立 D：无独立 D；契约修订见 S_13_resources-packages；关联 GitCode |
| [B_20261203_2101_external-runtime-drops-input-with-run-context](bugfix/agent_teams/B_20261203_2101_external-runtime-drops-input-with-run-context.md) | B | 带 RunContext 的用户输入投给三方 harness 成员时被静默丢弃 | alan_cheng | 无独立 D：调用方按既有 MemberRuntime 协议传参，协议与 TeamHarness 契约不变，无需独立设计。 |
| [B_20261203_2116_external-leader-start-refresh-splits-turn](bugfix/agent_teams/B_20261203_2116_external-leader-start-refresh-splits-turn.md) | B | 外部 Leader 启动时单独公告团队上下文，把一次请求拆成两轮 | alan_cheng | 无独立 D：收窄既有 REFRESH_TEAM_CONTEXT 公告的适用角色，F_70 的投递契约不变，无需独立设计。 |
| [B_20261203_2125_external-leader-reply-never-committed](bugfix/agent_teams/B_20261203_2125_external-leader-reply-never-committed.md) | B | 外部 Leader 的回复没有收尾 answer，宿主不提交最后一段回复 | alan_cheng | 无独立 D：补齐外部 Leader 与原生 Leader 相同的回合收尾输出，协议不变，无需独立设计。 |
| [B_20261204_0954_verification-off-leader-still-told-about-reviewers](bugfix/agent_teams/B_20261204_0954_verification-off-leader-still-told-about-reviewers.md) | B | 任务验证关闭后，Leader 与成员的准则和工具描述仍大段讲验证者 | alan_cheng | 无独立 D：沿用既有 capability 槽门控（编辑规则 2：能力关掉时文案跟着消失、gate 与工具同源），新增一个 gate 信号，无需独立设计。 |
| [B_20261204_1057_external-leader-runs-incompatible-pool-model](bugfix/agent_teams/B_20261204_1057_external-leader-runs-incompatible-pool-model.md) | B | 三方 harness Leader 拿到协议不兼容的池模型，CLI 报模型不存在 | alan_cheng | 无独立 D：把成员侧既有的 CLI 协议过滤补到 Leader 的模型解析上，模型分配契约不变，无需独立设计。 |
| [B_20261207_1449_reliability-deferred-build-defects](bugfix/agent_teams/B_20261207_1449_reliability-deferred-build-defects.md) | B | 可靠性延迟构建的发布目标 / 绑定时序 / 配置透传 / 输出校验 / 快照隔离 / 失败中止缺陷 | zhanglongmin | [D-20261125-1052-team-reliability-harness-events](designs/archive/D-20261125-1052-team-reliability-harness-events/design.md) |
| [B_20261215_1103_leader-model-error-feedback](bugfix/agent_teams/B_20261215_1103_leader-model-error-feedback.md) | B | Leader 的模型失败告警反复触发自身调用 | weichenhao | 无独立 D：修复既有可靠性框架的模型失败反馈循环，无独立设计。 |
| [B_20261215_1713_self-unblocked-direct-notice](bugfix/agent_teams/B_20261215_1713_self-unblocked-direct-notice.md) | B | 依赖任务解锁后完成者自身收不到任何投递，汇总任务永停 pending（case 0337 trace 证据） | zhanglongmin | 无独立 D：方案在缺陷分析对话中与用户确认：完成解锁指派自己的任务时经 deliver_input 直达提醒；不动 _filter_self 不变量、不经 mailbox、不做成员 finish 后查板兜底。无独立 D。 |
| [S_01_public-api-and-spec-flow](specs/agent_teams/S_01_public-api-and-spec-flow.md) | S | S_01 公开 API 表面与 Spec 流 | alan_cheng | — |
| [S_02_team-agent-architecture](specs/agent_teams/S_02_team-agent-architecture.md) | S | TeamAgent 架构规约 | alan_cheng | — |
| [S_03_coordination-protocol](specs/agent_teams/S_03_coordination-protocol.md) | S | Coordination Protocol | alan_cheng | — |
| [S_04_session-and-recovery](specs/agent_teams/S_04_session-and-recovery.md) | S | Session and Recovery | alan_cheng | — |
| [S_05_member-spawn-and-stream](specs/agent_teams/S_05_member-spawn-and-stream.md) | S | Member Spawn 与 Stream 控制 | alan_cheng | — |
| [S_06_runtime-pool-dispatch](specs/agent_teams/S_06_runtime-pool-dispatch.md) | S | Runtime Pool & Dispatch | alan_cheng | — |
| [S_07_interaction-views-and-hitt](specs/agent_teams/S_07_interaction-views-and-hitt.md) | S | Interaction Views and HITT Runtime Surface | alan_cheng | — |
| [S_08_team-tools-contract](specs/agent_teams/S_08_team-tools-contract.md) | S | Team Tools Contract | alan_cheng | — |
| [S_09_prompts-and-rails](specs/agent_teams/S_09_prompts-and-rails.md) | S | Prompts 与 Team Rails | alan_cheng | — |
| [S_10_messager-transport](specs/agent_teams/S_10_messager-transport.md) | S | S_10 Messager 传输层与注册表 | alan_cheng | — |
| [S_11_models-pool-and-allocation](specs/agent_teams/S_11_models-pool-and-allocation.md) | S | Models Pool and Allocation | alan_cheng | — |
| [S_12_schema-data-models](specs/agent_teams/S_12_schema-data-models.md) | S | Schema Data Models | alan_cheng | — |
| [S_13_team-workspace](specs/agent_teams/S_13_team-workspace.md) | S | Team Workspace | alan_cheng | — |
| [S_14_monitor-and-observability](specs/agent_teams/S_14_monitor-and-observability.md) | S | Monitor and Observability | alan_cheng | — |
| [S_15_cli-tui](specs/agent_teams/S_15_cli-tui.md) | S | Agent Teams CLI / TUI Spec | alan_cheng | — |
| [S_16_top-level-utilities](specs/agent_teams/S_16_top-level-utilities.md) | S | Top-level Utilities | alan_cheng | — |
| [S_17_team-plan](specs/agent_teams/S_17_team-plan.md) | S | Team.plan 运行时规约 | weichenhao | — |
| [S_18_harness-interaction-contract](specs/agent_teams/S_18_harness-interaction-contract.md) | S | S_18 Harness 交互契约（HarnessProtocol / MemberRuntime） | alan_cheng | — |
| [S_18_swarmflow-engine-and-worker](specs/agent_teams/S_18_swarmflow-engine-and-worker.md) | S | Swarmflow 引擎与 Worker 运行时规约 | alan_cheng | — |
| [S_19_reliability-framework](specs/agent_teams/S_19_reliability-framework.md) | S | S_19 Reliability framework | alan_cheng | — |
| [S_20_native-harness-async-tool-framework](specs/agent_teams/S_20_native-harness-async-tool-framework.md) | S | NativeHarness 异步工具框架运行时规约 | alan_cheng | — |
| [S_21_swarmflow-concurrency-governor](specs/agent_teams/S_21_swarmflow-concurrency-governor.md) | S | Swarmflow 并发治理运行时规约 | chenchunzhou | — |
| [S_22_scheduling-runtime](specs/agent_teams/S_22_scheduling-runtime.md) | S | Scheduling Runtime（调度模式运行时） | alan_cheng | — |
| [S_23_agent-template-snapshot-loading](specs/agent_teams/S_23_agent-template-snapshot-loading.md) | S | S_23 AgentTemplate 快照加载 | openJiuwen-bot | — |
| [S_23_session-file-data-store](specs/agent_teams/S_23_session-file-data-store.md) | S | Session 文件数据存储（message/task 正文外置） | hwxiajing | — |
| [S_24_evolvable-workspace](specs/agent_teams/S_24_evolvable-workspace.md) | S | 可演进 workspace（A/B/C 三类文本演进机制） | hwxiajing | — |
| [S_25_swarmflow-verify](specs/agent_teams/S_25_swarmflow-verify.md) | S | Swarmflow verify 原语规约 | sodawlh | — |
| [S_26_team-shared-deliverables](specs/agent_teams/S_26_team-shared-deliverables.md) | S | 团队共享产物目录（Team Shared Deliverables） | hwxiajing | — |
| [S_27_external-harness-member-runtime](specs/agent_teams/S_27_external-harness-member-runtime.md) | S | S_27 External Harness Member Runtime | alan_cheng | — |
| [S_28_group-conversation-and-delegation](specs/agent_teams/S_28_group-conversation-and-delegation.md) | S | S_28 群聊输入与文件归档 | openJiuwen-bot | — |
| [S_29_team-organization](specs/agent_teams/S_29_team-organization.md) | S | Team Organization | ZezeChang | — |

<a id="module-agent_teams-extensions"></a>

## agent_teams/extensions

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [D-20261125-1951-team-extension-mechanism](designs/archive/D-20261125-1951-team-extension-mechanism/design.md) | D | Team 扩展机制设计（事件 + Ops + 成员接入） | zhanglongmin | — |

<a id="module-agent_teams-group_chat"></a>

## agent_teams/group_chat

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261130_1717_group-mentions-reject-leader](bugfix/agent_teams/B_20261130_1717_group-mentions-reject-leader.md) | B | 群聊 mentions 与 notify_group_member 禁止唤醒内部 team-leader | weichenhao | 无独立 D：无独立 D：日常明确缺陷修复，遵循群聊模式下 team-leader 为内部宿主协调者、不作为可见群成员被公开 @ 或通知唤醒的既有契约。 |

<a id="module-agent_teams-harness"></a>

## agent_teams/harness

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F-20261118-1150-team-document-memory](features/F_20261118_1150_team-document-memory.md) | F | Team 接入 Jiuwen 文档记忆 | Wang Tao | 无独立 D：依据 D-20261113-2017-jiuwen-memory-team-upgrade 及已确认的跨仓 Team 方案。 |
| [B_20261201_1222_steer-settle-race](bugfix/agent_teams/B_20261201_1222_steer-settle-race.md) | B | steer 晚到撞上回合收尾被滞留共享队列，报数团队永久静止（#7296） | zhanglongmin | 无独立 D：方案在缺陷分析对话中与用户逐点确认（交接复用 follow-up 准入、pause 不动、PAUSING 一律排队、abort 对称丢弃），无独立 D。队列语义依据见 openjiuwen/agent_teams/harness/AGENTS.md「输入队列」段与 S_18。关联 issue：jiuwenswarm#7296（<https://gitcode.com/openJiuwen/jiuwenswarm/issues/7296>），分析归档于 D:\issues\jiiuwenswarm\7296\analysis.md。 |

<a id="module-agent_teams-memory"></a>

## agent_teams/memory

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F-20261118-1150-team-document-memory](features/F_20261118_1150_team-document-memory.md) | F | Team 接入 Jiuwen 文档记忆 | Wang Tao | 无独立 D：依据 D-20261113-2017-jiuwen-memory-team-upgrade 及已确认的跨仓 Team 方案。 |

<a id="module-agent_teams-observability"></a>

## agent_teams/observability

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261123_1804_observability-export-gate](features/F_20261123_1804_observability-export-gate.md) | F | 采集需求与导出需求拆分：observability 导出闸门 | hh0205 | 无独立 D：落实 GitCode jiuwenswarm issue 4327 第 3 条（trajectory_ui 不能影响 observability 功能）的 Core 侧能力，无独立 D 文档。 |

<a id="module-agent_teams-rails"></a>

## agent_teams/rails

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261221_1642_skill-refresh-shared-subagent-rail](bugfix/harness/B_20261221_1642_skill-refresh-shared-subagent-rail.md) | B | 子代理共享 SkillUseRail 导致 Skill 刷新失败 | william9200000 | 无独立 D：用户确认跳过独立设计，按现有 create_subagent 的 fork_for_agent 分发做最小修复。 |

<a id="module-agent_teams-tools"></a>

## agent_teams/tools

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261130_1717_group-mentions-reject-leader](bugfix/agent_teams/B_20261130_1717_group-mentions-reject-leader.md) | B | 群聊 mentions 与 notify_group_member 禁止唤醒内部 team-leader | weichenhao | 无独立 D：无独立 D：日常明确缺陷修复，遵循群聊模式下 team-leader 为内部宿主协调者、不作为可见群成员被公开 @ 或通知唤醒的既有契约。 |

<a id="module-agent_teams-workflow"></a>

## agent_teams/workflow

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [SDD-0002](designs/archive/SDD-0002-swarmflow-stateful-sessions-and-human/design.md) | D | SwarmFlow 有状态会话与人机交互编排 | @alan_cheng | — |
| [SDD-0003](designs/archive/SDD-0003-swarmflow-interruption-recovery-and-durable-state/design.md) | D | SwarmFlow 中断恢复与崩溃可恢复状态持久化 | @alan_cheng | — |
| [SDD-0004](designs/archive/SDD-0004-swarmflow-nested-workflow-and-hardening/design.md) | D | SwarmFlow 嵌套工作流调用与执行加固 | @alan_cheng | — |
| [SDD-0005](designs/archive/SDD-0005-swarmflow-script-enhancement-and-cc-alignment/design.md) | D | SwarmFlow 脚本定义增强与 Claude Code 工具对齐 | @alan_cheng | — |
| [SDD-0007](designs/archive/SDD-0007-swarmflow-worker-decouple-from-team-db/design.md) | D | SwarmFlow Worker 去团队成员化与会话存储解耦 | @alan_cheng | — |
| [SDD-0008](designs/archive/SDD-0008-swarmflow-concurrency-governor/design.md) | D | Swarmflow 并发治理模块（ConcurrencyGovernor） | @chenchunzhou | — |
| [SDD-0012](designs/proposals/SDD-0012-swarmflow-dual-layer-budget/design.md) | D | Swarmflow 双层 Budget（workflow 级 + session 级）撞顶逻辑 | @wangcan103 | — |
| [SDD-0013](designs/archive/SDD-0013-swarmflow-runtime-control-intents/design.md) | D | Swarmflow 运行态控制意图（Early-Return / Pause-Resume / Stop） | @chenchunzhou | — |
| [SDD-0014](designs/active/SDD-0014-swarmflow-session-fork/design.md) | D | SwarmFlow 有状态会话 fork（agent_session 上下文继承） | @sodawlh | — |
| [SDD-0017](designs/proposals/SDD-0017-swarmflow-verify-primitive/design.md) | D | Swarmflow 验证原语 verify()：把任务验收机制抽象为可脚本调用的原语 | @sodawlh | — |
| [SDD-0018](designs/archive/SDD-0018-swarmflow-team-runtime-binding/design.md) | D | Swarmflow 启停与 Team 生命周期联动（小飞机控灯 / 恢复裁决 / 冷启动续跑） | @chenchunzhou | — |
| [SDD-0020](designs/proposals/SDD-0020-swarmflow-operator-options/design.md) | D | Swarmflow 算子 options 参数治理（model 前置校验 + timeout 可观测性） | @wangcan103 | — |
| [SDD-0021](designs/proposals/SDD-0021-swarmflow-toolsearch-and-thirdparty-agent/design.md) | D | Swarmflow 渐进式工具暴露开关与三方 Agent 接入（tool_search + agent_type） | @chenchunzhou | — |
| [SDD-0027](designs/archive/SDD-0027-swarmflow-per-run-journal-wal-split/design.md) | D | Swarmflow Journal/WAL 按 run 拆分与 WAL 日志化治理 | @xiajing | — |
| [SDD-0030](designs/proposals/SDD-0030-swarmflow-agent-group-expert-worker/design.md) | D | Swarmflow 专家 worker：agent_template 算子参数复用专家团成员 | @chenchunzhou | — |
| [SDD-0031](designs/proposals/SDD-0031-teammate-swarmflow-orchestration/design.md) | D | 集群模式teammate支持swarmflow工具 | @xiajing | — |
| [B_20261102_1120_avatar-child-session-trace-root](bugfix/agent_teams/B_20261102_1120_avatar-child-session-trace-root.md) | B | Swarmflow avatar child session 找不到 Team 轨迹 root | wangcan103 | 无独立 D：普通缺陷修复；沿用 S_18 的 session 隔离契约，无独立设计 |

<a id="module-core"></a>

## core

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261126_2110_single-component-exception-config](bugfix/core_runtime/B_20261126_2110_single-component-exception-config.md) | B | 单组件直调错误路径被 AttributeError 掩盖原始组件异常 | linghb | 无独立 D：对单组件直调路径的对齐性修复,不改变任何契约,无需独立设计。 |
| [B_20261126_2185_dashscope-connector-ownership](bugfix/core_runtime/B_20261126_2185_dashscope-connector-ownership.md) | B | DashscopeEmbedding 共享 TCPConnector 被首个 ClientSession 关闭 | linghb | 无独立 D：单参数修复,不改变契约与公开接口,无需独立设计。 |
| [B_20261126_2215_log-rollover-truncate-guard](bugfix/core_runtime/B_20261126_2215_log-rollover-truncate-guard.md) | B | 日志滚动备份复制失败仍截断活动文件造成日志段丢失 | linghb | 无独立 D：单点数据安全修复,不改变契约与公开接口,无需独立设计。 |

<a id="module-core-extension"></a>

## core.extension

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261125_1733_team_stopped_approval_mail](bugfix/agent_teams/B_20261125_1733_team_stopped_approval_mail.md) | B | 停止成员的审批回执阻塞持久化 Team 完成 | MaxMadMax | [D-20261125-1414-team-stopped-approval-recovery](designs/active/D-20261125-1414-team-stopped-approval-recovery/design.md)<br>[D-20261126-1704-team-lifecycle-boundaries](designs/active/D-20261126-1704-team-lifecycle-boundaries/design.md) |

<a id="module-core-runner-resources_manager"></a>

## core.runner.resources_manager

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261105_1405_otel-decorator-llm-telemetry](features/F_20261105_1405_otel-decorator-llm-telemetry.md) | F | 装饰器 llm span 遥测纯新增（弃外保内） | yidaaichixia | 无独立 D：方案在遥测重构评审讨论与 GitCode PR 线程（!3570/!3571 撤回后重做为纯新增线）中确认，无独立 D 文档。 |

<a id="module-core-session-tracer"></a>

## core.session.tracer

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261105_1405_otel-decorator-llm-telemetry](features/F_20261105_1405_otel-decorator-llm-telemetry.md) | F | 装饰器 llm span 遥测纯新增（弃外保内） | yidaaichixia | 无独立 D：方案在遥测重构评审讨论与 GitCode PR 线程（!3570/!3571 撤回后重做为纯新增线）中确认，无独立 D 文档。 |

<a id="module-core-common-security"></a>

## core/common/security

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261203_0012_windows-test-env-platform-gating](bugfix/core_runtime/B_20261203_0012_windows-test-env-platform-gating.md) | B | Windows 上四组单测误报：环境变量槽位、子进程探针环境、POSIX-only 特性缺 gating、git 路径分隔符 | linghb | 无独立 D：平台特定测试修复与一处返回值归一，不改变公开契约，无需独立设计。 |

<a id="module-core-context_engine"></a>

## core/context_engine

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261103_1050_grandocean-review-feedback](bugfix/core_runtime/B_20261103_1050_grandocean-review-feedback.md) | B | grandocean 七项检视意见的兼容性修复 | alan_cheng | 无独立 D：用户明确要求按已有七条检视意见直接开发并补测试，无独立设计文档。 |
| [B_20261104_2030_cancellation-cause-lifecycle](bugfix/core_runtime/B_20261104_2030_cancellation-cause-lifecycle.md) | B | 压缩取消一律误报 failed 及标记生命周期残留窗口缺陷 | CharlesWang2030 | 无独立 D：c4e52b7c 引入 cancellation cause 注册表属于常规缺陷修复，未归档独立设计；本次为对该提交检视发现的标记生命周期缺陷的后续修复，沿用注册表现有契约（TTL、非消费式 resolve、前缀继承）。 |
| [B_20261111_2314_clear-messages-window-truncation](bugfix/core_runtime/B_20261111_2314_clear-messages-window-truncation.md) | B | clear_messages 因窗口截断无法清空底层缓冲导致旧消息重回模型上下文 | CharlesWang2030 | 无独立 D：契约违背的常规缺陷修复，未归档独立设计；清空语义以 context_engine/base.py 抽象方法 docstring 为唯一契约依据，修复方向为使实现回归既有契约，无新增契约或方案取舍。 |
| [S_01_runtime-data-compatibility](specs/core_runtime/S_01_runtime-data-compatibility.md) | S | 运行时身份、持久化与流式结束兼容规约 | alan_cheng | — |

<a id="module-core-controller"></a>

## core/controller

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261103_1050_grandocean-review-feedback](bugfix/core_runtime/B_20261103_1050_grandocean-review-feedback.md) | B | grandocean 七项检视意见的兼容性修复 | alan_cheng | 无独立 D：用户明确要求按已有七条检视意见直接开发并补测试，无独立设计文档。 |
| [S_01_runtime-data-compatibility](specs/core_runtime/S_01_runtime-data-compatibility.md) | S | 运行时身份、持久化与流式结束兼容规约 | alan_cheng | — |

<a id="module-core-events"></a>

## core/events

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [D-20261125-1725-team-prompt-event-identity](designs/active/D-20261125-1725-team-prompt-event-identity/design.md) | D | Team 子 Agent Prompt 事件与复合身份恢复设计方案 | yangzequ | — |
| [F_20261125_1828_team-prompt-event-identity](features/F_20261125_1828_team-prompt-event-identity.md) | F | Team 成员 Prompt 事件的身份隔离 | yangzequ | [D-20261125-1725-team-prompt-event-identity](designs/active/D-20261125-1725-team-prompt-event-identity/design.md) |
| [B_20261214_1715_turn-start-tool-context](bugfix/harness/B_20261214_1715_turn-start-tool-context.md) | B | turn.start 中的工具直调遗漏本轮 RunContext | zhangyaomaggie | 无独立 D：修复已有 Ops 执行入口的上下文传递，沿用 Events S_01 第 8 节的权限检查契约。 |
| [D-20261210-1020-telemetry-extension-events](designs/archive/D-20261210-1020-telemetry-extension-events/design.md) | D | 遥测 Event 与 Ops 扩展设计 | zhanglongmin | — |
| [F_20261125_1828_team-prompt-event-identity](features/F_20261125_1828_team-prompt-event-identity.md) | F | Team 成员 Prompt 事件的身份隔离 | yangzequ | [D-20261125-1725-team-prompt-event-identity](designs/active/D-20261125-1725-team-prompt-event-identity/design.md) |
| [F_20261212_1818_telemetry-extension-events](features/F_20261212_1818_telemetry-extension-events.md) | F | 遥测 Event 与 Ops 扩展实施 | zhanglongmin | [D-20261210-1020-telemetry-extension-events](designs/archive/D-20261210-1020-telemetry-extension-events/design.md) |

<a id="module-core-foundation-llm"></a>

## core/foundation/llm

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [D-20261112-1120-goal-assessment-isolation](designs/active/D-20261112-1120-goal-assessment-isolation/design.md) | D | Goal 独立评估的轨迹与执行上下文隔离 | alan_cheng | — |
| [F_20261103_0928_model-group-routed-model](features/F_20261103_0928_model-group-routed-model.md) | F | 模型组路由模型的全程命名与可观测 | hh0205 | 无独立 D：issue |
| [F_20261112_1120_goal-assessment-isolation](features/F_20261112_1120_goal-assessment-isolation.md) | F | Goal 评估调用的观测隔离实施 | alan_cheng | [D-20261112-1120-goal-assessment-isolation](designs/active/D-20261112-1120-goal-assessment-isolation/design.md) |
| [B_20261105_1628_llm-usage-model-name-response-first](bugfix/core_runtime/B_20261105_1628_llm-usage-model-name-response-first.md) | B | LLM usage.model_name 改为响应体 model 优先 | yidaaichixia | 无独立 D：语义纠错类修复；依据 GenAI 语义约定对 gen_ai.response.model 的定义（生成响应的模型名）与同文件 response_model 既有响应体优先取法，无独立方案取舍需要设计文档。 |
| [B_20261110_2112_anthropic-disabled-thinking-fallback](bugfix/core_runtime/B_20261110_2112_anthropic-disabled-thinking-fallback.md) | B | Anthropic Messages 支持图谱关闭思考失败后的回退 | lin-xiaoyu | 无独立 D：补齐已有请求级关闭思考回退在 Anthropic 非流式调用中的接入。 |
| [B_20261116_1636_glm53-flash-reasoning-levels](bugfix/core_runtime/B_20261116_1636_glm53-flash-reasoning-levels.md) | B | GLM-5.3-Flash 推理强度与禁用编码修复 | lizhiyuan | 无独立 D：用户已确认继续采用端点/模型族静态能力表；本次仅补齐既有 Zhipu 配置的一个模型族，无独立设计。 |
| [B_20261116_1708_symphony-temperature-fallback](bugfix/core_runtime/B_20261116_1708_symphony-temperature-fallback.md) | B | Symphony 构图在模型拒绝温度参数后恢复 | lin-xiaoyu | 无独立 D：按已确认的发布线补丁方案扩展已有请求参数回退。 |
| [B_20261203_1653_empty-text-provider-boundary](bugfix/core_runtime/B_20261203_1653_empty-text-provider-boundary.md) | B | 模型请求空文本过滤与工具空结果语义保护 | zmingh | 无独立 D：修复已有消息内容与工具结果契约，无独立设计。 |
| [B_20261204_1124_affinity-stream-usage](bugfix/core_runtime/B_20261204_1124_affinity-stream-usage.md) | B | 亲和模式流式响应丢失 usage | MengHan18 | 无独立 D：修复现有 usage 传播契约；用户方案位于工作区 docs_design/D-bug/D3-261204一体机算力亲和usage/02方案/一体机亲和模式usage修复方案.md，未注册独立 D 标识。 |
| [B_20261211_2017_model-stream-cancellation-race](bugfix/core_runtime/B_20261211_2017_model-stream-cancellation-race.md) | B | 模型流读取在 chunk 就绪与外部取消重叠时丢失取消 | zhanglongmin | 无独立 D：修复现有模型流的外部取消传播，沿用首个输出和空闲超时预算。 |

<a id="module-core-foundation-llm-model_clients"></a>

## core/foundation/llm/model_clients

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261117_1727_anthropic-output-limit-errors](bugfix/openjiuwen/core/B_20261117_1727_anthropic-output-limit-errors.md) | B | 模型输出上限截断可见错误修复 | lizhiyuan | 无独立 D：用户在本轮会话确认的 Anthropic 输出上限错误处理范围，未形成独立设计文档。 |

<a id="module-core-foundation-tool"></a>

## core/foundation/tool

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261204_1150_tool-call-timeout](features/F_20261204_1150_tool-call-timeout.md) | F | 显式工具超时与父子 agent 配置继承 | lizhiyuan | 无独立 D：依据用户桌面 design.md 第二部分与本会话确认的增量要求实施；未新建仓内设计文档。 |
| [F_20261209_1900_browser-query-deadlines](features/F_20261209_1900_browser-query-deadlines.md) | F | 浏览器 Query 的分档与共享截止时间 | ShowHsiang | 无独立 D：两仓按已确认方案直接实施，无独立设计文档。 |
| [B_20261203_1653_empty-text-provider-boundary](bugfix/core_runtime/B_20261203_1653_empty-text-provider-boundary.md) | B | 模型请求空文本过滤与工具空结果语义保护 | zmingh | 无独立 D：修复已有消息内容与工具结果契约，无独立设计。 |

<a id="module-core-foundation-tool-mcp"></a>

## core/foundation/tool/mcp

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261204_1654_mcp-server-tls](features/F_20261204_1654_mcp-server-tls.md) | F | MCP 传输按服务校验证书 | hemxzp | 无独立 D：按公仓 issue 7795 确认的范围直接实施。 |

<a id="module-core-runner-callback"></a>

## core/runner/callback

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261127_2030_trigger-parallel-session-injection](bugfix/openjiuwen/core/B_20261127_2030_trigger-parallel-session-injection.md) | B | trigger_parallel 回调会话注入串用修复 | zhangzj | 无独立 D：对既有 AsyncCallbackFramework 契约的小范围实现缺陷修复，未形成独立设计文档。 |
| [B_20261203_0832_signature-cache-pins-rails](bugfix/agent_rl/B_20261203_0832_signature-cache-pins-rails.md) | B | 回调签名缓存以 bound method 为 key，钉住 rail 导致长跑 OOM | TronZhang | 无独立 D：迁移期定位到的宿主内存泄漏，与 verl 版本无关，随离线 RL 迁移一并修复。 |
| [B_20261118_1133_tool-enum-schema](bugfix/core_runtime/B_20261118_1133_tool-enum-schema.md) | B | 工具枚举参数的 JSON 类型推断修复 | liaojunzhuo-sefonsoft | 无独立 D：单模块修复既有 Enum 类型注解的 Schema 生成错误，不新增公开接口或改变枚举合法值契约。 |
| [F_20261204_1150_tool-call-timeout](features/F_20261204_1150_tool-call-timeout.md) | F | 显式工具超时与父子 agent 配置继承 | lizhiyuan | 无独立 D：依据用户桌面 design.md 第二部分与本会话确认的增量要求实施；未新建仓内设计文档。 |
| [B_20261203_1653_empty-text-provider-boundary](bugfix/core_runtime/B_20261203_1653_empty-text-provider-boundary.md) | B | 模型请求空文本过滤与工具空结果语义保护 | zmingh | 无独立 D：修复已有消息内容与工具结果契约，无独立设计。 |

<a id="module-core-foundation-tool-mcp"></a>

## core/foundation/tool/mcp

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261204_1654_mcp-server-tls](features/F_20261204_1654_mcp-server-tls.md) | F | MCP 传输按服务校验证书 | hemxzp | 无独立 D：按公仓 issue 7795 确认的范围直接实施。 |

<a id="module-core-runner-callback"></a>

## core/runner/callback

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261127_2030_trigger-parallel-session-injection](bugfix/openjiuwen/core/B_20261127_2030_trigger-parallel-session-injection.md) | B | trigger_parallel 回调会话注入串用修复 | zhangzj | 无独立 D：对既有 AsyncCallbackFramework 契约的小范围实现缺陷修复，未形成独立设计文档。 |
| [B_20261203_0832_signature-cache-pins-rails](bugfix/agent_rl/B_20261203_0832_signature-cache-pins-rails.md) | B | 回调签名缓存以 bound method 为 key，钉住 rail 导致长跑 OOM | TronZhang | 无独立 D：迁移期定位到的宿主内存泄漏，与 verl 版本无关，随离线 RL 迁移一并修复。 |

<a id="module-core-runner-drunner-dmessage_queue"></a>

## core/runner/drunner/dmessage_queue

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261103_1050_grandocean-review-feedback](bugfix/core_runtime/B_20261103_1050_grandocean-review-feedback.md) | B | grandocean 七项检视意见的兼容性修复 | alan_cheng | 无独立 D：用户明确要求按已有七条检视意见直接开发并补测试，无独立设计文档。 |
| [S_01_runtime-data-compatibility](specs/core_runtime/S_01_runtime-data-compatibility.md) | S | 运行时身份、持久化与流式结束兼容规约 | alan_cheng | — |

<a id="module-core-session"></a>

## core/session

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [D-20261125-1725-team-prompt-event-identity](designs/active/D-20261125-1725-team-prompt-event-identity/design.md) | D | Team 子 Agent Prompt 事件与复合身份恢复设计方案 | yangzequ | — |
| [F_20261124_1707_checkpoint-step-resume-develop](features/F_20261124_1707_checkpoint-step-resume-develop.md) | F | 单 Agent 按 Step 断点续跑移植到 develop | n993577028 | 无独立 D：core 侧正式落地的方案先在 dev-stable 实现并评审（agent-core |
| [B_20261103_1050_grandocean-review-feedback](bugfix/core_runtime/B_20261103_1050_grandocean-review-feedback.md) | B | grandocean 七项检视意见的兼容性修复 | alan_cheng | 无独立 D：用户明确要求按已有七条检视意见直接开发并补测试，无独立设计文档。 |
| [S_01_runtime-data-compatibility](specs/core_runtime/S_01_runtime-data-compatibility.md) | S | 运行时身份、持久化与流式结束兼容规约 | alan_cheng | — |
| [D-20261125-1725-team-prompt-event-identity](designs/active/D-20261125-1725-team-prompt-event-identity/design.md) | D | Team 子 Agent Prompt 事件与复合身份恢复设计方案 | yangzequ | — |
| [F_20261124_1707_checkpoint-step-resume-develop](features/F_20261124_1707_checkpoint-step-resume-develop.md) | F | 单 Agent 按 Step 断点续跑移植到 develop | n993577028 | 无独立 D：core 侧正式落地的方案先在 dev-stable 实现并评审（agent-core |
| [B_20261103_1050_grandocean-review-feedback](bugfix/core_runtime/B_20261103_1050_grandocean-review-feedback.md) | B | grandocean 七项检视意见的兼容性修复 | alan_cheng | 无独立 D：用户明确要求按已有七条检视意见直接开发并补测试，无独立设计文档。 |
| [S_01_runtime-data-compatibility](specs/core_runtime/S_01_runtime-data-compatibility.md) | S | 运行时身份、持久化与流式结束兼容规约 | alan_cheng | — |
| [S_02_session-step-checkpoints](specs/core_runtime/S_02_session-step-checkpoints.md) | S | S_02 单 Agent 按 Step 断点续跑 | n993577028 | — |

<a id="module-core-session-checkpointer"></a>

## core/session/checkpointer

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261124_1707_checkpoint-step-resume-develop](features/F_20261124_1707_checkpoint-step-resume-develop.md) | F | 单 Agent 按 Step 断点续跑移植到 develop | n993577028 | 无独立 D：core 侧正式落地的方案先在 dev-stable 实现并评审（agent-core |
| [B_20261127_1537_pymilvus-dead-import](bugfix/core_runtime/B_20261127_1537_pymilvus-dead-import.md) | B | 删除 inmemory checkpointer 的未使用 pymilvus 导入 | Huazijiayou | 无独立 D：单行未使用导入删除，无独立设计文档。 |
| [B_20261203_0012_windows-test-env-platform-gating](bugfix/core_runtime/B_20261203_0012_windows-test-env-platform-gating.md) | B | Windows 上四组单测误报：环境变量槽位、子进程探针环境、POSIX-only 特性缺 gating、git 路径分隔符 | linghb | 无独立 D：平台特定测试修复与一处返回值归一，不改变公开契约，无需独立设计。 |
| [S_02_session-step-checkpoints](specs/core_runtime/S_02_session-step-checkpoints.md) | S | S_02 单 Agent 按 Step 断点续跑 | n993577028 | — |

<a id="module-core-session-tracer"></a>

## core/session/tracer

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261108_2028_llm-span-model-display-name](bugfix/core_runtime/B_20261108_2028_llm-span-model-display-name.md) | B | llm span 的 gen_ai.request.model 与 span 名显示网关服务 ID 而非模型名缺陷 | yidaaichixia | 无独立 D：常规缺陷修复（遥测展示层纯增量可选字段），无方案取舍与公开契约变更，未归档独立设计。 |

<a id="module-core-single_agent"></a>

## core/single_agent

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [D-20261125-1725-team-prompt-event-identity](designs/active/D-20261125-1725-team-prompt-event-identity/design.md) | D | Team 子 Agent Prompt 事件与复合身份恢复设计方案 | yangzequ | — |
| [F_20261125_1828_team-prompt-event-identity](features/F_20261125_1828_team-prompt-event-identity.md) | F | Team 成员 Prompt 事件的身份隔离 | yangzequ | [D-20261125-1725-team-prompt-event-identity](designs/active/D-20261125-1725-team-prompt-event-identity/design.md) |
| [F_20261204_1150_tool-call-timeout](features/F_20261204_1150_tool-call-timeout.md) | F | 显式工具超时与父子 agent 配置继承 | lizhiyuan | 无独立 D：依据用户桌面 design.md 第二部分与本会话确认的增量要求实施；未新建仓内设计文档。 |
| [B_20261117_1727_anthropic-output-limit-errors](bugfix/openjiuwen/core/B_20261117_1727_anthropic-output-limit-errors.md) | B | 模型输出上限截断可见错误修复 | lizhiyuan | 无独立 D：用户在本轮会话确认的 Anthropic 输出上限错误处理范围，未形成独立设计文档。 |
| [D-20261125-1725-team-prompt-event-identity](designs/active/D-20261125-1725-team-prompt-event-identity/design.md) | D | Team 子 Agent Prompt 事件与复合身份恢复设计方案 | yangzequ | — |
| [F_20261125_1828_team-prompt-event-identity](features/F_20261125_1828_team-prompt-event-identity.md) | F | Team 成员 Prompt 事件的身份隔离 | yangzequ | [D-20261125-1725-team-prompt-event-identity](designs/active/D-20261125-1725-team-prompt-event-identity/design.md) |
| [F_20261204_1150_tool-call-timeout](features/F_20261204_1150_tool-call-timeout.md) | F | 显式工具超时与父子 agent 配置继承 | lizhiyuan | 无独立 D：依据用户桌面 design.md 第二部分与本会话确认的增量要求实施；未新建仓内设计文档。 |
| [B_20261117_1727_anthropic-output-limit-errors](bugfix/openjiuwen/core/B_20261117_1727_anthropic-output-limit-errors.md) | B | 模型输出上限截断可见错误修复 | lizhiyuan | 无独立 D：用户在本轮会话确认的 Anthropic 输出上限错误处理范围，未形成独立设计文档。 |
| [B_20261127_1737_traced-tool-timeout](bugfix/core_runtime/B_20261127_1737_traced-tool-timeout.md) | B | 调用追踪导致 Bash 自定义超时失效 | MengHan18 | 无独立 D：修复已有工具调用预算契约，无新增 API 或独立设计。 |
| [B_20261203_1653_empty-text-provider-boundary](bugfix/core_runtime/B_20261203_1653_empty-text-provider-boundary.md) | B | 模型请求空文本过滤与工具空结果语义保护 | zmingh | 无独立 D：修复已有消息内容与工具结果契约，无独立设计。 |
| [B_20261204_1124_affinity-stream-usage](bugfix/core_runtime/B_20261204_1124_affinity-stream-usage.md) | B | 亲和模式流式响应丢失 usage | MengHan18 | 无独立 D：修复现有 usage 传播契约；用户方案位于工作区 docs_design/D-bug/D3-261204一体机算力亲和usage/02方案/一体机亲和模式usage修复方案.md，未注册独立 D 标识。 |

<a id="module-core-single_agent-agents"></a>

## core/single_agent/agents

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261124_1707_checkpoint-step-resume-develop](features/F_20261124_1707_checkpoint-step-resume-develop.md) | F | 单 Agent 按 Step 断点续跑移植到 develop | n993577028 | 无独立 D：core 侧正式落地的方案先在 dev-stable 实现并评审（agent-core |
| [S_02_session-step-checkpoints](specs/core_runtime/S_02_session-step-checkpoints.md) | S | S_02 单 Agent 按 Step 断点续跑 | n993577028 | — |

<a id="module-core-sys_operation"></a>

## core/sys_operation

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261104_1720_tool-execution-environment](features/F_20261104_1720_tool-execution-environment.md) | F | 工具执行环境作用域 | alan_cheng | 无独立 D：无独立 D；在现有 harness 工具调用与 team 会话存储契约上的小范围扩展。 |
| [B_20261104_2054_recovered-context-seed-and-execution-environment](bugfix/agent_teams/B_20261104_2054_recovered-context-seed-and-execution-environment.md) | B | 冷恢复后成员策略 seed 与执行环境传递修复 | alan_cheng | 无独立 D：无独立 D；修复 F_20261104_1720_tool-execution-environment / F_20261104_1721_session-execution-settings 在冷恢复与远程调用路径上的遗漏。 |
| [B_20261218_1144_windows-uac-result](bugfix/harness/B_20261218_1144_windows-uac-result.md) | B | Windows 授权启动与子进程结果混淆 | ShowHsiang | 无独立 D：用户确认按现有工具和权限契约修复，无独立设计。 |

<a id="module-core-workflow"></a>

## core/workflow

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261116_2246_subworkflow-stream-batch-mode](bugfix/core_runtime/B_20261116_2246_subworkflow-stream-batch-mode.md) | B | 子工作流默认批式配置被流式边调用时 _sub_stream 必崩的缩进缺陷 | CharlesWang2030 | 无独立 D：常规缺陷修复，未归档独立设计；修复方案在 CORE-02 问题分析归档中确认（缩进修正 + 批式回退），沿用 _sub_invoke 既有批式返回契约，无新增公开 API。 |

<a id="module-extensions"></a>

## extensions

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261126_2140_aio-provider-contract](bugfix/openjiuwen/B_20261126_2140_aio-provider-contract.md) | B | AIO sandbox provider 忽略 overwrite 与 cwd 契约并用 chunk_size 截断读取 | linghb | 无独立 D：对 AIO provider 与兄弟 provider 契约对齐的修复,不改变公共接口,无需独立设计。 |
| [B_20261126_2165_jiuwenbox-windows-killpg](bugfix/openjiuwen/B_20261126_2165_jiuwenbox-windows-killpg.md) | B | jiuwenbox 本地超时清理在 Windows 上因 AttributeError 失效留下孤儿进程 | linghb | 无独立 D：单点异常类型修正,不改变任何契约,无需独立设计。 |

<a id="module-extensions-tracer_otel"></a>

## extensions.tracer_otel

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261105_1405_otel-decorator-llm-telemetry](features/F_20261105_1405_otel-decorator-llm-telemetry.md) | F | 装饰器 llm span 遥测纯新增（弃外保内） | yidaaichixia | 无独立 D：方案在遥测重构评审讨论与 GitCode PR 线程（!3570/!3571 撤回后重做为纯新增线）中确认，无独立 D 文档。 |

<a id="module-extensions-a2a"></a>

## extensions/a2a

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261103_1050_grandocean-review-feedback](bugfix/core_runtime/B_20261103_1050_grandocean-review-feedback.md) | B | grandocean 七项检视意见的兼容性修复 | alan_cheng | 无独立 D：用户明确要求按已有七条检视意见直接开发并补测试，无独立设计文档。 |
| [S_01_runtime-data-compatibility](specs/core_runtime/S_01_runtime-data-compatibility.md) | S | 运行时身份、持久化与流式结束兼容规约 | alan_cheng | — |

<a id="module-extensions-observability"></a>

## extensions/observability

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [D-20261112-1120-goal-assessment-isolation](designs/active/D-20261112-1120-goal-assessment-isolation/design.md) | D | Goal 独立评估的轨迹与执行上下文隔离 | alan_cheng | — |
| [D-20261210-1020-telemetry-extension-events](designs/archive/D-20261210-1020-telemetry-extension-events/design.md) | D | 遥测 Event 与 Ops 扩展设计 | zhanglongmin | — |
| [SDD-0022](designs/proposals/SDD-0022-trajectory-observability-framework/design.md) | D | 轨迹观测框架：基于 OTel GenAI 语义约定的 Harness 与 Team 轨迹采集和处理 | @alan_cheng | — |
| [SDD-0023](designs/proposals/SDD-0023-trajectory-export-langfuse-otel/design.md) | D | 轨迹导出：Langfuse 适配与 OTel 兼容平台上报（含文件 WAL 与离线导入） | @alan_cheng | — |
| [F_20261103_0928_model-group-routed-model](features/F_20261103_0928_model-group-routed-model.md) | F | 模型组路由模型的全程命名与可观测 | hh0205 | 无独立 D：issue |
| [F_20261104_1638_drop-llm-span-cost-attrs](features/F_20261104_1638_drop-llm-span-cost-attrs.md) | F | LLM span 去掉 usage cost 属性（openjiuwen.gen_ai.usage.*_cost） | weixin_39960157 | 无独立 D：纯删减类变更（去掉一处已定属性的发射），无方案级取舍需要独立设计；键的引入背景与命名迁移见 |
| [F_20261112_1120_goal-assessment-isolation](features/F_20261112_1120_goal-assessment-isolation.md) | F | Goal 评估调用的观测隔离实施 | alan_cheng | [D-20261112-1120-goal-assessment-isolation](designs/active/D-20261112-1120-goal-assessment-isolation/design.md) |
| [F_20261123_1139_trajectory-sequence-store](features/F_20261123_1139_trajectory-sequence-store.md) | F | 演进轨迹消息序列共享 | zhangzhongteng | 无独立 D：依据用户在本次任务中提供并要求执行的方案，无独立 D 文件。 |
| [F_20261123_1804_observability-export-gate](features/F_20261123_1804_observability-export-gate.md) | F | 采集需求与导出需求拆分：observability 导出闸门 | hh0205 | 无独立 D：落实 GitCode jiuwenswarm issue 4327 第 3 条（trajectory_ui 不能影响 observability 功能）的 Core 侧能力，无独立 D 文档。 |
| [F_20261212_1818_telemetry-extension-events](features/F_20261212_1818_telemetry-extension-events.md) | F | 遥测 Event 与 Ops 扩展实施 | zhanglongmin | [D-20261210-1020-telemetry-extension-events](designs/archive/D-20261210-1020-telemetry-extension-events/design.md) |
| [B_20261102_1120_avatar-child-session-trace-root](bugfix/agent_teams/B_20261102_1120_avatar-child-session-trace-root.md) | B | Swarmflow avatar child session 找不到 Team 轨迹 root | wangcan103 | 无独立 D：普通缺陷修复；沿用 S_18 的 session 隔离契约，无独立设计 |

<a id="module-extensions-tracer_otel"></a>

## extensions/tracer_otel

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261104_1638_drop-llm-span-cost-attrs](features/F_20261104_1638_drop-llm-span-cost-attrs.md) | F | LLM span 去掉 usage cost 属性（openjiuwen.gen_ai.usage.*_cost） | weixin_39960157 | 无独立 D：纯删减类变更（去掉一处已定属性的发射），无方案级取舍需要独立设计；键的引入背景与命名迁移见 |
| [F_20261104_2034_converge-tpot-attr-key](features/F_20261104_2034_converge-tpot-attr-key.md) | F | TPOT 属性键收敛（inter_token_latency_ms → tpot_ms） | weixin_39960157 | 无独立 D：键名纠错类变更；"one fact, one key / no reader fallback chain" 的规范依据为 observability/semconv.py 成文评注（b0134c30d 引入、544ea2838 重申），无独立方案取舍需要设计文档。 |
| [B_20261108_2028_llm-span-model-display-name](bugfix/core_runtime/B_20261108_2028_llm-span-model-display-name.md) | B | llm span 的 gen_ai.request.model 与 span 名显示网关服务 ID 而非模型名缺陷 | yidaaichixia | 无独立 D：常规缺陷修复（遥测展示层纯增量可选字段），无方案取舍与公开契约变更，未归档独立设计。 |

<a id="module-harness"></a>

## harness

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [D-20261110-1903-team-goal-mode](designs/active/D-20261110-1903-team-goal-mode/design.md) | D | Team Leader 与成员 Goal 模式设计方案 | alan_cheng | — |
| [D-20261112-1120-goal-assessment-isolation](designs/active/D-20261112-1120-goal-assessment-isolation/design.md) | D | Goal 独立评估的轨迹与执行上下文隔离 | alan_cheng | — |
| [D-20261125-1725-team-prompt-event-identity](designs/active/D-20261125-1725-team-prompt-event-identity/design.md) | D | Team 子 Agent Prompt 事件与复合身份恢复设计方案 | yangzequ | — |
| [SDD-0006](designs/archive/SDD-0006-native-harness-async-tool-control-and-spill/design.md) | D | 原生 Harness 异步工具管控框架与磁盘溢写 | @alan_cheng | — |
| [SDD-0022](designs/proposals/SDD-0022-trajectory-observability-framework/design.md) | D | 轨迹观测框架：基于 OTel GenAI 语义约定的 Harness 与 Team 轨迹采集和处理 | @alan_cheng | — |
| [SDD-0024](designs/proposals/SDD-0024-trajectory-projection-evolution-rl/design.md) | D | 轨迹投影：把 OTel 标准轨迹投影为自演进与在线 AgentRL 输入 | @alan_cheng | — |
| [F_01_ask-user-otel-events](features/harness/F_01_ask-user-otel-events.md) | F | F_01 ask_user 跨中断 OTel 事件 | alan_cheng | 待核实 |
| [F_01_task-scoped-web-research](features/harness/F_01_task-scoped-web-research.md) | F | F_01 任务级 Web 检索配置 | l_x_d | 待核实 |
| [F_02_configured-paid-search](features/harness/F_02_configured-paid-search.md) | F | F_02 Configured Paid Search | m056838700 | 待核实 |
| [F_02_genai-semconv-tool-spans](features/harness/F_02_genai-semconv-tool-spans.md) | F | GenAI 工具 Span 标准化 | alan_cheng | 待核实 |
| [F_03_harness-providers-and-manifest-factory](features/harness/F_03_harness-providers-and-manifest-factory.md) | F | Harness Providers、DeepAgent IO Adapter 与 Manifest 工厂 | alan_cheng | 待核实 |
| [F_04_authoritative-terminal-stream](features/harness/F_04_authoritative-terminal-stream.md) | F | F_04 Authoritative Terminal Stream | m056838700 | 待核实 |
| [F_04_tool-result-llm-rendering](features/harness/F_04_tool-result-llm-rendering.md) | F | 工具结果面向模型的纯文本渲染 | alan_cheng | 待核实 |
| [F_05_browser-task-integrity](features/harness/F_05_browser-task-integrity.md) | F | F_05 Browser Task Integrity | m056838700 | 待核实 |
| [F_05_claude-turn-boundary-from-delivery-receipts](features/harness/F_05_claude-turn-boundary-from-delivery-receipts.md) | F | F_05 Claude Turn Boundaries from Delivery Receipts | alan_cheng | 待核实 |
| [F_06_browser-execution-and-completion](features/harness/F_06_browser-execution-and-completion.md) | F | Browser Execution and Completion Boundaries | m056838700 | 待核实 |
| [F_06_opt-in-stream-task-lifecycle](features/harness/F_06_opt-in-stream-task-lifecycle.md) | F | F_06 可选流式后台任务生命周期 | 待确认 | 待核实 |
| [F_07_browser-jev-policy](features/harness/F_07_browser-jev-policy.md) | F | Browser Jev Policy with LLM Fallback | 待确认 | 待核实 |
| [F_07_session-checkpointer-injection](features/harness/F_07_session-checkpointer-injection.md) | F | F_07 Session 级 checkpointer 注入 | 待确认 | 待核实 |
| [F_07_third-party-harness-provider-packages](features/harness/F_07_third-party-harness-provider-packages.md) | F | 第三方 Harness Provider 包：entry point 发现与生成 skill | alan_cheng | 待核实 |
| [F_08_browser-jev-handover](features/harness/F_08_browser-jev-handover.md) | F | Browser Jev Segmented Handover | 待确认 | 待核实 |
| [F_08_provider-owned-model-config](features/harness/F_08_provider-owned-model-config.md) | F | Provider 自有的模型映射：`ModelChoice` + `model_config` | alan_cheng | 待核实 |
| [F_09_auth-fallback-as-a-protocol-capability](features/harness/F_09_auth-fallback-as-a-protocol-capability.md) | F | 认证回退做成协议能力：`AUTH_FALLBACK` + 骨架统一流程 | alan_cheng | 待核实 |
| [F_09_browser-runtime-phase-contract](features/harness/F_09_browser-runtime-phase-contract.md) | F | Browser runtime phase contracts and verified handover | 待确认 | 待核实 |
| [F_10_browser-runtime-simplification](features/harness/F_10_browser-runtime-simplification.md) | F | Browser runtime simplification and shared execution facts | 待确认 | 待核实 |
| [F_10_hot-replacing-installed-providers](features/harness/F_10_hot-replacing-installed-providers.md) | F | 已安装 provider 的热替换：按 RECORD 指纹重新导入 | alan_cheng | 待核实 |
| [F_11_browser-p0-closure](features/harness/F_11_browser-p0-closure.md) | F | Browser P0 closure after runtime simplification | 待确认 | 待核实 |
| [F_12_browser-jev-shared-observation](features/harness/F_12_browser-jev-shared-observation.md) | F | Shared observation and bounded Jev coverage after September 24 replay | 待确认 | 待核实 |
| [F_13_browser-local-decision-loop](features/harness/F_13_browser-local-decision-loop.md) | F | Browser local decision loop and shared observation lifecycle | 待确认 | 待核实 |
| [F_14_browser-model-usage-summary](features/harness/F_14_browser-model-usage-summary.md) | F | Browser model usage at task completion | 待确认 | 待核实 |
| [F_15_browser-jev-decision-context](features/harness/F_15_browser-jev-decision-context.md) | F | Browser Jev decision context and handover repairs | 待确认 | 待核实 |
| [F_16_browser-lean-guards](features/harness/F_16_browser-lean-guards.md) | F | Browser lean guards: general guarantees instead of special cases | 待确认 | 待核实 |
| [F_17_browser-runtime-reduction](features/harness/F_17_browser-runtime-reduction.md) | F | Browser runtime reduction | 待确认 | 待核实 |
| [F_18_browser-receipts-and-local-continuity](features/harness/F_18_browser-receipts-and-local-continuity.md) | F | Browser receipts, observation reuse and local continuity | 待确认 | 待核实 |
| [F_19_browser-observation-first-results](features/harness/F_19_browser-observation-first-results.md) | F | Browser observation-first results | 待确认 | 待核实 |
| [F_20261027_1810_ttse-plugin-runtime](features/F_20261027_1810_ttse-plugin-runtime.md) | F | TTSE 插件构造上下文与关闭生命周期 | xinyang_bali | 无独立 D：用户确认执行外部 TTSE Rail 插件适配方案，原文位于 D:/files/自演进/方案/ttse适配code agent。 |
| [F_20261103_0928_model-group-routed-model](features/F_20261103_0928_model-group-routed-model.md) | F | 模型组路由模型的全程命名与可观测 | hh0205 | 无独立 D：issue |
| [F_20261104_1720_tool-execution-environment](features/F_20261104_1720_tool-execution-environment.md) | F | 工具执行环境作用域 | alan_cheng | 无独立 D：无独立 D；在现有 harness 工具调用与 team 会话存储契约上的小范围扩展。 |
| [F_20261110_1922_team-goal-mode](features/F_20261110_1922_team-goal-mode.md) | F | Team Leader 与成员 Goal 模式实施与决策归档 | alan_cheng | [D-20261110-1903-team-goal-mode](designs/active/D-20261110-1903-team-goal-mode/design.md) |
| [F_20261112_1120_goal-assessment-isolation](features/F_20261112_1120_goal-assessment-isolation.md) | F | Goal 评估调用的观测隔离实施 | alan_cheng | [D-20261112-1120-goal-assessment-isolation](designs/active/D-20261112-1120-goal-assessment-isolation/design.md) |
| [F_20261125_1828_team-prompt-event-identity](features/F_20261125_1828_team-prompt-event-identity.md) | F | Team 成员 Prompt 事件的身份隔离 | yangzequ | [D-20261125-1725-team-prompt-event-identity](designs/active/D-20261125-1725-team-prompt-event-identity/design.md) |
| [F_20261126_1111_minimal-read-file](features/F_20261126_1111_minimal-read-file.md) | F | Minimal 复用 read_file 的分页与图片修复 | MengHan18 | 无独立 D：依据跨仓 docs_design/F-极简模式开发/02_方案/01_JiuwenSwarm极简模式方案.md v2，未另分配仓内 D 编号。 |
| [F_20261204_1150_tool-call-timeout](features/F_20261204_1150_tool-call-timeout.md) | F | 显式工具超时与父子 agent 配置继承 | lizhiyuan | 无独立 D：依据用户桌面 design.md 第二部分与本会话确认的增量要求实施；未新建仓内设计文档。 |
| [F_20261209_1900_browser-query-deadlines](features/F_20261209_1900_browser-query-deadlines.md) | F | 浏览器 Query 的分档与共享截止时间 | ShowHsiang | 无独立 D：两仓按已确认方案直接实施，无独立设计文档。 |
| [F_20_react-iteration-limit](features/harness/F_20_react-iteration-limit.md) | F | F_20 ReAct 迭代耗尽后的结构化结果 | openJiuwen-bot | 待核实 |
| [F_21_browser-decision-observation-handoff](features/harness/F_21_browser-decision-observation-handoff.md) | F | Browser decision observation and local handoff | 待确认 | 待核实 |
| [F_21_cua-desktop-subagent](features/harness/F_21_cua-desktop-subagent.md) | F | cua_agent desktop subagent | kwangyyinc | 待核实 |
| [F_22_agent-template-card-and-async-loader](features/harness/F_22_agent-template-card-and-async-loader.md) | F | AgentTemplate 卡片与异步加载器 | alan_cheng | 待核实 |
| [F_22_browser-receipts-and-local-recovery](features/harness/F_22_browser-receipts-and-local-recovery.md) | F | Browser receipts and local recovery | 待确认 | 待核实 |
| [F_22_cli-jiuwen-memory-rail-mount-and-switch](features/harness/F_22_cli-jiuwen-memory-rail-mount-and-switch.md) | F | F_22 CLI 挂载 JiuwenMemoryRail 与启用开关 | huangyuzhe | 待核实 |
| [F_23_browser-reader-admission-and-stale-recovery](features/harness/F_23_browser-reader-admission-and-stale-recovery.md) | F | Browser reader admission and stale observation recovery | 待确认 | 待核实 |
| [F_23_progressive-tool-discovery-metadata](features/harness/F_23_progressive-tool-discovery-metadata.md) | F | 渐进式工具发现元数据 | MengHan18 | 无独立 D：复用现有渐进式工具发现架构，仅增加向后兼容的卡片元数据扩展点 |
| [F_24_browser-dispatch-facts-and-local-recovery](features/harness/F_24_browser-dispatch-facts-and-local-recovery.md) | F | Browser dispatch facts and local recovery | 待确认 | 待核实 |
| [F_25_browser-local-capabilities-and-recovery](features/harness/F_25_browser-local-capabilities-and-recovery.md) | F | Browser local capabilities and recovery | 待确认 | 待核实 |
| [F_26_browser-fact-handoff-and-stream-diagnostics](features/harness/F_26_browser-fact-handoff-and-stream-diagnostics.md) | F | Browser fact handoff and stream diagnostics | ShowHsiang | 待核实 |
| [F_26_prompt-attachment-event-agent-loop](features/harness/F_26_prompt-attachment-event-agent-loop.md) | F | Prompt Attachment Agent Loop 事件接入 | yangzequ | 待核实 |
| [F_27_browser-local-intent-and-reader-decisions](features/harness/F_27_browser-local-intent-and-reader-decisions.md) | F | Browser local intent continuity and reader decisions | ShowHsiang | 待核实 |
| [F_27_tool-registration-event-bridge](features/harness/F_27_tool-registration-event-bridge.md) | F | tool.register 启动工具登记桥接 | 待确认 | 待核实 |
| [F_28_browser-source-and-local-continuity](features/harness/F_28_browser-source-and-local-continuity.md) | F | Browser source retention and local continuity after develop integration | ShowHsiang | 待核实 |
| [F_28_subagent-registration-event-bridge](features/harness/F_28_subagent-registration-event-bridge.md) | F | agent.register 启动 SubAgent 登记桥接 | 待确认 | 待核实 |
| [F_29_browser-shared-state-and-source-delivery](features/harness/F_29_browser-shared-state-and-source-delivery.md) | F | Browser shared-state lifecycle and complete retained-source delivery | ShowHsiang | 待核实 |
| [F_30_browser-output-and-dispatch-contracts](features/F_30_browser-output-and-dispatch-contracts.md) | F | Browser output limits and local dispatch contracts | ShowHsiang | 无独立 D：Implements the approved multiversion analysis section 19 using existing browser contracts. |
| [B_20261104_2030_cancellation-cause-lifecycle](bugfix/core_runtime/B_20261104_2030_cancellation-cause-lifecycle.md) | B | 压缩取消一律误报 failed 及标记生命周期残留窗口缺陷 | CharlesWang2030 | 无独立 D：c4e52b7c 引入 cancellation cause 注册表属于常规缺陷修复，未归档独立设计；本次为对该提交检视发现的标记生命周期缺陷的后续修复，沿用注册表现有契约（TTL、非消费式 resolve、前缀继承）。 |
| [B_20261114_1107_interactive-memory-turn](bugfix/harness/B_20261114_1107_interactive-memory-turn.md) | B | 交互式中断恢复后记忆丢失修复 | robin1217 | 无独立 D：本次按对话中确认的 D3 收敛方案修复，未建立独立 D 文档；外部 F08 的 D3 是决策编号，不是设计资产标识。 |
| [B_20261111_2006_sandbox-shell-output](bugfix/harness/B_20261111_2006_sandbox-shell-output.md) | B | 本地沙箱内回读 Shell 超长输出 | 羿寒 王 | 无独立 D：按已确认的沙箱内存储方案修复现有工具结果回读契约。 |
| [B_20261114_1107_interactive-memory-turn](bugfix/harness/B_20261114_1107_interactive-memory-turn.md) | B | 交互式中断恢复后记忆丢失修复 | robin1217 | 无独立 D：本次按对话中确认的 D3 收敛方案修复，未建立独立 D 文档；外部 F08 的 D3 是决策编号，不是设计资产标识。 |
| [B_20261117_2130_subagent-type-name-variants](bugfix/harness/B_20261117_2130_subagent-type-name-variants.md) | B | subagent_type 名称机械变体导致子代理委派失败 | mulderlover | 无独立 D：确定性名称归一化缺陷修复，无独立设计；只映射到已注册/已允许名称，不做模糊匹配 |
| [B_20261126_2055_lsp-client-crash-reporting](bugfix/harness/B_20261126_2055_lsp-client-crash-reporting.md) | B | LSP 客户端 EOF 崩溃不上报、超时请求条目泄漏与 Windows 文件 URI 未编码 | linghb | 无独立 D：对 LSP 客户端通信层的三处确定性缺陷修复，不改变对外契约，无需独立设计。 |
| [B_20261201_1844_team-memory-background-close](bugfix/harness/B_20261201_1844_team-memory-background-close.md) | B | 团队收尾与记忆后台写入解耦 | Wang Tao | 无独立 D：按已确认的缺陷修复方案调整 Team 清理，不新增持久化队列或抽取接口。 |
| [B_20261203_1800_bilingual-persona](bugfix/harness/B_20261203_1800_bilingual-persona.md) | B | persona / instruction / AGENT 假双语导致英文会话仍注入中文人设 | cursor-agent | 无独立 D：无独立 D；契约修订见 S_13_resources-packages；关联 GitCode |
| [B_20261214_1715_turn-start-tool-context](bugfix/harness/B_20261214_1715_turn-start-tool-context.md) | B | turn.start 中的工具直调遗漏本轮 RunContext | zhangyaomaggie | 无独立 D：修复已有 Ops 执行入口的上下文传递，沿用 Events S_01 第 8 节的权限检查契约。 |
| [B_20261216_1145_skill-retrieval-loop](bugfix/agent_teams/B_20261216_1145_skill-retrieval-loop.md) | B | 成员装配前异步准备检索目录 | lin-xiaoyu | 无独立 D：基于 JiuwenSwarm 反馈定位的跨仓缺陷，沿用现有装配接口与检索契约。 |
| [S_01_public-api-and-construction](specs/harness/S_01_public-api-and-construction.md) | S | S_01 公开 API 表面与构造流 | yangzequ | — |
| [S_02_deep-agent-architecture](specs/harness/S_02_deep-agent-architecture.md) | S | S_02 DeepAgent 架构 | yangzequ | — |
| [S_03_task-loop](specs/harness/S_03_task-loop.md) | S | S_03 TaskLoop 事件体系 | yangzequ | — |
| [S_04_rails-contract](specs/harness/S_04_rails-contract.md) | S | S_04 Rails 契约 | yangzequ | — |
| [S_05_tools-contract](specs/harness/S_05_tools-contract.md) | S | S_05 工具契约 | yangzequ | — |
| [S_06_prompts-and-l10n](specs/harness/S_06_prompts-and-l10n.md) | S | S_06 Prompts 与 i18n | yangzequ | — |
| [S_07_skill-library-state](specs/harness/S_07_skill-library-state.md) | S | S_07 Skill 库开关状态 | yangzequ | — |
| [S_08_security-engine](specs/harness/S_08_security-engine.md) | S | S_08 安全引擎 | yangzequ | — |
| [S_09_workspace](specs/harness/S_09_workspace.md) | S | S_09 Workspace | yangzequ | — |
| [S_10_subagent-runtime](specs/harness/S_10_subagent-runtime.md) | S | S_10 SubAgent 运行时 | yangzequ | — |
| [S_11_goal-and-evaluation](specs/harness/S_11_goal-and-evaluation.md) | S | S_11 Goal 与评估 | yangzequ | — |
| [S_12_manifest-declarative-assembly](specs/harness/S_12_manifest-declarative-assembly.md) | S | S_12 Manifest 声明式装配 | yangzequ | — |
| [S_13_resources-packages](specs/harness/S_13_resources-packages.md) | S | S_13 资源包加载（Plugin / AgentTemplate） | yangzequ | — |
| [S_14_lsp-integration](specs/harness/S_14_lsp-integration.md) | S | S_14 LSP 集成 | yangzequ | — |
| [S_15_cli-and-config](specs/harness/S_15_cli-and-config.md) | S | S_15 CLI 与配置 | yangzequ | — |
| [S_16_kv-cache-subagent-lifecycle](specs/harness/S_16_kv-cache-subagent-lifecycle.md) | S | S_16 KV Cache 子代理生命周期 | MengHan18 | — |
| [S_17_personal-context](specs/harness/S_17_personal-context.md) | S | S_17 Personal Context | yangzequ | — |
| [S_18_subagents-and-lifecycle](specs/harness/S_18_subagents-and-lifecycle.md) | S | S_18 SubAgent 预设与生命周期 | yangzequ | — |
| [S_19_harness-providers](specs/harness/S_19_harness-providers.md) | S | S_19 Harness Providers（协议实现、IO Adapter 与 Manifest 工厂） | alan_cheng | — |

<a id="module-harness-moa"></a>

## harness/moa

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261117_1727_anthropic-output-limit-errors](bugfix/openjiuwen/core/B_20261117_1727_anthropic-output-limit-errors.md) | B | 模型输出上限截断可见错误修复 | lizhiyuan | 无独立 D：用户在本轮会话确认的 Anthropic 输出上限错误处理范围，未形成独立设计文档。 |

<a id="module-harness-observability"></a>

## harness/observability

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261123_1804_observability-export-gate](features/F_20261123_1804_observability-export-gate.md) | F | 采集需求与导出需求拆分：observability 导出闸门 | hh0205 | 无独立 D：落实 GitCode jiuwenswarm issue 4327 第 3 条（trajectory_ui 不能影响 observability 功能）的 Core 侧能力，无独立 D 文档。 |

<a id="module-harness-personal_context"></a>

## harness/personal_context

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261210_1429_capacity-worker-cancellation](bugfix/harness/B_20261210_1429_capacity-worker-cancellation.md) | B | PersonalContext 容量维护须向调用方传播取消 | ShowHsiang | 无独立 D：恢复现有取消与子进程回收契约，不改变维护策略或浏览器任务时限。 |

<a id="module-harness-prompts-tools"></a>

## harness/prompts/tools

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261218_1144_windows-uac-result](bugfix/harness/B_20261218_1144_windows-uac-result.md) | B | Windows 授权启动与子进程结果混淆 | ShowHsiang | 无独立 D：用户确认按现有工具和权限契约修复，无独立设计。 |

<a id="module-harness-rails"></a>

## harness/rails

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F-20261107-1700-coding-document-memory](features/F_20261107_1700_coding-document-memory.md) | F | Coding 文档记忆 Rail | Wang Tao | 无独立 D：依据本会话已确认的跨仓 Coding 文档记忆方案及后续交互轮次复用决定；AutoMemory 保留宿主原有开关。 |
| [F-20261118-1150-team-document-memory](features/F_20261118_1150_team-document-memory.md) | F | Team 接入 Jiuwen 文档记忆 | Wang Tao | 无独立 D：依据 D-20261113-2017-jiuwen-memory-team-upgrade 及已确认的跨仓 Team 方案。 |
| [F_20261124_1707_checkpoint-step-resume-develop](features/F_20261124_1707_checkpoint-step-resume-develop.md) | F | 单 Agent 按 Step 断点续跑移植到 develop | n993577028 | 无独立 D：core 侧正式落地的方案先在 dev-stable 实现并评审（agent-core |
| [B_20261201_1604_progressive-tool-rejection-state](bugfix/openjiuwen/harness/rails/B_20261201_1604_progressive-tool-rejection-state.md) | B | 渐进式工具拒绝结果显式报告失败 | ToNy_St4rk | 无独立 D：依据 jiuwenswarm Issue 7320 修复既有拒绝结果契约，无独立设计。 |
| [S_02_session-step-checkpoints](specs/core_runtime/S_02_session-step-checkpoints.md) | S | S_02 单 Agent 按 Step 断点续跑 | n993577028 | — |

<a id="module-harness-rails-evolution"></a>

## harness/rails/evolution

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261123_1139_trajectory-sequence-store](features/F_20261123_1139_trajectory-sequence-store.md) | F | 演进轨迹消息序列共享 | zhangzhongteng | 无独立 D：依据用户在本次任务中提供并要求执行的方案，无独立 D 文件。 |

<a id="module-harness-rails-memory"></a>

## harness/rails/memory

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261127_1458_jiuwen-memory-uninit-event-loop](bugfix/harness/B_20261127_1458_jiuwen-memory-uninit-event-loop.md) | B | JiuwenMemoryRail 卸载阻塞事件循环修复 | Wang Tao | 无独立 D：按已确认的最小方案修复卸载实现，补充 Work Rail 的等待收尾入口，不改变通用生命周期机制。 |

<a id="module-harness-rails-skills"></a>

## harness/rails/skills

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261221_1642_skill-refresh-shared-subagent-rail](bugfix/harness/B_20261221_1642_skill-refresh-shared-subagent-rail.md) | B | 子代理共享 SkillUseRail 导致 Skill 刷新失败 | william9200000 | 无独立 D：用户确认跳过独立设计，按现有 create_subagent 的 fork_for_agent 分发做最小修复。 |

<a id="module-harness-security"></a>

## harness/security

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261203_0012_windows-test-env-platform-gating](bugfix/core_runtime/B_20261203_0012_windows-test-env-platform-gating.md) | B | Windows 上四组单测误报：环境变量槽位、子进程探针环境、POSIX-only 特性缺 gating、git 路径分隔符 | linghb | 无独立 D：平台特定测试修复与一处返回值归一，不改变公开契约，无需独立设计。 |
| [B_20261216_1426_shell-registry-regex-backtracking](bugfix/harness/B_20261216_1426_shell-registry-regex-backtracking.md) | B | shell_registry_delete 正则嵌套量词导致指数回溯，阻塞权限判定 | liangfuqi | 无独立 D：只修正内置命令行规则的写法，不改权限三态、规则集合、严重度或判定优先级，无独立设计。 |

<a id="module-harness-subagents"></a>

## harness/subagents

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261029_1852_optional-handoff-and-resume](features/F_20261029_1852_optional-handoff-and-resume.md) | F | Optional browser handoff recovery and invocation-exit lifecycle | ShowHsiang | 无独立 D：Implements the approved consolidated multiversion report section 22 using existing browser contracts. |
| [B_20261102_1733_browser-pr-contract-review](bugfix/harness/B_20261102_1733_browser-pr-contract-review.md) | B | Browser PR budget and exception contract corrections | ShowHsiang | 无独立 D：Local corrections to the existing explicit-budget and fact-retention contracts; no new architecture or feature. |

| [F_20261208_1357_browser-tool-ownership](features/F_20261208_1357_browser-tool-ownership.md) | F | 并发浏览器子代理工具所有权隔离 | ShowHsiang | 无独立 D：按用户确认的 jiuwenswarm issue 14233 现场分析修复现有所有权与任务清理契约，无独立设计。 |
| [B_20261102_1733_browser-pr-contract-review](bugfix/harness/B_20261102_1733_browser-pr-contract-review.md) | B | Browser PR budget and exception contract corrections | ShowHsiang | 无独立 D：Local corrections to the existing explicit-budget and fact-retention contracts; no new architecture or feature. |

<a id="module-harness-task_loop"></a>

## harness/task_loop

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261201_1222_steer-settle-race](bugfix/agent_teams/B_20261201_1222_steer-settle-race.md) | B | steer 晚到撞上回合收尾被滞留共享队列，报数团队永久静止（#7296） | zhanglongmin | 无独立 D：方案在缺陷分析对话中与用户逐点确认（交接复用 follow-up 准入、pause 不动、PAUSING 一律排队、abort 对称丢弃），无独立 D。队列语义依据见 openjiuwen/agent_teams/harness/AGENTS.md「输入队列」段与 S_18。关联 issue：jiuwenswarm#7296（<https://gitcode.com/openJiuwen/jiuwenswarm/issues/7296>），分析归档于 D:\issues\jiiuwenswarm\7296\analysis.md。 |

<a id="module-harness-tools-browser_move"></a>

## harness/tools/browser_move

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261029_1852_optional-handoff-and-resume](features/F_20261029_1852_optional-handoff-and-resume.md) | F | Optional browser handoff recovery and invocation-exit lifecycle | ShowHsiang | 无独立 D：Implements the approved consolidated multiversion report section 22 using existing browser contracts. |

<a id="module-harness-tools-browser_move-decision"></a>

## harness/tools/browser_move/decision

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261102_1733_browser-pr-contract-review](bugfix/harness/B_20261102_1733_browser-pr-contract-review.md) | B | Browser PR budget and exception contract corrections | ShowHsiang | 无独立 D：Local corrections to the existing explicit-budget and fact-retention contracts; no new architecture or feature. |

<a id="module-harness-tools-browser_move-playwright_runtime"></a>

## harness/tools/browser_move/playwright_runtime

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261208_1357_browser-tool-ownership](features/F_20261208_1357_browser-tool-ownership.md) | F | 并发浏览器子代理工具所有权隔离 | ShowHsiang | 无独立 D：按用户确认的 jiuwenswarm issue 14233 现场分析修复现有所有权与任务清理契约，无独立设计。 |
| [B_20261130_2336_probe-cards-outside-viewport](bugfix/harness/B_20261130_2336_probe-cards-outside-viewport.md) | B | browser_probe_cards hides result cards outside the viewport | Kanwal Mehreen | 无独立 D：Local correction to the coverage fields of an existing tool reply; one additive field, no new architecture. |

<a id="module-harness-tools-shell"></a>

## harness/tools/shell

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261218_1144_windows-uac-result](bugfix/harness/B_20261218_1144_windows-uac-result.md) | B | Windows 授权启动与子进程结果混淆 | ShowHsiang | 无独立 D：用户确认按现有工具和权限契约修复，无独立设计。 |

<a id="module-harness-tools-subagent"></a>

## harness/tools/subagent

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261102_1733_browser-pr-contract-review](bugfix/harness/B_20261102_1733_browser-pr-contract-review.md) | B | Browser PR budget and exception contract corrections | ShowHsiang | 无独立 D：Local corrections to the existing explicit-budget and fact-retention contracts; no new architecture or feature. |

<a id="module-harness-tools-worktree"></a>

## harness/tools/worktree

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261203_0012_windows-test-env-platform-gating](bugfix/core_runtime/B_20261203_0012_windows-test-env-platform-gating.md) | B | Windows 上四组单测误报：环境变量槽位、子进程探针环境、POSIX-only 特性缺 gating、git 路径分隔符 | linghb | 无独立 D：平台特定测试修复与一处返回值归一，不改变公开契约，无需独立设计。 |

<a id="module-harness_providers"></a>

## harness_providers

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [D-20261110-1839-leader-external-harness](designs/active/D-20261110-1839-leader-external-harness/design.md) | D | Leader 三方 Harness 插拔设计方案 | alan_cheng | — |
| [F_20261104_1638_drop-llm-span-cost-attrs](features/F_20261104_1638_drop-llm-span-cost-attrs.md) | F | LLM span 去掉 usage cost 属性（openjiuwen.gen_ai.usage.*_cost） | weixin_39960157 | 无独立 D：纯删减类变更（去掉一处已定属性的发射），无方案级取舍需要独立设计；键的引入背景与命名迁移见 |
| [B_20261203_2052_claude-split-assistant-duplicate-output](bugfix/harness/B_20261203_2052_claude-split-assistant-duplicate-output.md) | B | Claude Code 把一条消息拆成多条 AssistantMessage 时整段文本重复输出 | alan_cheng | 无独立 D：映射层的标识修正，协议与 IO adapter 契约不变，无需独立设计。 |
| [B_20261203_2125_external-leader-reply-never-committed](bugfix/agent_teams/B_20261203_2125_external-leader-reply-never-committed.md) | B | 外部 Leader 的回复没有收尾 answer，宿主不提交最后一段回复 | alan_cheng | 无独立 D：补齐外部 Leader 与原生 Leader 相同的回合收尾输出，协议不变，无需独立设计。 |

<a id="module-symphony"></a>

## symphony

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261202_1123_symphony-first-graph-binding](bugfix/openjiuwen/symphony/B_20261202_1123_symphony-first-graph-binding.md) | B | 首次技能图谱构建前的目录绑定 | lin-xiaoyu | 无独立 D：修复首次绑定前读取图谱快照的文件副作用，并兼容旧版本留下的目录。 |
| [B_20261214_1059_homonymous-capability-index](bugfix/openjiuwen/symphony/B_20261214_1059_homonymous-capability-index.md) | B | 同名专家和技能的分类树索引构建 | lin-xiaoyu | 无独立 D：按工单确认的方案恢复既有混合分类树契约。 |
| [B_20261216_1145_skill-retrieval-loop](bugfix/agent_teams/B_20261216_1145_skill-retrieval-loop.md) | B | 成员装配前异步准备检索目录 | lin-xiaoyu | 无独立 D：基于 JiuwenSwarm 反馈定位的跨仓缺陷，沿用现有装配接口与检索契约。 |
| [S_01_taxonomy-build-budget](specs/symphony/S_01_taxonomy-build-budget.md) | S | 分类索引构建预算 | lin-xiaoyu | — |

<a id="module-symphony-shared-fingerprint"></a>

## symphony/shared/fingerprint

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261109_1721_symphony-hidden-skill-scan](bugfix/openjiuwen/symphony/B_20261109_1721_symphony-hidden-skill-scan.md) | B | Symphony 忽略技能归档和隐藏资产 | lin-xiaoyu | 无独立 D：技能文件夹扫描的局部修复。 |

<a id="module-tests-unit_tests-agent-react_agent"></a>

## tests/unit_tests/agent/react_agent

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261118_1219_turn-step-runtime-cleanup](bugfix/core_runtime/B_20261118_1219_turn-step-runtime-cleanup.md) | B | turn.step 测试会话绑定泄漏导致 PR 门禁偶发失败 | liaojunzhuo-sefonsoft | 无独立 D：修复既有测试的资源清理与隔离，不改变生产代码或公开契约，无需独立设计。 |

<a id="module-unclassified"></a>

## 未分类

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [README](designs/README.md) | D | 设计资产 | 待确认 | — |
| [REGISTRY](designs/REGISTRY.md) | D | SDD 编号台账 (REGISTRY) | 待确认 | — |
| [SDD-0001](designs/proposals/SDD-0001-sample-design/design.md) | D | 示例设计文档（脚手架自带，可删除） | @your-handle | — |
| [legacy-documents](designs/legacy-documents.md) | D | 旧格式设计资料 | 待确认 | — |
| [migration-20261026](designs/migration-20261026.md) | D | 设计文档迁移与跨仓引用 | 待确认 | — |
| [swarmchat_design](designs/archive/SSD-0012-swarmchat-design/swarmchat_design.md) | D | 群聊设计 | 待确认 | — |
