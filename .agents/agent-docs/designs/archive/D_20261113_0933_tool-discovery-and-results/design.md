---
id: D-20261113-0933-tool-discovery-and-results
type: D
title: Harness 工具发现与模型侧结果
slug: tool-discovery-and-results
status: shipped
stage: archive
author: henry hu
reviewers: []
created: '2026-11-13'
updated: '2026-11-13'
domain: harness
modules:
- harness
tags: []
scope: Harness 工具发现与模型侧结果
files:
- openjiuwen/harness/tools/tool_discovery/bm25.py
- openjiuwen/harness/rails/progressive_tool_rail.py
- openjiuwen/core/foundation/tool/base.py
- openjiuwen/core/single_agent/ability_manager.py
- openjiuwen/harness/tools/tool_discovery/tool_call.py
- openjiuwen/harness/cli/rails/tool_tracker.py
related: []
archived-date: null
lifecycle_history:
- date: '2026-11-19'
  action: archive
  previous:
    stage: proposals
    status: draft
    updated: '2026-11-13'
  basis: 本会话用户确认按 agent-core 已实现范围归档；归档日期为本次管理操作，不补录历史审批或验收，原实施和验证记录保留其历史基线。
path_topic: tool-discovery-and-results
source_path_date: null
source_path_date_note: 依据既有代码和实施资料补录，未发现这份设计的原始日期。
related_pending:
- jiuwenswarm/D-20261123-1625-bilingual-progressive-tool-discovery
related_note: 这些专题原稿的身份已核实，待配套专题落地后补正式 related；本次仅保留可独立核验的当前关联。
history_note: 本篇为既有专题原稿补整理，保留原 stage/status 作为当时记录。原稿缺少 reviewers、approved-date、archived-date，正式历史审批及验收仍待凭据核实。
---

# Harness 工具发现与模型侧结果

## 1. 设计定位与阅读说明

本文依据 agent-core 当前代码补录设计。实施沿革和执行证据见关联 F。 [S_05 工具契约](../../../specs/harness/S_05_tools-contract.md)

## 2. 总体方案与设计边界

以同一工具从目录发现到执行反馈的模型可见契约组织两份 F，执行授权和 Web 检索 provider 策略维持现有职责。

## 5. 详细设计

### 目录、搜索与执行定义

渐进发现从卡片读取 `aliases` 和本地化 `display`，它们影响 BM25 与目录文本。索引指纹纳入有效元数据。搜索返回、执行 schema 和授权仍使用原始 `ToolInfo`，无有效扩展时按旧行为展示。 [bm25.py](../../../../../openjiuwen/harness/tools/tool_discovery/bm25.py) · [progressive_tool_rail.py](../../../../../openjiuwen/harness/rails/progressive_tool_rail.py)

### 实际结果与模型可读输出

执行完成后，AbilityManager 调用工具的 `render_for_llm` 构造模型看到的 ToolMessage，渲染失败使用默认路径。渐进调用包装器透传目标工具已生成的模型文本。执行结果保持原有结构，流式出口可另带 `rendered_result`；MCP 和 Team 适配沿用各自出口契约。 [base.py](../../../../../openjiuwen/core/foundation/tool/base.py) · [ability_manager.py](../../../../../openjiuwen/core/single_agent/ability_manager.py) · [tool_call.py](../../../../../openjiuwen/harness/tools/tool_discovery/tool_call.py) · [tool_tracker.py](../../../../../openjiuwen/harness/cli/rails/tool_tracker.py)

## 8. 验证设计与通过条件

用同一工具验证元数据变更后搜索可命中且 schema、授权口径保持一致；调用后比较结构化结果和模型文本，覆盖包装器透传、默认渲染回退及流式独立字段。 [test_tool_render_for_llm.py](../../../../../tests/unit_tests/harness/tools/test_tool_render_for_llm.py)

## 10. 评审与设计修订

本次登记为补录草案。历史审批和验收事实以可追溯记录为准。

## 11. 参考与交接

- 实施记录 [渐进式工具发现元数据](../../../features/harness/F_23_progressive-tool-discovery-metadata.md)。
- 实施记录 [工具结果面向模型的纯文本渲染](../../../features/harness/F_04_tool-result-llm-rendering.md)。
