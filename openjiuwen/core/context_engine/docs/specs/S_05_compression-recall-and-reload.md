# Compression recall and reload

## 元信息

| 项 | 值 |
|---|---|
| 类型 | spec |
| 关联模块 | `schema/config.py`、`harness/tools/compression_recall.py`、`core/context_engine` recall 实现（`recall/bm25.py`、`recall/retriever.py`）、`processor/forked/compressor/base.py`（marker 写入）、`processor/forked/base.py`（filesystem 卸载写盘）、`processor/offload_text.py`、`harness/prompts/sections/reload.py` |
| 最近一次修订日期 | 2026-12-23 |
| 关联 bugfix | B_01_offload-readable-text.md、B_02_compression-recall-cross-archive-ranking.md |

## 范围 / 边界

- `CompressionRecallConfig` 与 `ContextEngineConfig.compression_recall_config`。
- 工具 **`recall_compressed_context`**（`CompressionRecallTool` / harness 注册）。
- 消息 marker **`[[COMPRESSION_RECALL: id=...]]`** 与卸载 marker **`[[OFFLOAD: handle=..., type=..., path=...]]`**。
- forked filesystem 卸载的落盘产物（`.json` + `.txt`）与模型读回契约。
- `ContextProcessorRail` 对 recall/reload 的 prompt section 与 offloader 保护。

## 不变量

1. **Config 校验**：`chunk_overlap_tokens < chunk_size_tokens`（`CompressionRecallConfig` Pydantic validator）；否则配置无效。
2. **工具名稳定**：`recall_compressed_context` 为 ability key；启用 recall 时须注册对应 `ToolCard`。
3. **Protected tools**：启用 recall 时，`MessageSummaryOffloader`（或等价 offloader）的 `protected_tool_names` 必须包含 `recall_compressed_context`（rail 自动追加）。
4. **Marker 协议**：压缩替换后的占位/content 含 `[[COMPRESSION_RECALL: id=<memory_id>]]`；marker 常驻，recall 按 `memory_id` 检索归档（见 `tests/unit_tests/core/context_engine/test_compression_recall.py`）。多代递归压缩时，新记忆块保留历史 marker：`PrefixCompactProcessor._wrap_memory_block` 只扫描 `span.messages_to_compress` 中既有 `<memory_block_*>` 边界内的 `[[COMPRESSION_RECALL: id=...]]`（不扫 `preserved_prefix`，避免 `CurrentRoundCompressor` 重复拷贝；不扫工具输出/用户粘贴正文），按旧→新保序去重并与新 `memory_id` 合并，至多保留最近 `MAX_RETAINED_RECALL_IDS = 12` 个，每行一个标准 marker，新 id 在末位。更早的归档不再有 marker，仅靠省略 `memory_id` 的跨归档检索（不变量 11）召回。
5. **Reload**：`ContextEngineConfig.enable_reload=True` 时注入 reload prompt 段（`build_reload_section`），引导模型按 `[[OFFLOAD: ...]]` 的 `path` 用 `read_file` 读回；`OffloadMessageBuffer.reload(offload_handle, offload_type)` 可用但无 core 内调用方；False 时不注入（[[S_02]]）。
6. **实现位置**：recall 核心逻辑在 core；harness `compression_recall.py` 包装为 DeepAgent 工具；产品启用开关在 jiuwenswarm config（[[S_01]]）。
7. **卸载产物成对**：forked filesystem 卸载先写 `<prefix>_<handle>.json`（程序回读，格式不变），再写同名 `.txt`（模型读回）。`.txt` 写入成功时 marker `path` 指向 `.txt`；写入失败时 `path` 保持 `.json`。`OffloadMessageBuffer._filesystem_reload_paths` 只匹配 `.json`，`.txt` 不参与程序回读。
8. **`.txt` 可按行读回**：正文按 `str.splitlines` 拆行，单行超过 `OFFLOAD_TEXT_WRAP_BYTES`（= `GREP_MAX_COLUMNS - 20` UTF-8 字节）时在字符边界折行、不加续行前缀；前 `OFFLOAD_TEXT_HEADER_LINES`（3）行为文件头，只写与模型无关的事实。`GREP_MAX_COLUMNS` / `READ_FILE_MAX_*` 是 harness 工具限制的镜像（core 不 import harness），由 harness 侧 `tests/unit_tests/harness/tools/test_filesystem_tools.py::test_offload_text_mirrors_read_tool_limits` 钉住（core 单测不依赖 harness）。
9. **写盘失败判定**：`fs().write_file` 返回非成功状态码与抛异常同样视为失败并记 error 日志；`.json` 写失败时 forked `offload_messages` 返回 `None`，调用方保留原消息（既有策略，不回退 in_memory）。
10. **读取提示**：forked `MessageSummaryOffloader` 在 marker 前追加一行读取提示（正文行数、token 数、建议 `limit`）。建议 `limit` 由 `suggest_read_limit` 计算：单页 token 不超过该处理器的 `_add_message_token_threshold(context)`（随模型窗口变化），且不超过 `read_file` 自身 `len // 4` 预算的 80%，夹在 `[20, READ_FILE_MAX_LINES]`。提示是会话内容，换模型后只作参考。
11. **跨归档检索（省略 `memory_id`）语义**：`recall/retriever.py::_recall_all_archives` 把会话内全部有效归档当作**一个语料**，不再逐归档归一化：
    - 阶段一：合并所有归档的 `turns.jsonl`，做**一次**全局 `rank_bm25_weighted`（共享 IDF 与平均长度）；保留 `score > 0` 且 `>= TURN_SCORE_MIN_RATIO(0.3) * 全局最高轮次分` 的轮次，每归档至多 `TURN_TOP_K(2)`，全局至多 `MAX_GLOBAL_MATCHED_TURNS(8)`。`matched_turns[].score` 为相对全局最高轮次分的归一值。
    - 阶段二：加载候选轮次的 chunks，做**一次**全局 `rank_bm25_weighted`；每个轮次保留至多 `CHUNK_TOP_K(2)` 个正分 chunk；`score = raw_score / 全局最高 chunk 分`（**仅一次全局归一化**，`raw_score` 保留）；排序键 `(-score, -raw_score, memory_id, chunk_id)`。全局最高 chunk 的 `score` 恒为 `1.0`，其余归档的 chunk 严格低于或等于它，不再是“每个归档 Top-1 都是 1.00”。
    - 预算：`DEFAULT_MAX_CONTENT_TOKENS = 8_000` 不变；`_apply_budget(..., diversify_archives=True)` 先为每个归档里 `score >= 0.3` 的最高分 chunk 预留预算（一轮），再按全局排序补齐；返回顺序仍是全局排序。
12. **加权分词仅限召回**：`bm25.rank_bm25_weighted` 对查询加权——ASCII 词（含 `_` 拆分）与 CJK 2-gram 权重 `1.0`，长度 ≥ 2 的 CJK 串内单字权重 `unigram_fallback_weight`（默认 `0.2`，同一单字又独立出现取 `max`），长度 == 1 的独立 CJK 单字权重 `1.0`；文档侧仍用 `tokenize`。`bm25.tokenize` 与 `bm25.rank_bm25` 的默认行为**不得修改**（被 `agent_evolving/ttse` 与 `rsi/artifact_rsi/ppt_opt` 评测工具共享）；显式 `memory_id` 的 `_recall_single_archive` 继续使用 `rank_bm25` 与原预算逻辑。

## 接口契约

| 表面 | 契约 |
|------|------|
| `recall_compressed_context(...)` | `memory_id` 来自 marker；省略时按不变量 11 以会话内全部归档为单一语料做全局 BM25 检索 |
| Rail `before_model_call` | 根据 `CompressionRecallConfig.enabled` / reload 配置注入 prompt sections（`build_compression_recall_section` / `build_reload_section`）；`init` 只设置 `_recall_enabled` / `_reload_enabled`、注册 recall 工具并追加保护名 |
| 禁用 recall | 不注册工具、不追加 protected_tool_names、不注入 recall section |

## 数据结构

- 归档块分 chunk：`chunk_size_tokens`、`chunk_overlap_tokens` 控制存储与检索粒度。
- Session/context 内 memory id 与 marker 一一对应；改 id 格式是 breaking change。
- 归档路径：`<workspace>/context/<session>-<digest>_context/compression_recall/<memory_id>/`（`processor/forked/compressor/recall/archive.py`）。
- 失败降级：`RecallUnavailable` → 继续压缩但不写 marker；`ArchiveError` → 放弃压缩、保留原文（`processor/forked/compressor/base.py`、`recall/archive.py`）。
- 卸载产物：`<workspace>/context/<session>_context/offload/<prefix>_<handle>.json` 与同名 `.txt`（`processor/forked/base.py::_write_offload_to_file` / `_write_offload_text_file`）。`.txt` 文件头三行：`[OFFLOAD handle=... [tool=...] tool_call_id=...]`、`[original_chars=... total_lines=... max_line_bytes=... wrapped_lines=... wrap_bytes=...]`、正文起始行与折行说明；之后为正文。

## 与其它 spec 的关系

- Engine config：[[S_02]]
- Processor rail：[[S_03]]、[[S_06]]
- 卸载产物可读回缺陷归档：`docs/bugfix/B_01_offload-readable-text.md`
- 跨归档召回排序与 marker 保留缺陷归档：`docs/bugfix/B_02_compression-recall-cross-archive-ranking.md`
