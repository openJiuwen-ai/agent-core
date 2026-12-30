---
id: B_20261224_1853_task-pause-after-timeout
title: 任务超时失败后 pause 竞态改写终态为 paused 的缺陷
type: B
author: fww111
author_email: 255940790@qq.com
modules:
  - openjiuwen/core/controller
files:
  - openjiuwen/core/controller/modules/task_manager.py
  - openjiuwen/core/controller/modules/task_scheduler.py
  - tests/unit_tests/core/controller/test_task_scheduler_race.py
designs: []
design_note: 常规竞态缺陷修复，无独立设计文档；原子化方案沿用 claim_task 已有的"锁内检查并写入"契约。
---

# 任务超时失败后 pause 竞态改写终态为 paused 的缺陷修复记录

## 现象与影响

任务因 `task_timeout` 超时进入失败处理流程后，若失败事件仍在事件队列处理中
（`handle_task_failed` 尚未返回、`_execute_task_wrapper` 的 finally 尚未把任务
从 `_running_tasks` 移除）时调用 `pause_task`，pause 会正常走完
`can_pause` / `pause` / cancel 流程，随后把任务状态从 `failed` 无条件改写为
`paused` 并返回成功。客户端最终看到 `paused`，任务既没有失败结果也无法通过
resume 正常重放，违背"终态不可被改写"的状态机约束。

根因记录于 AtomGit issue
<https://atomgit.com/openJiuwen/agent-core/issues/2916>（同模块 cancel 存在
对称缺陷，记录于 issue #2917，本次不涉及）。

## 根因与修复决策

根因有两层：

1. `TaskScheduler.pause_task` 缺少终态检查：`cancel_task` 对已终态任务有幂等
   处理分支，而 `pause_task` 从入口到末尾没有任何终态判断；
2. 写入点 `TaskManager.update_task_status` 是无条件覆盖（仅 `claim_task` 有
   锁内前置检查的原子语义），pause 在经过 `can_pause` / `pause` 等多个 await
   点之后到达写入处，此时任务可能在 await 期间已被失败处理置为 `FAILED`，
   仅在入口做一次快照检查无法关闭该竞态窗口。

修复决策：

1. `pause_task` 入口拿到 task view 后增加终态 fast-fail：任务已处于
   `CANCELED` / `COMPLETED` / `FAILED` 时直接返回 `False`（与 cancel 的幂等
   返回 `True` 不同，pause 对终态任务必须失败返回，风格对齐既有"返回 bool +
   warning 日志"的错误返回方式），不触碰 executor、不改状态、不发事件；
2. `TaskManager` 新增原子方法 `try_pause_task(task_id)`：与 `claim_task` 相同
   的"锁内检查并写入"契约——任务不存在或已处于 `_TERMINAL_TASK_STATUSES`
   （`COMPLETED` / `FAILED` / `CANCELED`）时返回 `False` 且状态不动，否则置
   `PAUSED` 返回 `True`；
3. `pause_task` 末尾把 `update_task_status(task_id, PAUSED)` 替换为
   `try_pause_task`，返回 `False` 时拒绝并保持原状态。备选"写 PAUSED 前重新
   list_task_views 再查一次"被拒绝：读与写是两个独立操作，锁释放与重取之间
   仍存在窗口，无法原子关闭竞态。

运行中任务（`WORKING`）暂停的既有成功路径不受影响：入口终态检查不命中、
`try_pause_task` 原子置 `PAUSED` 成功，行为与原先一致。

## 回归证据与适用范围

候选版本：本分支 `fix/task-pause-after-timeout` 工作区（基于 develop
3870f17）。环境：Windows，worktree 独立 `.venv`（`uv sync --frozen`）。

新增用例（`tests/unit_tests/core/controller/test_task_scheduler_race.py`）：

- `test_pause_task_rejected_after_timeout_failure`：真实触发
  `task_timeout`，在状态已 `FAILED`、失败事件发布挂起（模拟事件仍在队列处理）
  时调用 pause——返回 `False`，状态保持 `FAILED`，`error_message` 保留，
  `event_queue.publish_event` 未被调用（不发任何事件）；
- `test_pause_task_rejected_when_task_fails_during_pause`：pause 阻塞在
  `executor.pause()` 期间失败处理落库 `FAILED`——覆盖入口快照检查拦不住的
  窗口，验证 `try_pause_task` 原子拒绝，最终状态 `FAILED`；
- `test_pause_running_task_still_succeeds`：`WORKING` 任务暂停成功路径不回归
  ——返回 `True`、状态 `PAUSED`、不发事件。

真实命令输出：

- `python -m pytest tests/unit_tests/core/controller/ -p no:cacheprovider -q`
  → `161 passed, 1 skipped`（含上述 3 个新用例与
  `test_controller_base.py` 既有 pause 用例 7 个，无回归）；
- `python -m pytest tests/unit_tests/core/controller/test_task_scheduler_race.py
  tests/unit_tests/core/controller/test_task_manager.py -p no:cacheprovider -q`
  → `77 passed`；
- 独立复现脚本（系统临时目录，修复前/后各跑一次）：修复前
  `pause_task returned: True` + `final status: TaskStatus.PAUSED`（缺陷复现），
  修复后 `pause_task returned: False` + `final status: TaskStatus.FAILED`；
- `uv tool run ruff check <三个改动文件>` → `All checks passed!`
  （含文件存量 I001 / E402 / F401 / F541 一并清理）；
  `uv tool run ruff format <三个改动文件>` 后无残余 diff。

未验证范围：多任务并发 pause 同一 session 的端到端联调；issue #2917 的
cancel 对称缺陷按任务范围明确不在本次修复内。

## 检视修复（2026-12-29，yangzequ 高风险意见）

检视指出：`pause_task` 原实现在原子检查**之前**执行 `exec_task.cancel()`，
若任务在 `executor.pause()` 等待期间超时失败且失败事件发布
（`_publish_task_event`）尚在途中，cancel 会中断发布协程，调用方收不到
TASK_FAILED。已按要求重排：`try_pause_task` 原子检查移至取消之前，被拒绝的
pause 直接返回 False、不触碰执行包装任务；仅写入成功后才 cancel 并等待。
补充竞态用例
`test_pause_release_does_not_cancel_pending_failure_publication`
（失败事件发布挂起时释放 pause：断言返回 False、状态保持 FAILED、包装任务
未被取消、释放后失败事件真实落地）；负向验证该用例在旧顺序下失败。
合并最新 develop 后 controller 全量
`162 passed, 1 skipped`。
