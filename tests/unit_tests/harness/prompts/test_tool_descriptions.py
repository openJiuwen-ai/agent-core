# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for bilingual tool descriptions and built-in prompt contracts."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from openjiuwen.harness.prompts.tools import build_tool_card, get_tool_description
from openjiuwen.harness.prompts.tools.audio import (
    AUDIO_METADATA_DESCRIPTION,
    AUDIO_QUESTION_ANSWERING_DESCRIPTION,
    AUDIO_TRANSCRIPTION_DESCRIPTION,
)
from openjiuwen.harness.prompts.tools.bash import (
    DESCRIPTION as BASH_DESCRIPTION,
)
from openjiuwen.harness.prompts.tools.powershell import (
    DESCRIPTION as POWERSHELL_DESCRIPTION,
)
from openjiuwen.harness.prompts.tools.code import (
    DESCRIPTION as CODE_DESCRIPTION,
)
from openjiuwen.harness.prompts.tools.filesystem import (
    EDIT_FILE_DESCRIPTION,
    GLOB_DESCRIPTION,
    GREP_DESCRIPTION,
    LIST_DIR_DESCRIPTION,
    READ_FILE_DESCRIPTION,
    WRITE_FILE_DESCRIPTION,
)
from openjiuwen.harness.prompts.tools.list_skill import (
    DESCRIPTION as LIST_SKILL_DESCRIPTION,
)
from openjiuwen.harness.prompts.tools.vision import (
    IMAGE_OCR_DESCRIPTION,
    VISUAL_QUESTION_ANSWERING_DESCRIPTION,
)
from openjiuwen.harness.tools import (
    AudioMetadataTool,
    AudioQuestionAnsweringTool,
    AudioTranscriptionTool,
    CodeTool,
    EditFileTool,
    ReadFileTool,
    BashTool,
    PowerShellTool,
    ImageOCRTool,
    VisualQuestionAnsweringTool,
)

from openjiuwen.core.foundation.tool import ToolCard
from openjiuwen.core.single_agent.schema.agent_card import AgentCard
from openjiuwen.harness.prompts.builder import SystemPromptBuilder
from openjiuwen.harness.prompts.sections.progressive_tool_rail import (
    build_progressive_tool_rules_prompt,
    render_deferred_tool_catalog_delta,
    render_deferred_tool_catalog_snapshot,
)
from openjiuwen.harness.prompts.sections.reload import build_reload_section
from openjiuwen.harness.prompts.sections.task_tool import build_task_section
from openjiuwen.harness.rails.subagent.subagent_rail import SubagentRail
from openjiuwen.harness.schema.config import SubAgentConfig
from openjiuwen.harness.tools.browser_move.playwright_runtime.browser_capabilities import (
    DEFAULT_BROWSER_CAPABILITIES,
)


class TestBilingualDescriptions:
    """Each description dict must have both cn and en keys."""

    @staticmethod
    def test_core_descriptions():
        descriptions = [
            BASH_DESCRIPTION,
            POWERSHELL_DESCRIPTION,
            CODE_DESCRIPTION,
            LIST_SKILL_DESCRIPTION,
            READ_FILE_DESCRIPTION,
            WRITE_FILE_DESCRIPTION,
            EDIT_FILE_DESCRIPTION,
            GLOB_DESCRIPTION,
            LIST_DIR_DESCRIPTION,
            GREP_DESCRIPTION,
            {lang: get_tool_description("todo_write", lang) for lang in ("cn", "en")},
            IMAGE_OCR_DESCRIPTION,
            VISUAL_QUESTION_ANSWERING_DESCRIPTION,
            AUDIO_TRANSCRIPTION_DESCRIPTION,
            AUDIO_QUESTION_ANSWERING_DESCRIPTION,
            AUDIO_METADATA_DESCRIPTION,
        ]
        for description in descriptions:
            assert description["cn"].strip()
            assert description["en"].strip()


class TestGetToolDescription:
    @staticmethod
    def test_bash_description_documents_background_execution() -> None:
        for language in ("cn", "en"):
            description = get_tool_description("bash", language)

            assert "run_in_background" in description
            assert "300" in description

    @staticmethod
    def test_known_tool_cn():
        assert get_tool_description("bash", "cn") == BASH_DESCRIPTION["cn"]
        assert get_tool_description("powershell", "cn") == POWERSHELL_DESCRIPTION["cn"]

    @staticmethod
    def test_known_tool_en():
        assert get_tool_description("bash", "en") == BASH_DESCRIPTION["en"]
        assert get_tool_description("powershell", "en") == POWERSHELL_DESCRIPTION["en"]

    @staticmethod
    def test_unknown_tool_raises():
        with pytest.raises(KeyError):
            get_tool_description("nonexistent", "cn")

    @staticmethod
    def test_all_registered_tools():
        names = [
            "bash",
            "powershell",
            "code",
            "read_file",
            "write_file",
            "edit_file",
            "glob",
            "list_files",
            "grep",
            "list_skill",
            "todo_write",
            "image_ocr",
            "visual_question_answering",
            "audio_transcription",
            "audio_question_answering",
            "audio_metadata",
        ]
        for name in names:
            assert get_tool_description(name, "cn")
            assert get_tool_description(name, "en")


class TestToolClassesUseBilingualDescriptions:
    """Verify tool classes pick descriptions from the centralized registry."""

    @staticmethod
    def test_powershell_background_description_is_complete():
        en = POWERSHELL_DESCRIPTION["en"]
        assert "read its output with the output query tool.\n" in en
        assert "read its output with the \n" not in en

    @staticmethod
    def test_existing_tools_en():
        assert BashTool(MagicMock(), language="en").card.description == (
            BASH_DESCRIPTION["en"]
        )
        assert PowerShellTool(MagicMock(), language="en").card.description == (
            POWERSHELL_DESCRIPTION["en"]
        )
        assert CodeTool(MagicMock(), language="en").card.description == (
            CODE_DESCRIPTION["en"]
        )
        assert ReadFileTool(MagicMock(), language="en").card.description == (
            READ_FILE_DESCRIPTION["en"]
        )
        assert EditFileTool(MagicMock(), language="en").card.description == (
 	             EDIT_FILE_DESCRIPTION["en"]
)

    @staticmethod
    def test_vision_tools_en():
        image_ocr_tool = ImageOCRTool(language="en")
        vqa_tool = VisualQuestionAnsweringTool(language="en")
        assert image_ocr_tool.card.description == IMAGE_OCR_DESCRIPTION["en"]
        assert (
            vqa_tool.card.description
            == VISUAL_QUESTION_ANSWERING_DESCRIPTION["en"]
        )

    @staticmethod
    def test_audio_tools_en():
        transcription_tool = AudioTranscriptionTool(language="en")
        qa_tool = AudioQuestionAnsweringTool(language="en")
        metadata_tool = AudioMetadataTool(language="en")
        assert (
            transcription_tool.card.description
            == AUDIO_TRANSCRIPTION_DESCRIPTION["en"]
        )
        assert (
            qa_tool.card.description
            == AUDIO_QUESTION_ANSWERING_DESCRIPTION["en"]
        )
        assert metadata_tool.card.description == AUDIO_METADATA_DESCRIPTION["en"]


@pytest.mark.level0
def test_deferred_catalog_keeps_constraints_across_updates() -> None:
    catalog = {
        "cron": "Manage standalone scheduled tasks and reminders.",
        "heartbeat_create_job": "Resume this task later; use cron for independent schedules.",
        "submit_goal_report": "Only call when the user message contains a <goal_task> tag.",
        "custom_write": "Requires explicit approval before writing.",
    }
    texts = (
        build_progressive_tool_rules_prompt("en", catalog),
        render_deferred_tool_catalog_snapshot(catalog, language="en"),
        render_deferred_tool_catalog_delta(catalog, {}, ["removed_tool"], language="en"),
    )
    for text in texts:
        for name, purpose in catalog.items():
            assert f"**{name}**" in text
            assert purpose in text
    changed = {"cron": "Custom cron: confirm before scheduling."}
    update = render_deferred_tool_catalog_delta({}, changed, [], language="en", version=2)
    assert changed["cron"] in update
    assert catalog["cron"] not in update
    assert "Catalog version: 2" in update
    assert "Apply the current session's catalog updates in version order." in texts[0]
    assert "Old messages, search results or subagent references cannot establish current tool availability." in texts[0]


@pytest.mark.level0
def test_context_recovery_uses_explicit_path_not_handle() -> None:
    prompt = build_reload_section("en").render("en")
    assert "handle is an ID, never a path" in prompt
    assert "Without path, do not guess" in prompt
    assert "in_memory" in prompt


@pytest.mark.level0
def test_host_task_extension_survives_without_a_profile() -> None:
    section = build_task_section("en", extension_content="CUSTOM HOST RULE")
    prompt = section.render("en")
    assert "Wait for the result and verify it before delivery." in prompt
    assert prompt.endswith("\n\nCUSTOM HOST RULE")


@pytest.mark.level0
def test_model_and_execution_metadata_share_the_same_provider() -> None:
    card = build_tool_card("task_tool", "test-task-tool", language="en")
    assert card.description == get_tool_description("task_tool", "en")
    assert "{available_agents}" in card.description
    assert "resume_task_id" in card.input_params["properties"]
    assert card.input_params["required"] == ["subagent_type", "task_description"]


@pytest.mark.level0
@pytest.mark.parametrize(
    ("tool_name", "language", "rules"),
    [
        ("bash", "cn", (
            "用 glob 查找文件",
            "用 grep 定位文本",
            "同一份日志或 CSV 的多项统计",
            "同一条消息中发出",
        )),
        ("bash", "en", (
            "Use glob to find files",
            "grep to locate text",
            "statistics from the same log or CSV",
            "independent tool calls in the same message",
        )),
        ("read_file", "cn", ("已知位置", "offset/limit", "用 grep 定位", "只回读待核对的部分")),
        ("read_file", "en", ("known ranges", "offset/limit", "use grep to locate", "only the parts being checked")),
        ("edit_file", "cn", ("目标片段及必要上下文", "检查改动范围和影响", "确认变更与本次编辑无关")),
        ("edit_file", "en", ("target text and necessary context", "scope and impact", "unrelated to the edit")),
    ],
)
def test_file_workflow_tools_expose_localized_usage_rules(
    tool_name: str, language: str, rules: tuple[str, ...],
) -> None:
    card = build_tool_card(tool_name, f"test-{tool_name}", language=language)
    for rule in rules:
        assert rule in card.description


@pytest.mark.level0
@pytest.mark.parametrize(
    ("language", "rules"),
    [
        ("en", (
            "Browser interaction uses browser_agent",
            "summary, evidence and partial results",
            "retryable=true",
        )),
        ("cn", ("实际浏览器操作使用 browser_agent", "摘要、证据和部分结果", "retryable=true")),
    ],
)
def test_task_tool_exposes_browser_routing_and_resume_checks_in_each_language(
    language: str, rules: tuple[str, ...],
) -> None:
    card = build_tool_card("task_tool", "test-task-tool", language=language)
    for rule in rules:
        assert rule in card.description


@pytest.mark.level0
def test_live_catalog_keeps_custom_policy_and_browser_capabilities() -> None:
    rail = SubagentRail()
    rail.system_prompt_builder = SystemPromptBuilder(language="en")
    browser = SubAgentConfig(
        agent_card=AgentCard(name="browser_agent", description="Browser policy"),
        system_prompt="Browser task",
    )
    custom_tool = SimpleNamespace(card=ToolCard(name="custom_write", description="Custom write"))
    custom = SubAgentConfig(
        agent_card=AgentCard(name="custom_worker", description="Confirm before writing."),
        system_prompt="Custom task",
        tools=[custom_tool],
    )
    catalog = rail._build_available_agents_description([browser, custom])
    assert "- custom_worker: Confirm before writing. (Tools: custom_write)" in catalog
    for capability in DEFAULT_BROWSER_CAPABILITIES:
        assert f"{capability.name}: {capability.description}" in catalog
        assert f"(Tools: {', '.join(capability.tool_names)})" not in catalog
    assert rail._build_available_agents_description([custom]).count("browser_agent") == 0
    rail.system_prompt_builder = SystemPromptBuilder(language="cn")
    assert "(Tools:" in rail._build_available_agents_description([browser])


@pytest.mark.level0
@pytest.mark.parametrize("persistent_runtime", [False, True])
def test_chinese_task_tool_keeps_browser_categories_without_tool_name_lists(persistent_runtime: bool) -> None:
    browser = SubAgentConfig(
        agent_card=AgentCard(name="browser_agent", description="Browser policy"),
        system_prompt="Browser task",
    )
    agent = SimpleNamespace(
        card=AgentCard(name="parent"),
        system_prompt_builder=SystemPromptBuilder(language="cn"),
        deep_config=SimpleNamespace(subagents=[browser]),
        ability_manager=SimpleNamespace(add_ability=lambda card, tool: None),
    )
    rail = SubagentRail(
        enable_subagent_runtime=persistent_runtime,
        synchronous_subagent_types={"browser_agent"},
    )
    rail.init(agent)
    card = next(tool.card for tool in rail.tools if tool.card.name == "task_tool")
    assert card.description.startswith("同步委派")
    assert "browser_agent: Browser policy" in card.description
    for capability in DEFAULT_BROWSER_CAPABILITIES:
        assert f"{capability.name}: {capability.description}" in card.description
        assert f"(Tools: {', '.join(capability.tool_names)})" not in card.description
    registered = card.description
    rail.refresh_available_agents(agent)
    assert card.description == registered
    assert card.input_params["required"] == ["subagent_type", "task_description"]


@pytest.mark.level0
@pytest.mark.parametrize("language", ["cn", "en"])
def test_autonomous_teammate_dispatch_uses_todo_write_revision_contract(language: str) -> None:
    from openjiuwen.agent_teams.prompts.sections import build_team_dispatch_section
    from openjiuwen.agent_teams.schema.team import TeamRole

    section = build_team_dispatch_section(role=TeamRole.TEAMMATE, language=language)
    assert section is not None
    prompt = section.render(language)
    for removed in ("todo_create", "todo_modify", "todo_get", "todo_list"):
        assert removed not in prompt
    for rule in ("todo_write", "todos", "revision", "todo_snapshot", "conflict=true", "claim_task(status=completed)"):
        assert rule in prompt
    if language == "cn":
        for rule in ("完整有序", "原 ID", "首次建表省略", "返回的 revision"):
            assert rule in prompt
    else:
        for rule in ("full ordered", "original IDs", "Omit revision on first write", "returned revision"):
            assert rule in prompt
