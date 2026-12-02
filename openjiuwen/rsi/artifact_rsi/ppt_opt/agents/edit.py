# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Edit agent: plan one repair, dispatch page subagents, and accept those pages.

Planning, dispatch, and acceptance happen in one conversation. The agent does
not write HTML. Each page is edited by one subagent, using the persistent
subagent runtime already in the harness.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable

from openjiuwen.core.foundation.llm import Model
from openjiuwen.core.single_agent.schema.agent_card import AgentCard
from openjiuwen.harness.rails import SkillUseRail, SysOperationRail
from openjiuwen.harness.rails.base import DeepAgentRail
from openjiuwen.harness.schema.config import SubAgentConfig
from openjiuwen.rsi.artifact_rsi.ppt_opt.agents.host_skill import host_skill_dir
from openjiuwen.rsi.artifact_rsi.ppt_opt.assembly import assemble_ppt_agent
from openjiuwen.rsi.artifact_rsi.ppt_opt.html_pages import page_files

_PROMPT_PATH = Path(__file__).resolve().parent / "prompts" / "edit.md"
_PAGE_PROMPT_PATH = Path(__file__).resolve().parent / "prompts" / "page_edit.md"
_HOST_SKILLS = host_skill_dir().parent
_MAX_ITERATIONS = 100
_PAGE_ITERATIONS = 40
# One subagent turn. The runtime wait ceiling is one hour; 40 minutes matches
# the subagent turn timeout, and a page gets at most one follow-up turn.
PAGE_WAIT_MS = 2_400_000
# In-flight page editors. The runtime allows 20 slots; a full deck must not take all of them at once.
PAGE_SPAWN_LIMIT = 4
PAGE_SUBAGENT = "ppt_page_edit"


class _FreshRail(DeepAgentRail):
    """Build a new rail for every page subagent. The spec itself is shared."""

    def __init__(self, factory: Callable[[], Any]) -> None:
        super().__init__()
        self._factory = factory

    def fork_for_agent(self) -> Any:
        return self._factory()


def _page_subagent() -> SubAgentConfig:
    """One page editor. It cannot spawn, and it can write outside its own dir."""
    return SubAgentConfig(
        agent_card=AgentCard(
            name=PAGE_SUBAGENT,
            description="按任务改一页 HTML，写到指定的产物路径。",
        ),
        system_prompt=_PAGE_PROMPT_PATH.read_text(encoding="utf-8"),
        rails=[
            _FreshRail(SysOperationRail),
            _FreshRail(
                lambda: SkillUseRail(
                    skills_dir=str(_HOST_SKILLS),
                    skill_mode=SkillUseRail.SKILL_MODE_AUTO_LIST,
                    include_tools=False,
                )
            ),
        ],
        enable_task_loop=False,
        max_iterations=_PAGE_ITERATIONS,
        restrict_to_work_dir=False,
        can_delegate=False,
    )


def _system_prompt() -> str:
    return (
        _PROMPT_PATH.read_text(encoding="utf-8")
        .replace("{page_subagent}", PAGE_SUBAGENT)
        .replace("{page_wait_ms}", str(PAGE_WAIT_MS))
        .replace("{page_spawn_limit}", str(PAGE_SPAWN_LIMIT))
    )


def create_ppt_edit_agent(
    *,
    workspace: str | Path,
    model_config_ref: str | None = None,
    model: Model | None = None,
    max_iterations: int | None = None,
) -> Any:
    """Create the agent that plans a repair, dispatches pages, and accepts them."""
    return assemble_ppt_agent(
        name="ppt_edit",
        description="Plans a repair from open issues and passed probes, then accepts each edited page.",
        system_prompt=_system_prompt(),
        workspace=workspace,
        max_iterations=_MAX_ITERATIONS if max_iterations is None else max_iterations,
        model=model,
        model_config_ref=model_config_ref,
        rails=[SysOperationRail()],
        subagents=[_page_subagent()],
        enable_subagent_runtime=True,
        restrict_to_work_dir=False,
    )


def build_edit_instruction(
    *,
    artifact_path: str | Path,
    plan_path: str | Path,
    output_dir: str | Path,
    status_path: str | Path,
    rubric_path: str | Path | None = None,
    issue_list_path: str | Path | None = None,
    brief_path: str | Path | None = None,
    outline_path: str | Path | None = None,
    content_path: str | Path | None = None,
    page_paths: list[str | Path] | None = None,
    material_paths: list[str | Path] | None = None,
    template_paths: list[str | Path] | None = None,
    follow_existing_plan: bool = False,
) -> str:
    """Tell the edit agent where to read and write for this one conversation."""
    if follow_existing_plan:
        opening = "修改计划已经写好。按这份计划派发和验收，不要重写计划，不要改问题清单。"
    else:
        opening = "这一次先写修改计划，再派发和验收。"
    lines = [
        opening,
        f"你不写 HTML。点名的页交给子代理 {PAGE_SUBAGENT}，同时最多 {PAGE_SPAWN_LIMIT} 个。谁先交回就验收谁，空出名额再派下一页。",
        f"每次 subagent_wait 只等一个子代理，timeout_ms 用 {PAGE_WAIT_MS}。",
        "按这些路径读问题、探针 rubric、当前页面，以及给出的任务说明、大纲、内容卡片和原材料。消息里只有路径，用 read_file 读，用 write_file 写。不要改这些输入，也不要把文件正文写进回复。",
    ]
    if not follow_existing_plan:
        lines.append("写计划前先读问题点到的页面文件，对照相关原材料里的事实、数字和出处。不要只看目录。")
    _named_path(lines, "问题清单", issue_list_path)
    if rubric_path is None:
        lines.append("没有探针 rubric 文件。要守的名单为空。要修的问题按计划里的 acceptance_criteria 验收。")
    else:
        lines.append(f"探针 rubric：{rubric_path}")
    lines.append(f"当前文稿：{artifact_path}")
    _list_paths(lines, "页面", page_paths)
    _named_path(lines, "任务说明", brief_path)
    _named_path(lines, "大纲", outline_path)
    _named_path(lines, "内容卡片", content_path)
    _list_paths(lines, "原材料", material_paths)
    _list_paths(lines, "模板", template_paths)
    lines.append(f"修改计划：{plan_path}")
    lines.append(f"产物目录：{output_dir}")
    lines.append(f"修复情况：{status_path}")
    return "\n".join(lines)


def plan_sources(root: str | Path, artifact_path: str | Path) -> dict[str, Any]:
    """Collect the deck pages and saved source records the plan phase should read."""
    workspace = Path(root)
    artifact = Path(artifact_path)
    materials, templates = _recorded_sources(workspace)
    brief = workspace / "brief.json"
    outline = workspace / "outline.json"
    content = workspace / "content.json"
    return {
        "brief_path": brief if brief.is_file() else None,
        "outline_path": outline if outline.is_file() else None,
        "content_path": content if content.is_file() else None,
        "page_paths": [str(page_files(artifact)[number]) for number in sorted(page_files(artifact))]
        if artifact.is_dir()
        else [],
        "material_paths": materials,
        "template_paths": templates,
    }


def _recorded_sources(workspace: Path) -> tuple[list[str], list[str]]:
    task = _load_object(workspace / "task.json")
    brief = _load_object(workspace / "brief.json")
    materials = _existing_files([*_strings(task.get("source_materials")), *_strings(brief.get("reference_materials"))])
    templates = _existing_files([*_strings(task.get("source_templates")), *_strings(brief.get("templates"))])
    return materials, templates


def _strings(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    texts = (str(item or "").strip() for item in value)
    return [text for text in texts if text]


def _existing_files(candidates: list[str]) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for text in candidates:
        if text in seen:
            continue
        try:
            exists = Path(text).is_file()
        except OSError:
            exists = False
        if not exists:
            continue
        seen.add(text)
        found.append(text)
    return found


def _load_object(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _named_path(lines: list[str], label: str, path: str | Path | None) -> None:
    if path:
        lines.append(f"{label}：{path}")


def _list_paths(lines: list[str], label: str, paths: list[str | Path] | None) -> None:
    items = [str(path) for path in paths or [] if str(path).strip()]
    if not items:
        return
    lines.append(f"{label}：")
    lines.extend(f"- {path}" for path in items)


__all__ = [
    "PAGE_SUBAGENT",
    "PAGE_WAIT_MS",
    "build_edit_instruction",
    "create_ppt_edit_agent",
    "plan_sources",
]
