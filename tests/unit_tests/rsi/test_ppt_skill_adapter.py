# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Tests for Brief and Edit Plan instruction text."""

from __future__ import annotations

from pathlib import Path

from openjiuwen.rsi.artifact_rsi.ppt_opt.brief.schema import PptBrief
from openjiuwen.rsi.artifact_rsi.ppt_opt.skill_adapter import (
    EditPlan,
    build_generate_instruction,
    build_edit_instruction,
    build_modify_instruction,
)
from openjiuwen.rsi.artifact_rsi.ppt_opt.skill_adapter.instructions import relay_skill_dir


def _brief(**overrides) -> PptBrief:
    data = {
        "input_kind": "topic",
        "topic": "新品发布",
        "status": "confirmed",
    }
    data.update(overrides)
    return PptBrief.model_validate(data)


def _plan() -> EditPlan:
    return EditPlan.model_validate(
        {
            "plan_id": "plan-v3",
            "optimization_scope": "local",
            "edits": [
                {
                    "edit_id": "EDIT-001",
                    "target": {"slide": 5},
                    "instruction": "重新设计架构图",
                    "acceptance_criteria": ["层次清晰", "文字可读"],
                }
            ],
            "preserve": ["全局配色", "其他已确认页面"],
        }
    )


def test_generate_instruction_leaves_unstated_fields_empty() -> None:
    text = build_generate_instruction(_brief())

    task, _, _skill = text.partition("技能正文：")
    assert "输入：新建" in task
    assert "主题：新品发布" in task
    assert "页数：未说明" in task
    assert "受众：" not in task
    assert "business-classic" not in task
    assert "不要补页数" in task
    assert "pptx-craft" in task
    assert str(relay_skill_dir()) in task
    assert "新建路由" in task
    assert "不要进入引导模式" in task
    assert "不要搜索磁盘" in task
    assert "cli.js" not in task
    assert "技能不接收 Brief JSON" in task
    assert "open_pptx" in _skill
    assert str(relay_skill_dir() / "packages" / "cli" / "dist" / "cli.js") in _skill
    assert str(relay_skill_dir() / "references" / "routes" / "template-pack.md") in _skill
    assert "./references/" not in _skill


def test_generate_instruction_keeps_stated_bounds_and_materials(tmp_path: Path) -> None:
    material = tmp_path / "notes.docx"
    text = build_generate_instruction(
        _brief(
            input_kind="material",
            audience="销售团队",
            presentation_purpose="新品发布",
            slide_count={"min": 8, "max": 12},
            material_paths=[str(material)],
            hard_requirements=["竞品只放一页"],
            visual_requirements="封面留白多一些",
        )
    )

    assert "输入：素材" in text
    assert "页数：8 到 12 页" in text
    assert "受众：销售团队" in text
    assert "汇报目的：新品发布" in text
    assert "竞品只放一页" in text
    assert "封面留白多一些" in text
    assert str(material) in text


def test_generate_template_keeps_resolved_branch() -> None:
    text = build_generate_instruction(
        _brief(
            input_kind="template",
            template_branch="fill-direct",
            template_reason="raw_pptx_source",
        )
    )

    assert "输入：模板" in text
    assert "模板分支：fill-direct（raw_pptx_source）" in text


def test_modify_instruction_translates_the_edit_plan() -> None:
    text = build_modify_instruction(_plan())

    assert "计划：plan-v3" in text
    assert "范围：local。只改下面点名的页。" in text
    assert "EDIT-001 第 5 页：重新设计架构图" in text
    assert "层次清晰" in text
    assert "全局配色" in text
    assert "技能不接收计划 JSON" in text
    assert "不覆盖原件" in text
    assert "prepare-pptx-copy" in text
    assert "open_pptx" in text
    assert str(relay_skill_dir() / "references" / "routes" / "edit-live-pptx.md") in text
    assert "../routes/" not in text


def test_edit_instruction_translates_the_brief() -> None:
    text = build_edit_instruction(
        PptBrief.model_validate(
            {
                "input_kind": "edit",
                "source_pptx": "D:/deck.pptx",
                "hard_requirements": ["把第 3 页标题改成红色"],
                "status": "confirmed",
            }
        )
    )

    assert "这是一次编辑" in text
    assert "原件：D:/deck.pptx" in text
    assert "打开和保存的都是产物文件" in text
    assert "把第 3 页标题改成红色" in text
    assert "不要编页码" in text
    assert "技能不接收 Brief JSON" in text
    assert "Edit Plan" not in text


def test_skill_directory_stays_on_the_bundled_tree(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    installed = tmp_path / ".jiuwenswarm/service_default/agent_default/agent/jiuwenclaw_workspace/skills/pptx-craft"
    installed.mkdir(parents=True)
    (installed / "SKILL.md").write_text("fixture", encoding="utf-8")
    assert (relay_skill_dir() / "SKILL.md").is_file()
    assert relay_skill_dir() != installed
