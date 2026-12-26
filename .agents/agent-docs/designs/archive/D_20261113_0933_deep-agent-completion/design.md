---
id: D-20261113-0933-deep-agent-completion
type: D
title: DeepAgent 执行收尾与结果交付
slug: deep-agent-completion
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
scope: DeepAgent 执行收尾与结果交付
files:
- openjiuwen/core/single_agent/agents/react_agent.py
- openjiuwen/harness/task_loop/task_loop_event_handler.py
- openjiuwen/agent_teams/harness/native_harness.py
- openjiuwen/harness/deep_agent.py
- openjiuwen/harness/tools/subagent/task_tool.py
related:
- D-20261109-1431-native-harness-runtime
- D-20261109-1247-execution-and-recovery
archived-date: null
lifecycle_history:
- date: '2026-11-19'
  action: archive
  previous:
    stage: proposals
    status: draft
    updated: '2026-11-13'
  basis: 本会话用户确认按 agent-core 已实现范围归档；归档日期为本次管理操作，不补录历史审批或验收，原实施和验证记录保留其历史基线。
path_topic: deep-agent-completion
source_path_date: null
source_path_date_note: 依据既有代码和实施资料补录，未发现这份设计的原始日期。
history_note: 本篇为既有专题原稿补整理，保留原 stage/status 作为当时记录。原稿缺少 reviewers、approved-date、archived-date，正式历史审批及验收仍待凭据核实。
---

# DeepAgent 执行收尾与结果交付

## 1. 设计定位与阅读说明

本文依据 agent-core 当前代码补录设计。实施沿革和执行证据见关联 F。 [S_02 DeepAgent 架构](../../../specs/harness/S_02_deep-agent-architecture.md) · [S_03 TaskLoop 事件体系](../../../specs/harness/S_03_task-loop.md)

## 2. 总体方案与设计边界

关联 F_80 的普通 DeepAgent 超时契约，NativeHarness 慢轮次部分仍在原生执行与恢复 D 按章节引用；F_04 的 Browser 消费边界继续由浏览器设计维护。

## 5. 详细设计

### ReAct 形成结束结果

内层迭代自然耗尽时标记 `termination_reason: max_iterations`，并保留迭代数量、实际限额与收尾尝试字段。启用 `final_answer` 策略时可尝试一次无工具回答，耗尽标记仍随结果传递。外层任务完成由自己的停止条件判定。 [react_agent.py](../../../../../openjiuwen/core/single_agent/agents/react_agent.py)

### 外层轮次等待与取消

普通 DeepAgent 的 `completion_timeout` 限制每轮等待。超时请求 coordinator abort，并对已登记的 round task 请求 scheduler 取消；等待取消有单独上限，错误结果仍返回。NativeHarness 对相同配置只启用慢轮次告警，具体控制由其 D 负责。 [task_loop_event_handler.py](../../../../../openjiuwen/harness/task_loop/task_loop_event_handler.py) · [native_harness.py](../../../../../openjiuwen/agent_teams/harness/native_harness.py)

### 最终结果由外层流交付

中间流实时转发。终态 answer 暂存，`AFTER_INVOKE` 可替换 `InvokeInputs.result`。完成适用的状态保存和清理后才发布一次最终 answer，并保留现有封装字段。Browser 和 TaskTool 是结构化结果的消费者。 [deep_agent.py](../../../../../openjiuwen/harness/deep_agent.py) · [task_tool.py](../../../../../openjiuwen/harness/tools/subagent/task_tool.py)

## 8. 验证设计与通过条件

模拟内层耗尽、外层轮次超时和 Rail 替换结果。分别观察耗尽结构、对应任务取消请求、一次最终 answer 与回调和保存顺序。另核对 NativeHarness 慢轮次只告警。 [test_deep_agent_terminal_stream.py](../../../../../tests/unit_tests/harness/test_deep_agent_terminal_stream.py)

## 10. 评审与设计修订

本次登记为补录草案。历史审批和验收事实以可追溯记录为准。

## 11. 参考与交接

- 实施记录 [F_80 Task-loop timeout contract](../../../feature-impl/F_20260813_task-loop-timeout-contract.md)。
- 实施记录 [F_04 Authoritative Terminal Stream](../../../feature-impl/F_20260915_authoritative-terminal-stream.md)。
- 实施记录 [F_20 ReAct 迭代耗尽后的结构化结果](../../../feature-impl/F_20261011_react-iteration-limit.md)。
- 关联设计 [NativeHarness 执行与恢复](../D_20261109_1431_native-harness-runtime/design.md)。
- 关联设计 [浏览器执行与恢复](../D_20261109_1247_browser-execution-and-recovery/design.md)。
