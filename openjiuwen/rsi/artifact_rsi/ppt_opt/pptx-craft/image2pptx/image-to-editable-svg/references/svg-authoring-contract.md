# SVG authoring contract

## Arrow contract

Define reusable, color-specific markers and attach them to the owning line:

```xml
<defs>
  <marker id="arrow-blue" viewBox="0 0 10 10" refX="9" refY="5"
          markerWidth="3" markerHeight="3" orient="auto-start-reverse">
    <path d="M 0 0 L 10 5 L 0 10 Z" fill="#1769C2"/>
  </marker>
</defs>
<line x1="100" y1="120" x2="300" y2="120"
      stroke="#1769C2" stroke-width="3"
      marker-end="url(#arrow-blue)" data-pptx-role="connector"/>
```

Do not author this visual equivalent:

```xml
<line x1="100" y1="120" x2="300" y2="120" stroke="#1769C2"/>
<polygon points="300,120 284,111 284,129" fill="#1769C2"/>
```

The second form loses arrow ownership. A converter sees two editable shapes, not one arrow.

## Multi-segment routes

Encode an orthogonal multi-segment route as one explicitly marked polyline:

```xml
<polyline points="100,100 100,180 260,180 260,240"
          fill="none" stroke="#C7000B" stroke-width="3"
          marker-end="url(#arrow-red)"
          data-pptx-role="connector"
          data-pptx-connector="elbow"/>
```

Two- and three-segment routes that PowerPoint can represent exactly become one
native elbow connector (`p:cxnSp` with `bentConnector2` or
`bentConnector3`). This preserves the native arrow menu, adjustment handle,
dash style, and whole-object selection. Aligned-endpoint U routes also use a
native connector with a visually negligible endpoint nudge that prevents a
zero OOXML extent. Longer routes become one continuous custom-geometry shape
(`p:sp`) with the arrow marker embedded in that same object. Neither form is
bound to a node by default, so PowerPoint does not unexpectedly re-route it.

Do not use `data-pptx-connector="elbow"` on diagonal or single-axis polylines. Use a normal `<line>` for a straight arrow.

## Text contract

- Use `<text>` instead of converting glyphs to `<path>`.
- Specify typography on every text object rather than relying on inherited browser defaults.
- Use a broadly available CJK font such as Microsoft YaHei when Chinese text must render consistently in PowerPoint.
- Keep a logical label in one text frame. For separate sibling lines that should merge, give them the same `data-pptx-textbox` value.

## Supported geometry

Prefer these elements:

- `rect`, `circle`, `ellipse`
- `line`, simple `path`, `polygon`, `polyline`
- `text` and simple `tspan`
- `g`, `defs`, `marker`

Avoid `filter`, `mask`, `foreignObject`, scripted animation, complex clipping, and a full-canvas `<image>`. These constructs either do not map cleanly to DrawingML or compromise editability.

## Verification after PPTX conversion

For a native line arrow, slide XML should contain:

```xml
<a:prstGeom prst="line"/>
<a:tailEnd type="triangle" .../>
```

It should not contain a separate polygon shape solely for that arrowhead. An
exactly representable semantic elbow should contain one named `Elbow Connector`
`<p:cxnSp>`, a `bentConnector2/3` preset, and native `headEnd`/`tailEnd`
properties. A fallback should contain one named `Custom Elbow Connector`
`<p:sp>`, one open route path, and one filled marker path for each arrow end.
Neither form may contain an `Elbow Arrow Group` or segment-level line children.
