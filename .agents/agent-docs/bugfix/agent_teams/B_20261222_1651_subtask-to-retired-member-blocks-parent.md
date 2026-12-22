---
id: B_20261222_1651_subtask-to-retired-member-blocks-parent
title: 成员拆分子任务时指派给已关停成员，父任务永久 blocked
type: B
author: null
author_email: null
author_note: 创建者署名未随本记录写入，待仓库维护者确认
modules:
- agent-teams
files:
- openjiuwen/agent_teams/tools/tool_task.py
- tests/unit_tests/agent_teams/tools/test_member_subtasks.py
designs: []
design_note: 本次缺陷修复没有独立设计文档，依据现有 S_08 团队工具契约与 S_22 调度运行时规约。
---

# 成员拆分子任务时指派给已关停成员，父任务永久 blocked

归档日期 2026-12-22

## 现象与影响

调度模式下成员用 `create_task` 拆分自己正在执行的任务（`MemberSubtaskCreateTool`）时，子任务的 `assignee`
可以写一个已经 `shut_down` 的队友。调用成功：子任务已入库、停在待执行状态，`assignee` 是已关停成员，父任务被挂起为
`blocked` 等子任务完成。调度器的开工扫描会跳过已退役负责人的任务（`_skip_retired_owner`），而由 leader 主动
关停的成员不触发向 leader 的搁浅升级，所以没有任何路径能拉起该成员完成子任务，父任务永久 `blocked`，无人收到
提醒。触发场景是 leader 关停某成员之后，另一成员尚不知道名册变化，仍按旧名册把子任务派给它。上游 issue #4134
给出了最小复现。

## 关联设计与当前契约

leader 侧的指派路径已有同类闸门：`create_task` 的 `_validate_assignees` 与 `update_task` 改派在写库前经
`_retired_assignee_error` 拒绝 `MEMBER_DEPARTED_STATUSES` 里的负责人（[B_10](B_10_task-assigned-to-retired-member-stalls.md)，
契约见 [S_08](../../specs/agent_teams/S_08_team-tools-contract.md) 不变量 23 与
[S_22](../../specs/agent_teams/S_22_scheduling-runtime.md) 不变量 20）。成员形态的 `_validate_owners` 只查「非 leader、
在名册、非在队人类」，而 `list_member_roster()` 返回全部成员、含已关闭的，没有对应检查。

## 根因与修复决策

`MemberSubtaskCreateTool._validate_owners` 没有读成员状态。修复让它与 leader 的指派路径一致：对每个 `assignee`
复用 `_retired_assignee_error`，`shut_down` 与 `shutdown_requested` 一律拒绝，`dormant` 仍可指派（开工交接会唤醒它），
错误信息与 leader 侧逐字相同。校验仍早于唯一的 `add_graph` 写入，被拒时父任务保持 `in_progress`、整批子任务不落库。

读取方式：名册投影 `MemberRosterEntry` 本来就带 `status`，所以把名册从名字集合改成 `名字 → 状态` 映射即可，
整批仍是三次读取（leader 名、名册、在队人类）。名册投影不含调用者自己，而调用者是自己子任务的合法负责人，
所以只在某个子任务点名调用者时额外读一次它自己的状态：正在退出的调用者同样不能把子任务留给自己。

考虑过的备选：

- **对每个 assignee 调 `get_member_status`**（leader 侧的写法）：每个子任务多一次库往返，而名册投影已经带状态，没有必要。
- **不检查调用者自己**：调用者正在执行工具，不可能是 `shut_down`，但可能是 `shutdown_requested`（leader 可在
  round 中途请求关停）；它终会退出，留给自己的子任务同样搁浅，所以按同一规则拒绝。
- **让调度器把这类搁浅升级给 leader**：leader 主动关停成员留下的任务按 `shutdown_member` 的约定归 leader 处置，
  不升级（B_10 的决策）；在写库前拒绝更直接，也不会让父任务先被挂起。

## 回归证据与适用范围

新增用例在 `tests/unit_tests/agent_teams/tools/test_member_subtasks.py`：

- `test_split_rejects_subtask_for_a_shut_down_member`：子任务派给 `shut_down` 成员被拒，父任务保持 `in_progress`，子任务不落库；
- `test_split_rejects_subtask_for_a_member_still_shutting_down`：`shutdown_requested` 成员被拒，错误提示正在退出；
- `test_split_rejects_subtask_kept_by_a_caller_that_is_shutting_down`：正在退出的调用者把子任务留给自己被拒；
- `test_split_rejects_the_whole_batch_when_one_owner_is_retired`：同批里一个已退役负责人使整批被拒，另一个合法子任务也不落库；
- `test_split_accepts_dormant_and_live_owners`：`dormant` 成员与在队调用者仍可作负责人，父任务正常挂起为 `blocked`。

适用范围是 `dispatch_mode=scheduled` 且开启 `max_subtask_depth` 的团队成员 `create_task`；leader 的 `create_task` /
`update_task` 行为不变。

## 防错模式与资料同步

把任务交给成员的每条入口都要在写库前拒绝 `MEMBER_DEPARTED_STATUSES` 里的负责人，不能只依赖调度器跳过：
调度器只跳过、不一定升级。本次同步了 [S_08](../../specs/agent_teams/S_08_team-tools-contract.md) 不变量 30、
[S_22](../../specs/agent_teams/S_22_scheduling-runtime.md) 不变量 20 与 `tools/AGENTS.md` 的 `create_task` 条目。

## 已知遗留

- 校验与退役之间仍有竞态：校验通过之后、`add_graph` 之前成员被关停，仍会留下搁浅子任务；这类由 leader 关停
  成员的遗留任务按 `shutdown_member` 的约定归 leader 处置，与 B_10 的遗留相同。
