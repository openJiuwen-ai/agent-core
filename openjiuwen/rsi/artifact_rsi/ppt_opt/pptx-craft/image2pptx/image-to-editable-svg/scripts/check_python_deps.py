#!/usr/bin/env python3
"""Dependency self-check for the image-to-editable-svg skill.

The validator (scripts/validate_pptx_svg.py) is pure Python stdlib, so the only
requirement is a working python3 interpreter. Exits 0 when the environment is
usable; exits 1 with actionable guidance otherwise.

Usage:
    python3 scripts/check_python_deps.py
"""
from __future__ import annotations

import logging
import sys
from pathlib import Path

logger = logging.getLogger(__name__)

SKILL_ROOT = Path(__file__).resolve().parents[1]
VALIDATOR = SKILL_ROOT / "scripts" / "validate_pptx_svg.py"


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    version = f"{sys.version_info[0]}.{sys.version_info[1]}.{sys.version_info[2]}"
    if sys.version_info < (3, 9):
        logger.error("[FAIL] python >=3.9 required, found %s", version)
        return 1

    if not VALIDATOR.is_file():
        logger.error("[FAIL] validator missing: %s", VALIDATOR)
        return 1

    import xml.etree.ElementTree as ET  # noqa: F401  (stdlib sanity)

    # Compile (not execute) the validator to catch syntax/version drift cheaply.
    compile(VALIDATOR.read_text(encoding="utf-8"), str(VALIDATOR), "exec")
    logger.info("[OK] image-to-editable-svg deps satisfied (python %s, stdlib only)", version)
    return 0


if __name__ == "__main__":
    sys.exit(main())
