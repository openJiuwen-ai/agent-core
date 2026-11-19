# 内容设计 · 素材分支

> 阶段 2 的两条分支之一。判定见 `SKILL.md` 阶段 2：**用户提供了内容文档 / 图片 / 数据文件 / HTTP(S) 素材链接**就走本分支；只给主题或大纲走[搜索分支](./content-research.md)。

## 目标

以用户素材为主数据源，产出 `{output_dir}/outline.md`，交阶段 2 的图片全局准备与阶段 3 的页级 pptx 构建；逐页内容由 main agent 在阶段 3 绘制本页时完成（从文档取数、缺口页补搜索），结论不落盘。

## 原则

1. **素材是第一数据源**：文档里的数值逐字取用；搜索只用来补数据缺口，不覆盖用户数值。
2. **搜索强度由 `search_mode` 调节，不改变分支**：用户要求「以最新数据为主」时取 `force_search`，文档降为背景素材，但仍必须解析、仍必须传给 outline-planner。
3. **轻重分流**：主控执行轻量且确定性的素材 bootstrap（`parse-docs`、manifest 验收与摘要读取），不得自行解释文档内容或手写文档产物；只有实际抽到的文档图片才派发 `document-image-understander` 做视觉理解。大纲仍由 outline-planner 产出，阶段 3 逐页内容由 main agent 直接产出。
4. **主题可由素材推断**：用户没给主题时，主题来自流程 1 的解析结果，由主控向用户确认后再回阶段 1 补齐其余参数（`SKILL.md` 阶段 1，文档优先）。

## 约束

- 用户文档和 HTTP(S) 链接的**唯一合法解析入口**是流程 1 的 `parse-docs`（`SKILL.md` 约束）；在此之前只能识别路径/URL 存入 `{doc_paths}`。
- URL 不可先用 `fetch_webpage` 读取正文。主控把 URL 直接作为 `parse-docs` 输入；CLI 在内部抓取，落为 `{output_dir}/url_sources/*.html`，随后走现有 HTML→Markdown 转换。CLI 回执、`doc_summary.md` 与 `doc_manifest.json` 不回显网页正文；快照首部中的 URL、状态和截断标记用于溯源。
- 在 `parse-docs` 成功前禁止读取用户文档；成功后 Main Agent 只读取 CLI 产出的 `doc_summary.md` 与 `doc_manifest.json`，不得直接读取用户原文件、`doc_raw.md` 或 `documents/*.md`，也不得手写其内容。
- 文档内嵌图只能来自 `parse-docs --extract-images` 的产物（该参数恒传，不设前置探针）；不得手工解压抠图。
- 逐页内容**不得用搜索值覆盖文档数值**；`dataOrigin: none` 表示素材无数值，按无数据处理，不得臆造。
- 大纲初版必须由 outline-planner 产出，主控不得自行生成、改写或补写。
- `内容概要` 不得出现「演讲备注 / 讲稿 / speaker notes」条目——那是备注通道；`speaker_notes: true` 时备注只能落在每页独立的 `- **演讲备注**：` 行。

## 流程

### 1. 解析文档

> 前置：`{output_dir}` 已创建，`{doc_paths}` / `{image_paths}` 已在阶段 1 识别并存好；`{doc_paths}` 可同时包含本地路径与 HTTP(S) URL。
> 出口：`doc_summary.md`、`doc_raw.md`、`doc_manifest.json` 均存在且 manifest 至少一个 `converted`；manifest 保留图片数 > 0 时还有已回填视觉理解的 `source_material_map.json`。

在收集主题前识别附件、`@` 引用、文件路径、HTTP(S) 链接或“基于这个文档/资料/报告”等表述。内容类型：Office 文档、PDF、Markdown/纯文本、HTML、CSV/TSV、JSON/XML 等；`.ppt` / `.pptx` / `.pot` / `.potx` 不进入此解析。

图片路径只写 `{image_paths}`，不调用 `parse-docs`、不写 `doc_raw.md`；仅有图片时 `{doc_summary}` 为空。**`{image_paths}` 仅收配图型散图——版式参考图归主控统一处理（preset 的路径与要点放 `{user_requirements}` 阶段输入，free 写进 `{output_dir}/user-style.md`），文档内嵌图的唯一来源是 `parse-docs --extract-images`**——`[embedded image omitted]` 只是省略标记，任何阶段都不得据此解压抠图。明确图片要求写 `{output_dir}/image_requirements.json`：禁配图/纯文字/仅图表/不使用内容图 → `mode: "forbidden"`；指定内容、风格、色系或生图 → `mode: "desired"`；指定单页数量写 `needCount`；逐张指定写 `imageSlots`（每项含 `slotId`/`prompt`/`keywords`/`targetAspectRatio`/`targetWidth`/`targetHeight`/`fit`/`subjectPosition`；`fit` 仅 `cover`/`contain`，场景氛围默认 `cover`，产品/人物/截图用 `contain`）；未声明页不写入 `pages`。

#### 轻量 bootstrap 与视觉执行者

Main Agent 负责本节的轻量 bootstrap：运行单条 `parse-docs` 命令、验证产物并读取摘要/manifest。它只能调用 CLI 和读取 CLI 产物，**不得**用文件工具或外部命令直接解析用户文档、手写 `doc_summary.md` / `doc_raw.md` / `doc_manifest.json` / `source_material_map.json`，或解释文档正文。

只有本次 `parse-docs` 的 manifest 满足 `imageStats.kept > 0` 时，才派发一个 `document-image-understander`。该执行者只做图片视觉理解并回填已有 `source_material_map.json`，不运行 `parse-docs`、不读取用户原文、不生成大纲、研究、页面或图片映射文件。没有实际保留图片时不派发子代理。

CLI 调用签名：

```bash
# 单一命令；<doc-path...> 为 {doc_paths}（本地文件和 HTTP(S) URL）逐项展开
# --extract-images 恒传：是否真抽到图以 manifest 的 imageStats.kept 为准
node {skill_root}/pptx-craft/packages/cli/dist/cli.js parse-docs --output-dir {output_dir} --extract-images <doc-path...>
```

解析全在 Node/TypeScript 侧，**CLI 不需要任何 Python 运行时**：HTTP(S) URL 先由 `parse-docs` 落为本地 `.html` 快照，再与用户上传 `.html` / `.htm` 一样走内置 HTML 转换器（`asset-extract/html-to-markdown.ts`，基于 `htmlparser2`）；`.docx` / `.doc` / `.pdf` / `.xlsx` 走内置 anydoc(WASM)，纯文本类扩展直读。旧二进制 `.xls`（BIFF8）不支持：它会记为 `skipped_unsupported` 并提示另存为 `.xlsx`，这是预期结果，不得因此改用其他方式读取。

**表格与图表直接写在 `documents/*.md` 里**，不再有独立的资产 JSON：

- `.xlsx`：每个工作表一个 `## 工作表：{名称}` 标题 + markdown 表（取按数字格式渲染后的展示值）。单表超过 cell 上限时按行截断，并写明 `> 表格已截断：共 N 行 × M 列，此处仅显示前 K 行`。
- 图表：文档末尾追加 `## 文档图表`，每个图表含 `### 图表：{标题}`、一行 `类型/组合/数据来源`、以及「类别 × 系列」表；同时带 `<!-- chart id=… type=… combo=… dataOrigin=… -->` 注释供确定性提取。**`dataOrigin: none` 表示素材无数值，按无数据处理，不得臆造。**

**图片仍是独立产物**（它的条目要回填视觉理解）：`--extract-images` 恒传，文档里有可保留的图片时产出 `source_assets/images/` 与 `source_material_map.json`；没有则 `imageStats.kept` 为 `0`，不派发视觉执行者。

失败排查一律读 `doc_manifest.json` 的 `parserRuntime`，据此报告，不要自行推断：

- `parserRuntime.engine`：恒为 `anydoc`
- `parserRuntime.anydoc`：WASM 运行时版本、路径与可用性（`available: false` 说明部署包缺 `packages/core/assets/anydoc/`）
- 每条文档记录的 `engine` 字段说明该文件实际由 `anydoc` / `html` / `direct-text` 哪条路处理

多文件按路径顺序合并至 `doc_raw.md`；同名 `.docx + .pdf` 默认保留 `.docx`，需要全部格式时追加 `--include-duplicates`。

#### 视觉通道取值

`document-image-understander` 按下列顺序选**第一个可用**的读图通道，并把实际所用通道写入每张图的 `visionSource`：

1. `宿主原生读图`——模型本身能直接读图时优先，`visionSource` 记 `native-read`；
2. `image_ocr`——原生读图不可用时，记 `image_ocr`；
3. `visual_question_answering`——前两者都不可用时，记 `visual_question_answering`。

单张图所有通道都失败时记 `error`，该图不进入后续候选；不得因为某个通道缺失而阻断文本素材流程，也不得以文件名、序号或周边文字猜测图意。

#### 流程与门禁

1. 区分 `{doc_paths}`、`{image_paths}` 与演示文件；无 `{output_dir}` 时先执行 `generate-timestamp-dir`。
2. Main Agent 执行单条 `parse-docs --output-dir {output_dir} --extract-images <doc-path...>`；不做视觉前置探测、不跑探针图，读图通道由第 4 步派发的 `document-image-understander` 按「视觉通道取值」判定。
3. 验证前不得读取用户文档；`parse-docs` 失败见第 7 步。
4. Main Agent 验证 `{output_dir}/doc_summary.md`、`doc_raw.md`、`doc_manifest.json` 均存在，且 manifest 至少一个 `converted`。只有 `manifest.imageStats?.kept > 0` 时，继续验证 `source_material_map.json` 存在并派发 `document-image-understander`；`imagesExtracted` 只表示本次传入了 `--extract-images`，**不表示实际抽到了图片**。
5. `document-image-understander` 完成后，Main Agent 重新读取 map：所有保留图片必须已有非 `pending` 的 `visionSource`；若任一图片理解失败，允许标 `visionSource:"error"` 并从后续候选中排除，不得以文件名、序号或周边文字猜测。图片理解任务重试 1 次；仍失败则按该标记继续，不阻断文本素材流程。
6. Main Agent 只回传/消费 CLI 摘要、manifest 路径和已验收的 map 统计，不得粘贴或读取完整 `doc_raw.md`。用户未给主题时询问：“已解析上传文档。建议以「{推断的主题}」为 PPT 主题，是否需要调整？”
7. `parse-docs` 失败时用同一命令重试 1 次；仍失败则报告并询问用户是否手动提供主题与内容。**CLI 解析运行时不可用时不得降级为 `read_file` 直读**：素材通道直接失败并报告，因为手写 manifest 或直接读取会绕过转换、截断和图片理解回填。

产物权威：

- `{output_dir}/doc_summary.md`：Main/outline-planner/main agent 默认输入；
- `{output_dir}/doc_raw.md`：完整原文，仅按需局部读取；
- `{output_dir}/doc_manifest.json`：converted/skipped/error 与诊断；每个 converted 文档的 `sourceId` + `citationLabel` 是研究产物中用户素材引用名的唯一真源；
- `{output_dir}/documents/*.md`：单文件结果；
- `{output_dir}/source_material_map.json`：文档内嵌图片登记表（`imageStats.kept > 0` 时产出），阶段 2 图片门控择用文档图的唯一合法来源，也是视觉理解回填的载体。
- 表格与图表数值：直接读 `{output_dir}/documents/*.md`，逐页内容 `data_ref` 的取数来源。

素材 bootstrap 回传：

```markdown
## 素材解析结果
- summary_path: {output_dir}/doc_summary.md
- raw_path: {output_dir}/doc_raw.md
- manifest_path: {output_dir}/doc_manifest.json
- converted: <n>
- skipped: <n>
- failed: <n>
- suggested_topic: <基于文档摘要推断的主题，可为空>
- material_map_path: {output_dir}/source_material_map.json（`imageStats.kept` 为 0 时可省）
- images: <kept>（`imageStats.kept`；候选 <raw>，理解成功 <k>）
- asset_notes: <过滤汇总或降级说明，如"图片理解全部失败，按无文档图处理"）

<doc_summary.md 的内容或压缩摘要>
```

document-image-understander 任务（仅 `imageStats.kept > 0` 时派发）：

```text
你是 document-image-understander，只回填已存在的文档图片登记表，不运行 parse-docs，不读取用户原文、doc_raw.md、documents/*.md 或 outline.md，不生成大纲、研究、页面、PPTX 或图片映射文件。
material_map_path: {output_dir}/source_material_map.json
1. 先读取 map，确认 `images` 非空；只读取每条目的 `understandPath` 图片，不得根据文件名、序号、所在段落或周边文字猜测。
2. 对所有图片一次性发起视觉调用，读图通道按 `宿主原生读图` → `image_ocr` → `visual_question_answering` 依次回退（取值见「视觉通道取值」）。回填 `description`、`entities`、`typeDetection`、`palette`、`tone`、`styleCategory` 与 `visionSource`；数据图表截图标 `isValid:false`。单张失败标 `visionSource:"error"`，不留 `pending`。
3. 全部视觉调用返回后一次性写回同一个 map，保留所有 immutable/provenance/path 字段，不得改变图片文件、删改其他字段或写入其他图片映射文件。
4. 回传 map 路径、保留数、理解成功数和失败数；不回传图片长描述或文档正文。
```

### 2. 生成大纲

**本分支入参**：`source_material` = `doc_summary`（以 `<uploaded_document_summary>` 包裹），并传 `doc_raw_path` / `doc_manifest_path` 供按需局部读取；`search_mode` 取 `no_search`（纯素材）或 `auto`（仅补数据缺口），用户要求以最新数据为主时取 `force_search`。Prompt 骨架见 [outline-planner Prompt](../prompts/outline-planner.md)。

#### 门禁

1. 独立 outline-planner 执行者完整读取 `{skill_root}/pptx-craft/references/outline-planner.md`，生成初版；Main Agent 只派发、等待、验收；`{outline_review}` 开启时还负责处理用户审阅。不得自行生成、改写或补写初版。派发前，主控可**仅读一次** `references/prompts/outline-planner.md`，仅将已确定的参数填入该骨架；填参后立即派发，不得据此自行规划大纲、重新裁决主题/页数/结构/风格/输出目录，或重复读取该骨架。指定名称不可用时创建同职责执行者；无子代理能力时明确报告后由 Main Agent 按同一契约继续。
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

| 标记 | 阶段 2 主控行为 | 阶段 3 main agent 行为 |
| --- | --- | --- |
| `✅` | 按流程 3 的取数规则交给 main agent，main agent 接收 | 绘制本页前完成本页内容组织（文档取数为主、缺口页补搜索），结论不落盘、直接进构图 |
| `❌` | 不传研究要求 | 不做研究，仅按本页大纲段绘制 |

默认仅允许的 `❌` 类型：`cover`/`ending`。当用户明确要求目录页、章节页、章节分隔页时，`agenda`/`section`/`chapter` 也可作为 `❌` 结构页。常见 `✅` 类型：`trend`/`data`/`case`/`comparison`/`technology`。

`content_page_count` = `研究需求：✅` 页数，仅用于估算研究页数；结构性页面不参与研究深度和内容密度检查。

`total_pages` 从 `outline.md` 的完整规划计算。主控按 [页面准备](../page-preparation.md#3-大纲门禁后补差额) 仅补空壳差额，完成页序冻结后直接进入阶段 3。

### 3. 逐页内容取数规则（由 main agent 执行）

逐页内容由 main agent 在阶段 3 绘制本页时完成，研究结论不落盘：

- 文档里的表格与图表数值直接读 `{output_dir}/documents/*.md`，按素材版的「用户素材数据引用（`data_ref`）」**逐字取数**上屏。
- `search_mode=no_search`：不搜索，逐页内容仅由文档与用户需求归纳；证据不足按素材版的「证据受限」标注，不得虚构。
- `search_mode=auto`：某页的数据需求文档未覆盖时，**只有这些缺口页**按素材版流程的快搜补充处理，其余页保持纯素材；仍不切到深度版。
- `search_mode=force_search`：全部 `✅` 页都做快搜补充（级别可能升到 L2），仍走素材版，文档数值优先于搜索值。
- 结构页（`❌`）不做研究。
- main agent 的本页研究按素材版 [research-writer/material.md](../research-writer/material.md) 的边界执行：**不做深度版的**评分矩阵、候选池排序、幽灵来源识别与三源交叉验证，缺口只用快搜补。
- 阶段 3 由 main agent 按 [pptx-writer](../pptx-writer.md) 执行；逐页检查、失败处理和恢复见其 §七及 §七点一。

### 4. 出口

大纲门禁（流程 2）通过即出口：交阶段 2 的图片全局准备，随后进入阶段 3。

**图片交接**：文档内嵌图登记在 `source_material_map.json`，交 §2.3 [图片全局准备](./visual-image.md) 统一处理；本分支不产出图片映射文件，页面级取图由 main agent 完成（见 [pptx-writer](../pptx-writer.md) §八）。
