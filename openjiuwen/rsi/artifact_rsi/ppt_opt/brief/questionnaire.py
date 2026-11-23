"""Collect all clarification choices before presenting the editable brief."""

from pathlib import Path
from typing import Any, get_args

from pydantic import BaseModel, ConfigDict, Field, model_validator

from openjiuwen.rsi.artifact_rsi.ppt_opt.brief.schema import PptBrief, TemplateBranch, load_json_object

_FIELDS = set(PptBrief.model_fields) - {"status", "source_pptx"}
_LIST_FIELDS = {"hard_requirements", "material_paths"}


def _apply_option_update(data: dict[str, Any], key: str, value: Any) -> None:
    """Merge one option update into the draft brief, normalizing model shape mistakes."""
    if key in _LIST_FIELDS:
        items = value if isinstance(value, list) else [value]
        items = [str(item).strip() for item in items if str(item).strip()]
        data[key] = list(dict.fromkeys([*(data.get(key) or []), *items]))
        return
    if isinstance(value, list):
        # Models sometimes emit string fields as one-item arrays (e.g. visual_requirements).
        data[key] = "；".join(str(item).strip() for item in value if str(item).strip())
        return
    data[key] = value


class BriefChoice(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1)
    label: str = Field(min_length=1)
    description: str = ""
    updates: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_updates(self):
        if set(self.updates) - _FIELDS:
            raise ValueError("Question options may update only brief requirement fields")
        return self


class BriefQuestion(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1)
    title: str = Field(min_length=1)
    options: list[BriefChoice] = Field(min_length=3, max_length=3)

    @model_validator(mode="after")
    def unique_choices(self):
        if len({option.id for option in self.options}) != 3:
            raise ValueError("Option IDs must be unique")
        return self


class BriefQuestionnaire(BaseModel):
    model_config = ConfigDict(extra="forbid")
    brief: dict[str, Any]
    questions: list[BriefQuestion] = Field(default_factory=list)

    @model_validator(mode="after")
    def unique_questions(self):
        if len({question.id for question in self.questions}) != len(self.questions):
            raise ValueError("Question IDs must be unique")
        return self


async def collect_questions(requirement: str, workspace: Path, model: Any) -> BriefQuestionnaire:
    """Return a parsed draft and one complete set of three-choice questions."""
    if model is None:
        raise RuntimeError("没有可执行的模型")
    from openjiuwen.rsi.artifact_rsi.ppt_opt.brief.agent import create_ppt_brief_agent

    agent = create_ppt_brief_agent(workspace=workspace / "brief-agent", model=model, questionnaire=True)
    result = await agent.invoke({"query": requirement, "conversation_id": "ppt-questions"})
    output = result.get("output", result.get("content", "")) if isinstance(result, dict) else str(result)
    if isinstance(output, dict):
        output = output.get("output", output.get("content", ""))
    return BriefQuestionnaire.model_validate(load_json_object(str(output)))


def answer_questions(workspace: str | Path, revision: int, answers: dict[str, str]) -> dict:
    """Apply saved option IDs and present a new brief; never start generation."""
    from openjiuwen.rsi.artifact_rsi.ppt_opt.flow import _candidate
    from openjiuwen.rsi.artifact_rsi.ppt_opt.state import FlowConfig, load_task, task_lock

    root = Path(workspace)
    with task_lock(root):
        task = load_task(root)
        if task.get("status") != "WAIT_USER" or task.get("wait_reason") != "brief_questions":
            raise ValueError("当前不在问题确认阶段，请刷新")
        if revision != task.get("brief_revision"):
            raise ValueError("问题版本已过期，请刷新")
        sheet = BriefQuestionnaire.model_validate({
            "brief": task.get("brief_draft", {}), "questions": task.get("brief_questions", []),
        })
        if set(answers) != {question.id for question in sheet.questions}:
            raise ValueError("请确认全部问题")
        data = dict(sheet.brief)
        for question in sheet.questions:
            option = next((item for item in question.options if item.id == answers[question.id]), None)
            if option is None:
                raise ValueError("选项无效，请刷新")
            for key, value in option.updates.items():
                _apply_option_update(data, key, value)
        data.setdefault("input_kind", "topic")
        template_branch = data.get("template_branch")
        if isinstance(template_branch, str) and not template_branch.strip():
            data["template_branch"] = None
        elif template_branch is not None and template_branch not in get_args(TemplateBranch):
            raise ValueError("模板策略无效，请刷新后重试")
        if data["input_kind"] in {"material", "template"} and not data.get("material_paths"):
            data.update(input_kind="topic", template_branch=None, template_reason="")
        brief = PptBrief.model_validate(data)
        task["brief_answers"] = dict(answers)
        _candidate(root, task, brief, FlowConfig.model_validate(task["config"]))
        return task
