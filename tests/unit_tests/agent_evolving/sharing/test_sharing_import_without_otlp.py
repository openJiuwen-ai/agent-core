"""Regression: importing the sharing module must not require the optional OTLP exporter."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path


def test_sharing_import_without_otlp_exporter() -> None:
    repo = Path(__file__).resolve().parents[4]
    code = textwrap.dedent(
        """
        import sys

        class _BlockOtlpExporter:
            def find_spec(self, name, path=None, target=None):
                if name == "opentelemetry.exporter" or name.startswith("opentelemetry.exporter."):
                    raise ImportError(name)
                return None

        sys.meta_path.insert(0, _BlockOtlpExporter())
        import openjiuwen.agent_evolving.sharing  # noqa: F401
        """
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(repo) + os.pathsep + env.get("PYTHONPATH", "")
    got = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert got.returncode == 0, got.stderr
