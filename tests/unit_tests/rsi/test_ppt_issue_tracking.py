"""Regression coverage for tracked PPT issues and candidate selection."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from openjiuwen.rsi.artifact_rsi.ppt_opt import evaluation, flow
from openjiuwen.rsi.artifact_rsi.ppt_opt.budget import Budget
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation import artifact_visual
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.issue_tracking import (
    TRACKING_VERSION, compare_regressions, merge_issues, verify_open,
)
from openjiuwen.rsi.artifact_rsi.ppt_opt.schema.brief import PptTaskSpec
from openjiuwen.rsi.artifact_rsi.ppt_opt.schema.report import EvaluationReport, Issue, RegressionCheck
from openjiuwen.rsi.artifact_rsi.ppt_opt.flow.issue_list import update_issue_list
from openjiuwen.rsi.artifact_rsi.ppt_opt.flow.state import write_json
from tests.unit_tests.rsi.ppt_grade_fixture import GradeJudge, fixed_records


def _issue(label, description=None):
    raw = {
        "probe_id": "D04", "issue_type": "unsupported_claim", "affected_slides": [1], "severity": "major",
        "evidence": {"object_refs": [label], "description": description or label},
    }
    return flow._quality_issue(raw, 1)


def _report(name, issues=(), **kw):
    return EvaluationReport(
        artifact_id=name, evaluation_id=f"eval-{name}", issues=list(issues), tracking_version=TRACKING_VERSION,
        overall={"instruction_following": 100, "presentation_quality": 60, "total_score": 72}, **kw,
    )


def _artifact(number):
    return {"artifact_id": f"ppt-v{number}", "version": f"V{number}", "file_uri": f"artifact://ppt-v{number}"}


def test_issue_lifecycle_preserves_ids_and_requires_positive_evidence():
    original = merge_issues([], [_issue("A"), _issue("B")], {}, "r1")
    aid, bid = [item.issue_id for item in original]
    current = merge_issues(original, [_issue("B", "Reworded same issue"), _issue("C")],
                           {aid: ("resolved", "Current object is corrected")}, "r2")
    assert [(i.status, i.change) for i in current] == [("resolved", "resolved"), ("open", "continued"), ("open", "new")]
    assert current[0].issue_id == aid and current[0].resolved_in == "r2"
    assert current[1].issue_id == bid

    following = merge_issues(current, [], {}, "r3")
    assert [i.status for i in following] == ["resolved", "open", "open"]
    reopened = merge_issues(following, [_issue("A")], {}, "r4")
    assert reopened[0].issue_id == aid and reopened[0].status == "open" and reopened[0].change == "reopened"
    check, slides = compare_regressions(_report("old", following), _report("new", reopened), {}, {})
    assert not check.passed and slides == [1]



def test_cross_slide_check_does_not_allow_single_page_rollback():
    issue = _issue("cross-slide")
    probes = [{"probe_id": "D04", "scope_slide_ids": [1, 2], "requires_vision": True}]
    flow._add_verification_context([issue], probes)
    current = merge_issues([], [issue], {}, "r2")
    check, slides = compare_regressions(_report("old"), _report("new", current), {}, {})
    assert not check.passed and slides == []


def test_missing_accepted_report_does_not_restart_issue_tracking(tmp_path):
    task = {"accepted_artifact": _artifact(0), "accepted_report_path": "missing.json"}
    with pytest.raises(ValueError, match="评估基线"):
        flow._accepted_report(tmp_path, task, tmp_path / "rounds" / "2", "ppt-v1")

def test_deterministic_verification_requires_metric_and_scope():
    issue = Issue(issue_id="a", category="spatial.overflow", severity="high", affected_slides=[1], description="overflow")
    inputs = [(1, "Text")]
    snapshots = [{"slide_id": 1, "validity": {"overflow_count": 0}}]
    assert verify_open([issue], inputs, snapshots, "", "model")["a"][0] == "resolved"
    assert verify_open([issue], inputs, [], "", "model")["a"][0] == "uncertain"


@pytest.mark.asyncio
@pytest.mark.parametrize("omit_probe", [None, "PPT04"])
async def test_probe_triage_closes_a_rechecked_issue(tmp_path, monkeypatch, omit_probe):
    content, visual, blueprint = [tmp_path / name for name in ("content.json", "visual.json", "outline.json")]
    write_json(content, {"probes": [], "model": "model", "endpoint_hash": flow.digest("https://example.invalid")})
    write_json(visual, {"pages": {}, "model": "model", "endpoint_hash": flow.digest("https://example.invalid")})
    write_json(blueprint, {"slides": [{"slide_id": 1, "primary_proposition": "Stable"}]})
    original = merge_issues([], [_issue("A")], {}, "r1")
    baseline = _report("ppt-v0", original, native_reports={
        "content": str(content), "visual": str(visual), "blueprint": str(blueprint),
    })
    monkeypatch.setenv("OPENAI_BASE_URL", "https://example.invalid")
    monkeypatch.setattr(flow, "_slide_texts", lambda pptx: [(1, "Changed title")])
    png = tmp_path / "slide.png"
    png.write_bytes(b"mock render")
    monkeypatch.setattr(artifact_visual, "capture_artifact", lambda *args: ([{"slide_id": 1, "png": str(png)}], {}))
    GradeJudge(monkeypatch, omit=omit_probe)

    def discover(source, output, options, **kwargs):
        assert kwargs["baseline"]["probes"] == []
        assert "Stable" in (source / "blueprint.json").read_text(encoding="utf-8")
        assert options["turn_index"] == 1
        assert options["open_issues"][0]["issue_id"] == original[0].issue_id
        assert options["open_issues"][0]["source_probe"] == "D04"
        return {
            "status": "passed", "probes": fixed_records(slides=[1]),
            "issue_triage": [{"issue_id": original[0].issue_id, "verdict": "resolved", "evidence": "探针复核已消失"}],
        }

    def vision(*args, **kwargs):
        assert kwargs["baseline"]["pages"] == {}
        return {"coverage_complete": True, "issues": [], "pages": {}}

    monkeypatch.setattr(evaluation, "review_run", discover)
    monkeypatch.setattr(artifact_visual, "review_artifact_visual", vision)
    monkeypatch.setattr(flow, "requirements_from_brief", lambda brief: [])
    report = await flow._evaluate(
        Path("deck.pptx"), PptTaskSpec(topic="Topic"), "Topic", tmp_path / "current", "ppt-v1", "r2", "model", baseline=baseline,
    )
    assert report.issues[0].issue_id == original[0].issue_id
    assert report.visual_coverage_complete and report.score_is_measured
    if omit_probe:
        assert report.total_score == 100
        assert not report.coverage_complete and not report.ready_for_delivery
    assert report.issues[0].status == "resolved"
    if not omit_probe:
        assert report.ready_for_delivery


@pytest.mark.asyncio
async def test_incomplete_round_still_closes_a_resolved_issue(tmp_path, monkeypatch):
    content, visual, blueprint = [tmp_path / name for name in ("content.json", "visual.json", "outline.json")]
    write_json(content, {"probes": [], "model": "model", "endpoint_hash": flow.digest("https://example.invalid")})
    write_json(visual, {"pages": {}, "model": "model", "endpoint_hash": flow.digest("https://example.invalid")})
    write_json(blueprint, {"slides": [{"slide_id": 1, "primary_proposition": "Stable"}]})
    original = merge_issues([], [_issue("A")], {}, "r1")
    baseline = _report("ppt-v0", original, native_reports={
        "content": str(content), "visual": str(visual), "blueprint": str(blueprint),
    })
    monkeypatch.setenv("OPENAI_BASE_URL", "https://example.invalid")
    monkeypatch.setattr(flow, "_slide_texts", lambda pptx: [(1, "Changed title")])
    png = tmp_path / "slide.png"
    png.write_bytes(b"mock render")
    monkeypatch.setattr(artifact_visual, "capture_artifact", lambda *args: ([{"slide_id": 1, "png": str(png)}], {}))
    GradeJudge(monkeypatch)
    monkeypatch.setattr(evaluation, "review_run", lambda *args, **kwargs: {
        "status": "incomplete", "coverage_complete": False, "probes": fixed_records(slides=[1]),
        "issue_triage": [{"issue_id": original[0].issue_id, "verdict": "resolved", "evidence": "探针复核已消失"}],
    })
    monkeypatch.setattr(artifact_visual, "review_artifact_visual", lambda *args, **kwargs: {
        "coverage_complete": False, "issues": [], "pages": {},
    })
    monkeypatch.setattr(flow, "requirements_from_brief", lambda brief: [])
    report = await flow._evaluate(
        Path("deck.pptx"), PptTaskSpec(topic="Topic"), "Topic", tmp_path / "current", "ppt-v1", "r2", "model", baseline=baseline,
    )
    assert report.issues[0].status == "resolved"
    assert not report.coverage_complete and not report.ready_for_delivery


@pytest.mark.asyncio
async def test_incomplete_coverage_keeps_the_candidate(tmp_path, monkeypatch):
    accepted = _artifact(0)
    candidate = _artifact(1)
    original = merge_issues([], [_issue("A")], {}, "r1")
    closed = merge_issues(original, [], {original[0].issue_id: ("resolved", "Evidence")}, "r2")
    baseline_path = tmp_path / "rounds/1/evaluation_report.json"
    write_json(baseline_path, _report(accepted["artifact_id"], original).model_dump())
    task = {
        "accepted_artifact": accepted, "current_artifact": candidate,
        "accepted_report_path": str(baseline_path.relative_to(tmp_path)),
        "status": "EVALUATE", "pending_target_slides": [1], "current_iteration": 1, "requirement": "Req",
    }

    async def assess(root, task, settings, budget, stage, key, callback, *args):
        return _report(args[4], closed, coverage_complete=False, score_is_measured=False)

    monkeypatch.setattr(flow, "_call", assess)
    budget = Budget(tmp_path / "budget")
    budget.initialize(None, 60)
    selected, report = await flow._tracked_round(
        tmp_path, task, None, None, budget, None, "model", tmp_path / "rounds/2", candidate,
    )
    assert selected == candidate
    assert report.artifact_id == "ppt-v1" and report.issues[0].status == "resolved"


@pytest.mark.asyncio
@pytest.mark.parametrize("repair", [True, False])
async def test_candidate_does_not_close_official_issue_before_acceptance(tmp_path, monkeypatch, repair):
    accepted = _artifact(0)
    candidate = _artifact(1)
    restored = _artifact(2)
    original = merge_issues([], [_issue("A")], {}, "r1")
    closed = merge_issues(original, [], {original[0].issue_id: ("resolved", "Evidence")}, "r2")
    fresh = merge_issues(original, [], {}, "r2")
    baseline_path = tmp_path / "rounds/1/evaluation_report.json"
    write_json(baseline_path, _report(accepted["artifact_id"], original).model_dump())
    task = {"accepted_artifact": accepted, "current_artifact": candidate, "accepted_report_path": str(baseline_path.relative_to(tmp_path)),
            "status": "EVALUATE", "pending_target_slides": [1, 2], "current_iteration": 1, "requirement": "Req"}
    evaluations, restores = [], []

    async def assess(root, task, settings, budget, stage, key, callback, *args):
        artifact = args[4]
        evaluations.append(artifact)
        if artifact == candidate["artifact_id"]:
            return _report(artifact, closed, regression_check=RegressionCheck(passed=False, regressions=["New issue"]), regression_slides=[1])
        return _report(artifact, fresh)

    async def restore(root, budget, round_number, trial, old, pages):
        restores.append(pages)
        return restored if repair else None

    monkeypatch.setattr(flow, "_call", assess)
    monkeypatch.setattr(flow, "_try_restore", restore)
    budget = Budget(tmp_path / "budget")
    budget.initialize(None, 60)
    directory = tmp_path / "rounds/2"
    selected, report = await flow._tracked_round(tmp_path, task, None, None, budget, None, "model", directory, candidate)
    assert restores == [[1]]
    assert selected == (restored if repair else accepted)
    assert report.issues[0].status == "open"
    assert flow._read_round_report(directory / "trials/ppt-v1/evaluation_report.json").issues[0].status == "resolved"
    selected_again, _ = await flow._tracked_round(tmp_path, task, None, None, budget, None, "model", directory, candidate)
    assert selected_again == selected and len(restores) == 1 and len(evaluations) == (2 if repair else 1)


def test_edit_plan_issue_list_preserves_verified_status(tmp_path):
    original = merge_issues([], [_issue("A")], {}, "r1")
    first = update_issue_list(tmp_path, _report("ppt-v0", original), turn=1)
    carried = merge_issues(original, [], {}, "r2")
    second = update_issue_list(tmp_path, _report("ppt-v1", carried), turn=2)
    assert second["issues"][0]["issue_id"] == first["issues"][0]["issue_id"]
    assert second["issues"][0]["status"] == "open"
    closed = merge_issues(carried, [], {original[0].issue_id: ("resolved", "Evidence")}, "r3")
    third = update_issue_list(tmp_path, _report("ppt-v2", closed), turn=3)
    assert third["issues"][0]["status"] == "resolved"
    assert third["issues"][0]["resolved_at_turn"] == 3

@pytest.mark.asyncio
async def test_visual_instruction_and_editorial_rechecks_reach_round_ledger(tmp_path, monkeypatch):
    from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation import issue_tracking
    from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.editorial import EDITORIAL_PROBE_ID

    key = "red-gold"
    definition = {"requirement_id": key, "requirement": "Use red and gold"}
    instruction = flow._instruction_issue({"requirement_id": key, "category": "style", "affected_slides": [1]})
    instruction.verification_target["requirement"] = definition
    old = [
        flow._quality_issue({"probe_id": probe, "selector": selector, "affected_slides": [1]}, 1)
        for probe, selector in [("spatial.overflow", ""), ("spatial.visual", ".heading"), ("spatial.visual", ".quote")]
    ]
    editorial = flow._quality_issue({
        "rubric_id": EDITORIAL_PROBE_ID, "sub_type": "internal-obligation", "affected_slides": [1],
        "evidence": {"observed_text": "must_cover", "object_refs": ["original"]},
    }, 1)
    previous = merge_issues([], [*old, instruction, editorial], {}, "first")
    first, heading, quote, style, copy = [i.issue_id for i in previous]
    instruction_path = tmp_path / "instruction.json"
    write_json(instruction_path, {"requirements": [definition], "requirement_results": [
        {"requirement_id": key, "status": "error", "reason": "PermissionError"},
    ]})
    record = {"probe_id": EDITORIAL_PROBE_ID, "scope_slide_ids": [1], "status": "passed", "issues": []}
    monkeypatch.setattr(evaluation, "review_run", lambda *args, **kw: {
        "status": "incomplete", "instruction_report_path": str(instruction_path), "probes": [record],
    })
    image = tmp_path / "slide.png"
    image.write_bytes(b"mock")
    snapshot = {"slide_id": 1, "png": str(image), "validity": {"overflow_count": 0}}
    monkeypatch.setattr(flow, "_slide_texts", lambda _: [(1, "slide")])
    monkeypatch.setattr(artifact_visual, "capture_artifact", lambda *args: ([snapshot], {}))
    monkeypatch.setattr(artifact_visual, "review_artifact_visual", lambda *args, **kw: {
        "coverage_complete": True, "issues": [], "pages": {},
    })
    def judge(issues, numbers, texts, snapshots, reference, model, *, vision):
        assert vision and {i.issue_id for i in issues} == {heading, quote}
        return {heading: ("resolved", "Heading is aligned"), quote: ("open", "Quote overlaps")}
    monkeypatch.setattr(issue_tracking, "_judge", judge)
    GradeJudge(monkeypatch)
    report = await flow._evaluate(
        Path("deck.pptx"), PptTaskSpec(topic="Topic"), "Topic", tmp_path / "trial",
        "ppt-v1", "r2", "model", baseline=_report("ppt-v0", previous),
    )
    rows = json.loads(Path(report.native_reports["verification"]).read_text(encoding="utf8"))["issues"]
    assert {r["issue_id"]: r["verdict"] for r in rows} == {
        first: "resolved", heading: "resolved", quote: "open", style: "uncertain", copy: "resolved",
    }
    assert any(i.issue_id == style and i.status == "open" and "PermissionError" in i.verification for i in report.issues)


def test_missing_probe_and_conflicting_sources_preserve_old_issue():
    old = _issue("A")
    old.source_probes = ["D04", "PPT01"]
    def review(verdict):
        row = {"issue_id": old.issue_id, "verdict": "resolved", "evidence": "Checked"}
        dynamic = [{**row, "probe_id": "PPT01", "verdict": verdict}] if verdict else []
        grading = SimpleNamespace(triage=dynamic, report=SimpleNamespace(probes=[]))
        audit = []
        checks = verify_open([old], [], [], "", "model",
                             content_report={"probes": [{"probe_id": "D04", "triage": [row]}]},
                             grading=grading, audit=audit)
        return merge_issues([old], [], checks, "eval"), audit
    for verdict, expected in [(None, "uncertain"), ("open", "open"), ("resolved", "resolved")]:
        merged, audit = review(verdict)
        assert audit[0]["verdict"] == expected
        assert merged[0].status == ("resolved" if expected == "resolved" else "open")

def test_instruction_pass_requires_same_definition_and_page_coverage():
    from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.issue_tracking import _instruction
    definition = {"requirement_id": "visual", "requirement": "Use red and gold"}
    issue = flow._instruction_issue({"requirement_id": "visual", "affected_slides": [1, 2]})
    issue.verification_target["requirement"] = definition
    result = {"requirement_id": "visual", "status": "passed", "reason": "Both pages use red and gold",
              "evidence": {"inspected_slide_ids": [1, 2]}}
    current = {"requirements": [definition], "requirement_results": [result]}
    def verdict():
        return _instruction(issue, current, {}, [(1, ""), (2, "")], [], "unused")[0]
    assert verdict() == "resolved"
    current["requirements"] = [{**definition, "requirement": "Use green"}]
    assert verdict() == "uncertain"
    current["requirements"] = [definition]
    result["evidence"] = {"inspected_slide_ids": [1]}
    assert verdict() == "uncertain"


def test_editorial_match_survives_changed_object_id():
    from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.editorial import EDITORIAL_PROBE_ID
    def finding(ref):
        return flow._quality_issue({
            "rubric_id": EDITORIAL_PROBE_ID, "sub_type": "internal-obligation", "affected_slides": [1],
            "evidence": {"observed_text": "must_cover", "object_refs": [ref]},
        }, 1)
    old = merge_issues([], [finding("a")], {}, "r1")
    ledger = merge_issues(old, [finding("b")], {}, "r2")
    assert [(i.issue_id, i.change) for i in ledger] == [(old[0].issue_id, "continued")]

def test_instruction_fallback_reviews_entire_requirement_scope(tmp_path, monkeypatch):
    from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation import issue_tracking

    key = "visual"
    issue = flow._instruction_issue({"requirement_id": key, "affected_slides": [1]})
    definition = {"requirement_id": key, "requirement": "Use red and gold", "scope_slide_ids": [1, 2]}
    issue.verification_target["requirement"] = definition
    result = {"requirement_id": key, "status": "failed", "reason": "Footer has the wrong color",
              "evidence": {"inspected_slide_ids": [1, 2]}}
    current = {"requirements": [definition], "requirement_results": [result]}
    png = tmp_path / "slide.png"
    png.write_bytes(b"mock")
    snapshots = [{"slide_id": number, "png": str(png)} for number in (1, 2)]

    def judge(issues, numbers, texts, snapshots, reference, model, *, vision):
        assert numbers == (1, 2) and vision
        return {issue.issue_id: ("open", "Title still has the wrong color")}

    monkeypatch.setattr(issue_tracking, "_judge", judge)
    assert issue_tracking._instruction(issue, current, {}, [(1, ""), (2, "")], snapshots, "model")[0] == "open"


def test_reworded_instruction_keeps_its_id_when_verification_is_uncertain():
    def finding(description):
        return flow._instruction_issue({"requirement_id": "visual", "affected_slides": [1],
                                        "description": description})
    old = merge_issues([], [finding("No red and gold on cover")], {}, "r1")
    key = old[0].issue_id
    merged = merge_issues(old, [finding("Cover lacks the red and gold palette")],
                          {key: ("uncertain", "Timeout")}, "r2")
    assert [(row.issue_id, row.status, row.change) for row in merged] == [(key, "open", "continued")]
