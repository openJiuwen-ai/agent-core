from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET


SKILL_DIR = Path(__file__).resolve().parents[1]
SCRIPT_PATH = Path(
    os.environ.get("SVG2PPTX_SCRIPT", SKILL_DIR / "scripts" / "svg_to_editable_pptx.py")
).resolve()
DRAWING_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
PRESENTATION_NS = "http://schemas.openxmlformats.org/presentationml/2006/main"
NS = {"a": DRAWING_NS, "p": PRESENTATION_NS}


def load_converter():
    spec = importlib.util.spec_from_file_location("svg_to_editable_pptx", SCRIPT_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load {SCRIPT_PATH}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def sample_svg(*, grouped: bool = True, second_x: int = 40) -> str:
    marker = ' data-pptx-textbox="layer-title"' if grouped else ""
    return f'''<?xml version="1.0" encoding="UTF-8"?>
<svg xmlns="http://www.w3.org/2000/svg" width="640" height="360" viewBox="0 0 640 360">
  <rect x="20" y="20" width="180" height="120" rx="8" fill="#d7000f"/>
  <text x="40" y="70" font-family="Arial" font-size="24" fill="#ffffff"{marker}>应用与</text>
  <text x="{second_x}" y="105" font-family="Arial" font-size="24" fill="#ffffff"{marker}>行业解决方案</text>
  <text x="240" y="70" font-family="Arial" font-size="24" fill="#222222">独立标题</text>
</svg>
'''


def slide_text_shapes(pptx_path: Path) -> list[tuple[str, list[str]]]:
    with zipfile.ZipFile(pptx_path) as package:
        slide = ET.fromstring(package.read("ppt/slides/slide1.xml"))
    shapes: list[tuple[str, list[str]]] = []
    for shape in slide.findall(".//p:sp", NS):
        paragraphs = []
        for paragraph in shape.findall("./p:txBody/a:p", NS):
            paragraphs.append("".join(node.text or "" for node in paragraph.findall(".//a:t", NS)))
        if paragraphs:
            shapes.append(("".join(paragraphs), paragraphs))
    return shapes


def slide_text_widths(pptx_path: Path) -> dict[str, int]:
    with zipfile.ZipFile(pptx_path) as package:
        slide = ET.fromstring(package.read("ppt/slides/slide1.xml"))
    widths: dict[str, int] = {}
    for shape in slide.findall(".//p:sp", NS):
        text = "".join(node.text or "" for node in shape.findall(".//a:t", NS))
        extent = shape.find("./p:spPr/a:xfrm/a:ext", NS)
        if text and extent is not None:
            widths[text] = int(extent.get("cx", "0"))
    return widths


def slide_text_wrap_modes(pptx_path: Path) -> dict[str, str]:
    with zipfile.ZipFile(pptx_path) as package:
        slide = ET.fromstring(package.read("ppt/slides/slide1.xml"))
    modes: dict[str, str] = {}
    for shape in slide.findall(".//p:sp", NS):
        text = "".join(node.text or "" for node in shape.findall(".//a:t", NS))
        body = shape.find("./p:txBody/a:bodyPr", NS)
        if text and body is not None:
            modes[text] = body.get("wrap", "")
    return modes


class MultilineTextTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.converter = load_converter()

    def test_staging_merges_only_explicit_group(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "source.svg"
            staged = Path(temp_dir) / "staged.svg"
            source.write_text(sample_svg(), encoding="utf-8")

            merged_count = self.converter.stage_svg(source, staged)

            self.assertEqual(merged_count, 1)
            root = ET.parse(staged).getroot()
            texts = root.findall(f"{{{self.converter.SVG_NS}}}text")
            self.assertEqual(len(texts), 2)
            merged = texts[0]
            self.assertEqual(merged.get("data-paragraph-line-height"), "35")
            self.assertEqual(
                [node.text for node in merged.findall(f"{{{self.converter.SVG_NS}}}tspan")],
                ["应用与", "行业解决方案"],
            )
            self.assertEqual("".join(texts[1].itertext()), "独立标题")

    def test_default_conversion_emits_one_multiline_text_frame(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "source.svg"
            output = Path(temp_dir) / "output.pptx"
            source.write_text(sample_svg(), encoding="utf-8")

            completed = subprocess.run(
                [sys.executable, str(SCRIPT_PATH), str(source), "-o", str(output)],
                check=True,
                capture_output=True,
                text=True,
            )

            self.assertIn("Merged 1 explicit multi-line text group", completed.stdout)
            shapes = slide_text_shapes(output)
            self.assertEqual(len(shapes), 2)
            grouped = next(shape for shape in shapes if shape[0] == "应用与行业解决方案")
            self.assertEqual(grouped[1], ["应用与", "行业解决方案"])
            self.assertIn(("独立标题", ["独立标题"]), shapes)
            self.assertEqual(slide_text_wrap_modes(output)["应用与行业解决方案"], "none")

    def test_preserve_switch_keeps_separate_text_frames(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "source.svg"
            output = Path(temp_dir) / "output.pptx"
            source.write_text(sample_svg(), encoding="utf-8")

            subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT_PATH),
                    str(source),
                    "-o",
                    str(output),
                    "--preserve-line-textboxes",
                ],
                check=True,
                capture_output=True,
                text=True,
            )

            shapes = slide_text_shapes(output)
            self.assertEqual([shape[0] for shape in shapes], ["应用与", "行业解决方案", "独立标题"])

    def test_unmarked_sibling_text_remains_separate_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "source.svg"
            output = Path(temp_dir) / "output.pptx"
            source.write_text(sample_svg(grouped=False), encoding="utf-8")

            subprocess.run(
                [sys.executable, str(SCRIPT_PATH), str(source), "-o", str(output)],
                check=True,
                capture_output=True,
                text=True,
            )

            shapes = slide_text_shapes(output)
            self.assertEqual([shape[0] for shape in shapes], ["应用与", "行业解决方案", "独立标题"])

    def test_merged_frame_keeps_single_line_width_safety_margin(self) -> None:
        long_line = "盘古/ModelArts、第三方大模型、Embedding、"
        with tempfile.TemporaryDirectory() as temp_dir:
            temp = Path(temp_dir)
            grouped_source = temp / "grouped.svg"
            separate_source = temp / "separate.svg"
            grouped_output = temp / "grouped.pptx"
            separate_output = temp / "separate.pptx"
            grouped_source.write_text(
                sample_svg().replace("应用与", long_line).replace("行业解决方案", "Reranker、OCR/VLM、Agent框架"),
                encoding="utf-8",
            )
            separate_source.write_text(
                sample_svg(grouped=False).replace("应用与", long_line).replace(
                    "行业解决方案", "Reranker、OCR/VLM、Agent框架"
                ),
                encoding="utf-8",
            )

            for source, output in ((grouped_source, grouped_output), (separate_source, separate_output)):
                subprocess.run(
                    [sys.executable, str(SCRIPT_PATH), str(source), "-o", str(output)],
                    check=True,
                    capture_output=True,
                    text=True,
                )

            grouped_width = slide_text_widths(grouped_output)[
                long_line + "Reranker、OCR/VLM、Agent框架"
            ]
            separate_width = slide_text_widths(separate_output)[long_line]
            self.assertGreaterEqual(grouped_width, separate_width)

    def test_invalid_group_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "source.svg"
            staged = Path(temp_dir) / "staged.svg"
            source.write_text(sample_svg(second_x=45), encoding="utf-8")

            with self.assertRaisesRegex(ValueError, "same x coordinate"):
                self.converter.stage_svg(source, staged)

    def test_noncontiguous_group_fails_without_reordering_shapes(self) -> None:
        svg = '''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 200 100">
  <text x="10" y="30" data-pptx-textbox="title">第一行</text>
  <rect x="0" y="0" width="5" height="5"/>
  <text x="10" y="55" data-pptx-textbox="title">第二行</text>
</svg>'''
        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "source.svg"
            staged = Path(temp_dir) / "staged.svg"
            source.write_text(svg, encoding="utf-8")

            with self.assertRaisesRegex(ValueError, "contiguous sibling"):
                self.converter.stage_svg(source, staged)

    def test_multiple_explicit_groups_keep_document_order(self) -> None:
        svg = '''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 300 160">
  <text x="10" y="30" data-pptx-textbox="first">甲一</text>
  <text x="10" y="55" data-pptx-textbox="first">甲二</text>
  <rect x="0" y="70" width="20" height="20"/>
  <text x="40" y="105" data-pptx-textbox="second">乙一</text>
  <text x="40" y="130" data-pptx-textbox="second">乙二</text>
</svg>'''
        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "source.svg"
            staged = Path(temp_dir) / "staged.svg"
            source.write_text(svg, encoding="utf-8")

            merged_count = self.converter.stage_svg(source, staged)

            self.assertEqual(merged_count, 2)
            root = ET.parse(staged).getroot()
            self.assertEqual(
                ["".join(node.itertext()) for node in list(root)],
                ["甲一甲二", "", "乙一乙二"],
            )


if __name__ == "__main__":
    unittest.main()
