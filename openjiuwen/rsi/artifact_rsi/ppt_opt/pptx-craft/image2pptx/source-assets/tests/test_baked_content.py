"""Tests for the baked-content collision gate and the font portability gate.

这两条门禁对应一次真实事故（会话 `20261023153651`）：源图是**渲染完成的成品页截图**，
模型把整张源图当背景层、又在上面重画了同一批文字 → 每个字出现两遍，而 VQA 复核给出的
结论是「无重叠、无重影」。所以判定必须落在**底图像素**上，而不是 VQA 的定性结论：

- `baked-content-collision`：按 `data-pptx-source-bbox` 在底图里测「同色占比 vs 四周基线」，
  偏高即底图已烘死该处内容（垫底 + 重画必然双影，且用户改字时旧字仍在）；
- `font-family-needs-fallback`：`font-family` 只有一个具体字体族时，目标机缺字体会静默回退、
  字宽与基线漂移。

Run with an interpreter that has Pillow (see scripts/check_python_deps.py):

    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

from PIL import Image

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "preflight_svg.py"
CANVAS = (200, 120)
# 「底图里烘死的文字」：暗底 + 一块亮色内容
BAKED_BOX = (20, 20, 60, 30)
CLEAN_BOX = (120, 80, 60, 30)


def load_module():
    spec = importlib.util.spec_from_file_location("preflight_svg_baked", SCRIPT_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load {SCRIPT_PATH}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def load_module_file(name: str):
    path = Path(__file__).resolve().parents[1] / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class BakedContentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.module = load_module()
        cls.upstream, upstream_path = cls.module.load_upstream()
        if cls.upstream is None:
            raise unittest.SkipTest(f"upstream validator missing: {upstream_path}")
        cls.font = load_module_file("svg_font")
        cls.baked = load_module_file("svg_baked_content")
        cls.common = load_module_file("svg_common")

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.output_dir = Path(self.temp.name)
        self.asset_relative = "source_assets/images/img-001.png"
        self.asset = self.output_dir / self.asset_relative
        self.asset.parent.mkdir(parents=True)
        self.write_asset()
        self.registry_path = self.output_dir / "source_image_assets.json"

    def write_asset(self, erase: bool = False) -> None:
        """Write a 200x120 photo stand-in with a bright 'baked text' block."""
        image = Image.new("RGB", CANVAS, (60, 60, 60))
        x, y, w, h = BAKED_BOX
        if not erase:
            for row in range(y, y + h):
                for col in range(x, x + w):
                    image.putpixel((col, row), (250, 250, 250))
        image.save(self.asset)

    def write_registry(self, kind: str = "background-layer", erased: list[dict] | None = None) -> None:
        provenance = {
            "kind": kind,
            "region": {"x": 0, "y": 0, "width": CANVAS[0], "height": CANVAS[1]},
            "sourceWidth": CANVAS[0],
            "sourceHeight": CANVAS[1],
        }
        if erased is not None:
            provenance["erasedRegions"] = erased
            provenance["erasePadding"] = 6
        payload = {
            "schemaVersion": "pptx-craft-material-v1",
            "images": [{"id": "img-001", "path": self.asset_relative, "provenance": provenance}],
        }
        self.registry_path.write_text(json.dumps(payload), encoding="utf-8")

    def write_svg(self, body: str, canvas: tuple[int, int] = CANVAS) -> Path:
        svg = self.output_dir / "output.svg"
        svg.write_text(
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{canvas[0]}" height="{canvas[1]}" '
            f'viewBox="0 0 {canvas[0]} {canvas[1]}">\n{body}\n</svg>\n',
            encoding="utf-8",
        )
        return svg

    def background(self) -> str:
        return (
            f'  <image x="0" y="0" width="{CANVAS[0]}" height="{CANVAS[1]}" '
            f'data-pptx-role="background" href="{self.asset_relative}"/>'
        )

    def text(self, box: str, fill: str = "#FFFFFF", family: str = "Helvetica, sans-serif") -> str:
        return (
            f'  <text x="20" y="50" font-family="{family}" font-size="12" fill="{fill}" '
            f'data-pptx-source-bbox="{box}">hi</text>'
        )

    def run_cli(self, svg: Path, *extra: str) -> tuple[list, int]:
        result = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), str(svg), "--json", *extra],
            capture_output=True,
            text=True,
            check=False,
        )
        return json.loads(result.stdout), result.returncode

    def codes(self, findings: list, level: str | None = None) -> set[str]:
        """Collect finding codes from Finding objects or their JSON form."""

        def field(item, key: str):
            return item.get(key) if isinstance(item, dict) else getattr(item, key)

        return {field(item, "code") for item in findings if level is None or field(item, "level") == level}

    def baked_findings(self, svg: Path) -> list:
        return self.module.baked_content_findings(self.upstream, svg, None, False)

    # ── 底图碰撞 ─────────────────────────────────────────────────────────────

    def test_baked_text_under_a_vector_text_is_a_collision(self) -> None:
        self.write_registry()
        svg = self.write_svg(self.background() + "\n" + self.text("20,20,60,30"))
        findings = self.baked_findings(svg)
        self.assertIn("baked-content-collision", self.codes(findings, "ERROR"))
        _all, code = self.run_cli(svg, "--strict")
        self.assertEqual(code, 1)

    def test_clean_background_region_passes(self) -> None:
        self.write_registry()
        svg = self.write_svg(self.background() + "\n" + self.text("120,80,60,30"))
        findings = self.baked_findings(svg)
        self.assertEqual(self.codes(findings, "ERROR"), set())
        _all, code = self.run_cli(svg, "--strict")
        self.assertEqual(code, 0)

    def test_erasing_the_baked_region_clears_the_collision(self) -> None:
        self.write_asset(erase=True)
        self.write_registry(erased=[{"x": 20, "y": 20, "width": 60, "height": 30}])
        svg = self.write_svg(self.background() + "\n" + self.text("20,20,60,30"))
        findings = self.baked_findings(svg)
        self.assertEqual(self.codes(findings, "ERROR"), set())
        _all, code = self.run_cli(svg, "--strict")
        self.assertEqual(code, 0)

    def test_declared_erase_that_did_not_take_effect_is_reported(self) -> None:
        self.write_asset(erase=False)
        self.write_registry(erased=[{"x": 20, "y": 20, "width": 60, "height": 30}])
        svg = self.write_svg(self.background() + "\n" + self.text("20,20,60,30"))
        findings = self.baked_findings(svg)
        self.assertIn("erase-incomplete", self.codes(findings, "ERROR"))
        self.assertNotIn("baked-content-collision", self.codes(findings, "ERROR"))

    def test_erasing_a_region_without_baked_content_is_only_informational(self) -> None:
        self.write_asset(erase=True)
        self.write_registry(erased=[{"x": 120, "y": 80, "width": 60, "height": 30}])
        svg = self.write_svg(self.background() + "\n" + self.text("120,80,60,30"))
        findings = self.baked_findings(svg)
        self.assertEqual(self.codes(findings, "ERROR"), set())
        self.assertIn("erase-unnecessary", self.codes(findings, "INFO"))

    def test_missing_source_bbox_is_rejected_on_a_background_layer_page(self) -> None:
        self.write_registry()
        svg = self.write_svg(
            self.background()
            + '\n  <text x="20" y="50" font-family="Helvetica, sans-serif" font-size="12" fill="#FFFFFF">hi</text>'
        )
        self.assertIn("missing-source-bbox", self.codes(self.baked_findings(svg), "ERROR"))

    def test_malformed_and_out_of_canvas_bbox_are_rejected(self) -> None:
        self.write_registry()
        malformed = self.write_svg(self.background() + "\n" + self.text("20,20,0,30"))
        self.assertIn("source-bbox-invalid", self.codes(self.baked_findings(malformed), "ERROR"))

        oversized = self.write_svg(self.background() + "\n" + self.text("150,20,120,30"))
        self.assertIn("source-bbox-out-of-canvas", self.codes(self.baked_findings(oversized), "ERROR"))

    def test_pages_without_a_background_layer_are_not_checked(self) -> None:
        self.write_registry()
        svg = self.write_svg(
            '  <rect x="0" y="0" width="200" height="120" fill="#123456"/>\n'
            '  <text x="20" y="50" font-family="Helvetica, sans-serif" font-size="12" fill="#FFFFFF">hi</text>'
        )
        self.assertEqual(self.baked_findings(svg), [])

    # ── 绘制元素的取值范围（CSS / 继承 / 默认黑色 / 不绘制） ───────────────────

    def test_css_class_fill_is_checked_like_a_presentation_attribute(self) -> None:
        """`<style>` 类规则给色的元素过去被静默跳过（一个元素都没测），门禁假绿。"""
        self.write_registry()
        svg = self.write_svg(
            "  <style>.t { fill: #FFFFFF; }</style>\n"
            + self.background()
            + '\n  <rect class="t" x="20" y="20" width="60" height="30" data-pptx-source-bbox="20,20,60,30"/>'
        )
        findings = self.baked_findings(svg)
        self.assertIn("baked-content-collision", self.codes(findings, "ERROR"))
        _all, code = self.run_cli(svg, "--strict")
        self.assertEqual(code, 1)

    def test_inherited_group_fill_is_checked(self) -> None:
        self.write_registry()
        svg = self.write_svg(
            self.background()
            + '\n  <g fill="#FFFFFF">'
            '<rect x="20" y="20" width="60" height="30" data-pptx-source-bbox="20,20,60,30"/></g>'
        )
        self.assertIn("baked-content-collision", self.codes(self.baked_findings(svg), "ERROR"))

    def test_element_without_any_fill_defaults_to_black(self) -> None:
        """转换器 `build_fill_xml` 对缺 fill 的形状按 SVG 默认黑色填充，门禁必须同样认定它在绘制。"""
        self.write_registry()
        svg = self.write_svg(self.background() + '\n  <rect x="20" y="20" width="60" height="30"/>')
        self.assertIn("missing-source-bbox", self.codes(self.baked_findings(svg), "ERROR"))

    def test_explicitly_unpainted_elements_need_no_bbox(self) -> None:
        self.write_registry()
        svg = self.write_svg(
            self.background() + '\n  <rect x="20" y="20" width="60" height="30" fill="none" stroke="none"/>'
        )
        self.assertEqual(self.codes(self.baked_findings(svg), "ERROR"), set())
        _all, code = self.run_cli(svg, "--strict")
        self.assertEqual(code, 0)

    def test_definition_subtree_children_need_no_bbox(self) -> None:
        """箭头 marker / 剪裁路径里的图形不落在画布上，不该要求占位矩形。"""
        self.write_registry()
        svg = self.write_svg(
            self.background()
            + "\n  <defs><clipPath id=\"c\">"
            '<rect x="20" y="20" width="60" height="30" fill="#FFFFFF"/></clipPath></defs>'
        )
        self.assertEqual(self.codes(self.baked_findings(svg), "ERROR"), set())

    def test_gradient_fill_is_reported_as_unmeasurable_instead_of_skipped(self) -> None:
        self.write_registry()
        svg = self.write_svg(
            self.background()
            + "\n  <defs><linearGradient id=\"m\">"
            '<stop offset="0" stop-color="#000000"/><stop offset="1" stop-color="#FFFFFF"/></linearGradient></defs>'
            + '\n  <rect x="20" y="20" width="60" height="30" fill="url(#m)" data-pptx-source-bbox="20,20,60,30"/>'
        )
        findings = self.baked_findings(svg)
        self.assertEqual(self.codes(findings, "ERROR"), set())
        self.assertIn("baked-content-unmeasurable", self.codes(findings, "INFO"))

    def test_registry_entry_is_found_through_a_dot_slash_href(self) -> None:
        """href 写 `./…` 时也要命中登记表，否则 erasedRegions 会丢、已经抹过的块被误报成新碰撞。"""
        self.write_registry(erased=[{"x": 20, "y": 20, "width": 60, "height": 30}])
        svg = self.write_svg(
            f'  <image x="0" y="0" width="{CANVAS[0]}" height="{CANVAS[1]}" '
            f'data-pptx-role="background" href="./{self.asset_relative}"/>' + "\n" + self.text("20,20,60,30")
        )
        codes = self.codes(self.baked_findings(svg), "ERROR")
        self.assertIn("erase-incomplete", codes)
        self.assertNotIn("baked-content-collision", codes)

    def test_element_colors_come_from_fill_or_stroke(self) -> None:
        solid = self.common.solid_color(ET.fromstring('<rect fill="#EA5038"/>'))
        self.assertEqual(solid, (234, 80, 56))
        short = self.common.solid_color(ET.fromstring('<rect fill="#abc"/>'))
        self.assertEqual(short, (170, 187, 204))
        stroked = self.common.solid_color(ET.fromstring('<line fill="none" stroke="#112233"/>'))
        self.assertEqual(stroked, (17, 34, 51))
        self.assertIsNone(self.common.solid_color(ET.fromstring('<rect fill="url(#g)"/>')))
        self.assertIsNone(self.common.solid_color(ET.fromstring('<rect fill="none"/>')))

    def test_parse_bbox_accepts_only_positive_rectangles(self) -> None:
        self.assertEqual(self.baked.parse_bbox("10,20,30,40"), (10, 20, 30, 40))
        self.assertEqual(self.baked.parse_bbox("10, 20, 30, 40"), (10, 20, 30, 40))
        for bad in (None, "", "1,2,3", "1,2,3,0", "a,b,c,d"):
            self.assertIsNone(self.baked.parse_bbox(bad))

    # ── 字体兜底链 ───────────────────────────────────────────────────────────

    def test_single_specific_font_warns_and_fails_strict(self) -> None:
        svg = self.write_svg(
            '  <text x="20" y="50" font-family="Microsoft YaHei" font-size="12" fill="#FFFFFF">hi</text>'
        )
        findings = self.module.font_findings(self.upstream, svg)
        self.assertIn("font-family-needs-fallback", self.codes(findings, "WARNING"))
        _all, code = self.run_cli(svg, "--strict")
        self.assertEqual(code, 1)
        _all, lenient = self.run_cli(svg)
        self.assertEqual(lenient, 0)

    def test_fallback_chain_and_generic_family_pass(self) -> None:
        chained = self.write_svg(
            '  <text x="20" y="50" font-family="Microsoft YaHei, PingFang SC, sans-serif" '
            'font-size="12" fill="#FFFFFF">hi</text>'
        )
        self.assertEqual(self.codes(self.module.font_findings(self.upstream, chained), "WARNING"), set())

        generic = self.write_svg(
            '  <text x="20" y="50" font-family="sans-serif" font-size="12" fill="#FFFFFF">hi</text>'
        )
        self.assertEqual(self.codes(self.module.font_findings(self.upstream, generic), "WARNING"), set())

    def test_font_families_strips_quotes_and_spaces(self) -> None:
        self.assertEqual(
            self.font.font_families("'Microsoft YaHei', \"PingFang SC\" , sans-serif"),
            ["Microsoft YaHei", "PingFang SC", "sans-serif"],
        )
        self.assertEqual(self.font.font_families(None), [])


if __name__ == "__main__":
    unittest.main()
