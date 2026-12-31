---
id: B_20261224_1851_task-cancel-after-timeout
title: 任务超时失败后 cancel 仍返回成功并改写终态为 canceled
type: B
author: fww111
author_email: 255940790@qq.com
modules:
- openjiuwen/core/controller/modules
files:
- openjiuwen/core/controller/modules/task_scheduler.py
- openjiuwen/core/controller/modules/task_manager.py
- tests/unit_tests/core/controller/test_task_scheduler_race.py
designs: []
design_note: 修复现有任务状态机的终态改写缺陷，沿用 cancel_task 既有返回值与日志风格，无独立设计。
---

# 任务超时失败后 cancel 仍返回成功并改写终态为 canceled

修复 [atomgit openJiuwen/agent-core #2917](https://atomgit.com/openJiuwen/agent-core/issues/2917)。

## 现象与影响

任务因 `task_timeout` 超时进入失败处理流程后，失败事件还在事件队列处理中
（`handle_task_failed` 处理器尚未返回，`TaskScheduler` 的 wrapper 因
`publish_event` 等待处理器完成而尚未返回）时调用 `cancel_task`：它等待
executor 的 `cancel()` 完成后无条件把任务状态改写为 `CANCELED` 并返回成功。
此时失败处理器已执行过、客户端可能已收到 `TASK_FAILED` 事件，最终状态却显示
`canceled`，失败原因（超时信息）也被 `TaskManager` 的终态负载裁剪一并丢弃。

## 根因与修复

根因有两处叠加：

1. `TaskManager.update_task_status` 对状态写入不做终态约束，任何状态都可被
   覆盖（`FAILED` → `CANCELED`畅通无阻）；
2. `TaskScheduler.cancel_task` 在读快照（此时还是 `WORKING`）与写
   `CANCELED` 之间隔着 `await executor.cancel()`，而失败路径恰在该窗口内
   写入 `FAILED` 并发布 `TASK_FAILED`，竞态覆盖成立；此外快照直接读到
   `FAILED` 时幂等分支返回 `True`，掩盖"任务已失败、取消不可能成功"的事实。

修复保持"运行中取消"路径不变，对失败终态加守卫：

- `TaskManager` 新增 `update_task_status_unless_terminal`：与
  `update_task_status` 同锁原子执行"读状态、判终态、写入"，任务已处于
  `COMPLETED`/`FAILED`/`CANCELED` 时拒绝写入并返回 `False`（复用
  `_TERMINAL_TASK_STATUSES`，含 `FAILED` 的 `error_message` 与终态负载裁剪）。
- `cancel_task` 末尾改用该方法写 `CANCELED`：被拒绝时记录告警并返回 `False`，
  不改状态、不触发补发/清理（失败路径自己的 `prune` 已负责收尾）。
- 快照幂等分支拆分：`FAILED` 单独拒绝（告警 + 返回 `False`），`CANCELED` /
  `COMPLETED` 保持幂等返回 `True`；`SUBMITTED` 与运行中取消行为不变。

## 回归证据

- 新增 `tests/unit_tests/core/controller/test_task_scheduler_race.py` 两用例：
  - `test_cancel_during_failure_handling_keeps_failed_status`：cancel 快照读到
    `WORKING`、`executor.cancel` 返回时失败路径已写 `FAILED` 并发布
    `TASK_FAILED`（处理器仍在处理）——cancel 返回 `False`、状态保持 `FAILED`、
    事件序列仅含 `TASK_FAILED`；
  - `test_cancel_after_failure_stored_returns_false_without_rewriting`：状态
    已读 `FAILED` 且 wrapper 仍注册（失败处理器未返回）时 cancel 返回 `False`，
    状态保持 `FAILED`、无新增事件。
- 复现脚本（系统临时目录）在修复前输出 `cancel_task returned: True /
  final status: TaskStatus.CANCELED / published events: [TASK_FAILED]`（issue
  复现），修复后输出 `cancel_task returned: False / final status:
  TaskStatus.FAILED`。
- `tests/unit_tests/core/controller/`（含既有
  `test_cancel_task_emits_completion_signal_by_default`、
  `test_cancel_task_skip_completion_signal_suppresses_premature_signal` 等
  运行中取消回归）：160 passed, 1 skipped；
- harness/runner 关联测试
  `test_deep_agent_event_handler.py`、`test_deep_agent_interaction.py`、
  `tools/test_sessions_tools.py`、`test_mq_cleanup_duplicate_race.py`：
  80 passed；合计 240 passed, 1 skipped。
- `uv tool run ruff check` / `ruff format --diff` 对三个改动文件全部 clean
  （存量 import 顺序与格式问题一并修复）。

适用范围：`TaskScheduler.cancel_task` 的状态写入路径；`WorkflowTaskExecutor`
经 `remove_task` 的删除语义不在本修复范围。
