# 人文研讨（`humanities-seminar-deck`）

> 本文件是 `style_id=humanities-seminar-deck` 的色、字和版式骨架唯一权威；用户显式要求覆盖本文件。

## 铁律

- 以象牙纸面、学院蓝标题和酒红论证强调建立阅读基线，内容区保持清晰的主次层级。
- 深墨色只落在关键结论、节点或单点标记，不把强调色铺满正文背景。
- 图表、表格和流程优先使用可编辑原生对象，样张中的文字与数据不作为模板事实。
- 同一页只保留一个主骨架；细线、页眉和页脚花饰服务于分组，不侵入正文安全区。

## 起手

**字阶**（英文 Georgia / Arial；中文回退 SimSun / Microsoft YaHei；行高 1.4）：封面主标题 58px / 内容主标题 44px / 副标题 26px / KPI 42px / 正文 18px / 表格与图例 15px / 来源 12px。正文不低于 18px，来源不低于 12px；中文标题按英文样张比例略收，长标题优先断行而不是压缩字号。
**数据卡**：使用白底和黄铜细描边；仅 KPI 数字使用 `kpi` 色。状态或单点判断使用 `accent` 或酒红系列色，说明文字使用 `textPrimary` / `textMuted`。
**封面**：保留左侧主标题、右侧引文和中部舞台光斑这一单一入口；标题下接短说明，底部以细线和署名收底，不叠加卡片网格。
**内容铬层**：沿用 `template.pptx` 预制铬层，正文置于 `chrome.contentRegion`；外围 `[SECTION]`、`[PAGE]`、`[SOURCE]` 只填字段，不把正文挤入页眉或页脚。

## 色板

| 角色 | 值 |
| --- | --- |
| primary（标题 / 表头） | `#0F4D92` |
| kpi（KPI 大数字） | `#645B4C` |
| accent（关键结论 / 编号） | `#1B1B1B` |
| bg / surface | `#F4ECD8` / `#FFFFFF` |
| textPrimary / textMuted | `#1B1B1B`（14.63:1） / `#645B4C`（5.68:1） |
| hairline | `#A88953` |
| series1 … series6 | `#0F4D92` / `#1B1B1B` / `#645B4C` / `#7C2638` / `#A88953` / `#2F5D62` |
| 风险 / 负向 | `#8B2D2D` |
| onPrimary / onPrimaryMuted | `#FFFFFF`（8.41:1） / `#FFFFFF`（8.41:1） |
| onAccent | `#FFFFFF`（17.22:1） |
| 行高 / 字体 | 140% / Georgia + SimSun；Arial + Microsoft YaHei |

主标题蓝 `#0F4D92` 对象牙底为 **7.14:1**；`kpi` 棕 `#645B4C` 对象牙底为 **5.68:1**；正文深墨 `#1B1B1B` 对象牙底为 **14.63:1**。黄铜 `#A88953` 对象牙底为 **2.80:1**，只用于规则线、光斑和非文字装饰，不承担小字正文。白字压在主标题蓝上为 **8.41:1**，压在深墨强调底上为 **17.22:1**。

**系列**：主系列沿用 `primary`，辅助系列依次使用 `series2…series6`；网格线用 `hairline`，避免浅色系列相邻时失去区分。`kpi` 只用于数字和单点状态，酒红用于论证强调，黄铜不作为文字系列。

**压色文字**：压在 `primary` 填充上用 `onPrimary` / `onPrimaryMuted`；压在 `accent` 填充上用 `onAccent`。正文在 `bg` / `surface` 上使用 `textPrimary` 或 `textMuted`。

## 字体

| 用途 | 西文字体 | 中文字体 | 字号 px | 字重 |
| --- | --- | --- | ---: | --- |
| 封面主标题 | Georgia | `SimSun`（Mac 回退 Songti SC） | 58 | Regular |
| 内容主标题 | Georgia | `SimSun`（Mac 回退 Songti SC） | 44 | Regular |
| 副标题 | Arial | `Microsoft YaHei` | 26 | Regular |
| 正文 | Georgia | `SimSun`（Mac 回退 Songti SC） | 18 | Regular |
| 数字与 KPI | Georgia | `SimSun`（Mac 回退 Songti SC） | 42 | Semibold |
| 栏目与页码 | Consolas（Mac 回退 Menlo） | `Microsoft YaHei` | 15 | Regular |
| 来源注释 | Arial | `Microsoft YaHei` | 12 | Regular / Italic |
| 手写 / 批注点缀 | Georgia | `KaiTi`（Mac 回退 Kaiti SC） | 20 | Italic |

运行时英文使用 `fontFamily`，中文使用 `eaFont`；Microsoft YaHei 能覆盖中英文的栏目、页码和来源可只写 `fontFamily: Microsoft YaHei`。粗体用 `bold: true`、斜体用 `italic: true`，`fontFamily` 只写族名。正文行高取 1.4–1.5，长引文不低于 18px。

## 表格与图表

- 表格（第6格语句/效果/边界表；表头字/底 8.41:1）：每次 `addTable` 都传这个 `style`，不依赖默认。
```js
const style = {header:{fill:"#0F4D92",text:"#FFFFFF",bold:true},band:"#F4ECD8",body:{text:"#1B1B1B"},border:{color:"#A88953",mode:"horizontal"}};
```
- 高亮行/列：`setTableStyle` 的 `edit:{cells:[{row:2,col:0},{row:2,col:1}],shadingColor:"#0F4D92",textColor:"#FFFFFF",bold:true}`；列高亮改为同一 `col` 的格号（字/底 8.41:1）。
- 图表：`addChart` 必传 `seriesColors:['#0F4D92', '#1B1B1B', '#645B4C', '#7C2638', '#A88953', '#2F5D62']`，依次对应 `series1…N`；轴标/图例 `textPrimary`、网格线 `hairline`。
- 卡片内文字：卡片、胶囊、标签直接写进形状（新建形状默认垂直居中）；必须叠 textbox 时设 `bodyPr.anchor:"ctr"` 或把框高收到文字高度。

## 成品样张

### 参考图

合成样张：`{skill_root}/pptx-craft/references/styles/humanities-seminar-deck/preview/sheet.png`。格号按左到右、上到下排列：1 封面、2 结束、3–9 内容母版。只继承骨架、密度和收底，不复制样张中的文字与数据。

- 第 1 格：左侧两级蓝色大标题，右侧酒红斜体引文；舞台光斑、细金线和底部署名保留封面张力。
- 第 2 格：中央蓝色大结论与一行解释，短金线和酒红菱形分隔，底部柔和光斑留白。
- 第 3 格：三层论证树由核心问题分到人物语言和舞台行动，再到四个带短证据的叶节点；图下三条批注、右侧四条边注和底部判断保留阅读密度。
- 第 4 格：左侧大块蓝底原文引文，右侧窄栏三条修辞批注；酒红副题与底部解释句形成细读骨架。
- 第 5 格：开放四象限由文本证据和历史语境两轴交叉；四个蓝或酒红短判断占据四区，底部金线接解释。
- 第 6 格：唯一表格格以三列表头与细行线逐项对齐措辞、局部效果和证明边界，下方蓝框收束模式判断。
- 第 7 格：两张并排的罗马编号观点卡分别承载学者论点与来源，底部酒红判断带合并两种读法。
- 第 8 格：舞台关系框先定位人物话语，再以箭头连接右下消息节点；底部两行判断解释语言与行动的关系。
- 第 9 格：四节点横向时间线按情节顺序排列，节点下有短引文和出处；下半区背景段与问题窄栏对照。

样张只定骨架，图表按数据选。先列页码→格号分配表：同一格通常最多用 2 次，相邻内容页不用同一格，同一页型第二次出现改用备选格；合格格耗尽才允许不相邻的超额复用并注明。

### 页型 → 首选格 + 备选格 + 布局约束

| 页型 | 首选格 | 备选格 | 布局约束 |
| --- | --- | --- | --- |
| 封面 | 第 1 格 | — | 沿用原封面的标题、主视觉与页脚家具。 |
| 结束 | 第 2 格 | — | 沿用原结束页的单一判断、短说明与底部家具。 |
| 数据对比/趋势 | 第 9 格 | 第 5 格 | 变化顺序优先带引文的四节点时间线；双维判断用四象限。 |
| 流程/路径 | 第 9 格 | 第 3 格 | 历史顺序用横向时间线；论证分叉用三级树，叶节点短证据与右侧边注同时保留。 |
| 矩阵/评分 | 第 5 格 | 第 6 格 | 首选文本证据与历史语境双轴四象限；逐项措辞分析用唯一表格格。 |
| 分层/架构 | 第 3 格 | 第 8 格 | 首选问题、两支论证、四个证据叶节点的三级树，图下三条批注解释层间关系。 |
| 指标焦点/大数字 | 第 9 格 | 第 3 格 | 焦点判断结合时间节点给出处；抽象主问题可用树根节点与右侧四条边注强调。 |
| 关系网络/协同枢纽 | 第 8 格 | 第 7 格 | 首选舞台主节点到消息节点的箭头关系；双学者关系用并排观点卡。 |
| 多图表组合看板/构成趋势 | 第 5 格 | 第 9 格 | 概念构成用四象限；叙事趋势用有注释的时间线。 |
| 文字要点/论证 | 第 4 格 | 第 7 格 | 原文细读用蓝底引文配右侧批注；学术争议用双栏观点与底部判断。 |

## 铬层

本套使用同目录 `template.pptx` 的预制原生铬层，`template.json.chrome.contentRegion` 为正文安全区：`x=64, y=84, width=1152, height=558`（单位 px）。固定家具是象牙底、页眉规则线、页脚短线与边缘花饰；正文、标题和副标题都放在 `chrome.contentRegion` 内。

沿用 `chrome.fields` 的几何填写外围字段：

| 字段 | 占位符 | 位置与尺寸（px） | 填法 |
| --- | --- | --- | --- |
| section | `[SECTION]` | `x=44, y=22, cx=218, cy=36` | 填项目简称或章节名；缺失时清空。 |
| page | `[PAGE]` | `x=1140, y=23, cx=96, cy=34` | 仅用户点名时保留页码，否则清空。 |
| source | `[SOURCE]` | `x=265, y=665, cx=750, cy=38` | 填精简来源与口径；长书目移入正文参考文献页。 |

复制 `template.pptx` 后只在原位替换这些字段，字段过长先缩写或调整正文，避免侵占边缘线和页码。

## 参考资产

- [合成样张](preview/sheet.png)
- [原生铬层](template.pptx) · [资产清单](template.json)
