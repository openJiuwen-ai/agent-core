# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""DeepAgentSpec.build() composition (not leaf provider branches)."""

from __future__ import annotations

from pathlib import Path

import pytest

from openjiuwen.core.foundation.llm import ModelClientConfig, ModelRequestConfig
from openjiuwen.core.single_agent.schema.agent_card import AgentCard
from openjiuwen.core.sys_operation import LocalWorkConfig, OperationMode
from openjiuwen.harness.manifest import ensure_builtin_elements_registered, get_catalog
from openjiuwen.harness.prompts import PromptSection
from openjiuwen.harness.rails.interrupt.ask_user_rail import AskUserRail
from openjiuwen.harness.rails.sys_operation_rail import SysOperationRail
from openjiuwen.harness.rails.task_completion_rail import TaskCompletionRail
from openjiuwen.harness.schema.build_context import SYSTEM_PROMPT_SECTIONS_EXTRAS_KEY, BuildContext
from openjiuwen.harness.schema.deep_agent_spec import (
    BuiltinToolSpec,
    DeepAgentSpec,
    ModelSpec,
    RailSpec,
    SubAgentSpec,
    SysOperationSpec,
    WorkspaceSpec,
)

pytestmark = pytest.mark.level0


def _fake_model_spec() -> ModelSpec:
    return ModelSpec(
        model_client_config=ModelClientConfig(
            client_provider="openai",
            api_key="fake-key-for-cold-build",
            api_base="http://localhost:0",
            verify_ssl=False,
        ),
        model_request_config=ModelRequestConfig(model="fake-cold-build"),
    )


def _sys_operation_spec(tmp_path: Path, *, suffix: str) -> SysOperationSpec:
    return SysOperationSpec(
        id=f"{suffix}_{tmp_path.name}",
        mode=OperationMode.LOCAL,
        work_config=LocalWorkConfig(work_dir=str(tmp_path)),
    )


class TestDeepAgentColdBuild:
    """DeepAgentSpec composition: resolve_parts + build + ensure_initialized."""

    def test_runtime_base_prompt_sections_build_without_identity_wrapper(self) -> None:
        spec = DeepAgentSpec(
            card=AgentCard(name="flat-prompt"),
            language="en",
            auto_create_workspace=False,
            enable_sys_operation=False,
            system_prompt="Fallback",
        )
        sections = (
            PromptSection(name="agent_role", content={"en": "Role"}, priority=10),
            PromptSection(name="task_execution_and_verification", content={"en": "Task"}, priority=15),
        )
        context = BuildContext(extras={SYSTEM_PROMPT_SECTIONS_EXTRAS_KEY: sections})
        agent = spec.build(context)

        assert agent.system_prompt_builder.build() == "Role\n\nTask"
        assert not agent.system_prompt_builder.has_section("identity")
        assert context.extras[SYSTEM_PROMPT_SECTIONS_EXTRAS_KEY] is sections

    @pytest.mark.parametrize("enabled", [True, False])
    def test_spec_controls_model_anomaly_rail(self, enabled: bool) -> None:
        from openjiuwen.harness.rails.model_anomaly_detection_rail import ModelAnomalyDetectionRail
        parts = DeepAgentSpec(auto_create_workspace=False,
                              enable_model_anomaly_detection_rail=enabled).resolve_parts()
        assert any(isinstance(rail, ModelAnomalyDetectionRail) for rail in parts.rails) is enabled

    def test_resolve_parts_materializes_tools_rails_and_task_loop(self) -> None:
        """resolve_parts materializes rails together and forwards enable_task_loop."""
        spec = DeepAgentSpec(
            card=AgentCard(name="cold_parts"),
            language="en",
            enable_task_loop=False,
            auto_create_workspace=False,
            rails=[
                RailSpec(type="core.ask_user"),
                RailSpec(type="core.task_completion"),
            ],
        )
        parts = spec.resolve_parts()
        assert parts.config.enable_task_loop is False
        assert any(isinstance(r, TaskCompletionRail) for r in parts.rails)
        assert any(isinstance(r, AskUserRail) for r in parts.rails)

    def test_resolve_parts_accepts_unlimited_completion_timeout(self) -> None:
        """None is preserved from the serializable spec to runtime config."""
        parts = DeepAgentSpec(
            card=AgentCard(name="unlimited_completion_timeout"),
            completion_timeout=None,
            auto_create_workspace=False,
        ).resolve_parts()

        assert parts.config.completion_timeout is None

    @pytest.mark.asyncio
    async def test_event_registration_falls_back_to_legacy_without_extension_bus(self) -> None:
        """A deserialized event spec must not queue work without a live bus."""
        spec = DeepAgentSpec(
            card=AgentCard(name="event_without_bus"),
            tools=[BuiltinToolSpec(type="core.audio")],
            tool_registration_mode="event",
            event_tool_types=["core.audio"],
            subagents=[
                SubAgentSpec(
                    agent_card=AgentCard(name="event-subagent"),
                    system_prompt="event subagent",
                ),
            ],
            subagent_registration_mode="event",
            event_subagent_types=["event-subagent"],
            auto_create_workspace=False,
            enable_sys_operation=False,
            enable_security_rail=False,
            enable_model_anomaly_detection_rail=False,
            enable_tool_resilience_rail=False,
            rails=[],
        )
        spec = DeepAgentSpec.model_validate_json(spec.model_dump_json())

        parts = spec.resolve_parts()

        assert parts.extension_bus is None
        assert parts.config.tool_registration_mode == "legacy"
        assert parts.config.subagent_registration_mode == "legacy"
        assert parts.event_tool_instances is None
        assert parts.config.event_subagent_configs is None
        assert parts.config.tools
        assert parts.config.subagents

        agent = spec.build()
        await agent.ensure_initialized()
        assert agent._pending_tool_registrations == []

    def test_event_registration_is_preserved_with_extension_bus(self) -> None:
        """An injected live bus keeps event registration for serialized specs."""
        spec = DeepAgentSpec(
            card=AgentCard(name="event_with_bus"),
            tools=[BuiltinToolSpec(type="core.audio")],
            tool_registration_mode="event",
            event_tool_types=["core.audio"],
            subagents=[
                SubAgentSpec(
                    agent_card=AgentCard(name="event-subagent"),
                    system_prompt="event subagent",
                ),
            ],
            subagent_registration_mode="event",
            event_subagent_types=["event-subagent"],
            auto_create_workspace=False,
            enable_sys_operation=False,
            enable_security_rail=False,
            enable_model_anomaly_detection_rail=False,
            enable_tool_resilience_rail=False,
            rails=[],
        )
        context = BuildContext(extension_bus=object())

        parts = spec.resolve_parts(context)

        assert parts.extension_bus is context.extension_bus
        assert parts.config.tool_registration_mode == "event"
        assert parts.config.subagent_registration_mode == "event"
        assert parts.event_tool_instances is not None
        assert len(parts.event_tool_instances) == 1
        assert parts.config.event_subagent_configs is not None
        assert len(parts.config.event_subagent_configs) == 1

    def test_build_publishes_parent_model_without_mutating_caller_extras(self) -> None:
        """build injects core.subagent.* with parent model; caller extras stay untouched."""
        caller = BuildContext(language="en", extras={"marker": "keep"})
        spec = DeepAgentSpec(
            card=AgentCard(name="cold_parent_model"),
            model=_fake_model_spec(),
            language="en",
            auto_create_workspace=False,
            subagents=[
                SubAgentSpec(
                    agent_card=AgentCard(name="explore", description="explore"),
                    system_prompt="",
                    factory_name="core.subagent.explore_agent",
                    factory_kwargs={"language": "en", "max_iterations": 5},
                ),
            ],
        )
        agent = spec.build(caller)
        assert caller.extras == {"marker": "keep"}
        assert "_parent_model" not in caller.extras
        assert agent.deep_config.subagents is not None
        assert len(agent.deep_config.subagents) == 1
        assert agent.deep_config.subagents[0].model is agent.deep_config.model

    def test_build_hands_subagents_the_parent_sys_operation(self, tmp_path: Path) -> None:
        """core.subagent.* specs share the parent's sys_operation, not a fresh one.

        A spec without one makes create_deep_agent mint a LOCAL sys_operation for
        the sub-agent, which ignores the parent's sandbox and restricts the
        sub-agent to its own narrower workspace.
        """
        spec = DeepAgentSpec(
            card=AgentCard(name="cold_sub_sysop"),
            model=_fake_model_spec(),
            workspace=WorkspaceSpec(root_path=str(tmp_path / "workspace"), language="en"),
            sys_operation=_sys_operation_spec(tmp_path, suffix="cold_sub_sysop"),
            language="en",
            auto_create_workspace=False,
            subagents=[
                SubAgentSpec(
                    agent_card=AgentCard(name="explore", description="explore"),
                    system_prompt="",
                    factory_name="core.subagent.explore_agent",
                    factory_kwargs={"language": "en", "max_iterations": 5},
                ),
            ],
        )

        parts = spec.resolve_parts()

        assert parts.config.sys_operation is not None
        assert parts.config.subagents is not None
        explore_spec = parts.config.subagents[0]
        assert explore_spec.sys_operation is parts.config.sys_operation
        # create_subagent only adopts spec.sys_operation when workspace is set too.
        assert explore_spec.workspace is not None

    @pytest.mark.asyncio
    async def test_sys_operation_rail_registers_fs_tools_after_init(self, tmp_path: Path) -> None:
        """core.sys_operation + core.ask_user rails expose read_file / ask_user."""
        ensure_builtin_elements_registered()
        assert "core.filesystem" not in get_catalog()

        workspace = tmp_path / "workspace"

        spec = DeepAgentSpec(
            card=AgentCard(name="cold_sysop", description="cold"),
            workspace=WorkspaceSpec(root_path=str(workspace), language="en"),
            sys_operation=_sys_operation_spec(tmp_path, suffix="cold_sysop"),
            language="en",
            auto_create_workspace=True,
            rails=[
                RailSpec(type="core.sys_operation"),
                RailSpec(type="core.ask_user"),
            ],
        )
        agent = spec.build()
        assert any(isinstance(r, SysOperationRail) for r in agent._pending_rails)
        await agent.ensure_initialized()
        assert agent.ability_manager.get("read_file") is not None
        assert agent.ability_manager.get("ask_user") is not None
