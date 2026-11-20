import json

import pytest
from pydantic import ValidationError

from openjiuwen.rsi.artifact_rsi.ppt_opt.brief.questionnaire import BriefQuestionnaire, answer_questions
from openjiuwen.rsi.artifact_rsi.ppt_opt.flow import run_rounds
from openjiuwen.rsi.artifact_rsi.ppt_opt.state import FlowConfig, load_task, task_lock


def sheet():
    return BriefQuestionnaire.model_validate({"brief": {"topic": "季度汇报", "input_kind": "topic"}, "questions": [
        {"id": "focus", "title": "优化重点", "options": [
            {"id": "both", "label": "内容与视觉", "updates": {"hard_requirements": ["保留数据"]}},
            {"id": "visual", "label": "仅视觉", "updates": {"hard_requirements": ["仅调整排版"]}},
            {"id": "content", "label": "仅内容", "updates": {"audience": "管理层"}},
        ]},
    ]})


@pytest.mark.asyncio
async def test_questionnaire_then_editable_brief_requires_final_confirmation(tmp_path, monkeypatch):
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
    assert updated["status"] == "WAIT_USER" and updated["wait_reason"] == "brief_confirmation"
    assert updated["brief_confirmation"] is None
    brief = json.loads((tmp_path / "brief.json").read_text(encoding="utf-8"))
    assert brief["hard_requirements"] == ["仅调整排版"]
    with pytest.raises(ValueError):
        answer_questions(tmp_path, revision, {"focus": "visual"})
    # Even an expired deadline must not bypass final user confirmation.
    task = load_task(tmp_path)
    task["brief_deadline"] = 0
    from openjiuwen.rsi.artifact_rsi.ppt_opt.state import write_json
    write_json(tmp_path / "task.json", task)
    pending = await run_rounds("季度汇报", workspace=tmp_path)
    assert pending.status == "WAIT_USER" and pending.artifact is None


def test_exactly_three_choices_and_protected_fields():
    data = sheet().model_dump()
    data["questions"][0]["options"].pop()
    with pytest.raises(ValidationError):
        BriefQuestionnaire.model_validate(data)
    data = sheet().model_dump()
    data["questions"][0]["options"][0]["updates"] = {"status": "confirmed"}
    with pytest.raises(ValidationError):
        BriefQuestionnaire.model_validate(data)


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
