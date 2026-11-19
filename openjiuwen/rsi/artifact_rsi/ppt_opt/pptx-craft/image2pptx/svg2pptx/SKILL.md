---
name: svg2pptx
description: Convert SVG diagrams, architecture charts, and infographics into native, editable PowerPoint (.pptx) files using the skill's bundled DrawingML converter. Use when a user asks to turn an SVG into an editable PPTX, editable PowerPoint, or native PowerPoint shapes/text rather than a raster or SVG-image insertion.
---

# SVG to editable PPTX

Use this skill only for a native-object deliverable: SVG rectangles, paths, lines, and text must become PowerPoint shapes and text boxes. Do not hand off an SVG or PNG inserted as one full-slide image unless the user explicitly asks for a visual-fidelity snapshot.

## Workflow

1. Run `scripts/svg_to_editable_pptx.py` with the source SVG and requested output PPTX.
2. Inspect the script result. It must report `skipped 0`; otherwise fix or simplify the SVG before delivery.
3. Verify the PPTX structure. The script performs ZIP integrity validation and writes a conversion trace beside the PPTX.
4. For high-risk diagrams, render the PPTX once in a presentation viewer and check text wrapping, CJK fonts, and alignment. If text wraps, enlarge the affected SVG text area or use a standard installed font, then re-run the conversion.

## Command

```bash
python3 scripts/svg_to_editable_pptx.py input.svg -o output.pptx
```

The converter preserves the source SVG `viewBox` ratio. It disables animations and speaker notes, uses native DrawingML mode only, and produces no image-snapshot fallback. It does not require a separate `ppt-master` checkout at runtime. Multi-line logical labels become one PowerPoint text frame by default.

## Bundled converter provenance

`vendor/ppt_master_native/` contains a vendored copy of PPT Master's native SVG-to-DrawingML implementation, including its MIT license and an upstream revision marker. The runtime uses only this local copy plus Python dependencies such as `python-pptx`.

To deliberately adopt upstream improvements, run the bundled synchronization tool, review the resulting diff, and rerun the validation command:

```bash
python3 scripts/sync_ppt_master_vendor.py --source /path/to/ppt-master
python3 /path/to/skill-creator/scripts/quick_validate.py .
```

## SVG authoring rules

- Set a root `width`, `height`, and `viewBox`.
- Prefer `rect`, `line`, `path`, `circle`, `ellipse`, `polygon`, `polyline`, and `text`.
- The bundled script expands simple CSS class rules and inline CSS into element attributes before conversion. Prefer class selectors such as `.card { fill: #fff; stroke: #ccc; }`; avoid complex selectors, filters, masks, and unsupported CSS inheritance.
- Put one logical label in each `text` element. Use explicit `font-family`, `font-size`, `font-weight`, `fill`, and `text-anchor` when precise output matters.
- For a logical label drawn as multiple sibling `<text>` lines, give every line the same `data-pptx-textbox` value. The lines must share the same parent, `x`, `text-anchor`, and transform, and their `y` values must increase. The converter emits one editable PowerPoint text frame with multiple paragraphs:

```xml
<text x="42" y="202" data-pptx-textbox="layer-1-title">应用与</text>
<text x="42" y="237" data-pptx-textbox="layer-1-title">行业解决方案</text>
```

- Do not infer logical groups from proximity. Leave unrelated titles, subtitles, descriptions, and list items unmarked so they remain independent objects.
- Use widely available fonts for the target audience. For Chinese presentations, prefer `Microsoft YaHei` or another confirmed CJK font.
- Keep external images as normal SVG `<image href="...">` references. The script stages those assets for the PPTX package.

## Failure handling

- **CSS classes render black or disappear:** retain the staged, CSS-inlined SVG produced with `--keep-work`; simplify the CSS to class-level properties.
- **Text wraps after conversion:** this is a PowerPoint font-metrics issue, not a reason to rasterize. Widen the corresponding SVG text layout, reduce the font size slightly, or select an installed target font; rerun native conversion.
- **A multi-line label must remain one text box:** author it as one `<text>` with positioned `<tspan>` lines, or mark sibling lines with the same `data-pptx-textbox`. Use `--preserve-line-textboxes` only when exact per-line object placement is more important than editability.
- **Unsupported visual element / skipped count:** replace the element with supported primitives. Do not switch to `--only legacy`, SVG snapshot, or PNG insertion when the user requested editable PPTX.
- **Vendored converter missing:** restore `vendor/ppt_master_native/`; refresh it with `scripts/sync_ppt_master_vendor.py` only when intentionally synchronizing upstream changes.
