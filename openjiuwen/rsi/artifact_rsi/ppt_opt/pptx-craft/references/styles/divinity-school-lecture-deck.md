# 神学院讲座（`divinity-school-lecture-deck`）

> 本文件是 `style_id=divinity-school-lecture-deck` 的色、字和版式骨架唯一权威；用户显式要求点名的项覆盖铁律与起手。

## 铁律

- 以 #F3EFE6 画布和 #472F35 主文字建立稳定阅读秩序，外围家具保持轻量。
- 关键判断和编号只落在强调色短线、节点或单个数据焦点上。
- 图表、表格和流程保持可编辑，先按信息关系排布再补装饰。
- 参考页中的业务文字、数字、品牌和结论不进入可复用模板。

## 起手

**字阶**（Georgia（Mac 回退 Georgia） / Segoe UI（Mac 回退 Helvetica Neue）；中文回退 SimSun / Microsoft YaHei，行高 1.45）：封面主标题 54px / 内容主标题 34px / 副标题 22px / KPI 42px / 正文 18px / 表格与图例 16px / 来源 12px。正文不低于 18px，来源不低于 12px。

**数据卡**：使用 `surface` 或浅色底，细描边和充足内边距；只有 KPI 数字使用 `kpi` 或 `accent`，避免把整块卡片染成强调色。

**封面**：保持单一主标题和一处主视觉，品牌、栏目与底部来源沿用预制家具，留白优先。

**内容铬层**：沿用 `template.pptx` 预制铬层，正文全部放入 `chrome.contentRegion`；页码仅用户点名时保留。

## 字体

| 用途 | 西文字体 | 中文字体 | 字号 px | 字重 |
| --- | --- | --- | ---: | --- |
| 封面主标题 | Georgia（Mac 回退 Georgia） | SimSun（Mac 回退 Songti SC） | 54 | Regular |
| 内容主标题 | Georgia（Mac 回退 Georgia） | SimSun（Mac 回退 Songti SC） | 34 | Regular |
| 副标题 | Segoe UI（Mac 回退 Helvetica Neue） | Microsoft YaHei | 22 | Regular |
| 正文 | Segoe UI（Mac 回退 Helvetica Neue） | Microsoft YaHei | 18 | Regular |
| 数字与 KPI | Segoe UI（Mac 回退 Helvetica Neue） | Microsoft YaHei | 42 | Bold |
| 栏目与页码 | Segoe UI（Mac 回退 Helvetica Neue） | Microsoft YaHei | 12 | Bold / Regular |
| 来源注释 | Segoe UI（Mac 回退 Helvetica Neue） | Microsoft YaHei | 12 | Regular |
| 手写 / 批注点缀 | Segoe UI（Mac 回退 Helvetica Neue） | KaiTi（Mac 回退 Kaiti SC） | 16 | Italic |

运行时，衬线标题 run 使用 `fontFamily: Georgia` + `eaFont: SimSun`；无衬线正文使用 `fontFamily: Segoe UI` + `eaFont: Microsoft YaHei`；手写或批注使用 `fontFamily: Segoe UI` + `eaFont: KaiTi`，并设置 `italic: true`。Georgia 的 Mac 回退为 Georgia，Segoe UI 的 Mac 回退为 Helvetica Neue；中文字体本身覆盖西文时可只写 `fontFamily`。粗体用 `bold: true`、斜体用 `italic: true`，`fontFamily` 只写族名。

## 色板

| 角色 | 值 |
| --- | --- |
| primary（标题 / 表头） | `#472F35` |
| kpi（KPI 大数字） | `#27282A` |
| accent（编号 / 关键标记） | `#27282A` |
| bg / surface | `#F3EFE6` / `#FFFFFF` |
| textPrimary / textMuted | `#472F35`（10.60:1 / 12.17:1） / `#472F35`（10.60:1 / 12.17:1） |
| hairline | `#71818A` |
| series1 … series6 | `#472F35` / `#27282A` / `#FFFFFF` / `#71818A` / `#A58253` / `#8B3A3A` |
| 风险 / 负向 | `#B23A32` |
| onPrimary / onPrimaryMuted | `#FFFFFF`（12.17:1） / `#DCE6EE`（9.62:1） |
| onAccent | `#FFFFFF`（14.76:1） |
| 行高 / 字体 | 145% / Georgia（Mac 回退 Georgia） + SimSun；Segoe UI（Mac 回退 Helvetica Neue） + Microsoft YaHei |

**系列**：以 `series1` 为主系列，后续系列按数据语义递进；网格和分隔线使用 `hairline`，不以颜色单独表达结论。

**压色文字**：压在 `primary` 上用 `onPrimary`，压在 `accent` 上用 `onAccent`；正文使用 `textPrimary`，辅助文字使用 `textMuted`，两者在 `bg` / `surface` 上均保持可读对比。

## 表格与图表

- 表格（第5格 MOVE/SAY/AVOID 表；表头字/底 10.60:1）：每次 `addTable` 都传这个 `style`，不依赖默认。
```js
const style = {header:{fill:"#F3EFE6",text:"#472F35",bold:true},band:"#FFFFFF",body:{text:"#472F35"},border:{color:"#A58253",mode:"horizontal"}};
```
- 高亮行/列：`setTableStyle` 的 `edit:{cells:[{row:2,col:0},{row:2,col:1}],shadingColor:"#472F35",textColor:"#FFFFFF",bold:true}`；列高亮改为同一 `col` 的格号（字/底 12.17:1）。
- 图表：`addChart` 必传 `seriesColors:['#472F35', '#27282A', '#FFFFFF', '#71818A', '#A58253', '#8B3A3A']`，依次对应 `series1…N`；轴标/图例 `textPrimary`、网格线 `hairline`。
- 卡片内文字：卡片、胶囊、标签直接写进形状（新建形状默认垂直居中）；必须叠 textbox 时设 `bodyPr.anchor:"ctr"` 或把框高收到文字高度。

## 成品样张

### 参考图

合成样张：`{skill_root}/pptx-craft/references/styles/divinity-school-lecture-deck/preview/sheet.png`。格号按左到右、上到下排列：1 封面、2 结束、3–9 内容母版。只继承骨架、密度和收底，不复制文字与数据。

- 第 1 格：封面大号酒红衬线标题占左侧，右侧窄栏放斜体短句；上沿与下沿用古金细线和元信息定界。
- 第 2 格：结束页中央单一酒红结论占版心，细金线分隔短副句，底部小来源保持留白。
- 第 3 格：三条编号论点纵向叠放；每条左侧古金数字、右侧酒红短论点和解释，细行线逐条分隔。
- 第 4 格：横向三阶段流程以酒红阶段词和古金箭头串联，节点下方短注释，底部一条来源线。
- 第 5 格：唯一表格格用三列细网格承载动作、说法与避免项；酒红首列、古金表线和短来源收底。
- 第 6 格：上半区大号引文，下半区两栏证据并列；中央细分隔线把已提供与仍缺失的证据区分。
- 第 7 格：三层树状层级图由共同照护下分个人回应与群体支持，再接四个叶节点；古金正交线显示责任层次。
- 第 8 格：开放四象限以行动速度为横轴、回应深度为纵轴；古金十字轴和四个酒红判断词表达取舍。
- 第 9 格：需要者居中，倾听者、家人、同伴、社群与专业支持环绕；细金实线和虚线显示协作与跟进。

样张只定骨架：图形用矩形、圆、连接线、箭头、原生图表或表格等引擎可画元素重建；图表形态按本页论点与数据关系选，不复制样张数据，也不为了像样张编数。

先列页码→格号分配表：同一格通常最多用 2 次，相邻内容页不用同一格，同一页型第二次出现改用备选格；合格格耗尽才允许不相邻的超额复用并注明。

### 页型 → 首选格 + 备选格 + 布局约束

| 页型 | 首选格 | 备选格 | 布局约束 |
| --- | --- | --- | --- |
| 封面 | 第 1 格 | — | 沿用原封面的标题、主视觉与页脚家具。 |
| 结束 | 第 2 格 | — | 沿用原结束页的单一判断、短说明与底部家具。 |
| 数据对比/趋势 | 第 8 格 | 第 5 格 | 概念对照优先开放四象限；需要逐项读数或措辞时用唯一表格格。 |
| 流程/路径 | 第 4 格 | 第 7 格 | 首选横向三阶段箭头；分叉责任路径改用三级层级树。 |
| 矩阵/评分 | 第 8 格 | 第 5 格 | 首选有明示双轴的四象限；逐项评分或措辞核对用细线表格。 |
| 分层/架构 | 第 7 格 | 第 3 格 | 首选根、枝、叶三级树；线性论证层次用纵向编号论点。 |
| 指标焦点/大数字 | 第 3 格 | 第 6 格 | 用左侧显著编号集中呈现关键判断；备选大引文配两栏证据。 |
| 关系网络/协同枢纽 | 第 9 格 | 第 7 格 | 首选中心节点与周边角色的细线网络；备选责任树明确上下层级。 |
| 多图表组合看板/构成趋势 | 第 8 格 | 第 9 格 | 概念组合用四象限；角色关系用枢纽网络，解释文字贴近节点。 |
| 文字要点/论证 | 第 6 格 | 第 3 格 | 原文与解释优先大引文加两栏证据；分点论证用纵向编号列。 |

## 铬层

沿用 `template.pptx` 的预制背景、规则线和外围家具；`chrome.canvas` 为 1280×720 px，正文放在 `chrome.contentRegion`（x=62, y=132, width=1156, height=482）内；`chrome.fields` 中的占位按下列规则填写。

- `[SECTION]`（section）：填栏目、章节或阶段；缺失时清空。
- `[PROJECT]`（project）：填项目、课程或系统短名；缺失时清空。
- `[SOURCE]`（source）：填短来源和口径；过长来源移入正文脚注。
- `[PAGE]`（page）：仅用户点名时填写页码，否则清空。
- 内容铬层：沿用 `template.pptx` 预制铬层。
