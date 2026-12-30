---
id: B_20261209_0954_revert-other-session-calls
title: 共用工作区时另一个会话的文件被算进本次调用并被撤销删除
type: B
author: Song Haoran
author_email: song.haoran@h-partners.com

modules:
  - openjiuwen/harness
files:
  - openjiuwen/harness/revert/lock.py
  - openjiuwen/harness/revert/manager.py
  - openjiuwen/harness/revert/models.py
  - openjiuwen/harness/revert/planning.py
  - openjiuwen/harness/revert/reasons.py
  - tests/unit_tests/harness/revert/test_revert_other_sessions.py
designs:
  - D-20261129-1937-tool-undo
design_note: null
---

# 另一个会话的并发改动不再随本次调用撤销 修复记录

本文用到的词：
- **持锁会话**：先开始一轮、拿到工作区锁的会话，它的调用被记录、可以撤销。同一工作区里的其他会话照常运行，但不记录（S_20 不变量 10）。
- **扫描**：每次会写的调用前后各读一遍工作区，两次之差算作这次调用的改动。

例子（2026-12-09 WorkSwarm 实测）：聊天 A 和聊天 B 在同一个项目里。A 执行 `printf A > a.txt && sleep 7`；`a.txt` 写出后，B 新建 `b.txt`；
A 结束后 B 又新建 `c.txt`。

## 现象与影响

A 的这次调用（#1）列出 `a.txt`、`b.txt`，撤销单写"删除 a.txt、b.txt"，没有提示 `b.txt` 来自另一个聊天。确认后只剩 `c.txt`，页面显示「全部完成」。
另一个会话的文件被删掉，且不另存，找不回来。

## 根因与修复决策

工作区锁只决定谁记录，不拦另一个会话运行工具。B 的调用不记录，但照常写文件；A 的两次扫描之间多出的 `b.txt` 被算成 A 的改动。
设计 §9.2 把"调用执行期间别人的改动算进这次调用"列为已知限制，但两个会话都在本系统控制下，可以知道对方在运行。

修复：
- 没拿到锁的会话每次会写的调用（与记录时同样判断：会写的工具、声明不是只读）运行期间，在工作区锁上计数（`WorkspaceLock.other_call_started/ended`）。
  一轮结束时，被取消、没走到调用后回调的调用一并结束，不会一直挂着。
- 持锁会话的调用在第一次扫描前、调用后扫描结束时各取一次计数（运行中的个数、累计开始的个数）。开始时有别的调用在跑，或期间有新的开始，
  这次调用记为 `unattributed`，原因 `OTHER_SESSION_CALLS`（「执行期间同一工作区的另一个会话也在运行工具，这段时间的改动分不清归属，不会撤销」）。
- 这样的调用改动照常列出，但扫描看到的一切都不生成动作：工作区路径、依赖环境、按包清单生成的全局包命令、外部路径。
  直接选中时拒绝并给出原因；被更早的操作连带时同样不执行（例：更早有一次调用新建了 `a.txt`，选它会连带 #1，#1 什么都不做，`b.txt` 留下）。
  它自己的反向命令和后台进程不受扫描影响，照常撤销；只有这些时可以直接选中，结果为部分完成。
- 不重叠的调用照旧撤销。A 的轮结束、宿主释放工作区后，B 的下一轮拿到锁照常记录。

例子修复后：#1 列出 `a.txt`、`b.txt`，标为不可撤销并写明原因；两个文件都留下。验收要求"无法识别归属时拒绝不安全的动作并说明原因"，
扫描本身分不出 `a.txt` 与 `b.txt` 各属于谁，所以整次调用的扫描结果都不撤，而不是只撤 `a.txt`。

**没选的方案**：让另一个会话的会写调用等持锁会话的调用结束（串行化）。归属会精确，但 A 跑一条十分钟的构建时 B 的每次写文件都要等十分钟；
加超时则退回本方案。

**仍不覆盖**：别的进程里的会话（计数只在本进程内）、没有接入撤销的会话（WorkSwarm 的定时任务不接入撤销）、人和后台进程的改动，
仍算进当时正在执行的调用，与设计 §9.2 原有限制相同。

## 回归验证

`tests/unit_tests/harness/revert/test_revert_other_sessions.py`：
- 实测场景：A 写 `a.txt` 后等待、B 写 `b.txt`。#1 列出两个文件、不可撤销、原因正确，`plan_revert` 拒绝；之后不重叠的 #2 正常撤销；
  释放工作区后 B 的下一轮记录 `c.txt`；
- 被连带：选更早的 #1 连带重叠的 #2，#2 没有动作、阻塞原因为 `OTHER_SESSION_CALLS`，结果部分完成，`b.txt` 留下；
- B 的轮在调用中被取消后计数归零；`overlapped` 的两种情形。

去掉重叠判断时前两条失败（`b.txt` 被删）；去掉轮结束时的清理时取消用例失败。撤销测试目录（`tests/unit_tests/harness/revert/`）全部 298 个用例通过。
