# 跨归档压缩召回被大体积归档挤占，早期小归档召不回

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-23 |
| 严重程度 | 高：多代压缩后追问早期对话，`recall_compressed_context` 省略 `memory_id` 时反复返回无关的大体积归档（如 PPT 技能文档），模型误判“信息已丢失” |
| 范围 | `processor/forked/compressor/recall/bm25.py`、`processor/forked/compressor/recall/retriever.py`、`processor/forked/compressor/base.py` |
| 测试基线 | `tests/unit_tests/core/context_engine/test_compression_recall.py`、`tests/unit_tests/harness/test_compression_recall_tool.py`（执行结果见「验证」） |
| 关联 spec | [[S_05]]（不变量 4、11、12） |

## 现象

会话 `officeclaw_4428459672297003e6ebe8a7`（2026-12-15，`mode=flash`）：多轮对话 + 4 个 PPT 任务 + `glm-5.3`(300k) → `glm-5.2`(196k) 切换，共 4 次压缩。追问早期《鬼城诡事》、杭州山间老平房 120㎡ 民宿时，13 次 `recall_compressed_context`（均未传 `memory_id`）前两个片段反复是 `013302` / `014518` 两个 PPT 归档（`相关度 1.00`，6–7k token 即占满 8,000 预算），模型据此回答“信息丢失 / 无法确认”。

证据边界：日志包不含磁盘 `compression_recall/` 实件，`turn_001`（民宿）、`turn_002`（小说）仍在 `012323` 归档中是按 `turn_000..003` 连续编号的推断；若现场 `turns.jsonl` 缺这两轮，则还存在写盘问题，需另查 `archive.py`。

## 根因

1. **主因（confirmed）— 跨归档排序**：
   - `bm25.tokenize` 对中文同时输出全部单字与 2-gram 且等权，长文档中常见单字（小/说/总/结/改/造/房/子）高频撞字，得分远高于真正命中短语的小归档。
   - `_recall_all_archives` 逐归档调用 `_search_archive`，再把每个归档的 chunk 分各自除以本归档最高分：每个归档的 Top-1 都是 `1.00`；并列后回退到跨语料不可比的 `raw_score`，体量大的归档系统性靠前。
   - 8,000 token 预算下 1–2 个 ~3,000 token 的无关 chunk 即占满，早期小归档被挤出。
2. **次因（probable，放大器）— marker 不透传**：`_wrap_memory_block` 只写最新一次 `[[COMPRESSION_RECALL: id=...]]`，二次及以后压缩不提取旧记忆块里的历史 id；`S_05` 不变量 4 当时也未界定多代保留。

## 决策

- `bm25.py` **新增** `_tokenize_query_weights` / `rank_bm25_weighted`（仅查询侧加权：ASCII 词与 CJK 2-gram `1.0`，多字中文串内单字 `0.2`，独立单字 `1.0`，零依赖）。`tokenize`、`rank_bm25` 默认行为不动（被 TTSE `bank/index.py`、RSI `ppt_opt` 评测工具 `eval_tools.py` / `probe_runner.py` 共享）。
- `retriever._recall_all_archives` 重构为全局语料：阶段一全局轮次 BM25（每归档 ≤ `TURN_TOP_K`(2)，全局 ≤ `MAX_GLOBAL_MATCHED_TURNS`(8)，阈值 `0.3 × 全局最高`）；阶段二全局 chunk BM25，仅一次全局归一化，排序 `(-score, -raw_score, memory_id, chunk_id)`；`_apply_budget(diversify_archives=True)` 先为每个过阈值归档预留最高分 chunk，再按全局排序补齐。`DEFAULT_MAX_CONTENT_TOKENS` 不变。
- `_recall_single_archive` 与 `_search_archive` 保持原逻辑（显式 `memory_id` 路径零行为变更）。
- `base.py`：`collect_previous_recall_ids` 只扫 `span.messages_to_compress` 中以 `<memory_block` 开头的用户消息、且仅限 `<memory_block_*>` 边界内的 marker；`merge_recall_ids` 旧→新保序去重、合并新 id、保留最近 `MAX_RETAINED_RECALL_IDS = 12` 个。不扫 `preserved_prefix`（`CurrentRoundCompressor` 的旧 dialogue/round 块留在 prefix 中，扫它会重复拷贝）。
- 单字回退权重 `0.2` 是经验初值，不是最优性证明。对照“老平房民宿”散落单字夹具，短文档/散落文档得分比在权重 `1.0 / 0.5 / 0.2` 下约为 `3 / 5 / 12` 倍；回归用例对权重不敏感（`0.5`、`1.0` 下仍通过，真正起作用的是全局排序），后续若出现单字噪声误命中，再用真实归档调参。

## 拒绝的方案

| 方案 | 拒绝原因 |
|---|---|
| 调大 `DEFAULT_MAX_CONTENT_TOKENS` | 不治本，易撑爆小窗口再次触发压缩 |
| 引入向量检索 / Embedding / LLM Reranker | 违背零外部依赖，新增部署与计费成本 |
| 只改压缩 prompt 要求模型保留旧 id | 概率性失效；纯时间戳 id 仍无法按主题定位 |
| 对 PPT / `style-index.md` 写黑名单 | 特例特修，其他大文档归档同样复现 |
| 直接改 `tokenize` / `rank_bm25` 的单字权重 | 波及 TTSE、RSI 评测等共享调用方 |
| 在 `manifest.json` / 工具响应头增加多轮主题摘要清单 | 本期全局 BM25 已可闭环；会扩大到 `archive.py` 与 `harness/tools/compression_recall.py`，后续按需另立 |

## 验证

```text
.\.venv\Scripts\python.exe -m pytest tests/unit_tests/core/context_engine/test_compression_recall.py tests/unit_tests/harness/test_compression_recall_tool.py -o addopts=""
```

| 用例 | 覆盖 |
|---|---|
| `test_recall_across_archives_small_exact_chinese_beats_large_noisy_archive` | 大体积噪声归档不再压过含目标短语的小归档；全局 Top-1 `score≈1.0`，噪声 chunk `<1.0` |
| `test_recall_across_archives_budget_reserves_archive_diversity` | 8,000 预算内，另一归档的首命中不被同一归档的第二块挤出 |
| `test_recall_across_archives_many_turns_keeps_target_turn_in_candidates` | 阶段一全局上限 8、每归档 ≤ 2，目标轮次不被挤出候选 |
| `test_rank_bm25_weighted_prefers_chinese_bigram_over_scattered_unigrams` | 加权规则；纯单字、ASCII 标识符仍命中；`tokenize` / `rank_bm25` 默认行为不变 |
| `test_wrap_memory_block_preserves_previous_recall_markers` | Dialogue / RoundLevel：旧 id 保序去重保留，工具正文假标记不提取，上限 12 |
| `test_current_round_compressor_keeps_prefix_markers_without_duplication` | prefix 中的旧 id 不被拷进新 `<memory_block_current>` |

执行结果（2026-12-23）：验收命令 **64 passed**；`tests/unit_tests/core/context_engine` 全量 **649 passed**。

先红后绿：新增 6 个用例（`test_wrap_memory_block_preserves_previous_recall_markers` 含 2 个参数化）在未改实现前均失败，实现后全部通过。

## 已知遗留

- 阶段一全局上限 8 / 每归档 2 是有意的 IO 边界：归档与匹配轮次极多的会话里，次相关轮次仍可能在进入 chunk 排序前被截掉。
- 保留 12 个 marker 后更早的归档不再有 marker，只能靠省略 `memory_id` 的全局检索召回；纯时间戳 id 没有主题标签，模型无法据此精确定位。
- 修复前已产生的会话，历史归档 marker 已在摘要中丢失，不可恢复，但全局检索对旧归档同样生效。
- 子代理 `MessageSummaryOffloader` 的 `code=199003`、`code` 模式未传 `context_engine_config`、`SessionMemoryCompressor` 不在本修复范围。
