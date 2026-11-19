# 科技极简（`tech-minimal`）

> 本文件是 `style_id=tech-minimal` 这一跑的**色 + 人格唯一权威**。用户显式要求点名的项覆盖铁律与起手。

## 铁律

- **蓝色为主题色，黑色只做文字。** 整页扫一眼，蓝色（含浅蓝淡底）的面积与存在感必须高于近黑；近黑 `#1D1D1F` 只用于标题、正文**文字**，**不做**整行色带、通栏横幅、大圆、卡片或面板底色，也不做装饰线。强调块用 **蓝色填充 + 白字**，或 **浅蓝淡底 + 深字 / `accentDeep` 蓝字**。
- 画布以白 `#FFFFFF` 为主，面板在浅灰 `surface` `#F5F5F7` 与浅蓝淡底 `accentTint` `#EAF2FF` 之间选；高度靠这些浅色分场景，卡片无描边。
- 科技蓝（`kpi` / `accent` `#0071E3`）是全本唯一彩色，**文字与填充都可用**：数字、编号、kicker、链接、图标、节点、徽标标签、选中块、重点列 / 重点行高亮、通栏结论条、进度条、图表主系列。
- 卡片、按钮圆角 8px（标签 5px，面板 12px）；药丸形 980px 给标签、徽标与 CTA。正文与主要注释用 `textPrimary` `#1D1D1F` 或 `textMuted` `#6E6E73`。
- 装饰线、装饰形状（封面细线、网络线、圆弧、结束页两侧衬底）一律用科技蓝或浅蓝色系，不用近黑；封面左缘竖条也是蓝色。

## 起手

断言需要时可改；有卡才用卡。

**字阶**（Microsoft YaHei，中文回退 PingFang SC / Noto Sans CJK SC）：封面主标题 48 / 内容主标题 26（字重 700，行高 1.10）/ 副标题 21 / 卡片标题 15 / 正文 14（行高 1.35）/ KPI 数字 28 / 表格与图例 14 / 来源 12。下限：正文 13.3、来源 12。

**数据卡**：`surface` `#F5F5F7` 或 `accentTint` `#EAF2FF` 底、8px 圆角、无描边、无左条；整页内至少一半的卡用 `accentTint`，不要通篇灰卡。KPI 数字用 `kpi` 色，带图标或图形的 KPI 条把图标底做成浅蓝圆 / 圆角方。

**封面**：白底；左缘一条蓝色竖条贯穿页高；左上 kicker 是蓝色药丸标签（`accent` 填充白字，或 `accentTint` 底配 `accentDeep` 字）；主标题近黑；标题下贴一小段蓝色细线（40×2px，可接两三个蓝色圆点）；副标题 21 `textMuted`；右半是由 `accent` / `accentSoft` 描线与浅蓝圆构成的关系网络或圆弧大视觉，底缘留一排小字导航。封面蓝色面积不少于画面的一成。

**内容铬层**：沿用 `template.pptx` 预制铬层，白底；kicker 是 `kpi` 色文字标签（栏目名），不用横杠或竖杠。页脚来源 14px `textMuted`。页码仅用户点名时放右下角。

运行时：粗体用 `bold: true`、斜体用 `italic: true`，`fontFamily` 只写族名。

**章节页**：左白右 `accentTint` 分场景；章节标签是蓝色药丸（蓝填充白字或蓝描边），章节号用大号蓝色数字，不是黑色色带。

**结束页**：白底；主标题用 `accentDeep` 或 `accent`，副题 `textMuted`；两侧是浅蓝圆 / 网络衬底，底缘是浅蓝柱形或细线收束；不放近黑块与近黑圆。

**重点 / 结论条**：通栏结论用 `accentTint` 底、左侧一枚蓝色图标或蓝色编号圆、结论文字 `textPrimary`；需要更强时整条用 `accent` 填充配 `onAccent` 白字。结论条不用近黑。

## 色板

| 角色 | 值 |
| --- | --- |
| primary（仅标题 / 正文文字，不作填充） | `#1D1D1F` |
| kpi（KPI 大数字） | `#0071E3` |
| accent（主题蓝：填充 / 项目符 / 链接 / 图标） | `#0071E3` |
| accentDeep（浅蓝淡底上的蓝字；深蓝强调） | `#0066CC` |
| accentTint（浅蓝淡底：面板 / 卡片 / 选中态 / 图标底） | `#EAF2FF` |
| accentSoft（中浅蓝：进度条底、图表次系列、网络线） | `#B9D3FD` |
| bg / surface | `#FFFFFF` / `#F5F5F7` |
| textPrimary / textMuted | `#1D1D1F`（16.83:1） / `#6E6E73`（5.07:1） |
| hairline | `#D2D2D7` |
| 风险 / 负向 | `#B3261E` |
| series1 … series4 | `#0071E3` / `#0066CC` / `#B9D3FD` / `#EAF2FF` |
| series5 / series6（实色替代） | `#7A7A7A` / `#1D1D1F` |
| onPrimary / onPrimaryMuted | `#FFFFFF`（16.8:1） / `#86868B`（4.65:1） |
| onAccent | `#FFFFFF`（4.70:1） |
| 行高 / 字体 | 标题 1.07 / 正文 1.47 / Microsoft YaHei |

`accentTint` `#EAF2FF`、`accentSoft` `#B9D3FD` 取自成品样张实测的浅蓝淡底与中浅蓝；`accentDeep` `#0066CC` 压在 `accentTint` 上 4.94:1、压白 5.57:1，**浅蓝淡底上的蓝字用 `accentDeep`，不用 `accent`**（`accent` 压 `accentTint` 只有 4.17:1）。`textPrimary` 压 `accentTint` 14.94:1、`textMuted` 压 `accentTint` 4.50:1。

`textMuted` `#6E6E73` 由档案 `rgba(0,0,0,0.8)` 折成实色。`onPrimaryMuted` `#86868B` 按 ≥4.5:1 从白底档案推导（档案没有暗底中间灰）。

**系列**：需要 N 个互不相同的系列色时用 `series1` … `seriesN`，整体走蓝色明度阶（深蓝 → 中蓝 → 浅蓝）。`kpi`、`accent`、`series1` 同值，三个角色一起用会塌成两色。`series4` `#EAF2FF` 是最浅档，须带 `accentSoft` 描边才看得见。需要与蓝色形成对比的单独一项（如「对照 / 基线」）用 `series5` 灰，不用黑。轴标 / 图例用 `textPrimary` 或 `textMuted`，网格线用 `surface` `#F5F5F7`。

**压色文字**：压在 `accent` 填充上用 `onAccent`（白），压在 `accentDeep` 填充上用白；压在 `accentTint` / `accentSoft` 上用 `textPrimary` 或 `accentDeep`。都 ≥4.5:1。`#000000` 压在 `#0071E3` 上只有 4.47:1，压蓝块用白。`primary` 不作填充，故不设压在其上的文字规则。

## 明度阶

> 本阶梯是**灰阶**，只用于需要多级灰的文字 / 描线 / 图例灰；要做多级强调的填充请用蓝色明度阶 `accent` → `accentDeep` → `accentSoft` → `accentTint`，不要用本阶梯里的近黑作色块。

`ramp(k, N)`（`k = 1…N`）= `primary` 与 `bg` 之间 sRGB 通道等距插值，`t_k = (k-1)/(N-1) × T`；`ramp(1, N) = primary`。本套 `T = 0.396`，末档 `#767678`（对 `onPrimary` 与 `bg` 均为 4.53:1）。阶梯卡在 `bg` 之前。N 级取 `ramp(1,N)` … `ramp(N,N)`，写成 `#RRGGBB` 再填 `fill`。走向：`k` 增大逐级变浅。

| N=5 | `ramp(1,5)` | `ramp(2,5)` | `ramp(3,5)` | `ramp(4,5)` | `ramp(5,5)` |
| --- | --- | --- | --- | --- | --- |
| hex | `#1D1D1F` | `#333335` | `#4A4A4B` | `#606062` | `#767678` |
| vs onPrimary | 16.83 | 12.61 | 8.85 | 6.27 | **4.53** |

| N=4 | `ramp(1,4)` | `ramp(2,4)` | `ramp(3,4)` | `ramp(4,4)` |
| --- | --- | --- | --- | --- |
| hex | `#1D1D1F` | `#3B3B3D` | `#59595A` | `#767678` |
| vs onPrimary | 16.83 | 11.18 | 7.0 | **4.53** |

## 字体

| 用途 | 西文字体 | 中文字体 | 字号 px | 字重 |
| --- | --- | --- | ---: | --- |
| 封面主标题 | Microsoft YaHei | Microsoft YaHei | 48 | Bold |
| 内容主标题 | Microsoft YaHei | Microsoft YaHei | 26 | Bold |
| 副标题 | Microsoft YaHei | Microsoft YaHei | 21 | Regular |
| 正文 | Microsoft YaHei | Microsoft YaHei | 14 | Regular |
| 数字与 KPI | Microsoft YaHei | Microsoft YaHei | 28 | Bold |
| 栏目与页码 | Microsoft YaHei | Microsoft YaHei | 14 | Bold |
| 来源注释 | Microsoft YaHei | Microsoft YaHei | 12 | Regular |

本套中西文统一 Microsoft YaHei（Windows 自带，覆盖西文与中文），运行时只写 `fontFamily: Microsoft YaHei`，不需要 `eaFont`；粗体用 `bold: true`、斜体用 `italic: true`，`fontFamily` 只写族名。字号与起手字阶一致，全局下限仍适用（正文 13.3、来源 12）。

## 表格与图表

- 表格（第3格方案比较表；表头字/底 15.46:1）：每次 `addTable` 都传这个 `style`，不依赖默认。
```js
const style = {header:{fill:"#F5F5F7",text:"#1D1D1F",bold:true},band:"#FFFFFF",body:{text:"#1D1D1F"},border:{color:"#D2D2D7",mode:"horizontal"}};
```
- 高亮行/列：`setTableStyle` 的 `edit:{cells:[{row:2,col:0},{row:2,col:1}],shadingColor:"#0071E3",textColor:"#FFFFFF",bold:true}`；列高亮改为同一 `col` 的格号（字/底 4.70:1）；重点列可再配 `accentTint` `#EAF2FF` 底铺满整列。
- 图表：`addChart` 必传 `seriesColors:['#0071E3', '#0066CC', '#B9D3FD', '#EAF2FF']`，依次对应 `series1…N`；轴标/图例 `primary` 或 `textMuted`、网格线 `surface`。
- 卡片内文字：卡片、胶囊、标签直接写进形状（新建形状默认垂直居中）；必须叠 textbox 时设 `bodyPr.anchor:"ctr"` 或把框高收到文字高度。

## 成品样张

本跑风格：`tech-minimal`。用户要求以阶段输入 `{user_requirements}` 为准，本文件不保存本跑原话。

### 参考图

合成样张：`{skill_root}/pptx-craft/references/styles/tech-minimal/preview/sheet.png`。格号按左到右、上到下排列：1 封面、2 结束、3–9 内容母版。以下均为样张。只继承版式骨架、信息密度、占版比例与家具位置；色和字阶以本文件为准，不复制样张案例的文字或数据。`{skill_root}` 由 main agent 按本跑绝对路径解析。

- 第 1 格：左半为栏目、两行标题、副题和三列元信息；右半用淡关系网络与圆弧做大视觉区；上缘和下缘都保留细小导航家具，不把内容挤到页面底部。
- 第 2 格：中心标题、副题与一行署名构成窄列；两侧淡化网络与几何做衬底，底缘浅色柱形和细底线收束；结束页信息量明显少于内容页。
- 第 3 格：页头占约 1/6；上方通栏决策结论；中部大评分表由左指标列和四方案列组成，重点列贯通整表；底部六格指标/依据带填满余高。
- 第 4 格：中央 2×2 场景矩阵，左右各两张证据卡；右侧约 1/4 独立横条评分面板；底部通栏核心结论，密度由矩阵、证据、评分共同承担。
- 第 5 格：左约 3/4 六节点横向流程，流程下接四格能力支撑层；右约 1/4 竖向价值说明卡；底部四指标带贯通全页。
- 第 6 格：上方四节点阶段箭头横排；每阶段下面两张要点卡形成四列网格；底部通栏 KPI 带，阶段与卡片严格列对齐。
- 第 7 格：页头占约六分之一；主区左侧三层同心圆与六个辐射要素，右侧三层说明卡；圈层、节点和数值逐层对齐；底部指标带与来源收底。
- 第 8 格：页头占约六分之一；主区左侧环形构成图，右上折线、右下三组对比条；数值和图例按图区对齐；底部证据带与来源收底。
- 第 9 格：页头占约五分之一；主区左侧超大数字、右侧四类横条图；类目、数值和洞察顺序对齐；底部三项证据指标与来源收底。

### 页型 → 首选格 + 备选格 + 布局约束

样张只定骨架：图形用矩形、圆、连接线、箭头、原生图表或表格等引擎可画元素重建；图表形态按本页论点与数据关系选（content-design §三），不复制样张数据，也不为了像样张编数。

main agent 绘制前先列出全本内容页的「页码→格号」分配表，再按信息关系选格：同一格通常最多用 2 次，相邻内容页不用同一格，同一页型第二次出现改用备选格。备选格受次数限制时另选符合本页关系的格；只有合格格都已用满 2 次时，才允许第 3 次复用，仍不相邻，并在分配表注明「超额复用」。main agent 在全本计划中保留合成图完整路径、格号与该行约束。结构页由 main agent 自己画前 Read 合成图并只参照对应格。用户自带版式参考图的布局要点覆盖本表的对应布局。

| 页型 | 首选格 | 备选格 | 布局约束 |
| --- | --- | --- | --- |
| 封面 | 第 1 格 | — | 左半标题与三列元信息；右半关系网络；顶底有细导航家具。 |
| 结束 | 第 2 格 | — | 标题、副题、署名居中成窄列；两侧仅淡化装饰；底缘细线收束。 |
| 数据对比/趋势 | 第 3 格 | 第 8 格 | 首选通栏结论与四方案评分表；备选环形构成、折线和对比条；底部证据指标收束。 |
| 流程/路径 | 第 5 格 | 第 6 格 | 首选六节点链及能力层；备选四阶段节点与逐列要点；底部指标带。 |
| 矩阵/评分 | 第 4 格 | 第 3 格 | 首选中央 2×2 矩阵和侧边评分；备选四方案评分表；底部结论或依据带。 |
| 分层/架构 | 第 6 格 | 第 7 格 | 首选四阶段箭头与双卡；备选三层同心圆与辐射要素；底部指标对齐。 |
| 指标焦点/大数字 | 第 9 格 | 第 3 格 | 首选左侧超大数字、右侧横条图；备选重点列贯通评分表；底部证据指标。 |
| 关系网络/协同枢纽 | 第 7 格 | 第 6 格 | 首选三层同心圆与六要素；备选四阶段箭头和双卡；底部指标带。 |
| 多图表组合看板/构成趋势 | 第 8 格 | 第 3 格 | 首选环形构成、折线与对比条；备选四方案评分表与依据带；底部证据收束。 |
| 文字要点/论证 | 第 5 格 | 第 6 格 | 首选要点挂在流程节点或侧卡；备选四阶段逐列要点；底部指标带。 |

## 铬层

本套使用同目录 `template.pptx` 的预制原生铬层页，`template.json.chrome.contentRegion` 为正文安全区。固定家具是白底、左上 14px 蓝色 `kpi` `[SECTION]`、左下 14px 灰色斜体 `[SOURCE]`，右下 14px 同灰色 `[PAGE]`。main agent 沿用模板并按 `chrome.fields` 的几何填写外围字段；`[PAGE]` 仅用户点名页码时填写，否则清空；正文、标题和副标题都放在 `contentRegion` 内。
