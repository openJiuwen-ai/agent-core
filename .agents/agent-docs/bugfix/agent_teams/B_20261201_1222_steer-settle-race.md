---
title: steer 晚到撞上回合收尾被滞留共享队列，报数团队永久静止（#7296）
author: zhanglongmin
author_email: zhanglongmin@huawei.com
id: B_20261201_1222_steer-settle-race
type: B
modules:
- openjiuwen/agent_teams/harness
- openjiuwen/harness/task_loop
files:
- openjiuwen/agent_teams/harness/native_harness.py
- openjiuwen/harness/task_loop/task_loop_controller.py
- tests/unit_tests/agent_teams/harness/test_steer_settle_rescue.py
designs: []
design_note: 方案在缺陷分析对话中与用户逐点确认（交接复用 follow-up 准入、pause 不动、PAUSING 一律排队、abort 对称丢弃），无独立 D。队列语义依据见 openjiuwen/agent_teams/harness/AGENTS.md「输入队列」段与 S_18。关联 issue：jiuwenswarm#7296（<https://gitcode.com/openJiuwen/jiuwenswarm/issues/7296>），分析归档于 D:\issues\jiiuwenswarm\7296\analysis.md。
---

# steer 晚到撞上回合收尾被滞留共享队列，报数团队永久静止（#7296）

## 现象与影响

0.2.10 dailybuild 全量测试 `test_work_team_027`（「创建一个3人团队进行报数」）：counter-2 发出最后一棒传棒消息「我报 11，请 counter-3 报 12」后，counter-3 未报 12、未向 leader 汇总，团队全员静止 437s 直至 fixture 强拆；前端推流静默 424s 触发 `[STALLED]`。看板上 `task-count-2`/`task-count-3` 永久 in_progress，`is_team_completed` 三条件永不满足，本轮永不收尾。

一手日志（报告站分片 `root_192_168_1_12/shard-5/test-logs/053_…`）钉死时序：counter-3 最后一次模型调用 `20:14:47.669` 结束 → 传棒消息 `20:14:47.887` 创建 → `20:14:48` mailbox 打印 `processing 1 unread messages (steer=True)` → `20:14:48.291` agent_finished、phase 转 idle → 此后零模型调用、零 round started。而此前三次传棒（17/25/37s）每次都在 2-5s 内驱动 counter-3 的新 round。同 3 秒内 leader 收到 counter-2 完成消息时其 round 仍在运行，消息被下一次模型调用正常 drain——同一 steer 机制的活体对照。

## 根因

`LoopQueues` 双队列中 follow_up 有收尾交接、steering 没有。竞态发生在同一事件循环的两条并发执行线之间，共享 `LoopQueues.steering`，检查与写入无互斥。

并发模型：asyncio 单线程协作式，task 只在 await 边界交错。线 A 跑在每轮一个的 round task 上；线 B 是两段接力——前半（读邮箱、渲染）在 mailbox 事件 task，`_CmdSend` 入 control 队列后由 supervisor task 执行路由与写入。线 A 的 `has_pending_steering()` 检查与线 B 的 `_push_steer` 是**分属不同 task 的两个同步段**，可在彼此的 await 边界任意交错——竞态在此发生。supervisor 是两条线的汇合点：也由它处理线 A 的收尾（`_CmdRoundFinished` → `_settle_round_done`）。修复代码跑在 supervisor task 上——drain 与 `_push_steer` 同 task 串行无需锁，FIFO 保证 rescue 时先前入队的写入已全部处理完（队列是稳定快照），且 rescue → 转入 pending → 开 FOLLOW_UP 是该 task 内的**同一连续同步段**，别的 task 无法插入其中。窗口下边界是 supervisor 开始处理 `_CmdRoundFinished`（那之后 phase 转 IDLE，更晚的消息走开新轮分支，不丢）——rescue 只需覆盖「早于 settle 但未消费」的部分，这是 supervisor FIFO 给出的确定性划分。

**线 A（回合执行 task）**：

```
模型返回无工具调用的最终文本                     ← 20:14:47.669（本案）
→ ReAct 结束分支 has_pending_steering() 检查      ← 回合结束前最后一次看队列
→ 队列空 → break 退出循环                        ← 队列唯一消费点（下一次模型调用前的 drain）从此消失
→ _run_round 收尾，post _CmdRoundFinished         ← 20:14:48.291 checkpoint
```

**线 B（输入投递线，mailbox 协程触发、supervisor 处理）**：

```
peer 消息写 DB → MESSAGE 事件                     ← 20:14:47.887
→ _process_unread_messages(steer=True)
→ deliver_input(use_steer=True) → harness.send(immediate=True)
→ _CmdSend 入 control 队列
→ supervisor _on_send：phase=RUNNING + immediate → _push_steer
→ 消息写入 LoopQueues.steering → ack 返回 → mailbox mark_messages_read 落盘
```

**窗口**：线 A 最后一次检查之后、消息入队之前。窗口内到达的消息遭遇三件事同时成立：

1. 消费点已消失（线 A 已退出循环，不再有模型调用）；
2. 必然 steer 入队而非开新轮——supervisor 单 task FIFO，`_CmdSend` 排在 `_CmdRoundFinished` 之前被处理，phase 必为 RUNNING。顺序性必然，不是概率；
3. `_settle_round_done` 决策链（pending_queue → follow_ups → goal → task-plan → IDLE）不检查 steering 残留；`_drain_pending_follow_ups` 只给 follow_up 队列做了「收尾窗口晚到不遗留」的交接（其 docstring 明示该设计意图）。

加上 mailbox 侧 `mark_messages_read` 在 `deliver_input` 返回（ack＝路由完成，非模型消费）后即持久化、30s 轮询扫不出——滞留 + 已读 + 无重投，三重丢失。

**适用边界**：只有 settle 后无自动新轮的路径咬人——FAILURE_RETRY / goal round / task-plan continuation 分支会自己 `_start_round`，新轮第一次模型调用即 drain 自愈；本案 counter-3 任务计划已尽走 IDLE，消息永无消费者。对照：3 秒后 leader 收到同类消息成功，因其 round 仍有后续模型调用。

## 修复决策

给 steering 队列补上与 follow_up 对称的收尾交接，落点 supervisor，覆盖所有晚到形态：

1. `TaskLoopController.drain_steering()`：镜像 `drain_follow_up`，暴露共享 steering 队列的排空。
2. `_settle_round_done` 在 interrupt/abort 返回之后、`if self._st.pending_queue:` 之前排空 steering 残留并转入 `pending_queue`（immediate 降级为 False，`run_context` 保留，append 尾部保持 FIFO）——非空时被下方既有分支接住，自动开 FOLLOW_UP round，与「IDLE 时收棒开新 round」语义一致；补 rescue 日志（round_id + 条数）。
3. `_drain_follow_ups_discard`（graceful abort）对称丢弃 steering 残留：用户叫停，晚到 steer 不得驱动后续 round。
4. `_on_send` 补 PAUSING 分支：协作暂停在途时 send 一律 `pending_queue`（不 steer）——修复前该 phase 落空于分支表外，消息被 ack 后静默丢弃，与主缺陷同构。pause settle 分支（`pause_requested` 先 return）在交接点之前，steer 残留留共享队列由 `resume()` 的 round 消费，pause 语义不变。

关键约束核对：交接与 `_push_steer` 同在 supervisor task（串行，drain 无并发写）；settle 时内层已退出（无并发消费）；排空后 FOLLOW_UP round 启动时共享队列为空，无重复投递。

## 拒绝的方案

- **打捞 `active.steering_queue`**：`_push_steer` 实际写 `event_handler.interaction_queues`（LoopQueues.steering），ActiveRound 上那个队列不在本案写入路径，读取它覆盖不到（分析初稿曾犯此错）。
- **mailbox mark-read 延后到注入确认**：需跨层回调（ReAct drain → mailbox）且引入未消费消息的重复重投幂等问题，语义改动大。
- **ReAct 结束分支同步关闸协议（closed 标志）**：能防患于未然但需跨层可见且覆盖全部退出路径，复杂度高；单点事后交接已全覆盖，关闸留作后续可选加固。

## 验证

新增 `tests/unit_tests/agent_teams/harness/test_steer_settle_rescue.py` 六条，全部通过（Windows、agent-core .venv、pytest）：

1. 真实路径复现：RUNNING 窗口 `send(immediate=True)` 滞留 → settle rescue → 恰好一个 FOLLOW_UP round 承载该消息，队列排空不重复；
2. rescue 保留 run_context（值等价——task-loop 进 metadata 时复制对象）；
3. pause 交互：协作暂停 settle 不 rescue，残留留共享队列由 resume round 一次消费；
4. PAUSING 窗口 send 入 pending_queue，resume round settle 后以 FOLLOW_UP 承载（修复前落空丢弃）；
5. graceful abort 对称丢弃残留，harness 之后正常接新活；
6. 白盒直推共享队列 pin settle 契约。

回归：`tests/unit_tests/agent_teams/harness/` 全量 125 通过。`tests/unit_tests/harness/`、`tests/unit_tests/deepagents/` 回归另见交付记录。

## 已知遗留

- issue 场景中的次生缺陷不在本次范围：counter-2 完成后未 `claim_task(status=completed)`（看板收口）、`stale_claim_idle_timeout` 默认 600s 与静默挂死尺度错配（团队级无进展看门狗）——归属 jiuwenswarm 侧后续跟踪。
- `_push_steer` 本身仍无日志；rescue 侧已补（round_id + 条数）。若再现同类滞留，日志可定位 settle 是否执行了交接。
