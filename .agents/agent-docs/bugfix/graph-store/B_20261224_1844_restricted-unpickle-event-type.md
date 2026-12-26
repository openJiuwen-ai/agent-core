---
id: B_20261224_1844_restricted-unpickle-event-type
title: 受限反序列化白名单纳入 EventType 修复多工作流中断恢复失败
type: B
author: fww111
author_email: 255940790@qq.com
modules:
  - core/graph/store
files:
  - openjiuwen/core/graph/store/serde.py
  - tests/unit_tests/core/graph/test_serde.py
  - tests/unit_tests/core/session/checkpointer/test_restricted_unpickling_recovery.py
designs: []
design_note: 明确的白名单缺失修复，无独立设计文档。
---

# 受限反序列化白名单纳入 EventType 修复多工作流中断恢复失败

## 现象与根因

运行 `examples/workflow_agent/multi_workflow_agent_demo` 多工作流 demo 时，多工作流中断
（`GraphInterrupt`）后恢复检查点抛 `RestrictedUnpicklingError: Forbidden pickle global:
openjiuwen.core.controller.schema.event.EventType`，恢复流程失败。

根因：多工作流执行链路会把 `Event.event_type` 持有的 `EventType`
（`openjiuwen/core/controller/schema/event.py` 中定义的 `EventType(str, Enum)`）成员
写入 session/图状态；`GraphInterrupt` 发生时这些状态随检查点落入 pickle blob。
而 `openjiuwen/core/graph/store/serde.py` 的 `_ALLOWED_GLOBALS` 显式白名单收录了
`TaskStatus`、`TaskType`、`ExecutionStatus` 等中断恢复场景会出现的枚举，却遗漏了
`EventType`。恢复时受限 unpickler 解析到该全局名即拒绝并抛
`RestrictedUnpicklingError`。根因 issue：
https://atomgit.com/openJiuwen/agent-core/issues/2919 。

## 修复与边界

修复：在 `openjiuwen/core/graph/store/serde.py` 的 `_ALLOWED_GLOBALS`
"中断恢复状态"分组中按现有条目风格追加精确条目
`("openjiuwen.core.controller.schema.event", "EventType")`，跟随该白名单按模块
分组管理的组织方式，不做模块前缀泛匹配。

边界：
- 只放行 `controller.schema.event` 下的 `EventType` 一个名字；其宿主 `Event`
  pydantic 模型及白名单外其余类型仍被拒绝（测试显式覆盖），
  不弱化既有防护。
- legacy 路径的 `openjiuwen.core.controller.legacy.event.event.EventType`
  未出现在本 issue 的多工作流恢复路径，按最小改动不纳入白名单；
  如后续真实链路需要可按同一模式追加。

## 验证

- 复现验证（修复前）：含 `EventType.TASK_COMPLETION` 的 dict 经
  `PickleSerializer` 往返抛 `Forbidden pickle global:
  openjiuwen.core.controller.schema.event.EventType`，与 issue 一致；
  修复后同一脚本往返成功且成员 `is` 同一枚举单例。
- 回归命令：
  `PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe -m pytest tests/unit_tests/core/graph/test_serde.py tests/unit_tests/core/session/checkpointer/test_restricted_unpickling_recovery.py -p no:cacheprovider`
  结果：56 passed。
- 扩展回归命令：
  `PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe -m pytest tests/unit_tests/core/graph/ tests/unit_tests/core/session/checkpointer/ -p no:cacheprovider`
  结果：246 passed。
- 新增测试：`test_restricted_unpickler_round_trips_controller_event_type`
  （含 EventType 实例的受限往返）、
  `test_restricted_unpickler_rejects_event_model_not_in_allowlist`
  （宿主 `Event` 模型仍被拒绝）；`EventType` 加入
  `_CHECKPOINT_STATE_TYPES` GLOBAL opcode 参数化用例；
  `_rich_state` 全量恢复状态补充 `EventType` 成员，inmemory/persistence
  端到端 roundtrip 一并覆盖。
