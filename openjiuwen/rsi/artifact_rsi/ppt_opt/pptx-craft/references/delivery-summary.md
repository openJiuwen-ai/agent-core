> Scope: generated / edited / repaired / beautified / exported PPTX only. Live PPTX editing, including saved output copies, uses the completion contract in [Live editing](routes/edit-live-pptx.md); it does not use this skeleton.

# Delivery Summary Reference

Use this reference only after `pptx-craft` successfully delivers a generated, edited, repaired, beautified, or exported PPTX. It fixes the final visible assistant reply to a PPT-specific, authoritative literal PPT delivery skeleton.

This file is the compact authority for the skeleton, field mapping, and path rules. `SKILL.md` frontmatter is only the skill trigger description; if another document differs from this skeleton or its field/path rules, this reference wins.

Final output rule: after PPTX delivery completes, fill this skeleton in the visible final assistant message. Do not update todo, call `skill_complete`, emit transition prose. Do not create a summary script, summary JSON, `{output_dir}/delivery-summary.md`, summary todo, or summary subagent. The next visible message must start with `以下是完成情况概要：`. The completed skeleton must appear exactly once in the visible final body, not in reasoning, drafts, tool output, or `skill_complete.report`. Do not reopen or scan `outline.md` or the PPTX for richer text. Use workflow-held fields only; missing = `未提供` / `无`. Target final output within 30 seconds after PPTX delivery completes.

## Skeleton

Copy this markdown block verbatim and replace only `{...}` placeholders. Chinese is fixed. No `##` / `###` headings. `核心内容` normally has three bullets; if the deck has fewer than three pages, keep only real pages.

```markdown
以下是完成情况概要：

✅ 已完成：{任务名称}

已处理：{处理动作}演示文稿《{文件名}》，共 {总页数} 页。
产物概括：{结构概括}
门禁校验：{门禁校验说明}

**📌 本次执行口径**
📁 输入来源：{输入来源}
📊 页面范围：{页面范围}
🎨 设计口径：{设计口径}
🖼️ 图片策略：{图片策略}
⏭️ 未处理内容：{未处理内容}

**🎯 核心内容**
- P{页码}：{页面标题} - {核心表达}
- P{页码}：{页面标题} - {核心表达}
- P{页码}：{页面标题} - {核心表达}

**⚠️ 重点提醒**
- 版式：{布局门禁状态}
- 字体：{字体嵌入或降级状态}
- 备注：{演讲备注状态}

**📁 文件变更**

| 类型 | 内容 |
|---|---|
| 新增 | {新增产物} |
| 更新 | {更新内容} |
| 保留 | {保留内容} |
| 未自动处理 | {未自动处理项} |

**✅ 建议校对**
1. {校对项}
2. {校对项}
3. {校对项}

**🔄 你可以继续让我**
- {后续动作}
- {后续动作}
- {后续动作}
```

Allowed visible sections are exactly the lead-in line, completion line, three labeled lines, and these six bold emoji sections: `**📌 本次执行口径**` / `**🎯 核心内容**` / `**⚠️ 重点提醒**` / `**📁 文件变更**` / `**✅ 建议校对**` / `**🔄 你可以继续让我**`.

## Field Mapping

Fill placeholders from state already known before/during delivery. Do not generate an evidence file. Missing primary fields = `未提供`; optional empty fields = `无`.

| Placeholder | Source / rule |
|---|---|
| `{任务名称}` | Route task type, e.g. `PPT 生成`, `PPT 编辑修复`, `PPTX 导出`, `PPT 美化`. |
| `{处理动作}` | Verb before `演示文稿`, e.g. `生成`, `编辑修复`, `美化`, `导出`, `更新备注的`. |
| `{文件名}` | Final PPTX basename only, never an absolute path. |
| `{总页数}` | Known planned count from `{total_pages}` / `outline.md`. Main Agent does not count slides from the file. |
| `{结构概括}` | One short known structure sentence; no post-delivery reread. |
| `{输入来源}` | User topic/request, source basenames, original PPTX, template pack, or `用户主题与对话要求`. |
| `{页面范围}` | Full run uses `P1-P{总页数}`; edit/repair mentions edited pages plus full re-export. |
| `{设计口径}` | Known `style_id` and visual constraints. |
| `{图片策略}` | Known image route: no images, local/document/AI/network images, or unavailable mapping. |
| `{未处理内容}` | Known skipped item, unavailable image, missing notes, delivery issue, or `无`. |
| `{页码}` | Real known page number only. |
| `{页面标题}` | Already-known page title from planning or page task. Unknown = `未提供`. |
| `{核心表达}` | Known page role/main message. Unknown = `未提供`. |
| `{布局门禁状态}` | Per-page `check_layout` / `layoutAudit` run by main agent, plus `save_pptx` success. Report the actual checked pages and any incomplete pages; do not claim a check that did not run. |
| `{字体嵌入或降级状态}` | Embedded fonts, disabled embedding, or fallback risk. |
| `{演讲备注状态}` | Notes route result, or `未请求演讲备注`. |
| `{新增产物}` | Final PPTX basename and key artifact kinds; see path rules below. |
| `{更新内容}` | Edited pages, recomposed pages (exhibit id), re-saved PPTX, per-page notes, fixed files, or `无`. |
| `{保留内容}` | Source materials, unchanged pages, original structure, template assets, or `无`. |
| `{未自动处理项}` | Manual follow-up, skipped item, delivery issue, or `无`. |
| `{校对项}` | Three generic page-scoped checks; use defaults if unknown. |
| `{后续动作}` | Three next actions: style, compression, notes, tone, or export variants. |
| `delivery_status` | In-memory delivery state: exactly one of `sent`, `unavailable`, or `failed`. |
| `delivery_path` | Final PPTX absolute path, visible only for `unavailable` / `failed`. |
| `delivery_error` | Delivery error for `failed`, otherwise `无`. |

## Path Rules

- When the file delivery tool succeeds (`delivery_status = sent`), the summary must not contain `文件位置` or any absolute path. The platform appends file location automatically. This is the "file delivery tool succeeds" rule.
- For `delivery_status = sent`, `delivery_path` is in-memory state only. Do not copy it into visible final text.
- When `delivery_status` is `unavailable` or `failed`, put `delivery_path` only in `文件变更 / 新增`; do not add a separate `文件位置` line or free-form path sentence.
- The `文件变更` table always has exactly four rows: `新增`, `更新`, `保留`, `未自动处理`. Use `更新`, not `修改`.
- Mention artifact names or relative artifact kinds when delivery is `sent`; for the deck itself, name the PPTX and, when useful, summarize the page plan as the page count plus each page's title (and any unfinished pages). Cross-deck differentiation is guaranteed page-side (via the session delta passed at dispatch), so state it as such rather than implying a main-side comparison ran.
- `sent` allows zero absolute paths; `unavailable` / `failed` allow exactly one absolute path, equal to `delivery_path`, in `文件变更 / 新增`.
- The summary registers deliverables only — never pipeline intermediates. Do not list or name SVG, chart spec, conversion trace, or render PNG/MD artifacts, and do not attach them as file cards; they stay in `{output_dir}` for diagnosis. This applies with extra force to the image-to-PPT route, whose only deliverable is the editable PPTX (see [图片转可编辑 PPT](./routes/image-to-pptx.md) §交付产物口径).
- "Deliverable" means the final PPTX, whether the run produced one file or several. A merged multi-image deck registers one PPTX; a split run registers its `{N}` PPTX files, summarized as their own file names (e.g. `架构图.pptx … 流程图.pptx`) on a single line. Per-image SVG, trace, and render artifacts are intermediates in both shapes and never increase the registered count — a 5-image split run lists 5 PPTX, never 10 files.
- When a run produces one deliverable (for example a single-slide image-to-PPT conversion), that PPTX is the only item entered under `新增`; `更新` / `保留` / `未自动处理` are `无` unless the user actually has state there. Do not pad the table with intermediate artifacts.

## Selection Rules

- `核心内容` uses real page numbers. Prefer cover/main thesis, important content pages, and conclusion/ending. For edit routes, edited pages come first.
- Decks with fewer than three pages output fewer bullets. Do not invent pages.
- With no page detail, use `未提供`; do not fabricate titles or claims.
- Failed export, failed validation, or failed required template/layout gate is not a successful delivery; do not emit the delivery summary.
- Summary wording stays PPT/PPTX oriented and must not mention unrelated data-processing route vocabulary or non-PPT artifacts.
