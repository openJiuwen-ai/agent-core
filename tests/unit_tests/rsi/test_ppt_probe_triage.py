"""Content probes recheck their own open issues before reporting new ones."""

import json
from unittest.mock import Mock

import pytest

from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation._source.modules.evaluators.probe_runner import ProbeRunner
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation._source.schemas.common import Confidence, IssueStatus, RepairAction
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation._source.schemas.experiment_config import (
    ExperimentConfig,
    ModelConfig,
)
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation._source.schemas.issue import Issue, IssueEvidence
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation._source.schemas.issue_types import PROBE_REGISTRY
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.worker import (
    abandon_fresh_scan,
    commit_probe_triage,
    issues_for_probe,
    partition_probe_issues,
    validate_verdict_output,
)


def test_user_intent_prompt_only_applies_to_new_findings(monkeypatch):
    client = Mock()
    client.call_text.return_value = '{"issues": []}'
    runner = ProbeRunner(client, ExperimentConfig(run_id="test", models=ModelConfig(default="model")))
    triage = Mock(return_value=[])
    monkeypatch.setattr(runner, "_triage_previous", triage)
    monkeypatch.setattr(runner, "_build_user_content", lambda *args: "Slide evidence")
    issue = Issue(
        issue_id="old", rubric_id="B10", issue_type="missing_data_visualization", severity="major",
        evidence=IssueEvidence(description="Missing chart"),
    )
    rule = "Honor explicit instructions before reporting a new issue."

    runner.run_probe("B10", [1], [], previous_issues=[issue], turn_index=1, fresh_system_prompt_suffix=rule)

    assert rule not in triage.call_args.args[1]
    assert rule in client.call_text.call_args.kwargs["system_prompt"]


def test_only_this_probe_and_these_pages_are_rechecked():
    definition = PROBE_REGISTRY["D04"]
    raw = [
        {"issue_id": "keep", "source_probe": "D04", "affected_slides": [1], "description": "图表读错了", "severity": "high"},
        {"issue_id": "other-page", "probe_id": "D04", "affected_slides": [2], "description": "另一页"},
        {"issue_id": "other-probe", "source_probe": "C01", "affected_slides": [1], "description": "缺内容"},
    ]
    selected = issues_for_probe(raw, "D04", definition, [1])
    assert [item.issue_id for item in selected] == ["keep"]
    assert selected[0].issue_type == definition.name
    assert selected[0].evidence.description == "图表读错了"


def test_probe_issue_parser_accepts_enum_drift_and_keeps_valid_findings():
    runner = ProbeRunner(Mock(), ExperimentConfig(run_id="test", models=ModelConfig(default="model")))
    definition = PROBE_REGISTRY["D04"]
    rows = [
        {"evidence": "First finding", "confidence": " High ", "recommended_action": " patch "},
        {"evidence": "Malformed fix rationale", "action_rationale": []},
        {"evidence": "Second finding", "confidence": "unsure", "recommended_action": None},
    ]
    issues = runner._parse_probe_output(json.dumps({"issues": rows}), definition, [1], 0)
    assert [(issue.evidence.description, issue.confidence, issue.recommended_action) for issue in issues] == [
        ("First finding", Confidence.HIGH, RepairAction.PATCH),
        ("Second finding", Confidence.MEDIUM, RepairAction.PATCH),
    ]
    assert runner._parse_probe_output("[]", definition, [1], 0) == []
    with pytest.raises(ValueError, match="no parseable issues"):
        runner._parse_probe_output(json.dumps({"issues": [rows[1]]}), definition, [1], 0)


def test_non_object_triage_response_keeps_open_issues():
    client = Mock()
    client.call_text.side_effect = ["[]", '{"issues": []}']
    runner = ProbeRunner(client, ExperimentConfig(run_id="test", models=ModelConfig(default="model")))
    issue = Issue(
        issue_id="open-finding", rubric_id="D04", issue_type="chart_misinterpretation",
        severity="major", affected_slides=[1], evidence=IssueEvidence(description="Legend differs from source"),
    )
    issues = runner.run_probe("D04", [1], [], previous_issues=[issue], turn_index=1)
    assert [(item.issue_id, item.status) for item in issues] == [("open-finding", IssueStatus.OPEN)]


def test_unconfirmed_triage_does_not_invent_a_verdict():
    checked = Issue(
        issue_id="old", rubric_id="D04", issue_type="chart_misinterpretation", severity="major",
        evidence=IssueEvidence(description="还在"), status=IssueStatus.RESOLVED, last_triaged_turn=1,
    )
    skipped = Issue(
        issue_id="missed", rubric_id="D04", issue_type="chart_misinterpretation", severity="major",
        evidence=IssueEvidence(description="没复核到"),
    )
    fresh = Issue(
        issue_id="new", rubric_id="D04", issue_type="chart_misinterpretation", severity="major",
        evidence=IssueEvidence(description="新问题"),
    )
    found, triage = partition_probe_issues([checked, skipped, fresh], {"old", "missed"})
    assert [item.issue_id for item in found] == ["new"]
    assert triage == [{"issue_id": "old", "verdict": "resolved", "evidence": "还在", "severity": "major"}]


def test_acceptance_is_committed_before_the_fresh_scan(monkeypatch):
    client = Mock()
    order = []

    def call_text(**kwargs):
        order.append("fresh")
        raise RuntimeError("bad object_refs")

    client.call_text.side_effect = call_text
    runner = ProbeRunner(client, ExperimentConfig(run_id="test", models=ModelConfig(default="model")))
    issue = Issue(
        issue_id="old", rubric_id="B10", issue_type="missing_data_visualization", severity="major",
        evidence=IssueEvidence(description="Missing chart"),
    )
    resolved = Issue(
        issue_id="old", rubric_id="B10", issue_type="missing_data_visualization", severity="major",
        evidence=IssueEvidence(description="Missing chart"), status=IssueStatus.RESOLVED, last_triaged_turn=1,
    )

    def triage(*args, **kwargs):
        order.append("triage")
        return [resolved]

    committed = {}

    def on_triaged(issues):
        order.append("commit")
        committed["ids"] = [item.issue_id for item in issues]

    monkeypatch.setattr(runner, "_triage_previous", triage)
    monkeypatch.setattr(runner, "_build_user_content", lambda *args: "Slide evidence")

    returned = runner.run_probe(
        "B10", [1], [], previous_issues=[issue], turn_index=1, on_triaged=on_triaged,
    )

    assert order == ["triage", "commit", "fresh"]
    assert committed["ids"] == ["old"]
    assert [item.issue_id for item in returned] == ["old"]


def test_failed_fresh_scan_keeps_the_committed_acceptance():
    record = {"issues": [{"issue_id": "untrusted"}]}
    resolved = Issue(
        issue_id="old", rubric_id="B07", issue_type="form_misfit", severity="minor",
        evidence=IssueEvidence(description="numbered badges"), status=IssueStatus.RESOLVED, last_triaged_turn=2,
    )
    commit_probe_triage(record, [resolved], {"old"})
    try:
        raise RuntimeError("Probe request failed or returned invalid output; not a pass")
    except Exception as error:
        abandon_fresh_scan(record, error)

    assert record["issues"] == []
    assert record["status"] == "error"
    assert "not a pass" in record["reason"]
    assert record["triage"] == [
        {"issue_id": "old", "verdict": "resolved", "evidence": "numbered badges", "severity": "minor"},
    ]


def test_verdict_payload_is_separate_from_a_fresh_probe_reply():
    raw = json.dumps({"previous_issue_verdicts": [{"issue_id": "old", "verdict": "PERSISTED", "reasoning": "仍在"}]})
    assert validate_verdict_output(raw)["previous_issue_verdicts"][0]["issue_id"] == "old"
    with pytest.raises(Exception):
        validate_verdict_output(json.dumps({"probe_id": "D04", "issues": []}))
