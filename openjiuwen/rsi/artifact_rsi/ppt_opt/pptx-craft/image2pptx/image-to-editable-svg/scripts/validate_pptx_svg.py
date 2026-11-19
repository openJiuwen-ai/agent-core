#!/usr/bin/env python3
"""Preflight an SVG for semantic, native-editable PowerPoint conversion."""

from __future__ import annotations

import argparse
import json
import logging
import math
import re
import sys
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass
from pathlib import Path

logger = logging.getLogger(__name__)


URL_REF = re.compile(r"url\(\s*#([^\s)]+)\s*\)")
SUPPORTED = {
    "svg", "g", "defs", "style", "marker", "rect", "line", "path",
    "circle", "ellipse", "polygon", "polyline", "text", "tspan",
    "title", "desc",
}
HIGH_RISK = {"image", "filter", "mask", "foreignObject", "use"}


@dataclass(frozen=True)
class Finding:
    """One SVG preflight finding."""

    level: str
    code: str
    message: str
    element: str | None = None


def local_name(tag: str) -> str:
    """Return an XML tag name without its namespace."""
    return tag.rsplit("}", 1)[-1]


def number(value: str | None) -> float | None:
    """Parse the numeric prefix of an SVG length."""
    if value is None:
        return None
    match = re.match(r"\s*([-+]?(?:\d+(?:\.\d*)?|\.\d+))", value)
    return float(match.group(1)) if match else None


def color(elem: ET.Element, key: str) -> str | None:
    """Resolve a direct attribute or simple inline-style color."""
    direct = elem.get(key)
    if direct:
        return direct.strip().lower()
    style = elem.get("style", "")
    match = re.search(rf"(?:^|;)\s*{re.escape(key)}\s*:\s*([^;]+)", style)
    return match.group(1).strip().lower() if match else None


def points(elem: ET.Element) -> list[tuple[float, float]]:
    """Parse polygon or polyline points."""
    values = re.findall(r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)", elem.get("points", ""))
    if len(values) % 2:
        return []
    return [(float(values[i]), float(values[i + 1])) for i in range(0, len(values), 2)]


def distance(a: tuple[float, float], b: tuple[float, float]) -> float:
    """Return Euclidean distance between two points."""
    return math.hypot(a[0] - b[0], a[1] - b[1])


def segment_distance(
    point: tuple[float, float],
    start: tuple[float, float],
    end: tuple[float, float],
) -> float:
    """Return the shortest distance from a point to a line segment."""
    dx = end[0] - start[0]
    dy = end[1] - start[1]
    length_squared = dx * dx + dy * dy
    if length_squared == 0:
        return distance(point, start)
    projection = ((point[0] - start[0]) * dx + (point[1] - start[1]) * dy) / length_squared
    projection = max(0.0, min(1.0, projection))
    closest = (start[0] + projection * dx, start[1] + projection * dy)
    return distance(point, closest)


def label(elem: ET.Element, index: int) -> str:
    """Build a stable diagnostic label for an SVG element."""
    suffix = f"#{elem.get('id')}" if elem.get("id") else f"[{index}]"
    return f"{local_name(elem.tag)}{suffix}"


def marker_refs(elem: ET.Element) -> list[tuple[str, str]]:
    """Return marker attributes and referenced IDs."""
    refs: list[tuple[str, str]] = []
    style = elem.get("style", "")
    for attr in ("marker-start", "marker-mid", "marker-end"):
        value = elem.get(attr)
        if value is None:
            match = re.search(rf"(?:^|;)\s*{attr}\s*:\s*([^;]+)", style)
            value = match.group(1).strip() if match else None
        if value and value != "none":
            match = URL_REF.fullmatch(value.strip())
            refs.append((attr, match.group(1) if match else ""))
    return refs


def validate(path: Path) -> list[Finding]:
    """Validate one SVG and return all findings."""
    findings: list[Finding] = []
    try:
        root = ET.parse(path).getroot()
    except (ET.ParseError, OSError) as exc:
        return [Finding("ERROR", "invalid-xml", str(exc))]

    if local_name(root.tag) != "svg":
        findings.append(Finding("ERROR", "missing-svg-root", "Root element must be <svg>."))
        return findings
    for attr in ("width", "height", "viewBox"):
        if not root.get(attr):
            findings.append(Finding("ERROR", f"missing-{attr.lower()}", f"Root SVG needs {attr}."))

    elements = list(root.iter())
    markers = {elem.get("id"): elem for elem in elements if local_name(elem.tag) == "marker" and elem.get("id")}
    lines: list[tuple[int, ET.Element]] = []
    triangles: list[tuple[int, ET.Element, list[tuple[float, float]]]] = []

    for index, elem in enumerate(elements):
        tag = local_name(elem.tag)
        elem_label = label(elem, index)
        if tag in HIGH_RISK:
            findings.append(Finding(
                "ERROR",
                f"high-risk-{tag.lower()}",
                f"<{tag}> compromises reliable native editability.",
                elem_label,
            ))
        elif tag not in SUPPORTED:
            findings.append(Finding(
                "WARNING",
                "unsupported-element",
                f"<{tag}> may not convert to native DrawingML.",
                elem_label,
            ))

        for attr, marker_id in marker_refs(elem):
            if not marker_id:
                findings.append(Finding(
                    "ERROR", "invalid-marker-reference", f"{attr} must use url(#id).", elem_label,
                ))
            elif marker_id not in markers:
                findings.append(Finding(
                    "ERROR",
                    "missing-marker",
                    f"{attr} references undefined marker #{marker_id}.",
                    elem_label,
                ))

        if tag == "line":
            lines.append((index, elem))
            if elem.get("data-pptx-connector"):
                findings.append(Finding(
                    "ERROR",
                    "connector-must-be-polyline",
                    "data-pptx-connector is supported only on <polyline>.",
                    elem_label,
                ))
        elif tag == "polyline" and elem.get("data-pptx-connector"):
            connector_type = elem.get("data-pptx-connector")
            connector_points = points(elem)
            if elem.get("transform"):
                findings.append(Finding(
                    "ERROR",
                    "transformed-elbow-connector",
                    "Author elbow connector points in slide coordinates instead of using transform.",
                    elem_label,
                ))
            if connector_type != "elbow":
                findings.append(Finding(
                    "ERROR",
                    "unsupported-connector-type",
                    f"Unsupported data-pptx-connector value: {connector_type}.",
                    elem_label,
                ))
            elif len(connector_points) < 3:
                findings.append(Finding(
                    "ERROR",
                    "short-elbow-connector",
                    "Elbow connector requires at least three points.",
                    elem_label,
                ))
            else:
                repeated = any(start == end for start, end in zip(connector_points, connector_points[1:]))
                diagonal = any(
                    not (math.isclose(start[0], end[0]) or math.isclose(start[1], end[1]))
                    for start, end in zip(connector_points, connector_points[1:])
                )
                spans_x = len({point[0] for point in connector_points}) > 1
                spans_y = len({point[1] for point in connector_points}) > 1
                if repeated:
                    findings.append(Finding(
                        "ERROR",
                        "repeated-connector-point",
                        "Elbow connector cannot contain repeated adjacent points.",
                        elem_label,
                    ))
                if diagonal:
                    findings.append(Finding(
                        "ERROR",
                        "diagonal-elbow-segment",
                        "Elbow connector segments must be horizontal or vertical.",
                        elem_label,
                    ))
                if not spans_x or not spans_y:
                    findings.append(Finding(
                        "ERROR",
                        "single-axis-elbow",
                        "Use <line> for a connector that does not span both axes.",
                        elem_label,
                    ))
        elif tag == "polygon":
            polygon_points = points(elem)
            if len(polygon_points) == 3:
                triangles.append((index, elem, polygon_points))
        elif tag == "text":
            for attr in ("font-family", "font-size", "fill"):
                if not elem.get(attr) and color(elem, attr) is None:
                    findings.append(Finding(
                        "WARNING",
                        f"implicit-text-{attr}",
                        f"Text should set {attr} explicitly.",
                        elem_label,
                    ))

    detached: set[int] = set()
    for line_index, line in lines:
        if marker_refs(line):
            continue
        endpoints = (
            (number(line.get("x1")), number(line.get("y1"))),
            (number(line.get("x2")), number(line.get("y2"))),
        )
        if any(x is None or y is None for x, y in endpoints):
            continue
        resolved_endpoints = [(float(x), float(y)) for x, y in endpoints if x is not None and y is not None]
        stroke = color(line, "stroke")
        for polygon_index, triangle, triangle_points in triangles:
            if polygon_index in detached or color(triangle, "fill") != stroke:
                continue
            xs = [point[0] for point in triangle_points]
            ys = [point[1] for point in triangle_points]
            tolerance = max(2.0, min(16.0, max(max(xs) - min(xs), max(ys) - min(ys)) * 0.2))
            edges = list(zip(triangle_points, triangle_points[1:] + triangle_points[:1]))
            touches_triangle = any(
                segment_distance(endpoint, edge_start, edge_end) <= tolerance
                for endpoint in resolved_endpoints
                for edge_start, edge_end in edges
            )
            if touches_triangle:
                detached.add(polygon_index)
                findings.append(Finding(
                    "ERROR",
                    "detached-arrowhead",
                    "Likely arrow is encoded as a plain line plus triangle; use marker-start/marker-end on the line.",
                    f"{label(line, line_index)} + {label(triangle, polygon_index)}",
                ))
                break

    findings.append(Finding(
        "INFO",
        "summary",
        f"Checked {len(elements)} elements, {len(markers)} marker definitions, "
        f"and found {len(detached)} detached arrowheads.",
    ))
    return findings


def main() -> int:
    """Run the command-line validator."""
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("svg", type=Path)
    parser.add_argument("--strict", action="store_true", help="Fail on warnings as well as errors.")
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")
    args = parser.parse_args()

    findings = validate(args.svg)
    if args.json:
        logger.info(json.dumps([asdict(item) for item in findings], ensure_ascii=False, indent=2))
    else:
        for item in findings:
            location = f" ({item.element})" if item.element else ""
            logger.info("%-7s %s: %s%s", item.level, item.code, item.message, location)

    has_errors = any(item.level == "ERROR" for item in findings)
    has_warnings = any(item.level == "WARNING" for item in findings)
    return 1 if has_errors or (args.strict and has_warnings) else 0


if __name__ == "__main__":
    sys.exit(main())
