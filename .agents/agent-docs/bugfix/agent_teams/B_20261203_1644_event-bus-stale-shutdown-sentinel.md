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
design_note: "属 S_03_coordination-protocol 不变量 12（SHUTDOWN 哨兵契约）的缺陷修复与语义扩展。上游反馈 jiuwenswarm#7655（WorkSwarm 0.2.10 全量回归用例 0271），agent-core 关联 issue #2500。"
---

# EventBus 停启竞态遗留 SHUTDOWN 哨兵修复记录

## 现象与影响

集群模式（Team/多智能体）第一轮对话正常收尾、团队 pause 持久化后，第二轮消息走 resume_from_pause
恢复路径：后端确实收到消息（server 日志显示 round_id=2 进入 runner streaming），EventBus 也执行了
starting，但 leader 之后零动作——`user_input → deliver_input` 整行缺失，llm.log 无新调用，前端静默
483 秒直至被 stop_team 强杀。

对照：同走 pause→resume 的其他用例（023/057）正常；本用例含 inprocess 动态 spawn 的成员，暂停时
总线上有在途回调。发布版代码已确定性复现该竞态（回归证据中的忙回调变体、空闲 get 超时变体、
stop 超时 cancel 变体三条哨兵遗留路径，外加回调取消泄漏独立死因），现场表现（EventBus starting
后 leader 零动作、第二轮 USER_INPUT 不入 llm.log）与复现行为吻合。证据缺口：现场日志未记录旧
消费者停在哪个在途回调（无法区分命中哪条遗留路径），也未观测到新消费者实际读到的信号——修复前
哨兵消费无日志，修复后的 warning 才提供直接可观测点。触发面即所有 persistent 团队的
pause → resume（含 pause → stop → start）链路。

## 关联设计与当前契约

无独立 D。`EventBus.stop()` 的哨兵停机机制是 S_03 不变量 12 的既有契约（"SHUTDOWN inner 事件
仅由 EventBus.stop() 写入"）；本次修复将其扩展为带 generation 代次，契约修订已同步进 S_03 不变量
12 与 `coordination/AGENTS.md`。

## 根因与修复决策

`EventBus.stop()` 存在竞态窗口，会把 SHUTDOWN 哨兵遗留在 `_event_queue` 无人消费：

1. **忙回调变体（#7655 现场路径，确定性）**：stop 时 loop 正卡在回调中。哨兵 put 在队列尾，
   回调返回后 loop 直接经 `while _running` 条件退出，从未 get 哨兵。
2. **空闲 get 超时变体**：`stop()` 先置 `_running=False` 再 put 哨兵。`_run_loop` 的 get 超时
   （1s）若恰在此间醒来，`while self._running` 为 False 直接退出，晚到的哨兵无人消费。
3. **stop 超时 cancel 变体**：loop 卡在长 `wake_callback`（如 deliver_input 驱动的 round）时，
   `wait_for(loop_task, 5.0)` 超时后 cancel 循环，已入队的哨兵遗留。
4. **并发 start 交错变体**：`stop()` 先置 `_running=False` 再经多个 await（取消 poll tasks、put
   哨兵、wait_for 最长 5 秒），其唯一门控 `if self._running` 对并发 `start()` 已放行——交错进来的
   `start()` 递增代次并替换循环 / poll task 引用；若哨兵 payload 在 put 时才采样 `self._generation`，
   携带的就是新代次，唯一可用的新消费者读到「匹配」即退出（出生即死亡），且 stop 尾部无条件清理
   会抹掉新循环与新 poll task 的引用。`kernel.start()` 无 lifecycle 门控（`stop()` 尾部才写 stopped），
   外部 stop_team 与 resume 请求可命中同一 EventBus。

另有**同症状的独立死因**：`_run_loop` 的回调异常处理只有 `except Exception`，而
`CancelledError` 是 `BaseException` 子类——回调内部 await 的对象被取消（loop task 自身未被
取消）时，`CancelledError` 穿透 `_run_loop`，loop 死亡但 `is_running=True`，同样僵尸、同样
表现为下一轮输入留在队列。

两条死因的终点一致：下次 `start()` 重建循环，新循环 `get()` 到的首个事件即陈旧哨兵，直接
break——"出生即死亡"的僵尸总线（`is_running` 仍为 True，loop task 已死）。`TeamAgent.stream`
的 `enqueue_user_input` 将第二轮 USER_INPUT 放入死队列，永不分发。

**修复**（两个死因、四处改动）：

- **哨兵加 generation 代次标记**：`__init__` 持 `_generation = 0`，`start()` 每次启动递增；
  `stop()` 的哨兵 payload 携带写入时代次；`_run_loop` 收到哨兵时先 `task_done()`，代次匹配则
  break（保留正常停机的快速退出），不匹配（陈旧哨兵）记 warning 并 continue。
- **stop() 入口快照（任何 await 之前）**：`stopped_generation` / `loop_task` / 两个 poll task 引用
  全部在置 `_running=False` 处快照；哨兵用快照代次，`wait_for`/cancel 用快照 task；尾部清理改为
  条件判断（`self._loop_task is loop_task` 等）——交错 `start()` 装上的新引用不被抹掉。
- **_run_loop() 捕获自身代次**：循环开头 `generation = self._generation`，哨兵判定用捕获值而非
  实例当前值——交错场景下被停的旧循环仍按自己的代次匹配退出、新循环不认旧哨兵，两侧都不漂移。
- **回调取消两类区分**：`except asyncio.CancelledError` 分支中，`asyncio.current_task().cancelling() > 0`
  （loop task 自身被 stop 超时 cancel，Python 3.11+ API）则重新抛出尊重停止；否则为回调泄漏，
  记 warning 后继续消费。错误实现方向（把 stop 的取消也吞掉）会被 stop 超时路径的回归测试
  挂死/失败暴露。

**拒绝的备选**：

- 删除哨兵、纯靠 `_running` 轮询退出：每次 stop 多等最多 1 秒，行为退化。
- stop 末尾清空队列：会丢掉 F_61 要求 pause→stop→start 保留的排队事件（USER_INPUT 等）。
- start() 时 drain 队列排掉哨兵：`asyncio.Queue` 无法 peek，非哨兵事件取出再放回会乱序。
- start/stop 互斥用 `asyncio.Lock`：持锁范围横跨取消 poll、put 哨兵、wait_for 循环退出等多个
  await，范围难界定且有死锁风险；快照方案使每个交错组合都收敛到正确终态。
- stop 进行中置 `_stopping` 标志让 `start()` 直接拒绝：会拒绝 pause→stop→start 的快速续跑
  （F_61 语义），调用方（kernel.start）无重试机制，团队将永远起不来——比竞态更糟。

顺带把 `_run_loop` 的 get 超时字面量 `1.0` 提取为模块常量 `EVENT_BUS_GET_TIMEOUT_SECONDS`
（测试可 patch 缩短等待，与既有 `EVENT_BUS_STOP_TIMEOUT_SECONDS` 对称）。

## 回归证据与适用范围

候选：本工作区（fix_0.1.22_1 基础上的修复），Windows 11、Python 3.11、pytest。

- 先写复现测试再修复（TDD），共 6 个新增回归测试：
  - `test_stale_sentinel_does_not_kill_restarted_loop`（空闲 get 超时变体的确定性状态重放）与
    `test_stop_timeout_leftover_sentinel_survives_restart`（stop 超时 cancel 变体，
    `EVENT_BUS_STOP_TIMEOUT_SECONDS` patch 至 0.2 缩短等待）在哨兵修复前失败，修复后通过；
    重放测试另附 `queue.join()` 超时断言守住陈旧哨兵跳过路径的 `task_done` 计数平衡。
  - `test_busy_loop_stop_strands_sentinel_for_next_start`：**真实链路复现 #7655 现场路径**——
    `asyncio.Event` 阻塞回调使 loop 忙、走真实 `stop()`（哨兵确定性地排队在忙 loop 之后、
    loop 经 while 条件退出而未读哨兵）、再走真实 `start()` 断言恢复消费。不依赖内部状态重放。
  - `test_concurrent_start_during_stop_does_not_kill_new_loop`：并发 start 交错变体——旧回调
    永久卡住（新循环成为唯一哨兵消费者，即检视给出的精确场景），哨兵 put 时 monkeypatch 插入
    `start()`；快照/循环侧代次捕获修复前新循环出生即死（`new_woke` 空），修复后存活并消费，
    且 `_loop_task` / poll task 引用不被 stop 清理抹掉（条件清理断言）。
  - `test_callback_cancel_leak_does_not_kill_loop`（回调内取消泄漏，用子 future cancel 注入）在
    CancelledError 区分修复前失败，修复后通过。
  - `test_stop_consumes_sentinel_and_leaves_queue_clean`：正常 stop 无遗留的回归保护。
- `tests/unit_tests/agent_teams/test_coordination_loop.py` 全量 14 passed；生命周期关联面
  `test_coordination_lifecycle.py` + `runtime/test_pause_lifecycle.py` + `test_persistent_team.py`
  合计 64 passed（覆盖 stop 超时 cancel 路径上的取消语义不被误吞）。
- agent_teams level0 冒烟（排除 `cli/`，其缺 `prompt_toolkit` 可选依赖为预存收集错误）：
  1697 passed / 3 failed——3 个失败位于 `team_workspace/test_resolve_identity_read_path.py`，
  已用 git stash 验证为改动前即存在的预存失败，与本次无关。

未验证：真实多进程集群端到端（需真实环境）。重验条件：升级后重跑 jiuwenswarm 用例 0271 所在
集群回归集；现场路径的确认可观察 `dropped stale shutdown sentinel` / `swallowed cancellation
leaked from wake_callback` warning 日志（修复前无此可观测点）。

## 防错模式与资料同步

- S_03 不变量 12 已修订（哨兵代次语义）；`coordination/AGENTS.md` event_bus.py 行已同步。
- 模式一："生命周期哨兵必须可判定归属"——任何"放入队列、由消费者退出"模式的哨兵，在存在
  stop/start 循环复用同一队列的场景下都应带代次/序号，否则停启竞态遗留的哨兵会杀死下一代
  消费者。S_14 的 monitor 队列是单次生命周期的 stop（不重启迭代器），不受此模式约束。
- 模式二："消费者循环里的取消必须区分归属"——长生命周期消费循环捕获 `CancelledError` 时，
  先用 `Task.cancelling()`（3.11+）判定取消是否发给循环自身：是则尊重传播，否则视为内部
  泄漏记录后继续；否则一次无关取消就把循环变成 `is_running=True` 的僵尸。

## 遗留与后续

无。陈旧哨兵被跳过后队列计数（`task_done`）已平衡，不累积副作用。
