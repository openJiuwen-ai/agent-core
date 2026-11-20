# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""One requirement walks brief, generate, review, Edit Plan, and modify."""

from __future__ import annotations

import asyncio
import json
import os
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from openjiuwen.rsi.artifact_rsi.ppt_opt.brief.schema import PptBrief
from openjiuwen.rsi.artifact_rsi.ppt_opt.flow import (
    BriefTurn,
    _evaluate,
    prepare_review_input,
    report_from_review,
)
from openjiuwen.rsi.artifact_rsi.ppt_opt.flow import (
    run_rounds as _run_rounds,
)
from openjiuwen.rsi.artifact_rsi.ppt_opt.optimizer import build_edit_plan
from openjiuwen.rsi.artifact_rsi.ppt_opt.skill_adapter.schema import (
    ArtifactRecord,
    ExecutionReport,
    SkillResult,
)


async def run_rounds(*args, **kwargs):
    from openjiuwen.rsi.artifact_rsi.ppt_opt.controller import confirm_brief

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


def _brief() -> PptBrief:
    return PptBrief(
        input_kind="topic",
        topic="国庆",
        hard_requirements=["写开国大典"],
        status="confirmed",
    )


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
        "instruction_issues": [],
    }


def test_one_round_generates_then_modifies(tmp_path: Path) -> None:
    seen: list[str] = []

    async def align(requirement: str, workspace: Path, model: object) -> BriefTurn:
        seen.append(f"brief:{requirement}")
        return BriefTurn(brief=_brief())

    async def generate_deck(brief: PptBrief, workspace: Path, model: object) -> SkillResult:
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
        return report_from_review({"status": "passed", "issues": [], "instruction_issues": []}, "ppt-v0", "eval-1")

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


def test_review_payload_becomes_an_edit_plan() -> None:
    report = report_from_review(_review(), "ppt-v0", "eval-1")
    plan = build_edit_plan(report)
    assert plan.edits[0].target.slide == 2
    assert "拉开标题和正文" in plan.edits[0].instruction


def test_prepare_review_input_writes_the_evaluator_run(tmp_path: Path) -> None:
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


def test_evaluate_uses_the_configured_model_endpoint(monkeypatch, tmp_path: Path) -> None:
    pptx = tmp_path / "deck.pptx"
    with zipfile.ZipFile(pptx, "w") as package:
        package.writestr("ppt/slides/slide1.xml", "<p:sld><a:t>封面</a:t></p:sld>")
    seen: dict[str, str | None] = {}

    def review_run(*args, **kwargs):
        del args, kwargs
        seen["key"] = os.environ.get("OPENAI_API_KEY")
        seen["base"] = os.environ.get("OPENAI_BASE_URL")
        return {"status": "passed", "quality_status": "passed", "issues": [], "instruction_issues": []}

    monkeypatch.setattr("openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.review_run", review_run)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)

    class _Client:
        api_key = "configured-key"
        api_base = "http://models.example/v1"

    class _Model:
        model_client_config = _Client()

    asyncio.run(_evaluate(pptx, _brief(), "做一份介绍", tmp_path / "round", "ppt-v0", "eval-1", "demo-model", _Model()))

    assert seen == {"key": "configured-key", "base": "http://models.example/v1"}
    assert os.environ.get("OPENAI_API_KEY") is None
    assert os.environ.get("OPENAI_BASE_URL") is None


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
            {"status": "passed", "quality_status": "passed", "issues": [], "instruction_issues": []},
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
