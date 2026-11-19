# 手绘拼贴 AI 科普（`ai-101-explainer-deck`）

> 本文件是 `style_id=ai-101-explainer-deck` 的色彩、字体、版式和素材唯一权威。用户显式要求覆盖本文件。

## 铁律

- 以暖白纸纹为底，内容像贴在画布上的纸片；纸片可以轻微错位与旋转，但正文区保持清晰的阅读顺序。
- 视觉重心使用深李子紫标题、芥末黄强调和低饱和桉树绿辅助；强调色落在下划线、编号圆、胶带和少量关键词，不铺满正文。
- 便利贴、胶带、箭头、勾选框、圆圈和下划线优先用原生形状与文本还原；不要把装饰做成按钮、仪表盘卡片或规则网格。
- 手写批注是节奏点，每页最多两处；不让批注、贴纸或插画压住标题、图表、表格和正文。
- 纸纹、插画和拼贴边缘必须保持低对比；正文颜色至少达到 4.5:1，对比不足时改用深李子紫。

## 起手

画布按 1280×720 px 设计。标题与正文使用西文 + 中文字体映射，行高 145%。

- 字阶：封面主标题 64px；内容主标题 37px；副标题 24px；KPI 48px；正文 19px；表格与图例 17px；来源 12px。正文不低于 13.3px，来源不低于 12px。
- 字体栈：标题与 KPI 使用 Windows 自带的 `Microsoft YaHei` 粗体；正文、副标题与来源使用 `Microsoft YaHei`；中文回退使用 `Microsoft YaHei`；手写点缀使用 Windows 自带 `Segoe Print`，Mac 回退 `Noteworthy`，中文手写使用 `KaiTi`，Mac 回退 `Kaiti SC`。
- 数据卡：只在确有数值比较时使用撕边纸片，底色为 `surface`，不加圆角；数字或短结论用 `kpi`，卡片内保持足够留白。
- 封面：左侧大标题和短说明占主要版心，右侧以路径、纸片或一件小插画形成视觉落点；左上栏目标签与手绘下划线固定出现。
- 内容铬层：使用 `template.pptx` 的纸纹底、栏目字段、页脚来源和页码字段；正文、标题、图表和插画放入 `chrome.contentRegion`，页码只有用户点名时填写。

## 色板

| 角色 | 值 |
| --- | --- |
| primary（标题 / 表头） | `#32143E` |
| kpi（关键词 / 编号 / 下划线） | `#D89E16` |
| accent（箭头 / 胶带 / 强调） | `#D89E16` |
| bg / surface | `#F6F1E8` / `#FFFBF3` |
| textPrimary / textMuted | `#3E3242`（10.73:1） / `#6E625F`（5.22:1） |
| hairline | `#6A566F` |
| series1 … series6 | `#D89E16` / `#748B78` / `#B7A89F` / `#A99175` / `#4D6657` / `#E3C77C` |
| 风险 / 负向 | `#7F3D45` |
| onPrimary / onPrimaryMuted | `#FFF9EE`（15.35:1） / `#F0E8DE`（12.74:1） |
| onAccent | `#32143E`（6.76:1） |
| 行高 / 字体 | 145% / `Microsoft YaHei`（Bold） + `Microsoft YaHei`；手写 `Segoe Print`（Mac 回退 `Noteworthy`），中文 `KaiTi`（Mac 回退 `Kaiti SC`） |

`textPrimary` 与 `textMuted` 在 `bg` 上分别为 10.73:1 与 5.22:1；`onPrimary`、`onPrimaryMuted` 用于压在 `primary` 色纸片上，`onAccent` 用于压在芥末黄胶带或色块上。

**系列**：需要多个类别时从 `series1` … `series6` 取色；轴标、图例和网格线分别使用 `textPrimary`、`textMuted` 和 `hairline`，不要把所有元素染成系列色。

**压色文字**：压在 `primary` 上用 `onPrimary` / `onPrimaryMuted`，压在 `accent` 上用 `onAccent`，并保持 4.5:1 以上对比度。

## 明度阶

纸片层级从 `surface` 到 `bg` 递进，最多使用三档：`#FFFBF3`（前景纸片）、`#F3EDE2`（次级纸片）、`#E4DED4`（阴影或底纸）。色块保持低饱和，不用渐变或高光。

## 成品样张

本套样张来自新版 AI 101 手绘拼贴源素材，只继承版式骨架、信息密度、占版比例和家具位置，不复制页面文字、实体或数据。合成样张：`{skill_root}/pptx-craft/references/styles/ai-101-explainer-deck/preview/sheet.png`。格号按左到右、上到下排列：1 封面、2 结束、3–9 内容母版。

### 参考图

合成样张：`{skill_root}/pptx-craft/references/styles/ai-101-explainer-deck/preview/sheet.png`。格号按左到右、上到下排列：1 封面、2 结束、3–9 内容母版。

- 第 1 格：左侧深色大标题和简短说明，右侧纸片路径与手写批注组成轻量封面。
- 第 2 格：左侧两行结语，右侧指南针和植物，底部细线与小纸片收束。
- 第 3 格：三张等宽纸片横向排列，编号圆与箭头连接提问、核查和试验步骤。
- 第 4 格：标题与结论副题下方，双系列折线图带轴名、刻度、每点数值和图例；左右各四条要点或批注，底部结论带与来源行收束。
- 第 5 格：标题与结论副题下方，三层递减纸片漏斗由收集到核查再到判断；左右各四条说明，周围短批注与底部结论带补足依据。
- 第 6 格：左侧主张、中央放大镜证据和右侧核查清单组成论点审视结构。
- 第 7 格：中央三圆交叠展示成本、人审和组织变化，右侧列出权衡要点。
- 第 8 格：左右“现在 / 稍后”两区由竖线分开，底部书堆与桌面物件作场景锚点。
- 第 9 格：主区三行行动矩阵逐行对齐试验与人工检查列，右侧植物收边。

### 页型 → 首选格 + 备选格 + 布局约束

样张只定骨架，图形与文字按本页论点重建。先列出全本内容页的「页码→格号」分配表；同一格通常最多用 2 次，相邻内容页不用同一格，同一页型第二次出现改用备选格，只有合格格都耗尽才允许不相邻的超额复用，并在分配表注明“超额复用”。

| 页型 | 首选格 | 备选格 | 布局约束 |
| --- | --- | --- | --- |
| 封面 | 第 1 格 | — | 左侧标题与短说明，右侧一条纸片路径，保留纸纹留白。 |
| 结束 | 第 2 格 | — | 左侧结语、右侧指南针插画，底部细线收束。 |
| 数据对比/趋势 | 第 4 格 | 第 7 格 | 趋势须有轴名、每点数值、双图例和左右证据侧栏；构成关系可改用交叠圆。 |
| 流程/路径 | 第 3 格 | 第 5 格 | 线性步骤用编号纸片；逐层筛选用递减漏斗，左右保留来源与风险要点。 |
| 矩阵/评分 | 第 9 格 | 第 8 格 | 三行行动项保持列对齐；二元选择改用左右分栏。 |
| 分层/架构 | 第 5 格 | 第 7 格 | 宽窄递减表达筛选层次，每层写明判断依据；交集关系改用三圆重叠。 |
| 指标焦点/大数字 | 第 4 格 | 第 6 格 | 主指标放趋势点旁并交代刻度；单一主张可用证据核查页。 |
| 关系网络/协同枢纽 | 第 7 格 | 第 6 格 | 交叠圆表达三种因素的共同区；证据关联可围绕放大镜布置。 |
| 多图表组合看板/构成趋势 | 第 4 格 | 第 7 格 | 主趋势图含数值、双图例、批注和底部结论；构成权衡用交叠圆和侧注。 |
| 文字要点/论证 | 第 6 格 | 第 8 格 | 主张、证据、核查三处形成论证；二选一观点用双栏。 |

## 字体

| 用途 | 西文字体 | 中文字体 | 字号 px | 字重 |
| --- | --- | --- | ---: | --- |
| 封面主标题 | Microsoft YaHei（Bold） | Microsoft YaHei（Bold） | 64 | 700 |
| 内容主标题 | Microsoft YaHei（Bold） | Microsoft YaHei（Bold） | 37 | 700 |
| 副标题 | Microsoft YaHei | Microsoft YaHei | 24 | 400 |
| 正文 | Microsoft YaHei | Microsoft YaHei | 19 | 400 |
| 数字与 KPI | Microsoft YaHei（Bold） | Microsoft YaHei（Bold） | 48 | 700 |
| 栏目与页码 | Segoe Print（Mac 回退 Noteworthy） | KaiTi（Mac 回退 Kaiti SC） | 13 | 500 |
| 来源注释 | Microsoft YaHei | Microsoft YaHei | 12 | 400 |
| 手写批注 | Segoe Print（Mac 回退 Noteworthy） | KaiTi（Mac 回退 Kaiti SC） | 18–22 | 400 |

运行时手写英文 run 用 `fontFamily: Segoe Print`（Mac 回退 `Noteworthy`），中文 run 用 `fontFamily: Segoe Print` + `eaFont: KaiTi`；标题与 KPI 用 `fontFamily: Microsoft YaHei` + `bold: true`；正文与副标题直接用 `fontFamily: Microsoft YaHei`。Microsoft YaHei 本身覆盖中文与西文，运行时不再添加额外样张字体。

## 表格与图表

- 表格（无表格；色板推导；表头字/底 15.35:1）：每次 `addTable` 都传这个 `style`，不依赖默认。
```js
const style = {header:{fill:"#32143E",text:"#FFF9EE",bold:true},band:"#FFFBF3",body:{text:"#3E3242"},border:{color:"#6A566F",mode:"horizontal"}};
```
- 高亮行/列：`setTableStyle` 的 `edit:{cells:[{row:2,col:0},{row:2,col:1}],shadingColor:"#D89E16",textColor:"#32143E",bold:true}`；列高亮改为同一 `col` 的格号（字/底 6.76:1）。
- 图表：`addChart` 必传 `seriesColors:['#D89E16', '#748B78', '#B7A89F', '#A99175', '#4D6657', '#E3C77C']`，依次对应 `series1…N`；轴标 `textPrimary`、图例 `textMuted`、网格线 `hairline`。
- 卡片内文字：卡片、胶囊、标签直接写进形状（新建形状默认垂直居中）；必须叠 textbox 时设 `bodyPr.anchor:"ctr"` 或把框高收到文字高度。

## 插画与素材

### 原生还原清单

- 便利贴与撕边纸片：用 `rect` 或自由形状，填充 `surface` / `#F3EDE2` / `#E4DED4`，无描边，轻微旋转 ±2°；边缘用 2–3 个短线段模拟撕边，不加阴影滤镜。
- 胶带：用半透明 `rect`，填充 `#D89E16`，透明度 28–38%，旋转 ±3°，放在纸片上沿，宽 54–86px、高 16–22px。
- 手绘箭头：用 2–3px `line` / `arc` 加三角形箭头，颜色 `#4D6657` 或 `#32143E`，旋转按路径，箭头不穿过正文。
- 勾选框与编号圆：勾选框用 18–22px 正方形描边 2px，勾线颜色 `primary`；编号圆直径 30–38px，填充 `primary` 或 `accent`，数字用 `onPrimary` 或 `onAccent`。
- 下划线与强调笔触：用 4–8px 线段或窄自由形状，颜色 `accent`，长度随标题或短语，不在空白区域单独放装饰线。
- 手写标注、问号、笑脸、简单图标：以 `Segoe Print` / `KaiTi` 文本和少量原生线条绘制；每页最多两组。
- 叶片、灯泡、放大镜、书堆、杯子等带水彩肌理的物件不强行用基础形状拼出，使用本目录 `assets/` 的透明 PNG。

### `assets/` 素材清单与用法

详见 `assets/README.md`。当前素材包括 `paper.png`、`plant.png`、`lightbulb.png`、`magnifier.png`、`books.png`、`mug.png`。素材保持小尺寸和透明边缘，每页插画不超过 2 处，插画放在正文安全区边缘或视觉空白处，不压正文。

运行时 `image_sources` 含 `ai` 时，正文页可以按页生成同风格插画；提示词固定包含“水彩纸片拼贴、暖白纸纹底、深李子紫 / 芥末黄 / 桉树绿 / 燕麦色配色、粗糙纸边、透明背景、无文字”。生成物只补足本页论点，不替代可编辑图表、表格或流程。`image_sources` 不含 `ai` 时，只用原生图形与 `assets/` 素材；不在运行时调用外部图片搜索。

## 铬层

本套使用同目录 `template.pptx` 的预制原生铬层，字段与几何以 `template.json.chrome` 为准。暖白纸纹由 `assets/paper.png` 以 1280×720px 置底图片铺满整页；固定家具是左上 `[PROJECT]` 手写栏目标签（`x=40, y=20, cx=170, cy=28`）及其深李子紫下划线（`x=40, y=48, cx=170, cy=4`）、顶端细规则线（`x=240, y=50, cx=998, cy=0`）、右上 `[SECTION]`（`x=892, y=20, cx=344, cy=28`）、底端细规则线（`x=40, y=676, cx=1200, cy=0`）、左下 `[SOURCE]`（`x=42, y=688, cx=760, cy=20`）和右下 `[PAGE]`（`x=1160, y=686, cx=78, cy=22`）。`template.json.chrome.contentRegion` 是正文安全区，`template.json.chrome.fields` 记录四个占位字段的 box。

- `[PROJECT]` 填写本次项目 / 主题短名；没有项目名时清空，但保留下划线位置。英文手写 run 使用 `fontFamily: Segoe Print`，中文手写 run 使用 `eaFont: KaiTi`，Mac 回退分别为 `Noteworthy` / `Kaiti SC`。
- `[SECTION]` 填写当前章节短名；没有章节时清空，但保留字段位置。
- `[SOURCE]` 填写来源或素材说明；没有来源时清空，不能用虚构案例替代。
- `[PAGE]` 只有用户点名需要页码时填写，否则清空。
- 正文、标题、副标题、图形与插画全部放在 `chrome.contentRegion` 内；固定家具不放正文标题、正文、图表或插画。
