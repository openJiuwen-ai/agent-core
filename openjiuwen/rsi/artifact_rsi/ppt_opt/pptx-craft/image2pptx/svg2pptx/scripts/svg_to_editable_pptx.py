#!/usr/bin/env python3
"""Stage a CSS-safe SVG and convert it to a native editable PPTX with PPT Master."""

from __future__ import annotations

import argparse
import copy
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Dict, Iterable, List, Optional
from xml.etree import ElementTree as ET


SVG_NS = "http://www.w3.org/2000/svg"
XLINK_NS = "http://www.w3.org/1999/xlink"
XML_NS = "http://www.w3.org/XML/1998/namespace"
ET.register_namespace("", SVG_NS)
ET.register_namespace("xlink", XLINK_NS)

TEXTBOX_GROUP_ATTR = "data-pptx-textbox"
PARAGRAPH_LINE_HEIGHT_ATTR = "data-paragraph-line-height"
PARAGRAPH_SPACE_BEFORE_ATTR = "data-paragraph-space-before"
PARAGRAPH_WRAP_ATTR = "data-paragraph-wrap"

PRESENTATION_PROPERTIES = {
    "fill", "fill-opacity", "stroke", "stroke-width", "stroke-opacity", "opacity",
    "font-family", "font-size", "font-weight", "font-style", "text-anchor",
    "text-decoration", "letter-spacing", "transform", "textLength", "lengthAdjust",
}


def parse_declarations(block: str) -> Dict[str, str]:
    result: Dict[str, str] = {}
    for item in block.split(";"):
        if ":" not in item:
            continue
        key, value = item.split(":", 1)
        key, value = key.strip(), value.strip()
        if key in PRESENTATION_PROPERTIES and value:
            result[key] = value.strip("'\"")
    return result


def collect_class_rules(root: ET.Element) -> Dict[str, Dict[str, str]]:
    """Collect simple class and element-selector rules.

    Keys beginning with ``@tag:`` represent element defaults such as the
    common ``text { font-family: ... }`` rule.  Keeping those defaults is
    important because DrawingML has no CSS cascade after conversion.
    """
    rules: Dict[str, Dict[str, str]] = {}
    css = "\n".join("".join(style.itertext()) for style in root.findall(f".//{{{SVG_NS}}}style"))
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    for selector_blob, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css):
        declarations = parse_declarations(body)
        if not declarations:
            continue
        for selector in selector_blob.split(","):
            selector = selector.strip()
            for class_name in re.findall(r"\.([A-Za-z_][\w-]*)", selector):
                rules.setdefault(class_name, {}).update(declarations)
            if re.fullmatch(r"[A-Za-z_][\w-]*", selector):
                rules.setdefault(f"@tag:{selector}", {}).update(declarations)
    return rules


def parse_svg_number(value: Optional[str]) -> Optional[float]:
    """Parse a plain SVG number or px value used by hand-authored diagrams."""
    if value is None:
        return None
    match = re.fullmatch(r"\s*([-+]?(?:\d+(?:\.\d*)?|\.\d+))(?:px)?\s*", value)
    return float(match.group(1)) if match else None


def format_svg_number(value: float) -> str:
    return f"{value:.6f}".rstrip("0").rstrip(".")


def merge_explicit_text_groups(root: ET.Element) -> int:
    """Merge explicitly grouped sibling text lines into editable paragraphs.

    Only sibling ``<text>`` elements carrying the same non-empty
    ``data-pptx-textbox`` value are considered. This makes the behavior
    deterministic and prevents accidental merging of unrelated labels that
    merely happen to be close on the canvas.
    """
    merged_count = 0
    text_tag = f"{{{SVG_NS}}}text"
    tspan_tag = f"{{{SVG_NS}}}tspan"
    xml_space_key = f"{{{XML_NS}}}space"

    for parent in list(root.iter()):
        children = list(parent)
        grouped: Dict[str, List[tuple[int, ET.Element]]] = {}
        for index, child in enumerate(children):
            if child.tag != text_tag:
                continue
            group_name = (child.get(TEXTBOX_GROUP_ATTR) or "").strip()
            if group_name:
                grouped.setdefault(group_name, []).append((index, child))

        for group_name, entries in grouped.items():
            if len(entries) < 2:
                continue

            entries.sort(key=lambda item: item[0])
            indices = [index for index, _ in entries]
            if indices != list(range(indices[0], indices[-1] + 1)):
                raise ValueError(
                    f"{TEXTBOX_GROUP_ATTR}={group_name!r} requires contiguous sibling <text> lines"
                )
            lines = [elem for _, elem in entries]
            if any(list(line) for line in lines):
                raise ValueError(
                    f"{TEXTBOX_GROUP_ATTR}={group_name!r} only supports plain sibling <text> lines"
                )

            x_values = [parse_svg_number(line.get("x")) for line in lines]
            y_values = [parse_svg_number(line.get("y")) for line in lines]
            if any(value is None for value in (*x_values, *y_values)):
                raise ValueError(
                    f"{TEXTBOX_GROUP_ATTR}={group_name!r} requires numeric x/y coordinates"
                )
            xs = [float(value) for value in x_values if value is not None]
            ys = [float(value) for value in y_values if value is not None]
            if any(abs(x - xs[0]) > 0.01 for x in xs[1:]):
                raise ValueError(
                    f"{TEXTBOX_GROUP_ATTR}={group_name!r} must use the same x coordinate on every line"
                )
            if any(next_y <= current_y for current_y, next_y in zip(ys, ys[1:])):
                raise ValueError(
                    f"{TEXTBOX_GROUP_ATTR}={group_name!r} requires lines in increasing y order"
                )

            anchors = {(line.get("text-anchor") or "start").strip() for line in lines}
            transforms = {(line.get("transform") or "").strip() for line in lines}
            if len(anchors) != 1 or len(transforms) != 1:
                raise ValueError(
                    f"{TEXTBOX_GROUP_ATTR}={group_name!r} requires matching text-anchor and transform"
                )

            gaps = [next_y - current_y for current_y, next_y in zip(ys, ys[1:])]
            line_height = min(gaps)
            merged = copy.deepcopy(lines[0])
            merged.text = None
            for child in list(merged):
                merged.remove(child)
            merged.set(PARAGRAPH_LINE_HEIGHT_ATTR, format_svg_number(line_height))
            merged.set(PARAGRAPH_WRAP_ATTR, "none")
            merged.attrib.pop(TEXTBOX_GROUP_ATTR, None)

            for line_index, (line, baseline_y) in enumerate(zip(lines, ys)):
                tspan = ET.Element(tspan_tag)
                tspan.text = line.text or ""
                for key, value in line.attrib.items():
                    if key in {"x", "y", "dy", "transform", "text-anchor", TEXTBOX_GROUP_ATTR}:
                        continue
                    tspan.set(key, value)
                if line.get(xml_space_key) == "preserve" or tspan.text != tspan.text.strip():
                    tspan.set(xml_space_key, "preserve")
                if line_index > 0:
                    actual_gap = baseline_y - ys[line_index - 1]
                    extra_space = actual_gap - line_height
                    if extra_space > 0.01:
                        tspan.set(PARAGRAPH_SPACE_BEFORE_ATTR, format_svg_number(extra_space))
                merged.append(tspan)

            first_index = list(parent).index(lines[0])
            for _, line in reversed(entries):
                parent.remove(line)
            parent.insert(first_index, merged)
            merged_count += 1

    return merged_count


def stage_svg(source: Path, destination: Path, merge_text_groups: bool = True) -> int:
    """Inline simple CSS and copy externally referenced image assets next to the staged SVG."""
    root = ET.parse(source).getroot()
    class_rules = collect_class_rules(root)
    assets_dir = destination.parent / "assets"

    for parent in list(root.iter()):
        for child in list(parent):
            if child.tag == f"{{{SVG_NS}}}style":
                parent.remove(child)

    image_index = 0
    for elem in root.iter():
        tag_name = elem.tag.rsplit("}", 1)[-1]
        cascaded_style: Dict[str, str] = dict(class_rules.get(f"@tag:{tag_name}", {}))
        class_names = elem.get("class", "").split()
        for class_name in class_names:
            cascaded_style.update(class_rules.get(class_name, {}))
        cascaded_style.update(parse_declarations(elem.get("style", "")))
        # CSS always overrides presentation attributes: the spec treats
        # presentation attributes as author-level rules with zero specificity,
        # inserted before every other author rule, so element selectors, class
        # selectors, and the inline style each win over them. The merged dict
        # is already in ascending cascade order (tag rule < class rule < style
        # attribute), so unconditional assignment preserves the CSS outcome.
        for key, value in cascaded_style.items():
            elem.set(key, value)

        elem.attrib.pop("style", None)
        elem.attrib.pop("class", None)

        if elem.tag != f"{{{SVG_NS}}}image":
            continue
        href_key = "href" if elem.get("href") else f"{{{XLINK_NS}}}href"
        href = elem.get(href_key)
        if not href or href.startswith(("data:", "http://", "https://", "#")):
            continue
        asset_path = (source.parent / href).resolve()
        if not asset_path.is_file():
            raise FileNotFoundError(f"Referenced SVG image is missing: {href}")
        assets_dir.mkdir(parents=True, exist_ok=True)
        image_index += 1
        staged_name = f"{image_index:02d}_{asset_path.name}"
        shutil.copy2(asset_path, assets_dir / staged_name)
        elem.set(href_key, f"assets/{staged_name}")

    merged_group_count = merge_explicit_text_groups(root) if merge_text_groups else 0

    destination.parent.mkdir(parents=True, exist_ok=True)
    ET.ElementTree(root).write(destination, encoding="utf-8", xml_declaration=True)
    return merged_group_count


def ensure_python_310() -> None:
    """Re-exec with a compatible Python before importing vendored PPT Master code."""
    if sys.version_info >= (3, 10):
        return
    codex_runtimes = sorted(
        Path.home().glob(".cache/codex-runtimes/*/dependencies/python/bin/python3"),
        reverse=True,
    )
    candidates = [
        os.environ.get("PPT_MASTER_PYTHON", ""),
        sys.executable,
        "python3.12",
        "python3.11",
        "python3.10",
        *(str(path) for path in codex_runtimes),
    ]
    for candidate in candidates:
        if not candidate:
            continue
        try:
            version = subprocess.check_output(
                [candidate, "-c", "import sys; print(f'{sys.version_info[0]}.{sys.version_info[1]}')"],
                text=True,
                stderr=subprocess.DEVNULL,
            ).strip()
            major, minor = (int(part) for part in version.split("."))
            if (major, minor) >= (3, 10):
                os.execv(candidate, [candidate, *sys.argv])
        except (OSError, subprocess.CalledProcessError, ValueError):
            continue
    raise RuntimeError("svg2pptx requires Python 3.10 or newer.")


def configure_logging() -> None:
    """Route info/warning records to stdout and error records to stderr."""
    stdout_handler = logging.StreamHandler(sys.stdout)
    stdout_handler.setLevel(logging.INFO)
    stdout_handler.addFilter(lambda record: record.levelno < logging.ERROR)
    stderr_handler = logging.StreamHandler(sys.stderr)
    stderr_handler.setLevel(logging.ERROR)
    logging.basicConfig(
        level=logging.INFO,
        format="%(message)s",
        handlers=[stdout_handler, stderr_handler],
    )


def load_vendored_builder():
    vendor_root = Path(__file__).resolve().parents[1] / "vendor/ppt_master_native"
    if not (vendor_root / "svg_to_pptx/pptx_builder.py").is_file():
        raise RuntimeError(
            "Vendored PPT Master code is missing. Restore svg2pptx/vendor/ppt_master_native "
            "or refresh it with scripts/sync_ppt_master_vendor.py."
        )
    vendor_root_str = str(vendor_root)
    if vendor_root_str not in sys.path:
        sys.path.append(vendor_root_str)
    from svg_to_pptx.pptx_builder import NativeSvgBuildOptions, create_pptx_with_native_svg
    return NativeSvgBuildOptions, create_pptx_with_native_svg


def assert_zip_is_valid(pptx: Path) -> None:
    with zipfile.ZipFile(pptx) as archive:
        damaged = archive.testzip()
        if damaged:
            raise RuntimeError(f"PPTX ZIP integrity check failed at: {damaged}")
        if "ppt/presentation.xml" not in archive.namelist():
            raise RuntimeError("PPTX is missing ppt/presentation.xml")


def main() -> None:
    configure_logging()
    logger = logging.getLogger(__name__)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("svg", type=Path, help="Input SVG")
    parser.add_argument("-o", "--output", type=Path, required=True, help="Editable PPTX output path")
    parser.add_argument("--keep-work", action="store_true", help="Keep staged CSS-inlined SVG files")
    parser.add_argument("--work-dir", type=Path, help="Optional directory for staged conversion files")
    parser.add_argument(
        "--preserve-line-textboxes",
        action="store_true",
        help=(
            "Keep every visual SVG line as an independent PowerPoint text box. "
            "By default, multi-line <text>/<tspan> blocks and explicit "
            "data-pptx-textbox groups become one editable text frame."
        ),
    )
    args = parser.parse_args()

    source = args.svg.expanduser().resolve()
    output = args.output.expanduser().resolve()
    if source.suffix.lower() != ".svg" or not source.is_file():
        raise SystemExit(f"Input SVG does not exist: {source}")
    if output.suffix.lower() != ".pptx":
        raise SystemExit("Output file must have a .pptx extension")

    ensure_python_310()
    NativeSvgBuildOptions, create_pptx_with_native_svg = load_vendored_builder()
    temp_context = None
    if args.work_dir:
        project_dir = args.work_dir.expanduser().resolve()
        project_dir.mkdir(parents=True, exist_ok=True)
    else:
        temp_context = tempfile.TemporaryDirectory(prefix="svg2pptx-")
        project_dir = Path(temp_context.name)

    try:
        staged_svg = project_dir / "svg_output/01_source.svg"
        merge_paragraphs = not args.preserve_line_textboxes
        merged_group_count = stage_svg(
            source,
            staged_svg,
            merge_text_groups=merge_paragraphs,
        )
        if merged_group_count:
            logger.info("  Merged %d explicit multi-line text group(s)", merged_group_count)
        output.parent.mkdir(parents=True, exist_ok=True)
        trace_path = output.with_name(output.name + ".trace.json")
        success = create_pptx_with_native_svg(
            svg_files=[staged_svg],
            output_path=output,
            use_native_shapes=True,
            options=NativeSvgBuildOptions(
                verbose=True,
                transition=None,
                use_compat_mode=False,
                notes={},
                enable_notes=False,
                animation=None,
                merge_paragraphs=merge_paragraphs,
            ),
            conversion_trace_path=trace_path,
        )
        if not success:
            raise RuntimeError("Native SVG-to-PPTX conversion failed.")
        trace = json.loads(trace_path.read_text(encoding="utf-8"))
        skipped_count = sum(int(slide["summary"].get("skipped", 0)) for slide in trace.get("slides", []))
        if skipped_count:
            raise RuntimeError(f"Conversion skipped {skipped_count} SVG element(s); fix the SVG before delivery.")
        assert_zip_is_valid(output)
        logger.info("[OK] Native editable PPTX: %s", output)
        logger.info("[OK] Conversion trace: %s", trace_path)
    finally:
        if temp_context and not args.keep_work:
            temp_context.cleanup()
        elif temp_context:
            logger.info("[info] Staged project retained: %s", project_dir)


if __name__ == "__main__":
    main()
