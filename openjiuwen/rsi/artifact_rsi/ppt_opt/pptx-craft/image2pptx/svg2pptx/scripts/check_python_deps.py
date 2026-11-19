#!/usr/bin/env python3
"""Dependency self-check for the svg2pptx skill.

Verifies that a Python >=3.10 interpreter with python-pptx importable is
available, mirroring the interpreter selection performed by
scripts/svg_to_editable_pptx.py (PPT_MASTER_PYTHON env, sys.executable,
python3.10-3.12 on PATH, codex runtimes cache).

Exits 0 when the environment is usable; exits 1 with actionable guidance.

Usage:
    python3 scripts/check_python_deps.py
"""
from __future__ import annotations

import logging
import os
import subprocess
import sys
from pathlib import Path

logger = logging.getLogger(__name__)

MIN_MAJOR = 3
MIN_MINOR = 10
SKILL_ROOT = Path(__file__).resolve().parents[1]
VENDOR_MARKER = SKILL_ROOT / "vendor" / "ppt_master_native" / "svg_to_pptx" / "pptx_builder.py"


def interpreter_candidates() -> list[str]:
    # Skill-local venv first (dev bootstrap: python3.12 -m venv .venv && .venv/bin/pip install python-pptx);
    # packaged environments preinstall python-pptx in the bundled interpreter instead.
    local_venv = SKILL_ROOT / ".venv" / "bin" / "python"
    candidates = [
        str(local_venv) if local_venv.exists() else "",
        os.environ.get("PPT_MASTER_PYTHON", ""),
        sys.executable,
        "python3.12",
        "python3.11",
        "python3.10",
    ]
    codex_runtimes = sorted(
        Path.home().glob(".cache/codex-runtimes/*/dependencies/python/bin/python3"),
        reverse=True,
    )
    candidates.extend(str(path) for path in codex_runtimes)
    return [candidate for candidate in candidates if candidate]


def probe(candidate: str) -> tuple[bool, str]:
    """Return (ok, detail) for one interpreter candidate."""
    try:
        version = subprocess.check_output(
            [candidate, "-c", "import sys; print(f'{sys.version_info[0]}.{sys.version_info[1]}')"],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
        major, minor = (int(part) for part in version.split("."))
        if (major, minor) < (MIN_MAJOR, MIN_MINOR):
            return False, f"python {version} (< {MIN_MAJOR}.{MIN_MINOR})"
        pptx = subprocess.check_output(
            [candidate, "-c", "import pptx; print(pptx.__version__)"],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
        return True, f"python {version} + python-pptx {pptx}"
    except subprocess.CalledProcessError:
        return False, "python-pptx not importable"
    except (OSError, ValueError):
        return False, "not usable"


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    # Python <3.10 (typically the macOS system python3) re-execs exactly like the
    # converter does; >=3.10 still needs python-pptx importable.
    if not VENDOR_MARKER.is_file():
        logger.error("[FAIL] vendored converter missing: %s", VENDOR_MARKER)
        logger.error("       restore svg2pptx/vendor/ppt_master_native or run sync_ppt_master_vendor.py")
        return 1

    failures: list[str] = []
    for candidate in interpreter_candidates():
        ok, detail = probe(candidate)
        if ok:
            logger.info("[OK] svg2pptx deps satisfied via %s: %s", candidate, detail)
            return 0
        failures.append(f"  {candidate}: {detail}")

    logger.error("[FAIL] no interpreter with python >=3.10 and python-pptx was found")
    logger.error("\n%s", "\n".join(failures))
    logger.error("fix: pip3.10+/uv pip install python-pptx, or set PPT_MASTER_PYTHON to a")
    logger.error("     python >=3.10 that has python-pptx installed")
    return 1


if __name__ == "__main__":
    sys.exit(main())
