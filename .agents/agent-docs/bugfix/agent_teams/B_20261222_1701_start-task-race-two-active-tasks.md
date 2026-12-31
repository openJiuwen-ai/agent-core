---
id: B_20261222_1701_start-task-race-two-active-tasks
title: 同一成员两个待开工任务并发 start_task 时同时进入执行
type: B
author: null
author_email: null
author_pending: true
modules:
- agent-teams
files:
- openjiuwen/agent_teams/tools/database/task_dao.py
- openjiuwen/agent_teams/tools/task_manager.py
- openjiuwen/agent_teams/tools/AGENTS.md
- tests/unit_tests/agent_teams/test_database_concurrency.py
- tests/unit_tests/agent_teams/test_task_manager.py
designs: []
design_note: 本次缺陷修复没有独立 D 文档，依据现有 AgentTeams 规约（S_08 不变量 16、S_12「一成员至多一个活跃任务」、S_22 不变量 7）与上游 issue 给出的修复方向。
---

# 同一成员两个待开工任务并发 start_task 时同时进入执行

归档日期 2026-12-22

## 现象与影响

上游 issue [#4014](https://github.com/openJiuwen-ai/agent-core/issues/4014)：同一成员名下有两个已指派的 `PENDING` 任务，两个 `start_task` 并发执行时两边都返回成功，该成员同时持有两个 `IN_PROGRESS` 任务，违反「一成员至多一个活跃任务」。

最小复现：`add_graph` 创建 `tA` / `tB` 两个 `assignee="member1"` 的 `PENDING` 任务，`asyncio.gather(manager.start_task("tA"), manager.start_task("tB"))`。修复前两次调用均 `ok=True`，两条任务行都是 `in_progress`。

影响：调度器的开工扫描、自主模式下在队人类任务的自动开工都走 `TeamTaskManager.start_task`，成员可能被同时拉起两份工作；`claim` 与 `submit_plan` 对「本人名下 `PENDING` 任务」的开工也经同一个 DAO 方法，处于同样的窗口。

## 关联设计与当前契约

现行契约见 [团队工具](../../specs/agent_teams/S_08_team-tools-contract.md) 不变量 16、[Schema 数据模型](../../specs/agent_teams/S_12_schema-data-models.md) 与 [调度运行时](../../specs/agent_teams/S_22_scheduling-runtime.md) 不变量 7：活跃 = `{PLANNING, IN_PROGRESS, IN_REVIEW}`，成员同一时刻至多持有一个活跃任务。本次修复不改变契约，只改变契约的裁定点。

## 根因与修复决策

根因是 check-then-act 分处两个事务：`TeamTaskManager.start_task` 先在**读会话**上调用 `get_other_active_task_id` 确认成员空闲，再调用 `TaskDao.start_task` 做状态 CAS；CAS 的谓词只有 `assignee = ? AND status = 'pending'`，不包含「该成员无其他活跃任务」。两个并发开工各自读到「无活跃任务」后各自更新**不同的行**，两条 UPDATE 互不冲突，于是都成功。进程级写锁（`DbSessions.write()`）只串行化了 UPDATE 本身，没有串行化「探测 + 更新」这一整体。

修复把探测搬进裁定点：`TaskDao.start_task` 在同一个 `write()` 临界区内先读出任务所属团队，用与读路径同一条语句探测该成员是否已有其他活跃任务，命中即拒绝（不提交），然后才执行原有的 CAS。写锁把「探测 + 更新」作为一个单元串行化，同一成员的两个并发开工恰有一个成功。管理器保留锁外探测作为快速路径（成员明显忙碌时不进写锁），并在 CAS 被拒绝后重新探测一次，以区分「输给并发开工」与「任务已不再是待开工」，分别给出对应原因。

考虑过的备选：

- 把探测写成 UPDATE 谓词里的同表 `NOT EXISTS` 子查询，可把临界区压回单条语句。MySQL 不允许 UPDATE 的子查询直接引用目标表，三种后端共用一条语句的设想不成立，放弃。
- 在 `TeamTaskManager` 上加成员级 `asyncio.Lock`。同一进程内每个成员 backend 各持一个 manager 实例，实例锁跨不住共享同一 `TeamDatabase` 的多个调用方，锁必须放在 `DbSessions` 这一共享 provider 上，而它已有的写锁正好够用，不再另加锁。
- `SELECT ... FOR UPDATE` 锁成员行。SQLite 方言会忽略 `FOR UPDATE`，而本 DB 层的串行化模型本就以进程内单事件循环为适用范围（见 `tools/AGENTS.md`「数据库并发」），多进程高并发写应改用服务端数据库并另行设计，本次不扩大范围。

## 回归证据与适用范围

新增回归：

- `tests/unit_tests/agent_teams/test_database_concurrency.py::test_concurrent_start_same_member_single_winner`：DAO 层两个 `start_task` 并发，恰一个返回 `True`，另一条任务保持 `pending`。
- 同文件 `test_start_task_refuses_when_member_already_active`：成员已持有 `planning` / `in_progress` / `in_review` 任一活跃任务时，第二个开工被拒绝且任务保持 `pending`。
- `tests/unit_tests/agent_teams/test_task_manager.py::test_concurrent_start_of_same_members_tasks_admits_one`：上游 issue 的场景，两个 `start_task` 并发后恰一个 `ok`，落败方原因含 `already has an active task`，恰有一条 `in_progress`，恰发布一次 `TASK_STARTED`。

未验证：pytest 回归（原因：修复环境缺少项目依赖且无法安装）；适用范围为 SQLite 内存库与文件库，PostgreSQL / MySQL 后端未运行。重验条件：任一改动 `TaskDao.start_task`、`DbSessions.write()` 或活跃集定义的修改，都应重跑上述三个用例。

## 防错模式与资料同步

跨多行的不变量不能靠锁外读会话上的探测来守护：两个并发写者可以在任一方落库前同时读到「无冲突」。探测与更新必须放进同一个 `DbSessions.write()` 块，锁外探测只能作为快速路径。该规则已写入 [tools/AGENTS.md](../../../../openjiuwen/agent_teams/tools/AGENTS.md)「数据库并发」一节，三份 spec 中描述开工校验位置的句子已同步为写锁内裁决。

## 遗留

`TaskDao.claim_task`（无主任务的自认领）与 `UpdateTaskTool` 的指派校验仍是锁外探测 + 单行 CAS，两个调用方对**同一成员**并发认领**两个不同**无主任务时存在同类窗口。它们不属于本次修复的场景，本次改动不包含它们。
