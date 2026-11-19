# 工程证据答辩（`engineering-thesis-defense-deck`）

> 本文件是 `style_id=engineering-thesis-defense-deck` 的色、字和版式骨架唯一权威；用户显式要求覆盖本文件。

## 铁律

- 以米白纸面、深墨标题和青绿色结构线建立工程记录感，所有标题、图形和表格沿同一版心对齐。
- 铁锈橙只用于编号、短线、选中节点和单点结论；大面积填充只使用青绿色或浅灰绿色。
- 流程、关系图、表格、测试路径和趋势图优先使用可编辑原生对象；样张中的案例文字、数字和结论不继承。
- 先按证据关系安排主区与收底，再用细线和留白分组；正文不压入侧栏、页眉字段或页脚。

## 起手

**字阶**（Impact + Arial + Courier New；中文回退 Microsoft YaHei / PingFang SC；行高 1.45）：封面主标题 56px / 内容主标题 42px / 副标题 24px / KPI 42px / 正文 20px / 表格与图例 17px / 来源 12px。正文不低于 18px，来源不低于 12px。
**数据卡**：使用 `surface` 浅灰绿色平面底和 `hairline` 细线，直角边框；KPI 数字用 `kpi`，不叠加阴影。
**封面**：保留左侧深色竖向索引与上方栏目，主标题占左侧主区并控制在两到三行；右侧放方法关键词或单一视觉块，底部以架构图、证据短句或规则线收底。
**内容铬层**：沿用 `template.pptx` 预制铬层；标题、副标题、正文、图表和表格全部放入 `chrome.contentRegion`，页眉与页脚字段只承载外围信息。

## 字体

| 用途 | 西文字体 | 中文字体 | 字号 px | 字重 |
| --- | --- | --- | ---: | --- |
| 封面主标题 | Impact | Microsoft YaHei | 56 | Bold |
| 内容主标题 | Impact | Microsoft YaHei | 42 | Bold |
| 副标题 | Arial | Microsoft YaHei | 24 | Regular |
| 正文 | Arial | Microsoft YaHei | 20 | Regular |
| 数字与 KPI | Impact / Arial | Microsoft YaHei | 42 | Bold |
| 栏目与页码 | Courier New | Microsoft YaHei | 12–14 | Regular |
| 来源注释 | Courier New | Microsoft YaHei | 12 | Regular |
| 手写 / 批注点缀 | Arial | KaiTi（Mac 回退 Kaiti SC） | 18 | Regular |

运行时：英文与数字沿用上表西文字体；中文 run 使用对应 `eaFont`。中文正文采用 Microsoft YaHei，中文标题也用 Microsoft YaHei 以保持窄体大标题的密度；Mac 无 Microsoft YaHei 时回退 PingFang SC，宋体场景回退 Songti SC / SimSun。粗体用 `bold: true`、斜体用 `italic: true`，`fontFamily` 只写族名。

## 色板

| 角色 | 值 |
| --- | --- |
| primary（标题 / 表头） | `#152422` |
| kpi（KPI 大数字） | `#AE6746` |
| accent（短线 / 编号 / 选中节点） | `#AE6746` |
| bg / surface | `#F7F5ED` / `#E7EAE3` |
| textPrimary / textMuted | `#152422`（14.72:1 / 13.21:1） / `#236D70`（5.51:1 / 4.95:1） |
| hairline | `#9AA5A1` |
| series1 … series6 | `#236D70` / `#AE6746` / `#152422` / `#7D868E` / `#AFC9BC` / `#E7EAE3` |
| 风险 / 负向 | `#B5473A` |
| onPrimary / onPrimaryMuted | `#FFFFFF`（16.06:1） / `#E5E7EB`（12.97:1） |
| onAccent | `#000000`（4.83:1） |
| 行高 / 字体 | 145% / Impact + Arial + Courier New；中文 Microsoft YaHei，批注 KaiTi |

**系列**：需要多个系列色时按 `series1` … `series6` 顺序使用。轴标、图例和注释使用 `textPrimary` 或 `textMuted`，网格线使用 `hairline`；`kpi` 与 `accent` 同值时只承担强调角色，不把整块图表染成橙色。
**压色文字**：压在 `primary` 上用 `onPrimary` 或 `onPrimaryMuted`；压在 `accent` 上用 `onAccent`。正文放在 `bg` / `surface` 上使用已列对比度的 `textPrimary` / `textMuted`。

## 表格与图表

- 表格（第5格设计取舍表；表头字/底 6.01:1）：每次 `addTable` 都传这个 `style`，不依赖默认。
```js
const style = {header:{fill:"#236D70",text:"#FFFFFF",bold:true},band:"#E7EAE3",body:{text:"#152422"},border:{color:"#9AA5A1",mode:"horizontal"}};
```
- 高亮行/列：`setTableStyle` 的 `edit:{cells:[{row:2,col:0},{row:2,col:1}],shadingColor:"#AE6746",textColor:"#000000",bold:true}`；列高亮改为同一 `col` 的格号（字/底 4.83:1）。
- 图表：`addChart` 必传 `seriesColors:['#236D70', '#AE6746', '#152422', '#7D868E', '#AFC9BC', '#E7EAE3']`，依次对应 `series1…N`；轴标/图例 `textPrimary` 或 `textMuted`、网格线 `hairline`。
- 卡片内文字：卡片、胶囊、标签直接写进形状（新建形状默认垂直居中）；必须叠 textbox 时设 `bodyPr.anchor:"ctr"` 或把框高收到文字高度。

## 成品样张

### 参考图

合成样张：`{skill_root}/pptx-craft/references/styles/engineering-thesis-defense-deck/preview/sheet.png`。格号按左到右、上到下排列：1 封面、2 结束、3–9 内容母版。只继承骨架、密度、占版比例和收底位置，不复制样张案例文字、数字或结论。

- 第 1 格：左侧竖向索引、左中大标题和右侧单一视觉块，底部架构图收束。
- 第 2 格：左侧结束判断与边界说明，右侧青绿问题面板和底部短规则线。
- 第 3 格：双系列折线趋势：时间与响应坐标轴、网格、数据点、图例和数值标签完整；右侧四条证据说明、下方三处现象批注与判断带收束。
- 第 4 格：系统架构链：输入、模拟调理和输出模块依次连接，焦点模块用青绿标出。
- 第 5 格：设计决策表：单张三列表格含五项选择、考虑与验证口径；右侧四条判断要点、表边批注和底部结论补齐证据层。
- 第 6 格：分组柱状对比：四类条件各有基线与改进双柱、数值轴和图例，右侧给结论。
- 第 7 格：证据关系网络：中央结论连接传感器、采样、校准、记录、复测节点及跨节点依赖。
- 第 8 格：三列问题证据：噪声、漂移、可追溯性各占一列，小图与解释纵向对齐。
- 第 9 格：大数字 KPI 看板：三项指标配单位和基准尺，下方细条交代验证依据。

样张只定骨架，图表按数据关系选择。先列页码→格号分配表：同一格通常最多用 2 次，相邻内容页不用同一格，同一页型第二次出现改用备选格；合格格耗尽才允许不相邻的超额复用并注明。

### 页型 → 首选格 + 备选格 + 布局约束

| 页型 | 首选格 | 备选格 | 布局约束 |
| --- | --- | --- | --- |
| 封面 | 第 1 格 | — | 竖栏与大标题固定，底部留架构证据线。 |
| 结束 | 第 2 格 | — | 左侧判断为主，右侧只放问题面板。 |
| 数据对比/趋势 | 第 3 格 | 第 6 格 | 折线具数值轴、点、图例及侧栏证据；分组柱图作备选。 |
| 流程/路径 | 第 4 格 | 第 7 格 | 模块链表达先后；多源依赖改用证据网络。 |
| 矩阵/评分 | 第 5 格 | 第 6 格 | 唯一三列表格含五项取舍和验证口径，右侧要点收束。 |
| 分层/架构 | 第 4 格 | 第 7 格 | 模块边界清晰，跨模块关系由方向线连接。 |
| 指标焦点/大数字 | 第 9 格 | 第 3 格 | 三个大数字附单位、目标尺和验证口径。 |
| 关系网络/协同枢纽 | 第 7 格 | 第 4 格 | 中央结论与外围证据节点相连。 |
| 多图表组合看板/构成趋势 | 第 8 格 | 第 9 格 | 三列证据小图并置；大数字看板作备选。 |
| 文字要点/论证 | 第 8 格 | 第 5 格 | 三列论点贴证据图；决策表以侧栏补充风险与边界。 |

## 铬层

沿用 `template.pptx` 的预制原生铬层，保留左侧深色竖栏、顶部栏、页眉规则线、底部规则线和外围字段；正文全部放入 `chrome.contentRegion`。

`template.json.chrome.fields` 的占位按下列规则填写：

- `[PROJECT]`：项目、论文或文稿简称，放在顶部左侧；保持单行，过长内容移入正文标题。
- `[TOPIC]`：主题或课题短名，放在顶部右侧；无值清空。
- `[SECTION]`：章节、栏目或阶段，放在页眉左侧；使用短名，不把论点塞入字段。
- `[DATE]`：日期或期次，写入左侧竖栏底部；无值清空，保持短值。
- `[SOURCE]`：来源、口径或记录定位，放在页脚左侧；无值清空，不改变外围几何。
- `[PAGE]`：页码；仅用户点名时保留，同时填写右下页码字段；左侧竖栏页码只在需要编号时同步，否则清空。

正文、标题、副标题、图表和表格都放在 `chrome.contentRegion`（`x=112, y=140, cx=1104, cy=500`）内，不把内容写入侧栏、页眉或页脚字段。

## 参考资产

- [设计板]({skill_root}/pptx-craft/references/styles/engineering-thesis-defense-deck/preview/sheet.png)
- [合成样张](preview/sheet.png)
- [代表性内容页]({skill_root}/pptx-craft/references/styles/engineering-thesis-defense-deck/preview/sheet.png)
- [原生铬层](template.pptx) · [资产清单](template.json)
