# 内容设计 · 搜索分支

> 阶段 2 的两条分支之一。判定见 `SKILL.md` 阶段 2：**用户只给了主题或大纲、没有提供素材**才走本分支；有素材一律走[素材分支](./content-material.md)，搜索强度由 `search_mode` 调节。

## 目标

以调研为主数据源，快速产出含 `## 已搜索来源` 的 `{output_dir}/outline.md`，交阶段 2 的图片全局准备与阶段 3 的页级 pptx 构建。逐页研究由 main agent 在阶段 3 按本页「研究查询」快搜完成。

## 原则

1. **先宽后深**：outline-planner 宽搜定骨架并写出大纲；深抓留给阶段 3 的 main agent，按搜索预算逐页快搜后构图。
2. **单一执行者**：main agent 先规划全本，再按冻结页序逐页绘制全部页面。
3. **主控只编排**：主控定级（`{research_depth}`）并把参数交给阶段 3 的 main agent，不代写研究。
4. **级别由主控定、预算由 main agent 逐页执行**：主控只传 L1/L2/L3；main agent 按 [pptx-writer](../pptx-writer.md) §五的预算表执行。

## 约束

- 主控不得代写研究；研究与构图由 main agent 按页序完成。
- 研究结论不写叙述文档：main agent 的快搜结论只在内存中组织，直接进构图。
- 证据不足须标「数据有限」，不得虚构；main agent 按 [pptx-writer](../pptx-writer.md) §七局部修复，预算用尽后记未完成并继续后续页，在交付摘要披露，不用短 stub 顶替。
- 大纲初版必须由 outline-planner 产出，主控不得自行生成、改写或补写。
- `内容概要` 不得出现「演讲备注 / 讲稿 / speaker notes」条目——那是备注通道；`speaker_notes: true` 时备注只能落在每页独立的 `- **演讲备注**：` 行。

## 流程

### 1. 宽搜

由 outline-planner 在生成大纲的同一次调用内完成：`source_material` 为空，`search_mode` = `auto` / `force_search`，它按自身的条件化调研流程筛选候选来源，并把可复用的 B+ 来源写入 `{output_dir}/outline.md` 的 `## 已搜索来源`，供下游去重。主控不单独发起一轮宽搜。

### 2. 生成大纲

Prompt 骨架见 [outline-planner Prompt](../prompts/outline-planner.md)。

#### 门禁

1. 独立 outline-planner 执行者完整读取 `{skill_root}/pptx-craft/references/outline-planner.md`，生成初版；Main Agent 只派发、等待、验收；`{outline_review}` 开启时还负责处理用户审阅。不得自行生成、改写或补写初版。指定名称不可用时创建同职责执行者；无子代理能力时明确报告后由 Main Agent 按同一契约继续。
2. 验收 `{output_dir}/outline.md` 存在、非空且文件名准确；`ppt_outline.md`、`## 幻灯片N` 等自由格式均失败。缺少独立执行者回传时不得判定完成。
3. `explicit_sequence` 时，页数、顺序与类型逐项匹配用户清单。其他模式：✅ 数严格模式等于 `{page_count}`，扩展模式（用户维度或结构非空且未指定页数）至少 `{page_count}`；`no_search` 仍标 ✅。首尾分别遵守 `{includeCover}` / `{includeEnding}`；中间结构页仅按用户要求增加，标 ❌、不计入内容页数。总页数为全部页面之和。用户指定页数时保持严格模式，覆盖不下报告冲突。
5. `内容概要` 中不得出现「演讲备注 / 讲稿 / 讲者备注 / speaker notes」条目——它们属于备注通道，写进 `内容概要` 会被阶段 3 渲染成可见正文。命中即视为门禁失败，附原因退回 outline-planner 重出，不得由 Main Agent 手工删改。`speaker_notes: true` 时备注的合法落点是每页独立的 `- **演讲备注**：` 行（由 outline-planner 按 [routes/notes.md](../routes/notes.md) 撰写），该行存在不算命中；反之 `speaker_notes: false` 时不得出现该行。
6. 任一门禁失败，附失败原因重试 1 次；仍失败则报告用户。

#### 审阅（仅 `{outline_review} == true`）

`{outline_review}` 为 `false`（默认）时**跳过本节**：不展示 `outline.md`、不提问，门禁通过后直接出口（流程 4）。

1. Main Agent 完整展示 `outline.md`，不得摘要、省略或委派确认，并询问用户确认/修改。
2. 确认则文件不变；修改后重验页数、结构页和 `研究需求：✅ / ❌`。
3. 交互工具不可用、失败或超时则沿用当前大纲，并告知仍可后续调整。
4. 完成确认、复核或降级后才出口（流程 4）。

```text
标题：PPT 大纲审阅
问题：请审阅生成的 PPT 大纲，确认后将继续生成幻灯片。
选项：确认大纲，继续生成 / 需要修改
预览：outline.md 完整 Markdown 内容
```

#### 研究需求字段契约（`研究需求：✅ / ❌`）

`outline.md` 中的 `研究需求` 字段是唯一判断依据：

| 标记 | Main Agent 行为 | main agent 行为（阶段 3） |
| --- | --- | --- |
| `✅` | 按下方定级表定 `{research_depth}`，由 main agent 接收 | 按预算快搜本页「研究查询」后构图 |
| `❌` | 不定级 | 不搜索，仅按本页大纲段绘制 |

默认仅允许的 `❌` 类型：`cover`/`ending`。当用户明确要求目录页、章节页、章节分隔页时，`agenda`/`section`/`chapter` 也可作为 `❌` 结构页。常见 `✅` 类型：`trend`/`data`/`case`/`comparison`/`technology`。

`content_page_count` = `研究需求：✅` 页数，仅用于统计研究页数；结构性页面不参与研究深度和内容密度检查。

`total_pages` 从 `outline.md` 的完整规划计算。主控按 [页面准备](../page-preparation.md#3-大纲门禁后补差额) 仅补空壳差额，完成页序冻结后直接进入阶段 3。

### 3. 研究级别定级（`{research_depth}`）

主控在进入阶段 3 前按表定档（全本通常同一档），作为 `{research_depth}` 交给 main agent，main agent 接收并按档快搜：

| 条件 | `research_depth` |
| --- | --- |
| `search_mode=no_search` | L1 |
| `search_mode=auto` 且用户文档覆盖数据需求 | L1 |
| `auto` 无覆盖，或 `force_search` | L2（默认） |
| `auto`/`force_search` 且用户要求深度、详实、专家级或尽量全 | L3 |

具体 web_search、fetch 上限见 [pptx-writer](../pptx-writer.md) §五；主控只传 L1/L2/L3。`content_page_count` 不决定级别或批次。

### 4. 出口

大纲门禁（流程 2）通过即出口：交阶段 2 的图片全局准备，随后进入阶段 3。
