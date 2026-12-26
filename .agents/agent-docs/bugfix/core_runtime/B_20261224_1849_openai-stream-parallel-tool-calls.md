---
id: B_20261224_1849_openai-stream-parallel-tool-calls
title: 无 id 分片的流式并行工具调用按 provider index 归属
type: B
author: fww111
author_email: 255940790@qq.com
modules:
  - openjiuwen/core/foundation/llm/schema
files:
  - openjiuwen/core/foundation/llm/schema/message_chunk.py
  - tests/unit_tests/core/foundation/llm/test_message_chunk.py
designs: []
design_note: 修正既有流式 tool_calls 分片归属契约中的一个回退分支，无新设计。
---

# 无 id 分片的流式并行工具调用按 provider index 归属

## 现象与影响

OpenAI 兼容端点流式返回并行工具调用时，部分实现（老版 vLLM、llama.cpp server、部分网关）在
tool_call 增量分片中不回传 `id`，只回传 `index`。此时两个并行调用的分片会被合并进同一个调用：
第二个调用的开帧名字被第一个调用的名字覆盖（非空名字优先保留），两个调用的参数字符串被
首尾拼接，最终得到一个参数损坏的 tool_call。交错流与顺序流（先完整调用 0 再完整调用 1）
两种时序均复现，下游按损坏的参数执行工具必失败。

## 根因

`AssistantMessageChunk._find_tool_call_position` 的归属顺序是 provider_index 精确匹配、
本地 index 兜底匹配、id 匹配、最后回退"无 id 分片续接最后一个调用"。当分片带有 provider
下发的 `index` 且没有任何既有调用认领该 index（即该分片属于尚未建立的新调用）时，前两级
匹配全部落空，代码继续走到最后回退分支，把该分片错误地续接进最后一个调用。回退分支本意
是兼容既不回传 id 也不回传 index 的最老端点，却没有排除"provider 明确指定了 index、只是
该调用还未建立"的情况。根因记录见
https://atomgit.com/openJiuwen/agent-core/issues/2912 。

## 修复与验证

修复：在 `_find_tool_call_position` 中，当分片携带 provider_index、provider_index 与本地
index 两级匹配均无候选时直接返回 `None`（由 `__add__` 以该 index 新建调用），不再落入
"续接最后一个调用"的回退。唯一匹配、id 匹配以及 provider 重用同一 index 的歧义场景
（多候选）仍走原有检查，携带 id 的分片归属行为零变化；无 id 无 index 的最劣端点仍按
原回退续接最后一个调用。

验证：`tests/unit_tests/core/foundation/llm/test_message_chunk.py` 全部用例通过，新增
三个用例分别覆盖交错无 id 有 index 并行流、顺序无 id 有 index 流、无 id 与有 id 分片混合流；
`openjiuwen/core/foundation/llm` 目录与 react_agent 流式相关共 1712 个用例通过（另有
`test_reference_stream_watchdog.py` 中 8 个既有时间敏感用例在未改动基线上同样随机失败，
与本修复无关）；`ruff check` 与 `ruff format --diff` 对两个改动文件均无告警，存量格式
问题一并修正。
