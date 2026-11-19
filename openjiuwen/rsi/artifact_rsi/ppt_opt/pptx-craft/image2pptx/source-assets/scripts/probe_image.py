#!/usr/bin/env python3
"""Deterministic pixel probe: the measurement instrument of the image2pptx route.

仓内新增模块（见 ../SKILL.md）。上游 `image2pptx/image-to-editable-svg` 与
`image2pptx/svg2pptx` 保持上游原样；本脚本是本路由「先测量再作画」用的**测量仪器**：
只读源图、只打印数字，**不写任何文件、不生成几何**（描摹轮廓是另一回事，见路由
§像素扫描的允许边界）。

- 整体（缺省）：尺寸、四角/中心配色、近似主色、逐行/逐列亮度剖面与**区块边界候选**
- 定点补测：`--rows` / `--cols` 扫描线色带（真实像素坐标 + 每段均色）
- 取色：`--points x,y ...` 读指定点的精确 hex（四角/中心也走同一取色路径）
- `--json`：同一份数据，结构化输出

亮度按 ITU-R 601 计算（等价于 PIL `L`）：``0.299R + 0.587G + 0.114B``。
`PALETTE_APPROX` 是缩略图量化结果，只用于判断色调，**不能当精确色值**。

退出码：``0`` 成功；``1`` 参数/IO/Pillow 失败（`--json` 时输出 ERROR finding）。
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from dataclasses import dataclass
from pathlib import Path


def _emit(message: str, *, error: bool = False) -> None:
    """CLI 输出统一走 logging（G.LOG.02）；每次调用重绑当前 sys 流，保持 print 的语义。"""
    cli_logger = logging.getLogger("pptx-craft.cli")
    if not cli_logger.handlers:
        cli_handler = logging.StreamHandler()
        cli_handler.setFormatter(logging.Formatter("%(message)s"))
        cli_logger.addHandler(cli_handler)
        cli_logger.setLevel(logging.INFO)
        cli_logger.propagate = False
    target_stream = sys.stderr if error else sys.stdout
    cli_logger.handlers[0].stream = target_stream
    if error:
        cli_logger.error(message)
    else:
        cli_logger.info(message)


_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.append(_SCRIPTS_DIR)

from asset_registry import Finding, emit_findings, palette_of, require_pillow  # noqa: E402


def hex_of(pixel: tuple[int, int, int]) -> str:
    """Return one RGB triple as ``#RRGGBB``."""
    return "#%02X%02X%02X" % tuple(pixel[:3])


def luma(pixel: tuple[int, int, int]) -> float:
    """Return the ITU-R 601 brightness of one RGB triple."""
    return pixel[0] * 0.299 + pixel[1] * 0.587 + pixel[2] * 0.114


def pixel_at(image, x: int, y: int) -> tuple[int, int, int]:
    """Return the RGB triple at ``(x, y)``, bounds-checked by the caller."""
    return image.getpixel((x, y))[:3]


def brightness_profile(image, axis: str) -> list[float]:
    """Return the exact per-row / per-column mean brightness of one image.

    The averaging happens inside Pillow's ``BOX`` resize, so the profile is
    computed at full resolution without a Python pixel loop.
    """
    from PIL import Image

    resample = getattr(Image, "Resampling", Image).BOX
    grey = image.convert("L")
    size = (1, image.height) if axis == "row" else (image.width, 1)
    return [float(value) for value in grey.resize(size, resample).tobytes()]


def bucketize(profile: list[float], buckets: int) -> list[dict]:
    """Summarize a full-resolution profile into evenly sized buckets."""
    buckets = max(1, min(buckets, len(profile)))
    out = []
    for index in range(buckets):
        low = index * len(profile) // buckets
        high = (index + 1) * len(profile) // buckets
        chunk = profile[low:high] or [0.0]
        out.append({"bucket": index, "range": [low, high], "brightness": round(sum(chunk) / len(chunk), 1)})
    return out


def find_edges(profile: list[float], threshold: float, max_edges: int, gap: int = 2) -> list[dict]:
    """Return the strongest brightness steps of a profile as band-boundary candidates."""
    hits = [index for index in range(1, len(profile)) if abs(profile[index] - profile[index - 1]) >= threshold]
    groups: list[list[int]] = []
    for index in hits:
        if groups and index - groups[-1][-1] <= gap:
            groups[-1].append(index)
        else:
            groups.append([index])
    edges = []
    for group in groups:
        position = max(group, key=lambda index: abs(profile[index] - profile[index - 1]))
        delta = profile[position] - profile[position - 1]
        edges.append(
            {
                "position": position,
                "delta": round(delta, 1),
                "direction": "darker" if delta < 0 else "lighter",
            }
        )
    edges.sort(key=lambda edge: -abs(edge["delta"]))
    return edges[:max_edges]


def scan_line(image, coord: int, axis: str, quant: int, min_run: int, max_runs: int) -> dict:
    """Return the color runs of one scan line (row at ``y``, or column at ``x``)."""
    if axis == "row":
        data = image.crop((0, coord, image.width, coord + 1)).tobytes()
    else:
        data = image.crop((coord, 0, coord + 1, image.height)).tobytes()
    line = [tuple(data[index:index + 3]) for index in range(0, len(data), 3)]
    bounds: list[tuple[int, int]] = []
    start = 0
    current = tuple(value // quant for value in line[0])
    for index in range(1, len(line)):
        quantized = tuple(value // quant for value in line[index])
        if quantized != current:
            bounds.append((start, index))
            start, current = index, quantized
    bounds.append((start, len(line)))

    runs = []
    for low, high in bounds:
        if high - low < min_run:
            continue
        run_pixels = line[low:high]
        mean = tuple(sum(pixel[channel] for pixel in run_pixels) // len(run_pixels) for channel in range(3))
        runs.append({"start": low, "end": high, "hex": hex_of(mean), "brightness": round(luma(mean), 1)})
    return {"axis": axis, "coord": coord, "runs": runs[:max_runs], "hidden": max(0, len(runs) - max_runs)}


def parse_points(values: list[str], width: int, height: int) -> list[tuple[int, int]]:
    """Parse ``x,y`` point arguments and bounds-check them."""
    points = []
    for value in values:
        parts = str(value).split(",")
        if len(parts) != 2 or not all(part.strip().lstrip("-").isdigit() for part in parts):
            raise ValueError(f"无法解析 --points {value!r}；用 x,y")
        x, y = (int(part) for part in parts)
        if not (0 <= x < width and 0 <= y < height):
            raise ValueError(f"点 ({x},{y}) 超出源图范围 {width}x{height}")
        points.append((x, y))
    return points


def parse_coords(values: list[str], limit: int, axis: str) -> list[int]:
    """Parse comma-separated scan-line coordinates and bounds-check them."""
    coords = []
    for value in values:
        for item in str(value).replace(" ", "").split(","):
            if not item:
                continue
            if not item.isdigit():
                raise ValueError(f"无法解析 --{axis} {item!r}；用逗号分隔的非负整数")
            coord = int(item)
            if coord >= limit:
                raise ValueError(f"扫描线 {axis}={coord} 超出源图范围（上限 {limit - 1}）")
            coords.append(coord)
    return coords


def four_corners(width: int, height: int) -> dict[str, tuple[int, int]]:
    """Return the four corner sample points, inset by 2 px where the image allows it."""
    dx = max(0, min(2, width - 1))
    dy = max(0, min(2, height - 1))
    return {
        "TL": (dx, dy),
        "TR": (width - 1 - dx, dy),
        "BL": (dx, height - 1 - dy),
        "BR": (width - 1 - dx, height - 1 - dy),
    }


@dataclass(frozen=True)
class ProbeRequest:
    """一次像素探测的全部入参（G.FNM.03：参数多且相关，用具名形式封装）。"""

    source: Path
    buckets: int
    threshold: float
    palette_size: int
    rows: list[int] | None
    cols: list[int] | None
    points: list[str]
    quant: int
    min_run: int
    max_runs: int
    max_edges: int


def probe(request: ProbeRequest) -> dict:
    """Measure one source image and return the receipt payload."""
    source, buckets, threshold = request.source, request.buckets, request.threshold
    palette_size, rows, cols = request.palette_size, request.rows, request.cols
    points, quant = request.points, request.quant
    min_run, max_runs, max_edges = request.min_run, request.max_runs, request.max_edges
    require_pillow()
    if not source.is_file():
        raise ValueError(f"源图不存在：{source}")

    from PIL import Image

    with Image.open(source) as raw:
        image = raw.convert("RGB")
        width, height = image.size
        scan_rows = parse_coords(rows or [], height, "rows")
        scan_cols = parse_coords(cols or [], width, "cols")
        point_list = parse_points(points, width, height)

        receipt: dict = {
            "source": str(source),
            "size": {"width": width, "height": height},
            "aspect": round(width / height, 4),
            "palette_approx": palette_of(image, palette_size),
            "points": [{"point": [x, y], "hex": hex_of(pixel_at(image, x, y))} for x, y in point_list],
        }

        if scan_rows or scan_cols:
            receipt["mode"] = "scanline"
            receipt["scanlines"] = [scan_line(image, coord, "row", quant, min_run, max_runs) for coord in scan_rows]
            receipt["scanlines"] += [scan_line(image, coord, "col", quant, min_run, max_runs) for coord in scan_cols]
            return receipt

        corners = four_corners(width, height)
        receipt["mode"] = "overview"
        receipt["corners"] = {name: {"point": list(point), "hex": hex_of(pixel_at(image, *point))}
                              for name, point in corners.items()}
        receipt["center"] = {"point": [width // 2, height // 2],
                             "hex": hex_of(pixel_at(image, width // 2, height // 2))}
        for axis in ("row", "col"):
            profile = brightness_profile(image, axis)
            receipt[f"{axis}_profile"] = bucketize(profile, buckets)
            receipt[f"{axis}_edges"] = find_edges(profile, threshold, max_edges)
        return receipt


def render_text(receipt: dict) -> None:
    """Print one receipt as the human/model-readable measurement report."""
    size = receipt["size"]
    _emit(f"SIZE {size['width']}x{size['height']}")
    _emit(f"ASPECT {receipt['aspect']}")
    if receipt["mode"] == "overview":
        for name, item in receipt["corners"].items():
            x, y = item["point"]
            _emit(f"CORNER {name}({x},{y}) {item['hex']}")
        x, y = receipt["center"]["point"]
        _emit(f"CENTER({x},{y}) {receipt['center']['hex']}")
    if receipt["mode"] == "overview" and receipt["palette_approx"]:
        _emit("PALETTE_APPROX(量化缩略采样，精确色用 POINT/CORNER) " + " ".join(receipt["palette_approx"]))
    for item in receipt["points"]:
        x, y = item["point"]
        _emit(f"POINT({x},{y}) {item['hex']}")

    if receipt["mode"] == "scanline":
        for line in receipt["scanlines"]:
            _emit(f"--- {line['axis'].upper()} {line['coord']} ---")
            for run in line["runs"]:
                _emit(f"  [{run['start']:>5}..{run['end']:>5}] {run['hex']} b={run['brightness']}")
            if line["hidden"]:
                _emit(f"  ... ({line['hidden']} runs hidden by --max-runs)")
        return

    for key, label in (("row", "ROW"), ("col", "COL")):
        _emit(f"{label}PROFILE buckets={len(receipt[f'{key}_profile'])}")
        for item in receipt[f"{key}_profile"]:
            low, high = item["range"]
            _emit(f"{label[0]}{item['bucket']} {'y' if key == 'row' else 'x'}{low}-{high} {item['brightness']}")
        _emit(f"{label}EDGES")
        for edge in receipt[f"{key}_edges"]:
            position = edge["position"]
            _emit(f"  {'y' if key == 'row' else 'x'}={position} delta={edge['delta']} {edge['direction']}")


def main() -> int:
    """Run the pixel probe."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--source", type=Path, required=True, help="源图绝对路径")
    parser.add_argument("--rows", action="append", default=[], help="行扫描线 y 坐标，逗号分隔，可重复")
    parser.add_argument("--cols", action="append", default=[], help="列扫描线 x 坐标，逗号分隔，可重复")
    parser.add_argument("--points", action="append", default=[], help="取色点 x,y，可重复")
    parser.add_argument("--buckets", type=int, default=48, help="整体剖面的桶数（缺省 48）")
    parser.add_argument("--edge-threshold", type=float, default=6.0, help="区块边界候选的亮度阶跃阈值")
    parser.add_argument("--max-edges", type=int, default=12, help="每轴最多报几条边界候选")
    parser.add_argument("--palette-size", type=int, default=6, help="主色数量，0 表示不采集")
    parser.add_argument("--quant", type=int, default=24, help="扫描线色带量化步长（0-255 每通道）")
    parser.add_argument("--min-run", type=int, default=4, help="短于此像素数的色带不报")
    parser.add_argument("--max-runs", type=int, default=40, help="每条扫描线最多报几条色带")
    parser.add_argument("--json", action="store_true", help="输出结构化 JSON")
    args = parser.parse_args()

    if args.buckets <= 0 or args.quant <= 0:
        parser.error("--buckets 与 --quant 必须为正整数")
    request = ProbeRequest(
        source=args.source,
        buckets=args.buckets,
        threshold=args.edge_threshold,
        palette_size=args.palette_size,
        rows=list(args.rows),
        cols=list(args.cols),
        points=list(args.points),
        quant=args.quant,
        min_run=args.min_run,
        max_runs=args.max_runs,
        max_edges=args.max_edges,
    )
    try:
        receipt = probe(request)
    except (ValueError, OSError, ImportError) as exc:
        emit_findings([Finding("ERROR", "probe-failed", str(exc))], args.json)
        return 1

    if args.json:
        _emit(json.dumps(receipt, ensure_ascii=False, indent=2))
    else:
        render_text(receipt)
    return 0


if __name__ == "__main__":
    sys.exit(main())
