"""chart spec → python-pptx：图表类型映射与样式还原（被 inject_native_charts.py 调用）。"""
from __future__ import annotations

from pptx.chart.data import CategoryChartData
from pptx.dml.color import RGBColor
from pptx.enum.chart import XL_CHART_TYPE, XL_LABEL_POSITION, XL_LEGEND_POSITION
from pptx.util import Pt

import chart_spec as cs

DEFAULT_FONT = "Microsoft YaHei"
DEFAULT_LABEL_SIZE = 9.0
DEFAULT_TICK_SIZE = 8.0


def resolve_chart_type(spec: dict) -> XL_CHART_TYPE:
    """spec.type/grouping/orientation → XL_CHART_TYPE。"""
    chart_type = spec["type"]
    grouping = spec.get("grouping", "clustered")
    horizontal = spec.get("orientation", "vertical") == "horizontal"
    if chart_type == "bar":
        if horizontal:
            return XL_CHART_TYPE.BAR_STACKED if grouping == "stacked" else XL_CHART_TYPE.BAR_CLUSTERED
        return XL_CHART_TYPE.COLUMN_STACKED if grouping == "stacked" else XL_CHART_TYPE.COLUMN_CLUSTERED
    if chart_type == "line":
        return XL_CHART_TYPE.LINE_MARKERS
    if chart_type == "area":
        return XL_CHART_TYPE.AREA_STACKED if grouping == "stacked" else XL_CHART_TYPE.AREA
    if chart_type == "pie":
        return XL_CHART_TYPE.PIE
    if chart_type == "doughnut":
        return XL_CHART_TYPE.DOUGHNUT
    raise ValueError(f"unsupported chart type: {chart_type!r}")


def build_data(spec: dict) -> CategoryChartData:
    """spec.categories/series → CategoryChartData（类别为字符串，数值为 float）。"""
    data = CategoryChartData()
    data.categories = [str(item) for item in spec["categories"]]
    for index, series in enumerate(spec["series"]):
        name = series.get("name") or f"系列{index + 1}"
        data.add_series(str(name), [float(value) for value in series["values"]])
    return data


def _rgb(value: object) -> RGBColor | None:
    hex_value = cs.parse_hex_color(value)
    return RGBColor.from_string(hex_value) if hex_value else None


def _font(font: object, name: str, size: float | None = None, color: object = None) -> None:
    try:
        font.name = name
        if size:
            font.size = Pt(size)
        rgb = _rgb(color)
        if rgb is not None:
            font.color.rgb = rgb
    except (AttributeError, ValueError):
        pass


def apply_style(chart: object, spec: dict) -> list[str]:
    """把 spec 的外观还原到原生图表上；返回无法应用的项（供报告，不抛错）。"""
    warnings: list[str] = []
    chart_type = spec["type"]
    colors = [_rgb(item) for item in (spec.get("colors") or [])]
    colors = [item for item in colors if item is not None]
    labels = spec.get("labels") or {}
    legend = spec.get("legend") or {}
    grid = spec.get("grid") or {}
    axis = spec.get("axis") or {}

    try:
        chart.has_title = False  # 标题留在锚点外的 SVG 图层
    except (AttributeError, ValueError):
        warnings.append("chart-title")

    font_name = str(spec.get("font") or DEFAULT_FONT)
    if hasattr(chart, "font"):
        _font(chart.font, font_name)

    # --- 数据标签 ---
    if labels.get("show"):
        plot = chart.plots[0]
        try:
            plot.has_data_labels = True
            data_labels = plot.data_labels
            fmt = labels.get("numberFormat")
            if fmt:
                data_labels.number_format = str(fmt)
                data_labels.number_format_is_linked = False
            position = labels.get("position")
            mapping = {
                "outsideEnd": XL_LABEL_POSITION.OUTSIDE_END,
                "insideEnd": XL_LABEL_POSITION.INSIDE_END,
                "center": XL_LABEL_POSITION.CENTER,
                "bestFit": XL_LABEL_POSITION.BEST_FIT,
            }
            if position in mapping:
                data_labels.position = mapping[position]
            label_font_size = _as_float(labels.get("fontSize"), DEFAULT_LABEL_SIZE)
            _font(data_labels.font, font_name, label_font_size, labels.get("color"))
        except (AttributeError, ValueError, KeyError) as exc:
            warnings.append(f"data-labels:{exc}")

    # --- 系列配色 ---
    plot = chart.plots[0]
    series_list = list(plot.series)
    if chart_type in cs.PIE_TYPES:
        try:
            plot.vary_by_categories = True
        except (AttributeError, ValueError):
            warnings.append("vary-by-categories")
        for s_index, series in enumerate(series_list):
            points = list(getattr(series, "points", []))
            for p_index, point in enumerate(points):
                rgb = colors[p_index % len(colors)] if colors else None
                if rgb is None:
                    continue
                try:
                    point.format.fill.solid()
                    point.format.fill.fore_color.rgb = rgb
                except (AttributeError, ValueError):
                    warnings.append("pie-point-color")
                    break
        if not colors:
            warnings.append("pie-palette-default")
    else:
        for s_index, series in enumerate(series_list):
            if not colors:
                break
            rgb = colors[s_index % len(colors)]
            try:
                if chart_type == "line":
                    series.format.line.color.rgb = rgb
                    if hasattr(series, "smooth"):
                        series.smooth = False
                else:
                    series.format.fill.solid()
                    series.format.fill.fore_color.rgb = rgb
            except (AttributeError, ValueError) as exc:
                warnings.append(f"series-color:{exc}")

    # --- 图例 ---
    try:
        chart.has_legend = bool(legend.get("show"))
        if chart.has_legend:
            position = str(legend.get("position") or "bottom")
            chart.legend.position = {
                "bottom": XL_LEGEND_POSITION.BOTTOM,
                "top": XL_LEGEND_POSITION.TOP,
                "left": XL_LEGEND_POSITION.LEFT,
                "right": XL_LEGEND_POSITION.RIGHT,
            }.get(position, XL_LEGEND_POSITION.BOTTOM)
            chart.legend.include_in_layout = False
            _font(chart.legend.font, font_name, _as_float(legend.get("fontSize"), DEFAULT_TICK_SIZE))
    except (AttributeError, ValueError) as exc:
        warnings.append(f"legend:{exc}")

    # --- 坐标轴（饼/环无轴） ---
    if chart_type not in cs.PIE_TYPES:
        try:
            value_axis = chart.value_axis
            if axis.get("min") is not None:
                value_axis.minimum_scale = float(axis["min"])
            if axis.get("max") is not None:
                value_axis.maximum_scale = float(axis["max"])
            value_axis.has_major_gridlines = bool(grid.get("value", True))
            _font(value_axis.tick_labels.font, font_name, DEFAULT_TICK_SIZE)
            unit = axis.get("unit")
            if unit:
                value_axis.has_title = True
                value_axis.axis_title.text_frame.text = str(unit)
                _font(value_axis.axis_title.text_frame.paragraphs[0].font, font_name, DEFAULT_TICK_SIZE)
            category_axis = chart.category_axis
            category_axis.has_major_gridlines = bool(grid.get("category", False))
            _font(category_axis.tick_labels.font, font_name, DEFAULT_TICK_SIZE)
        except (AttributeError, ValueError) as exc:
            warnings.append(f"axis:{exc}")

    # --- 柱间距 ---
    if chart_type == "bar":
        try:
            plot.gap_width = int(spec.get("gapWidth", 60))
        except (AttributeError, ValueError, TypeError):
            warnings.append("gap-width")

    return warnings


def _as_float(value: object, default: float) -> float:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
