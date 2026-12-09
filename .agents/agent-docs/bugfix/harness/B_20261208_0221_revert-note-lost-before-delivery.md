---
id: B_20261208_0221_revert-note-lost-before-delivery
title: 撤销说明在送达模型前出队，下一轮出错时丢失
type: B
author: Song Haoran
author_email: song.haoran@h-partners.com

modules:
  - openjiuwen/harness
files:
  - openjiuwen/harness/revert/store.py
  - openjiuwen/harness/revert/manager.py
  - openjiuwen/harness/revert/rail.py
  - tests/unit_tests/harness/revert/test_revert_results.py
designs:
  - D-20261129-1937-tool-undo
design_note: null
---

# 撤销说明在送达模型前出队，下一轮出错时丢失 修复记录

本文用到的词：
- **撤销说明**：人在看板上撤销后，系统要在下一轮告诉模型的一段文字，以 `[撤销]` 开头。
- **待发送队列**：还没进入模型上下文的说明，存在 `revert:<会话>:notes`。
- **会话上下文状态**：`save_contexts(session)` 写进会话状态的上下文副本。ReAct 每轮开始时调用 `_init_context`，
  它的 `create_context` 用这份状态重新加载上下文对象。

贯穿全文的例子：智能体在会话里新建 `note-loss.txt`，人在看板撤销它（文件被删，撤销返回成功），队列里有一条说明
"已删除 work/note-loss.txt"。人接着发一条消息，这一轮在说明进入上下文之前出错；人再发一条消息重试。

## 现象与影响

- 实际：出错的那一轮没有调用模型，但队列已经清空；重试成功后，模型也没收到说明。
- 预期：说明写进并保存到会话上下文之后才出队；出错时说明留在队列，重试时写入，且只写入一次。
- 影响：模型不知道 `note-loss.txt` 已经被删除，可能照旧依赖它。

需求方在 WorkSwarm 上用一次性故障复现。修复过程中又在 WorkSwarm 上发现同一条链路的第二个问题：
即使不出错，说明也可能被宿主写回的旧状态冲掉，队列却已清空（见"根因"）。

## 关联设计与当前契约

设计 D-10 原写"下一轮 `BEFORE_INVOKE` 追加说明"，S_20 不变量 1 写"下一轮外层 `BEFORE_INVOKE` 把全部待写说明……追加进上下文"。
本次把写入点改到 ReAct 加载上下文之后，并规定出队时机，修订记在设计 §10，S_20 不变量 1 改写。

## 根因与修复决策

根因一（需求方报告的问题）：外层 `BEFORE_INVOKE` 里先 `take_notes`（读出并删除队列），再把说明写进上下文。
写入时创建上下文失败，说明既不在上下文里，也不在队列里。

根因二（修复中发现）：第一版修复仍在 `BEFORE_INVOKE` 写入，只是改成保存成功后才出队。WorkSwarm 实测下一轮模型仍没收到说明，队列却已空。
追踪结果：上一轮的检查点提交（swarm `ContextCheckpointer._commit_bound`）先算好上下文状态，等待期间新一轮的 `BEFORE_INVOKE` 写入说明并保存，
提交随后把它先算好的旧状态写回会话；接着 ReAct 的 `_init_context` 按这份旧状态重载上下文，说明不见了。
旧代码在 `BEFORE_INVOKE` 里写得稍晚（先做了几次存储读写），恰好排在提交之后，所以平时能送达，靠的只是时序。

修复：

- 写入点改到内层 `ON_USER_MESSAGE`：ReAct 已为本轮加载好上下文（`ctx.context`），本轮输入还没写入。
  说明追加到这个上下文对象里，之后的模型请求就是从它组装的，宿主在此之前写回旧状态也冲不掉它。
- 说明按撤销单号带 id。写入时先看上下文里已有哪些 id（消息 metadata `revert_note_ids`），只追加还没有的；
  `save_contexts(session)` 成功后才从队列移除（`RevertStore.pending_notes` / `ack_notes` 替代 `take_notes`）。
- 写入、保存或出队任一步失败都以 `AbortError` 中止本轮，说明留在队列。外层 `BEFORE_INVOKE` 已成功，所以 `AFTER_INVOKE` 照常触发，
  会话不会停在"运行中"，人仍可撤销。
- 外层 `BEFORE_INVOKE` 不再写说明，只认领工作区、编轮号、开始首次扫描。

考虑过但没有采用的做法：

- 保留 `BEFORE_INVOKE`，只把出队挪到保存之后：试过，即第一版修复。单元测试通过，WorkSwarm 实测仍丢说明（根因二）。
- 在宿主侧给检查点提交加锁，避免旧状态写回：这是 swarm 的并发问题，影响面更大，不在本次范围；
  说明改为写进 ReAct 本轮的上下文对象后，不再受它影响。已列入遗留。
- 把说明塞进 `ON_USER_MESSAGE` 的 `parts`，与用户输入合成一条消息：拒绝。那样没法给说明带 id，也就没法判断"已写入"和去重。

## 回归证据与适用范围

候选：agent-core-undo 的 `feature/tool-undo` 分支，本次提交。swarm 侧不需改动。

单元测试（`tests/unit_tests/harness/revert/test_revert_results.py`）：

- `test_a_note_stays_queued_when_the_context_cannot_be_created_and_is_given_once`：新 agent 没有该会话的上下文，`create_context` 失败一次。
  故障轮抛错、没有调用模型、队列仍有 1 条、会话不在运行中；重试时模型收到说明，队列为空；再一轮，说明在历史里仍只有一条。
- `test_a_note_survives_a_late_write_of_the_session_context_state`：在 `_init_context` 前把会话上下文状态写回为本轮开始前的样子，
  模拟晚到的检查点提交。模型本轮仍收到说明，队列为空。这条测试在第一版修复上失败。
- `test_a_note_saved_but_not_taken_off_the_queue_is_not_added_twice`：说明已保存，出队失败。重试时按 id 认出说明已在上下文里，模型只收到一条。
- `test_a_note_added_before_a_failed_save_is_not_added_again`：保存失败，说明留在队列；重试时只写入一次。
- 修复前的代码上，这些测试都失败。变异检查新增 3 项（先出队后保存、不按 id 去重、仍在 `BEFORE_INVOKE` 写入），全部被发现；总计 31 项全部被发现。
  revert 测试 50 个、MCP 注解 2 个、DeepAgent rail 事件路由 3 个，共 55 个通过。

真实 WorkSwarm 链路（2026-12-08）。临时实例使用独立 home、独立端口、本地假模型。故障由临时实例的 `sitecustomize` 注入，
只在该实例、只对指定会话生效，触发一次后自动解除，每次触发写日志：

| 步骤 | 修复前（`sess_note_pre`） | 修复后（`sess_note_fix`） |
| --- | --- | --- |
| 撤销 | 看板撤销 #1：全部完成，`note-loss.txt` 已删，队列 1 条 | 同左 |
| 注入点 | 说明写入函数 `_append_notes` 里：取上下文返回空（视为内存里没有），随后 `create_context` 抛错 | 本轮唯一的 `create_context`（ReAct `_init_context`），在说明写入之前 |
| 故障轮 | 日志 `FAULT create_context session=sess_note_pre caller=_append_notes`；模型请求 0 次；队列：空 | 日志 `FAULT create_context`，调用链 `_init_context < _inner_invoke …`；`chat.error`；模型请求 0 次；队列仍 1 条 |
| 重试 | 主模型请求 7 条消息，撤销说明 0 条；队列：空 | 主模型请求含说明"- 第 1 轮 #1 bash: echo 修复后 > note-loss.txt — 已撤销：已删除 work/note-loss.txt"；保存后队列为空 |
| 再一轮 | — | 历史里说明只有 1 条（位于重试那条消息之前），没有作为新消息再插入 |

修复后的写入点里不调用 `create_context`（上下文就是 ReAct 刚建好的那个），所以修复后的故障注入在本轮 `_init_context` 的 `create_context`，
它同样发生在说明进入上下文之前。

## 防错模式与资料同步

- 先确认送达，再从队列删除；删除不能早于"已经写进对方会读的地方"。
- 写入点要选在消费方最后一次重载之后。宿主可能在轮开始前后写回会话状态，`BEFORE_INVOKE` 写进会话状态的东西不一定能活到模型调用。
- 已同步：设计 D-10、§5.2.1、§5.7.2、§5.8、数据表、§10；S_20 不变量 1、rail 事件表、数据表；`F_20261130_0350_tool-undo` 的实施演进。

## 遗留与后续

- swarm `ContextCheckpointer._commit_bound` 先计算上下文状态、等待后再写回，期间别人写进会话的上下文状态会被覆盖。
  撤销说明已不受影响，但同样时序下其他写入会话上下文状态的代码可能丢数据，需 swarm 评估。
- 没有新输入的续跑轮（确认后继续）不触发 `ON_USER_MESSAGE`，这种轮不写说明，说明等到下一条输入。
