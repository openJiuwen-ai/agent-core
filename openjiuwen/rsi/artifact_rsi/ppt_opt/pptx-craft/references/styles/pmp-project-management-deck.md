# 纸感项目管理（`pmp-project-management-deck`）

> 本文件是 `style_id=pmp-project-management-deck` 的预置人格和权威说明。用户显式要求时才覆盖它；它继承源模板的纸面、衬线标题和审慎的项目记录气质，样张中的案例文字和数值不继承。

## 铁律

- 以 `#F7F3EB` 纸面和 `#363947` 墨色建立阅读层级，标题、图形、表格共用左边线。
- `#8A6737` 只用于关键编号、短线、节点和单点结论；大面积图形可以使用低饱和表面色，不把强调色铺成正文底。
- 图表、表格、流程和关系图优先使用可编辑原生对象；样张中的业务文字、数字和结论不继承。
- 先按信息关系确定主区和收底，再用留白、细线和对齐分组；正文不压入铬层字段或页脚。
- 纸面感来自稳定留白、细规则线和克制色阶，不用阴影、渐变、圆角卡片或按钮化组件。

## 起手

**字阶**（标题用 Georgia，正文用 Arial，来源用 Courier New；中文回退与映射见「字体」，行高 1.45）：封面主标题 56px / 内容主标题 40px / 副标题 24px / KPI 42px / 正文 20px / 表格与图例 17px / 来源 12px。正文不低于 18px，来源不低于 12px。

**数据卡**：`#E4E2ED` 平面底配细规则线；KPI 数字用 `kpi`，内边距 16–24px。只有主角是数字时才使用强调色，不为说明文字添加装饰条。

**封面**：左上栏目索引，左中两级衬线标题和一行副标题；用细横线做分隔与收底，保持主标题最多两到三行。

**内容铬层**：沿用 `template.pptx` 预制铬层；标题、副标题、正文、图表和表格全部放入 `chrome.contentRegion`。

## 色板

| 角色 | 值 |
| --- | --- |
| primary（标题 / 表头） | `#363947` |
| kpi（KPI 大数字） | `#8A6737` |
| accent（项目符 / 编号） | `#8A6737` |
| bg / surface | `#F7F3EB` / `#E4E2ED` |
| textPrimary / textMuted | `#363947`（10.35:1） / `#5A6286`（5.38:1） |
| hairline | `#B9A887` |
| series1 … series6 | `#363947` / `#8A6737` / `#5A6286` / `#E4E2ED` / `#7D868E` / `#AFC9BC` |
| 风险 / 负向 | `#B5473A` |
| onPrimary / onPrimaryMuted | `#FFFFFF`（10.35:1） / `#E5E7EB`（9.23:1） |
| onAccent | `#FFFFFF`（4.66:1） |
| 行高 / 字体 | 145% / Georgia + Arial + Courier New；标题字重 Bold；中文 Microsoft YaHei + SimSun + KaiTi |

**系列**：`series1` 为主系列，`series2` 为强调系列，后续系列用于基线、比较和弱化区。轴标、图例和注释使用 `textPrimary`，网格线使用 `hairline`。

**压色文字**：压在 `primary` 填充上用 `onPrimary` / `onPrimaryMuted`；压在 `accent` 填充上用 `onAccent`。正文在 `bg` / `surface` 上使用已列对比度的 `textPrimary` / `textMuted`。

## 字体

| 用途 | 西文字体 | 中文字体 | 字号 px | 字重 |
| --- | --- | --- | ---: | --- |
| 封面主标题 | Georgia | `SimSun`（Mac 回退 Songti SC） | 56 | Bold |
| 内容主标题 | Georgia | `SimSun`（Mac 回退 Songti SC） | 40 | Bold |
| 副标题 | Arial | `Microsoft YaHei` | 24 | Regular |
| 正文 | Arial | `Microsoft YaHei` | 20 | Regular |
| 数字与 KPI | Georgia | `SimSun`（Mac 回退 Songti SC） | 42 | Bold |
| 栏目与页码 | Arial | `Microsoft YaHei` | 14 | Bold |
| 来源注释 | Courier New | `Microsoft YaHei` | 12 | Regular |
| 手写 / 批注点缀 | Segoe Print | `KaiTi`（Mac 回退 Kaiti SC） | 18 | Regular |

运行时西文和中文分槽：衬线 run 使用 `fontFamily: Georgia` + `eaFont: SimSun`；无衬线 run 使用 `fontFamily: Arial` + `eaFont: Microsoft YaHei`；等宽来源使用 `fontFamily: Courier New` + `eaFont: Microsoft YaHei`。中文字体覆盖西文时可只写 `fontFamily: Microsoft YaHei`。粗体用 `bold: true`、斜体用 `italic: true`，`fontFamily` 只写族名。

## 表格与图表

- 表格（第6格迁移计划表；表头字/底 8.95:1）：每次 `addTable` 都传这个 `style`，不依赖默认。
```js
const style = {header:{fill:"#E4E2ED",text:"#363947",bold:true},band:"#F7F3EB",body:{text:"#363947"},border:{color:"#B9A887",mode:"horizontal"}};
```
- 高亮行/列：`setTableStyle` 的 `edit:{cells:[{row:2,col:0},{row:2,col:1}],shadingColor:"#363947",textColor:"#FFFFFF",bold:true}`；列高亮改为同一 `col` 的格号（字/底 11.46:1）。
- 图表：`addChart` 必传 `seriesColors:['#363947', '#8A6737', '#5A6286', '#E4E2ED', '#7D868E', '#AFC9BC']`，依次对应 `series1…N`；轴标/图例 `textPrimary`、网格线 `hairline`。
- 卡片内文字：卡片、胶囊、标签直接写进形状（新建形状默认垂直居中）；必须叠 textbox 时设 `bodyPr.anchor:"ctr"` 或把框高收到文字高度。

## 成品样张

### 参考图

合成样张：`{skill_root}/pptx-craft/references/styles/pmp-project-management-deck/preview/sheet.png`。格号按左到右、上到下排列：1 封面、2 结束、3–9 内容母版。样张只定骨架、信息密度、占版比例和家具位置，不复制文字与数据。格号按左到右、上到下排列；同一格通常最多用 2 次，相邻内容页不用同一格，同一页型第二次出现改用备选格；只有合格格用满 2 次时才允许不相邻的超额复用。

- 第 1 格：纸面封面左上索引，左中两级深墨与靛蓝衬线标题，细线和短说明沉到页底。
- 第 2 格：结束页以单一行动结论和一行解释居左，页脚细线与来源留出安静收束。
- 第 3 格：三个等宽 KPI 列各有大编号、标签、短解释与底线，范围、预算、时间共享同一基线。
- 第 4 格：四块浅紫象限按影响力与兴趣形成二维利益相关方矩阵，标题与底部规则线对齐。
- 第 5 格：唯一表格格以五行评分记录呈现风险项和责任回应，左侧评分式、右侧行动句用细线分隔。
- 第 6 格：甘特图以 W1–W8 为横轴、四任务为泳道，任务条、依赖虚线和 W5/W8 里程碑清楚；图下三条节点批注、右侧四条计划说明。
- 第 7 格：左侧三条水平对比条展示 PV、EV、AC 及终值，右侧紧贴 CPI、SPI 与解释，底部公式句给口径。
- 第 8 格：四层渐窄漏斗列出 24→12→6→3 项及层间比例；旁侧三条淘汰批注、右侧四步做法、底部判断与来源收束。
- 第 9 格：项目经理居中连接五类角色，实线和琥珀虚线有图例；三条责任批注围绕网络，右侧四条边界说明与底部结论收束。

### 页型 → 首选格 + 备选格 + 布局约束

| 页型 | 首选格 | 备选格 | 布局约束 |
| --- | --- | --- | --- |
| 封面 | 第 1 格 | — | 沿用原封面的标题、主视觉与页脚家具。 |
| 结束 | 第 2 格 | — | 沿用原结束页的单一判断、短说明与底部家具。 |
| 数据对比/趋势 | 第 7 格 | 第 6 格 | 水平条比较计划与实际；跨周变化用带时间轴、依赖、里程碑和侧栏判断的甘特图。 |
| 流程/路径 | 第 6 格 | 第 8 格 | 有日期和依赖时用甘特并标三处节点；阶段筛选用四层漏斗及层间比例。 |
| 矩阵/评分 | 第 4 格 | 第 5 格 | 角色定位用四象限；逐项风险评分用唯一表格格。 |
| 分层/架构 | 第 8 格 | 第 9 格 | 逐层筛选用带转化比例和退出理由的漏斗；多角色职责用中心枢纽及右侧边界说明。 |
| 指标焦点/大数字 | 第 3 格 | 第 7 格 | 首选三个大编号 KPI；有基准对照时改水平条并贴近数值。 |
| 关系网络/协同枢纽 | 第 9 格 | 第 4 格 | 首选中心节点、实虚线图例、责任批注和右侧边界；影响力定位改用四象限。 |
| 多图表组合看板/构成趋势 | 第 7 格 | 第 3 格 | 首选三条水平条加比率口径；简明总览改三个大数字。 |
| 文字要点/论证 | 第 5 格 | 第 8 格 | 逐项判断用评分记录；筛选理由沿漏斗阶段、退出批注与右侧四步做法排布。 |

## 铬层

沿用同目录 `template.pptx` 的预制原生铬层。固定家具是纸面背景、左上 `[PROJECT]`、右上 `[SECTION]`、左下 `[SOURCE]` 和右下 `[PAGE]`；main agent 沿用 `chrome.fields` 的几何填写外围字段，正文全部放入 `chrome.contentRegion`。

- `[PROJECT]`：项目或文稿简称；长内容移入正文或脚注，不改变铬层几何。
- `[SECTION]`：章节、栏目或阶段；用短名，不保留样张的 `MOVELEDGER` 等品牌原文。
- `[SOURCE]`：来源、口径或记录定位；保持 12px 灰色斜体的短注释。
- `[PAGE]`：页码仅用户点名时保留，否则清空。
