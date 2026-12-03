# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Tests for the independent outline and content agents."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from openjiuwen.harness.tools import ListSkillTool, SkillTool
from openjiuwen.rsi.artifact_rsi.ppt_opt import agents as agents_package
from openjiuwen.rsi.artifact_rsi.ppt_opt.agents import host_skill
from openjiuwen.rsi.artifact_rsi.ppt_opt.assembly import agent as assembly_agent
from openjiuwen.rsi.artifact_rsi.ppt_opt.assembly import model as model_module
from openjiuwen.rsi.artifact_rsi.ppt_opt.logging import logging_scope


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


def _write_skill(root, folder, *, tagged):
    directory = root / folder
    directory.mkdir(parents=True)
    metadata = "metadata: {ppt-rsi: html-slide}\n" if tagged else ""
    (directory / "SKILL.md").write_text(
        f"---\nname: {folder}\ndescription: PPT page layout\n{metadata}---\nUse a readable grid.\n",
        encoding="utf-8",
    )
    return directory


@pytest.fixture
def host_ppt_skill(tmp_path, monkeypatch):
    root = tmp_path / "host-skills"
    monkeypatch.setattr(host_skill, "_host_root", lambda: root)
    _write_skill(root, "other-slide-design", tagged=True)
    return root


async def _assert_only_ppt_skill(rail):
    await rail._prepare_skills()
    listing = await ListSkillTool(get_skills=rail.get_skills_for_session).invoke({})
    assert [skill["name"] for skill in listing.data["skills"]] == ["other-slide-design"]

    async def read_file(path):
        return SimpleNamespace(code=0, data=SimpleNamespace(content=Path(path).read_text(encoding="utf-8")))

    operation = SimpleNamespace(fs=lambda: SimpleNamespace(read_file=read_file))
    result = await SkillTool(operation, rail.get_skills_for_session).invoke({"skill_name": "other-slide-design"})
    assert result.success
    assert "Use a readable grid." in result.data["skill_content"]


@pytest.mark.asyncio
async def test_ppt_skill_resolution_filters_paths_and_honors_explicit_names(tmp_path, host_ppt_skill):
    first, second = tmp_path / "first", tmp_path / "second"
    legacy = _write_skill(first, "other-slide-design", tagged=False)
    qualified = _write_skill(second, "other-slide-design", tagged=True)
    _write_skill(second, "merely-mentions-ppt", tagged=False)

    config = host_skill.PptSkillConfig(directories=(str(first), str(second)))
    mount = host_skill.resolve_ppt_skills(config)
    rail = mount.rail()
    await rail._prepare_skills()
    assert [skill.directory for skill in rail.get_skills_for_session()] == [qualified]
    assert mount.root == second

    explicit = config.model_copy(update={"enabled_skills": (legacy.name,)})
    rail = host_skill.resolve_ppt_skills(explicit).rail()
    await rail._prepare_skills()
    assert [skill.directory for skill in rail.get_skills_for_session()] == [legacy]

    missing = host_skill.PptSkillConfig(directories=(str(tmp_path / "missing"),))
    with logging_scope(tmp_path):
        fallback = host_skill.resolve_ppt_skills(missing)
    assert fallback.root == host_ppt_skill
    log = (tmp_path / "logs" / "pipeline.log").read_text(encoding="utf-8").splitlines()
    notice, = [row for line in log if (row := json.loads(line))["metadata"]["event"] == "ppt.skills.unavailable"]
    assert notice["log_level"] == "WARNING"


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


@pytest.mark.asyncio
async def test_design_agent_uses_the_same_assembler(monkeypatch, tmp_path: Path, host_ppt_skill) -> None:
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
    await _assert_only_ppt_skill(rails[1])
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
    assert "嵌套不超过 15 层" in prompt
    assert "嵌套不超过 15 层" in instruction
    assert "display:contents" in prompt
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

    created = agents_package.create_ppt_edit_agent(
        workspace=tmp_path / "workspace",
        model_config_ref=str(config_path),
    )

    assert created["card"].name == "ppt_edit"
    assert [type(rail).__name__ for rail in captured["rails"]] == ["SysOperationRail"]
    assert captured["max_iterations"] == 100
    assert captured["restrict_to_work_dir"] is False
    assert captured["tools"] == []
    assert captured["enable_subagent_runtime"] is True
    assert len(captured["subagents"]) == 1
    prompt = str(captured["system_prompt"])
    assert "同一次做完" in prompt
    assert "先写修改计划，再派发，再验收" in prompt
    assert "计划落盘后继续派发" in prompt
    assert "open" in prompt
    assert "read_file" in prompt
    assert "write_file" in prompt
    assert "不给文件正文" in prompt
    assert "原材料" in prompt
    assert "page-N.pptx.html" in prompt
    assert "`target.slide` 写 `null`" in prompt
    assert "每条修改再写自己的 `source_issue_ids`" in prompt
    instruction = agents_package.build_edit_instruction(
        issue_list_path=tmp_path / "issues.json",
        artifact_path=tmp_path / "deck",
        plan_path=tmp_path / "edit_plan.json",
        output_dir=tmp_path / "repaired",
        status_path=tmp_path / "repair_status.json",
        rubric_path=tmp_path / "edit_rubrics.json",
        brief_path=tmp_path / "brief.json",
        content_path=tmp_path / "content.json",
        page_paths=[tmp_path / "deck" / "page-2.pptx.html"],
        material_paths=[tmp_path / "notes.md"],
    )
    assert "read_file" in instruction
    assert "write_file" in instruction
    assert "这一次先写修改计划，再派发和验收" in instruction
    assert "问题点到的页面文件" in instruction
    assert "问题清单：" in instruction
    assert "探针 rubric：" in instruction
    assert "任务说明：" in instruction
    assert "内容卡片：" in instruction
    assert "页面：" in instruction
    assert "原材料：" in instruction
    assert "page-2.pptx.html" in instruction
    assert "notes.md" in instruction
    assert "issues.json" in instruction
    assert "edit_plan.json" in instruction
    assert "edit_rubrics.json" in instruction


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


@pytest.mark.asyncio
async def test_edit_agent_uses_the_same_assembler(monkeypatch, tmp_path: Path, host_ppt_skill) -> None:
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
    assert captured["enable_subagent_runtime"] is True
    assert [type(rail).__name__ for rail in captured["rails"]] == ["SysOperationRail"]
    subagents = captured["subagents"]
    assert len(subagents) == 1
    page_agent = subagents[0]
    assert page_agent.agent_card.name == "ppt_page_edit"
    assert page_agent.can_delegate is False
    assert page_agent.restrict_to_work_dir is False
    assert page_agent.max_iterations == 40
    assert "不要自测" in page_agent.system_prompt
    assert "list_skill" in page_agent.system_prompt
    assert "1920px" in page_agent.system_prompt
    assert "嵌套不超过 15 层" in page_agent.system_prompt
    assert "display:contents" in page_agent.system_prompt
    forked = [rail.fork_for_agent() for rail in page_agent.rails]
    assert [type(rail).__name__ for rail in forked] == ["SysOperationRail", "SkillUseRail"]
    await _assert_only_ppt_skill(forked[1])
    assert page_agent.rails[0].fork_for_agent() is not forked[0]
    prompt = str(captured["system_prompt"])
    assert "修改计划" in prompt
    assert "fixed" in prompt
    assert "unresolved" in prompt
    assert "subagent_spawn" in prompt
    assert "subagent_wait" in prompt
    assert "subagent_send_input" in prompt
    assert "subagent_close" in prompt
    assert "ppt_page_edit" in prompt
    assert "2400000" in prompt
    assert "同时在跑的子代理最多 4 个" in prompt
    assert "要守" in prompt
    assert "要修" in prompt
    assert "list_skill" not in prompt
    assert "不写 HTML" in prompt
    assert "read_file" in prompt
    assert "不给文件正文" in prompt
    assert "未点名的页必须与原页相同" in prompt
    assert "`target.slide` 为 `null` 的修改拆进每一页的任务" in prompt
    instruction = agents_package.build_edit_instruction(
        plan_path=tmp_path / "edit_plan.json",
        artifact_path=tmp_path / "deck",
        output_dir=tmp_path / "repaired",
        status_path=tmp_path / "repair_status.json",
    )
    assert "read_file" in instruction
    assert "这一次先写修改计划，再派发和验收" in instruction
    assert "ppt_page_edit" in instruction
    assert "同时最多 4 个" in instruction
    assert "要守的名单为空" in instruction
    assert "修改计划：" in instruction
    assert "修复情况：" in instruction
    assert "repair_status.json" in instruction
    with_rubric = agents_package.build_edit_instruction(
        plan_path=tmp_path / "edit_plan.json",
        artifact_path=tmp_path / "deck",
        output_dir=tmp_path / "repaired",
        status_path=tmp_path / "repair_status.json",
        rubric_path=tmp_path / "edit_rubrics.json",
    )
    assert "探针 rubric：" in with_rubric
    assert "edit_rubrics.json" in with_rubric
