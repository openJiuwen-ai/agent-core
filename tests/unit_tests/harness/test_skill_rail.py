# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any, Dict, List

import pytest

from openjiuwen.core.foundation.llm.model import init_model
from openjiuwen.core.foundation.llm.schema.message import SystemMessage
from openjiuwen.core.runner.runner import Runner
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext, ModelCallInputs
from openjiuwen.core.single_agent.schema.agent_card import AgentCard
from openjiuwen.core.sys_operation import (
    LocalWorkConfig,
    OperationMode,
    SysOperationCard,
)
from openjiuwen.harness import Workspace
from openjiuwen.harness.factory import create_deep_agent
from openjiuwen.harness.prompts.builder import PromptSection, SystemPromptBuilder
from openjiuwen.harness.prompts.prompt_attachment_manager import PromptAttachmentManager
from openjiuwen.harness.rails.skills.skill_use_rail import SkillUseRail
from openjiuwen.harness.tools import ListSkillTool
from openjiuwen.harness.tools.skills.skill_tool import SKILL_TOOL_MARKDOWN_IMAGES_HINT


class _DummyResponse:
    def __init__(self, content: str):
        self.content = content


class _DummyModel:
    def __init__(self, content: str):
        self._content = content
        self.calls: List[Dict[str, Any]] = []

    async def invoke(self, *args, **kwargs):
        self.calls.append({"args": args, "kwargs": kwargs})
        return _DummyResponse(self._content)


class _DummyEvolutionStore:
    def __init__(self, texts: Dict[str, str]):
        self.texts = texts

    async def format_desc_experience_text(self, skill_name: str) -> str:
        return self.texts.get(skill_name, "")


class _SessionState:
    def __init__(self, session_id: str, state: Dict[str, Any] | None = None):
        self.session_id = session_id
        self.state = state or {}

    def get_session_id(self) -> str:
        return self.session_id

    def get_state(self, key: str | None = None):
        return self.state if key is None else self.state.get(key)

    def update_state(self, data: Dict[str, Any]) -> None:
        self.state.update(data)


class _TrackingSkillUseRail(SkillUseRail):
    """Test-only SkillUseRail that records _load_skill calls via subclass override."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.load_calls: List[str] = []

    async def _load_skill(self, skill_dir, update_at):
        self.load_calls.append(skill_dir.name)
        return await super()._load_skill(skill_dir, update_at)


def _write_skill(
    root: Path,
    name: str,
    description: str,
    body: str = "",
) -> Path:
    """Create a minimal skill directory with SKILL.md."""
    skill_dir = root / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    skill_md = skill_dir / "SKILL.md"
    skill_md.write_text(
        "---\n"
        f"name: {name}\n"
        f"description: {description}\n"
        "---\n\n"
        f"# {name}\n{body}",
        encoding="utf-8",
    )
    return skill_dir


def _make_sys_operation(tmp_path: Path):
    """Create a local SysOperation for tests."""
    card = SysOperationCard(
        id=f"test_skill_rail_sysop_{tmp_path.name}",
        mode=OperationMode.LOCAL,
        work_config=LocalWorkConfig(work_dir=str(tmp_path)),
    )
    Runner.resource_mgr.add_sys_operation(card)
    return Runner.resource_mgr.get_sys_operation(card.id)


def _make_agent(sys_operation, workspace):
    """Create a DeepAgent for tests."""
    model = init_model(
        provider="OpenAI",
        model_name="dummy-model",
        api_key="dummy-key",
        api_base="https://example.com/v1",
        verify_ssl=False,
    )
    return create_deep_agent(
        model=model,
        card=AgentCard(name="test_skill_agent", description="test skill agent"),
        system_prompt="You are a test assistant.",
        max_iterations=3,
        enable_task_loop=False,
        workspace=workspace,
        sys_operation=sys_operation
    )


def _sorted_skill_names(skills) -> List[str]:
    return sorted(skill.name for skill in skills)


@pytest.mark.asyncio
async def test_skill_rail_all_mode_loads_skills_on_before_invoke(tmp_path: Path):
    """SkillUseRail should auto-load skills in before_invoke without explicit prepare()."""
    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)

    _write_skill(skills_root, "invoice-parser", "Parse invoice pdf files")
    _write_skill(skills_root, "xlsx-writer", "Write xlsx reports")

    skill_rail = SkillUseRail(
        skills_dir=str(skills_root),
        skill_mode="all",
        include_tools=True,
    )

    ctx = AgentCallbackContext(
        agent=None,
        inputs=None,
        session=None,
    )

    await skill_rail.before_invoke(ctx)

    assert _sorted_skill_names(skill_rail.skills) == [
        "invoice-parser",
        "xlsx-writer",
    ]
    assert _sorted_skill_names(skill_rail.skills_meta) == [
        "invoice-parser",
        "xlsx-writer",
    ]


@pytest.mark.asyncio
async def test_skill_rail_all_mode_injects_skill_prompt(tmp_path: Path):
    """All mode should add skills section to builder before model call."""
    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)

    _write_skill(skills_root, "invoice-parser", "Parse invoice pdf files")
    _write_skill(skills_root, "xlsx-writer", "Write xlsx reports")

    sys_operation = _make_sys_operation(tmp_path)
    skill_rail = SkillUseRail(
        skills_dir=str(skills_root),
        skill_mode="all",
        include_tools=True,
    )
    skill_rail.set_workspace(Workspace(root_path=str(tmp_path)))
    skill_rail.set_sys_operation(sys_operation)

    # Simulate what _create_react_agent does: provide a builder on the rail.
    builder = SystemPromptBuilder()
    builder.add_section(PromptSection(
        name="identity",
        content={"cn": "Base system prompt.", "en": "Base system prompt."},
    ))
    skill_rail.system_prompt_builder = builder

    ctx = AgentCallbackContext(
        agent=None,
        inputs=ModelCallInputs(tools=[]),
        session=None,
    )

    await skill_rail.before_invoke(ctx)
    await skill_rail.before_model_call(ctx)

    # Skills are added to the builder; build() produces the final system prompt.
    content = builder.build()

    assert "Base system prompt." in content
    assert "invoice-parser" in content
    assert "xlsx-writer" in content
    assert "Parse invoice pdf files" in content
    assert "Write xlsx reports" in content
    assert "list_skill" not in content


@pytest.mark.asyncio
async def test_skill_rail_before_model_call_refreshes_when_before_invoke_is_skipped(tmp_path: Path):
    """before_model_call should load skills for task-loop paths that skip before_invoke."""
    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)

    _write_skill(skills_root, "invoice-parser", "Parse invoice pdf files")

    sys_operation = _make_sys_operation(tmp_path)
    skill_rail = _TrackingSkillUseRail(
        skills_dir=str(skills_root),
        skill_mode="all",
        include_tools=False,
    )
    skill_rail.set_sys_operation(sys_operation)

    builder = SystemPromptBuilder()
    builder.add_section(PromptSection(
        name="identity",
        content={"cn": "Base system prompt.", "en": "Base system prompt."},
    ))
    skill_rail.system_prompt_builder = builder

    ctx = AgentCallbackContext(
        agent=None,
        inputs=ModelCallInputs(tools=[]),
        session=None,
    )

    await skill_rail.before_model_call(ctx)

    assert skill_rail.load_calls == ["invoice-parser"]
    assert _sorted_skill_names(skill_rail.skills) == ["invoice-parser"]
    assert "invoice-parser" in builder.build()


@pytest.mark.asyncio
async def test_skill_rail_before_model_call_refreshes_only_when_skill_snapshot_changes(tmp_path: Path):
    """before_model_call should refresh only when directories or SKILL.md mtimes change."""
    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)

    _write_skill(skills_root, "invoice-parser", "Parse invoice pdf files")

    sys_operation = _make_sys_operation(tmp_path)
    skill_rail = _TrackingSkillUseRail(
        skills_dir=str(skills_root),
        skill_mode="all",
        include_tools=False,
    )
    skill_rail.set_sys_operation(sys_operation)

    builder = SystemPromptBuilder()
    builder.add_section(PromptSection(
        name="identity",
        content={"cn": "Base system prompt.", "en": "Base system prompt."},
    ))
    skill_rail.system_prompt_builder = builder

    ctx = AgentCallbackContext(
        agent=None,
        inputs=ModelCallInputs(tools=[]),
        session=None,
    )

    await skill_rail.before_model_call(ctx)
    assert skill_rail.load_calls == ["invoice-parser"]

    skill_rail.load_calls.clear()
    await skill_rail.before_model_call(ctx)
    assert skill_rail.load_calls == []

    _write_skill(skills_root, "xlsx-writer", "Write xlsx reports")
    await skill_rail.before_model_call(ctx)
    assert skill_rail.load_calls == ["xlsx-writer"]

    skill_rail.load_calls.clear()
    time.sleep(1.1)
    skill_md = skills_root / "invoice-parser" / "SKILL.md"
    original = skill_md.read_text(encoding="utf-8")
    skill_md.write_text(original + "\n<!-- updated -->\n", encoding="utf-8")

    await skill_rail.before_model_call(ctx)
    assert skill_rail.load_calls == ["invoice-parser"]


@pytest.mark.asyncio
async def test_skill_rail_filters_enabled_and_disabled_skills(tmp_path: Path):
    """SkillUseRail should respect enabled_skills and disabled_skills."""
    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)

    _write_skill(skills_root, "invoice-parser", "Parse invoice pdf files")
    _write_skill(skills_root, "xlsx-writer", "Write xlsx reports")
    _write_skill(skills_root, "legacy-skill", "Old skill")

    skill_rail = SkillUseRail(
        skills_dir=str(skills_root),
        skill_mode="all",
        enabled_skills="invoice-parser,xlsx-writer,legacy-skill",
        disabled_skills="legacy-skill",
        include_tools=True,
    )

    ctx = AgentCallbackContext(
        agent=None,
        inputs=None,
        session=None,
    )

    await skill_rail.before_invoke(ctx)

    assert _sorted_skill_names(skill_rail.skills) == [
        "invoice-parser",
        "xlsx-writer",
    ]


@pytest.mark.asyncio
async def test_skill_rail_skill_tool_reads_multimodal_skill_in_hint_mode(tmp_path: Path):
    """Registered skill_tool should read SKILL.md from disk and inject media hints."""
    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    _write_skill(
        skills_root,
        "media-skill",
        "Skill with reference screenshots",
        "See ![landing](images/landing.png) for the layout.\n",
    )

    sys_operation = _make_sys_operation(tmp_path)
    agent = create_deep_agent(
        model=init_model(
            provider="OpenAI",
            model_name="dummy-model",
            api_key="dummy-key",
            api_base="https://example.com/v1",
            verify_ssl=False,
        ),
        card=AgentCard(name="test_skill_agent", description="test skill agent"),
        system_prompt="You are a test assistant.",
        max_iterations=3,
        enable_task_loop=False,
        workspace=skills_root,
        sys_operation=sys_operation,
        enable_read_image_multimodal=True,
    )
    skill_rail = SkillUseRail(
        skills_dir=str(skills_root),
        skill_mode="all",
        multimodal_skill_mode="hint",
        include_tools=False,
    )
    await agent.register_rail(skill_rail)

    ctx = AgentCallbackContext(agent=None, inputs=None, session=None)
    await skill_rail.before_invoke(ctx)

    skill_tool_card = next(
        item for item in agent.ability_manager.list()
        if getattr(item, "name", None) == "skill_tool"
    )
    skill_tool = Runner.resource_mgr.get_tool(skill_tool_card.id)

    result = await skill_tool.invoke({"skill_name": "media-skill"})

    assert result.success is True
    assert SKILL_TOOL_MARKDOWN_IMAGES_HINT in result.data["content"]
    assert "images/landing.png" in result.data["content"]


@pytest.mark.asyncio
async def test_skill_rail_register_rail_auto_list_registers_list_skill_tool(tmp_path: Path):
    """auto_list mode should register list_skill tool through agent.register_rail()."""
    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)

    _write_skill(skills_root, "invoice-parser", "Parse invoice pdf files")
    _write_skill(skills_root, "xlsx-writer", "Write xlsx reports")

    sys_operation = _make_sys_operation(tmp_path)
    routing_model = _DummyModel(
        content='{"skills": ["invoice-parser"]}'
    )
    agent = _make_agent(sys_operation, skills_root)

    skill_rail = SkillUseRail(
        skills_dir=str(skills_root),
        skill_mode="auto_list",
        list_skill_model=routing_model,
        include_tools=True,
    )

    await agent.register_rail(skill_rail)

    ability_names = {
        getattr(item, "name", None)
        for item in agent.ability_manager.list()
        if getattr(item, "name", None)
    }

    assert "read_file" in ability_names
    assert "code" in ability_names
    assert "bash" in ability_names
    assert "list_skill" in ability_names


@pytest.mark.asyncio
async def test_auto_list_prompt_is_injected_without_preselecting_skills(tmp_path: Path):
    """auto_list mode should add guide prompt to builder without pre-expanding skills."""
    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)

    _write_skill(skills_root, "invoice-parser", "Parse invoice pdf files")

    skill_rail = SkillUseRail(
        skills_dir=str(skills_root),
        skill_mode="auto_list",
        include_tools=True,
    )

    # Simulate what _create_react_agent does: provide a builder on the rail.
    builder = SystemPromptBuilder()
    builder.add_section(PromptSection(
        name="identity",
        content={"cn": "Base system prompt.", "en": "Base system prompt."},
    ))
    skill_rail.system_prompt_builder = builder

    ctx = AgentCallbackContext(
        agent=None,
        inputs=ModelCallInputs(tools=[]),
        session=None,
    )

    await skill_rail.before_invoke(ctx)
    await skill_rail.before_model_call(ctx)

    # Skills section is added to the builder; build() produces the final prompt.
    content = builder.build()
    assert "Base system prompt." in content
    assert "list_skill" in content
    assert "invoice-parser" not in content
    assert "read_file" in content
    assert "code" in content
    assert "bash" in content


@pytest.mark.asyncio
async def test_list_skill_tool_reads_latest_skills_from_skill_rail(tmp_path: Path):
    """ListSkillTool should read latest skills via get_skills instead of fixed snapshot."""
    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)

    _write_skill(skills_root, "invoice-parser", "Parse invoice pdf files")
    _write_skill(skills_root, "xlsx-writer", "Write xlsx reports")

    routing_model = _DummyModel(
        content='{"skills": ["xlsx-writer"]}'
    )
    skill_rail = SkillUseRail(
        skills_dir=str(skills_root),
        skill_mode="auto_list",
        list_skill_model=routing_model,
        include_tools=True,
    )

    tool = ListSkillTool(
        get_skills=lambda: skill_rail.skills,
        list_skill_model=routing_model,
    )

    ctx = AgentCallbackContext(agent=None, inputs=None, session=None)
    await skill_rail.before_invoke(ctx)

    result = await tool.invoke({"query": "generate xlsx report"})

    assert result.success is True
    assert result.data["mode"] == "filtered"
    assert result.data["selected_skill_names"] == ["xlsx-writer"]
    assert len(result.data["skills"]) == 1
    assert result.data["skills"][0]["name"] == "xlsx-writer"


@pytest.mark.asyncio
async def test_list_skill_tool_returns_all_skills_when_query_empty(tmp_path: Path):
    """ListSkillTool should return all skills when query is empty."""
    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)

    _write_skill(skills_root, "invoice-parser", "Parse invoice pdf files")
    _write_skill(skills_root, "xlsx-writer", "Write xlsx reports")

    skill_rail = SkillUseRail(
        skills_dir=str(skills_root),
        skill_mode="auto_list",
        include_tools=True,
    )

    ctx = AgentCallbackContext(agent=None, inputs=None, session=None)
    await skill_rail.before_invoke(ctx)

    tool = ListSkillTool(
        get_skills=lambda: skill_rail.skills,
        list_skill_model=None,
    )

    result = await tool.invoke({})

    assert result.success is True
    assert result.data["mode"] == "all"
    assert sorted(item["name"] for item in result.data["skills"]) == [
        "invoice-parser",
        "xlsx-writer",
    ]


@pytest.mark.asyncio
async def test_skill_rail_reuses_cached_skills_across_invokes(tmp_path: Path):
    """SkillUseRail should reuse cached skills across invokes when no skill is changed."""
    SkillUseRail.clear_process_skill_index()
    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)

    _write_skill(skills_root, "invoice-parser", "Parse invoice pdf files")
    _write_skill(skills_root, "xlsx-writer", "Write xlsx reports")

    sys_operation = _make_sys_operation(tmp_path)
    skill_rail = _TrackingSkillUseRail(
        skills_dir=str(skills_root),
        skill_mode="all",
        include_tools=False,
    )
    skill_rail.set_workspace(Workspace(root_path=str(tmp_path)))
    skill_rail.set_sys_operation(sys_operation)

    ctx1 = AgentCallbackContext(
        agent=None,
        inputs=ModelCallInputs(messages=[SystemMessage(content="x")], tools=[]),
        session=None,
    )
    await skill_rail.before_invoke(ctx1)
    assert sorted(skill_rail.load_calls) == ["invoice-parser", "xlsx-writer"]

    skill_rail.load_calls.clear()

    ctx2 = AgentCallbackContext(
        agent=None,
        inputs=ModelCallInputs(messages=[SystemMessage(content="x")], tools=[]),
        session=None,
    )
    await skill_rail.before_invoke(ctx2)
    assert skill_rail.load_calls == []


@pytest.mark.asyncio
async def test_skill_rail_process_index_reused_across_rail_instances(tmp_path: Path):
    """Process-level skill index should survive SkillUseRail rebuild (new session)."""
    SkillUseRail.clear_process_skill_index()
    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)

    _write_skill(skills_root, "invoice-parser", "Parse invoice pdf files")
    _write_skill(skills_root, "xlsx-writer", "Write xlsx reports")

    sys_operation = _make_sys_operation(tmp_path)

    rail_a = _TrackingSkillUseRail(
        skills_dir=str(skills_root),
        skill_mode="all",
        include_tools=False,
    )
    rail_a.set_workspace(Workspace(root_path=str(tmp_path)))
    rail_a.set_sys_operation(sys_operation)
    await rail_a.before_invoke(
        AgentCallbackContext(
            agent=None,
            inputs=ModelCallInputs(messages=[SystemMessage(content="x")], tools=[]),
            session=None,
        )
    )
    assert sorted(rail_a.load_calls) == ["invoice-parser", "xlsx-writer"]

    rail_b = _TrackingSkillUseRail(
        skills_dir=str(skills_root),
        skill_mode="all",
        include_tools=False,
    )
    rail_b.set_workspace(Workspace(root_path=str(tmp_path)))
    rail_b.set_sys_operation(sys_operation)
    await rail_b.before_invoke(
        AgentCallbackContext(
            agent=None,
            inputs=ModelCallInputs(messages=[SystemMessage(content="x")], tools=[]),
            session=None,
        )
    )
    assert rail_b.load_calls == []
    assert sorted(s.name for s in rail_b.skills) == ["invoice-parser", "xlsx-writer"]


def test_warmup_process_skill_index_fills_without_sysop(tmp_path: Path):
    """AgentServer-style warmup should populate process index via local frontmatter."""
    from openjiuwen.harness.rails.skills.skill_use_rail import warmup_process_skill_index

    SkillUseRail.clear_process_skill_index()
    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    _write_skill(skills_root, "invoice-parser", "Parse invoice pdf files")
    _write_skill(skills_root, "xlsx-writer", "Write xlsx reports")

    stats = warmup_process_skill_index(str(skills_root))
    assert stats["kept"] == 2
    assert stats["filled"] == 2
    assert stats["hits"] == 0

    stats2 = warmup_process_skill_index(str(skills_root))
    assert stats2["filled"] == 0
    assert stats2["hits"] == 2


_QUOTED_TABLE_SKILL_MD = (
    "---\n"
    "name: pptx-craft\n"
    'description: "Use when making PPT/PPTX.\n'
    "\n"
    "  | 类型 | 内容 |\n"
    "  |---|---|\n"
    "  | 新增 | {新增产物} |\n"
    '"\n'
    "---\n"
    "\n"
    "# PPT 全流程路由\n"
)


def test_parse_frontmatter_quoted_description_with_md_table():
    """Quoted description may contain Markdown ``|---|---|``; that is not a fence."""
    from openjiuwen.harness.rails.skills.skill_use_rail import _parse_frontmatter_yaml

    data = _parse_frontmatter_yaml(_QUOTED_TABLE_SKILL_MD)
    assert data is not None
    assert data["name"] == "pptx-craft"
    assert "|---|---|" in data["description"]
    assert "新增产物" in data["description"]


def test_parse_frontmatter_malformed_yaml_returns_none():
    """Malformed YAML / no fence must not raise; catalog treats it as non-skill."""
    from openjiuwen.harness.rails.skills.skill_use_rail import _parse_frontmatter_yaml

    assert _parse_frontmatter_yaml('---\ndescription: "unterminated\n---\n') is None
    assert _parse_frontmatter_yaml("# Invoice parser\n\nParse PDF invoices.\n") is None


def test_catalog_name_and_description_requires_both_fields():
    """Industry Agent Skills require both frontmatter name and description."""
    from openjiuwen.harness.rails.skills.skill_use_rail import (
        _catalog_name_and_description,
    )

    assert _catalog_name_and_description(None) is None
    assert _catalog_name_and_description({"name": "x"}) is None
    assert _catalog_name_and_description({"description": "y"}) is None
    assert _catalog_name_and_description({"name": "x", "description": "y"}) == (
        "x",
        "y",
    )


def test_warmup_process_skill_index_quoted_table_description(tmp_path: Path):
    """skill_index_warmup must keep pptx-craft-style quoted table descriptions."""
    from openjiuwen.harness.rails.skills.skill_use_rail import (
        _PROCESS_SKILL_INDEX,
        warmup_process_skill_index,
    )

    SkillUseRail.clear_process_skill_index()
    skills_root = tmp_path / "skills"
    skill_dir = skills_root / "pptx-craft"
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(_QUOTED_TABLE_SKILL_MD, encoding="utf-8")

    stats = warmup_process_skill_index(str(skills_root))
    assert stats["kept"] == 1
    assert stats["filled"] == 1
    skill = _PROCESS_SKILL_INDEX[str(skill_dir.resolve())][1]
    assert skill.name == "pptx-craft"
    assert "|---|---|" in skill.description
    assert "PPT/PPTX" in skill.description


def test_warmup_process_skill_index_malformed_yaml_does_not_abort(tmp_path: Path):
    """Malformed YAML is skipped; sibling skills still index."""
    from openjiuwen.harness.rails.skills.skill_use_rail import (
        _PROCESS_SKILL_INDEX,
        warmup_process_skill_index,
    )

    SkillUseRail.clear_process_skill_index()
    skills_root = tmp_path / "skills"
    _write_skill(skills_root, "xlsx-writer", "Write xlsx reports")
    bad_dir = skills_root / "broken-skill"
    bad_dir.mkdir(parents=True, exist_ok=True)
    (bad_dir / "SKILL.md").write_text(
        '---\ndescription: "unterminated\n---\n',
        encoding="utf-8",
    )

    stats = warmup_process_skill_index(str(skills_root))
    assert stats["kept"] == 1
    assert stats["filled"] == 1
    xlsx = skills_root / "xlsx-writer"
    assert _PROCESS_SKILL_INDEX[str(xlsx.resolve())][1].description == (
        "Write xlsx reports"
    )
    assert str(bad_dir.resolve()) not in _PROCESS_SKILL_INDEX


def test_warmup_process_skill_index_without_frontmatter_fence(tmp_path: Path):
    """A SKILL.md with no ``---`` is not a skill and is not indexed."""
    from openjiuwen.harness.rails.skills.skill_use_rail import (
        _PROCESS_SKILL_INDEX,
        warmup_process_skill_index,
    )

    SkillUseRail.clear_process_skill_index()
    skills_root = tmp_path / "skills"
    skill_dir = skills_root / "plain-skill"
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        "# Plain skill\n\nJust markdown instructions.\n",
        encoding="utf-8",
    )

    stats = warmup_process_skill_index(str(skills_root))
    assert stats["kept"] == 0
    assert stats["filled"] == 0
    assert str(skill_dir.resolve()) not in _PROCESS_SKILL_INDEX


def test_warmup_process_skill_index_prefers_frontmatter_name(tmp_path: Path):
    """Catalog name comes from frontmatter ``name``, not the folder name."""
    from openjiuwen.harness.rails.skills.skill_use_rail import (
        _PROCESS_SKILL_INDEX,
        warmup_process_skill_index,
    )

    SkillUseRail.clear_process_skill_index()
    skills_root = tmp_path / "skills"
    skill_dir = skills_root / "pptx-craft-dir"
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: pptx-craft\ndescription: Make slides\n---\n",
        encoding="utf-8",
    )

    warmup_process_skill_index(str(skills_root))
    skill = _PROCESS_SKILL_INDEX[str(skill_dir.resolve())][1]
    assert skill.name == "pptx-craft"
    assert skill.description == "Make slides"


@pytest.mark.asyncio
async def test_skill_rail_hits_warmup_process_index(tmp_path: Path):
    """First rail after warmup should not call _load_skill (process hit)."""
    from openjiuwen.harness.rails.skills.skill_use_rail import warmup_process_skill_index

    SkillUseRail.clear_process_skill_index()
    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    _write_skill(skills_root, "invoice-parser", "Parse invoice pdf files")

    warmup_process_skill_index(str(skills_root))

    sys_operation = _make_sys_operation(tmp_path)
    rail = _TrackingSkillUseRail(
        skills_dir=str(skills_root),
        skill_mode="all",
        include_tools=False,
    )
    rail.set_workspace(Workspace(root_path=str(tmp_path)))
    rail.set_sys_operation(sys_operation)
    await rail.before_invoke(
        AgentCallbackContext(agent=None, inputs=None, session=None)
    )
    assert rail.load_calls == []
    assert rail.skills[0].description == "Parse invoice pdf files"


@pytest.mark.asyncio
async def test_skill_rail_load_description_frontmatter_only(tmp_path: Path, monkeypatch):
    """Catalog path should not require SysOp full-file read when local frontmatter works."""
    SkillUseRail.clear_process_skill_index()
    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    _write_skill(skills_root, "invoice-parser", "Parse invoice pdf files")

    sys_operation = _make_sys_operation(tmp_path)
    skill_rail = SkillUseRail(
        skills_dir=str(skills_root),
        skill_mode="all",
        include_tools=False,
    )
    skill_rail.set_workspace(Workspace(root_path=str(tmp_path)))
    skill_rail.set_sys_operation(sys_operation)

    async def _boom(*_a, **_k):
        raise AssertionError("catalog path must not call SysOp _read_skill_text when local read works")

    monkeypatch.setattr(skill_rail, "_read_skill_text", _boom)
    await skill_rail.before_invoke(
        AgentCallbackContext(agent=None, inputs=None, session=None)
    )
    assert skill_rail.skills[0].description == "Parse invoice pdf files"


@pytest.mark.asyncio
async def test_skill_rail_only_loads_new_skill_on_incremental_refresh(tmp_path: Path):
    """SkillUseRail should load only newly added skills on later invokes."""
    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)

    _write_skill(skills_root, "invoice-parser", "Parse invoice pdf files")

    sys_operation = _make_sys_operation(tmp_path)
    skill_rail = _TrackingSkillUseRail(
        skills_dir=str(skills_root),
        skill_mode="all",
        include_tools=False,
    )
    skill_rail.set_workspace(Workspace(root_path=str(tmp_path)))
    skill_rail.set_sys_operation(sys_operation)

    ctx1 = AgentCallbackContext(
        agent=None,
        inputs=ModelCallInputs(messages=[SystemMessage(content="x")], tools=[]),
        session=None,
    )
    await skill_rail.before_invoke(ctx1)
    assert skill_rail.load_calls == ["invoice-parser"]

    skill_rail.load_calls.clear()
    _write_skill(skills_root, "xlsx-writer", "Write xlsx reports")

    ctx2 = AgentCallbackContext(
        agent=None,
        inputs=ModelCallInputs(messages=[SystemMessage(content="x")], tools=[]),
        session=None,
    )
    await skill_rail.before_invoke(ctx2)
    assert skill_rail.load_calls == ["xlsx-writer"]


@pytest.mark.asyncio
async def test_skill_rail_reload_updated_skill_by_update_at(tmp_path: Path):
    """SkillUseRail should reload only updated skills when SKILL.md update_at changes."""
    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)

    _write_skill(skills_root, "invoice-parser", "Parse invoice pdf files")
    _write_skill(skills_root, "xlsx-writer", "Write xlsx reports")

    sys_operation = _make_sys_operation(tmp_path)
    skill_rail = _TrackingSkillUseRail(
        skills_dir=str(skills_root),
        skill_mode="all",
        include_tools=False,
    )
    skill_rail.set_workspace(Workspace(root_path=str(tmp_path)))
    skill_rail.set_sys_operation(sys_operation)
    ctx1 = AgentCallbackContext(
        agent=None,
        inputs=ModelCallInputs(messages=[SystemMessage(content="x")], tools=[]),
        session=None,
    )
    await skill_rail.before_invoke(ctx1)
    assert sorted(skill_rail.load_calls) == ["invoice-parser", "xlsx-writer"]

    skill_rail.load_calls.clear()

    time.sleep(1.1)
    skill_md = skills_root / "invoice-parser" / "SKILL.md"
    original = skill_md.read_text(encoding="utf-8")
    skill_md.write_text(original + "\n<!-- updated -->\n", encoding="utf-8")

    ctx2 = AgentCallbackContext(
        agent=None,
        inputs=ModelCallInputs(messages=[SystemMessage(content="x")], tools=[]),
        session=None,
    )
    await skill_rail.before_invoke(ctx2)
    assert skill_rail.load_calls == ["invoice-parser"]


@pytest.mark.asyncio
async def test_skill_rail_persists_baseline_and_attaches_only_runtime_additions(tmp_path: Path):
    """A session baseline is stable while later filesystem additions are attached dynamically."""
    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    _write_skill(skills_root, "invoice-parser", "Parse invoice pdf files")

    sys_operation = _make_sys_operation(tmp_path)
    skill_rail = SkillUseRail(skills_dir=str(skills_root), skill_mode="all", include_tools=False)
    skill_rail.set_sys_operation(sys_operation)
    skill_rail.system_prompt_builder = SystemPromptBuilder()
    skill_rail.attachment_manager = PromptAttachmentManager()

    session = _SessionState("session-a")
    ctx = AgentCallbackContext(agent=None, inputs=ModelCallInputs(tools=[]), session=session)
    await skill_rail.before_invoke(ctx)

    baseline = session.get_state("skill_use")
    assert [item["name"] for item in baseline["baseline_skills"]] == ["invoice-parser"]

    _write_skill(skills_root, "xlsx-writer", "Write xlsx reports")
    await skill_rail.before_model_call(ctx)

    # The persisted system-prompt baseline does not change.
    assert [item["name"] for item in session.get_state("skill_use")["baseline_skills"]] == [
        "invoice-parser"
    ]
    assert "invoice-parser" in skill_rail.system_prompt_builder.build()
    assert "xlsx-writer" not in skill_rail.system_prompt_builder.build()

    attachments = await skill_rail.attachment_manager.collect_for_session("session-a")
    assert len(attachments) == 1
    assert attachments[0].section == "skills.runtime_changes"
    assert "xlsx-writer" in (attachments[0].content or "")
    assert "Skill 环境状态更新。请根据当前任务需要，按需调用相关 Skill" in (
        attachments[0].content or ""
    )
    assert "使用规则" not in (attachments[0].content or "")
    assert "Activation rule" not in (attachments[0].content or "")


@pytest.mark.asyncio
async def test_skill_rail_puts_baseline_evolution_experience_in_attachment(tmp_path: Path):
    """Baseline evolution experience is attached without changing the system prompt."""
    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    _write_skill(skills_root, "invoice-parser", "Parse invoice pdf files")

    sys_operation = _make_sys_operation(tmp_path)
    rail = SkillUseRail(
        skills_dir=str(skills_root),
        skill_mode="all",
        include_tools=False,
        evolution_store=_DummyEvolutionStore(
            {"invoice-parser": "- Prefer extracting tables before summarizing the invoice."}
        ),
    )
    rail.set_sys_operation(sys_operation)
    rail.system_prompt_builder = SystemPromptBuilder()
    rail.attachment_manager = PromptAttachmentManager()

    session = _SessionState("evolution-baseline")
    ctx = AgentCallbackContext(agent=None, inputs=ModelCallInputs(tools=[]), session=session)
    await rail.before_invoke(ctx)
    await rail.before_model_call(ctx)

    system_prompt = rail.system_prompt_builder.build()
    assert "Parse invoice pdf files" in system_prompt
    assert "Prefer extracting tables" not in system_prompt

    attachments = await rail.attachment_manager.collect_for_session("evolution-baseline")
    assert len(attachments) == 1
    content = attachments[0].content or ""
    assert "Skill 演进经验参考：" in content
    assert "[Skill: invoice-parser]" in content
    assert "Prefer extracting tables before summarizing the invoice." in content


@pytest.mark.asyncio
async def test_skill_rail_combines_additions_removals_and_evolution_in_one_attachment(tmp_path: Path):
    """Skill changes and evolution experience share one Skill attachment."""
    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    _write_skill(skills_root, "invoice-parser", "Parse invoice pdf files")
    removed_dir = _write_skill(skills_root, "legacy-parser", "Parse legacy files")

    sys_operation = _make_sys_operation(tmp_path)
    rail = SkillUseRail(
        skills_dir=str(skills_root),
        skill_mode="all",
        include_tools=False,
        evolution_store=_DummyEvolutionStore(
            {
                "invoice-parser": "- Prefer extracting tables first.",
                "legacy-parser": "- Preserve legacy field names.",
                "new-parser": "- Validate the output schema before returning.",
            }
        ),
    )
    rail.set_sys_operation(sys_operation)
    rail.system_prompt_builder = SystemPromptBuilder()
    rail.attachment_manager = PromptAttachmentManager()

    session = _SessionState("combined-changes")
    ctx = AgentCallbackContext(agent=None, inputs=ModelCallInputs(tools=[]), session=session)
    await rail.before_invoke(ctx)

    removed_dir.joinpath("SKILL.md").unlink()
    _write_skill(skills_root, "new-parser", "Parse new files")
    await rail.before_model_call(ctx)

    attachments = await rail.attachment_manager.collect_for_session("combined-changes")
    assert len(attachments) == 1
    content = attachments[0].content or ""
    assert "新增可用 Skill：" in content
    assert "new-parser: Parse new files" in content
    assert "已移除、当前不可用的 Skill：" in content
    assert "legacy-parser" in content
    assert "[Skill: invoice-parser]" in content
    assert "[Skill: legacy-parser]" in content
    assert "[Skill: new-parser]" in content


@pytest.mark.asyncio
async def test_skill_rail_renders_evolution_attachment_in_english(tmp_path: Path):
    """English prompt builders use the English Skill attachment headings."""
    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    _write_skill(skills_root, "invoice-parser", "Parse invoice pdf files")

    sys_operation = _make_sys_operation(tmp_path)
    rail = SkillUseRail(
        skills_dir=str(skills_root),
        skill_mode="all",
        include_tools=False,
        evolution_store=_DummyEvolutionStore({"invoice-parser": "- Extract tables first."}),
    )
    rail.set_sys_operation(sys_operation)
    rail.system_prompt_builder = SystemPromptBuilder(language="en")
    rail.attachment_manager = PromptAttachmentManager()

    session = _SessionState("evolution-english")
    ctx = AgentCallbackContext(agent=None, inputs=ModelCallInputs(tools=[]), session=session)
    await rail.before_invoke(ctx)
    await rail.before_model_call(ctx)

    attachments = await rail.attachment_manager.collect_for_session("evolution-english")
    content = attachments[0].content or ""
    assert "Skill environment status update." in content
    assert "Skill evolution experience reference:" in content
    assert "[Skill: invoice-parser]" in content
    assert "Extract tables first." in content


@pytest.mark.asyncio
async def test_skill_rail_refreshes_evolution_when_skill_files_are_unchanged(tmp_path: Path):
    """Evolution changes are refreshed independently from the Skill.md snapshot."""
    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    _write_skill(skills_root, "invoice-parser", "Parse invoice pdf files")
    evolution_store = _DummyEvolutionStore({"invoice-parser": "- Use the first experience."})

    sys_operation = _make_sys_operation(tmp_path)
    rail = SkillUseRail(
        skills_dir=str(skills_root),
        skill_mode="all",
        include_tools=False,
        evolution_store=evolution_store,
    )
    rail.set_sys_operation(sys_operation)
    rail.system_prompt_builder = SystemPromptBuilder()
    rail.attachment_manager = PromptAttachmentManager()

    session = _SessionState("evolution-refresh")
    ctx = AgentCallbackContext(agent=None, inputs=ModelCallInputs(tools=[]), session=session)
    await rail.before_invoke(ctx)
    await rail.before_model_call(ctx)

    evolution_store.texts["invoice-parser"] = "- Use the updated experience."
    await rail.before_model_call(ctx)

    attachments = await rail.attachment_manager.collect_for_session("evolution-refresh")
    content = attachments[0].content or ""
    assert "Use the updated experience." in content
    assert "Use the first experience." not in content


@pytest.mark.asyncio
async def test_skill_rail_attaches_deleted_skill_change(tmp_path: Path):
    """Deleting a baseline Skill is reported through the session attachment."""
    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    deleted_skill_dir = _write_skill(skills_root, "invoice-parser", "Parse invoice pdf files")
    _write_skill(skills_root, "xlsx-writer", "Write xlsx reports")

    sys_operation = _make_sys_operation(tmp_path)
    skill_rail = SkillUseRail(skills_dir=str(skills_root), skill_mode="all", include_tools=False)
    skill_rail.set_sys_operation(sys_operation)
    skill_rail.system_prompt_builder = SystemPromptBuilder()
    skill_rail.attachment_manager = PromptAttachmentManager()

    session = _SessionState("session-delete")
    ctx = AgentCallbackContext(agent=None, inputs=ModelCallInputs(tools=[]), session=session)
    await skill_rail.before_invoke(ctx)

    deleted_skill_dir.joinpath("SKILL.md").unlink()
    await skill_rail.before_model_call(ctx)

    attachments = await skill_rail.attachment_manager.collect_for_session("session-delete")
    assert len(attachments) == 1
    assert "已移除、当前不可用的 Skill" in (attachments[0].content or "")
    assert "invoice-parser" in (attachments[0].content or "")


@pytest.mark.asyncio
async def test_skill_rail_new_session_promotes_installed_skill_to_baseline(tmp_path: Path):
    """A newly installed skill becomes baseline only when a new session starts."""
    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    _write_skill(skills_root, "invoice-parser", "Parse invoice pdf files")
    _write_skill(skills_root, "xlsx-writer", "Write xlsx reports")

    rail = SkillUseRail(skills_dir=str(skills_root), skill_mode="all", include_tools=False)
    session = _SessionState("session-b")
    await rail.before_invoke(AgentCallbackContext(agent=None, inputs=None, session=session))

    assert [item["name"] for item in session.get_state("skill_use")["baseline_skills"]] == [
        "invoice-parser",
        "xlsx-writer",
    ]


@pytest.mark.asyncio
async def test_skill_rail_rehydrates_baseline_after_rail_restart(tmp_path: Path):
    """Restoring a Session does not require the Rail to retain the baseline in memory."""
    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    _write_skill(skills_root, "invoice-parser", "Parse invoice pdf files")
    _write_skill(skills_root, "xlsx-writer", "Write xlsx reports")

    restored_state = {
        "skill_use": {
            "schema_version": 1,
            "baseline_skills": [
                {
                    "name": "invoice-parser",
                    "description": "Persisted description",
                    "directory": str(skills_root / "invoice-parser"),
                }
            ],
        }
    }
    session = _SessionState("restored", restored_state)
    rail = SkillUseRail(skills_dir=str(skills_root), skill_mode="all", include_tools=False)
    await rail.before_invoke(AgentCallbackContext(agent=None, inputs=None, session=session))

    baseline = rail._get_session_baseline(AgentCallbackContext(agent=None, inputs=None, session=session))
    assert [skill.name for skill in baseline] == ["invoice-parser"]
    assert baseline[0].description == "Persisted description"
    assert [skill.name for skill in rail.get_skills_for_session(session)] == [
        "invoice-parser",
        "xlsx-writer",
    ]


@pytest.mark.asyncio
async def test_skill_rail_keeps_empty_baseline_distinct_from_missing_baseline(tmp_path: Path):
    """An empty first-session baseline still makes later installations dynamic."""
    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    session = _SessionState("empty-first")
    rail = SkillUseRail(skills_dir=str(skills_root), skill_mode="all", include_tools=False)

    await rail.before_invoke(AgentCallbackContext(agent=None, inputs=None, session=session))
    assert session.get_state("skill_use")["baseline_skills"] == []

    _write_skill(skills_root, "new-skill", "Installed after the session started")
    await rail.before_invoke(AgentCallbackContext(agent=None, inputs=None, session=session))
    assert [skill.name for skill in rail.get_skills_for_session(session)] == ["new-skill"]
    assert session.get_state("skill_use")["baseline_skills"] == []


@pytest.mark.asyncio
async def test_skill_rail_skips_nonexistent_directories(tmp_path: Path):
    """SkillUseRail should silently skip directories that do not exist."""
    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)

    _write_skill(skills_root, "my-skill", "Real skill")

    nonexistent = tmp_path / "does_not_exist"
    another_nonexistent = tmp_path / "also_missing"

    skill_rail = SkillUseRail(
        skills_dir=[str(nonexistent), str(skills_root), str(another_nonexistent)],
        skill_mode="all",
        include_tools=False,
    )

    ctx = AgentCallbackContext(agent=None, inputs=None, session=None)
    await skill_rail.before_invoke(ctx)

    assert _sorted_skill_names(skill_rail.skills) == ["my-skill"]


@pytest.mark.asyncio
async def test_skill_rail_all_dirs_nonexistent_produces_empty_skills(tmp_path: Path):
    """SkillUseRail should produce empty skills when all directories are missing."""
    nonexistent_a = tmp_path / "missing_a"
    nonexistent_b = tmp_path / "missing_b"

    skill_rail = SkillUseRail(
        skills_dir=[str(nonexistent_a), str(nonexistent_b)],
        skill_mode="all",
        include_tools=False,
    )

    ctx = AgentCallbackContext(agent=None, inputs=None, session=None)
    await skill_rail.before_invoke(ctx)

    assert skill_rail.skills == []


@pytest.mark.asyncio
async def test_skill_rail_priority_dedup_first_dir_wins(tmp_path: Path):
    """When multiple dirs contain a skill with the same name, the first dir wins."""
    high_prio = tmp_path / "high"
    low_prio = tmp_path / "low"

    _write_skill(high_prio, "shared-skill", "High priority version")
    _write_skill(low_prio, "shared-skill", "Low priority version")
    _write_skill(low_prio, "unique-skill", "Only in low")

    sys_operation = _make_sys_operation(tmp_path)
    skill_rail = SkillUseRail(
        skills_dir=[str(high_prio), str(low_prio)],
        skill_mode="all",
        include_tools=False,
    )
    skill_rail.set_sys_operation(sys_operation)

    ctx = AgentCallbackContext(agent=None, inputs=None, session=None)
    await skill_rail.before_invoke(ctx)

    names = _sorted_skill_names(skill_rail.skills)
    assert names == ["shared-skill", "unique-skill"]

    # Verify the "shared-skill" comes from high_prio directory
    shared = [s for s in skill_rail.skills if s.name == "shared-skill"][0]
    assert str(high_prio.resolve()) in str(shared.directory.resolve())
    assert shared.description == "High priority version"


@pytest.mark.asyncio
async def test_skill_rail_multi_dir_with_missing_dirs(tmp_path: Path):
    """SkillUseRail loads skills from existing dirs and skips missing ones."""
    existing_a = tmp_path / "dir_a"
    missing_b = tmp_path / "dir_b"
    existing_c = tmp_path / "dir_c"

    _write_skill(existing_a, "skill-a", "From dir A")
    # dir_b does not exist
    _write_skill(existing_c, "skill-c", "From dir C")

    skill_rail = SkillUseRail(
        skills_dir=[str(existing_a), str(missing_b), str(existing_c)],
        skill_mode="all",
        include_tools=False,
    )

    ctx = AgentCallbackContext(agent=None, inputs=None, session=None)
    await skill_rail.before_invoke(ctx)

    assert _sorted_skill_names(skill_rail.skills) == ["skill-a", "skill-c"]


@pytest.mark.asyncio
async def test_skill_rail_refresh_ttl_failure_does_not_advance_window(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A failing refresh must not stamp the TTL, or the whole window skips retry.

    Regression: the timestamp used to be written in ``finally``, so one
    transient ``refresh_skill_prompt`` error made subsequent ``before_invoke``
    calls hit the cache path with stale skills until the TTL elapsed.
    """
    monkeypatch.setenv("SKILL_REFRESH_TTL_SECONDS", "30")
    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    _write_skill(skills_root, "invoice-parser", "Parse invoice pdf files")

    rail = SkillUseRail(skills_dir=str(skills_root), skill_mode="all", include_tools=False)
    session = _SessionState("session-ttl-fail")
    ctx = AgentCallbackContext(agent=None, inputs=None, session=session)

    calls = {"n": 0}

    async def _flaky_refresh(ctx):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("transient scan failure")

    rail.refresh_skill_prompt = _flaky_refresh

    with pytest.raises(RuntimeError):
        await rail.before_invoke(ctx)

    assert calls["n"] == 1
    assert rail._last_full_refresh_ts is None

    # Within the 30s window the retry must still run a real refresh instead of
    # taking the cache path with whatever stale state the failure left behind.
    del rail.refresh_skill_prompt
    await rail.before_invoke(ctx)
    assert [skill.name for skill in rail.skills] == ["invoice-parser"]


@pytest.mark.asyncio
async def test_skill_rail_refresh_ttl_window_skips_scan_until_expiry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Within the TTL window before_invoke reuses the last refresh; expiry rescans."""
    monkeypatch.setenv("SKILL_REFRESH_TTL_SECONDS", "30")
    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    _write_skill(skills_root, "invoice-parser", "Parse invoice pdf files")

    rail = SkillUseRail(skills_dir=str(skills_root), skill_mode="all", include_tools=False)
    session = _SessionState("session-ttl-window")
    ctx = AgentCallbackContext(agent=None, inputs=None, session=session)

    calls = {"n": 0}
    original_refresh = rail.refresh_skill_prompt

    async def _counting_refresh(ctx):
        calls["n"] += 1
        await original_refresh(ctx)

    rail.refresh_skill_prompt = _counting_refresh

    await rail.before_invoke(ctx)
    await rail.before_invoke(ctx)
    assert calls["n"] == 1
    assert [skill.name for skill in rail.skills] == ["invoice-parser"]

    # Force the window open without sleeping: a long-past timestamp rescans.
    rail._last_full_refresh_ts = 0.0
    await rail.before_invoke(ctx)
    assert calls["n"] == 2


@pytest.mark.asyncio
async def test_provider_skill_is_filtered_by_name_not_directory(tmp_path: Path):
    """Provider skills keep the provider-owned name as their enable/disable key.

    The directory of a sandbox skill need not end with the registered name, so
    keying provider entries by ``directory.name`` would drop them from
    ``enabled_skills``/``disabled_skills``.
    """
    from openjiuwen.core.single_agent.skills.skill_manager import Skill

    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    _write_skill(skills_root, "local-one", "local skill")

    sandbox_skill = Skill(
        name="remote-report",
        description="sandbox skill",
        directory=Path("/workspace/skills/sandbox-id-7"),
    )

    rail = SkillUseRail(
        skills_dir=str(skills_root),
        skill_mode="all",
        include_tools=False,
        enabled_skills=["local-one", "remote-report"],
        skill_meta_provider=lambda: [sandbox_skill],
    )
    ctx = AgentCallbackContext(agent=None, inputs=None, session=_SessionState("session-provider-key"))

    await rail.before_invoke(ctx)

    assert _sorted_skill_names(rail.skills) == ["local-one", "remote-report"]


@pytest.mark.asyncio
async def test_provider_skill_can_be_disabled_by_name(tmp_path: Path):
    from openjiuwen.core.single_agent.skills.skill_manager import Skill

    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    _write_skill(skills_root, "local-one", "local skill")

    sandbox_skill = Skill(
        name="remote-report",
        description="sandbox skill",
        directory=Path("/workspace/skills/sandbox-id-7"),
    )

    rail = SkillUseRail(
        skills_dir=str(skills_root),
        skill_mode="all",
        include_tools=False,
        disabled_skills=["remote-report"],
        skill_meta_provider=lambda: [sandbox_skill],
    )
    ctx = AgentCallbackContext(agent=None, inputs=None, session=_SessionState("session-provider-disable"))

    await rail.before_invoke(ctx)

    assert _sorted_skill_names(rail.skills) == ["local-one"]


def _served_by_name(rail: SkillUseRail, session: _SessionState) -> Dict[str, Any]:
    return {skill.name: skill for skill in rail.get_skills_for_session(session)}


def _posix(skill: Any) -> str:
    return Path(str(skill.directory)).as_posix()


@pytest.mark.asyncio
async def test_provider_skill_is_not_pinned_to_its_session_baseline(tmp_path: Path):
    """A provider skill serves its current object; a host-scanned one keeps the baseline.

    Provider metadata is re-read on every refresh and its directory is derived
    from the skills root, so a skill_tool lookup made later in the same session
    must see a directory or description change instead of the session-start copy.
    """
    from openjiuwen.core.single_agent.skills.skill_manager import Skill

    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    _write_skill(skills_root, "local-one", "local skill")
    provider_state = {"description": "sandbox skill v1", "root": "/workspace/skills"}

    def provider():
        name = "sandbox-report"
        return [
            Skill(
                name=name,
                description=provider_state["description"],
                directory=Path(provider_state["root"]) / name,
            )
        ]

    rail = SkillUseRail(
        skills_dir=str(skills_root),
        skill_mode="all",
        include_tools=False,
        skill_meta_provider=provider,
    )
    session = _SessionState("session-provider-baseline")
    ctx = AgentCallbackContext(agent=None, inputs=None, session=session)

    await rail.before_invoke(ctx)

    persisted = {item["name"]: item for item in session.get_state("skill_use")["baseline_skills"]}
    assert persisted["sandbox-report"]["source"] == "provider"
    assert "source" not in persisted["local-one"]

    # Same name, new directory and description: the session must serve them.
    provider_state.update(description="sandbox skill v2", root="/mnt/skills")
    await rail.before_invoke(ctx)

    served = _served_by_name(rail, session)
    assert served["sandbox-report"].description == "sandbox skill v2"
    assert _posix(served["sandbox-report"]) == "/mnt/skills/sandbox-report"

    # Control: a host-scanned skill keeps the object persisted at session start.
    local_md = skills_root / "local-one" / "SKILL.md"
    local_md.write_text(
        "---\nname: local-one\ndescription: local skill changed\n---\n\n# local-one\n",
        encoding="utf-8",
    )
    later = time.time() + 5
    os.utime(local_md, (later, later))
    await rail.before_invoke(ctx)

    assert _served_by_name(rail, session)["local-one"].description == "local skill"


@pytest.mark.asyncio
async def test_skill_switching_from_provider_to_host_scan_serves_current_object(tmp_path: Path):
    """A name that was provider-supplied at session start follows the host scan later."""
    from openjiuwen.core.single_agent.skills.skill_manager import Skill

    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    name = "sandbox-report"
    provider_state = {"enabled": True}

    def provider():
        if not provider_state["enabled"]:
            return []
        return [Skill(name=name, description="sandbox skill", directory=Path("/workspace/skills") / name)]

    rail = SkillUseRail(
        skills_dir=str(skills_root),
        skill_mode="all",
        include_tools=False,
        skill_meta_provider=provider,
    )
    session = _SessionState("session-provider-switch")
    ctx = AgentCallbackContext(agent=None, inputs=None, session=session)

    await rail.before_invoke(ctx)
    assert _posix(_served_by_name(rail, session)[name]) == "/workspace/skills/sandbox-report"

    # The provider entry disappears and a host-scanned skill with the same name appears.
    provider_state["enabled"] = False
    _write_skill(skills_root, name, "host skill")
    await rail.before_invoke(ctx)

    served = _served_by_name(rail, session)[name]
    assert served.description == "host skill"
    assert _posix(served).endswith("/skills/sandbox-report")
    assert not _posix(served).startswith("/workspace/")


def _legacy_baseline(name: str, *, remote: bool, description: str = "persisted") -> Dict[str, Any]:
    """A session state written before ``source`` existed (schema_version 1)."""
    return {
        "skill_use": {
            "schema_version": 1,
            "baseline_skills": [
                {
                    "name": name,
                    "description": description,
                    "directory": f"/workspace/skills/{name}",
                    "remote": remote,
                }
            ],
        }
    }


@pytest.mark.asyncio
async def test_legacy_remote_baseline_entry_is_treated_as_provider(tmp_path: Path):
    """A baseline written by the previous version marks provider entries with ``remote``.

    The schema version did not change, so such a session is still loaded after the
    upgrade. If only ``source`` counted, the entry would look host-scanned and its
    sandbox directory would be served as the current skill once the name resolves
    to a host-scanned one -- skill_tool would then read a path that is not there.
    """
    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    _write_skill(skills_root, "sandbox-report", "host skill")

    rail = SkillUseRail(skills_dir=str(skills_root), skill_mode="all", include_tools=False)
    session = _SessionState("legacy-remote", _legacy_baseline("sandbox-report", remote=True))
    await rail.before_invoke(AgentCallbackContext(agent=None, inputs=None, session=session))

    served = _served_by_name(rail, session)["sandbox-report"]

    assert served.description == "host skill"
    assert not _posix(served).startswith("/workspace/")


@pytest.mark.asyncio
async def test_legacy_local_baseline_entry_still_keeps_the_baseline_object(tmp_path: Path):
    """The legacy marker must not turn host-scanned entries into provider ones."""
    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    _write_skill(skills_root, "local-skill", "host skill")

    rail = SkillUseRail(skills_dir=str(skills_root), skill_mode="all", include_tools=False)
    session = _SessionState("legacy-local", _legacy_baseline("local-skill", remote=False))
    await rail.before_invoke(AgentCallbackContext(agent=None, inputs=None, session=session))

    served = _served_by_name(rail, session)["local-skill"]

    assert served.description == "persisted"
