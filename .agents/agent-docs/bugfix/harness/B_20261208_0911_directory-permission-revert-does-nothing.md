---
id: B_20261208_0911_directory-permission-revert-does-nothing
title: 只改了已有目录的权限，撤销报告成功但权限没有恢复
type: B
author: Song Haoran
author_email: song.haoran@h-partners.com

modules:
  - openjiuwen/harness
files:
  - openjiuwen/harness/revert/models.py
  - openjiuwen/harness/revert/planning.py
  - openjiuwen/harness/revert/workspace.py
  - openjiuwen/harness/revert/manager.py
  - tests/unit_tests/harness/revert/test_revert_capture_and_permissions.py
designs:
  - D-20261129-1937-tool-undo
design_note: null
---

# 只改了已有目录的权限，撤销报告成功但权限没有恢复 修复记录

本文用到的词：
- **扫描条目**：调用前后各扫描一次工作区，每个路径记一个条目。目录条目只比较种类和权限位，所以目录的变化只可能是权限变了、被删了或换成了别的东西。
- **动作**：撤销单里对一个对象做的一件事，例如"删除 X"。执行后每个动作有一个结果。

贯穿全文的例子：工作区里预先有 `work/archive/`，权限 0755；里面有 `ledger.txt`，权限 0640，内容已知。#1 用 bash 执行 `chmod 0700 archive`。

## 现象与影响

- 实际：扫描记下了 `work/archive` 从 0755 变成 0700，但撤销单是零个动作、零个阻碍原因。执行返回 `completed`，看板显示"全部完成 / #1 bash: 已撤销"，
  模型收到"已撤销：无需动作"，`stat` 仍是 0700。
- 预期：撤销单列出"恢复 work/archive/ 权限：0700 → 0755"。执行时只改目录本身，`ledger.txt` 的内容和权限不变；
  读回是 0755 才记已撤销。恢复失败时，接口、看板和给模型的说明都写明原因。
- 影响：权限没有恢复，人和模型却都以为恢复了。

## 关联设计与当前契约

设计 D-04 规定工作区路径"写回改前内容；改前不存在则删除"，没有覆盖"目录还在、只改了权限"。S_20 的动作顺序里只有 `WRITE`/`DELETE`。
本次在 D-04 与 §5.8 各补一条，S_20 新增不变量 17，动作顺序加入 `MODE`。

## 根因与修复决策

根因：`_actions` 只给路径改动生成两种动作：改前不存在的生成 `DELETE`，改前不是目录或目录被删的生成 `WRITE`。
改前改后都是目录（只有权限不同）时什么都不生成。这个操作既没有动作也没有 blocker，`apply_revert` 就把它算作已撤销。

修复：

- 新动作 `ActionKind.MODE`：改前改后都是目录、权限位不同时生成，`detail` 写"现在 → 恢复后"，例子里是 `0700 → 0755`。
  清单摘要写 `restore the permissions of work/archive: 0700 → 0755`。
- 执行：`WorkspaceSnapshot.set_mode` 只对目录本身 `chmod`，再 `lstat` 读回。读回与调用前一致才记 `REVERTED`；否则记 `FAILED`，
  原因是 `chmod failed: <系统给的原因>` 或 `its permissions read 0700 after chmod, not 0755`。
  `MODE` 排在同一操作的写回和删除之后，免得先把目录改回只读、再往里写文件时失败。
- 之后又被人改过权限的目录，按 S_20 不变量 7 默认保留，确认时勾选才覆盖。
  （已被 2026-12-08 的统一撤销逻辑取代：人为改动只标注，撤销照样恢复调用前的权限，`include_changed` 已删除；见 S_20 不变量 7。）
- 给模型的说明写"已恢复 work/archive/ 权限：0700 → 0755"；失败时写"没有完成：恢复 work/archive/ 权限：0700 → 0755（chmod failed: Operation not permitted）"。
- swarm 看板（jiuwenswarm-undo de5f25594）：确认单和结果弹窗用同样的句式，失败时写"…，失败 (原因)"。

考虑过但没有采用：

- 复用 `WRITE` 写回整个目录条目：`apply` 对已存在的目录只做 `mkdir`，不改权限；"写回 archive"也让人以为会动里面的文件。
- 递归恢复权限：调用只改了目录本身。里面条目的权限要是也变了，各自是一条改动，按各自的动作处理。

## 回归证据与适用范围

候选：agent-core-undo `feature/tool-undo` 的 59769456d（修复）与 3b6f776b3（测试）；jiuwenswarm-undo 同名分支的 de5f25594（看板）与 a3cce9b32（前端测试）。

单元测试（`tests/unit_tests/harness/revert/test_revert_capture_and_permissions.py`）：

- `test_a_directory_that_only_got_other_permissions_gets_them_back`：例子原样。清单摘要如上；撤销单唯一的动作是 `MODE archive 0700 → 0755`，没有 blocker；
  执行后目录为 0755，`ledger.txt` 内容不变、仍为 0640；整单 `COMPLETED`；说明含"已恢复 archive/ 权限：0700 → 0755"、不含"无需动作"；下一轮模型收到同样的说明。
- `test_a_permission_restore_that_does_not_take_is_reported_as_failed`，两种情况：`chmod` 抛 `PermissionError`；`chmod` 不报错但权限没变。
  动作记 `FAILED`，原因分别是 `chmod failed: Operation not permitted` 和 `its permissions read 0700 after chmod, not 0755`；
  操作没有标成已撤销，整单 `PARTIAL`，发 `REVERT_PARTIAL`；说明写"没有完成：恢复 archive/ 权限：0700 → 0755（原因）"；操作之后仍可再撤。
- `test_permissions_the_person_changed_again_are_kept_unless_included`：人之后改成 0750，默认 `KEPT`；勾选覆盖后改回 0755。
  （这项测试已随统一撤销逻辑删除，由 `test_revert_later_changes.py` 的 `test_a_file_and_permissions_someone_changed_are_put_back_and_named` 取代：标注 `changed` 并恢复为 0755；`KEPT` 结果已删除。）
- 修复前的代码上这 4 条都失败。变异检查新增 5 项（不生成动作、不读回核对、失败算完成、之后改过的照样覆盖、清单不写），全部被发现；连同问题一，总计 41 项全部被发现。
  revert 测试 57 个、DeepAgent rail 事件路由 3 个，共 60 个通过。
- swarm：`npm run test:tool-revert` 16 个通过，新增 4 个（确认单、成功结果、失败结果、问题一的禁选行），它们在修复前的前端上都失败；
  `npm run test:i18n-locales` 与 `npm run build` 通过。

真实 WorkSwarm 链路（2026-12-08，临时实例同问题一）。失败场景不改代码：调用之后给目录加 macOS 的不可变标志 `chflags uchg`，属主也改不了它的权限。

| 步骤 | 修复前（`sess_mode_pre1`） | 修复后（`sess_mode_new1`） | 修复后，恢复失败（`sess_mode_new2`） |
| --- | --- | --- | --- |
| 调用前后 `stat` | 0755 → 0700；`ledger.txt` 0640 | 同左 | 同左；调用后加 `uchg` |
| 看板确认单 | "#1 bash: chmod 0700 archive / 已选"，没有任何动作 | "· 恢复 work/archive/ 权限：0700 → 0755" | 同中 |
| 接口回执 | `completed`，0 个动作 | `completed`；动作 `mode work/archive 0700 → 0755`，结果 `reverted` | `partial`；动作结果 `failed`，message `chmod failed: Operation not permitted` |
| 看板结果 | 全部完成 / #1 bash: 已撤销 | 全部完成 / 已恢复 work/archive/ 权限：0700 → 0755 | 部分完成 / #1 bash: 未完全撤销 / 恢复 work/archive/ 权限：0700 → 0755，失败 (chmod failed: Operation not permitted) |
| 下一轮发给模型 | "— 已撤销：无需动作" | "— 已撤销：已恢复 work/archive/ 权限：0700 → 0755" | "— 未完全撤销：没有完成：恢复 work/archive/ 权限：0700 → 0755（chmod failed: Operation not permitted）"，整体结果：部分完成 |
| 撤销后 `stat` | 0700 | 0755；`ledger.txt` 0640，sha256 不变 | 0700，#1 仍可勾选；去掉标志后在看板再撤一次：全部完成，0755 |

## 防错模式与资料同步

- 扫描会记成改动的每一种变化，都要有对应的撤销动作或阻碍原因。没有动作也没有原因的操作不能算作已撤销。
- 动作执行后读回实际状态，对上了才记完成。
- 已同步：设计 D-04、§5.8、§10；S_20 不变量 17、动作顺序；`F_20261130_0350_tool-undo` 的实施演进；swarm 的 `F_20261130_1549_tool-undo-drawer`。

## 遗留与后续

- 被删除的目录在撤销时由 `apply` 用 `mkdir` 新建，权限是缺省值（例如原来 0700，写回后是 0755），结果仍记成功。属于同一类问题，但不在本次报告范围，未修。
- 目录被换成文件或链接（且原目录为空）时，同样既没有动作也没有阻碍原因。
