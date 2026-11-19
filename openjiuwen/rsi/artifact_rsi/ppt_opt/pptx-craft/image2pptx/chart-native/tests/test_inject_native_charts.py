"""G3′ 注入回归：四类图表端到端、锚点外形状不变、跳过路径、安全网与 CLI 退出码。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
SKILL_DIR = TESTS_DIR.parent
SCRIPTS_DIR = SKILL_DIR / "scripts"
SIBLING_DIR = Path(os.environ.get("CHART_NATIVE_SIBLING_DIR") or SKILL_DIR.parent)
if str(TESTS_DIR) not in sys.path:
    sys.path.append(str(TESTS_DIR))

import fixture  # noqa: E402

CONVERTER = SIBLING_DIR / "svg2pptx" / "scripts" / "svg_to_editable_pptx.py"
INJECTOR = SCRIPTS_DIR / "inject_native_charts.py"
ANCHOR_EMU = {  # fixture 里的锚点（用户单位 × 9525）
    "1": (571500, 1047750, 6667500, 3048000),
    "2": (8001000, 1047750, 6667500, 3048000),
    "3": (571500, 4476750, 6667500, 3429000),
    "4": (8001000, 4476750, 6667500, 3429000),
}


def chart_parts(pptx: Path) -> tuple[list[str], list[str]]:
    with zipfile.ZipFile(pptx) as archive:
        names = archive.namelist()
    charts = sorted(n for n in names if n.startswith("ppt/charts/chart") and n.endswith(".xml"))
    embeddings = sorted(n for n in names if n.startswith("ppt/embeddings/"))
    return charts, embeddings


def _is_leftover(shape) -> bool:
    """锚点矩形（60,110)-(760,430) 内、已被删除后不应再出现的自选图形。"""
    return bool(
        not getattr(shape, "has_chart", False)
        and shape.shape_type is not None
        and shape.left is not None
        and 60 <= shape.left / 9525 <= 760
        and 110 <= shape.top / 9525 <= 430
    )


class InjectNativeChartsTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.work = Path(self._tmp.name)
        self.svg, self.spec = fixture.build(self.work)
        self.pptx = self.work / "fixture.pptx"
        converted = subprocess.run(
            [sys.executable, str(CONVERTER), str(self.svg), "-o", str(self.pptx)],
            capture_output=True, text=True,
        )
        self.assertEqual(converted.returncode, 0, msg=converted.stdout + converted.stderr)
        self.assertTrue(self.pptx.is_file())

    def inject(self, *extra: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(INJECTOR), "--pptx", str(self.pptx), "--svg", str(self.svg),
             "--spec", str(self.spec), "--json", *extra],
            capture_output=True, text=True,
        )

    def test_injects_four_native_charts_and_preserves_other_shapes(self) -> None:
        result = self.inject()
        self.assertEqual(result.returncode, 0, msg=result.stdout + result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual([item["type"] for item in report["injected"]],
                         ["bar", "line", "pie", "doughnut"])
        self.assertEqual(report["skipped"], [])
        self.assertTrue(report["checks"]["inventory_unchanged"])
        # 锚点外只剩背景 + 两个标题文本框
        self.assertEqual(report["checks"]["shapes_outside_anchors"], 3)

        charts, embeddings = chart_parts(self.pptx)
        self.assertEqual(len(charts), 4)
        self.assertEqual(len(embeddings), 4)

        from pptx import Presentation
        from pptx.enum.chart import XL_CHART_TYPE

        slide = Presentation(str(self.pptx)).slides[0]
        frames = [shape for shape in slide.shapes if getattr(shape, "has_chart", False)]
        self.assertEqual(len(frames), 4)
        expected_types = [XL_CHART_TYPE.COLUMN_CLUSTERED, XL_CHART_TYPE.LINE_MARKERS,
                          XL_CHART_TYPE.PIE, XL_CHART_TYPE.DOUGHNUT]
        for frame, expected, anchor in zip(frames, expected_types, ["1", "2", "3", "4"]):
            self.assertEqual(frame.chart.chart_type, expected)
            self.assertEqual((frame.left, frame.top, frame.width, frame.height), ANCHOR_EMU[anchor])
        bar_chart = frames[0].chart
        self.assertEqual([str(c) for c in bar_chart.plots[0].categories], ["A", "B", "C", "D"])
        self.assertEqual(list(bar_chart.plots[0].series[0].values), [120.0, 200.0, 150.0, 260.0])
        self.assertEqual(bar_chart.value_axis.maximum_scale, 300.0)
        # 画出来的图形已被删除：锚点矩形内不再残留自选图形
        leftovers = [shape for shape in slide.shapes if _is_leftover(shape)]
        self.assertEqual(leftovers, [])

    def test_dry_run_does_not_write(self) -> None:
        result = self.inject("--dry-run")
        self.assertEqual(result.returncode, 0, msg=result.stdout + result.stderr)
        charts, embeddings = chart_parts(self.pptx)
        self.assertEqual((charts, embeddings), ([], []))

    def test_second_run_skips_existing_chart_frames(self) -> None:
        self.assertEqual(self.inject().returncode, 0)
        second = self.inject()
        self.assertEqual(second.returncode, 3, msg=second.stdout + second.stderr)
        report = json.loads(second.stdout)
        self.assertEqual(report["status"], "skipped")
        self.assertEqual({item["reason"] for item in report["skipped"]}, {"existing-chart-frame"})

    def test_multi_slide_input_rejected(self) -> None:
        from pptx import Presentation

        prs = Presentation(str(self.pptx))
        prs.slides.add_slide(prs.slide_layouts[6])
        prs.save(str(self.pptx))
        result = self.inject()
        self.assertEqual(result.returncode, 2, msg=result.stdout + result.stderr)
        self.assertIn("单页", json.loads(result.stdout)["error"])

    def test_oversized_anchor_is_refused_and_page_content_survives(self) -> None:
        """锚点覆盖整页时"锚点内"等价于"整页"：必须拒绝该图，而不是把正文一起删掉。"""
        svg_text = self.svg.read_text(encoding="utf-8").replace(
            '<rect data-pptx-chart-anchor="1" x="60" y="110" width="700" height="320"',
            '<rect data-pptx-chart-anchor="1" x="0" y="0" width="1600" height="900"',
        )
        self.svg.write_text(svg_text, encoding="utf-8")
        result = self.inject()
        self.assertEqual(result.returncode, 3, msg=result.stdout + result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual([item["anchor"] for item in report["skipped"]], ["1"])
        self.assertEqual(report["skipped"][0]["reason"], "anchor-covers-canvas")
        self.assertEqual(len(report["injected"]), 3)  # 其余三张照常注入
        with zipfile.ZipFile(self.pptx) as archive:
            slide_xml = archive.read("ppt/slides/slide1.xml").decode("utf-8")
        self.assertIn("原生图表夹具", slide_xml)  # 页面标题仍在

    def test_scale_mismatch_rejected(self) -> None:
        svg_text = self.svg.read_text(encoding="utf-8").replace('viewBox="0 0 1600 900"', 'viewBox="0 0 800 900"')
        self.svg.write_text(svg_text, encoding="utf-8")
        result = self.inject()
        self.assertEqual(result.returncode, 2, msg=result.stdout + result.stderr)
        self.assertIn("比例不一致", json.loads(result.stdout)["error"])

    def test_deps_checker_reports_ok(self) -> None:
        result = subprocess.run([sys.executable, str(SCRIPTS_DIR / "check_python_deps.py")],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, msg=result.stdout + result.stderr)
        self.assertIn("[OK]", result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
