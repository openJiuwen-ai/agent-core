from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET


SKILL_DIR = Path(__file__).resolve().parents[1]
SCRIPT_PATH = SKILL_DIR / "scripts" / "svg_to_editable_pptx.py"
DRAWING_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
PRESENTATION_NS = "http://schemas.openxmlformats.org/presentationml/2006/main"
NS = {"a": DRAWING_NS, "p": PRESENTATION_NS}


def sample_svg(
    *,
    explicit: bool = True,
    points: str = "100,40 100,100 260,100 260,180",
    dash: str = "",
    marker_start: bool = False,
) -> str:
    connector = ' data-pptx-connector="elbow"' if explicit else ""
    dash_attr = f' stroke-dasharray="{dash}"' if dash else ""
    start_attr = ' marker-start="url(#arrow-red)"' if marker_start else ""
    return f'''<?xml version="1.0" encoding="UTF-8"?>
<svg xmlns="http://www.w3.org/2000/svg" width="360" height="220" viewBox="0 0 360 220">
  <defs>
    <marker id="arrow-red" viewBox="0 0 10 10" refX="9" refY="5"
            markerWidth="3" markerHeight="3" orient="auto-start-reverse">
      <path d="M 0 0 L 10 5 L 0 10 Z" fill="#C7000B"/>
    </marker>
  </defs>
  <polyline points="{points}" fill="none" stroke="#C7000B" stroke-width="3"{dash_attr}
            marker-end="url(#arrow-red)"{start_attr}{connector}/>
</svg>
'''


def convert(svg: str) -> ET.Element:
    with tempfile.TemporaryDirectory() as temp_dir:
        source = Path(temp_dir) / "source.svg"
        output = Path(temp_dir) / "output.pptx"
        source.write_text(svg, encoding="utf-8")
        subprocess.run(
            [sys.executable, str(SCRIPT_PATH), str(source), "-o", str(output)],
            check=True,
            capture_output=True,
            text=True,
        )
        with zipfile.ZipFile(output) as package:
            return ET.fromstring(package.read("ppt/slides/slide1.xml"))


class ElbowConnectorTests(unittest.TestCase):
    def test_three_segment_route_uses_one_native_bent_connector(self) -> None:
        slide = convert(sample_svg())

        connectors = slide.findall(".//p:cxnSp", NS)
        self.assertEqual(len(connectors), 1)
        self.assertEqual(len(slide.findall(".//p:grpSp", NS)), 0)
        self.assertEqual(len(slide.findall(".//p:sp", NS)), 0)
        connector = connectors[0]
        self.assertTrue(
            connector.find("./p:nvCxnSpPr/p:cNvPr", NS).get("name").startswith("Elbow Connector")
        )
        geometry = connector.find("./p:spPr/a:prstGeom", NS)
        self.assertEqual(geometry.get("prst"), "bentConnector3")
        adjustment = geometry.find("./a:avLst/a:gd", NS)
        self.assertEqual(adjustment.get("name"), "adj1")
        self.assertEqual(adjustment.get("fmla"), "val 42857")
        self.assertEqual(connector.find("./p:spPr/a:xfrm", NS).get("rot"), "5400000")
        self.assertEqual(connector.find("./p:spPr/a:ln/a:tailEnd", NS).get("type"), "triangle")

    def test_two_segment_route_uses_native_bent_connector2(self) -> None:
        slide = convert(sample_svg(points="40,40 220,40 220,180"))

        connector = slide.find(".//p:cxnSp", NS)
        self.assertEqual(connector.find("./p:spPr/a:prstGeom", NS).get("prst"), "bentConnector2")
        self.assertIsNone(connector.find("./p:spPr/a:prstGeom/a:avLst/a:gd", NS))

    def test_u_route_with_aligned_endpoints_uses_native_connector(self) -> None:
        slide = convert(sample_svg(points="100,40 280,40 280,180 100,180"))

        connectors = slide.findall(".//p:cxnSp", NS)
        self.assertEqual(len(connectors), 1)
        self.assertEqual(len(slide.findall(".//p:sp", NS)), 0)
        self.assertEqual(len(slide.findall(".//p:grpSp", NS)), 0)
        connector = connectors[0]
        self.assertEqual(connector.find("./p:spPr/a:prstGeom", NS).get("prst"), "bentConnector3")
        adjustment = connector.find("./p:spPr/a:prstGeom/a:avLst/a:gd", NS)
        self.assertGreater(abs(int(adjustment.get("fmla").split()[-1])), 1000000)

    def test_five_segment_route_remains_one_shape(self) -> None:
        slide = convert(sample_svg(points="40,40 120,40 120,100 240,100 240,180 320,180"))

        shapes = slide.findall(".//p:sp", NS)
        self.assertEqual(len(shapes), 1)
        self.assertEqual(len(slide.findall(".//p:cxnSp", NS)), 0)
        route = shapes[0].find("./p:spPr/a:custGeom/a:pathLst/a:path", NS)
        self.assertEqual(len(route.findall("./a:lnTo", NS)), 5)

    def test_native_connector_supports_adjustment_outside_endpoint_box(self) -> None:
        slide = convert(sample_svg(points="168,180 112,180 112,40 158,40"))

        connector = slide.find(".//p:cxnSp", NS)
        adjustment = connector.find("./p:spPr/a:prstGeom/a:avLst/a:gd", NS)
        value = int(adjustment.get("fmla").split()[-1])
        self.assertGreater(abs(value), 100000)

    def test_dash_style_stays_on_single_continuous_route(self) -> None:
        slide = convert(sample_svg(dash="8 6"))

        connector = slide.find(".//p:cxnSp", NS)
        self.assertIsNotNone(connector.find("./p:spPr/a:ln/a:custDash", NS))
        self.assertEqual(len(slide.findall(".//p:cxnSp", NS)), 1)

    def test_start_and_end_markers_stay_native_on_connector(self) -> None:
        slide = convert(sample_svg(marker_start=True))

        connector = slide.find(".//p:cxnSp", NS)
        self.assertEqual(connector.find("./p:spPr/a:ln/a:headEnd", NS).get("type"), "triangle")
        self.assertEqual(connector.find("./p:spPr/a:ln/a:tailEnd", NS).get("type"), "triangle")

    def test_unmarked_polyline_preserves_legacy_shape_behavior(self) -> None:
        slide = convert(sample_svg(explicit=False))

        self.assertEqual(len(slide.findall(".//p:cxnSp", NS)), 0)
        self.assertEqual(len(slide.findall(".//p:sp", NS)), 1)

    def test_nonorthogonal_explicit_connector_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "source.svg"
            output = Path(temp_dir) / "output.pptx"
            source.write_text(
                sample_svg(points="100,40 150,100 260,180"),
                encoding="utf-8",
            )
            completed = subprocess.run(
                [sys.executable, str(SCRIPT_PATH), str(source), "-o", str(output)],
                capture_output=True,
                text=True,
            )

        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("segments must be orthogonal", completed.stderr + completed.stdout)

    def test_single_axis_explicit_connector_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "source.svg"
            output = Path(temp_dir) / "output.pptx"
            source.write_text(
                sample_svg(points="100,40 100,100 100,180"),
                encoding="utf-8",
            )
            completed = subprocess.run(
                [sys.executable, str(SCRIPT_PATH), str(source), "-o", str(output)],
                capture_output=True,
                text=True,
            )

        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("must span both axes", completed.stderr + completed.stdout)


if __name__ == "__main__":
    unittest.main()
