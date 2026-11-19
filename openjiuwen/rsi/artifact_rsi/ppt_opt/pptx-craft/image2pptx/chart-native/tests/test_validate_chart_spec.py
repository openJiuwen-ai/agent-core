"""G1′ 预检回归：白名单、数据完整性、锚点自洽、数值↔几何一致性、CLI 退出码。"""
from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
SKILL_DIR = TESTS_DIR.parent
SCRIPTS_DIR = SKILL_DIR / "scripts"
SIBLING_DIR = Path(os.environ.get("CHART_NATIVE_SIBLING_DIR") or SKILL_DIR.parent)
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.append(str(SCRIPTS_DIR))
if str(TESTS_DIR) not in sys.path:
    sys.path.append(str(TESTS_DIR))

import fixture  # noqa: E402
import validate_chart_spec as vcs  # noqa: E402

VENDORED_STRICT = SIBLING_DIR / "image-to-editable-svg" / "scripts" / "validate_pptx_svg.py"


class ChartSpecValidationTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.work = Path(self._tmp.name)
        self.svg, self.spec = fixture.build(self.work)
        self.raw = json.loads(self.spec.read_text(encoding="utf-8"))

    # --- 工具 ---
    def rewrite(self, spec: dict | None = None, svg: str | None = None) -> None:
        if spec is not None:
            self.spec.write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")
        if svg is not None:
            self.svg.write_text(svg, encoding="utf-8")

    def findings(self, strict_geometry: bool = False):
        return vcs.validate(self.svg, self.spec, strict_geometry)

    def error_codes(self, strict_geometry: bool = False) -> set[str]:
        return {item.code for item in self.findings(strict_geometry) if item.level == "ERROR"}

    # --- 正例 ---
    def test_fixture_has_no_errors(self) -> None:
        self.assertEqual(self.error_codes(), set())

    def test_annotated_svg_still_passes_vendored_strict_preflight(self) -> None:
        result = subprocess.run(
            [sys.executable, str(VENDORED_STRICT), str(self.svg), "--strict"],
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, msg=result.stdout + result.stderr)

    def test_missing_geometry_annotations_is_info_not_error(self) -> None:
        svg = self.svg.read_text(encoding="utf-8").replace(' data-pptx-chart-bar="0:0"', "")
        self.rewrite(svg=svg)
        self.assertEqual(self.error_codes(), set())
        self.assertIn("chart-geometry-annotations-missing", {item.code for item in self.findings()})
        self.assertIn("chart-geometry-annotations-missing", self.error_codes(strict_geometry=True))

    # --- 数据白名单 ---
    def test_range_bar_array_data_rejected(self) -> None:
        spec = copy.deepcopy(self.raw)
        spec["charts"][0]["series"][0]["values"] = [[1, 2], [3, 4], [5, 6], [7, 8]]
        self.rewrite(spec=spec)
        self.assertIn("chart-data-array", self.error_codes())

    def test_null_gap_rejected(self) -> None:
        spec = copy.deepcopy(self.raw)
        spec["charts"][0]["series"][0]["values"] = [120, None, 150, 260]
        self.rewrite(spec=spec)
        self.assertIn("chart-data-null", self.error_codes())

    def test_length_mismatch_rejected(self) -> None:
        spec = copy.deepcopy(self.raw)
        spec["charts"][0]["series"][0]["values"] = [120, 200, 150]
        self.rewrite(spec=spec)
        self.assertIn("chart-length-mismatch", self.error_codes())

    def test_unsupported_type_rejected(self) -> None:
        spec = copy.deepcopy(self.raw)
        spec["charts"][0]["type"] = "radar"
        self.rewrite(spec=spec)
        self.assertIn("chart-type-unsupported", self.error_codes())

    def test_pie_multi_series_rejected(self) -> None:
        spec = copy.deepcopy(self.raw)
        spec["charts"][2]["series"].append({"name": "第二系列", "values": [10, 20, 30]})
        self.rewrite(spec=spec)
        self.assertIn("chart-pie-multi-series", self.error_codes())

    def test_axis_range_not_covering_data_rejected(self) -> None:
        spec = copy.deepcopy(self.raw)
        spec["charts"][0]["axis"]["max"] = 200
        self.rewrite(spec=spec)
        self.assertIn("chart-axis-range", self.error_codes())

    def test_gradient_color_rejected(self) -> None:
        spec = copy.deepcopy(self.raw)
        spec["charts"][0]["colors"] = [{"type": "linear", "colorStops": []}]
        self.rewrite(spec=spec)
        self.assertIn("chart-color-format", self.error_codes())

    # --- 锚点与几何 ---
    def test_unknown_anchor_rejected(self) -> None:
        spec = copy.deepcopy(self.raw)
        spec["charts"][0]["anchor"] = "99"
        self.rewrite(spec=spec)
        self.assertIn("chart-anchor-unknown", self.error_codes())

    def test_missing_spec_entry_rejected(self) -> None:
        spec = copy.deepcopy(self.raw)
        spec["charts"] = spec["charts"][:3]
        self.rewrite(spec=spec)
        self.assertIn("chart-spec-missing", self.error_codes())

    def test_invisible_anchor_rejected(self) -> None:
        svg = self.svg.read_text(encoding="utf-8").replace(
            '<rect data-pptx-chart-anchor="1" x="60" y="110" width="700" height="320" '
            'fill="#FFFFFF" stroke="#D9D9D9" stroke-width="1"/>',
            '<rect data-pptx-chart-anchor="1" x="60" y="110" width="700" height="320" fill="none" stroke="none"/>',
        )
        self.rewrite(svg=svg)
        self.assertIn("chart-anchor-invisible", self.error_codes())

    def test_body_outside_anchor_rejected(self) -> None:
        svg = self.svg.read_text(encoding="utf-8").replace(
            '<line x1="130" y1="140.0" x2="730" y2="140.0" stroke="#E0E0E0" stroke-width="1"/>',
            '<rect x="10" y="10" width="20" height="20" fill="#000000" stroke="none"/>'
            '<line x1="130" y1="140.0" x2="730" y2="140.0" stroke="#E0E0E0" stroke-width="1"/>',
        )
        self.rewrite(svg=svg)
        self.assertIn("chart-body-outside-anchor", self.error_codes())

    def test_geometry_mismatch_rejected(self) -> None:
        spec = copy.deepcopy(self.raw)
        spec["charts"][0]["series"][0]["values"] = [260, 200, 150, 120]
        self.rewrite(spec=spec)
        self.assertIn("chart-geometry-mismatch", self.error_codes())

    def test_anchor_covering_foreign_content_rejected(self) -> None:
        """锚点罩住页面标题 → 替换该区域会连标题一起删掉，G1′ 必须拦住。"""
        svg = self.svg.read_text(encoding="utf-8").replace(
            '<rect data-pptx-chart-anchor="1" x="60" y="110" width="700" height="320"',
            '<rect data-pptx-chart-anchor="1" x="0" y="0" width="1600" height="900"',
        )
        self.rewrite(svg=svg)
        self.assertIn("chart-anchor-overlaps-foreign-content", self.error_codes())

    def test_annotation_index_out_of_range_rejected(self) -> None:
        spec = copy.deepcopy(self.raw)
        spec["charts"][0]["categories"] = ["A", "B", "C"]
        spec["charts"][0]["series"][0]["values"] = [120, 200, 150]
        self.rewrite(spec=spec)
        self.assertIn("chart-annotation-index", self.error_codes())

    # --- CLI ---
    def test_cli_exit_codes(self) -> None:
        script = str(SCRIPTS_DIR / "validate_chart_spec.py")
        ok = subprocess.run([sys.executable, script, "--svg", str(self.svg), "--spec", str(self.spec)],
                            capture_output=True, text=True)
        self.assertEqual(ok.returncode, 0, msg=ok.stdout + ok.stderr)

        spec = copy.deepcopy(self.raw)
        del spec["source"]
        for chart in spec["charts"]:
            chart.pop("source", None)
        self.rewrite(spec=spec)
        warn = subprocess.run([sys.executable, script, "--svg", str(self.svg), "--spec", str(self.spec), "--json"],
                              capture_output=True, text=True)
        self.assertEqual(warn.returncode, 3, msg=warn.stdout + warn.stderr)

        spec["charts"][0]["series"][0]["values"] = [1, 2, 3]
        self.rewrite(spec=spec)
        bad = subprocess.run([sys.executable, script, "--svg", str(self.svg), "--spec", str(self.spec)],
                             capture_output=True, text=True)
        self.assertEqual(bad.returncode, 1, msg=bad.stdout + bad.stderr)

        missing = subprocess.run(
            [sys.executable, script, "--svg", str(self.svg), "--spec", str(self.work / "nope.json")],
            capture_output=True, text=True,
        )
        self.assertEqual(missing.returncode, 2)


if __name__ == "__main__":
    unittest.main()
