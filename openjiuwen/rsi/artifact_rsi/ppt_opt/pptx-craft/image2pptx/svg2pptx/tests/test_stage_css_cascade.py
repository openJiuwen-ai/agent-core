"""Regression tests: stage_svg must apply CSS cascade before conversion.

Per the SVG/CSS cascade, presentation attributes are author-level rules with
zero specificity placed before every other author rule — so element selectors,
class selectors, and the inline style each win over them. stage_svg used to
write CSS values only when the attribute was absent, letting presentation
attributes shadow the stylesheet (fill="blue" style="fill:red" stayed blue).
"""

from __future__ import annotations

import importlib.util
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path


SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "svg_to_editable_pptx.py"
SVG_NS = "http://www.w3.org/2000/svg"


def load_stager():
    spec = importlib.util.spec_from_file_location("svg_to_editable_pptx_stage", SCRIPT_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load {SCRIPT_PATH}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class StageCssCascadeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.stager = load_stager()

    def stage(self, svg: str) -> ET.Element:
        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "source.svg"
            staged = Path(temp_dir) / "staged.svg"
            source.write_text(svg, encoding="utf-8")
            self.stager.stage_svg(source, staged, merge_text_groups=False)
            return ET.parse(staged).getroot()

    def rect_by_id(self, root: ET.Element, rect_id: str) -> ET.Element:
        return next(
            elem for elem in root.iter(f"{{{SVG_NS}}}rect") if elem.get("id") == rect_id
        )

    def test_inline_style_overrides_presentation_attribute(self) -> None:
        root = self.stage(
            '<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10" viewBox="0 0 10 10">'
            '<rect id="a" fill="blue" style="fill:red"/></svg>'
        )
        self.assertEqual(self.rect_by_id(root, "a").get("fill"), "red")

    def test_class_rule_overrides_presentation_attribute(self) -> None:
        root = self.stage(
            '<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10" viewBox="0 0 10 10">'
            '<style>.accent { fill: green; }</style>'
            '<rect id="b" fill="blue" class="accent"/></svg>'
        )
        self.assertEqual(self.rect_by_id(root, "b").get("fill"), "green")

    def test_element_selector_overrides_presentation_attribute(self) -> None:
        root = self.stage(
            '<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10" viewBox="0 0 10 10">'
            '<style>rect { stroke-width: 9; }</style>'
            '<rect id="c" stroke-width="2"/></svg>'
        )
        self.assertEqual(self.rect_by_id(root, "c").get("stroke-width"), "9")

    def test_inline_style_overrides_class_rule(self) -> None:
        root = self.stage(
            '<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10" viewBox="0 0 10 10">'
            '<style>.accent { fill: green; }</style>'
            '<rect id="d" class="accent" style="fill:purple"/></svg>'
        )
        self.assertEqual(self.rect_by_id(root, "d").get("fill"), "purple")

    def test_attributes_without_css_declarations_are_untouched(self) -> None:
        root = self.stage(
            '<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10" viewBox="0 0 10 10">'
            '<style>rect { stroke-width: 9; }</style>'
            '<rect id="e" fill="blue"/></svg>'
        )
        rect = self.rect_by_id(root, "e")
        self.assertEqual(rect.get("fill"), "blue")
        self.assertEqual(rect.get("stroke-width"), "9")


if __name__ == "__main__":
    unittest.main()
