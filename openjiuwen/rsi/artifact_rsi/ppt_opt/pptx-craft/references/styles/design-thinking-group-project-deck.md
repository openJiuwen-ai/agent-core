# 设计思维作业（`design-thinking-group-project-deck`）

> 本文件是 `style_id=design-thinking-group-project-deck` 的色、字和版式骨架唯一权威；用户显式要求覆盖本文件。

## 铁律

- 象牙纸面配深墨规则线，所有内容沿清晰水平基线和等宽列展开。
- 芥末黄标记当前焦点或决策门，灰蓝与陶土只承担辅助类别，不做大面积装饰。
- 粗体标题表达一条判断，等宽小字承载字段、注释和来源，正文保持短行。
- 旅程、比较表和洞察条用细线与直角色块表达关系，禁用阴影、立体图标和厚重边框。

## 起手

**字阶**（标题用 Arial，正文用 Arial / Courier New；中文回退 Microsoft YaHei、PingFang SC、Noto Sans CJK SC、思源黑体；行高 1.4）：封面主标题 54px / 内容主标题 38px / 副标题 21px / KPI 36px / 正文 18px / 表格与图例 15px / 来源 12px。正文不低于 13.3px，来源不低于 12px。

**数据卡**：象牙底或浅灰面，深墨文字和细线分隔；芥末黄、灰蓝、陶土只标阶段、类别或重点结果。

**封面**：双线页眉与等宽栏目，左侧两行粗体标题，下方副标题与三段旅程标记，底部来源线收底。

**内容铬层**：沿用 `template.pptx` 预制铬层，象牙底、双线页眉、等宽项目与栏目字段、底部来源和页码；正文全部放入 `chrome.contentRegion`。页码仅用户点名时保留。

## 色板

| 角色 | 值 |
| --- | --- |
| primary（标题 / 表头） | `#22272A` |
| kpi（KPI 大数字） | `#D8B444` |
| accent（项目符 / 编号） | `#D8B444` |
| bg / surface | `#F4F0E7` / `#FFFFFF` |
| textPrimary / textMuted | `#22272A`（13.27:1 对 bg，15.09:1 对 surface） / `#4F5960`（6.30:1 对 bg，7.17:1 对 surface） |
| hairline | `#9DA5AA` |
| series1 … series6 | `#D8B444` / `#7A91A2` / `#B57564` / `#22272A` / `#C8D0D4` / `#E6E0D5` |
| 风险 / 负向 | `#9B4A3E` |
| onPrimary / onPrimaryMuted | `#F4F0E7`（13.27:1） / `#D8D1C3`（9.94:1） |
| onAccent | `#22272A`（7.57:1） |
| 行高 / 字体 | 140% / Arial + Courier New；标题字重 Bold；中文：Microsoft YaHei（中文覆盖西文时只写 `fontFamily`） |

**系列**：芥末黄标记当前阶段或选择，灰蓝用于支持信息，陶土用于第二类重点，深墨负责基线、数值和轴线。系列色按数据关系选用，轴标、图例与网格线继续使用深墨、`textPrimary` 或 `hairline`。

**压色文字**：深墨底用 `onPrimary` / `onPrimaryMuted`，芥末黄底用 `onAccent`；灰蓝和陶土色块上使用深墨大字或加浅色底，不放白色小字。正文 `textPrimary` 对 `bg` / `surface` 分别为 13.27:1 / 15.09:1，`textMuted` 对 `bg` / `surface` 分别为 6.30:1 / 7.17:1，均达到 4.5:1。

## 字体

| 用途 | 西文字体 | 中文字体 | 字号 px | 字重 |
| --- | --- | --- | ---: | --- |
| 封面主标题 | Arial | Microsoft YaHei | 54 | Bold |
| 内容主标题 | Arial | Microsoft YaHei | 38 | Bold |
| 副标题 | Arial | Microsoft YaHei | 21 | 400 |
| 正文 | Arial | Microsoft YaHei | 18 | 400 |
| 数字与 KPI | Arial | Microsoft YaHei | 36 | Bold |
| 栏目与页码 | Courier New | Microsoft YaHei | 15 | 400 |
| 来源注释 | Courier New | Microsoft YaHei | 12 | 400 |

运行时开放 `eaFont`：西文与中文混排的 run 写 `fontFamily: <西文>` + `eaFont: Microsoft YaHei`；Microsoft YaHei 已覆盖西文时只写 `fontFamily: Microsoft YaHei`。粗体用 `bold: true`、斜体用 `italic: true`，`fontFamily` 只写族名。英文样张标题使用 Arial，正文使用 Arial / Courier New；标题字重为 Bold，中文内容按表中字号比英文样张略收，正文行高保持 1.4–1.5。

## 表格与图表

- 表格（第4格模拟人群表；表头字/底 13.27:1）：每次 `addTable` 都传这个 `style`，不依赖默认。
```js
const style = {header:{fill:"#F4F0E7",text:"#22272A",bold:true},band:"#FFFFFF",body:{text:"#22272A"},border:{color:"#9DA5AA",mode:"horizontal"}};
```
- 高亮行/列：`setTableStyle` 的 `edit:{cells:[{row:2,col:0},{row:2,col:1}],shadingColor:"#D8B444",textColor:"#22272A",bold:true}`；列高亮改为同一 `col` 的格号（字/底 7.57:1）。
- 图表：`addChart` 必传 `seriesColors:['#D8B444', '#7A91A2', '#B57564', '#22272A', '#C8D0D4', '#E6E0D5']`，依次对应 `series1…N`；轴标/图例 `textPrimary`、网格线 `hairline`。
- 卡片内文字：卡片、胶囊、标签直接写进形状（新建形状默认垂直居中）；必须叠 textbox 时设 `bodyPr.anchor:"ctr"` 或把框高收到文字高度。

## 成品样张

本套样张只用于版式骨架、信息密度、占版比例和家具位置；色和字阶以本文件为准，不复制样张案例的文字或数据。

### 参考图

合成样张：`{skill_root}/pptx-craft/references/styles/design-thinking-group-project-deck/preview/sheet.png`。格号按左到右、上到下排列：1 封面、2 结束、3–9 内容母版。只继承骨架、密度和收底，不复制文字与数据。

- 第 1 格：双线页眉下两行大标题、副题和三段旅程标记，底部来源线收束。
- 第 2 格：两行结束判断和一行说明，底部长细线与来源字段收束。
- 第 3 格：需求树：根需求分三类并各接两个叶节点；节点短释、三处编号批注和右侧四条洞察同屏，底部判断与来源收束。
- 第 4 格：受访人群比较表：四列字段与三组人群对齐，彩色首列和表底注释保留。
- 第 5 格：用户旅程时间线：四阶段沿横线排列，编号、障碍和短说明对应节点。
- 第 6 格：洞察分行：三条彩色标签接粗体判断与右侧解释，底部结论收束。
- 第 7 格：方案四象限：价值与难度两轴交叉，四区放候选点、区名和图例。
- 第 8 格：共创飞轮：四个环形扇区以顺时针箭头相连，中心聚焦用户需求。
- 第 9 格：双栏周计划：左右两列承载两个阶段，中部决策门与底部条件收束。

样张只定骨架、密度与关系，图表按数据选。先列页码→格号分配表：同一格通常最多用 2 次，相邻内容页不用同一格，同一页型第二次出现改用备选格；合格格耗尽才允许不相邻的超额复用并注明。

### 页型 → 首选格 + 备选格 + 布局约束

| 页型 | 首选格 | 备选格 | 布局约束 |
| --- | --- | --- | --- |
| 封面 | 第 1 格 | — | 两行标题、旅程标记与来源线。 |
| 结束 | 第 2 格 | — | 结束判断占主区，长细线收底。 |
| 数据对比/趋势 | 第 4 格 | 第 7 格 | 字段明细用唯一表格；价值与难度关系用四象限。 |
| 流程/路径 | 第 5 格 | 第 9 格 | 单条旅程时间线；双阶段行动用左右栏。 |
| 矩阵/评分 | 第 7 格 | 第 4 格 | 价值与难度双轴交叉，候选点和图例同时可见。 |
| 分层/架构 | 第 3 格 | 第 6 格 | 树有三级节点和短释，右侧四条洞察与底部判断保持完整。 |
| 指标焦点/大数字 | 第 6 格 | 第 4 格 | 粗体关键判断作视觉焦点，数字贴近对应字段。 |
| 关系网络/协同枢纽 | 第 3 格 | 第 8 格 | 需求树显示父子关系及批注；飞轮展示反馈关系。 |
| 多图表组合看板/构成趋势 | 第 7 格 | 第 8 格 | 矩阵承载分类构成；循环承载阶段反馈。 |
| 文字要点/论证 | 第 6 格 | 第 9 格 | 分行判断接短解释；阶段计划用双栏。 |

## 铬层

沿用 `template.pptx` 的象牙背景、双线页眉、等宽字段和底部规则线。`template.json.chrome.contentRegion` 为 1280×720 画布中的正文安全区，坐标为 x=40、y=140、宽 1200、高 485 px；正文放在 `chrome.contentRegion` 内。

`template.json.chrome.fields` 声明四个外围字段：`[PROJECT]` 填项目简称，`[SECTION]` 填研究环节，`[SOURCE]` 填访谈、观察或材料来源，`[PAGE]` 填页码。缺失值清空；完整研究出处放进正文脚注。页码仅用户点名时保留，否则清空。
