#!/usr/bin/env python3
"""Shared contracts for the image2pptx source-asset machinery.

仓内新增模块（见 ../SKILL.md）。本文件承载 `crop_source_asset.py`、
`verify_assets.py` 与 `preflight_svg.py` 共用的小工具：常量、finding 形状、
JSON 读写、sha256、主色采集、资产编号与登记表读写、`.watermark-skip.json` 维护。

Pillow 只被裁图与读尺寸用到（`require_pillow()` / `image_size()` / `palette_of()`），
是**软依赖**：未安装时其余功能照常工作。
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sys
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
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


try:
    from PIL import Image
except ImportError:  # pragma: no cover - reported by check_python_deps.py and require_pillow()
    Image = None  # type: ignore[assignment]

REGISTRY_NAME = "source_image_assets.json"
WATERMARK_SKIP_NAME = ".watermark-skip.json"
ASSET_DIR = Path("source_assets") / "images"
SCHEMA_VERSION = "pptx-craft-material-v1"
FORMAT_EXT = {"png": ".png", "jpeg": ".jpg"}
EXT_FORMAT = {".png": "png", ".jpg": "jpeg", ".jpeg": "jpeg"}
VISION_SOURCES = ("pending", "native", "vqa", "error")
# 资产角色：局部内嵌图（默认）与**背景层**。背景层是「源图底色本身是照片/渐变图」
# 时的合法通道：满幅栅格垫底、上方内容仍是可编辑矢量（见 ../SKILL.md §背景层与遮罩层）。
KIND_IMAGE_REGION = "image-region"
KIND_BACKGROUND_LAYER = "background-layer"
ASSET_KINDS = (KIND_IMAGE_REGION, KIND_BACKGROUND_LAYER)
# 抹除区域时向外多吃的像素：文字包围盒是紧贴字形的，外扩一点才能连反锯齿边缘一起去掉。
ERASE_PADDING = 6


@dataclass(frozen=True)
class Finding:
    """One registry, asset, or SVG finding."""

    level: str
    code: str
    message: str
    element: str | None = None


def require_pillow() -> None:
    """Fail with actionable guidance when Pillow is unavailable."""
    if Image is None:
        raise ValueError("需要 Pillow：用 image2pptx/svg2pptx/.venv 的解释器运行，或 pip install Pillow")


def image_size(path: Path) -> tuple[int, int]:
    """Return one image's pixel size."""
    require_pillow()
    with Image.open(path) as image:
        return int(image.size[0]), int(image.size[1])


def palette_of(image, count: int) -> list[str]:
    """Return the dominant colors of one image as ``#RRGGBB`` hex strings."""
    if count <= 0:
        return []
    require_pillow()
    with image.convert("RGB") as sample:
        sample.thumbnail((96, 96))
        quantized = sample.quantize(colors=count, method=Image.Quantize.MEDIANCUT).convert("RGB")
    with quantized:
        counts = quantized.getcolors(maxcolors=256) or []
    ordered = sorted(counts, key=lambda item: (-item[0], item[1]))
    return ["#%02X%02X%02X" % pixel for _occurrences, pixel in ordered[:count]]


def normalized_regions(regions: list[dict], size: tuple[int, int]) -> list[dict]:
    """Clamp ``{x,y,width,height}`` regions to the canvas; drop the empty ones."""
    width, height = size
    kept: list[dict] = []
    for region in regions:
        x0 = max(0, int(region["x"]))
        y0 = max(0, int(region["y"]))
        x1 = min(width, int(region["x"]) + int(region["width"]))
        y1 = min(height, int(region["y"]) + int(region["height"]))
        if x1 - x0 <= 0 or y1 - y0 <= 0:
            continue
        kept.append({"x": x0, "y": y0, "width": x1 - x0, "height": y1 - y0})
    return kept


def erase_regions(
    image,
    regions: list[dict],
    padding: int = ERASE_PADDING,
) -> tuple[object, list[dict]]:
    """Remove the given rectangles from ``image`` by 1-D interpolation.

    源图是一张**成品页**时，底图里已经烘死了本页要矢量重建的文字与色块；不抹掉就会与
    矢量内容重影（且用户改字时旧字仍在）。这里把每个矩形用**两侧/上下原始像素的线性插值**
    填平：平滑照片区抹完基本看不出，高频纹理区会留下柔和条带（被压在上面的矢量内容遮住大部分）。

    返回 ``(新图, 实际生效的未含 padding 的区域)``。donor 一律取自**当前（可能已被前面区域抹过的）
    图像**：这样「红标签矩形」与「它里面的白字」这种**嵌套区域**才不会互相把对方的内容插回来
    （从原图取 donor 时，内层区域的左右 donor 正好落在外层那块红底上，会把红底插回整块）。
    Pillow 软依赖，缺依赖时抛 ``ValueError``。
    """
    require_pillow()
    patched = image.convert("RGB")
    width, height = patched.size
    pixels = patched.load()
    applied = normalized_regions(regions, (width, height))

    for region in applied:
        x0 = max(0, region["x"] - padding)
        y0 = max(0, region["y"] - padding)
        x1 = min(width, region["x"] + region["width"] + padding)
        y1 = min(height, region["y"] + region["height"] + padding)
        if x1 - x0 < 2 or y1 - y0 < 2:
            continue
        has_left, has_right = x0 > 0, x1 < width
        has_top, has_bottom = y0 > 0, y1 < height
        if not (has_left or has_right or has_top or has_bottom):
            continue
        # 先取好 donor 行/列：写回时会覆盖同一块像素。
        left_column = [pixels[x0 - 1, y] for y in range(y0, y1)] if has_left else []
        right_column = [pixels[x1, y] for y in range(y0, y1)] if has_right else []
        top_row = [pixels[x, y0 - 1] for x in range(x0, x1)] if has_top else []
        bottom_row = [pixels[x, y1] for x in range(x0, x1)] if has_bottom else []
        span_x = max(1, x1 - x0 - 1)
        span_y = max(1, y1 - y0 - 1)
        for row, y in enumerate(range(y0, y1)):
            for column, x in enumerate(range(x0, x1)):
                samples: list[tuple[float, float, float]] = []
                if has_left and has_right:
                    left = left_column[row]
                    right = right_column[row]
                    t = column / span_x
                    samples.append(tuple(left[c] * (1 - t) + right[c] * t for c in range(3)))
                if has_top and has_bottom:
                    top = top_row[column]
                    bottom = bottom_row[column]
                    t = row / span_y
                    samples.append(tuple(top[c] * (1 - t) + bottom[c] * t for c in range(3)))
                if not samples:
                    continue
                pixels[x, y] = tuple(
                    int(sum(sample[channel] for sample in samples) / len(samples)) for channel in range(3)
                )
    return patched, applied


def sha256_file(path: Path) -> str:
    """Return the SHA-256 hex digest of one file."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def read_json(path: Path) -> dict | None:
    """Read a JSON object, returning None when absent and raising on malformed content."""
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        raise ValueError(f"{path} 不是合法 JSON：{exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{path} 顶层必须是 JSON object")
    return data


def write_json(path: Path, payload: dict) -> None:
    """Write one JSON object atomically."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def emit_findings(findings: list[Finding], as_json: bool) -> None:
    """Publish findings to stdout as JSON or human-readable lines (chart-native convention)."""
    if as_json:
        _emit(json.dumps([asdict(item) for item in findings], ensure_ascii=False, indent=2))
        return
    for item in findings:
        location = f" ({item.element})" if item.element else ""
        _emit(f"{item.level:<7} {item.code}: {item.message}{location}")


def timestamp() -> str:
    """Return an ISO-8601 UTC timestamp with millisecond precision."""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def next_asset_id(registry: dict) -> str:
    """Return the next ``img-NNN`` identifier after the highest registered one."""
    highest = 0
    for entry in registry.get("images", []):
        if not isinstance(entry, dict):
            continue
        match = re.fullmatch(r"img-(\d+)", str(entry.get("id", "")))
        if match:
            highest = max(highest, int(match.group(1)))
    return f"img-{highest + 1:03d}"


def asset_kind(entry: dict) -> str:
    """Return one registry entry's asset kind, defaulting to a bounded image region."""
    provenance = entry.get("provenance")
    kind = provenance.get("kind") if isinstance(provenance, dict) else None
    return str(kind) if kind else KIND_IMAGE_REGION


def registry_entries(registry_path: Path) -> dict[str, dict] | None:
    """Return registered relative paths mapped to their full entries, or None when absent."""
    if not registry_path.is_file():
        return None
    payload = json.loads(registry_path.read_text(encoding="utf-8"))
    resolved: dict[str, dict] = {}
    for entry in payload.get("images", []):
        if isinstance(entry, dict) and entry.get("path"):
            resolved[str(entry["path"])] = entry
    return resolved


def registry_assets(registry_path: Path) -> dict[str, Path] | None:
    """Return registered relative paths mapped to absolute paths, or None when absent."""
    entries = registry_entries(registry_path)
    if entries is None:
        return None
    return {
        relative: (registry_path.parent / relative).resolve()
        for relative in entries
    }


def upsert_asset(output_dir: Path, entry: dict, source_info: dict) -> Path:
    """Insert or replace one registry entry; return the registry path."""
    registry_path = output_dir / REGISTRY_NAME
    registry = read_json(registry_path) or {"schemaVersion": SCHEMA_VERSION, "images": []}
    registry.setdefault("schemaVersion", SCHEMA_VERSION)
    registry.setdefault("images", [])
    images = [
        item for item in registry["images"]
        if not (isinstance(item, dict) and item.get("id") == entry["id"])
    ]
    images.append(entry)
    registry["images"] = images
    registry["generatedAt"] = timestamp()
    registry["sourceImage"] = source_info
    write_json(registry_path, registry)
    return registry_path


def register_watermark_skip(output_dir: Path, absolute_paths: list[str]) -> Path:
    """Union the given absolute paths into ``{output_dir}/.watermark-skip.json``."""
    manifest_path = output_dir / WATERMARK_SKIP_NAME
    manifest = read_json(manifest_path) or {"paths": []}
    existing = manifest.get("paths")
    if not isinstance(existing, list):
        raise ValueError(f"{manifest_path} 的 paths 必须是数组")
    merged = {str(item) for item in existing if isinstance(item, str)}
    merged.update(absolute_paths)
    manifest["paths"] = sorted(merged)
    write_json(manifest_path, manifest)
    return manifest_path


def bootstrap_sibling_imports() -> None:
    """Put this scripts directory on sys.path so sibling modules import flat (chart-native pattern).

    直接执行脚本时 Python 已把脚本目录放在 ``sys.path[0]``；此处只作导入兜底，且用 append
    而非 ``insert(0, ...)``——不抢占既有搜索顺序，避免同名模块被遮蔽（G.PSL.03）。
    """
    scripts_dir = str(Path(__file__).resolve().parent)
    if scripts_dir not in sys.path:
        sys.path.append(scripts_dir)
