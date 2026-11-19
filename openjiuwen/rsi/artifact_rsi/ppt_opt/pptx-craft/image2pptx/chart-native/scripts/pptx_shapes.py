"""pptx 形状几何遍历：组变换累加、绝对包围盒、锚点内形状收集与清单比对。

被 inject_native_charts.py 调用；纯 XML/lxml 操作，不依赖 python-pptx 的 shape API。
"""
from __future__ import annotations

import re
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

import chart_spec as cs


NS_A = "http://schemas.openxmlformats.org/drawingml/2006/main"
NS_P = "http://schemas.openxmlformats.org/presentationml/2006/main"
NS_C = "http://schemas.openxmlformats.org/drawingml/2006/chart"
QN_SP_PR = f"{{{NS_P}}}spPr"
QN_GRP_SP_PR = f"{{{NS_P}}}grpSpPr"
QN_XFRM = f"{{{NS_A}}}xfrm"
QN_OFF = f"{{{NS_A}}}off"
QN_EXT = f"{{{NS_A}}}ext"
QN_CH_OFF = f"{{{NS_A}}}chOff"
QN_CH_EXT = f"{{{NS_A}}}chExt"
QN_FRAME_XFRM = f"{{{NS_P}}}xfrm"
QN_TIMING = f"{{{NS_P}}}timing"
QN_SP_TGT = f"{{{NS_P}}}spTgt"
QN_BLD_LST = f"{{{NS_P}}}bldLst"
ANIMATION_CONTAINERS = ("childTnLst", "timing", "seq")
SHAPE_TAGS = ("sp", "grpSp", "pic", "graphicFrame", "cxnSp", "contentPart")
IDENTITY = (1.0, 1.0, 0.0, 0.0)  # (sx, sy, tx, ty)
CONTAIN_TOLERANCE_EMU = 2 * cs.EMU_PER_PX


def _int_attr(elem: ET.Element | None, name: str) -> int | None:
    if elem is None:
        return None
    value = elem.get(name)
    try:
        return int(float(value)) if value is not None else None
    except ValueError:
        return None


def _shape_geometry(
    elem: ET.Element, acc: tuple[float, float, float, float],
) -> tuple[float, float, float, float, bool] | None:
    """返回 (x, y, w, h, rotated)；无法测量时 None。"""
    tag = cs.local_name(elem.tag)
    if tag == "graphicFrame":
        xfrm = elem.find(QN_FRAME_XFRM)
    elif tag == "grpSp":
        xfrm = elem.find(QN_GRP_SP_PR)
        xfrm = xfrm.find(QN_XFRM) if xfrm is not None else None
    else:
        sp_pr = elem.find(QN_SP_PR)
        xfrm = sp_pr.find(QN_XFRM) if sp_pr is not None else None
    if xfrm is None:
        return None
    off, ext = xfrm.find(QN_OFF), xfrm.find(QN_EXT)
    ox, oy = _int_attr(off, "x"), _int_attr(off, "y")
    cx, cy = _int_attr(ext, "cx"), _int_attr(ext, "cy")
    if None in (ox, oy, cx, cy):
        return None
    sx, sy, tx, ty = acc
    rotated = bool(xfrm.get("rot")) and xfrm.get("rot") not in ("0", "0.0")
    return (ox * sx + tx, oy * sy + ty, cx * sx, cy * sy, rotated)


def _group_acc(elem: ET.Element, acc: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
    """把子坐标系变换累加到 acc：组内坐标 → slide EMU。"""
    xfrm = elem.find(QN_GRP_SP_PR)
    xfrm = xfrm.find(QN_XFRM) if xfrm is not None else None
    off, ext = (xfrm.find(QN_OFF), xfrm.find(QN_EXT)) if xfrm is not None else (None, None)
    ch_off, ch_ext = (xfrm.find(QN_CH_OFF), xfrm.find(QN_CH_EXT)) if xfrm is not None else (None, None)
    ox, oy = _int_attr(off, "x"), _int_attr(off, "y")
    cx, cy = _int_attr(ext, "cx"), _int_attr(ext, "cy")
    chx, chy = _int_attr(ch_off, "x"), _int_attr(ch_off, "y")
    chcx, chcy = _int_attr(ch_ext, "cx"), _int_attr(ch_ext, "cy")
    if None in (ox, oy, chx, chy, chcx, chcy):
        return acc
    sx = (cx / chcx) if (cx and chcx) else 1.0
    sy = (cy / chcy) if (cy and chcy) else 1.0
    tx = ox - chx * sx
    ty = oy - chy * sy
    psx, psy, ptx, pty = acc
    return (sx * psx, sy * psy, tx * psx + ptx, ty * psy + pty)


def _shape_name(elem: ET.Element) -> str:
    for path in ("p:nvSpPr", "p:nvGrpSpPr", "p:nvPicPr", "p:nvGraphicFramePr", "p:nvCxnSpPr"):
        holder = elem.find(f"{{{NS_P}}}{path.split(':')[1]}")
        if holder is None:
            continue
        cnv = holder.find(f"{{{NS_P}}}cNvPr")
        if cnv is not None and cnv.get("name"):
            return str(cnv.get("name"))
    return ""


def _shape_id(elem: ET.Element) -> str | None:
    for child in elem.iter():
        if cs.local_name(child.tag) == "cNvPr" and child.get("id"):
            return str(child.get("id"))
    return None


def _strip_animation_targets(slide_element: ET.Element, removed_ids: set[str]) -> int:
    """删除形状后同步摘掉指向它们的动画目标，避免 p:timing 悬空（PowerPoint 可能提示修复）。"""
    if not removed_ids:
        return 0
    timing = slide_element.find(QN_TIMING)
    if timing is None:
        return 0
    removed = 0
    for target in list(timing.iter(QN_SP_TGT)):
        if target.get("spid") not in removed_ids:
            continue
        node = target
        parent = node.getparent()
        while parent is not None and cs.local_name(parent.tag) not in ANIMATION_CONTAINERS:
            node, parent = parent, parent.getparent()
        if parent is not None:
            parent.remove(node)
            removed += 1
    bld_lst = timing.find(QN_BLD_LST)
    if bld_lst is not None:
        for item in list(bld_lst):
            if item.get("spid") in removed_ids:
                bld_lst.remove(item)
                removed += 1
    if not list(timing.iter(QN_SP_TGT)):
        slide_element.remove(timing)
    return removed


def _rect_contains(rect: tuple[int, int, int, int], bbox: tuple[float, float, float, float], tol: int) -> bool:
    x, y, w, h = rect
    x0, y0, x1, y1 = bbox
    return (x - tol) <= x0 and (y - tol) <= y0 and x1 <= (x + w + tol) and y1 <= (y + h + tol)


def _collect_deletable(sp_tree: ET.Element, rect: tuple[int, int, int, int]) -> tuple[list[ET.Element], list[str]]:
    """收集完全落在 rect 内的形状；整组命中则删组、不深入。"""
    deletable: list[ET.Element] = []
    warnings: list[str] = []

    def visit(parent: ET.Element, acc: tuple[float, float, float, float]) -> None:
        for child in list(parent):
            tag = cs.local_name(child.tag)
            if tag not in SHAPE_TAGS:
                continue
            geo = _shape_geometry(child, acc)
            if geo is None:
                if tag == "grpSp":
                    visit(child, _group_acc(child, acc))
                continue
            x, y, w, h, rotated = geo
            inside = _rect_contains(rect, (x, y, x + w, y + h), CONTAIN_TOLERANCE_EMU)
            if inside and rotated:
                warnings.append(f"rotated-shape-skipped:{_shape_name(child) or tag}")
                continue
            if inside:
                deletable.append(child)
                continue
            if tag == "grpSp":
                visit(child, _group_acc(child, acc))

    visit(sp_tree, IDENTITY)
    return deletable, warnings


def _inventory(sp_tree: ET.Element, rects: list[tuple[int, int, int, int]]) -> list[tuple]:
    """锚点之外的**叶子**形状清单（类型/名称/绝对坐标尺寸），用于注入前后比对。"""
    entries: list[tuple] = []

    def visit(parent: ET.Element, acc: tuple[float, float, float, float]) -> None:
        for child in list(parent):
            tag = cs.local_name(child.tag)
            if tag not in SHAPE_TAGS:
                continue
            geo = _shape_geometry(child, acc)
            if geo is None:
                if tag == "grpSp":
                    visit(child, _group_acc(child, acc))
                continue
            x, y, w, h, _rotated = geo
            bbox = (x, y, x + w, y + h)
            if any(_rect_contains(rect, bbox, CONTAIN_TOLERANCE_EMU) for rect in rects):
                continue
            entries.append((tag, _shape_name(child), round(x), round(y), round(w), round(h)))
            if tag == "grpSp":
                visit(child, _group_acc(child, acc))

    visit(sp_tree, IDENTITY)
    return sorted(entries, key=lambda item: (item[0], item[1], item[2], item[3]))


def _has_chart_descendant(elem: ET.Element) -> bool:
    return any(cs.local_name(node.tag) == "chart" and node.tag.startswith(f"{{{NS_C}}}") for node in elem.iter())


def _count_parts(pptx_path: Path) -> tuple[int, int]:
    with zipfile.ZipFile(pptx_path) as archive:
        names = archive.namelist()
    charts = [n for n in names if re.fullmatch(r"ppt/charts/chart\d+\.xml", n)]
    embeddings = [n for n in names if n.startswith("ppt/embeddings/")]
    return len(charts), len(embeddings)


