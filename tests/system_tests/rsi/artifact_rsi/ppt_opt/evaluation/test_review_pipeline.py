"""Filesystem and browser integration for public Review entry points."""

import json
from pathlib import Path

import pytest

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.rsi.artifact_rsi.ppt_opt import check_step, review_run
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.coordinator import DEFAULT_PROBES
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.editorial import EDITORIAL_PROBE_ID
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.snapshot import file_hash


def page(deck):
    return {"slide_id": 1, "html_path": str(deck / "slide_code/slide_01.html")}


def step_request(deck, output):
    return {
        "schema_version": "1.0",
        "step_id": "s1",
        "edit_kind": "layout",
        "before": page(deck),
        "candidate": page(deck),
        "semantic_base_html_path": page(deck)["html_path"],
        "output_dir": str(output),
    }


def test_off_is_incomplete_and_does_not_render(deck, tmp_path):
    result = review_run(deck, tmp_path / "off", {"mode": "off"})
    assert result["status"] == "incomplete"
    assert not result["coverage_complete"]
    assert json.loads(Path(result["report_path"]).read_text(encoding="utf-8")) == result


def test_bad_options_fail_before_output_creation(deck, tmp_path):
    output = tmp_path / "bad"
    with pytest.raises(BaseError):
        review_run(deck, output, {"probes": ["fake"]})
    assert not output.exists()


def test_missing_content_contract_rejected(deck, tmp_path):
    request = step_request(deck, tmp_path / "step")
    request["edit_kind"] = "content"
    with pytest.raises(BaseError):
        check_step(request)
    assert not Path(request["output_dir"]).exists()


def test_layout_step_reports_checks_and_preserves_input(deck, tmp_path, browser_available):
    original = file_hash(page(deck)["html_path"])
    step = check_step(step_request(deck, tmp_path / "step"))
    assert step["status"] == "passed", step
    assert file_hash(page(deck)["html_path"]) == original
    assert step["coverage_complete"]
    assert json.loads(Path(step["report_path"]).read_text(encoding="utf-8")) == step


def test_review_run_full_and_partial(deck, tmp_path, browser_available, passing_content):
    result = review_run(deck, tmp_path / "content")
    assert result["status"] == "passed", result
    assert {probe["probe_id"] for probe in result["probes"]} == {*DEFAULT_PROBES, EDITORIAL_PROBE_ID}
    partial = review_run(deck, tmp_path / "partial", {"probes": ["D01"]})
    assert partial["status"] == "incomplete", partial


def test_step_layout_cannot_change_text(deck, tmp_path, browser_available):
    request = step_request(deck, tmp_path / "step")
    candidate = tmp_path / "candidate.html"
    candidate.write_text(Path(page(deck)["html_path"]).read_text().replace("three", "four"))
    request["candidate"] = {"slide_id": 1, "html_path": str(candidate)}
    result = check_step(request)
    assert result["status"] == "failed", result


def test_content_contract_and_semantic_baseline(deck, tmp_path, browser_available):
    request = step_request(deck, tmp_path / "step")
    candidate = tmp_path / "candidate.html"
    candidate.write_text(Path(page(deck)["html_path"]).read_text().replace("three", "four"))
    contract = tmp_path / "contract.json"
    contract.write_text(json.dumps({"removed_tokens": {"three": 1}, "added_tokens": {"four": 1}}))
    request.update(
        edit_kind="content",
        candidate={"slide_id": 1, "html_path": str(candidate)},
        semantic_base_html_path=str(candidate),
        edit_contract_path=str(contract),
    )
    result = check_step(request)
    assert result["status"] == "passed", result


def test_evaluation_detects_original_input_mutation(deck, tmp_path, browser_available, passing_content, monkeypatch):
    from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation import worker

    run_worker = worker.run

    def mutating_worker(request):
        html = Path(page(deck)["html_path"])
        html.write_text(html.read_text() + "<!-- mutation -->")
        return run_worker(request)

    monkeypatch.setattr(worker, "run", mutating_worker)
    result = review_run(deck, tmp_path / "review")
    assert result["status"] == "incomplete", result
    assert any(probe["status"] == "error" and "changed" in probe["reason"] for probe in result["probes"])


def test_worker_timeout_is_incomplete(deck, tmp_path, browser_available, monkeypatch):
    import subprocess

    from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation import coordinator

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("worker", 1)

    monkeypatch.setattr(coordinator.subprocess, "run", timeout)
    result = review_run(deck, tmp_path / "content")
    assert result["status"] == "incomplete", result
    assert any(probe["status"] == "error" for probe in result["probes"])


def test_output_collision_rejected(deck, tmp_path):
    output = tmp_path / "existing"
    output.mkdir()
    with pytest.raises(BaseError):
        review_run(deck, output, {"mode": "off"})


def test_invalid_model_evidence_cannot_pass(deck, tmp_path, browser_available, passing_content, monkeypatch):
    from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation import model_client, worker

    # Restore the real response validation rather than the passing-content shortcut.
    def invalid_call(self, system, content):
        self.calls.append({"status": "error"})
        raise ValueError("Unknown object reference")

    monkeypatch.setattr(worker.LoggedProbeClient, "_call_once", invalid_call)
    monkeypatch.setattr(model_client, "get_client", lambda api: object())
    result = review_run(deck, tmp_path / "content")
    assert result["status"] == "incomplete", result
    assert not result["coverage_complete"]


def test_approved_reference_reaches_scoped_probes_and_invalidates_cache(
    deck, tmp_path, browser_available, passing_content, monkeypatch,
):
    from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation import worker

    approved_file = deck / "source_pack" / "approved_content.json"
    approved = {
        "outline": {"revision": 2, "slides": [{"index": 1, "title": "Approved outline"}]},
        "content": {"revision": 3, "pages": [
            {"index": 1, "title": "Approved cover", "body": "First page claim"},
            {"index": 2, "title": "Approved missing section", "body": "Second page claim"},
        ]},
    }
    approved_file.write_text(json.dumps(approved), encoding="utf-8")
    calls = {}
    respond = worker.LoggedProbeClient._call_once

    def capture(client, system, content):
        calls[client.probe_id] = (system, worker._message_text(content))
        return respond(client, system, content)

    monkeypatch.setattr(worker.LoggedProbeClient, "_call_once", capture)
    options = {"probes": ["C01", "C02", "D01"]}
    first = review_run(deck, tmp_path / "first", options)
    for probe in options["probes"]:
        assert "Approved outline" in calls[probe][0]
        assert "First page claim" in calls[probe][0]
    assert "Approved missing section" in calls["C01"][0]
    assert "Approved missing section" not in calls["C02"][0]
    assert "First page claim" not in calls["D01"][1]

    calls.clear()
    same = review_run(deck, tmp_path / "same", options, baseline=first)
    assert not calls
    assert same["context_sha256"] == first["context_sha256"]

    approved["content"]["pages"][0]["body"] = "Updated claim"
    approved_file.write_text(json.dumps(approved), encoding="utf-8")
    changed = review_run(deck, tmp_path / "changed", options, baseline=first)
    assert changed["context_sha256"] != first["context_sha256"]
    assert "Updated claim" in calls["C02"][0]


def test_real_worker_starts_without_redeck_checkout(deck, tmp_path, browser_available, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-not-a-real-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:1/v1")
    result = review_run(deck, tmp_path / "isolated", {"probes": ["D01"], "timeout": 120})
    assert result["status"] == "incomplete"
    worker_result = Path(result["report_path"]).parent / "result.json"
    assert worker_result.is_file(), (Path(result["report_path"]).parent / "worker.log").read_text()
    assert json.loads(worker_result.read_text())["probes"][0]["status"] == "error"
