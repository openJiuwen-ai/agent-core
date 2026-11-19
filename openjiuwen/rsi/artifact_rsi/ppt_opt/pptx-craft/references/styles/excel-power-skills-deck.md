# 绿色公式课堂（`excel-power-skills-deck`）

> 本文件是 `style_id=excel-power-skills-deck` 的色、字体与版式骨架唯一权威。用户显式要求覆盖本文件。

## 铁律

- 以纸张白底 `#FAFCF9`、深墨标题 `#0C131D` 和细绿线建立清楚的课堂阅读秩序。
- 深绿 `#056944` 只落在关键数字、编号、表头或单条强调线上，每页只保留一个主要强调语义。
- 表格、公式、流程和关系图保持可编辑，数字、单位、证据和来源与图形对齐。
- 内容模块采用平面底色、开放边界和足够留白，不把每段说明都装成卡片。

## 起手

断言需要时可改；有卡才用卡。层级靠衬线大标题、无衬线说明、细横线与浅绿表面建立，不用厚重容器。

**字阶**（标题用 Georgia，正文用 Arial；中文回退 `SimSun`（Mac 回退 Songti SC）与 Microsoft YaHei；公式可用 Consolas（Mac 回退 Menlo）；行高 1.4）：封面主标题 52px / 内容主标题 36px / 副标题 22px / KPI 42px / 正文 20px / 表格与图例 16px / 来源 12px。中文标题按样张比例收至约 48px 与 34px，正文不低于 18px，来源不低于 12px。

**数据卡**：使用 `surface` 的浅绿平面底色或开放细线；KPI 只突出一个主数字，单位紧邻数字。说明卡可以用浅色底，避免多层描边。

**封面**：顶部保留项目字段与细线；左侧放两级衬线标题和一句副题，右侧只放一处工作表或公式视觉，底部来源和页码收底。

**内容铬层**：沿用 `template.pptx` 预制铬层，背景、顶部规则线与外围字段不重画；正文全部放入 `chrome.contentRegion`。

## 色板

| 角色 | 值 |
| --- | --- |
| primary（标题 / 表头） | `#0C131D` |
| kpi（KPI 大数字） | `#056944` |
| accent（项目符 / 编号 / 强调线） | `#056944` |
| bg / surface | `#FAFCF9` / `#EBF4EE` |
| textPrimary / textMuted | `#0C131D`（18.07:1 / 16.61:1） / `#344840`（9.48:1 / 8.71:1） |
| hairline | `#B8C1BB` |
| series1 … series6 | `#056944` / `#0C131D` / `#344840` / `#B8C1BB` / `#CBD8D2` / `#7BA593` |
| 风险 / 负向 | `#A53B32` |
| onPrimary / onPrimaryMuted | `#FAFCF9`（18.07:1） / `#EBF4EE`（16.61:1） |
| onAccent | `#FFFFFF`（6.75:1） |
| 行高 / 字体 | 140% / Georgia + Arial + Consolas（Mac 回退 Menlo）；标题字重 Bold；中文 SimSun（Mac 回退 Songti SC）+ Microsoft YaHei |

**系列**：`series1` 作为主系列，`series2` 作为基线，`series3–6` 只用于比较、分组或轻量标记；轴标和图例使用 `textPrimary`，网格线使用 `hairline`。`kpi` 与 `series1` 同值，只用于数字、编号和结构线；`accent` 与 `kpi` 同值，不在同一局部连续堆叠。

**压色文字**：压在 `primary` 填充上使用 `onPrimary` 或 `onPrimaryMuted`；压在 `accent` 填充上使用 `onAccent`；浅色表面使用 `textPrimary`。正文和主要注释使用 `textPrimary`，辅助说明使用 `textMuted`。

## 字体

| 用途 | 西文字体 | 中文字体 | 字号 px | 字重 |
| --- | --- | --- | ---: | --- |
| 封面主标题 | Georgia | SimSun（Mac 回退 Songti SC） | 48 | Bold |
| 内容主标题 | Georgia | SimSun（Mac 回退 Songti SC） | 34 | Bold |
| 副标题 | Arial | Microsoft YaHei | 20 | 400 |
| 正文 | Arial | Microsoft YaHei | 18 | 400 |
| 数字与 KPI | Arial | Microsoft YaHei | 40 | 700 |
| 公式与代码 | Consolas（Mac 回退 Menlo） | Microsoft YaHei | 16 | 400 |
| 栏目与页码 | Arial | Microsoft YaHei | 12 | 700 |
| 来源注释 | Arial | Microsoft YaHei | 12 | 400 |

运行时用 `fontFamily: <西文>` + `eaFont: <中文>`；中文字体本身能覆盖西文时只写 `fontFamily`。粗体用 `bold: true`、斜体用 `italic: true`，`fontFamily` 只写族名。正文行高 1.4，表格与公式行高 1.35。

## 表格与图表

- 表格（第8格排错表；表头字/底 6.75:1）：每次 `addTable` 都传这个 `style`，不依赖默认。
```js
const style = {header:{fill:"#056944",text:"#FFFFFF",bold:true},band:"#EBF4EE",body:{text:"#0C131D"},border:{color:"#B8C1BB",mode:"horizontal"}};
```
- 高亮行/列：`setTableStyle` 的 `edit:{cells:[{row:2,col:0},{row:2,col:1}],shadingColor:"#056944",textColor:"#FFFFFF",bold:true}`；列高亮改为同一 `col` 的格号（字/底 6.75:1）。
- 图表：`addChart` 必传 `seriesColors:['#056944', '#0C131D', '#344840', '#B8C1BB', '#CBD8D2', '#7BA593']`，依次对应 `series1…N`；轴标/图例 `textPrimary`、网格线 `hairline`。
- 卡片内文字：卡片、胶囊、标签直接写进形状（新建形状默认垂直居中）；必须叠 textbox 时设 `bodyPr.anchor:"ctr"` 或把框高收到文字高度。

## 成品样张

本跑风格：`excel-power-skills-deck`。只继承版式骨架、信息密度、占版比例与家具位置；色、字体和字号以本文件为准，不复制样张中的文字、数字或业务结论。

### 参考图

合成样张：`{skill_root}/pptx-craft/references/styles/excel-power-skills-deck/preview/sheet.png`。格号按左到右、上到下排列：1 封面、2 结束、3–9 内容母版。以下均为样张。

- 第 1 格：上沿项目字段和细绿线不变；左侧两级衬线标题配短副题，右侧单张工作表，底部来源线收束。
- 第 2 格：中央大号结束句为焦点；中部一排公式标签，下方三个行动编号，底部细线与总结句收束。
- 第 3 格：四段并排公式流程沿水平方向推进，每段有编号、简释和公式；下方深绿阶段带与结论句统一收底。
- 第 4 格：分组柱状对比占主区，四地区双系列有轴、单位、数值和图例；图下三条增量批注、右侧四条读数要点，结论带与来源收底。
- 第 5 格：三层树状透视汇总由总销售分到地区、产品、月份再到叶节点；图下三条差异批注、右侧四条汇总说明补足层级读数。
- 第 6 格：左侧大完成率数字和八周小走势线占主区；目标线、三条阶段批注、右侧四条指标说明与底部口径共同构成 KPI 看板。
- 第 7 格：左侧四扇区环图以总任务居中，图例列出数量与比例；环周三条构成批注、右侧四条分类要点及底部结论收束。
- 第 8 格：全宽三列表格列出错误、先查与处理，深绿表头、浅绿首列和细行线保持可扫描性；表下单句结论收束。
- 第 9 格：两条折线有周次和完成率轴、数据点标签与图例；图内三条周次批注、右侧四条变化要点、底部结论带说明读数。

样张只定骨架：图形用矩形、圆、连接线、箭头、原生图表或表格等引擎可画元素重建；图表形态按数据关系选，不复制样张数据，也不为了像样张编数。main agent 绘制前先列出全本内容页的「页码→格号」分配表，再按信息关系选格：同一格通常最多用 2 次，相邻内容页不用同一格，同一页型第二次出现改用备选格；只有合格格都已用满 2 次时，才允许第 3 次复用，仍不相邻，并在分配表注明「超额复用」。main agent 在全本计划中保留合成图完整路径、格号与该行约束。结构页由 main agent 自己画前 Read 合成图并只参照对应格。用户自带版式参考图的布局要点覆盖本表的对应布局。

### 页型 → 首选格 + 备选格 + 布局约束

| 页型 | 首选格 | 备选格 | 布局约束 |
| --- | --- | --- | --- |
| 封面 | 第 1 格 | — | 沿用原封面的标题、主视觉与页脚家具。 |
| 结束 | 第 2 格 | — | 沿用原结束页的单一判断、短说明与底部家具。 |
| 数据对比/趋势 | 第 9 格 | 第 4 格 | 首选带轴、点标签、图内批注和右侧四条要点的双折线；备选分组柱，并保留单位、图例与增量解释。 |
| 流程/路径 | 第 3 格 | 第 5 格 | 首选横向四段流程；分叉路径用三级树，图下批注与右侧说明解释节点口径。 |
| 矩阵/评分 | 第 8 格 | 第 4 格 | 逐项查验首选唯一表格格；类别评分用带数值、图例和右侧读数要点的分组柱。 |
| 分层/架构 | 第 5 格 | 第 3 格 | 首选根、维度、叶节点三级树，图下三条差异批注与右侧说明不遮连线。 |
| 指标焦点/大数字 | 第 6 格 | 第 7 格 | 首选大数字、目标线、小走势、阶段批注和右侧口径；备选中心总量环图加构成图例。 |
| 关系网络/协同枢纽 | 第 5 格 | 第 3 格 | 首选树状连接表示汇总依赖，节点旁写口径；备选公式流程表达传递。 |
| 多图表组合看板/构成趋势 | 第 7 格 | 第 9 格 | 构成用环图加分类要点；趋势用折线加周次批注，均留底部结论与来源。 |
| 文字要点/论证 | 第 3 格 | 第 8 格 | 先用流程的四段短句；逐项排错才用唯一表格格。 |

## 铬层

本套使用同目录 `template.pptx` 的预制原生铬层，`template.json.chrome.contentRegion` 为正文安全区。main agent 沿用模板并按 `chrome.fields` 的几何填写外围字段；正文、标题和副标题都放在 `contentRegion` 内，不覆盖顶部字段和底部来源线。

- `[PROJECT]`（project，`x=40, y=15, cx=556, cy=36`）：填项目、课程或模板短名，建议使用“Excel Power Skills”；缺失时清空。
- `[SECTION]`（section，`x=846, y=15, cx=254, cy=36`）：填当前栏目或阶段，例如“Excel Training”；过长时缩写。
- `[PAGE]`（page，`x=1150, y=15, cx=90, cy=36`）：仅用户点名页码时填写；否则清空。
- `[SOURCE]`（source，`x=58, y=663, cx=1160, cy=35`）：填精简来源或口径；完整出处移入正文脚注，过长时缩写。

`chrome.canvas` 为 1280×720px，`chrome.contentRegion` 为 `x=40, y=88, width=1200, height=542px`；预览占位写作 `preview/chrome.png`。不在模板页重复绘制铬层。

## 参考资产

- [设计板]({skill_root}/pptx-craft/references/styles/excel-power-skills-deck/preview/sheet.png)
- [合成样张]({skill_root}/pptx-craft/references/styles/excel-power-skills-deck/preview/sheet.png)
- [原生铬层]({skill_root}/pptx-craft/references/styles/excel-power-skills-deck/template.pptx) · [资产清单]({skill_root}/pptx-craft/references/styles/excel-power-skills-deck/template.json)
