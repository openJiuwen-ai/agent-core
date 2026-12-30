---
id: B_20261230_1137_leader-goal-attempt-limit
title: 调度团队 Leader Goal 自动尝试超过上限
type: B
author: zhanglongmin
author_email: zhanglongmin@huawei.com
designs: []
design_note: 依据现有 Goal 与评估规约修复 Team Leader 的尝试准入和续跑契约。
modules:
  - agent-teams
  - harness
files:
  - openjiuwen/agent_teams/goal.py
  - openjiuwen/agent_teams/agent/goal_coordinator.py
  - openjiuwen/agent_teams/harness/native_harness.py
  - openjiuwen/harness/goal/evaluation.py
  - openjiuwen/harness/goal/manager.py
  - openjiuwen/harness/goal/schema.py
  - tests/unit_tests/agent_teams/test_team_goal.py
  - tests/unit_tests/harness/goal/test_goal_manager.py
---

# 调度团队 Leader Goal 自动尝试超过上限

关联 [agent-core #3062](https://gitcode.com/openJiuwen/agent-core/issues/3062) 和 [JiuwenSwarm #9103](https://gitcode.com/openJiuwen/jiuwenswarm/issues/9103)。Web 展示、恢复与状态收尾见 JiuwenSwarm 的 `B_20261230_1137_team-goal-limit-web-recovery`。当前规则见 [Goal 与评估规约](../../specs/harness/S_11_goal-and-evaluation.md)。

## 现象与根因

调度团队的 Leader Goal 配置为 `max_attempts=2`，目标未完成时仍可能继续自动尝试。原现场 Trace 记录到 `7/2`。当时额度上限主要在评估阶段作用于报告结果。普通输入可重新打开处于阻塞状态的目标，实际启动时的占额检查不足，达到上限的状态也缺少统一的结束原因。

## 修复

- 入队和实际启动前使用同一有效上限。实际启动时在 Goal 控制锁下校验目标和版本，递增并提交次数。达到上限且需要继续工作的目标保留阻塞状态，并标记 `attempt_limit_exhausted`。最后一次尝试已完成目标时，仍按完成处理。
- Rail 重建后从 GoalManager 恢复停止策略。已配置的 Rail 换绑未配置的 manager 时同步策略和轮数上限。到限时，评估提交或空闲调度检查负责持久化阻塞状态。仍在运行的最后一轮可以正常完成。
- 普通 Team 输入仍可运行。已耗尽的目标只由显式追加操作重新开启。追加在锁内核对 Goal ID、版本及状态，通过后保留原目标、累计轮数和最近评估。相同旧版本的请求不能再次增加额度。
- `read_persisted_leader_goal()` 按会话和原 Team 绑定读取已提交的 Leader Goal 快照，使用与运行态相同的有效上限投影。读取不创建 Team 运行实例，也不写回 Goal。

- Team 流保留 `goal.updated`，非流式调用跳过该框架事件并返回最终回答。单 Agent 空闲关流前等待当前输出令牌已排队的 Goal 更新，再发送结束标记。发送和关流均核对令牌。

## 回归与边界

- 使用真实 SQLite checkpoint 验证冷读取原 Goal ID、版本、有效上限和最近评估。Team Goal 与 GoalManager 两组回归共 58 项通过，覆盖到限拦截、显式追加及旧版本拒绝。
- PR !4972 检视修复后，Goal、Rail、单 Agent 交互和 Team 生命周期相关回归共 239 项通过。覆盖策略热重绑、空闲到限状态落盘、显式追加、在途最后一轮完成，以及 Team 暂停和失败重试。
- 后续检视修复的定向回归 398 项通过、19 项跳过，包含 Team 流式与非流式结果、到限更新先于关流、旧流收尾期间替换输出令牌。
- 普通 Team 轮和业务阶段不占用自动 Goal 额度。尝试准入和正式计数由 Core 负责。宿主决定到限时如何展示，以及何时恢复原 Team 接受显式追加。
