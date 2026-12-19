# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Unit tests for SubagentRail."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from openjiuwen.core.foundation.tool import ToolCard
from openjiuwen.core.single_agent.schema.agent_card import AgentCard
from openjiuwen.harness.rails.subagent.subagent_rail import SubagentRail
from openjiuwen.harness.rails.subagent.session_rail import SessionRail
from openjiuwen.harness.prompts.sections import SectionName
from openjiuwen.harness.schema.config import SubAgentConfig

_TASK_SYSTEM_PROMPT = "openjiuwen.harness.prompts.sections.task_tool.build_task_system_prompt"


def _minimal_subagent_spec() -> SubAgentConfig:
    """Return a minimal SubAgentConfig for init tests that only need a non-empty subagent list."""
    return SubAgentConfig(
        agent_card=AgentCard(name="stub_agent", description="Stub description"),
        system_prompt="Stub prompt",
    )


def _make_tool_mock() -> Mock:
    mock_tool = Mock()
    mock_tool.card = Mock()
    return mock_tool


@pytest.mark.level0
@pytest.mark.asyncio
async def test_subagent_list_tracks_dispatch_routes_after_reload() -> None:
    def spec(name: str) -> SubAgentConfig:
        return SubAgentConfig(agent_card=AgentCard(name=name, description=name), system_prompt=name)

    parent = SimpleNamespace(
        card=AgentCard(id="list-parent", name="parent"),
        deep_config=SimpleNamespace(subagents=[spec("writer"), spec("reader")]),
        ability_manager=Mock(),
        system_prompt_builder=SimpleNamespace(language="en"),
    )
    rail = SubagentRail(enable_subagent_runtime=True, synchronous_subagent_types={"reader"})
    rail.init(parent)
    listing = next(tool for tool in rail.tools if tool.card.name == "subagent_list")
    live = [{"subagent_id": "old", "subagent_type": "writer", "status": "idle"}]
    instances = {
        "capacity": {"used": 1, "max": 10}, "live_subagents": live, "subagents": live,
        "closed_subagents": [], "summary": {"live_count": 1, "closed_count": 0},
    }

    with patch(
        "openjiuwen.harness.tools.subagent.subagent_tools.get_subagent_control",
        return_value=SimpleNamespace(describe_list=lambda: instances),
    ):
        original = await listing.invoke({})
        parent.deep_config.subagents = [spec("reviewer"), spec("reader")]
        rail.refresh_available_agents(parent)
        updated = await listing.invoke({})
        rail.tools = [tool for tool in rail.tools if tool.card.name != "task_tool"]
        rail.refresh_available_agents(parent)
        detached = await listing.invoke({})
        parent.deep_config.subagents = []
        rail.refresh_available_agents(parent)
        empty = await listing.invoke({})

    assert original.data["available_types"] == {"subagent_spawn": ["writer"], "task_tool": ["reader"]}
    assert updated.data["available_types"] == {"subagent_spawn": ["reviewer"], "task_tool": ["reader"]}
    assert empty.data["available_types"] == {"subagent_spawn": [], "task_tool": []}
    assert detached.data["available_types"] == {"subagent_spawn": ["reviewer"], "task_tool": []}
    assert empty.data["live_subagents"] == live
    text = listing.render_for_llm(updated)
    assert "subagent_spawn: reviewer" in text and "task_tool: reader" in text
    assert "subagent_type: writer" in text and "Capacity: 1/10" in text


class TestSubagentRail:
    """Test cases for SubagentRail class."""

    @staticmethod
    def test_priority_attribute():
        """Test that priority is correctly set."""
        rail = SubagentRail()
        assert rail.priority == 95

    @staticmethod
    @patch("openjiuwen.harness.rails.subagent.subagent_rail.create_task_tool")
    def test_init_with_subagents(mock_create_task_tool):
        """Test init method when subagents are configured."""
        mock_tool = _make_tool_mock()
        mock_tool.card.id = "test_tool_id"
        mock_create_task_tool.return_value = [mock_tool]

        mock_agent = Mock()
        mock_agent.system_prompt_builder = Mock()
        mock_agent.system_prompt_builder.language = "cn"
        mock_agent.deep_config.subagents = [
            SubAgentConfig(
                agent_card=AgentCard(name="test_agent", description="Test agent"),
                system_prompt="Test prompt",
            )
        ]
        mock_agent.ability_manager = Mock()

        rail = SubagentRail()
        rail.init(mock_agent)

        mock_create_task_tool.assert_called_once()
        mock_agent.ability_manager.add_ability.assert_called_once_with(mock_tool.card, mock_tool)
        assert rail.tools == [mock_tool]

    @staticmethod
    @patch("openjiuwen.harness.rails.subagent.subagent_rail.logger")
    def test_init_without_subagents(mock_logger):
        """Test init method when no subagents are configured."""
        mock_agent = Mock()
        mock_agent.deep_config.subagents = []

        rail = SubagentRail()
        rail.init(mock_agent)

        mock_logger.info.assert_called_once_with("[SubagentRail] No subagents configured, skipping")
        assert rail.tools is None

    @staticmethod
    def test_uninit_with_tools():
        """Test uninit method when tools are registered."""
        mock_tool = Mock()
        mock_tool.card = Mock()
        mock_tool.card.name = "test_tool"
        mock_tool.card.id = "test_tool_id"

        mock_agent = Mock()
        mock_agent.ability_manager = Mock()

        rail = SubagentRail()
        rail.tools = [mock_tool]

        rail.uninit(mock_agent)

        mock_agent.ability_manager.remove_ability.assert_called_once_with("test_tool")

    @staticmethod
    @patch("openjiuwen.harness.rails.subagent.subagent_rail.logger")
    def test_uninit_without_tools(mock_logger):
        """Test uninit method when no tools are registered."""
        mock_agent = Mock()

        rail = SubagentRail()
        rail.tools = None
        rail.uninit(mock_agent)

        mock_logger.info.assert_called_once_with(
            "[SubagentRail] Unregistered %s tools",
            "sync task",
        )

    @staticmethod
    @patch("openjiuwen.harness.rails.subagent.subagent_rail.create_task_tool")
    def test_build_available_agents_description_with_subagents(mock_create):
        """Exercise available-agents formatting via init(create_task_tool kwargs)."""
        mock_tool = _make_tool_mock()
        mock_create.return_value = [mock_tool]

        subagents = [
            SubAgentConfig(
                agent_card=AgentCard(name="research_agent", description="Research specialist"),
                system_prompt="Research prompt",
            ),
            SubAgentConfig(
                agent_card=AgentCard(name="code_agent", description="Code specialist"),
                system_prompt="Code prompt",
            ),
        ]

        mock_agent = Mock()
        mock_agent.system_prompt_builder = Mock()
        mock_agent.system_prompt_builder.language = "cn"
        mock_agent.deep_config.subagents = subagents
        mock_agent.ability_manager = Mock()

        rail = SubagentRail()
        rail.init(mock_agent)

        mock_create.assert_called_once()
        call_args = mock_create.call_args
        assert "available_agents" in call_args.kwargs
        available_agents = call_args.kwargs["available_agents"]
        assert "- research_agent: Research specialist (Tools: All tools)" in available_agents
        assert "- code_agent: Code specialist (Tools: All tools)" in available_agents

    @staticmethod
    @patch("openjiuwen.harness.rails.subagent.subagent_rail.create_task_tool")
    def test_refresh_available_agents_updates_task_tool_description_only(mock_create):
        """refresh_available_agents updates task_tool metadata without re-registering tools."""
        tool = _make_tool_mock()
        tool.card.name = "task_tool"
        tool.card.id = "task_tool"
        tool.card.description = "old description"
        mock_create.return_value = [tool]

        mock_agent = Mock()
        mock_agent.system_prompt_builder = Mock()
        mock_agent.system_prompt_builder.language = "cn"
        mock_agent.deep_config.subagents = [_minimal_subagent_spec()]
        mock_agent.ability_manager = Mock()

        rail = SubagentRail()
        rail.init(mock_agent)
        mock_agent.deep_config.subagents = [
            _minimal_subagent_spec(),
            SubAgentConfig(
                agent_card=AgentCard(
                    name="evolution_reviewer",
                    description="Restricted evolution review agent",
                ),
                system_prompt="Review prompt",
            ),
        ]

        original_tool = rail.tools[0]
        rail.refresh_available_agents(mock_agent)

        assert mock_create.call_count == 1
        mock_agent.ability_manager.remove.assert_not_called()
        assert rail.tools == [original_tool]
        assert "evolution_reviewer" in tool.card.description

    @staticmethod
    @patch("openjiuwen.harness.rails.subagent.subagent_rail.create_task_tool")
    def test_build_available_agents_description_with_general_purpose(mock_create):
        """When general-purpose is explicit, it appears once in available_agents."""
        mock_tool = _make_tool_mock()
        mock_create.return_value = [mock_tool]

        subagents = [
            SubAgentConfig(
                agent_card=AgentCard(
                    name="general-purpose",
                    description="Custom general purpose agent",
                ),
                system_prompt="General prompt",
            )
        ]

        mock_agent = Mock()
        mock_agent.system_prompt_builder = Mock()
        mock_agent.system_prompt_builder.language = "cn"
        mock_agent.deep_config.subagents = subagents
        mock_agent.ability_manager = Mock()

        rail = SubagentRail()
        rail.init(mock_agent)

        mock_create.assert_called_once()
        call_args = mock_create.call_args
        assert "available_agents" in call_args.kwargs
        available_agents = call_args.kwargs["available_agents"]
        assert "general-purpose" in available_agents
        assert available_agents.count("general-purpose") == 1

    @staticmethod
    @patch("openjiuwen.harness.rails.subagent.subagent_rail.create_task_tool")
    def test_extract_agent_meta_with_subagentspec(mock_create):
        """SubAgentConfig card name/description appear in available_agents passed to create_task_tool."""
        mock_tool = _make_tool_mock()
        mock_create.return_value = [mock_tool]

        spec = SubAgentConfig(
            agent_card=AgentCard(
                name="browser_agent",
                description="Browser specialist",
            ),
            system_prompt="Browser prompt",
        )

        mock_agent = Mock()
        mock_agent.system_prompt_builder = Mock()
        mock_agent.system_prompt_builder.language = "cn"
        mock_agent.deep_config.subagents = [spec]
        mock_agent.ability_manager = Mock()

        rail = SubagentRail()
        rail.init(mock_agent)

        available_agents = mock_create.call_args.kwargs["available_agents"]
        assert "- browser_agent: Browser specialist" in available_agents
        assert "browser_probe_cards" in available_agents
        assert "browser_probe_interactives" in available_agents
        assert "Tools: All tools" not in available_agents

    @staticmethod
    @patch("openjiuwen.harness.rails.subagent.subagent_rail.create_task_tool")
    def test_extract_agent_meta_with_subagentspec(mock_create):
        """SubAgentConfig card name/description appear in available_agents passed to create_task_tool."""
        mock_tool = _make_tool_mock()
        mock_create.return_value = [mock_tool]

        spec = SubAgentConfig(
            agent_card=AgentCard(name="test_agent", description="Test description"),
            system_prompt="Test prompt",
        )

        mock_agent = Mock()
        mock_agent.system_prompt_builder = Mock()
        mock_agent.system_prompt_builder.language = "cn"
        mock_agent.deep_config.subagents = [spec]
        mock_agent.ability_manager = Mock()

        rail = SubagentRail()
        rail.init(mock_agent)

        mock_create.assert_called_once()
        call_args = mock_create.call_args
        assert "available_agents" in call_args.kwargs
        available_agents = call_args.kwargs["available_agents"]
        assert "- test_agent: Test description (Tools: All tools)" in available_agents

    @staticmethod
    @patch("openjiuwen.harness.rails.subagent.subagent_rail.create_task_tool")
    def test_extract_agent_meta_with_deepagent(mock_create):
        """DeepAgent-like mock with card contributes name/description to available_agents."""
        mock_tool = _make_tool_mock()
        mock_create.return_value = [mock_tool]

        sub = Mock()
        sub.card = Mock()
        sub.card.name = "agent_name"
        sub.card.description = "agent description"

        mock_parent_agent = Mock()
        mock_parent_agent.system_prompt_builder = Mock()
        mock_parent_agent.system_prompt_builder.language = "cn"
        mock_parent_agent.deep_config.subagents = [sub]
        mock_parent_agent.ability_manager = Mock()

        rail = SubagentRail()
        rail.init(mock_parent_agent)

        mock_create.assert_called_once()
        call_args = mock_create.call_args
        assert "available_agents" in call_args.kwargs
        available_agents = call_args.kwargs["available_agents"]
        assert "- agent_name: agent description (Tools: All tools)" in available_agents

    @staticmethod
    @patch("openjiuwen.harness.rails.subagent.subagent_rail.create_task_tool")
    def test_extract_agent_meta_with_deepagent_fallback(mock_create):
        """DeepAgent-like mock without card uses fallback meta in available_agents."""
        mock_tool = _make_tool_mock()
        mock_create.return_value = [mock_tool]

        sub = Mock()
        sub.card = Mock()
        sub.card.name = "agent_name"
        sub.card.description = "agent description"
        sub.ability_manager = Mock()
        sub.ability_manager.list.return_value = [
            ToolCard(id="tool_1", name="read_file"),
            ToolCard(id="tool_2", name="browser_probe_cards"),
            AgentCard(name="nested_agent"),
        ]

        mock_parent_agent = Mock()
        mock_parent_agent.system_prompt_builder = Mock()
        mock_parent_agent.system_prompt_builder.language = "cn"
        mock_parent_agent.deep_config.subagents = [sub]
        mock_parent_agent.ability_manager = Mock()

        rail = SubagentRail()
        rail.init(mock_parent_agent)

        available_agents = mock_create.call_args.kwargs["available_agents"]
        assert "- agent_name: agent description (Tools: read_file, browser_probe_cards)" in available_agents

    @staticmethod
    @patch("openjiuwen.harness.rails.subagent.subagent_rail.create_task_tool")
    def test_extract_agent_meta_with_deepagent_fallback(mock_create):
        """DeepAgent-like mock without card uses fallback meta in available_agents."""
        mock_tool = _make_tool_mock()
        mock_create.return_value = [mock_tool]

        sub = Mock()
        sub.card = None

        mock_parent_agent = Mock()
        mock_parent_agent.system_prompt_builder = Mock()
        mock_parent_agent.system_prompt_builder.language = "cn"
        mock_parent_agent.deep_config.subagents = [sub]
        mock_parent_agent.ability_manager = Mock()

        rail = SubagentRail()
        rail.init(mock_parent_agent)

        mock_create.assert_called_once()
        call_args = mock_create.call_args
        assert "available_agents" in call_args.kwargs
        available_agents = call_args.kwargs["available_agents"]
        assert "- general-purpose: DeepAgent instance (Tools: All tools)" in available_agents

    @staticmethod
    @pytest.mark.asyncio
    @patch("openjiuwen.harness.rails.subagent.subagent_rail.create_task_tool")
    async def test_before_model_call_sync_adds_delegation(mock_create):
        """The existing rail assembles synchronous delegation guidance."""
        mock_tool = _make_tool_mock()
        mock_tool.card.name = "task_tool"
        mock_create.return_value = [mock_tool]

        system_prompt_builder = Mock()
        system_prompt_builder.language = "cn"

        mock_agent = Mock()
        mock_agent.deep_config.subagents = [_minimal_subagent_spec()]
        mock_agent.ability_manager = Mock()
        mock_agent.configure_mock(system_prompt_builder=system_prompt_builder)

        rail = SubagentRail()  # default: enable_async_subagent=False
        rail.init(mock_agent)

        ctx = Mock()
        await rail.before_model_call(ctx)

        system_prompt_builder.add_section.assert_called_once()

    @staticmethod
    @pytest.mark.asyncio
    @patch("openjiuwen.harness.rails.subagent.subagent_rail.create_task_tool")
    async def test_before_model_call_appends_task_prompt_extension(mock_create):
        """Append the host extension inside the shared delegation section."""
        tool = _make_tool_mock()
        tool.card.name = "task_tool"
        mock_create.return_value = [tool]
        system_prompt_builder = Mock(language="en")
        mock_agent = Mock(
            deep_config=Mock(subagents=[_minimal_subagent_spec()]),
            ability_manager=Mock(),
            system_prompt_builder=system_prompt_builder,
        )
        extension = Mock(return_value="## Browser Agent\nDelegate browser work.")
        rail = SubagentRail(task_prompt_extension=extension)
        rail.init(mock_agent)
        ctx = Mock()

        await rail.before_model_call(ctx)

        extension.assert_called_once_with(ctx, "en")
        section = system_prompt_builder.add_section.call_args.args[0]
        assert section.name == "subagent_delegation"
        assert "# Subagent Usage Rules" in section.content["en"]
        assert "## task_tool" not in section.content["en"]
        assert "## Browser Agent" in section.content["en"]
        assert "Delegate browser work." in section.content["en"]

    @staticmethod
    @pytest.mark.asyncio
    async def test_before_model_call_no_tools():
        """before_model_call returns immediately when tools is None."""
        ctx = Mock()

        rail = SubagentRail()
        rail.tools = None

        await rail.before_model_call(ctx)


class TestSubagentRailAsyncMode:
    """Test cases for SubagentRail with enable_async_subagent=True."""

    @staticmethod
    @patch("openjiuwen.harness.rails.subagent.subagent_rail.build_session_tools")
    def test_async_init_registers_session_tools(mock_build_session_tools):
        """SubagentRail(enable_async_subagent=True) registers session tools."""
        mock_tool = _make_tool_mock()
        mock_tool.card.id = "session_tool_id"
        mock_build_session_tools.return_value = [mock_tool]

        mock_agent = Mock()
        mock_agent.system_prompt_builder = Mock()
        mock_agent.system_prompt_builder.language = "cn"
        mock_agent.deep_config.subagents = [_minimal_subagent_spec()]
        mock_agent.ability_manager = Mock()

        rail = SubagentRail(enable_async_subagent=True)
        rail.init(mock_agent)

        mock_build_session_tools.assert_called_once()
        mock_agent.ability_manager.add_ability.assert_called_once_with(mock_tool.card, mock_tool)
        mock_agent.set_session_toolkit.assert_called_once()
        assert rail.tools == [mock_tool]
        assert rail._toolkit is not None

    @staticmethod
    @patch("openjiuwen.harness.rails.subagent.subagent_rail.build_session_tools")
    def test_async_refresh_available_agents_updates_spawn_description_only(mock_build_session_tools):
        """refresh_available_agents updates sessions_spawn metadata without rebuilding session tools."""
        mock_tool = _make_tool_mock()
        mock_tool.card.name = "sessions_spawn"
        mock_tool.card.id = "sessions_spawn"
        mock_tool.card.description = "old description"
        mock_build_session_tools.return_value = [mock_tool]

        mock_agent = Mock()
        mock_agent.system_prompt_builder = Mock()
        mock_agent.system_prompt_builder.language = "en"
        mock_agent.deep_config.subagents = [_minimal_subagent_spec()]
        mock_agent.ability_manager = Mock()

        rail = SubagentRail(enable_async_subagent=True)
        rail.init(mock_agent)
        mock_agent.deep_config.subagents = [
            _minimal_subagent_spec(),
            SubAgentConfig(
                agent_card=AgentCard(
                    name="evolution_reviewer",
                    description="Restricted evolution review agent",
                ),
                system_prompt="Review prompt",
            ),
        ]

        original_tools = rail.tools
        original_toolkit = rail._toolkit
        rail.refresh_available_agents(mock_agent)

        assert mock_build_session_tools.call_count == 1
        mock_agent.ability_manager.remove.assert_not_called()
        assert rail.tools is original_tools
        assert rail._toolkit is original_toolkit
        assert "evolution_reviewer" in mock_tool.card.description

    @staticmethod
    @patch("openjiuwen.harness.rails.subagent.subagent_rail.build_session_tools")
    def test_async_init_without_subagents_skips(mock_build_session_tools):
        """No subagents configured: async branch also skips registration."""
        mock_agent = Mock()
        mock_agent.deep_config.subagents = []

        rail = SubagentRail(enable_async_subagent=True)
        rail.init(mock_agent)

        mock_build_session_tools.assert_not_called()
        assert rail.tools is None

    @staticmethod
    def test_async_uninit_clears_toolkit():
        """uninit in async mode clears session toolkit and tools."""
        mock_tool = _make_tool_mock()
        mock_tool.card = Mock()
        mock_tool.card.name = "session_tool"
        mock_tool.card.id = "session_tool_id"

        mock_agent = Mock()
        mock_agent.ability_manager = Mock()

        rail = SubagentRail(enable_async_subagent=True)
        rail.tools = [mock_tool]
        rail._toolkit = Mock()

        rail.uninit(mock_agent)

        mock_agent.ability_manager.remove_ability.assert_called_once_with("session_tool")
        mock_agent.set_session_toolkit.assert_called_once_with(None)

    @staticmethod
    @pytest.mark.asyncio
    @patch("openjiuwen.harness.rails.subagent.subagent_rail.build_session_tools")
    async def test_async_before_model_call_injects_section(mock_build):
        """before_model_call in async mode calls add_section on the builder."""
        mock_tool = _make_tool_mock()
        mock_build.return_value = [mock_tool]

        system_prompt_builder = Mock()
        system_prompt_builder.language = "cn"

        mock_agent = Mock()
        mock_agent.deep_config.subagents = [_minimal_subagent_spec()]
        mock_agent.ability_manager = Mock()
        mock_agent.configure_mock(system_prompt_builder=system_prompt_builder)

        rail = SubagentRail(enable_async_subagent=True)
        rail.init(mock_agent)
        rail.system_prompt_builder = system_prompt_builder

        with patch(
            "openjiuwen.harness.prompts.sections.session_tools.build_session_tools_section"
        ) as mock_build_section:
            mock_build_section.return_value = "mock section"

            ctx = Mock()
            await rail.before_model_call(ctx)

            system_prompt_builder.add_section.assert_called_once_with("mock section")

    @staticmethod
    @pytest.mark.asyncio
    @patch("openjiuwen.harness.rails.subagent.subagent_rail.build_session_tools")
    async def test_async_before_model_call_removes_section_when_none(mock_build):
        """before_model_call calls remove_section when build returns None."""
        mock_tool = _make_tool_mock()
        mock_build.return_value = [mock_tool]

        system_prompt_builder = Mock()
        system_prompt_builder.language = "cn"

        mock_agent = Mock()
        mock_agent.deep_config.subagents = [_minimal_subagent_spec()]
        mock_agent.ability_manager = Mock()
        mock_agent.configure_mock(system_prompt_builder=system_prompt_builder)

        rail = SubagentRail(enable_async_subagent=True)
        rail.init(mock_agent)
        rail.system_prompt_builder = system_prompt_builder

        with patch(
            "openjiuwen.harness.prompts.sections.session_tools.build_session_tools_section"
        ) as mock_build_section:
            mock_build_section.return_value = None

            ctx = Mock()
            await rail.before_model_call(ctx)

            system_prompt_builder.remove_section.assert_any_call(SectionName.SESSION_TOOLS)


class TestSubagentRailRuntimeMode:
    """Test cases for SubagentRail with enable_subagent_runtime=True."""

    @staticmethod
    @patch("openjiuwen.harness.rails.subagent.subagent_rail.build_subagent_tools")
    def test_runtime_init_registers_subagent_tools(mock_build_subagent_tools):
        mock_tool = _make_tool_mock()
        mock_tool.card.name = "subagent_spawn"
        mock_build_subagent_tools.return_value = [mock_tool]

        mock_agent = Mock()
        mock_agent.system_prompt_builder = Mock()
        mock_agent.system_prompt_builder.language = "cn"
        mock_agent.deep_config.subagents = [_minimal_subagent_spec()]
        mock_agent.ability_manager = Mock()

        rail = SubagentRail(enable_subagent_runtime=True, enable_async_subagent=True)
        rail.init(mock_agent)

        mock_build_subagent_tools.assert_called_once()
        mock_agent.ability_manager.add_ability.assert_called_once_with(mock_tool.card, mock_tool)
        mock_agent.set_session_toolkit.assert_not_called()

    @staticmethod
    def test_runtime_init_routes_sync_overrides_to_task_tool() -> None:
        runtime_tool = _make_tool_mock()
        runtime_tool.card.name = "subagent_spawn"
        task_tool = _make_tool_mock()
        task_tool.card.name = "task_tool"
        browser = SubAgentConfig(
            agent_card=AgentCard(name="browser_agent", description="Browser"),
            system_prompt="Browser prompt",
        )
        researcher = SubAgentConfig(
            agent_card=AgentCard(name="research_agent", description="Research"),
            system_prompt="Research prompt",
        )
        mock_agent = Mock()
        mock_agent.system_prompt_builder = Mock(language="cn")
        mock_agent.deep_config.subagents = [browser, researcher]
        mock_agent.ability_manager = Mock()
        rail = SubagentRail(
            enable_subagent_runtime=True,
            synchronous_subagent_types={"browser_agent"},
        )

        with patch(
            "openjiuwen.harness.rails.subagent.subagent_rail.build_subagent_tools",
            return_value=[runtime_tool],
        ) as build_runtime, patch(
            "openjiuwen.harness.rails.subagent.subagent_rail.create_task_tool",
            return_value=[task_tool],
        ) as build_sync:
            rail.init(mock_agent)

        runtime_kwargs = build_runtime.call_args.kwargs
        sync_kwargs = build_sync.call_args.kwargs
        assert runtime_kwargs["allowed_subagent_types"] == frozenset({"research_agent"})
        assert "research_agent" in runtime_kwargs["available_agents"]
        assert "browser_agent" not in runtime_kwargs["available_agents"]
        assert sync_kwargs["allowed_subagent_types"] == frozenset({"browser_agent"})
        assert "browser_agent" in sync_kwargs["available_agents"]
        assert "research_agent" not in sync_kwargs["available_agents"]
        assert rail.tools == [runtime_tool, task_tool]
        assert mock_agent.ability_manager.add_ability.call_count == 2

    @staticmethod
    @pytest.mark.asyncio
    @patch("openjiuwen.harness.rails.subagent.subagent_rail.build_subagent_tools")
    async def test_runtime_before_model_call_injects_subagent_tools_section(
        mock_build_subagent_tools,
    ) -> None:
        mock_tool = _make_tool_mock()
        mock_tool.card.name = "subagent_spawn"
        mock_build_subagent_tools.return_value = [mock_tool]

        mock_agent = Mock()
        mock_agent.system_prompt_builder = Mock()
        mock_agent.system_prompt_builder.language = "cn"
        mock_agent.deep_config.subagents = [_minimal_subagent_spec()]
        mock_agent.ability_manager = Mock()

        rail = SubagentRail(enable_subagent_runtime=True)
        rail.init(mock_agent)

        ctx = Mock()
        await rail.before_model_call(ctx)

        mock_agent.system_prompt_builder.add_section.assert_called_once()
        section = mock_agent.system_prompt_builder.add_section.call_args[0][0]
        assert section.name == "subagent_delegation"
        prompt = section.content["cn"]
        assert prompt.count("# 子智能体使用规则") == 1
        assert "明确要求委派" in prompt

    @staticmethod
    @pytest.mark.asyncio
    @patch("openjiuwen.harness.rails.subagent.subagent_rail.build_subagent_tools")
    async def test_runtime_without_sync_tool_omits_sync_extension(
        mock_build_subagent_tools,
    ) -> None:
        mock_tool = _make_tool_mock()
        mock_tool.card.name = "subagent_spawn"
        mock_build_subagent_tools.return_value = [mock_tool]
        system_prompt_builder = Mock(language="en")
        mock_agent = Mock(
            deep_config=Mock(subagents=[_minimal_subagent_spec()]),
            ability_manager=Mock(),
            system_prompt_builder=system_prompt_builder,
        )
        extension = Mock(return_value="## Browser Agent\nDelegate browser work.")
        rail = SubagentRail(
            enable_subagent_runtime=True,
            task_prompt_extension=extension,
        )
        rail.init(mock_agent)
        ctx = Mock()

        await rail.before_model_call(ctx)

        extension.assert_not_called()
        section = system_prompt_builder.add_section.call_args.args[0]
        assert section.name == "subagent_delegation"
        assert "# Subagent Usage Rules" in section.content["en"]
        assert "## Browser Agent" not in section.content["en"]

    @staticmethod
    @pytest.mark.asyncio
    async def test_runtime_sync_override_injects_one_prompt_section() -> None:
        runtime_tool = _make_tool_mock()
        runtime_tool.card.name = "subagent_spawn"
        task_tool = _make_tool_mock()
        task_tool.card.name = "task_tool"
        system_prompt_builder = Mock(language="en")
        browser = SubAgentConfig(
            agent_card=AgentCard(name="browser_agent", description="Browser"),
            system_prompt="Browser prompt",
        )
        researcher = SubAgentConfig(
            agent_card=AgentCard(name="research_agent", description="Research"),
            system_prompt="Research prompt",
        )
        mock_agent = Mock(
            deep_config=Mock(subagents=[browser, researcher]),
            ability_manager=Mock(),
            system_prompt_builder=system_prompt_builder,
        )
        extension = Mock(return_value="## Browser Route\nUse task_tool now.")
        rail = SubagentRail(
            enable_subagent_runtime=True,
            task_prompt_extension=extension,
            synchronous_subagent_types={"browser_agent"},
        )

        with patch(
            "openjiuwen.harness.rails.subagent.subagent_rail.build_subagent_tools",
            return_value=[runtime_tool],
        ), patch(
            "openjiuwen.harness.rails.subagent.subagent_rail.create_task_tool",
            return_value=[task_tool],
        ):
            rail.init(mock_agent)

        ctx = Mock()
        await rail.before_model_call(ctx)

        system_prompt_builder.add_section.assert_called_once()
        section = system_prompt_builder.add_section.call_args.args[0]
        assert section.name == "subagent_delegation"
        assert section.content["en"].count("## Browser Route") == 1
        assert "persistent subagents" in section.content["en"]
        extension.assert_called_once_with(ctx, "en")

    @staticmethod
    @patch("openjiuwen.harness.rails.subagent.subagent_rail.build_subagent_tools")
    def test_runtime_refresh_available_agents_updates_subagent_spawn_description(
        mock_build_subagent_tools,
    ) -> None:
        tool = _make_tool_mock()
        tool.card.name = "subagent_spawn"
        tool.card.id = "subagent_spawn"
        tool.card.description = "old description"
        mock_build_subagent_tools.return_value = [tool]

        mock_agent = Mock()
        mock_agent.system_prompt_builder = Mock()
        mock_agent.system_prompt_builder.language = "cn"
        mock_agent.deep_config.subagents = [_minimal_subagent_spec()]
        mock_agent.ability_manager = Mock()

        rail = SubagentRail(enable_subagent_runtime=True)
        rail.init(mock_agent)
        mock_agent.deep_config.subagents = [
            _minimal_subagent_spec(),
            SubAgentConfig(
                agent_card=AgentCard(
                    name="evolution_reviewer",
                    description="Restricted evolution review agent",
                ),
                system_prompt="Review prompt",
            ),
        ]

        original_tool = rail.tools[0]
        rail.refresh_available_agents(mock_agent)

        assert mock_build_subagent_tools.call_count == 1
        mock_agent.ability_manager.remove.assert_not_called()
        assert rail.tools == [original_tool]
        assert "evolution_reviewer" in tool.card.description


class TestSessionRailShim:
    """Test cases for SessionRail deprecation shim."""

    @staticmethod
    def test_session_rail_is_subagent_rail_subclass():
        """SessionRail is a subclass of SubagentRail."""
        assert issubclass(SessionRail, SubagentRail)

    @staticmethod
    @patch("openjiuwen.harness.rails.subagent.session_rail.logger")
    def test_session_rail_logs_deprecation(mock_logger):
        """SessionRail() logs a deprecation warning."""
        rail = SessionRail()
        mock_logger.warning.assert_called_once()
        assert "deprecated" in mock_logger.warning.call_args[0][0].lower()
        assert "SubagentRail" in mock_logger.warning.call_args[0][0]
        assert rail.enable_async_subagent is True

    @staticmethod
    @patch("openjiuwen.harness.rails.subagent.session_rail.logger")
    def test_session_rail_inherits_async_semantics(mock_logger):
        """SessionRail instance behaves like SubagentRail(enable_async_subagent=True)."""
        rail = SessionRail()
        assert isinstance(rail, SubagentRail)
        assert rail.enable_async_subagent is True
