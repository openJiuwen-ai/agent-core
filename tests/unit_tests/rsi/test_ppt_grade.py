"""Dynamic probe scores, fixed-probe aggregation, and issue deduplication."""

import json
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from openai import BadRequestError

from openjiuwen.rsi.artifact_rsi.ppt_opt import flow
from openjiuwen.rsi.artifact_rsi.ppt_opt.budget import Budget, BudgetExceeded
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation import grade, issue_tracking
from openjiuwen.rsi.artifact_rsi.ppt_opt.flow.state import FlowConfig, write_json
from openjiuwen.rsi.artifact_rsi.ppt_opt.logging import logging_scope
from openjiuwen.rsi.artifact_rsi.ppt_opt.schema.report import EvaluationReport, Issue, ProbeJudgment
from tests.unit_tests.rsi.ppt_grade_fixture import GradeJudge, fixed_records


def _grade(workspace: Path, revision=1, *, omit_slide=False, fixed=None, previous=None, coverage_reference_sha256=None):
    image = workspace / "mock.png"
    image.write_bytes(b"mock PNG")
    available = [1] if omit_slide else [1, 2]
    snapshots = [{"slide_id": number, "png": str(image)} for number in available]
    return grade.grade_deck(
        workspace, revision, {"requirement": "Summarize KPIs", "brief": {"topic": "KPIs"}},
        [(1, "Title"), (2, "KPI cards")], (snapshots, {}), "model",
        fixed_records=fixed_records() if fixed is None else fixed, previous_issues=previous,
        coverage_reference_sha256=coverage_reference_sha256,
    )


def _report(result, artifact_id="v1"):
    complete = result.report.status == "complete"
    return EvaluationReport(
        artifact_id=artifact_id, evaluation_id=f"eval-{artifact_id}", overall=result.scores,
        total_score=result.total_score, ready_for_delivery=complete,
        ppt_bench=result.report, tracking_version=issue_tracking.TRACKING_VERSION,
        score_is_measured=result.total_score is not None, coverage_complete=complete,
        issues=result.issues,
    )


def test_equal_probe_scores_and_saved_definitions(tmp_path, monkeypatch):
    judge = GradeJudge(monkeypatch, failures=[("PPT01", 2), ("PPT05", 2)])
    fixed = fixed_records(failed=["C01", "A04", "B01"])
    first = _grade(tmp_path, fixed=fixed)
    assert sorted(judge.requests) == sorted([
        ([1, 2], ["PPT01"]),
        ([1, 2], ["PPT02"]),
        ([1, 2], ["PPT03"]),
        ([1, 2], ["PPT04"]),
        ([1, 2], ["PPT07"]),
        ([1], ["PPT05"]),
        ([1], ["PPT06"]),
        ([2], ["PPT05"]),
        ([2], ["PPT06"]),
    ])
    assert first.scores.comprehensiveness == pytest.approx(8.5)
    assert first.scores.readability == pytest.approx(9.25)
    assert first.scores.fixed_probes == pytest.approx(10 * 13 / 16)
    assert first.report.dynamic.model_dump() == {"passed": 5, "total": 7}
    assert {probe.probe_id for probe in first.report.probes if probe.dimension == grade.FIXED_DIMENSION} == {
        "A01", "A02", "A03", "A04", "A06", "B01", "B07", "B09", "B10", "C01", "C02", "C05", "D02", "D04", "D05", "D06",
    }
    assert first.report.fixed.model_dump() == {"passed": 13, "total": 16}
    assert first.total_score == pytest.approx(100 * 19.55 / 23)
    layout = next(item for item in first.report.probes if item.probe_id == "PPT05")
    assert [item.status for item in layout.parts] == ["passed", "failed"]
    assert layout.affected_slides == [2] and "slide 2" in layout.evidence
    assert not first.issues[1].verification_target["requires_vision"]

    path = tmp_path / "briefs/revision-1.probes.json"
    assert first.report.probe_sha256 == grade.probe_hash(path)
    assert _grade(tmp_path, fixed=fixed).report.scoring_sha256 == first.report.scoring_sha256
    approved = _grade(tmp_path, fixed=fixed, coverage_reference_sha256="approved").report
    assert approved.probe_sha256 == first.report.probe_sha256
    assert approved.scoring_sha256 != first.report.scoring_sha256
    assert _grade(tmp_path, 2, fixed=fixed).report.scoring_sha256 != first.report.scoring_sha256
    assert judge.calls.count("generate") == 2

    serialized = _report(first).model_dump()
    assert set(serialized["overall"]) == {*grade.DIMENSIONS, "fixed_probes"}
    assert EvaluationReport.model_validate(serialized).model_dump() == serialized


def test_saved_six_dimension_set_keeps_only_content_probes_and_their_ids(tmp_path, monkeypatch):
    judge = GradeJudge(monkeypatch)
    _grade(tmp_path)
    path = tmp_path / grade.probe_location(1)
    saved = json.loads(path.read_text(encoding="utf-8"))
    for probe_id, dimension in zip(("PPT05", "PPT06"), grade.LEGACY_VISUAL_DIMENSIONS):
        saved["probes"][probe_id]["dimension"] = dimension
    path.write_text(json.dumps(saved), encoding="utf-8")
    original_hash = grade.probe_hash(path)
    judge.requests.clear()
    result = _grade(tmp_path)
    assert result.report.status == "complete"
    assert result.report.dynamic.total == 5
    assert {keys[0] for _, keys in judge.requests} == {"PPT01", "PPT02", "PPT03", "PPT04", "PPT07"}
    assert result.report.probe_sha256 == grade.probe_hash(path) == original_hash


def test_open_dynamic_issue_stays_on_its_id_and_fails_the_probe(tmp_path, monkeypatch):
    GradeJudge(monkeypatch)
    _grade(tmp_path)
    saved = json.loads((tmp_path / grade.probe_location(1)).read_text(encoding="utf-8"))["probes"]
    layout_id = next(key for key, item in saved.items() if item["dimension"] == "readability" and item["scope"] == "slide")
    old = Issue(
        issue_id="old-layout", tracking_key="layout-key", source_probe=layout_id, category="quality",
        severity="low", description="图表挤在一起", evidence="两块重叠", affected_slides=[2], status="open",
        verification_target={"requires_vision": True},
    )
    result = _grade(tmp_path, previous=[old])
    layout = next(item for item in result.report.probes if item.probe_id == layout_id)
    assert result.triage == [{
        "issue_id": "old-layout", "probe_id": layout_id, "verdict": "open", "evidence": "rechecked against the current slide",
    }]
    assert layout.status == "failed" and layout.affected_slides == [2]
    assert all(issue.tracking_key != "layout-key" for issue in result.issues)

    GradeJudge(monkeypatch, verdicts={"old-layout": "RESOLVED"})
    resolved = _grade(tmp_path, previous=[old])
    layout = next(item for item in resolved.report.probes if item.probe_id == layout_id)
    assert resolved.triage[0]["verdict"] == "resolved" and layout.status == "passed"

    merged = old.model_copy(update={"source_probe": "D04", "source_probes": ["D04", layout_id]})
    alias = _grade(tmp_path, previous=[merged])
    assert alias.triage == resolved.triage


def test_dynamic_history_preserves_valid_rows_and_retries_only_failed_rows(tmp_path, monkeypatch):
    def issue(number, *, slide=1, source="PPT01", vision=False):
        return Issue(
            issue_id=f"old-{number}", source_probe=source, category="quality", severity="low",
            description="Needs review", affected_slides=[slide], status="open",
            verification_target={"requires_vision": vision},
        )

    issues = [issue(i, vision=i == 0) for i in range(12)] + [issue(12, slide=2, source="PPT02")]
    image = tmp_path / "slide.png"
    image.write_bytes(b"mock PNG")
    requests, events = [], []

    def respond(**kwargs):
        content = kwargs["messages"][1]["content"]
        payload = json.loads(content[0]["text"] if isinstance(content, list) else content)
        ids = [item["issue_id"] for item in payload["previous_issues"]]
        requests.append((ids, list(payload["slides"]), isinstance(content, list)))
        assert kwargs["response_format"] == {"type": "json_object"}
        assert kwargs["max_tokens"] == 8192
        rows = [{"issue_id": key, "verdict": "RESOLVED", "reasoning": "Rechecked"} for key in ids]
        body = json.dumps({"previous_issue_verdicts": rows})
        finish_reason = "stop"
        if len(ids) == 10:
            body = json.dumps({"previous_issue_verdicts": rows[:8]})[:-2] + ', {"issue_id":'
            finish_reason = "length"
        elif ids == ["old-8"]:
            body = ""
        elif ids == ["old-10", "old-11"]:
            rows[1]["verdict"] = "INVALID"
            body = json.dumps({"previous_issue_verdicts": rows})
        return SimpleNamespace(
            choices=[SimpleNamespace(finish_reason=finish_reason, message=SimpleNamespace(content=body))],
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=8192 if finish_reason == "length" else 20),
        )

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=respond)))
    monkeypatch.setattr(grade, "get_client", lambda: nullcontext(client))
    monkeypatch.setattr(grade, "log_event", lambda event, _message, **data: events.append((event, data)))
    definitions = {"PPT01": SimpleNamespace(scope="slide"), "PPT02": SimpleNamespace(scope="deck")}
    triage, carried = grade._review_dynamic_history("model", issues, definitions, {1: "first", 2: "second"}, {1: image})

    assert requests == [
        ([f"old-{i}" for i in range(10)], ["1"], True),
        (["old-8"], ["1"], False),
        (["old-8"], ["1"], False),
        (["old-9"], ["1"], False),
        (["old-10", "old-11"], ["1"], False),
        (["old-11"], ["1"], False),
        (["old-12"], ["1", "2"], False),
    ]
    assert [item["verdict"] for item in triage] == ["resolved"] * 8 + ["uncertain"] + ["resolved"] * 4
    assert carried == []
    event, metadata = events[0]
    assert event == "grade.triage.response"
    assert metadata["finish_reason"] == "length" and metadata["output_tokens"] == 8192
    assert metadata["parse_position"] > 0 and metadata["missing_issue_ids"] == ["old-8", "old-9"]


def test_dynamic_history_falls_back_only_when_json_mode_is_unsupported(monkeypatch):
    issue = Issue(
        issue_id="old", source_probe="PPT01", category="quality", severity="low",
        description="Needs review", affected_slides=[1], status="open",
    )
    response = httpx.Response(400, request=httpx.Request("POST", "https://example.test"))
    judge = Mock(side_effect=[
        BadRequestError("json_object is not supported", response=response, body=None),
        {"previous_issue_verdicts": [{"issue_id": "old", "verdict": "PERSISTED", "reasoning": "Still present"}]},
    ])
    monkeypatch.setattr(grade, "_judge", judge)
    triage, carried = grade._review_dynamic_history(
        "model", [issue], {"PPT01": SimpleNamespace(scope="slide")}, {1: "first"}, {},
    )
    assert [call.kwargs.get("response_format") for call in judge.call_args_list] == [{"type": "json_object"}, None]
    assert triage[0]["verdict"] == "open" and carried == [issue]


def test_one_dynamic_probe_failure_leaves_the_others_running(tmp_path, monkeypatch):
    judge = GradeJudge(monkeypatch)
    original = judge.reply

    def fail_second_probe(model, prompt, content, **kwargs):
        payload = json.loads(content[0]["text"] if isinstance(content, list) else content)
        if "PPT02" in (payload.get("probes") or {}):
            raise BudgetExceeded("停")
        return original(model, prompt, content, **kwargs)

    monkeypatch.setattr(grade, "_judge", fail_second_probe)
    result = _grade(tmp_path)
    insight = next(item for item in result.report.probes if item.probe_id == "PPT02")
    other = next(item for item in result.report.probes if item.probe_id == "PPT01")
    assert insight.status == "passed" and "Counted as passed" in insight.reason
    assert insight.parts[0].status == "incomplete" and "BudgetExceeded" in insight.parts[0].reason
    assert other.status == "passed"
    assert result.total_score == pytest.approx(100 * 22.5 / 23) and result.report.status == "incomplete"


@pytest.mark.parametrize(("statuses", "expected", "reason"), [
    (["passed", "incomplete"], "passed", "passed"),
    (["failed", "incomplete", "passed"], "failed", "failed"),
    (["incomplete", "incomplete"], "passed", "All judgments are incomplete. Counted as passed."),
    ([], "passed", "No judgments available. Counted as passed."),
])
def test_probe_aggregation_uses_completed_judgments(statuses, expected, reason):
    parts = [ProbeJudgment(status=status, reason=status) for status in statuses]
    result = grade._aggregate("PPT01", "comprehensiveness", parts)
    assert result.status == expected
    assert result.reason == reason
    assert result.parts == parts


def test_part_credit_uses_the_worst_issue_and_keeps_incomplete_in_the_average():
    assert grade._part_credit(ProbeJudgment(status="passed", reason="ok")) == 1
    assert grade._part_credit(ProbeJudgment(status="incomplete", reason="missing")) == 0.5
    assert grade._part_credit(ProbeJudgment(status="failed", reason="bad", severities=["minor", "critical"])) == 0
    assert grade._part_credit(ProbeJudgment(status="failed", reason="bad", severities=["low"])) == 0.7
    assert grade._part_credit(ProbeJudgment(status="failed", reason="bad", severities=["high"])) == 0.3
    assert grade._part_credit(ProbeJudgment(status="failed", reason="bad")) == 0
    probe = grade._aggregate("B07", "fixed_probes", [
        ProbeJudgment(status="passed", reason="ok"),
        ProbeJudgment(status="incomplete", reason="missing"),
        ProbeJudgment(status="failed", reason="bad", severities=["major"]),
    ])
    assert grade._probe_credit(probe) == pytest.approx((1 + 0.5 + 0.3) / 3)
    assert grade._probe_credit(grade._aggregate("B07", "fixed_probes", [])) == 1


def test_incomplete_parts_contribute_scores_but_leave_coverage_incomplete(tmp_path, monkeypatch):
    GradeJudge(monkeypatch, omit="PPT04")
    fixed = fixed_records(missing=["C01"])
    result = _grade(tmp_path, omit_slide=True, fixed=fixed)
    assert result.total_score == pytest.approx(100 * 22 / 23)
    assert result.report.status == "incomplete"
    assert result.scores.comprehensiveness == 10
    assert result.scores.readability == pytest.approx(7.5)
    assert result.scores.layout_aesthetics is None
    assert result.scores.fixed_probes == pytest.approx(10 * 15.5 / 16)
    assert result.report.fixed.passed == result.report.fixed.total == 16
    assert not flow._passed(_report(result), FlowConfig(quality_target=0))


def test_empty_parts_are_counted_as_passed_but_leave_coverage_incomplete(tmp_path, monkeypatch):
    judge = GradeJudge(monkeypatch)

    def slide_only(model, prompt, content, **kwargs):
        result = judge.reply(model, prompt, content, **kwargs)
        for probe in result["probes"]:
            probe["scope"] = "slide"
        return result

    monkeypatch.setattr(grade, "_judge", slide_only)
    result = grade.grade_deck(tmp_path, 1, {}, [], ([], {}), "model", fixed_records=fixed_records(slides=[]))
    assert result.total_score == 100 and result.report.status == "incomplete"
    dynamic = [probe for probe in result.report.probes if probe.dimension != grade.FIXED_DIMENSION]
    assert dynamic and all(probe.status == "passed" and not probe.parts for probe in dynamic)


@pytest.mark.parametrize("probe_id", ["B07", "B09", "B10"])
def test_fixed_probe_counts_all_required_parts_once(tmp_path, monkeypatch, probe_id):
    GradeJudge(monkeypatch)
    fixed = fixed_records()
    record = next(item for item in fixed if item["probe_id"] == probe_id)
    record.update(status="failed", parts=[
        {"status": "passed", "scope_slide_ids": [1]},
        {"status": "failed", "scope_slide_ids": [2],
         "issues": [{"evidence": {"description": "Missing a key chart"}}]},
    ])
    result = _grade(tmp_path, fixed=fixed)
    assert result.total_score == pytest.approx(100 * 22.5 / 23)
    assert next(item for item in result.report.probes if item.probe_id == probe_id).reason == "Missing a key chart"
    record["parts"][0]["status"] = "skipped"
    result = _grade(tmp_path, fixed=fixed)
    assert result.total_score == pytest.approx(100 * 22.25 / 23)
    assert result.report.status == "incomplete" and result.scores.fixed_probes == pytest.approx(10 * 15.25 / 16)


def test_corrupt_probe_file_is_preserved(tmp_path, monkeypatch):
    judge = GradeJudge(monkeypatch)
    path = tmp_path / grade.probe_location(1)
    path.parent.mkdir()
    path.write_text("{invalid", encoding="utf-8")
    result = _grade(tmp_path)
    assert result.total_score is None and "dynamic" in result.report.errors
    assert result.scores.fixed_probes == 10
    assert not judge.calls and path.read_text(encoding="utf-8") == "{invalid"


@pytest.fixture
def generation_client(monkeypatch):
    parse_reply = grade._judge
    judge = GradeJudge(monkeypatch)
    monkeypatch.setattr(grade, "_judge", parse_reply)
    requests = Mock()

    def create(**kwargs):
        prompt, content = (message["content"] for message in kwargs["messages"])
        if "response_format" in kwargs:
            raw = requests(**kwargs)
        else:
            raw = json.dumps(judge.reply("model", prompt, content))
        choice = SimpleNamespace(message=SimpleNamespace(content=raw), finish_reason="stop")
        return SimpleNamespace(choices=[choice], usage=SimpleNamespace(prompt_tokens=50, completion_tokens=20))

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setattr(grade, "get_client", lambda: nullcontext(client))
    return requests, json.dumps(judge.reply("model", "", "{}"))


def test_dynamic_generation_retries_invalid_json_and_validation(tmp_path, generation_client):
    requests, valid = generation_client
    requests.side_effect = ['{\nprobes: []}', '{"probes": []}', valid]
    with logging_scope(tmp_path) as log_path:
        result = _grade(tmp_path)

    assert result.total_score == 100
    assert (tmp_path / grade.probe_location(1)).is_file()
    calls = [call.kwargs for call in requests.call_args_list]
    assert [call["response_format"]["type"] for call in calls] == ["json_schema"] * 3
    assert calls[0]["response_format"]["json_schema"]["strict"] is True
    assert "visual_reference" not in json.loads(calls[0]["messages"][1]["content"])
    assert "line 2" in calls[1]["messages"][0]["content"]
    assert "Invalid dynamic probe array" in calls[2]["messages"][0]["content"]
    entries = [json.loads(line)["metadata"] for line in log_path.read_text(encoding="utf-8").splitlines()]
    responses = [entry for entry in entries if entry["event"] == "grade.probe_generation.response"]
    assert len(responses) == 3
    assert responses[0]["finish_reason"] == "stop"
    assert responses[0]["output_tokens"] == 20
    assert responses[0]["response_chars"] == len('{\nprobes: []}')
    failure = next(entry for entry in entries if entry["event"] == "grade.probe_generation.invalid")
    assert (failure["line"], failure["column"], failure["position"]) == (2, 1, 2)


def test_dynamic_generation_keeps_top_three_in_each_dimension(tmp_path, generation_client):
    requests, valid = generation_client
    examples = {item["dimension"]: item for item in json.loads(valid)["probes"]}
    requests.return_value = json.dumps({"probes": [
        {**examples[dimension], "focus": f"{dimension} priority {rank}"}
        for rank in range(1, 10) for dimension in grade.DIMENSIONS
    ]})

    result = _grade(tmp_path)

    assert requests.call_count == 1
    assert result.report.dynamic.total == 12 and result.total_score == 100
    saved = json.loads((tmp_path / grade.probe_location(1)).read_text(encoding="utf-8"))["probes"]
    assert list(saved) == [f"PPT{number:02d}" for number in range(1, 13)]
    for dimension in grade.DIMENSIONS:
        assert [item["focus"] for item in saved.values() if item["dimension"] == dimension] == [
            f"{dimension} priority {rank}" for rank in range(1, 4)
        ]


@pytest.mark.parametrize("has_choice", [True, False])
def test_empty_deck_judgment_logs_diagnostics(tmp_path, monkeypatch, generation_client, has_choice):
    requests, valid = generation_client
    requests.return_value = valid
    assert _grade(tmp_path).total_score == 100

    with grade.get_client() as client:
        create = client.chat.completions.create

    def create_reply(**kwargs):
        content = kwargs["messages"][1]["content"]
        if not isinstance(content, str) or list(json.loads(content)["probes"]) != ["PPT01"]:
            return create(**kwargs)
        message = SimpleNamespace(content=None, reasoning_content="private reasoning")
        choice = SimpleNamespace(message=message, finish_reason="length")
        usage = SimpleNamespace(
            prompt_tokens=120, completion_tokens=8192,
            completion_tokens_details=SimpleNamespace(reasoning_tokens=8192),
        )
        return SimpleNamespace(choices=[choice] if has_choice else [], usage=usage, _request_id="req-test")

    client.chat.completions.create = create_reply
    monkeypatch.setattr(grade, "get_client", lambda: nullcontext(client))
    with logging_scope(tmp_path, task_id="test-task", artifact_id="ppt-v2") as log_path:
        result = _grade(tmp_path)

    assert result.report.status == "incomplete"
    assert result.scores.comprehensiveness == pytest.approx(7.5)
    assert result.scores.insight == 10
    assert result.scores.layout_aesthetics is None
    log_text = log_path.read_text(encoding="utf-8")
    assert "private reasoning" not in log_text
    entries = [json.loads(line)["metadata"] for line in log_text.splitlines()]
    diagnostics = [entry for entry in entries if entry["event"] == "evaluation.model.empty_response"]
    assert len(diagnostics) == 2
    event = diagnostics[0]
    assert (event["task_id"], event["artifact_id"], event["request_id"]) == ("test-task", "ppt-v2", "req-test")
    assert (event["probe_scope"], event["slide_ids"], event["brief_revision"]) == ("deck", [1, 2], 1)
    assert event["probe_ids"] == ["PPT01"]
    assert event["choice_count"] == int(has_choice)
    assert event.get("finish_reason") == ("length" if has_choice else None)
    assert event["response_chars"] == 0
    assert event["has_reasoning_content"] is has_choice
    assert event["output_tokens"] == event["reasoning_tokens"] == event["max_output_tokens"] == 8192


def test_dynamic_generation_exhaustion_leaves_no_file_or_score(tmp_path, generation_client):
    requests, _ = generation_client
    requests.side_effect = ["", '{"probes": [', '{"probes": [']
    result = _grade(tmp_path)

    assert requests.call_count == 3
    assert not (tmp_path / grade.probe_location(1)).exists()
    assert result.total_score is None and result.report.status == "incomplete"
    assert result.report.errors["dynamic"].startswith("JSONDecodeError")
    assert result.scores.fixed_probes == 10


@pytest.mark.parametrize("unsupported_format", [True, False])
def test_dynamic_generation_falls_back_only_for_unsupported_schema(tmp_path, generation_client, unsupported_format):
    requests, valid = generation_client
    message = "response_format type json_schema is not supported" if unsupported_format else "Unknown model"
    param = "response_format" if unsupported_format else "model"
    error = BadRequestError(
        message, body={"param": param, "message": message},
        response=httpx.Response(400, request=httpx.Request("POST", "https://example.invalid")),
    )
    requests.side_effect = [error, '{"probes": []}', valid]
    result = _grade(tmp_path)

    formats = [call.kwargs["response_format"]["type"] for call in requests.call_args_list]
    if unsupported_format:
        assert result.total_score == 100
        assert formats == ["json_schema", "json_object", "json_object"]
    else:
        assert result.total_score is None and result.report.status == "incomplete"
        assert formats == ["json_schema"]


def _issue(source, key, description, pages=(2,)):
    return Issue(
        issue_id=key, tracking_key=key, source_probe=source, category="quality", severity="low",
        description=description, evidence=f"Evidence: {description}", affected_slides=list(pages),
    )


def _dedup_reply(monkeypatch, groups):
    monkeypatch.setattr(issue_tracking, "get_client", nullcontext)
    inputs = []

    def call(client, model, prompt, content, **kwargs):
        inputs.append(json.loads(content))
        return (json.dumps({"groups": groups}),)

    monkeypatch.setattr(issue_tracking, "call_llm", call)
    return inputs


def test_llm_links_native_and_dynamic_findings_to_historical_id(monkeypatch):
    native = _issue("D03", "native", "Incorrect KPI label")
    dynamic = _issue("PPT05", "dynamic", "Label for revenue actually says profit")
    other = _issue("PPT06", "other", "Chart overlaps the heading")
    old = dynamic.model_copy(update={"status": "resolved", "issue_id": "prior-id"})
    inputs = _dedup_reply(monkeypatch, [["current:0", "current:1", "previous:0"]])
    issues, status, error = issue_tracking.deduplicate_probe_issues([native], [dynamic, other], [old], "model")
    assert inputs == [{
        "current:0": {"description": native.description, "affected_slides": [2], "source_probes": ["D03"]},
        "current:1": {"description": dynamic.description, "affected_slides": [2], "source_probes": ["PPT05"]},
        "current:2": {"description": other.description, "affected_slides": [2], "source_probes": ["PPT06"]},
        "previous:0": {"description": old.description, "affected_slides": [2], "source_probes": ["PPT05"]},
    }]
    assert status == "completed" and not error
    merged = issue_tracking.merge_issues([old], issues, {}, "eval-2")
    assert len(merged) == 2
    assert merged[0].issue_id == "prior-id" and merged[0].change == "reopened"
    assert merged[0].source_probes == ["D03", "PPT05"]
    assert merged[0].supporting_evidence == [dynamic.evidence]
    assert merged[1].description == other.description
    followup = issue_tracking.merge_issues(merged, [native], {}, "eval-3")
    assert len(followup) == 2 and followup[0].issue_id == "prior-id"


@pytest.mark.parametrize("groups", [[["current:0", "unknown"]], [["current:0", "current:0"]]])
def test_invalid_llm_groups_keep_all_findings(monkeypatch, groups):
    native = _issue("D03", "native", "Incorrect KPI label")
    dynamic = _issue("PPT05", "dynamic", "Label for revenue actually says profit")
    _dedup_reply(monkeypatch, groups)
    issues, status, error = issue_tracking.deduplicate_probe_issues([native], [dynamic], [], "model")
    assert issues == [native, dynamic] and status == "failed" and error


@pytest.mark.parametrize("use_unsent_id", [False, True])
def test_dedup_caps_input_at_whole_candidate_boundary(monkeypatch, use_unsent_id):
    native = _issue("D03", "native", "Incorrect KPI label")
    dynamic = _issue("PPT05", "dynamic", "Incorrect KPI label")
    oversized = _issue("PPT06", "oversized", " word" * 26_000)
    later = _issue("PPT07", "later", "Short finding after the cutoff")
    monkeypatch.setattr(issue_tracking, "get_client", nullcontext)

    def call(client, model, prompt, content, **kwargs):
        assert list(json.loads(content)) == ["current:0", "current:1"]
        counter = issue_tracking.TiktokenCounter(model=model)
        tokens = counter.count(f"<|start|>system\n{prompt}<|end|>")
        tokens += counter.count(f"<|start|>user\n{content}<|end|>") + 3
        assert tokens <= 25_000
        key = "current:2" if use_unsent_id else "current:1"
        return (json.dumps({"groups": [["current:0", key]]}),)

    monkeypatch.setattr(issue_tracking, "call_llm", call)
    issues, status, error = issue_tracking.deduplicate_probe_issues(
        [native], [dynamic, oversized, later], [], "gpt-4",
    )
    if use_unsent_id:
        assert status == "failed" and "unknown or reused ID" in error
        assert issues == [native, dynamic, oversized, later]
    else:
        assert status == "completed" and not error
        assert issues[0].source_probes == ["D03", "PPT05"]
        assert issues[1:] == [oversized, later]


@pytest.mark.parametrize("native_confirmed", [False, True])
def test_dedup_merges_mixed_confirmation_using_confirmed_evidence(monkeypatch, native_confirmed):
    native = _issue("D04", "native", "The headline omits Scope 1/2").model_copy(
        update={"confirmed": native_confirmed}
    )
    dynamic = _issue("PPT17", "dynamic", "The headline broadens the scope of the reduction").model_copy(
        update={"confirmed": not native_confirmed}
    )
    _dedup_reply(monkeypatch, [["current:0", "current:1"]])

    issues, status, error = issue_tracking.deduplicate_probe_issues([native], [dynamic], [], "model")

    confirmed_issue = native if native_confirmed else dynamic
    assert status == "completed" and not error
    assert len(issues) == 1 and issues[0].confirmed
    assert issues[0].evidence == confirmed_issue.evidence
    assert issues[0].source_probes == ["D04", "PPT17"]


@pytest.mark.parametrize("invalid_response", [False, True])
def test_dedup_batches_by_page_set_and_preserves_successful_batches(monkeypatch, invalid_response):
    native = [
        _issue("D03", "native-1", "First defect", pages=(1,)),
        _issue("D03", "native-2", "Second defect", pages=(2,)),
        _issue("D03", "native-3", "Cross-page defect", pages=(3, 4)).model_copy(
            update={"source_probes": ["PPT13", "D03", "PPT13"]}
        ),
    ]
    dynamic = [
        _issue("PPT05", "dynamic-1", "First defect", pages=(1,)),
        _issue("PPT05", "dynamic-2", "Second defect", pages=(2,)),
        _issue("PPT05", "dynamic-3", "Cross-page defect", pages=(4, 3, 3)),
    ]
    batches = []
    monkeypatch.setattr(issue_tracking, "get_client", nullcontext)

    def call(client, model, prompt, content, *, max_output_tokens):
        assert max_output_tokens == 8192
        fields = json.loads(content)
        batches.append(list(fields))
        if "current:1" in fields:
            if invalid_response:
                return ('{"groups":[["current:1","current:3"]]}',)
            raise ValueError("Model returned no review content")
        if "current:2" in fields:
            assert fields["current:2"]["source_probes"] == ["D03", "PPT13"]
            assert fields["current:5"]["affected_slides"] == [3, 4]
        return (json.dumps({"groups": [list(fields)]}),)

    monkeypatch.setattr(issue_tracking, "call_llm", call)
    issues, status, error = issue_tracking.deduplicate_probe_issues(native, dynamic, [], "model")
    assert batches == [["current:0", "current:3"], ["current:1", "current:4"], ["current:2", "current:5"]]
    assert status == "failed" and error.startswith("affected_slides=[2]:")
    assert [issue.issue_id for issue in issues] == ["native-1", "native-2", "native-3", "dynamic-2"]
    assert issues[1] == native[1] and issues[-1] == dynamic[1]
    assert issues[0].source_probes == ["D03", "PPT05"]
    assert issues[2].source_probes == ["D03", "PPT05", "PPT13"]


def test_llm_reconciles_duplicates_from_an_earlier_round(monkeypatch):
    native = _issue("D03", "native", "Incorrect KPI label")
    dynamic = _issue("PPT05", "dynamic", "Label for revenue actually says profit")
    _dedup_reply(monkeypatch, [["current:0", "current:1", "previous:0", "previous:1"]])
    prior = [native, dynamic]
    issues, status, _ = issue_tracking.deduplicate_probe_issues([native], [dynamic], prior, "model")
    assert status == "completed"
    merged = issue_tracking.merge_issues(prior, issues, {}, "eval-2")
    assert [(item.issue_id, item.change) for item in merged] == [("native", "continued")]
    assert merged[0].tracking_aliases == ["dynamic"]


def test_old_report_and_new_score_ordering(tmp_path, monkeypatch):
    legacy = flow.report_from_review({"status": "passed"}, "v0", "eval-v0")
    assert EvaluationReport.model_validate(legacy.model_dump()).comparison_score == 100
    old_six = EvaluationReport(
        artifact_id="v0", evaluation_id="eval-v0", overall=dict.fromkeys((*grade.DIMENSIONS, *grade.LEGACY_VISUAL_DIMENSIONS), 8),
        total_score=80, ready_for_delivery=True, ppt_bench={
            "status": "complete", "rubric_version": "1", "rubric_path": "old.json", "rubric_sha256": "old",
        },
    )
    assert "fixed_probes" not in old_six.model_dump()["overall"]
    assert old_six.scoring_identity == "old"

    GradeJudge(monkeypatch)
    result = _grade(tmp_path)
    task = {"versions": {}, "low_gain_rounds": 0}
    settings = FlowConfig(quality_target=85, minimum_improvement=2)
    first = _report(result, "v1").model_copy(update={"total_score": 84})
    second = _report(result, "v2").model_copy(update={"total_score": 87})
    flow._record_review(task, {"artifact_id": "v1"}, first, settings)
    flow._record_review(task, {"artifact_id": "v2"}, second, settings)
    assert not task["versions"]["v1"]["qualified"] and task["versions"]["v2"]["qualified"]
    assert task["best_artifact_id"] == "v2" and task["low_gain_rounds"] == 0
    revised = _report(_grade(tmp_path, 2), "v3")
    flow._record_review(task, {"artifact_id": "v3"}, revised, settings)
    assert task["best_artifact_id"] == "v2" and task["low_gain_rounds"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("stale", [None, "approved", "requirement"])
async def test_candidate_report_reuse_checks_probe_and_approved_context(tmp_path, monkeypatch, stale):
    GradeJudge(monkeypatch)
    approved = {"content": {"revision": 1, "pages": [{"index": 1, "title": "KPIs", "body": "Show risks"}]}}
    result = _grade(tmp_path, coverage_reference_sha256=flow.digest(flow._review_reference("KPIs", None, approved)))
    candidate = {"artifact_id": "v1", "file_uri": "artifact://v1"}
    task = {
        "status": "EVALUATE", "brief_revision": 1, "current_iteration": 0, "requirement": "KPIs",
        "confirmed_content": approved["content"],
    }
    directory = tmp_path / "rounds/1"
    saved = _report(result)
    if stale:
        prior = flow._review_reference("Old request" if stale == "requirement" else "KPIs", None,
                                       approved if stale == "requirement" else {})
        prior_identity = grade.scoring_identity(result.report.probe_sha256, coverage_reference_sha256=flow.digest(prior))
        saved.ppt_bench = saved.ppt_bench.model_copy(update={"scoring_sha256": prior_identity})
    write_json(directory / "trials/v1/evaluation_report.json", saved.model_dump())
    monkeypatch.setattr(flow, "resolve_artifact", lambda *_: tmp_path / "v1.pptx")
    calls = []

    async def assess(root, task, settings, budget, stage, key, callback, *args, artifact_id):
        calls.append(callback.keywords["brief_revision"])
        assert callback.keywords["approved_context"] == approved
        assert artifact_id == candidate["artifact_id"]
        return _report(result)

    monkeypatch.setattr(flow, "_call", assess)
    budget = Budget(tmp_path / "budget")
    budget.initialize(None, 60)
    selected, report = await flow._tracked_round(
        tmp_path, task, None, FlowConfig(), budget, None, "model", directory, candidate,
    )
    assert calls == ([1] if stale else [])
    assert selected == candidate and report.scoring_identity == result.report.scoring_sha256
    persisted = json.loads((directory / "evaluation_report.json").read_text(encoding="utf-8"))
    assert set(persisted["overall"]) == {*grade.DIMENSIONS, "fixed_probes"}
