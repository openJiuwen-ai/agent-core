---
id: S_01_openai-decisions
title: OpenAI 原生 Decisions 客户端
type: S
author: doujzc
modules:
  - openjiuwen/core/foundation/llm
files:
  - openjiuwen/core/foundation/llm/decisions.py
---

# OpenAI 原生 Decisions 客户端

`openjiuwen.core.foundation.llm.decisions.OpenAIDecisionsClient` 对接 OpenAI SDK 的 Decisions 资源。一次调用向同一份输入提交一组原生问题。调用方给出模型、输入、问题和可选的提示缓存参数，服务端按题返回答案或拒答。

- `create()` 提供 SDK 的类型化结果。`create_raw()` 提供原始 JSON，保留扩展字段与服务端字段缺失的事实。
- API base 包含版本前缀。显式传入的密钥只用于该端点，传入 `None` 适配无鉴权网关。
- 客户端持有自行创建的 HTTP 连接池。传入已有连接池时，其生命周期由调用方管理。取消和 HTTP 错误向调用方传播，默认请求重试次数为零。

可运行的请求示例见[模型 API 文档](../../../../docs/zh/2.开发指南/API文档/openjiuwen.core/foundation/llm/llm.md)。
