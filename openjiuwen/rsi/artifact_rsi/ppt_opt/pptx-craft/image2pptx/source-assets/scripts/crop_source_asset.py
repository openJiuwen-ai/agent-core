#!/usr/bin/env python3
"""Crop one region of a user-supplied source image into a registered PPTX asset.

仓内新增模块（见 ../SKILL.md）。上游 `image2pptx/image-to-editable-svg` 与
`image2pptx/svg2pptx` 保持上游原样，本脚本只做「把源图的一块区域裁成资产 + 登记」。

- 抽取：``--source SRC --output-dir DIR --region <x,y,w,h|WxH+X+Y>``
- 背景层：``--kind background-layer --region 0,0,<源图宽>,<源图高>``（满幅垫底，其余内容仍矢量重建）
  可再叠加 ``--erase-region x,y,w,h``（可重复）：把底图里**已经烘死、本页要矢量重建**的内容
  抹掉（成品页截图必须这么做，否则底图文字与矢量文字重影）
- 自检：``--verify --output-dir DIR [--svg A.svg ...]``（等价于 verify_assets.py）

产物：

- ``{output_dir}/source_assets/images/{asset_id}.{png|jpg}``  1:1 裁切，不放大
- ``{output_dir}/source_image_assets.json``                   资产登记表（pptx-craft-material-v1）
- ``{output_dir}/.watermark-skip.json``                       绝对路径清单，供 image_watermark hook 跳过

退出码：``0`` 通过；``1`` 存在 ERROR（``--strict`` 时 WARNING 也算失败）。
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
from dataclasses import dataclass, field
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

from asset_registry import (  # noqa: E402
    ASSET_DIR,
    ASSET_KINDS,
    ERASE_PADDING,
    EXT_FORMAT,
    FORMAT_EXT,
    KIND_BACKGROUND_LAYER,
    KIND_IMAGE_REGION,
    VISION_SOURCES,
    Finding,
    emit_findings,
    erase_regions,
    next_asset_id,
    palette_of,
    read_json,
    register_watermark_skip,
    require_pillow,
    sha256_file,
    upsert_asset,
)
from verify_assets import verify  # noqa: E402

REGION_CSV = re.compile(r"^\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*$")
REGION_IM = re.compile(r"^\s*(\d+)\s*[xX]\s*(\d+)\s*\+\s*(\d+)\s*\+\s*(\d+)\s*$")
# 资产 id 只能是**一个文件名**：不含路径分隔符、不以 `.`/`-` 开头、不含 `..`。
# 否则 `--asset-id ../../x` 会把资产写到 source_assets/images 之外（实测可逃出 output_dir），
# 而脚本仍以退出码 0 报 [OK]，登记表与 .watermark-skip.json 也会记下这个越界路径。
ASSET_ID = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]*$")


@dataclass
class CropRequest:
    """Resolved crop arguments."""

    source: Path
    output_dir: Path
    region: tuple[int, int, int, int]
    asset_id: str | None = None
    description: str = ""
    vision_source: str = "pending"
    image_format: str = "auto"
    palette_size: int = 6
    entities: list[str] = field(default_factory=list)
    kind: str = KIND_IMAGE_REGION
    erase_regions: list[dict] = field(default_factory=list)


def parse_region(text: str) -> tuple[int, int, int, int]:
    """Parse ``x,y,w,h`` or ``WxH+X+Y`` into (x, y, width, height)."""
    im = REGION_IM.match(text)
    if im:
        width, height, x, y = (int(value) for value in im.groups())
        return x, y, width, height
    csv = REGION_CSV.match(text)
    if csv:
        return tuple(int(value) for value in csv.groups())  # type: ignore[return-value]
    raise ValueError(f"无法解析 --region {text!r}；用 x,y,w,h 或 WxH+X+Y")


def parse_asset_id(value: str) -> str:
    """Validate an explicit ``--asset-id``: a bare filename, never a path.

    资产落盘路径由 id 拼出（``source_assets/images/{id}.png``），所以 id 里出现路径分隔符或
    ``..`` 就会写到资产目录、甚至 `{output_dir}` 之外。这里直接拒绝，而不是事后纠正。
    """
    asset_id = value.strip()
    if not ASSET_ID.fullmatch(asset_id) or ".." in asset_id:
        raise ValueError(
            f"--asset-id {value!r} 非法：只能是文件名（ASCII 字母/数字/下划线开头，可含 . - _），"
            f"不得包含路径分隔符或 `..`——资产必须落在 {ASSET_DIR} 内"
        )
    return asset_id


def matching_background_asset(registry: dict, source: Path, region: tuple[int, int, int, int]) -> str | None:
    """Return the id of an existing background layer for the same source region, if any.

    背景层是**一源一页一条**：预检报了 `baked-content-collision` 之后，模型会补 `--erase-region`
    重抽一次。若这次又铸一个新 id，SVG 仍指着旧图 → 碰撞照旧 → 无限循环。所以同源同区域的
    背景层重抽一律**替换原条目**（`--asset-id` 显式指定时以显式值为准）。
    """
    x, y, width, height = region
    wanted = (x, y, width, height)
    for entry in registry.get("images", []):
        if not isinstance(entry, dict):
            continue
        provenance = entry.get("provenance")
        if not isinstance(provenance, dict) or provenance.get("kind") != KIND_BACKGROUND_LAYER:
            continue
        if str(provenance.get("sourcePath") or "") != str(source.resolve()):
            continue
        existing = provenance.get("region")
        if not isinstance(existing, dict):
            continue
        current = (
            int(existing.get("x", -1)),
            int(existing.get("y", -1)),
            int(existing.get("width", -1)),
            int(existing.get("height", -1)),
        )
        if current == wanted and entry.get("id"):
            return str(entry["id"])
    return None


def crop(request: CropRequest) -> dict:
    """Crop one region and register it; return the receipt payload."""
    require_pillow()
    from PIL import Image

    if not request.source.is_file():
        raise ValueError(f"源图不存在：{request.source}")
    output_dir = request.output_dir
    if not output_dir.is_dir():
        raise ValueError(f"输出目录不存在：{output_dir}（先跑 skill CLI 的 generate-timestamp-dir）")

    x, y, width, height = request.region
    if width <= 0 or height <= 0:
        raise ValueError(f"区域尺寸必须为正：{width}x{height}")
    if request.kind not in ASSET_KINDS:
        raise ValueError(f"未知资产角色 {request.kind!r}；可选 {', '.join(ASSET_KINDS)}")
    explicit_id = parse_asset_id(request.asset_id) if request.asset_id else None

    image_format = request.image_format
    if image_format == "auto":
        image_format = EXT_FORMAT.get(request.source.suffix.lower(), "png")

    with Image.open(request.source) as image:
        source_width, source_height = image.size
        out_of_source = x < 0 or y < 0 or x + width > source_width or y + height > source_height
        if out_of_source:
            raise ValueError(f"区域 ({x},{y},{width},{height}) 超出源图范围 {source_width}x{source_height}")
        if request.kind == KIND_BACKGROUND_LAYER and (x, y, width, height) != (0, 0, source_width, source_height):
            raise ValueError(
                f"背景层必须满幅：--kind {KIND_BACKGROUND_LAYER} 的区域必须是 0,0,{source_width},{source_height}"
                f"（源图尺寸），实际 {x},{y},{width},{height}；不满幅会在幻灯片上留下未覆盖的边条。"
                "要裁局部内嵌图请用默认 --kind image-region"
            )
        if request.erase_regions and request.kind != KIND_BACKGROUND_LAYER:
            raise ValueError(
                f"--erase-region 只对 --kind {KIND_BACKGROUND_LAYER} 有意义：它的坐标是**源图像素**，"
                "只在满幅背景层下与资产坐标一一对应。局部内嵌图请直接裁出不含内容的区域"
            )

        registry = read_json(output_dir / "source_image_assets.json") or {"images": []}
        reused = None if explicit_id else matching_background_asset(registry, request.source, request.region)
        asset_id = explicit_id or reused or next_asset_id(registry)
        relative_path = ASSET_DIR / f"{asset_id}{FORMAT_EXT[image_format]}"
        destination = output_dir / relative_path
        images_root = (output_dir / ASSET_DIR).resolve()
        if destination.resolve().parent != images_root:
            raise ValueError(
                f"asset-path-out-of-scope: {asset_id!r} 解析到 {destination.parent}，"
                f"资产必须落在 {images_root} 内"
            )
        destination.parent.mkdir(parents=True, exist_ok=True)

        with image.crop((x, y, x + width, y + height)) as cropped:
            erased: list[dict] = []
            if request.erase_regions:
                cropped, erased = erase_regions(cropped, request.erase_regions, ERASE_PADDING)
            save_options = {"quality": 95} if image_format == "jpeg" else {}
            cropped.save(destination, format=image_format.upper(), **save_options)
            palette = palette_of(cropped, request.palette_size)

    source_sha = sha256_file(request.source)
    entry = {
        "id": asset_id,
        "path": relative_path.as_posix(),
        "understandPath": relative_path.as_posix(),
        "provenance": {
            "file": request.source.name,
            "kind": request.kind,
            "anchor": "region",
            "sourcePath": str(request.source.resolve()),
            "sourceWidth": source_width,
            "sourceHeight": source_height,
            "sourceSha256": source_sha,
            "region": {"x": x, "y": y, "width": width, "height": height},
            "erasedRegions": erased,
            "erasePadding": ERASE_PADDING if erased else 0,
        },
        "width": width,
        "height": height,
        "mimeType": f"image/{image_format}",
        "bytes": destination.stat().st_size,
        "immutable": True,
        "required": False,
        "description": request.description or None,
        "entities": list(request.entities),
        "typeDetection": None,
        "palette": palette,
        "tone": None,
        "styleCategory": None,
        "isValid": False,
        "visionSource": request.vision_source,
    }

    registry_path = upsert_asset(
        output_dir,
        entry,
        {
            "path": str(request.source.resolve()),
            "width": source_width,
            "height": source_height,
            "sha256": source_sha,
        },
    )
    watermark_path = register_watermark_skip(output_dir, [str(destination.resolve())])

    return {
        "assetId": asset_id,
        "kind": request.kind,
        "path": relative_path.as_posix(),
        "absolutePath": str(destination.resolve()),
        "region": {"x": x, "y": y, "width": width, "height": height},
        "erasedRegions": erased,
        "replaced": reused is not None,
        "source": {
            "path": str(request.source.resolve()),
            "width": source_width,
            "height": source_height,
            "sha256": source_sha,
        },
        "palette": entry["palette"],
        "bytes": entry["bytes"],
        "registry": str(registry_path),
        "watermarkSkip": str(watermark_path),
    }


def main() -> int:
    """Run the command-line asset cropper or verifier."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--output-dir", type=Path, required=True, help="会话 {output_dir}")
    parser.add_argument("--source", type=Path, help="源图（抽取模式必填）")
    parser.add_argument("--region", help="x,y,w,h 或 WxH+X+Y（抽取模式必填）")
    parser.add_argument(
        "--asset-id",
        help=f"资产 id，缺省按已登记的最大编号 +1。只能是文件名（不得含路径分隔符或 `..`），最终落在 {ASSET_DIR}/",
    )
    parser.add_argument("--description", default="", help="资产用途/内容一句话说明")
    parser.add_argument(
        "--kind",
        choices=ASSET_KINDS,
        default=KIND_IMAGE_REGION,
        help=f"资产角色：{KIND_IMAGE_REGION}=局部内嵌图（默认）；"
        f"{KIND_BACKGROUND_LAYER}=满幅背景层（源图底色本身是照片/渐变图时，区域须等于整幅源图）",
    )
    parser.add_argument(
        "--erase-region",
        action="append",
        default=[],
        metavar="x,y,w,h",
        help=f"仅 --kind {KIND_BACKGROUND_LAYER}：把底图里已烘死、本页要矢量重建的内容抹掉（源图像素坐标，可重复）。"
        "成品页截图必须对每处文字/色块各传一次，否则底图内容会与矢量内容重影",
    )
    parser.add_argument("--entity", action="append", default=[], help="资产内的实体名，可重复")
    parser.add_argument("--vision-source", choices=VISION_SOURCES, default="pending")
    parser.add_argument("--format", choices=("auto", "png", "jpeg"), default="auto")
    parser.add_argument("--palette-size", type=int, default=6, help="登记的主色数量，0 表示不采集")
    parser.add_argument("--verify", action="store_true", help="自检模式：校验登记表、资产文件与 SVG 引用")
    parser.add_argument("--svg", type=Path, action="append", default=[], help="自检模式要一并检查的 SVG，可重复")
    parser.add_argument("--strict", action="store_true", help="自检模式下 WARNING 也算失败")
    parser.add_argument("--json", action="store_true", help="输出结构化 JSON")
    args = parser.parse_args()

    if args.verify:
        findings, code = verify(args.output_dir, args.svg, args.strict)
        emit_findings(findings, args.json)
        return code

    if args.source is None or args.region is None:
        parser.error("抽取模式需要 --source 与 --region")
    try:
        erase = [
            {"x": r[0], "y": r[1], "width": r[2], "height": r[3]}
            for r in (parse_region(value) for value in args.erase_region)
        ]
        receipt = crop(CropRequest(
            source=args.source,
            output_dir=args.output_dir,
            region=parse_region(args.region),
            asset_id=args.asset_id,
            description=args.description,
            vision_source=args.vision_source,
            image_format=args.format,
            palette_size=args.palette_size,
            entities=list(args.entity),
            kind=args.kind,
            erase_regions=erase,
        ))
    except (ValueError, OSError, ImportError) as exc:
        emit_findings([Finding("ERROR", "crop-failed", str(exc))], args.json)
        return 1

    if args.json:
        _emit(json.dumps(receipt, ensure_ascii=False, indent=2))
    else:
        erased = len(receipt.get("erasedRegions") or [])
        suffix = f", erased {erased} region(s)" if erased else ""
        _emit(
            f"[OK] asset {receipt['assetId']} ({receipt['kind']}) -> {receipt['path']} "
            f"({receipt['region']['width']}x{receipt['region']['height']}, {receipt['bytes']} bytes{suffix})"
        )
        _emit(f"[OK] registry {receipt['registry']}")
        _emit(f"[OK] watermark-skip {receipt['watermarkSkip']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
