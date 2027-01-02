---
id: B_20261223_1118_llm-log-content-in-sensitive-mode
title: 敏感模式下模型客户端日志仍记录对话内容
type: B
author: yangchunwanwusheng
author_email: wangshuo66_0630@qq.com
modules: [llm]
files:
  - openjiuwen/core/foundation/llm/model.py
  - openjiuwen/core/foundation/llm/model_clients/base_model_client.py
  - openjiuwen/core/foundation/llm/model_clients/openai_model_client.py
  - openjiuwen/core/foundation/llm/model_clients/responses_model_client.py
  - tests/unit_tests/core/foundation/llm/test_llm_log_sensitive_mode.py
  - tests/unit_tests/core/foundation/llm/test_responses_diagnostics.py
designs: []
design_note: 让调用日志遵守请求日志已有的敏感模式约定，无新增公开接口。
---

# 敏感模式下模型客户端日志仍记录对话内容

Refs: #2008。

## 现象与影响

敏感模式默认开启。请求前日志按该模式省略 `messages`、`tools`，但调用成功、失败和超时的日志仍写入它们，
非流式成功时还写入模型回答。内容进入 `llm.log` 和控制台。

## 根因与修复决策

只有 `BaseModelClient._build_request_params` 检查了 `UserConfig.is_sensitive()`。
增加 `BaseModelClient._content_log_fields`，敏感模式下省略内容字段，与请求前日志和 dev-stable 上
失败日志的做法一致（!4130）。非敏感模式输出不变。

`test_responses_diagnostics.py` 中三项读取日志内容的用例原先依赖默认模式记录内容，现显式在非敏感模式下运行。

## 回归证据与适用范围

Windows 11、CPython 3.11，以及 Linux 容器、CPython 3.12。新增 12 项，修复前敏感模式 6 项失败，修复后全部通过。
用本机假 OpenAI 服务和不可达端口核对过 `llm.log`。

基于 develop（a361b22b）重新验证，Windows、CPython 3.11。用同一套敏感模式和 Responses 诊断测试对照，原版 35 项通过、8 项失败，修复后 43 项通过。工具消息对象和字典两种输入均覆盖成功和失败日志。两种模式都过滤附件，只有非敏感模式保留工具正文。

## 遗留与后续

异常文本原样保留：服务端若在错误信息中回显请求内容，仍会进入日志。#2008 提到的重复事件和单条长度未处理。
