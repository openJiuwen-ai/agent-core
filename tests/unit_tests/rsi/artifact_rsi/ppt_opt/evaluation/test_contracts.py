"""Deterministic evidence and coverage contract tests."""

import json

import pytest

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.contracts import (
    summarize_records,
    validate_observation_refs,
    validate_probe_output,
)
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.coordinator import DEFAULT_PROBES, summarize_review
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.models import PageInput, StepInput
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.regression import rendered_edit_matches


@pytest.mark.parametrize(
    "status,complete,expected",
    [
        ("passed", True, "passed"),
        ("error", False, "incomplete"),
        ("not_run", False, "incomplete"),
        ("skipped", False, "incomplete"),
    ],
)
def test_empty_issues_need_complete_execution(status, complete, expected):
    report = summarize_records([{"status": status, "issues": []}], complete)
    assert report["status"] == expected


def test_confirmed_and_unconfirmed_findings_differ():
    assert summarize_records([{"issues": [{"observation_status": "anchored"}]}], True)["status"] == "failed"
    assert summarize_records([{"issues": [{"observation_status": "unconfirmed"}]}], True)["status"] == "incomplete"


def test_partial_probes_never_complete():
    records = [{"probe_id": probe, "status": "passed", "issues": []} for probe in DEFAULT_PROBES]
    assert summarize_review(records, DEFAULT_PROBES)["coverage_complete"]
    assert not summarize_review(records[:-1], DEFAULT_PROBES[:-1])["coverage_complete"]


@pytest.mark.parametrize(
    "payload",
    [
        {"probe_id": "D02", "issues": []},
        {"probe_id": "C01", "issues": [{"affected_slides": [2], "severity": "major", "evidence": "x"}]},
        {"probe_id": "C01", "issues": [{"affected_slides": [1], "severity": "low", "evidence": "x"}]},
    ],
)
def test_invalid_probe_output_rejected(payload):
    with pytest.raises(BaseError):
        validate_probe_output(json.dumps(payload), "C01", [1])


def test_fabricated_object_reference_rejected():
    page = {"slide_id": 1, "objects": [{"object_id": "real"}]}
    issue = {"affected_slides": [1], "evidence": {"description": "claim", "object_refs": ["fake"]}}
    with pytest.raises(BaseError):
        validate_observation_refs({"issues": [issue]}, [page])


@pytest.mark.parametrize("slide_id", [True, 0, -1, "1"])
def test_page_ids_are_strict_positive_integers(slide_id):
    with pytest.raises(ValueError):
        PageInput(slide_id=slide_id, html_path="page.html")


def test_unknown_request_field_rejected():
    with pytest.raises(ValueError):
        StepInput.model_validate({"schema_version": "1.0", "unexpected": True})


def test_rendered_content_must_match_token_contract():
    before = {"objects": [{"text_content": "alpha beta"}]}
    after = {"objects": [{"text_content": "alpha gamma"}]}
    assert rendered_edit_matches(before, after, {"removed_tokens": {"beta": 1}, "added_tokens": {"gamma": 1}})
    assert not rendered_edit_matches(before, after, {"removed_tokens": {}, "added_tokens": {}})
