# openjiuwen.core.context_engine.config

## `CompressionRecallConfig`

```python
class openjiuwen.core.context_engine.CompressionRecallConfig(
    enabled: bool = False,
    chunk_size_tokens: int = 3000,
    chunk_overlap_tokens: int = 300,
)
```

压缩原文归档与召回的 ContextEngine 级配置。启用后，压缩器在压缩前会把被替换的
原始消息归档，Harness 同时注册 `recall_compressed_context` 工具，模型可按需
找回被压缩掉的内容。

**参数：**

- `enabled`：是否启用压缩原文归档与召回。默认 `False`。
- `chunk_size_tokens`：归档检索块的目标 token 数。必须大于 `0`，默认 `3000`。
- `chunk_overlap_tokens`：相邻检索块重叠的 token 数。必须大于 `0` 且小于
  `chunk_size_tokens`，默认 `300`。

## `PtlFallbackConfig`

```python
class openjiuwen.core.context_engine.PtlFallbackConfig(
    enable_pure_code_truncate: bool = False,
    phase_a_timeout_s: float = 0.0,
    max_retries: int = 3,
    truncate_target_ratio: float = 0.8,
    keep_last_rounds: int = 1,
    archive_dropped_rounds: bool = True,
    marker_template: str = "...",
)
```

模型返回 prompt-too-long（PTL，上下文超限）错误时的兜底策略。

阶段 A 是既有的恢复路径，复用已配置的 LLM 压缩器，始终先执行。阶段 B 为纯代码截断，
不调用模型，按“用户消息 → 最终 assistant 回复”的完整对话轮从旧到新整轮丢弃，最新
`keep_last_rounds` 轮永不丢弃。仅有单轮且仍然超限时，改为丢弃该轮内最旧的完整
工具调用对（assistant `tool_calls` + 对应 `tool` 结果），保证工具调用配对完整。
截断处会插入一条 `[CONTEXT_TRUNCATED]` 标记，提示模型该段历史已被移除。

`enable_pure_code_truncate` 默认为 `False`，即阶段 B 默认关闭。关闭时，PTL 错误按原流程
处理：只尝试一次阶段 A 压缩，若仍未恢复则原样抛出模型异常。开启后，阶段 A 返回 noop、
失败或超时会转入阶段 B；阶段 A 在每个 agent 轮次内最多尝试一次。

> `ptl_fallback_config: null`（未配置）与 `enable_pure_code_truncate: false` 都只执行
> 阶段 A：前者表示能力不存在或已卸载，后者表示能力存在但阶段 B 显式关闭。可通过
> `ContextEngine.ptl_fallback_state()` 区分 `absent` / `disabled` / `enabled`
>（`enabled` 表示阶段 B 已开启）。

当 provider 报错中的上限不大于固定 system/工具开销时，阶段 B 会拒绝截断并保留原错误，避免无意义地丢弃历史。

**参数：**

- `enable_pure_code_truncate`：阶段 A 未改变上下文后是否执行阶段 B 截断。默认 `False`。
- `phase_a_timeout_s`：单次阶段 A 压缩的超时秒数。仅在阶段 B 开启时生效；`0` 表示不设
  阶段 A 专用超时，阶段 B 关闭时只允许为 `0`。`0` 不是无限等待：阶段 A 仍受模型客户端
  超时、流式首包/空闲超时和用户取消约束。超时后转入阶段 B。
- `max_retries`：阶段 B 开启时每个 agent 轮次允许的恢复重试次数，范围 `1..10`。默认 `3`。
  阶段 B 关闭时重试预算保持原有的一次。跨阶段恢复（阶段 A 成功但重试仍超限）至少需要
  两次重试预算；设为 `1` 时只有同一次恢复内的阶段 A 失败才能进入阶段 B。
- `truncate_target_ratio`：阶段 B 的目标水位为 `上限 × ratio ** attempt`，重复失败时
  逐次收紧以保证每次都有进展。默认 `0.8`，取值范围 `(0, 1]`。
- `keep_last_rounds`：永不丢弃的最新完整对话轮数。默认 `1`。
- `archive_dropped_rounds`：丢弃前是否尽力归档被删除的消息（归档失败不阻塞截断）。
  归档遵循 `compression_recall_config` 的约定：仅当 `enabled` 为 `True` 时写入，并使用其中
  的 `chunk_size_tokens` / `chunk_overlap_tokens`；本开关可在此基础上额外关闭归档。
  默认 `True`。
- `marker_template`：截断标记文本，仅支持 `{rounds}` 和 `{tokens}` 占位符。

## `ContextEngineConfig`

```python
class openjiuwen.core.context_engine.ContextEngineConfig()
```

上下文引擎的完整配置。

**参数：**

- `max_context_message_num` (`int | None`)：单个 context 允许的消息总数硬上限。
  若截断点将工具调用与其结果拆开，该组剩余的工具结果也会被丢弃，因此实际
  保留的消息数可能小于上限。
  恢复历史时，开头缺少对应工具调用的孤立工具结果也会被移除。
  默认 `None`，表示不限制。
- `default_window_message_num` (`int | None`)：未显式指定窗口大小时保留的最新
  消息数量。默认 `None`，表示不按消息数截断；设置时必须大于 `0`。
- `default_window_round_num` (`int | None`)：窗口保留的最新完整对话轮次数。
  设置后先于按消息数截断生效。默认 `None`，表示不按对话轮截断。

两者均为 `None` 时，`get_context_window()` 不做任何窗口截断，返回完整对话
历史（仅受 `max_context_message_num` 缓冲区上限和上下文处理器的卸载/压缩
影响）。
- `enable_reload` (`bool`)：是否启用被卸载内容的 reload 协议。默认 `False`。
- `context_window_tokens` (`int | None`)：运行模型支持的总上下文窗口 token 数，
  供阈值计算和压缩遥测使用。默认 `None`。
- `model_name` (`str | None`)：上下文使用的模型名。默认 `None`。
- `model_context_window_tokens` (`dict[str, int] | None`)：模型名到上下文窗口
  token 数的显式映射。默认 `None`。
- `enable_openrouter_model_context_window_tokens` (`bool`)：是否从 OpenRouter
  获取模型窗口元数据。默认 `False`。
- `openrouter_request_timeout` (`float`)：请求 OpenRouter 元数据的超时时间，
  单位为秒。默认 `3.0`，必须大于 `0`。
- `compression_recall_config` (`CompressionRecallConfig`)：压缩原文归档与召回
  策略。默认创建一个关闭状态的 `CompressionRecallConfig`。
- `enable_context_debug` (`bool`)：上下文处理器统一调试开关。开启后各处理器在
  流水线各阶段（阈值检查、分段、压缩重试、前后对比）落盘 JSONL 调试记录。
  默认 `False`，关闭时无额外开销。
- `context_debug_dir` (`str | None`)：调试记录存放目录。为 `None` 时依次回退到
  环境变量 `OPENJIUWEN_CONTEXT_DEBUG_DIR` 和默认目录
  `{workspace}/context/{session_id}_context/context_debug/`。默认 `None`。
- `ptl_fallback_config` (`PtlFallbackConfig`)：模型返回上下文超限错误时的兜底策略。
  默认创建一个关闭状态的 `PtlFallbackConfig`。

显式的 `context_window_tokens` 和 `model_context_window_tokens` 优先于远端
OpenRouter 元数据。

**样例：**

```python
from openjiuwen.core.context_engine import (
    CompressionRecallConfig,
    ContextEngineConfig,
)

config = ContextEngineConfig(
    default_window_round_num=10,
    context_window_tokens=128_000,
    compression_recall_config=CompressionRecallConfig(
        enabled=True,
        chunk_size_tokens=3000,
        chunk_overlap_tokens=300,
    ),
)
```

> **说明**：KV Cache 亲和不属于 `ContextEngineConfig`，请通过 Agent 侧配置开启：
> `ReActAgentConfig.configure_kv_cache_affinity(enable_kv_cache_affinity=True)`。
