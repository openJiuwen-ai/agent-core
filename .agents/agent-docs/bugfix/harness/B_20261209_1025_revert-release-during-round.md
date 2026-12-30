---
id: B_20261209_1025_revert-release-during-round
title: 轮还在运行时拒绝旧确认单会让出工作区锁
type: B
author: Song Haoran

modules:
  - openjiuwen/harness
files:
  - openjiuwen/harness/revert/manager.py
  - tests/unit_tests/harness/revert/test_revert_host.py
  - tests/unit_tests/harness/revert/test_revert_files.py
designs:
  - D-20261129-1937-tool-undo
design_note: null
---

# 轮运行中不再让出工作区锁 修复记录

本文用到的词：
- **工作区锁**：同一目录同一时间只有一个会话记录、可以撤销（S_20 不变量 10）。拿到锁的会话叫持锁会话。
- **释放**：宿主调用 `release_session(session_id)` 让出锁，之后别的会话的下一轮可以拿到它。

例子（2026-12-09 检视发现）：聊天 A 正在跑一轮，打开着一张之前生成、已经过期的撤销确认单。用户点确认，Core 拒绝（单已失效）；
WorkSwarm 的确认处理在 `finally` 里总会调用 `release_workspace`，进而 `release_session("A")`。

## 现象与影响

`release_session` 只在本会话撤销正在执行时拒绝，不看轮是否在运行，于是锁被放掉。A 的轮继续写文件、继续记录；
同目录的聊天 B 下一轮拿到锁，也开始记录。两个会话同时记录同一个目录，扫描互相把对方的改动算成自己的，撤销会删掉对方的文件。

## 根因与修复决策

锁的持有期是"本会话的轮在运行或撤销在执行"，但释放只检查了后一半。

修复：`release_session` 在本会话还有轮在运行（`_running[session_id]`）时也返回 `False`、不放锁。
轮结束后宿主照常释放（WorkSwarm 在 `round_ready` 事件里释放，该事件在轮计数清零之后才发），行为不变。

**没选的方案**：在 WorkSwarm 拒绝确认时不调用释放。确认刚取得锁的情形仍要释放，宿主很难分清锁是这次确认拿的还是轮拿的；
由 Core 判断更直接，其他宿主也一并受保护。WorkSwarm 不需要改动。

## 回归验证

- `tests/unit_tests/harness/revert/test_revert_host.py::test_a_release_while_the_round_runs_keeps_the_workspace`：
  A 的调用写完 `a.txt` 后等待，期间释放返回 `False`；B 的一轮照常运行但不记录；A 的轮结束后释放成功。去掉修复时该用例失败。
- `test_revert_files.py` 中"进程重启"用例原先用 `release_session` 模拟进程死亡后锁被系统收回，现改为直接释放锁文件，
  因为 `release_session` 在轮运行中会拒绝。
- 撤销测试目录（`tests/unit_tests/harness/revert/`）全部 299 个用例通过。
