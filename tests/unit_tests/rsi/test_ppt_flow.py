# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""One requirement walks brief, generate, review, Edit Plan, and modify."""

from __future__ import annotations

import asyncio
import json
import os
import zipfile
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace

import pytest

from openjiuwen.rsi.artifact_rsi.ppt_opt.schema.brief import PptTaskSpec
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.model_client import evaluation_worker_env, get_client
from openjiuwen.rsi.artifact_rsi.ppt_opt.flow import (
    BriefTurn,
    _evaluate,
    prepare_review_input,
    report_from_review,
)
from openjiuwen.rsi.artifact_rsi.ppt_opt.flow import (
    run_rounds as _run_rounds,
)
from tests.unit_tests.rsi.ppt_plan_fixture import plan_deck
from openjiuwen.rsi.artifact_rsi.ppt_opt.versions.schema import (
    ArtifactRecord,
    ExecutionReport,
    SkillResult,
)


async def run_rounds(*args, **kwargs):
    from openjiuwen.rsi.artifact_rsi.ppt_opt.flow.controller import confirm_brief

    result = await _run_rounds(*args, **kwargs)
    if result.wait_reason == "brief_confirmation":
        confirm_brief(kwargs["workspace"], result.brief_revision)
        return await _run_rounds(*args, **kwargs)
    return result


@pytest.mark.parametrize(
    "config_attribute,configured_name,explicit_name,expected",
    [
        ("model_config", "bound-model", None, "bound-model"),
        ("model_request_config", "alternate-model", None, "alternate-model"),
        ("model_config", "bound-model", "other-model", "bound-model"),
        ("model_config", " ", " explicit-model ", "explicit-model"),
        (None, "", "explicit-model", "explicit-model"),
        (None, "", None, "gpt-5.5"),
    ],
)
def test_evaluation_keeps_model_resolution_after_flow_move(
    tmp_path: Path,
    config_attribute,
    configured_name,
    explicit_name,
    expected,
) -> None:
    model = (
        SimpleNamespace(**{config_attribute: SimpleNamespace(model_name=configured_name)}) if config_attribute else None
    )
    seen = []

    async def align(*args):
        return BriefTurn(brief=_brief())

    async def generate_deck(*args):
        return _result("ppt-v0")

    async def evaluate_deck(*args):
        seen.append(args[6])
        return report_from_review({"status": "passed", "issues": []}, args[4], args[5])

    result = asyncio.run(
        run_rounds(
            "test",
            workspace=tmp_path,
            model=model,
            model_name=explicit_name,
            align_brief=align,
            generate_deck=generate_deck,
            evaluate_deck=evaluate_deck,
        )
    )
    assert result.status == "COMPLETED"
    assert seen == [expected]


def _brief() -> PptTaskSpec:
    return PptTaskSpec(topic="国庆", outline_requirements=["写开国大典"])


def _result(artifact_id: str) -> SkillResult:
    return SkillResult(
        request_id="req",
        status="success",
        artifact=ArtifactRecord(
            artifact_id=artifact_id,
            version="V0",
            file_uri=f"artifact://{artifact_id}",
        ),
        execution=ExecutionReport(summary="ok"),
    )


def _review(slide: int = 2) -> dict:
    return {
        "status": "failed",
        "quality_status": "failed",
        "instruction_status": "passed",
        "issues": [
            {
                "probe_id": "B03",
                "severity": "major",
                "affected_slides": [slide],
                "evidence": {"description": "标题和正文重叠"},
                "suggestion": "拉开标题和正文",
            }
        ],
    }


def test_one_round_generates_then_modifies(tmp_path: Path) -> None:
    seen: list[str] = []

    async def align(requirement: str, workspace: Path, model: object) -> BriefTurn:
        seen.append(f"brief:{requirement}")
        return BriefTurn(brief=_brief())

    async def generate_deck(brief: PptTaskSpec, workspace: Path, model: object) -> SkillResult:
        seen.append(f"generate:{brief.topic}")
        return _result("ppt-v0")

    async def evaluate_deck(*args: object) -> object:
        seen.append("evaluate")
        return report_from_review(_review(), str(args[4]), f"eval-{args[4]}-r1")

    async def modify_deck(plan, base_pptx: Path, workspace: Path, request_id: str, model: object) -> SkillResult:
        seen.append(f"modify:{plan.plan_id}:{base_pptx.name}:{request_id}")
        assert plan.edits[0].target.slide == 2
        return _result("ppt-v1")

    result = asyncio.run(
        run_rounds(
            "做一份国庆介绍",
            workspace=tmp_path,
            rounds=1,
            align_brief=align,
            generate_deck=generate_deck,
            evaluate_deck=evaluate_deck,
            modify_deck=modify_deck,
            plan_deck=plan_deck,
        )
    )

    assert seen == [
        "brief:做一份国庆介绍",
        "generate:国庆",
        "evaluate",
        "modify:plan-eval-ppt-v0-r1:ppt-v0.pptx:flow-modify-1",
        "evaluate",
    ]
    assert result.status == "STOPPED"
    assert result.stop_reason == "达到最大优化轮次"
    assert result.artifact is not None
    assert result.artifact.artifact.artifact_id == "ppt-v0"
    assert (tmp_path / "rounds" / "1" / "evaluation_report.json").is_file()
    assert (tmp_path / "rounds" / "1" / "edit_plan.json").is_file()
    assert (tmp_path / "task.json").read_text(encoding="utf-8").find("STOPPED") > 0


def test_a_passing_report_stops_before_modify(tmp_path: Path) -> None:
    calls: list[str] = []

    async def align(*args: object) -> BriefTurn:
        return BriefTurn(brief=_brief())

    async def generate_deck(*args: object) -> SkillResult:
        calls.append("generate")
        return _result("ppt-v0")

    async def evaluate_deck(*args: object):
        calls.append("evaluate")
        return report_from_review({"status": "passed", "issues": []}, "ppt-v0", "eval-1")

    async def modify_deck(*args: object) -> SkillResult:
        calls.append("modify")
        return _result("ppt-v1")

    result = asyncio.run(
        run_rounds(
            "做一份国庆介绍",
            workspace=tmp_path,
            rounds=3,
            align_brief=align,
            generate_deck=generate_deck,
            evaluate_deck=evaluate_deck,
            modify_deck=modify_deck,
            plan_deck=plan_deck,
        )
    )

    assert calls == ["generate", "evaluate"]
    assert result.status == "COMPLETED"
    assert result.stop_reason == "达到质量目标"


def test_two_rounds_modify_twice(tmp_path: Path) -> None:
    step = {"n": 0}

    async def align(*args: object) -> BriefTurn:
        return BriefTurn(brief=_brief())

    async def generate_deck(*args: object) -> SkillResult:
        return _result("ppt-v0")

    async def evaluate_deck(*args: object):
        step["n"] += 1
        artifact = args[4]
        return report_from_review(_review(), str(artifact), f"eval-{step['n']}")

    async def modify_deck(plan, base_pptx: Path, workspace: Path, request_id: str, model: object) -> SkillResult:
        return _result(f"ppt-v{request_id[-1]}")

    result = asyncio.run(
        run_rounds(
            "做一份国庆介绍",
            workspace=tmp_path,
            rounds=2,
            align_brief=align,
            generate_deck=generate_deck,
            evaluate_deck=evaluate_deck,
            modify_deck=modify_deck,
            plan_deck=plan_deck,
        )
    )

    assert step["n"] == 3
    assert result.status == "STOPPED"
    assert result.artifact is not None
    assert result.artifact.artifact.artifact_id == "ppt-v0"


def test_an_open_question_does_not_generate(tmp_path: Path) -> None:
    async def align(*args: object) -> BriefTurn:
        return BriefTurn(question="这份给谁看？")

    async def generate_deck(*args: object) -> SkillResult:
        raise AssertionError("generate")

    result = asyncio.run(
        run_rounds(
            "做一份介绍",
            workspace=tmp_path,
            rounds=1,
            align_brief=align,
            generate_deck=generate_deck,
        )
    )

    assert result.status == "WAIT_USER"
    assert result.question == "这份给谁看？"


def test_prepare_review_input_rebuilds_pages_without_generated_html(tmp_path: Path) -> None:
    pptx = tmp_path / "deck.pptx"
    slide = '<?xml version="1.0" encoding="UTF-8"?><p:sld><a:t>国庆从何而来</a:t><a:t>开国大典</a:t></p:sld>'
    with zipfile.ZipFile(pptx, "w") as package:
        package.writestr("ppt/slides/slide1.xml", slide)

    run = prepare_review_input(pptx, _brief(), "做一份国庆介绍", tmp_path / "input")

    again = prepare_review_input(pptx, _brief(), "做一份国庆介绍", tmp_path / "input")

    page = (again / "slide_code" / "slide_01.html").read_text(encoding="utf-8")
    assert "国庆从何而来" in page
    assert (run / "source_pack" / "paper_full.md").read_text(encoding="utf-8").startswith("# 国庆")
    assert (run / "run_manifest.json").is_file()
    assert (run / "blueprint.json").is_file()


@pytest.mark.asyncio
async def test_concurrent_evaluations_keep_model_endpoints_task_scoped(monkeypatch, tmp_path: Path) -> None:
    pptx = tmp_path / "deck.pptx"
    with zipfile.ZipFile(pptx, "w") as package:
        package.writestr("ppt/slides/slide1.xml", "<p:sld><a:t>封面</a:t></p:sld>")
    original = {"OPENAI_API_KEY": "ambient-test-key", "OPENAI_BASE_URL": "https://ambient.example/v1/"}
    for name, value in original.items():
        monkeypatch.setenv(name, value)
    barrier = Barrier(2, timeout=10)
    seen = {}

    def review_run(*args, **kwargs):
        assert kwargs["artifact_snapshots"] is None
        assert {"B01", "B07", "B09", "B10"}.isdisjoint(args[2]["probes"])
        barrier.wait()
        assert {name: os.getenv(name) for name in original} == original
        env = evaluation_worker_env()
        with get_client() as client:
            seen[args[2]["model"]] = (client.api_key, str(client.base_url), {name: env[name] for name in original})
        return {"status": "passed", "issues": []}

    monkeypatch.setattr("openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.review_run", review_run)

    async def evaluate(label):
        model = SimpleNamespace(model_client_config=SimpleNamespace(
            api_key=f"test-key-{label}", api_base=f"https://{label}.example/v1/",
        ))
        workspace = tmp_path / label
        await _evaluate(pptx, _brief(), "做一份介绍", workspace / "round", "ppt-v0", f"eval-{label}", label, model)

    await asyncio.gather(evaluate("first"), evaluate("second"))

    for label in ("first", "second"):
        key, base_url = f"test-key-{label}", f"https://{label}.example/v1/"
        assert seen[label] == (key, base_url, {"OPENAI_API_KEY": key, "OPENAI_BASE_URL": base_url})
    assert {name: os.getenv(name) for name in original} == original
    assert evaluation_worker_env() is None


def test_an_incomplete_review_resumes_the_existing_deck(tmp_path: Path) -> None:
    deck = tmp_path / "artifacts" / "ppt-v2.pptx"
    deck.parent.mkdir()
    deck.write_bytes(b"pptx")
    (tmp_path / "brief.json").write_text(_brief().model_dump_json(), encoding="utf-8")
    (tmp_path / "task.json").write_text(
        json.dumps(
            {
                "task_id": "ppt-rsi-keep",
                "status": "COMPLETED",
                "current_artifact": {
                    "artifact_id": "ppt-v2",
                    "version": "V2",
                    "file_uri": "artifact://ppt-v2",
                    "format": "pptx",
                },
            }
        ),
        encoding="utf-8",
    )
    report_dir = tmp_path / "rounds" / "1"
    report_dir.mkdir(parents=True)
    (report_dir / "evaluation_report.json").write_text(
        json.dumps({"recommended_next_action": "incomplete"}),
        encoding="utf-8",
    )
    seen: list[str] = []

    async def align(*args: object) -> BriefTurn:
        seen.append("brief")
        return BriefTurn(brief=_brief())

    async def generate_deck(*args: object) -> SkillResult:
        seen.append("generate")
        return _result("ppt-v3")

    async def evaluate_deck(*args: object):
        seen.append("evaluate")
        return report_from_review(
            {"status": "passed", "issues": []},
            "ppt-v2",
            "eval-ppt-v2-r1",
        )

    result = asyncio.run(
        run_rounds(
            "做一份介绍",
            workspace=tmp_path,
            rounds=3,
            align_brief=align,
            generate_deck=generate_deck,
            evaluate_deck=evaluate_deck,
        )
    )

    assert seen == ["evaluate"]
    assert result.status == "COMPLETED"
    assert result.stop_reason == "达到质量目标"
    assert result.artifact is not None
    assert result.artifact.artifact is not None
    assert result.artifact.artifact.artifact_id == "ppt-v2"
@pytest.mark.skipif(os.name != "nt", reason="Windows read-only attribute")
@pytest.mark.parametrize("committed", [False, True])
def test_readonly_edit_recovery_uses_checkpoint(tmp_path, committed):
    import stat
    import subprocess

    from openjiuwen.rsi.artifact_rsi.ppt_opt.flow import _new
    from openjiuwen.rsi.artifact_rsi.ppt_opt.flow.readonly_recovery import (
        ReadonlyEditError,
        can_resume_readonly_edit,
    )
    from openjiuwen.rsi.artifact_rsi.ppt_opt.flow.state import FlowConfig, load_task, write_json
    from openjiuwen.rsi.artifact_rsi.ppt_opt.versions.index import commit_run, resolve_artifact

    base = _result("ppt-v1").artifact.model_dump()
    saved_report = report_from_review(_review(), "ppt-v1", "existing-eval")
    saved_path = "rounds/2/evaluation_report.json"
    write_json(tmp_path / saved_path, saved_report.model_dump())
    write_json(tmp_path / "brief.json", _brief().model_dump())
    task = _new("make a deck", 2, FlowConfig())
    task.update(
        status="PLAN", current_iteration=1, inflight="modify", inflight_index_size=1,
        current_artifact=base, accepted_artifact=base, accepted_report_path=saved_path,
    )
    write_json(tmp_path / "task.json", task)

    def publish(artifact_id, request_id, operation):
        artifact = _result(artifact_id).artifact
        path = resolve_artifact(tmp_path, artifact.file_uri)
        path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("ppt/presentation.xml", "<presentation/>")
        commit_run(
            tmp_path, request_id=request_id, operation=operation, status="success",
            artifact_id=artifact_id, version=f"V{artifact_id[-1]}", file_uri=artifact.file_uri,
        )

    publish("ppt-v1", "prior", "modify")
    if committed:
        publish("ppt-v2", "new-commit", "modify")
    from openjiuwen.rsi.artifact_rsi.ppt_opt.budget import Budget
    Budget(tmp_path / "budget").initialize(None, 43200)
    thought = tmp_path / "stage_thought.txt"
    thought.write_text("last attempt", encoding="utf-8")
    readonly = stat.FILE_ATTRIBUTE_READONLY
    try:
        legacy_reason = f"[WinError 5] access denied: 'tmp' -> '{tmp_path / 'task.json'}'"
        if committed:
            subprocess.run(["attrib.exe", "+R"], cwd=tmp_path, check=True)
            assert not can_resume_readonly_edit(tmp_path, f"access denied: {tmp_path / 'task.json'}")
            # Without the bookkeeping marker, any workspace file rejected by the edit is accepted.
            assert can_resume_readonly_edit(tmp_path, f"[WinError 5] access denied: '{thought}'")
            recovery_reason = legacy_reason
        else:
            # Fail inside the edit rather than before the controller takes the lock.
            # This verifies the first error survives even though task.json is read-only too.
            write_json(tmp_path / "task.json", {**task, "inflight": None})

            async def forbidden_evaluation(*args):
                pytest.fail("The existing evaluation must be reused")

            async def fail_edit(*args):
                subprocess.run(["attrib.exe", "+R"], cwd=tmp_path, check=True)
                thought.write_text("blocked", encoding="utf-8")

            with pytest.raises(ReadonlyEditError, match="stage_thought.txt") as failure:
                asyncio.run(_run_rounds(
                    "make a deck", workspace=tmp_path, evaluate_deck=forbidden_evaluation,
                    plan_deck=plan_deck, modify_deck=fail_edit,
                ))
            recovery_reason = str(failure.value)
        assert can_resume_readonly_edit(tmp_path, recovery_reason)
        write_json(tmp_path / "cancel.json", {})
        assert not can_resume_readonly_edit(tmp_path, recovery_reason)
        (tmp_path / "cancel.json").unlink()

        calls = []
        async def evaluate(*args):
            calls.append("evaluate")
            assert args[4] == "ppt-v2"
            return report_from_review(_review(), args[4], "new-eval")

        async def modify(plan, artifact, workspace, request_id, model):
            calls.append("modify")
            assert artifact.name == "ppt-v1.pptx"
            thought.write_text("new attempt", encoding="utf-8")
            publish("ppt-v2", request_id, "modify")
            return _result("ppt-v2")

        result = asyncio.run(_run_rounds(
            "make a deck", workspace=tmp_path, evaluate_deck=evaluate,
            plan_deck=plan_deck, modify_deck=modify, readonly_resume="automatic", failure_reason=recovery_reason,
        ))
        assert result.status == "STOPPED"
        assert calls == (["evaluate"] if committed else ["modify", "evaluate"])
        assert load_task(tmp_path)["current_iteration"] == 2
        assert json.loads((tmp_path / "budget" / "readonly_recovery.json").read_text())["automatic_used"]
        assert not (thought.stat().st_file_attributes & readonly)
        assert len(json.loads((tmp_path / "artifact_index.json").read_text())["runs"]) == 2
    finally:
        subprocess.run(["attrib.exe", "-R"], cwd=tmp_path, check=True)
