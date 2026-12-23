# `tool.call` 在 ReAct 工具批处理中的接入

| 项 | 内容 |
| --- | --- |
| 类型、编号 | feature，`F_19 / tool-call-react-boundary` |
| 建档日期 | 2026-12-21 |
| 计划条目 | Events 计划 EV-07 的 dev-stable 补充分支；本次只接入 `tool.call` 边界 |
| 方案状态 | 已实现；ReAct 工具批处理边界、Runner 总线发布和跨仓示例验证已完成 |
| 关联 feature | [F_02 EventBus 引擎](F_02_ev02-event-bus-engine.md)、[F_05 Handler 容错](F_05_ev05-handler-fault-tolerance.md)、[F_07 AgentRuntime 业务事件](F_07_ev07-agent-runtime-business-events.md) |
| 设计依据 | JiuwenSwarm Extensions V2 迁移方案的 C2-2 工具事件切片 |
| 验证摘要 | jiuwenswarm 的 `tests/unit_tests/extensions_v2/test_example_plugins.py` 验证批处理触发、短路结果和失败回退；前端任务验证见 JiuwenSwarm `extensions_v2` 示例包记录 |

## 范围

本特性让内置 `tool.call` 事件在真实的 ReAct 工具批处理边界触发，并提供事件处理结束后应用结果的安全边界。它只覆盖经由 ReAct `AbilityManager.execute` 发起的工具批处理；`ops.tool.call` 仍通过自己的事件入口触发，`prompt.*`、`turn.*` 和 `agent.register` 的 AgentLoop 接入不属于本次范围。

## 实现

- `openjiuwen/core/single_agent/base.py`：`BaseAgent` 创建 `EventfulAbilityManager`，共享给 DeepAgent 与内部 ReActAgent 的同一个 manager 在工具批处理边界上具备事件能力。
- `openjiuwen/core/single_agent/tool_call_events.py`：`react_tool_call_scope` 标记 ReAct 批处理所属的 manager；`EventfulAbilityManager.execute` 在 `Runner.get_extension_bus()` 已发布总线时触发一次 `tool.call`，由 CORE 回调执行原 `AbilityManager.execute`，再用 `apply_tool_call_outputs` 应用 USER Handler 对参数和结果文本的改写。没有总线、没有 ReAct scope 或调用方直接用 `ops.tool.call` 时都不重复触发。
- `openjiuwen/core/single_agent/agents/react_agent.py`：`_execute_tool_call` 使用 `@react_tool_call_scope`，确保只有 ReAct 发起的工具批处理进入事件链。

## 行为与兼容边界

`tool.call` 的输入仍是该批 `ToolCallEventInput` 元组，USER Handler 可以继续到 `next_handler`、改写文本或短路。短路时 `apply_tool_call_outputs` 根据事件输出构造结果；继续时原 `AbilityManager.execute` 只执行一次。批处理之外的直接工具执行和没有发布总线的运行路径保持原行为。

## 已知边界

本分支没有同时迁移 C1-8 的逐 Handler 超时与嵌套上限，也没有迁移 `prompt.*`、`turn.*`、`agent.register` 的 AgentLoop 接入。`tool.call` 事件处理器仍遵循现有 EventBus 的失败记录与继续链语义。
