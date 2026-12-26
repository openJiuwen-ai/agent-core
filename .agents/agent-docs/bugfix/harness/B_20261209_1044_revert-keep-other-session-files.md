---
id: B_20261209_1044_revert-keep-other-session-files
title: 撤销父目录时仍会删掉另一个会话同时写入的文件
type: B
author: Song Haoran

modules:
  - openjiuwen/harness
files:
  - openjiuwen/harness/revert/manager.py
  - openjiuwen/harness/revert/planning.py
  - openjiuwen/harness/revert/reasons.py
  - tests/unit_tests/harness/revert/test_revert_other_sessions.py
designs:
  - D-20261129-1937-tool-undo
design_note: null
---

# 撤销更早的调用时保住重叠期间出现的路径 修复记录

本文用到的词：
- **重叠调用**：持锁会话的一次调用运行期间，同一工作区的另一个会话也在运行会写的工具。这次调用记为 `unattributed`，
  它的扫描看到的改动分不清归属，自己不撤销（`B_20261209_0954_revert-other-session-calls`）。
- **统一规则**：调用创建的目录撤销时整个删除，里面后来多出的文件只在撤销单上提示（S_20 不变量 7、15）。

例子（2026-12-09 检视发现）：聊天 A 和聊天 B 在同一个项目里。A 的 #1 执行 `mkdir reports`；A 的 #2 写 `reports/a.txt` 并等待，
期间 B 写 `reports/b.txt`。#2 是重叠调用。

## 现象与影响

撤销 #1 时，#2 被连带但什么都不做；#1 按统一规则删除 `reports`，撤销单只把 `reports/a.txt`、`reports/b.txt` 标为之后的改动。
确认后两个文件都被删掉，`b.txt` 属于另一个聊天且不另存，找不回来。上一个修复只保证重叠调用自己不撤，没有拦住更早调用的动作。

同样的情况也出现在写回：#1 改过 `a.txt`，重叠的 #2 又改了它（可能是 B 改的），撤销 #1 把 `a.txt` 写回 #1 之前的内容，B 的改动丢失。

## 根因与修复决策

统一规则假设目录里后来多出的东西都是人放的，可以提示后覆盖。重叠调用看到的东西可能属于另一个会话，提示也无从判断。

修复（`planning.protected`）：
- 收集本会话所有重叠调用看到、现在仍在的对象（路径、环境、外部路径）。
- 撤销某次调用时，它的删除、写回、删除环境、恢复环境、写回外部路径动作，目标处或目标下面有更晚的重叠调用看到的对象时，该动作不执行。
  原因 `OTHER_SESSION_INSIDE`（「reports 保持不动：另一个会话同时在本工作区运行工具期间，这里发生的改动可能属于那个会话」）列在清单和撤销单上，
  结果部分完成。其余动作照常：例子里 #1 若还建了 `one.txt`，照样删除。
- 操作没有别的可撤部分时，直接选中被拒绝并给出这条原因（例子里只 `mkdir` 的 #1）。
- 更早的重叠调用不影响：撤销 #1 恢复的是 #1 开始时的状态，其中已含更早重叠期间的改动。
- 这些路径不在了（例如人确认归属后删掉了 `a.txt`、`b.txt`），再撤销 #1 照常删除 `reports`；之后放进去、不是重叠期间出现的文件仍按统一规则提示后删除。
  这只适用于 #1 之前被拒、没有撤销过的情形。#1 若还建了 `one.txt`、已经部分撤销过，它记为部分撤销（`reverted_partly`），与其他留下了阻塞的撤销一样不能再撤，
  `reports` 由人处理。没有改成可重试：那样要让这类动作像失败动作一样挂着，而清单无法说明它要等什么条件才能执行。

例子修复后：#1 列出原因、`revert` 为空时不可选；`reports`、`a.txt`、`b.txt` 都留下。

恢复环境按整个环境判断：重叠期间同一环境里有包变化时，更早调用对这个环境的恢复整个不执行，即使改的是不同的包。
这偏保守，但 conda、pnpm 等按整体恢复的环境必须如此，逐包判断还要在规划时区分环境类型。

**没选的方案**：只删除目录里属于本会话的文件、保留其余。需要逐个文件判断归属，而扫描正是分不出 `a.txt` 和 `b.txt` 谁写的；
整个目标留下更简单，也与重叠调用自己不撤的处理一致。

## 回归验证

`tests/unit_tests/harness/revert/test_revert_other_sessions.py`：
- 例子：#1 `mkdir reports && printf 1 > one.txt`。清单里 #1 可选、原因只有 `OTHER_SESSION_INSIDE`、`revert` 只剩删除 `one.txt`；
  撤销单只有这一个动作，结果部分完成，`reports` 下两个文件都留下，#1 之后标为部分撤销、不可再选；
- 只 `mkdir reports` 的 #1 直接选中被拒绝；删掉 `a.txt`、`b.txt` 并放入 `note.txt` 后，撤销 #1 删除 `reports`，`note.txt` 标为之后的改动；
- 连带用例改为 #1 还写了 `one.txt`：`a.txt` 被重叠的 #2 重写过，不写回，`one.txt` 照常删除。

用修复前的代码运行，三个用例都失败（`reports` 或 `a.txt` 被撤销）。撤销测试目录（`tests/unit_tests/harness/revert/`）全部 318 个用例通过。
