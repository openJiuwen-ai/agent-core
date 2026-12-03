---
id: B_20261203_1653_empty-text-provider-boundary
title: 模型请求空文本过滤与工具空结果语义保护
type: B
author: zmingh
author_email: sicilyzhu@foxmail.com
modules:
  - openjiuwen/core/foundation/llm
  - openjiuwen/core/foundation/tool
  - openjiuwen/core/single_agent
files:
  - openjiuwen/core/foundation/llm/utils/request_sanitizer.py
  - openjiuwen/core/foundation/llm/utils/responses_utils.py
  - openjiuwen/core/foundation/llm/model_clients/anthropic_model_client.py
  - openjiuwen/core/foundation/tool/base.py
  - openjiuwen/core/foundation/tool/mcp/base.py
  - openjiuwen/core/single_agent/ability_manager.py
designs: []
design_note: 修复已有消息内容与工具结果契约，无独立设计。
---

# 模型请求空文本过滤与工具空结果语义保护

## 现象与影响

客户截图为 Anthropic 上游 HTTP 400，文案为 `messages: text content blocks must be non-empty`。排查发现空模型/工具消息被主动补空 text，流式或非流式回放也会保留空 text；OpenRouter 缓存锚点会把只有工具调用的 assistant 空正文改成空 text 块。原有测试甚至要求空 tool_result 被补成空 text。

这些是确定的代码构造路径，不代表客户那次故障已唯一归因。原环境使用 GLM OpenAI 及其兼容 Messages 入口，对部分空 text 输入接受；未取得客户失败请求。

## 关联设计与当前契约

依据用户已确认方案及 [工具契约 S_05](../../specs/harness/S_05_tools-contract.md) 的模型文本/结构化工具结果分离规则。无独立设计；本次不改 181001、不改集群重试、ReAct 调度或历史存储。

## 根因与修复决策

- 复用 request_sanitizer，在 OpenAI 既有调用点及 Anthropic 最终参数边界清理消息内容；Responses 原生输入及 extra_body 覆盖也清理。只访问消息内容、嵌套 tool_result/output 和 Anthropic system，不扫描工具 input/arguments 等任意 JSON。
- 混合内容中的缺失/null/纯空白 text 过滤；整条模型返回为空时保留非空事实说明。工具结果为空时保留 ID，并据明确 is_error 或工具结构化状态表达成功/失败；未知状态不伪称成功。
- thinking/redacted_thinking、图片、工具配对、非空文本边界空格保持；只构造请求副本，不改输入历史、SDK 响应或原工具结果。重复处理不重复添加说明，KV 管理的 messages=[] 保持。
- Anthropic replay sanitizer 不再保存无效空 text；如果 metadata 仅包含无效空 text，回落正常正文，避免其覆盖有效正文。流式起始空缓冲仍可接收后续 delta，签名块不清理。
- 标准工具的纯空白输出使用既有成功/失败占位；失败无错误说明但存在载荷时，保留失败提示和载荷。McpToolResult 不再走无条件成功兜底。自定义 renderer 返回空内容时，复用默认渲染；裸 None 不再仅呈现字符串 None，而用未知状态说明。

未选择：只删除所有空消息（会丢结果及工具配对）、统一写成功（可能掩盖失败）、改写持久历史（扩大状态与恢复影响）、拆分所有错误码（超出本次范围）。补非空说明是本次结果可读性选择，不声称 Anthropic 官方禁止空工具结果；官方允许省略 tool_result.content。

## 验收场景

1. 两种协议同步/流式请求不携带本次覆盖位置的空 text；旧 metadata、显式嵌套 tool_result、OpenRouter 空缓存锚点、Responses 覆盖输入均受保护。
2. 成功、失败、结果缺失的事实保留；0、false、[]、{} 和其文本形式不当作缺失载荷。
3. 图片、工具参数中的空值、thinking 签名、工具调用 ID 与结果顺序不变。
4. 输入历史/原结果不变；连续规范化幂等；正常纯工具调用 assistant 不补文字。

## 回归证据与适用范围

基线为本地 4be62f48b76c72a0e2f9aa9731bc522a657817e8 的工作区候选。本机仅 Python 3.15，不满足项目 >=3.11,<3.14；候选源码和测试复制到 168 `/tmp/empty-text-fix-20261203`，使用 `/data/zhuming/jiuwenswarm/.venv/bin/python`（Python 3.11.16），设置 PYTHONPATH 为临时副本。运行服务和远端源码目录未覆盖。

初轮五组定向测试 200 passed。扩展至 foundation/llm、foundation/tool 及 AbilityManager 渲染测试时，旧 Responses 空用户消息断言失败（1258 passed，4 skipped）；该断言要求输出空 input_text，与修复目标冲突，已改为检查非空事实说明。修正后扩展回归 1261 passed、4 skipped。最后补充 OpenRouter 缓存边界用例后，空文本请求专项 36 passed；此前扩展回归中的其他生产代码未再修改。4 项跳过为原有可选测试，未使用真实客户模型。

以上是隔离环境、候选源码的单测与请求构造证据，不是客户真实上游或完整企业集群端到端通过。后续修改规范化规则、协议适配、结果渲染或依赖后应重跑相关测试。

## 防错模式与资料同步

原始执行状态、工具载荷与模型可读文本分离；空字符串不能推断成功或失败。只在已知协议内容字段规范化，禁止全局递归删除空值。S_05 同步自定义 renderer 空返回的兜底规则。

## 差异检视

逐项检查最终请求构造、流式回放、extra_body 覆盖和工具渲染；未发现本次范围内遗留的阻断问题。浏览器工作上下文 rail 使用原始 tool_result，失败说明前缀不会改写结构化载荷。未运行格式化器或静态分析工具。

## 遗留与后续

其他请求校验错误、空图片 URL、失配工具 ID 等不属于本次空文本修复的保证范围。
