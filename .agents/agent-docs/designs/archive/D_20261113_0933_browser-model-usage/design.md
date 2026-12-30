---
id: D-20261113-0933-model-usage
type: D
title: 浏览器模型用量计量
legacy_title: Browser 模型用量计量
slug: model-usage
status: superseded
stage: archive
author: henry hu
reviewers: []
created: '2026-11-13'
updated: '2026-11-13'
archived-date: '2026-11-13'
domain: observability
modules:
- browser-automation
tags: []
scope: Browser 模型用量计量
files:
- openjiuwen/harness/tools/browser_move/playwright_runtime/model_usage.py
- openjiuwen/harness/tools/browser_move/playwright_runtime/status_logging.py
superseded-by: D-20261109-1247-execution-and-recovery
related:
- D-20261109-1247-execution-and-recovery
path_topic: browser-model-usage
source_path_date: null
source_path_date_note: 依据既有代码和实施资料补录，未发现这份设计的原始日期。
history_note: 本篇为既有专题原稿补整理，保留原 stage/status 作为当时记录。原稿缺少 reviewers、approved-date，正式历史审批及验收仍待凭据核实。
---

<a id="browser-模型用量计量"></a>

# 浏览器模型用量计量

> 2026-11-13，本设计已合并至 [现行设计](../D_20261109_1247_browser-execution-and-recovery/design.md#44-模型用量与结束日志)。以下保留合并前正文与验证设计。

## 1. 设计定位与阅读说明

本文依据 agent-core 当前代码补录设计。实施沿革和执行证据见关联 F。 [S_18 SubAgent 预设与生命周期](../../../specs/harness/S_18_subagents-and-lifecycle.md)

## 2. 总体方案与设计边界

计量 D 与执行和恢复 D 相互参照。现有执行 D 的 F_14 章节引用仍表示观测背景。

## 5. 详细设计

### 按调用阶段计量

浏览器 invocation 分配独立计量状态，LLM 和 Jev 分轨记录。流式模型响应按累计用量口径收敛，策略窗口标记区分已观察调用与派发前拒绝。已返回的用量才计入可知总计。 [model_usage.py](../../../../../openjiuwen/harness/tools/browser_move/playwright_runtime/model_usage.py) · [status_logging.py](../../../../../openjiuwen/harness/tools/browser_move/playwright_runtime/status_logging.py)

### 计量快照与任务结束

专用 Session 键先清理再写完整快照，避免字典合并保留旧 invocation 或已结算调用。结束日志汇总本次 invocation，迟到或未完成调用不阻塞输出。模型耗时与包含工具和运行时的任务墙钟时间各有口径。 [model_usage.py](../../../../../openjiuwen/harness/tools/browser_move/playwright_runtime/model_usage.py) · [status_logging.py](../../../../../openjiuwen/harness/tools/browser_move/playwright_runtime/status_logging.py)

## 8. 验证设计与通过条件

模拟 LLM 与 Jev 的返回、缺失用量、迟到和重复回调，确认跨 invocation 隔离、相同累计用量只计一次以及任务结束日志按约定汇总。 [test_browser_model_usage.py](../../../../../tests/unit_tests/harness/tools/browser_move/test_browser_model_usage.py)

## 10. 评审与设计修订

本次登记为补录草案。历史审批和验收事实以可追溯记录为准。

## 11. 参考与交接

- 实施记录 [Browser model usage at task completion](../../../feature-impl/F_20260925_browser-model-usage-summary.md)。
- 关联设计 [浏览器执行与恢复](../D_20261109_1247_browser-execution-and-recovery/design.md)。
