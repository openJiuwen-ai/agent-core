---
name: source-assets
description: Extract a region of the user-supplied source image (an embedded sub-image, panel, chart screenshot, or the photographic full-bleed background layer) into a registered, watermark-exempt asset, and preflight an image2pptx SVG with the repo's raster/background-layer/gradient-mask policy instead of the upstream blanket ban. Use in the 图片转可编辑PPT route whenever the source image contains a picture-inside-a-picture that vector redrawing would only flatten, or its background is a photo/gradient that cannot be redrawn as vectors.
---

# 源图资产抽取与路由预检（image2pptx 仓内模块）

> 本目录是 OfficeClaw 仓内新增（不是 ppt-master 上游副本）。`image2pptx/image-to-editable-svg`
> 与 `image2pptx/svg2pptx` 保持上游逐字节原样，**禁止改那两个目录**；本模块承载源图资产抽取
> 与本路由 SVG 预检的全部仓内适配（与 `chart-native` 同一定位）。

## 为什么需要它

图片转 PPT 的历史做法只有一条：把整张源图**全量矢量重画**。两个后果：

1. **源图里的图（内嵌位图）画不像、也画不起**——一张自带页眉页脚水印的内嵌信息图，重画等于
   再画一遍，还必须挤进 §识图预算（4 轮/图、6 分钟/图）。实测结果是「拍平重排」：包含关系、
   内部流向、层级全部丢失，且落笔阶段容易用先验覆盖源图数值。
2. **上游把栅格一刀切禁了**——`image-to-editable-svg` 的预检把 `<image>` 判 ERROR，而
   `svg2pptx` 明确支持 `<image href>` 并会打包资产（`ppt/media/*`）。两个兄弟技能互相矛盾，
   结果是唯一可用的栅格通道永远空着。

正确口径：**源图里本来就是一张图的那一块，裁出来当资产回插；其余部分继续矢量重建。**
本模块让这条口径可执行、可追溯、可验收。

## 产物

| 产物 | 定位 | 是否交付 |
| --- | --- | --- |
| `{output_dir}/source_assets/images/{asset_id}.{png,jpg}` | 1:1 裁切、不放大的资产文件 | ❌ 中间产物 |
| `{output_dir}/source_image_assets.json` | 资产登记表（`schemaVersion: pptx-craft-material-v1`，与文档素材分支同一 schema：`provenance` / `width` / `height` / `palette` / `tone` / `styleCategory` / `visionSource`） | ❌ 中间产物 |
| `{output_dir}/.watermark-skip.json` | 资产绝对路径清单，供 `image_watermark` hook 跳过水印 | ❌ 中间产物（仓库规则要求） |

`provenance.kind` 记录资产角色，并记录源图路径、源图尺寸、源图 sha256、裁切 `region`，
使「这块资产从源图哪里来」在交付后仍可复核：

| `provenance.kind` | 含义 | 区域约束 |
| --- | --- | --- |
| `image-region`（缺省） | 源图里**局部**内嵌的一张图 | 任意有界矩形 |
| `background-layer` | 源图**底色本身**是照片/渐变图时的满幅垫底层 | 必须 `0,0,<源图宽>,<源图高>` |

## 脚本

| 文件 | 作用 |
| --- | --- |
| `scripts/probe_image.py` | **测量仪器**（只读、不写文件）：整体剖面（尺寸 / 四角与中心色 / 近似主色 / 逐行逐列亮度剖面 + 区块边界候选）与 `--rows` / `--cols` 扫描线色带、`--points` 精确取色 |
| `scripts/crop_source_asset.py` | 裁图 + 登记 + 写水印豁免清单；`--kind` 选资产角色；`--erase-region` 抹掉底图里已烘死的内容；`--verify` 转发给下一个脚本 |
| `scripts/verify_assets.py` | 登记表 ↔ 磁盘 ↔ SVG 引用一致性自检（也可单独运行；含 `provenance.kind` 与 `erasedRegions` 校验） |
| `scripts/preflight_svg.py` | 本路由 SVG 预检：上游全部检查 + 栅格/**背景层**/资产登记策略 + **批次画布断言**（`--expect-canvas`、多 SVG 跨页一致性）+ 遮罩层渐变门禁 + **底图碰撞门禁** + 字体兜底链 |
| `scripts/svg_background.py` | 背景层策略（声明、登记 kind、满幅、压底、单张、上方须有矢量内容） |
| `scripts/svg_baked_content.py` | **底图碰撞门禁**：按 `data-pptx-source-bbox` 在底图里测「同色占比 vs 四周基线」，偏高即底图已烘死该处内容（成品页垫底 + 重画 = 双影）。元素颜色按属性 / `style` / `<style>` 类规则 / 父级继承解析（都没写按默认黑填充），非纯色填充报 `baked-content-unmeasurable` 而非静默放过 |
| `scripts/svg_gradient.py` | 遮罩层策略（渐变标签放行、stop 数与 offset/color、paint 引用可解析） |
| `scripts/svg_font.py` | 字体可移植性：`font-family` 必须给跨平台兜底链或通用族（单值具体字体会在目标机静默回退） |
| `scripts/svg_canvas.py` / `scripts/svg_common.py` | 批次画布断言与共用的 SVG 解析小工具 |
| `scripts/render_preview.py` | **钉死的渲染器**：SVG → Playwright chromium（断言 PNG 尺寸 == 画布，禁止 qlmanage）；PPTX → qlmanage（断言宽高比 == `sldSz`） |
| `scripts/merge_pptx_slides.py` | 组页：把已注入原生图表的单页 `output-{i}.pptx` 按页序合并成最终 PPTX（保留 chart / embedding，**媒体按内容去重**；写出前断言页数、部件数与「无重复部件名」） |
| `scripts/asset_registry.py` | 各脚本共用的常量、finding 形状、JSON 读写、登记表操作与 `erase_regions()` 抹除实现（不被用户直接调用） |
| `scripts/check_python_deps.py` | Pillow 解释器自检 |

### 1. 测量（先测量再作画）

`probe_image.py` 是「先测量再作画」的**测量仪器**：只读源图、只打印数字，不写任何文件、不生成几何。
需要数值（坐标、尺寸、精确色值）时用它，不要用 `visual_question_answering`（定性工具、不承担数值），
也不要现场手写一次性 PIL 脚本。

```bash
# 第一轮·整体：尺寸 / 四角与中心色 / 近似主色 / 逐行逐列亮度剖面 + 区块边界候选
../svg2pptx/.venv/bin/python scripts/probe_image.py --source /abs/path/to/source.png

# 第二轮·定点补测：扫描线色带（真实像素区间 + 每段均色），并取精确色值
../svg2pptx/.venv/bin/python scripts/probe_image.py --source /abs/path/to/source.png \
  --rows 40,200,1260 --cols 30,640,2500 --points 1261,720

# 结构化输出（同一份数据）
../svg2pptx/.venv/bin/python scripts/probe_image.py --source /abs/path/to/source.png --json
```

探针需要 Pillow：优先用 `../svg2pptx/.venv` 的解释器，缺失时先跑 `scripts/check_python_deps.py` 选定解释器。

- 无 `--rows` / `--cols` 时是整体模式；给了扫描线即切到定点模式，可两种混用（先跑一次整体即可）。
- `--buckets`（缺省 48）控制剖面粒度；`--edge-threshold`（缺省 6.0）是区块边界候选的亮度阶跃阈值；
  `--max-edges`（缺省 12）限制每轴报出的候选数，按阶跃强度排序。
- `--quant`（缺省 24）是扫描线色带的量化步长，`--min-run`（缺省 4）滤掉过短色带，
  `--max-runs`（缺省 40）截断并报出被隐藏条数。
- `PALETTE_APPROX` 是缩略图量化结果，只用于判断色调，**不得**当精确色值；精确色值用 `--points`
  或整体模式的 `CORNER` / `CENTER`。
- 探测轮次受路由 §识图预算 约束：**2 轮/图**（一轮整体、一轮定点补测）。

### 2. 抽取资产

```bash
# 局部内嵌图（缺省 image-region）
python3 scripts/crop_source_asset.py \
  --source /abs/path/to/source.png \
  --output-dir {output_dir} \
  --region 55,300,980,500 \
  --description "源图①面板内的产业链全景位图" \
  --vision-source vqa

# 满幅背景层（源图底色本身是照片/渐变图时；区域必须等于整幅源图）
python3 scripts/crop_source_asset.py \
  --source /abs/path/to/source.png \
  --output-dir {output_dir} \
  --region 0,0,{source_width},{source_height} --kind background-layer \
  --erase-region 52,220,229,51 --erase-region 55,330,885,118 \
  --erase-region 50,1060,892,52 --erase-region 49,1150,643,34 \
  --description "源图底色：快餐店照片（已抹掉本页要重画的标签/标题/副标题/页脚）" \
  --vision-source vqa
```

- `--region` 支持 `x,y,w,h` 与 `WxH+X+Y`；越界、零尺寸、源图不存在一律 ERROR。
- `--kind`：`image-region`（缺省）/ `background-layer`；后者区域不等于整幅源图即 ERROR
  （不满幅会在幻灯片上留下未覆盖的边条）。
- `--erase-region`（可重复，仅 `background-layer`）：把底图里**已经烘死、本页要矢量重建**的内容
  抹掉，坐标是**源图像素**。源图是**成品页截图**（文字/色块已经画进像素）时**必须**对每一处
  各传一次——不抹就会与矢量内容重影，而且底图那份删不掉（用户改字时旧字仍在，交付物实际上
  不可编辑）。实现是两侧/上下原始像素的线性插值：平滑照片区抹完基本看不出，高频纹理区会留
  柔和条带（被压在上面的矢量内容遮住大部分）。抹了哪些区域记进 `provenance.erasedRegions`。
- `--asset-id` 缺省按已登记的最大编号 +1 递增（`img-001`、`img-002`…）；同 id 重裁是**替换**，
  幂等，不产生重复条目。显式指定时**只能是文件名**（ASCII 字母/数字/下划线开头，可含 `.` `-` `_`）：
  带 `/` 或 `..` 一律 ERROR 且不写盘——id 直接参与拼 `source_assets/images/{id}.{png|jpg}`，
  越界的 id 会把资产写到资产目录甚至 `{output_dir}` 之外（`asset-path-out-of-scope` 是兜底断言）。
- 1:1 裁切，**不做任何缩放/放大**；需要更大显示尺寸时在 SVG 的 `width`/`height` 上表达。
- `--vision-source`：`pending`（缺省，待视觉理解回填）/ `native` / `vqa` / `error`。
- `--verify`：自检登记表 ↔ 磁盘 ↔ SVG 引用是否一致（资产文件缺失、尺寸漂移、未登记引用、
  未进 `.watermark-skip.json`、`provenance.kind` 非法、背景层 `region` 不满幅）。

### 3. 路由预检

```bash
# 单页（单图 / 分别生成模式，批次画布 = 该图真实像素尺寸）
python3 scripts/preflight_svg.py {output_dir}/output-1.svg \
  --expect-canvas {source_width}x{source_height} --strict

# 合并模式：一次传本批全部 SVG，断言各页画布逐页一致
python3 scripts/preflight_svg.py {output_dir}/output-1.svg {output_dir}/output-2.svg \
  --expect-canvas {batch_width}x{batch_height} --strict
```

先跑上游 `validate_pptx_svg.py` 的全部检查，再**接管** `<image>` 策略并追加资产登记校验，
最后做**批次画布门禁**。退出码 `0` 通过 / `1` 失败（`--strict` 时 WARNING 也算失败）；
`--json` 输出结构化 findings；多文件时每条 finding 的 message 带 `[文件名]` 前缀。

**批次画布门禁**（合并模式的确定性检查，口径见 [图片转可编辑 PPT](../../references/routes/image-to-pptx.md) §批次画布）：

| 检查 | 触发 | 判定 |
| --- | --- | --- |
| `--expect-canvas WxH` | 每页画布 != 给定批次画布（容差 1px） | ❌ `canvas-mismatch`（按 `s = min(W/w, H/h)` 等比贴合重画） |
| 多 SVG 跨页一致性 | 各页 `viewBox` 宽高不一致 | ❌ `canvas-inconsistent`（组页后会留整条白边，不是「比例不同」的合理留白） |
| 多 SVG 跨页一致性 | 各页画布逐页相同 | ℹ️ `canvas-ok` |
| 画布宽高 | 非正数或缺 `viewBox` 且 `width/height` 不可解析 | ❌ `degenerate-canvas` |

> 为什么必须在这里拦：PPTX 每份文件只有一个 `sldSz`，各页画布不同时组页只能把画布小的页按 1:1
> 落笔，右侧与底部各留一条白边（实测事故：2522×1440 画布放 2084×1186 内容 → 右 17.4%、下 17.6%、
> 整页 31.9% 空白），而 `skipped 0` 之类的结构门禁全绿。该检查是这条事故的确定性拦截点。

### 4. 组页（合并模式）

```bash
python3 scripts/merge_pptx_slides.py -o {output_dir}/output.pptx \
  {output_dir}/output-1.pptx {output_dir}/output-2.pptx
```

- **只在图表注入之后跑**（5a 转换 → 5b 注入 → 5c 组页）；把 SVG 重新整批转换**不是**组页，
  那样会丢掉 `ppt/charts/*` 与内嵌工作簿，退回形状版。
- 合并前断言各输入 `sldSz` 一致（不一致即失败、不写盘），写出前核对「页数 == 输入合计」、
  「chart / embedding 数不减少」与「无重复部件名」，通过后才原子替换目标路径。
- **媒体按内容去重**：转换器按内容哈希给媒体命名（`ppt/media/image_{sha256[:16]}.png`），
  同一资产被多页引用时只落一份、复用第一次的名字（哈希末位不是数字时，按原名复用会产出
  重复部件名的非法 OPC 包）。写出前比对「合并后各页可达的媒体内容份数 == 各页去重后应得份数」，
  不等即 `media-dedup-mismatch`。
- `--json` 输出前后页数与 chart / embedding / media 计数（含 `media_expected`），供交付断言引用。

| `<image>` 情况 | 判定 |
| --- | --- |
| 局部、有界、已登记、本地文件存在 | ✅ 放行（上游的 `high-risk-image` ERROR 在本路由被撤回） |
| 满幅 + 已声明 `data-pptx-role="background"` + 登记 `kind=background-layer` + 上方有矢量内容 | ✅ 放行（**背景层**，见下节） |
| 覆盖画布 ≥90% 且两方向各 ≥85%，但**没有**声明背景层（整图当底图） | ❌ `full-canvas-image`（两条合法通道见该 finding 的提示文案） |
| 声明了背景层但登记 kind 不是 `background-layer` | ❌ `background-layer-not-registered` |
| 声明了背景层但未满幅 | ❌ `background-layer-not-full-bleed` |
| 背景层之前还有 `<text>` 或别的 `<image>` | ❌ `background-layer-not-bottom` |
| 背景层之上没有任何矢量元素（整页只剩栅格） | ❌ `background-layer-without-content` |
| 一页声明了多个背景层 | ❌ `multiple-background-layers` |
| 带 `opacity` / `style="opacity:…"` | ❌ `image-opacity-unsupported`（转换器**静默丢弃**栅格透明度） |
| 远程 `http(s)://` | ❌ `image-remote-href`（无法随 PPTX 打包） |
| 缺 `href` / `width,height` 非正 / 带 `transform` | ❌ `image-missing-href` / `degenerate-image` / `transformed-image` |
| 本地文件不存在 | ❌ `image-file-not-found` |
| 未登记进 `source_image_assets.json`（或登记表不存在） | ❌ `unregistered-image-asset` / `missing-asset-registry` |
| `data:` 内联 URI | ⚠️ `image-inline-data-uri`（`--strict` 下失败；改用资产文件） |
| 位于嵌套 `<svg viewBox>` 裁切包装内 | 跳过画布覆盖判定（位置由包装盒决定，供导入往返） |

仅图标/导入类场景确需未登记图片时用 `--skip-asset-registry`，并在报告中写明原因。

**背景层页面的两条额外门禁**（有背景层时生效，`svg_baked_content.py` / `svg_font.py`）：

> **「绘制元素」与「它的颜色」按转换器的真实口径判定**：颜色取元素属性 / `style=""` /
> `<style>` 里的简单类与标签规则 / 从父级 `<g fill=…>` 的继承；都没写时按转换器的 SVG 默认
> **黑色**填充处理。`fill="none"` 且 `stroke="none"` 的元素确实不绘制，不要求占位矩形；
> `defs` / `clipPath` / `mask` / `marker` / `symbol` / `pattern` / 渐变体内的元素不落在画布上，
> 不检查。用 `<style>` 类选择器给色**不会**绕过门禁。

| 检查 | 触发 | 判定 |
| --- | --- | --- |
| `data-pptx-source-bbox` 声明 | 背景层页面上某个绘制元素没写该属性 | ❌ `missing-source-bbox` |
| 同上 | 值不是四个数 / 宽高非正 | ❌ `source-bbox-invalid` |
| 同上 | 矩形超出背景层资产范围 | ❌ `source-bbox-out-of-canvas` |
| **底图碰撞** | 该矩形内与元素填充同色的像素占比 ≥12% 且高出四周基线 ≥10% | ❌ `baked-content-collision`（底图已烘死该处内容，垫底 + 重画会双影） |
| 同上 | 该矩形已在 `provenance.erasedRegions` 里，但底图仍有同色内容 | ❌ `erase-incomplete`（抹除没生效，重抽） |
| 同上 | 该矩形本无同色内容却登记了抹除 | ℹ️ `erase-unnecessary`（抹了多余的地方，会轻微损伤照片纹理） |
| 同上 | 元素用渐变/pattern/`currentColor` 填充，无法按纯色比对像素 | ℹ️ `baked-content-unmeasurable`（**这一处没测**，交付前人工看一眼，别当成已通过） |
| 字体 | 某个 `<text>` 的 `font-family` 只有一个具体字体族 | ⚠️ `font-family-needs-fallback`（`--strict` 下失败） |

## 背景层与遮罩层

源图**底色本身是一张照片、或本身就是渐变**时，历史上只有两条极端路：把整张源图垫底
（`full-canvas-image` 一律拒绝），或者完全放弃底色、用纯色矩形近似。后者的代价是实测出来的：
一次真实会话里模型用 30 条全宽横带近似，**把源图左右向的渐变整个抹平**（源图 x=8 是
`#53575B` 冷灰、x=W-8 是 `#C34F47` 亮红，取行均值后变成上下渐变的暖褐），渲染图与源图
全图 MAE 18.6/255、左缘色相相反。

本模块给出中间那条合法路，**两个概念分开处理**：

### 背景层（栅格，垫底）

`①` 抽取：`crop_source_asset.py --region 0,0,{source_width},{source_height} --kind background-layer`
→ 登记 `provenance.kind="background-layer"`，同时进 `.watermark-skip.json`。

`②` **判断底图是不是「成品页」**：源图若是一张**已经渲染完成的页**（文字/色块已经画进像素——
幻灯片截图基本都是），那底图里就烘死了本页要矢量重建的全部内容，**必须逐处抹掉**：

```bash
# 每处要重画的内容各传一次（源图像素坐标），再抽资产
--erase-region 52,220,229,51 --erase-region 55,330,885,118 \
--erase-region 50,1060,892,52 --erase-region 49,1150,643,34
```

不抹的后果不是「有点糊」而是**交付物事实上不可编辑**：底图那份删不掉，用户改一个字，旧字还在；
而且矢量文字与烘焙文字只要差几个像素就是清晰可见的双影（实测事故：副标题双影在原生渲染尺度
下肉眼可辨，而 VQA 复核给的结论是「无重叠、无重影」）。

`③` 回插：SVG 的**第一个绘制元素**必须是这只图，满幅且带声明：

```xml
<image x="0" y="0" width="{w}" height="{h}" data-pptx-role="background"
       href="source_assets/images/img-001.png"/>
```

`④` 之上照旧**矢量重建全部内容**（文字、卡片、标签、图表锚点），并且**每个绘制元素都要声明
它在源图里的占位矩形**——这正是测量文字位置时本来就有的数据，预检用它做底图碰撞判定：

```xml
<text x="54" y="1105" font-size="42" fill="#FFFFFF"
      data-pptx-source-bbox="50,1060,892,52">…</text>
```

`⑤` 预检会逐元素在这一矩形里测「与元素填充同色的像素占比 vs 四周基线」：偏高即说明该处内容
还留在底图上 → `baked-content-collision`，回到 `②` 补 `--erase-region` 重抽。

转换后它是原生 `<p:pic>`，z-order 在最先——图片本身不可编辑，但页面上每一个字、每一张卡片
仍然可编辑，且不会与底图重影。

**为什么不做成默认行为**：背景层只能由「登记 kind + 显式声明 + 满幅 + 压底 + 单张 +
上方有内容」六个确定性条件同时满足才放行，所以「把整张源图贴回去再声称交付」仍然过不去；
且交付报告必须在「图片策略」里写明本页用了背景层。

### 遮罩层（矢量，压在上面）

源图上那层半透明渐变（压暗、加暖、给文字垫底）**不能裁成栅格**：转换器不还原
`<image>` 的透明度，`opacity` / `style="opacity:…"` 都会被**静默丢弃**，半透明遮罩会变成
一块不透明色块（预检因此把 `image-opacity-unsupported` 判 ERROR）。

正确写法是矢量渐变——它会转成原生 `<a:gradFill>`，`stop-opacity` 逐档落成 `<a:alpha>`，
在 PowerPoint/WPS 里可改色、可调角度：

```xml
<defs>
  <linearGradient id="scrim" x1="0" y1="0" x2="0" y2="1">
    <stop offset="0" stop-color="#000000" stop-opacity="0.1"/>
    <stop offset="1" stop-color="#000000" stop-opacity="0.62"/>
  </linearGradient>
</defs>
<rect x="0" y="0" width="{w}" height="{h}" fill="url(#scrim)"/>
```

遮罩层门禁（`svg_gradient.py`）：

| 检查 | 判定 |
| --- | --- |
| `linearGradient` / `radialGradient` / `stop` | ✅ 上游的 `unsupported-element` WARNING 在本路由撤回（转换器实测转 `<a:gradFill>`） |
| 色标少于 2 档 | ❌ `gradient-too-few-stops`（单档等价于纯色，遮罩会与预期不符） |
| `<stop>` 缺 `offset` 或不是 0-1/百分比 | ❌ `gradient-stop-offset-invalid` |
| `<stop>` 缺 `stop-color` | ❌ `gradient-stop-color-missing` |
| `fill` / `stroke` 的 `url(#id)` 指向不存在的定义 | ❌ `unresolved-paint-reference`（转换器会静默写成 `<a:noFill/>`，图形消失而退出码仍为 0） |
| 渐变用 `xlink:href` 继承 | ❌ `gradient-inheritance-unsupported`（转换器只读本元素的 `<stop>`） |

**渐变与照片共存**：底色是照片时，照片和它自带的覆盖层都已经在背景层栅格里，
不要重复画一遍；遮罩层只用于「额外需要给内容垫底/压暗」的场合。底色本身是**纯渐变**
（不是照片）时，连背景层都不需要——直接两条 `<rect fill="url(#…)">` 即可，且比栅格更可编辑。

### 字体（跨平台兜底链）

制作与渲染复核在 macOS 上跑，用户多半在 Windows/Office 或 WPS 里打开，所以
`font-family` **不能只写一个具体字体族**——目标机缺它就会静默回退，字宽与基线随之漂移，
轻则与底图错位、重则溢出卡片。每个 `<text>` 写一条跨平台兜底链：

```xml
<text font-family="Microsoft YaHei, PingFang SC, Hiragino Sans GB, Noto Sans CJK SC, sans-serif" …>
```

单值只有两种情形放行：给了兜底链（≥2 个族），或只用通用族（`sans-serif` 等）。
其余情形预检报 `font-family-needs-fallback`（WARNING，`--strict` 下失败）。
交付总结的「字体」字段必须写明**目标平台**与所用兜底链，不能只写「未嵌入字体」。

## 工作流

先用 `probe_image.py` 完成两轮测量（见 §1 测量），再按下述步骤抽取与回插。

1. 识图时判定源图里**哪一块本身就是一张图**（自带标题栏/页脚/水印、有独立边框、内部还有
   层级与流向的位图区域）。判定依据是「重画它等于再画一遍」，不是「它看起来复杂」。
2. **底色判定**：底色是照片 → 按 §背景层 抽 `--kind background-layer`；底色是纯渐变 →
   两条矢量渐变矩形，不抽资产；底色是纯色 → 一个 `<rect>`。三选一，不要用几十条横带近似。
   底色是照片且源图是**成品页截图**时，对每处要重画的内容各传一次 `--erase-region`（见 §背景层 `②`）。
3. `crop_source_asset.py` 裁出内嵌图区域并登记（写完即已进 `.watermark-skip.json`）。
4. 在 SVG 里用 `<image>` 把它放回源图**原本的矩形**上；背景层放**最先**；其余元素照旧矢量重建。
   背景层页面上每个绘制元素补 `data-pptx-source-bbox="x,y,w,h"`（源图像素），供底图碰撞门禁判定。
5. `preflight_svg.py --expect-canvas … --strict` 通过后再转换；转换后核对
   `ppt/media/*` **去重后的部件数** == SVG 里**去重后的 `<image>` href 数**
   （同一资产被引用两次时转换器按内容哈希去重，用「条目数 == `<image>` 数」会误判失败）。
6. 渲染复核时确认：内嵌图/背景层区域与原图**逐像素一致**（这就是要它不重画的意义），
   锚点外内容无重叠。**渲染器和尺寸断言统一走 `render_preview.py`**（SVG 必须精确等于画布；
   PPTX 宽高比必须等于 `sldSz`）——不要用 `qlmanage` 渲 SVG，它出的是正方形容器。
7. 合并模式：图表注入完成后才跑 `merge_pptx_slides.py` 组页（见 §4 组页）。

## 质量门

- [ ] 每张 `<image>` 都能在 `source_image_assets.json` 里找到同路径条目，且文件存在、尺寸与登记一致。
- [ ] `preflight_svg.py --expect-canvas … --strict` 退出 0（单页断言批次画布；合并模式再断言跨页一致）。
- [ ] 转换后 `ppt/media/` **去重部件数** == SVG 里**去重 `<image>` href 数**（漏打包即失败；重复引用同一资产不是失败）。
- [ ] 没有把整图或裁块当底图整幅贴回（`full-canvas-image` 只允许出现在用户显式要求保真快照时）。
- [ ] 底色是照片时用了 `--kind background-layer` + `data-pptx-role="background"`，而不是几十条纯色横带近似。
- [ ] 源图是成品页截图时，每处要重画的内容都传了 `--erase-region` 抹掉，且预检无 `baked-content-collision` / `erase-incomplete`。
- [ ] 背景层页面上每个绘制元素都声明了 `data-pptx-source-bbox`（确实不绘制的元素显式写 `fill="none" stroke="none"`）。
- [ ] 遮罩层是矢量渐变（有 ≥2 档 `stop`，`stop-opacity` 表达透明度），不是带 `opacity` 的栅格。
- [ ] 每个 `<text>` 的 `font-family` 都有跨平台兜底链或通用族（无 `font-family-needs-fallback`）。
- [ ] 渲染复核用的是 `render_preview.py`（SVG 尺寸 == 画布、PPTX 宽高比 == `sldSz`），不是 `qlmanage` 渲出来的方形图。
- [ ] 内嵌图/背景层区域之外的内容仍是可编辑矢量；不得因为回插了图片就放弃其余区域的语义重建。
- [ ] 每张资产的 `.watermark-skip.json` 登记完整（提取自用户文档/图片的资产不得被加上 AI 水印）。
- [ ] 合并模式：组页用 `merge_pptx_slides.py`（各页 `sldSz` 一致、chart / embedding 数不减少、同一资产只落一份媒体、无重复部件名），不是在 SVG 层重新整批转换。

## 失败处理

| 现象 | 处理 |
| --- | --- |
| `full-canvas-image` | 底色是照片就让 `crop_source_asset.py --kind background-layer` 并加 `data-pptx-role="background"`；只要局部内嵌图就只裁那一块；确需整页快照才用 `--allow-full-canvas-image` |
| `background-layer-not-registered` | 用 `--kind background-layer` 重裁；不要手改登记表的 `provenance.kind` |
| `background-layer-not-full-bleed` | 背景层区域必须 `0,0,<源图宽>,<源图高>`；要裁局部请改用 `image-region` |
| `background-layer-not-bottom` | 把背景层 `<image>` 移到所有 `<text>` / `<image>` 之前 |
| `background-layer-without-content` | 上方补上矢量内容；整页只剩栅格属于快照模式，改走 `--allow-full-canvas-image` 并写明不可编辑 |
| `baked-content-collision` | 源图是成品页截图，该处内容已烘死在底图里。用 `--erase-region x,y,w,h`（该 finding 的 message 里直接给了矩形）重抽背景层，或改走整页快照 |
| `missing-source-bbox` | 背景层页面上每个绘制元素都要写 `data-pptx-source-bbox="x,y,w,h"`（源图像素占位矩形）；如果一个元素确实不绘制，显式写 `fill="none" stroke="none"`，别靠不写颜色来跳过门禁 |
| `source-bbox-invalid` / `source-bbox-out-of-canvas` | 值要四个数、宽高为正、且落在背景层资产范围内；坐标是**源图像素**，不是 SVG 画布坐标 |
| `baked-content-unmeasurable` | 该元素是渐变/pattern/`currentColor` 填充，门禁**没测**它的底图碰撞；交付前人工核对，或改用纯色/抹掉底图该块 |
| `erase-incomplete` | 该区域登记了抹除但仍检测到同色内容：确认 `--erase-region` 覆盖整块内容（文字要含反锯齿边缘），重抽资产 |
| `erase-unnecessary` | 该区域本来没有同色内容，抹了反而损伤照片纹理；去掉对应的 `--erase-region` 重抽 |
| `font-family-needs-fallback` | 给 `font-family` 补跨平台兜底链（如 `Microsoft YaHei, PingFang SC, Hiragino Sans GB, Noto Sans CJK SC, sans-serif`），或改用通用族 |
| 渲染图尺寸/比例不对 | 用 `render_preview.py` 重渲；SVG 出图必须精确等于画布（`qlmanage` 会出正方形，禁止用于 SVG） |
| `image-opacity-unsupported` | 半透明遮罩改用矢量 `<rect fill="url(#grad)">` + `stop-opacity`；不要用半透明栅格 |
| `gradient-too-few-stops` / `gradient-stop-*` | 补到 ≥2 档 `stop`，每档写全 `offset` 与 `stop-color` |
| `unresolved-paint-reference` | `url(#id)` 指向的渐变没定义或 id 拼错；转换器会静默丢填充，不要靠 `skipped 0` 判断 |
| `gradient-inheritance-unsupported` | 把被继承的 `<stop>` 直接写进本元素 |
| `unregistered-image-asset` | 用 `crop_source_asset.py` 重裁/补登，不要手写 SVG 引用未登记的图 |
| `image-file-not-found` | 资产被移动或删除；重跑抽取，或用 `--verify` 定位 |
| 转换后 `ppt/media` 为空 | 检查 `href` 是否相对 SVG 目录、是否含 `transform`；`--json` 预检应已拦住 |
| 视觉复核发现内嵌图模糊 | 裁切区域在源图上取错或源图本身分辨率不足；核对 `provenance.region`，不要放大裁切结果 |
| `canvas-mismatch` / `canvas-inconsistent` | 画布不等于批次画布：按 `s = min(W/w, H/h)` 等比换算坐标并居中后重画，不要靠组页缩放或补白块掩盖 |
| `slide-size-mismatch`（组页） | 各页 `sldSz` 不一致，说明画布门禁被绕过；回到 5a 用统一批次画布重转各页 |
| `charts-lost` / `embeddings-lost`（组页） | 组页输入不是注入后的单页 PPTX（或图表没注入成功）；重跑 G3′ 后再合并 |
| `media-dedup-mismatch` / `duplicate-partname`（组页） | 同一资产被多页引用时没有落成一份（或写出了重复部件名）；检查是否绕过本脚本、直接手写合并，重跑 `merge_pptx_slides.py` |
| `pptx-unreadable`（组页） | 输入文件不是可读的 PPTX 包（转换中断留下的半成品/误传其它文件）；重跑该页的转换 |
| `asset-path-out-of-scope` | `--asset-id` 越界（含 `/` 或 `..`）；改成纯文件名 |

## 依赖与解释器

`probe_image.py` / `crop_source_asset.py` / `verify_assets.py` / `svg_baked_content.py` 需要 Pillow
（软依赖：缺 Pillow 时 `preflight_svg.py` 的其它检查与 `asset_registry.py` 照常工作，
底图碰撞检查会降级为一条 `baked-content-check-skipped` INFO）；`merge_pptx_slides.py`
需要 python-pptx；`render_preview.py` 不需要 Pillow（PNG 尺寸直接读 IHDR），但需要
Playwright 的 chromium headless shell（`check-env` 会报告是否可用）才能渲 SVG。
解释器按 `../svg2pptx/.venv` → `PPT_MASTER_PYTHON` → 当前解释器 的顺序选择：

```bash
python3 scripts/check_python_deps.py
```

回归测试（98 例，Pillow 必需；`test_merge_pptx_slides.py` 另需 python-pptx、
`test_render_preview.py` 的端到端用例需要 chromium 否则自动跳过，都用转换器 venv 跑）：

```bash
../svg2pptx/.venv/bin/python -m unittest discover -s tests -v
```
