---
id: D-20261109-1735-org-task-summary
type: D
title: 跨团队任务协作与汇总
slug: org-task-summary
status: shipped
stage: archive
author: henry hu
reviewers: []
created: '2026-11-09'
updated: '2026-11-09'
archived-date: '2026-11-09'
domain: scheduler
modules:
- agent-teams
tags:
- organization
- cross-team-collaboration
- summary
scope: Organization 跨团队任务协作、聚合选择、正式提交、异常收尾与重绑恢复
related: []
files: []
path_topic: org-task-summary
source_path_date: null
source_path_date_note: 依据既有代码和实施资料补录，未发现这份设计的原始日期。
history_note: 本篇为既有专题原稿补整理，保留原 stage/status 作为当时记录。原稿缺少 reviewers、approved-date，正式历史审批及验收仍待凭据核实。
---

# 跨团队任务协作与汇总

## 1. 设计定位与阅读说明

本设计按现有代码整理 Organization 从根任务认领到最终交付的职责与状态边界。接口和状态契约由 [Organization Spec](../../../specs/agent_teams/S_29_team-organization.md#接口契约)维护，实施过程和验证证据保留在第 11 节关联的 F。

## 2. 背景、目标与范围

多个专业团队可以分别交付组件、验证结果或领域结论。Organization 要明确谁负责完整交付、哪些来源已验收，以及汇总暂停或失败后由谁向用户反馈。

范围包括组织绑定、跨团队任务所有权、子任务验收、聚合选择、汇总执行、提交、交付和重绑恢复。团队内的成员调度、自主看板与唤醒由各自设计维护。宿主的专家团队装配、前端状态和真实模型联调另行处理。

## 3. 设计约束、假设与待决问题

- 复用 [Agent Teams 概述](../../../architecture/agent-teams/overview.md)和[架构](../../../architecture/agent-teams/architecture.md)定义的 Team 运行时与工具装配。参与组织的 Leader 在同一进程运行并共享 TeamDB。Organization 以数据库任务、验收和执行状态为准，事件用于通知。
- `TeamAgentSpec.enable_organization` 默认开启。组织工具按角色挂载到具备相应能力的 Leader。未绑定团队沿用原有运行入口，普通成员使用团内工具。组织文件发布受团队和共享目录写入边界约束，Git 初始化沿用工作区互斥锁。
- 本稿按现有 SDK 能力整理。真实模型联调的验证范围保留在关联 F 的记录中，整体验收按第 8 节条件判断。 [组织范围与不变量](../../../specs/agent_teams/S_29_team-organization.md#不变量)

## 4. 总体方案与设计取舍

根任务认领方先选择聚合方式，再委派团队。普通子任务显式提交并由创建方验收。需要综合并列结论时，由 Summary Team 等待必需来源验收、读取绑定输入并正式提交，根任务当前负责方依据持久化结果交付。

```mermaid
flowchart TD
    A["根任务认领方选择聚合方式"] --> B["专业团队执行并回写组织子任务"]
    B --> C["子任务创建方显式验收"]
    C --> D{"按已登记的聚合方式推进"}
    D -->|HIERARCHICAL| E["根任务负责方整合并正式完成"]
    D -->|SUMMARY_TEAM| F["必需来源通过验收，启动 Summary Team"]
    F --> G["正式提交，持久化汇总与根任务结果"]
    G --> H["当前根任务 Leader 复核并交付"]
```

箭头表示交付依赖。分支在拆分前选定，验收后按已选方式推进。

- 组织任务独立结算，团内调度沿用现有实现。覆盖原有 Team 入口或强制初始化组织会影响独立团队，历史取舍见 [F_115 的拒绝方案](../../../features/agent_teams/F_115_team-organization-develop-integration.md#拒绝的方案)。
- 汇总以正式提交为完成点。把草稿自动视作成果会绕过验收输入和提交检查。单纯增加迭代预算会继续消耗在错误工具或重复研究上。采用受限补偿并把阻塞报告给负责方，历史取舍见 [F_116 的拒绝方案](../../../features/agent_teams/F_116_summary-submission-closeout.md#拒绝的方案)。

## 5. 详细设计

### 5.1 跨团队任务与聚合选择

- `OrganizationRuntimeManager` 通过 Team 运行时装配组织任务、消息与工作区。`OrgTaskManager` 按组织隔离任务，认领使用带当前状态和到期条件的更新，并在提交后发出通知。同一可领取任务的竞争认领只有一个团队成功。`OrgMessageService` 将消息发送给登记的 Leader，保存消息和收件回执。 [运行时](../../../../../openjiuwen/agent_teams/organization/runtime.py) · [任务池](../../../../../openjiuwen/agent_teams/organization/task_pool.py) · [消息服务](../../../../../openjiuwen/agent_teams/organization/message_service.py)
- 子任务负责团队的 Leader 先显式开始对应的组织任务，再用团内工具分工。团队成果完成后，Leader 回写组织子任务，创建方显式验收。即使执行与创建发生在同一 Team，也要保留验收步骤。团内完成事件与组织状态各自结算。 [Organization 接口契约](../../../specs/agent_teams/S_29_team-organization.md#接口契约)
- 根任务认领方在拆分前显式选择聚合方式。`HIERARCHICAL` 用于一个专业团队承担完整根交付、其他团队提供输入或验证的场景。`SUMMARY_TEAM` 用于各团队分别交付并列结论、根任务需要综合的场景。认领方依据共享提示词判断业务场景。由根任务认领团队的 Leader 在 `CLAIMED` 或尚未拆分的 `IN_PROGRESS` 状态调用 `org_update_task(action='set_aggregation_mode')` 登记控制者和选择。创建直接子任务前还须启动根任务。根任务初始的聚合字段不能代替显式选择。同一控制者重复提交原选择可返回成功，改选会被拒绝。选择 `SUMMARY_TEAM` 时，如同组织已有另一未终结的普通根任务，本次选择会被拒绝。采用 `SUMMARY_TEAM` 的根任务通过汇总提交结算，直接完成根任务的请求会被拒绝。 [聚合选择契约](../../../specs/agent_teams/S_29_team-organization.md#聚合选择与交付输入) · [聚合设置与完成校验](../../../../../openjiuwen/agent_teams/organization/task_pool.py)

### 5.2 来源验收、正式提交与交付

1. 根任务控制者调用 `org_create_summary_execution`，为同一根任务建立一个执行。首次绑定的来源列表须非空且无重复，来源均须为该根任务的直接子任务。工具创建的来源均标为必需。重复创建沿用现有任务和来源绑定。Summary Team 可提前准备或复用。绑定团队后，任一必需来源尚未达到 `COMPLETED` 或最近一次验收状态不是 `ACCEPTED`，汇总任务与执行均保持 `WAITING_SOURCES`。工具按最新状态返回 `blocked_sources`，只列任务和验收状态及验收责任方，并发布 `summary_execution_waiting_sources`。绑定或验收后重新核对门槛。通过时，汇总任务转为 `DELEGATED`、执行转为 `RUNNING`，再安排汇总轮。 [来源门槛](../../../../../openjiuwen/agent_teams/organization/task_pool.py) · [等待与已委派契约](../../../specs/agent_teams/S_29_team-organization.md#聚合选择与交付输入) · [等待反馈修复记录](../../../bugfix/agent_teams/B_09_summary-source-waiting-feedback.md#决策)
2. 绑定到该执行的 Summary Team 用 `org_summary_get_inputs` 读取根任务交付要求、绑定来源及其验收状态。必需来源决定何时启动，输入快照同时保留绑定来源的状态和验收信息。汇总依据绑定来源，已有合格成品保留原位置与类型。
3. 已分配该任务的 Summary Team Leader 调用 `org_summary_complete` 正式提交。若任务仍为 `DELEGATED`，工具先显式启动它。`output_context.description` 和 `output_abstract` 必填。可选 `result_uri` 若提供，必须指向组织 `summary/` 目录中的实际文件。任务池在同一事务中写入汇总结果、根任务结果和执行完成状态。Rail 只在提交工具返回成功时结束当前轮。 [提交工具](../../../../../openjiuwen/agent_teams/organization/tools.py) · [事务结算](../../../../../openjiuwen/agent_teams/organization/task_pool.py) · [收尾 Rail](../../../../../openjiuwen/agent_teams/organization/runtime.py)
4. 提交后，`summary_completed` 发给根任务当前 assignment 对应的 Leader。交付回合要求该 Leader 读取通知、复核根任务终态和已持久化的报告正文，确认消息后向用户交付。消息发送发生在提交之后，通知失败不会回滚结果。 [正式提交与交付调度](../../../../../openjiuwen/agent_teams/organization/tools.py) · [Root Leader 交付提示](../../../../../openjiuwen/agent_teams/organization/runtime.py)

### 5.3 异常收尾与权限

- `_check_summary_closeout` 只在实际汇总轮结束后，同会话的 Summary Team 自然暂停、执行仍为 `RUNNING`、汇总任务仍为 `IN_PROGRESS` 且没有 shutdown 请求时安排补偿。运行时按会话、团队和执行 ID 限制最多一次补偿。执行补偿时再次检查 Team 仍为 `PAUSED`。补偿返回后若仍处于可检查的未提交状态，组织消息服务发送 `summary_submission_blocked`，由根任务当前负责团队的 Leader 向用户报告阻塞。通知异常记日志，通知路径不会重排汇总轮。
- 补偿标记用请求级 `ContextVar` 传递，退出时恢复。`_SummaryCloseoutRail` 仅在补偿轮对 Summary Leader 应用工具白名单，模型可见和实际执行均限于 `read_file`、`org_summary_get_inputs`、`org_summary_complete`，越权调用在权限确认前拒绝。正常汇总轮仍能按原规则协作，发往 `delivery-drafter` 的撰稿请求按任务限为一次初稿和一次定向修订。
- `notify_summary_member_failure` 处理同会话、未请求 shutdown、处于 `RUNNING` 或 `PAUSED` 的 Summary Team 中仍在运行的汇总执行，按会话、团队、执行和 `turn_id` 去重。未指定汇总任务时，仅在能唯一确定活跃执行时处理。首个非 Leader 错误通知 Summary Leader，第二个不同错误或 Leader 自身失败则向根任务负责方报告阻塞，并停止该执行的继续撰稿和自然暂停补偿。失败保持实际任务状态，草稿文件或运行轮返回均不等同于正式提交。 [收尾和失败处理](../../../../../openjiuwen/agent_teams/organization/runtime.py)

### 5.4 持久化与重绑恢复

`ensure_team_binding` 优先使用当前会话的运行时绑定。内存映射丢失时，从当前 TeamDB 查询持久化成员关系。回查得到唯一组织且组织仍存在时重绑到当前 Leader，重新装配工具、消息和工作区，然后按持久化状态恢复可推进的工作。

根任务负责方重绑后，可为仍处于 `PROVISIONING` 且有控制者 Leader 的执行重新准备并绑定 Summary Team。装配或绑定再次失败时，将执行和汇总任务记为 `FAILED`，并尝试通知根任务控制者。已绑定的 Summary Team 重绑后，可重排仍为 `RUNNING` 且汇总任务处于 `DELEGATED` 或 `IN_PROGRESS` 的执行。重绑流程还会重新核对 `WAITING_SOURCES` 的验收门槛。

已完成执行不会重排汇总。若根任务负责方仍有持久化且未处理的 `summary_completed` 消息，重绑时可以重建复核交付回合。恢复工作从数据库状态重建，内存队列、正在执行的模型轮和本地补偿、失败及撰稿计数不会还原。宿主重启后可重新打开原持久化 TeamDB，同一时刻的组织绑定和路由限于当前宿主进程。F_115 排除恢复是当时的交付边界，现有重绑语义以代码为准。 [重绑与执行恢复](../../../../../openjiuwen/agent_teams/organization/runtime.py) · [F_115 的原始边界](../../../features/agent_teams/F_115_team-organization-develop-integration.md#已知边界)

## 6. 影响面与实施设计

| 实施单元 | 行为边界 | 直接实施记录 |
| --- | --- | --- |
| I-01 Organization 接入 | 组织绑定与权限、任务池、Leader 通信及组织工作区。重绑恢复按当前代码单独说明。 | [F_115 决策](../../../features/agent_teams/F_115_team-organization-develop-integration.md#决策) |
| I-02 汇总提交与异常收尾 | 正式提交、受限补偿、成员失败升级及面向根任务负责方的交付或阻塞通知。 | [F_116 决策](../../../features/agent_teams/F_116_summary-submission-closeout.md#决策) · [成员迭代耗尽修复](../../../features/agent_teams/F_116_summary-submission-closeout.md#成员迭代耗尽补充修复) |

本次复用现有契约与数据模型。Agent Teams 当前没有对应的模块开发计划条目，实施范围、进展和已执行的验证从两份 F 查询。

## 8. 验证设计与通过条件

| 验证 ID | 场景 | 操作与通过条件 |
| --- | --- | --- |
| D-20261109-1735-org-task-summary-V-01 | 并发认领与来源验收 | 两个团队竞争认领时只有一个成功。令必需来源分别处于未完成、已完成待验收和已验收状态，前两者保持等待，最后一个必需来源通过后才安排汇总。 |
| D-20261109-1735-org-task-summary-V-02 | 提交与交付 | 用缺失正文或非法 URI 验证提交被拒绝，再用合规正文和摘要提交，核对汇总任务、根任务和执行状态共同完成。将根任务创建方与当前负责方分开，核对通知和复核交付均面向当前负责方。 |
| D-20261109-1735-org-task-summary-V-03 | 收尾补偿和成员失败 | 构造自然暂停和仍未提交的执行，验证只安排一轮、白名单在模型与执行入口生效，取消或 shutdown 不触发。重复同一错误帧不升级，第二个独立错误或 Leader 失败触发阻塞通知。 |
| D-20261109-1735-org-task-summary-V-04 | 持久化重绑 | 保留 TeamDB 并重建进程内绑定，验证唯一成员关系可恢复、归属不唯一时不猜测、未完成执行按持久状态推进。已完成执行不重排汇总，未处理的持久化完成消息可恢复交付回合。 |
| D-20261109-1735-org-task-summary-V-05 | 聚合登记 | 在首次拆分前由根任务认领团队 Leader 登记选择。验证同一控制者重试原选择成功、改选被拒绝。另建未终结普通根任务时，验证首次选择 SUMMARY_TEAM 被拒绝。 |

组件验证入口见 [任务池与运行时测试](../../../../../tests/unit_tests/agent_teams/organization/test_task_pool.py)及[工作区、权限与成员失败测试](../../../../../tests/unit_tests/agent_teams/organization/test_organization_workspace.py)。实际验证结果和缺口由关联 F 维护。

## 9. 设计风险与已知限制

数据库提交与 Leader 通知分开执行，消费端需以持久结果复核交付。成员与汇总补偿计数的上限只在当前运行时成立。跨进程、跨节点组织路由和恢复模型轮执行位置超出本设计边界。

## 10. 按日期记录的评审与设计修订

补建范围和引用分类已由需求方确认。历史审批和验收记录未追补。

- 2026-11-09，用户确认设计正文，按当前代码已实现的范围归档。

## 11. 参考与交接

### 直接实施

- [F_115 Team Organization 合入 develop](../../../features/agent_teams/F_115_team-organization-develop-integration.md)记录组织接入及其原始交付边界。
- [F_116 Summary Submission Closeout](../../../features/agent_teams/F_116_summary-submission-closeout.md)记录 SDK 汇总收尾与成员失败处理。验证证据保留于两份原记录。

### 章节背景

- [任务图调度 D 的开工扫描与定向唤醒](../../proposals/D_20260820_agent-team-scheduled-dispatch/design.md#442-开工扫描与定向唤醒)和[自主模式任务板 D 的看板唤醒](../D_20261109_1717_autonomous-task-board/design.md#51-看板事件与唤醒)说明团队内部运行方式。
- [运行时池 Spec 的范围与边界](../../../specs/agent_teams/S_06_runtime-pool-dispatch.md#范围--边界)说明进程内绑定与并发门禁。当前 Organization 契约以 [S_29](../../../specs/agent_teams/S_29_team-organization.md#接口契约)为准。
- [F_116 决策](../../../features/agent_teams/F_116_summary-submission-closeout.md#决策)中的前端入口、缓存和轮询，以及[成员迭代耗尽补充修复](../../../features/agent_teams/F_116_summary-submission-closeout.md#成员迭代耗尽补充修复)中的 JiuwenSwarm 宿主错误帧转发与角色预算，仅说明接入上下文。宿主转发入口为 JiuwenSwarm 的 `jiuwenswarm/agents/harness/team/expert_org/launcher.py`。

后续核对按第 8 节的场景和两份 F 的原有证据执行。
