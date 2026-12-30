---
id: S_01_chat-effort-templates
type: S
title: 自定义 Chat 推理参数编码契约
author: lizhiyuan
author_email: lizhiyuan65@huawei.com
modules: [llm]
files: [openjiuwen/core/foundation/llm/reasoning.py]
---

# 自定义 Chat 推理参数编码契约

`openjiuwen.core.foundation.llm` 导出两个模板构建函数、返回类型 `ReasoningPlan` 和合并函数 `apply_reasoning_plan`。

## Chat Completions

1. `build_chat_effort_plan(template, value, *, disabled=False)` 返回独立的 `ReasoningPlan`，不读写模型配置，不访问网络。仅适用于显式选择模板的 Chat Completions 请求。
2. 调用方确保没有其他推理控制项，再用 `apply_reasoning_plan` 合并至请求配置。模板名、关闭标志不进入请求。表中的 `v` 表示调用方传入的字符串，保留大小写。
3. 字符串值匹配 `[A-Za-z0-9._-]{1,64}`，预算另须匹配 `[1-9][0-9]{0,8}`。未知模板、非法参数类型、无效值或不支持的关闭组合触发 `MODEL_INVOKE_PARAM_ERROR`。

| 模板 | 开启时发送 | 关闭时要求及结果 |
|---|---|---|
| openai | `reasoning_effort=v` | 同字段传入网关要求的关闭值 |
| deepseek | `thinking.type=enabled` 和 `reasoning_effort=v` | 输入 `disabled`，仅发 `thinking.type=disabled` |
| zai | 同 deepseek，另加 `thinking.clear_thinking=false` | 同 deepseek |
| qwen | `enable_thinking=true` 和 `reasoning_effort=v` | 输入 `false`，仅发 `enable_thinking=false` |
| openrouter | `reasoning.effort=v` | 同字段传入关闭值 |
| together | `reasoning.enabled=true` 和 `reasoning_effort=v` | 输入 `false`，仅发 `reasoning.enabled=false` |
| string-thinking | `thinking=v` | 同字段传入关闭值 |
| thinking-budget | `thinking_budget` 为整数 | 拒绝关闭 |
| vllm | 拒绝开启 | 输入 `false`，仅发 `chat_template_kwargs.enable_thinking=false` |

显式 `vllm` 模板将顶层和 `extra_body` 中的 `chat_template_kwargs` 合并到 `extra_body.chat_template_kwargs`，保留其他选项。两处已有同名字段时沿用 Chat 客户端的优先级，顶层优先。仅当 `override=True` 时，模板才覆盖已有的 `enable_thinking`。自动匹配的计划保留原有的整项合并规则。

`extra_body.chat_template_kwargs.enable_thinking` 显式设为 `false` 或 `true` 时，解析器忽略模型级 `reasoning` 并返回 `REASONING_CONFIG_IGNORED` 警告。仅提供其他嵌套选项或开关为 `None` 时，仍允许自动匹配。

## Anthropic Messages

自定义 Messages 请求使用 `build_anthropic_effort_plan(template, value, *, disabled=False)`。它返回独立的 `ReasoningPlan`，沿用上述字符串约束和错误码。两类协议的模板不能混用。

| 模板 | 字段与使用限制 |
|---|---|
| anthropic | `thinking.type=adaptive` 和 `output_config.effort=v` |
| anthropic-deepseek | `thinking.type=enabled` 和 `output_config.effort=v` |
| anthropic-zai | `thinking.type=enabled` 和顶层 `reasoning_effort=v` |
| anthropic-budget | `thinking.type=enabled` 和整数 `thinking.budget_tokens`，预算至少 1024、最多九位、无前导零且小于 `max_tokens` |
| anthropic-qwen | 仅支持关闭，要求 `value="false", disabled=True`，仅发送顶层布尔值 `enable_thinking=false` |
| anthropic-qwen-budget | 顶层整数 `thinking_budget`，输入一至九位无前导零的正整数，拒绝关闭 |

`anthropic`、`anthropic-deepseek`、`anthropic-zai` 和 `anthropic-budget` 关闭时均要求 `value="disabled", disabled=True`，只发送 `thinking.type=disabled`。只有 `anthropic` 和 `anthropic-deepseek` 显式模板在设置强度时将两处 `output_config` 合并到顶层，保留 `format`。两处已有同名字段时沿用 Messages SDK 的优先级，`extra_body` 优先。仅当 `override=True` 时，模板才覆盖已有的 `effort`。自动匹配的推理计划仍将 `output_config` 整体保留或替换。

[验证依据](../../feature-impl/F_20261229_1821_chat-effort-templates.md)
