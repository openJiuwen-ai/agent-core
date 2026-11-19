# 模板复用生成（fill）

按模板包里已有的**内容页版式**生成新 deck：选页、复制、只替换槽位内容，不重画页面。

本文件只执行、不判定：走哪条分支、`{fill_dir}` 落在哪，由 [模板源判定](./template-pack.md) §0 的 `resolve-template-route.mjs` 一次给出（`fill` 分支 = 包内 `fill/`，`fill-direct` 分支 = 本次现场生成的 `{output_dir}/fill`）。不在本路由内降级，也不重复写入口判据。

## 阶段 1：读契约

```bash
node {skill_directory}/scripts/fill/measure-capacity.mjs \
  --contract "{fill_dir}/fill.json" --out "{output_dir}/_work/capacity.json"
```

读三份事实，不读模板包的其他文件：

| 文件 | 内容 |
|---|---|
| `fill/fill.json` | 页 → `role` / `relation` / `chartType` / `blocks[]` / `slots[]` / `images[]` / `background` / `charts[]` / `tables[]`；目录页另有 `page.toc.entries`，目录页码/章节号槽带 `semantic: "tocPageRef" / "sectionNumber"` |
| `fill/unused.json` | 被排除的源页与原因 |
| `{output_dir}/_work/capacity.json` | 每槽 `charsCjk` / `charsLatin` / `lines`（阶段 1 命令产出；包内 `fill/capacity.json` 是构建期粗估，不必读） |

`background` 是整页底图，只在源页有底图时出现，形如 `{ elementId:"bg"|"e_N", box:[0,0,W,H], reuse:"keep", sourceFile, sourceSize, flattened? }`。`elementId` 就是载体：`bg` = 源稿 `p:bg` 的图片填充，`e_N` = 满版 `<p:pic>`；两种都被骨架原样保留（连同 blip、`srcRect` 与层序）。它**不是** `images[]` 里的内容槽，别把检索图往上套——`addPicture` 追加的元素在 `spTree` 末尾，会盖住遮罩和整页文字。

页级还有一个可选字段 `canvasOverflow`：源稿该页自己把内容画到了页边外。`fit` = 骨架已把底部整簇上移 `dy`（尺寸/字号未变）；`needsRebuild` = 修不了，该页已从候选池剔除、必须 compose。详见阶段 5 第 6 条。

槽位的 `elementId`、`box`、`sampleText` 是三元组：写入前必须三者一致，任一失配就是 `unresolved`，停该页、不猜。骨架契约里 `sampleText` 就是 `〔标题〕` 这类占位符，`sourceText` 才是源稿原文（只供终检比对，不要写回去）。

**版式家具也是槽位**：页脚、品牌条、栏目名、跨页重复的短文字（`kind:"label"`，`required:false`）不继承源稿文案，骨架里是 `〔标签〕`，必须由本稿重写（不想要这一条就整块删掉）。页码这类纯数字不占槽、原样保留。留着的 `〔〕` 一律算占位符残留，终检 `TEXT_PLACEHOLDER_REMAINS` 硬失败——所以别把它们当"版式会自动保留"。

## 阶段 2：大纲

按用户主题、材料与页数写 `{output_dir}/_work/outline.json`。页数是**用户需求**决定的，不是模板页数。

```jsonc
{
  "schemaVersion": 1,
  "pages": [
    { "index": 1, "role": "cover", "relation": "cover", "blocks": 2,
      "title": "2026 年度经营报告" },
    { "index": 2, "role": "content", "relation": "metric", "blocks": 3, "chartType": "none",
      "title": "营收结构",
      "points": ["营收连续三季环比正增长", "Q2 毛利率回升至 38%"],
      "data": { "categories": ["Q1", "Q2"],
                "series": [{ "name": "营收", "values": [120, 138] }] } }
  ]
}
```

- `relation` 取 `cover | closing | comparison | process | matrix | metric | timeline | list | chart | text`；
- `blocks` 是该页计划的信息块数，抄模板页 `blocks` 的参考区间，不是配额；
- `title` 与 `data` 不是可选装饰：视觉装配用 `title` 组检索词、用 `data` 判断图表数据是否齐全，缺 `data` 的图表页会被判 `CHART_DATA_MISSING`；
- **`points` 只写语义要点，不写成稿句**：阶段 2 还看不到模板槽位，在这里写下的句子长度没人约束，一旦被下游原样搬运就是「长文案塞进单行槽」的来源。成稿文案一律在阶段 3 依槽位预算产生；
- 旧产物里的 `texts` 仍可读，但只被当作要点（`legacyTexts: true`），不会再被写进槽位。

## 阶段 3：分配

先取候选：

```bash
node {skill_directory}/scripts/fill/plan-fill.mjs suggest \
  --contract "{fill_dir}/fill.json" \
  --outline "{output_dir}/_work/outline.json" \
  --out "{output_dir}/_work/suggestions.json"
```

每个大纲页拿到 top-3 候选，含分数、匹配项、风险项、槽位容量与 `voidPct`（模板页自带的最大空白占画布比例）。**分数只用于排序**：可以选分数更低的候选，但要在提案里写清 `why`。

`voidPct` 高的页会把模板自己的大片空白原样继承（实测：一张 720×280 的表格下方空洞，成稿就是整块留白）。`>0.1` 会被记为 `VOID_LARGE` 并在分数里扣分；**优先选 `voidPct` 低的页**。只能选带空洞的页时，必须在阶段 5 用 `apply_ops` 在 `voids[0].box` 内补一块内容（图表或卡片），不能照抄留白——终检 `CONTENT_VOID` 会拦。

每个候选槽带 `budget`（`maxChars` = 该槽单行/多行可放的全角字数，`maxLatin`、`lines`、`fontSizePx`）：
**写文案时以 `budget.maxChars` 为硬上限**，`required:false` 的 `label` / `source` / `page` 槽也一样——它们同样是会被写进版式的真实文本框，超了就会折行压字。

写 `{output_dir}/_work/proposal.json`：

```jsonc
{
  "schemaVersion": 1,
  "pages": [
    { "outlinePage": 2, "templateIndex": 3, "why": "5 个并列指标，格 3 有 5 个 kpi 槽",
      "deviation": "none", "texts": { "s1": "…", "s2": "…" } },
    { "outlinePage": 5, "templateIndex": null,
      "compose": { "relation": "process", "blocks": 5, "why": "模板无横向时间线" } },
    { "outlinePage": 7, "templateIndex": 6, "texts": { "s1": "…" },
      "replacements": [
        { "slotId": "e_13", "kind": "content", "text": "三个抓手：渠道下沉、复购运营、区域仓配" },
        { "slotId": "e_21", "kind": "chart" }
      ] }
  ],
  "toc": [
    { "title": "执行摘要", "outlinePage": 3 },
    { "title": "全球市场总览", "outlinePage": 4 }
  ],
  "budget": { "composeMax": 2 },
  "revisions": 0
}
```

三个可留痕的偏离出口：`deviation: "block-type"`（同格第二次出现换块型）、`split`/`merge`（改大纲，回到阶段 2 重排）、`compose`（新构一页，默认 `composeMax = max(1, ceil((大纲页数 − 2) × 20%))`；提案里可显式给 `budget.composeMax` 覆盖）。

`texts` 里的每一条都必须按该槽的 `budget.maxChars` 写（不是抄大纲的 `points`，也不是抄旧大纲的句子）：这是文案唯一被写下来的地方，长度在这里定死，下游只负责如实渲染。

`toc` 是目录页码和章节号的唯一来源：每条只声明这一节从哪个 `outlinePage` 开始，`accept` 按最终页序反算 `P{n}`，章节页大数字按条目顺序反算 `01/02/...`。**模板有目录页或章节页时必填**；不要再把 `P10` 这类页码手写进 `texts`——计划改页序后它不会跟着变。

`replacements` 是缺图替代的文案，只为**该模板页没有可用源图**的图片槽写（阶段 3 能从契约的 `sourceFile` / `sourceSize` 判断）；`kind:"chart"` 不需要文案，图表数据取本页 `data`。内容框的文字按实际替代框（`replacementBox`，18px）估算容量，超了 `REPLACEMENT_CAPACITY_OVERFLOW` 硬失败——这是替代文本唯一被校验的地方，写的时候就要按槽写短句。

裁决：

```bash
node {skill_directory}/scripts/fill/plan-fill.mjs review \
  --contract "{fill_dir}/fill.json" \
  --outline "{output_dir}/_work/outline.json" \
  --proposal "{output_dir}/_work/proposal.json"
```

硬项（必须改）：大纲页漏写或写重（`OUTLINE_PAGE_UNPLANNED` / `OUTLINE_PAGE_DUPLICATED`）、`required` 槽溢出或缺失、图表类型失配、块数超过模板上限 2 倍、同格超过 2 次、相邻同格、compose 超预算、替代文案超容量（`REPLACEMENT_CAPACITY_OVERFLOW`）与替代槽不合法（`REPLACEMENT_SLOT_UNKNOWN` / `REPLACEMENT_CHART_DATA_MISSING` / `REPLACEMENT_CHART_CONFLICT`）。
软项（可申辩）：关系可疑、密度偏低、同格二次无差异、多样性低于 0.5。申辩写进 `acceptedRisk`，整本不超过 2 次。

**容量硬项只覆盖 `required` 槽**：`label` / `source` / `page` 槽溢出不会被拦。这类槽的容量全靠阶段 3 按 `budget.maxChars` 写——它们同样是真实文本框，超了就会折行压字。

最多两轮。第二轮仍硬失败时兜底：

```bash
node {skill_directory}/scripts/fill/plan-fill.mjs accept \
  --contract "{fill_dir}/fill.json" \
  --outline "{output_dir}/_work/outline.json" \
  --proposal "{output_dir}/_work/proposal.json" \
  --out "{output_dir}/_work/fill-plan.json" --auto
```

`--auto` 只给**提案里没写的**大纲页兜底选页（已写进提案但硬失败的页不会被替换，仍会退 1），标 `autoAssigned`；交付摘要必须列出这些页。

漏页本身就是硬项（`OUTLINE_PAGE_UNPLANNED`），所以只要提案有页没写，`--auto` 一定会补。但它**不编正文**：标题槽用大纲的 `title` 填，其余 required 槽没有可信来源就留空，并在回执里用 `needsText` 点名：

```jsonc
{ "verdict": "revise", "pages": 12, "autoAssigned": [7, 9], "hard": 3,
  "needsText": [{ "outlinePage": 7, "slots": ["s1", "s3"] }] }
```

`needsText` 非空时 `accept` 退 1：把这些槽的文案补进提案再跑一次 `accept`（不带 `--auto` 也行），直到退 0。`accept` 与 `check-fill-plan` 用的是同一份校验，不会再出现「accept 说通过、门禁说不行」。

## 阶段 4：门禁

```bash
node {skill_directory}/scripts/check-fill-plan.mjs \
  --contract "{fill_dir}/fill.json" \
  --outline "{output_dir}/_work/outline.json" \
  --plan "{output_dir}/_work/fill-plan.json"
```

退出码 `0` 通过、`1` 阻断、`3` 仅告警、`2` 配置错误。非 0 时回阶段 3 改计划，**不写 PPTX**。

回执里另有一个 `disclosures[]`：记录"已经处理过的事实"（目前是 `CANVAS_OVERFLOW_SHIFTED`——骨架替你上移过底部整簇）。
它**不参与** `ok` 与退出码，`soft` 仍只放真正待办/可申辩的项——否则每个用到自愈页的计划都会退 3，把告警信号稀释掉。

## 阶段 5：执行

```bash
node {skill_directory}/scripts/fill/prepare-fill-copy.mjs \
  --contract "{fill_dir}/fill.json" \
  --output "{output_dir}/{sanitized_topic}.pptx" \
  --request-id "{request_id}"
```

回执给出 `workingPath`，随后 `open_pptx { workingPath, requestId }` 绑定。**不调用 `prepare_slide_shell`**：它按 `rolePages` 重建页序，会破坏模板页面。

副本来自 `fill/template-fill.pptx`（版式骨架）：文字已是 `〔标题〕` 这类占位符，图片已替换为灰色占位图，音视频与源稿素材已清除。**不许把占位符当内容交付**。

逐页顺序：

1. **先把页序做成计划页序**：删掉 `fill-plan.json` 用不到的模板页（从后往前 `delete_slide`）；`reused: true` 的页 `duplicate_slide { sourceSlideId, clearText: true }` 复制，再 `move_slide` 到目标位。做完之后"工作副本第 n 页 = `fill-plan.json` 的 `pages[n]`"，这是后续所有定位的唯一依据。
2. **校验槽位**：`read_slide { detail: "elements" }`，逐槽比对 `elementId + box + sampleText`（骨架里 `sampleText` 就是 `〔标题〕` 这类占位符）。
3. **先结构后文字**：表格 `tableStructure` → `setTableCell`（带 `srcPara/srcRun`）；图表 `setChart`（只改数据）；图片留给阶段 5.5，不在这一批判量调用 `replace_image`。
3.5 **图表不许用图片交付**：`fill-plan.json` 该页 `chartType` 属于 `bar / line / area / pie / doughnut / scatter / radar` 时，交付稿必须有原生图表（`c:chart`）。模板里这一区是 `<p:pic>` 的：先 `deleteElement` 掉占位图，再用 `addChart` 生成到**同一个 `box`**（不要追加到 spTree 末尾，避免盖住卡片/文字）。**禁止**用 `replacePicture` 贴一张脚本生成的图表 PNG——圆环被裁、图内文字重叠都是这条路。`bubble` 是例外：`addChart` 不能生成气泡图，只有模板该页本来就是原生气泡图才能保留；模板这一区是 `<p:pic>` 时改用别的图表类型或 `compose_slide` 画形状，并在交付摘要登记例外。`sankey` / `sunburst` 这类没有原生类型的图同理。
4. **写文字**：`batch_replace_text { mode: "full_text", replacements }`，单页不超过 100 个元素。
   - **保存后元素 id 会重编号**：每次 `save_pptx` 后重新 `read_slide { detail: "elements" }` 取当前 id，再发下一批 `apply_ops`；不要复用保存前的 `sp_*` / `e_*`。
   - `apply_ops` 是 `atomic`：一条失败整组回滚。被拒后按新的 id **重放整组逻辑变更**（图表、导航、目录 setText 都要重发），不要只补记住的那几条——目录更新最容易在回滚里被静默丢掉。
5. **页级校验**：复制页与新构页补 `check_layout`；其余依据 batch 的 delta audit。
   同时看 `check-deck-fill` 的 `CONTENT_OFF_CANVAS`：它表示**内容被页边切掉**（越出画布 >0.2in 阻断，0.04–0.2in 仅告警）。
   "内容"= 有文字/图/表/图表的形状 **+ 承载它们的无文字容器**（卡片、色块带）：底卡被切时经常只有卡片越界，
   所以卡片本身也算。这些出血是设计、不算缺陷：纯装饰形状（`deco-circle` / `deco-ring` 等无文字也不承载内容），
   图片/图表的左/右/上侧出血（出血封面压边本来就是设计），以及契约里登记为 `page.background` 的整页底图。
   只有**文字**被左/右/上切掉、或任何内容掉出底边才判越界。这项对 compose 页同样生效。
6. **源稿自带越界（`canvasOverflow`）**：契约里某页带 `canvasOverflow` 时按两种情形处理——
   - `fit:{mode:'shift',dy,ids,box}`：骨架已经把该页底部整簇（色块带 + 卡片 + 其上文字/占位符）上移过 `dy` px，
     尺寸与字号未变，**不要再次挪动**，也不要给这页减字号。契约里这页的 `slots[]/blocks[]/images[]` 坐标
     已同步扣掉 `dy`，照常按 `elementId` 写就行。
   - `needsRebuild:true`：源稿该页内容被切掉且修不了（文字被左右/上切掉，或上移会出画布），该模板页从候选池剔除
     （`suggest` 里不会出现、`accept --auto` 也不会选中，手动指名会被判 `CANVAS_OVERFLOW` 硬项）。
     这一页必须走 `compose_slide` 重排（`compose` 预算里要留一格），交付摘要写明"第 X 页因源稿越界已重排"。
   - 计划回执：已自愈的页在 `disclosures` 里给一条 `CANVAS_OVERFLOW_SHIFTED`（只是披露，不进 `soft`、
     不影响 `check-fill-plan` 的退出码）；`CANVAS_OVERFLOW` 是硬项，必须改。
   - 不处理约定：把切边版式原样复印、或只把文字上移而底卡留在页外，`check-deck-fill` 会判 `CONTENT_OFF_CANVAS` 阻断。
7. **版式空洞（`voids`）**：契约页带 `voids[0].pct ≥0.1` 时，这页会继承模板自己的大片空白。在 `voids[0].box` 内补内容：
   本页有 `data` 就 `addChart`（同 box）；没有就放卡片——`addElement` 圆角矩形 + `setText` 2–3 条要点，用本页主题文字。
   终检 `CONTENT_VOID` 对 ≥18% 画布（且 ≥240×120）的留白**阻断**，10–18% 只告警。别用背景色块糊过去：那是"看起来不空"，
   不是内容。

`plan.pages` 里有 `compose` 的页走 `compose_slide`，设计语言从相邻模板页读。

## 阶段 5.5：装配图片与图表

**顺序：先把阶段 5 的页序与文字做完，再装配图片。** 提示词、检索词都来自本页最终文案。

**图表页不属于本节**：`chartType` 不是 `none` 的页按阶段 5 的第 3.5 条走原生图表；这里的取图优先级只处理非图表图片（照片、截图、截图型素材）。把图表塞进 `images[]` 贴图，`check-deck-fill` 会判 `CHART_AS_PICTURE` 阻断。

取图优先级固定，不跳级；**缺图不问用户**：

| 序 | 来源 | 判定依据 | 用不了时 |
|---|---|---|---|
| 1 | 用户显式图片目录（`--images`） | 文件名命中本页标题/关键词，比例合适 | → 2 |
| 2 | **源稿 PPT 同页同槽的原图** | 契约 `images[].sourceFile`，比例与占位框差 ≤35% | 比例太差或文件缺失 → 3 |
| 3 | 外网检索 | `action: "search"` | 检索不到或三张都不合适 → 4 |
| 4 | 替代 | 主题图表（有数据且本页无原生图表、槽近方角）或内容框（`layout:"text-only"` 文字版式 / `layout:"card"` 小卡片 + 主题文字） | —— |

**本技能不生成图片**：没有 `text_to_image`、没有生图技能。三处都没有图时走替代，**不中断流程、不询问用户**。只有内容图片槽（`images[]`，面积 ≥2% 页面）参与替代；小图标与整页底图不动。

### 整页底图（封面 / 尾页 / 章节页）

底图不走上面的图片槽优先级——它在骨架里就已经跟着页面走了，不需要 `replace_image`：

- **`fill-direct`（现场建契约）**：`template-fill.pptx` 默认保留源稿底图，成稿自动就有。落图/换图用 `apply_ops`：
  `{ op: "setBackground", target: { slide: <deckIndex> }, kind: "image", source: { mediaPath: "<work>/assets/cover-bg.jpg" } }`（`kind` 还支持 `solid` / `gradient` / `reset`）。
- **底图不是图片槽，别去"补"它。** 契约里 `page.background.elementId` 是 `e_N`（满版 `<p:pic>` 载体）还是 `bg`（`p:bg` blipFill 载体），就是这页底图的全部信息：两种载体都被骨架原样保留，这张图**不在 `images[]` 里**，`plan-visuals` 也不会给它派槽。看到封面/章节页/尾页没有图片槽是正常的，不要 `addPicture` 补一张——追加的元素在 `spTree` 末尾，会盖住遮罩和全部文字。
- **模板包（`fill` 分支）**：包内骨架建契约时默认**抹平**底图（源稿的封面/尾页照片属于内容，不该被每份成稿继承），契约里该页会带 `background.flattened: true`。**底图缺失可以忽略**：不必补图，也不必改成渐变，页面回到模板自带的纯色/底色即可；摘要里说明"该页无底图"。

**底图与新主题不符时怎么办。** 参考稿的封面/尾页底图往往就是源主题照片（实测：一份乘用车风格的封面被沿用成「新能源商用车」报告的封面），沿用前必须过一道主题复核，和源稿原图同一条纪律：

1. **复核**：对本页底图跑 `visual_question_answering`，问"这张图是否与第 N 页新主题一致、是否含无关品牌/文字/水印"。章节页的浅色纹理/网格通常算风格底，直接判一致。
2. **不符合就三选一**（按顺序取第一个可行的）：
   - **换对题实景图**：用户显式给的图 → 检索图 → `setBackground {kind:"image", source:{mediaPath}}`；比例按画布 16:9 预裁。
   - **去图改氛围底**：`setBackground {kind:"gradient", from:"#0B1220", to:"#1F2937"}`（深色渐变 + 白字封面依然成立），章节页同样可用；
   - **确认纯色**：`setBackground {kind:"solid", color:"#111827"}`。
3. **写进摘要**：交付摘要的「图片策略」写明哪几页换了底图、哪几页沿用参考稿、哪几页改成渐变/纯色。沿用**也**要写——`BACKGROUND_INHERITED` 就是给这种情况留的口子。

不想逐页判断时，建契约阶段直接 `--flatten-backgrounds`：所有底图一起抹平，全部改由 `setBackground` 决定；**没落图的页按缺底图忽略，不再单独告警**。

- 终检 `check-deck-fill` 只对"底图与参考稿字节完全一致"（= 一次都没碰过）的页给软项 `BACKGROUND_INHERITED`：要么换图，要么在摘要里写明核对结论。底图缺失（`flattened`）不再产生告警。
- 底图图片本身**不可编辑**（`setBackground` 之后再改文字/色块不受影响），交付摘要的「图片策略」里要写明哪几页用了底图。

### 源稿原图（第 2 档，默认首选）

建契约时已经把源稿里被占位图替换掉的原图导出到 `{fill_dir}/assets/source-images/`，契约里记为 `sourceFile` / `sourceSize` / `sourceAspect`。它是这一页原本那张图，版式最贴，但要过两道：

1. **比例**：与占位框偏离 >35% 直接跳过（`SOURCE_IMAGE_REJECTED` + `reason:"aspect"`），不硬拉。
2. **主题**：用 `visual_question_answering` 问一句"这张图是否与第 N 页新内容一致、是否含无关文字或水印"。一致就采用（`action:"source"`）；不一致把它改成 `action:"search"` 再走检索。

只读 `assets/source-images/`，不改契约、不改这些文件。

一条命令生成计划、继承上一轮已登记的图、并出回执：

```text
node "{skill_directory}/scripts/fill/assemble-visuals.mjs" \
  --contract "{fill_dir}/fill.json" --plan "{work}/fill-plan.json" --outline "{work}/outline.json" \
  --deck "{workingPath}" --workdir "{work}" [--images "<用户图片目录>"]
```

它产出 `visual-plan.json`、`visual-receipts.json`。`visual-plan.json` 里每页带 `deckIndex`（交付稿幻灯片下标）、每个槽带 `elementId` 与 `action`。

### 检索（第 3 档）

用平台工具取图，不要自己 curl 抓站：

1. `web_search`（付费优先，失败降级 `free_search`）拿结果页 → `fetch_webpage` 取正文图片；页面取不到用 `browser_run_task` 打开取图。
2. 每张候选图用 `visual_question_answering` 校验"主题一致、无无关文字、无水印"，不合格丢弃。
3. 三张都不合适，进入第 4 档替代——**不要再问用户**。

登记检索到的图（`shots.json` 形状见下），再 `attach-visuals` 写进计划：

```json
{ "shots": [{ "outlinePage": 2, "slotId": "e_13", "file": "<work>/assets/images/p2-e13.png", "provider": "search", "sourceUrl": "https://..." }] }
```

```text
node "{skill_directory}/scripts/fill/attach-visuals.mjs" --plan "{work}/visual-plan.json" --manifest "{work}/shots.json" --strict
```

退出码 `0` 才算计划里的图都齐了；`1` 表示仍有缺图或比例偏离 >15%（`--strict` 下降级为失败）。

### 替代（第 4 档）

检索过一轮仍没取到图时，用 `--no-search` 重跑装配：尚未落地的槽按计划里的 `replacement` 转成**主题图表**或**内容框**，不留灰占位、不询问用户。

```text
node "{skill_directory}/scripts/fill/assemble-visuals.mjs" \
  --contract "{fill_dir}/fill.json" --plan "{work}/fill-plan.json" --outline "{work}/outline.json" \
  --deck "{workingPath}" --workdir "{work}" --no-search
```

判定口径（结果写进 `visual-plan.json` 的 `replacement.reason`）：

| 结果 | 条件（必须同时成立） |
|---|---|
| 图表 | 本页 `data` 有系列与类别、relation 属数据意图、模板页**没有**原生图表、槽比例 1.2–2.2 且高 ≥180px |
| 内容框 | 其余情况：细长槽、无数据、本页已有图表、非数据意图 |

- 内容框文字取阶段 3 提案的 `replacements[]`（其次本页大纲 `points`），按图片槽尺寸以 18px 估算容量：超了回阶段 3 改短，**不缩字号硬塞**。
- 内容框不再按整幅图槽画大卡片：`replacement.layout` 为 `text-only` 时是**文字版式、不加底色**（竖图/整幅图），为 `card` 时卡片高度按文字高度收口；`replacement.replacementBox` 就是实际替代框，写回时用它，不要再用 `image.box`。
- `images[].attachments` 是该图片框内的遮罩/图注（如 `img-overlay` / `img-caption`）：替代前先 `deleteElement` 这些 id，再画替代；只删主图会把黑条和白字图注留在页上。
- 执行按 `carrier`/`layout` 分派：`shape` 原位改填充 + 加字（保住圆角/阴影），`pic` 删元素重画；图表 `deleteElement` + `addChart` 到同一个 box。
- 替代页超过内容页 1/3 时，交付摘要要写出比例（“…共 N 页替代，x/y 页”）；这是披露，不阻断交付。
- 替代后用户补图：把路径加进 `--images`（或 `shots.json`）重跑装配，本轮解析出的图优先，替代不会盖回来。
- 旧参数 `--fallback` / `--fallback-color` 已弃用：接受但忽略，不再产生色块。

### 写回

按回执 `nativePlan` 的 `kind` 分派，四类操作不混用：

| kind | 操作 |
|---|---|
| `image` | `register_asset { path }` → `apply_ops { op: "replace_image", target: { slide, el }, assetId }`；`slide` 取 `deckIndex`，`el` 取 `elementId` |
| `chart` | `deleteElement` 占位图 → `addChart` 到同一个 `box`（色板与字体沿用本页） |
| `content` + `layout:"text-only"` | 先删 `attachments` 与占位图 → 按 `box` 加文本框（`noFill`），不加卡片；文字直接落在页面上 |
| `content` + `layout:"card"` | 先删 `attachments` 与占位图 → `addElement` 圆角矩形（`box` 已按文字高度收口）→ `setText`；样式读相邻模板页 |
| `content` + `carrier:"shape"` | 原位 `setFill`（同色/浅渐变）+ `setText`，**不删元素**，保住圆角/阴影/遮罩；`layout:"text-only"` 时去掉填充 |

两条执行路径，二选一：

| 场景 | 做法 |
|---|---|
| 已 `open_pptx` 绑定（默认） | 按上表逐条目执行 |
| 未绑定的副本（离线批量） | `assemble-visuals.mjs ... --offline-apply`，或 `python3 scripts/fill/apply_visuals.py --deck … --plan … --allow-unbound`。**离线路径只写图片**：图表与内容框必须回绑定会话用原生 op 落地，写完重新 `open_pptx`。解释器按 `--python` / `PYTHON` / `PYTHON_BIN` → 平台惯例逐个探测，需要能 `import pptx`；探测不到或写回失败时回执带 `applyError`（`PYTHON_UNAVAILABLE` / `APPLY_FAILED` + 明细），不会只报一句「缺图」 |

**`apply_visuals.py` 是带外改写**：绑定期间用它会让绑定失效、交付件拿不到编辑器回执。

前提是页数对齐：工作副本页数必须等于 `fill-plan.json` 的页数，不一致时脚本报 `deck_page_count_mismatch` 并拒绝写回——先把阶段 5 的页序做完。

- 只给"确实需要图"的页配图：数据页（趋势/构成/对比/分布）留给图表；短文页不配图；
- 回执 `visual-receipts.json`：`pending[]` 仍是"检索未完成"的页，`unwritable[]` 写不进去的槽；替代项在 `nativePlan` 里以 `kind:"chart"` / `kind:"content"` 出现（无文件，不算缺图）；
- 退出码 `0`：每个图片槽都有图或已有替代；`1`：仍有检索未落的槽或写回失败。

### 分步排查

只想重跑某一步时用 `plan-visuals`：

```text
node "{skill_directory}/scripts/fill/plan-visuals.mjs" \
  --contract "{fill_dir}/fill.json" --plan "{work}/fill-plan.json" --outline "{work}/outline.json" \
  --out "{work}/visual-plan.json" --topic "<主题>" [--images "<用户图片目录>"] [--no-search]
```

- 退出码 `0`：没有硬问题；`1`：有 `CHART_DATA_MISSING` / `TEMPLATE_PAGE_UNKNOWN`，按 stderr 补齐。
- `--no-search` 表示"检索这一档跳过"：正常流程先不带它跑一轮做检索；检索无果后用 `assemble-visuals --no-search` 落地替代。它不再等于"要求用户供图"。

`compose` 页不参与图片装配（它的图由 `compose_slide` 直接画），也不会让整份计划被判未解决。

模板骨架里没有真实图片与数据，成稿必须补上：要么用源图/检索图，要么用图表/内容框替代，**占位块不得进入交付**。

**图表**按页面意图选型，再写本页数据：

| 意图 | 类型 |
|---|---|
| 趋势 / 时间 | 折线、面积 |
| 构成 / 占比 | 饼图、环形 |
| 对比 / 排名 | 柱状、条形 |
| 分布 / 相关 | 散点 |
| 多指标 | 组合图或多图并排 |

类型与模板图表一致时 `setChart` 写数据；不一致时在同一 `box` 内删旧图、`addChart` 建新图，字体与色板沿用模板页。没有数据就不画图，改成要点页或内容框替代（不问用户）。

模板图表的数据在清洗阶段已清空（契约里 `dataPlaceholder: true`，类别剩一个 `〔类别〕`、数值为 0），成稿必须写入本页真实数据，不得沿用。

## 阶段 6：终检与交付

```bash
node {skill_directory}/scripts/check-deck-fill.mjs \
  --deck "{output_dir}/{sanitized_topic}.pptx" \
  --contract "{fill_dir}/fill.json" \
  --plan "{output_dir}/_work/fill-plan.json"
```

硬项（必须为 0，否则退 `1`）：

| 代码 | 含义 |
|---|---|
| `TEXT_PLACEHOLDER_REMAINS` | 成稿里还有 `〔标题〕`/`〔单元格〕`/`〔图表标题〕` 这类骨架占位符（含表格与图表） |
| `PLACEHOLDER_REMAINS` | 还有页面挂着占位图 `rIdFillPlaceholder`：阶段 5.5 的装配没做 |
| `RESIDUE` | 槽位形状里仍是源稿原句（`sourceText`），通常是把骨架文案当交付了；计划文案里引用原句或在其上加前后缀不算 |
| `CHART_COUNT_MISMATCH` / `CHART_TYPE_CHANGED` / `TABLE_COUNT_MISMATCH` | 图表/表格数量或类型与契约不一致 |
| `IMAGE_SLOT_UNRESOLVED` | 图片槽既没有真实图片，也没有覆盖同 box（≥60% 面积）的图表或带字形状：替代把占位图删了却没补上东西 |
| `CONTENT_VOID` | 内容页有一块 ≥18% 画布（且 ≥240×120）的区域完全空白：模板页自带的空洞被原样继承，必须补内容或换页；10–18% 只告警 |
| `PAGE_MISSING` | 交付稿页数少于计划 |

软项（退 `3`，需在交付摘要里说明）：`FIDELITY_LOW`（构图指纹 <0.90）、`DENSITY_LOW`（正文量低于模板页 70%）、`PAGE_COUNT_DIFFERS`、`BACKGROUND_INHERITED`（底图与参考稿字节一致，等于没做主题复核）。底图缺失（`flattened`）不再告警，按"可忽略"处理。

`TEXT_PLACEHOLDER_REMAINS` 不区分 `required`：`label` / `source` / `page` 这类可选槽位要么替换成本页文案，要么把该形状删掉，留着 `〔标签〕`/`〔页码〕` 一律阻断。

硬项清零后 `save_pptx`，交付摘要写 `mode: fill`、`autoAssigned` 页、`acceptedRisk` 与替代页清单（“第 N 页用内容框/图表替代”）；替代页超过内容页 1/3 时把比例一并写出。

`PLACEHOLDER_REMAINS` 列出的是仍是占位图的页码——先跑 `assemble-visuals.mjs` 按 `nativePlan` 写回，再回来重跑本条终检。`IMAGE_SLOT_UNRESOLVED` 则是"占位删了、替代没画"：按 `nativePlan` 的 `kind` 补 `addChart` / 内容框。

## 失败处理

| 现象 | 处置 |
|---|---|
| `fill_contract_broken` | 模板包损坏，让用户重新生成模板；不退回原生构图 |
| 旧契约的骨架里带着 `〔文字〕` | 那是旧版清洗留下的、没有槽位可补的死占位：用 `build-fill-contract --force` 重建契约与 `template-fill.pptx`，再重新 `prepare-fill-copy` |
| 槽位 `unresolved` | 停该页，报出 `elementId` 与预期 box；不猜、不改其他页 |
| 容量溢出 | 回阶段 3 换页或改文案；不缩字号硬塞 |
| 图表类型失配 | 换页；无同类页时删元素 `addChart` 重建，并接受样式损失 |
| 页数超出 `contentPageCap` | 这是建议值不是门禁（`plan-fill suggest` 的 `notes` 会提示）；同格复用上限 2 次由 `check-fill-plan` 硬拦 |
| 装配报 `deck_page_count_mismatch` | 工作副本页数 ≠ `fill-plan.json` 页数：先做完阶段 5 的删页/复制/移动，再装配 |
| 装配报 `slide_index_out_of_range` | 副本比计划少页：重新 `prepare-fill-copy`，不要手改索引 |
| 回执 `applyError: PYTHON_UNAVAILABLE` | 机器上没有能 `import python-pptx` 的解释器：装依赖，或用 `--python` / `PYTHON` 指定；急着交付就走绑定会话的 `replace_image`，别去补图 |
| 检索无图 / 源图不可用 | 用 `assemble-visuals --no-search` 重跑，落地图表或内容框替代；不询问用户，不留占位 |
| 终检 `CONTENT_VOID` | 模板页自带的大块空白被照抄：在 `voids[0].box` 内 `addChart`/`addElement` 补内容（文案按本页主题），或回阶段 3 换一个 `voidPct` 低的页 |
| 终检 `IMAGE_SLOT_UNRESOLVED` | 占位图删了但没画替代：按 `nativePlan.kind` 补 `addChart` / 内容框；不要只删不画 |
| 回执 `applyError: APPLY_FAILED` | 看 `applyError.stderr`（解释器已找到但脚本失败）：通常是 python-pptx 版本或副本页数问题 |
| `accept` 退 1 且带 `needsText` | 兜底只选页不写文案：把点名的槽补进提案，再跑一次 `accept` |
| `TEXT_PLACEHOLDER_REMAINS` 里是 `〔标签〕` | 页脚/品牌条/栏目名没重写：这些也是槽位（`kind:"label"`），要么写本稿自己的文字，要么整块删掉 |
| 终检报 `TEXT_PLACEHOLDER_REMAINS` / `PLACEHOLDER_REMAINS` | 装配或文案没做完：按代码里的页码/槽位补齐后再交付 |
| 图表沿用模板示例数据 | 必须写本页数据；无数据改要点页 |

## 不做

- 不读模板包的 `template.pptx` / `template.json` / `preview/` / `appearance/`——这些属于原生构图链路。
- 不改模板包内任何文件。
- 不用文件系统或渲染工具直接改 `.pptx`；写入只走 Live MCP。
