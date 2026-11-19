---
name: image-to-editable-svg
description: Reconstruct architecture diagrams, product diagrams, workflows, and presentation graphics from PNG/JPEG/screenshots into semantic, editable SVG optimized for native PowerPoint conversion. Use when an image must be converted into an editable SVG/PPTX, when arrows and connectors must remain native PowerPoint line arrows, or when an existing SVG needs cleanup before svg2pptx conversion.
---

# Image to Editable SVG

Rebuild the diagram semantically instead of auto-tracing pixels. Preserve the user's categories, labels, hierarchy, and relationships while expressing them with SVG primitives that convert cleanly to editable PowerPoint objects.

## Workflow

1. Inspect the source image at original resolution. Record its canvas ratio, sections, cards, labels, connectors, colors, and reading order. **Measure before authoring**: for each element record numeric coordinates in the source image, then scale them by `svg_width / image_width` and `svg_height / image_height` independently. Author those scaled numbers. Do not substitute a plausible layout for a measured one — e.g. an area chart whose fill stops short of the axis must keep that gap; do not snap it to the axis.
   - **Measure once, with a tool that returns numbers.** Use a deterministic pixel probe (`image_ocr` with a coordinate/TSV output, or an equivalent pixel-scanning measurement helper) to read actual coordinates and colors. Pixel scanning is the *intended measurement instrument* here — the prohibition in the routing doc targets **generating** geometry by tracing pixels, not **measuring** them. Prefer it over vision Q&A for anything that needs a number.
   - **`visual_question_answering` is qualitative only.** It is a description tool, not a ruler: its "approximate pixel regions" are estimates on an unknown reference canvas and routinely disagree with the real image size. Use it to identify *what* and *roughly where* (page type, section order, reading order, which card holds which label) and to read back a sparse sample as a sanity check. Never derive final coordinates from it, and never re-ask it in a loop hoping for a more precise number — a rephrased question does not add precision.
   - **Precision is tiered, not uniform.** Apply the tolerance that matches each element's role instead of chasing one global number:

     | Element role | Tolerance | How to obtain it |
     | --- | --- | --- |
     | Chart plot area, axis tick positions, area/line endpoints, fill extents | ≤ 1% of canvas (strict) | Pixel probe |
     | Card / container / text-box boundaries, column edges | ≤ 2% of canvas | Pixel probe |
     | Free-standing label baselines, decorative marks, icon placement | ≤ 5% of canvas | Pixel probe, else qualitative estimate is acceptable |
     | Text content of any kind | exact (character-for-character) | Qualitative reading, verified by probe |
     | Colors (fills, strokes, accents) | exact hex | Pixel probe at a representative interior point |

   - **Bounded investigation.** Budget the reconnaissance: at most **two** probe passes per image (one overview, one targeted pass for anything still unresolved), plus at most **two** qualitative questions. If a value is still uncertain after that, author it from the best available evidence and move on. Findings that fail the tiered tolerances above are fixed by **re-probing the specific element**, not by restarting reconnaissance. Never enter an ask → doubt → re-ask loop: it consumes the whole budget and does not converge.
2. Build a semantic inventory before authoring: containers, nodes, text, arrows, decorative elements, and repeated styles. Do not rename, merge, or recategorize user-defined concepts unless requested.
3. Reconstruct the image as SVG with a root `width`, `height`, and `viewBox`. Prefer `rect`, `line`, `path`, `circle`, `ellipse`, `polygon`, `polyline`, and `text`.
4. Encode arrows semantically. Use a `<line>` for a straight arrow. Use one orthogonal `<polyline data-pptx-connector="elbow">` for a multi-segment route. Put `marker-start` or `marker-end` on the owning element. Never represent an arrow as separate line segments or as a line plus an independent triangle.
5. Keep text as `<text>`, not outlines. Set `font-family`, `font-size`, `font-weight`, `fill`, and `text-anchor` explicitly. Use one logical label per text object; use `data-pptx-textbox` for sibling lines that must become one PowerPoint text box.
6. Run the bundled preflight validator:

   ```bash
   python3 scripts/validate_pptx_svg.py output.svg --strict
   ```

7. Fix every error and review warnings. Render or inspect the SVG once to verify layout and arrow direction.
8. If the user also requests PowerPoint, invoke the `svg2pptx` skill only after preflight passes. Verify `skipped 0` and inspect the resulting PPTX DrawingML for native arrow ends.

## Authoring rules

- Use semantic reconstruction for diagrams. Do not use bitmap vectorization or embed the source image as a full-slide `<image>`.
- Reuse `<defs><marker>` definitions for arrowheads. The marker must contain a simple triangle, diamond, or oval that the downstream converter can classify.
- Encode every orthogonal multi-segment arrow as one `<polyline data-pptx-connector="elbow">`. The polyline must contain at least three points, span both axes, and contain only horizontal or vertical segments.
- Match marker color to the owning line. Use `context-stroke` only when the target converter is verified to support it; otherwise define color-specific markers.
- Preserve straight and orthogonal routing. Do not silently turn an elbow connector into a diagonal line.
- Avoid filters, masks, `foreignObject`, complex CSS selectors, text outlines, and unnecessary path conversion.
- Use stable IDs for important nodes and arrow markers. Add `data-pptx-role="node"` and `data-pptx-role="connector"` when future connector binding may be required.
- Treat PowerPoint connector attachment as a separate capability. An elbow polyline becomes one named PowerPoint group of native line segments, selected and moved as a whole by default. It does not attach to or auto-route between nodes.

## Quality gate

Do not deliver until all of the following are true:

- The SVG contains no embedded full-canvas raster image.
- No likely arrow is encoded as line plus detached triangle.
- Every orthogonal multi-segment arrow is one explicitly marked elbow polyline, not adjacent line objects.
- Every marker reference resolves to a `<marker>` definition.
- Text remains editable and has explicit typography.
- The diagram's categories, containment, and connection directions match the source.
- Geometry matches the source within the role-based tolerances defined in Workflow step 1: chart plot area, axis positions, area/line endpoints and fill extents within ~1%; card, container and column boundaries within ~2%; free-standing labels and decorative marks within ~5%. Canvas aspect ratio must match exactly. A page is **not** a failure for missing a single global threshold — judge each element against its own tier.
- The validator exits successfully in strict mode.

Read [references/svg-authoring-contract.md](references/svg-authoring-contract.md) when authoring markers, multi-segment arrows, or preparing an SVG for native PPTX conversion.

## Validation output

The validator reports `ERROR`, `WARNING`, and `INFO` findings and exits nonzero for errors. With `--strict`, warnings also fail the check. Use `--json` for automation and regression tests.
