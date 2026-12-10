---
id: B_20261208_1019_reverse-command-loses-directory
title: 模型给的反向命令丢失原工作目录，可能清错项目
type: B
author: Song Haoran
author_email: song.haoran@h-partners.com

modules:
  - openjiuwen/harness
files:
  - openjiuwen/harness/revert/models.py
  - openjiuwen/harness/revert/manager.py
  - tests/unit_tests/harness/revert/test_revert_reverse_command_dir.py
designs:
  - D-20261129-1937-tool-undo
design_note: null
---

# 模型给的反向命令丢失原工作目录，可能清错项目 修复记录

本文用到的词：
- **反向命令**：模型调用 bash 时在 `reverse_command` 里给出的撤销命令，撤销时由 core 代为执行。
- **agent 当前目录**：`get_cwd()`，bash 不带 `workdir` 时在这里执行，相对 `workdir` 也相对它解析。
  WorkSwarm 里它是 `chat-N/work`，而撤销扫描的工作区根是 `chat-N`。
- **执行目录**：一次调用实际执行的目录。

贯穿全文的例子：`chat-N` 充当项目目录 `project/`，下有 `inventory/`。测试程序 `local-cache` 按实际所在目录（`pwd -P`）选缓存文件，
缓存放在工作区外，所以工作区文件的恢复掩盖不了反向命令在哪执行；每次运行把 `pwd` 记进 `cwd-trace.jsonl`。事先给根目录的缓存写一个标记。
模型调用 `local-cache create`，`reverse_command` 为 `local-cache clear`：#2 带 `workdir=chat-N/inventory`，#3 带 `workdir=chat-N/gone`（撤销前删掉该目录），#4 不带 `workdir`。

## 现象与影响

- 实际（修复前）：三条反向命令都在 `chat-N` 执行，删掉了根目录原有的标记缓存；`inventory`、`work` 的缓存还在；`gone` 已不存在，命令照样在根目录执行。三次都显示"全部完成"。
- 预期：反向命令在原调用的执行目录执行；目录已不存在或记录不足以确定执行目录时不执行，说明原因。
- 影响：撤销可能清掉另一个项目（或项目根目录）的数据，还报告成功。

## 关联设计与当前契约

设计 D-04 规定"其他 shell 效果执行模型给的 `reverse_command`"，没有说在哪执行。S_20 的撤销动作一节只说命令"在 agent 的执行环境中直接调用"。
本次在 D-04、§5.8 各补一条，S_20 新增不变量 20，数据表加 `OperationRecord.cwd`。

## 根因与修复决策

根因：记录里没有调用的执行目录；`_run_command` 给每条 shell 撤销命令设 `workdir=<工作区根>`。
即使调用没带 `workdir`（在 agent 当前目录执行），撤销也换到了工作区根，在 WorkSwarm 里就是从 `chat-N/work` 换到了 `chat-N`。

修复：

- bash/code 调用记录时把执行目录存进 `OperationRecord.cwd`，解析方式与 shell 相同（`manager._call_cwd`）：绝对 `workdir` 原样；
  相对 `workdir` 相对 agent 当前目录；没有 `workdir` 时就是 agent 当前目录。
- 撤销时反向命令带 `workdir=<cwd>` 执行。目录已不存在时不执行，动作记 `FAILED`：
  `the directory the call ran in, <目录>, no longer exists, so its reverse command was not run`。
  `cwd` 为空（本字段出现之前的记录）时同样不执行：`the record does not say which directory the call ran in, …; run it by hand in that directory`。
- 撤销单上该动作的 `detail` 为 `given by the model; runs in <目录>`（目录未知时 `… the directory it ran in was not recorded`），人确认前就能看到在哪执行。
- 由全局包列表生成的命令与目录无关，仍在工作区根执行。

验收中发现并一并处理：bash 工具对相对 `workdir` 有两套语义。`invoke` 先按进程目录检查 `os.path.isdir(workdir)`，不是目录就报
`workdir does not exist` 而不执行；流式执行不做这个检查，直接相对 agent 当前目录解析。WorkSwarm 的进程目录是仓库目录，于是 `workdir="../inventory"`
被拒绝、命令没有执行，但记录按 agent 当前目录解析成 `chat-N/inventory`，撤销会在那里执行 `clear`，删掉这次调用从没碰过的缓存。
现在 `workdir` 按给出的样子不是目录时，`cwd` 记为空：这次调用在哪执行（甚至是否执行）无法确定，反向命令不执行并写明原因。

考虑过但没有采用：

- 目录不存在时退回工作区根执行：正是本缺陷的危险行为。
- 目录不存在时先建出来再执行：在空目录里执行清理命令没有意义，也可能误导结果。
- 修改 bash 工具统一两套语义：属于工具契约（S_05）的改动，影响面超出撤销；本次只保证撤销不在别处执行，见"遗留与后续"。

## 回归证据与适用范围

候选：agent-core-undo `feature/tool-undo` 的 8e3c00b27（修复）与 a9a50665f（测试）。swarm 无需改动。

单元测试（`tests/unit_tests/harness/revert/test_revert_reverse_command_dir.py`，`local-cache` 为测试内的同类脚本，缓存放在工作区外）：

- `test_a_reverse_command_runs_in_the_directory_its_call_ran_in`：绝对、相对（agent 当前目录为 `work/`，`workdir="../inventory"`）、省略（agent 当前目录为 `inventory/`）三种写法。
  确认单 `detail` 为 `given by the model; runs in …/inventory`；创建与清理两次 `pwd` 都是 `inventory/`；`inventory` 缓存被清；根目录标记逐字节不变。
- `test_the_call_directory_is_resolved_against_the_agent_directory_not_the_process_one`：相对路径按 agent 当前目录解析；按给出的样子不是目录时为 `None`。
- `test_a_reverse_command_whose_directory_is_gone_is_not_run`：目录删除后撤销，动作 `FAILED` 带原因，说明含原因，没有任何一次 `clear`，根标记不变，操作仍可再撤。
- `test_a_reverse_command_of_a_call_whose_relative_workdir_was_refused_is_not_run`：进程目录下没有 `../inventory`，bash 拒绝调用；撤销不执行，`inventory` 里别人留下的缓存不变。
- `test_a_reverse_command_of_an_older_record_without_its_directory_is_not_run`：把记录的 `cwd` 改为空，撤销不执行并说明原因。
- 修复前的代码上这些测试全部失败；变异检查新增 5 项（在工作区根执行、目录已删照样执行、目录未知退回工作区根、相对路径按进程目录解析、被拒的 `workdir` 当作执行目录），全部被发现。

真实 WorkSwarm 链路（2026-12-08，临时实例；`local-cache` 是测试程序，缓存与 `pwd` 记录在工作区外；看板为真实页面操作，`pwd` 与缓存由磁盘文件核实）：

| 步骤 | 修复前（core 3939f4d9a，会话 `f5pre-c3`，`chat-10`） | 修复后（最终代码，会话 `f5fin-c3`，`chat-8`；重启前的 `f5new-c3` 相同） |
| --- | --- | --- |
| 正向执行 `pwd` | `inventory`、`gone`、`work` | 同左 |
| 撤 #2 | 全部完成；`clear` 的 `pwd` 是 `chat-10`；根标记被删，`inventory` 缓存还在 | 确认单"runs in …/chat-8/inventory"；全部完成；`clear` 的 `pwd` 是 `chat-8/inventory`；`inventory` 缓存已清；根标记与原件 `cmp` 一致 |
| 撤 #3（`gone` 已删） | 全部完成；`clear` 在 `chat-10` 执行 | 部分完成；"失败 (the directory the call ran in, …/gone, no longer exists, so its reverse command was not run)"；没有新的 `clear`；根标记一致 |
| 撤 #4（无 `workdir`） | 全部完成；`clear` 在 `chat-10` 执行 | 确认单"runs in …/chat-8/work"；全部完成；`clear` 的 `pwd` 是 `chat-8/work`；`work` 缓存已清；根标记一致 |
| 下一轮发给模型的说明 | 三项"已撤销"，全部完成 | #2、#4 已撤销；#3"没有完成：执行 local-cache clear（the directory the call ran in, …/gone, no longer exists, …）" |
| 被拒的相对 `workdir`（会话 `f5fin-c3r`） | — | bash 返回 `workdir does not exist: ../inventory`；确认单"the directory it ran in was not recorded"；撤销"失败 (the record does not say which directory …)"；没有任何 `clear`，`inventory` 里事先放的缓存与原件一致 |

## 防错模式与资料同步

- 代为执行的命令必须在原来的执行环境里执行；环境确定不了就不执行，不能退回某个默认目录。
- 已同步：设计 D-04、§5.8、§10；S_20 不变量 20、撤销动作一节与数据表；`F_20261130_0350_tool-undo` 的实施演进。

## 遗留与后续

- bash 工具对相对 `workdir` 的两套语义（`invoke` 按进程目录检查、流式按 agent 当前目录执行）本身不一致，建议另行统一为按 agent 当前目录解析。
- 失败的 bash 调用仍保留反向命令（命令可能已执行了一部分），沿用原有行为。
