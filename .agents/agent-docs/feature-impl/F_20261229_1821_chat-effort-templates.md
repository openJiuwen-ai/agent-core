---
id: F_20261229_1821_chat-effort-templates
type: F
title: 自定义 Chat 推理模板的实现与验证
author: lizhiyuan
author_email: lizhiyuan65@huawei.com
modules: [llm]
files:
  - openjiuwen/core/foundation/llm/reasoning.py
  - openjiuwen/core/foundation/llm/__init__.py
  - tests/unit_tests/core/foundation/llm/test_reasoning_resolver.py
  - tests/unit_tests/core/foundation/llm/test_openai_request_encoding.py
designs: [D-20261229-1821-chat-effort-templates]
---

# 自定义 Chat 推理模板的实现与验证

[设计](../designs/active/D_20261229_1821_chat-effort-templates/design.md) · [接口约定](../specs/llm/S_01_chat-effort-templates.md)

## 选择与边界

JiuwenSwarm 自定义模型使用 Chat Completions 协议时，选定推理档位后可将 API 值和模板交给 `build_chat_effort_plan`。此入口独立于模型名称匹配，避免把网关规定的值再次转换。使用默认值时调用方跳过这一入口。
采用现有 `ReasoningPlan` 分离 SDK 参数和额外请求字段，尤其把 `reasoning.effort` 放在 `extra_body` 中，防止它被解析成自动推理配置。
关闭时，具有独立开关的模板只传开关。Chat Completions 的 `thinking-budget` 模板没有通用关闭语义，拒绝关闭请求。现有内置供应商规则保持不变。

## 验证

本次修改了 `tests/unit_tests/core/foundation/llm/` 下的两份测试文件。`test_reasoning_resolver.py` 覆盖参数解析和 Anthropic Messages 的 SDK 请求，`test_openai_request_encoding.py` 核对 Chat Completions 的 SDK 请求。下文的四文件回归还包括基线已有的 `test_reasoning_profiles.py` 和 `test_anthropic_model_client.py`，这两份文件未改动。

2026-12-29，在 Windows 的开发分支执行 `python -m pytest -q -o addopts= -p no:cacheprovider`，选中 `tests/unit_tests/core/foundation/llm/` 下的 `test_reasoning_resolver.py`、`test_openai_request_encoding.py`、`test_reasoning_profiles.py`，159 项通过。
OpenAI SDK 通过内存 HTTP 传输，比较同一模型指定模板前后的完整请求体。覆盖流式和普通调用、关闭组合及无效值。未连接真实模型服务。

2026-12-29，在 `release/v0.1.24` 基线复测同一组用例，159 项通过。

## Anthropic Messages 扩展

Messages 使用独立的 `build_anthropic_effort_plan`。自适应和 DeepSeek 模板通过 SDK 参数合并 `output_config.effort`，保留已有的输出格式。只有这两种显式模板启用按字段合并，自动匹配的预置模型继续沿用原先的整体保留或替换规则。智谱模板通过 `extra_body` 发送顶层 `reasoning_effort`。预算模板使用 `thinking.budget_tokens`，由现有客户端校验预算低于最大输出量。四种模板都支持关闭推理。

2026-12-29，开发分支把已有的 `test_anthropic_model_client.py` 纳入回归，共 325 项通过。回归用例验证预置模型的参数优先级。`test_reasoning_resolver.py` 中的 `test_explicit_anthropic_effort_on_wire` 使用内存 HTTP 传输检查 Anthropic SDK 的流式和普通请求，覆盖四种模板的开关、字段位置、类型、格式保留及非法输入。未连接真实模型服务。

2026-12-29，在 `release/v0.1.24` 工作树确认加载本版 Core 源码，复测上述四个文件，324 项通过。两版均覆盖本次新增的 32 项。开发分支另有一项流式用量统计测试，发布版基线中没有该用例。

## 自定义网关的开关与预算

为能分别接收嵌套开关、顶层开关和顶层预算的服务增加三种显式模板。两个开关仅接受关闭，避免用户选择不同档位却得到同一个布尔值。预算模板只发送整数预算。合并嵌套开关时保留已有的其他模板选项，不改变自动匹配的合并方式。通过流式和普通 SDK 请求核对最终字段、值类型和无效输入。

2026-12-29，Windows `release/v0.1.24`工作树使用本版源码复测上述四个测试文件，350 项通过。新增 26 项，覆盖两种协议的流式和普通 SDK 请求、布尔开关、预算上下界、非法组合，以及保留嵌套字段和自动匹配的优先级。内存 HTTP 测试验证发送内容，未验证服务商实际采用的推理强度。

## 显式模板与已有请求选项

Chat 客户端会将顶层模板参数移到 `extra_body`，Messages SDK 会用 `extra_body` 中的同名对象替换顶层配置。显式模板先合并两处已有字段，再写入开关或强度，避免丢失关闭开关、输出格式或推理档位。自动匹配的计划仍按原规则合并。

Windows 在本分支复测上述四个文件，360 项通过。内存 HTTP 测试覆盖流式和非流式请求、两处同时有配置的情况及 `override` 的两种取值。

## 显式关闭与模型自动推理配置

显式 `vllm` 模板把开关写入 `extra_body.chat_template_kwargs` 后，解析器曾漏掉这个开关，按模型配置再次生成开启参数。现在解析器检查嵌套的 `enable_thinking`，不会把其他模板选项当作推理开关。

2026-12-30，Windows 发布分支修复前新增 9 项用例，其中 6 项复现冲突。修复后用 `python -m pytest -o addopts="" --asyncio-mode=auto -p no:cacheprovider -q` 复测上述四个文件，369 项通过。流式和普通请求均通过内存 HTTP 传输核对，显式关闭时不再额外发送开启开关、预算或强度。未连接真实模型服务。
