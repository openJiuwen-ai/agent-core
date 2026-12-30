---
id: D-20261229-1821-chat-effort-templates
type: D
title: 自定义 Chat Completions 推理参数模板
slug: chat-effort-templates
status: in-development
stage: active
author: lizhiyuan
author_email: lizhiyuan65@huawei.com
reviewers: []
created: 2026-12-29
updated: 2026-12-29
domain: core
modules: [llm]
files: [openjiuwen/core/foundation/llm/reasoning.py]
scope: 自定义 Chat Completions 请求的推理参数编码
---

# 自定义 Chat Completions 推理参数模板

## 场景与选择

自建网关可以让不同模型共用一个地址。某条路由只接收 `reasoning_effort`，另一条同时要求 `thinking.type`。
当前自动规则按端点和模型匹配，有时会把用户填写的值归一化为其他档位。

当调用方明确选择模板时，由 Core 用固定字段组装 `ReasoningPlan`，保留用户指定的 API 值。
调用方负责模型选择、档位和持久化，使用默认值时跳过此入口。避免让调用方重复实现各套编码，也避免允许任意字段覆盖模型名、消息等请求内容。
保留原有 `ReasoningConfig` 自动匹配规则。显式模板只支持 Chat Completions 和 Anthropic Messages 两种协议。

## 区分 Chat Completions 和 Anthropic Messages

同一模型通过两个协议接入时，服务端可能要求不同的参数。例如，同样选择高档，Chat Completions 可以直接发送 `reasoning_effort=high`，Anthropic Messages 则可能需要 `thinking.type=adaptive` 和 `output_config.effort=high`。
调用方按请求协议选择相应的编码函数。两者各自校验允许的模板，避免把一种协议的字段传给另一种协议。合并 Messages 的推理档位时保留结构化输出使用的 `output_config.format`。

## 验收条件

通过内存 HTTP 传输分别检查流式和普通请求，验证每个模板的字段、值类型和嵌套位置。无效模板或值须在发出请求前失败。
SDK 应保留无关的额外字段，且不发送模板标识。

2026-12-29，需求方确认由 Core 和 JiuwenSwarm 分仓开发，自定义模型使用单项配置。详见[实施记录](../../../feature-impl/F_20261229_1821_chat-effort-templates.md)。
