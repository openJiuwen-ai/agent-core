# 合规证据（`gdpr-ai-act-compliance-deck`）

> 本文件是 `style_id=gdpr-ai-act-compliance-deck` 的色、字体与版式骨架唯一权威。用户显式要求点名的项覆盖铁律与起手。

## 铁律

- 以近白纸面、深藏蓝标题和细边线建立审阅文件的阅读秩序，所有主标题、表格和图形对齐到同一版心。
- 青绿色只承担关键编号、节点、短线和单点结论；橙、绿、紫、红分别表达风险等级、通过状态、控制步骤和警示，不把强调色铺成正文底。
- 表格、流程、交叉矩阵、循环关系图和时间线优先使用可编辑原生对象，参考页中的法律文字、数字、品牌和结论不进入可复用模板。
- 先按证据关系安排主区与收底，再用浅色分区和细线分组；正文不压入铬层字段、页眉或页脚。

## 起手

断言需要时可改；有卡才用卡。版式靠大标题、规则线、分栏和浅色底建立，不堆叠阴影或按钮式容器。

**字阶**（标题用 Georgia，正文用 Arial，等宽用 Courier New；中文回退 SimSun、Microsoft YaHei；行高 1.45）：封面主标题 52px / 内容主标题 34px / 副标题 20px / KPI 40px / 正文 18px / 表格与图例 16px / 来源 12px。正文不低于 18px，来源不低于 12px。西文衬线对应 SimSun，西文无衬线和等宽对应 Microsoft YaHei。
**数据卡**：白底或 `surface` 浅青底，使用细描边和 16–20px 内边距；KPI 数字才用 `kpi`，状态用系列色和文字双重表达，避免只靠颜色传递含义。
**封面**：左侧小栏目、两到三行衬线主标题和青绿色副标题；右侧保留一处重叠圆形关系视觉；底部用横线、栏目索引和小型来源标识收底。
**内容铬层**：沿用 `template.pptx` 预制铬层，项目、章节、日期和来源保持短；标题、副标题、正文、图表和表格全部放入 `chrome.contentRegion`；页码仅用户点名时保留。中文回退使用 SimSun（Mac 回退 Songti SC）与 Microsoft YaHei。

## 色板

| 角色 | 值 |
| --- | --- |
| primary（标题 / 表头） | `#122F4A` |
| kpi（KPI 大数字） | `#1A6571` |
| accent（编号 / 节点 / 关键短线） | `#1A6571` |
| bg / surface | `#FBFCFC` / `#E3F0F2` |
| textPrimary / textMuted | `#122F4A`（13.34:1 / 11.76:1） / `#426486`（6.01:1 / 5.30:1） |
| hairline | `#CBD6DF` |
| series1 … series6 | `#122F4A` / `#1A6571` / `#426486` / `#E3F0F2` / `#F2B66D` / `#53A058` |
| 风险 / 负向 | `#C44545` |
| onPrimary / onPrimaryMuted | `#FFFFFF`（13.71:1） / `#DCE8EE`（10.99:1） |
| onAccent | `#FFFFFF`（6.68:1） |
| 行高 / 字体 | 145% / Georgia + Arial + Courier New；标题字重 Bold；中文 SimSun + Microsoft YaHei |

**系列**：需要 N 个互不相同的系列色时用 `series1` … `seriesN`。`series1` 为标题和深色表头，`series2` 为青绿色编号和节点，`series3` 为次级线条，`series4` 为轻色底，`series5` 为橙色风险层，`series6` 为绿色通过层。轴标、图例和注释使用 `textPrimary` 或 `textMuted`，网格线使用 `hairline`。
**压色文字**：压在 `primary` 填充上用 `onPrimary` / `onPrimaryMuted`；压在 `accent` 填充上用 `onAccent`。正文在 `bg` / `surface` 上使用 `textPrimary` / `textMuted`，均保持 4.5:1 以上对比度。

## 字体

| 用途 | 西文字体 | 中文字体 | 字号 px | 字重 |
| --- | --- | --- | ---: | --- |
| 封面主标题 | Georgia | SimSun（Mac 回退 Songti SC） | 52 | Bold |
| 内容主标题 | Arial | Microsoft YaHei | 34 | Bold |
| 副标题 | Arial | Microsoft YaHei | 20 | 500 |
| 正文 | Arial | Microsoft YaHei | 18 | 400 |
| 数字与 KPI | Courier New | Microsoft YaHei | 40 | Bold |
| 栏目与页码 | Courier New | Microsoft YaHei | 12 | 700 |
| 来源注释 | Arial | Microsoft YaHei | 12 | 400 |

运行时用 `fontFamily: <西文>` + `eaFont: <中文>`；中文字体本身覆盖西文时只写 `fontFamily`。粗体用 `bold: true`、斜体用 `italic: true`，`fontFamily` 只写族名。正文行高 1.45，表格与页脚保持清晰的基线对齐。

## 表格与图表

- 表格（第3格合法依据表；表头字/底 13.71:1）：每次 `addTable` 都传这个 `style`，不依赖默认。
```js
const style = {header:{fill:"#122F4A",text:"#FFFFFF",bold:true},band:"#E3F0F2",body:{text:"#122F4A"},border:{color:"#CBD6DF",mode:"horizontal"}};
```
- 高亮行/列：`setTableStyle` 的 `edit:{cells:[{row:2,col:0},{row:2,col:1}],shadingColor:"#1A6571",textColor:"#FFFFFF",bold:true}`；列高亮改为同一 `col` 的格号（字/底 6.68:1）。
- 图表：`addChart` 必传 `seriesColors:['#122F4A', '#1A6571', '#426486', '#E3F0F2', '#F2B66D', '#53A058']`，依次对应 `series1…N`；轴标/图例 `textPrimary` 或 `textMuted`、网格线 `hairline`。
- 卡片内文字：卡片、胶囊、标签直接写进形状（新建形状默认垂直居中）；必须叠 textbox 时设 `bodyPr.anchor:"ctr"` 或把框高收到文字高度。

## 成品样张

本跑风格：`gdpr-ai-act-compliance-deck`。只继承版式骨架、信息密度、占版比例与家具位置；色和字阶以本文件为准，不复制样张案例的文字或数据。

### 参考图

合成样张：`{skill_root}/pptx-craft/references/styles/gdpr-ai-act-compliance-deck/preview/sheet.png`。格号按左到右、上到下排列：1 封面、2 结束、3–9 内容母版。以下均为样张。

- 第 1 格：左侧衬线标题与青绿色副题，右侧三圆关系视觉，底部横线和栏目索引收底。
- 第 2 格：大号衬线结束判断居中三行，下方青绿色方向短句，底部少量说明与大面积留白。
- 第 3 格：中部五列表格逐行对齐处理活动、合法依据和证据，底部信息带与条文图标收底。
- 第 4 格：四层由宽到窄的审查漏斗标用途识别、合法依据、风险筛查与证据归档及逐层数量；左侧四条筛选批注、右侧证据与决策要点，底部给口径、结论和来源。
- 第 5 格：风险等级色带分层，下方橙色筛查条和带日期节点的时间线交代义务生效次序。
- 第 6 格：风险影响与实施成本组成四象限，四个控制点各有证据标签；象限内写决策标准、动作与证据，右侧评审证据、下方四条批注和结论带补足判断依据。
- 第 7 格：深蓝提供方与青绿部署方双栏对照，每栏六项职责逐行展开；中间三条交接与例外批注，右侧核验要点、底部警示与来源收束。
- 第 8 格：中央六步风险管理循环以箭头闭环，每步标动作与验证依据；三个断点批注、右侧四类证据和复核频率、底部结论与来源共同说明可追溯性。
- 第 9 格：六步跨境传输路径横排，箭头与适足性条件分支清晰，底部四栏说明角色、访问、加密和治理。

样张只定骨架：图形用矩形、圆、连接线、箭头、原生图表或表格等引擎可画元素重建；图表形态按数据关系选，不复制样张数据，也不为了像样张编数。main agent 绘制前先列出全本内容页的「页码→格号」分配表，再按信息关系选格：同一格通常最多用 2 次，相邻内容页不用同一格，同一页型第二次出现改用备选格；只有合格格都已用满 2 次时，才允许第 3 次复用，仍不相邻，并在分配表注明「超额复用」。main agent 在全本计划中保留合成图完整路径、格号与该行约束。结构页由 main agent 自己画前 Read 合成图并只参照对应格。用户自带版式参考图的布局要点覆盖本表的对应布局。

### 页型 → 首选格 + 备选格 + 布局约束

| 页型 | 首选格 | 备选格 | 布局约束 |
| --- | --- | --- | --- |
| 封面 | 第 1 格 | — | 左侧衬线标题与右侧关系视觉保持平衡，底部索引和细线收底。 |
| 结束 | 第 2 格 | — | 居中结论与一行方向短句，保留足够留白。 |
| 数据对比/趋势 | 第 3 格 | 第 6 格 | 表格逐行对齐合法依据与证据；备选四象限呈现控制优先级。 |
| 流程/路径 | 第 4 格 | 第 9 格 | 漏斗逐层收窄并标数量，左右批注与证据栏解释筛选条件；备选跨境路径。 |
| 矩阵/评分 | 第 6 格 | 第 3 格 | 四象限双轴和控制点清楚，象限内写决策标准、动作、证据，侧栏给签核与复核。 |
| 分层/架构 | 第 5 格 | 第 7 格 | 风险色带与义务日期分层；备选角色双栏对照责任。 |
| 指标焦点/大数字 | 第 4 格 | 第 6 格 | 漏斗各层数量贴近阶段；备选四象限突出重点控制点。 |
| 关系网络/协同枢纽 | 第 8 格 | 第 7 格 | 六步循环有明确闭环箭头，右侧四类证据与复核频率对应；备选角色双栏。 |
| 多图表组合看板/构成趋势 | 第 5 格 | 第 6 格 | 风险等级色带与日期轴共享口径；备选四象限呈现优先级。 |
| 文字要点/论证 | 第 7 格 | 第 3 格 | 角色双栏逐项对照并写交接、例外与核验；备选证据表承载审查论据。 |

## 铬层

本套使用同目录 `template.pptx` 的预制原生铬层页，`template.json.chrome.contentRegion` 为正文安全区。main agent 沿用模板并按 `chrome.fields` 的几何填写外围字段；正文、标题、副标题、图表和表格都放在 `chrome.contentRegion` 内。

- `[PROJECT]`（project）：填项目、文稿或系统短名；缺失时清空。
- `[SECTION]`（section）：填章节、主题或阶段；缺失时清空。
- `[DATE]`（date）：填日期或期次；无值清空，长内容移入正文或脚注。
- `[SOURCE]`（source）：填来源、口径或记录定位；过长来源移入正文脚注。
- `[PAGE]`（page）：仅用户点名时填写页码，否则清空。

固定家具是白色纸面、顶部项目/章节/日期字段、底部来源线和页码槽；正文区不覆盖外围字段。铬层预览路径为 `preview/chrome.png`，由发布流程在沙箱外生成。

## 参考资产

- [设计板]({skill_root}/pptx-craft/references/styles/gdpr-ai-act-compliance-deck/preview/sheet.png)
- [合成样张]({skill_root}/pptx-craft/references/styles/gdpr-ai-act-compliance-deck/preview/sheet.png)
- [原生铬层]({skill_root}/pptx-craft/references/styles/gdpr-ai-act-compliance-deck/template.pptx) · [资产清单]({skill_root}/pptx-craft/references/styles/gdpr-ai-act-compliance-deck/template.json)
