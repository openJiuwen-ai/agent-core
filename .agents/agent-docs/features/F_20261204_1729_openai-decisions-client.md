---
id: F_20261204_1729_openai-decisions-client
title: OpenAI Decisions 原生调用与下游适配
type: F
author: doujzc
modules:
  - openjiuwen/core/foundation/llm
files:
  - openjiuwen/core/foundation/llm/decisions.py
  - tests/unit_tests/core/foundation/llm/test_openai_decisions_client.py
designs: []
design_note: "按已确认的跨仓拆分实施，接口边界见对应 spec。"
---

# OpenAI Decisions 原生调用与下游适配

Computer Use 需要从同一份观察中一次取得多个候选选择。Core 公开原生客户端，复用已有的编码错误处理和 OpenAI SDK 提供的请求与结果类型。新版 OpenAI SDK 通过可选依赖安装。Computer Use 维护普通语言模型的候选提示词、答案解析和委托会话。

下游需要验证原始候选 ID，读取实际返回的 token 用量，并兼容省略可选信息的网关。`create_raw()` 直接读取本次 HTTP 响应的 JSON。类型化调用与原始调用都使用同一个 SDK 资源。[接口规约](../specs/foundation_llm/S_01_openai-decisions.md)

在 macOS、Python 3.11 下，模型层行为测试通过 941 项、跳过 3 项。OpenAI SDK 3.57.0 和 3.63.0 均通过了多题同请求、原始及类型化返回、认证隔离、连接归属、取消与 HTTP 错误回归。协议测试使用本地传输，未调用线上模型。
