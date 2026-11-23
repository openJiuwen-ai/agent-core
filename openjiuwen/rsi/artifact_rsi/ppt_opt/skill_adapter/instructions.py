# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Turn a Brief or an Edit Plan into one natural-language instruction."""

from __future__ import annotations

from pathlib import Path

from openjiuwen.rsi.artifact_rsi.ppt_opt.brief.schema import PptBrief, SlideCount
from openjiuwen.rsi.artifact_rsi.ppt_opt.skill_adapter.schema import EditPlan

_PACKAGE = Path(__file__).resolve().parent
_GENERATE_SKILL = _PACKAGE / "skills" / "generate" / "SKILL.md"
_EDIT_SKILL = _PACKAGE / "skills" / "edit" / "SKILL.md"
_MODIFY_SKILL = _PACKAGE / "skills" / "modify" / "SKILL.md"

_KIND = {
    "topic": "新建",
    "material": "素材",
    "template": "模板",
}
_SCOPE = {
    "local": "只改下面点名的页",
    "global": "按下面每一条修改处理整份文稿",
}


def _host_skill_dir() -> Path:
    """Prefer the installed host skill, otherwise use the bundled skill."""
    installed = (
        Path.home()
        / ".jiuwenswarm"
        / "service_default"
        / "agent_default"
        / "agent"
        / "jiuwenclaw_workspace"
        / "skills"
        / "pptx-craft"
    )
    return installed if (installed / "SKILL.md").is_file() else _PACKAGE.parent / "pptx-craft"


def build_generate_instruction(brief: PptBrief, *, html_only: bool = True) -> str:
    """Describe one confirmed brief, then attach the HTML generate skill."""
    lines = [
        "这是一次生成。按下面的 Brief 执行。技能不接收 Brief JSON。",
        f"输入：{_KIND[brief.input_kind]}",
        f"主题：{brief.topic}",
        _slide_line(brief.slide_count),
        _optional("受众", brief.audience),
        _optional("汇报目的", brief.presentation_purpose),
        _list_block("页级硬要求", brief.hard_requirements),
        _optional("视觉原话", brief.visual_requirements),
        _list_block("素材路径", brief.material_paths),
        _template_line(brief),
        "没写的受众、目的、页数保持原样，不要补默认值。",
    ]
    if html_only:
        lines.extend((
            "Brief 已确认。按技能正文编写逐页 HTML；不要直接生成 PPTX。",
            "技能正文：",
            _GENERATE_SKILL.read_text(encoding="utf-8").strip(),
        ))
    return "\n".join(line for line in lines if line)


def build_edit_instruction(
    brief: PptBrief,
    *,
    base_pptx: str | Path | None = None,
    output_pptx: str | Path | None = None,
) -> str:
    """Describe one edit brief, then attach the edit skill."""
    source = base_pptx or brief.source_pptx
    lines = [
        "这是一次编辑。按下面的 Brief 执行。技能不接收 Brief JSON。",
        _path_line("原件", source),
        _path_line("产物文件", output_pptx),
        "只改副本，不覆盖原件。" if source else "",
        "按技能正文执行。先 configure()，再改页。",
        f"要改的文件：{brief.source_pptx}",
        _list_block("改动", brief.hard_requirements) or "改动：按用户写进 Brief 的原话处理。",
        _optional("视觉原话", brief.visual_requirements),
        "用户点了页码就只改这些页。没点页码就按原话处理，不要编页码。没提到的页保持原内容。",
        "不要补主题、页数、受众或风格。",
        "技能正文：",
        _skill_body(_EDIT_SKILL, _host_skill_dir()),
    ]
    return "\n".join(line for line in lines if line)


def build_modify_instruction(
    plan: EditPlan,
    *,
    base_pptx: str | Path | None = None,
    output_pptx: str | Path | None = None,
    html_only: bool = True,
) -> str:
    """Describe one Edit Plan, then attach the modify skill."""
    lines = [
        "这是一次修改。按下面的 Edit Plan 执行。技能不接收计划 JSON。",
        _path_line("原件", base_pptx),
        _path_line("产物文件", output_pptx),
        "只改副本，不覆盖原件。" if base_pptx else "",
        f"计划：{plan.plan_id}",
        f"范围：{plan.optimization_scope}。{_SCOPE[plan.optimization_scope]}。",
        _edits(plan),
        _list_block("保留", plan.preserve),
    ]
    if html_only:
        lines.extend((
            "逐页把计划要求的改动写回指定的 page-N.pptx.html，再重新读取核对；只在回复中说明不算完成。",
            "目标页渲染后应有与计划一致的可见变化；只改注释、空白或隐藏元素不算完成。",
            "不要直接生成 PPTX。",
            "技能正文：",
            _MODIFY_SKILL.read_text(encoding="utf-8").strip(),
        ))
    return "\n".join(line for line in lines if line)


def _edits(plan: EditPlan) -> str:
    lines = ["修改："]
    for edit in plan.edits:
        lines.append(f"- {edit.edit_id} 第 {edit.target.slide} 页：{edit.instruction}")
        if edit.acceptance_criteria:
            lines.append("  验收：" + "；".join(edit.acceptance_criteria))
    return "\n".join(lines)


def _slide_line(count: SlideCount | None) -> str:
    if count is None or not count.stated:
        return "页数：未说明。不要补页数。"
    if count.target is not None and count.min is None and count.max is None:
        return f"页数：正好 {count.target} 页。"
    if count.min is not None and count.max is not None:
        span = f"{count.min} 到 {count.max} 页"
    elif count.min is not None:
        span = f"至少 {count.min} 页"
    else:
        span = f"至多 {count.max} 页"
    if count.target is not None:
        return f"页数：正好 {count.target} 页，且在{span}内。"
    return f"页数：{span}。"


def _template_line(brief: PptBrief) -> str:
    if brief.input_kind != "template":
        return ""
    if brief.template_branch:
        reason = f"（{brief.template_reason}）" if brief.template_reason else ""
        return f"模板分支：{brief.template_branch}{reason}。"
    reason = brief.template_reason or "未给出"
    return f"模板分支：未说明（{reason}）。"


def _path_line(label: str, path: str | Path | None) -> str:
    if path is None or not str(path).strip():
        return ""
    return f"{label}：{path}"


def _optional(label: str, value: str) -> str:
    text = value.strip()
    if not text:
        return ""
    return f"{label}：{text}"


def _skill_body(path: Path, skill_dir: Path) -> str:
    text = path.read_text(encoding="utf-8")
    return text.replace("{skill_directory}", str(skill_dir)).strip()


def _list_block(label: str, items: list[str]) -> str:
    if not items:
        return ""
    body = "\n".join(f"- {item}" for item in items)
    return f"{label}：\n{body}"


__all__ = ["build_edit_instruction", "build_generate_instruction", "build_modify_instruction"]
