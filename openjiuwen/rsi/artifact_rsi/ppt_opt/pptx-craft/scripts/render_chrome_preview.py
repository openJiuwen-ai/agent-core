#!/usr/bin/env python3
"""Render preset chrome templates and update template.json preview metadata.

LibreOffice is intentionally invoked only when available in the caller's environment.
依赖缺失时**降级退出**（3）并逐条打印 `CHROME_PREVIEW_DEGRADED:`：不写 `preview/chrome.png`、
不回填 `template.json`——宁可让下游 `check-style.mjs` 明确报「预览未注册」，也不留下
一张没人验证过的图。

退出码: 0=渲染完成, 1=渲染失败, 3=缺渲染依赖而降级（未写任何文件）
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
STYLES = ROOT / "references" / "styles"
NS = {"p": "http://schemas.openxmlformats.org/presentationml/2006/main"}
DEFAULT_SOFFICE = "/Applications/LibreOffice.app/Contents/MacOS/soffice"
NON_PRESET_STYLES = {"user-style", "style-authoring-guide"}

logger = logging.getLogger(__name__)


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_json(path: Path, data: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def canvas(pptx: Path) -> tuple[int, int]:
    with ZipFile(pptx) as archive:
        root = ET.fromstring(archive.read("ppt/presentation.xml"))
    size = root.find("p:sldSz", NS)
    if size is None:
        raise ValueError("presentation has no slide size")
    return int(size.attrib["cx"]), int(size.attrib["cy"])


def run_tool(command: list[str]) -> None:
    try:
        subprocess.run(
            command, check=True, timeout=240, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
    except subprocess.CalledProcessError as error:
        # CalledProcessError 的 str() 只有退出码；失败原因在被吞掉的 stderr 里
        detail = (error.stderr or error.stdout or "").strip()[-500:]
        tool = Path(command[0]).name
        raise RuntimeError(f"{tool} exited {error.returncode}: {detail or '(no output)'}") from error


def render(style_id: str, soffice: str, directory: Path | None = None) -> None:
    """directory 显式给出时渲染任意模板目录（含适配器产出的自定义模板）。"""
    directory = directory or (STYLES / style_id)
    pptx = directory / "template.pptx"
    manifest_path = directory / "template.json"
    if not directory.is_dir() or not pptx.is_file() or not manifest_path.is_file():
        raise ValueError(f"unknown or incomplete preset: {style_id}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    canvas(pptx)
    chrome_canvas = manifest["chrome"]["canvas"]
    width, height = int(chrome_canvas["width"]), int(chrome_canvas["height"])
    with tempfile.TemporaryDirectory(prefix="pptx-chrome-preview-") as temp_name:
        temp = Path(temp_name)
        profile = temp / "profile"
        run_tool([
            soffice, f"-env:UserInstallation={profile.as_uri()}", "--headless",
            "--convert-to", "pdf", "--outdir", str(temp), str(pptx),
        ])
        pdf = temp / "template.pdf"
        if not pdf.is_file():
            raise ValueError("LibreOffice did not produce template.pdf")
        pdftoppm = shutil.which("pdftoppm") or "pdftoppm"
        run_tool([
            pdftoppm, "-png", "-singlefile", "-scale-to-x", str(width), "-scale-to-y", str(height),
            str(pdf), str(temp / "chrome"),
        ])
        image = temp / "chrome.png"
        if not image.is_file():
            raise ValueError("pdftoppm did not produce chrome.png")
        preview = directory / "preview"
        preview.mkdir(exist_ok=True)
        target = preview / "chrome.png"
        target_tmp = target.with_suffix(".png.tmp")
        target_tmp.write_bytes(image.read_bytes())
        target_tmp.replace(target)
    manifest.setdefault("chrome", {}).setdefault("preview", {})
    manifest["chrome"]["preview"].update({
        "file": "preview/chrome.png",
        "sha256": digest(directory / "preview/chrome.png"),
        "width": width,
        "height": height,
    })
    write_json(manifest_path, manifest)
    logger.info("%s: rendered %dx%d", style_id, width, height)


EXIT_OK = 0
EXIT_ERROR = 1
EXIT_DEGRADED = 3


def missing_render_tools(soffice: str) -> list[str]:
    """返回缺失的渲染依赖；空列表表示可用。"""
    missing = []
    if not (Path(soffice).is_file() or shutil.which(soffice)):
        missing.append(f"LibreOffice（{soffice}）")
    if not shutil.which("pdftoppm"):
        missing.append("pdftoppm（poppler-utils）")
    return missing


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    parser = argparse.ArgumentParser()
    parser.add_argument("--style", action="append", dest="styles")
    parser.add_argument("--dir", dest="directories", action="append",
                        help="模板目录绝对路径（可重复）；与 --style 等价，但支持 references/styles 之外的模板")
    parser.add_argument("--all", action="store_true")
    parser.add_argument("--soffice", default=shutil.which("soffice") or DEFAULT_SOFFICE)
    args = parser.parse_args()
    styles = args.styles or []
    directories = [Path(d).resolve() for d in (args.directories or [])]
    if not directories and (args.all or not styles):
        styles = sorted(p.stem for p in STYLES.glob("*.md") if p.stem not in NON_PRESET_STYLES)
    targets = [*styles, *(directory.name for directory in directories)]
    if not targets:
        parser.error("no template selected: pass --style <id>, --dir <path> or --all")

    missing = missing_render_tools(args.soffice)
    if missing:
        reason = "、".join(missing)
        for target in targets:
            logger.warning(
                "CHROME_PREVIEW_DEGRADED: %s: 缺少渲染依赖 %s；未写入 preview/chrome.png，template.json 保持未注册",
                target, reason,
            )
        logger.warning("请在带 LibreOffice + poppler 的环境重跑；或让适配阶段自带的 Spire 路径产出 preview/chrome.png。")
        return EXIT_DEGRADED

    failed = 0
    for style_id in styles:
        try:
            render(style_id, args.soffice)
        except Exception as error:  # 单个模板失败不影响其余模板；退出码统一在末尾给
            failed += 1
            logger.error("CHROME_PREVIEW_FAILED: %s: %s", style_id, error)
    for directory in directories:
        try:
            render(directory.name, args.soffice, directory)
        except Exception as error:
            failed += 1
            logger.error("CHROME_PREVIEW_FAILED: %s: %s", directory.name, error)
    return EXIT_ERROR if failed else EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
