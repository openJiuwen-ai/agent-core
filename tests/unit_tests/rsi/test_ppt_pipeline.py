# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Questionnaire, outline, and content confirmation reach design."""

from __future__ import annotations

import json

import pytest

from openjiuwen.rsi.artifact_rsi.ppt_opt.flow import report_from_review, run_rounds
from openjiuwen.rsi.artifact_rsi.ppt_opt.flow.pipeline import (
    BriefQuestionnaire,
    answer_questions,
    confirm_content,
    confirm_outline,
)
from openjiuwen.rsi.artifact_rsi.ppt_opt.versions.schema import ArtifactRecord, ExecutionReport, SkillResult
from openjiuwen.rsi.artifact_rsi.ppt_opt.flow.state import FlowConfig, write_json


def _sheet():
    return BriefQuestionnaire.model_validate({
        "spec": {"topic": "国庆"},
        "questions": [{
            "id": "goal",
            "field": "presentation_goal",
            "title": "这次想达成什么？",
            "kind": "single",
            "options": [
                {"id": "story", "label": "讲故事", "value": "讲清楚国庆由来"},
                {"id": "agent", "label": "让 Agent 决定", "value": "由 Agent 决定"},
            ],
        }],
    })


def _deck(artifact_id: str) -> SkillResult:
    return SkillResult(
        request_id="req",
        status="success",
        artifact=ArtifactRecord(artifact_id=artifact_id, version="V0", file_uri=f"artifact://{artifact_id}"),
        execution=ExecutionReport(summary="ok"),
    )


@pytest.mark.asyncio
async def test_answers_outline_and_content_reach_design(tmp_path, monkeypatch):
    async def collect(*args, **kwargs):
        return _sheet()

    monkeypatch.setattr("openjiuwen.rsi.artifact_rsi.ppt_opt.flow.pipeline.collect_questions", collect)
    asked = await run_rounds("做一份国庆介绍", workspace=tmp_path, config=FlowConfig(brief_questionnaire_enabled=True))
    answer_questions(tmp_path, asked.brief_revision, {"goal": "custom:给小学生讲"})

    async def outline_deck(root, model):
        write_json(root / "outline.json", {"slides": [
            {"index": 1, "title": "封面", "description": "节日开场", "badge": "cover"},
            {"index": 2, "title": "由来", "description": "1949年", "badge": None},
        ]})

    outlined = await run_rounds("做一份国庆介绍", workspace=tmp_path, outline_deck=outline_deck)
    assert outlined.wait_reason == "outline"
    assert "confirmed_outline" not in outlined.task
    saved = json.loads((tmp_path / "outline.json").read_text(encoding="utf-8"))
    saved["slides"][1]["title"] = "开国"
    confirmed_outline = confirm_outline(tmp_path, outlined.brief_revision, saved["slides"])["confirmed_outline"]
    assert confirmed_outline == {"revision": outlined.brief_revision, "slides": saved["slides"]}

    async def content_deck(root, model):
        write_json(root / "content.json", {"pages": [
            {"index": 1, "title": "封面", "body": "节日开场", "badge": "cover"},
            {"index": 2, "title": "开国", "body": "1949年10月1日。", "badge": None},
        ]})

    filled = await run_rounds("做一份国庆介绍", workspace=tmp_path, content_deck=content_deck)
    assert filled.wait_reason == "content"
    assert "confirmed_content" not in filled.task
    pages = json.loads((tmp_path / "content.json").read_text(encoding="utf-8"))["pages"]
    pages[1]["body"] = "1949年10月1日，新中国成立。"
    confirmed = confirm_content(tmp_path, filled.brief_revision, pages)
    assert confirmed["confirmed_outline"] == confirmed_outline
    assert confirmed["confirmed_content"] == {"revision": filled.brief_revision, "pages": pages}

    seen: list[str] = []

    async def generate_deck(brief, workspace, model):
        seen.append(brief.topic)
        return _deck("ppt-v0")

    async def evaluate_deck(*args):
        seen.append("evaluate")
        return report_from_review({"status": "passed", "issues": []}, args[4], "eval-1")

    result = await run_rounds(
        "做一份国庆介绍",
        workspace=tmp_path,
        generate_deck=generate_deck,
        evaluate_deck=evaluate_deck,
    )
    assert seen == ["国庆", "evaluate"]
    assert result.status == "COMPLETED"
    assert json.loads((tmp_path / "brief.json").read_text(encoding="utf-8"))["presentation_goal"] == "给小学生讲"


@pytest.mark.asyncio
async def test_agent_reasoning_is_written_for_the_workbench(tmp_path):
    from types import SimpleNamespace

    from openjiuwen.rsi.artifact_rsi.ppt_opt.flow.thought import invoke_with_thought

    class Agent:
        async def stream(self, inputs):
            assert inputs["conversation_id"] == "ppt-outline"
            yield SimpleNamespace(type="llm_reasoning", payload={"content": "先按"})
            yield SimpleNamespace(type="llm_output", payload={"content": "忽略"})
            yield SimpleNamespace(type="llm_reasoning", payload={"content": "问卷分页"})

    await invoke_with_thought(Agent(), {"conversation_id": "ppt-outline"}, tmp_path)
    assert (tmp_path / "stage_thought.txt").read_text(encoding="utf-8") == "先按问卷分页"
