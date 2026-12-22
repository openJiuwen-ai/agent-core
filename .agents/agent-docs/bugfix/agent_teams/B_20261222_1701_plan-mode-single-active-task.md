---
title: plan_mode 成员可对多个任务提交计划并全部获批，绕过一成员至多一个活跃任务不变量
author: null
author_email: null
author_pending: true
id: B_20261222_1701_plan-mode-single-active-task
type: B
modules:
- openjiuwen/agent_teams
files:
- openjiuwen/agent_teams/tools/task_manager.py
- tests/unit_tests/agent_teams/test_task_manager.py
designs: []
design_note: 按 S_08 不变量 16 与 S_12「一成员至多一个活跃任务」的既有口径补齐执法点，属日常明确修复。
---

# plan_mode 成员可对多个任务提交计划并全部获批

## 现象与影响

`PLAN_MODE` 成员先后对两个未分配的 `PENDING` 任务调用 `submit_plan`，两次都成功：两个任务都进入
`PLANNING` 并挂在该成员名下；leader 逐个 `approve_plan(approved=True)` 也都成功，同一成员同时持有
两个 `IN_PROGRESS` 任务（上游 issue openJiuwen-ai/agent-core#4133 的最小复现）。成员因此并行收到
两份开工交接，绕过了 `claim_task`「先完成当前任务再领下一个」的限制，违反文档约定的
「一成员至多一个活跃任务」（活跃 = `{PLANNING, IN_PROGRESS, IN_REVIEW}`）。

## 关联设计与当前契约

- S_08 不变量 16 定义该不变量及其执法点：`ClaimTaskTool`、`UpdateTaskTool`、
  `TeamTaskManager.start_task` 在写状态前经
  `TeamTaskManager.get_other_active_task_id(member, exclude_task_id)` 校验。
- S_12「一成员至多一个活跃任务」给出活跃集口径；S_17 规定 `submit_plan` / `approve_plan` 的处理顺序。
- 修复前这两个入口不在执法点之列：`submit_plan` 只校验成员模式、任务存在、负责人匹配与任务状态，
  `approve_plan` 只校验计划版本与任务处于 `PLANNING`。

## 根因与修复决策

`submit_plan` 是 `PLAN_MODE` 成员唯一的任务获取入口，它经 `claim_task` / `start_task` 把任务预留进
`PLANNING`——与 `claim_task` 工具、调度器 `start_task` 同属「让成员持有一个活跃任务」的写路径，却独缺
这道检查；`approve_plan` 把 `PLANNING` 推进到 `IN_PROGRESS`，是最后一个能拦住第二个活跃任务的关口，
同样没有检查。

修复：两处复用 `get_other_active_task_id`，与 `start_task` 同一检查、同一文案口径。

- `submit_plan`：在任务状态校验之后、任何快照写入与状态迁移之前，探测成员名下除本任务之外的活跃
  任务，命中即返回失败并点名该任务；`exclude_task_id` 使同一任务的 re-plan（驳回后重新提交）不受影响。
- `approve_plan`：仅 `approved=True` 时在状态迁移之前探测任务 owner 名下除本任务之外的活跃任务，
  命中即拒绝审批，任务状态、计划索引与事件均不变；`approved=False`（驳回）不改任务状态，不受限制。

拒绝的备选：

- 只修 `submit_plan`：修复前已经产生的「一人两个 `PLANNING` 任务」状态，以及绕过工具层检查的直接
  调用，仍可经批准落到两个 `IN_PROGRESS`；`approve_plan` 是该不变量的最后一道关口，应当自闭。
- 在 `SubmitPlanTool` / `ApprovePlanTool` 工具层检查：`submit_plan` 另有 SDK 直调路径，检查放在
  manager 层与 `start_task` 一致，工具层自然继承。
- `approve_plan` 对驳回也加检查：驳回不改变任务状态，拒绝驳回只会让 leader 失去处理冲突状态的
  手段。

## 回归证据与适用范围

回归用例位于 `tests/unit_tests/agent_teams/test_task_manager.py`：

- `test_plan_mode_submit_plan_rejects_second_active_task`：持有 `PLANNING` 任务时对第二个任务
  `submit_plan` 被拒，文案点名当前活跃任务；第二个任务保持 `PENDING` 且无负责人，计划索引、
  `TaskPlanRequestEvent` 与 leader 消息均无新增；驳回之后对同一任务 re-plan 仍成功。
- `test_plan_mode_submit_plan_reopens_once_active_task_completes`：首个任务获批进入 `IN_PROGRESS`
  之后第二个任务仍被拒；首个任务完成之后第二个任务可正常提交计划。
- `test_plan_mode_approve_plan_rejects_second_active_task`：owner 另持一个活跃任务时
  `approve_plan(approved=True)` 被拒且无副作用；驳回仍成功；另一任务取消之后成员可重新提交并获批。

未验证：上述用例未在本记录的编写环境执行（原因：该环境缺少项目依赖，依赖安装不可用），仅通过
`py_compile` 语法检查；重验条件：在完成 `uv sync` 的环境执行
`pytest tests/unit_tests/agent_teams/test_task_manager.py -k "second_active_task or reopens_once"`。
未运行：agent_teams 全量单测（原因同上）。

## 防错模式与资料同步

新增任何让成员持有一个活跃任务的写路径（预留、认领、指派、开工、批准）时，必须经
`get_other_active_task_id` 校验；判断标准是「这次写之后成员名下的活跃任务数是否可能大于一」，
而不是「它是不是认领」。已同步：S_08 不变量 16 的执法点列表、S_17 的 `submit_plan` /
`approve_plan` 处理顺序。

## 遗留

- `ApprovePlanTool` 经 `TeamBackend.approve_plan` 只拿到布尔结果，失败时向模型渲染通用文案
  「Failed to approve/reject plan」，具体原因只进日志；这是 `approve_plan` 所有失败原因的既有行为。
  未做：把 manager 的拒绝原因透传到工具层（原因：需改变 `TeamBackend.approve_plan` 的返回形态，
  超出本次修复范围）；本次改动不包含它。
