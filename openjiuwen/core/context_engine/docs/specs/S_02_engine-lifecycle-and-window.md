# Engine lifecycle and context window

## 元信息

| 项 | 值 |
|---|---|
| 类型 | spec |
| 关联模块 | `openjiuwen/core/context_engine/context_engine.py`、`context/` |
| 最近一次修订日期 | 2026-12-22 |

## 范围 / 边界

- `ContextEngine` 生命周期：`create_context`、context 池、processor 实例化。
- `ModelContext` / `SessionModelContext` 上消息读写与 **get_context_window** 路径（触发 processor 链）。
- `ContextEngineConfig` 中与窗口相关的字段：`max_context_message_num`、`default_window_message_num`、`default_window_round_num`、`context_window_tokens`、`model_name` / `model_context_window_tokens`、OpenRouter 窗口拉取开关、`enable_tiktoken_counter`、`compression_recall_config`。
- 实例级 `register_window_mutator` / `clear_window_mutators`。

不管：单个 processor 内部压缩算法（见 [[S_03]]、[[S_04]]）。

## 不变量

1. **默认 token 计数**：`create_context` 未传 `token_counter` 时**默认不创建** `TiktokenCounter`；仅 `enable_tiktoken_counter=True` 才创建并后台 warm-up tiktoken 词表（不阻塞 event loop 首次 HTTPS），否则记录 `tiktoken counter disabled; using character-based token estimation` 并走字符估算。内容计价口径与实际发送给模型的内容一致，由 `token/content_pricing.py` 的共享函数统一定义，所有计数器（`TiktokenCounter`、`NativeTokenizerCounter`、`TiktokenModelCounter`、`StringLengthCounter`、`ContextUtils.estimate_tokens`）共用：结构化图片块（`image_url` / `image` / `input_image`）按像素尺寸估算（`token/image_tokens.py`，读图预算可覆盖），且不再进入文本通道；纯字符串内容、字符串片段与 `text` 块按原文计价（其中的 base64 data URL 同样按原文计入）；未知非文本 dict 块按 `sanitize_value_for_text` 消毒后的紧凑 JSON 计价。`content_sanitize` 仅用于摘要序列化、归档与未知非文本块，不参与模型可见纯文本的计价。`NativeTokenizerCounter.count()` 与其余 BPE 计数器一样经 `count_with_guard` 防护病态超长无分隔符文本（回退字符估算）。
   后台预热和直接构造成功加载默认编码后都发布同一缓存。加载器身份匹配时，新上下文直接复用编码，其他编码的失败冷却不影响该缓存。
2. **窗口 GET 是副作用入口**：processor 链在组装 `ContextWindow` 时运行；依赖「下一次 GET」的 API（如 FullCompact force）以此为准（[[S_04]]）。
3. **硬消息上限**：`max_context_message_num` 非空时，上下文消息数不得超过该值（ enforcement 在 context 层）。
4. **轮次窗口优先于消息数窗口**：当 `default_window_round_num` 与 `default_window_message_num` 同时有意义时，轮次语义优先（见 `ContextEngineConfig` docstring）。
5. **Callback 钩子**：`create_context` 等路径通过 runner callback 框架发射 `ContextEvents`；rail 在 `before_model_call` 检查 loop bailout 并抛 `AbortError`，tool-call pairing 修补由 `LLMStabilityRail` 负责，`on_model_exception` 只刷新 task state；不替代 engine 内 window 构建。

## 窗口解析

`ContextUtils.resolve_context_max` 的优先级：显式 `context_window_tokens`（作为 fallback）> `model_context_window_tokens` 配置映射 > 内置模型窗口表（`context_utils.py`，含 `glm-5.3-flash`、`deepseek-v4.1-flash-1017`）> OpenRouter 缓存 > `DEFAULT_CONTEXT_MAX_TOKENS`（200000）。

内置窗口表只录**原生窗口**；目录 SKU 标签（如 "4K"/"32K"）是平台服务上限，不是模型窗口，不得抄到 bare 名上——bare 名未经核实原生窗口一律不收录（落 200K 兜底 + OpenRouter 路径），仅当名字自带容量后缀（如 `qwen2.5-72b-32k`；日期后缀如 `-0528` 不算）才可携带该 cap。表命中会遮蔽 OpenRouter 元数据且无运行时纠正，故补条目前必须核实原生窗口（多源公开数据或官方文档）。部署侧服务上限（如目录 SKU 的 "128K" 标签）通过 `model_context_window_tokens` 配置（优先级 2）表达，不改内置表。

## 接口契约

| 操作 | 契约 |
|------|------|
| `create_context(context_id, session, processors=..., history_messages=..., token_counter=...)` | 创建或返回池化 context；processors 为 `(name, config)` 列表，由 engine 解析为 `ContextProcessor` 实例 |
| `get_context_window`（ModelContext 上） | 顺序执行已注册 processor → 应用 engine/window mutators → 返回 `ContextWindow` |
| `enable_reload`（config） | 为真时注入 reload prompt 段并提供 `OffloadMessageBuffer.reload(offload_handle, offload_type)`；模型按 `[[OFFLOAD: ...]]` 的 `path` 用 `read_file` 读回（[[S_05]]）；为假时不注入 |

## 数据结构

- **`ContextWindow`**：面向 LLM 的消息切片 + token 统计快照（见 `base.py`）。
- **`ContextStats` / usage 类型**：与窗口伴生的遥测；改字段语义须同步 usage 单测。

## 与其它 spec 的关系

- Processor 顺序与 forked：[[S_03]]
- FullCompact 触发：[[S_04]]
- Recall 归档存储：[[S_05]]
