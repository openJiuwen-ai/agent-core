---
id: D-20261109-2238-idle-completion
type: D
title: Team 空闲、完成与自动暂停
slug: idle-completion
status: superseded
stage: archive
author: henry hu
reviewers: []
created: '2026-11-09'
updated: '2026-11-13'
archived-date: '2026-11-13'
domain: core
modules:
- agent-teams
tags: [team-lifecycle, stream, completion]
scope: Agent Teams 的团队空闲、任务板清空、整队完成判定与持久团队自动暂停
superseded-by: D-20261109-2248-runtime-lifecycle
related:
- D-20261109-1717-autonomous-task-board
- SDD-0015
- SDD-0018
- D-20261109-2248-runtime-lifecycle
files: []
path_topic: idle-completion
source_path_date: null
source_path_date_note: 依据既有代码和实施资料补录，未发现这份设计的原始日期。
history_note: 本篇为既有专题原稿补整理，保留原 stage/status 作为当时记录。原稿缺少 reviewers、approved-date，正式历史审批及验收仍待凭据核实。
---

# Team 空闲、完成与自动暂停

> 2026-11-13，本设计已合并至 [现行设计](../D_20261109_2248_runtime-lifecycle/design.md#54-团队空闲完成与自动暂停)。以下保留合并前正文与验证设计。

## 1. 设计定位与阅读说明

调用方需要分辨团队能否接收下一次输入、当前任务是否已结清、本轮是否已完成，以及结束流后团队还能否恢复。本文按当前 Agent Teams 代码整理这些判断和收尾机制。各信号的通过条件见第 8 节，历史实施与验证证据见第 11 节。

## 2. 背景、目标与范围

没有任务的团队也会安静下来。最后一项任务进入终态时，成员可能仍在发消息或等待处理未读输入。将两种情况分开，调用方可以在空闲后继续交互，团队内部也能在任务板清空后执行回调，同时让 Leader 等到满足整队条件才结束持久团队的本轮运行。

本文覆盖成员活动、任务终态、完成事件及 Leader 流结束后的暂停或停止。任务级完成交接、自催与首次巡视由[自主任务板 D](../D_20261109_1717_autonomous-task-board/design.md)维护，调度派发与验收结算由[任务图调度 D](../../proposals/D_20260820_agent-team-scheduled-dispatch/design.md)维护，SwarmFlow 对空闲标记的消费门控由[SwarmFlow 生命周期 D](../D_20260905_swarmflow-team-runtime-binding/design.md)维护。

## 3. 设计约束、假设与待决问题

- Leader 持有本轮的成员活动视图。任务终态、成员持久状态、消息读状态由团队数据层提供。详见 [Agent Teams 概览](../../../architecture/agent-teams/overview.md)和[架构](../../../architecture/agent-teams/architecture.md)。
- 团队内部事件、流式标记和 Runtime Pool 状态由各自的生产者维护。既有接口见[协调协议](../../../specs/agent_teams/S_03_coordination-protocol.md)、[成员与流式输出](../../../specs/agent_teams/S_05_member-spawn-and-stream.md)和[运行时池](../../../specs/agent_teams/S_06_runtime-pool-dispatch.md)。
- 本方案以当前代码中的生命周期分支为前提。持久团队暂停后的后续启动或恢复沿用 Runner 和协调内核入口。无额外设计假设或待决接口。

## 4. 总体方案与设计取舍

| 信号 | 权威判据 | 生产者、载体与结果 |
| --- | --- | --- |
| `team.idle` | 成员活动视图持续静止，且任务板没有非终态任务。空板可以通过。 | Leader 的 `StreamController` 发出带成员状态快照的流式标记，流保持开放。 |
| `TASK_LIST_DRAINED` | 非空任务板的任务全为终态。 | `TeamTaskManager` 向任务主题发布，携带任务数，供内部回调与清理逻辑消费。 |
| `TEAM_COMPLETED` | Leader 可评估，非空任务板全终态，非空成员名单全部 settled，且无阻塞完成的未读消息。 | Leader 的 `TeamCompletionHandler` 向团队主题发布，携带成员数与任务数。 |
| 流式 `team.completed` | 同一完成处理命中持久生命周期，且 Leader 流队列仍存在。 | Leader 先入队完成标记，再结束流。Runner 收尾后持久团队通常进入 `PAUSED`。 |

- **空闲取自活动边沿。** 全员停止活动后再做一次任务板聚合查询，兼顾短暂轮间间隙和仍待推进的任务。代价是至少等待去抖窗口，任务板未结清时会放弃这次标记。
- **整队完成由 Leader 独立评估。** 历史方案曾考虑收到 `TASK_LIST_DRAINED` 时只评估一次。最后一项任务落终态时，成员仍可能运行或持有未读输入，且随后转为可结算时任务板可能不再变化。保留周期评估，并在 Leader 轮末请求一次评估。 [F_07 方案取舍](../../../features/agent_teams/F_07_team-completion-events.md#拒绝的方案)
- **关流与生命周期收尾各有责任方。** 完成处理器产出标记并关流，Runner 的收尾路径统一选择暂停或停止。调用方可以先读到完成标记，暂停状态则取决于收尾是否成功。

## 5. 详细设计

### 5.1 成员活动与空闲标记

Leader 用自己的状态变化和其他成员状态事件更新成员活动登记，覆盖 Leader 自己。全员进入静止的边沿启动 2 秒去抖。活动恢复会取消待发标记，停止或关流也会取消定时器。静止集合包含 `UNSTARTED`、`ERROR` 和 `DORMANT` 等当前没有活动的状态。其中 `UNSTARTED` 与 `ERROR` 不属于整队完成使用的 settled 集合。 [活动登记](../../../../../openjiuwen/agent_teams/agent/team_agent.py) · [状态集合](../../../../../openjiuwen/agent_teams/schema/status.py)

定时器到点先复查成员登记，再用一次聚合查询确认任务板没有非终态任务。`COMPLETED`、`CANCELLED` 是任务终态。空板通过，`IN_REVIEW` 等开放状态或任务板查询失败会抑制本次标记。定时器由成员状态边沿驱动，任务板后续变化本身不会重新启动这次定时。队列存在时，Leader 发出带 `members` 和 `member_count` 的 `team.idle`，继续等待输入。 [去抖与流式标记](../../../../../openjiuwen/agent_teams/agent/stream_controller.py) · [任务终态定义](../../../../../openjiuwen/agent_teams/tools/database/graph.py)

### 5.2 任务板清空与整队完成

任务完成、验收通过、单项取消或批量取消后，任务管理器检查任务板是否非空且全终态。满足时可重复报告 `TASK_LIST_DRAINED`，消费者负责幂等。成员活动和未读状态不参与这一步。接收端调用已登记回调，Leader 还会尝试清理本轮未产生提交的工作树。 [任务管理器](../../../../../openjiuwen/agent_teams/tools/task_manager.py) · [完成处理器](../../../../../openjiuwen/agent_teams/agent/coordination/handlers/team_completion.py)

`POLL_TASK` 中仅 Leader 评估整队完成。Leader 仍有在途轮次、Agent 正在运行或有待处理的中断时跳过。本轮运行时进入空闲后，会先补偿应启动的成员，再请求完成评估。评估依次读取任务、成员和消息。任务板须非空且全终态，成员名单须非空且包括 Leader，所有成员均须处于 `READY`、`PAUSED`、`STOPPED`、`SHUTDOWN` 或 `DORMANT`。 [完成处理器](../../../../../openjiuwen/agent_teams/agent/coordination/handlers/team_completion.py) · [完成判定](../../../../../openjiuwen/agent_teams/tools/team.py)

未读检查包括直发及广播，排除 `SHUTDOWN` 和 `DORMANT` 成员。普通广播按成员读水位检查除发送者外的有效接收者，群聊广播只计被明确 `@` 且非 `passive_human` 的有效接收者。判定通过后尝试清理工作树并发布 `TEAM_COMPLETED`。同一完成边沿只处理一次，后续评估观察到条件失效，或冷启动、恢复进入新周期时，重新允许处理。总线发布失败会记录日志，完成处理仍可继续进入持久团队的流收尾。 [未读查询](../../../../../openjiuwen/agent_teams/tools/database/message_dao.py) · [运行周期](../../../../../openjiuwen/agent_teams/agent/coordination/kernel.py)

### 5.3 持久团队自动暂停与临时团队收尾

持久团队完成处理按 `team.completed`、`None` 的顺序写入 Leader 队列。完成标记携带成员数和任务数，`None` 让 Leader 流消费结束。队列已不存在时跳过这两项写入。内部总线事件和公开流标记来自同一次完成判断，流收尾由完成处理器直接发起。 [流结束入口](../../../../../openjiuwen/agent_teams/agent/stream_controller.py)

Runner 在流的 `finally` 中调用 `TeamRuntimeManager.finalize()`。常规持久团队路径暂停协调、保留池条目并置为 `PAUSED`，供后续运行恢复。若已请求退出或团队为临时生命周期，收尾走停止并移除池条目的分支。外部停止已移除条目时，收尾直接返回。 [Runner](../../../../../openjiuwen/core/runner/team_runner.py) · [运行时池收尾](../../../../../openjiuwen/agent_teams/runtime/manager.py)

临时团队也可以发布 `TEAM_COMPLETED`。它的完成处理分支保留 Leader 流，Leader 成功执行 `clean_team` 后由成功回调设置 `team_cleaned`，轮末优先检查该标志并结束流。成员输出的观察者可把带 `source_member` 与 `role` 的 chunk 转发给 Leader，成员队列的 `None` 由该成员自己的流消费。相关历史依据仅限第 11 节指定章节。 [清理回调](../../../../../openjiuwen/agent_teams/tools/team.py) · [成员输出转发](../../../../../openjiuwen/agent_teams/agent/spawn_manager.py)

## 6. 影响面与实施设计

| 实施单元 | 责任与依赖 | 验证入口 |
| --- | --- | --- |
| 成员活动与看板复查 | 成员状态更新驱动 Leader 定时器，任务 DAO 提供聚合计数。 | V-01 |
| 内部完成事件 | 任务管理器报告看板清空，Leader 汇总任务、成员和消息后发布整队完成。 | V-02、V-03 |
| 流收尾与暂停 | Leader 流先发标记再结束，Runner 将生命周期收尾委托给运行时池。 | V-04、V-05 |

现有 S 保持协议和运行时契约。本文在设计层关联四份历史实施记录，沿用现有信号、调用入口和存储格式。

## 8. 验证设计与通过条件

| 编号 | 操作与通过条件 | 验证入口 |
| --- | --- | --- |
| V-01 | 控制去抖时钟。全员静止且空板或全终态时可读到空闲快照，流仍可继续消费。窗口内恢复活动、关流、仍有 `IN_REVIEW` 或任务板探测失败时抑制标记。 | [成员活动与去抖用例](../../../../../tests/unit_tests/agent_teams/agent/test_member_activity.py) |
| V-02 | 使最后一项任务进入终态，同时保留运行中成员或阻塞的未读消息。任务主题可收到 `TASK_LIST_DRAINED`，Leader 仍不会发出整队完成。空板不会发出任务板清空事件。 | [任务管理器用例](../../../../../tests/unit_tests/agent_teams/test_task_manager.py) · [完成判定用例](../../../../../tests/unit_tests/agent_teams/test_team.py) |
| V-03 | 对满足条件的 Leader 重复投递评估，再使完成条件失效后恢复。每个观察到的完成边沿最多触发一次。普通广播或群聊有效提及的未读阻塞完成，群聊未提及的广播及休眠、关停成员的未读不阻塞。 | [协调处理用例](../../../../../tests/unit_tests/agent_teams/test_team_agent_coordination.py) · [群聊用例](../../../../../tests/unit_tests/agent_teams/test_group_conversation.py) |
| V-04 | 让持久团队完成，消费 Leader 流并等待 Runner 收尾。确认完成标记先于结束哨兵，收尾成功后池条目为 `PAUSED`。另覆盖已请求退出与池条目已移除。 | [流队列用例](../../../../../tests/unit_tests/agent_teams/test_stream_controller.py) · [运行时池收尾](../../../../../openjiuwen/agent_teams/runtime/manager.py) |
| V-05 | 临时团队满足完成条件后继续消费 Leader 流，再让 Leader 成功执行 `clean_team`。确认完成处理不触发持久团队关流分支，成功清理后由轮末关流。结束单个成员流时，Leader 流仍可消费其他成员输出。 | [临时团队协调用例](../../../../../tests/unit_tests/agent_teams/test_team_agent_coordination.py) · [成员流式约定](../../../specs/agent_teams/S_05_member-spawn-and-stream.md) |

## 9. 设计风险与已知限制

- 空闲依赖成员活动边沿与延时检查，完成依赖 Leader 在可评估时读取任务、成员和消息。四种信号没有固定的先后链，完成判定也没有跨这三类数据的事务快照承诺。
- 任务板清空报告可能重复。整队完成的去重是 Leader 运行周期内的边沿判断，总线投递失败会记录日志。流式完成标记表达本轮完成，池中 `PAUSED` 表达后续收尾结果。

## 10. 按日期记录的评审与设计修订

草案按本次确认的补建范围整理。正式设计评审、审批和验收记录待实际发生时填写。

## 11. 参考与交接

通用会话解析、恢复及显式清理见[《Team 运行会话与生命周期》](../D_20261109_2248_runtime-lifecycle/design.md)。

直接实施记录及其历史验证证据

- [F_74 Leader 成员活动与团队空闲](../../../features/agent_teams/F_74_leader-member-activity-and-team-idle.md)
- [F_77 团队空闲要求任务板结清](../../../features/agent_teams/F_77_team-idle-requires-a-settled-task-board.md)
- [F_07 团队完成事件](../../../features/agent_teams/F_07_team-completion-events.md)
- [F_21 团队完成后自动暂停](../../../features/agent_teams/F_21_team-completion-auto-pause.md)

章节背景

- F_10 的决策第 1、2 节说明[清理成功同步置位](../../../features/agent_teams/F_10_temporary-leader-clean-team-stream-end.md#1-在-clean_team-完成处同步置位而非依赖-teamcleanedevent-事件)和[轮末关流](../../../features/agent_teams/F_10_temporary-leader-clean-team-stream-end.md#2-round-end-判断作为最高优先级终止条件)。
- F_02 的 [TeamOutputSchema](../../../features/agent_teams/F_02_member-attributed-streaming.md#teamoutputschema新增)及[决策第 4 节](../../../features/agent_teams/F_02_member-attributed-streaming.md#4-none-sentinel-不跨成员传播)说明成员输出归属和结束哨兵的边界。

后续如调整完成条件或收尾时序，按第 6 节的责任边界和第 8 节的通过条件验证，实际实施与验证记录归关联 F。
