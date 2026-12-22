---
id: B_20261208_0104_interrupted-call-unlisted
title: 返回前中断的工具调用从撤销清单中消失
type: B
author: Song Haoran
author_email: song.haoran@h-partners.com

modules:
  - openjiuwen/harness
files:
  - openjiuwen/harness/revert/planning.py
  - openjiuwen/harness/revert/manager.py
  - openjiuwen/harness/revert/models.py
  - tests/unit_tests/harness/revert/test_revert_files.py
  - tests/unit_tests/harness/revert/test_planning.py
designs:
  - D-20261129-1937-tool-undo
design_note: null
---

# 返回前中断的工具调用从撤销清单中消失 修复记录

本文用到的词：
- **操作记录**：一次工具调用在撤销存储里的记录。调用开始前写入，状态为 `intended`（意图）；调用返回后补上改动（`changes`），状态改为 `succeeded` 或 `failed`。
- **执行中标记**：管理器内存里的 `_inflight`，记着它正在执行的调用。

贯穿全文的例子：第 1 轮 `printf one > one.txt`，得到操作 #1；第 2 轮 bash 执行 `printf two > two.txt; sleep 317`，
two.txt 落盘之后、命令返回之前，Worker 被强制停止。

## 现象与影响

- 实际：Worker 重启后在原会话发一条新消息。two.txt 还在，存储里 #2 是 `intended`，`changes` 为空，`completed_at` 为空。
  看板第 2 轮显示"这一轮没有改动"，模型调用 `list_revertible_operations` 也看不到 #2。需求方在独立 WorkSwarm 测试实例上复现。
- 预期：设计的状态表写明"进程在此状态中途退出：重启后记为'结果未知'，灰显"，验证项 V-16 写明"'意图'记录显示'结果未知'"。
- 影响：所有在返回前中断的调用，包括进程退出、本轮被取消、调用后记录失败。人和模型都会以为这一轮什么也没改。

## 关联设计与当前契约

设计 `D-20261129-1937-tool-undo` 的要求本身正确，是实现没有做到，所以设计不改。本次在契约 S_20 新增不变量 13，写明这类调用怎么列出、怎么区分"仍在运行"和"已中断"、为什么不能撤销。

## 根因与修复决策

两处原因：

1. `planning.listed()` 只看记录里已有的改动。改动是调用返回后的第二次扫描算出来的；#2 在返回前中断，`changes` 为空，
   于是被当成"没改东西"过滤掉了。`planning.blockers()` 里本来有"结果未知"的理由，但这条记录根本走不到那一步。
   原有的重启测试是把一条**有改动**的记录改成 `intended`，所以没有发现这个问题。
2. 修第 1 处时发现：调用被取消时，core 的 rail 装饰器不触发调用后回调（`CancelledError` 跳过 after 和 on_exception），
   所以执行中标记永远不会被清掉。如果只修第 1 处，被取消的调用会一直显示"仍在运行"。

修复：

- `listed()` 对 `intended` 记录一律返回真，不管 `changes` 是否为空。
- `OperationView` 新增 `interrupted`：记录是 `intended`，并且不在执行中标记里。中断理由改为 `planning.INTERRUPTED`
  （"it was interrupted before its outcome was recorded; what it changed is unknown, so it cannot be reverted safely"）。
  仍在运行的调用 `interrupted=False`，理由是 `it is still running`。
- 轮结束（`end_round`）时清掉本会话的执行中标记。本轮被取消时，外层 `AFTER_INVOKE` 仍会触发（`lifecycle` 在 finally 里执行）；
  在此之前，`ability_manager` 已经取消本轮的工具 task 并等它们结束，所以此时本轮不会还有调用在运行。
- 不推断改动：中断的调用 `files`、`revert` 都为空；直接选中时 `plan_revert` 拒绝；它没有对象，也不会被连带。
- swarm 看板按 `interrupted` 显示"执行中断"标签和中文说明；仍在运行的调用显示"执行中"。

考虑过但没有采用的做法：

- 用重启后的扫描对比该调用之前的扫描，补出它的改动：拒绝。两次扫描之间别人也可能改过文件，记到 #2 头上就是凭空推断，还会让它变成可撤销。
- 重启时把 `intended` 记录改写成新状态存回去：拒绝。读清单时就能判断，不需要改存储；而且一旦另一个管理器正在执行这个调用，改写就会把它标错。
- 跨进程判断"仍在运行"（试探工作区锁）：没有采用。试探锁要先短暂占住它，可能让真正来认领工作区的进程失败，导致它整轮都不记录；
  而工作区锁已经保证同一目录同时只有一个管理器在记录。这条限制写进了 S_20 不变量 13。

## 回归证据与适用范围

候选：agent-core-undo 与 jiuwenswarm-undo 的 `feature/tool-undo` 分支，本次提交。

单元测试：
- `test_a_call_interrupted_by_a_restart_is_listed_but_not_reverted`：用真实 bash 写 two.txt 后挂住，模拟例子里的场景。
  - 调用进行中，清单把 #2 显示为仍在运行。
  - 放掉工作区锁（模拟进程退出），用新管理器读同一份存储，再跑一轮新消息。#2 出现在第 2 轮：`interrupted`、不可撤销、没有文件；
    模型工具的结果里有 #2 和中断理由；`plan_revert([2])` 被拒绝；撤销 #1 正常，two.txt 不受影响。
- `test_a_call_cancelled_with_its_round_reads_as_interrupted`：本轮被取消后，同一个管理器把这条调用读成已中断，不再是仍在运行。
- `test_a_call_that_fails_after_writing_is_recorded_as_failed_and_revertible`：确认原有行为不变。写了文件后以 `exit 3` 返回的调用记为 `failed`，已观测到的改动可以撤销。
- `test_a_call_without_an_outcome_is_listed_though_nothing_was_recorded`：`listed()` 的纯函数测试。
- 变异检查：分别撤掉三处修复，每次都有测试失败；整套 18 个变异全部被发现。revert 测试 40 个、MCP 注解测试 2 个通过。
- swarm：前端 `npm run test:tool-revert` 5 个通过（新增"中断"和"运行中"两种行），构建通过；适配器测试 8 个通过。

真实 WorkSwarm 链路（2026-12-08）。临时实例使用独立 home、独立端口和本地假模型，没有动需求方的测试实例：
1. 第 1 轮 `printf one > one.txt`，得到 #1。
2. 第 2 轮 `printf two > two.txt; sleep 317`。文件落盘、存储里 #2 为 `intended` 时查看板：#2 `interrupted=false`，理由 `it is still running`。
3. 用 `kill -9` 杀掉 Worker。客户端收到 `runtime worker closed`，Worker 自动重启。存储里 #2 仍为 `intended`，`changes` 为空，`completed_at` 为空。
4. 在原会话发新消息，让模型调用 `list_revertible_operations`。
   - 看板第 2 轮有 #2：`interrupted=true`、不可撤销、`files=[]`。
   - 模型收到的工具结果含 `#2 bash: printf two > two.txt; sleep 317 — cannot be reverted: it was interrupted before its outcome was recorded; …`。
5. 对 #2 发起撤销单，返回 `REVERT_REFUSED`。撤销 #1 完成，two.txt 保留。
6. `printf x > half.txt; exit 3` 记为 #4：`failed`、可撤销、改动 `work/half.txt`。
7. 用无头 Chrome 打开真实页面的撤销抽屉。#2 显示"运行 printf"和"执行中断"标签，展开可见命令，下方是中断说明，勾选框不可选。

未验证：
- Windows：没有 `fcntl`，工作区锁只在进程内生效。
- 另一个管理器在调用进行中读同一份存储：它会把调用显示成已中断（见上文限制）。

## 防错模式与资料同步

- "没有记录到改动"不等于"没有改动"。结果还没写回的记录要单独列出，不能因为改动为空就过滤掉。已写进 S_20 不变量 13。
- 靠调用后回调清理的状态，要在轮结束时再兜底清一次，因为取消会跳过调用后回调。已写进 S_20 不变量 13 和 RevertRail 的事件表。
- 已同步：S_20、`F_20261130_0350_tool-undo` 的实施演进、swarm 的 `F_20261130_1549_tool-undo-drawer`。

## 遗留与后续

无新增。已知限制"服务重启后先发一条消息，看板才有清单"仍在，本次没有改动。
