---
title: Browser 模型用量与结束日志
type: reference
author: null
author_note: 本专题随主设计合并登记，原作者和元数据见历史 D
modules:
- browser-automation
---

# Browser 模型用量与结束日志

本文是[《浏览器执行与恢复》](../design.md)的计量专题。合并前方案和原署名见[历史用量 D](../../D_browser-model-usage/design.md)，实施和历史验证记录见 [F_14](../../../../implementation-records/F_20260925_browser-execution-and-recovery_model-usage-summary.md)。

## 计量范围

状态日志在每次 `before_invoke` 创建新的 invocation ID 和计量状态，在 `after_invoke` 输出 `task_end.model_usage`，其中按 `llm`、`jev` 分组并给出 `total`。恢复后的 invocation 单独计量。历史 `model_calls` 保留模型决策窗口数，`model_usage` 统计客户端调用。同一个客户端调用内的重试不会另起一个计量项。 [状态日志](../../../../../../openjiuwen/harness/tools/browser_move/playwright_runtime/status_logging.py)

## 客户端调用与未完成状态

策略包装的 LLM 与 Jev 在客户端调用边界计量。策略窗口标记使状态日志只在未由该包装路径计量时按回调补计，避免重复记账，也避免将派发前因截止时间拒绝的请求当成模型调用。流式 LLM 保留最后一次返回的累计用量，调用结束时只结算一次。未返回或部分返回 token 时，只累加可知值。失败、取消与未完成计入各自状态，`token_usage_complete` 表示该组是否还有未知用量。结束日志把仍在途的调用列为 pending，不等待 shadow 调用返回。 [客户端计量](../../../../../../openjiuwen/harness/tools/browser_move/decision/policy_model.py) · [汇总实现](../../../../../../openjiuwen/harness/tools/browser_move/playwright_runtime/model_usage.py)

## Session 快照与耗时

Session 的状态更新会递归合并字典，计量器先清空专用键，再同步写入完整快照。调用句柄包含 invocation ID 和 call ID。不同 invocation 的迟到结果被忽略，重复结算也不会重新入账。计量快照保存计数、调用标识和计时。 `task_end.elapsed_ms` 是本次任务的墙钟时间；`model_usage.total.elapsed_ms` 汇总模型调用等待时间，LLM 和 Jev 可能重叠。回调补计的时间可能包含回调开销。 [快照与结算](../../../../../../openjiuwen/harness/tools/browser_move/playwright_runtime/model_usage.py)

## 验证设计与通过条件

使用模拟 LLM 与 Jev 覆盖用量完整、缺失、部分返回、流式累计、派发前拒绝、失败、取消与仍在途调用。核对每次调用只记一次，迟到句柄不能改写下一次 invocation，Session 写入不会恢复已删除的句柄。完成日志应报告 invocation 级统计；任务的执行与恢复仍按主设计的回执和状态契约验证。 [计量用例](../../../../../../tests/unit_tests/harness/tools/browser_move/test_browser_model_usage.py)
