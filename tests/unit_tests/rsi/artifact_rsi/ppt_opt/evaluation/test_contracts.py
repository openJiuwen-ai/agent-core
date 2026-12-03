"""Deterministic evidence and coverage contract tests."""

import base64
import json
from io import BytesIO

import pytest
from PIL import Image, ImageDraw

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation._source.modules.evaluators.eval_tools import (
    lookup_table,
    search_source,
)
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation._source.schemas.evidence import (
    EvidenceChunk,
    EvidenceState,
    TableRef,
)
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation._source.schemas.issue_types import (
    PROBE_REGISTRY,
    get_atomic_check_registry,
)
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation._source.utils.image_ops import image_to_base64
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.contracts import (
    summarize_records,
    validate_observation_refs,
    validate_probe_output,
)
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.coordinator import (
    DEFAULT_PROBES,
    ROOT,
    SUPPORTED_PROBES,
    summarize_review,
)
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.models import PageInput, StepInput
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.regression import rendered_edit_matches


def test_fixed_probe_definitions_and_rubrics_match_public_options():
    assert PROBE_REGISTRY.keys() == SUPPORTED_PROBES
    assert set(get_atomic_check_registry().values()) == SUPPORTED_PROBES
    probe_dir = ROOT / "_source/prompts/probes"
    expected = {definition.probe_file for definition in PROBE_REGISTRY.values()}
    assert {path.name for path in probe_dir.glob("*.md")} == expected


def test_chinese_source_and_table_queries_find_relevant_evidence():
    evidence = EvidenceState(
        chunks=[
            EvidenceChunk(chunk_id="revenue", source_file="paper.md", content="营业收入同比增长", chunk_type="text"),
            EvidenceChunk(chunk_id="weather", source_file="paper.md", content="天气晴朗", chunk_type="text"),
        ],
        tables=[TableRef(table_id="results", source_file="paper.md", caption="利润率变化", headers=["利润率"])],
    )
    result = search_source("营业收入", evidence)
    assert "[revenue]" in result and "[weather]" not in result
    assert "[results]" in lookup_table("利润率", evidence)
    assert "No results" in search_source("！", evidence)


@pytest.mark.parametrize("mode", ["RGB", "P", "LA"])
def test_full_slide_image_encoding_preserves_small_text(mode, tmp_path):
    image = Image.new("RGB", (80, 40), "white")
    ImageDraw.Draw(image).text((2, 2), "Thin 12 px text", fill="black")
    source = image.convert(mode)
    screenshot = tmp_path / "slide.png"
    source.save(screenshot)
    mime, payload = image_to_base64(screenshot).split(",", 1)
    assert mime == "data:image/png;base64"
    with Image.open(BytesIO(base64.b64decode(payload))) as decoded:
        assert decoded.size == source.size
        assert decoded.convert("RGBA").tobytes() == source.convert("RGBA").tobytes()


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
