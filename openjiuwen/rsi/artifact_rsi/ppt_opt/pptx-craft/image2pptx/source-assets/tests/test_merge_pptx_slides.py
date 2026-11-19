"""Tests for the image2pptx deck merge (组页) that must preserve injected native charts.

Run with an interpreter that has python-pptx + Pillow (the route's converter venv):

    ../../svg2pptx/.venv/bin/python -m unittest discover -s tests -v
"""

from __future__ import annotations

import importlib.util
import io
import json
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

try:
    from PIL import Image
    from pptx import Presentation
    from pptx.chart.data import CategoryChartData
    from pptx.enum.chart import XL_CHART_TYPE
    from pptx.util import Inches
except ImportError as exc:  # pragma: no cover
    raise unittest.SkipTest(f"python-pptx/Pillow missing: {exc}")

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "merge_pptx_slides.py"


def load_module():
    spec = importlib.util.spec_from_file_location("merge_pptx_slides", SCRIPT_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load {SCRIPT_PATH}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class MergePptxSlidesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.module = load_module()

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.output_dir = Path(self.temp.name)

    def make_single_slide_deck(self, name: str, size: tuple[float, float] = (13.333, 7.5), values=(10, 20)) -> Path:
        presentation = Presentation()
        presentation.slide_width = Inches(size[0])
        presentation.slide_height = Inches(size[1])
        slide = presentation.slides.add_slide(presentation.slide_layouts[6])
        data = CategoryChartData()
        data.categories = ["A", "B"]
        data.add_series("S", list(values))
        slide.shapes.add_chart(
            XL_CHART_TYPE.COLUMN_CLUSTERED, Inches(1), Inches(1), Inches(4), Inches(3), data
        )
        path = self.output_dir / name
        presentation.save(str(path))
        return path

    def make_deck_with_picture(self, name: str, color: tuple[int, int, int]) -> Path:
        """One slide holding exactly one raster picture (the SVG-rendered asset stand-in)."""
        source = self.output_dir / f"{name}.src.png"
        Image.new("RGB", (40, 40), color).save(source)
        presentation = Presentation()
        slide = presentation.slides.add_slide(presentation.slide_layouts[6])
        slide.shapes.add_picture(str(source), Inches(1), Inches(1), Inches(2), Inches(2))
        path = self.output_dir / name
        presentation.save(str(path))
        return path

    def rename_media(self, deck: Path, new_name: str) -> None:
        """Rename ``image1.png`` to the converter's ``image_{hash}.png`` and keep rels pointing at it."""
        buffer = io.BytesIO()
        with zipfile.ZipFile(deck) as source, zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as target:
            for item in source.infolist():
                data = source.read(item.filename)
                name = item.filename
                if name == "ppt/media/image1.png":
                    name = f"ppt/media/{new_name}"
                elif name.endswith(".rels"):
                    data = data.replace(b"../media/image1.png", f"../media/{new_name}".encode())
                target.writestr(name, data)
        deck.write_bytes(buffer.getvalue())

    def run_cli(self, *args: str) -> tuple[str, int]:
        result = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), *args],
            capture_output=True,
            text=True,
            check=False,
        )
        return result.stdout + result.stderr, result.returncode

    def test_merge_preserves_native_charts_in_page_order(self) -> None:
        first = self.make_single_slide_deck("output-1.pptx", values=(1, 2))
        second = self.make_single_slide_deck("output-2.pptx", values=(3, 4))
        merged = self.output_dir / "output.pptx"

        report = self.module.merge([first, second], merged)
        self.assertEqual(report["after"]["slides"], 2)
        self.assertEqual(report["after"]["charts"], 2)
        self.assertEqual(report["after"]["embeddings"], 2)
        self.assertTrue(report["after"]["has_presentation"])
        self.assertEqual(
            self.module.part_counts(merged)["charts"],
            2,
            "组页不得丢注入的原生图表（把 SVG 重新整批转换就会丢）",
        )

        stdout, code = self.run_cli(str(first), str(second), "-o", str(merged))
        self.assertEqual(code, 0)
        self.assertIn("merged 2 slide(s)", stdout)

    def test_slide_size_mismatch_fails_without_writing(self) -> None:
        first = self.make_single_slide_deck("output-1.pptx", size=(13.333, 7.5))
        second = self.make_single_slide_deck("output-2.pptx", size=(10.0, 5.63))
        merged = self.output_dir / "output.pptx"

        stdout, code = self.run_cli(str(first), str(second), "-o", str(merged))
        self.assertEqual(code, 1)
        self.assertIn("slide-size-mismatch", stdout)
        self.assertFalse(merged.exists(), "画布不一致时不得写出带白边的成品")

    def test_missing_input_fails(self) -> None:
        stdout, code = self.run_cli(str(self.output_dir / "nope.pptx"), "-o", str(self.output_dir / "out.pptx"))
        self.assertEqual(code, 1)
        self.assertIn("pptx-not-found", stdout)

    def test_unreadable_input_fails_with_a_one_line_message(self) -> None:
        """非 PPTX 输入必须是 `[FAIL] pptx-unreadable`，不是 python-pptx 的整段堆栈。"""
        broken = self.output_dir / "broken.pptx"
        broken.write_text("this is not a pptx", encoding="utf-8")

        stdout, code = self.run_cli(str(broken), "-o", str(self.output_dir / "out.pptx"))

        self.assertEqual(code, 1)
        self.assertIn("pptx-unreadable", stdout)
        self.assertNotIn("Traceback", stdout)
        self.assertFalse((self.output_dir / "out.pptx").exists())

    def test_media_reused_across_pages_lands_as_one_part(self) -> None:
        """转换器按内容哈希命名媒体；哈希末位非数字时按原名复用会产出重复部件名的非法 OPC 包。"""
        for index, hash_name in enumerate(("image_3d6c1c8f3227c4ac.png", "image_3d6c1c8f3227c4a1.png")):
            with self.subTest(media=hash_name):
                first = self.make_deck_with_picture(f"page-1-{index}.pptx", (200, 30, 30))
                second = self.make_deck_with_picture(f"page-2-{index}.pptx", (200, 30, 30))
                self.rename_media(first, hash_name)
                self.rename_media(second, hash_name)
                merged = self.output_dir / f"merged-{index}.pptx"

                report = self.module.merge([first, second], merged)

                self.assertEqual(self.module.duplicate_names(merged), [])
                with zipfile.ZipFile(merged) as archive:
                    media = [name for name in archive.namelist() if name.startswith("ppt/media/")]
                self.assertEqual(media, [f"ppt/media/{hash_name}"], "同一资产只能落一份，且不能带重复名")
                self.assertEqual(report["after"]["media"], 1)
                self.assertEqual(report["media_expected"], 1)
                self.assertEqual(len(Presentation(str(merged)).slides), 2)

    def test_distinct_media_parts_are_both_kept(self) -> None:
        first = self.make_deck_with_picture("red.pptx", (200, 30, 30))
        second = self.make_deck_with_picture("blue.pptx", (30, 30, 200))
        merged = self.output_dir / "merged-distinct.pptx"

        report = self.module.merge([first, second], merged)

        self.assertEqual(report["after"]["media"], 2)
        self.assertEqual(report["media_expected"], 2)
        self.assertEqual(self.module.duplicate_names(merged), [])

    def test_json_report_lists_inputs(self) -> None:
        first = self.make_single_slide_deck("output-1.pptx")
        second = self.make_single_slide_deck("output-2.pptx")
        merged = self.output_dir / "output.pptx"
        stdout, code = self.run_cli(str(first), str(second), "-o", str(merged), "--json")
        self.assertEqual(code, 0)
        report = json.loads(stdout)
        self.assertEqual(sorted(report["before"]), ["output-1.pptx", "output-2.pptx"])
        self.assertEqual(report["after"]["slides"], 2)


if __name__ == "__main__":
    unittest.main()
