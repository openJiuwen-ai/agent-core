---
name: pptx-craft  
description: "Use when 用户需要新建、生成、翻译、修改、迭代、修复或导出 PPT/PPTX/演示文稿，或将文档、资料、大纲、模板包转换为 slides、deck、胶片。新建走原生构图；续编与修改走 Live 编辑，覆盖当前绑定或用户指定的 PPTX。生成素材在技能内部解析。"

---
## 路由
| 请求 | 条件 | 去向 |
| --- | --- | --- |
| 编辑 / QA / 修复 / 导出 | 继续维护已生成或已交付的 PPTX | [编辑源](./references/contracts/editing-source.md) |
| Live 编辑 / 美化 / 读取 / 备注 | 当前绑定的 PPTX | [Live 编辑](./references/routes/edit-live-pptx.md) |
| 文件编辑 / 美化 / 备注 | prompt 里的 PPTX 路径或附件 | [打开副本](./references/routes/open-pptx-copy.md)，然后 Live 编辑 |

# 编辑源与目标

一次请求只选择一个编辑源，主控保留 `edit_mode`、目标和来源关系。维护已有 PPTX 时不重走新建流程的主题/页数/风格问卷，工具失败不切换编辑后端。

| 用户目标 | edit_mode | 入口 |
| --- | --- | --- |
| 新建一份演示文稿 | 原生生成 | SKILL 阶段 1–3，忽略无关已打开文档 |
| 继续维护刚生成的项目 | `live_pptx`，`live_target=current` | [Live 编辑](../routes/edit-live-pptx.md) |
| 当前绑定/消息关联的 PPTX | `live_pptx`，`live_target=current` | [Live 编辑](../routes/edit-live-pptx.md) |
| prompt 指定 PPTX 文件并要求修改、美化或备注（交付物是**这份文件的下一版**） | `live_pptx`，`live_target=output_copy` | [副本准备与打开](../routes/open-pptx-copy.md) |
| 用户要沿用某份模板的版式生成**新内容**（交付物是新 PPT；分支由 [模板源判定](../routes/template-pack.md) §0 给出，契约落在 `{fill_dir}/fill.json`） | `template_fill` | [模板复用](../routes/template-fill.md) |

显式文件/项目目标优先，其次采用本次消息关联的文档 surface 或生成项目。不能只因存在同目录的 `pages/` 就把它当成编辑目标，也不能只因有窗口打开就将新建任务路由到该窗口。只有多个可靠目标仍不能区分时，才向用户澄清。读页数/内容和只读 QA 只读目标，不执行修改和保存；只有文件而无绑定的只读请求也可复用副本打开入口，交付检查结果即可。

## 生成产物与编辑分叉

普通生成分支的阶段 3 直接产出原生 `.pptx`。因此“继续改刚生成的 PPT”默认就是维护这份原生 PPTX——**直接走 Live MCP 编辑工具**。

另存或刷新版本时指定新路径，不覆盖原件、既有交付或正在编辑的原生工作文件。只有宿主提供可靠来源/绑定信息时才采用其同步结论，不凭目录或时间戳猜测。

## Live 身份与完成模式

- `source_pptx`：用户指定的原件，只读；`working_pptx`：副本准备回执返回的产物文件。
- `copy_request_id`：同一次准备请求的稳定标识；后续轮次复用副本，不重做复制。
- `documentId`：MCP 返回的文档身份；`revision`：写入所需的最新版本。不能将文件路径、页码、聊天 ID 当作 documentId。
- capability 和文档 access 由宿主维护，不写进产物回执或提示词；MCP 指纹不是文件 SHA-256。
- 当前文档交互编辑遵从用户保存要求；产物副本编辑默认保存副本后交付，用户明确只预览/不保存时除外。只读任务不保存。

副本打开失败、文档身份改变、stale revision、事务回滚或工具缺失时按当前后端报告/恢复，不切换编辑后端。真实变更按操作级回执和语义回读验收，保存按持久化回执验收；布局审计与实际视觉验证分别报告。

# PPTX 文件副本准备与打开

用户在 prompt 中指定 `.pptx` 路径、附件或文件引用时使用。只通过 Live MCP 编辑；不转换为 HTML。输入文件必须已在编辑器宿主可访问的位置，远程附件先由宿主落盘。

## 1. 确认能力与产物位置

先确认宿主提供的 MCP 工具中存在“按文件打开编辑器并将本任务绑定到该文档”的能力。OfficeClaw 提供 `open_pptx {workingPath, requestId}`；requestId 使用复制回执里的同一个标识。其他宿主以其公开 schema 为准。本仓库不实现编辑器服务；工具缺失时报告“缺少 MCP 打开并绑定 PPTX 的宿主能力”，不虚构调用、不退回 OfficeCLI、不要求用户把普通未打开文件请求改成手工操作。

沿用用户指定的产物目录，未指定时使用主控已确定的绝对 `{workspace_root}` 下独立任务目录。不要为文件编辑收集主题、页数或视觉风格；不要求 Chromium，也不创建 HTML pages。

## 2. 创建一次工作副本

`{skill_directory}` 直接取技能加载结果中的同名字段，即包含本技能 `SKILL.md` 的目录；它已经是 `pptx-craft` 包根。目录树首行 `pptx-craft/` 表示这个目录本身，不是额外子目录。打包 CLI 位于 `{skill_directory}/packages/cli/dist/cli.js`，不要再次追加 `pptx-craft/`。其他生成流程使用的 `{skill_root}` 是它的父级技能集合目录，本路由不需要通过该变量推导 CLI。

输出示例为 `{output_dir}/原文件名-编辑版.pptx`，尊重用户指定的输出文件名。调用：

```bash
node "{skill_directory}/packages/cli/dist/cli.js" prepare-pptx-copy \
  --source "{source_pptx}" \
  --output "{working_pptx}" \
  --request-id "{copy_request_id}"
```

成功 JSON 的 `workingPath` 是后续打开目标，`receiptPath` 是副本来源回执。首次 `reused:false` 时副本与原件的字节和 SHA-256 一致；`reused:true` 表示同一准备任务的副本已经存在，当前副本可能已经编辑，不能再次覆盖。`opened:false` 明确尚未打开。

这一步是 Live 文件边界的特定例外：只复制和校验字节，不解析或修改 OOXML。原件始终只读，目标必须是独立副本。命令报目标冲突、回执冲突或 `.lock` 残留时不得通过删除副本/回执/锁来强行重建。

后续轮次可以复用的只有三样：工作副本文件本身、`receiptPath` 回执和 `requestId`；它们留在磁盘与会话记录里，不需要重新复制一次。MCP 绑定**不能**复用：它按每条新消息重新建立。新一轮开始时只有 `open_pptx` 与一批未绑定桩——除 `open_pptx` / `switch_file` / `ping` 之外的编辑与读取类工具名（如 `get_deck_outline`、`apply_ops`）都只是桩；这些名字出现在工具列表里**不代表**本请求已绑定，调用它们只会返回“未绑定”的不可重试失败并提示改用 `open_pptx`，真实编辑工具要在本轮的 `open_pptx` 成功后才替换掉对应的桩。所以新消息在读取或编辑之前必须重新 `open_pptx`（沿用它自己的 `workingPath` 与 `requestId`）；历史里那些成功的编辑工具调用属于已经结束的请求，不能当作当前已绑定的依据。

## 3. 通过 MCP 打开并精确绑定

把回执的 `workingPath`（或宿主登记它的 artifactId）交给打开工具，携带该打开操作稳定的 requestId。打开原件、使用系统 `open` 命令或靠焦点切换都不满足此步骤。

等待宿主返回 ready；pending 时使用宿主返回的 operationId 查询同一操作，不重复创建窗口。成功结果需给出精确 `documentId`、最新 `revision` 及宿主 surface 引用，同时由连接器把该文档 capability 绑定到本次 Live MCP 通道。窗口创建/聚焦并不等于解析和绑定就绪。

随后执行 `get_deck_outline {detail:"compact"}`，其 documentId 必须与打开结果一致。不一致即停止写入；不能把当前焦点窗口当作副本。已有其他文档打开时保留其工作状态；本任务打开副本，不替换其他窗口的未保存文档。

## 4. 编辑、保存副本并交付

加载 [Live 编辑](edit-live-pptx.md)，使用返回的身份与最新 revision。核对内容和布局后，文件修改任务调用 `save_pptx` 保存绑定副本并核验成功；用户要求只预览/不保存或只读检查时不保存。

保存后交付 `workingPath`。不得把初始复制文件当成编辑产物；Live 编辑只能走 MCP 工具。失败时说明复制、打开、绑定、编辑或保存中的具体失败阶段，保留已有副本和恢复状态，不把原文件作为替代输出。

# Live PPTX editing

This route edits the bound live deck. For a user-specified PPTX file, first complete
[output-copy preparation and opening](open-pptx-copy.md); the bound deck is then that output copy. The live PPT MCP is the
only read/write authority: it preserves the shared working version, revision checks,
undo history, and explicit-save boundary.

## Live-session boundary

- After binding, do not inspect, open, unzip, render, copy, back up, or edit a `.pptx` with filesystem,
  shell, document-conversion, or desktop-automation tools. Do not search for a PowerPoint
  installation, editor process, port, configuration file, or alternate local path. Those
  actions create a second source of truth and are outside this route. The only pre-binding
  file operation is the verified byte copy in open-pptx-copy.md; opening itself uses the host MCP.
- If `get_deck_outline` or another PPT MCP call reports that no live document/capability is
  bound, make **no fallback edit or investigation**. State that the live deck must be bound
  and stop. If the request instead names a PPTX file, use open-pptx-copy.md to establish
  the binding through the host opening capability, never through OfficeCLI. `ping` is only a single diagnostic retry after a suspected MCP transport failure;
  it is not a discovery step in a normal edit.
- **An editor name that is visible but answers with the unbound contract means this request has
  no deck bound.** Unbound requests still list the editing and reading tool names as stubs —
  every catalog name except `open_pptx`, `switch_file` and `ping` (for example `get_deck_outline`
  and `apply_ops`) — so presence in the list is not
  evidence of a binding: calling one is a non-retryable "not bound" failure that points you back
  at `open_pptx`. **If such a name is absent from the visible tool list entirely** — a host that
  provides no stubs — that is unbound too. Either way tool availability is re-established per
  message, so rebind rather than investigate — when this session already prepared a working
  copy, its `workingPath` and `requestId` (see the copy receipt in
  open-pptx-copy.md) are still valid, and `open_pptx` on that copy restores the binding.
  Editing calls visible in the session history belong to a request that has already ended and
  are not evidence that this one can edit. The stop-and-ask case above covers a different
  situation: no working copy exists and the user named no file, so there is nothing to reopen.
  Do not reach for the filesystem, shell, a rendering tool, or any other substitute, and do not
  guess an unbound tool's arguments or retry it.
- **How to operate on the deck** comes only from the visible PPT MCP tools and this skill.
  Never use a filesystem reference document, shell, rendering tool, or unrelated tool to infer
  a PPTX operation. A helper's guided error or `describe_ops` is the sole allowed way to
  resolve a missing operation contract.
- **What a new page says** is a separate question, and this boundary does not answer it. When
  a page's content is neither supplied by the user nor already in the deck, retrieving it with
  a research tool is expected — see **New page** below. Retrieval never touches the deck; it
  produces words you then send to a helper like any other.

## Shared execution rule

Every branch follows the same small loop: **confirm scope → minimum read → plan one
transaction → execute → verify → diagnose and repair until the completion gate is met.**
Each repair must address a specific finding from the preceding audit, read, or visual review;
do not replace this with speculative retries.

- Start from `get_deck_outline {detail:"compact"}` and retain the latest session metadata.
  Read only affected pages plus at most one style reference.
- Three reads, three jobs, and they do not substitute for each other.
  **`render_slide` is for style.** It shows a page's composition — which blocks sit side by
  side, what is inside what, how much of the page is used, what type sizes and colours it
  uses — so you can work out what the deck does and whether what you built speaks the same
  language. It is derived, lossy by design, and **never a correctness check**: it carries no
  element ids or exact boxes, and a page can look right in it and still be broken.
  **`read_slide` is for acting.** Ids, exact boxes, full text — the only way to address
  anything for an edit.
  **`check_layout` and the change-scoped audit are for validation.** Overflow, out-of-bounds,
  overlap, collapsed boxes: deterministic geometry, and must be paired with content/state readback when the requested change is semantic. Analyse with the first, act with the second, validate with the third.
- **`render_slide` is not a text reader, and it is not a repeat action.** Across one 65-session
  measurement it ran 167 times and was the single largest cost in the suite. Two misuses
  account for most of that. Reading page titles or wording out of a render — three renders to
  learn what three pages are called — is the wrong tool: the compact outline already carries
  every page's title and text, and `read_slide` carries the full text of one page, both far
  cheaper. A repeated Markdown render needs a concrete style question; it is not another geometry
  check. A clean audit does not override a defect seen in an actual editor screenshot or
  final PPTX rendering; repair a confirmed defect within the requested scope. **Budget: at most three style reads
  before you build, and at most one render after the audit passes.** Beyond that, name the
  specific question the next render will answer; if you cannot, you are looking rather than
  deciding.
- **The operation vocabulary, in full — you already have it, so do not go looking for it.**

  | group | operations |
  | --- | --- |
  | text | `setText` `setFont` `setParagraphFormat` |
  | insert | `addElement` `addTable` `addChart` |
  | element | `deleteElement` `setFill` `setStroke` `setTransform` `setTextAnchor` `setTextBodyProps` `setShapeGeometry` `setShapeAdjust` `setEffects` `setLink` `reorderElement` `groupElements` `ungroupElement` `flipElements` `setConnectorEndpoints` `setPictureSrcRect` `setPictureOpacity` |
  | table | `setTableCell` `tableMerge` `tableStructure` `setTableRowHeight` `setTableColWidth` `setTableCellAnchor` `setTableStyle` `setChart` |
  | slide | `addBlankSlide` `duplicateSlide` `deleteSlide` `moveSlide` `setBackground` `setHidden` `setNotes` `setTransition` `setAnimations` `setAdvanceTime` `addComment` `deleteComment` |
  | deck | `findReplace` `applyTheme` `setSlideSize` `setSections` `addSection` `renameSection` `removeSection` `moveSection` |

  Live editing does not support creating SmartArt or header/footer/date/page-number fields.
  Existing objects remain readable, editable and saveable; do not call removed creation operations.

  Everything a page is built from is one op: **`addElement`** makes a textbox or a shape,
  `addTable` a table, `addChart` a chart. There is no `addText`, `addTextBox`, `addShape`,
  `addRect` or `addLine` — guessing those wastes a round trip and returns an error whose
  advice ("call `get_op_vocabulary`") is already answered by this table.
- Use `describe_ops` for the exact field shape of an operation you are about to send and do
  not already know. Do not call `get_op_vocabulary` — the table above is its whole output —
  and do not read the full model reference or dry-run a transaction to guess routine fields.
  Raw operations use `{op:"addElement", target:{slide:"<slideId>"}, ...fields}`; `op` and the
  fields are at the same level, with no `args` wrapper. `compose_slide` / `append_slide` set
  `target.slide` themselves; extend the returned page with `apply_ops` and its returned id.
  Use the complete examples from `describe_ops`, replacing sample values with the actual target.
- Every write uses the current `expectedRevision`; stop and re-read on a changed document or
  stale revision. Use returned `slideId` values for later structural writes.
- An edit tool reports `auditScope`: **delta** compares the change with its baseline;
  **absolute** reports a newly composed or copied page as it stands. A delta audit lists new or worsened findings and summarizes unchanged or improved
  pre-existing findings separately. `✅ This change introduced no new layout issues` is a completion
  signal for **layout**: do not re-audit the page, do not audit neighbours, and do not treat
  the pre-existing count as work. For audit findings, repair the listed new or worsened issues, classifying each
  as harmful or intentional first; also address other confirmed defects within the requested scope. `check_layout` reports the page's absolute state; run it on
  a page you built or recomposed from scratch, where "introduced nothing new" is not the same
  as "sound". A clean audit is the automated layout gate, not final visual acceptance: it says nothing about
  whether the page reads like the deck, which is a judgement you make from `render_slide`, not
  a check it performs.
- For direct canonical geometry, use the canvas size the deck's outline reports. Never assume
  a fixed aspect ratio.
- Use one primary transaction where one expresses the change. Building a page from a real one
  does not — `duplicate_slide` then `setText` is two, plus a block — so wrap those in
  `begin_ai_run` and commit once, and the run is the undo step rather than each write.
  If verification finds a real defect, make the smallest evidence-guided repair, verify again,
  and repeat as needed. Stop only when the completion
  gate is met or a concrete capability, preservation, or source-content constraint prevents
  a safe repair; report that constraint explicitly.

### Known transaction: precise text replacement

For a wording or number change inside one text element, read the target page and use
`replace_text`. It matches across rich-text runs within a paragraph, preserves the other
runs and paragraphs, and leaves geometry and autofit unchanged. Replacement text inherits
the first matched run's style; choose the narrow phrase or number whose style should carry over.

```json
{
  "expectedRevision": 12,
  "slideIndex": 0,
  "elementId": "e_7",
  "find": "605",
  "replace": "660",
  "expectedOccurrences": 1
}
```

Use the current revision and real target. If the occurrence count differs, re-read instead
of broadening the replacement speculatively. For a full wording replacement that needs more
space, use `replace_text_with_reflow`; it preserves source run formatting and does not enable
shrink. Its size estimate still needs the returned layout audit.

`setText` replaces the supplied paragraph/run structure. A single-run payload does **not**
preserve a multi-run source's formatting. Use it only when deliberately rebuilding that
structure, after `read_slide {slideIndex, detail:"state"}` exposes source paragraphs/runs.
Preserve `srcPara` / `srcRun` when editing the returned structure; omitted styles inherit from
those source indexes, not automatically from the old character positions.

### Translation layout repair strategies

Use these two strategies only after translated text has been written and the returned
audit or page evidence identifies a relevant overflow or obstruction. They belong to
the existing repair loop: at most two repair rounds per translated page, shared with
other repair methods. Do not add a pre-translation layout pass or a separate repair loop.

- **Text-box word wrapping:** for a horizontally overflowing paragraph, explanation or
  source note, first use `apply_ops` with
  `{op:"setTextBodyProps",target:{slide:<page>,el:"<textId>"},props:{wrap:true}}`.
  Preserve the translated wording and box width. Increasing height alone does not enable
  wrapping. Do not enable wrapping indiscriminately on titles, labels or vertical text.
  Increase height only when available space and page geometry support it without clipping
  or obstructing other content; combine wrapping and a supported size adjustment in the
  same repair transaction when the evidence is sufficient. Otherwise inspect the actual
  post-wrap layout before deciding whether another height adjustment is needed.
- **Native-table column redistribution:** applies only to a real `table`, not independent
  text boxes and pictures arranged as columns. Reuse known cell content and widths; read
  the affected page with `read_slide {detail:"state"}` only when this repair needs missing
  table data. Do not pre-read table state on unaffected pages. Borrow width from columns
  with clear spare space, using
  `{op:"setTableColWidth",target:{slide:<page>,el:"<tableId>"},col:<0-based>,wEmu:<integer EMU>}`.
  **The original total table width is a hard constraint:** the sum of all resulting
  `colWidths` must equal the original sum, including after integer-EMU rounding. Compensate
  for rounding in a column with available room. Submit all compensating increases and
  decreases together in one `apply_ops` transaction; never enlarge or scale the whole table,
  even when the page has free space. Preserve its position and wording; do not move pictures.
  Consider merged cells over their full column span. If no width can safely be borrowed,
  stop this strategy and use existing permitted repair methods. Use
  `setTableRowHeight {row,hEmu}` only when a needed height increase has room below.

Use the latest `expectedRevision` and `apply_ops {isolation:"atomic",audit:true}` for
these repair transactions. Confirm `applied` before inspecting the audit. Check whether
the original defect was resolved and whether wrapping or changed column widths caused
vertical overflow, problems in narrowed columns, or obstruction below the table. A delta
audit saying "no new issues" alone does not prove an existing defect disappeared; use
affected-page readback or `check_layout` when needed to resolve that specific question,
not as an unconditional duplicate audit. Verify after the second round too; report any
remaining limitation instead of starting a third round. Existing save rules still apply.

### Font-size advice after choosing a font adjustment

Keep enlargement, wrapping and font adjustment as model-selected alternatives. Only after
choosing font adjustment, call `suggest_font_size` with a numeric `slideIndex`, `elementId`
from `read_slide` and the latest `expectedRevision`. Example:

```json
{"slideIndex":2,"elementId":"<id from read_slide>","expectedRevision":2,"minFontSizePt":14}
```

This read-only tool reuses session font metrics and reflows candidates on a temporary
target copy. It does not change the document or consume a repair round. The lower bound
defaults to 8pt (or the current size if already smaller); raise it for the intended visual
hierarchy. It supports top-level, unrotated horizontal text/shape elements, not groups or
native table cells. Do not ungroup merely to obtain advice.

It uses the current frame unless you supply a proposed full `box:{x,y,cx,cy}` with
`unit:"px"` or `unit:"emu"` (default). It does not enable wrapping or change autofit.
If advice uses a proposed frame, apply that same frame with the font change. Its scope is
text-frame containment, not neighbour collisions or page-wide acceptance.

Choose whether the advice is readable and appropriate; then use the existing operation:
`{op:"setFont",target:{slide:2,el:"<id>"},font:{fontSizePt:<suggestedFontSizePt>}}`.
This sets a uniform size across runs; do not use it when mixed sizes must be preserved.
`status:"no_fit"` means no tested candidate fits within the supplied bounds. Choose another
allowed strategy or report the limitation instead of guessing a size in that same range.
The existing actual-edit audit and two-round repair budget remain unchanged.

### Exact repair-call arguments

For operation contracts, call `describe_ops` with these complete JSON arguments:

```json
{"names":["setTransform","setTextBodyProps","setFont"]}
```

The following `apply_ops` arguments show the complete envelope and the three operation
formats. Include only operations you have chosen; this example does not mandate combining
wrapping, resizing and font reduction. Replace the sample revision with the latest revision,
the slide/id with the read target, and geometry/font values with the intended edit.
Preserve unchanged coordinates from the current page read, not from this example.

```json
{
  "expectedRevision": 0,
  "isolation": "atomic",
  "audit": true,
  "unit": "px",
  "ops": [
    {"op":"setTextBodyProps","target":{"slide":2,"el":"<elementId>"},"props":{"wrap":true}},
    {"op":"setTransform","target":{"slide":2,"el":"<elementId>"},"box":{"x":30,"y":40,"cx":300,"cy":60}},
    {"op":"setFont","target":{"slide":2,"el":"<elementId>"},"font":{"fontSizePt":18}}
  ]
}
```

`names` is an array, not the `ops` field of `describe_ops`. Arrays and objects must be real
JSON types: do not pass `names`/`ops` as serialized array strings or `box`/`font`/`props`/
`target` as serialized object strings. `setTransform` requires all four fields inside
`box`; `cx/cy` are not top-level fields. `unit:"px"` delegates conversion to the tool using
this deck's scale. Font changes use `font.fontSizePt` (pt), not `size`.

Inspect `applied === true` in the actual `apply_ops` result before treating the document
as changed. If `invoke_tool` wraps the result or returns its payload as JSON text, unwrap
and parse that payload first. Outer `success:true` confirms dispatch only; an atomic
rejection with `applied:false` does not consume a successful repair round or establish
that the edit occurred. These are call-contract rules, not an extra final audit step.

## Tool selection

A tool that owns one job end to end — a text replacement that reflows, a card row equalized, a
theme applied, a picture swapped — is both safer and faster than assembling the same change
from raw operations, and it returns its own layout audit. Reach for those first.

There is no tool that builds a page's shape for you. There were: a title with items, a title
with one table, a title with one plot beside a conclusion, each assembled from constants
rather than from the page it took its colours from. They produced pages that were correctly
coloured and wrongly composed, and no set of fixed shapes covers what real decks do — so
composing a page is your job, on the frame you read from the deck. **New page** is that route.

- **Build a new page — summary, agenda, table, chart, or anything else:** compose it with
  `compose_slide` (mid-deck, after a stable `slideId`) or `append_slide` (at the end). There is
  no page-shape helper: the ones that existed built a title-with-items, a title-with-one-table
  and a title-with-one-plot from constants, so on a deck whose pages are composites they came
  out correctly coloured and wrongly composed. You compose instead, on the frame you read from
  the deck — see **New page**. `add_chart_to_slide` and `add_table_to_slide` put a chart or a
  table into a page that already exists, including one you just composed.
- **Insert another custom page in the middle:** use `compose_slide`. Do not construct the page
  from `addBlankSlide` + `addElement` unless `compose_slide` cannot express the requested
  content or returns a concrete guided limitation.
- **A page whose point is one chart or one table:** compose the page, then
  `add_chart_to_slide` / `add_table_to_slide` on it. Both take the data and place the block in
  the page's own card treatment and mark colours — one colour per series, one per slice for a
  pie — so you do not choose chart colours. **Never invent numeric data**: a chart with no
  supplied numbers is not a way to fill an empty half-page, and nothing here will do it for
  you. Send only figures the user gave or the deck already holds.
- **Replace or add a picture:** use `replace_image` to swap the bitmap behind an existing
  picture, keeping its frame; pass `keepSrcRect:true` when the original crop must also stay
  (the default clears it). Use `insert_web_image` to place a new image from a URL; its optional
  `offset` is in canvas px.
  Every other statement in this skill about not touching pictures describes what the *text*
  helpers deliberately leave alone — it is not a rule against editing a picture the user asked
  you to edit.
- **Move or delete an existing page:** use `move_slide` (with a 1-based destination page) or
  `delete_slide` (with the stable page ID). Both preserve the shared revision boundary and avoid
  raw `moveSlide` / `deleteSlide` discovery.
- **Add the same badge, notice, or short annotation to several pages:** use `batch_add_label`.
  Supply the page indexes and words only; it owns a readable single-line badge footprint and finds
  one consistent low-obstruction corner. Treat its returned audit as the layout check: do not re-read
  every target or discover raw geometry after a successful helper response. If it identifies the new
  label itself as defective, report that helper limitation instead of improvising low-level repairs.
- **Replace wording that may wrap or overflow:** use `replace_text_with_reflow` after one target
  page read. It owns the focused text edit, title hierarchy, readable reflow, and any contiguous
  subtitle/date/author flow below an expanded heading; do not discover `setTransform`, text-body
  properties, autofit operations, or coordinate deltas first.
- **Replace reader-facing wording across a deck:** use `find_replace_display_text`. It acts on
  editable display text only, skips already-expanded labels, and never edits pictures. Do not ask
  about URLs, citations, or pictures unless the user explicitly included them in scope. It reports
  `changedPages` and one change-scoped audit across them, which is the layout check for the whole
  rename. Matching is per text run, so it can return `unmatchedElements` for elements whose phrase
  mixed-formatting split across runs; finish each one with a focused edit on that element — read
  the page first and use `setText` for a shape or text box and `setTableCell` for a table, since
  `setTableCell` fails on anything that is not a table. Do not re-run the helper or reach for raw
  `findReplace`.
- **Create content sections:** use `organize_deck_sections` with contiguous P1-based ranges after
  the compact outline. A request to organize a named set of sections is sufficient authority to
  infer a reasonable contiguous partition; do not ask the user how to classify cover, contents,
  or closing pages unless two materially different page orders would result.
- **Apply a whole-deck visual theme:** use `apply_semantic_theme` (`formal-deep-blue`,
  `executive-blue`, or `technology-blue`) rather than discovering a raw theme contract.
- **Normalize headings or make a light clean-up:** use `normalize_title_style` for a reference
  title plus target pages, or `light_cleanup_slides` for a conservative hierarchy/spacing pass.
  Both preserve body text, charts, pictures, and page structure.
- **Equalize a parallel card row:** use `reflow_cards`; omit `cardIds` when one clear card row is
  visible, otherwise send only the returned card ids. Do not guess raw transforms.
- **Split one overloaded content page into two:** decide the two stories first, compose both
  pages, then `delete_slide` the source, under one `begin_ai_run`.
- **Rework how several pages present themselves — a request that permits reorganizing hierarchy,
  cards or whitespace while retaining the facts:** use `refresh_executive_style` with the exact
  target page indexes — see **Broad redesign**.
- **Add one other final page:** use `append_slide`.
- **Every fact on a generated page must have a source.** A page's content comes from the user,
  from the deck, or from retrieval — never from your own prior. This holds for prose as much as
  for numbers: `Never invent numeric data` guards charts, but three confident-sounding market
  claims in `items` are the same failure with nothing to catch them, because a layout audit
  measures geometry and a text assertion only checks that the words you chose are present. If a
  fact cannot be sourced, leave it out and say so; do not soften it into a vaguer sentence that
  reads as sourced.
- **Synthesize rather than transcribe, and nothing now checks that you did.** The page helpers
  used to reject text that could not stay readable; with them gone, an over-long item simply
  overflows or shrinks. Their limits are still the right rule of thumb: for 1–4 items keep a
  heading ≤42 characters and a detail ≤92; for 5–6 use 32 and 56; for 7–8 use 28 and 40; for
  9–10 use 24 and 28; keep a title ≤42, a subtitle ≤80 and a closing ≤96. Match the deck's own
  density rather than these numbers when the two disagree — `render_slide` reports characters
  per block for exactly that comparison — and `render_slide` the page you composed to see
  whether the text you wrote actually fits the boxes you gave it.
- **Requests with no helper — send these ops through `apply_ops` directly.** They are named
  here so you do not spend a planning round discovering them; each still needs the current
  `expectedRevision`, and `describe_ops` gives the exact field shape for the one you use.

  | Request | Op |
  | --- | --- |
  | Speaker notes | `setNotes` |
  | Add or remove a comment | `addComment` / `deleteComment` |
  | Hide or unhide a page in the show | `setHidden` |
  | Slide transition or auto-advance | `setTransition` / `setAdvanceTime` |
  | Change deck aspect ratio or page size | `setSlideSize` |
  | Add or delete table rows/columns, merge cells | `tableStructure` / `tableMerge` |
  | Change the numbers or categories in an existing chart | `setChart` |
  | Delete an element | `deleteElement` |
  | Recolour or restroke one element | `setFill` / `setStroke` |
  | Hyperlink | `setLink` |
  | Group or ungroup | `groupElements` / `ungroupElement` |
  | Page background only | `setBackground` |

  `setChart` edits a chart already on the page; it does not create one. Rewriting chart numbers
  is a data change, so the figures must come from the user or the deck like any other fact.
- For every route above, call compact outline, read only the required target/style page(s)
  with `read_slide`, then call the helper. For helper arguments use its visible tool schema or guided error;
  `describe_ops` accepts canonical operation names only, never helper names. Do not call `get_op_vocabulary` and do not probe unrelated raw operations first.
- Read only the routed skill references needed for this edit; never inspect implementation
  source or local runtime configuration to guess tool contracts during a normal edit.
  The live MCP response and a narrow `describe_ops` call are authoritative; the references are
  fallback documentation only when a guided error leaves a specific unresolved contract detail.

## Route the request

The shared loop above covers every route. These four spend work **before** the write and
**after** it, because their bottleneck is not the operation: it is deciding what the page
should contain, how it should be composed, and how far the change may go — none of which an
operation contract answers. They all run the same arc: **look at what is there → build →
look at what you built → repair.** The two routes after them are single-shot and need
neither end of it.

### New page

Only this route can introduce facts the deck does not already hold, so it starts by asking
where the content comes from, and it ends by looking at what it built.

1. **Settle the content's source before anything else.** Exactly one of:
   **(a)** the user supplied it — use their words and figures as given;
   **(b)** the deck holds it — take it from the outline, or read the one page that carries it;
   **(c)** neither — the content must be retrieved. Most requests are (a) or (b); recognizing
   that costs nothing, and only (c) does further work.
2. **For (c), retrieve before composing.** Use a research capability available in this session,
   then say in your reply which facts came from retrieval. Do not skip this and write from your
   own prior — a page of plausible unsourced claims passes every check this system has.
3. **Read the deck's design language off two or three pages — three is the budget, not a
   suggestion.** `render_slide` two or three ordinary content pages — not the cover, not a
   chapter divider — and work out what the deck does *as a rule*, which is a judgement no tool
   makes for you. Stop at three and build: a fourth page tells you almost nothing the first
   three did not, and this step is now where the time goes. One session rendered **nine** pages
   and spent 500 seconds before its first write, which is most of a ten-minute budget spent
   looking. If three pages disagree, that disagreement *is* the answer — the deck has no single
   rule there, so pick the one closest to your content and say which page you followed. What to
   look for:
   - **the frame**: where the title sits and how it is set, the left and right margins, where
     body content starts and stops, whether there is a footer or source line.
   - **the density**: elements per page, how much of the height the body uses, and the
     characters-per-block figure in the render. Around 5 means a mosaic of small labels;
     around 20 means a few wordier blocks. Putting your content into the wrong one of those
     reads as foreign however well the colours match.
   - **how things are presented**: the type ladder, whether a figure is a large accent number
     inside a panel or a phrase inline in body text, whether pages carry charts, tables or
     neither, whether content sits on cards or straight on the ground.
   - **what is the rule and what is one page's choice.** Two or three pages tell these apart:
     the margins, the title setting, the type ladder and the card treatment hold across a
     deck, while the column count and whether a page carries a chart change page to page. Copy
     the rules; do not copy one page's choices.

   Then `read_slide` one of those pages for the exact values you will build with — the margin
   in px, the title's box, the card's fill and stroke, the real point sizes. The render gives
   percentages and names, which is what you judge with; the read gives numbers, which is what
   you build with. Skip all of this only for a title-plus-a-few-items page on a deck whose
   pages are that same shape.
4. **Reduce to what the page will say.** Retrieved material is raw; a page is not. Pick the few
   points that carry the message, and shape them to the grid you just read rather than to a
   number of items you picked first.
5. **Compose the page for the content you have, in the language you just read.** The point is
   not to reproduce any one page — it is to speak the deck's design language with your own
   content. `compose_slide` after a stable `slideId`, or `append_slide` at the end. You own the
   geometry:
   - **Lay the page out in the pixels you just read.** Every canonical geometry field is px, so
     you send the same numbers you just read and the tool converts them against this deck's own
     factor; `unit:"px"` is accepted and equivalent to omitting it. Font size is always
     `fontSize` in px — the same coordinate space as geometry (`fontSizePt` is a pt escape hatch;
     passing both is an error). `describe_ops` restates all of this
     with the signatures. A run or paragraph field the engine does not read is dropped rather
     than refused, so check the response for `ignoredFields` — it names what was dropped and
     where, and it is why a run can come back with its colour applied and its size not.
   - **Separate measurements from suggestions in the frame values.** `render_slide`
     reports **style values** for the page. A detected title's size is measured, while its
     alignment is inferred. **Measured dominant text** is a character-weighted size, not an
     identified heading or detail role. **Suggested sizes** for heading/detail/subtitle are
     derived from the detected title or explicitly use a default 37.3px title when detection
     fails; they are not the deck's observed role sizes and need not be copied. A missing
     title means unknown, not proof of a cover or divider. Use the page's type ladder and a
     focused `read_slide` if actual role sizes are needed. Inherit observed title size and
     frame geometry where they fit; treat inferred values and defaults as design suggestions.
   - **Space the text the way the page does.** `render_slide` reports the page's measured
     **line spacing** and **paragraph gap** on the line below the frame values. Several
     paragraphs inside one box are flush and single-spaced unless you say otherwise, which
     reads as a wall of text next to a deck that breathes: on a new element set
     `lineHeight` (%, 100 = single) and `spaceAfter` (pt) on the paragraphs, and on an
     existing one use `setParagraphFormat` with `lineSpacingPct` / `spaceAfterPt`. The two
     spellings are not interchangeable — the wrong one is dropped without applying. When you
     stack separate boxes instead, the same rhythm is the y gap you leave between them.
   - **A box is as tall as its text.** Size each text box to the text it holds; do not stretch
     one to span a region so it doubles as a section band. A 248px-tall box holding a single
     heading line is mostly empty, but its geometry is real: anything placed in that space
     overlaps it, and the audit reports it — correctly — as an overlap. When a section needs a
     visible field behind it, add a shape for it and `reorderElement` it behind, then keep the
     heading box its own size.
   - Match its density. A page at 5 characters per block is a mosaic of small labels; one at 20
     is a few wordier blocks. Content put into the wrong one of those reads as foreign however
     well the colours match.
   - A block whose point is data goes in with `add_chart_to_slide` or `add_table_to_slide`
     after the page exists — they take the page's own card treatment and mark colours.
   - `duplicate_slide {clearText:true}` **only when the new page is another of the same kind**
     — a second product page beside an existing one, one more region in a series. Then
     `render_slide` the duplicate for its slots, `read_slide` for their ids, and `setText` each,
     deciding every slot first: a slot that captions a KPI figure is not an item slot. Do not
     reach for this to get the deck's style in general — it copies one page's composition, so
     used by default it clones the deck and forces content into slots cut for something else.

   Append means **after the current last page**, including after a Thank You page — do not
   replace it, deduplicate, or re-ask a placement the user already gave. A composed page is
   several writes, so wrap them in `begin_ai_run` / `commit_ai_run`.
6. **Validate, then judge.** Two separate things, in this order.
   - **`check_layout` the page you composed.** A page built from scratch needs its absolute
     state checked, not just "this transaction introduced nothing new" — you wrote every box on
     it. Repair overflow, out-of-bounds, overlap and any collapsed box before anything else.
   - **Then `render_slide` it and compare with what you read in step 3**: element count, bands
     used, the type ladder, how figures are presented, and whether the title, margins and card
     treatment are the values the frame gave you. A page can pass the audit and still be a
     different kind of page from the deck's. This comparison is a judgement you make, not a
     check the render performs — it will not tell you the page is wrong, it will show you what
     the page is.

   Repair and repeat. `add_chart_to_slide` / `add_table_to_slide` fill a gap when you have data
   for it.

### Merge pages

1. `render_slide` each source page, then `read_slide` the ones whose content you need. The
   render is what tells you which page carries the message and how each presents it.
2. **Decide the retained message, and say what is being dropped.** A merge is a judgement about
   which facts survive at a smaller size — it is not concatenation. Two pages of items rarely
   become one page of every item; if everything must survive, the pages should not be merged and
   you should say so rather than produce an unreadable page.
3. **Build the merged page**, then remove the sources. Compose it on the frame you read in
   step 1, `delete_slide` the source pages, and wrap the whole thing in `begin_ai_run` /
   `commit_ai_run` so it is one undo step rather than several. Splitting is the same judgement
   inverted: decide the two stories first, compose both, then delete the source.
4. `check_layout` the merged page, repair what it reports, then `render_slide` it and compare
   with the sources you rendered in step 1.

### Broad redesign

1. **Confirm the exact page range**, then `render_slide` those pages. `refresh_executive_style`
   does not authorize touching pages outside the range, and without a before you cannot say
   afterwards whether the range improved or merely changed.
2. **Fix the amplitude before calling.** This route may reorganize hierarchy, card rows and
   whitespace. It may not change facts, and it may not impose a heading system of its own — the
   helper takes the deck's. If what the user wants requires new or altered facts, that is a
   different request; handle it as one.
3. Call `refresh_executive_style` with the page indexes and act only on introduced audit findings.
4. Act on the returned audit's introduced findings first, then `render_slide` each touched
   page and judge it. The audit is what decides the pages are sound; the render is what tells
   you whether the restyle actually improved them, which no audit can report.

### Batch style edit

1. Route by what is being made consistent: repeated labels to `batch_add_label`, heading
   consistency to `normalize_title_style` (plus one reference page), a conservative
   hierarchy/spacing pass to `light_cleanup_slides`, a parallel card row to `reflow_cards`,
   deck-wide wording to `find_replace_display_text`, a visual theme to `apply_semantic_theme`,
   sections to `organize_deck_sections`. Read only the target pages.
2. These helpers are mandatory before `apply_ops` or `execute_slide_script`. A batch request is
   one transaction each, not a per-page loop.
3. Inspect the returned change-scoped audit and repair only confirmed defects inside the
   requested scope. If `reflow_cards` refuses because a text box spans two cards or is wider
   than the card it covers, that refusal is correct — move the row with `execute_slide_script`
   instead, and never repair it by writing text boxes to zero size.
4. The returned audit decides whether the pages are sound. These helpers change presentation
   though, so also `render_slide` one or two of them: an audit passes a page whose hierarchy
   the pass flattened.

### Precise content edit

Confirm the page and element from the compact outline, then use the known `replace_text` transaction
above. Do not call `ping` or any non-PPT tool while the outline shows the live deck.

### Text replacement

`replace_text_with_reflow` owns the downstream flow. Do not shift a subtitle, date or author by
hand afterwards.

## Shared-session rules

- User-facing pages are P1-based; tool `slideIndex` values are 0-based.
- Prepare the edit before `begin_ai_run` → edits → `commit_ai_run`; use a run also for
  tentative edits that may need discarding. Set `timeoutMs` for the expected work (default
  5 minutes, maximum 30 minutes), and retain the returned `aiRun.deadline` in Unix ms.
  `cancel_ai_run` deliberately rolls back unfinished work. A single final atomic edit needs
  no wrapper.
- Every read exposes `session-meta.aiRun`. `rolled_back` means the run's edits were cancelled,
  never auto-committed. After automatic rollback, re-read the actual deck, revise the plan,
  and call `begin_ai_run {expectedRevision, acknowledgeRollback:true}` to resume deliberately.
  Merely refreshing the revision does not authorize continuing a discarded transaction.
- Use `undo`, `redo`, or an AI-run snapshot (`list_ai_snapshots` then `restore_ai_snapshot`)
  only to deliberately recover the agent's own change. Re-read first and never use shared
  history to erase a concurrent human edit.
- A live MCP session represents one deck. Handle multiple decks sequentially; never
  interleave mutations from different documents.

## When the request is ambiguous

Ask only when the missing choice would lead to **materially different work** and no candidate
dominates. Under mild ambiguity, choose the dominant match, make one reversible change, and say
in your reply what you picked and why — that is more useful than a question, because the user
can see the result and correct it in one step.

Measured on one 67-case run, five sessions stopped to ask where a dominant match existed and
produced nothing at all: a page with twenty-odd picture-like objects where only one was an
independent banner; "those cards" on a page whose four panels shared one visual treatment;
"that group of icons" where four KPI cards were plainly the salient group; a decoration named
by its corner. In each, one reversible edit plus a sentence naming the target would have
delivered the work.

Do ask when the answer is genuinely absent rather than merely unstated — figures nobody
supplied and the deck does not hold, or two readings that produce different decks. **Never
invent the missing fact instead of asking**; that failure is worse than the question.

## Verify and finish

- Check `applied`, `status`, and `failures` **before** reading the audit. `rejected` or
  `applied:false` means no successful edit; `partial` means some operations failed;
  `dry_run` only validates a plan. An unchanged page's clean audit cannot prove an edit happened.
- `read_slide {slideIndex, detail:"state"}` returns full source paragraphs/runs, chart data,
  notes, hidden state, transitions/advance time, header/footer and comments with authorId/idx.
  Use it before editing these states and to verify the intended result afterwards.
- An audit marked **Inconclusive** is not a pass. Complete the missing comparison;
  do not interpret a truncated or unavailable result as proof that nothing changed.

- Quality, not the number of transactions, determines completion. For every touched page,
  resolve harmful overflow, out-of-bounds content, and unintended overlap **that your change
  introduced**; a finding the source page already had is not part of the request unless the
  user asked for it.
  Re-read after a repair whenever identity, text, or geometry is in doubt.
- For harmful text overflow, prefer enlarging or reflowing the text box, then moving nearby
  elements, then an explicit and readable font-size reduction. `autofit:"shrink"` is a
  deliberate user-accepted trade-off, never the default repair for an audit finding.
- Inspect the returned `layoutAudit` for every touched page, and act on its introduced
  or worsened findings only when `auditScope:"delta"`. An absolute audit
  includes the full page state, including inherited issues on a duplicate. A change-scoped audit already covers **every page that write touched** —
  including a deck-wide rename, which lists them in `changedPages` — so once it reports
  `✅ This change introduced no new layout issues`, the automated geometry check is
  **done**. Finish after the requested semantic changes, any confirmed visual defects, and
  the applicable saving/delivery gate are satisfied. Do not re-run `check_layout` over those pages to confirm it; that
  returns the page's absolute state, re-raises the pre-existing findings the audit just
  excluded, and is how a finished edit turns back into an open repair loop.
  **A page you composed from scratch is the exception**, and the reason is the same one: it has
  no pre-existing findings to re-raise, because you wrote every box on it. There, "introduced
  nothing new" is not the same as "sound" — run `check_layout` on it once and repair what it
  reports.
  `apply_semantic_theme` returns one deck-wide change-scoped audit and
  `organize_deck_sections` states that sections change no geometry. `execute_slide_script`,
  `append_slide`, `compose_slide`, `add_chart_to_slide`, `add_table_to_slide`,
  `duplicate_slide`, `move_slide`, and image edits include it
  automatically; `apply_ops` includes it when sent with `audit:true`. Do not issue a
  redundant `check_layout` after an edit whose returned audit is conclusive. A newly composed
  page or a specific defect revealed by later content/visual evidence warrants a targeted check.
- **The audit checks layout; state readback checks semantics.** Layout audit is deterministic
  geometry — overflow, out-of-bounds, overlap, collapsed boxes — and cannot verify wording, chart values, notes, comments, hidden state, transitions, or persistence. `render_slide` is derived and lossy by design: it answers
  "what is this page like", which is what you need to judge style and composition, and it
  cannot answer "is this page broken". A page can read well in the render and fail the audit,
  or pass the audit and be a different kind of page from the deck's, so neither substitutes for
  the other. When the request has a visual or design-quality goal, validate with the audit and
  then judge with the render — and say which you did rather than calling an edit visually
  verified, since the render is a structural picture, not pixels: it will not settle a question
  about colour harmony or a specific glyph.
- If an issue cannot be safely repaired because the MCP lacks the needed operation, the source
  content must be preserved, or a rendering capability is unavailable, state the exact issue
  and limitation. Do not present the edit as fully verified.
- Mutations update a recoverable working version. For an already-bound document, call
  `save_pptx` when the user requests saving. For a file-copy task, save the verified edits
  to the bound output copy and deliver that PPTX, unless the user requested preview/no-save.
  Never save the original input. A committed AI run is not evidence of file persistence.
- Live completion reports the changed pages, semantic/layout verification and actual save
  status. Do not use the HTML generation delivery-summary skeleton or claim that Markdown
  `render_slide` is a pixel screenshot. Do not send the initial unedited copy as a result.
- Notes on a Live deck use `read_slide {detail:"state"}` and the canonical `setNotes`
  operation, followed by state readback. Additional research may prepare content, but
  same-document writes remain serialized with the latest revision.

## References

- [Live PPTX model](../live-pptx-model.md) — session metadata, slides, elements,
  units, IDs, targets, text, operations, and audit semantics.
