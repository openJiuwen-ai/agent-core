#!/usr/bin/env python3
"""Merge single-page image2pptx decks into one deck, preserving native charts.

仓内新增脚本（见 ../SKILL.md）。图片转换路由的「组页」**只能**用它把**已注入原生图表**的
单页 `output-{i}.pptx` 按页序拼成最终 PPTX：

- 把 SVG 重新整批转换一次**不是**组页——那会丢掉 G3′ 刚注入的 `ppt/charts/*`，退回形状版；
- 各页画布不一致时组页必然留下整条白边，所以本脚本在合并前**断言所有输入的幻灯片尺寸
  （`sldSz`）一致**，不一致即失败且不写盘。

每张幻灯片连同其相关部件（图表、内嵌工作簿、图片）一起深拷贝，并重映射关系 id；**媒体部件
按内容去重**（同一资产被多页引用只落一份，partname 复用第一次落地时的名字——转换器按内容
哈希命名媒体，哈希末位不是数字时沿用原名会产出重复部件名的非法 OPC 包）。写出前在临时文件上
核对「页数 == 各输入页数之和」「chart / embedding 部件数不减少」与「无重复部件名」，通过后
才原子替换到目标路径。

退出码：``0`` 成功；``1`` 失败（缺文件、尺寸不一致、非 PPTX 包、python-pptx 不可用、写盘后核对不通过）。
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import logging
import os
import re
import sys
import zipfile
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
    from pptx import Presentation
    from pptx.opc.constants import RELATIONSHIP_TYPE as RT
    from pptx.opc.package import PackURI, Part
    from pptx.exc import PackageNotFoundError
except ImportError as exc:  # pragma: no cover - 依赖缺失时给出可读报错
    _emit(f"[FAIL] python-pptx-missing: {exc}；用 image2pptx/svg2pptx/.venv 的解释器运行", error=True)
    raise

REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
SKIP_RELTYPES = {RT.SLIDE_LAYOUT, RT.NOTES_SLIDE}
MEDIA_PART_PREFIX = "/ppt/media/"
MAX_RENAMES = 10000


def _part_template(partname) -> str | None:
    """Return a numbered partname template (``.../slide1.xml`` -> ``.../slide%d.xml``)."""
    name = str(partname)
    templated = re.sub(r"(\d+)(\.[A-Za-z0-9]+)$", r"%d\2", name)
    return templated if templated != name else None


def _content_key(part) -> tuple[str, str]:
    """Return the ``(content type, content digest)`` identity used to dedup media parts."""
    return part.content_type, hashlib.sha256(part.blob).hexdigest()


def _unique_partname(state: dict, partname) -> PackURI:
    """Return a partname that no part of the destination (or this run) has taken yet."""
    name = str(partname)
    if name not in state["used"]:
        return PackURI(name)
    stem, dot, extension = name.rpartition(".")
    for number in range(2, MAX_RENAMES):
        candidate = f"{stem}-{number}.{extension}" if dot else f"{name}-{number}"
        if candidate not in state["used"]:
            return PackURI(candidate)
    raise ValueError(f"partname-exhausted: 无法为 {name} 找到可用的部件名")  # pragma: no cover


def _new_state(dst_package) -> dict:
    """Build the clone state: per-source cache, media dedup index, taken partnames."""
    media: dict[tuple[str, str], object] = {}
    used: set[str] = set()
    for part in dst_package.iter_parts():
        used.add(str(part.partname))
        if str(part.partname).startswith(MEDIA_PART_PREFIX):
            media.setdefault(_content_key(part), part)
    return {"cache": {}, "media": media, "used": used}


def _clone_part(part, dst_package, state: dict):
    """Deep-clone one package part with its relationship graph (media deduped by content)."""
    cached = state["cache"].get(id(part))
    if cached is not None:
        return cached
    is_media = str(part.partname).startswith(MEDIA_PART_PREFIX)
    key = _content_key(part) if is_media else None
    if key is not None:
        existing = state["media"].get(key)
        if existing is not None:
            state["cache"][id(part)] = existing
            return existing
    template = _part_template(part.partname)
    if template:
        new_partname = dst_package.next_partname(template)
        if str(new_partname) in state["used"]:
            new_partname = _unique_partname(state, new_partname)
    else:
        new_partname = _unique_partname(state, part.partname)
    state["used"].add(str(new_partname))
    new_part = Part(new_partname, part.content_type, dst_package, blob=part.blob)
    state["cache"][id(part)] = new_part
    if key is not None:
        state["media"][key] = new_part
    rid_map = {}
    for rid, rel in part.rels.items():
        if rel.is_external:
            new_rid = new_part.relate_to(rel.target_ref, rel.reltype, is_external=True)
        else:
            new_rid = new_part.relate_to(_clone_part(rel.target_part, dst_package, state), rel.reltype)
        rid_map[rid] = new_rid
    if str(new_partname).lower().endswith(".xml") and rid_map:
        text = new_part.blob.decode("utf-8")
        for old, new in rid_map.items():
            if old != new:
                text = text.replace(f'"{old}"', f'"{new}"')
        new_part.blob = text.encode("utf-8")
    return new_part


def _clone_slide(src_slide, dst_presentation, state: dict):
    """Append one slide (and everything it references) to the destination deck."""
    dst_slide = dst_presentation.slides.add_slide(dst_presentation.slide_layouts[6])
    for shape in list(dst_slide.shapes):
        shape.element.getparent().remove(shape.element)
    src_part, dst_part = src_slide.part, dst_slide.part
    rid_map = {}
    for rid, rel in src_part.rels.items():
        if rel.reltype in SKIP_RELTYPES:
            continue
        if rel.is_external:
            new_rid = dst_part.relate_to(rel.target_ref, rel.reltype, is_external=True)
        else:
            new_rid = dst_part.relate_to(_clone_part(rel.target_part, dst_part.package, state), rel.reltype)
        rid_map[rid] = new_rid
    for shape in src_slide.shapes:
        element = copy.deepcopy(shape.element)
        for node in element.iter():
            for key in list(node.attrib.keys()):
                if key.startswith(f"{{{REL_NS}}}"):
                    value = node.get(key)
                    if value in rid_map:
                        node.set(key, rid_map[value])
        dst_slide.shapes.element.append(element)
    return dst_slide


def slide_size_emu(pptx_path: Path) -> tuple[int, int]:
    """Return the deck's slide size in EMU."""
    try:
        presentation = Presentation(str(pptx_path))
    except PackageNotFoundError as err:
        raise ValueError(f"pptx-unreadable: {pptx_path} 不是可读的 PPTX 包（{err}）") from err
    return int(presentation.slide_width), int(presentation.slide_height)


def duplicate_names(pptx_path: Path) -> list[str]:
    """Return zip entries that appear more than once (OPC 部件名必须唯一）。"""
    with zipfile.ZipFile(pptx_path) as archive:
        names = archive.namelist()
    return sorted({name for name in names if names.count(name) > 1})


def slide_media_keys(pptx_path: Path) -> set[tuple[str, str]]:
    """Return the content identity of every media part reachable from the deck's slides."""
    presentation = Presentation(str(pptx_path))
    keys: set[tuple[str, str]] = set()
    for slide in presentation.slides:
        for rel in slide.part.rels.values():
            if rel.is_external:
                continue
            part = rel.target_part
            if str(part.partname).startswith(MEDIA_PART_PREFIX):
                keys.add(_content_key(part))
    return keys


def part_counts(pptx_path: Path) -> dict:
    """Count slides and the parts that carry native charts / assets."""
    with zipfile.ZipFile(pptx_path) as archive:
        names = archive.namelist()
    return {
        "slides": len([n for n in names if re.match(r"ppt/slides/slide\d+\.xml$", n)]),
        "charts": len([n for n in names if n.startswith("ppt/charts/chart") and n.endswith(".xml")]),
        "embeddings": len([n for n in names if n.startswith("ppt/embeddings/")]),
        "media": len([n for n in names if n.startswith("ppt/media/")]),
        "has_presentation": "ppt/presentation.xml" in names,
    }


def merge(pptx_paths: list[Path], output: Path) -> dict:
    """Merge ``pptx_paths`` (in page order) into ``output``; raise ValueError on any gate failure."""
    sizes = {path: slide_size_emu(path) for path in pptx_paths}
    distinct = sorted(set(sizes.values()))
    if len(distinct) > 1:
        detail = "、".join(f"{path.name} {size[0]}x{size[1]} EMU" for path, size in sizes.items())
        raise ValueError(
            f"slide-size-mismatch: 各页幻灯片尺寸不一致（{detail}）："
            "组页前必须把各页 SVG 统一到同一批次画布并重转（见 image-to-pptx 路由 §批次画布）"
        )

    before = {path.name: part_counts(path) for path in pptx_paths}
    expected_media: set[tuple[str, str]] = set()
    for path in pptx_paths:
        expected_media |= slide_media_keys(path)
    deck = Presentation(str(pptx_paths[0]))
    state = _new_state(deck.part.package)
    for path in pptx_paths[1:]:
        source = Presentation(str(path))
        for slide in source.slides:
            _clone_slide(slide, deck, state)

    output.parent.mkdir(parents=True, exist_ok=True)
    temp = output.with_name(f".{output.name}.merge-tmp.pptx")
    try:
        deck.save(str(temp))
        if not zipfile.is_zipfile(temp):
            raise ValueError("zip-invalid: 合并结果不是可读的 OOXML 包")
        duplicated = duplicate_names(temp)
        if duplicated:
            raise ValueError(
                f"duplicate-partname: 合并结果里有重复部件名（{', '.join(duplicated)}）；"
                "OPC 要求部件名唯一，Office/WPS 打开会提示需要修复"
            )
        after = part_counts(temp)
        expected_slides = sum(counts["slides"] for counts in before.values())
        if after["slides"] != expected_slides:
            raise ValueError(f"slide-count-mismatch: 合并后 {after['slides']} 页 != 输入合计 {expected_slides} 页")
        for key in ("charts", "embeddings"):
            expected_parts = sum(counts[key] for counts in before.values())
            if after[key] < expected_parts:
                raise ValueError(
                    f"{key}-lost: 合并后 {after[key]} 个 != 输入合计 {expected_parts} 个；"
                    "原生图表不得在组页环节丢失"
                )
        media_after = slide_media_keys(temp)
        if media_after != expected_media:
            raise ValueError(
                f"media-dedup-mismatch: 合并后媒体内容 {len(media_after)} 份 != 各页去重后应得的 "
                f"{len(expected_media)} 份；同一资产被多页引用只能落一份（转换器按内容哈希命名媒"
                "体，按名字复用会产出重复部件名或凭空多出部件）"
            )
        os.replace(temp, output)
    finally:
        if temp.exists():
            temp.unlink()
    return {
        "output": str(output),
        "slide_size_emu": list(distinct[0]),
        "before": before,
        "after": after,
        "media_expected": len(expected_media),
    }


def main() -> int:
    """Run the deck merge."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("pptx", type=Path, nargs="+", metavar="PPTX", help="按页序排列的单页 PPTX；第一份作基底")
    parser.add_argument("-o", "--output", type=Path, required=True, help="合并输出的 PPTX 路径")
    parser.add_argument("--json", action="store_true", help="输出结构化 JSON")
    args = parser.parse_args()

    missing = [path for path in args.pptx if not path.is_file()]
    if missing:
        _emit(f"[FAIL] pptx-not-found: {', '.join(str(path) for path in missing)}", error=True)
        return 1

    try:
        report = merge(list(args.pptx), args.output)
    except (ValueError, KeyError, OSError, zipfile.BadZipFile) as err:
        _emit(f"[FAIL] {err}", error=True)
        return 1

    if args.json:
        _emit(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        _emit(
            f"merged {report['after']['slides']} slide(s) -> {report['output']} "
            f"| charts {report['after']['charts']} | embeddings {report['after']['embeddings']} "
            f"| media {report['after']['media']}"
        )
        for name, counts in report["before"].items():
            _emit(f"  in  {name}: slides {counts['slides']}, charts {counts['charts']}, media {counts['media']}")
        _emit(
            f"  out {Path(report['output']).name}: slides {report['after']['slides']}, "
            f"charts {report['after']['charts']}, embeddings {report['after']['embeddings']}, "
            f"media {report['after']['media']} (deduped {report['media_expected']})"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
