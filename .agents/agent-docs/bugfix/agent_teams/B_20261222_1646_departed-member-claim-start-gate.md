---
id: B_20261222_1646_departed-member-claim-start-gate
title: 已退场成员仍可 claim 新任务或启动名下任务
type: B
author: null
author_email: null
author_pending: true
modules:
- agent-teams
files:
- openjiuwen/agent_teams/tools/task_manager.py
- tests/unit_tests/agent_teams/test_task_manager.py
designs: []
design_note: 本次缺陷修复没有独立 D 文档，依据现有团队工具契约（S_08）与成员状态子集（schema/status.py）的既定语义。
---

# 已退场成员仍可 claim 新任务或启动名下任务的修复记录

归档日期 2026-12-22

## 现象与影响

触发条件：leader 调用 `shutdown_member` 之后，成员进程真正退出前仍有在途的工具调用；或者成员在收到退场通知前已经在处理
一次 `claim_task` 调用。

实际行为：`TeamTaskManager.claim()` 读取了成员行，但只检查 `role == HOST_MANAGED` 与 `mode == PLAN_MODE`，不检查成员
`status`；底层 `claim_task()` 的 CAS 条件只有 `assignee IS NULL AND status = pending`。于是处于 `shut_down` 或
`shutdown_requested` 的成员仍能成功领取一个新的 `PENDING` 任务——任务变成 `in_progress` 并挂在已关闭的成员上，其他成员
无法再领取，只能等 leader 手动 reassign。`start_task()` 同样受影响：它经 `_validate_task_owner()` 只校验 leader 身份与
`HOST_MANAGED` 角色，已关闭成员名下尚未开始的任务可以被启动为 `in_progress`。

预期行为：两个入口都拒绝已退场成员的请求并返回明确的失败原因；任务保持 `pending`，可以被其他成员领取。

复现证据：上游 issue #4132 的最小示例（SQLite 内存库；成员置为 `shut_down` 之后调用 `claim()`，修复前返回成功，
任务落 `in_progress`、`assignee` 为该成员；对 `shutdown_requested` 结果相同）。

## 关联设计与当前契约

本次修复没有独立的设计文档。依据的是现行契约：`schema/status.py` 的 `MEMBER_DEPARTED_STATUSES`
（`shut_down` / `shutdown_requested`）是"leader 已释放该成员"的唯一口径，leader 侧指派校验
（`tool_task._retired_assignee_error`，B_10）与调度器跳过退役负责人都建立在它之上；团队工具契约见
[团队工具](../../specs/agent_teams/S_08_team-tools-contract.md)。修复前成员侧的 `claim()` / `start_task()` 没有对应的门。

## 根因与修复决策

根因：成员侧把任务挂到成员名下的入口没有成员状态门禁。`claim()` 有两条这样的路径——公共池认领，以及把预指派的
`PENDING` 任务开工为 `in_progress`；`start_task()` 的校验落在 `_validate_task_owner()`，而同一个方法还服务于
`add_graph` / `assign` / `reassign`，这些路径同样只看角色。

修复决策：

1. 在 `_validate_task_owner()` 与 `claim()` 各加一道门，共用模块级纯函数 `_departed_member_error()`。口径是
   `MEMBER_DEPARTED_STATUSES` 的持久化值（成员行存的是枚举 `value`），与 leader 侧指派校验、调度器跳过退役负责人
   同源；`DORMANT` 不在集合内，仍可被指派与认领（交接会唤醒它）。
2. `claim()` 的门放在 role 校验之后、mode 校验与幂等 re-claim 分支之前：两条认领路径都在它之后，被拒时任务保持原状
   （公共池任务仍是 `PENDING` 且无负责人，预指派任务仍是 `PENDING(assignee)`）。
3. `assign()` 的门放在幂等复述之后：再次点名已在执行闸的任务当前 owner 是 no-op，与 `update_task`「重复写当前负责人
   不检查」的工具契约一致；复述之外（新指派，或让同一 owner 名下尚未开工的 `PENDING` 任务开工）才拒绝退场成员。
4. 完成在途工作不受影响：`claim_task(status="completed")` 走 `complete()`，不经 `claim()`，正在退出的成员仍能完成
   手头任务。
5. 两处的成员行在校验时都已加载，门不增加数据库读取。

考虑过并拒绝的方案：

- **只在 `claim()` 加检查，不动 `_validate_task_owner()`。** `start_task()` / `assign()` / `add_graph()` 的缺口仍在；
  issue 的辅助信息也建议把成员状态校验统一放在 `_validate_task_owner()`。
- **在 `_validate_task_owner()` 内拦截，不给 `assign()` 留复述出口。** 工具层在「再次点名当前 owner」时会调用 `assign()`，
  一律拦截会让这类 `update_task` 整次失败，改变既有工具契约。
- **把成员状态并进 DAO 的 `claim_task()` / `start_task()` CAS 条件。** DAO 层的 CAS 只以任务状态为条件、不读成员表；
  把成员状态 JOIN 进去会让所有调用方（含组织层）被动改变语义，失败原因也只能退化成"CAS 失败"。
- **直接复用 `tool_task._retired_assignee_error`。** 它在工具层，而 `task_manager` 是工具层之下的 manager；反向 import
  会形成循环依赖。两处各自从同一个常量派生值集合，口径仍是一份。
- **兼容大写枚举名（如 `SHUTDOWN`）的历史成员行。** DAO 写入状态时经 `MemberStatus(status)` 校验，持久化值只会是
  枚举 `value`；仓库里的大写写法只出现在测试夹具中，不经过该 DAO。

## 回归证据与适用范围

新增用例（`tests/unit_tests/agent_teams/test_task_manager.py::TestDepartedMemberTaskGate`）：

- `test_claim_by_departed_member_is_rejected_and_task_stays_claimable`（`shut_down` / `shutdown_requested` 各一）：
  退场成员认领公共池任务被拒，任务保持 `PENDING` 且无负责人，活成员接着可以认领成功；
- `test_departed_member_cannot_claim_its_assigned_pending_task`（两种退场状态）：退场成员对自己名下的 `PENDING` 任务
  调用 `claim()` 被拒，任务保持 `PENDING(assignee)`；
- `test_start_task_rejects_departed_owner`（两种退场状态）：`start_task()` 拒绝退场的负责人，任务保持原状；
- `test_assign_and_add_graph_reject_departed_assignee`：`assign()` 与 `add_graph()` 把任务交给 `shut_down` 成员时被拒，
  看板上不留下任何改动；
- `test_assign_restating_departed_owner_at_entry_gate_stays_no_op`（两种退场状态）：复述已退场 owner 仍是 no-op，任务不变；
- `test_assign_restating_departed_owner_of_pending_task_is_rejected`：复述名下尚未开工的 `PENDING` 任务的退场 owner 被拒
  （这条路径会真实开工），任务保持 `PENDING(assignee)`；
- `test_reassign_to_departed_member_is_rejected_and_task_keeps_owner`：改派给 `shut_down` 成员被拒，原 owner 与状态不变；
- `test_claim_still_allowed_for_ready_and_dormant_members`（`ready` / `dormant` 各一）：门只拦退场状态，活成员与休眠成员
  照常认领。

未验证：新增用例的 pytest 执行（原因：编写环境未安装项目依赖，环境同步命令被权限策略拒绝）。重验条件：CI 的单测轮次，
或本地执行 `tests/unit_tests/agent_teams/test_task_manager.py`。编写时按现有夹具（`db` / `message_bus`）与
`MEMBER_TRANSITIONS` 的状态迁移表逐条核对（`READY` 可迁入两种退场状态；`READY` 不能直接迁入 `DORMANT`，休眠成员因此
直接以该状态创建），并在标准库下直接执行纯函数 `_departed_member_error()` 跑遍全部成员状态。

适用范围：`TeamTaskManager` 的 `claim` / `start_task` / `assign` / `reassign` / `add_graph`。组织层的
`OrgTaskManager.start_task` 是另一套实现，不在本次范围。

## 防错模式与资料同步

可复用的模式：**凡是把任务挂到某个成员名上的入口，都要问一次"这个成员还在队里吗"**。leader 侧在 B_10 已经补上，
这次补的是成员侧与 manager 层。

已同步的资料：[团队工具](../../specs/agent_teams/S_08_team-tools-contract.md) 新增不变量 32 并更新修订日期；
`openjiuwen/agent_teams/tools/AGENTS.md` 的 `claim_task` 条目补上同一口径；本记录。

## 遗留

- `submit_plan()`（`PLAN_MODE` 成员把任务保留为 `PLANNING`）没有同一道门：它不在本缺陷的报告范围内，本次改动不包含它。
- 校验与退场之间的竞态：门读到的是校验那一刻的状态，成员在读之后才退场的窗口不由这道门覆盖，遗留任务仍由 leader 的
  reassign 处置（与 B_10 的已知遗留一致）。
