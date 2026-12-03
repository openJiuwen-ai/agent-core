import json

import pytest
from pydantic import ValidationError

from openjiuwen.rsi.artifact_rsi.ppt_opt.flow.pipeline import BriefQuestionnaire, answer_questions
from openjiuwen.rsi.artifact_rsi.ppt_opt.flow import run_rounds
from openjiuwen.rsi.artifact_rsi.ppt_opt.flow.state import FlowConfig, load_task, task_lock, write_json


def sheet():
    return BriefQuestionnaire.model_validate({
        "spec": {"topic": "季度汇报", "audience": "管理层"},
        "questions": [{
            "id": "goal",
            "field": "presentation_goal",
            "title": "这次季度汇报主要想达成什么？",
            "kind": "single",
            "options": [
                {"id": "review", "label": "复盘本季结果", "value": "经营复盘"},
                {"id": "plan", "label": "要下季资源", "value": "资源申请"},
                {"id": "agent", "label": "让 Agent 决定", "value": "由 Agent 决定"},
            ],
        }],
    })


def _pending(root, pending):
    write_json(root / "task.json", {
        "status": "WAIT_USER",
        "wait_reason": "brief_questions",
        "brief_revision": 1,
        "brief_draft": pending["spec"],
        "brief_questions": pending["questions"],
        "config": FlowConfig(brief_questionnaire_enabled=True).model_dump(),
    })


@pytest.mark.asyncio
async def test_questionnaire_then_editable_brief_requires_final_confirmation(tmp_path, monkeypatch):
    async def collect(*args, **kwargs):
        return sheet()

    monkeypatch.setattr("openjiuwen.rsi.artifact_rsi.ppt_opt.flow.pipeline.collect_questions", collect)
    first = await run_rounds("季度汇报", workspace=tmp_path, config=FlowConfig(brief_questionnaire_enabled=True))
    assert first.status == "WAIT_USER" and first.wait_reason == "brief_questions"
    assert first.brief is None
    revision = first.brief_revision
    with pytest.raises(ValueError):
        answer_questions(tmp_path, revision, {"goal": "forged"})
    with pytest.raises(ValueError):
        answer_questions(tmp_path, revision - 1, {"goal": "plan"})
    updated = answer_questions(tmp_path, revision, {"goal": "plan"})
    assert updated["status"] == "OUTLINE"
    assert updated["brief_confirmation"]["source"] == "questionnaire"
    brief = json.loads((tmp_path / "brief.json").read_text(encoding="utf-8"))
    assert brief["topic"] == "季度汇报"
    assert brief["audience"] == "管理层"
    assert brief["presentation_goal"] == "资源申请"
    with pytest.raises(ValueError):
        answer_questions(tmp_path, revision, {"goal": "plan"})

    async def outline_deck(root, model):
        from openjiuwen.rsi.artifact_rsi.ppt_opt.flow.state import write_json as dump
        dump(root / "outline.json", {"slides": [
            {"index": 1, "title": "封面", "description": "开场", "badge": "cover"},
        ]})

    pending = await run_rounds("季度汇报", workspace=tmp_path, outline_deck=outline_deck)
    assert pending.status == "WAIT_USER" and pending.wait_reason == "outline"
    assert pending.artifact is None


def test_known_fields_are_not_asked_again():
    data = sheet().model_dump()
    data["questions"].append({
        "id": "audience",
        "field": "audience",
        "title": "听众是谁？",
        "kind": "text",
    })
    with pytest.raises(ValidationError, match="already known"):
        BriefQuestionnaire.model_validate(data)
    data = sheet().model_dump()
    data["questions"][0]["options"].pop()
    data["questions"][0]["options"].pop()
    with pytest.raises(ValidationError, match="at least two"):
        BriefQuestionnaire.model_validate(data)


def test_optional_answer_can_be_skipped(tmp_path):
    _pending(tmp_path, sheet().model_dump())
    result = answer_questions(tmp_path, 1, {})
    assert result["status"] == "OUTLINE"
    brief = json.loads((tmp_path / "brief.json").read_text(encoding="utf-8"))
    assert brief["presentation_goal"] == ""
    assert brief["audience"] == "管理层"


def test_other_text_and_agent_decision(tmp_path):
    pending = sheet().model_dump()
    pending["questions"].append({
        "id": "style",
        "field": "presentation_style",
        "title": "表达用哪种口吻？",
        "kind": "multiple",
        "options": [
            {"id": "plain", "label": "通俗", "value": "通俗"},
            {"id": "formal", "label": "专业", "value": "专业"},
        ],
    })
    _pending(tmp_path, pending)
    answer_questions(tmp_path, 1, {"goal": {"other": "先对齐口径再要预算"}, "style": {"agent": True}})
    brief = json.loads((tmp_path / "brief.json").read_text(encoding="utf-8"))
    assert brief["presentation_goal"] == "先对齐口径再要预算"
    assert brief["presentation_style"] == "由 Agent 决定"


def test_frontend_custom_prefix_is_saved(tmp_path):
    _pending(tmp_path, sheet().model_dump())
    answer_questions(tmp_path, 1, {"goal": "custom:面向小学低年级"})
    brief = json.loads((tmp_path / "brief.json").read_text(encoding="utf-8"))
    assert brief["presentation_goal"] == "面向小学低年级"


@pytest.mark.asyncio
async def test_collection_is_one_agent_turn_with_questionnaire_mode(tmp_path, monkeypatch):
    from openjiuwen.rsi.artifact_rsi.ppt_opt.flow.pipeline import collect_questions
    seen = []

    class Agent:
        async def invoke(self, inputs):
            seen.append(inputs["query"])
            return {"output": sheet().model_dump_json()}

    def factory(**kwargs):
        return Agent()

    monkeypatch.setattr("openjiuwen.rsi.artifact_rsi.ppt_opt.agents.brief.create_ppt_brief_agent", factory)
    result = await collect_questions("完整的用户请求", tmp_path, object())
    assert seen == ["完整的用户请求"]
    assert result.questions[0].kind == "single"
    assert len(result.questions[0].options) == 3


@pytest.mark.asyncio
async def test_invalid_questionnaire_is_sent_back_with_the_format(tmp_path, monkeypatch):
    from openjiuwen.rsi.artifact_rsi.ppt_opt.flow.pipeline import collect_questions

    seen = []

    class Agent:
        async def invoke(self, inputs):
            seen.append(inputs["query"])
            if len(seen) == 1:
                return {"output": "不是 JSON"}
            if len(seen) == 2:
                return {"output": json.dumps({
                    "spec": {"topic": "季度汇报"},
                    "questions": [{
                        "id": "goal",
                        "field": "not_a_field",
                        "title": "目标？",
                        "kind": "text",
                    }],
                }, ensure_ascii=False)}
            return {"output": sheet().model_dump_json()}

    monkeypatch.setattr(
        "openjiuwen.rsi.artifact_rsi.ppt_opt.agents.brief.create_ppt_brief_agent",
        lambda **kwargs: Agent(),
    )
    result = await collect_questions("完整的用户请求", tmp_path, object())
    assert result.spec.topic == "季度汇报"
    assert "brief output is not JSON" in seen[1]
    assert "unknown spec field" in seen[2]
    assert seen[1].count("只输出一个 JSON 对象") == 1
    assert seen[2].count("只输出一个 JSON 对象") == 1


@pytest.mark.asyncio
async def test_question_reasoning_is_kept_for_the_workbench(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from openjiuwen.rsi.artifact_rsi.ppt_opt.flow.pipeline import collect_questions

    class Agent:
        async def stream(self, inputs):
            assert inputs["conversation_id"] == "ppt-questions"
            yield SimpleNamespace(type="llm_reasoning", payload={"content": "先确认受众"})
            yield SimpleNamespace(type="llm_output", payload={"content": sheet().model_dump_json()})

    monkeypatch.setattr(
        "openjiuwen.rsi.artifact_rsi.ppt_opt.agents.brief.create_ppt_brief_agent",
        lambda **kwargs: Agent(),
    )
    result = await collect_questions("完整的用户请求", tmp_path, object())
    assert result.questions[0].id == "goal"
    assert (tmp_path / "stage_thought.txt").read_text(encoding="utf-8") == "先确认受众"


@pytest.mark.asyncio
async def test_questions_keep_material_and_template_paths(tmp_path, monkeypatch):
    from openjiuwen.rsi.artifact_rsi.ppt_opt.flow.pipeline import collect_questions

    folder = tmp_path / "materials"
    folder.mkdir()
    (folder / "notes.pdf").write_bytes(b"%PDF")
    (folder / "photo.png").write_bytes(b"png")
    (folder / "skip.zip").write_bytes(b"zip")
    template = tmp_path / "theme.html"
    template.write_text("<html></html>", encoding="utf-8")
    seen = []

    class Agent:
        async def invoke(self, inputs):
            seen.append(inputs["query"])
            return {"output": sheet().model_dump_json()}

    monkeypatch.setattr(
        "openjiuwen.rsi.artifact_rsi.ppt_opt.agents.brief.create_ppt_brief_agent",
        lambda **kwargs: Agent(),
    )
    result = await collect_questions(
        "做一份介绍",
        tmp_path,
        object(),
        materials=[str(folder)],
        templates=[str(template)],
    )
    assert "notes.pdf" in seen[0]
    assert "photo.png" in seen[0]
    assert "skip.zip" not in seen[0]
    assert "theme.html" in seen[0]
    assert any(path.endswith("notes.pdf") for path in result.spec.reference_materials)
    assert any(path.endswith("photo.png") for path in result.spec.reference_materials)
    assert any(path.endswith("theme.html") for path in result.spec.templates)


def test_sdk_poll_lock_is_nonblocking(tmp_path):
    from filelock import Timeout
    with task_lock(tmp_path):
        with pytest.raises(Timeout):
            with task_lock(tmp_path):
                pass
