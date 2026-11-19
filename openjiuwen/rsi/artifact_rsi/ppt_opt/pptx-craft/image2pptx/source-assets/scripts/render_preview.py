#!/usr/bin/env python3
"""Render an SVG or a PPTX to PNG with a **pinned** renderer and assert its geometry.

仓内新增模块（见 ../SKILL.md）。过去两轮会话都在这里翻车：路由只说「渲染成 PNG 做视觉
复核」，没钉渲染器，于是模型拿 `qlmanage -t -s 1400 output-1.svg` 渲出来一张
**1400x1400 的方形画布**（`qlmanage` 对 SVG 强制正方形容器），VQA 据此报「右侧被裁切」，
复核结论与产物无关。

本脚本把渲染这件事钉死：

- **SVG → Playwright 的 chromium headless shell**，`--window-size={W},{H}`，渲完**断言
  PNG 尺寸逐像素等于 SVG 画布**（不等即 `svg-render-size-mismatch`）。`qlmanage` 禁止用于 SVG。
- **PPTX → `qlmanage -t -s <长边>`**（macOS），渲完**断言 PNG 宽高比等于
  `ppt/presentation.xml` 的 `sldSz`**（不等即 `pptx-render-aspect-mismatch`）。
  **本脚本不做 LibreOffice 降级**：qlmanage 不可用或渲不出 PNG 时返回
  `pptx-renderer-unavailable`，并在消息里提示人工用 `soffice --headless --convert-to pdf`
  再逐页转图（这一步是路由 6a 的人工后续动作，不由本脚本代跑）。

只读源文件、只写一张 PNG；不需要 Pillow（PNG 尺寸直接读 IHDR）。

退出码：``0`` 成功；``1`` 失败（渲染器缺失 / 渲染失败 / 几何断言不过）。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.append(_SCRIPTS_DIR)

from asset_registry import Finding, emit_findings  # noqa: E402
from svg_canvas import canvas_size  # noqa: E402

# 与幻灯片宽高比的最大允许偏差（渲染器可能做 1px 取整）。
ASPECT_TOLERANCE = 0.01
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
CHROMIUM_GLOBS = (
    "chromium_headless_shell-*/chrome-headless-shell-mac-*/chrome-headless-shell",
    "chromium_headless_shell-*/chrome-linux*/headless_shell",
    "chromium_headless_shell-*/chrome-win*/headless_shell.exe",
    "chromium-*/chrome-mac*/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing",
)


def parse_size(value: str) -> tuple[int, int] | None:
    """Parse ``WxH`` / ``W,H`` into a positive pixel size."""
    parts = re.findall(r"\d+", value or "")
    if len(parts) != 2:
        return None
    width, height = (int(part) for part in parts)
    return (width, height) if width > 0 and height > 0 else None


def png_size(path: Path) -> tuple[int, int] | None:
    """Read a PNG's pixel size straight from the IHDR chunk (no Pillow needed)."""
    try:
        with open(path, "rb") as handle:
            header = handle.read(24)
    except OSError:
        return None
    if len(header) < 24 or not header.startswith(PNG_MAGIC):
        return None
    width, height = struct.unpack(">II", header[16:24])
    return int(width), int(height)


def svg_canvas_size(path: Path) -> tuple[float, float] | None:
    """Read the intended canvas size of an SVG (viewBox first, then width/height)."""
    try:
        root = ET.parse(path).getroot()
    except (ET.ParseError, OSError):
        return None
    size = canvas_size(root)
    return size if size[0] > 0 and size[1] > 0 else None


def slide_aspect(path: Path) -> float | None:
    """Return a PPTX's slide width/height ratio from ``ppt/presentation.xml``."""
    try:
        with zipfile.ZipFile(path) as archive:
            xml = archive.read("ppt/presentation.xml").decode("utf-8", "ignore")
    except (OSError, KeyError, zipfile.BadZipFile):
        return None
    match = re.search(r"<p:sldSz[^>]*\bcx=\"(\d+)\"[^>]*\bcy=\"(\d+)\"", xml)
    if not match:
        match = re.search(r"<p:sldSz[^>]*\bcy=\"(\d+)\"[^>]*\bcx=\"(\d+)\"", xml)
        if not match:
            return None
        height, width = (int(match.group(1)), int(match.group(2)))
    else:
        width, height = (int(match.group(1)), int(match.group(2)))
    return width / height if height else None


def chromium_candidates(explicit: str | None) -> list[Path]:
    """Return the chromium headless-shell candidates in resolution order."""
    candidates: list[Path] = []
    for value in (explicit, os.environ.get("PPTX_CRAFT_CHROMIUM")):
        if value:
            candidates.append(Path(value).expanduser())
    roots: list[Path] = []
    env_root = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
    if env_root:
        roots.append(Path(env_root).expanduser())
    home = Path.home()
    roots.extend([
        home / "Library" / "Caches" / "ms-playwright",
        home / ".cache" / "ms-playwright",
        Path(os.environ.get("LOCALAPPDATA", "")) / "ms-playwright" if os.environ.get("LOCALAPPDATA") else Path(""),
    ])
    for root in roots:
        if not root or not root.is_dir():
            continue
        for pattern in CHROMIUM_GLOBS:
            candidates.extend(sorted(path for path in root.glob(pattern) if path.is_file()))
    return candidates


def locate_chromium(explicit: str | None = None) -> Path | None:
    """Return the first usable chromium headless-shell binary."""
    for candidate in chromium_candidates(explicit):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    return None


def verify_svg_render(output: Path, expected: tuple[int, int]) -> Finding | None:
    """Assert a rendered SVG PNG is exactly the canvas size (the qlmanage-square guard)."""
    actual = png_size(output)
    if actual != expected:
        return Finding(
            "ERROR",
            "svg-render-size-mismatch",
            f"渲染图 {actual} != SVG 画布 {expected}：渲染器没有按画布尺寸出图"
            "（典型成因是用 qlmanage 渲 SVG——它把画布塞进正方形容器，右侧会被切）",
        )
    return None


def render_svg(svg: Path, output: Path, size: tuple[float, float], chromium: Path) -> Finding | None:
    """Render one SVG at exactly ``size``; return an ERROR finding on failure."""
    output.parent.mkdir(parents=True, exist_ok=True)
    command = [
        str(chromium),
        "--headless",
        "--disable-gpu",
        "--no-sandbox",
        "--hide-scrollbars",
        f"--screenshot={output}",
        f"--window-size={int(round(size[0]))},{int(round(size[1]))}",
        svg.resolve().as_uri(),
    ]
    try:
        completed = subprocess.run(command, capture_output=True, text=True, timeout=180, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return Finding("ERROR", "svg-render-failed", f"chromium 渲染失败：{exc}")
    if completed.returncode != 0 or not output.is_file():
        detail = (completed.stderr or completed.stdout or "").strip().splitlines()[-1:] or [""]
        return Finding("ERROR", "svg-render-failed", f"chromium 退出码 {completed.returncode}：{detail[0]}")
    return verify_svg_render(output, (int(round(size[0])), int(round(size[1]))))


def render_pptx(pptx: Path, output: Path, long_edge: int | None) -> Finding | None:
    """Render one PPTX with qlmanage (macOS); LibreOffice is only hinted, never run."""
    output.parent.mkdir(parents=True, exist_ok=True)
    expected_aspect = slide_aspect(pptx)
    with tempfile.TemporaryDirectory() as scratch:
        scratch_path = Path(scratch)
        executable = shutil.which("qlmanage")
        produced: Path | None = None
        if executable:
            size = long_edge or 1600
            try:
                subprocess.run(
                    [executable, "-t", "-s", str(size), "-o", str(scratch_path), str(pptx)],
                    capture_output=True, text=True, timeout=180, check=False,
                )
            except (OSError, subprocess.TimeoutExpired):
                pass
            published = next(iter(sorted(scratch_path.glob("*.png"))), None)
        if published is None:
            soffice = shutil.which("soffice") or shutil.which("libreoffice")
            hint = (
                "可用 LibreOffice 手工替代：`soffice --headless --convert-to pdf <pptx>` 再逐页转图"
                if soffice
                else "本机既没有可用的 qlmanage 产物，也没有 LibreOffice"
            )
            return Finding(
                "ERROR",
                "pptx-renderer-unavailable",
                f"{hint}。如实报告「PPTX 视觉复核未完成」，**不得**用 SVG 渲染图顶替",
            )
        output.write_bytes(published.read_bytes())

    actual = png_size(output)
    if actual is None:
        return Finding("ERROR", "pptx-render-failed", f"{output} 不是合法 PNG")
    if expected_aspect:
        actual_aspect = actual[0] / actual[1] if actual[1] else 0.0
        if abs(actual_aspect - expected_aspect) > ASPECT_TOLERANCE:
            return Finding(
                "ERROR",
                "pptx-render-aspect-mismatch",
                f"渲染图宽高比 {actual_aspect:.3f} != 幻灯片 {expected_aspect:.3f}"
                f"（{actual[0]}x{actual[1]}）：渲染器把画布塞进了错误的容器，这张图不能作为复核依据",
            )
    return None


def main() -> int:
    """Run the pinned renderer."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--svg", type=Path, help="待渲染的 SVG（用 Playwright chromium，禁用 qlmanage）")
    source.add_argument("--pptx", type=Path, help="待渲染的 PPTX（qlmanage；不可用时提示人工用 LibreOffice）")
    parser.add_argument("--output", type=Path, required=True, help="输出 PNG 路径")
    parser.add_argument("--size", help="SVG 渲染尺寸 WxH；缺省取 SVG 自身画布")
    parser.add_argument("--long-edge", type=int, help="PPTX 渲染长边像素（缺省 1600）")
    parser.add_argument("--chromium", help="显式指定 chromium headless-shell 路径")
    parser.add_argument("--json", action="store_true", help="输出结构化 JSON")
    args = parser.parse_args()

    findings: list[Finding] = []
    if args.svg is not None:
        if not args.svg.is_file():
            findings.append(Finding("ERROR", "svg-not-found", f"{args.svg} 不存在"))
        else:
            size = parse_size(args.size) if args.size else None
            if args.size and size is None:
                findings.append(Finding("ERROR", "invalid-size", f"--size 期望 WxH，实际 {args.size}"))
            if size is None:
                measured = svg_canvas_size(args.svg)
                size = (int(round(measured[0])), int(round(measured[1]))) if measured else None
            if size is None:
                findings.append(Finding("ERROR", "svg-canvas-unknown", "读不到 SVG 画布尺寸，请显式传 --size WxH"))
            else:
                explicit = Path(args.chromium).expanduser() if args.chromium else None
                if explicit is not None and not (explicit.is_file() and os.access(explicit, os.X_OK)):
                    findings.append(Finding(
                        "ERROR", "chromium-not-found",
                        f"--chromium 指定的 {explicit} 不存在或不可执行；不要静默退回缓存目录里的其它浏览器",
                    ))
                    chromium = None
                elif explicit is not None:
                    chromium = explicit
                else:
                    chromium = locate_chromium()
                if chromium is None:
                    if not findings:
                        findings.append(Finding(
                            "ERROR",
                            "svg-renderer-unavailable",
                            "找不到 Playwright 的 chromium headless shell：确认 skill 的 check-env 通过，"
                            "或用 --chromium / PPTX_CRAFT_CHROMIUM 显式指定。**不要退回 qlmanage 渲 SVG**",
                        ))
                else:
                    failure = render_svg(args.svg, args.output, size, chromium)
                    if failure:
                        findings.append(failure)
                    else:
                        findings.append(Finding(
                            "INFO", "svg-rendered",
                            f"{args.output} @ {size[0]}x{size[1]}（chromium {chromium}）",
                        ))
    else:
        if not args.pptx.is_file():
            findings.append(Finding("ERROR", "pptx-not-found", f"{args.pptx} 不存在"))
        else:
            failure = render_pptx(args.pptx, args.output, args.long_edge)
            if failure:
                findings.append(failure)
            else:
                findings.append(Finding("INFO", "pptx-rendered", f"{args.output} @ {png_size(args.output)}"))

    emit_findings(findings, args.json)
    return 1 if any(item.level == "ERROR" for item in findings) else 0


if __name__ == "__main__":
    sys.exit(main())
