---
id: B_20261203_2052_claude-split-assistant-duplicate-output
title: Claude Code 把一条消息拆成多条 AssistantMessage 时整段文本重复输出
type: B
author: alan_cheng
author_email: chengshuo5@huawei.com
modules:
  - openjiuwen/harness_providers
files:
  - openjiuwen/harness_providers/claudecode/mapping.py
  - tests/unit_tests/harness_providers/test_claudecode.py
designs: []
design_note: 映射层的标识修正，协议与 IO adapter 契约不变，无需独立设计。
---

# Claude Code 把一条消息拆成多条 AssistantMessage 时整段文本重复输出

## 现象

团队 Leader 跑在 Claude Code 上（`LeaderSpec.cli_agent="claude"`）时，Web 端每段回复文字都原样出现两遍，
例如「我先直接读一下仓库里的执行队列和实施计划。我先直接读一下仓库里的执行队列和实施计划。」。
第一段文字、工具调用不重复。

## 根因

Claude Code 的会话记录（`~/.claude/projects/<cwd>/<session>.jsonl`）显示：同一条 API 消息（同一 message id）
被 CLI 拆成多条 `AssistantMessage` 交付，每条只带一个 content block（如 text、thinking、text、tool_use）。
而流式事件按整条消息给 block 编号（0、1、2…）。

`ClaudeTurnAccumulator._map_assistant` 有两处按"一条 AssistantMessage = 一条完整消息"计算 FINAL 的 `output_id`：

- 第一部分到达即清掉 `_stream_message_open`，后续部分被当作新消息，`message_index` 自增；
- block 编号取 `AssistantMessage.content` 内的列表下标，拆分后恒为 0，与流事件的 `index` 不一致。

`output_id` 不同，`HarnessIOAdapter._project_output` 无法把 FINAL 认作已流出增量的收尾，于是把整段作为新输出再发一次。
第一段文字不受影响，因为它是第一部分、下标恰好为 0。

## 修复

- `message_start` 流事件携带的 message id 记录到 `message_index` 的映射；`AssistantMessage.message_id`
  命中时复用该 `message_index`，不再自增。
- 每条消息记录已交付的 block 数，后续部分的 block 编号从该偏移继续，与流事件编号一致；
  `ContentBlock.block_id` 也随之在整条消息内唯一。
- 没有 message id 的旧路径（整条消息一次交付、或流事件不带 id）行为不变。

## 回归证据

- 新增 `test_claudecode.py::test_a_message_delivered_in_parts_finalizes_its_streamed_blocks`，夹具按真实会话记录构造
  （拆分交付、空 thinking、流事件编号跨整条消息）。修复前失败：多出一段 `'Reading files.'`；修复后通过。
- `pytest tests/unit_tests/harness_providers tests/unit_tests/agent_teams/external`：531 通过，1 失败为
  `test_codex.py::test_thread_start_injects_raw_events_and_dynamic_tools_into_low_level_request`，
  本机 venv 缺 `openai_codex`，修复前同样失败。
- 未用真实 Claude Code CLI 重跑端到端；修复后需在 Web 端重新发起一轮确认。
