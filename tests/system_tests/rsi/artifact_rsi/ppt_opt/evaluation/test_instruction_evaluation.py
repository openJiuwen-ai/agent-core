"""Real snapshots and mocked judges exercise standalone and integrated APIs."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.rsi.artifact_rsi.ppt_opt import check_instructions, check_step, check_submission, check_turn, review_run
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation import model_client
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.snapshot import file_hash


def req(identifier="R1", category="content", **kwargs):
    return {"requirement_id": identifier, "requirement": "Include a risk analysis", "category": category, **kwargs}


def request(deck, output, requirements):
    return {
        "evaluation_id": "instructions",
        "requirements": requirements,
        "source_run": str(deck),
        "pages": [{"slide_id": 1, "html_path": str(deck / "slide_code/slide_01.html")}],
        "output_dir": str(output),
    }


def install_judge(monkeypatch, status="failed", corrupt=False):
    client = SimpleNamespace(with_options=lambda **kwargs: client)
    monkeypatch.setattr(model_client, "get_client", lambda api: client)

    def call(client, model, prompt, content):
        value = json.loads(content[0]["text"] if isinstance(content, list) else content)
        requirement = value["requirement"]
        ids = [page["slide_id"] for page in value["pages"]]
        decision = {
            "requirement_id": "fabricated" if corrupt else requirement["requirement_id"],
            "status": status,
            "reason": "The requested material or style is not present" if status == "failed" else "Requirement met",
            "finding_type": "missing_content",
            "suggestion": "Add requested material",
            "evidence": {
                "affected_slides": [],
                "inspected_slide_ids": ids,
                "object_refs": [],
                "image_slide_ids": ids if isinstance(content, list) else [],
            },
        }
        if status == "passed" and not isinstance(content, list):
            decision["evidence"]["object_refs"] = [value["pages"][0]["objects"][0]["object_id"]]
        return json.dumps(decision), 10, 10, 0.1

    monkeypatch.setattr(model_client, "call_llm", call)


def test_standalone_hard_and_soft_have_separate_issues(deck, tmp_path, browser_available, monkeypatch):
    install_judge(monkeypatch)
    html = deck / "slide_code/slide_01.html"
    original = file_hash(html)
    result = check_instructions(request(deck, tmp_path / "instruction", [req(), req("S1", "style")]))
    assert result["status"] == "failed"
    assert result["coverage_complete"]
    assert [issue["blocking"] for issue in result["instruction_issues"]] == [True, False]
    assert len(result["requirement_results"]) == 2
    assert json.loads(Path(result["report_path"]).read_text(encoding="utf-8")) == result
    assert file_hash(html) == original


def test_count_rule_does_not_call_a_model(deck, tmp_path, monkeypatch):
    monkeypatch.setattr(model_client, "get_client", lambda api: pytest.fail("No LLM for an explicit count rule"))
    from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation import snapshot

    monkeypatch.setattr(snapshot, "capture_page", lambda *args: pytest.fail("No browser for count-only checks"))
    result = check_instructions(request(deck, tmp_path / "count", [req(rule={"type": "slide_count", "exact": 2})]))
    assert result["status"] == "failed"
    assert result["coverage_complete"]


def test_partial_deck_cannot_pass_global_requirement(deck, tmp_path, browser_available, monkeypatch):
    install_judge(monkeypatch, status="passed")
    value = request(deck, tmp_path / "partial", [req()])
    value.pop("source_run")
    value["deck_slide_ids"] = [1, 2]
    result = check_instructions(value)
    assert result["status"] == "incomplete"
    assert result["instruction_issues"] == []


def test_missing_source_and_bad_model_output_remain_incomplete(deck, tmp_path, browser_available, monkeypatch):
    install_judge(monkeypatch, corrupt=True)
    value = request(deck, tmp_path / "source", [req(requires_source=True)])
    value.pop("source_run")
    value["deck_slide_ids"] = [1]
    source = check_instructions(value)
    assert source["status"] == "incomplete"
    value.update(output_dir=str(tmp_path / "invalid"), requirements=[req()])
    invalid = check_instructions(value)
    assert invalid["requirement_results"][0]["status"] == "error"
    assert invalid["instruction_issues"] == []


def test_requirement_changes_are_re_evaluated(deck, tmp_path, browser_available, monkeypatch):
    install_judge(monkeypatch, status="passed")
    first = check_instructions(request(deck, tmp_path / "one", [req()]))
    install_judge(monkeypatch, status="failed")
    second = check_instructions(request(deck, tmp_path / "two", [req(requirement="Include detailed risks")]))
    assert first["requirements_sha256"] != second["requirements_sha256"]
    assert first["status"] == "passed" and second["status"] == "failed"


def test_empty_requirements_fail_before_output_creation(deck, tmp_path):
    with pytest.raises(BaseError):
        check_instructions(request(deck, tmp_path / "invalid", []))
    assert not (tmp_path / "invalid").exists()


def test_review_run_keeps_quality_issues_separate(deck, tmp_path, browser_available, passing_content, monkeypatch):
    install_judge(monkeypatch)
    result = review_run(deck, tmp_path / "combined", requirements=[req()])
    assert result["schema_version"] == "1.1"
    assert result["quality_status"] == "passed"
    assert result["instruction_status"] == "failed"
    assert result["status"] == "failed"
    assert result["issues"] == [] and len(result["instruction_issues"]) == 1
    quality = json.loads(Path(result["quality_report_path"]).read_text())
    assert quality["schema_version"] == "1.0" and quality["status"] == "passed"


@pytest.mark.parametrize("category,expected", [("style", "passed"), ("content", "failed")])
def test_turn_and_submission_support_requirement_policy(
    deck, tmp_path, browser_available, passing_content, monkeypatch, category, expected
):
    install_judge(monkeypatch)
    page = {"slide_id": 1, "html_path": str(deck / "slide_code/slide_01.html")}
    step = check_step(
        {
            "schema_version": "1.0",
            "step_id": "s1",
            "edit_kind": "layout",
            "before": page,
            "candidate": page,
            "semantic_base_html_path": page["html_path"],
            "output_dir": str(tmp_path / "step"),
        }
    )
    common = {
        "schema_version": "1.0",
        "pages": [page],
        "source_run": str(deck),
        "options": {},
        "requirements": [req("R1", category)],
    }

    def reviewer(snapshot):
        return {"valid": True, "verdict": "pass", "issues": []}

    turn = check_turn(
        {
            **common,
            "turn_id": "t1",
            "target_slide_ids": [1],
            "step_report_paths": [step["report_path"]],
            "output_dir": str(tmp_path / "turn"),
        },
        reviewer,
    )
    final = check_submission({**common, "submission_id": "f1", "output_dir": str(tmp_path / "final")}, reviewer)
    for result in (turn, final):
        assert result["status"] == expected, result
        assert result["coverage_complete"]
        assert result["schema_version"] == "1.1"
        assert result["instruction_issues"][0]["blocking"] is (category == "content")
        native = json.loads(Path(result["native_report_path"]).read_text())
        assert native["schema_version"] == "2.0" and native["issues"] == []


def test_conflicting_count_rules_do_not_select_a_winner(deck, tmp_path):
    result = check_instructions(
        request(
            deck,
            tmp_path / "conflict",
            [
                req("R1", rule={"type": "slide_count", "exact": 2}),
                req("R2", rule={"type": "slide_count", "exact": 3}),
            ],
        )
    )
    assert result["status"] == "incomplete"
    assert len(result["requirement_results"]) == 2
    assert result["instruction_issues"] == []


def test_render_failure_cannot_pass_visual_requirement(deck, tmp_path, monkeypatch):
    from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation import snapshot

    def unavailable(*args):
        raise OSError("Chromium unavailable")

    monkeypatch.setattr(snapshot, "capture_page", unavailable)
    result = check_instructions(request(deck, tmp_path / "render", [req(category="visual_quality")]))
    assert result["status"] == "incomplete"
    assert result["requirement_results"][0]["status"] == "error"


def test_input_mutation_invalidates_instruction_findings(deck, tmp_path, browser_available, monkeypatch):
    install_judge(monkeypatch)
    original_call = model_client.call_llm

    def mutate(*args):
        path = deck / "slide_code/slide_01.html"
        path.write_text(path.read_text() + "<!-- modified during evaluation -->")
        return original_call(*args)

    monkeypatch.setattr(model_client, "call_llm", mutate)
    result = check_instructions(request(deck, tmp_path / "mutation", [req()]))
    assert result["status"] == "incomplete"
    assert result["instruction_issues"] == []


def test_model_timeout_and_report_write_errors(deck, tmp_path, browser_available, monkeypatch):
    install_judge(monkeypatch)

    def timeout(*args):
        raise TimeoutError("Model request timed out")

    monkeypatch.setattr(model_client, "call_llm", timeout)
    result = check_instructions(request(deck, tmp_path / "timeout", [req()]))
    assert result["status"] == "incomplete"
    assert result["requirement_results"][0]["status"] == "error"
    from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.instruction import evaluator

    original_write = evaluator.write_json

    def write(path, value):
        if Path(path).name == "instruction_report.json":
            raise OSError("Cannot publish report")
        return original_write(path, value)

    monkeypatch.setattr(evaluator, "write_json", write)
    with pytest.raises(BaseError):
        check_instructions(request(deck, tmp_path / "write", [req(rule={"type": "slide_count", "exact": 1})]))


def test_failed_turn_prerequisites_do_not_claim_instruction_pass(deck, tmp_path):
    step = tmp_path / "step.json"
    step.write_text(json.dumps({"schema_version": "1.0", "level": "step", "status": "failed"}))
    value = request(deck, tmp_path / "turn", [req()])
    value.pop("evaluation_id")
    value.update(
        schema_version="1.0",
        turn_id="t1",
        target_slide_ids=[1],
        step_report_paths=[str(step)],
        options={"routes": ["spatial"]},
    )
    result = check_turn(value, reviewer=lambda page: pytest.fail("Must not run"))
    assert result["status"] == "failed"
    assert result["instruction_status"] == "incomplete"
    assert result["schema_version"] == "1.1"
    assert Path(result["instruction_report_path"]).is_file()
