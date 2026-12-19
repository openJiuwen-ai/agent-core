---
id: D-20261113-0933-task-revision
type: D
title: Team 任务修订与过期复核
slug: task-revision
status: shipped
stage: archive
author: henry hu
reviewers: []
created: '2026-11-13'
updated: '2026-11-16'
domain: scheduler
modules:
- agent-teams
tags: []
scope: Team 任务修订与过期复核
files:
- openjiuwen/agent_teams/tools/task_manager.py
- openjiuwen/agent_teams/tools/database/task_dao.py
- openjiuwen/agent_teams/tools/tool_task.py
- openjiuwen/agent_teams/team_context.py
- openjiuwen/agent_teams/agent/scheduling/scheduler.py
related:
- SDD-0015
- D-20261109-1544-subtask-resume
archived-date: null
lifecycle_history:
- date: '2026-11-19'
  action: archive
  previous:
    stage: proposals
    status: draft
    updated: '2026-11-16'
  basis: 本会话用户确认按 agent-core 已实现范围归档；归档日期为本次管理操作，不补录历史审批或验收，原实施和验证记录保留其历史基线。
path_topic: task-revision
source_path_date: null
source_path_date_note: 依据既有代码和实施资料补录，未发现这份设计的原始日期。
history_note: 本篇为既有专题原稿补整理，保留原 stage/status 作为当时记录。原稿缺少 reviewers、approved-date、archived-date，正式历史审批及验收仍待凭据核实。
---

# Team 任务修订与过期复核

## 1. 设计定位与阅读说明

本文依据 agent-core 当前代码补录设计。实施沿革和执行证据见关联 F。 [Scheduling Runtime（调度模式运行时）](../../../specs/agent_teams/S_22_scheduling-runtime.md) · [Schema Data Models](../../../specs/agent_teams/S_12_schema-data-models.md) · [Team Tools Contract](../../../specs/agent_teams/S_08_team-tools-contract.md) · [Agent Teams 架构](../../../architecture/agent-teams/architecture.md)

## 2. 总体方案与设计边界

任务图和子任务恢复 D 保留各自的章节引用。当前链路覆盖版本和完成闸，任务改派、恢复调度与 review 结算维持既有职责。

## 5. 详细设计

### 编辑提交与观测版本

只有实际任务内容变更才推进 `revision`。`observed_revision` 由当前执行者看到最新内容时推进，任务完成前检查版本差。允许的在队人类例外以工具契约为准。`change_note` 和长文本差异作为最新全文的补充。 [task_manager.py](../../../../../openjiuwen/agent_teams/tools/task_manager.py) · [task_dao.py](../../../../../openjiuwen/agent_teams/tools/database/task_dao.py) · [tool_task.py](../../../../../openjiuwen/agent_teams/tools/tool_task.py)

- `revision` 表示任务自身的内容版本。标题或正文实际变化时，`TaskDao.update_task` 在同一次写入中递增版本并记录随改动提交的 `change_note`。`IN_REVIEW` 的内容冻结。单纯对齐父版本不产生内容修订。
- `observed_revision` 表示当前执行者已看到的任务版本。读取自己的任务详情，或收到展开后包含任务全文的交接或通知时，按实际展示的版本推进。DAO 按当前 assignee 校验，并只接受更大的版本值。认领、改派及重置时由各自的写入路径重新对齐观测基线。
- `parent_revision` 表示子任务基于的直接父任务版本，创建时取拆分工具读到的父版本。当前父版本更高时，只有未终止且可取得父版本的子任务才被标为过期。查询和复核通知使用同一比较逻辑。 [过期判定](../../../../../openjiuwen/agent_teams/tools/database/graph.py)

`member_complete_task` 与 `claim_task(status=completed)` 在调用完成逻辑前检查本任务是否满足 `revision > observed_revision`。命中版本差时，除在队人类执行者外，工具会拒绝完成请求。需要补读时，执行者可通过 `view_task(action="get")` 查阅最新详情后重试。[交付后的版本记录](../../../../../openjiuwen/agent_teams/agent/coordination/handlers/message.py)

### 按调度模式送达和逐层复核

自主模式由 `TaskRevisionTracker` 投影未读修订，调度模式由 scheduler 推送最新版本并对挂起父任务发复核通知。未开工任务在启动时取最新内容。子任务通过 `parent_revision` 对齐父任务，成员子任务工具在角色、父任务归属及未结束条件内编辑或确认。 [team_context.py](../../../../../openjiuwen/agent_teams/team_context.py) · [scheduler.py](../../../../../openjiuwen/agent_teams/agent/scheduling/scheduler.py) · [tool_task.py](../../../../../openjiuwen/agent_teams/tools/tool_task.py)

- 自主模式的提示包含任务及版本差，执行者仍需查看最新全文，提示本身不推进 `observed_revision`。调度模式扫描已指派、未终止且 `revision > observed_revision` 的任务。对 `PLANNING` 或 `IN_PROGRESS` 推送修订。对 `BLOCKED` 且 `resume_pending=true` 的父任务，向当前执行者发 `scheduler_subtask_review`。未开工的任务由开工交接提供最新内容。
- 复核通知入箱时只写模板和任务引用，成功后调度器在内存按 `(task_id, revision)` 去重。交付时展开父任务最新全文、子任务列表及过期标记。只有全文实际展示给当前执行者时，才按展示的父版本推进 `observed_revision`。各子任务的 `parent_revision` 仍由成员逐个复核后更新。 [入箱与成员唤醒](../../../../../openjiuwen/agent_teams/agent/scheduling/scheduler.py)
- 成员版 `update_task` 由当前父任务执行者操作其非终态的直接子任务，父任务挂起时也可调用。实际编辑子任务标题或正文时，递增子任务自己的 `revision`，并把其 `parent_revision` 对齐到工具读到的父版本。单独 `confirm=true` 只对齐父版本，已对齐时直接返回确认，均不增加子任务的 `revision` 或发布内容修订通知。子任务处于 `IN_REVIEW` 时，DAO 拒绝编辑与仅确认的更新请求。子任务内容改版可使下一层过期。取消沿用任务的级联路径，改派和改依赖仍由 Leader 处理。

复核通知用于让执行者检查子任务。父任务的挂起、名额与重新开工由[子任务恢复 D §5.3](../D_20261109_1544_subtask-resume/design.md#53-父任务改版和逐层复核)衔接，各项调度条件见该设计 §5.2。

## 8. 验证设计与通过条件

编辑未开始和已执行任务，核对送达分支和版本变化。用旧版本尝试完成，再查阅最新版本重试。修改父任务后逐层核对子任务过期、成员确认和恢复条件。 [test_task_revisions.py](../../../../../tests/unit_tests/agent_teams/tools/test_task_revisions.py)

## 10. 评审与设计修订

本次登记为补录草案。历史审批和验收事实以可追溯记录为准。

## 11. 参考与交接

- 实施记录 [任务版本与过期感知：任务被修改后，执行者一定能知道](../../../features/agent_teams/F_129_task-revision-and-staleness.md)。
- 关联设计 [AgentTeam 调度模式：任务图驱动的低通信协同与验证闭环](../../proposals/D_20260820_agent-team-scheduled-dispatch/design.md)。
- 关联设计 [调度成员子任务与父任务恢复](../D_20261109_1544_subtask-resume/design.md)。

<a id="related-bugfix-records"></a>
## 相关修复记录

以下 B 仅关联各条列明的现有机制修复，独立于直接实施 F 清单；不改变 F/P 归属、设计生命周期或历史审批与验证结论。

- [TASK_UPDATED 事件载荷取自写前快照且不携带任务状态](../../../bugfix/agent_teams/B_03_task-updated-event-stale-payload.md)（B_20261107_1702_agent-teams-task-updated-event-stale-payload）：编辑提交后从写事务中的任务行构造事件，避免使用写前承担者和状态快照。


## 补整理时的来源核对

下列原入口涉及后续类型或配套专题，当前保留原定位及边界，交付后补可用链接。

- `../../../bugfix/B_20261015_task-updated-event-stale-payload.md#bugfix-design-association`
