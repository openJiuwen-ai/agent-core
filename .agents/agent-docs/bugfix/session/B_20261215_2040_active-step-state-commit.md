---
id: B_20261215_2040_active-step-state-commit
title: 活跃步骤期间目标用量的持久化
type: B
author: alan_cheng
author_email: chengshuo5@huawei.com
modules: [session]
files:
  - openjiuwen/core/session/checkpointer/persistence.py
  - openjiuwen/core/session/checkpointer/step_storage.py
  - tests/unit_tests/harness/goal/test_goal_manager.py
  - tests/unit_tests/core/session/checkpointer/test_persistence_step_checkpoint.py
  - openjiuwen/core/single_agent/agents/react_agent.py
  - tests/unit_tests/core/single_agent/agents/test_react_agent_step_resume.py
designs: []
design_note: 恢复 Session.commit 的既有状态持久化承诺，复用现有 step 格式，无新增公开 API。
---

# 活跃步骤期间目标用量的持久化

Refs: #2776 / 原 PR !4352。

## 现象与根因

GoalManager.accumulate_usage 经 SessionGoalStore.commit 调用 Session.commit，活跃 step
存在时却直接跳过提交。旧步骤记录的用量因此仍是 12，内存中的 24 无法在进程重启后恢复。

## 修复决策

活跃或待恢复步骤期间提交会话状态时，在原追加日志中写状态增量，保持上一条记录的 kind、
query、iteration 和已完成上下文；不把尚未完成的模型/工具上下文写成已完成步骤。
无状态变化的提交不新增日志。每条 track 的异步写锁防止 commit 与下一 step 复用 seq。
未采用独立 goal 数据源，避免覆盖 Session 单一事实源；未覆盖写完整 blob，因为恢复时步骤
日志优先，且会改变完成/清理语义。日志字段、旧格式、公开 Session API 均保持兼容。

## 回归证据

独立 worktree、Python 3.11、SQLite 临时文件。真实 Session、GoalManager、SessionGoalStore
入口：12 tokens → active step → 再累计 12 → 新引擎/新 checkpointer 回读 24，恢复点仍为
iteration 0。注入一次 KV 写失败，独立读盘仍为 24；重试 session.commit 回读 36，下一条
step 后回读仍为 36。额外验证未完成上下文不进入恢复、重叠 commit/step 各有独立日志。
Goal/checkpointer 原目录 191 passed；追加并发与上下文回归后定向 53 passed。
未运行外部模型、真实进程 kill 或其它数据库的耐久性测试。

## 遗留

同一会话仍沿用既有单写者前提；本次锁只序列化同一进程内同一 track 的日志写入。
更改日志格式、恢复顺序、GoalStore 或上下文快照行为后需重验。

## 2026-12-16 拒绝执行的持久化回归

全量CI报告中的空query用例在入口校验失败后仍走abort清理和commit，state-only追加由此写入
尚未开始的调用。ReAct入口现在明确记录输入是否已接受；未接受时传播原异常并关闭自己拥有的流，
不清理或提交并不属于该调用的旧上下文。实际开始的调用仍按原abort持久化规则处理。
开/关iteration checkpoint两种模式均验证旧KV原字节及resume点不变；step/checkpointer/goal
组合212 passed，既有cancel/tool-fact-abort回归32 passed，active-step用量落盘继续通过。
