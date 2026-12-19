---
id: B_20261204_1124_affinity-stream-usage
title: 亲和模式流式响应丢失 usage
type: B
author: MengHan18
author_email: hanmeng22@huawei.com
modules:
  - openjiuwen/core/foundation/llm
  - openjiuwen/core/single_agent
files:
  - openjiuwen/core/foundation/llm/model_clients/base_model_client.py
  - openjiuwen/core/foundation/llm/model_clients/openai_model_client.py
  - tests/unit_tests/core/foundation/llm/test_openai_affinity_gateway.py
  - tests/unit_tests/core/single_agent/test_context_usage_events.py
designs: []
design_note: 修复现有 usage 传播契约；用户方案位于工作区 docs_design/D-bug/D3-261204一体机算力亲和usage/02方案/一体机亲和模式usage修复方案.md，未注册独立 D 标识。
---

# 亲和模式流式响应丢失 usage

## 现象与根因

启用 extensions.kv_cache.mode=affinity 后，回答可以完成，但任务结束没有实际 token 消耗。亲和 HTTP 流使用的 `_parse_gateway_stream_line()` 在 choices 为空时直接丢帧，且没有读取 usage；因此独立 usage 尾帧及正文同帧 usage 都丢失。标准 SDK 流原本支持 usage 尾帧。

缺少 usage_metadata 后，ReActAgent 不产生 llm_usage，下游无法生成本轮的真实用量。请求端在选择两条传输路径之前已经默认补 include_usage，本次缺陷位于响应解析。

## 修复决策与契约

- 由 BaseModelClient 提供公开的 `parse_openai_usage_metadata()`，SDK 对象和 HTTP 字典均使用已有 cache/reasoning/cost 提取规则。字典的 cost/usage_cost 子对象在转换边界补齐属性访问；受保护的提取方法只在所属基类内部调用。
- 亲和解析器先读取 usage，允许 content 为空的 usage chunk。正文同帧 usage 同样保留；响应 model 优先，缺失时使用请求模型名。
- 保持现有 chunk 合并、ReAct 与下游协议。usage 尾帧用中性 finish_reason，不能覆盖正文结束原因；同次模型流的累计 usage 不逐帧相加。
- 无 usage 不伪造实际零消耗。整次只有 usage 而没有任何模型输出时，仍触发原有无模型输出错误。

这次是独立的解析遗漏修复，不替代 [响应模型名优先修复](B_20261105_1628_llm-usage-model-name-response-first.md)；该记录的响应模型名优先规则继续有效。

未采用在前端补估算值或关闭 affinity 的做法，因为两者都无法修复计量数据丢失；未新增 ModelClient，避免为现有响应解析缺陷扩大协议和配置范围。

## 回归证据

比较基线：develop 为 0214436a4，release/v0.1.22 为 4e8a598d3；候选为各自 kvc/fix/affinity-stream-usage-* 分支的工作区差异。使用 core 既有 .venv（Python 3.11.15、OpenAI SDK 2.24.0），通过 PYTHONPATH 分别指向对应候选源码。

修复前新增用例确认独立尾帧返回 None、正文同帧 usage_metadata 为 None。修复后以下三个现有文件在两条线上各通过 93 项：

```text
python -m pytest tests/unit_tests/core/foundation/llm/test_openai_affinity_gateway.py tests/unit_tests/core/foundation/llm/test_cache_token_usage.py tests/unit_tests/core/single_agent/test_context_usage_events.py -q -o addopts=
```

覆盖 SSE、错误 Content-Type 的兼容 SSE、普通 JSON、正文/工具调用、独立和同帧 usage、缓存显式零值、成本对象、累计 usage 去重及原有错误处理。测试中 HTTP/SDK 被替身隔离，不访问真实模型。

后续增加 `test_react_stream_emits_usage_from_affinity_tail`，验证真实 ReAct 消费解析后的尾帧，只产生一次 llm_usage，input=100、output=5、total=105，并保留正文。该用例在 develop 和 release 均单独通过，各有 1 项（原 93 项以外）。

## 防错依据与边界

响应帧有无 choices 不能单独决定有无业务数据：usage 独立于正文，必须先解析。此约束已由解析器注释和上述回归锁定，无需增加全仓规则或新公共 schema。

未完成真实一体机、浏览器实时展示或历史回放验收。模型服务若未返回 usage，core 无法恢复实际消耗。Swarm 固定依赖 SHA 的升级需要修复形成可获取提交；源码测试不证明正式锁文件安装已完成。

Swarm develop 与 releases/0.2.10 分别使用对应修复 core 源码运行 test_deep_adapter_stream_end_final.py、test_session_token_usage.py，各通过 35 项。这是源码组合下的消费回归，未更新或验证正式 uv 锁文件安装。用户明确要求先推送 core 到 origin，合入 upstream 后再考虑 Swarm 依赖更新。

标准 SDK 兼容回归：两条线上分别执行 `python -m pytest tests/unit_tests/core/foundation/llm/test_openai_model_client.py -q -o addopts= -k "stream or usage"`，各通过 9 项、未选中 60 项。连同上述 93+1 项，core 每条线共验证 103 项；均无失败，只有现有 Pydantic 配置弃用警告。

## 2026-12-04 G.CLS.11 整改

初版将共用转换函数放在 OpenAI client 模块顶层，直接调用 BaseModelClient 的五个受保护提取方法，门禁报告类外 protected-access。整改将同一组装逻辑移回 BaseModelClient，通过公开类方法 `parse_openai_usage_metadata()` 供亲和解析器与 SDK 流使用。各字段映射、零值与缺失值处理不变；没有批量重命名既有提取方法，也没有使用忽略规则绕过检查。

此次变更仍归属于本缺陷，不创建重复故障档案。门禁的五处类外调用已移除，完整门禁结果以远端重新检查为准；本地不运行仓库禁止的静态检查工具。
