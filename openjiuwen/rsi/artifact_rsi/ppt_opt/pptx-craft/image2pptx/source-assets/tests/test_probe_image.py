"""Tests for the source-assets pixel probe (image2pptx route).

Run with an interpreter that has Pillow (see scripts/check_python_deps.py):

    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "probe_image.py"

BACKGROUND = (240, 240, 240)
ACCENT = (0, 182, 169)
BLOCK = (20, 20, 80, 60)  # x0, y0, x1, y1


def load_module():
    spec = importlib.util.spec_from_file_location("probe_image", SCRIPT_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load {SCRIPT_PATH}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def write_source(path: Path, size: tuple[int, int] = (200, 120)) -> None:
    image = Image.new("RGB", size, BACKGROUND)
    x0, y0, x1, y1 = BLOCK
    for x in range(x0, min(x1, size[0])):
        for y in range(y0, min(y1, size[1])):
            image.putpixel((x, y), ACCENT)
    image.save(path)


class ProbeImageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.module = load_module()

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / "source.png"
        write_source(self.source)

    def probe(self, **overrides) -> dict:
        options = {
            "source": self.source,
            "buckets": 8,
            "threshold": 6.0,
            "palette_size": 4,
            "rows": [],
            "cols": [],
            "points": [],
            "quant": 24,
            "min_run": 4,
            "max_runs": 40,
            "max_edges": 12,
        }
        options.update(overrides)
        return self.module.probe(self.module.ProbeRequest(**options))

    def run_main(self, *args: str) -> tuple[int, str]:
        with mock.patch.object(sys, "argv", ["probe_image.py", *args]):
            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                code = self.module.main()
        return code, buffer.getvalue()

    def test_overview_reports_size_corners_center_and_point(self) -> None:
        receipt = self.probe(points=["40,40"])

        self.assertEqual(receipt["mode"], "overview")
        self.assertEqual(receipt["size"], {"width": 200, "height": 120})
        self.assertEqual(receipt["aspect"], 1.6667)
        self.assertEqual(receipt["corners"]["TL"]["hex"], "#F0F0F0")
        self.assertEqual(receipt["corners"]["TR"]["point"], [197, 2])
        self.assertEqual(receipt["corners"]["BL"]["point"], [2, 117])
        self.assertEqual(receipt["corners"]["BR"]["hex"], "#F0F0F0")
        self.assertEqual(receipt["center"]["hex"], "#F0F0F0")
        self.assertEqual(receipt["points"], [{"point": [40, 40], "hex": "#00B6A9"}])
        self.assertEqual(len(receipt["palette_approx"]), 4)

    def test_overview_profiles_and_edges_locate_the_accent_block(self) -> None:
        receipt = self.probe()

        self.assertEqual(len(receipt["row_profile"]), 8)
        self.assertEqual(len(receipt["col_profile"]), 8)
        self.assertEqual([edge["position"] for edge in receipt["row_edges"]], [20, 60])
        self.assertEqual([edge["position"] for edge in receipt["col_edges"]], [20, 80])
        self.assertEqual(receipt["row_edges"][0]["direction"], "darker")
        self.assertEqual(receipt["row_edges"][1]["direction"], "lighter")

    def test_buckets_clamp_to_the_smaller_dimension(self) -> None:
        tiny = self.root / "tiny.png"
        Image.new("RGB", (4, 3), BACKGROUND).save(tiny)

        receipt = self.probe(source=tiny, buckets=48)

        self.assertEqual(len(receipt["row_profile"]), 3)
        self.assertEqual(len(receipt["col_profile"]), 4)

    def test_scanline_returns_color_runs_in_pixel_coordinates(self) -> None:
        receipt = self.probe(rows=[40], cols=[40])

        self.assertEqual(receipt["mode"], "scanline")
        row, col = receipt["scanlines"]
        self.assertEqual((row["axis"], row["coord"]), ("row", 40))
        self.assertEqual([(run["start"], run["end"]) for run in row["runs"]], [(0, 20), (20, 80), (80, 200)])
        self.assertEqual([run["hex"] for run in row["runs"]], ["#F0F0F0", "#00B6A9", "#F0F0F0"])
        self.assertEqual(row["runs"][1]["brightness"], 126.1)
        self.assertEqual(row["hidden"], 0)
        self.assertEqual((col["axis"], col["coord"]), ("col", 40))
        self.assertEqual([(run["start"], run["end"]) for run in col["runs"]], [(0, 20), (20, 60), (60, 120)])

    def test_scanline_reports_hidden_runs_when_capped(self) -> None:
        receipt = self.probe(rows=[40], max_runs=1)

        line = receipt["scanlines"][0]
        self.assertEqual(len(line["runs"]), 1)
        self.assertEqual(line["hidden"], 2)

    def test_main_prints_overview_and_scanline_reports(self) -> None:
        code, overview = self.run_main("--source", str(self.source), "--buckets", "4", "--points", "40,40")
        self.assertEqual(code, 0)
        self.assertIn("SIZE 200x120", overview)
        self.assertIn("CORNER TL(2,2) #F0F0F0", overview)
        self.assertIn("POINT(40,40) #00B6A9", overview)
        self.assertIn("PALETTE_APPROX", overview)
        self.assertIn("ROWEDGES", overview)
        self.assertIn("  y=20 delta=-34.0 darker", overview)

        code, scanline = self.run_main("--source", str(self.source), "--rows", "40")
        self.assertEqual(code, 0)
        self.assertIn("--- ROW 40 ---", scanline)
        self.assertIn("[   20..   80] #00B6A9 b=126.1", scanline)
        self.assertNotIn("PALETTE_APPROX", scanline)

    def test_main_json_output_is_structured(self) -> None:
        code, payload = self.run_main("--source", str(self.source), "--json")
        receipt = json.loads(payload)
        self.assertEqual(code, 0)
        self.assertEqual(receipt["mode"], "overview")
        self.assertIn("row_edges", receipt)

        code, payload = self.run_main("--source", str(self.source), "--cols", "40", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(payload)["scanlines"][0]["coord"], 40)

    def test_main_rejects_bad_input(self) -> None:
        cases = [
            ("--source", str(self.root / "missing.png")),
            ("--source", str(self.source), "--points", "999,999"),
            ("--source", str(self.source), "--points", "40"),
            ("--source", str(self.source), "--rows", "999"),
            ("--source", str(self.source), "--cols", "-1"),
        ]
        for args in cases:
            with self.subTest(args=args):
                code, output = self.run_main(*args)
                self.assertEqual(code, 1)
                self.assertIn("probe-failed", output)

        code, payload = self.run_main("--source", str(self.root / "missing.png"), "--json")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(payload)[0]["code"], "probe-failed")

        rejected = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "--source", str(self.source), "--buckets", "0"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(rejected.returncode, 2, msg=rejected.stderr)
        self.assertIn("--buckets", rejected.stderr)

    def test_probe_writes_no_files(self) -> None:
        before = sorted(path.name for path in self.root.iterdir())

        self.probe(rows=[40], points=["40,40"])

        self.assertEqual(sorted(path.name for path in self.root.iterdir()), before)


if __name__ == "__main__":
    unittest.main()
