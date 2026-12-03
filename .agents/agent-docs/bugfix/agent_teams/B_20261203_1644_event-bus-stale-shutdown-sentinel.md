---
id: B_20261203_1644_event-bus-stale-shutdown-sentinel
title: EventBus 停启竞态遗留 SHUTDOWN 哨兵，恢复后循环立即退出、集群第二轮对话不消费
type: B
author: zhanglongmin
author_email: zhanglongmin@huawei.com
modules:
- openjiuwen/agent_teams
files:
- openjiuwen/agent_teams/agent/coordination/event_bus.py
- tests/unit_tests/agent_teams/test_coordination_loop.py
designs: []
design_note: 无独立 D；属 S_03_coordination-protocol 不变量 12（SHUTDOWN 哨兵契约）的缺陷修复与语义扩展。上游反馈 jiuwenswarm#7655（WorkSwarm 0.2.10 全量回归用例 0271），agent-core 关联 issue #2500。
---

# EventBus 停启竞态遗留 SHUTDOWN 哨兵修复记录

## 现象与影响

集群模式（Team/多智能体）第一轮对话正常收尾、团队 pause 持久化后，第二轮消息走 resume_from_pause
恢复路径：后端确实收到消息（server 日志显示 round_id=2 进入 runner streaming），EventBus 也执行了
starting，但 leader 之后零动作——`user_input → deliver_input` 整行缺失，llm.log 无新调用，前端静默
483 秒直至被 stop_team 强杀。

对照：同走 pause→resume 的其他用例（023/057）正常；本用例含 inprocess 动态 spawn 的成员，暂停时
总线上有在途事件/回调，恰好踩中竞态窗口。触发面即所有 persistent 团队的 pause → resume（含
pause → stop → start）链路。

## 关联设计与当前契约

无独立 D。`EventBus.stop()` 的哨兵停机机制是 S_03 不变量 12 的既有契约（"SHUTDOWN inner 事件
仅由 EventBus.stop() 写入"）；本次修复将其扩展为带 generation 代次，契约修订已同步进 S_03 不变量
12 与 `coordination/AGENTS.md`。

## 根因与修复决策

`EventBus.stop()` 存在两个竞态窗口，会把 SHUTDOWN 哨兵遗留在 `_event_queue` 无人消费：

1. **窗口 1**：`stop()` 先置 `_running=False` 再 put 哨兵。`_run_loop` 的 get 超时（1s）若恰在此间
   醒来，`while self._running` 为 False 直接退出，晚到的哨兵无人消费。
2. **窗口 2**：loop 卡在长 `wake_callback`（如 deliver_input 驱动的 round）时，
   `wait_for(loop_task, 5.0)` 超时后 cancel 循环，已入队的哨兵遗留。

下次 `start()` 重建循环，新循环 `get()` 到的首个事件即陈旧哨兵，直接 break——"出生即死亡"的
僵尸总线（`is_running` 仍为 True，loop task 已死）。`TeamAgent.stream` 的 `enqueue_user_input`
将第二轮 USER_INPUT 放入死队列，永不分发。

**修复**：SHUTDOWN 哨兵加 generation 代次标记。`__init__` 持 `_generation = 0`，`start()` 每次
启动递增；`stop()` 的哨兵 payload 携带写入时代次；`_run_loop` 收到哨兵时先 `task_done()`，代次
匹配则 break（保留正常停机的快速退出），不匹配（陈旧哨兵）记 warning 并 continue。顺带把
`_run_loop` 的 get 超时字面量 `1.0` 提取为模块常量 `EVENT_BUS_GET_TIMEOUT_SECONDS`（测试可
patch 缩短等待，与既有 `EVENT_BUS_STOP_TIMEOUT_SECONDS` 对称）。

**拒绝的备选**：

- 删除哨兵、纯靠 `_running` 轮询退出：每次 stop 多等最多 1 秒，行为退化。
- stop 末尾清空队列：会丢掉 F_61 要求 pause→stop→start 保留的排队事件（USER_INPUT 等）。
- start() 时 drain 队列排掉哨兵：`asyncio.Queue` 无法 peek，非哨兵事件取出再放回会乱序。

## 回归证据与适用范围

候选：本工作区（fix_0.1.22_1 基础上的修复），Windows 11、Python 3.11、pytest。

- 先写复现测试再修复（TDD）：`test_stale_sentinel_does_not_kill_restarted_loop`（窗口 1 的确定性
  状态序列重放）与 `test_stop_timeout_leftover_sentinel_survives_restart`（窗口 2，patch
  `EVENT_BUS_STOP_TIMEOUT_SECONDS=0.2` 缩短等待）在修复前均失败，修复后通过。
- `tests/unit_tests/agent_teams/test_coordination_loop.py` 全量 10 passed（含新增 3 个：上述两个 +
  正常 stop 无遗留的回归保护 `test_stop_consumes_sentinel_and_leaves_queue_clean`）。
- 生命周期关联面 `test_coordination_lifecycle.py` + `runtime/test_pause_lifecycle.py` +
  `test_persistent_team.py` 共 51 passed。
- agent_teams level0 冒烟（排除 `cli/`，其缺 `prompt_toolkit` 可选依赖为预存收集错误）：
  1697 passed / 3 failed——3 个失败位于 `team_workspace/test_resolve_identity_read_path.py`，
  已用 git stash 验证为改动前即存在的预存失败，与本次无关。

未验证：真实多进程集群端到端（需真实环境）；窗口 1/2 的概率性真实时序复现由确定性状态重放测试
替代。重验条件：升级后重跑 jiuwenswarm 用例 0271 所在集群回归集。

## 防错模式与资料同步

- S_03 不变量 12 已修订（哨兵代次语义）；`coordination/AGENTS.md` event_bus.py 行已同步。
- 模式："生命周期哨兵必须可判定归属"——任何"放入队列、由消费者退出"模式的哨兵，在存在
  stop/start 循环复用同一队列的场景下都应带代次/序号，否则停启竞态遗留的哨兵会杀死下一代
  消费者。S_14 的 monitor 队列是单次生命周期的 stop（不重启迭代器），不受此模式约束。

## 遗留与后续

无。陈旧哨兵被跳过后队列计数（`task_done`）已平衡，不累积副作用。
