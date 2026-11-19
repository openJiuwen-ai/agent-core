# 架构决策评审（`architecture-review-deck`）

> 本文件是 `style_id=architecture-review-deck` 的色、字和版式骨架唯一权威；用户显式要求覆盖本文件。

## 铁律

- 以石灰米白画布 `#ECEBE5`、炭黑标题和细规则线建立清楚的工程阅读秩序，外围家具保持轻量。
- 梅子紫只用于编号、关键节点、选中项和单点判断；琥珀色用于第二类状态或决策提示，不铺满整块内容区。
- 架构图、流程、比较表、风险图和时间序列优先使用可编辑原生对象，先按信息关系排布再补装饰。
- 样张中的项目名称、品牌、数字和结论只作为示例，不进入可复用模板；正文统一放在 `chrome.contentRegion` 内。

## 起手

**字阶**（Arial；中文回退 Microsoft YaHei / SimSun；等宽字段用 Courier New；行高 1.45）：封面主标题 54px / 内容主标题 36px / 副标题 22px / KPI 42px / 正文 20px / 表格与图例 16px / 来源 12px。中文标题可比英文样张收 2–4px，正文不低于 18px，来源不低于 12px。

**数据卡**：默认用 `surface` 白底、`hairline` 细描边和足够内边距；KPI 数字使用 `kpi`，状态或选中节点使用 `accent` / `series5`，不把整块卡片染成强调色。

**封面**：左侧放栏目和两行主标题，标题下保留短线与一句范围说明；右侧只保留一处几何主视觉，底部用系统、负责人和日期等元信息收底。

**内容铬层**：沿用 `template.pptx` 的浅底、页眉规则线和页脚家具；标题、副标题、正文、图表和表格全部放进 `chrome.contentRegion`，页码仅用户点名时保留。

## 字体

| 用途 | 西文字体 | 中文字体 | 字号 px | 字重 |
| --- | --- | --- | ---: | --- |
| 封面主标题 | Arial | Microsoft YaHei | 54 | 700 |
| 内容主标题 | Arial | Microsoft YaHei | 36 | 700 |
| 副标题 | Arial | Microsoft YaHei | 22 | 400 |
| 正文 | Arial | Microsoft YaHei | 20 | 400 |
| 数字与 KPI | Arial | Microsoft YaHei | 42 | 700 |
| 栏目与页码 | Courier New | Microsoft YaHei | 12–14 | 400 |
| 来源注释 | Courier New | Microsoft YaHei | 12 | 400 |
| 手写 / 批注点缀 | Arial | KaiTi（Mac 回退 Kaiti SC） | 18 | 400 |

运行时英文与数字沿用上表西文字体；中文 run 写 `fontFamily: Arial` + `eaFont: Microsoft YaHei`。Microsoft YaHei 覆盖西文时可只写 `fontFamily: Microsoft YaHei`；宋体内容使用 `SimSun`（Mac 回退 Songti SC）。粗体用 `bold: true`、斜体用 `italic: true`，`fontFamily` 只写族名。正文行高 1.45，批注行高 1.35。

## 色板

| 角色 | 值 |
| --- | --- |
| primary（标题 / 表头） | `#282D30` |
| kpi（KPI 大数字） | `#694F64` |
| accent（编号 / 关键标记） | `#694F64` |
| bg / surface | `#ECEBE5` / `#FFFFFF` |
| textPrimary / textMuted | `#282D30`（11.66:1 / 13.92:1） / `#5B5E60`（5.47:1 / 6.53:1） |
| hairline | `#DCD7DE` |
| series1 … series6 | `#282D30` / `#694F64` / `#FFFFFF` / `#DCD7DE` / `#C89B55` / `#8B3A3A` |
| 风险 / 负向 | `#B23A32` |
| onPrimary / onPrimaryMuted | `#FFFFFF`（13.92:1） / `#DCE6EE`（11.00:1） |
| onAccent | `#FFFFFF`（7.23:1） |
| 行高 / 字体 | 145% / Arial + Courier New；中文 Microsoft YaHei，宋体 SimSun，批注 KaiTi |

**系列**：需要 N 个互不相同的系列色时按 `series1` … `seriesN` 顺序使用。`series1` 负责基线与结构，`series2` 负责主强调，`series5` 负责正向或选中状态，`series6` 负责风险提示；轴标、图例和说明使用 `textPrimary` 或 `textMuted`，网格线使用 `hairline`。

**压色文字**：压在 `primary` 上用 `onPrimary` / `onPrimaryMuted`；压在 `accent` 上用 `onAccent`。正文放在 `bg` / `surface` 上使用已列对比度的 `textPrimary` / `textMuted`。琥珀 `#C89B55` 只作块面或节点，深色文字压在其上。

## 表格与图表

- 表格（第9格风险清单；表头字/底 11.66:1）：每次 `addTable` 都传这个 `style`，不依赖默认。
```js
const style = {header:{fill:"#ECEBE5",text:"#282D30",bold:true},band:"#FFFFFF",body:{text:"#282D30"},border:{color:"#DCD7DE",mode:"horizontal"}};
```
- 高亮行/列：`setTableStyle` 的 `edit:{cells:[{row:2,col:0},{row:2,col:1}],shadingColor:"#694F64",textColor:"#FFFFFF",bold:true}`；列高亮改为同一 `col` 的格号（字/底 7.23:1）。
- 图表：`addChart` 必传 `seriesColors:['#282D30', '#694F64', '#FFFFFF', '#DCD7DE', '#C89B55', '#8B3A3A']`，依次对应 `series1…N`；轴标/图例 `textPrimary` 或 `textMuted`、网格线 `hairline`。
- 卡片内文字：卡片、胶囊、标签直接写进形状（新建形状默认垂直居中）；必须叠 textbox 时设 `bodyPr.anchor:"ctr"` 或把框高收到文字高度。

## 成品样张

### 参考图

合成样张：`{skill_root}/pptx-craft/references/styles/architecture-review-deck/preview/sheet.png`。格号按左到右、上到下排列：1 封面、2 结束、3–9 内容母版。以下只继承骨架、信息密度、占版比例和收底位置，不复制样张案例文字、数字或结论。样张选取架构图、矩阵、流程、时间序列和风险图，七个内容格各自承担不同的图形关系。

- 第 1 格：左上栏目与双行主标题占主区，右侧梅子紫、淡紫与琥珀圆弧形成主视觉，底部元信息与规则线收底。
- 第 2 格：左中两行结束判断与行动提示，右侧三步编号节点以细箭头串联，页脚保持轻量。
- 第 3 格：标题与结论副题置顶；根系统经三条职责分支连接六个服务节点，每级均写职责、负责人或指标；旁侧四条评审要点与编号批注，底部结论和来源收束。
- 第 4 格：中央核心系统与用户、相邻应用和外部服务形成带方向的关系网络；箭头标协议与频次，周围编号批注、右侧边界评审与图例、底部结论说明接口责任。
- 第 5 格：双折线图保留月份与利用率双轴、数据标签、80% 阈值和图例；图中四个批注解释拐点，右侧容量评审要点、底部口径与行动带补足决策信息。
- 第 6 格：请求流与数据流上下两行跨越信任边界，五个节点依次连接，右侧编号说明解释处理环节。
- 第 7 格：四段环形图和中央总量占左侧，周边批注逐段解释驱动与优化信号；中部图例列份额和费用范围，右侧四条成本评审要点，底部给结论与来源。
- 第 8 格：五阶段发布序列由编号圆点、箭头和状态色连接，每步下挂目标与验收口径，底部并列依赖与职责。
- 第 9 格：左侧风险热力散点矩阵以可能性和影响双轴定位风险，右侧响应表对齐编号、触发条件、缓解与责任。

样张只定骨架、密度与关系；图形用矩形、圆、连接线、箭头、原生图表或表格等可编辑元素重建，按本页论点决定具体数据。先列页码→格号分配表：同一格通常最多用 2 次，相邻内容页不用同一格，同一页型第二次出现改用备选格；合格格耗尽才允许不相邻的超额复用，并在分配表注明“超额复用”。

### 页型 → 首选格 + 备选格 + 布局约束

| 页型 | 首选格 | 备选格 | 布局约束 |
| --- | --- | --- | --- |
| 封面 | 第 1 格 | — | 双行标题与几何主视觉保持左右分区，底部元信息和规则线收底。 |
| 结束 | 第 2 格 | — | 左中结论与右侧三步行动节点对应，底部保留结束提示。 |
| 数据对比/趋势 | 第 5 格 | 第 7 格 | 折线双轴、数据标签、阈值和图例完整，图内批注与右侧四条评审要点对应。 |
| 流程/路径 | 第 6 格 | 第 8 格 | 数据流按方向跨越信任边界；备选发布序列标阶段和验收。 |
| 矩阵/评分 | 第 9 格 | 第 3 格 | 风险点按可能性与影响双轴定位；备选职责树展示层级。 |
| 分层/架构 | 第 3 格 | 第 4 格 | 根系统到职责与服务分层；备选系统上下文网络。 |
| 指标焦点/大数字 | 第 7 格 | 第 5 格 | 环形中央总量与份额图例同口径，每段批注驱动与优化信号，底部给来源。 |
| 关系网络/协同枢纽 | 第 4 格 | 第 3 格 | 核心系统居中，外部主体以带协议和方向的箭头连接，右侧给边界要点与图例。 |
| 多图表组合看板/构成趋势 | 第 9 格 | 第 5 格 | 风险矩阵与响应表共用编号；备选趋势图与阈值注释。 |
| 文字要点/论证 | 第 8 格 | 第 6 格 | 发布阶段挂短句与依赖；备选数据流在节点旁说明输入输出。 |

## 铬层

本套沿用 `template.pptx` 的预制浅底、页眉细线、右上章节和页脚家具。`template.json.chrome.contentRegion` 为 1280×720 px 画布中的正文安全区（x=34、y=70、宽 1210、高 582）；正文、标题、副标题、图表和表格全部放入 `chrome.contentRegion`，不覆盖页眉和页脚。

按 `chrome.fields` 的几何填写外围字段：

- `[PROJECT]`（project）：填项目、系统或评审对象短名；缺失时清空，过长内容移入正文标题。
- `[SECTION]`（section）：填栏目、章节或阶段短名；保持单行，不把论点塞进字段。
- `[SOURCE]`（source）：填短来源、版本或口径；完整出处放入正文脚注或来源区。
- `[PAGE]`（page）：仅用户点名时填写页码，否则清空。

## 参考资产

- [设计板]({skill_root}/pptx-craft/references/styles/architecture-review-deck/preview/sheet.png)
- [合成样张]({skill_root}/pptx-craft/references/styles/architecture-review-deck/preview/sheet.png)
- [原始封面]({skill_root}/pptx-craft/references/styles/architecture-review-deck/preview/sheet.png)
- [原生铬层](template.pptx) · [资产清单](template.json)
