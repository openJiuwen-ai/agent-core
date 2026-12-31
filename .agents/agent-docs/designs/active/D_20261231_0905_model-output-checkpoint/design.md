---
id: D-20261231-0905-model-output-checkpoint
type: D
title: 单次模型调用的输出检查与受控恢复
slug: model-output-checkpoint
stage: active
status: in-development
reviewers: []
created: 2026-12-31
updated: 2026-12-31
domain: core
scope: 单次模型调用的输出检查与受控恢复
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
---

# 单次模型调用的输出检查与受控恢复

## 接入边界

业务宿主通过总线的可选 output_subscriptions 返回当前有效订阅和资源上限。没有宿主、没有授权订阅或开启结构化流式事件时沿用原路径。结构化事件可能重复携带文本，本版本不拦截这种流。

ReActAgent 仅在模型尝试、输出与收尾、主循环恢复三处接入。先运行原有检查器，再在检查链末尾读取原始片段。每次尝试都重新创建窗口和任务。每个通道按 Unicode 码点独立计数。消费方持有唯一写出权，读取任务在同一个异步上下文中迭代和关闭上游。

## 事件合同

model.output.checkpoint 使用普通 matcher 按宿主分配的订阅标识匹配。scan 订阅可用 ops.model.read_output 读取授权快照，再用 schedule_checkpoint 设置绝对位置、state 及本次 background_input。background=True 在成功转发到 CORE 且处理器正常返回后立即创建任务。同一订阅在该任务中再次通过总线收到 background。后台仅可通过 completed_state 回填独立结果，后续扫描按任务标识消费。事件返回值为 None。

hold_output 在扫描时登记待写后缀，在后台则等待消费方确认当前可暂存位置。只暂存命中通道。有效 soft_stop 必须匹配持有者、证据、已复查的最新位置和原始范围。正常结束、超时、包失效或队列超限时按序补发。主请求取消时释放资源且不再写出。

[实现与验证](../../../feature-impl/F_20261231_0905_model-output-checkpoint.md)
