"""chart spec / SVG 锚点校验实现（被 validate_chart_spec.py 调用，G1′ 的判定逻辑都在这里）。"""
from __future__ import annotations

from pathlib import Path

import chart_spec as cs
from chart_spec import Finding
from chart_svg_checks import check_anchor, check_foreign_content

GEOMETRY_TOLERANCE = 0.02  # 几何自洽：相对容差 2%
BAR_ATTR_TEXT = "data-pptx-chart-bar"
POINT_ATTR_TEXT = "data-pptx-chart-point"


def _chart_label(chart: dict, index: int) -> str:
    anchor = chart.get("anchor")
    return f"chart[{index}] anchor={anchor if anchor is not None else '<missing>'}"


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _check_series_values(chart: dict, label: str, findings: list[Finding]) -> list[list[float]]:
    series = chart.get("series")
    if not isinstance(series, list) or not series:
        findings.append(Finding("ERROR", "chart-series-empty", "series 必须是非空数组", label))
        return []
    values_by_series: list[list[float]] = []
    for s_index, item in enumerate(series):
        if not isinstance(item, dict):
            findings.append(Finding("ERROR", "chart-series-invalid", f"series[{s_index}] 必须是对象", label))
            continue
        raw = item.get("values")
        if not isinstance(raw, list) or not raw:
            findings.append(Finding("ERROR", "chart-values-empty", f"series[{s_index}].values 必须是非空数组", label))
            continue
        values: list[float] = []
        for v_index, value in enumerate(raw):
            if isinstance(value, (list, tuple)):
                findings.append(Finding(
                    "ERROR", "chart-data-array",
                    f"series[{s_index}].values[{v_index}] 是数组（区间条/点对数据不受支持，请按形状交付）", label,
                ))
                continue
            if value is None:
                findings.append(Finding(
                    "ERROR", "chart-data-null",
                    f"series[{s_index}].values[{v_index}] 为 null（拼接口径的空档图不允许转原生）", label,
                ))
                continue
            if not _is_number(value):
                findings.append(Finding(
                    "ERROR", "chart-data-non-numeric",
                    f"series[{s_index}].values[{v_index}] 不是数值：{value!r}", label,
                ))
                continue
            values.append(float(value))
        values_by_series.append(values)
    return values_by_series


def _check_axis(chart: dict, values_by_series: list[list[float]], label: str, findings: list[Finding]) -> dict:
    axis = chart.get("axis")
    if axis is None:
        return {}
    if not isinstance(axis, dict):
        findings.append(Finding("WARNING", "chart-axis-shape", "axis 必须是对象，已忽略", label))
        return {}
    for key in ("min", "max"):
        value = axis.get(key)
        if value is None:
            continue
        if not _is_number(value):
            findings.append(Finding("ERROR", "chart-axis-invalid", f"axis.{key} 不是数值：{value!r}", label))
            return axis
    min_value, max_value = axis.get("min"), axis.get("max")
    if _is_number(min_value) and _is_number(max_value) and float(min_value) >= float(max_value):
        findings.append(Finding("ERROR", "chart-axis-invalid", "axis.min 必须小于 axis.max", label))
        return axis
    flat = [value for values in values_by_series for value in values]
    if flat:
        if _is_number(min_value) and float(min_value) > min(flat):
            findings.append(Finding(
                "ERROR", "chart-axis-range",
                f"axis.min={min_value} 未覆盖最小值 {min(flat)}（原生图表会把数据压扁/裁掉）", label,
            ))
        if _is_number(max_value) and float(max_value) < max(flat):
            findings.append(Finding(
                "ERROR", "chart-axis-range",
                f"axis.max={max_value} 未覆盖最大值 {max(flat)}", label,
            ))
    unit = axis.get("unit")
    if unit is not None and not isinstance(unit, str):
        findings.append(Finding("WARNING", "chart-axis-shape", "axis.unit 应为字符串", label))
    return axis


def _check_geometry_annotations(
    anchor: cs.ChartAnchor,
    chart: dict,
    axis: dict,
    values_by_series: list[list[float]],
    label: str,
    findings: list[Finding],
    strict_geometry: bool,
) -> None:
    """用柱高/点位置反证数值：以极值点为基准拟合，其余点必须落在同一条直线上。"""
    bars = [(item.bar, item.bbox) for item in anchor.body if item.bar and item.bbox]
    points: list[tuple[tuple[int, int], tuple[float, float]]] = []
    for item in anchor.body:
        if not item.point:
            continue
        anchor_point = item.text_point
        if anchor_point is None and item.bbox is not None:
            x0, y0, x1, y1 = item.bbox
            anchor_point = ((x0 + x1) / 2, (y0 + y1) / 2)
        if anchor_point is not None:
            points.append((item.point, anchor_point))

    if not bars and not points:
        level = "ERROR" if strict_geometry else "INFO"
        findings.append(Finding(
            level, "chart-geometry-annotations-missing",
            "未发现 data-pptx-chart-bar/-point 标注，跳过数值↔几何自洽校验", label,
        ))
        return

    rect = anchor.rect or (0.0, 0.0, 1.0, 1.0)
    tol = max(2.0, GEOMETRY_TOLERANCE * max(rect[2], rect[3]))

    def series_value(s_index: int, c_index: int) -> float | None:
        if s_index >= len(values_by_series):
            return None
        values = values_by_series[s_index]
        return values[c_index] if c_index < len(values) else None

    # --- 柱：高度必须与数值线性一致（以极值柱拟合斜率，无需求出轴刻度） ---
    by_series: dict[int, list[tuple[int, float, float]]] = {}
    for idx, bbox in bars:
        s_index, c_index = idx
        value = series_value(s_index, c_index)
        if value is None:
            findings.append(Finding(
                "ERROR", "chart-annotation-index",
                f"标注 {BAR_ATTR_TEXT}={s_index}:{c_index} 超出 spec 数据范围", label,
            ))
            continue
        height = bbox[3] - bbox[1]
        by_series.setdefault(s_index, []).append((c_index, value, height))
    for s_index, entries in by_series.items():
        positive = [item for item in entries if item[2] > 0]
        if len(positive) < 3:
            continue
        entries_sorted = sorted(positive, key=lambda item: item[1])
        (c_low, v_low, h_low), (c_high, v_high, h_high) = entries_sorted[0], entries_sorted[-1]
        if abs(v_high - v_low) < 1e-9 or abs(h_high - h_low) < 1e-9:
            continue
        slope = (h_high - h_low) / (v_high - v_low)
        for c_index, value, height in positive:
            predicted = h_low + slope * (value - v_low)
            if abs(predicted - height) > tol:
                findings.append(Finding(
                    "ERROR", "chart-geometry-mismatch",
                    f"系列{s_index} 类目{c_index}：柱高 {height:.1f} 与数值 {value} 不成比例"
                    f"（按基准推算应为 {predicted:.1f}，容差 {tol:.1f}）", label,
                ))
                break

    # --- 折线点：y 必须与数值线性一致（以极值点拟合，无需求出绘图区刻度） ---
    by_series_points: dict[int, list[tuple[int, float, float]]] = {}
    for idx, xy in points:
        s_index, c_index = idx
        value = series_value(s_index, c_index)
        if value is None:
            findings.append(Finding(
                "ERROR", "chart-annotation-index",
                f"标注 {POINT_ATTR_TEXT}={s_index}:{c_index} 超出 spec 数据范围", label,
            ))
            continue
        by_series_points.setdefault(s_index, []).append((c_index, value, float(xy[1])))
    for s_index, entries in by_series_points.items():
        if len(entries) < 3:
            continue
        entries_sorted = sorted(entries, key=lambda item: item[1])
        (c_low, v_low, y_low), (c_high, v_high, y_high) = entries_sorted[0], entries_sorted[-1]
        if abs(v_high - v_low) < 1e-9 or abs(y_high - y_low) < 1e-9:
            continue
        slope = (y_high - y_low) / (v_high - v_low)
        if slope >= 0:
            findings.append(Finding(
                "ERROR", "chart-geometry-mismatch",
                f"系列{s_index}：点 y 随数值增大而未上升（斜率 {slope:.3f} 应为负）", label,
            ))
            continue
        for c_index, value, y_value in entries:
            predicted = y_low + slope * (value - v_low)
            if abs(predicted - y_value) > tol:
                findings.append(Finding(
                    "ERROR", "chart-geometry-mismatch",
                    f"系列{s_index} 类目{c_index}：点 y={y_value:.1f} 与数值 {value} 不在同一条直线上"
                    f"（应为 {predicted:.1f}，容差 {tol:.1f}）", label,
                ))
                break


def check_spec_chart(
    chart: dict,
    index: int,
    anchors: dict[str, cs.ChartAnchor],
    viewbox: tuple[float, float],
    findings: list[Finding],
    strict_geometry: bool,
    default_source: object = None,
) -> str | None:
    label = _chart_label(chart, index)
    chart_type = chart.get("type")
    if chart_type not in cs.SUPPORTED_TYPES:
        findings.append(Finding(
            "ERROR", "chart-type-unsupported",
            f"type={chart_type!r} 不在支持集 {list(cs.SUPPORTED_TYPES)}（按形状交付）", label,
        ))
        return None
    if chart_type in cs.GROUPED_TYPES:
        grouping = chart.get("grouping", "clustered")
        if grouping not in cs.GROUPINGS:
            findings.append(Finding(
                "ERROR", "chart-grouping-invalid", f"grouping={grouping!r} 必须是 clustered/stacked", label,
            ))
    if chart_type == "bar":
        orientation = chart.get("orientation", "vertical")
        if orientation not in cs.ORIENTATIONS:
            findings.append(Finding(
                "ERROR", "chart-orientation-invalid", f"orientation={orientation!r} 必须是 vertical/horizontal", label,
            ))
    source = chart.get("source") or default_source
    if source not in cs.SOURCES:
        findings.append(Finding(
            "WARNING", "chart-source-missing",
            f"source={source!r} 未标明数值来源（应为 {'/'.join(cs.SOURCES)}），无法追溯", label,
        ))

    categories = chart.get("categories")
    if not isinstance(categories, list) or not categories:
        findings.append(Finding("ERROR", "chart-categories-empty", "categories 必须是非空数组", label))
        return None
    for c_index, value in enumerate(categories):
        if isinstance(value, (list, dict)) or value is None:
            findings.append(Finding(
                "ERROR", "chart-category-invalid", f"categories[{c_index}] 必须是标量：{value!r}", label,
            ))
    if len(categories) > 60:
        findings.append(Finding(
            "WARNING", "chart-categories-many", f"categories 有 {len(categories)} 项，原生图表可读性可能很差", label,
        ))

    values_by_series = _check_series_values(chart, label, findings)
    for s_index, values in enumerate(values_by_series):
        if len(values) != len(categories):
            findings.append(Finding(
                "ERROR", "chart-length-mismatch",
                f"series[{s_index}] 有 {len(values)} 个数值，categories 有 {len(categories)} 项", label,
            ))
    if chart_type in cs.PIE_TYPES and len(values_by_series) != 1:
        findings.append(Finding(
            "ERROR", "chart-pie-multi-series",
            f"饼图/环形图只支持单系列，当前有 {len(values_by_series)} 个", label,
        ))

    axis = _check_axis(chart, values_by_series, label, findings)

    colors = chart.get("colors")
    if colors is not None:
        if not isinstance(colors, list):
            findings.append(Finding("ERROR", "chart-color-format", "colors 必须是数组", label))
        else:
            for color in colors:
                if cs.parse_hex_color(color) is None:
                    findings.append(Finding(
                        "ERROR", "chart-color-format",
                        f"颜色 {color!r} 不是 3/6 位十六进制纯色（渐变/命名色不受支持）", label,
                    ))

    for key in ("labels", "legend", "grid"):
        option = chart.get(key)
        malformed_show = isinstance(option, dict) and "show" in option and not isinstance(option["show"], bool)
        if option is not None and (not isinstance(option, dict) or malformed_show):
            findings.append(Finding(
                "WARNING", "chart-option-shape", f"{key} 结构异常（应为对象且 show 为布尔）", label,
            ))

    anchor_id = chart.get("anchor")
    if not isinstance(anchor_id, str) or not anchor_id:
        findings.append(Finding("ERROR", "chart-anchor-unknown", "anchor 缺失或不是字符串", label))
        return None
    anchor = anchors.get(anchor_id)
    if anchor is None:
        findings.append(Finding(
            "ERROR", "chart-anchor-unknown", f"SVG 中找不到 data-pptx-chart=\"{anchor_id}\" 的图表组", label,
        ))
        return None
    check_anchor(anchor, viewbox, label, findings)
    if anchor.rect:
        _check_geometry_annotations(anchor, chart, axis, values_by_series, label, findings, strict_geometry)
    return anchor_id


