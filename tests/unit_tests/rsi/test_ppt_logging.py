"""Flow log contracts: isolated sinks, bounded findings and nonfatal failures."""

import asyncio
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from openjiuwen.rsi.artifact_rsi.ppt_opt import (
    FlowConfig,
    PptLoggingConfig,
    check_step,
    confirm_brief,
    logging_scope,
    review_run,
    revise_brief,
    run_rounds,
)
from openjiuwen.rsi.artifact_rsi.ppt_opt.schema.brief import PptTaskSpec
from openjiuwen.rsi.artifact_rsi.ppt_opt.flow import BriefTurn, report_from_review
from openjiuwen.rsi.artifact_rsi.ppt_opt.logging import log_event, log_issues
from openjiuwen.rsi.artifact_rsi.ppt_opt.versions.schema import ArtifactRecord, ExecutionReport, SkillResult
from tests.unit_tests.rsi.ppt_plan_fixture import plan_deck


def records(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def events(path):
    return [row["metadata"]["event"] for row in records(path)]


def test_flow_wait_confirm_resume_and_finish(tmp_path):
    async def align(*args):
        return BriefTurn(brief=PptTaskSpec(topic="test", audience="students"))

    async def generate(*args):
        return SkillResult(
            request_id="fixture",
            status="success",
            execution=ExecutionReport(summary="ok"),
            artifact=ArtifactRecord(artifact_id="ppt-v0", version="V0", file_uri="artifact://ppt-v0"),
        )

    async def evaluate(*args):
        return report_from_review({"status": "passed", "issues": []}, args[4], args[5])

    async def run():
        kwargs = dict(workspace=tmp_path, align_brief=align, generate_deck=generate, evaluate_deck=evaluate)
        waiting = await run_rounds("test", **kwargs)
        path = tmp_path / "logs/pipeline.log"
        first = events(path)
        assert (
            first.index("run_rounds.start")
            < first.index("brief.completed")
            < first.index("brief.confirmation_required")
        )
        assert "run_rounds.return" in first
        assert "task.end" not in first
        confirm_brief(tmp_path, waiting.brief_revision)
        result = await run_rounds("test", **kwargs)
        assert result.status == "COMPLETED"
        logged = events(path)
        assert logged.count("run_rounds.start") == 2
        assert logged.count("brief.confirmed") == 1
        assert logged.count("task.end") == 1
        assert logged.count("issue_list") == 1
        assert "check_step.start" not in logged
        assert records(path)[0]["timestamp"].endswith("+08:00")
        assert any(row["metadata"].get("task_id") == result.task["task_id"] for row in records(path))
        # Fetching a terminal result appends invocation records, not another task.end.
        await run_rounds("test", **kwargs)
        assert events(path).count("task.end") == 1

    asyncio.run(run())


def test_brief_revision_timeout_and_rejected_confirmation(monkeypatch, tmp_path):
    clock = [100.0]
    monkeypatch.setattr("openjiuwen.rsi.artifact_rsi.ppt_opt.flow.time.time", lambda: clock[0])

    async def align(*args):
        return BriefTurn(brief=PptTaskSpec(topic="test"))

    async def fail(*args):
        raise ValueError("cannot generate")

    async def run():
        kwargs = dict(workspace=tmp_path, align_brief=align, generate_deck=fail)
        first = await run_rounds("test", **kwargs)
        revise_brief(tmp_path, first.brief_revision, "change")
        second = await run_rounds("test", **kwargs)
        with pytest.raises(ValueError):
            confirm_brief(tmp_path, first.brief_revision)
        clock[0] = second.brief_deadline
        result = await run_rounds("test", **kwargs)
        assert result.status == "STOPPED"

    asyncio.run(run())
    rows = records(tmp_path / "logs/pipeline.log")
    assert "brief.revision_requested" in events(tmp_path / "logs/pipeline.log")
    assert any(row["metadata"].get("source") == "timeout" for row in rows)
    assert any(row["metadata"]["event"] == "confirm_brief.error" for row in rows)
    assert any(row["metadata"].get("exception_type") == "ValueError" and row["metadata"].get("stack") for row in rows)


def test_findings_are_not_dropped_and_are_redacted(monkeypatch, tmp_path):
    secret = "private-model-value"
    monkeypatch.setenv("OPENAI_API_KEY", secret)
    with logging_scope(tmp_path, config=PptLoggingConfig(max_field_chars=100), secrets=("not-in-environment",)):
        log_issues(
            {
                "coverage_complete": False,
                "report_path": "/report.json",
                "issues": [
                    {
                        "issue_id": f"issue-{i}",
                        "severity": "major",
                        "affected_slides": [i],
                        "description": secret + " not-in-environment " + "x" * 500,
                        "suggestion": "fix",
                    }
                    for i in range(40)
                ],
            }
        )
        log_event("test", "safe", nested={"api_key": secret, "password": "hidden"}, prompt="private prompt")
    path = tmp_path / "logs/pipeline.log"
    text = path.read_text(encoding="utf-8")
    assert secret not in text and "not-in-environment" not in text
    assert "hidden" not in text and "private prompt" not in text
    rows = records(path)
    items = [row["metadata"] for row in rows if row["metadata"]["event"] == "issue.item"]
    assert len(items) == 40
    assert items[0]["description"]["truncated"]
    assert all(
        row["metadata"].get("report_path") == "/report.json" for row in rows if row["metadata"]["event"] == "issue.item"
    )


def test_empty_findings_are_explicit(tmp_path):
    with logging_scope(tmp_path):
        log_issues({"issues": []})
    assert records(tmp_path / "logs/pipeline.log")[0]["metadata"]["issue_count"] == 0


def test_incomplete_checks_include_reason_and_report_path(tmp_path):
    with logging_scope(tmp_path):
        log_issues(
            {
                "coverage_complete": False,
                "report_path": "report.json",
                "probes": [{"probe_id": "C01", "status": "incomplete", "reason": "source missing"}],
            }
        )
    rows = records(tmp_path / "logs/pipeline.log")
    pending = next(row["metadata"] for row in rows if row["metadata"]["event"] == "check.unresolved")
    assert pending["reason"] == "source missing"
    assert pending["report_path"] == "report.json"


@pytest.mark.parametrize("backend", ["default", "loguru"])
def test_core_backend_reset_and_switch(backend, tmp_path):
    from openjiuwen.core.common.logging import LogManager
    from openjiuwen.core.common.logging.log_config import configure_log_config, log_config

    snapshot = log_config.get_snapshot()
    LogManager.reset()
    try:
        if backend == "loguru":
            configure_log_config(
                {
                    "backend": "loguru",
                    "defaults": {"level": "INFO"},
                    "sinks": {"host": {"target": str(tmp_path / "host.log"), "serialize": False}},
                    "routes": {"*": ["host"]},
                }
            )
        LogManager.initialize()
        with logging_scope(tmp_path):
            log_event("backend", "first")
        LogManager.reset()
        LogManager.initialize()
        with logging_scope(tmp_path):
            log_event("backend", "second")
        assert [row["message"] for row in records(tmp_path / "logs/pipeline.log")] == ["first", "second"]
    finally:
        configure_log_config(snapshot)


def test_async_and_thread_context_isolation(tmp_path):
    async def task(name):
        with logging_scope(tmp_path / name, task_id=name):
            log_event("before", "start")
            await asyncio.sleep(0)
            await asyncio.to_thread(log_event, "thread", "thread event")
            with logging_scope(tmp_path / "ignored", stage="nested"):
                log_event("nested", "nested event")

    async def run():
        await asyncio.gather(task("one"), task("two"))

    asyncio.run(run())
    for name in ("one", "two"):
        rows = records(tmp_path / name / "logs/pipeline.log")
        assert len(rows) == 3
        assert {row["metadata"]["task_id"] for row in rows} == {name}
    assert not (tmp_path / "ignored").exists()


def test_concurrent_writers_share_one_sink(tmp_path):
    def write(index):
        with logging_scope(tmp_path):
            for j in range(8):
                log_event("parallel", "event", index=index, item=j)

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(write, range(4)))
    assert len(records(tmp_path / "logs/pipeline.log")) == 32


def test_rotation_and_disabled_logging(tmp_path, capsys):
    with logging_scope(tmp_path, config=PptLoggingConfig(max_bytes=1800, backup_count=2)):
        for i in range(30):
            log_event("rotate", "event", item=i)
    assert (tmp_path / "logs/pipeline.log.1").exists()
    assert len(list((tmp_path / "logs").glob("pipeline.log*"))) <= 3
    with logging_scope(tmp_path / "disabled", config=PptLoggingConfig(enabled=False)):
        log_event("disabled", "should not appear")
    assert not (tmp_path / "disabled").exists()
    assert capsys.readouterr().out == ""


def test_failure_does_not_replace_business_exception(tmp_path, capsys):
    (tmp_path / "logs").write_text("not a directory")
    with pytest.raises(ValueError, match="business failure"):
        with logging_scope(tmp_path):
            log_event("attempt", "cannot write")
            log_event("another", "still cannot write")
            raise ValueError("business failure")
    assert capsys.readouterr().err.count("PPT flow logging unavailable") == 1


def test_console_switch_and_root_logger_unchanged(tmp_path, capsys):
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    with logging_scope(tmp_path, config=PptLoggingConfig(console=True)):
        log_event("console", "terminal event")
    assert "terminal event" in capsys.readouterr().out
    assert root.handlers == handlers and root.level == level


def test_check_step_validation_error_has_sidecar(tmp_path):
    output = tmp_path / "review"
    with pytest.raises(Exception):
        check_step({"step_id": "test", "output_dir": str(output)})
    assert not output.exists()
    path = tmp_path / "review.logs/pipeline.log"
    assert events(path) == ["check_step.start", "check_step.error", "check_step.end"]


def test_review_run_validation_error_has_sidecar(tmp_path):
    output = tmp_path / "review"
    with pytest.raises(Exception):
        review_run(tmp_path / "missing", output, {"probes": ["invalid"]})
    assert not output.exists()
    assert "review_run.error" in events(tmp_path / "review.logs/pipeline.log")


def test_review_run_result_and_end_match_report(tmp_path):
    run = tmp_path / "input"
    code = run / "slide_code"
    code.mkdir(parents=True)
    (code / "slide_01.html").write_text("<html><body>test</body></html>", encoding="utf-8")
    report = review_run(run, tmp_path / "output", {"mode": "off"})
    rows = records(tmp_path / "output.logs/pipeline.log")
    end = next(row["metadata"] for row in rows if row["metadata"]["event"] == "review_run.end")
    assert end["status"] == report["status"]
    assert end["coverage_complete"] == report["coverage_complete"]
    assert end["report_path"] == report["report_path"]
    assert "issue_list" in events(tmp_path / "output.logs/pipeline.log")


def test_invalid_output_path_keeps_framework_error(tmp_path):
    from openjiuwen.core.common.exception.errors import BaseError

    with pytest.raises(BaseError):
        check_step({"output_dir": str(tmp_path / "invalid") + "\x00path"})
    assert not (tmp_path / "invalid").exists()


def test_explicit_scope_collects_checks_into_task_log(tmp_path):
    with logging_scope(tmp_path, task_id="task"):
        with pytest.raises(Exception):
            check_step({"output_dir": str(tmp_path / "review")})
    assert "check_step.start" in events(tmp_path / "logs/pipeline.log")
    assert not (tmp_path / "review.logs").exists()


def test_disabled_config_applies_to_entire_task(tmp_path):
    async def align(*args):
        return BriefTurn(question="need topic")

    result = asyncio.run(
        run_rounds(
            "test", workspace=tmp_path, align_brief=align, config=FlowConfig(logging=PptLoggingConfig(enabled=False))
        )
    )
    assert result.status == "WAIT_USER"
    assert not (tmp_path / "logs").exists()


def test_model_config_key_is_redacted(tmp_path):
    key = "model-private-value-not-in-environment"
    model = SimpleNamespace(model_client_config=SimpleNamespace(api_key=key))

    async def align(*args):
        raise ValueError("provider rejected: " + key)

    result = asyncio.run(run_rounds("test", workspace=tmp_path, model=model, align_brief=align))
    assert result.status == "STOPPED"
    text = (tmp_path / "logs/pipeline.log").read_text(encoding="utf-8")
    assert key not in text
    assert "[redacted]" in text


def test_retry_cancel_and_two_modification_rounds(tmp_path):
    from openjiuwen.rsi.artifact_rsi.ppt_opt import cancel_task

    attempts = []

    async def align(*args):
        return BriefTurn(brief=PptTaskSpec(topic="test"))

    def artifact(number):
        return SkillResult(
            request_id="fixture",
            status="success",
            execution=ExecutionReport(summary="ok"),
            artifact=ArtifactRecord(
                artifact_id=f"ppt-v{number}", version=f"V{number}", file_uri=f"artifact://ppt-v{number}"
            ),
        )

    async def generate(*args):
        return artifact(0)

    async def evaluate(*args):
        attempts.append(args[4])
        if len(attempts) == 1:
            raise ConnectionError("temporary")
        return report_from_review(
            {
                "status": "failed",
                "issues": [
                    {
                        "probe_id": "C01",
                        "severity": "major",
                        "affected_slides": [1],
                        "evidence": {"description": "missing"},
                    }
                ],
            },
            args[4],
            args[5],
        )

    async def modify(plan, pptx, root, request_id, model):
        return artifact(int(request_id.split("-")[-1]))

    async def run():
        kwargs = dict(
            workspace=tmp_path,
            align_brief=align,
            generate_deck=generate,
            evaluate_deck=evaluate,
            modify_deck=modify,
            plan_deck=plan_deck,
            rounds=2,
        )
        first = await run_rounds("test", **kwargs)
        confirm_brief(tmp_path, first.brief_revision)
        result = await run_rounds("test", **kwargs)
        assert result.status == "STOPPED"
        assert result.task["current_iteration"] == 2

    asyncio.run(run())
    logged = events(tmp_path / "logs/pipeline.log")
    assert "stage.retry" in logged
    assert logged.count("execute.end") == 2
    assert logged.count("evaluation.result") == 3
    assert logged.count("task.end") == 1
    cancel_task(tmp_path)
    assert "task.cancel_requested" in events(tmp_path / "logs/pipeline.log")


def test_write_failure_emits_only_fixed_warning(monkeypatch, tmp_path, capsys):
    from openjiuwen.rsi.artifact_rsi.ppt_opt import logging as ppt_logging

    def broken(*args):
        raise OSError("private failure details")

    monkeypatch.setattr(ppt_logging._SafeHandler, "emit", broken)
    with logging_scope(tmp_path):
        log_event("test", "safe")
        log_event("test", "safe again")
    captured = capsys.readouterr()
    assert captured.err.count("PPT flow logging unavailable") == 1
    assert "private failure details" not in captured.err


def test_fallback_write_failure_closes_sink(monkeypatch, tmp_path):
    from openjiuwen.rsi.artifact_rsi.ppt_opt import logging as ppt_logging

    handler = Mock(spec=ppt_logging._SafeHandler)
    handler.handle.side_effect = OSError("log write failed")
    stderr = Mock()
    stderr.write.side_effect = OSError("stderr write failed")
    sink = ppt_logging._Sink(tmp_path / "flow.log", PptLoggingConfig(), handler=handler)

    with monkeypatch.context() as patch:
        patch.setattr(ppt_logging.sys, "stderr", stderr)
        sink.emit("test", logging.INFO)
        sink.emit("test again", logging.INFO)
        sink.close()

    assert sink.closed
    stderr.write.assert_called_once()
    handler.handle.assert_called_once()
    handler.close.assert_called_once()
