"""Read-only step, turn and submission checks for Presentation RSI."""

from pathlib import Path

from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation import probes
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.coordinator import DEFAULT_PROBES, source_context
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.guards import issue_counts, validate_repair
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.models import StepInput, SubmissionInput, TurnInput
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.regression import (
    content_gate,
    new_content_findings,
    rendered_edit_matches,
)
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


def _pages(pages):
    ids = [page.slide_id for page in pages]
    if len(set(ids)) != len(ids):
        raise invalid("Page slide IDs must be unique")
    for page in pages:
        _readable(page.html_path)


def _report(request, level, identifier):
    directory = Path(request.output_dir).resolve()
    directory.mkdir(parents=True, exist_ok=False)
    write_json(directory / "request.json", request.model_dump())
    return {
        "schema_version": "1.0",
        "level": level,
        "evaluation_id": identifier,
        "status": "incomplete",
        "coverage_complete": False,
        "checks": [],
        "issues": [],
        "snapshots": [],
        "report_path": str(directory / "report.json"),
        "native_report_path": None,
    }


def _snapshot(page, frozen, report, role="candidate", use_cache=True):
    from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.snapshot import capture_page

    source = frozen.copy_page(page.html_path, f"{role}/slide_{page.slide_id:02d}.html")
    png = Path(report["report_path"]).parent / "snapshots" / role / f"slide_{page.slide_id:02d}.png"
    # Rewriting a local asset URI incorporates its hash into the HTML. An old
    # cache knows only the original HTML hash and cannot prove those assets match.
    resource_free = source.read_bytes() == Path(page.html_path).read_bytes()
    if use_cache and page.png_path and resource_free:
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
            "html_sha256": result["html_sha256"],
            "png_path": result["png"],
            "png_sha256": result["png_sha256"],
            "input_html_sha256": file_hash(page.html_path),
        }
    )
    return result


def _options(options):
    result = dict(options)
    allowed = {
        "routes",
        "execution",
        "content_model",
        "spatial_model",
        "api",
        "cache_enabled",
        "content_workers",
        "request_limit",
        "timeout",
        "python",
        "probes",
        "instruction_model",
        "open_issues",
        "turn_index",
    }
    if set(result) - allowed:
        raise invalid(f"Unknown options: {sorted(set(result) - allowed)}")
    result["model"] = result.pop("content_model", "gpt-5.5")
    result.setdefault("spatial_model", "gpt-5.5")
    result.setdefault("api", "openai")
    if result["api"] != "openai":
        raise invalid("Only openai compatible model transport is supported")
    workers = result.get("content_workers", 3)
    limit = result.get("request_limit", 4)
    timeout = result.get("timeout", 1800)
    if type(workers) is not int or not 1 <= workers <= 16:
        raise invalid("content_workers must be an integer in 1..16")
    if type(limit) is not int or limit < 1:
        raise invalid("request_limit must be a positive integer")
    if type(timeout) not in {int, float} or timeout <= 0:
        raise invalid("timeout must be positive")
    if "cache_enabled" in result and type(result["cache_enabled"]) is not bool:
        raise invalid("cache_enabled must be boolean")
    if "instruction_model" in result and (
        not isinstance(result["instruction_model"], str) or not result["instruction_model"].strip()
    ):
        raise invalid("instruction_model must be a nonempty model name")
    if "turn_index" in result and (type(result["turn_index"]) is not int or result["turn_index"] < 0):
        raise invalid("turn_index must be a nonnegative integer")
    if "open_issues" in result and not isinstance(result["open_issues"], list):
        raise invalid("open_issues must be a list")
    selected = result.get("probes") or DEFAULT_PROBES
    if (
        not isinstance(selected, (list, tuple))
        or len(set(selected)) != len(selected)
        or set(selected) - set(DEFAULT_PROBES)
    ):
        raise invalid("probes must contain unique known content probe IDs")
    probes.probe_config(result)
    return result


def _baseline(path):
    if path is None:
        return None
    report = read_json(_readable(path))
    if report.get("schema_version") != "2.0" or not isinstance(report.get("routes"), dict):
        raise invalid("baseline_report_path must refer to a native 2.0 report")
    if set(report["routes"]) != {"spatial", "content"}:
        raise invalid("Baseline must contain both native route records")
    return report


@public_boundary
def check_step(request: dict) -> dict:
    """Check one completed edit without calling a model or accepting a candidate."""
    parsed = StepInput.model_validate(request)
    _pages([parsed.before])
    _pages([parsed.candidate])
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
    report = _report(parsed, "step", parsed.step_id)
    report.update(metrics={}, required_turn_reviews=["visual"] + (["content"] if parsed.edit_kind != "layout" else []))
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


def _chain(request, report, steps, options):
    targets = set(request.target_slide_ids)
    required: set[str] = set()
    last: dict[int, str] = {}
    chain_valid = True
    for step in steps:
        if step.get("schema_version") != "1.0" or step.get("level") != "step":
            raise invalid("step_report_paths must contain layered step reports")
        if step.get("status") == "failed":
            add_check(report, "steps", "failed", "A step check failed", targets)
            return False
        if step.get("status") != "passed" or not step.get("coverage_complete"):
            chain_valid = False
        manifest_path = Path(step["report_path"]).parent / "input_integrity.json"
        if manifest_path.is_file():
            manifest = read_json(manifest_path)
            if any(file_hash(_readable(path)) != expected for path, expected in manifest.items()):
                chain_valid = False
        snapshots = {item["role"]: item for item in step.get("snapshots", [])}
        if not {"before", "candidate"} <= set(snapshots):
            chain_valid = False
            continue
        before, candidate = snapshots["before"], snapshots["candidate"]
        slide_id = candidate["slide_id"]
        if slide_id not in targets or before["slide_id"] != slide_id:
            chain_valid = False
        before_hash = before.get("input_html_sha256", before["html_sha256"])
        candidate_hash = candidate.get("input_html_sha256", candidate["html_sha256"])
        if slide_id in last and before_hash != last[slide_id]:
            chain_valid = False
        last[slide_id] = candidate_hash
        for snapshot in snapshots.values():
            if (
                file_hash(_readable(snapshot["html_path"])) != snapshot["html_sha256"]
                or file_hash(_readable(snapshot["png_path"])) != snapshot["png_sha256"]
            ):
                chain_valid = False
        requirements = step.get("required_turn_reviews")
        if not isinstance(requirements, list) or not requirements or set(requirements) - {"visual", "content"}:
            chain_valid = False
        else:
            required.update(requirements)
    pages = {page.slide_id: page for page in request.pages}
    if set(last) != targets or any(file_hash(pages[sid].html_path) != digest for sid, digest in last.items()):
        chain_valid = False
    add_check(
        report,
        "steps",
        "passed" if chain_valid else "incomplete",
        "Step chain, frozen evidence and final candidate hashes checked",
    )
    routes = set(options.get("routes", ["spatial", "content"]))
    covered = not ("visual" in required and "spatial" not in routes) and not (
        "content" in required and "content" not in routes
    )
    add_check(report, "required_turn_reviews", "passed" if covered else "incomplete", sorted(required))
    return chain_valid and covered


def _evaluate(request, report, options, reviewer, baseline):
    directory = Path(report["report_path"]).parent
    options["request_limit_dir"] = str(directory / "request_slots")
    frozen = FrozenInputs(directory / "frozen")
    instruction = None
    try:
        if "content" in options.get("routes", ["spatial", "content"]):
            options["source_run"] = str(frozen.freeze_source(request.source_run))
        snapshots = [
            _snapshot(page, frozen, report, use_cache=options.get("cache_enabled", True)) for page in request.pages
        ]
        from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.runtime import request_scope, request_slot

        def bounded_reviewer(snapshot):
            with request_scope(options["request_limit_dir"], options.get("request_limit", 4)):
                with request_slot():
                    return reviewer(snapshot)

        native = probes.evaluate_pages(
            snapshots, directory / "native", options, bounded_reviewer, options["spatial_model"], baseline
        )
        report["native_report_path"] = native["report_path"]
        if request.requirements is not None:
            from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.instruction.evaluator import evaluate_for_quality

            instruction = evaluate_for_quality(
                request.requirements,
                snapshots,
                directory,
                options,
                options.get("source_run") or request.source_run,
                getattr(request, "deck_slide_ids", None),
            )
        frozen.verify()
        probes.verify_snapshots(native["snapshots"])
        add_check(report, "integrity", "passed", "All evaluated page and source snapshots verified")
        for route in report["evaluated_routes"]:
            result = native["routes"][route]
            status = result["status"]
            if status == "passed" and not result["coverage_complete"]:
                status = "incomplete"
            add_check(
                report,
                route,
                status,
                {"report_path": native["report_path"], "coverage_complete": result["coverage_complete"]},
            )
        report["issues"] = list(native["issues"])
        if "spatial" in report["evaluated_routes"]:
            from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.guards import needs_spatial

            spatial_pages = native["routes"]["spatial"].get("pages", {})
            states = [spatial_pages.get(str(page.slide_id)) for page in request.pages]
            if any(not state or not state["review"].get("valid") for state in states):
                add_check(report, "spatial_gate", "incomplete", "Spatial or visual evidence is unavailable")
            else:
                pending = any(needs_spatial(state) for state in states)
                add_check(report, "spatial_gate", "failed" if pending else "passed", "Checked spatial repair blockers")
        if "content" in report["evaluated_routes"]:
            gates = [content_gate(native, page.slide_id) for page in request.pages]
            add_check(
                report,
                "content_gate",
                "passed"
                if all(gate[0] for gate in gates)
                else ("failed" if native["routes"]["content"]["status"] == "failed" else "incomplete"),
                [gate[1] for gate in gates],
            )
            if baseline:
                regression = new_content_findings(baseline, native)
                confirmed = any(
                    issue.get("observation_status") != "unconfirmed"
                    for issue in native["routes"]["content"].get("issues", [])
                )
                add_check(
                    report,
                    "content_regression",
                    "failed" if regression and confirmed else "incomplete" if regression else "passed",
                    "Compared content findings with native baseline",
                )
            else:
                add_check(
                    report, "content_regression", "not_applicable", "No baseline; no regression comparison performed"
                )
    except Exception as error:
        add_check(report, "evaluation", "error", f"{type(error).__name__}: {error}")
        for route in report["evaluated_routes"]:
            if route not in {item["check_id"] for item in report["checks"]}:
                add_check(report, route, "not_run", "Evaluation could not complete")
    quality = finish(report)
    if request.requirements is not None:
        from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.instruction.reporting import combine_reports

        if instruction is None:
            instruction = _instruction_not_run(request, directory, "Quality evaluation did not complete")
        return combine_reports(quality, instruction, directory)
    return quality


def _preflight(request, reviewer, options):
    _pages(request.pages)
    if request.requirements is not None:
        from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.schema.instruction import validate_requirements

        validate_requirements(request.requirements)
        # Validate scope metadata even when quality prerequisites would short-circuit.
        inventory = getattr(request, "deck_slide_ids", None)
        if inventory is not None and (not inventory or len(inventory) != len(set(inventory))):
            raise invalid("deck_slide_ids must be nonempty and unique")
        if request.source_run and inventory is not None:
            context = source_context(request.source_run, Path(__file__).parent)
            if set(inventory) != {slide["slide_id"] for slide in context["blueprint"]["slides"]}:
                raise invalid("deck_slide_ids must match source blueprint")
    routes = options.get("routes", ["spatial", "content"])
    if "spatial" in routes and not callable(reviewer):
        raise invalid("spatial checks require a reviewer(page_snapshot) callable")
    if "content" in routes:
        if not request.source_run:
            raise invalid("content checks require source_run")
        source_context(request.source_run, Path(__file__).parent)
    return _baseline(request.baseline_report_path)


def _instruction_not_run(request, directory, reason):
    from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.contracts import digest
    from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.instruction.evaluator import _unavailable
    from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.instruction.reporting import summarize

    path = Path(directory) / "instruction"
    path.mkdir(exist_ok=False)
    requirements = request.requirements
    report = {
        "schema_version": "1.0",
        "evaluation_id": "instruction-review",
        "requirements": [item.model_dump() for item in requirements],
        "requirements_sha256": digest([item.model_dump() for item in requirements]),
        "snapshots": [],
        "report_path": str((path / "instruction_report.json").resolve()),
        **summarize(requirements, [_unavailable(item, reason) for item in requirements]),
    }
    write_json(report["report_path"], report)
    return report


def _finish_prerequisite_failure(request, report):
    quality = finish(report)
    if request.requirements is None:
        return quality
    from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.instruction.reporting import combine_reports

    directory = Path(report["report_path"]).parent
    instruction = _instruction_not_run(
        request, directory, "Quality prerequisites did not pass; instructions were not evaluated"
    )
    return combine_reports(quality, instruction, directory)


@public_boundary
def check_turn(request: dict, reviewer=None) -> dict:
    """Check a candidate and its step chain, without choosing current or best."""
    parsed = TurnInput.model_validate(request)
    options = _options(parsed.options)
    baseline = _preflight(parsed, reviewer, options)
    if len(set(parsed.target_slide_ids)) != len(parsed.target_slide_ids):
        raise invalid("target_slide_ids must be unique")
    if not set(parsed.target_slide_ids) <= {page.slide_id for page in parsed.pages}:
        raise invalid("pages must contain every target slide")
    steps = [read_json(_readable(path)) for path in parsed.step_report_paths]
    report = _report(parsed, "turn", parsed.turn_id)
    report.update(
        target_slide_ids=parsed.target_slide_ids,
        evaluated_slide_ids=[page.slide_id for page in parsed.pages],
        evaluated_routes=options.get("routes", ["spatial", "content"]),
    )
    try:
        proceed = _chain(parsed, report, steps, options)
    except Exception as error:
        add_check(report, "steps", "incomplete", str(error))
        proceed = False
    if not proceed:
        for route in report["evaluated_routes"]:
            add_check(report, route, "not_run", "Step prerequisites did not pass")
        return _finish_prerequisite_failure(parsed, report)
    return _evaluate(parsed, report, options, reviewer, baseline)


@public_boundary
def check_submission(request: dict, reviewer) -> dict:
    """Recheck the final full deck using both routes and all content probes."""
    parsed = SubmissionInput.model_validate(request)
    if set(parsed.options) & {"routes", "probes", "mode"}:
        raise invalid("submission does not allow routes/probes/mode overrides")
    options = _options(parsed.options)
    options.update(routes=["spatial", "content"], probes=list(DEFAULT_PROBES))
    baseline = _preflight(parsed, reviewer, options)
    context = source_context(parsed.source_run, Path(__file__).parent)
    expected = [slide["slide_id"] for slide in context["blueprint"]["slides"]]
    if not expected or len(expected) != len(set(expected)):
        raise invalid("blueprint must contain nonempty unique slide IDs")
    report = _report(parsed, "submission", parsed.submission_id)
    report.update(evaluated_slide_ids=[page.slide_id for page in parsed.pages], evaluated_routes=options["routes"])
    complete = set(expected) == {page.slide_id for page in parsed.pages}
    add_check(
        report,
        "page_scope",
        "passed" if complete else "incomplete",
        {"expected": expected, "provided": report["evaluated_slide_ids"]},
    )
    if not complete:
        for route in options["routes"]:
            add_check(report, route, "not_run", "Final pages must exactly match blueprint")
        return _finish_prerequisite_failure(parsed, report)
    return _evaluate(parsed, report, options, reviewer, baseline)
