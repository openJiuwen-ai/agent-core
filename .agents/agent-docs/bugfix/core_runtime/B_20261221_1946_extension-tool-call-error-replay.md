---
id: B_20261221_1946_extension-tool-call-error-replay
title: 嵌套扩展 tool.call 失败被重放为 turn.step 的错误
type: B
author: yangzequ
modules:
  - openjiuwen/core/events
  - openjiuwen/core/single_agent
files:
  - openjiuwen/core/events/bus.py
  - tests/unit_tests/agent/react_agent/test_tool_call_event_integration.py
  - tests/unit_tests/agent/react_agent/test_turn_step_event_integration.py
designs: []
design_note: 问题可由现有事件契约和日志复现，无独立设计文档。
---

# 嵌套扩展 tool.call 失败被重放为 turn.step 的错误

## 现象

扩展处理 `turn.step` 时通过 `ops.tool.call` 触发嵌套 `tool.call`，并把工具参数改成不可 JSON 序列化的对象时，
系统没有稳定保留 `tool.call arguments must be JSON serializable`。外层事件总线可能把该异常误判为
`turn.step` 处理器自身失败，跳过处理器后重新执行 CORE，最终暴露出与真实参数错误无关的步骤错误。

## 根因与决策

`ExtensionEventBus` 只根据当前处理器是否已经调用 `event_next` 判断失败归属。嵌套 Ops 触发在外层处理器尚未
调用 `event_next` 时失败，`skip_handler()` 因而重放了同一个事件的下游链。

在嵌套 `trigger()` 向上抛出异常时给原异常设置内部标记；外层适配器识别该标记后直接继续抛出，不执行失败
处理器的 CORE 重放。普通处理器自身失败仍沿用原有的跳过处理器策略。

Rejected: 让所有处理器异常直接失败 | 会破坏已有扩展故障隔离语义。
Constraint: 必须保留原始异常类型和错误文本，不能改动 tool.call 的 JSON 校验契约。
Confidence: high
Scope-risk: narrow
Directive: 嵌套 Ops 失败与处理器自身失败必须继续区分，不能通过无条件重放事件恢复。

## 回归证据

在 Windows、Python 3.11 的 worktree `.venv` 中运行：

- `test_nested_tool_call_failure_is_not_replayed_as_a_turn_step`：通过；覆盖嵌套 Ops 失败不重跑模型步骤并保留原始错误。
- `test_non_json_tool_arguments_keep_the_tool_call_error`：通过；覆盖直接 AgentLoop tool.call 参数改写。

未运行全仓测试、格式化、Ruff、Pylint、mypy 或其它静态检查。
