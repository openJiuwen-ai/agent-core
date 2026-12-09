---
id: B_20261208_0220_revert-result-counts-kept-parts-done
title: 撤销结果把留下的部分算作完成
type: B
author: Song Haoran
author_email: song.haoran@h-partners.com

modules:
  - openjiuwen/harness
files:
  - openjiuwen/harness/revert/workspace.py
  - openjiuwen/harness/revert/planning.py
  - openjiuwen/harness/revert/models.py
  - openjiuwen/harness/revert/manager.py
  - tests/unit_tests/harness/revert/test_revert_results.py
  - tests/unit_tests/harness/revert/test_revert_files.py
designs:
  - D-20261129-1937-tool-undo
design_note: null
---

# 撤销结果把留下的部分算作完成 修复记录

本文用到的词：
- **动作**：撤销单里对一个对象做的一件事，如"删除 reports"。执行后每个动作有一个结果（`EffectOutcome`）。
- **部分撤销**：操作已撤销，但留下了一部分：保留的路径，或撤不回、仍然有效的效果。记在 `PlannedOperation.partial`。
- **连带**：人只选了 #1，撤销单却因为之后的 #2 改过同一对象而把 #2 一起撤掉。

本记录有两个例子，对应需求方报告的两个场景。

例子一（非空目录）：#1 在一次 bash 调用里新建 `reports/` 和 `reports/report.csv`。之后人自己在 `reports/` 里放了 `personal.txt`。人撤销 #1。

例子二（撤不回的外部效果）：`status.txt` 原为 `pending`。#1 把它改成 `packing`；#2 在一次 bash 调用里把它改成 `shipped`，
并向工作区外的接收端发了一条发货通知，调用声明 `side_effect="irreversible"`。人只勾选 #1。

## 现象与影响

- 例子一，实际：`report.csv` 被删，`reports/` 和 `personal.txt` 都保留（内容不变）。但目录的删除动作记成 `reverted`，看板显示
  "全部完成 / 删除 work/reports: 已完成"，下一轮模型收到"已撤销：删除 work/reports；删除 work/reports/report.csv"。
- 例子一，预期：目录动作写明"已保留，目录非空"，整单不是"全部完成"。目录里只剩调用自己的文件时，目录照常删除。
- 例子二，实际：撤销单连带 #2，`status.txt` 回到 `pending`，通知仍然有效。结果却显示"全部完成"、"#2 已撤销"，
  模型收到的说明写"已撤销的操作留下的效果已不存在"。撤不回的原因只在接口的 `blockers` 字段里。
- 例子二，预期：确认前写明 #2 为什么被连带、外部通知撤不回；执行后 #1 已撤销、#2 部分撤销、整单部分完成，人和模型都知道通知仍然有效。
- 影响：看板和模型都以为东西已经撤干净，实际还留着人的文件或已发出的通知；模型可能据此做出错误判断，例如以为发货通知已撤回。

需求方在 WorkSwarm 上复现；本记录在修复前的版本上用同样步骤复现过一次（见"回归证据"）。

## 关联设计与当前契约

设计 `D-20261129-1937-tool-undo` §5.8 只规定了"单项失败 → 部分完成"，没有覆盖"没失败、但留下了东西"的情况；D-04 要求撤不了的部分灰显、写明原因，
但被连带进来的操作只在 `blockers` 里写原因，确认单和结果都不显眼。本次补充 §5.8，契约 S_20 新增不变量 15，不变量 6 补充连带原因的字段。

## 根因与修复决策

根因：

- 例子一：`WorkspaceSnapshot._remove` 删除非空目录时 `rmdir` 失败，代码把这种情况当成"不算失败"直接返回，
  没有任何记录；`_revert_operation` 只看失败列表，于是这个动作被记为 `REVERTED`。
- 例子二：`apply_revert` 只要一个操作没有 `FAILED`、`CANCELLED` 的动作就算已撤销，整单是否完成也只看这一点；
  `blockers` 列出的部分（撤不回的外部效果）不影响结果。确认单只说"连带：它之后改了相同的东西"，不说哪个对象、因为谁。

修复：

- 新结果 `EffectOutcome.NOT_EMPTY`：调用创建的目录里还有别的东西时保留，动作记 `NOT_EMPTY`，不再记 `REVERTED`。
- 操作已撤销但有 blockers，或有动作记 `KEPT`、`NOT_EMPTY` 时，`PlannedOperation.partial` 为真，记录的 `reverted_partly` 为真。
  整单只有在每个操作都已撤销且都不是部分撤销时才是 `COMPLETED`（发 `REVERT_APPLIED`），否则 `PARTIAL`（发 `REVERT_PARTIAL`）。
- 撤销单给被连带的操作填 `pulled_by`（撤销单里比它早、和它改过相同对象的第一项）、`shared`（两者都改过的对象）、
  `irreversible`（在工作区外有撤不回的效果）。
- 给模型的说明重写：每个操作写状态（已撤销 / 部分撤销 / 未完全撤销），被连带的写"连带：它在 #1 之后也改了 status.txt"；
  逐项写"已删除 X""已保留 X（目录非空：…）""仍然有效、撤不回：它在工作区外的效果（原因）"；末行写"整体结果：全部完成 / 部分完成"。
- swarm 看板（`jiuwenswarm-undo` 同分支）：确认单给每项标"已选"或"连带"，连带项写原因，撤不回的写"确认后仍然有效"；
  结果弹窗用"已删除 X"写做完的动作，用"删除 X：没有执行，已保留，目录非空（…）"写没做的动作，部分撤销的操作写"仍然有效、撤不回：…"；
  清单中部分撤销的操作标"已被 #N 部分撤销"。

考虑过但没有采用的做法：

- 把非空目录记为 `FAILED`：拒绝。保留目录是正确行为，不是失败；记失败会让同对象的更早操作被跳过（S_20 不变量 8）。
- 不连带有撤不回效果的操作：拒绝。#2 改过 `status.txt`，不连带就无法把文件恢复到 #1 之前；本次只让结果如实说明。

## 回归证据与适用范围

候选：agent-core-undo 与 jiuwenswarm-undo 的 `feature/tool-undo` 分支，本次提交。

单元测试（`tests/unit_tests/harness/revert/test_revert_results.py`）：

- `test_a_created_directory_holding_someone_elses_file_is_kept_and_reported`：例子一。`report.csv` 为 `REVERTED`、`reports` 为 `NOT_EMPTY`；
  操作部分撤销、整单 `PARTIAL`；说明含"已删除 reports/report.csv"和"已保留 reports（目录非空"，不含"删除 reports；"；模型下一轮收到的说明与结果一致。
- `test_a_created_directory_left_empty_is_deleted_and_the_revert_completes`：对照，目录被删，整单 `COMPLETED`。
- `test_a_call_taken_along_with_an_effect_outside_is_only_partly_reverted`：例子二，通知写到工作区外的文件代替接收端。
  确认前 #2 为 `pulled_by=1`、`shared=["status.txt"]`、`irreversible=True`；执行后文件为 `pending`，通知仍只有一条；
  #1 已撤销、#2 部分撤销、整单 `PARTIAL`、只发 `REVERT_PARTIAL`；说明含连带原因、"仍然有效、撤不回"和"整体结果：部分完成"。
- `test_revert_files.py::test_records_survive_a_restart` 改为断言整单 `PARTIAL`：被连带的旧记录带"结果未知"的 blocker，不再算全部完成。
- 修复前的代码上，三条新测试都失败。变异检查新增 6 项（非空目录记成已删、保留路径不算部分、外部效果不算部分、部分撤销算全部完成、
  确认单不写连带原因、确认单不标撤不回），全部被发现；总计 31 项全部被发现。
- swarm 前端测试 `npm run test:tool-revert` 12 个通过，其中 `tests/toolRevertResult.test.mjs` 4 个覆盖两个例子的确认单与结果弹窗；`npm run build` 通过。

真实 WorkSwarm 链路（2026-12-08）。临时实例使用独立 home、独立端口、本地假模型和本机接收端，没有动需求方的测试实例：

| 场景 | 修复前 | 修复后 |
| --- | --- | --- |
| 例子一 | 回执 `completed`，`work/reports` 为 `reverted`；弹窗"全部完成 / 删除 work/reports: 已完成"；下一轮说明"已撤销：删除 work/reports；…" | 回执 `partial`，`work/reports` 为 `not_empty`；弹窗"部分完成 / #1 bash: 部分撤销 / 删除 work/reports：没有执行，已保留，目录非空（…）/ 已删除 work/reports/report.csv"；下一轮说明"部分撤销：已删除 work/reports/report.csv；已保留 work/reports（目录非空：…）整体结果：部分完成。"；`personal.txt` 的 sha256 不变 |
| 例子一对照（不放 `personal.txt`） | — | 回执 `completed`；弹窗"全部完成 / 已删除 work/reports / 已删除 work/reports/report.csv"；目录已删 |
| 例子二 | 回执 `completed`，#2 `reverted=True` 且有 blocker；弹窗"全部完成 / #2 bash: 已撤销" | 确认前 `selected=[1]`，#2 `pulled_by=1`、`shared=["work/status.txt"]`、`irreversible=True`，确认单写"连带：它在 #1 之后也改了 work/status.txt…""撤不回：它在工作区外的效果…确认后仍然有效"；执行后回执 `partial`，#2 `partial=True`；弹窗"部分完成 / #2 bash: 部分撤销（连带…）/ 仍然有效、撤不回：…"；下一轮说明同样写出；`status.txt` 为 `pending`，接收端仍只有执行前那一条通知 |

## 防错模式与资料同步

- 一个动作"没失败"不等于"做了"。结果要按实际发生的事分类：做了、没做（为什么）、失败。
- 汇总状态（全部完成）必须由每一项的实际结果推出，包括撤销单上列出、但本来就撤不回的部分。
- 已同步：设计 §5.8 与 §10；S_20 不变量 6、15 与数据表；`F_20261130_0350_tool-undo` 的实施演进；swarm 的 `F_20261130_1549_tool-undo-drawer`。

## 遗留与后续

- blockers 的原因文本由 core 用英文生成（如 `it acts outside the workspace in a way that cannot be reverted`），中文界面和中文说明里照原文显示。
- 说明写的是"已写回 status.txt（回到 #1 之前的内容）"，不写文件的具体内容；模型需要时自己读文件。
