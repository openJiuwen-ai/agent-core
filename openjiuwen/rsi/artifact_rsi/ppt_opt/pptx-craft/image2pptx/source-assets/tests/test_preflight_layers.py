"""Tests for the background-layer and mask-layer (gradient) policy of the route preflight.

背景层与遮罩层是 image2pptx 路由过去没有的合法通道：源图底色本身是照片/渐变图时，
只能「整页栅格」或「用纯色矩形近似」（实测 30 条横带把左右向渐变抹平，与源图 MAE 18.6/255）。
本文件锁定新增的两条确定性口径：

- 背景层：满幅栅格垫底 + 上方矢量内容，须声明 ``data-pptx-role="background"`` 且登记为
  ``provenance.kind="background-layer"``；
- 遮罩层：矢量渐变（``<a:gradFill>`` + ``stop-opacity`` → ``<a:alpha>``），不是半透明栅格。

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
from pathlib import Path

from PIL import Image

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "preflight_svg.py"
CANVAS = (200, 120)
TEXT_ROW = (
    '  <text x="100" y="60" font-family="Helvetica, sans-serif" font-size="12" '
    'fill="#FFFFFF" data-pptx-source-bbox="10,10,30,15">hi</text>'
)


def load_module():
    spec = importlib.util.spec_from_file_location("preflight_svg_layers", SCRIPT_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load {SCRIPT_PATH}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class LayerPolicyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.module = load_module()

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.output_dir = Path(self.temp.name)
        self.asset_relative = "source_assets/images/img-001.png"
        self.asset = self.output_dir / self.asset_relative
        self.asset.parent.mkdir(parents=True)
        Image.new("RGB", (60, 40), (83, 87, 91)).save(self.asset)
        self.registry_path = self.output_dir / "source_image_assets.json"
        self.write_registry("image-region", region={"x": 20, "y": 20, "width": 60, "height": 40})

    def write_registry(self, kind: str, region: dict | None = None) -> None:
        provenance = {
            "file": "source.png",
            "kind": kind,
            "region": region or {"x": 0, "y": 0, "width": CANVAS[0], "height": CANVAS[1]},
            "sourceWidth": CANVAS[0],
            "sourceHeight": CANVAS[1],
        }
        payload = {
            "schemaVersion": "pptx-craft-material-v1",
            "images": [{"id": "img-001", "path": self.asset_relative, "provenance": provenance}],
        }
        self.registry_path.write_text(json.dumps(payload), encoding="utf-8")

    def write_svg(self, body: str) -> Path:
        svg = self.output_dir / "output.svg"
        svg.write_text(
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{CANVAS[0]}" height="{CANVAS[1]}" '
            f'viewBox="0 0 {CANVAS[0]} {CANVAS[1]}">\n{body}\n</svg>\n',
            encoding="utf-8",
        )
        return svg

    def run_cli(self, svg: Path, *extra: str) -> tuple[list, int]:
        result = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), str(svg), "--json", *extra],
            capture_output=True,
            text=True,
            check=False,
        )
        return json.loads(result.stdout), result.returncode

    def codes(self, findings: list, level: str | None = None) -> set[str]:
        return {item["code"] for item in findings if level is None or item["level"] == level}

    def background_image(self, **attrs) -> str:
        rendered = " ".join(f'{key}="{value}"' for key, value in attrs.items())
        return f'  <image x="0" y="0" width="200" height="120" {rendered} href="{self.asset_relative}"/>'

    # ── 背景层 ────────────────────────────────────────────────────────────────

    def test_declared_background_layer_passes_strict(self) -> None:
        self.write_registry("background-layer")
        svg = self.write_svg(
            self.background_image(**{"data-pptx-role": "background"})
            + "\n" + TEXT_ROW
        )
        findings, code = self.run_cli(svg, "--strict")
        self.assertEqual(code, 0, [item for item in findings if item["level"] != "INFO"])
        self.assertNotIn("full-canvas-image", self.codes(findings))
        self.assertIn("background-layer-accepted", self.codes(findings))

    def test_undeclared_full_canvas_raster_is_still_rejected(self) -> None:
        svg = self.write_svg(
            self.background_image()
            + "\n" + TEXT_ROW
        )
        findings, code = self.run_cli(svg, "--strict")
        self.assertEqual(code, 1)
        self.assertIn("full-canvas-image", self.codes(findings, "ERROR"))

    def test_background_layer_requires_background_kind_in_registry(self) -> None:
        svg = self.write_svg(
            self.background_image(**{"data-pptx-role": "background"})
            + "\n" + TEXT_ROW
        )
        findings, code = self.run_cli(svg, "--strict")
        self.assertEqual(code, 1)
        self.assertIn("background-layer-not-registered", self.codes(findings, "ERROR"))

    def test_background_layer_must_be_full_bleed(self) -> None:
        self.write_registry("background-layer")
        svg = self.write_svg(
            f'  <image x="20" y="20" width="160" height="80" data-pptx-role="background" '
            f'href="{self.asset_relative}"/>'
            "\n" + TEXT_ROW
        )
        findings, code = self.run_cli(svg, "--strict")
        self.assertEqual(code, 1)
        self.assertIn("background-layer-not-full-bleed", self.codes(findings, "ERROR"))
        self.assertNotIn("full-canvas-image", self.codes(findings))

    def test_background_layer_must_be_painted_before_content(self) -> None:
        self.write_registry("background-layer")
        svg = self.write_svg(
            TEXT_ROW + "\n"
            + self.background_image(**{"data-pptx-role": "background"})
        )
        findings, code = self.run_cli(svg, "--strict")
        self.assertEqual(code, 1)
        self.assertIn("background-layer-not-bottom", self.codes(findings, "ERROR"))

    def test_background_layer_without_vector_content_is_a_snapshot(self) -> None:
        self.write_registry("background-layer")
        svg = self.write_svg(self.background_image(**{"data-pptx-role": "background"}))
        findings, code = self.run_cli(svg, "--strict")
        self.assertEqual(code, 1)
        self.assertIn("background-layer-without-content", self.codes(findings, "ERROR"))

    def test_only_one_background_layer_per_page(self) -> None:
        self.write_registry("background-layer")
        second = self.asset_relative.replace("img-001", "img-001")
        svg = self.write_svg(
            self.background_image(**{"data-pptx-role": "background", "id": "bg-1"})
            + "\n"
            + f'  <image x="0" y="0" width="200" height="120" data-pptx-role="background" id="bg-2" href="{second}"/>'
            + "\n" + TEXT_ROW
        )
        findings, code = self.run_cli(svg, "--strict")
        self.assertEqual(code, 1)
        self.assertIn("multiple-background-layers", self.codes(findings, "ERROR"))

    def test_image_opacity_is_rejected_because_converter_drops_it(self) -> None:
        svg = self.write_svg(
            f'  <image x="20" y="20" width="80" height="60" opacity="0.4" href="{self.asset_relative}"/>'
        )
        findings, code = self.run_cli(svg, "--strict")
        self.assertEqual(code, 1)
        self.assertIn("image-opacity-unsupported", self.codes(findings, "ERROR"))

    def test_snapshot_mode_is_unaffected(self) -> None:
        svg = self.write_svg(self.background_image())
        _findings, code = self.run_cli(svg, "--strict", "--allow-full-canvas-image")
        self.assertEqual(code, 0)

    # ── 遮罩层（矢量渐变） ────────────────────────────────────────────────────

    MASK = (
        "  <defs>\n"
        '    <linearGradient id="mask" x1="0" y1="0" x2="1" y2="0">\n'
        '      <stop offset="0" stop-color="#000000" stop-opacity="0.55"/>\n'
        '      <stop offset="1" stop-color="#FF7A55" stop-opacity="0.2"/>\n'
        "    </linearGradient>\n"
        "  </defs>"
    )

    def test_vector_mask_overlay_passes_strict(self) -> None:
        svg = self.write_svg(
            self.MASK
            + '\n  <rect x="0" y="0" width="200" height="120" fill="url(#mask)"/>'
            + "\n" + TEXT_ROW
        )
        findings, code = self.run_cli(svg, "--strict")
        self.assertEqual(code, 0, [item for item in findings if item["level"] != "INFO"])
        self.assertNotIn("unsupported-element", self.codes(findings))
        self.assertIn("gradient-tags-withdrawn", self.codes(findings))
        self.assertIn("gradient-policy-repo", self.codes(findings))

    def test_gradient_requires_at_least_two_stops(self) -> None:
        svg = self.write_svg(
            '  <defs><linearGradient id="g"><stop offset="0" stop-color="#000000"/></linearGradient></defs>'
            '\n  <rect x="0" y="0" width="200" height="120" fill="url(#g)"/>'
        )
        findings, code = self.run_cli(svg, "--strict")
        self.assertEqual(code, 1)
        self.assertIn("gradient-too-few-stops", self.codes(findings, "ERROR"))

    def test_dangling_paint_reference_is_rejected(self) -> None:
        svg = self.write_svg('  <rect x="0" y="0" width="200" height="120" fill="url(#missing)"/>')
        findings, code = self.run_cli(svg, "--strict")
        self.assertEqual(code, 1)
        self.assertIn("unresolved-paint-reference", self.codes(findings, "ERROR"))

    def test_style_fill_reference_resolves(self) -> None:
        svg = self.write_svg(
            self.MASK
            + '\n  <rect x="0" y="0" width="200" height="120" style="fill:url(#mask);stroke:none"/>'
        )
        findings, code = self.run_cli(svg, "--strict")
        self.assertEqual(code, 0, [item for item in findings if item["level"] != "INFO"])

    def test_gradient_inheritance_is_rejected(self) -> None:
        svg = self.write_svg(
            self.MASK
            + '\n  <defs><linearGradient id="copy" xlink:href="#mask" '
              'xmlns:xlink="http://www.w3.org/1999/xlink"/></defs>'
            '\n  <rect x="0" y="0" width="200" height="120" fill="url(#copy)"/>'
        )
        findings, code = self.run_cli(svg, "--strict")
        self.assertEqual(code, 1)
        self.assertIn("gradient-inheritance-unsupported", self.codes(findings, "ERROR"))

    def test_stop_offset_and_color_are_validated(self) -> None:
        svg = self.write_svg(
            '  <defs><radialGradient id="g"><stop stop-color="#111111"/>'
            '<stop offset="1"/></radialGradient></defs>'
            '\n  <rect x="0" y="0" width="200" height="120" fill="url(#g)"/>'
        )
        findings, code = self.run_cli(svg, "--strict")
        self.assertEqual(code, 1)
        self.assertIn("gradient-stop-offset-invalid", self.codes(findings, "ERROR"))
        self.assertIn("gradient-stop-color-missing", self.codes(findings, "ERROR"))


if __name__ == "__main__":
    unittest.main()
