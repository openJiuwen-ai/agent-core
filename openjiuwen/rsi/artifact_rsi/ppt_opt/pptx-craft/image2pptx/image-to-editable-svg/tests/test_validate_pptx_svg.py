from __future__ import annotations

import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path


SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "validate_pptx_svg.py"


def load_validator():
    spec = importlib.util.spec_from_file_location("validate_pptx_svg", SCRIPT_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load {SCRIPT_PATH}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def sample_svg(element: str) -> str:
    return f'''<svg xmlns="http://www.w3.org/2000/svg" width="320" height="180" viewBox="0 0 320 180">
  <defs>
    <marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="3" markerHeight="3" orient="auto">
      <path d="M 0 0 L 10 5 L 0 10 Z" fill="#1769C2"/>
    </marker>
  </defs>
  {element}
</svg>'''


class ConnectorValidationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.validator = load_validator()

    def validate(self, element: str):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "source.svg"
            path.write_text(sample_svg(element), encoding="utf-8")
            return self.validator.validate(path)

    def test_valid_explicit_elbow_passes(self) -> None:
        findings = self.validate(
            '<polyline points="20,20 20,80 220,80 220,140" fill="none" '
            'stroke="#1769C2" marker-end="url(#arrow)" data-pptx-connector="elbow"/>'
        )
        self.assertFalse([item for item in findings if item.level in {"ERROR", "WARNING"}])

    def test_diagonal_elbow_fails(self) -> None:
        findings = self.validate(
            '<polyline points="20,20 80,80 220,80" fill="none" '
            'stroke="#1769C2" marker-end="url(#arrow)" data-pptx-connector="elbow"/>'
        )
        self.assertIn("diagonal-elbow-segment", {item.code for item in findings})

    def test_connector_metadata_on_line_fails(self) -> None:
        findings = self.validate(
            '<line x1="20" y1="20" x2="220" y2="20" stroke="#1769C2" '
            'marker-end="url(#arrow)" data-pptx-connector="elbow"/>'
        )
        self.assertIn("connector-must-be-polyline", {item.code for item in findings})

    def test_transformed_elbow_fails(self) -> None:
        findings = self.validate(
            '<polyline points="20,20 20,80 220,80" fill="none" stroke="#1769C2" '
            'marker-end="url(#arrow)" data-pptx-connector="elbow" transform="translate(5 5)"/>'
        )
        self.assertIn("transformed-elbow-connector", {item.code for item in findings})


if __name__ == "__main__":
    unittest.main()
