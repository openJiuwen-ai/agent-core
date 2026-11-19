# 绘本叙事课堂（`picture-book-k12-deck`）

> 本文件是 `style_id=picture-book-k12-deck` 的色、字体与版式骨架唯一权威。用户显式要求点名的项覆盖铁律与起手。

## 铁律

- 以米白画布和深墨标题建立安静、连续的阅读秩序，外围家具保持轻量。
- 蓝色负责路径、标签和结构线，陶土色只标记书签、转折或单个关键点。
- 叙事图形、流程、关系图和折线图保持可编辑，先按信息关系排布再补插画化细节。
- 参考页中的故事文字、数字、品牌和结论不进入可复用模板。

## 起手

断言需要时可改；有卡才用卡。画面优先使用大留白、单一主图形和细地面线，不堆叠容器。

**字阶**（标题用 Arial，正文用 Arial；中文回退 Microsoft YaHei，Mac 回退 Helvetica Neue；行高 1.45）：封面主标题 54px / 内容主标题 36px / 副标题 22px / KPI 42px / 正文 20px / 表格与图例 16px / 来源 12px。正文不低于 18px，来源不低于 12px。

**数据卡**：使用 `surface` 或浅色底，配细描边、足够内边距和清晰留白；KPI 数字可用 `kpi`，不要把整块卡片染成强调色。

**封面**：左侧放栏目、小标题和单一主标题，右侧保留一处打开的书或同等重量的主视觉，底部用细线和短元信息收底。

**内容铬层**：沿用 `template.pptx` 预制铬层，正文全部放入 `chrome.contentRegion`；页码仅用户点名时保留。

## 色板

| 角色 | 值 |
| --- | --- |
| primary（标题 / 表头） | `#343239` |
| kpi（KPI 大数字） | `#E8DAC2` |
| accent（编号 / 关键标记） | `#E8DAC2` |
| bg / surface | `#FAF4E8` / `#FFFFFF` |
| textPrimary / textMuted | `#343239`（11.54:1 / 12.64:1） / `#343239`（11.54:1 / 12.64:1） |
| hairline | `#6286AB` |
| series1 … series6 | `#343239` / `#E8DAC2` / `#FFFFFF` / `#6286AB` / `#B66948` / `#8B3A3A` |
| 风险 / 负向 | `#B23A32` |
| onPrimary / onPrimaryMuted | `#FFFFFF`（12.64:1） / `#DCE6EE`（9.99:1） |
| onAccent | `#1F2937`（10.65:1） |
| 行高 / 字体 | 145% / Arial + Microsoft YaHei；中文统一 Microsoft YaHei |

**系列**：以 `series1` 为主系列，后续系列按数据语义递进；`series4` 蓝色用于路径、标签和网格，`series5` 陶土色用于书签或转折，`series6` 深红只用于风险。网格和分隔线使用 `hairline`，不以颜色单独表达结论。

**压色文字**：压在 `primary` 上用 `onPrimary` / `onPrimaryMuted`；压在米色 `accent` 上用 `onAccent`。正文使用 `textPrimary`，辅助说明使用 `textMuted`，在 `bg` / `surface` 上保持可读对比。

## 字体

| 用途 | 西文字体 | 中文字体 | 字号 px | 字重 |
| --- | --- | --- | ---: | --- |
| 封面主标题 | Arial | Microsoft YaHei | 52 | Bold |
| 内容主标题 | Arial | Microsoft YaHei | 34 | Bold |
| 副标题 | Arial | Microsoft YaHei | 20 | 400 |
| 正文 | Arial | Microsoft YaHei | 18 | 400 |
| 数字与 KPI | Arial | Microsoft YaHei | 40 | Bold |
| 栏目与页码 | Arial | Microsoft YaHei | 12 | 700 |
| 来源注释 | Arial | Microsoft YaHei | 12 | 400 |

运行时用 `fontFamily: Arial` + `eaFont: Microsoft YaHei`；Microsoft YaHei 已覆盖西文时只写 `fontFamily: Microsoft YaHei`。粗体用 `bold: true`、斜体用 `italic: true`，`fontFamily` 只写族名。正文行高 1.45，短标签行高 1.3。

## 表格与图表

- 表格（无表格；色板推导；表头字/底 9.17:1）：每次 `addTable` 都传这个 `style`，不依赖默认。
```js
const style = {header:{fill:"#E8DAC2",text:"#343239",bold:true},band:"#FFFFFF",body:{text:"#343239"},border:{color:"#6286AB",mode:"horizontal"}};
```
- 高亮行/列：`setTableStyle` 的 `edit:{cells:[{row:2,col:0},{row:2,col:1}],shadingColor:"#E8DAC2",textColor:"#343239",bold:true}`；列高亮改为同一 `col` 的格号（字/底 9.17:1）。
- 图表：`addChart` 必传 `seriesColors:['#343239', '#E8DAC2', '#FFFFFF', '#6286AB', '#B66948', '#8B3A3A']`，依次对应 `series1…N`；轴标/图例 `textPrimary`、网格线 `hairline`。
- 卡片内文字：卡片、胶囊、标签直接写进形状（新建形状默认垂直居中）；必须叠 textbox 时设 `bodyPr.anchor:"ctr"` 或把框高收到文字高度。

## 成品样张

本跑风格：`picture-book-k12-deck`。只继承版式骨架、信息密度、占版比例与家具位置；色和字阶以本文件为准，不复制样张案例的文字或数据。

### 参考图

合成样张：`{skill_root}/pptx-craft/references/styles/picture-book-k12-deck/preview/sheet.png`。格号按左到右、上到下排列：1 封面、2 结束、3–9 内容母版。以下均为样张。

- 第 1 格：左侧栏目、两行大标题和副题，右侧一本打开的书作封面主视觉。
- 第 2 格：上方教师备注和细线，中部蓝色开放提问，底部来源线收束结束页。
- 第 3 格：标题与结论副题下方放三张角色卡，每卡有头像、名字、性格词、说明和台词，底部接课堂提问。
- 第 4 格：一条横向编号时间线串联开端、经过、高潮、结局四步，每步有小插图、两行解释和底部复述提示。
- 第 5 格：中央书车向左右两条路线分叉，书架与书页作为两端目的地。
- 第 6 格：书签起点在上，两组故事分支和四个叶节点在下，形成清楚的树状层级。
- 第 7 格：四段蓝、锈、沙、深色圆环围绕中心书签，表情标签和图例表达心情构成。
- 第 8 格：左右两栏各有一幅小场景与三条编号观察证据，中线分隔，底部汇总相同与不同。
- 第 9 格：教师备注下方一张带刻度与数据点的折线图，底部标注篇章范围。

样张只定骨架：图形用矩形、圆、连接线、箭头、原生图表或表格等引擎可画元素重建；图表形态按本页论点与数据关系选，不复制样张数据，也不为了像样张编数。main agent 绘制前先列出全本内容页的「页码→格号」分配表，再按信息关系选格：同一格通常最多用 2 次，相邻内容页不用同一格，同一页型第二次出现改用备选格；只有合格格都已用满 2 次时，才允许第 3 次复用，仍不相邻，并在分配表注明「超额复用」。main agent 在全本计划中保留合成图完整路径、格号与该行约束。结构页由 main agent 自己画前 Read 合成图并只参照对应格。用户自带版式参考图的布局要点覆盖本表的对应布局。

### 页型 → 首选格 + 备选格 + 布局约束

| 页型 | 首选格 | 备选格 | 布局约束 |
| --- | --- | --- | --- |
| 封面 | 第 1 格 | — | 左侧单一主标题，右侧书本主视觉，底部年龄信息收束。 |
| 结束 | 第 2 格 | — | 中部保留提问焦点，下方开放提示，底部保留来源线。 |
| 数据对比/趋势 | 第 9 格 | 第 7 格 | 连续变化用折线、数据点与刻度；情绪构成改用四色圆环。 |
| 流程/路径 | 第 4 格 | 第 5 格 | 四步顺序用编号、短解释与小图标；分叉选择用书车双路径。 |
| 矩阵/评分 | 第 8 格 | 第 7 格 | 两组观察证据在左右两栏对齐；四类状态用情绪圆环。 |
| 分层/架构 | 第 6 格 | 第 3 格 | 故事归属用上中下树状连接；角色分组用三张信息卡。 |
| 指标焦点/大数字 | 第 7 格 | 第 9 格 | 重点数字可放圆环中心；连续数值改用折线标点。 |
| 关系网络/协同枢纽 | 第 5 格 | 第 6 格 | 书车作为分叉枢纽；有上下归属时改用树状层级。 |
| 多图表组合看板/构成趋势 | 第 9 格 | 第 7 格 | 趋势主图优先；构成关系用圆环和简短图例。 |
| 文字要点/论证 | 第 3 格 | 第 8 格 | 角色要点分放三张卡；证据对读用带编号的双栏。 |

## 铬层

本套使用同目录 `template.pptx` 的预制原生铬层，`template.json.chrome.contentRegion` 为正文安全区。main agent 沿用模板并按 `chrome.fields` 的几何填写外围字段；正文、标题和副标题都放在 `contentRegion` 内。

- `[PROJECT]`（project）：填项目、课程或系统短名；缺失时清空。
- `[SOURCE]`（source）：填短来源和口径；过长来源移入正文脚注。
- `[PAGE]`（page）：仅用户点名时填写页码，否则清空。

固定家具是米白背景、顶部项目短标签、底部来源线和页码槽；正文区不覆盖外围字段。铬层预览路径为 `preview/chrome.png`，由发布流程在沙箱外生成。

## 参考资产

- [设计板]({skill_root}/pptx-craft/references/styles/picture-book-k12-deck/preview/sheet.png)
- [合成样张]({skill_root}/pptx-craft/references/styles/picture-book-k12-deck/preview/sheet.png)
- [原生铬层]({skill_root}/pptx-craft/references/styles/picture-book-k12-deck/template.pptx) · [资产清单]({skill_root}/pptx-craft/references/styles/picture-book-k12-deck/template.json)
