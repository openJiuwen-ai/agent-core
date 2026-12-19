---
id: D-20261109-1717-autonomous-task-board
type: D
title: 自主模式任务板与唤醒
slug: autonomous-task-board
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
- autonomous-dispatch
- task-board
- idle
- completion
scope: Agent Teams 自主模式的任务板唤醒、完成交接、首次巡视与停滞自催
related:
- SDD-0015
- D-20261110-0034-inbound-rendering
files: []
path_topic: autonomous-task-board
source_path_date: null
source_path_date_note: 依据既有代码和实施资料补录，未发现这份设计的原始日期。
history_note: 本篇为既有专题原稿补整理，保留原 stage/status 作为当时记录。原稿缺少 reviewers、approved-date，正式历史审批及验收仍待凭据核实。
---

# 自主模式任务板与唤醒

## 1. 设计定位与阅读说明

本设计按当前代码整理 Agent Teams 自主模式的任务板、开工提醒、完成交接和停滞恢复。实际实施过程与验证依据保留在第 11 节引用的 F。当前工具与协作契约分别见[团队工具规约](../../../specs/agent_teams/S_08_team-tools-contract.md)和[协调协议](../../../specs/agent_teams/S_03_coordination-protocol.md)。

## 2. 背景、目标与范围

自主模式允许成员从公共任务池认领，也允许 Leader 预先指派。运行时用事件提醒成员查看可以处理的工作，用首次巡视和周期自催补足成员未在线时漏掉的通知。Leader 需要能看到完成结果和待决事项，同时避免为每次进度变化开启一轮。

范围包括自主模式的看板过滤、首次巡视、完成摘要、空闲计时和自催升级。调度模式的定向开工、任务交接和临时 reviewer 结算由[任务图调度设计](../../proposals/D_20260820_agent-team-scheduled-dispatch/design.md)维护。人类 Avatar 的控制者通道由 [HITT 设计](../D_20261109_1458_hitt-human-members/design.md)维护。共享输入批处理和 steering 配额只作为投递背景。

## 3. 设计约束、假设与待决问题

- 任务行保存状态、负责人、依赖和交付内容。通知用于触发巡视或提醒当事人，认领是否合法仍由工具与数据层判定。
- 停滞判定使用成员本地运行时的空闲时长。任务 `updated_at` 可用于待办排序和展示，提醒节流单独使用墙钟。
- `IN_REVIEW` 本身不属于自主模式的停滞自催对象，但仍占用一个活跃任务名额。看板或自催提示有待办时，认领仍可能因该约束被拒绝。

## 4. 总体方案与设计取舍

用三条入口覆盖不同场景。任务事件到来时按接收角色和事件类型判断是否需要看板。非 Leader 成员启动后巡视一次，补足停机期间的指派。周期轮询只检查停滞条件，避免重复投递没有变化的看板。

Leader 从任务行获得完成结果，再决定是否调整计划。成员优先自催，持续无进展时向 Leader 上报。这个方向保留了明确的任务责任，Leader 无需跨进程读取各成员的空闲时钟。

## 5. 详细设计

### 5.1 看板事件与唤醒

`TaskBoardHandler` 的普通看板路径先调用 `resume_polls()`，再过滤提醒。

| 接收方 | 触发与内容 |
|---|---|
| Leader | 看板分支跳过 `TASK_CLAIMED`、`TASK_STARTED`、`TASK_SUBMITTED_FOR_REVIEW`、`TASK_REVISION_REQUESTED`。收到 `TASK_UNBLOCKED` 时查询任务行，任务已指派或已不存在则静默，无主任务解锁保留提醒。保留的看板列出全部未终结任务，展示状态、负责人和依赖，不重发任务正文。 |
| 原生任务成员 | 普通看板分支只响应可能增加可做工作的 `TASK_CREATED`、`TASK_UNBLOCKED`、`TASK_RELEASED`。展示无主或指派给自己的 `PENDING`，包含正文。筛选为空时不启动新轮。 |

看板过滤适用于落入普通看板的事件。指派到本人的通知单独处理，原生成员仅在任务仍为 `PENDING` 时收到可认领提示。取消、撤回、计划决定、验收请求及结果继续走各自的当事人分支。普通 `task-board` 用 `deliver_input(use_steer=False)` 投递，忙时进入后续输入队列，空闲时可启动一轮。无未终结任务时，Leader 的 `all-done` 提示使用默认投递方式。团队级完成判定另由周期处理器检查。

依据[看板处理器](../../../../../openjiuwen/agent_teams/agent/coordination/handlers/task_board.py)和[输入投递](../../../../../openjiuwen/agent_teams/agent/team_agent.py)。

### 5.2 首次巡视与漏掉指派的兜底

`invoke`、`stream` 和 `stream_runtime` 的成员运行周期入口先排入一次邮箱轮询，再排入一次 `INITIAL_POLL_TASK`。恢复后重新进入这些入口时也会安排巡视。Leader 不排入这一巡视，`HUMAN_AGENT` 在 dispatcher 层过滤自主轮询与启动巡视，scheduled 看板处理器跳过这次巡视。自主成员直接复用看板切片与空板静默规则，无需经过普通事件的白名单过滤。

首启巡视覆盖成员尚未订阅时发出的瞬时指派事件。对已在线但漏掉通知的成员，周期自催在第 5.3 节的条件满足后覆盖已指派未开工任务。

依据[运行周期入口](../../../../../openjiuwen/agent_teams/agent/team_agent.py)、[首次巡视入队](../../../../../openjiuwen/agent_teams/agent/coordination/kernel.py)和[按模式及角色分派](../../../../../openjiuwen/agent_teams/agent/coordination/dispatcher.py)。

### 5.3 空闲计时、自催与升级

- `StreamController` 在进入空闲时记录本地 `time.monotonic()`，开始运行时清除。kernel 启动时，在恢复周期轮询之前重新设置仍有空闲记录的基线。未建立空闲记录或忙时读数为 `None`，暂停期间不会累计为这次停滞。
- 成员自催先选本人名下的 `PLANNING`、`IN_PROGRESS`。缺少这两类时，从本人名下的 `PENDING` 中按 `updated_at`、`task_id` 取最早一项。扫描跳过 `IN_REVIEW` 行，认领工具仍把它计入活跃名额，因此自催或启动巡视展示的工作只是候选。
- `stale_claim_idle_timeout` 默认 600 秒。达到空闲阈值后，同一任务在一个节流窗口内至多自催一次。提醒含 ID、标题、当前状态和空闲分钟数，走非 steer 投递。任务持续留在扫描集合内时，第三次自催会尝试由当前成员向 Leader 发普通邮箱消息。同一任务留在扫描集合期间至多尝试上报一次，Leader 不向自己上报。短暂忙碌不会清零计数，任务被后续扫描发现已离开集合时才清理本地记账。
- Leader 的无主待办自催要求自身空闲达到 `stale_pending_idle_timeout`（默认 600 秒）、存在未指派的 `PENDING`，且其他成员的名册中至少有一个 `READY`。`READY` 是触发提示的名册条件，具体能否认领仍由工具判断。该路径按任务节流，提示带 ID、标题和更新时间说明，使用非 steer 投递。已指派未开工任务仍由承担者侧处理。

等待审核本身不触发这组停滞扫描，也没有由本机制提供的审核超时升级。自主模式的定向审核通知与 scheduled 的 reviewer 停滞机制分别维护。

依据[空闲状态写入](../../../../../openjiuwen/agent_teams/agent/stream_controller.py)、[停滞处理器](../../../../../openjiuwen/agent_teams/agent/coordination/handlers/stale_task.py)、[活跃任务检查](../../../../../openjiuwen/agent_teams/tools/task_manager.py)和[蓝图阈值](../../../../../openjiuwen/agent_teams/schema/blueprint.py)。

### 5.4 完成交接

自主成员通过 `claim_task(status="completed", summary=..., note=...)` 提交结果。摘要和详情随完成或送审写入任务行，未提供的字段沿用原值。认领时传入这两个字段不会写入。常规自主建图和编辑工具没有 reviewer 配置入口。任务行若已有 reviewer，共用完成路径仍可将其送入 `IN_REVIEW`，通过后才完成并释放依赖。

`TASK_COMPLETED` 或落入 Leader 看板分支的 `TASK_VERIFIED` 会把「刚完成」任务及其摘要放在普通看板或 all-done 提示之前。有详情或摘要被截断时提示 `view_task(action="note")`。下游成员认领时得到直接上游的摘要。没有独立摘要时使用详情的首个非空行，展示时折成一行，超过 200 字符时截断并加省略号。原摘要和详情仍可查询。

原生成员用任务行交接，提示词约定完成后省去单独的 `send_message` 汇报，仍可报告阻塞、偏离计划和待决事项。外部 CLI 的专用策略保留独立汇报约定。

依据[认领与完成工具](../../../../../openjiuwen/agent_teams/tools/tool_task.py)、[完成摘要与上下游渲染](../../../../../openjiuwen/agent_teams/message_template.py)、[自主成员提示](../../../../../openjiuwen/agent_teams/prompts/cn/dispatch_autonomous_teammate.md)及[外部成员提示](../../../../../openjiuwen/agent_teams/prompts/cn/teammate_policy_external.md)。

## 6. 影响面与实施设计

设计按完成交接、看板过滤、空闲计时、自催投递、漏指派兜底五个实施单元追溯。共享输入层的看板去重与 steering 配额见 [Team 入站 D 的批次准入](../D_20261110_0034_inbound-rendering/design.md#54-批次准入与看板去重)和[出队配额](../D_20261110_0034_inbound-rendering/design.md#55-steering-出队配额与运行上下文)。历史章节引用见第 11 节。

## 7. 兼容与迁移

本设计补录已有自主模式路径，保留两个阈值和现有任务字段。空闲计时与每任务节流记账保存在运行时内存，重启后由新实例重新建立。既有实施记录的编号、作者、验证结果继续按原记录追溯。

## 8. 验证设计与通过条件

- 触发普通认领、已指派解锁与无主解锁时，核对 Leader 静默、轮询恢复和无主解锁提醒。核对当事人定向通知继续送达。
- 成员在相关运行周期启动后看到停机期间指派给自己的待办，空切片保持静默。调度模式和人类 Avatar 不走自主巡视。
- 忙时即使收到轮询也不投递空闲自催，暂停后的空闲基线重新计时。检查本人任务优先、待办只取最早项、第三次自催上报和 Leader 自催的 `READY` 条件。
- 验证中任务不会被当成停滞任务。存在 `IN_REVIEW` 时，其他待办即使出现在看板中也仍受活跃任务约束。
- 完成或送审后可以查询原摘要与详情，Leader 看板和下游认领按需消费摘要。普通看板与自催在忙时只追加后续输入。

## 9. 设计风险与已知限制

瞬时事件丢失后的补救取决于启动巡视或下一次满足条件的周期扫描。空闲阈值决定何时有资格提醒，实际投递还取决于轮询到达和节流。重启会重建内存节流，跨重启的提醒次数不保证连续。审核挂起仍由审核流程处理，空闲时钟不用于推断审核者的进度。

## 10. 按日期记录的评审与设计修订

初稿依据当前代码与历史实施记录补录。

- 2026-11-09，复核运行周期首次巡视、空闲自催和完成交接的触发条件。

- 2026-11-09，本会话用户确认设计正文，同意按当前代码已实现的范围归档。实施和历史验证依据见第 11 节的五份 F。

## 11. 参考与交接

### 直接实施

- [F_120 自主完成摘要与详情（F_20261107_1732_agent-teams-autonomous-completion-summary-and-note）](../../../features/agent_teams/F_120_autonomous-completion-summary-and-note.md)。对应自主模式任务行完成交接、Leader 完成提示和下游认领摘要。
- [F_121 Leader 看板事件过滤（F_20261107_1732_agent-teams-autonomous-leader-quiet-board-events）](../../../features/agent_teams/F_121_autonomous-leader-quiet-board-events.md)。对应自主模式 Leader 普通看板的唤醒过滤和任务解锁分流。
- [F_65 运行时空闲时钟（F_20261107_1732_agent-teams-runtime-idle-clock-stall-nudge）](../../../features/agent_teams/F_65_runtime-idle-clock-stall-nudge.md)。对应自主模式的运行时空闲计时、恢复重置、自催节流和升级。
- [F_53 自催归属与后续输入（F_20261107_1732_agent-teams-self-only-stale-nudge-minimal-and-append）](../../../features/agent_teams/F_53_self-only-stale-nudge-minimal-and-append.md)。对应任务承担者自催、精简载荷及非 steer 投递。
- [F_69 未开工指派和首次巡视（F_20261107_1732_agent-teams-stale-sweep-covers-assigned-unstarted-tasks）](../../../features/agent_teams/F_69_stale-sweep-covers-assigned-unstarted-tasks.md)。对应已指派 PENDING 的自催兜底和成员启动巡视。

### 章节背景

- F_71 的 [D1 看板走后续输入](../../../features/agent_teams/F_71_input-batch-hook-and-superseded-board-drop.md#d1-板子改走-follow-upuse_steerfalse)、[D5 纯快照裁剪](../../../features/agent_teams/F_71_input-batch-hook-and-superseded-board-drop.md#d5-只有全量幂等快照可以被剔除)及 [D6 Leader 豁免](../../../features/agent_teams/F_71_input-batch-hook-and-superseded-board-drop.md#d6-只剔-teammate-的板子leader-保持现状)说明看板进入模型前的消费方式。只裁剪可被更新替代的纯 `task-board`，`stale-claim`、`stale-pending`、`all-done` 保留。
- F_78 的 [D1 消费前钩子](../../../features/agent_teams/F_78_steering-batch-quota-hook.md#d1-消费点开一个-rail-钩子而不是加一个静态配额)、[D2 余量保留 FIFO](../../../features/agent_teams/F_78_steering-batch-quota-hook.md#d2-在-drain-之前决定而不是全取之后回塞)及 [D3 后续模型调用继续消费](../../../features/agent_teams/F_78_steering-batch-quota-hook.md#d3-不新增续跑机制已有的-has_pending_steering-就是)说明 steering 消息的消费顺序。[D5 Leader 豁免](../../../features/agent_teams/F_78_steering-batch-quota-hook.md#d5-生效范围--所有非-leader-成员复用-_drop_superseded-那道门)及 [D6 默认配额](../../../features/agent_teams/F_78_steering-batch-quota-hook.md#d6-配额进-teamagentspec默认-2)说明 TeamPolicyRail 默认对非 Leader 每次取两条。该配额与看板后续输入、自催阈值分开。

<a id="related-bugfix-records"></a>
## 相关修复记录

以下 B 仅关联各条列明的现有机制修复，独立于直接实施 F 清单；不改变 F/P 归属、设计生命周期或历史审批与验证结论。

- [看板清空的收尾提示让 leader 停止建任务，且之后再清空不再提示](../../../bugfix/agent_teams/B_09_all-done-prompt-stalls-remaining-work.md)（B_20261107_1702_agent-teams-all-done-prompt-stalls-remaining-work）：自主模式完成交接中的 all-done 提示，要求先检查目标与剩余工作。


## 补整理时的来源核对

下列原入口涉及后续类型或配套专题，当前保留原定位及边界，交付后补可用链接。

- `../../../bugfix/B_20261027_all-done-prompt-stalls-remaining-work.md#bugfix-design-association`
