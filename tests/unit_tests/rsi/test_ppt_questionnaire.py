import json

import pytest
from pydantic import ValidationError

from openjiuwen.rsi.artifact_rsi.ppt_opt.brief.questionnaire import BriefQuestionnaire, answer_questions
from openjiuwen.rsi.artifact_rsi.ppt_opt.flow import run_rounds
from openjiuwen.rsi.artifact_rsi.ppt_opt.state import FlowConfig, load_task, task_lock, write_json


def sheet():
    return BriefQuestionnaire.model_validate({"brief": {"topic": "季度汇报", "input_kind": "topic"}, "questions": [
        {"id": "focus", "title": "优化重点", "options": [
            {"id": "both", "label": "内容与视觉", "updates": {"hard_requirements": ["保留数据"]}},
            {"id": "visual", "label": "仅视觉", "updates": {"hard_requirements": ["仅调整排版"]}},
            {"id": "content", "label": "仅内容", "updates": {"audience": "管理层"}},
        ]},
    ]})


@pytest.mark.asyncio
async def test_questionnaire_answers_confirm_brief_and_start_generate(tmp_path, monkeypatch):
    async def collect(*args):
        return sheet()

    monkeypatch.setattr("openjiuwen.rsi.artifact_rsi.ppt_opt.brief.questionnaire.collect_questions", collect)
    first = await run_rounds("季度汇报", workspace=tmp_path, config=FlowConfig(brief_questionnaire_enabled=True))
    assert first.status == "WAIT_USER" and first.wait_reason == "brief_questions"
    assert first.brief is None
    revision = first.brief_revision
    with pytest.raises(ValueError):
        answer_questions(tmp_path, revision, {"focus": "forged"})
    with pytest.raises(ValueError):
        answer_questions(tmp_path, revision - 1, {"focus": "visual"})
    with pytest.raises(ValueError):
        answer_questions(tmp_path, revision, {})
    updated = answer_questions(tmp_path, revision, {"focus": "visual"})
    assert updated["status"] == "GENERATE"
    assert updated.get("wait_reason") in (None, "")
    assert updated["brief_confirmation"]["source"] == "questionnaire"
    brief = json.loads((tmp_path / "brief.json").read_text(encoding="utf-8"))
    assert brief["hard_requirements"] == ["仅调整排版"]
    with pytest.raises(ValueError):
        answer_questions(tmp_path, revision, {"focus": "visual"})


def test_exactly_three_choices_and_protected_fields():
    data = sheet().model_dump()
    data["questions"][0]["options"].pop()
    with pytest.raises(ValidationError):
        BriefQuestionnaire.model_validate(data)
    data = sheet().model_dump()
    data["questions"][0]["options"][0]["updates"] = {"status": "confirmed"}
    with pytest.raises(ValidationError):
        BriefQuestionnaire.model_validate(data)


def test_answer_questions_accepts_custom_prefix(tmp_path):
    pending = sheet().model_dump()
    write_json(tmp_path / "task.json", {
        "status": "WAIT_USER",
        "wait_reason": "brief_questions",
        "brief_revision": 1,
        "brief_draft": pending["brief"],
        "brief_questions": pending["questions"],
        "config": FlowConfig(brief_questionnaire_enabled=True).model_dump(),
    })
    result = answer_questions(tmp_path, 1, {"focus": "custom:面向小学低年级"})
    assert result["status"] == "GENERATE"
    brief = json.loads((tmp_path / "brief.json").read_text(encoding="utf-8"))
    assert brief["hard_requirements"] == ["面向小学低年级"]


def test_answer_questions_coerces_string_field_lists(tmp_path):
    """Models sometimes emit visual_requirements as a one-item list; coerce to str."""
    pending = sheet().model_dump()
    pending["questions"][0]["options"][1]["updates"] = {
        "visual_requirements": ["庄重喜庆的红金配色"],
        "hard_requirements": "仅调整排版",
    }
    write_json(tmp_path / "task.json", {
        "status": "WAIT_USER",
        "wait_reason": "brief_questions",
        "brief_revision": 1,
        "brief_draft": pending["brief"],
        "brief_questions": pending["questions"],
        "config": FlowConfig(brief_questionnaire_enabled=True).model_dump(),
    })
    result = answer_questions(tmp_path, 1, {"focus": "visual"})
    assert result["status"] == "GENERATE"
    brief = json.loads((tmp_path / "brief.json").read_text(encoding="utf-8"))
    assert brief["visual_requirements"] == "庄重喜庆的红金配色"
    assert brief["hard_requirements"] == ["仅调整排版"]


@pytest.mark.parametrize(
    "branch, expected",
    [("", None), ("  ", None), ("fill", "fill"), ("unsupported", None)],
)
def test_saved_questionnaire_template_strategy(tmp_path, branch, expected):
    pending = sheet().model_dump()
    pending["brief"].update(
        input_kind="template", material_paths=[str(tmp_path / "template.pptx")], template_branch=branch,
    )
    write_json(tmp_path / "task.json", {
        "status": "WAIT_USER",
        "wait_reason": "brief_questions",
        "brief_revision": 1,
        "brief_draft": pending["brief"],
        "brief_questions": pending["questions"],
        "config": FlowConfig(brief_questionnaire_enabled=True).model_dump(),
    })
    if branch == "unsupported":
        with pytest.raises(ValueError, match="模板策略无效"):
            answer_questions(tmp_path, 1, {"focus": "visual"})
        assert load_task(tmp_path)["wait_reason"] == "brief_questions"
        assert not (tmp_path / "brief.json").exists()
        return

    result = answer_questions(tmp_path, 1, {"focus": "visual"})
    assert result["status"] == "GENERATE"
    assert result["brief_confirmation"]["source"] == "questionnaire"
    brief = json.loads((tmp_path / "brief.json").read_text(encoding="utf-8"))
    assert brief["template_branch"] == expected


@pytest.mark.asyncio
async def test_collection_is_one_agent_turn_with_questionnaire_mode(tmp_path, monkeypatch):
    from openjiuwen.rsi.artifact_rsi.ppt_opt.brief.questionnaire import collect_questions
    seen = []

    class Agent:
        async def invoke(self, inputs):
            seen.append(inputs["query"])
            return {"output": sheet().model_dump_json()}

    def factory(**kwargs):
        assert kwargs["questionnaire"] is True
        return Agent()

    monkeypatch.setattr("openjiuwen.rsi.artifact_rsi.ppt_opt.brief.agent.create_ppt_brief_agent", factory)
    result = await collect_questions("完整的用户请求", tmp_path, object())
    assert seen == ["完整的用户请求"]
    assert len(result.questions[0].options) == 3


def test_sdk_poll_lock_is_nonblocking(tmp_path):
    from filelock import Timeout
    with task_lock(tmp_path):
        with pytest.raises(Timeout):
            with task_lock(tmp_path):
                pass
