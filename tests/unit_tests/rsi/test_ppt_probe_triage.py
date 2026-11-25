"""Content probes recheck their own open issues before reporting new ones."""

import json

import pytest

from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation._source.schemas.common import IssueStatus
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation._source.schemas.issue import Issue, IssueEvidence
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation._source.schemas.issue_types import PROBE_REGISTRY
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.worker import (
    issues_for_probe,
    partition_probe_issues,
    validate_verdict_output,
)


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
    assert triage == [{"issue_id": "old", "verdict": "resolved", "evidence": "还在"}]


def test_verdict_payload_is_separate_from_a_fresh_probe_reply():
    raw = json.dumps({"previous_issue_verdicts": [{"issue_id": "old", "verdict": "PERSISTED", "reasoning": "仍在"}]})
    assert validate_verdict_output(raw)["previous_issue_verdicts"][0]["issue_id"] == "old"
    with pytest.raises(Exception):
        validate_verdict_output(json.dumps({"probe_id": "D04", "issues": []}))
