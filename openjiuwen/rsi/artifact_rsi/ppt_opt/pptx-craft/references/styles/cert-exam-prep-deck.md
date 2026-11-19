# 考试推理练习（`cert-exam-prep-deck`）

> 本文件是 `style_id=cert-exam-prep-deck` 的色、字体与版式骨架唯一权威。用户显式要求点名的项覆盖铁律与起手。

## 铁律

- 以纸张米白 `#F8F5ED`、深墨标题 `#1F1F1F` 和细网格建立练习册式阅读秩序，外围家具保持轻量。
- 靛蓝负责结构、编号和主要答案，珊瑚只标出错误、变化或关键提醒，薄荷只承接正确结果与检查结论。
- 图表、表格、公式、步骤和排序示意保持可编辑，先按推理关系排布再补手写便签与纸张纹理。
- 每页保留清晰的题目、口径、解法和检查收底；参考页中的业务文字、数字、品牌和结论不进入可复用模板。

## 起手

断言需要时可改；有卡才用卡。练习册的层级靠大标题、题目编号、细横线和轻色底块建立，不用厚重面板。

**字阶**（Segoe UI（Mac 回退 Helvetica Neue） / Segoe UI（Mac 回退 Helvetica Neue） / Consolas（Mac 回退 Menlo）；中文回退 Microsoft YaHei，批注回退 KaiTi；行高 1.45）：封面主标题 54px / 内容主标题 38px / 副标题 22px / KPI 42px / 正文 19px / 表格与图例 16px / 来源 12px。正文不低于 18px，来源不低于 12px。

**数据卡**：白底或浅色底，使用细描边、足够内边距和小标题；KPI 数字可用 `kpi`，正确结果用 `series4` 薄荷底，错误或变化只用 `accent` 珊瑚短线、编号或标记，不把整块卡片染成强调色。

**封面**：左侧放栏目、小标题和两行主标题，右侧保留一处练习工具或图表主视觉；标题下用珊瑚短线，底部用标签和细线收底。

**内容铬层**：沿用 `template.pptx` 预制铬层，正文全部放入 `chrome.contentRegion`；页眉项目与章节保持短，页脚写来源和口径；页码仅用户点名时保留。

## 色板

| 角色 | 值 |
| --- | --- |
| primary（标题 / 表头） | `#1F1F1F` |
| kpi（KPI 大数字） | `#5B5F8A` |
| accent（错误 / 变化标记） | `#E07B6D` |
| bg / surface | `#F8F5ED` / `#FFFFFF` |
| textPrimary / textMuted | `#1F1F1F`（15.13:1 / 16.48:1） / `#43506F`（7.37:1 / 8.03:1） |
| hairline | `#A7D7B1` |
| series1 … series6 | `#1F1F1F` / `#5B5F8A` / `#E07B6D` / `#A7D7B1` / `#DCD7CC` / `#FFFFFF` |
| 风险 / 负向 | `#B23A32` |
| onPrimary / onPrimaryMuted | `#FFFFFF`（16.48:1） / `#DCE6EE`（13.03:1） |
| onAccent | `#1F1F1F`（5.67:1） |
| 行高 / 字体 | 145% / Segoe UI（Mac 回退 Helvetica Neue） + Segoe UI（Mac 回退 Helvetica Neue） + Consolas（Mac 回退 Menlo）；中文 Microsoft YaHei，批注 KaiTi |

**系列**：需要 N 个互不相同的系列色时用 `series1` … `seriesN`。`kpi` 与 `series2` 同值，只用于数字、编号和结构线；`accent` 与 `series3` 同值，只用于变化或错误；`series4` 薄荷用于正确结果与答案底；`series5` 纸灰用于次级底；`series6` 仅作白底。轴标、图例和说明用 `primary` 或 `textMuted`，网格线用 `hairline`。

**压色文字**：压在 `primary` 填充上用 `onPrimary` / `onPrimaryMuted`；压在珊瑚 `accent` 填充上用深墨 `onAccent`。正文使用 `textPrimary`，辅助说明使用 `textMuted`，均保持可读对比。

## 字体

| 用途 | 西文字体 | 中文字体 | 字号 px | 字重 |
| --- | --- | --- | ---: | --- |
| 封面主标题 | Segoe UI（Mac 回退 Helvetica Neue） | Microsoft YaHei | 52 | Bold |
| 内容主标题 | Segoe UI（Mac 回退 Helvetica Neue） | Microsoft YaHei | 34 | Bold |
| 副标题 | Segoe UI（Mac 回退 Helvetica Neue） | Microsoft YaHei | 20 | 500 |
| 正文 | Segoe UI（Mac 回退 Helvetica Neue） | Microsoft YaHei | 18 | 400 |
| 数字与 KPI | Consolas（Mac 回退 Menlo） | Microsoft YaHei | 40 | 700 |
| 栏目与页码 | Consolas（Mac 回退 Menlo） | Microsoft YaHei | 12 | 700 |
| 来源注释 | Segoe UI（Mac 回退 Helvetica Neue） | Microsoft YaHei | 12 | 400 |
| 手写便签 / 批注 | Segoe Print（Mac 回退 Noteworthy） | KaiTi（Mac 回退 Kaiti SC） | 16 | Regular |

运行时用 `fontFamily: <西文>` + `eaFont: <中文>`；Microsoft YaHei 已覆盖西文时只写 `fontFamily`。粗体用 `bold: true`、斜体用 `italic: true`，`fontFamily` 只写族名。正文行高 1.45，便签和批注行高 1.35。

## 表格与图表

- 表格（第9格练习表；表头字/底 16.48:1）：每次 `addTable` 都传这个 `style`，不依赖默认。
```js
const style = {header:{fill:"#FFFFFF",text:"#1F1F1F",bold:true},band:"#F8F5ED",body:{text:"#1F1F1F"},border:{color:"#A7D7B1",mode:"horizontal"}};
```
- 高亮行/列：`setTableStyle` 的 `edit:{cells:[{row:2,col:0},{row:2,col:1}],shadingColor:"#5B5F8A",textColor:"#FFFFFF",bold:true}`；列高亮改为同一 `col` 的格号（字/底 6.09:1）。
- 图表：`addChart` 必传 `seriesColors:['#1F1F1F', '#5B5F8A', '#E07B6D', '#A7D7B1', '#DCD7CC', '#FFFFFF']`，依次对应 `series1…N`；轴标/图例 `primary` 或 `textMuted`、网格线 `hairline`。
- 卡片内文字：卡片、胶囊、标签直接写进形状（新建形状默认垂直居中）；必须叠 textbox 时设 `bodyPr.anchor:"ctr"` 或把框高收到文字高度。

## 成品样张

本跑风格：`cert-exam-prep-deck`。只继承版式骨架、信息密度、占版比例与家具位置；色和字阶以本文件为准，不复制样张案例的文字或数据。

### 参考图

合成样张：`{skill_root}/pptx-craft/references/styles/cert-exam-prep-deck/preview/sheet.png`。格号按左到右、上到下排列：1 封面、2 结束、3–9 内容母版。以下均为样张。

- 第 1 格：左侧两行主标题和副题，右侧笔记本、计算器、小图表，底部细线收束。
- 第 2 格：左中结论放大并配珊瑚短线，右侧铅笔与折线节点轻量收束。
- 第 3 格：复习权重环图：四色扇区与百分比形成圆环，左右分别放四条复习原则与图例解释，三处编号批注和底部安排收束。
- 第 4 格：前后柱状对比：左侧两柱与变化标记，中部公式，右侧错误与提醒。
- 第 5 格：正确率折线趋势：六次练习具坐标、数据点、目标虚线和图例；曲线解读条、右侧四条检查要点和底部结论补齐信息层。
- 第 6 格：加权关系枢纽：两组样本经箭头汇入中央公式与结果；三处计算批注、右侧四条解题要点和底部判断同屏。
- 第 7 格：解题方法树：根节点分比较变化与求典型值，再分四个方法叶节点；节点说明、三处批注、右侧四条检查项和底部判断同屏。
- 第 8 格：奇偶排序双栏对比：两组排序示意并列，右侧关键点按编号解释。
- 第 9 格：逐题答案表：六行题目、计算和答案对齐，右侧提醒，底部反思条。

样张只定骨架：图形用矩形、圆、连接线、箭头、原生图表或表格等引擎可画元素重建；图表形态按本页论点与数据关系选，不复制样张数据，也不为了像样张编数。main agent 绘制前先列出全本内容页的「页码→格号」分配表，再按信息关系选格：同一格通常最多用 2 次，相邻内容页不用同一格，同一页型第二次出现改用备选格；只有合格格都已用满 2 次时，才允许第 3 次复用，仍不相邻，并在分配表注明「超额复用」。main agent 在全本计划中保留合成图完整路径、格号与该行约束。结构页由 main agent 自己画前 Read 合成图并只参照对应格。用户自带版式参考图的布局要点覆盖本表的对应布局。

### 页型 → 首选格 + 备选格 + 布局约束

| 页型 | 首选格 | 备选格 | 布局约束 |
| --- | --- | --- | --- |
| 封面 | 第 1 格 | — | 左标题右学习工具，底部标签收束。 |
| 结束 | 第 2 格 | — | 单一结论放大，右侧学习轨迹轻收束。 |
| 数据对比/趋势 | 第 5 格 | 第 4 格 | 折线具轴、点、目标线、解读条和四条侧栏；柱图备选。 |
| 流程/路径 | 第 7 格 | 第 8 格 | 方法树给出分类路径；排序示意作备选。 |
| 矩阵/评分 | 第 9 格 | 第 8 格 | 唯一工作表用于逐题计算与核对；双栏作概念比较。 |
| 分层/架构 | 第 7 格 | 第 6 格 | 树有三级节点、方法释义和右侧检查项；枢纽备选。 |
| 指标焦点/大数字 | 第 4 格 | 第 5 格 | 变化结果贴柱图与公式；趋势终点标数值。 |
| 关系网络/协同枢纽 | 第 6 格 | 第 7 格 | 两组样本汇入结果，旁侧列计算批注与检查项。 |
| 多图表组合看板/构成趋势 | 第 3 格 | 第 5 格 | 环图配左右说明和批注；折线配曲线解读条。 |
| 文字要点/论证 | 第 8 格 | 第 9 格 | 奇偶序列并置给关键点；逐题明细作备选。 |

## 铬层

本套使用同目录 `template.pptx` 的预制原生铬层页，`template.json.chrome.contentRegion` 为正文安全区。main agent 沿用模板并按 `chrome.fields` 的几何填写外围字段；正文、标题和副标题都放在 `contentRegion` 内。

- `[PROJECT]`（project）：填项目、课程或系统短名；缺失时清空。
- `[SECTION]`（section）：填栏目、章节或阶段；缺失时清空。
- `[SOURCE]`（source）：填短来源和口径；过长来源移入正文脚注。
- `[PAGE]`（page）：仅用户点名时填写页码，否则清空。

固定家具是米白纸张底、顶部项目与章节短标签、底部来源线和页码槽；正文区不覆盖外围字段。铬层预览路径为 `preview/chrome.png`，由发布流程在沙箱外生成。

## 参考资产

- [设计板]({skill_root}/pptx-craft/references/styles/cert-exam-prep-deck/preview/sheet.png)
- [合成样张]({skill_root}/pptx-craft/references/styles/cert-exam-prep-deck/preview/sheet.png)
- [原生铬层]({skill_root}/pptx-craft/references/styles/cert-exam-prep-deck/template.pptx) · [资产清单]({skill_root}/pptx-craft/references/styles/cert-exam-prep-deck/template.json)
