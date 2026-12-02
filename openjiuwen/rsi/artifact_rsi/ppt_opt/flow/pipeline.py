# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""File-backed handoff between brief, outline, content, design, and repair."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from openjiuwen.rsi.artifact_rsi.ppt_opt.schema.brief import (
    PptTaskSpec,
    load_json_object,
    spec_field_filled,
    spec_field_value,
)
from openjiuwen.rsi.artifact_rsi.ppt_opt.schema.report import OptimizerEditPlan
from openjiuwen.rsi.artifact_rsi.ppt_opt.flow.sources import source_files
from openjiuwen.rsi.artifact_rsi.ppt_opt.flow.state import load_task, task_lock, transition, write_json

QuestionKind = Literal["single", "multiple", "text"]
_AGENT = "由 Agent 决定"
_CUSTOM = "custom:"
_BADGE = {"cover": "cover", "closing": "closing", "封面": "cover", "致谢": "closing", "": None, None: None}


class BriefChoice(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    label: str = Field(min_length=1)
    value: str = Field(min_length=1)


class BriefQuestion(BaseModel):
    """One question shown with the rest of the round. Empty answers are allowed."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    field: str = Field(min_length=1)
    title: str = Field(min_length=1)
    kind: QuestionKind
    required: bool = False
    options: list[BriefChoice] = Field(default_factory=list)

    @model_validator(mode="after")
    def choices_match_kind(self) -> BriefQuestion:
        if len({item.id for item in self.options}) != len(self.options):
            raise ValueError("Option IDs must be unique")
        try:
            spec_field_value(PptTaskSpec(), self.field)
        except ValueError as exc:
            raise ValueError(str(exc)) from exc
        if self.kind != "text" and len(self.options) < 2:
            raise ValueError("Choice questions need at least two options")
        return self


class BriefQuestionnaire(BaseModel):
    model_config = ConfigDict(extra="forbid")

    spec: PptTaskSpec
    questions: list[BriefQuestion] = Field(default_factory=list)

    @model_validator(mode="after")
    def known_fields_are_not_asked(self) -> BriefQuestionnaire:
        if len({item.id for item in self.questions}) != len(self.questions):
            raise ValueError("Question IDs must be unique")
        for question in self.questions:
            if question.field == "other_notes":
                raise ValueError("other_notes must not be asked")
            if spec_field_filled(self.spec, question.field):
                raise ValueError(f"{question.field} is already known and must not be asked")
            if question.field == "topic" and not self.spec.topic.strip():
                question.required = True
        return self


def start_outline(root: Path, task: dict, spec) -> dict:
    """Save the confirmed task spec and move on to the outline agent."""
    task["brief_revision"] = int(task.get("brief_revision") or 0) + 1
    payload = spec.model_dump()
    write_json(root / "briefs" / f"revision-{task['brief_revision']}.json", payload)
    write_json(root / "brief.json", payload)
    task.pop("confirmed_outline", None)
    task.pop("confirmed_content", None)
    task.update(
        brief_confirmation={
            "revision": task["brief_revision"],
            "source": "questionnaire",
            "at": time.time(),
        },
        wait_reason=None,
        question="",
        brief_deadline=None,
    )
    transition(root, task, "OUTLINE", "问卷已确认，开始梳理大纲")
    return task


_FORMAT_FIX = (
    "正确格式：只输出一个 JSON 对象，不要解释，也不要在对象外写文字。"
    "对象必须包含 spec 和 questions。"
    "spec 只用系统提示里列出的字段；未知字符串留空，未知列表留空。"
    "questions 每项包含 id、field、title、kind、required、options。"
    "kind 只能是 single、multiple、text。选择题至少两个选项，每个选项包含 id、label、value。"
    "不要增加未定义字段。按上面的校验错误改完后，交回完整对象。"
)
_OUTLINE_FORMAT = (
    "正确格式：用 write_file 把大纲写成 JSON，写到原来的大纲文件。不要把正文写进回复。"
    "对象只含 slides。每一项包含 index、title、description、badge。"
    "index 从 1 连续编号。title 不能为空。badge 只能是 cover、closing 或 null。"
)
_CONTENT_FORMAT = (
    "正确格式：用 write_file 把内容卡片写成 JSON，写到原来的内容文件。不要把正文写进回复。"
    "对象只含 pages。每一项包含 index、title、body、badge。"
    "index 从 1 连续编号，并与大纲一致。title 不能为空。badge 只能是 cover、closing 或 null。"
)


def _questionnaire_errors(raw: dict) -> list[str]:
    """Return field errors. An empty list means the questionnaire can be used."""
    try:
        BriefQuestionnaire.model_validate(raw)
    except ValidationError as exc:
        lines = []
        for item in exc.errors():
            loc = ".".join(str(part) for part in item.get("loc", ()))
            message = str(item.get("msg") or "invalid")
            lines.append(f"{loc}: {message}" if loc else message)
        return lines or [str(exc)]
    return []


async def collect_questions(
    requirement: str,
    workspace: Path,
    model: Any,
    *,
    materials: list[str] | None = None,
    templates: list[str] | None = None,
) -> BriefQuestionnaire:
    """Return the extracted spec and questions. Invalid JSON is sent back for repair."""
    if model is None:
        raise RuntimeError("没有可执行的模型")
    from openjiuwen.rsi.artifact_rsi.ppt_opt.agents.brief import create_ppt_brief_agent
    from openjiuwen.rsi.artifact_rsi.ppt_opt.flow.format_repair import invoke_until_valid

    material_files = source_files(materials, kind="material")
    template_files = source_files(templates, kind="template")
    query = _question_query(requirement, material_files, template_files)
    agent = create_ppt_brief_agent(workspace=workspace / "brief-agent", model=model)

    def _reply(result: Any) -> str:
        output = result.get("output", result.get("content", "")) if isinstance(result, dict) else str(result)
        if isinstance(output, dict):
            output = output.get("output", output.get("content", ""))
        return str(output)

    def _validate(result: Any) -> dict:
        raw = load_json_object(_reply(result))
        errors = _questionnaire_errors(raw)
        if errors:
            raise ValueError("；".join(errors))
        return raw

    raw = await invoke_until_valid(
        agent=agent,
        query=query,
        workspace=workspace,
        conversation_id="ppt-questions",
        validate=_validate,
        format_hint=_FORMAT_FIX,
        preview=_reply,
    )
    sheet = BriefQuestionnaire.model_validate(raw)
    data = sheet.spec.model_dump()
    data["reference_materials"] = _union(data.get("reference_materials"), material_files)
    data["templates"] = _union(data.get("templates"), template_files)
    sheet.spec = PptTaskSpec.model_validate(data)
    return sheet


def _question_query(requirement: str, materials: list[str], templates: list[str]) -> str:
    if not materials and not templates:
        return requirement
    lines = [requirement, "", "下面这些路径已经由用户提供。先用 read_file 逐个读取，再写 spec 和问题。"]
    if materials:
        lines.append("原材料：")
        lines.extend(f"- {path}" for path in materials)
    if templates:
        lines.append("模板：")
        lines.extend(f"- {path}" for path in templates)
    return "\n".join(lines)


def _union(current: Any, extra: list[str]) -> list[str]:
    values = [str(item).strip() for item in (current or []) if str(item).strip()]
    for item in extra:
        if item not in values:
            values.append(item)
    return values


def answer_questions(workspace: str | Path, revision: int, answers: dict[str, Any]) -> dict:
    """Merge one round of answers into the task spec. Unanswered optional items stay empty."""
    root = Path(workspace)
    with task_lock(root):
        task = load_task(root)
        if task.get("status") != "WAIT_USER" or task.get("wait_reason") != "brief_questions":
            raise ValueError("当前不在问题确认阶段，请刷新")
        if revision != task.get("brief_revision"):
            raise ValueError("问题版本已过期，请刷新")
        sheet = BriefQuestionnaire.model_validate({
            "spec": task.get("brief_draft", {}),
            "questions": task.get("brief_questions", []),
        })
        unknown = set(answers) - {question.id for question in sheet.questions}
        if unknown:
            raise ValueError("选项无效，请刷新")
        data = sheet.spec.model_dump()
        for question in sheet.questions:
            if question.id not in answers or _is_blank(answers[question.id]):
                if question.required:
                    raise ValueError("请填写主题")
                continue
            _write_answer(data, question, _normalize_answer(answers[question.id]))
        spec = PptTaskSpec.model_validate(data)
        if not spec.topic.strip():
            raise ValueError("请填写主题")
        task["brief_answers"] = dict(answers)
        return start_outline(root, task, spec)


def confirm_outline(workspace: str | Path, revision: int, slides: Any) -> dict:
    """Replace the outline with the user's edit and start content."""
    root = Path(workspace)
    with task_lock(root):
        task = load_task(root)
        _expect(task, "outline")
        _revision(task, revision)
        normalized = _slides(slides)
        write_json(root / "outline.json", {"slides": normalized})
        task["confirmed_outline"] = {"revision": revision, "slides": normalized}
        task.pop("confirmed_content", None)
        task.update(outline=normalized, wait_reason=None, question="")
        transition(root, task, "CONTENT", "大纲已确认，开始写内容")
        return task


def confirm_content(workspace: str | Path, revision: int, pages: Any) -> dict:
    """Replace the content cards with the user's edit and start design."""
    root = Path(workspace)
    with task_lock(root):
        task = load_task(root)
        _expect(task, "content")
        _revision(task, revision)
        normalized = _pages(pages)
        write_json(root / "content.json", {"pages": normalized})
        task["confirmed_content"] = {"revision": revision, "pages": normalized}
        task.update(content_pages=normalized, wait_reason=None, question="")
        transition(root, task, "GENERATE", "内容已确认，开始生成文稿")
        return task


def load_outline_document(path: Path) -> dict:
    """Validate the outline file the agent wrote."""
    return {"slides": _slides(_read(path).get("slides"))}


def load_content_document(path: Path) -> dict:
    """Validate the content file the agent wrote."""
    return {"pages": _pages(_read(path).get("pages"))}


def present_outline(root: Path, task: dict, path: Path) -> None:
    slides = _slides(_read(path).get("slides"))
    task["brief_revision"] = int(task.get("brief_revision") or 0) + 1
    task.update(outline=slides, wait_reason="outline", question="请确认或修改大纲", brief_deadline=None)
    write_json(path, {"slides": slides})
    transition(root, task, "WAIT_USER", "等待用户确认大纲")


def present_content(root: Path, task: dict, path: Path) -> None:
    pages = _pages(_read(path).get("pages"))
    task["brief_revision"] = int(task.get("brief_revision") or 0) + 1
    task.update(content_pages=pages, wait_reason="content", question="请确认或精简内容", brief_deadline=None)
    write_json(path, {"pages": pages})
    transition(root, task, "WAIT_USER", "等待用户确认内容")


def load_edit_plan(path: Path) -> OptimizerEditPlan:
    return OptimizerEditPlan.model_validate(_read(path))


def _expect(task: dict, reason: str) -> None:
    if task.get("status") != "WAIT_USER" or task.get("wait_reason") != reason:
        raise ValueError("当前不在确认阶段，请刷新")


def _revision(task: dict, revision: int) -> None:
    if revision != task.get("brief_revision"):
        raise ValueError("版本已过期，请刷新")


def _read(path: Path) -> dict:
    if not path.is_file():
        raise ValueError(f"缺少文件：{path.name}")
    import json

    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path.name} 必须是 JSON 对象")
    return data


def _slides(value: Any) -> list[dict]:
    if not isinstance(value, list) or not value:
        raise ValueError("大纲至少要有一页")
    slides = [_slide(item, index) for index, item in enumerate(value, start=1)]
    if [item["index"] for item in slides] != list(range(1, len(slides) + 1)):
        raise ValueError("大纲页码必须从 1 连续编号")
    return slides


def _slide(item: Any, fallback: int) -> dict:
    if not isinstance(item, dict):
        raise ValueError("大纲页必须是对象")
    title = str(item.get("title") or "").strip()
    if not title:
        raise ValueError("大纲标题不能为空")
    index = item.get("index", fallback)
    if isinstance(index, bool) or not isinstance(index, int) or index < 1:
        raise ValueError("大纲页码无效")
    badge = item.get("badge")
    if badge not in _BADGE:
        raise ValueError("大纲页类型无效")
    return {
        "index": index,
        "title": title,
        "description": str(item.get("description") or "").strip(),
        "badge": _BADGE[badge],
    }


def _pages(value: Any) -> list[dict]:
    if not isinstance(value, list) or not value:
        raise ValueError("内容至少要有一页")
    pages = [_page(item, index) for index, item in enumerate(value, start=1)]
    if [item["index"] for item in pages] != list(range(1, len(pages) + 1)):
        raise ValueError("内容页码必须从 1 连续编号")
    return pages


def _page(item: Any, fallback: int) -> dict:
    if not isinstance(item, dict):
        raise ValueError("内容页必须是对象")
    title = str(item.get("title") or "").strip()
    if not title:
        raise ValueError("内容标题不能为空")
    index = item.get("index", fallback)
    if isinstance(index, bool) or not isinstance(index, int) or index < 1:
        raise ValueError("内容页码无效")
    badge = item.get("badge")
    if badge not in _BADGE:
        raise ValueError("内容页类型无效")
    return {
        "index": index,
        "title": title,
        "body": str(item.get("body") or "").strip(),
        "badge": _BADGE[badge],
    }


def _normalize_answer(answer: Any) -> Any:
    """Accept the frontend's ``custom:`` text as the other-option answer."""
    if isinstance(answer, str) and answer.startswith(_CUSTOM):
        text = answer[len(_CUSTOM):].strip()
        if not text:
            raise ValueError("自定义内容不能为空")
        return {"other": text}
    return answer


def _is_blank(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, list):
        return len(value) == 0
    if isinstance(value, dict):
        return not any(str(item).strip() for item in value.values() if not isinstance(item, list)) and not value.get(
            "ids"
        )
    return False


def _write_answer(data: dict[str, Any], question: BriefQuestion, answer: Any) -> None:
    list_field = question.field in {
        "outline_requirements",
        "reference_materials",
        "templates",
        "content_scope.cover",
        "content_scope.emphasis",
        "content_scope.exclude",
    }
    if isinstance(answer, dict) and answer.get("agent") is True:
        _assign(data, question.field, [_AGENT] if list_field else _AGENT)
        return
    if isinstance(answer, dict) and str(answer.get("other", "")).strip():
        text = str(answer["other"]).strip()
        extra = _option_values(question, answer.get("ids", []))
        if list_field:
            _assign(data, question.field, [*extra, text])
        elif extra:
            _assign(data, question.field, "；".join([*extra, text]))
        else:
            _assign(data, question.field, text)
        return
    if question.kind == "text" or (isinstance(answer, dict) and "text" in answer):
        text = answer.get("text") if isinstance(answer, dict) else answer
        text = str(text).strip()
        if text:
            _assign(data, question.field, [text] if list_field else text)
        return
    values = _option_values(question, answer if isinstance(answer, list) else [answer])
    if not values:
        raise ValueError("选项无效，请刷新")
    if list_field:
        _assign(data, question.field, values)
        return
    if question.kind == "multiple":
        _assign(data, question.field, "；".join(values))
        return
    if len(values) != 1:
        raise ValueError("选项无效，请刷新")
    _assign(data, question.field, values[0])


def _option_values(question: BriefQuestion, selected: Any) -> list[str]:
    if isinstance(selected, str):
        selected = [selected]
    if not isinstance(selected, list):
        raise ValueError("选项无效，请刷新")
    by_id = {item.id: item.value for item in question.options}
    values: list[str] = []
    for item in selected:
        key = str(item).strip()
        if not key:
            continue
        if key not in by_id:
            raise ValueError("选项无效，请刷新")
        values.append(by_id[key])
    return values


def _assign(data: dict[str, Any], field: str, value: Any) -> None:
    cursor = data
    parts = field.split(".")
    for part in parts[:-1]:
        current = cursor.get(part)
        if not isinstance(current, dict):
            current = {}
            cursor[part] = current
        cursor = current
    cursor[parts[-1]] = value


__all__ = [
    "BriefChoice",
    "BriefQuestion",
    "BriefQuestionnaire",
    "answer_questions",
    "collect_questions",
    "confirm_content",
    "confirm_outline",
    "load_edit_plan",
    "present_content",
    "present_outline",
    "start_outline",
]
