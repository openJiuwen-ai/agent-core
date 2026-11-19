#!/usr/bin/env python3
"""Vendor the PPT Master native SVG→DrawingML converter into this skill.

This is a maintenance tool, not a runtime dependency. Re-run it when the upstream
PPT Master implementation is updated, review the diff, then re-run validation.
"""

from __future__ import annotations

import argparse
import logging
import shutil
import subprocess
from pathlib import Path

logger = logging.getLogger(__name__)


PACKAGE_FILES = [
    "__init__.py", "animation_config.py", "drawingml_context.py", "drawingml_converter.py",
    "drawingml_elements.py", "drawingml_paths.py", "drawingml_styles.py", "drawingml_utils.py",
    "pptx_builder.py", "pptx_cli.py", "pptx_dimensions.py", "pptx_discovery.py", "pptx_media.py",
    "pptx_narration.py", "pptx_notes.py", "pptx_slide_xml.py", "tspan_flattener.py", "use_expander.py",
]
ROOT_FILES = ["pptx_animations.py", "config.py", "project_utils.py"]
EXTRA_FILES = [
    ("svg_finalize/__init__.py", "svg_finalize/__init__.py"),
    ("svg_finalize/flatten_tspan.py", "svg_finalize/flatten_tspan.py"),
]
LOCAL_DIVERGENCES = """## Local divergences to preserve or re-evaluate after refresh

- `svg_to_pptx/drawingml_elements.py`: single-line and merged-paragraph
  text-frame widths use a `1.25` safety factor instead of upstream's narrower
  estimates. This prevents mixed Chinese/Latin labels from wrapping in
  PowerPoint-compatible viewers that ignore or inconsistently honor DrawingML
  `wrap="none"`.
- `svg_to_pptx/drawingml_elements.py`: merged paragraphs marked with
  `data-paragraph-wrap="none"` keep their authored hard line breaks instead of
  being reflowed by PowerPoint.
"""


def git_revision(repository: Path) -> str:
    git_path = shutil.which("git")
    if git_path is None:
        return "unknown"
    try:
        return subprocess.check_output(
            [git_path, "-C", str(repository), "rev-parse", "HEAD"], text=True, stderr=subprocess.DEVNULL,
        ).strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def copy_python_file(source: Path, destination: Path, revision: str) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    upstream_line = f"# Upstream: {source.as_posix()}"
    if len(upstream_line) > 120:
        # Keep provenance truthful while respecting the 120-column limit:
        # break the path right after the repository root component.
        head, sep, tail = source.as_posix().partition("/skills/")
        upstream_line = f"# Upstream: {head}\n#     {sep}{tail}" if sep else f"{upstream_line[:117]}..."
    provenance = (
        "# VENDORED FROM PPT MASTER — do not edit without recording the divergence.\n"
        f"{upstream_line}\n"
        f"# Upstream revision at sync: {revision}\n"
        "# Refresh with: python3 scripts/sync_ppt_master_vendor.py --source /path/to/ppt-master\n\n"
    )
    destination.write_text(provenance + source.read_text(encoding="utf-8"), encoding="utf-8")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path, help="Root of the PPT Master repository")
    args = parser.parse_args()

    upstream = args.source.expanduser().resolve()
    scripts = upstream / "skills/ppt-master/scripts"
    package = scripts / "svg_to_pptx"
    if not package.is_dir() or not (upstream / "LICENSE").is_file():
        raise SystemExit("--source must be a PPT Master repository containing skills/ppt-master/scripts/svg_to_pptx")

    vendor = Path(__file__).resolve().parents[1] / "vendor/ppt_master_native"
    if vendor.exists():
        shutil.rmtree(vendor)
    vendor.mkdir(parents=True)
    revision = git_revision(upstream)

    for name in PACKAGE_FILES:
        copy_python_file(package / name, vendor / "svg_to_pptx" / name, revision)
    for name in ROOT_FILES:
        copy_python_file(scripts / name, vendor / name, revision)
    for source_rel, destination_rel in EXTRA_FILES:
        copy_python_file(scripts / source_rel, vendor / destination_rel, revision)
    shutil.copy2(upstream / "LICENSE", vendor / "LICENSE")
    (vendor / "UPSTREAM.md").write_text(
        "# Upstream provenance\n\n"
        "This directory contains a vendored copy of PPT Master's native SVG-to-DrawingML converter. "
        "It is used at runtime by `svg2pptx` and does not require an external `ppt-master` checkout.\n\n"
        f"- Repository: `{upstream}`\n"
        f"- Revision at sync: `{revision}`\n"
        "- License: MIT; see `LICENSE`.\n"
        "- Refresh: `python3 scripts/sync_ppt_master_vendor.py --source /path/to/ppt-master`\n"
        "- After refresh: review the vendored diff, run "
        "`python3 -m unittest discover -s tests -v` from the skill directory, and run "
        "the skill-creator `quick_validate.py` check documented in `SKILL.md`.\n\n"
        + LOCAL_DIVERGENCES,
        encoding="utf-8",
    )
    logger.info("[OK] Vendored PPT Master native converter at %s", vendor)
    logger.info("[OK] Upstream revision: %s", revision)


if __name__ == "__main__":
    main()
