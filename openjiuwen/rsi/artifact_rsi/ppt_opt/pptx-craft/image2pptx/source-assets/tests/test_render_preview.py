"""Tests for the pinned renderer helper (render_preview.py).

两轮会话都在这里翻车：路由只说「渲染成 PNG 做视觉复核」，没钉渲染器，模型于是用
`qlmanage -t -s 1400 output-1.svg` 渲出 1400x1400 的方形画布，VQA 据此报「右侧被裁切」——
复核结论与产物无关。本文件锁定三件事：

- SVG 渲染尺寸必须**逐像素等于画布**（`svg-render-size-mismatch` 就是 qlmanage 方形陷阱的探测器）；
- PPTX 渲染宽高比必须等于 `ppt/presentation.xml` 的 `sldSz`；
- chromium 定位顺序（显式参数 → 环境变量 → Playwright 缓存目录）。

真正调用浏览器的用例在没有 chromium 时自动跳过，其余全部是确定性单测。

Run with any Python >= 3.10:

    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from PIL import Image

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "render_preview.py"


def load_module():
    spec = importlib.util.spec_from_file_location("render_preview", SCRIPT_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load {SCRIPT_PATH}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def write_png(path: Path, size: tuple[int, int]) -> None:
    Image.new("RGB", size, (10, 20, 30)).save(path)


def write_pptx(path: Path, sld_sz: str) -> None:
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "ppt/presentation.xml",
            '<?xml version="1.0"?><p:presentation xmlns:p="x">'
            f'<p:sldIdLst/><p:sldSz {sld_sz}/></p:presentation>',
        )


class RenderPreviewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.module = load_module()

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def codes(self, finding) -> str:
        return "" if finding is None else finding.code

    def test_parse_size_accepts_both_notations(self) -> None:
        self.assertEqual(self.module.parse_size("2572x1428"), (2572, 1428))
        self.assertEqual(self.module.parse_size("1400,778"), (1400, 778))
        self.assertEqual(self.module.parse_size("  800 X 600 "), (800, 600))
        for bad in ("", "800", "0x100", "axb"):
            self.assertIsNone(self.module.parse_size(bad))

    def test_png_size_reads_ihdr_without_pillow(self) -> None:
        png = self.root / "a.png"
        write_png(png, (37, 19))
        self.assertEqual(self.module.png_size(png), (37, 19))
        self.assertIsNone(self.module.png_size(self.root / "missing.png"))
        self.assertIsNone(self.module.png_size(SCRIPT_PATH))

    def test_svg_canvas_size_prefers_viewbox(self) -> None:
        svg = self.root / "a.svg"
        svg.write_text(
            '<svg xmlns="http://www.w3.org/2000/svg" width="10" height="20" viewBox="0 0 300 150"/>',
            encoding="utf-8",
        )
        self.assertEqual(self.module.svg_canvas_size(svg), (300.0, 150.0))

    def test_slide_aspect_reads_sldsz(self) -> None:
        widescreen = self.root / "16x9.pptx"
        write_pptx(widescreen, 'cx="12192000" cy="6858000"')
        self.assertAlmostEqual(self.module.slide_aspect(widescreen), 16 / 9, places=4)

        flipped = self.root / "flipped.pptx"
        write_pptx(flipped, 'cy="6858000" cx="12192000"')
        self.assertAlmostEqual(self.module.slide_aspect(flipped), 16 / 9, places=4)

        broken = self.root / "broken.pptx"
        broken.write_bytes(b"not a zip")
        self.assertIsNone(self.module.slide_aspect(broken))

    def test_svg_render_size_mismatch_is_the_qlmanage_square_guard(self) -> None:
        square = self.root / "rendered.png"
        write_png(square, (1400, 1400))
        finding = self.module.verify_svg_render(square, (2572, 1428))
        self.assertEqual(self.codes(finding), "svg-render-size-mismatch")
        self.assertIn("qlmanage", finding.message)

        exact = self.root / "exact.png"
        write_png(exact, (2572, 1428))
        self.assertIsNone(self.module.verify_svg_render(exact, (2572, 1428)))

    def test_chromium_is_located_from_the_env_var_first(self) -> None:
        fake = self.root / "chrome-headless-shell"
        fake.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake.chmod(0o755)
        with mock.patch.dict(os.environ, {"PPTX_CRAFT_CHROMIUM": str(fake)}, clear=False):
            self.assertEqual(self.module.locate_chromium(), fake)

    def test_a_bogus_explicit_path_falls_through_to_the_cache(self) -> None:
        """`--chromium` 是候选而非唯一来源；CLI 层才把「不存在」当错误（见下一条）。"""
        with mock.patch.dict(os.environ, {"PPTX_CRAFT_CHROMIUM": ""}, clear=False):
            found = self.module.locate_chromium(str(self.root / "nope"))
        self.assertEqual(found, self.module.locate_chromium())

    def test_cli_rejects_a_bogus_explicit_chromium(self) -> None:
        svg = self.root / "page.svg"
        svg.write_text(
            '<svg xmlns="http://www.w3.org/2000/svg" width="64" height="40" viewBox="0 0 64 40"/>',
            encoding="utf-8",
        )
        result = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "--svg", str(svg), "--json",
             "--output", str(self.root / "out.png"), "--chromium", str(self.root / "nope")],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("chromium-not-found", result.stdout)

    def test_playwright_browsers_path_is_honoured(self) -> None:
        root = self.root / "browsers"
        binary = root / "chromium_headless_shell-1200" / "chrome-linux" / "headless_shell"
        binary.parent.mkdir(parents=True)
        binary.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        binary.chmod(0o755)
        with mock.patch.dict(
            os.environ,
            {"PLAYWRIGHT_BROWSERS_PATH": str(root), "PPTX_CRAFT_CHROMIUM": "", "LOCALAPPDATA": ""},
            clear=False,
        ):
            self.assertEqual(self.module.locate_chromium(), binary)

    def test_render_svg_end_to_end_when_chromium_is_available(self) -> None:
        chromium = self.module.locate_chromium()
        if chromium is None:
            self.skipTest("本机没有 Playwright chromium headless shell")
        svg = self.root / "page.svg"
        svg.write_text(
            '<svg xmlns="http://www.w3.org/2000/svg" width="64" height="40" viewBox="0 0 64 40">'
            '<rect x="0" y="0" width="64" height="40" fill="#123456"/></svg>',
            encoding="utf-8",
        )
        output = self.root / "page.svg.png"
        self.assertIsNone(self.module.render_svg(svg, output, (64, 40), chromium))
        self.assertEqual(self.module.png_size(output), (64, 40))

    def test_cli_rejects_missing_input_and_bad_size(self) -> None:
        missing = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "--svg", str(self.root / "gone.svg"), "--json",
             "--output", str(self.root / "out.png")],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(missing.returncode, 1)
        self.assertIn("svg-not-found", missing.stdout)

        svg = self.root / "page.svg"
        svg.write_text(
            '<svg xmlns="http://www.w3.org/2000/svg" width="64" height="40" viewBox="0 0 64 40"/>',
            encoding="utf-8",
        )
        bad_size = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "--svg", str(svg), "--size", "wide", "--json",
             "--output", str(self.root / "out.png")],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(bad_size.returncode, 1)
        self.assertIn("invalid-size", bad_size.stdout)


if __name__ == "__main__":
    unittest.main()
