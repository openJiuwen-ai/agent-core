"""Collect spatial findings from the HTML attached to one PPTX version."""

from pathlib import Path

from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.probes import spatial_route
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.snapshot import capture_page
from openjiuwen.rsi.artifact_rsi.ppt_opt.html_pages import page_files, pages_directory


def capture_artifact(pptx: Path, directory: Path, slide_count: int) -> tuple[list, dict]:
    root = pages_directory(pptx)
    files = page_files(root)
    errors = {}
    snapshots = []
    for number in range(1, slide_count + 1):
        if number not in files:
            errors[str(number)] = "缺少当前版本的逐页 HTML"
            continue
        try:
            snapshot = capture_page(files[number], directory / f"slide_{number:02d}.png", pages_root=root)
        except Exception as exc:
            errors[str(number)] = f"{type(exc).__name__}: {exc}"
        else:
            snapshots.append({**snapshot, "slide_id": number})
    for number in sorted(set(files) - set(range(1, slide_count + 1))):
        errors[str(number)] = "HTML 没有对应的 PPTX 页面"

    return snapshots, errors


def review_artifact_visual(
    pptx: Path, directory: Path, slide_count: int, *, captured=None, baseline=None,
) -> dict:
    snapshots, errors = captured if captured is not None else capture_artifact(pptx, directory, slide_count)
    result = spatial_route(snapshots, baseline)
    return {
        "coverage_complete": not errors and len(snapshots) == slide_count and result["coverage_complete"],
        "errors": errors,
        "issues": result["issues"],
        "pages": result["pages"],
    }
