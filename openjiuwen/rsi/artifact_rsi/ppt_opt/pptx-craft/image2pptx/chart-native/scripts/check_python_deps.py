#!/usr/bin/env python3
"""Dependency self-check for the chart-native skill.

本技能只用 python-pptx（与 svg2pptx 同一依赖），因此按 svg2pptx 的解释器选择顺序探测即可：
兄弟目录 ``../svg2pptx/.venv`` → ``PPT_MASTER_PYTHON`` → 当前解释器 → python3.10-3.12。

Exits 0 when an interpreter with python-pptx is available; exits 1 with guidance.
"""
from __future__ import annotations

import logging
import os
import subprocess
import sys
from pathlib import Path

logger = logging.getLogger(__name__)

SKILL_ROOT = Path(__file__).resolve().parents[1]
SIBLING_VENV = SKILL_ROOT.parent / "svg2pptx" / ".venv" / "bin" / "python"
SIBLING_VENV_WIN = SKILL_ROOT.parent / "svg2pptx" / ".venv" / "Scripts" / "python.exe"


def interpreter_candidates() -> list[str]:
    local_venv = SIBLING_VENV if SIBLING_VENV.exists() else (SIBLING_VENV_WIN if SIBLING_VENV_WIN.exists() else None)
    candidates = [
        str(local_venv) if local_venv else "",
        os.environ.get("PPT_MASTER_PYTHON", ""),
        sys.executable,
        "python3.12",
        "python3.11",
        "python3.10",
    ]
    codex_runtimes = sorted(Path.home().glob(".cache/codex-runtimes/*/dependencies/python/bin/python3"), reverse=True)
    candidates.extend(str(path) for path in codex_runtimes)
    return [candidate for candidate in candidates if candidate]


def probe(candidate: str) -> tuple[bool, str]:
    try:
        version = subprocess.check_output(
            [candidate, "-c", "import sys; print(f'{sys.version_info[0]}.{sys.version_info[1]}')"],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
        major, minor = (int(part) for part in version.split("."))
        if (major, minor) < (3, 10):
            return False, f"python {version} (< 3.10)"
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
    failures: list[str] = []
    for candidate in interpreter_candidates():
        ok, detail = probe(candidate)
        if ok:
            logger.info("[OK] chart-native deps satisfied via %s: %s", candidate, detail)
            return 0
        failures.append(f"  {candidate}: {detail}")

    logger.error("[FAIL] 未找到 python >=3.10 且可 import pptx 的解释器")
    logger.error("\n%s", "\n".join(failures))
    logger.error("fix: 运行 image2pptx/svg2pptx/scripts/check_python_deps.py 按其指引修复；")
    logger.error("     或 pip install python-pptx，或设置 PPT_MASTER_PYTHON 指向已装 python-pptx 的解释器")
    return 1


if __name__ == "__main__":
    sys.exit(main())
