"""Tests for the image2pptx route preflight (upstream validator + local raster policy).

Run with any Python >= 3.10 that has Pillow (see scripts/check_python_deps.py):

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


def load_module():
    spec = importlib.util.spec_from_file_location("preflight_svg", SCRIPT_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load {SCRIPT_PATH}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class PreflightTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.module = load_module()
        cls.upstream, cls.upstream_path = cls.module.load_upstream()
        if cls.upstream is None:
            raise unittest.SkipTest(f"upstream validator missing: {cls.upstream_path}")

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.output_dir = Path(self.temp.name)
        self.asset_relative = "source_assets/images/img-001.png"
        self.asset = self.output_dir / self.asset_relative
        self.asset.parent.mkdir(parents=True)
        Image.new("RGB", (60, 40), (0, 182, 169)).save(self.asset)
        self.registry_path = self.output_dir / "source_image_assets.json"
        self.write_registry([self.asset_relative])

    def write_registry(self, paths: list[str]) -> None:
        payload = {
            "schemaVersion": "pptx-craft-material-v1",
            "images": [{"id": f"img-{index:03d}", "path": path} for index, path in enumerate(paths, start=1)],
        }
        self.registry_path.write_text(json.dumps(payload), encoding="utf-8")

    def write_svg(self, body: str, size: tuple[int, int] = (200, 120), name: str = "output.svg") -> Path:
        svg = self.output_dir / name
        svg.write_text(
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{size[0]}" height="{size[1]}" '
            f'viewBox="0 0 {size[0]} {size[1]}">\n{body}\n</svg>\n',
            encoding="utf-8",
        )
        return svg

    def preflight(self, svg: Path, **overrides) -> list:
        return self.module.raster_findings(
            self.upstream,
            svg,
            allow_full_canvas_image=overrides.get("allow_full_canvas_image", False),
            registry_path=overrides.get("registry_path"),
            skip_asset_registry=overrides.get("skip_asset_registry", False),
        )

    def codes(self, findings: list, level: str | None = None) -> set[str]:
        """Collect finding codes from Finding objects or their JSON form."""
        def field(item, key: str):
            return item.get(key) if isinstance(item, dict) else getattr(item, key)

        return {field(item, "code") for item in findings if level is None or field(item, "level") == level}

    def test_bounded_registered_image_is_allowed(self) -> None:
        svg = self.write_svg(
            f'  <image x="20" y="20" width="80" height="60" href="{self.asset_relative}"/>'
        )
        findings = self.preflight(svg)
        self.assertEqual(self.codes(findings, "ERROR"), set())
        self.assertEqual(self.codes(findings, "WARNING"), set())
        self.assertNotIn("high-risk-image", self.codes(findings))
        self.assertIn("raster-policy-repo", self.codes(findings))

    def test_upstream_findings_still_apply(self) -> None:
        body = (
            '  <line x1="20" y1="20" x2="150" y2="20" stroke="#1769C2"/>\n'
            '  <polygon points="150,16 160,20 150,24" fill="#1769C2"/>'
        )
        errors = {item.code for item in self.upstream.validate(self.write_svg(body)) if item.level == "ERROR"}
        self.assertIn("detached-arrowhead", errors)

        findings, _ = self.run_cli(self.write_svg(body))
        self.assertIn("detached-arrowhead", self.codes(findings, "ERROR"))

    def test_unregistered_image_fails(self) -> None:
        stray = self.output_dir / "source_assets" / "images" / "raw.png"
        stray.write_bytes(self.asset.read_bytes())
        svg = self.write_svg('  <image x="0" y="0" width="80" height="60" href="source_assets/images/raw.png"/>')
        findings = self.preflight(svg)
        self.assertIn("unregistered-image-asset", self.codes(findings, "ERROR"))

        skipped = self.preflight(svg, skip_asset_registry=True)
        self.assertEqual(self.codes(skipped, "ERROR"), set())

    def test_missing_registry_fails_but_skip_flag_allows(self) -> None:
        self.registry_path.unlink()
        svg = self.write_svg(f'  <image x="0" y="0" width="80" height="60" href="{self.asset_relative}"/>')
        self.assertIn("missing-asset-registry", self.codes(self.preflight(svg), "ERROR"))
        self.assertEqual(self.codes(self.preflight(svg, skip_asset_registry=True), "ERROR"), set())

    def test_full_canvas_raster_is_rejected_unless_explicitly_allowed(self) -> None:
        svg = self.write_svg(f'  <image x="0" y="0" width="200" height="120" href="{self.asset_relative}"/>')
        self.assertIn("full-canvas-image", self.codes(self.preflight(svg), "ERROR"))
        allowed = self.preflight(svg, allow_full_canvas_image=True)
        self.assertNotIn("full-canvas-image", self.codes(allowed))

    def test_wide_but_short_banner_is_not_full_canvas(self) -> None:
        svg = self.write_svg(f'  <image x="0" y="0" width="200" height="30" href="{self.asset_relative}"/>')
        self.assertNotIn("full-canvas-image", self.codes(self.preflight(svg)))

    def test_remote_and_missing_href_are_rejected(self) -> None:
        remote = self.write_svg('  <image x="0" y="0" width="80" height="60" href="https://example.com/a.png"/>')
        self.assertIn("image-remote-href", self.codes(self.preflight(remote), "ERROR"))

        bare = self.write_svg('  <image x="0" y="0" width="80" height="60"/>')
        self.assertIn("image-missing-href", self.codes(self.preflight(bare), "ERROR"))

    def test_missing_file_transform_and_degenerate_size_are_rejected(self) -> None:
        gone = self.write_svg('  <image x="0" y="0" width="80" height="60" href="source_assets/images/gone.png"/>')
        self.assertIn("image-file-not-found", self.codes(self.preflight(gone), "ERROR"))

        transformed = self.write_svg(
            f'  <image x="0" y="0" width="80" height="60" href="{self.asset_relative}" transform="translate(4 4)"/>'
        )
        self.assertIn("transformed-image", self.codes(self.preflight(transformed), "ERROR"))

        degenerate = self.write_svg(f'  <image x="0" y="0" width="0" height="60" href="{self.asset_relative}"/>')
        self.assertIn("degenerate-image", self.codes(self.preflight(degenerate), "ERROR"))

    def test_inline_data_uri_is_a_warning(self) -> None:
        svg = self.write_svg('  <image x="0" y="0" width="80" height="60" href="data:image/png;base64,AAAA"/>')
        self.assertIn("image-inline-data-uri", self.codes(self.preflight(svg), "WARNING"))

    def test_nested_crop_wrapper_image_is_not_treated_as_full_canvas(self) -> None:
        svg = self.write_svg(
            f'  <svg x="10" y="10" width="80" height="60" viewBox="0.25 0.25 0.5 0.5">\n'
            f'    <image x="0" y="0" width="1" height="1" href="{self.asset_relative}"/>\n'
            "  </svg>"
        )
        findings = self.preflight(svg)
        self.assertEqual(self.codes(findings, "ERROR"), set())

    def test_svg_without_images_is_untouched(self) -> None:
        svg = self.write_svg('  <rect x="0" y="0" width="10" height="10" fill="#FFFFFF"/>')
        self.assertEqual(self.codes(self.preflight(svg), "ERROR"), set())

    def run_cli(self, svg: Path, *extra: str) -> tuple[list, int]:
        return self.run_cli_paths([svg], *extra)

    def run_cli_paths(self, paths: list[Path], *extra: str) -> tuple[list, int]:
        result = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), *(str(path) for path in paths), "--json", *extra],
            capture_output=True,
            text=True,
            check=False,
        )
        return json.loads(result.stdout), result.returncode

    def test_cli_exit_codes(self) -> None:
        good = self.write_svg(f'  <image x="20" y="20" width="80" height="60" href="{self.asset_relative}"/>')
        _findings, code = self.run_cli(good, "--strict")
        self.assertEqual(code, 0)

        bad = self.write_svg(f'  <image x="0" y="0" width="200" height="120" href="{self.asset_relative}"/>')
        findings, code = self.run_cli(bad, "--strict")
        self.assertEqual(code, 1)
        self.assertIn("full-canvas-image", self.codes(findings, "ERROR"))

        snapshot, code = self.run_cli(bad, "--strict", "--allow-full-canvas-image")
        self.assertEqual(code, 0)

    def test_expect_canvas_asserts_the_batch_canvas(self) -> None:
        svg = self.write_svg(f'  <image x="20" y="20" width="80" height="60" href="{self.asset_relative}"/>')
        _findings, code = self.run_cli(svg, "--strict", "--expect-canvas", "200x120")
        self.assertEqual(code, 0)

        findings, code = self.run_cli(svg, "--strict", "--expect-canvas", "2522x1440")
        self.assertEqual(code, 1)
        self.assertIn("canvas-mismatch", self.codes(findings, "ERROR"))

        malformed = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), str(svg), "--json", "--strict", "--expect-canvas", "wide"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(malformed.returncode, 1)
        self.assertIn("invalid-expect-canvas", malformed.stderr)

    def test_batch_pages_must_share_one_canvas(self) -> None:
        body = f'  <image x="20" y="20" width="80" height="60" href="{self.asset_relative}"/>'
        page_one = self.write_svg(body, (200, 120), name="output-1.svg")
        page_two = self.write_svg(body, (160, 100), name="output-2.svg")

        findings, code = self.run_cli_paths([page_one, page_two], "--strict")
        self.assertEqual(code, 1)
        self.assertIn("canvas-inconsistent", self.codes(findings, "ERROR"))
        self.assertTrue(
            all("[output-2.svg]" in item["message"] for item in findings if item["element"] == "output-2.svg")
        )

        page_three = self.write_svg(body, (200, 120), name="output-3.svg")
        findings, code = self.run_cli_paths([page_one, page_three], "--strict")
        self.assertEqual(code, 0)
        self.assertIn("canvas-ok", self.codes(findings))

    def test_multi_page_run_reports_each_file(self) -> None:
        body = f'  <image x="0" y="0" width="80" height="60" href="{self.asset_relative}"/>'
        page_one = self.write_svg(body, (200, 120), name="output-1.svg")
        page_two = self.write_svg(body, (200, 120), name="output-2.svg")
        unregistered = self.output_dir / "source_assets" / "images" / "raw.png"
        unregistered.write_bytes(self.asset.read_bytes())
        page_two.write_text(
            '<svg xmlns="http://www.w3.org/2000/svg" width="200" height="120" viewBox="0 0 200 120">\n'
            '  <image x="0" y="0" width="80" height="60" href="source_assets/images/raw.png"/>\n'
            "</svg>\n",
            encoding="utf-8",
        )
        findings, code = self.run_cli_paths([page_one, page_two], "--strict")
        self.assertEqual(code, 1)
        self.assertIn("unregistered-image-asset", self.codes(findings, "ERROR"))


if __name__ == "__main__":
    unittest.main()
