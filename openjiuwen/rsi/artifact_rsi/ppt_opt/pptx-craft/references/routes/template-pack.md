# 模板源判定（模板包 / 模板复用 / 风格沿用）

> 文件名保留历史名 `template-pack.md`；语义已从「模板包」扩为**模板源**：凡是「用户给的或产品注入的版式来源」，
> 判定都只在这一个文件里做一次。产品注入模板目录、用户在模板中心选了模板、用户上传原始 `.pptx` 要求沿用其风格生成新内容，都读本文件。
> 本文件只做**判定与路线选择**，不复制一套页面生成流程：判定通过后一律回到阶段 2/3 的既有链路，或转 [模板复用](./template-fill.md)。

## 输入

| 变量 | 来源 | 必需 |
| --- | --- | --- |
| `{source_pptx}` | 用户上传 / 点名的原始 `.pptx` 绝对路径（含聊天附件） | 与 `{pack_dir}` 至少一个 |
| `{pack_dir}` | 产品注入的「模板目录路径」，或用户点名的模板目录绝对路径 | 与 `{source_pptx}` 至少一个 |
| `{fill_dir}` | `fill/` 所在目录：分支 `fill` = `{pack_dir}/fill`；分支 `fill-direct` = `{output_dir}/fill` | 由 §0 给出 |
| `{template_id}` | 模板的稳定身份 `template.json.id`。**跨轮次记住这个，不要记路径**——finalize 会重命名目录 | 仅 C1 / C2 |
| `{template_main}` | 产品注入的「模板主文件路径」（`.md`） | 否；按下方「风格权威解析」四级回退取 |

**不要**枚举模板包目录，也不要读模板包 `runtime/`、`html-templates/` 的正文。

## §0 判定（唯一判定点，不在别处重复）

**不要靠读目录列表猜分支，跑命令。** 文件组合会重叠（一个包可以同时有 `template-manifest.json` 和 `fill/`），靠行序判必然漏：

```bash
node {skill_root}/pptx-craft/scripts/resolve-template-route.mjs \
  --pack <模板目录> --source <原始.pptx> --out <输出目录>
# → {"branch":"fill-direct","reason":"raw_pptx_source","fillDir":"…","next":"…"}
```

退出码：`0` 拿到可执行分支（`fill` / `fill-direct` / `preset` / `adapt`）、`1` 终止分支 `error`、`2` 用法错误（缺参数或非绝对路径）。`branch: "error"` 不是崩溃，按 `next` 的说明向用户要源稿或换一份模板，**不要自己挑一个分支继续走**。

| 序 | 机器事实 | `branch` | 去向 |
| --- | --- | --- | --- |
| ② | `{pack_dir}/fill/fill.json` 存在 | `fill` | [模板复用](./template-fill.md)，`{fill_dir}` = 包内 `fill/` |
| ③ | `{pack_dir}/template.json` 存在 | `preset` | 下方 C1（已适配，当预置风格用）；`category !== "preset"` 时 resolver 只告警，而 `prepare-assets.mjs` 会硬失败，遇到告警先核对形态 |
| ④ | 无 `template.json`，有 `template-manifest.json` | `adapt` | 下方 C2（存量 HTML 包，先适配） |
| ① | 给了 `{source_pptx}`，包内无上述任何契约 | `fill-direct` | 下方「分支 A」 |
| ⑤ | 既无契约也无可用源 | `error` | 下方 C3 |

**顺序写死：② > ③ > ④ > ①。** ② 必须先于 ③④：新包可能同时留着 `template-manifest.json`（实测 `.office-claw/ppt-template/中国红浅灰商务` 就是 `fill/` 与 `template-manifest.json` 并存），按 ③④ 判会把它当存量包重适配。判定只做一次，后续阶段不重新判定；不因某页失败回头改判路线（§约束 2）。

**本判定只回答「版式来源走哪条」。** 「修改这份文件本身」不进本判定——它走 [打开副本](./open-pptx-copy.md) 再 Live 编辑；两者区别看交付物是**新 PPT** 还是**这份 PPT 的新版本**。

## 分支 A：原始 `.pptx` 直连 fill 契约（`fill-direct`）

用户上传/点名的 `.pptx` 就是版式来源，而它没有包元数据。**不要适配、不要先建整包，也不要退回「复制副本逐页改文字」。** 用同一条 fill 链路，契约现场生成：

```text
node {skill_root}/pptx-craft/scripts/fill/build-fill-contract.mjs \
  --source "{source_pptx}" --out "{output_dir}/fill" [--force]
```

产出 `fill/fill.json` / `fill/unused.json` / `fill/capacity.json` / `fill/template-fill.pptx`（源稿复制 + 占位符化，版式字节不动）与 `fill/assets/source-images/`（源稿原图，装配时的首选素材），随后按 [模板复用](./template-fill.md) 继续，`{fill_dir}` = `{output_dir}/fill`。

- **底图归属**：本分支（`fill-direct`）默认**保留**源稿的整页底图（封面/尾页/章节页的 `p:bg` 图片），成稿不再需要补图；要抹平用 `--flatten-backgrounds`。反过来，带 `--pack` 的整包建包默认**抹平**（源稿照片属于内容，不该被每份成稿继承），要保留用 `--keep-backgrounds`。两种情况下源图都会导出到 `fill/assets/source-images/p{N}-bg.*`，契约里记为 `background`。

- 这一步是纯 ZIP/OOXML 读取，**不渲染、不进多模态复核**；实测同一份 33 MB 稿件约 1 秒出契约（20 页 / 80 槽位）。
- **整包建包**（渲染 + agent 视觉复核，分钟级）只在用户明确要把这份版式**沉淀成可复用模板**时才做——那是模板中心的产品入口，不在这条分支里，也不作为本分支的前置。
- 契约里的 `source.sha256` 与源稿绑定：源稿字节变了就重跑，不得手改 `fill.json`。
- 重复建契约会退 `3` 并提示"已存在契约"：源稿确实变了要重跑时必须显式加 `--force`（会覆盖 `fill/` 下的四份产物）。同理，包内已有 `fill/fill.json` 的模板包不经本分支，直接就是 `fill` 分支。
- `--canvas 1280x720` 默认按 16:9 换算坐标；非 16:9 的源稿要按 `presentation.xml` 的 `sldSz` 显式给，否则槽位 box 与容量都会偏。
- 作为风格参考的 `.pptx` **不得当作文档素材解析**：`parse-docs` 对演示文稿返回 `skipped_presentation` 是预期态，不是失败，也不代表「没有可走的路」。

### 风格权威解析（人格文件在哪）

人格文件是**风格目录的兄弟**，与 17 套预置同构（`references/styles/<id>.md` + `references/styles/<id>/`），
`check-style.mjs` 也按这个布局解析。按顺序取第一个命中：

1. 产品注入的「模板主文件路径」；
2. `template.json` 的 `chrome.styleDoc` —— `{ file, relativeTo, sha256 }`，`relativeTo` 取
   `style-parent`（风格目录的兄弟）或 `style-dir`（风格目录内）；命中后比对 `sha256`，不符即报错；
3. `{pack_dir}/<目录名>.md`；
4. 与风格目录同级的 `{pack_dir}.md`。

四级都未命中时：**停止并报告「风格权威缺失」**，不得静默改用模板包自带的 HTML 形态说明
（`<风格名>.md`）——那份说明是"空白画布 + 自由排版"口径，与人格文件的九格骨架约束不同，
混用会让版式约束整段失效（实测出现过全书 9 页共用同一骨架的成品）。

### C1：已适配（`references/styles/<id>/` 同构）

模板包已由适配器转换成预置形态（`<id>.md` + `template.pptx` + `template.json` + `preview/`）。

1. `{style_id}` = `template.json.id`，风格权威按下方「风格权威解析」取；
2. 页面准备与阶段 3 全部沿用预置路线，**只有一处不同**：`prepare-assets.mjs` 的 `--template-dir` 传 `{pack_dir}` 绝对路径，而不是 `references/styles/<id>`；
3. `template.json` 的 `chrome.rolePages` 决定书挡页/结构页从哪一页克隆，见「角色母版页与书挡页背景」；只有在 `rolePages` 缺失（降级产物）时才按「降级路径」重放。

**编辑工具在开档之前是「未绑定桩」。** C1 走的是预置路线，绑定成功之前工具列表里只有 `open_pptx` 和一批未绑定桩——除 `open_pptx` / `switch_file` / `ping` 之外的编辑与读取类工具名（如 `get_deck_outline` / `apply_ops`）都只是桩；调用这些名字会返回"未绑定"的不可重试失败并提示改用 `open_pptx`——名字出现不代表本轮已绑定。`switch_file`、`ping` 与真实编辑工具要等 `open_pptx` 返回 `ready` 并绑定成功之后才注册，并由真实工具替换掉对应的桩。**调用编辑工具拿到"未绑定"失败是这条流程的正常态**，既不代表本轮没有原生能力、也不代表 pptx-mcp 没接入——不得据此改用手写脚本拼 deck，判定与处置见 [错误处理](../contracts/error-handling.md)。

**路径会失效，id 不会。** 需要再次定位这个模板时（换会话、续编、或 finalize 刚改过名），用 `node {skill_root}/pptx-craft/scripts/template-registry.mjs resolve {template_id}` 拿当前目录，不要复用上一轮保存的路径；解析不到时该命令会列出全部可见 id。

`prepare-assets.mjs` 对 `category: preset` 的校验与 sha256 比对照常生效，不需要放宽。

### C2：原始模板包（只有 `template-manifest.json`，是 HTML 形态）

当前分支**没有**消费 HTML 模板包的下游链路。按顺序处理：

1. 能拿到模板的**源 `.pptx`**（`temp/naming-hint.json` 的源文件名、`template-meta.json` 的 `originFilePath`，或产品注入的源路径）时：先用适配器产出 C1 形态，再回到 C1；
   ```text
   node {skill_root}/pptx-craft/scripts/adapt-template-pack.mjs \
     --pack {pack_dir} --source <源.pptx> --out {output_dir} --name <模板中文名>
   ```
2. 拿不到源 `.pptx` 时**停止并报告**：模板包需要源文件才能生成原生铬层母版；不得改按「素材生成」解析，也不得跳过模板直接用预置风格。

适配器的产物要过两道验收，未通过不得继续：

```text
node {skill_root}/pptx-craft/scripts/check-style.mjs {out}/<id>.md
node {skill_root}/pptx-craft/scripts/prepare-assets.mjs --template-dir {out}/<id> \
  --output <绝对输出目录>/probe.pptx --request-id template-pack-probe-001
```

`check-style.mjs` 是硬门禁；`prepare-assets.mjs` 只验证复制链路可消费。适配报告里的 `warnings` 必须逐条向用户披露，尤其是水印与降级项。

### C3：报错

目录里既没有 `template.json` 也没有 `template-manifest.json`，说明这不是模板包。报告实际路径与缺失文件，请用户确认，不要猜。

用户手里若就有那份原始 `.pptx`，要到路径后按「分支 A」走 `fill-direct`；**不要因为「没有包」就退回复制副本逐页改文字**——那条路会把一本 21 页的模板改成 4 处文字就当交付。

## 角色母版页与书挡页背景

适配器产出的 `template.pptx` 是**多页母版**：每个页面角色占一页，背景层栈（底色 + 全画布实景图 + 渐变遮罩）**已经烘在各自的页上**。`template.json` 用两个字段描述它：

```jsonc
"chrome": { "pageCount": 5, "slideIndex": 0,
  "rolePages": { "content": 0, "cover": 1, "toc": 2, "section": 3, "closing": 4 } }
```

- **`slideIndex` 恒为 0**：第 0 页是正文母版页，`preview/chrome.png` 渲染的就是它。
- **`rolePages`**：角色 → 母版页下标。角色名与 `appearance/variants.json` 的 `page_role` 同一套词。

**怎么消费（不需要任何重放 op）**：

1. `prepare-assets.mjs --template-dir {pack_dir} --output <绝对路径>/topic.pptx --request-id <id>`，**照常**把 `template.json` 复制到工作文件同目录；
2. `open_pptx` 绑定该副本；
3. `prepare_slide_shell`。建壳会读同目录 `template.json` 的 `chrome.rolePages`：**有角色母版页的槽位克隆该角色的母版页**，没有的才退回空白页（预置 17 套就是这条路，行为与加入本能力之前一致）。封面页因此自带实景图与遮罩，**不要重画、不要另外 setBackground 覆盖**。角色母版页模板**还必须先写 `page-plan.json`**（同目录，见下节），否则建壳与 `compose_deck` 整本落位都会以 guided error 拒绝；
4. 逐页 `apply_ops` 时只填内容：正文页按 `chrome.fields` 的占位标记定位字段，标题盒按本页标题收。

> **正文页的角色**：建壳按同目录 `page-plan.json` 的逐页 `role` 克隆**各自的角色母版页**——正文页克隆 `rolePages.content`，目录页克隆 `toc`，章节过渡页克隆 `section`，所以它们自带各自的背景与标记，**不要重画**。计划里没写 `role` 的页按 `content` 处理；某角色没有母版页时退回复制正文母版，回执的 `fellBackRoles` 会列出这些角色。`compose_deck` 整本落位走同一套规则，且 `pages[].role` 必须与计划逐页一致，否则工具直接拒绝（与建壳同口径）。

### page-plan.json（页 → 角色 / 格号 / 块数参考）

建壳与 `compose_deck` 整本落位都读 `<工作文件同目录>/page-plan.json`。它记录**读过九格**：每页一个 `index`，内容页必须有 `cell`（3–9），正文至少覆盖 4 种格；另可声明 `blocks`（该页**参考块数**，抄人格文件页型表里的参考区间——不是配额）。

```jsonc
{
  "schemaVersion": 1,
  "styleId": "custom-5d4f00b7",
  "pages": [
    { "index": 1, "role": "cover" },
    { "index": 2, "role": "content", "cell": 3, "relation": "对比", "blocks": 7 },
    { "index": 3, "role": "content", "cell": 4, "relation": "流程", "blocks": 6 },
    { "index": 4, "role": "content", "cell": 5, "relation": "矩阵", "blocks": 7 },
    { "index": 5, "role": "content", "cell": 6, "relation": "指标", "blocks": 8 },
    { "index": 6, "role": "closing" }
  ]
}
```

- **写终稿**：计划可以比本次 `prepare_slide_shell` 的页数多（增量补页时不必重写），但**不能少**；尾页始终放在计划最后一条，中间态的尾页会映射到它。
- `role` 取 `cover / toc / section / content / closing`；结构页可省略 `cell`。
- **一份计划贯穿全流程**：建壳与 `compose_deck` 读的是同一个文件。`compose_deck` 整本一次落位就是终稿，因此要求计划页数与 `pages` 等长、`role` 与 `pages[].role` 逐页一致。
- 建壳成功后回执里的 `pagePlanCells` 是**本次实际创建的页位** → 格号；没创建的页不会混进来。`compose_deck` 成功后回执里的 `pagePlanCells` 是整本页位 → 格号。同一次回执还带 `pagePlanBlocks`（同页位 → 计划块数）。
- `blocks` 只做**回声与逐页对照**，不阻断：`apply_ops` 回执里的 `pagePlanCheck` 给出「本页参考几块 / 实际几块」。它存在的理由很具体——实测一次生成里 11 个内容页平均只画 3.1 块，内容因此止于内容区 2/3、页底空 206px。但**它只是参考，不是配额**：把"不得少于 N 块"当硬指标后，写手会把一块内容拆成 3–4 张 392×200 的半空卡（每张 45 字、填充 45%），比少画几块更难看。**画之前按参考区间规划版心；内容不够就补内容或换更紧凑的版式，不要拆块凑数。** 走 `compose_deck` 整本落位时不产出 `pagePlanCheck`（它按 `pages` 逐页生成，没有逐页 apply_ops 的对照点），blocks 仍按同一份计划读入。

### 降级路径（`rolePages` 缺失时）

无源 `.pptx`、或清单不可读时，`template.pptx` 只有单页，`rolePages` 不发射。此时书挡页 / 结构页退化成运行期重放：

```jsonc
{ "canvas": {"width":1280,"height":720},
  "variants": [ { "page_role":"cover", "source_pages":[1],
      "layers": [
        { "kind":"solid",    "fill":{"color":"#5A5A5A"} },
        { "kind":"image",    "asset_path":"appearance/backgrounds/cover.png", "object_fit":"cover", "bbox_pct":{...} },
        { "kind":"gradient", "fill":{"gradient":{"angle_deg":45,
            "stops":[{"color":"#5A5A5A","position_pct":0,"opacity_pct":95}, …]}}, "bbox_pct":{...} } ] } ] }
```

> **下面这些名字是 op，不是工具名。** `setBackground` / `addPicture` / `addElement` / `setFill` 全都是塞进
> `apply_ops` 的 `ops` 数组里的**操作**：工具列表里并不存在同名工具，写通道是 `apply_ops`（完整清单见
> [pptx-writer](../pptx-writer.md) §九，精确签名以错误消息 / `describe_ops` 为准）。这几个 op 也只在
> `open_pptx` 绑定成功后才可用；照字面去找 `addElement` 这类工具必然找不到。

1. `setBackground{kind:"solid", color}`（z=-1000 的兜底底色）
2. `addPicture{assetId, offset:{x:0,y:0,cx:<canvas.width>,cy:<canvas.height>}}` —— 资产已按画布比例预裁，**不需要 `srcRect`**
3. `addElement`（矩形铺满画布）+ `setFill{fill:{stops:[…], angle}}` 作为遮罩形状
- alpha 在**停**上：`opacity_pct` → 8 位 hex（`#RRGGBBAA`），95%→`F2`、90%→`E6`、85%→`D9`、80%→`CC`、70%→`B3`、0%→`00`；引擎会把 `AA` 写成 `<a:alpha>`。
- 三层必须在**同一个原子事务**内按序提交：新建元素追加到 `spTree` 末尾，顺序即 z 序。不要打乱、不要分笔。
- 图层参数（角度 / 各停位置 / 各停透明度）**逐字取自 `variants.json`**，不得近似。
- 整本一次落位走 `compose_deck` 时 `roleBackgrounds` **必传**：用了 `cover` / `section` / `closing` 这类书挡角色却漏传 roleBackgrounds 会被工具直接拒绝——省略它只会得到一页页纯铬层，实景图与遮罩全丢。图片层用 `register_asset` 注册后按 `asset_path → assetId` 传 `backgroundAssets`。

#### 遮罩有两种形态，判据只看「有没有透明成分」

模板包里的遮罩既有**渐变**（`kind:"gradient"`，透明度在停上），也有**实色半透**（`kind:"solid"` + `fill_opacity_pct`，常见于「左半幅 94% 白压图」的封面、整页 80% 白的章节页）。两者都是 `fidelity_required` 层，**都必须留在该角色的母版页上**：

- 实色遮罩在母版页里的原始形态是 `<p:sp>` + `<a:solidFill><a:srgbClr val="FFFFFF"><a:alpha val="93725"/>`，几何可以是整页，也可以是半幅（`bbox_pct.width_pct` 52.1 这种）。
- `variants.json` 的 `kind:"solid"` **不等于**页面底色：判底色看「不透明且铺满画布」，其余一律当遮罩。
- 自定义模板一律以**母版页烘焙**为唯一真相源（适配器已把层栈落在 `template.pptx` 的角色母版页上）。`compose_deck` 的 `roleBackgrounds` 重放只实现了渐变遮罩，`kind:"solid"` 会被翻成 `setBackground`（落到实景图**下面**）；对自定义包走这条路等于丢遮罩。只有预置风格、或包内 `rolePages` 缺失时才用重放。

### 换掉书挡页的实景照片

**保真层照片不得单方面替换；默认沿用源稿背景，不主动询问用户。** 母版页上的全画布实景图是 `fidelity_required` 层：资产阶段把它判成 `reject`（`same_topic_content_only`）只决定它**不进公共资产库**，不授权在交付稿里删掉它。模板是用户选的，背景属于模板的一部分——即使与本次主题不相关，也照原样沿用，不为此打断出片。

- 只有用户**明确要求换背景**（或自己给了替代图）时才换，且**换图不换几何**：母版页上的背景图是那一页**唯一**的全画布 picture 元素，用 `register_asset` 注册新图后按该元素替换（`replacePictureBytes` 语义），**保留**它的 `offset` 与遮罩形状。
- **不得用「删掉图片层、只留纯色底」代替替换** —— 那会把书挡页退化成纯色页。

**交付前必须核验书挡页**：对封面 / 结构页 / 结束页 `read_slide`，确认那一页里能看到全画布实景图（`<p:bg>` 的 blipFill 或全画布 `picture` 元素，源稿两种都有）与遮罩形状（`check_layout` 无越界问题）。不要凭计划推断「背景应该已在」——建壳只有在真的从角色母版页克隆了那一页时背景才在；`apply_ops` 路径下结构页背景走降级路径，漏了就是漏了。

## 约束

1. 模板包一律是**视觉权威**，不得当作普通 `{user_requirements}` 或预置风格素材消费。
2. 判定只做一次；不因某页失败回头改判路线。
3. 适配产物的落位由产品决定（通常 `<dataRoot>/.office-claw/ppt-template/<id>/`）；**不得写入 `references/styles/`**，那是安装态只读、升级覆盖、全体用户共享的预置目录。
4. 适配报告落在 `<styleDir>/appearance/adapter-report.json`，其中的 `warnings`、`chromePptx.mode`、`sheet.missingAfterRender` 是交付时必须披露的事实。
