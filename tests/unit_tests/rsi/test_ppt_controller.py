"""User gates, final validation, recovery and stopping behavior."""

import asyncio
import json
import sys
from threading import Event, Timer
from zipfile import ZipFile

import pytest
from filelock import Timeout

from openjiuwen.rsi.artifact_rsi.ppt_opt import cancel_task, confirm_brief, revise_brief
from openjiuwen.rsi.artifact_rsi.ppt_opt.schema.brief import PptTaskSpec
from openjiuwen.rsi.artifact_rsi.ppt_opt.budget import budget_scope, current_budget
from openjiuwen.rsi.artifact_rsi.ppt_opt.flow import BriefTurn, report_from_review, run_rounds
from openjiuwen.rsi.artifact_rsi.ppt_opt.versions import ArtifactRecord, ExecutionReport, SkillResult, commit_run
from tests.unit_tests.rsi.ppt_plan_fixture import plan_deck
from openjiuwen.rsi.artifact_rsi.ppt_opt.flow.state import FlowConfig, load_task, write_json


def artifact(number):
    return SkillResult(
        request_id="fixture",
        status="success",
        execution=ExecutionReport(summary="ok"),
        artifact=ArtifactRecord(
            artifact_id=f"ppt-v{number}", version=f"V{number}", file_uri=f"artifact://ppt-v{number}"
        ),
    )


def callbacks(passes_at=1):
    seen = []

    async def align(text, root, model):
        seen.append("align")
        return BriefTurn(brief=PptTaskSpec(topic=text))

    async def generate(brief, root, model):
        seen.append("generate")
        return artifact(0)

    async def evaluate(*args):
        seen.append(f"evaluate:{args[4]}")
        number = int(args[4].split("v")[-1])
        payload = {"status": "passed" if number >= passes_at else "failed", "issues": []}
        if number < passes_at:
            payload["issues"] = [
                {
                    "probe_id": "C01",
                    "severity": "major",
                    "affected_slides": [1],
                    "evidence": {"description": "missing section"},
                    "suggestion": "add section",
                }
            ]
        return report_from_review(payload, args[4], args[5])

    async def modify(plan, pptx, root, request_id, model):
        seen.append("modify")
        return artifact(int(request_id.split("-")[-1]))

    return dict(
        align_brief=align,
        generate_deck=generate,
        evaluate_deck=evaluate,
        modify_deck=modify,
        plan_deck=plan_deck,
    ), seen


def run(root, options, **kwargs):
    return asyncio.run(run_rounds("test topic", workspace=root, **options, **kwargs))


def confirmed(root, options, **kwargs):
    waiting = run(root, options, **kwargs)
    assert waiting.status == "WAIT_USER"
    confirm_brief(root, waiting.brief_revision)
    return run(root, options, **kwargs)


def test_confirm_then_final_modification_is_reviewed(tmp_path):
    options, seen = callbacks()
    result = confirmed(tmp_path, options, rounds=1)
    assert result.status == "COMPLETED"
    assert seen == ["align", "generate", "evaluate:ppt-v0", "modify", "evaluate:ppt-v1"]
    assert result.artifact.artifact.artifact_id == "ppt-v1"
    assert result.artifact_reviewed
    assert result.artifact_qualified
    assert (tmp_path / "rounds/2/evaluation_report.json").exists()
    with pytest.raises(ValueError, match="后续内容反馈"):
        revise_brief(tmp_path, 1, "change")
    assert run(tmp_path, options).status == "COMPLETED"
    assert seen.count("generate") == 1


def test_revision_resets_deadline_and_rejects_old_revision(monkeypatch, tmp_path):
    clock = [100.0]
    monkeypatch.setattr("openjiuwen.rsi.artifact_rsi.ppt_opt.flow.time.time", lambda: clock[0])
    options, seen = callbacks()
    first = run(tmp_path, options)
    assert first.brief_deadline == 280
    clock[0] = 200
    revise_brief(tmp_path, first.brief_revision, "more technical")
    second = run(tmp_path, options)
    assert second.brief_revision == 2
    assert second.brief_deadline == 380
    assert "more technical" in second.brief.topic
    with pytest.raises(ValueError, match="过期"):
        confirm_brief(tmp_path, first.brief_revision)
    assert "generate" not in seen


def test_timeout_confirmation_survives_restart(monkeypatch, tmp_path):
    clock = [100.0]
    monkeypatch.setattr("openjiuwen.rsi.artifact_rsi.ppt_opt.flow.time.time", lambda: clock[0])
    options, seen = callbacks(0)
    first = run(tmp_path, options)
    clock[0] = 279
    assert run(tmp_path, options).brief_deadline == first.brief_deadline
    assert "generate" not in seen
    clock[0] = 280
    result = run(tmp_path, options)
    assert result.status == "COMPLETED"
    assert result.task["brief_confirmation"]["source"] == "timeout"


def test_clarification_does_not_auto_confirm(tmp_path):
    options, seen = callbacks()

    async def clarify(*args):
        return BriefTurn(question="Which topic?")

    options["align_brief"] = clarify
    result = run(tmp_path, options)
    assert result.wait_reason == "clarification"
    assert result.brief_deadline is None
    with pytest.raises(ValueError, match="关键输入"):
        confirm_brief(tmp_path, 0)
    revise_brief(tmp_path, 0, "topic supplied")
    assert load_task(tmp_path)["status"] == "BRIEF_ALIGN"
    assert not seen


def test_legacy_token_limit_does_not_stop_optimization(tmp_path):
    options, seen = callbacks()

    async def generate(*args):
        budget = current_budget()
        budget.finish(budget.begin(), {"total_tokens": 200000})
        return artifact(0)

    options["generate_deck"] = generate
    result = confirmed(tmp_path, options, config=FlowConfig(max_tokens=10))
    assert result.status == "COMPLETED"
    assert result.task["budget"]["used_tokens"] == 200000
    assert result.task["budget"]["max_tokens"] is None
    assert result.task["config"]["max_tokens"] is None
    assert result.artifact_reviewed
    assert result.artifact_qualified
    assert "evaluate:ppt-v1" in seen


def test_missing_usage_does_not_block_delivery(tmp_path):
    options, _ = callbacks(0)

    async def generate(*args):
        budget = current_budget()
        budget.finish(budget.begin(), None)
        return artifact(0)

    options["generate_deck"] = generate
    result = confirmed(tmp_path, options)
    assert result.status == "COMPLETED"
    assert not result.task["budget"]["complete"]


def test_empty_plan_is_not_success(tmp_path):
    options, _ = callbacks()

    async def evaluate(*args):
        return report_from_review({"status": "incomplete", "issues": []}, args[4], args[5])

    options["evaluate_deck"] = evaluate
    result = confirmed(tmp_path, options)
    assert result.status == "STOPPED"
    assert "没有可执行" in result.stop_reason


def test_stagnation_keeps_earlier_best(tmp_path):
    options, seen = callbacks(10)
    result = confirmed(tmp_path, options, rounds=5)
    assert result.status == "CONVERGED"
    assert result.task["current_iteration"] == 2
    assert result.artifact.artifact.artifact_id == "ppt-v0"
    assert seen.count("modify") == 2


def test_cancellation_and_exclusive_execution(tmp_path):
    options, seen = callbacks()
    run(tmp_path, options)
    from openjiuwen.rsi.artifact_rsi.ppt_opt.flow.state import task_lock

    with task_lock(tmp_path):
        with pytest.raises(Timeout):
            run(tmp_path, options)
    cancel_task(tmp_path)
    result = run(tmp_path, options)
    assert result.status == "STOPPED"
    assert result.stop_reason == "用户终止"
    assert "generate" not in seen


def test_cancellation_during_passing_review_stops_task(tmp_path):
    options, seen = callbacks(passes_at=0)
    evaluate = options["evaluate_deck"]

    async def evaluate_then_cancel(*args):
        report = await evaluate(*args)
        cancel_task(tmp_path)
        return report

    options["evaluate_deck"] = evaluate_then_cancel
    result = confirmed(tmp_path, options)

    assert result.status == "STOPPED"
    assert result.stop_reason == "用户终止"
    assert result.artifact_qualified
    assert seen == ["align", "generate", "evaluate:ppt-v0"]


def test_interrupted_generation_recovers_committed_artifact(tmp_path):
    options, seen = callbacks(0)
    waiting = run(tmp_path, options)
    confirm_brief(tmp_path, waiting.brief_revision)
    task = load_task(tmp_path)
    task.update(status="GENERATE", inflight="generate")
    write_json(tmp_path / "task.json", task)
    path = tmp_path / "artifacts/ppt-v0.pptx"
    path.parent.mkdir()
    path.write_bytes(b"fixture")
    commit_run(
        tmp_path,
        request_id="flow-generate",
        operation="generate",
        status="success",
        artifact_id="ppt-v0",
        version="V0",
        file_uri="artifact://ppt-v0",
    )
    result = run(tmp_path, options)
    assert result.status == "COMPLETED"
    assert "generate" not in seen


def test_interrupted_generation_does_not_blindly_repeat(tmp_path):
    options, seen = callbacks()
    waiting = run(tmp_path, options)
    confirm_brief(tmp_path, waiting.brief_revision)
    task = load_task(tmp_path)
    task.update(status="GENERATE", inflight="generate")
    write_json(tmp_path / "task.json", task)
    result = run(tmp_path, options)
    assert result.status == "STOPPED"
    assert "结果不明" in result.stop_reason
    assert "generate" not in seen


def test_swarm_resume_retries_uncommitted_generation(tmp_path):
    options, seen = callbacks(0)
    waiting = run(tmp_path, options, recover_interrupted=True)
    confirm_brief(tmp_path, waiting.brief_revision)
    task = load_task(tmp_path)
    task.update(status="GENERATE", inflight="generate", inflight_index_size=0)
    write_json(tmp_path / "task.json", task)

    assert run(tmp_path, options, recover_interrupted=True).status == "COMPLETED"
    assert seen == ["align", "generate", "evaluate:ppt-v0"]


def test_swarm_resume_finishes_publication_after_process_exit(tmp_path):
    options, seen = callbacks(0)
    waiting = run(tmp_path, options, recover_interrupted=True)
    confirm_brief(tmp_path, waiting.brief_revision)
    task = load_task(tmp_path)
    task.update(status="GENERATE", inflight="generate", inflight_index_size=0)
    write_json(tmp_path / "task.json", task)
    attempt_id = "a" * 32
    attempt = tmp_path / "attempts" / attempt_id
    attempt.mkdir(parents=True)
    with ZipFile(attempt / "deck.pptx", "w") as deck:
        deck.writestr("ppt/presentation.xml", "<presentation/>")
    # The process exited after moving the source pages, but before publishing the deck.
    (tmp_path / "artifacts" / "ppt-v0" / "pages").mkdir(parents=True)
    write_json(tmp_path / "pending_publication.json", {
        "attempt": attempt_id, "request_id": "flow-generate", "operation": "generate",
        "plan_id": "", "artifact_id": "ppt-v0", "version": "V0", "file_uri": "artifact://ppt-v0",
    })

    assert run(tmp_path, options, recover_interrupted=True).status == "COMPLETED"
    assert run(tmp_path, options, recover_interrupted=True).status == "COMPLETED"
    assert seen == ["align", "evaluate:ppt-v0"]
    index = json.loads((tmp_path / "artifact_index.json").read_text(encoding="utf-8"))
    assert [entry["artifact_id"] for entry in index["runs"]] == ["ppt-v0"]
    assert index["next_version"] == 1


def test_unreconcilable_publication_clears_marker_and_stops(tmp_path):
    options, seen = callbacks(0)
    waiting = run(tmp_path, options, recover_interrupted=True)
    confirm_brief(tmp_path, waiting.brief_revision)
    task = load_task(tmp_path)
    task.update(status="GENERATE", inflight="generate", inflight_index_size=0)
    write_json(tmp_path / "task.json", task)
    write_json(tmp_path / "pending_publication.json", {
        "attempt": "b" * 32, "request_id": "flow-generate", "operation": "generate",
        "plan_id": "", "artifact_id": "ppt-v0", "version": "V0", "file_uri": "artifact://ppt-v0",
    })

    result = run(tmp_path, options, recover_interrupted=True)
    assert result.status == "STOPPED"
    assert "Cannot reconcile PPT publication" in result.stop_reason
    assert not (tmp_path / "pending_publication.json").exists()
    # The abandoned marker must not fail every later resume on the same record.
    assert run(tmp_path, options, recover_interrupted=True).status == "STOPPED"
    assert seen == ["align"]


def test_resume_reuses_an_earlier_review_when_the_current_deck_is_missing(tmp_path):
    options, seen = callbacks(0)
    waiting = run(tmp_path, options, recover_interrupted=True)
    confirm_brief(tmp_path, waiting.brief_revision)
    task = load_task(tmp_path)
    previous = artifact(0).artifact.model_dump()
    task.update(
        status="RENDER", current_iteration=1, current_artifact=artifact(1).artifact.model_dump(),
        versions={"ppt-v0": {"artifact": previous}},
    )
    write_json(tmp_path / "task.json", task)
    deck = tmp_path / "artifacts" / "ppt-v0.pptx"
    deck.parent.mkdir()
    with ZipFile(deck, "w") as archive:
        archive.writestr("ppt/presentation.xml", "<presentation/>")
    report = report_from_review({"status": "passed", "issues": []}, "ppt-v0", "existing-review")
    write_json(tmp_path / "rounds" / "1" / "evaluation_report.json", report.model_dump())

    result = run(tmp_path, options, recover_interrupted=True)
    assert result.status == "COMPLETED"
    assert result.artifact.artifact.artifact_id == "ppt-v0"
    assert seen == ["align"]


def test_resume_regenerates_when_the_task_has_no_versions_map(tmp_path):
    options, seen = callbacks(0)
    waiting = run(tmp_path, options, recover_interrupted=True)
    confirm_brief(tmp_path, waiting.brief_revision)
    task = load_task(tmp_path)
    task.update(status="RENDER", current_iteration=1, current_artifact=artifact(1).artifact.model_dump())
    task.pop("versions", None)
    write_json(tmp_path / "task.json", task)
    deck = tmp_path / "artifacts" / "ppt-v0.pptx"
    deck.parent.mkdir()
    with ZipFile(deck, "w") as archive:
        archive.writestr("ppt/presentation.xml", "<presentation/>")
    report = report_from_review({"status": "passed", "issues": []}, "ppt-v0", "existing-review")
    write_json(tmp_path / "rounds" / "1" / "evaluation_report.json", report.model_dump())

    result = run(tmp_path, options, recover_interrupted=True)
    assert result.status == "COMPLETED"
    assert seen == ["align", "generate", "evaluate:ppt-v0"]


def test_stop_interrupts_probe_subprocess(tmp_path):
    from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.coordinator import _run_probe_worker

    stop = Event()
    timer = Timer(1, stop.set)
    timer.start()
    try:
        with budget_scope(None, stop_event=stop), (tmp_path / "worker.log").open("w") as log:
            with pytest.raises(InterruptedError, match="PPT evaluation stopped"):
                _run_probe_worker([sys.executable, "-c", "import time; time.sleep(30)"], log, 6)
    finally:
        timer.cancel()


@pytest.mark.asyncio
async def test_cancelled_generation_can_resume_same_workspace(tmp_path):
    options, seen = callbacks(0)
    waiting = await run_rounds("test topic", workspace=tmp_path, **options, recover_interrupted=True)
    confirm_brief(tmp_path, waiting.brief_revision)
    started = asyncio.Event()

    async def interrupted(*args):
        started.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(run_rounds(
        "test topic", workspace=tmp_path, **{**options, "generate_deck": interrupted}, recover_interrupted=True,
    ))
    await asyncio.wait_for(started.wait(), 3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    saved = load_task(tmp_path)
    assert (saved["status"], saved["inflight"]) == ("GENERATE", "generate")
    assert saved["budget"]["active_since"] is None

    result = await run_rounds("test topic", workspace=tmp_path, **options, recover_interrupted=True)
    assert result.status == "COMPLETED"
    assert seen == ["align", "generate", "evaluate:ppt-v0"]


def test_retries_are_bounded(tmp_path):
    options, seen = callbacks()

    async def evaluate(*args):
        seen.append("failure")
        raise ConnectionError("temporarily unavailable")

    options["evaluate_deck"] = evaluate
    result = confirmed(tmp_path, options)
    assert result.status == "STOPPED"
    assert seen.count("failure") == 2
    assert any(item["to"] == "RECOVERY" for item in result.task["history"])


def test_real_score_regression_keeps_best(tmp_path):
    options, _ = callbacks()

    async def evaluate(*args):
        report = report_from_review({"status": "failed", "issues": []}, args[4], args[5])
        # Keep an actionable issue and provide actual evaluator scores.
        report.issues = report_from_review(
            {"status": "failed", "issues": [{"probe_id": "C01", "severity": "major", "affected_slides": [1]}]},
            args[4],
            args[5],
        ).issues
        report.score_is_measured = True
        report.overall.total_score = 80 if args[4] == "ppt-v0" else 60
        report.regression_check.passed = args[4] == "ppt-v0"
        return report

    options["evaluate_deck"] = evaluate
    result = confirmed(tmp_path, options, rounds=1)
    assert result.status == "STOPPED"
    assert result.task["current_artifact"]["artifact_id"] == "ppt-v1"
    assert result.artifact.artifact.artifact_id == "ppt-v0"


def test_generation_timeout_is_not_reissued(tmp_path):
    options, seen = callbacks()

    async def generate(*args):
        seen.append("slow generation")
        raise TimeoutError("generation timed out")

    options["generate_deck"] = generate
    result = confirmed(tmp_path, options)
    assert result.status == "STOPPED"
    assert seen.count("slow generation") == 1


def test_unknown_hard_constraint_cannot_complete(tmp_path):
    from openjiuwen.rsi.artifact_rsi.ppt_opt.schema.report import HardConstraintResult

    options, _ = callbacks(0)
    original = options["evaluate_deck"]

    async def evaluate(*args):
        report = await original(*args)
        report.hard_constraints = [
            HardConstraintResult(requirement_id="constraint", requirement="verify", status="uncertain")
        ]
        return report

    options["evaluate_deck"] = evaluate
    result = confirmed(tmp_path, options)
    assert result.status == "STOPPED"
