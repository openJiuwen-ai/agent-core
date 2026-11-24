# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Tests for the independent outline and content agents."""

from __future__ import annotations

import json
from pathlib import Path

import yaml

from openjiuwen.rsi.artifact_rsi.ppt_opt import agents as agents_package
from openjiuwen.rsi.artifact_rsi.ppt_opt.assembly import agent as assembly_agent
from openjiuwen.rsi.artifact_rsi.ppt_opt.assembly import model as model_module


class _Model:
    def __init__(self, model_client_config, model_config=None):
        self.model_client_config = model_client_config
        self.model_config = model_config


def _write_model_config(path: Path) -> None:
    path.write_text(
        yaml.safe_dump(
            {
                "model_client_config": {
                    "client_provider": "OpenAI",
                    "api_key": "${PPT_OUTLINE_TEST_KEY}",
                    "api_base": "http://localhost",
                    "verify_ssl": False,
                },
                "model_request_config": {"model": "ppt-outline-test", "temperature": 0},
            }
        ),
        encoding="utf-8",
    )


def _capture(monkeypatch):
    captured: dict[str, object] = {}

    def fake_create_deep_agent(*args, **kwargs):
        captured.update(kwargs)
        captured["model"] = args[0] if args else kwargs.get("model")
        return captured

    monkeypatch.setattr(assembly_agent, "create_deep_agent", fake_create_deep_agent)
    monkeypatch.setattr(model_module, "Model", _Model)
    return captured


def test_outline_agent_has_prompt_and_search(monkeypatch, tmp_path: Path) -> None:
    captured = _capture(monkeypatch)
    monkeypatch.setenv("PPT_OUTLINE_TEST_KEY", "sk-test")
    config_path = tmp_path / "model.yaml"
    _write_model_config(config_path)

    created = agents_package.create_ppt_outline_agent(
        workspace=tmp_path / "workspace",
        model_config_ref=str(config_path),
    )

    assert created["card"].name == "ppt_outline"
    assert [type(rail).__name__ for rail in captured["rails"]] == ["SysOperationRail"]
    assert captured["max_iterations"] == 16
    tools = captured["tools"]
    assert len(tools) == 1
    assert tools[0].card.name == "free_search"
    prompt = str(captured["system_prompt"])
    assert "大纲已完成" in prompt
    assert "free_search" in prompt
    assert "检索不可用时按任务说明定" in prompt
    assert "不要自己写脚本去抓网页" in prompt
    assert "不要写内容卡片" in prompt
    assert "reference_materials" in prompt
    assert "templates" in prompt
    assert "任务说明" in prompt
    assert "read_file" in prompt
    assert "write_file" in prompt
    assert "不给文件正文" in prompt
    assert "skill" not in prompt.lower()
    instruction = agents_package.build_outline_instruction(
        brief_path=tmp_path / "spec.json",
        output_path=tmp_path / "outline.md",
    )
    assert "read_file" in instruction
    assert "write_file" in instruction
    assert "任务说明：" in instruction
    assert "spec.json" in instruction
    assert "outline.md" in instruction


def test_design_agent_uses_the_same_assembler(monkeypatch, tmp_path: Path) -> None:
    captured = _capture(monkeypatch)
    monkeypatch.setenv("PPT_OUTLINE_TEST_KEY", "sk-test")
    config_path = tmp_path / "model.yaml"
    _write_model_config(config_path)

    created = agents_package.create_ppt_design_agent(
        workspace=tmp_path / "workspace",
        model_config_ref=str(config_path),
    )

    assert created["card"].name == "ppt_design"
    assert captured["tools"] == []
    assert captured["max_iterations"] == 100
    assert captured["restrict_to_work_dir"] is False
    rails = captured["rails"]
    assert [type(rail).__name__ for rail in rails] == ["SysOperationRail", "SkillUseRail"]
    assert rails[1].enabled_skills == set()
    prompt = str(captured["system_prompt"])
    assert "任务说明" in prompt
    assert "大纲" in prompt
    assert "内容卡片" in prompt
    assert "list_skill" in prompt
    assert "read_file" in prompt
    assert "不给文件正文" in prompt
    assert "page-1.pptx.html" in prompt
    assert 'class="slide"' in prompt
    assert "1920px" in prompt
    instruction = agents_package.build_design_instruction(
        brief_path=tmp_path / "spec.json",
        outline_path=tmp_path / "outline.md",
        content_path=tmp_path / "content.md",
        output_dir=tmp_path / "deck",
        extra_paths={"素材": tmp_path / "notes.md"},
    )
    assert "read_file" in instruction
    assert "page-1.pptx.html" in instruction
    assert "1920px" in instruction
    assert "任务说明：" in instruction
    assert "outline.md" in instruction
    assert "content.md" in instruction
    assert "素材：" in instruction


def test_content_agent_has_prompt_and_search(monkeypatch, tmp_path: Path) -> None:
    captured = _capture(monkeypatch)
    monkeypatch.setenv("PPT_OUTLINE_TEST_KEY", "sk-test")
    config_path = tmp_path / "model.yaml"
    _write_model_config(config_path)

    created = agents_package.create_ppt_content_agent(
        workspace=tmp_path / "workspace",
        model_config_ref=str(config_path),
    )

    assert created["card"].name == "ppt_content"
    assert [type(rail).__name__ for rail in captured["rails"]] == ["SysOperationRail"]
    assert captured["max_iterations"] == 24
    tools = captured["tools"]
    assert len(tools) == 1
    assert tools[0].card.name == "free_search"
    prompt = str(captured["system_prompt"])
    assert "内容卡片生成完成" in prompt
    assert "image_search" not in prompt
    assert "free_search" in prompt
    assert "直接写成内容卡片" in prompt
    assert "不要自己写脚本去抓网页" in prompt
    assert "不要改" in prompt
    assert "reference_materials" in prompt
    assert "templates" in prompt
    assert "大纲" in prompt
    assert "read_file" in prompt
    assert "write_file" in prompt
    assert "不给文件正文" in prompt
    assert "skill" not in prompt.lower()
    instruction = agents_package.build_content_instruction(
        outline_path=tmp_path / "outline.md",
        brief_path=tmp_path / "spec.json",
        output_path=tmp_path / "content.md",
    )
    assert "read_file" in instruction
    assert "write_file" in instruction
    assert "大纲：" in instruction
    assert "任务说明：" in instruction
    assert "content.md" in instruction


def test_edit_plan_agent_reads_unresolved_issues(monkeypatch, tmp_path: Path) -> None:
    captured = _capture(monkeypatch)
    monkeypatch.setenv("PPT_OUTLINE_TEST_KEY", "sk-test")
    config_path = tmp_path / "model.yaml"
    _write_model_config(config_path)

    created = agents_package.create_ppt_edit_plan_agent(
        workspace=tmp_path / "workspace",
        model_config_ref=str(config_path),
    )

    assert created["card"].name == "ppt_edit_plan"
    assert [type(rail).__name__ for rail in captured["rails"]] == ["SysOperationRail"]
    assert captured["max_iterations"] == 12
    assert captured["restrict_to_work_dir"] is False
    assert captured["tools"] == []
    prompt = str(captured["system_prompt"])
    assert "open" in prompt
    assert "read_file" in prompt
    assert "write_file" in prompt
    assert "不给文件正文" in prompt
    assert "skill" not in prompt.lower()
    instruction = agents_package.build_edit_plan_instruction(
        issue_list_path=tmp_path / "issues.json",
        artifact_path=tmp_path / "deck",
        output_path=tmp_path / "edit_plan.json",
    )
    assert "read_file" in instruction
    assert "write_file" in instruction
    assert "问题清单：" in instruction
    assert "issues.json" in instruction
    assert "edit_plan.json" in instruction
    assert "`target.slide` 写 `null`" in prompt
    assert "每条修改再写自己的 `source_issue_ids`" in prompt


def test_edit_plan_accepts_whole_deck_edit(tmp_path: Path) -> None:
    from openjiuwen.rsi.artifact_rsi.ppt_opt.flow.pipeline import load_edit_plan

    path = tmp_path / "edit_plan.json"
    path.write_text(json.dumps({
        "plan_id": "plan-eval-v2",
        "base_artifact_id": "ppt-v0",
        "optimization_scope": "global",
        "objective": "统一红金配色",
        "source_issue_ids": ["instruction:visual", "spatial.low_contrast-1"],
        "execution_mode": "modify_existing",
        "edits": [
            {
                "edit_id": "EDIT-001",
                "target": {"slide": None, "element_ids": ["page-1", "page-2"]},
                "action": "visual_design",
                "instruction": "全书改为红金",
                "acceptance_criteria": ["出现红色主色"],
                "priority": "high",
                "source_issue_ids": ["instruction:visual"],
            },
            {
                "edit_id": "EDIT-002",
                "target": {"slide": 1, "element_ids": ["h1"]},
                "action": "visual_fix",
                "instruction": "封面标题改为可见金色",
                "acceptance_criteria": ["标题可见"],
                "priority": "high",
                "source_issue_ids": ["spatial.low_contrast-1"],
            },
        ],
    }, ensure_ascii=False), encoding="utf-8")
    plan = load_edit_plan(path)
    assert plan.edits[0].target.slide is None
    assert plan.edits[0].source_issue_ids == ["instruction:visual"]
    assert plan.edits[1].target.slide == 1


def test_edit_agent_uses_the_same_assembler(monkeypatch, tmp_path: Path) -> None:
    captured = _capture(monkeypatch)
    monkeypatch.setenv("PPT_OUTLINE_TEST_KEY", "sk-test")
    config_path = tmp_path / "model.yaml"
    _write_model_config(config_path)

    created = agents_package.create_ppt_edit_agent(
        workspace=tmp_path / "workspace",
        model_config_ref=str(config_path),
    )

    assert created["card"].name == "ppt_edit"
    assert captured["tools"] == []
    assert captured["max_iterations"] == 100
    assert captured["restrict_to_work_dir"] is False
    rails = captured["rails"]
    assert [type(rail).__name__ for rail in rails] == ["SysOperationRail", "SkillUseRail"]
    assert rails[1].enabled_skills == set()
    prompt = str(captured["system_prompt"])
    assert "修改计划" in prompt
    assert "fixed" in prompt
    assert "unresolved" in prompt
    assert "list_skill" in prompt
    assert "read_file" in prompt
    assert "不给文件正文" in prompt
    assert "`target.slide` 是页码时只改这一页" in prompt
    assert "为 `null` 时这条修改作用于整份文稿" in prompt
    instruction = agents_package.build_edit_instruction(
        edit_plan_path=tmp_path / "edit_plan.json",
        artifact_path=tmp_path / "deck",
        output_dir=tmp_path / "repaired",
        status_path=tmp_path / "repair_status.json",
    )
    assert "read_file" in instruction
    assert "修改计划：" in instruction
    assert "修复情况：" in instruction
    assert "repair_status.json" in instruction
