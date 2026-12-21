---
id: B_20261208_1018_unified-cron-add-not-revertible
title: 相同的定时任务，可否撤销取决于模型用了哪个工具入口
type: B
author: Song Haoran
author_email: song.haoran@h-partners.com

modules:
  - openjiuwen/harness
files:
  - openjiuwen/harness/revert/effects.py
  - openjiuwen/harness/revert/manager.py
  - tests/unit_tests/harness/revert/test_revert_cron.py
designs:
  - D-20261129-1937-tool-undo
design_note: null
---

# 相同的定时任务，可否撤销取决于模型用了哪个工具入口 修复记录

本文用到的词：
- **旧入口**：每个动作一个工具，`cron_create_job`、`cron_list_jobs`、`cron_delete_job` 等。
- **统一入口**：一个 `cron` 工具，用参数 `action` 选动作（`status`、`list`、`runs`、`add`、`update`、`remove`、`run`、`wake`）。
- **声明表**：`effects.DeclarationTable`，记每个工具怎样影响工作区外、怎样撤销。没登记的非 shell 工具一律按"在工作区外、撤不了"处理。

贯穿全文的例子：同一会话里，第 1 轮用 `cron_create_job`、第 2 轮用 `cron(action="add")` 建两个时间和内容相同的禁用提醒，
第 3 轮执行 `cron(action="list", includeDisabled=true)`。

## 现象与影响

- 实际（修复前）：两个任务都落库，但只有 #1 可撤。#2（add）和 #3（list）在看板和模型清单里都是
  "cannot be reverted: it acts outside the workspace in a way that cannot be reverted"，复选框禁用。
- 预期：#1、#2 都可撤，#2 的撤销单删除它自己建的任务；只读的 list 不出现在清单里；统一入口的其他 action 按各自的语义判断。
- 影响：模型改用统一入口后，它建的任务人无法从看板撤掉；只读查询还会把清单塞满"撤不了"的项。

## 关联设计与当前契约

设计 D-04 规定撤销方式按对象种类和声明表决定。声明表只登记了旧入口的 `cron_create_job`，统一入口没有登记，落到默认的"撤不了"。
本次在 D-04 补一条"统一入口的工具按参数逐项声明"，S_20 新增不变量 19，不变量 2 补上"只读调用不记录"。

## 根因与修复决策

根因：声明表以工具名为单位，`cron` 一个名字对应八种语义不同的动作，无法用一条声明描述，于是没有登记。

修复：

- `DeclarationTable.for_call` 遇到 `cron`（宿主没有为它登记声明时）按 `action` 查 `effects._CRON_ACTIONS`：

  | action | 声明 | 依据 |
  | --- | --- | --- |
  | `status`、`list`、`runs` | 只读，`CallDeclaration.tracked=False`，不扫描、不进清单 | 只读状态、任务或运行记录；旧入口的 `cron_list_jobs`、`cron_get_job` 同样不记录 |
  | `add` | 可撤：调用 `cron(action="remove", jobId=<结果的 id>)`，回执检查同 `cron_create_job`（见 `B_20261208_1017_cron-delete-unconfirmed-reported-done`） | 与 `cron_create_job` 相同 |
  | `update` | 不可撤：之前的设置没有记录 | 没有改前的任务快照 |
  | `remove` | 不可撤：删除的任务无法恢复 | 删除前没有保存任务；旧入口 `cron_delete_job` 同样不可撤 |
  | `run` | 不可撤：已启动的运行无法收回 | 对外效果 |
  | `wake` | 不可撤：已发进会话的消息无法收回 | 对外效果 |
  | 其他 | 不可撤，原因写出该 action | 不认识的动作不猜 |

- `RevertManager.before_tool` 遇到 `tracked=False` 的调用直接返回，不扫描也不建记录。

考虑过但没有采用：

- 把统一入口整体声明为可撤：`remove`、`run`、`wake` 的效果撤不回，列成可撤会误导。
- 给 `update` 记录改前快照以便撤销：需要先读任务、再写回，属于新能力，不在本次缺陷范围内；先如实标为不可撤。

## 回归证据与适用范围

候选：agent-core-undo `feature/tool-undo` 的 8e3c00b27（修复）与 a9a50665f（测试）。swarm 无需改动统一入口。

单元测试（`tests/unit_tests/harness/revert/test_revert_cron.py`）：

- `test_a_job_added_through_the_unified_tool_is_reverted_like_a_legacy_one`：例子原样，另加一次 `status`。清单只有 #2（`cron`）、#1（`cron_create_job`），都可撤；
  存储里只有两条记录；模型清单没有 #3、没有 `"action": "list"`。只撤 #2：动作参数为 `{"action": "remove", "jobId": <统一入口的 id>}`，只删这一条；再撤 #1，任务清空。
- `test_the_unified_cron_tool_is_declared_by_its_action`：逐项核对上表；宿主为 `cron` 登记的声明优先。
- `test_a_cron_change_that_cannot_be_reverted_is_refused_with_its_reason`：`remove` 不可撤，按编号撤销返回 `cannot be brought back`。
- 修复前的代码上这些测试全部失败（#2 编号成了 #4，`list`、`status` 各占一个编号）；变异检查新增 3 项（统一入口当一个工具、只读调用照样记录、add 不带回执检查），全部被发现。

真实 WorkSwarm 链路（2026-12-08，临时实例，本地假模型按脚本发出调用；看板是真实页面操作，模型清单是下一轮模型真实调用 `list_revertible_operations` 的结果，任务存储直接读文件）：

| 步骤 | 修复前（core 3939f4d9a，会话 `f5pre-c2`） | 修复后（最终代码，会话 `f5fin-c2`；重启前的 `f5new-c2` 相同） |
| --- | --- | --- |
| 建任务 | 旧入口 `c81a0968…`、统一入口 `ee34e492…`，都落库 | 旧入口 `4106c105…`、统一入口 `6ab48108…`，都落库 |
| 看板 | #1 可选；#2、#3 禁用，"it acts outside the workspace…" | 只有 #2（调用 cron 工具）、#1（调用 cron_create_job 工具），都可选 |
| 模型清单 | #2、#3 `cannot be reverted` | `#2 cron: {"action": "add", …} — revertible: call cron`；`#1 cron_create_job: … — revertible: call cron_delete_job`；第 3 轮没有操作 |
| 看板只撤 #2 | 不可选 | 确认单动作 `{"action": "remove", "jobId": "6ab48108…"}`；全部完成；任务存储只剩 `4106c105…` |
| 看板再撤 #1 | — | 动作 `{"job_id": "4106c105…"}`；全部完成；任务存储里两条都没有了 |

## 防错模式与资料同步

- 一个工具名背后有多种动作时，按动作声明，不能只看工具名；不认识的动作按撤不了处理并写出动作名。
- 已同步：设计 D-04、§10；S_20 不变量 2、19；`F_20261130_0350_tool-undo` 的实施演进。

## 遗留与后续

- `update` 目前不可撤。需要时可以在调用前读出任务设置、撤销时写回，另行设计。
