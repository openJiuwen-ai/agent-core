---
id: B_20261208_0910_outside-file-unread-after-call-unlisted
title: 工作区外新建的文件调用后读不回，操作从撤销清单消失
type: B
author: Song Haoran
author_email: song.haoran@h-partners.com

modules:
  - openjiuwen/harness
files:
  - openjiuwen/harness/revert/models.py
  - openjiuwen/harness/revert/external.py
  - openjiuwen/harness/revert/manager.py
  - openjiuwen/harness/revert/planning.py
  - tests/unit_tests/harness/revert/test_revert_capture_and_permissions.py
designs:
  - D-20261129-1937-tool-undo
design_note: null
---

# 工作区外新建的文件调用后读不回，操作从撤销清单消失 修复记录

本文用到的词：
- **外部路径**：调用会写的、工作区以外的路径。文件工具给出的绝对路径自动算在内，bash 用 `external_paths` 声明。
  调用前备份一次（`PathBackup.before`），调用后再记录一次（`after`），撤销时据此写回或删除。
- **采集上限**：`RevertManager(file_size_cap=…)`，一次记录最多读这么多字节，超过就不记录。

贯穿全文的例子：工作区旁边有目录 `outside/`，采集上限设为 32 字节。#1 用 `write_file` 新建 `outside/a.txt`，写入 32 个字符；
#2 用 `write_file` 新建 `outside/b.txt`，写入 33 个字符。两个文件事先都不存在，内容不带换行。

## 现象与影响

- 实际：#2 写入成功，但看板和 `list_revertible_operations` 都只列 #1，看板第 3 轮显示"这一轮没有改动"。
  存储里 #2 是 `succeeded`，`changes` 和 `external_backups` 都为空。按编号撤销 #2 返回 `there is no operation #2`。
- 预期：#2 照常列出，带着目标路径、工具成功的事实和调用后采集失败的原因；它不可撤销（看板上禁选），按编号撤销返回同一原因，`b.txt` 留在磁盘上。#1 照常可撤。
- 影响：人和模型都看不到 #2 在工作区外写过文件，以为那一轮什么都没改。

## 关联设计与当前契约

设计 D-04 规定外部路径"写回调用前备份"，没有撤销方式的调用"进清单但灰显并写明原因"。设计和 S_20 都没有写调用后记录失败时怎么办。
本次在 D-04 与 §5.8 各补一条，S_20 新增不变量 16。

## 根因与修复决策

根因：`external.record_after` 在调用后记录失败时原样返回备份（`after=None`、`after_taken=False`），失败原因丢了。
`_observe_after` 只在 `before != after` 时记一条 `EXTERNAL` 改动，也只保留 `error` 非空或前后不同的备份。
#2 调用前不存在（`before=None`），调用后没记录下来（`after=None`），两者相等，于是既没有改动也没有备份，`planning.listed` 不再列出它。

修复：

- `PathBackup.after_error` 记下调用后记录失败的原因（例子里是 `larger than 32 bytes`）。备份留在记录里，照记一条 `EXTERNAL` 改动。
- `planning.blockers` 给出原因：`the call created <路径>, but its state after the call could not be recorded (larger than 32 bytes),
  so it cannot be checked or put back safely; it is left as it is`（调用前已存在时把 `created` 换成 `wrote`）。
  操作照常列出，`revertible=false`；直接按编号撤销被拒绝，返回同一原因。
- 撤销单不给它 `EXTERNAL` 动作，清单摘要也不写 `put back`。它被别的操作连带时，该路径原样保留，操作记部分撤销（S_20 不变量 15）。

考虑过但没有采用：

- 调用后记录不受上限限制（只算哈希、不存内容）：#2 会变成可撤，和需求方给出的预期不符；上限也在限制读大文件的时间。
- 照样提供写回动作：调用后的状态不知道，就判断不了之后有没有人改过，写回可能覆盖别人的改动。

## 回归证据与适用范围

候选：agent-core-undo `feature/tool-undo` 的 59769456d（修复）与 3b6f776b3（测试）。swarm 只改了看板标题（见 swarm 的 F 文档）。

单元测试（`tests/unit_tests/harness/revert/test_revert_capture_and_permissions.py`）：

- `test_an_outside_file_over_the_cap_after_the_call_is_listed_and_not_reverted`：例子原样。两次调用都列出；#2 为 `succeeded`、不可撤，
  原因含 `the call created …/b.txt` 和 `larger than 32 bytes`；记录里 `after_error` 是该原因，改动有一条 `EXTERNAL`；
  模型工具的文本含 `#2 write_file: …/b.txt — cannot be reverted: <原因>`；按编号撤销 #2 被拒绝、原因相同；撤销 #1 后 `a.txt` 删除、`b.txt` 内容不变。
- `test_an_outside_path_unread_after_a_call_taken_along_is_left_as_it_is`：#1 写入 32 字节，#2 用 bash 改成 33 字节。只选 #1 时 #2 被连带：
  没有动作，原因列在 blockers，`b.txt` 保留，整单 `PARTIAL`。
- `test_an_outside_file_under_the_cap_is_still_put_back`：对照，上限 33 字节时照常撤销。
- 修复前的代码上前两条失败，对照通过。变异检查新增 5 项（读不回时丢掉备份、不记改动、不留备份、不算阻碍、照样写回），全部被发现。

真实 WorkSwarm 链路（2026-12-08）。临时实例使用独立 home、端口和本地假模型。32 字节上限只对测试会话生效：
临时实例的 `sitecustomize` 在给该会话构造 `RevertManager` 时传入 `file_size_cap=32`，别的会话不受影响。

| 步骤 | 修复前（core 426a5404c，swarm 5309c63cd，会话 `sess_cap_pre1`） | 修复后（core 3b6f776b3，swarm a3cce9b32，会话 `sess_cap_new1`） |
| --- | --- | --- |
| 写入 | `Created …/a.txt (32 bytes written)`、`Created …/b.txt (33 bytes written)`；`stat` 为 32、33 字节 | 同左 |
| 接口清单 | 只有 #1，第 3 轮没有操作 | #1 可撤；#2 `succeeded`、`revertible=false`，reason 为上面的原因 |
| 存储 | #2 `changes=[]`、`external_backups=[]` | #2 有一条 `EXTERNAL` 改动；备份 `before=null`、`after_error="larger than 32 bytes"` |
| 看板 | 只有 #1；第 3 轮"这一轮没有改动" | `#2 变更 …/b.txt 不可撤销`，复选框禁用，"原因：<同上>"；#1 可勾选 |
| 模型清单 | 只有 #1 | `#2 write_file: …/b.txt — cannot be reverted: <同上>` |
| 按编号撤销 #2 | `there is no operation #2` | `#2 cannot be reverted: <同上>`，与看板一致；`b.txt` 不变 |
| 看板只撤 #1 | — | 全部完成；`a.txt` 已删，`b.txt` 33 字节，sha256 与写入后相同 |

## 防错模式与资料同步

- "没记录下来"不等于"没有变化"。记录失败时要留下失败本身和原因，不能用空值代替。
- 已同步：设计 D-04、§5.8、§10；S_20 不变量 16 与数据表；`F_20261130_0350_tool-undo` 的实施演进；swarm 的 `F_20261130_1549_tool-undo-drawer`。

## 遗留与后续

- 原因文本由 core 用英文生成，中文看板照原文显示，与其他不可撤原因一致。
- 外部路径的撤销动作在中文界面写作"写回外部路径"；调用前不存在的文件实际做的是删除。
