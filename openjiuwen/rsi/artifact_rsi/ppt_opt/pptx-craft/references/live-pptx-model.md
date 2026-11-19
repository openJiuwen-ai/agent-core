# Live PPTX model

This is the semantic model exposed by the live PPT MCP. It describes the current deck
projection and mutation contract; it is not OOXML, a filesystem format, or a second
source of truth. The current MCP responses and `describe_ops` contracts remain authoritative
when a detail differs from this reference.

## 1. Session envelope

Successful deck reads and most mutation replies append a `<session-meta>` block to their
text content. Error replies and operation-documentation tools may omit it:

```text
<session-meta>
{
  "documentId": "opaque document identity",
  "revision": 42,
  "stateId": "opaque working-state identity",
  "fingerprint": "opaque content fingerprint",
  "aiRun": { "status": "idle" }
}
</session-meta>
```

- `documentId` identifies the one bound deck. A different value is a hard stop: do not
  use a prior page index, element ID, or revision with it.
- `revision` is a monotonic optimistic-concurrency value. Every mutation requires the
  latest value as `expectedRevision`.
- `stateId` and `fingerprint` identify a particular working state. Treat both as opaque;
  do not construct or edit them.
- `aiRun`, when present, describes this capability's run. Its status is `idle`, `active`,
  `committed`, or `rolled_back`; an active run includes `runId` and `deadline` in Unix ms.
  See section 8 for rollback acknowledgement.
- An applied edit changes the working version. `save_pptx` is the explicit persistence
  operation and must use the current revision. For an already-bound document, call it when the user requests saving. For a prepared
  output-copy task, saving the copy is part of delivery unless the user requested no-save.

## 2. Deck and slide projection

`get_deck_outline` returns a compact or element-level textual projection. These interfaces
summarize information conveyed in that text; they are not the JSON response shape:

```ts
interface DeckProjection {
  sizePx: { cx: number; cy: number };
  revision: number;
  slides: SlideRef[];
}

interface SlideRef {
  pageLabel: `P${number}`;   // user-facing, one-based
  slideIndex: number;        // tool-facing, zero-based
  slideId?: string;          // durable `s_*` identity when returned
}
```

- Start with `detail:"compact"` for page count, text summaries, and style hints.
- Use `detail:"elements", slides:[...]` for selected page IDs and px boxes.
- `read_slide` supports `detail:"elements"` (default) for text and rendered geometry,
  and `detail:"state"` for full source paragraphs/runs, chart data, notes, hidden state,
  comments with authorId/idx, transitions, advance time, and header/footer.
- `render_slide` returns a derived Markdown composition view for style comparison.
  Use `read_slide` for exact editing coordinates and element addressing.
- The outline header gives the authoritative deck canvas in px. Never assume a fixed aspect ratio.

## 3. Geometry and units

Coordinate units depend on the tool and field:

| Context | Fields | Unit |
|---|---|---|
| `read_slide` and `execute_slide_script` | `x`, `y`, `w`, `h` | rendered page pixels |
| `apply_ops`, `compose_slide`, `append_slide` | `box` / `offset` / `absBox` `{x,y,cx,cy}` | canvas px |
| `setSlideSize` | `cx`, `cy` | canvas px (`1280×720` is standard 16:9) |
| `setStroke`, `setTableStyle.edit` | `width`, `borderWidth` | canvas px |
| `setTableRowHeight`, `setTableColWidth` | `h`, `w` | canvas px |
| `addElement.bodyPr`, `setTextBodyProps.props` | `insets` | canvas px |
| `add_chart_to_slide`, `add_table_to_slide` | `region` `{x,y,w,h}` | full-canvas fractions, 0..1 |
| `setFont` | `font.fontSizePt` | points |
| text run; script `setStyle` | `fontSize` | canvas px, always — `unit` never touches fonts; `fontSizePt` is a pt escape hatch (passing both is an error) |
| script `setStroke` | `widthPt` | points |

The origin is the upper-left corner. Canonical boxes use nested `x/y/cx/cy`, where `cx/cy`
are width/height; do not send separate top-level `x/y/w/h` fields. For raw-op tools, `unit:"px"`
is accepted and equivalent to omitting it. The tool performs the conversion, so do not also
multiply those values yourself.

For `region`, x/w are fractions of canvas width and y/h of canvas height. The region must
fit inside the page and cannot be combined with `replaceElementId`.

## 4. Elements

The default `read_slide` inventory is formatted text based on flattened renderable elements.
Its semantic fields, also available to `execute_slide_script`, are:

```ts
interface ElementProjection {
  id: string;
  type: 'shape' | 'text' | 'picture' | 'table' | 'chart' | 'group' | string;
  text: string;
  x: number; y: number; w: number; h: number; rotation: number;
  fontSizePt?: number;
  autofit?: 'none' | 'shrink' | 'resize';
  fontScale?: number;
  fill?: `#${string}`;
  textColor?: `#${string}`;
  strokeColor?: `#${string}`;
  inGroup?: boolean;
  groupId?: string;
  locked?: boolean;
}
```

- `text` joins text runs; table cells are represented row by row. It is useful for
  discovery, not a write payload.
- A `locked` element is inherited decoration and read-only.
- Direct children of a top-level group expose `groupId` and can be edited through that
  group. Nested group children are read-only until the containing structure changes.
- Picture and chart color details may be unavailable in the projection; do not infer them
  from a missing color field.

## 5. Identity and targets

Element IDs are durable whenever the deck carries a creation ID. The legacy `e_<number>`
form can remain an alias during a live session, but after save/reopen the deck must be read
again before addressing elements. Additive operations return `created` IDs; structural
records can return `slideId`.

The canonical target identifies exactly one page or one master/layout part:

```ts
type Target =
  | { slide: number | `s_${string}`; el?: string }
  | { part: string; el?: string };

interface CanonicalOp {
  op: string;
  target?: Target;
  group?: string;
  unit?: 'emu' | 'px';
  [field: string]: unknown;
}
```

- Use `target.slide` for ordinary page work and `target.el` for an element operation.
- Use `target.part` only when the operation supports master/layout targets and the part
  path was returned by the MCP. Do not guess a part path.
- Put the parent group ID in top-level `group` for a direct group child when required.
  `target.group` is a tolerated compatibility alias, not the canonical form.
- Put operation-specific fields beside `op` and `target`, with no `args`/`payload` wrapper.
  Deck-wide operations generally omit `target`; their signatures specify any scope fields.
- `compose_slide` and `append_slide` create a page and inject `target.slide` into every
  supplied operation. Omit the page target there. To modify that page later, use its returned
  `slideId` with `apply_ops` or a suitable helper; another composition call creates another page.

## 6. Text, style, and media payloads

For a precise wording/number edit, prefer `replace_text {slideIndex,elementId,find,replace,expectedOccurrences?,expectedRevision}`. It preserves surrounding runs and paragraph structure.

Full `setText` replacement uses paragraphs and runs and deliberately replaces that structure; a single run does not preserve mixed formatting:

```json
{
  "op": "setText",
  "target": { "slide": 0, "el": "e_title" },
  "paragraphs": [
    { "runs": [{ "text": "Quarterly plan", "bold": true, "color": "#1F2937" }], "align": "left" }
  ]
}
```

Each paragraph requires a `runs` array. Use `setFont` with a `font` object for a patch:

```json
{
  "op": "setFont",
  "target": { "slide": 0, "el": "e_title" },
  "font": { "fontFamily": "Arial", "fontSizePt": 28, "bold": true }
}
```

Common element payload shapes:

```json
{ "op": "setTransform", "target": { "slide": 0, "el": "e_card" }, "box": { "x": 96, "y": 48, "cx": 480, "cy": 96 } }
{ "op": "setFill", "target": { "slide": 0, "el": "e_card" }, "fill": "#2E5A8F" }
{ "op": "addElement", "target": { "slide": 0 }, "kind": "textbox", "offset": { "x": 96, "y": 48, "cx": 480, "cy": 96 }, "paragraphs": [{ "runs": [{ "text": "New text" }] }] }
```

`addElement` uses `kind` and `offset` in canvas px; do not send `type` or
separate pixel `x/y/w/h` fields. Its `bodyPr.anchor` uses `t/ctr/b`, whereas `setTextAnchor`
uses `top/middle/bottom`. New paragraphs use `lineHeight` (%), `spaceBefore/spaceAfter` (pt);
text edits use `lineSpacingPct`, `spaceBeforePt/spaceAfterPt`. Read `describe_ops` for the
requested operation's exact fields and examples.

Use `insert_web_image` and `replace_image` for URL-based image content. Image insertion's
optional `offset` is in canvas px. Omitted placement fits and centers the image within the canvas;
it does not search for free space. `replace_image` keeps the frame but clears the old crop
by default; pass `keepSrcRect:true` to retain the crop fractions.

For `light_cleanup_slides` and `refresh_executive_style`, `styleFrom` is a stable slideId,
not a page label or style name. Omit it for automatic selection. Unknown explicit ids are
rejected; `styleFromSlideId` and `styleFromPage` report the reference actually used.

## 7. Operation groups

`apply_ops` accepts one to fifty canonical operations:

```ts
interface ApplyOpsRequest {
  expectedRevision: number;
  ops: CanonicalOp[];
  isolation?: 'atomic' | 'per_op';
  dry_run?: boolean;
  audit?: boolean;
  unit?: 'emu' | 'px';
}
```

| Group | Examples | Notes |
|---|---|---|
| Text | `setText`, `setFont`, `setParagraphFormat` | Element target required. |
| Element | `setFill`, `setStroke`, `setTransform`, `reorderElement`, `groupElements` | Use an element ID; group operations have their documented target rules. |
| Insert | `addElement`, `addTable`, `addChart` | Offsets are in canvas px. |
| Table/chart | `setTableCell`, `tableMerge`, `tableStructure`, `setChart` | Target the existing table or chart. |
| Slide | `addBlankSlide`, `duplicateSlide`, `deleteSlide`, `moveSlide`, `setBackground` | Structural operations shift numeric indexes. |
| Deck | `applyTheme`, `findReplace`, `setSlideSize`, `setSections` | Scope is the whole deck; use deliberately. |

Important structural forms:

```json
{ "op": "addBlankSlide", "target": { "slide": 0 } }
{ "op": "moveSlide", "target": { "slide": 3 }, "to": 1 }
{ "op": "applyTheme", "name": "New theme", "colors": { "dk1": "#111111", "lt1": "#FFFFFF", "accent1": "#2E5A8F" } }
```

`addBlankSlide` inserts after `target.slide`; `moveSlide` takes its source from
`target.slide` and its zero-based destination from `to`. Prefer `compose_slide` / `append_slide`
for new pages and `move_slide` / `delete_slide` for existing pages, as directed by [Live editing](routes/edit-live-pptx.md).
The skill already lists the operation vocabulary; do not call `get_op_vocabulary` during
normal editing. Use `describe_ops` only for missing fields of an operation you need.

One atomic `apply_ops` request is an ordered composition: later operations validate and
execute against the state created by earlier operations. For example, after an
`addBlankSlide` after index `n`, later commands in that same request address the new page as
index `n + 1`. This applies generically to structural and element operations; it is not a
special page-insertion helper.

## 8. Transactions, runs, and results

- `atomic` is all-or-nothing and is the normal choice. `per_op` only makes sense when the
  user accepts independent partial changes.
- Prefer one primary transaction when it expresses the change. Wrap related writes in an
  AI run when the task needs several transactions, and repair only findings supported by
  verification.
- `dry_run:true` validates a plan without applying it. It is not evidence of a completed edit
  and is not the normal way to discover routine fields; use `describe_ops` for those.
- Mutation results may include `applied`, `failures`, compact `records`, `created`, and
  `layoutAudit`. `execute_slide_script`, `append_slide`,
  `compose_slide`, and image edits return `layoutAudit` after successful edits; failures and
  scripts that call no edit primitives may omit it. `apply_ops` defaults to an absolute
  check of every affected page; `audit:true` retains the delta audit for scoped edits and
  `audit:false` omits it. Inspect `applied`, `status`, and `failures` before interpreting the audit: a partial
  result still has failed operations, and a clean audit does not prove the requested content
  changed. A failed atomic transaction changes nothing.
- A multi-transaction edit uses `begin_ai_run`, `commit_ai_run`, and `cancel_ai_run`.
  Committing a run with edits creates one undo step and may return a rollback `snapshotId`;
  cancellation restores the run start. Use `list_ai_snapshots` for available snapshot IDs.
  begin returns `aiRun.deadline`; default timeout is 5 minutes, configurable to 30 minutes.
  Automatic rollback is exposed as `session-meta.aiRun.status:"rolled_back"` and blocks writes
  until the caller re-reads and starts a new run with `acknowledgeRollback:true`.
  `force:true` is not supported. Commit groups undo history; it does not save the source file.
- `undo`, `redo`, `list_ai_snapshots`, and `restore_ai_snapshot` operate on the same live
  working version and also require the latest revision when they mutate it.

### Transaction records

When a helper returns `records`, the public MCP uses compact records. `op` is the operation
name, not a full canonical operation object. Internal `before`/`after` payloads are not
returned in these compact records:

```ts
interface MutationRecord {
  op: string;
  created?: string[];
  slideId?: `s_${string}`;
  stateAfter?: unknown;
}
```

- `slideId` is resolved while the operation runs. Prefer it over a numeric page index when
  interpreting records after a batch that adds, deletes, duplicates, or moves pages.
- `created` is present only for additive operations that produce addressable IDs; it is not
  guaranteed for every operation that changes the deck.
- `stateAfter` is included when available for `setHidden`, `setNotes`, `setTransition`,
  `setAdvanceTime`, and `addComment`. Use `read_slide {detail:"state"}`
  to verify semantic results that are not fully covered by the receipt.
- Records are an audit trace for the response, not a portable replay protocol. Do not
  synthesize IDs, reuse a record against another `documentId`, or replay it after a state
  change without reading the current deck first.

## 9. Layout audit

`check_layout`, `apply_ops`, and the automatic mutation-result `layoutAudit`
report deterministic page geometry. `auditScope:"delta"` includes new and worsened findings,
compares full findings before limiting display, and isolates slides by stable identity.
`absolute` includes current issues, including inherited issues on a duplicate. `check_layout`
checks the absolute page state. Default `apply_ops` uses the same per-page checker and
display limit, at the returned session-meta revision. Consume that audit for generation and
repairs; a separate check is needed only for final validation of changed/unverified pages or
when diagnostics failed after a committed write. `Inconclusive` never means pass. The geometry categories are:

1. out-of-bounds elements;
2. harmful text overflow;
3. content overlap; and
4. collapsed text boxes that render no content.

For horizontal, unrotated text, the audit checks positioned text against its own frame,
including overflow into empty space and overflow above a vertically centered/bottom-aligned
box. Certified glyph bounds take precedence over layout metrics. Card-background containment
does not excuse text escaping its own frame. Other text orientations retain collision-based
bottom-overflow checks.

Returned `minor` findings are listed separately as visually benign at the current geometry;
they are not all removed from the response. Some intentional containment pairs are excluded
by the audit itself. Reconsider findings if text, style, effects, or geometry changes. The
audit has no screenshot or aesthetic judgment capability and does not verify semantic state.

## 10. Collaboration and history

The public MCP exposes revisioned working state, shared undo/redo, and AI-run snapshots.
Use history only to deliberately recover the agent's own change; do not erase a concurrent
human edit. Internal persistence formats and journal retention limits are outside this
public model.

The current live MCP does **not** expose journal read, replay, remote-apply, cursor, or
presence tools. A headless MCP client must not infer its target from a human's selected page.
For multi-client coordination, use the returned `documentId` and latest `revision`, then
re-read `get_deck_outline` or `read_slide` after a conflicting revision or a snapshot restore.
