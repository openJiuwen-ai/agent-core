---
id: B_20261203_2125_external-leader-reply-never-committed
title: 外部 Leader 的回复没有收尾 answer，宿主不提交最后一段回复
type: B
author: alan_cheng
modules:
  - openjiuwen/harness_providers
  - openjiuwen/agent_teams
files:
  - openjiuwen/harness_providers/io_adapter.py
  - openjiuwen/agent_teams/external/member_runtime.py
  - tests/unit_tests/agent_teams/external/test_member_runtime.py
designs: []
design_note: 补齐外部 Leader 与原生 Leader 相同的回合收尾输出，协议不变，无需独立设计。
---

# 外部 Leader 的回复没有收尾 answer，宿主不提交最后一段回复

## 现象

团队 Leader 跑在 Claude Code 上时，jiuwenswarm 刷新页面后历史里看不到 Leader 的最后一段回复：
没有工具调用的回复一条都不在；有工具调用的回复只保留了每次工具调用之前的文字，结论段缺失。
这些请求一直不以 success 结束，直到服务重启才被记为 cancelled。

## 根因

原生 Leader 的 DeepAgent 回合以 `answer` 块收尾，jiuwenswarm 把它转成携带整段正文的 `chat.final`，
据此提交回复并结束请求；中途的文字段只在工具调用等边界被落成 `chat.final`，流结束时没有收尾 final 的正文
被视为半截回答而故意不落盘。

外部 Leader 经 `HarnessIOAdapter` 只输出 `llm_output` 增量，失败 turn 会经 `emit_turn_failure` 投影成
`task_failed`，但成功 turn 没有任何收尾块，最后一段回复因此从不提交。

## 修复

- `HarnessIOAdapter` 新增 `emit_turn_answer`：FINISHED turn 投影成
  `OutputSchema(type="answer", payload={"output": <回复段>, "result_type": "answer"})`，与 DeepAgent 回合收尾同形。
  回复段是本 turn 最后一次工具调用之后流出的全部回答文本（宿主用收尾 final 替换该段累积的增量）；
  一个 turn 跨多个 CLI 周期（运行中 steer 的消息被排成独立周期）时，段内各周期的文字都在其中，不会被替换掉。
  没有流出任何文本时退回 `final_output`。失败投影与回答投影合并到 `_project_turn_terminal`。
- 同时修正 `_output_text` 跨 turn 不清空：Claude 的 output id 按 turn 编号，下一 turn 只有 FINAL 的回复会被当成
  与旧快照冲突而丢弃。两个缓冲在 turn STARTED 时清空。
- `ExternalHarnessMemberRuntime` 在 `surface_turn_failures` 为真时（只有外部 Leader 如此构建）同时打开 `emit_turn_answer`：
  Leader 的输出流是它唯一的出口，teammate 的回复经消息到达团队，不需要收尾块。

## 检视追补：工具后无正文时重复工具前文本

PR 检视（openJiuwen/agent-core!4177）指出：回合「工具前有文字 → 调工具 → 工具后无正文」结束时，Claude 的 SDK result
没有正文，`ClaudeTurnAccumulator` 用 `last_text_output`（工具前那段）填 `final_output`；适配器在工具调用时清空了回复段，
于是退回 `final_output`，把已经流出的工具前文字当作最终回复再发一次。

修复放在 provider 无关的适配器：`HarnessIOAdapter` 记录本轮是否流出过回复文字（`_turn_streamed_answer`，回合开始时复位），
流出过时 `final_output` 不再兜底，回复段为空即不出 `answer` 块——与原生 Leader 工具后无正文时以空答复收尾一致，
工具前文字已在工具调用边界写入宿主历史。`final_output` 只在整轮没有流出任何回复文字时使用。
回归：`test_io_adapter.py::test_turn_answer_does_not_repeat_text_streamed_before_a_trailing_tool_call`。

## 回归证据

- 新增 `test_member_runtime.py::test_finished_turn_ends_the_stream_with_its_answer_when_nobody_else_is_told`
  与 `test_finished_turn_puts_no_answer_otherwise`（未开启、无 final_output、空 final_output 三例不出块）；
  `test_io_adapter.py` 新增回复段跨消息、退回 final_output、跨 turn 复用 output id 三例，后者修复前失败。
- `pytest tests/unit_tests/agent_teams tests/unit_tests/harness_providers`：5167 通过，1 失败为本机缺
  `openai_codex` 的既有 codex 用例。
- jiuwenswarm 侧的提交与请求收尾依赖现有 `answer` → `chat.final` 转换，未改动。
