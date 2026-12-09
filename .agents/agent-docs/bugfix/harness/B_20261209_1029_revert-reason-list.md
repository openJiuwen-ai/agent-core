---
id: B_20261209_1029_revert-reason-list
title: 中文界面里含分号的原因没有翻译，程序输出被误译
type: B
author: Song Haoran

modules:
  - openjiuwen/harness
files:
  - openjiuwen/harness/revert/manager.py
  - openjiuwen/harness/revert/models.py
  - openjiuwen/harness/revert/reasons.py
  - tests/unit_tests/harness/revert/test_revert_reasons.py
  - tests/unit_tests/harness/revert/test_revert_shown_text.py
designs:
  - D-20261129-1937-tool-undo
design_note: null
---

# 原因逐条给出、程序输出不翻译 修复记录

本文用到的词：
- **原因**：一个操作为什么不能撤，或撤销后留下什么。原句是 `reasons.py` 里的英文模板，宿主在中文界面用 `reason_text` 翻译。
- **字段**：模板里的 `{path}`、`{error}` 等占位，翻译时按值原样填回。

例子（2026-12-09 检视发现）：撤销列表里一次撤销操作的原因是 `it is a revert; a revert cannot be reverted`。

## 现象与影响

1. 清单只给拼好的 `OperationView.reason`（多条原因用 `"; "` 连接）。WorkSwarm 按 `"; "` 拆开逐条翻译，但有 7 条原因自身就带 `"; "`
   （`FINAL_REVERT`、`INTERRUPTED`、`NO_SIDE_EFFECT`、`FAILED_CALL_COMMAND`、`ENV_DELETED`、`UNOBSERVED_SUBTREE`、`OTHER_SESSION_CALLS`）。
   拆成两半后哪半都匹配不上，例子在中文界面仍显示英文。
2. `reason_text` 匹配上模板后，把每个字段都再翻一遍。`COMMAND_FAILED` 的 `{output}` 是命令自己的输出；
   输出恰好等于某条原因（如 `it is still running`）时会被译成中文，与"程序输出原样显示"的约定不符。

## 根因与修复决策

- 清单只有拼接后的字符串，宿主拿不到逐条原因。修复：`OperationView` 增加 `reasons: list[str]`，与 `reason` 同源；`reason` 保留，给模型的清单仍用它。
- 递归翻译没有区分字段来源。修复：只有可能装着另一条原因的字段才递归，即 `NOT_BACKED_UP` 的 `{error}`（`TOO_LARGE`、`TOO_MANY`、`UNREADABLE`）
  和 `DECLARED_NONE` 的 `{reason}`（`OUTWARD_COMMAND` 等）；其余字段是路径、命令或程序输出，原样填回。
  `UNREADABLE` 的 `{error}` 是系统异常文字，也不再递归。

**没选的方案**：换一个原因里不会出现的分隔符。宿主仍要拆字符串，原因里将来出现这个分隔符时会再次出错；直接给列表更稳。

WorkSwarm 侧改为读 `reasons`，见其仓库的对应修复记录。

## 回归验证

- `test_revert_shown_text.py::test_the_list_gives_each_reason_whole_for_the_page_to_translate`：撤销一次调用后，撤销操作的
  `reasons == [FINAL_REVERT]`，逐条翻译为「撤销不能再撤」。
- `test_revert_reasons.py::test_a_program_s_output_stays_as_written_even_when_it_reads_like_a_reason`：`COMMAND_FAILED`、`UNREADABLE`
  的字段等于 `STILL_RUNNING` 原文时保持英文；原有用例确认 `NOT_BACKED_UP`、`DECLARED_NONE` 内的原因仍被翻译。
- 去掉修复时两个新用例失败；撤销测试目录（`tests/unit_tests/harness/revert/`）全部 301 个用例通过。
