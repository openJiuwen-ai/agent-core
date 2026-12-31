---
id: F_20261231_0905_model-output-checkpoint
type: F
title: 单次模型调用的输出检查与受控恢复的实现与验证
author: CodehubTTG
author_email: tangtiangu@huawei.com
modules: [events, single-agent]
files:
  - openjiuwen/core/events/builtins/event_types/output_checkpoint.py
  - openjiuwen/core/events/builtins/handler_ops/output_checkpoint.py
  - openjiuwen/core/single_agent/agents/react_agent.py
  - openjiuwen/core/single_agent/model_output/__init__.py
  - openjiuwen/core/single_agent/model_output/buffer.py
  - openjiuwen/core/single_agent/model_output/checkpoint.py
  - openjiuwen/core/single_agent/model_output/controller.py
  - openjiuwen/core/single_agent/model_output/recovery.py
  - tests/unit_tests/core/single_agent/model_output/test_output_checkpoint.py
  - tests/unit_tests/core/single_agent/model_output/test_output_controller.py
designs: [D-20261231-0905-model-output-checkpoint]
---

# 单次模型调用的输出检查与受控恢复的实现与验证

[对应设计](../designs/active/D_20261231_0905_model-output-checkpoint/design.md)

## 变更

事件及四个操作走内置发现机制。控制器在上游空闲时仍然响应暂存、释放、撤销和关流。用户中断及已有检查器异常保留原有处理路径。软停裁剪上下文和衍生字段，不回撤已展示内容。主循环在 turn.step 之后检查最终消息，缺少正文及完整工具时才消耗恢复预算。到达迭代边界不追加调用。

## 验证

运行 pytest 覆盖 tests/unit_tests/core/events、agent/react_agent、core/single_agent 和 harness/test_model_anomaly_detection_rail.py。另用真实 V2 包验证三次连续软停、会话隔离和无订阅输出一致性。结构化事件和非文本消息不进行文本裁剪。
