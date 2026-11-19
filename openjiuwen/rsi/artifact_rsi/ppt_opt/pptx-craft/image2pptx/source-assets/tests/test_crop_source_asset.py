"""Tests for the source-assets cropper/registry (image2pptx route).

Run with an interpreter that has Pillow (see scripts/check_python_deps.py):

    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path

from PIL import Image

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "crop_source_asset.py"


def load_module():
    spec = importlib.util.spec_from_file_location("crop_source_asset", SCRIPT_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load {SCRIPT_PATH}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def write_source(path: Path, size: tuple[int, int] = (200, 120)) -> None:
    image = Image.new("RGB", size, (240, 240, 240))
    for x in range(size[0]):
        for y in range(size[1]):
            if 20 <= x < 80 and 20 <= y < 60:
                image.putpixel((x, y), (0, 182, 169))
    image.save(path)


def write_finished_page(path: Path, size: tuple[int, int] = (200, 120)) -> None:
    """A flattened slide stand-in: dark photo + a red pill with white text inside it."""
    image = Image.new("RGB", size, (60, 60, 60))
    for y in range(20, 60):
        for x in range(20, 160):
            image.putpixel((x, y), (234, 80, 56))
    for y in range(32, 48):
        for x in range(40, 140):
            image.putpixel((x, y), (255, 255, 255))
    image.save(path)


def is_near(pixel, target, tolerance: int = 40) -> bool:
    return all(abs(pixel[index] - target[index]) <= tolerance for index in range(3))


class CropSourceAssetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.module = load_module()

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.output_dir = self.root / "session"
        self.output_dir.mkdir()
        self.source = self.root / "source.png"
        write_source(self.source)

    def crop(self, region: str = "20,20,60,40", **overrides):
        request = self.module.CropRequest(
            source=overrides.get("source", self.source),
            output_dir=self.output_dir,
            region=self.module.parse_region(region),
            asset_id=overrides.get("asset_id"),
            description=overrides.get("description", ""),
            vision_source=overrides.get("vision_source", "pending"),
            image_format=overrides.get("image_format", "auto"),
            kind=overrides.get("kind", "image-region"),
            erase_regions=overrides.get("erase_regions", []),
        )
        return self.module.crop(request)

    def registry(self) -> dict:
        return json.loads((self.output_dir / "source_image_assets.json").read_text(encoding="utf-8"))

    def watermark_paths(self) -> list[str]:
        payload = json.loads((self.output_dir / ".watermark-skip.json").read_text(encoding="utf-8"))
        return payload["paths"]

    def test_nested_erase_regions_do_not_reintroduce_content(self) -> None:
        """红标签矩形 + 它里面的白字是嵌套区域：donor 取自原图时会把红底插回整块。"""
        source = self.root / "finished-page.png"
        write_finished_page(source)
        receipt = self.crop(
            region="0,0,200,120",
            kind="background-layer",
            source=source,
            erase_regions=[
                {"x": 20, "y": 20, "width": 140, "height": 40},
                {"x": 40, "y": 32, "width": 100, "height": 16},
            ],
        )
        with Image.open(Path(receipt["absolutePath"])) as erased:
            self.assertFalse(is_near(erased.getpixel((90, 40)), (234, 80, 56)), "红底没有被抹掉")
            self.assertFalse(is_near(erased.getpixel((90, 40)), (255, 255, 255)), "白字没有被抹掉")
            self.assertFalse(is_near(erased.getpixel((30, 25)), (234, 80, 56)), "标签左缘仍偏红")
            self.assertTrue(is_near(erased.getpixel((90, 90)), (60, 60, 60)), "抹除波及了区域之外")

    def test_background_layer_recrop_replaces_the_same_asset(self) -> None:
        """预检报 baked-content-collision 后模型会补 --erase-region 重抽；再铸新 id 会死循环。"""
        source = self.root / "finished-page.png"
        write_finished_page(source)
        first = self.crop(region="0,0,200,120", kind="background-layer", source=source)
        second = self.crop(
            region="0,0,200,120", kind="background-layer", source=source,
            erase_regions=[{"x": 20, "y": 20, "width": 140, "height": 40}],
        )
        self.assertEqual(first["assetId"], second["assetId"])
        self.assertFalse(first["replaced"])
        self.assertTrue(second["replaced"])
        self.assertEqual(len(self.registry()["images"]), 1)
        with Image.open(Path(second["absolutePath"])) as erased:
            self.assertFalse(is_near(erased.getpixel((90, 40)), (234, 80, 56)))

    def test_erase_region_requires_the_background_layer_kind(self) -> None:
        with self.assertRaises(ValueError) as raised:
            self.crop(erase_regions=[{"x": 1, "y": 1, "width": 2, "height": 2}])
        self.assertIn("--erase-region", str(raised.exception))

    def test_asset_id_must_stay_a_bare_filename(self) -> None:
        """`--asset-id` 直接参与拼落盘路径：带分隔符/`..` 会写穿资产目录（实测可逃出 output_dir）。"""
        for bad in ("../../escaped/pwned", "../img-001", "nested/img", "..", ".", "img/../../x", "-flag"):
            with self.subTest(asset_id=bad), self.assertRaises(ValueError) as raised:
                self.crop(asset_id=bad)
            self.assertIn("--asset-id", str(raised.exception))
        self.assertFalse((self.output_dir / "source_image_assets.json").exists())
        self.assertEqual([path for path in self.root.rglob("*.png") if path != self.source], [])
        self.assertFalse((self.output_dir / "source_assets").exists())

    def test_asset_id_accepts_dots_dashes_and_digits(self) -> None:
        receipt = self.crop(asset_id="cover-2.zh_CN")
        self.assertEqual(receipt["assetId"], "cover-2.zh_CN")
        self.assertEqual(receipt["path"], "source_assets/images/cover-2.zh_CN.png")
        self.assertTrue((self.output_dir / receipt["path"]).is_file())

    def test_parse_region_accepts_both_notations(self) -> None:
        self.assertEqual(self.module.parse_region("10,20,30,40"), (10, 20, 30, 40))
        self.assertEqual(self.module.parse_region("30x40+10+20"), (10, 20, 30, 40))
        with self.assertRaises(ValueError):
            self.module.parse_region("10,20,30")

    def test_crop_writes_asset_registry_and_watermark_skip(self) -> None:
        receipt = self.crop(description="内嵌产业链全景图")

        asset = Path(receipt["absolutePath"])
        self.assertTrue(asset.is_file())
        with Image.open(asset) as image:
            self.assertEqual(image.size, (60, 40))
            self.assertEqual(image.getpixel((5, 5)), (0, 182, 169))

        self.assertEqual(receipt["path"], "source_assets/images/img-001.png")
        entry = self.registry()["images"][0]
        self.assertEqual(entry["id"], "img-001")
        self.assertEqual(entry["provenance"]["kind"], "image-region")
        self.assertEqual(entry["provenance"]["region"], {"x": 20, "y": 20, "width": 60, "height": 40})
        self.assertEqual(entry["provenance"]["sourceWidth"], 200)
        self.assertEqual(entry["provenance"]["sourceHeight"], 120)
        self.assertEqual(entry["visionSource"], "pending")
        self.assertEqual(entry["description"], "内嵌产业链全景图")
        self.assertTrue(entry["palette"])
        self.assertEqual(self.registry()["schemaVersion"], "pptx-craft-material-v1")

        self.assertIn(str(asset.resolve()), self.watermark_paths())

    def test_second_crop_reuses_registry_and_allocates_next_id(self) -> None:
        first = self.crop(asset_id="img-007")
        second = self.crop(region="0,0,40,30")

        self.assertEqual(first["assetId"], "img-007")
        self.assertEqual(second["assetId"], "img-008")
        images = self.registry()["images"]
        self.assertEqual([item["id"] for item in images], ["img-007", "img-008"])
        self.assertEqual(len(self.watermark_paths()), 2)

    def test_recrop_with_same_id_replaces_entry(self) -> None:
        self.crop(asset_id="img-001")
        self.crop(region="0,0,30,30", asset_id="img-001")
        images = self.registry()["images"]
        self.assertEqual(len(images), 1)
        self.assertEqual(images[0]["width"], 30)
        self.assertEqual(len(self.watermark_paths()), 1)

    def test_region_outside_source_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            self.crop(region="180,110,40,40")
        self.assertFalse((self.output_dir / "source_image_assets.json").exists())

    def test_jpeg_format_maps_to_jpg_extension(self) -> None:
        receipt = self.crop(image_format="jpeg")
        self.assertTrue(receipt["path"].endswith(".jpg"))
        self.assertEqual(self.registry()["images"][0]["mimeType"], "image/jpeg")

    def test_background_layer_kind_registers_full_source_region(self) -> None:
        receipt = self.crop(region="0,0,200,120", kind="background-layer", description="源图底色照片")

        self.assertEqual(receipt["kind"], "background-layer")
        entry = self.registry()["images"][0]
        self.assertEqual(entry["provenance"]["kind"], "background-layer")
        self.assertEqual(entry["provenance"]["region"], {"x": 0, "y": 0, "width": 200, "height": 120})
        self.assertEqual((entry["width"], entry["height"]), (200, 120))
        findings, code = self.module.verify(self.output_dir, [], strict=True)
        self.assertEqual(code, 0, [item for item in findings if item.level != "INFO"])

    def test_background_layer_kind_rejects_partial_region(self) -> None:
        with self.assertRaises(ValueError) as raised:
            self.crop(region="20,20,60,40", kind="background-layer")
        self.assertIn("背景层必须满幅", str(raised.exception))
        self.assertFalse((self.output_dir / "source_image_assets.json").exists())

    def test_unknown_asset_kind_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            self.crop(kind="panel")

    def test_verify_flags_background_layer_region_mismatch(self) -> None:
        self.crop()
        registry_path = self.output_dir / "source_image_assets.json"
        payload = json.loads(registry_path.read_text(encoding="utf-8"))
        payload["images"][0]["provenance"]["kind"] = "background-layer"
        registry_path.write_text(json.dumps(payload), encoding="utf-8")
        findings, code = self.module.verify(self.output_dir, [], strict=False)
        self.assertEqual(code, 1)
        self.assertIn("background-layer-region-mismatch", {item.code for item in findings})

    def test_verify_flags_unknown_asset_kind(self) -> None:
        self.crop()
        registry_path = self.output_dir / "source_image_assets.json"
        payload = json.loads(registry_path.read_text(encoding="utf-8"))
        payload["images"][0]["provenance"]["kind"] = "panel"
        registry_path.write_text(json.dumps(payload), encoding="utf-8")
        findings, code = self.module.verify(self.output_dir, [], strict=False)
        self.assertEqual(code, 1)
        self.assertIn("unknown-asset-kind", {item.code for item in findings})

    def test_verify_checks_the_erase_audit_trail(self) -> None:
        source = self.root / "finished-page.png"
        write_finished_page(source)
        self.crop(
            region="0,0,200,120", kind="background-layer", source=source,
            erase_regions=[{"x": 20, "y": 20, "width": 140, "height": 40}],
        )
        findings, code = self.module.verify(self.output_dir, [], strict=True)
        self.assertEqual(code, 0, [item for item in findings if item.level != "INFO"])
        self.assertIn("erased-regions-checked", {item.code for item in findings})

        registry_path = self.output_dir / "source_image_assets.json"
        payload = json.loads(registry_path.read_text(encoding="utf-8"))
        payload["images"][0]["provenance"]["erasedRegions"] = [{"x": 10, "y": 10, "width": 0, "height": 5}]
        registry_path.write_text(json.dumps(payload), encoding="utf-8")
        findings, code = self.module.verify(self.output_dir, [], strict=False)
        self.assertEqual(code, 1)
        self.assertIn("invalid-erased-region", {item.code for item in findings})

        payload["images"][0]["provenance"]["erasedRegions"] = [{"x": 190, "y": 10, "width": 40, "height": 5}]
        registry_path.write_text(json.dumps(payload), encoding="utf-8")
        findings, code = self.module.verify(self.output_dir, [], strict=False)
        self.assertEqual(code, 1)
        self.assertIn("erased-region-out-of-bounds", {item.code for item in findings})

    def test_verify_passes_for_registered_svg_reference(self) -> None:
        receipt = self.crop()
        svg = self.output_dir / "output.svg"
        svg.write_text(
            '<svg xmlns="http://www.w3.org/2000/svg" width="200" height="120" viewBox="0 0 200 120">\n'
            f'  <image x="20" y="20" width="60" height="40" href="{receipt["path"]}"/>\n'
            "</svg>\n",
            encoding="utf-8",
        )
        findings, code = self.module.verify(self.output_dir, [svg], strict=False)
        self.assertEqual(code, 0, [item for item in findings if item.level != "INFO"])

    def test_verify_flags_unregistered_and_missing_images(self) -> None:
        self.crop()
        stray = self.output_dir / "source_assets" / "images" / "hand-made.png"
        stray.write_bytes((self.output_dir / "source_assets" / "images" / "img-001.png").read_bytes())
        svg = self.output_dir / "output.svg"
        svg.write_text(
            '<svg xmlns="http://www.w3.org/2000/svg" width="200" height="120" viewBox="0 0 200 120">\n'
            '  <image x="0" y="0" width="10" height="10" href="source_assets/images/hand-made.png"/>\n'
            '  <image x="0" y="0" width="10" height="10" href="source_assets/images/gone.png"/>\n'
            "</svg>\n",
            encoding="utf-8",
        )
        findings, code = self.module.verify(self.output_dir, [svg], strict=False)
        codes = {item.code for item in findings}
        self.assertEqual(code, 1)
        self.assertIn("unregistered-image-asset", codes)
        self.assertIn("image-file-not-found", codes)

    def test_verify_flags_dimension_drift(self) -> None:
        self.crop()
        registry_path = self.output_dir / "source_image_assets.json"
        payload = json.loads(registry_path.read_text(encoding="utf-8"))
        payload["images"][0]["width"] = 999
        registry_path.write_text(json.dumps(payload), encoding="utf-8")
        findings, code = self.module.verify(self.output_dir, [], strict=False)
        self.assertEqual(code, 1)
        self.assertIn("asset-dimension-mismatch", {item.code for item in findings})

    def test_verify_warns_when_watermark_skip_entry_missing(self) -> None:
        self.crop()
        (self.output_dir / ".watermark-skip.json").unlink()
        findings, code = self.module.verify(self.output_dir, [], strict=False)
        self.assertEqual(code, 0)
        self.assertIn("watermark-skip-missing", {item.code for item in findings})
        _strict_findings, strict_code = self.module.verify(self.output_dir, [], strict=True)
        self.assertEqual(strict_code, 1)


if __name__ == "__main__":
    unittest.main()
