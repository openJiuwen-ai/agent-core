# 图片转可编辑 PPT

用户明确要求把图片转成 PPT 时进入本路由；图片仅作素材、主题生成或已有 PPTX 编辑仍走 SKILL.md 对应入口。

## 三个内部技能 + 一个仓内模块

四个模块都位于本技能根目录的 `image2pptx/` 下，不单独注册。按下列链接读取，执行脚本时解析为绝对路径，不用 skill_tool 加载。**前两个是上游技能的逐字节副本，禁止改动；后两个（`chart-native`、`source-assets`）是本仓新增**，图表适配放在前者，源图资产抽取与本路由预检放在后者。

| 阶段 | 模块 |
| --- | --- |
| 图片 → 语义 SVG | [image-to-editable-svg](../../image2pptx/image-to-editable-svg/SKILL.md)，含 SVG 作者契约、元素/连接线预检与渲染复核（`<image>` 策略由 source-assets 接管，见其 §路由预检） |
| 图片 → 图表语义（chart spec） | [chart-native](../../image2pptx/chart-native/SKILL.md)，含锚点/数值契约、G1′ 预检与原生图表注入 |
| SVG → 原生可编辑 PPTX | [svg2pptx](../../image2pptx/svg2pptx/SKILL.md)，含转换命令、结构验收和失败处理 |
| 源图资产抽取 + 本路由预检与组页 | [source-assets](../../image2pptx/source-assets/SKILL.md)，含 `<image>` 区域抽取/登记、`preflight_svg.py`（栅格策略 + 批次画布断言）与 `merge_pptx_slides.py`（组页合并，保住已注入的原生图表） |

## 前置门禁

四条门禁**优先于识图**，未通过不得进入识图与转换：**① 多模态能力检测**（本节）｜**② 单次上限 5 张**、**③ 多图合并询问**（§多图输入与合并策略）｜**④ 执行者可用性探测**（本节末）。②③ 是询问类门禁，仍按各自章节在识图前完成。

### ① 多模态能力检测

本路由**完全依赖多模态视觉能力**理解图片，无法在无视觉能力时降级为识别类通道（见 §未通过时的处理）。因此在读取规范之后、任何识图动作之前，必须先完成能力检测；**检测未通过时不得进入识图与转换**。

### 检测方式

复用素材分支的探针约定，不另建探针资产：

1. Main Agent 显式探测 `visual_question_answering`，按平台能力用 `tools_search` / `load_tools` 加载；随后只对 `{skill_root}/pptx-craft/references/assets/vision-probe.png` 调用一次 VQA，要求返回“蓝色圆形、黄色三角形和红色方形”三个元素。三项均命中才记为 `vision_verified:true`。调用时必须显式传 `include_ocr:false`。
2. 若 Main Agent 没有这类工具的调用权限，才派发轻量 `vision-probe` 执行者；它只读取该内置探针并回传 `vision_verified:true|false`，不接触用户图片、不运行 CLI、不写产物。
3. 优先使用主模型**原生多模态**能力（直接读取图片）。原生能力可用时即视为通过，无需 VQA 探针；仅在原生能力不可用时才走 VQA 探针路径。
4. 探针、加载或调用失败（包括探针路径不可访问）一律记 `vision_verified:false`。

### 未通过时的处理

`vision_verified:false` 时**立即停止**，不得识图、不得生成 SVG、不得转换，并向用户输出下面这一行，**原样输出、不得增删或改写**，也不附加任何解释：

```text
请在模型界面-多模态配置-选择多模态理解模型。
```

**报告要求**：调用方不得输出检测方式、失败原因（原生能力不可用 / VQA 工具缺失 / 探针未通过）、重试建议、OCR 说明或其他文字，不得以“识别失败”“图片不清晰”等措辞掩盖能力缺失，也不得擅自改用识别类通道。

> **像素扫描的允许边界**：本路由禁止的是用像素扫描 / OCR **生成**几何或文字（描摹轮廓、把识别结果直接当产物、把整图当底图），因为这会产生不可编辑的产物、背离语义重建目标。**测量**是另一回事：本仓**自带**的确定性像素探针 [`source-assets/scripts/probe_image.py`](../../image2pptx/source-assets/scripts/probe_image.py) 是**允许且推荐**的测量仪器，用于读取真实坐标、尺寸与配色，见 §识图预算 的「精度与工具的对应」。平台 `image_ocr` 若只做文字识别、拿不到坐标/TSV，就**不承担测量**；**不要再为测量现场手写一次性 PIL 脚本**——那正是 `probe_image.py` 存在的理由（历史：每个 image→SVG 任务都要现写 probe/scan 两段脚本，口径不一且不可复现）。
>
> 因此本路由**不**一刀切禁用 `image_ocr` / TSV / 像素测量，但本仓的测量入口统一为自带的 [`probe_image.py`](../../image2pptx/source-assets/scripts/probe_image.py)（平台 `image_ocr` 只做文字识别时不承担测量）。仍禁止 Tesseract 或其他会把文字转成位图轮廓、或在产物中留下不可编辑像素依赖的用法。
>
> **栅格资产的边界（本仓口径）**：源图里**本身就是一张图**的区域（自带标题栏/页脚/水印、内部还有层级与流向的位图）允许**裁成资产用 `<image>` 回插**，见 [source-assets](../../image2pptx/source-assets/SKILL.md) 与 §源图资产回插；源图**底色本身是照片**时另有一条通道——**背景层**（满幅栅格垫底 + 其余内容矢量重建），见 §背景层与遮罩层。仍然禁止的是把**整图或裁块当底图整幅贴回**再声称交付——那既不可编辑，也没有在复刻结构。该边界由本路由预检 `source-assets/scripts/preflight_svg.py` 确定性执行：局部、有界、已登记、本地文件存在的 `<image>` 放行，**已声明并登记为背景层**的满幅栅格放行，其余覆盖画布 ≥90% 的判 `full-canvas-image`。
>
> **遮罩层的边界**：源图上那层半透明渐变（压暗/加暖/给文字垫底）**不属于栅格资产**，必须用矢量渐变表达——转换器不还原 `<image>` 的透明度（`opacity` / `style="opacity:…"` 都被静默丢弃，预检判 `image-opacity-unsupported`），而 `<rect fill="url(#grad)">` 会转成原生 `<a:gradFill>`、`stop-opacity` 逐档落成 `<a:alpha>`。见 §背景层与遮罩层。
>
> 所有 VQA 调用（原图分析、SVG 渲染复核、PPTX 渲染复核，含重试）必须显式传 `include_ocr:false`——这是为了让 VQA 专注**定性判断**，避免它在问答路径里顺带给出不可靠的 OCR 结果被误当成精确数值。需要精确文字或坐标时，改用上述测量工具，而不是打开 VQA 的 OCR。

### ④ 执行者可用性探测（派发前置）

本路由的多图并发依赖 `task_tool` 派发子代理（§执行者与派发）。**`task_tool` 在精简运行档（如 `flash`）里可能是 deferred 工具**：它仍在工具注册表里，但**不在模型可见的工具表中**，只能经 `tools_search` → `invoke_tool` 触达。因此**不得**凭「我的工具表里没有子代理工具」判定无子代理——那会导致静默串行（历史事故：两张图被顺序处理 16 分钟，超了单图 6 分钟墙钟却不触发任何判定）。

探测步骤（**只做一次**，不计入 §识图预算）：

1. `task_tool` 已在你的可用工具表中 → `subagent_available: true`，直接进入 §执行者与派发。
2. 不在 → 用 `tools_search` 检索 `task_tool`（可带上 `general-purpose`、`subagent`、`子代理` 等关键词），命中后按平台能力用 `load_tools` / `invoke_tool` 加载。**`tools_search` 本身不在工具表中时**（部分精简运行档实测如此）该探测无法完成，直接按第 3 步记 `subagent_available:false`，并**按 §⑤ 在「生成开始前的正文首句」申报降级**（不得为此发聊天消息）。
3. 加载后仍不可用（工具不存在、平台不支持、创建任务被拒且重试后仍失败）→ `subagent_available: false`，按 §子代理不可见时的降级 处理。

| 判定 | 后果 |
| --- | --- |
| `subagent_available: true` | 必须按 §执行者与派发 派发每图执行者；不得因「自己写更省事」退回自执行 |
| `subagent_available: false` | 顺序执行 + **「生成开始前的正文首句」申报降级**（自执行无派发动作，落点为处理第一张图前；细则见 §⑤ 与 §子代理不可见时的降级） |

探测结果写进**「生成开始前的正文首句」**（例：`…本模式可派发子代理，4 张图并行处理。` / `…本模式不提供子代理，4 张图顺序处理。`），并在交付总结「本次执行口径」复述；不得输出探测方式、工具名或重试过程的细节，**不得为此单独发消息**。

### ⑤ 进度与告知口径（硬规则，先于生成开始）

本路由单轮等待可达十几分钟，但**进度与执行方式交代不得另发聊天消息**——它们只有一个落点：**「生成开始前的正文首句」**——派发模式指**派发子代理之前**那一次正文的首句；自执行降级模式指**开始处理第一张图之前**那一次正文的首句。

- **唯一落点**：把 §前置门禁 ④ 的执行方式结论写进该次正文的开头，例：`正在为你生成PPT，完成后会第一时间通知你，可以先去忙其他事情。本模式可派发子代理，5 张图并行处理。`（自执行降级时换成 `本模式不提供子代理，5 张图顺序处理。`）它与后续交付正文天然落在同一条气泡里，时间与位置一致。
- **承诺句由平台正文规范负责**（文件生成任务的开头规范），本路由不重复要求、也不得用消息代替——否则同一句话会被写两遍。
- **禁止**用 `office_claw_post_message`（或任何 post-message 通道）发送开始/等待/进度类消息。它会落成一条独立气泡，交付时不会被替换或折叠，永久留在时间线上，表现为"成品已交付，还在说正在生成"。
- **不得以「我还有正文可写」为由放松本条**：本条约束的是**通道**，不是措辞；生成开始前确实没有正文可写时，先补一句正文再继续（派发子代理或处理第一张图），不得改用 post_message。
- 阶段进度用 `todo`/任务列表承载（平台已有「任务执行中（已调用 N 个工具）」与任务行）；执行方式在交付总结 `**📌 本次执行口径**` 复述一次。
- **允许** post-message 的仅限：与产物交付无关的 A2A/跨线程通报，以及用户在等待中主动追问后的答复。

## 多图输入与合并策略

本路由支持一次上传多张图片。**一图一页**是每张图片的页面口径（一张图对应一页，不做自动拆页）；多张图是合并进一个文件还是各自成文件，必须在转换前询问用户。

### 数量上限

| 项 | 规则 |
| --- | --- |
| 单次任务上限 | **5 张**。超过 5 张时不得开始转换，先询问用户分批或自行取舍 |
| 超限处理 | 列出收到的全部图片，请用户指定本批要转换的 5 张（或确认分批转换的先后顺序），其余留待后续批次 |

超过上限时的询问模板：

> 已收到 **{N}** 张图片，超过单次转换上限（5 张）。请选择处理方式：
> 1. 指定本批转换的 5 张（请给出序号或文件名）
> 2. 按顺序分批转换（每批最多 5 张），我会在每批完成后继续下一批
> 3. 缩小范围（例如只转换其中的架构图）

**不得**静默截断、不得只取前 5 张、不得自行丢弃图片。

### 合并询问（多图时必问）

收到 **2–5 张**图片时，在**任何识图动作之前**询问合并意图，不得默认合并、也不得默认拆分：

> 已收到 **{N}** 张图片，请确认输出方式：
> 1. **合并为一个 PPT**：每张图片生成一页，按上传顺序排列，共 {N} 页
> 2. **分别生成 {N} 个 PPT**：每张图片各自产出一个独立文件
>
> （如希望调整页序或只转换其中部分图片，请一并说明。）

| 用户选择 | 输出形态 | 上屏的交付物 |
| --- | --- | --- |
| 合并为一个 PPT | **一个** pptx，`{N}` 页，一图一页 | `{output_dir}/{pptx_name}.pptx`，**仅此一份** |
| 分别生成 | `{N}` 个 pptx，各自一页 | `{output_dir}/{pptx_name_i}.pptx`（每张图各自命名），**共 {N} 份** |

两种形态在磁盘上都会为每张图片留下各自的 SVG、trace 与渲染图（按同序号归档，便于排查），但**这些中间产物一律不进交付清单、不上屏**，口径见 §交付产物口径。上屏的永远只有 PPTX：合并模式一份，分别生成模式 {N} 份。

**合并模式额外要求**：

- 保持用户给出的顺序；用户未指定顺序时按上传顺序，并在交付时说明所用顺序
- **批次画布**：一份 PPTX 只有一个幻灯片尺寸（`sldSz`），所以合并模式必须让本批各页共用**一个批次画布** `{batch_width}x{batch_height}`。缺省取**页序第一张源图的真实像素尺寸**（与 svg2pptx 取 `svg_files[0]` 作幻灯片尺寸的实现一致）；用户在合并询问里指定画幅（如 16:9）时改用用户口径，并在交付说明里写明。
- **等比贴合，不得拉伸、不得未缩放落笔**：各页先求 `s = min({batch_width}/{source_width}, {batch_height}/{source_height})`，把测量坐标**统一乘同一个 `s`**，再按 `tx=({batch_width}-{source_width}*s)/2`、`ty=({batch_height}-{source_height}*s)/2` 居中落笔。x、y 用各自不同比例＝强行拉伸（禁止）；**不乘 `s` 直接按源图坐标落笔**＝页面上留出整条白边（禁止，见 §编排流程 5c）。比例与画布不同时允许来自居中贴合的对称留白。
- 合并模式下各图仍是独立一页，**不做跨图内容融合或去重**

> **为什么把口径钉死**：合并模式的批量画布此前只写了「按各图各自的比例处理，不强行拉伸统一」——但 PPTX 无法给每页不同尺寸，按字面执行就会得到「比例没被拉伸、却也没贴合画布」的成品：画布小的页按 1:1 落笔，右侧与底部各留一条白边（实测事故：2522×1440 画布上放 2084×1186 的内容，右侧 17.4%、底部 17.6%、整页 31.9% 空白）。正确读法是**等比缩放贴合画布**（只缩放、不改变比例），而不是「不缩放」。

### 单图情况

只收到 1 张图片时不询问合并问题，直接按一图一页处理。

## 输出文件命名

最终上屏的 PPTX 按本节命名。**用户显式指定的名称优先**；未指定时由 Main Agent 在识图完成后，结合「用户输入」与「图片含义」归纳。字符规则沿用 [SKILL.md](../../SKILL.md) §4.3 第 1 步（本路由不进入阶段 4，但用同一套约束）。

### 名称来源优先级

| 优先级 | 来源 | 规则 |
| --- | --- | --- |
| 1 | 用户显式指定 | Prompt 明确给出名称时逐字采用（「命名为 X」「文件名叫 X」「name it X」）。先去掉目录部分与 `.pptx`/`.ppt` 后缀，按 §字符规则 清洗后补回 `.pptx`；即使名称较泛也照用，不改写、不美化 |
| 2 | 用户输入点名的对象或主题 | 用户原话点名的对象/主题（如「这张支付系统的图」→ `支付系统`）优先于模型对图片的概括 |
| 3 | 图片可读主标题 | 图中标题文字可读且不长于 50 字符时，直接作为名称核心 |
| 4 | 概括：用户意图 + 图片类型/语义 | 取「主体 + 图型」，如 `订单流程示意图`、`分层架构图`；不加「转」「转换」「图片」等过程词 |
| 5 | 兜底 | 以上都不可用时退回 `output.pptx`；**命名失败不得阻断交付** |

### 多图命名

| 输出形态 | 规则 |
| --- | --- |
| 多图 · 合并为一个 PPT | `{N}` 张图共用一个 `{pptx_name}`：取共同主题；无共同主题时取首图主题 + `等{N}页` |
| 多图 · 分别生成 | 每张图各自一个 `{pptx_name_i}`，按该图自身主题命名；两张图归纳出同一名称时，第 2 张起追加 `-2`、`-3` |

### 字符规则

- 禁止使用 `< > : " / \ | ? *`
- 禁止 Windows 保留名：`CON、PRN、AUX、NUL、COM1~COM9、LPT1~LPT9`
- 不以空格或句点开头或结尾，长度不超过 50 个字符；超出时按语义边界截断，不留半截词
- 清洗后为空时按 §名称来源优先级 第 5 行兜底
- 名称语言跟随用户 Prompt 语言

### 命名时机与归属

1. 用户显式指定的名称在 §准备 阶段捕获，由 Main Agent 持有并随任务下发。
2. 未指定时，各图执行者在识图后随转换回执给出该图的可读主标题或一句主题概括；转换先落到内部路径（见 §编排流程 第 5 步）。
3. Main Agent 汇总后按本节算出最终名称并重命名交付文件；`{output_dir}` 中已存在同名文件时追加 `-2` 递增，**不得覆盖**已交付的 PPTX。
4. 结构验收、渲染复核与交付登记都使用重命名后的最终路径；交付总结的 `{文件名}` 必须与磁盘 basename 逐字一致。
5. SVG、trace、渲染图等中间产物保持 `output-{i}.*` 内部命名，不随交付名变化，也不上屏。

## 图表原生转出（图片里是图表时）

图片里的图表默认会被 image-to-editable-svg 照原样画成矩形/路径/文本框——可看不可改数据。本路由在既有链路之上加一层：**识图时顺带产出图表语义，转换后把该区域原位替换成原生图表**（`ppt/charts/chartN.xml` + 内嵌工作簿，可在 PowerPoint/WPS 里「编辑数据」）。

契约、命令与白名单的唯一权威是 [chart-native](../../image2pptx/chart-native/SKILL.md)，本路由只规定编排口径：

| 项 | 口径 |
| --- | --- |
| 支持类型 | 柱/条形（分组、堆叠）、折线、面积、饼、环形；单数值轴、纯色 |
| 不转（按形状交付） | 散点/气泡/雷达/地图/3D、区间条 `[min,max]`、双数值轴、同图类型混合、含 `null` 空档、渐变、对数轴、类目与数据长度不一致 |
| 数值来源优先级 | ① 图上数据标签**逐字** ② 轴刻度 + 像素探针反推 ③ 都不可靠则**不产出 spec**（禁止编数） |
| 产物 1（SVG 内） | `<g data-pptx-chart="<id>">` + **可见**锚点矩形 `data-pptx-chart-anchor="<id>"`；图表本体落在锚点内，标题/单位/来源留在锚点外 |
| 产物 2（sidecar） | `{output_dir}/output-{i}.chart.json`（单图 `output.chart.json`），中间产物，不上屏 |
| G1′ | `chart-native/scripts/validate_chart_spec.py --svg … --spec …`；退出码 `0` 通过 / `1` 有 ERROR / `3` 仅 WARNING（`--strict` 时 WARNING 也算失败） |
| G3′ | `chart-native/scripts/inject_native_charts.py --pptx … --svg … --spec …`；退出码 `0` 全部注入 / `3` 部分跳过 / `1`、`2` 未执行（保留注入前产物） |
| 执行时机 | svg2pptx **之后**、组页**之前**，按图各自执行；解释器用 `image2pptx/svg2pptx/.venv` |
| 安全边界 | 只替换锚点矩形内的形状；锚点矩形之外的形状清单注入前后必须逐条一致，脚本自行断言、不一致即中止不写盘 |

**注入口径**：G1′ 与 G3′ 都必须实际运行并检查退出码与 JSON 报告，不得只看「脚本没报错」。注入后该页的渲染复核以原生图表为准（形状已替换），锚点外的内容必须与转换后渲染图一致。交付消息按 §交付产物口径 只登记 PPTX。

**门禁清单（逐条核对，任一不满足即修，修不动如实报告，不得照旧交付）**：

| # | 断言 | 口径 / 反例 |
| --- | --- | --- |
| 1 | 图上确有图表 ⇒ 必须有 spec | 图上有柱/条/折线/面积/饼/环且数值可读（数据标签或轴刻度反推）时，`output-{i}.chart.json` 必须存在，且 `charts[].anchor` 与 SVG 里 `data-pptx-chart` 一一对应；只有白名单外类型或数值不可靠才允许不产出，且必须在交付报告里写明原因 |
| 2 | G1′ 退出码 `0` | 非 0 且修不好 ⇒ 撤掉该图标注与 spec 条目（该图按形状交付），不得带不一致的 spec 继续 |
| 3 | G3′ 后部件数对得上 | `ppt/charts/chart*.xml` 数 == 成功注入的图数，且 `ppt/embeddings/*.xlsx` 数相同（`unzip -l output-{i}.pptx \| grep -E "chart\|embed"` 可直接核对） |
| 4 | 结构终检必须核对图表数 | 终检输出里 `charts: []`、或 chart 数 < 已有 spec 数，**就是门禁失败**；打印出这个数字后仍按形状交付＝跳过门禁，不得交付 |
| 5 | 组页不得吃掉图表 | 组页只合并**已注入**的单页 PPTX（见 §编排流程 5c）；把 SVG 重新整批转换会丢掉 `ppt/charts/*`，回到形状版 |

## 源图资产回插（源图里还有图时）

信息图/幻灯片截图里**经常有一块本身就是一张位图**：自带标题栏、页脚、水印，内部还有自己的层级与流向（例如「① 产业链全景图」面板里贴的那张中商情报网图）。对这类区域全量矢量重画等于再画一遍，且必然在预算内退化成「拍平重排」——包含关系、内部流向、层级全部丢失。

本路由的裁定是：**这一块裁出来当资产用 `<image>` 放回源图原本的矩形，其余部分继续矢量重建。**

| 步骤 | 命令 / 要求 |
| --- | --- |
| 1 判定 | 识图阶段标出「本身就是一张图」的区域：有独立边框/底色、自带标题栏或页脚水印、内部另有层级与流向。判据是「重画它等于再画一遍」，不是「它看起来复杂」 |
| 2 抽取 | `python3 {skill_root}/pptx-craft/image2pptx/source-assets/scripts/crop_source_asset.py --source <原图绝对路径> --output-dir {output_dir} --region x,y,w,h --description "<用途一句话>" --vision-source vqa` |
| 3 登记 | 脚本自动写 `{output_dir}/source_image_assets.json`（`schemaVersion: pptx-craft-material-v1`，含 `provenance.kind="image-region"`、源图尺寸与 sha256、`region`、`palette`、`visionSource`）与 `{output_dir}/.watermark-skip.json`。**不得手写、复制或改写这两个文件**；补裁/改裁一律回到本脚本 |
| 4 回插 | SVG 里 `<image x y width height href="source_assets/images/img-00N.png"/>`，坐标取源图上该区域的真实矩形；1:1 裁切、不放大的资产按该矩形放置（合并模式按【画布约定】把该矩形四个值统一乘 `{batch_scale}` 并平移，资产文件本身仍不放大）。内嵌图的**内部**结构不再逐个重画，其自带页眉/页脚/水印照旧保留在图片里，不要另画一份 |
| 5 预检 | `python3 {skill_root}/pptx-craft/image2pptx/source-assets/scripts/preflight_svg.py {svg} --expect-canvas {batch_width}x{batch_height} --strict` |
| 6 验收 | 转换后 `ppt/media/*` **去重部件数** == SVG 里**去重 `<image>` href 数**（同一资产被引用两次时转换器按内容哈希去重，用「条目数 == `<image>` 数」会误判失败）；渲染复核确认内嵌图区域与原图**逐像素一致**，且该区域之外仍是可编辑矢量 |

**边界（硬约束）**：

- 整图只能作为**测量参照**，不得作为底图整幅贴回；裁块同理，不得把裁块当底图铺满画布（`full-canvas-image` 会拦）。**唯一例外**是源图底色本身就是照片——那条通道叫背景层，有自己的一组门禁，见 §背景层与遮罩层。
- 回插**不豁免**其余区域的语义重建：categories、containment、连接方向照旧要与源图一致。
- 资产是**中间产物**：不进交付清单、不上屏、不作为附件（见 §交付产物口径）。
- 裁切一律 1:1。需要更大显示尺寸时放大 SVG 的 `width`/`height`，**不得放大裁切结果**再去描摹。

### 保真快照模式（仅在用户显式要求时）

用户明确要求「就要这张图本身／保真快照／不要重画」时，才允许整画布栅格：

1. 用 `crop_source_asset.py` 以 `--region 0,0,<原图宽>,<原图高>` 把整图裁成一份登记资产（同一套登记与水印豁免，只是区域等于整幅）；
2. SVG 用一个 `<image>` 铺满画布，另可叠加矢量说明层；
3. 预检时必须显式加 `--allow-full-canvas-image`，并在交付报告中写明「本页为保真快照，内部元素不可编辑」。

用户没有显式要求时不得走本模式；`--allow-full-canvas-image` 不得作为绕过预检的常规手段。
**与背景层的区别**：背景层（§背景层与遮罩层）要求页面之上还有矢量内容、且不需要 `--allow-full-canvas-image`；
保真快照则是**整页只有栅格**。两者不能互相顶替——用背景层做整页快照会被 `background-layer-without-content` 拦下。

## 背景层与遮罩层（源图底色是照片或渐变时）

这是本路由第三条栅格通道，专门解决「源图底色是一张照片」这一类输入。**它不是默认行为，
也不是快照模式的变体**：栅格只当最底层，页面上每一个字、每一张卡片仍然可编辑。

### 底色三分法（识图阶段就要定下来）

| 源图底色 | 做法 | 禁止 |
| --- | --- | --- |
| 照片 / 照片 + 覆盖层 | **背景层**：`--kind background-layer` 抽满幅资产，SVG 第一个绘制元素 `<image data-pptx-role="background">`，其余内容矢量重建 | 用几十条纯色横带/矩形近似 |
| 照片，**且源图是成品页截图**（文字/色块已画进像素） | 同上，但必须先按 §背景层 `②` 对每处要重画的内容加 `--erase-region` 把底图那份抹掉 | 不抹就直接重画（每个字两遍，且底层那份删不掉） |
| 纯渐变 | 两条矢量 `<rect fill="url(#grad)">`（≥2 档 `stop`），**不抽资产** | 抽成栅格（可编辑性白丢） |
| 纯色 | 一个满幅 `<rect>` | — |

> **为什么写死这条**：一次真实会话（`officeclaw_2a194923a3d6cfc84deb04d7`）的源图底色是模糊城市街景照片，
> 模型按当时的规则既不能抽背景、也没意识到渐变可用，于是用 **30 条全宽横带**近似——把源图**左右向**的
> 渐变整个抹平（源图 x=8 是 `#53575B` 冷灰、x=W-8 是 `#C34F47` 亮红，取行均值后变成上下渐变的暖褐，
> 左缘色相相反）。实测渲染图与源图全图 MAE 18.6/255；改用背景层后**纯背景区域 MAE 12.4 → 0.2**。

### 背景层

```bash
# ① 抽满幅资产（区域必须等于整幅源图，否则 crop-failed）
#    源图是**成品页截图**（文字/色块已画进像素）时，对每处要重画的内容各加一次 --erase-region
python3 {skill_root}/pptx-craft/image2pptx/source-assets/scripts/crop_source_asset.py \
  --source {source_image_path} --output-dir {output_dir} \
  --region 0,0,{source_width},{source_height} --kind background-layer \
  --erase-region 52,220,229,51 --erase-region 55,330,885,118 \
  --description "源图底色：<一句话>（已抹掉本页要重画的内容）" --vision-source vqa

# ② 预检命令不变（不需要额外开关：放行条件是声明 + 登记 kind + 满幅 + 压底 + 单张 + 上方有内容
#    + 底图无碰撞 + 每个绘制元素声明了源图占位矩形）
python3 {skill_root}/pptx-craft/image2pptx/source-assets/scripts/preflight_svg.py \
  {output_dir}/output-{i}.svg --expect-canvas {batch_width}x{batch_height} --strict
```

```xml
<!-- ③ SVG 里它必须是第一个绘制元素 -->
<image x="0" y="0" width="{batch_width}" height="{batch_height}"
       data-pptx-role="background" href="source_assets/images/img-001.png"/>

<!-- ④ 其余每个绘制元素都要声明它在源图里的占位矩形（不是 SVG 坐标），供底图碰撞门禁判定 -->
<text x="54" y="1105" font-size="42" fill="#FFFFFF" data-pptx-source-bbox="50,1060,892,52">…</text>
```

六个放行条件（`svg_background.py`，任一不满足即 ERROR，逐条对应 finding code）：

| 条件 | code |
| --- | --- |
| 声明了 `data-pptx-role="background"`，且登记 `provenance.kind="background-layer"` | `background-layer-not-registered` |
| 满幅覆盖画布 | `background-layer-not-full-bleed` |
| 在页面所有 `<text>` / `<image>` 之前 | `background-layer-not-bottom` |
| 之上至少有一个矢量元素 | `background-layer-without-content` |
| 一页最多一个 | `multiple-background-layers` |
| 未声明的满幅栅格仍拒绝 | `full-canvas-image` |

#### 成品页：底图必须先「去字」

源图是一张**渲染完成的页**时（幻灯片截图基本都是），底图里已经烘死了本页要矢量重建的全部内容。
垫底 + 重画 = **每个字两遍**；更严重的是底图那份删不掉——用户改一个字，旧字仍在，**交付物事实上
不可编辑**。实测事故（会话 `20261023153651`）：副标题双影在原生 1400×778 渲染尺度下肉眼可辨，
而 VQA 复核给的结论是「无重叠、无重影」。所以判定不能靠 VQA，`svg_baked_content.py` 直接量像素：

| 检查 | 触发 | code |
| --- | --- | --- |
| 每个绘制元素都声明源图占位矩形 | 缺 `data-pptx-source-bbox` | `missing-source-bbox` |
| 矩形合法且落在资产内 | 值非法 / 越界 | `source-bbox-invalid` / `source-bbox-out-of-canvas` |
| **底图碰撞** | 该矩形内与元素填充同色的像素占比 ≥12% 且高出四周基线 ≥10% | `baked-content-collision` |
| 抹除没生效 | 已在 `provenance.erasedRegions` 里却仍有同色内容 | `erase-incomplete` |
| 抹了多余的地方 | 该处本无同色内容 | ℹ️ `erase-unnecessary` |
| 这一处没测 | 元素用渐变/pattern/`currentColor` 填充，无法按纯色比对 | ℹ️ `baked-content-unmeasurable`（**不算通过**，交付前人工核对） |

元素的**颜色与「是否绘制」按转换器的真实口径解析**：属性 / `style=""` / `<style>` 里的简单类与
标签规则 / 从父级 `<g fill=…>` 的继承；都没写时按转换器的 SVG 默认**黑色**填充。所以
**用 `<style>` 类选择器给色不会绕过门禁**；`fill="none" stroke="none"` 的元素确实不绘制，不要求
占位矩形；`defs` / `clipPath` / `mask` / `marker` / `symbol` / `pattern` / 渐变体内的元素不落在
画布上，不检查。

命中 `baked-content-collision` 时，finding 的 message 里直接给出该矩形，补 `--erase-region` 重抽即可。
底色**是照片但源图不是成品页**（底图上没有要重画的内容）时不需要抹除，门禁也不会拦。

交付时必须在交付总结的「图片策略」里写明本页用了背景层（页面上图片本身不可编辑）。

### 遮罩层（矢量渐变，不是半透明栅格）

压暗/加暖/给文字垫底的那一层必须写成矢量渐变：`<rect fill="url(#grad)">` 会转成原生
`<a:gradFill>`，`stop-opacity` 逐档落成 `<a:alpha>`；而 `<image>` 的
`opacity` / `style="opacity:…"` 会被转换器**静默丢弃**（预检判 `image-opacity-unsupported`）。

```xml
<defs>
  <linearGradient id="scrim" x1="0" y1="0" x2="0" y2="1">
    <stop offset="0" stop-color="#000000" stop-opacity="0.1"/>
    <stop offset="1" stop-color="#000000" stop-opacity="0.62"/>
  </linearGradient>
</defs>
<rect x="0" y="0" width="{batch_width}" height="{batch_height}" fill="url(#scrim)"/>
```

门禁（`svg_gradient.py`）：渐变三个标签（`linearGradient` / `radialGradient` / `stop`）的
上游 `unsupported-element` WARNING 在本路由**撤回**；色标 <2 档判 `gradient-too-few-stops`；
`<stop>` 缺 `offset`/`stop-color` 判 `gradient-stop-offset-invalid` / `gradient-stop-color-missing`；
`fill`/`stroke` 的 `url(#id)` 指不到定义判 `unresolved-paint-reference`（转换器会静默写成
`<a:noFill/>`、图形消失，而退出码仍是 0）；渐变用 `xlink:href` 继承判 `gradient-inheritance-unsupported`。
完整口径与失败处理见 [source-assets](../../image2pptx/source-assets/SKILL.md) §背景层与遮罩层。

### 字体（跨平台兜底链）

制作与渲染复核在 macOS 上跑，用户多半在 Windows/Office 或 WPS 里打开，所以每个 `<text>` 的
`font-family` **不能只写一个具体字体族**——目标机缺它就会静默回退，字宽与基线随之漂移，
轻则与底图里烘死的内容错位、重则溢出卡片：

```xml
<text font-family="Microsoft YaHei, PingFang SC, Hiragino Sans GB, Noto Sans CJK SC, sans-serif" …>
```

只写一个族时预检报 `font-family-needs-fallback`（WARNING，`--strict` 下失败）；用通用族
（`sans-serif` 等）单值放行。交付总结的「字体」字段必须写明**目标平台**与所用兜底链，
不能只写「未嵌入字体」——实测事故里交付总结自己写了「跨平台可能出现字体替代导致的细微度量
差异」，把风险写出来了却没处理。

## 执行者与派发（每图一个子代理）

本路由的执行角色是 **`image-to-svg-executor`**（`task_tool` 的 `subagent_type: general-purpose`），**一张源图一个**，负责该图「识图 → SVG → 预检 → 转换 → 图表注入 → 渲染复核」全链路，只产文件。

**角色边界（硬约束）**：

| 角色 | 做 | 不做 |
| --- | --- | --- |
| Main Agent | 前置门禁（多模态检测、数量上限、合并询问、**执行者可用性探测**）、建 `{output_dir}`、统一分配每图 SVG/PPTX/trace/spec/render 路径、派发、校验文件本身、命名、组页、交付 | **不得自己写 SVG、不得替执行者识图或改其产物**（与 HTML 分支「主控不得自行生成初版」同性质）；**唯一例外**是 §子代理不可见时的降级 明确授权的自执行——此时用同一份逐图模板、同一套验收，并申报降级 |
| image-to-svg-executor | 按下列入参与模板完成该图全链路，回执结构化结果 | 不得决定路径/文件名、不得访问其他图片的中间产物、不得改模块源码、不得提交 git |

**派发方式**：当轮**一次性连续派发全部图片**（≤5），派发期间禁止等待；不补位；全部返回后由 Main Agent 逐图校验产物文件（执行者的完成状态或文字回报不作为成功依据）。

### 逐图任务模板

派发时把下面的模板按下表填入**该图自己的值**后原样下发（不要让执行者自己找路径、自己猜尺寸）：

| 占位符 | 取值 |
| --- | --- |
| `{i}` | 该图序号（1..N） |
| `{source_image_path}` / `{source_width}` x `{source_height}` | 该图绝对路径与**真实像素尺寸**（像素测量得出，不是估算） |
| `{batch_width}` x `{batch_height}` / `{batch_scale}` | **批次画布**与等比系数：合并模式下由 Main Agent 按 §多图输入与合并策略 §批次画布 统一下发（`{batch_scale}` = `min(batch_width/source_width, batch_height/source_height)`，保留 4 位小数），各页必须一致；单图 / 分别生成模式下 `{batch_width}x{batch_height}` 就是该图自身尺寸、`{batch_scale}` = `1.0000` |
| `{output_dir}` | 本会话输出目录 |
| `{user_edit_instructions}` | 用户对这一张图的修改指令；无则写「无」 |

`{skill_root}` 是本技能已在 SKILL.md 定义的全局变量（`office-claw-skills` 根），模板内沿用，不属于逐图取值。

```text
你是 image-to-svg-executor，只负责**这一张**源图的转换链路，产出文件，不与其他图片共享任何中间产物。

【输入】（Main Agent 已填好，逐字使用）
- 序号：{i}
- 源图绝对路径：{source_image_path}
- 源图真实像素尺寸：{source_width} x {source_height}
- 批次画布：{batch_width} x {batch_height}｜等比系数：{batch_scale}
- 输出 SVG：{output_dir}/output-{i}.svg
- 输出 chart spec：{output_dir}/output-{i}.chart.json（图中无图表时不产出）
- 输出 PPTX：{output_dir}/output-{i}.pptx
- 转换回执：{output_dir}/output-{i}.pptx.trace.json
- 渲染复核图：{output_dir}/render/output-{i}.svg.png、{output_dir}/render/output-{i}.pptx.png
- 用户对这一张图的修改指令：{user_edit_instructions}
- 文件名与交付形态由 Main Agent 决定：你不要命名、不要重命名交付文件，也不要做组页（组页由 Main Agent 负责）

【必读文档】（用 read_file 读绝对路径，不要用 skill_tool 加载）
- {skill_root}/pptx-craft/image2pptx/image-to-editable-svg/SKILL.md（作者方法与校验）
- {skill_root}/pptx-craft/image2pptx/svg2pptx/SKILL.md（转换与结构验收）
- {skill_root}/pptx-craft/image2pptx/source-assets/SKILL.md（源图资产抽取与本路由预检）
- {skill_root}/pptx-craft/image2pptx/chart-native/SKILL.md（图中含图表时）

【画布约定】
`<svg width="{batch_width}" height="{batch_height}" viewBox="0 0 {batch_width} {batch_height}">`，**画布必须逐字等于批次画布**（预检用 `--expect-canvas` 断言，不符即失败）。
- 单图 / 分别生成（批次画布 == 该图尺寸，`{batch_scale}` = 1.0000）：测量坐标可直接落笔。
- 合并为一个 PPT（批次画布由 Main Agent 下发）：把每个测量坐标**统一乘 `{batch_scale}`**，再按 `tx=({batch_width}-{source_width}*{batch_scale})/2`、`ty=({batch_height}-{source_height}*{batch_scale})/2` 平移居中后落笔；x 与 y **必须用同一个系数**（按宽、高各自缩放＝把原图拉变形，禁止）；**不乘系数直接落笔会在页面上留出一条白边，同样禁止**。居中贴合产生的对称留白可以接受，非对称或超出贴合矩形的留白不允许。
先铺满画布的背景矩形（背景矩形必须覆盖整张批次画布），颜色用测量值确认。**底色是照片时不要用矩形近似**：按 §背景层与遮罩层 抽 `--kind background-layer` 并把 `<image data-pptx-role="background">` 放在**所有** `<text>` / `<image>` 之前（它同时替代这里的背景矩形）；半透明叠层用矢量渐变 `<rect fill="url(#grad)">` + `stop-opacity`，不要用带 `opacity` 的 `<image>`。**背景层页面上每个绘制元素都要写 `data-pptx-source-bbox="x,y,w,h"`（该元素在**源图**里的占位矩形，不是 SVG 坐标）**，预检用它做底图碰撞判定。字体统一给跨平台兜底链：`font-family="Microsoft YaHei, PingFang SC, Hiragino Sans GB, Noto Sans CJK SC, sans-serif"`。

【方法与预算】（硬约束）
1. 先测量再作画：用**自带探针** `{skill_root}/pptx-craft/image2pptx/svg2pptx/.venv/bin/python {skill_root}/pptx-craft/image2pptx/source-assets/scripts/probe_image.py --source {source_image_path}` 读整体（尺寸 / 四角与中心色 / 近似主色 / 逐行逐列亮度剖面 + 区块边界候选），再用 `--rows y1,y2 --cols x1,x2`（需要精确色值时加 `--points x,y`）定点补测，**最多 2 轮**（一轮整体、一轮定点补测）。这两轮**不要**改用 `visual_question_answering`，也**不要**现场手写 PIL 脚本；平台 `image_ocr` 只做文字识别时不承担测量。（探针需要 Pillow：用上面这个转换器解释器，或先跑 `source-assets/scripts/check_python_deps.py` 选定的解释器。）
2. 定性判断用 `visual_question_answering`，**每次都必须显式传 `include_ocr:false`**，**最多 2 次**。
3. 识图总轮次 ≤4、工具调用总数 ≤29；达到上限即按已有信息落笔，禁止换措辞反复追问。
4. **禁止**用像素扫描**生成**几何（描摹轮廓、把整图或裁块当底图整幅贴回）。测量 ≠ 描摹；整图只作测量参照。
5. **底色判定（先于作画）**：源图底色是**照片** → 抽**满幅**背景层：`crop_source_asset.py --source {source_image_path} --output-dir {output_dir} --region 0,0,{source_width},{source_height} --kind background-layer --description "<用途>" --vision-source vqa`；SVG 里以 `<image data-pptx-role="background">` 作第一个绘制元素（见路由 §背景层与遮罩层）。**源图是成品页截图（文字/色块已经画进像素）时，对每处要重画的内容各加一次 `--erase-region x,y,w,h`（源图像素），把底图里烘死的那份抹掉**——不抹就是每个字两遍，而且底层那份删不掉（用户改字时旧字仍在）。底色是**纯渐变** → 两条矢量渐变矩形，不抽资产；**纯色** → 一个满幅 `<rect>`。**禁止用几十条纯色横带近似照片底色。**
6. 源图里**本身就是一张图**的区域（自带标题栏/页脚/水印、内部另有层级与流向）：用
   `python3 {skill_root}/pptx-craft/image2pptx/source-assets/scripts/crop_source_asset.py --source {source_image_path} --output-dir {output_dir} --region x,y,w,h --description "<用途>" --vision-source vqa`
   裁成登记资产（**1:1，不放大**），在 SVG 里用 `<image>` 放回原矩形，其余部分照旧语义矢量重建。**不得手写 `source_image_assets.json` 或 `.watermark-skip.json`**。
7. 图中含图表时：顺带产出锚点标注与 `output-{i}.chart.json`，数值按「图上数据标签逐字 → 轴刻度 + 像素反推」，取不到就**不产出 spec**（该图按形状交付），**禁止编数**。
8. 作者细节遵循 image-to-editable-svg（marker/elbow polyline/文本显式排版）；**不要修改** `image-to-editable-svg` 与 `svg2pptx` 两个上游目录。

【你必须按顺序跑完的 6 步】
1. 产出 `output-{i}.svg`（含图表时同时产出 `output-{i}.chart.json`）。
2. 预检：`python3 {skill_root}/pptx-craft/image2pptx/source-assets/scripts/preflight_svg.py {output_dir}/output-{i}.svg --expect-canvas {batch_width}x{batch_height} --strict`，退出码必须为 0；非 0 就修（`canvas-mismatch` 说明画布不等于批次画布，按上面【画布约定】重算坐标），修不动如实回执。
3. 转换：用 svg2pptx 模块的解释器（`{skill_root}/pptx-craft/image2pptx/svg2pptx/.venv/bin/python`；Windows 为 `.../Scripts/python.exe`；无本地 venv 时用该模块 `check_python_deps.py` 自检通过的解释器）跑 `{skill_root}/pptx-craft/image2pptx/svg2pptx/scripts/svg_to_editable_pptx.py {output_dir}/output-{i}.svg -o {output_dir}/output-{i}.pptx`，要求 `skipped 0`；转换后核对 `ppt/media/*` **去重部件数** == 该 SVG 里**去重 `<image>` href 数**（同一资产被引用两次时转换器按内容哈希去重，用「条目数 == `<image>` 数」会误判失败）。
4. 图表注入（有 spec 时）：先 G1′ `{skill_root}/pptx-craft/image2pptx/chart-native/scripts/validate_chart_spec.py --svg … --spec …`，通过后 G3′ `{skill_root}/pptx-craft/image2pptx/chart-native/scripts/inject_native_charts.py --pptx … --svg … --spec …`；G1′ 非 0 且修不好就撤掉该图标注与 spec 条目，按形状交付。
5. 渲染复核：**SVG 与 `output-{i}.pptx` 都要渲染**，且**统一走钉死的 `render_preview.py`**——SVG 渲染图只证明作画，PPTX 渲染图才证明交付物：
   ```bash
   # SVG：Playwright chromium，断言 PNG 尺寸逐像素等于画布（qlmanage 会出正方形，禁止用于 SVG）
   python3 {skill_root}/pptx-craft/image2pptx/source-assets/scripts/render_preview.py \
     --svg {output_dir}/output-{i}.svg --output {output_dir}/render/output-{i}.svg.png
   # PPTX：qlmanage，断言宽高比等于 ppt/presentation.xml 的 sldSz
   python3 {skill_root}/pptx-craft/image2pptx/source-assets/scripts/render_preview.py \
     --pptx {output_dir}/output-{i}.pptx --output {output_dir}/render/output-{i}.pptx.png
   ```
   两条命令的退出码必须为 0（`svg-render-size-mismatch` / `pptx-render-aspect-mismatch` 都说明那张图不能作为复核依据）；渲染器确实不可用时如实回执「PPTX 渲染不可用」，**不得用 SVG 渲染图顶替**。用 `visual_question_answering`（显式 `include_ocr:false`）核查：**满幅**（背景铺满整页，不得出现整条白边）、文字溢出/**重影**/缺字/乱码、元素缺失、内嵌图区域是否与原图逐像素一致；有问题回 SVG 修复并重跑第 2–5 步。**VQA 说「无重影」不能替代底图碰撞门禁**——实测事故里 VQA 对肉眼可见的双影给了「无重叠、无重影」。
6. 回执（结构化，不要贴大段 SVG）：序号 {i} ｜ 该图可读主标题或一句主题概括 ｜ SVG / PPTX / trace 绝对路径 ｜ 预检退出码 ｜ `skipped` 数 ｜ `ppt/media` 去重数 ｜ 是否用了背景层及其 `--erase-region` 覆盖情况 ｜ 图表注入结果 ｜ 渲染复核结论与未通过项 ｜ 未能达到的精度分档。

【立即回执的情况】
- 若你没有 `visual_question_answering` 或任何像素测量能力：立刻回执 `subagent-lacks-vision` 并停止，**不要凭空编造图内容**（Main Agent 会改为主代理自己处理）。
- 若源图路径不可读或尺寸与给定值不符：立刻回执 `source-mismatch` 并停止。
```

**回执字段的用途**：序号与一句话概括供 Main Agent 按 §输出文件命名 归纳文件名；其余字段供产物校验与报告，不进交付面。

## 并发与批量执行

多图转换按**图片粒度并发**，每张图片独立走完“识图 → SVG → 预检 → 转换 → 复核”链路。

| 规则 | 说明 |
| --- | --- |
| 执行者 | 每张图片一个独立执行单元 `image-to-svg-executor`（`task_tool` + `subagent_type: general-purpose`），入参与逐图任务模板见 §执行者与派发 |
| 并发粒度 | 每张图片一个独立执行单元；各图片之间不共享中间产物 |
| 并发上限 | 同时进行的图片转换**不超过 5 个**（与单次任务上限一致） |
| 派发方式 | 用 `task_tool` 在并发上限内**一次性连续派发**当轮全部图片，派发期间禁止等待，不因等待某张图片完成而阻塞其余图片 |
| 子代理不可见时 | 先按 §前置门禁 ④ 用 `tools_search` 加载 `task_tool`；仍不可用则按 §子代理不可见时的降级 顺序执行并**申报降级**，禁止静默串行 |
| 单图墙钟上限 | **单张图片**从派发到返回不超过 **6 分钟**；超过即按该图失败处理，进 `retry_queue`，不得继续无限等待。**本阀门只在派发模式成立**（自执行模式无计时主体，见 §子代理不可见时的降级） |
| 路径管理 | 由 Main Agent 统一分配每张图片的 SVG、PPTX 与 trace 路径，执行者不得自行决定 |
| 产物校验 | Main Agent 检查文件本身，执行者的完成状态或文字回报不作为成功依据 |

> **并发上限**：单张图片转换包含多次识别、预检与渲染复核，资源开销显著高于单页构图任务，无上限并发会导致宿主资源耗尽与批量失败。本路由内的并发上限以 5 为准；连续派发、禁止等待、产物校验与重试轮次规则照常适用。

**长尾与墙钟**：本路由**不补位**，整轮墙钟由**最慢的那张图**决定，与并发数无关。因此单图墙钟上限是本路由的关键阀门：任一张图超过 6 分钟即判定失败并释放等待，避免个别图片把整轮拖到不可接受的时长。重试同样受该上限约束，且只重试 1 次。若某图超时失败，按下方**失败隔离**与**合并模式下的部分失败**处理，如实报告而不得静默缺页。

### 子代理不可见时的降级

**触发条件**：§前置门禁 ④ 判定 `subagent_available:false`（平台不提供 `task_tool`、`tools_search` 加载失败，或平台拒绝创建任务且重试后仍失败）。

**为什么必须显式处理**：`task_tool` 在精简运行档（如 `flash`）里可能是 **deferred 工具**——它仍在注册表里，但**不在模型可见的工具表中**，只能经 `tools_search` → `invoke_tool` 触达。因此「我在工具表里没看到子代理」**不构成**无子代理的结论，必须按 ④ 探测；反之，探测确认不可用后也不得硬等派发器。

| 项 | 降级后行为 |
| --- | --- |
| 执行方式 | Main Agent 按 §执行者与派发 的**同一份逐图任务模板**逐图顺序执行，输入、输出、校验与重试规则不变（申报口径见 §⑤） |
| 并发上限 / 单图墙钟 | **不适用**——自执行模式没有派发器，也就没有可超时、可释放等待的独立执行单元；不得假装它们生效 |
| 失败隔离 | 退化为「某图失败不阻断其余」（下方 `失败隔离` 条仍适用），但没有 `retry_queue` 计时器；重试仍最多 1 次，且失败必须如实报告、不得静默缺页 |
| 自控预算 | 每图仍受 §识图预算 的工具调用与识图轮次上限约束；整轮不再有 6 分钟硬阀门，但预算耗尽后必须按 §预算耗尽后的行为 收尾 |
| **申报（强制）** | 在**「生成开始前的正文首句」**明确说明：当前运行模式不提供子代理，`{N}` 张图改为顺序处理，单图 6 分钟墙钟不适用。自执行降级**没有派发动作**，本句必须落在**开始处理第一张图之前**的那次正文里；**禁止静默串行，也禁止用 post-message 单独发这条申报** |
| 交付留痕 | 在交付总结的 `**⚠️ 重点提醒**` 或 `⏭️ 未处理内容` 里记录本次为顺序执行降级（骨架既有字段，见 [交付总结](../delivery-summary.md)）；顺序执行**不构成失败**，但必须可见 |

> 反向约束：`subagent_available:true` 时**必须派发**，不得因「自己写更省事」「怕子代理写不好」而退回自执行；这是 §原则 2「优先用子代理隔离长任务」在本路由的具体落地。

**失败隔离**：某张图片失败**不阻断**其余图片。失败图片按 `retry_queue` 重试 1 次；仍失败则该页/该文件标记为未通过并如实报告，其余图片正常交付。

**合并模式下的部分失败**：合并输出时若个别图片最终失败，**不得**静默缺页交付。须报告失败页并在得到用户确认后再交付（用户可选择移除该页、替换图片或等待修复）。

**图表原生注入的失败口径**：某图 G1′ 报错且修不好、或 G3′ 退出 `1`/`2`/`3` 时，该图按**形状产物**交付（图形仍在，只是不能编辑数据），报告写明该图未转原生及原因；不得为了转原生而丢图，也不得把未通过校验的 spec 硬注入。已注入的图不受影响。

## 识图预算

单张图片的识图开销是本路由的主要成本，也是最容易失控的环节（历史上曾出现单图十余轮、整轮被拖长数倍的情况）。下列预算是**硬约束**，执行者与 Main Agent 都不得超发：

| 项 | 上限 | 说明 |
| --- | --- | --- |
| 像素测量轮次 | 2 轮/图 | 一轮整体探测取主要区块坐标与配色，一轮针对未定项定点补测 |
| 定性 VQA 轮次 | 2 次/图 | 仅用于判断"是什么、大致在哪、阅读顺序"，不用于取精确数值 |
| 单图识图总轮次 | **4 轮/图** | 以上两类合计；达到上限即按已有信息落笔 |
| 单图工具调用总数 | 29 次 | 含校验与修复（较原 25 次多预留 4 次：裁源图资产、写 chart spec、跑 G1′ 预检、转换后核 `ppt/media` 条目数）；超出即按当前产物收尾并交由 Main Agent 判定 |

**禁止的模式**：同一问题换措辞反复追问、用像素坐标与归一化分数来回切换口径试探、对已确认的结论重复验证。这些行为不增加精度，只消耗预算。

**精度与工具的对应**：需要数值（坐标、尺寸、色值）时用 `source-assets/scripts/probe_image.py`（`--rows/--cols` 给扫描线色带的真实像素区间，`--points` 给精确 hex，整体模式给区块边界候选）；`visual_question_answering` 只用于定性判断。该工具的"approximate pixel regions"是对不确定画布的估算，与源图真实尺寸经常不一致，**不得**作为最终坐标来源。探针的 `PALETTE_APPROX` 是缩略图量化结果，只用于判断色调，**不得**当精确色值。

**预算耗尽后的行为**：按现有证据完成 SVG，交给 `source-assets/scripts/preflight_svg.py --expect-canvas {batch_width}x{batch_height} --strict` 与渲染复核兜底；报告中对未能达到的精度分档如实说明。宁可交付一张标注清楚的近似稿，也不得无限追问。**预算不是放弃源图内容的理由**：本身就是一张图的区域按 §源图资产回插 回插、照片底色按 §背景层与遮罩层 抽背景层，比继续重画更省预算也更像原图（底色那一块尤其如此——它恰好是「重画等于再画一遍」的极端例子）。

## 编排流程

1. **准备**：先读取上表各模块 SKILL.md 与 SVG 作者契约，收到读取结果后再执行后续步骤，禁止与识图调用并行。随后按 §前置门禁 完成 **① 多模态能力检测**与 **④ 执行者可用性探测**：① 未通过即停止并提示；④ 不可用则记 `subagent_available:false`（不阻断流程，改走 §子代理不可见时的降级）。确认完整原图本地路径、用户修改指令、用户显式指定的文件名（若有）和输出目录；缺省目录使用本技能 CLI 的 `generate-timestamp-dir` 在调用方 workspace 下创建。**为每张图片分配好 SVG / PPTX / chart spec / trace / render 的绝对路径**（派发时逐图下发，执行者不得自行决定）。运行各模块的 `scripts/check_python_deps.py`（含 [source-assets](../../image2pptx/source-assets/SKILL.md) 的 Pillow 自检），失败按其指引报告。
2. **图片清点与询问**：清点收到的图片数量，执行 §数量上限 与 §合并询问 规定的检查与询问；**所有询问在识图之前完成**，收到用户答复后才继续。
3. **图片 → SVG（派发每图执行者）**：按 §执行者与派发 为**每张图片各派发一个 `image-to-svg-executor`**，把它自己的源图路径/真实像素尺寸/输出路径/用户修改指令填入逐图任务模板后一次性连续派发（并发上限见 §并发与批量执行）；`subagent_available:false` 时按 §子代理不可见时的降级 用**同一份模板**自己顺序执行。执行者按 image-to-editable-svg 的完整 Workflow 完成该图；图片理解使用主模型实际的多模态视觉能力；主模型不能看图时使用整图 VQA。**像素测量 / 栅格资产 / 像素描摹三者必须区分对待**：本仓自带的 `source-assets/scripts/probe_image.py`（整体剖面 + `--rows/--cols` 扫描线 + `--points` 精确取色）是**允许且推荐**的测量仪器，用于读取真实坐标与配色；**底色是照片时按 §背景层与遮罩层 抽 `--kind background-layer` 的满幅资产**（源图是成品页截图时对每处要重画的内容加 `--erase-region` 抹掉底图那份，其余内容照旧矢量重建，每个绘制元素再声明 `data-pptx-source-bbox`），源图里本身就是一张图的区域按 §源图资产回插 裁成登记资产用 `<image>` 放回原矩形；被禁止的是用像素扫描**生成**几何（描摹轮廓、把整图或裁块当底图整幅贴回）。**整图只作测量参照，不作为底图**（用户显式要求保真快照时见 §保真快照模式）。识图轮次上限见 §识图预算。**图中含图表时**：顺带按 §图表原生转出 产出锚点标注与 `output-{i}.chart.json`；数值按「数据标签逐字 → 轴刻度+像素反推」取值，取不到就**不产出 spec**（该图按形状交付）。**源图里含内嵌位图时**：按 §源图资产回插 先裁资产再作画，不要把内嵌图的内部结构当成矢量重画对象。
4. **用户修改**：有修改指令就在 SVG 层应用；否则按原图还原。SVG 的作者方法、校验、渲染和修复遵循 image-to-editable-svg，不在本路由另建生成脚本或数据格式。
5. **SVG → PPTX（含图表原生注入）**：三步，顺序不可颠倒：
   - **5a 转换**：SVG 通过**本路由预检**与视觉复核后，按 svg2pptx 的命令转换及验收。本路由的预检命令统一为 `python3 {skill_root}/pptx-craft/image2pptx/source-assets/scripts/preflight_svg.py {svg} --expect-canvas {batch_width}x{batch_height} --strict`——它内部调用上游 `validate_pptx_svg.py` 的全部检查，并接管 `<image>` 策略（局部已登记资产与已声明的背景层放行、未声明的整图垫底仍拒绝）与遮罩层渐变门禁。优先使用 `image2pptx/svg2pptx/.venv` 内的兼容 Python；无本地 venv 时使用环境自检通过的解释器。失败按该技能处理，保持原生可编辑交付。转换先写入内部路径：每页各自生成 `{output_dir}/output-{i}.pptx`（合并模式的最终 `{output_dir}/output.pptx` 由 5c 组页产生，不是由单页转换产生），执行者随回执回传该图**可读主标题或一句主题概括**（供命名用，不是交付物）。转换后核对 `ppt/media/*` **去重部件数** == 该图 SVG 里**去重 `<image>` href 数**，漏打包即按失败处理。
   - **5b 图表注入**：该图有 spec 时，先跑 G1′（`chart-native/scripts/validate_chart_spec.py --svg … --spec …`），通过后再跑 G3′（`chart-native/scripts/inject_native_charts.py --pptx … --svg … --spec …`）。**两图之间彼此独立、在组页之前按图各自执行**。G1′ 非 0 且修不好 → 撤掉该图标注与 spec 条目；G3′ 退出 `1`/`2` → 保留注入前产物；退出 `3` → 该图未转原生但产物可用。任何分支都不得丢掉该图的图形。注入成功与否以 `output-{i}.pptx` 里的 `ppt/charts/*` 数为准（§图表原生转出 §门禁清单）。
   - **5c 组页**（仅合并模式）：**先断言画布，再合并已注入的单页 PPTX**。
     1. 画布断言：`python3 {skill_root}/pptx-craft/image2pptx/source-assets/scripts/preflight_svg.py {output_dir}/output-1.svg {output_dir}/output-2.svg … --expect-canvas {batch_width}x{batch_height} --strict`——各页画布必须逐页相同（退出码必须为 `0`，`canvas-inconsistent` / `canvas-mismatch` 即回到 5a 重画）。**不得**为了让尺寸对上而在组页前临时缩放、拉伸形状或补白块。
     2. 合并：`python3 {skill_root}/pptx-craft/image2pptx/source-assets/scripts/merge_pptx_slides.py -o {output_dir}/output.pptx {output_dir}/output-1.pptx {output_dir}/output-2.pptx …`（按页序传参，首份作基底）。脚本会断言各页 `sldSz` 一致、并在写出前核对「页数 == 输入合计」与「chart / embedding 数不减少」，任一不满足即失败且不写盘。
     **不要把 SVG 重新整批转换当作组页**：注入进去的原生图表只存在于单页 PPTX 里，重新转换 SVG 会退回形状版（这是「`charts: []` 却照旧交付」的直接成因）。
6. **命名与交付**：Main Agent 按 §输出文件命名 算出最终名称——单图与合并模式为 `{pptx_name}`，分别生成为每张图各自的 `{pptx_name_i}`——先**逐图校验产物文件本身**（SVG 与 PPTX 存在、预检退出码 0、`skipped 0`、`ppt/media` 去重部件数 == 该图 `<image>` 去重 href 数；执行者的回执或完成状态不作为成功依据），再把内部路径重命名为最终路径（重名追加 `-2`，不得覆盖已交付 PPTX），并对最终路径完成各模块规定的验收与渲染复核后交付该文件。**本次若为顺序执行降级，按 §子代理不可见时的降级 在交付总结留痕。** 中间 SVG、trace、渲染图与源图资产是内部校验产物，**不进交付清单、不上屏、不登记为文件卡片**，见 §交付产物口径。复核发现缺字、乱码、溢出、元素缺失或内嵌图区域与原图不一致时，按 image-to-editable-svg（必要时回 [source-assets](../../image2pptx/source-assets/SKILL.md) 重裁资产）修复 SVG（字体使用已确认安装的 CJK 字体），重跑预检、转换和渲染复核，通过后再交付；不得用 XML 文字命中或 `skipped 0` 替代视觉验收。无法完成修复、渲染或视觉复核时如实报告未通过，不标记验收完成。

   **6a 最终渲染复核必须落在最终 PPTX 上**：`output-{i}.svg.png` 只证明作画正确，**不能**作为最终验收。渲染入口统一走 `render_preview.py`：`python3 {skill_root}/pptx-craft/image2pptx/source-assets/scripts/render_preview.py --pptx {final}.pptx --output {output_dir}/render/{final}.pptx.png`（qlmanage；宽高比不等于 `sldSz` 即失败）→ 有 LibreOffice 时 `soffice --headless --convert-to pdf` 再逐页转图 → 两者都不可用时**如实报告「PPTX 视觉复核未完成」**，不得用 SVG 渲染图顶替，也不得声称视觉验收已通过。

   **6b 交付前的确定性断言**（逐条核对，任一不满足即修或如实报告未通过）：

   | 断言 | 口径 |
   | --- | --- |
   | 页数 == `{N}` | `ppt/slides/slide*.xml` 计数（合并模式 `{N}` 页、分别生成 1 页） |
   | 画布满幅 | 逐页渲染图里幻灯片底色/背景**铺满整页**；出现整条白边（如右侧 17.4%、底部 17.6%）＝ 5c 画布未统一，**失败**（这不是「比例不同」的合理留白；等比贴合只允许居中对称留白） |
   | 图表原生 | 有 spec 的图：`ppt/charts/chart*.xml` 数 == 成功注入数，`ppt/embeddings/*.xlsx` 数与之相等；`charts: []` 而图上有图表 ＝ 失败（见 §图表原生转出 §门禁清单） |
   | 形状未丢 | trace `skipped == 0`；`ppt/media/*` 去重部件数 == 全部页 `<image>` href 去重后的并集数（同一资产被多页/多次引用只算一份，别用 `<image>` 计数）。合并模式下 `merge_pptx_slides.py` 已自带该断言（`media-dedup-mismatch` / `duplicate-partname`），逐页合并写出的包若有重复部件名同样判失败 |
   | 背景层压底 | 用了背景层的页：`ppt/slides/slide*.xml` 里第一个图形元素是 `<p:pic>`（不是 `<p:sp>`），否则背景压住了内容 |
   | 底图无碰撞 | 用了背景层的页：预检无 `baked-content-collision` / `erase-incomplete` / `missing-source-bbox`——每个绘制元素都声明了 `data-pptx-source-bbox`，且该处底图内容已抹干净（**VQA 说「无重影」不算证据**）。出现 `baked-content-unmeasurable` 时该处**没有测过**，必须人工看一眼再交付，不得当作已通过 |
   | 字体可移植 | 每个 `<text>` 的 `font-family` 是跨平台兜底链或通用族（无 `font-family-needs-fallback`）；交付总结「字体」字段写明目标平台与兜底链 |
   | 渲染图可信 | 复核用的 SVG 渲染图尺寸**等于画布**、PPTX 渲染图宽高比**等于 `sldSz`**（由 `render_preview.py` 断言）；不是则那两张图不作为验收依据 |

### 交付产物口径

本路由的**唯一交付物是可编辑的 PPTX**，与图片张数和输出形态无关。中途生成的 SVG、转换 trace、渲染 PNG 只是本路由内部的校验与复核依据，用于自证质量，不是交给用户的成果。

**上屏清单按形态收敛为 PPTX**：

| 输出形态 | 上屏的交付物 | 数量 |
| --- | --- | --- |
| 单图 | `{pptx_name}.pptx` | 1 |
| 多图 · 合并为一个 PPT | `{pptx_name}.pptx`（`{N}` 页） | 1 |
| 多图 · 分别生成 | `{pptx_name_i}.pptx`（各图自身名称） | {N} |

其余产物一律不上屏：

| 产物 | 定位 | 是否交付 | 是否上屏 |
| --- | --- | --- | --- |
| `{pptx_name}.pptx` / `{pptx_name_i}.pptx` | 最终交付物，原生可编辑，名称按 §输出文件命名 | ✅ | ✅ |
| `output-{i}.svg`（或单图 `output.svg`） | 该页的转换输入，预检与复核用 | ❌ | ❌ |
| `output-{i}.pptx` | 该页的单页转换产物，也是图表注入的载体；合并模式的组页输入（`merge_pptx_slides.py` 按页序合并成 `output.pptx`） | ❌ | ❌ |
| `output-{i}.chart.json`（或单图 `output.chart.json`） | 该页的图表语义 sidecar（锚点 id → 类型/类目/系列/轴/配色），G1′ 与图表注入用 | ❌ | ❌ |
| `output-{i}.pptx.trace.json`（或单图 `output.pptx.trace.json`） | 该页的转换回执，结构验收用；命名随转换时的内部路径，不随交付名变化 | ❌ | ❌ |
| `render.png` / `output-{i}.svg.png` / `output-{i}.pptx.png` | 渲染复核用图（统一由 `render_preview.py` 产出并断言几何：SVG == 画布、PPTX 宽高比 == `sldSz`） | ❌ | ❌ |
| `source_assets/images/*`、`source_image_assets.json` | 源图资产与其登记表（§源图资产回插 的 `<image>` 引用目标） | ❌ | ❌ |
| `.watermark-skip.json` | 资产水印豁免清单（提取自用户图片的资产必须登记） | ❌ | ❌ |

**硬约束**：

- 交付消息中**只登记 PPTX**；文件卡片、附件、下载项都不得包含 SVG、trace 或渲染图——**逐张图片的中间产物同样不得上屏**，不能因为「每张图都有自己的 SVG」就顺势列出 {N} 份。
- 回插用的源图资产（`source_assets/images/*`）与登记表是**中间产物**：不得作为附件或文件卡片上屏，也不得在正文里罗列其路径；它们留在 `{output_dir}` 供复核与二次裁切。
- 合并模式下 `{N}` 张图只在磁盘上留 `{N}` 套中间产物，交付面只有 `{pptx_name}.pptx` 一份；分别生成模式下交付面只有各自的 `{pptx_name_i}.pptx`，**不是** 2{N} 份文件。
- 不得在正文里罗列中间产物的文件名或绝对路径，也不得写「文件位置」清单来交代它们；中间产物留在 `{output_dir}` 供排查即可。
- 交付名称必须是 §输出文件命名 的结果：用户显式指定时逐字采用（仅按字符规则清洗），未指定时按「用户输入 + 图片含义」归纳；交付总结的 `{文件名}` 与磁盘 basename 逐字一致，不得回落到 `output.pptx`（§名称来源优先级 第 5 行的兜底除外）。
- 中间产物**照常生成**，不要为了少输出文件而跳过预检、trace 或渲染复核——它们是本路由的质量证据，只是不进交付面。
- 交付消息的骨架与字段规则仍以 [交付总结](../delivery-summary.md) 为唯一权威；本路由不新增长篇总结或额外的产物清单。分别生成多个 PPTX 时，把多份 PPTX 合并写成 `{pptx_name_1}.pptx … {pptx_name_N}.pptx` 一行，不逐份展开，也不借机带出各自的中间产物。

### 汇总询问原则

本路由的**全部**用户交互（多模态能力缺失提示、数量超限、合并意图）都在 §准备 与 §图片清点与询问 阶段一次性收齐，识图开始后不再向用户追问，除非出现 §合并模式下的部分失败 所述情形。**唯一的单向告知**是**「生成开始前的正文首句」**的执行方式交代（§前置门禁 ④ 的探测结果 / §子代理不可见时的降级 申报）与交付总结中的复述——它是告知不是询问，不得借此追加问题、也不得因此暂停流程，**不得为此另发聊天消息**。

交付后如需修改 PPTX，回到本技能的 [Live 编辑路由](./edit-live-pptx.md)，遵循其保存要求。
