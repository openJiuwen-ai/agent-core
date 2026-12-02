"""Read-only edit step checks for Presentation RSI."""

from pathlib import Path

from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.guards import issue_counts, validate_repair
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.models import StepInput
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.regression import rendered_edit_matches
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.reporting import (
    add_check,
    finish,
    invalid,
    public_boundary,
    read_json,
    write_json,
)
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.snapshot import file_hash, load_snapshot
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.source_context import FrozenInputs
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.typography import typography_audit


def _readable(path):
    path = Path(path).resolve()
    if not path.is_file():
        raise invalid(f"Request file is unavailable: {path}")
    with path.open("rb") as stream:
        stream.read(1)
    return path


def _report(request):
    directory = Path(request.output_dir).resolve()
    directory.mkdir(parents=True, exist_ok=False)
    write_json(directory / "request.json", request.model_dump())
    return {
        "schema_version": "1.0",
        "level": "step",
        "evaluation_id": request.step_id,
        "status": "incomplete",
        "coverage_complete": False,
        "checks": [],
        "issues": [],
        "snapshots": [],
        "report_path": str(directory / "report.json"),
        "native_report_path": None,
    }


def _snapshot(page, frozen, report, role="candidate"):
    from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.snapshot import capture_page

    source = frozen.copy_page(page.html_path, f"{role}/slide_{page.slide_id:02d}.html")
    png = Path(report["report_path"]).parent / "snapshots" / role / f"slide_{page.slide_id:02d}.png"
    # Rewriting a local asset URI incorporates its hash into the HTML. An old
    # cache knows only the original HTML hash and cannot prove those assets match.
    resource_free = source.read_bytes() == Path(page.html_path).read_bytes()
    if page.png_path and resource_free:
        # Validate cached pixels against the original HTML, not the rewritten resource URIs.
        cached = load_snapshot(page.html_path, page.png_path, fallback_png=png)
        import shutil

        png.parent.mkdir(parents=True, exist_ok=True)
        if Path(cached["png"]).resolve() != png.resolve():
            shutil.copyfile(cached["png"], png)
        snapshot = {**cached, "source": str(source), "png": str(png), "html_sha256": file_hash(source)}
        write_json(png.with_suffix(".state.json"), snapshot)
    else:
        snapshot = capture_page(source, png)
    frozen.hashes[Path(snapshot["png"])] = snapshot["png_sha256"]
    result = {**snapshot, "slide_id": page.slide_id}
    report["snapshots"].append(
        {
            "role": role,
            "slide_id": page.slide_id,
            "html_path": str(source),
            "html_sha256": result.get("html_sha256"),
            "png_path": result.get("png"),
            "png_sha256": result.get("png_sha256"),
            "input_html_sha256": file_hash(page.html_path),
        }
    )
    return result


@public_boundary
def check_step(request: dict) -> dict:
    """Check one completed edit without calling a model or accepting a candidate."""
    parsed = StepInput.model_validate(request)
    _readable(parsed.before.html_path)
    _readable(parsed.candidate.html_path)
    if parsed.before.slide_id != parsed.candidate.slide_id:
        raise invalid("before and candidate must identify the same slide")
    base = _readable(parsed.semantic_base_html_path)
    contract = None
    if parsed.edit_kind == "layout":
        if parsed.edit_contract_path is not None:
            raise invalid("layout must not supply a content edit contract")
        if file_hash(base) != file_hash(parsed.before.html_path):
            raise invalid("layout semantic baseline must match before HTML")
    else:
        if not parsed.edit_contract_path:
            raise invalid("content/joint edits require an authorized edit contract")
        contract = read_json(_readable(parsed.edit_contract_path))
        for key in ("removed_tokens", "added_tokens"):
            if not isinstance(contract.get(key), dict) or any(
                not isinstance(token, str) or type(count) is not int or count < 0
                for token, count in contract[key].items()
            ):
                raise invalid("Edit contracts require nonnegative token-count mappings")
    report = _report(parsed)
    report["metrics"] = {}
    frozen = FrozenInputs(Path(parsed.output_dir).resolve() / "frozen")
    ids = [parsed.before.slide_id]
    expected = [
        "semantic_guard",
        "render",
        "typography",
        "issue_regressions",
        "rendered_edit",
        "visual_change",
        "integrity",
    ]
    try:
        frozen_base = frozen.copy_page(base, "semantic_base.html")
        frozen_candidate = frozen.copy_page(parsed.candidate.html_path, "candidate/slide.html")
        if parsed.edit_contract_path:
            frozen.copy_page(parsed.edit_contract_path, "edit_contract.json")
        guard = validate_repair(frozen_base.read_text(encoding="utf-8"), frozen_candidate.read_text(encoding="utf-8"))
        add_check(report, "semantic_guard", "passed" if guard.accepted else "failed", list(guard.reasons), ids)
        before = _snapshot(parsed.before, frozen, report, "before")
        candidate = _snapshot(parsed.candidate, frozen, report)
        add_check(report, "render", "passed", "Both page snapshots rendered")
        audit = typography_audit(before["validity"], candidate["validity"])
        add_check(report, "typography", "failed" if audit.get("violations") else "passed", audit, ids)
        from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.visual import issue_regressions, visual_change_audit

        regressions = issue_regressions(before["validity"], candidate["validity"])
        add_check(report, "issue_regressions", "failed" if regressions else "passed", regressions, ids)
        matches = rendered_edit_matches(before, candidate, contract) if contract else True
        if contract:
            base_snapshot = _snapshot(
                parsed.before.model_copy(update={"html_path": str(base), "png_path": None}),
                frozen,
                report,
                "semantic_base",
            )
            # A contract must authorize exactly the baseline used for semantic guarding.
            matches = matches and rendered_edit_matches(before, base_snapshot, contract)
        add_check(
            report,
            "rendered_edit",
            "passed" if matches else "failed",
            "Rendered text matches authorized edits" if matches else "Rendered text differs from contract",
            ids,
        )
        report["metrics"] = {
            "before_issue_counts": issue_counts(before["validity"]),
            "candidate_issue_counts": issue_counts(candidate["validity"]),
            **visual_change_audit(Path(before["png"]), Path(candidate["png"])),
        }
        add_check(report, "visual_change", "passed", report["metrics"])
        frozen.verify()
        write_json(
            Path(report["report_path"]).parent / "input_integrity.json",
            {str(path.resolve()): digest for path, digest in frozen.hashes.items()},
        )
        add_check(report, "integrity", "passed", "Frozen and original inputs are unchanged")
    except Exception as error:
        done = {item["check_id"] for item in report["checks"]}
        next_check = next((name for name in expected if name not in done), "integrity")
        add_check(report, next_check, "error", f"{type(error).__name__}: {error}")
    for name in expected:
        if name not in {item["check_id"] for item in report["checks"]}:
            add_check(report, name, "not_run", "A preceding check could not complete")
    return finish(report)
