# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
"""Unit tests for DeepAgent public APIs."""

# pylint: disable=protected-access
from __future__ import annotations

import asyncio
import builtins
import sys
from contextvars import Context, copy_context
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, AsyncIterator, Dict, List, Optional, Tuple
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.context_engine import ContextEngineConfig
from openjiuwen.core.events.builtins.event_types.turn import (
    TURN_COMPLETE,
    TURN_START,
    TurnCompleteInput,
    TurnCompleteOutput,
    TurnStartInput,
    TurnStartOutput,
)
from openjiuwen.core.foundation.llm import (
    AssistantMessage,
    Model,
    ModelClientConfig,
    ModelRequestConfig,
    UsageMetadata,
    UserMessage,
)
from openjiuwen.core.kv_cache import KVCacheAffinityConfig
from openjiuwen.core.foundation.tool import McpServerConfig, Tool, ToolCard, ToolExposure
from openjiuwen.core.foundation.tool.schema import ToolInfo
from openjiuwen.core.runner import Runner
from openjiuwen.core.runner.resources_manager.base import Ok
from openjiuwen.core.session.agent import Session
from openjiuwen.core.session.interaction.interactive_input import InteractiveInput
from openjiuwen.core.session.stream.base import OutputSchema, StreamMode
from openjiuwen.core.single_agent.agents.react_agent import ReActAgentConfig
from openjiuwen.core.single_agent.prompts.builder import PromptSection
from openjiuwen.core.single_agent.rail.base import (
    AgentCallbackContext,
    AgentCallbackEvent,
    AgentRail,
    InvokeInputs,
)
from openjiuwen.core.single_agent.schema.agent_card import AgentCard
from openjiuwen.core.sys_operation import cwd
from openjiuwen.agent_evolving.trajectory.processor import TrajectorySpanProcessor
from openjiuwen.harness import Workspace, create_deep_agent
from openjiuwen.harness.deep_agent import DeepAgent, _DEFAULT_DIRECT_TOOL_NAMES
from openjiuwen.harness.observability.rail import AgentObservabilityRail
from openjiuwen.harness.rails._multimodal import should_enable_read_image_multimodal
from openjiuwen.harness.rails.sys_operation_rail import SysOperationRail
from openjiuwen.harness.schema.config import (
    DeepAgentConfig,
    SubAgentConfig,
    VisionModelConfig,
)
from openjiuwen.harness.schema.interaction import RoundWorkItem
from openjiuwen.harness.subagents import (
    build_code_agent_config,
    build_research_agent_config,
    create_code_agent,
)
from openjiuwen.harness.subagents.code_agent import (
    CODE_AGENT_FACTORY_NAME,
    DEFAULT_CODE_AGENT_SYSTEM_PROMPT,
)
from openjiuwen.harness.subagents.browser_agent import build_browser_agent_config
from openjiuwen.harness.subagents.research_agent import (
    DEFAULT_RESEARCH_AGENT_SYSTEM_PROMPT,
    RESEARCH_AGENT_FACTORY_NAME,
)
from openjiuwen.harness.task_loop.loop_coordinator import LoopCoordinator
from openjiuwen.harness.task_loop.task_loop_event_executor import DEEP_TASK_TYPE
from openjiuwen.harness.task_loop.task_loop_event_handler import TaskLoopEventHandler
from openjiuwen.harness.tools import WebFreeSearchTool
from openjiuwen.harness.tools.subagent.session_tools import SessionToolkit


def _create_dummy_model() -> Model:
    """Create a dummy Model instance for testing."""
    model_client_config = ModelClientConfig(
        client_provider="OpenAI",
        api_key="test-key",
        api_base="http://test-base",
        verify_ssl=False,
    )
    model_config = ModelRequestConfig(model="test-model")
    return Model(model_client_config=model_client_config, model_config=model_config)


@pytest.fixture(autouse=True)
def _mock_image_modality_probe(monkeypatch):
    from openjiuwen.harness.image_modality_probe import reset_image_support_cache

    reset_image_support_cache()
    schedule = MagicMock()
    monkeypatch.setattr("openjiuwen.harness.deep_agent.schedule_image_support_probe", schedule)
    yield schedule
    reset_image_support_cache()


class FakeInnerCallbackManager:
    def __init__(self) -> None:
        self.unregister_calls: List[Tuple[AgentRail, Any]] = []

    async def unregister_rail(self, rail: AgentRail, agent: Any) -> None:
        self.unregister_calls.append((rail, agent))


class FakeReactAgent:
    def __init__(self) -> None:
        self.invoke_calls: List[Dict[str, Any]] = []
        self.stream_calls: List[Dict[str, Any]] = []
        self.registered_callbacks: List[Tuple[AgentCallbackEvent, Any, int]] = []
        self.agent_callback_manager = FakeInnerCallbackManager()
        self.config = ReActAgentConfig()
        self.prompt_builder = None
        self.system_prompt_builder = None

    async def register_callback(
        self,
        event: AgentCallbackEvent,
        callback: Any,
        priority: int,
    ) -> None:
        self.registered_callbacks.append((event, callback, priority))

    async def invoke(
        self,
        inputs: Dict[str, Any],
        session: Optional[Any] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        self.invoke_calls.append({"inputs": inputs, "session": session})
        return {
            "output": f"echo:{inputs['query']}",
            "result_type": "answer",
        }

    async def stream(
        self,
        inputs: Dict[str, Any],
        session: Optional[Any] = None,
        stream_modes: Optional[List[StreamMode]] = None,
    ) -> AsyncIterator[Dict[str, Any]]:
        self.stream_calls.append(
            {
                "inputs": inputs,
                "session": session,
                "stream_modes": stream_modes,
            }
        )
        yield {"chunk": 1, "query": inputs["query"]}
        yield {"chunk": 2, "query": inputs["query"]}

    async def write_invoke_result_to_stream(
        self,
        result: Dict[str, Any],
        session: Optional[Any] = None,
    ) -> None:
        from openjiuwen.core.session.stream.base import OutputSchema

        if session is not None:
            await session.write_stream(
                OutputSchema(
                    type="answer",
                    index=0,
                    payload={
                        "output": result.get("output", ""),
                        "result_type": result.get("result_type", ""),
                    },
                )
            )

    def configure(self, config: ReActAgentConfig) -> None:
        self.config = config

    def set_llm(self, model: Model) -> None:
        self._llm = model


class SlowReactAgent(FakeReactAgent):
    """Fake ReActAgent that stays in invoke until cancelled."""

    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()
        self.cancelled = asyncio.Event()

    async def invoke(
        self,
        inputs: Dict[str, Any],
        session: Optional[Any] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        self.invoke_calls.append({"inputs": inputs, "session": session})
        self.started.set()
        try:
            await asyncio.sleep(30.0)
        except asyncio.CancelledError:
            self.cancelled.set()
            raise
        return {
            "output": "late",
            "result_type": "answer",
        }


class CountingRail(AgentRail):
    def __init__(self) -> None:
        super().__init__()
        self.before_invoke_count = 0
        self.after_invoke_count = 0
        self.before_tool_call_count = 0
        self.after_invoke_result: Optional[Dict[str, Any]] = None

    def init(self, agent):
        rail_tool = _build_tool_card("rail_tool")
        agent.ability_manager.add(rail_tool)

    def uninit(self, agent):
        agent.ability_manager.remove("rail_tool")

    async def before_invoke(self, ctx: AgentCallbackContext) -> None:
        _ = ctx
        self.before_invoke_count += 1

    async def after_invoke(self, ctx: AgentCallbackContext) -> None:
        self.after_invoke_count += 1
        self.after_invoke_result = getattr(ctx.inputs, "result", None)

    async def before_tool_call(self, ctx: AgentCallbackContext) -> None:
        _ = ctx
        self.before_tool_call_count += 1


class CapturingRail(AgentRail):
    def __init__(self) -> None:
        super().__init__()
        self.enable_read_image_multimodal: Optional[bool] = None

    def init(self, agent) -> None:
        self.enable_read_image_multimodal = agent.deep_config.enable_read_image_multimodal


def _build_tool_card(name: str) -> ToolCard:
    return ToolCard(name=name, description=f"{name} tool")


class DummyTool(Tool):
    def __init__(self, name: str, tool_id: Optional[str] = None) -> None:
        super().__init__(ToolCard(id=tool_id or name, name=name, description=f"{name} tool"))

    async def invoke(self, inputs: Dict[str, Any], **kwargs: Any) -> Dict[str, Any]:
        _ = kwargs
        return {"inputs": inputs}

    async def stream(self, inputs: Dict[str, Any], **kwargs: Any) -> AsyncIterator[Dict[str, Any]]:
        _ = kwargs
        yield {"inputs": inputs}


@pytest.mark.asyncio
async def test_ensure_initialized_defers_read_image_multimodal_probe(
    _mock_image_modality_probe,
) -> None:
    llm = _create_dummy_model()
    rail = CapturingRail()
    agent = DeepAgent(AgentCard(name="deep", description="test")).configure(
        DeepAgentConfig(
            model=llm,
            enable_task_loop=False,
            auto_create_workspace=False,
        )
    )
    agent.set_react_agent(FakeReactAgent(), initialized=False)
    agent.add_rail(rail)

    await agent.ensure_initialized()

    # The probe never blocks startup: rails see the unresolved value and
    # degrade to metadata-only while the verdict is fetched in the background.
    assert agent.deep_config.enable_read_image_multimodal is None
    assert rail.enable_read_image_multimodal is None
    assert should_enable_read_image_multimodal(agent) is False
    _mock_image_modality_probe.assert_called_once_with(llm)


@pytest.mark.asyncio
async def test_ensure_initialized_uses_cached_read_image_multimodal(
    _mock_image_modality_probe,
) -> None:
    from openjiuwen.harness import image_modality_probe

    llm = _create_dummy_model()
    image_modality_probe._probe_results[image_modality_probe.probe_cache_key(llm)] = True
    rail = CapturingRail()
    agent = DeepAgent(AgentCard(name="deep", description="test")).configure(
        DeepAgentConfig(
            model=llm,
            enable_task_loop=False,
            auto_create_workspace=False,
        )
    )
    agent.set_react_agent(FakeReactAgent(), initialized=False)
    agent.add_rail(rail)

    await agent.ensure_initialized()

    assert agent.deep_config.enable_read_image_multimodal is None
    assert rail.enable_read_image_multimodal is None
    assert should_enable_read_image_multimodal(agent) is True
    _mock_image_modality_probe.assert_not_called()


def test_configure_set_react_agent_and_is_initialized() -> None:
    agent = DeepAgent(AgentCard(name="deep", description="test"))

    configured = agent.configure(DeepAgentConfig(enable_task_loop=False, max_iterations=3))
    assert configured is agent
    assert agent.is_initialized is False

    fake_react = FakeReactAgent()
    set_result = agent.set_react_agent(fake_react, initialized=True)
    assert set_result is agent
    assert agent.is_initialized is True

    assert agent.loop_coordinator is None


def test_progressive_agent_exposes_configured_core_tools_directly() -> None:
    agent = DeepAgent(AgentCard(name="deep", description="test")).configure(
        DeepAgentConfig(progressive_tool_enabled=True, enable_task_loop=False)
    )

    for name in _DEFAULT_DIRECT_TOOL_NAMES:
        card = ToolCard(id=name, name=name, description=f"{name} tool")
        assert agent.ability_manager.add(card).added is True

    deferred = ToolCard(id="ordinary_deferred", name="ordinary_deferred")
    assert agent.ability_manager.add(deferred).added is True

    assert all(
        agent.ability_manager.get(name).exposure is ToolExposure.DIRECT
        for name in _DEFAULT_DIRECT_TOOL_NAMES
    )
    assert agent.ability_manager.get("ordinary_deferred").exposure is ToolExposure.DEFERRED


def test_reconstructed_deep_agents_share_inner_persistence_identity() -> None:
    persistence_id = "stable-deep-agent"
    first = DeepAgent(AgentCard(id=persistence_id, name="deep")).configure(
        DeepAgentConfig(enable_task_loop=False)
    )
    second = DeepAgent(AgentCard(id=persistence_id, name="deep")).configure(
        DeepAgentConfig(enable_task_loop=False)
    )

    assert first.react_agent is not None
    assert second.react_agent is not None
    assert first.react_agent.card.id == persistence_id
    assert second.react_agent.card.id == persistence_id


def test_prompt_attachment_reminder_is_not_in_static_system_prompt() -> None:
    agent = DeepAgent(AgentCard(name="deep", description="test")).configure(
        DeepAgentConfig(
            enable_task_loop=False,
            language="en",
            system_prompt="initial identity",
        )
    )

    assert agent.system_prompt_builder is not None
    initial_prompt = agent._react_agent.config.prompt_template[0]["content"]
    assert "initial identity" in initial_prompt
    assert "<prompt-attachment>" not in initial_prompt

    agent.configure(
        DeepAgentConfig(
            enable_task_loop=False,
            language="en",
            system_prompt="updated identity",
        )
    )

    reloaded_prompt = agent._react_agent.config.prompt_template[0]["content"]
    assert "updated identity" in reloaded_prompt
    assert "<prompt-attachment>" not in reloaded_prompt


def test_base_prompt_sections_are_registered_at_startup_and_hot_reload() -> None:
    def config(task: str) -> DeepAgentConfig:
        return DeepAgentConfig(
            language="en",
            system_prompt_sections=(
                PromptSection("agent_role", {"en": "Role"}, priority=10),
                PromptSection("task_execution_and_verification", {"en": task}, priority=15),
            ),
        )

    agent = DeepAgent(AgentCard(name="flat-prompt")).configure(config("First task"))
    assert set(agent.system_prompt_builder.get_all_sections()) == {"agent_role", "task_execution_and_verification"}
    assert agent.system_prompt_builder.build() == "Role\n\nFirst task"
    assert agent.react_agent.config.prompt_template == [{"role": "system", "content": ""}]

    agent.configure(config("Updated task"))
    assert set(agent.system_prompt_builder.get_all_sections()) == {"agent_role", "task_execution_and_verification"}
    assert agent.system_prompt_builder.build() == "Role\n\nUpdated task"
    assert agent.react_agent.prompt_builder is agent.system_prompt_builder
    assert agent.react_agent.config.prompt_template == [{"role": "system", "content": ""}]


@pytest.mark.parametrize("enabled", [True, False])
def test_stream_update_options_reach_the_inner_react_agent(enabled: bool) -> None:
    agent = DeepAgent(AgentCard(name="deep", description="test")).configure(
        DeepAgentConfig(enable_task_loop=False, stream_model_events=enabled, interrupt_stream_on_steer=enabled)
    )

    assert agent.react_agent.config.stream_model_events is enabled
    assert agent.react_agent.config.interrupt_stream_on_steer is enabled

    # A hot reload with a new model copies them again.
    agent.configure(
        DeepAgentConfig(
            model=_create_dummy_model(),
            enable_task_loop=False,
            stream_model_events=not enabled,
            interrupt_stream_on_steer=not enabled,
        )
    )

    assert agent.react_agent.config.stream_model_events is not enabled
    assert agent.react_agent.config.interrupt_stream_on_steer is not enabled


@pytest.mark.asyncio
async def test_add_rail_lazy_register_on_first_invoke() -> None:
    agent = DeepAgent(AgentCard(name="deep", description="test")).configure(DeepAgentConfig(enable_task_loop=False))
    fake_react = FakeReactAgent()
    agent.set_react_agent(fake_react, initialized=False)

    rail = CountingRail()
    assert agent.add_rail(rail) is agent

    result = await agent.invoke({"query": "hello", "conversation_id": "c1"})

    assert result["output"] == "echo:hello"
    assert rail.before_invoke_count == 1
    assert rail.after_invoke_count == 1
    assert agent.is_initialized is True
    assert {key: value for key, value in fake_react.invoke_calls[0]["inputs"].items()
            if key not in {"_steering_queue", "_turn_state"}} == {
        "query": "hello",
        "conversation_id": "c1",
    }

    bridged_events = [item[0] for item in fake_react.registered_callbacks]
    assert AgentCallbackEvent.BEFORE_TOOL_CALL in bridged_events
    assert AgentCallbackEvent.BEFORE_INVOKE not in bridged_events


@pytest.mark.asyncio
async def test_register_and_unregister_rail() -> None:
    agent = DeepAgent(AgentCard(name="deep", description="test")).configure(DeepAgentConfig(enable_task_loop=False))
    fake_react = FakeReactAgent()
    agent.set_react_agent(fake_react, initialized=True)

    rail = CountingRail()
    await agent.register_rail(rail)
    await agent.invoke("round1")

    assert rail.before_invoke_count == 1
    assert rail.after_invoke_count == 1

    await agent.unregister_rail(rail)
    await agent.invoke("round2")

    assert rail.before_invoke_count == 1
    assert rail.after_invoke_count == 1
    assert len(fake_react.agent_callback_manager.unregister_calls) == 1
    assert fake_react.agent_callback_manager.unregister_calls[0][0] is rail


@pytest.mark.asyncio
async def test_outer_rails_are_isolated_between_same_card_id_agents() -> None:
    card = AgentCard(
        id="shared-deep-agent-card",
        name="deep",
        description="test",
    )
    agents: List[DeepAgent] = []
    rails: List[CountingRail] = []

    for _ in range(3):
        agent = DeepAgent(card).configure(DeepAgentConfig(enable_task_loop=False))
        agent.set_react_agent(FakeReactAgent(), initialized=False)
        rail = CountingRail()
        agent.add_rail(rail)
        await agent._ensure_initialized()
        agents.append(agent)
        rails.append(rail)

    try:
        assert len(
            {agent.agent_callback_manager._get_agent_event(AgentCallbackEvent.BEFORE_INVOKE) for agent in agents}
        ) == len(agents)

        result = await agents[0].invoke({"query": "hello"})

        assert result["output"] == "echo:hello"
        assert [rail.before_invoke_count for rail in rails] == [1, 0, 0]
        assert [rail.after_invoke_count for rail in rails] == [1, 0, 0]
    finally:
        for agent in agents:
            await agent.agent_callback_manager.clear()


def test_find_rails_by_type_returns_matching_rails() -> None:
    """find_rails_by_type locates queued rails by type without exposing internals."""
    agent = DeepAgent(AgentCard(name="deep", description="test")).configure(DeepAgentConfig(enable_task_loop=False))
    counting = CountingRail()
    agent.add_rail(counting)

    assert agent.find_rails_by_type((CountingRail,)) == [counting]
    assert agent.find_rails_by_type((SysOperationRail,)) == []
    assert agent.find_rails_by_type(()) == []


@pytest.mark.asyncio
async def test_invoke_runtime_error_when_not_configured() -> None:
    agent = DeepAgent(AgentCard(name="deep", description="test"))

    with pytest.raises(Exception, match="DeepAgent not configured"):
        await agent.invoke({"query": "hello"})


class _WorkspaceProbe(AgentRail):
    def __init__(self) -> None:
        super().__init__()
        self.observed: list[tuple[str | None, str, str]] = []
        self.team_workspaces: list[str | None] = []

    def init(self, agent: DeepAgent) -> None:
        team = Path(agent.deep_config.workspace.root_path) / "team"
        cwd.set_team_workspace(str(team))

    async def before_invoke(self, ctx: AgentCallbackContext) -> None:
        self.observed.append((cwd.get_workspace(), cwd.get_project_root(), cwd.get_cwd()))
        self.team_workspaces.append(cwd.get_team_workspace())


def _agent_with_workspace(
    root: Path, *, working_dir: Path | None = None, project: Path | None = None,
) -> tuple[DeepAgent, _WorkspaceProbe]:
    probe = _WorkspaceProbe()
    agent = DeepAgent(AgentCard(name=root.name)).configure(
        DeepAgentConfig(
            workspace=Workspace(root_path=root),
            cwd=str(working_dir or root / "work"),
            project_root=str(project or root / "project"),
            auto_create_workspace=False,
            enable_task_loop=False,
            rails=[probe],
        )
    )
    agent.set_react_agent(FakeReactAgent(), initialized=False)
    return agent, probe


@pytest.mark.asyncio
@pytest.mark.parametrize("second_entry", ["invoke", "stream"])
async def test_reused_agent_binds_workspace_in_independent_turn(tmp_path: Path, second_entry: str) -> None:
    root = tmp_path.resolve() / "workspace"
    agent, probe = _agent_with_workspace(root)
    first = {"query": "first", "conversation_id": "workspace-turns"}
    second = {"query": "second", "conversation_id": "workspace-turns"}

    async def follow_up() -> None:
        if second_entry == "stream":
            chunks = [chunk async for chunk in agent.stream(second)]
            assert chunks
        else:
            await agent.invoke(second)

    await asyncio.create_task(agent.invoke(first), context=Context())
    await asyncio.create_task(follow_up(), context=Context())

    expected = (str(root), str(root / "project"), str(root / "work"))
    assert probe.observed == [expected, expected]
    assert probe.team_workspaces == [str(root / "team"), str(root / "team")]


@pytest.mark.asyncio
async def test_reused_agent_preserves_worktree_in_inherited_context(tmp_path: Path) -> None:
    root = tmp_path.resolve() / "workspace"
    agent, probe = _agent_with_workspace(root)
    await agent.ensure_initialized()
    worktree = str(root / "current-worktree")
    cwd.set_cwd(worktree)

    await asyncio.create_task(agent.invoke("continue"))

    assert probe.observed == [(str(root), str(root / "project"), worktree)]


@pytest.mark.asyncio
async def test_reused_agent_observes_own_workspace_after_other_agent(tmp_path: Path) -> None:
    root = tmp_path.resolve() / "first"
    first, probe = _agent_with_workspace(root)
    second, _ = _agent_with_workspace(tmp_path.resolve() / "second")
    await first.ensure_initialized()
    await second.ensure_initialized()

    await first.invoke("resume first")

    assert probe.observed == [(str(root), str(root / "project"), str(root / "work"))]


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["invoke", "stream"])
@pytest.mark.parametrize("case", ["shared", "shell_cd", "other_project", "pinned", "outside", "exited", "reconfigured"])
async def test_nested_agent_worktree(tmp_path: Path, case: str, entry: str) -> None:
    from openjiuwen.harness.tools.worktree.models import WorktreeSession
    from openjiuwen.harness.tools.worktree.session import set_current_session

    root = tmp_path.resolve()
    project = root / "project"
    worktree = (root if case == "outside" else project) / "worktree"
    caller, _ = _agent_with_workspace(root / "caller", working_dir=project, project=project)
    target_project = root / "other" if case == "other_project" else project
    target_cwd = target_project / "pinned" if case == "pinned" else target_project
    target, probe = _agent_with_workspace(root / "target", working_dir=target_cwd, project=target_project)
    await asyncio.create_task(target.ensure_initialized(), context=Context())
    await caller.ensure_initialized()
    session = WorktreeSession(original_cwd=str(project), worktree_path=str(worktree), worktree_name="topic")
    set_current_session(session if case not in {"shell_cd", "exited"} else None)
    if case != "shell_cd":
        cwd.set_original_cwd(str(worktree))
    cwd.set_cwd(str(worktree / "src"))
    if case == "exited":
        cwd.set_cwd(str(project))
        cwd.set_original_cwd(str(project))
    if case == "reconfigured":
        caller.configure(replace(caller.deep_config, rails=[]))
    caller_cwd = cwd.get_cwd()
    caller_start = cwd.get_original_cwd()

    if entry == "invoke":
        await target.invoke("run nested")
    else:
        async for _ in target.stream("stream nested"):
            assert cwd.get_workspace() == str(root / "caller")
            assert cwd.get_cwd() == caller_cwd

    expected_cwd = caller_cwd if case == "shared" else str(target_cwd)
    assert probe.observed == [(str(root / "target"), str(target_project), expected_cwd)]
    assert probe.team_workspaces == [str(root / "target" / "team")]
    assert cwd.get_workspace() == str(root / "caller")
    assert cwd.get_cwd() == caller_cwd
    assert cwd.get_original_cwd() == caller_start


@pytest.mark.asyncio
async def test_reused_agent_respects_explicit_host_workspace(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    agent, probe = _agent_with_workspace(root / "configured")
    await agent.ensure_initialized()
    host_workspace = str(root / "host-workspace")
    host_project = str(root / "host-project")
    host_cwd = str(root / "host-worktree")
    cwd.init_cwd(host_cwd, project_root=host_project, workspace=host_workspace)

    await agent.invoke("use host workspace")

    assert probe.observed == [(host_workspace, host_project, host_cwd)]


@pytest.mark.asyncio
async def test_follow_up_overlays_partial_host_directories_on_configured_defaults(tmp_path: Path) -> None:
    root = tmp_path.resolve() / "configured"
    agent, probe = _agent_with_workspace(root)
    await agent.ensure_initialized()
    host_workspace = str(root / "turn-workspace")

    async def follow_up() -> None:
        cwd.set_workspace(host_workspace)
        await agent.invoke("use turn workspace")

    await asyncio.create_task(follow_up(), context=Context())
    await asyncio.create_task(agent.invoke("use configured workspace"), context=Context())

    assert probe.observed == [
        (host_workspace, str(root / "project"), str(root / "work")),
        (str(root), str(root / "project"), str(root / "work")),
    ]


@pytest.mark.asyncio
async def test_independent_turn_worktree_changes_stay_in_that_turn(tmp_path: Path) -> None:
    root = tmp_path.resolve() / "workspace"
    agent, probe = _agent_with_workspace(root)
    await agent.ensure_initialized()
    worktree = str(root / "active-worktree")

    async def work_in_turn() -> None:
        await agent.invoke("start")
        cwd.set_cwd(worktree)
        await agent.invoke("continue")

    await asyncio.create_task(work_in_turn(), context=Context())
    await asyncio.create_task(agent.invoke("new turn"), context=Context())

    assert [observed_cwd for _, _, observed_cwd in probe.observed] == [
        str(root / "work"), worktree, str(root / "work"),
    ]


@pytest.mark.asyncio
async def test_reused_agent_rebinds_old_context_after_reconfigure(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    agent, probe = _agent_with_workspace(root / "previous")
    await agent.ensure_initialized()
    previous_context = copy_context()
    updated = str(root / "updated")
    agent.configure(replace(
        agent.deep_config,
        workspace=Workspace(root_path=updated),
        cwd=updated,
        project_root=updated,
        rails=[],
    ))
    await agent.ensure_initialized()

    await asyncio.create_task(agent.invoke("new configuration"), context=previous_context)

    assert probe.observed == [(updated, updated, updated)]


@pytest.mark.asyncio
async def test_invoke_invalid_input_type_error() -> None:
    agent = DeepAgent(AgentCard(name="deep", description="test")).configure(DeepAgentConfig(enable_task_loop=False))
    agent.set_react_agent(FakeReactAgent(), initialized=True)

    with pytest.raises(Exception, match="Input must be dict"):
        await agent.invoke(123)


@pytest.mark.asyncio
async def test_invoke_task_loop_requires_session() -> None:
    agent = DeepAgent(AgentCard(name="deep", description="test")).configure(DeepAgentConfig(enable_task_loop=True))
    agent.set_react_agent(FakeReactAgent(), initialized=True)

    with pytest.raises(Exception, match="session is required"):
        await agent.invoke("no_session")


async def _assert_overlap_rejected(agent: DeepAgent, session: Session, stream: bool) -> None:
    with pytest.raises(BaseError, match="already active") as error:
        if stream:
            await asyncio.wait_for(anext(agent.stream("second", session)), timeout=2)
        else:
            await asyncio.wait_for(agent.invoke("second", session), timeout=2)
    assert error.value.status is StatusCode.DEEPAGENT_RUNTIME_ERROR
    assert agent.is_invoke_active


@pytest.mark.asyncio
@pytest.mark.parametrize("same_session", [True, False])
@pytest.mark.parametrize("second_stream", [False, True])
async def test_task_loop_rejects_overlap_without_disturbing_owner(same_session: bool, second_stream: bool) -> None:
    agent = DeepAgent(AgentCard(name="deep", description="test")).configure(DeepAgentConfig(enable_task_loop=True))
    inner = FakeReactAgent()
    agent.set_react_agent(inner, initialized=True)
    session = Session(session_id="owner")
    other = session if same_session else Session(session_id="other")
    started = asyncio.Event()
    release = asyncio.Event()

    async def blocked_invoke(inputs: dict, session: Session, **kwargs: Any) -> dict:
        started.set()
        await release.wait()
        return await FakeReactAgent.invoke(inner, inputs, session)

    with patch.object(inner, "invoke", blocked_invoke):
        first = asyncio.create_task(agent.invoke("first", session))
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            await _assert_overlap_rejected(agent, other, second_stream)
        finally:
            release.set()
            result = await asyncio.wait_for(first, timeout=5)

    assert result["output"] == "echo:first"
    assert not agent.is_invoke_active
    assert (await agent.invoke("retry", other))["output"] == "echo:retry"


@pytest.mark.asyncio
@pytest.mark.parametrize("second_stream", [False, True])
async def test_stream_blocks_overlap_during_initialization_and_releases_on_cancel(second_stream: bool) -> None:
    agent = DeepAgent(AgentCard(name="deep", description="test")).configure(DeepAgentConfig(enable_task_loop=True))
    agent.set_react_agent(FakeReactAgent(), initialized=True)
    session = Session(session_id="stream-owner")
    started = asyncio.Event()

    async def initialize() -> None:
        started.set()
        await asyncio.Event().wait()

    with patch.object(agent, "_ensure_initialized", initialize):
        first = asyncio.create_task(anext(agent.stream("first", session)))
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            await _assert_overlap_rejected(agent, session, second_stream)
        finally:
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first

    assert not agent.is_invoke_active
    assert (await agent.invoke("retry", session))["output"] == "echo:retry"


@pytest.mark.asyncio
@pytest.mark.parametrize("round_first", [True, False])
async def test_interaction_round_and_invoke_reject_overlap(round_first: bool) -> None:
    agent = DeepAgent(AgentCard(name="deep", description="test")).configure(DeepAgentConfig(enable_task_loop=True))
    agent.set_react_agent(FakeReactAgent(), initialized=True)
    session = Session(session_id="interaction-overlap")
    work = RoundWorkItem.user(request_id="user", inputs={"query": "round"})
    started = asyncio.Event()

    async def initialize() -> None:
        started.set()
        await asyncio.Event().wait()

    with patch.object(agent, "_ensure_initialized", initialize):
        direct = agent.invoke("direct", session)
        interaction = agent.run_one_round(work, "task", session)
        owner, contender = (interaction, direct) if round_first else (direct, interaction)
        first = asyncio.create_task(owner)
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            with pytest.raises(BaseError, match="already active"):
                await asyncio.wait_for(contender, timeout=2)
            await _assert_overlap_rejected(agent, session, stream=True)
        finally:
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
    assert not agent.is_invoke_active


@pytest.mark.asyncio
@pytest.mark.parametrize("close_mode", ["break", "temporary", "aclose"])
async def test_paused_stream_cleanup_before_reuse(close_mode: str) -> None:
    agent = DeepAgent(AgentCard(name="deep", description="test")).configure(DeepAgentConfig(enable_task_loop=True))
    inner = FakeReactAgent()
    agent.set_react_agent(inner, initialized=True)
    session = Session(session_id="paused")
    closed = asyncio.Event()

    async def produce(inputs: dict, session: Session, **kwargs: Any) -> dict:
        from openjiuwen.core.session.stream.base import OutputSchema

        if inputs["query"] == "first":
            try:
                await session.write_stream(OutputSchema(type="llm_output", index=0, payload={"content": "draft"}))
                await asyncio.Event().wait()
            finally:
                closed.set()
        assert closed.is_set()
        return await FakeReactAgent.invoke(inner, inputs, session)

    with patch.object(inner, "invoke", produce):
        stream = agent.stream("first", session)
        async with asyncio.timeout(5):
            async for chunk in stream:
                assert chunk.type == "llm_output"
                break
            if close_mode == "temporary":
                del stream
            if close_mode == "aclose":
                await _assert_overlap_rejected(agent, session, stream=False)
                await stream.aclose()
                assert not agent.is_invoke_active
            assert (await agent.invoke("retry", Session(session_id="retry")))["output"] == "echo:retry"
            assert closed.is_set()
            if close_mode == "break":
                assert await anext(stream, None) is None
            assert not agent.is_invoke_active


@pytest.mark.asyncio
async def test_single_round_allows_overlap_while_stream_is_paused() -> None:
    agent = DeepAgent(AgentCard(name="deep", description="test")).configure(DeepAgentConfig(enable_task_loop=False))
    agent.set_react_agent(FakeReactAgent(), initialized=True)
    stream = agent.stream("first")
    assert (await anext(stream))["chunk"] == 1
    assert (await agent.invoke("second"))["output"] == "echo:second"
    assert agent.is_invoke_active
    assert (await anext(stream))["chunk"] == 2
    await stream.aclose()
    assert not agent.is_invoke_active


@pytest.mark.asyncio
async def test_invoke_task_loop_delegates_to_event_queue() -> None:
    agent = DeepAgent(AgentCard(name="deep", description="test")).configure(DeepAgentConfig(enable_task_loop=True))
    fake_react = FakeReactAgent()
    agent.set_react_agent(fake_react, initialized=True)

    session = Session(session_id="s1")
    result = await agent.invoke("loop_input", session=session)

    assert result["output"] == "echo:loop_input"
    # _loop_ctx is cleaned up after invoke completes
    assert agent.loop_coordinator is None


@pytest.mark.asyncio
async def test_invoke_starts_new_turn_and_resume_preserves_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = DeepAgent(AgentCard(name="deep", description="test")).configure(
        DeepAgentConfig(enable_task_loop=False)
    )
    fake_react = FakeReactAgent()
    agent.set_react_agent(fake_react, initialized=True)
    session = Session(session_id="invoke-turn")
    starts: list[TurnStartInput] = []
    completes: list[TurnCompleteInput] = []

    async def trigger(event, event_session):
        assert event_session is session
        if event.event_type == TURN_START:
            persisted = agent.load_state(session).turn_state
            assert persisted is not None
            assert event.event_input.turn_id == persisted.turn_id
            assert fake_react.invoke_calls == []
            starts.append(event.event_input)
            return TurnStartOutput(turn_id=event.event_input.turn_id)
        assert event.event_type == TURN_COMPLETE
        completes.append(event.event_input)
        return TurnCompleteOutput(
            text="normalized",
            usage={"total_tokens": len(completes)},
        )

    monkeypatch.setattr(
        Runner,
        "get_extension_bus",
        classmethod(lambda cls: SimpleNamespace(trigger=trigger)),
    )

    first_result = await agent.invoke("new work", session=session)
    started = agent.load_state(session).turn_state
    assert started is not None
    assert started.step_index == 0
    assert fake_react.invoke_calls[0]["inputs"]["_turn_state"] == started
    assert starts == [TurnStartInput(turn_id=started.turn_id, text="new work")]
    assert completes == [
        TurnCompleteInput(
            turn_id=started.turn_id,
            reason="completed",
            answer="echo:new work",
        )
    ]
    assert first_result == {
        "output": "normalized",
        "result_type": "answer",
        "usage": {"total_tokens": 1},
    }

    resume = InteractiveInput()
    resume.update("call-1", {"action": "allow_once"})
    resumed_result = await agent.invoke(resume, session=session)

    assert agent.load_state(session).turn_state == started
    assert fake_react.invoke_calls[1]["inputs"]["_turn_state"] == started
    assert starts == [TurnStartInput(turn_id=started.turn_id, text="new work")]
    assert completes[-1].turn_id == started.turn_id
    assert resumed_result["output"] == "normalized"
    assert resumed_result["usage"] == {"total_tokens": 2}


@pytest.mark.asyncio
async def test_invoke_rejects_turn_start_identity_rewrite(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = DeepAgent(AgentCard(name="deep", description="test")).configure(
        DeepAgentConfig(enable_task_loop=False)
    )
    agent.set_react_agent(FakeReactAgent(), initialized=True)
    session = Session(session_id="invoke-turn-forged")
    bus = SimpleNamespace(
        trigger=AsyncMock(return_value=TurnStartOutput(turn_id="forged"))
    )
    monkeypatch.setattr(
        Runner,
        "get_extension_bus",
        classmethod(lambda cls: bus),
    )

    with pytest.raises(BaseError) as invalid:
        await agent.invoke("new work", session=session)

    persisted = agent.load_state(session).turn_state
    assert invalid.value.status is StatusCode.EVENTS_PAYLOAD_INVALID
    assert persisted is not None
    assert persisted.turn_id != "forged"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("result", "expected_reason"),
    [
        ({"output": "done", "result_type": "answer"}, "completed"),
        ({"output": "stopped", "error": "aborted"}, "aborted"),
        ({"output": "failed", "result_type": "error"}, "error"),
        ({"output": "paused", "result_type": "interrupt"}, None),
    ],
)
async def test_turn_complete_maps_structured_terminal_reason(
    monkeypatch: pytest.MonkeyPatch,
    result: dict[str, Any],
    expected_reason: str | None,
) -> None:
    agent = DeepAgent(AgentCard(name="deep", description="test"))
    session = Session(session_id="turn-complete-reason")
    turn_state = agent._start_turn(session)
    ctx = AgentCallbackContext(
        agent=agent,
        inputs=InvokeInputs(query="work"),
        session=session,
    )
    ctx.extra["_turn_state"] = turn_state
    captured: list[TurnCompleteInput] = []

    async def trigger(event, event_session):
        assert event.event_type == TURN_COMPLETE
        assert event_session is session
        captured.append(event.event_input)
        return TurnCompleteOutput(
            text=event.event_input.answer,
            usage=event.event_input.usage,
        )

    monkeypatch.setattr(
        Runner,
        "get_extension_bus",
        classmethod(lambda cls: SimpleNamespace(trigger=trigger)),
    )

    returned = await agent._trigger_turn_complete(ctx, session, result)

    if expected_reason is None:
        assert captured == []
        assert returned is result
    else:
        assert captured[0].turn_id == turn_state.turn_id
        assert captured[0].reason == expected_reason
        assert returned is not result
        assert returned == result


@pytest.mark.asyncio
async def test_stream_single_round_branch() -> None:
    agent = DeepAgent(AgentCard(name="deep", description="test")).configure(DeepAgentConfig(enable_task_loop=False))
    fake_react = FakeReactAgent()
    agent.set_react_agent(fake_react, initialized=True)

    chunks = [chunk async for chunk in agent.stream("stream_input")]

    assert [chunk["chunk"] for chunk in chunks] == [1, 2]
    assert {key: value for key, value in fake_react.stream_calls[0]["inputs"].items()
            if key not in {"_steering_queue", "_turn_state"}} == {
        "query": "stream_input",
    }


@pytest.mark.asyncio
async def test_stream_starts_new_turn_and_resume_preserves_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = DeepAgent(AgentCard(name="deep", description="test")).configure(
        DeepAgentConfig(enable_task_loop=False)
    )
    fake_react = FakeReactAgent()
    agent.set_react_agent(fake_react, initialized=True)
    session = Session(session_id="stream-turn")
    starts: list[TurnStartInput] = []

    async def trigger(event, event_session):
        persisted = agent.load_state(session).turn_state
        assert event_session is session
        assert persisted is not None
        assert event.event_input.turn_id == persisted.turn_id
        assert fake_react.stream_calls == []
        starts.append(event.event_input)
        return TurnStartOutput(turn_id=event.event_input.turn_id)

    monkeypatch.setattr(
        Runner,
        "get_extension_bus",
        classmethod(lambda cls: SimpleNamespace(trigger=trigger)),
    )

    _ = [chunk async for chunk in agent.stream("new work", session=session)]
    started = agent.load_state(session).turn_state
    assert started is not None
    assert started.step_index == 0
    assert fake_react.stream_calls[0]["inputs"]["_turn_state"] == started
    assert starts == [TurnStartInput(turn_id=started.turn_id, text="new work")]

    resume = InteractiveInput()
    resume.update("call-1", {"action": "allow_once"})
    _ = [chunk async for chunk in agent.stream(resume, session=session)]

    assert agent.load_state(session).turn_state == started
    assert fake_react.stream_calls[1]["inputs"]["_turn_state"] == started
    assert starts == [TurnStartInput(turn_id=started.turn_id, text="new work")]


@pytest.mark.asyncio
async def test_stream_sets_result_before_after_invoke(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class AnswerStreamingReactAgent(FakeReactAgent):
        async def stream(
            self,
            inputs: Dict[str, Any],
            session: Optional[Any] = None,
            stream_modes: Optional[List[StreamMode]] = None,
        ) -> AsyncIterator[OutputSchema]:
            self.stream_calls.append(
                {
                    "inputs": inputs,
                    "session": session,
                    "stream_modes": stream_modes,
                }
            )
            yield OutputSchema(
                type="llm_output",
                index=0,
                payload={"content": "hello ", "result_type": "answer"},
            )
            yield OutputSchema(
                type="llm_output",
                index=1,
                payload={"content": "world", "result_type": "answer"},
            )
            yield OutputSchema(
                type="answer",
                index=0,
                payload={"output": "hello world", "result_type": "answer"},
            )

    agent = DeepAgent(AgentCard(name="deep", description="test")).configure(DeepAgentConfig(enable_task_loop=False))
    rail = CountingRail()
    agent.add_rail(rail)
    agent.set_react_agent(AnswerStreamingReactAgent(), initialized=False)
    session = Session(session_id="stream-complete")
    complete_inputs: list[TurnCompleteInput] = []

    async def trigger(event, event_session):
        assert event_session is session
        if event.event_type == TURN_START:
            return TurnStartOutput(turn_id=event.event_input.turn_id)
        assert event.event_type == TURN_COMPLETE
        complete_inputs.append(event.event_input)
        return TurnCompleteOutput(
            text="normalized stream",
            usage={"total_tokens": 3},
        )

    monkeypatch.setattr(
        Runner,
        "get_extension_bus",
        classmethod(lambda cls: SimpleNamespace(trigger=trigger)),
    )

    chunks = [chunk async for chunk in agent.stream("stream_input", session=session)]

    assert [chunk.type for chunk in chunks] == ["llm_output", "llm_output", "answer"]
    assert complete_inputs[0].reason == "completed"
    assert complete_inputs[0].answer == "hello world"
    assert rail.after_invoke_count == 1
    assert rail.after_invoke_result == {
        "output": "normalized stream",
        "result_type": "answer",
        "usage": {"total_tokens": 3},
    }
    assert chunks[-1].payload == rail.after_invoke_result


@pytest.mark.asyncio
async def test_stream_task_loop_yields_result() -> None:
    await Runner.start()
    try:
        agent = DeepAgent(AgentCard(name="deep", description="test")).configure(DeepAgentConfig(enable_task_loop=True))
        fake_react = FakeReactAgent()
        agent.set_react_agent(fake_react, initialized=True)

        chunks = []
        async for chunk in Runner.run_agent_streaming(agent, {"query": "loop_input"}):
            chunks.append(chunk)

        from openjiuwen.core.session.stream.base import OutputSchema

        assert len(chunks) >= 1
        # Chunks should be OutputSchema instances (token-level streaming)
        assert isinstance(chunks[-1], OutputSchema)
        # Last chunk should be an answer with the round result
        answer_chunks = [c for c in chunks if c.type == "answer"]
        assert len(answer_chunks) >= 1
        assert answer_chunks[0].payload["output"] == "echo:loop_input"
    finally:
        await Runner.stop()


@pytest.mark.asyncio
async def test_follow_up_steer_noop_without_queue() -> None:
    agent = DeepAgent(AgentCard(name="deep", description="test")).configure(DeepAgentConfig(enable_task_loop=False))

    # No event_queue → these are safe no-ops
    await agent.follow_up("continue", task_id="task_1")
    await agent.steer("change strategy")
    assert agent.loop_coordinator is None


@pytest.mark.asyncio
async def test_get_context_usage_prefers_model_usage_metadata() -> None:
    agent = DeepAgent(AgentCard(name="deep", description="test")).configure(
        DeepAgentConfig(
            enable_task_loop=False,
            context_engine_config=ContextEngineConfig(
                context_window_tokens=1000,
            ),
        )
    )

    session = Session(session_id="ctx_usage")
    context = await agent.react_agent.context_engine.create_context(session=session)
    await context.add_messages(
        [
            UserMessage(content="hello"),
                AssistantMessage(
                    content="world",
                    usage_metadata=UsageMetadata(input_tokens=250, total_tokens=250),
                ),
        ]
    )

    usage = agent.get_context_usage(session_id="ctx_usage")

    assert usage["session_id"] == "ctx_usage"
    assert usage["total_tokens"] == 250
    assert usage["context_window_tokens"] == 1000
    assert usage["usage_ratio"] == 0.25
    assert usage["usage_percent"] == 25.0
    assert usage["stats"]["total_tokens"] == 250


def test_resolve_context_window_prefers_selected_model_override() -> None:
    agent = DeepAgent.__new__(DeepAgent)
    agent._react_agent = SimpleNamespace(
        config=SimpleNamespace(
            model_name="selected-model",
            model_config_obj=ModelRequestConfig(
                model="selected-model",
                context_window=131072,
            ),
            context_engine_config=ContextEngineConfig(
                model_context_window_tokens_override=65536,
                model_context_window_tokens={"selected-model": 90000},
            ),
        ),
    )

    assert agent._resolve_context_window_tokens() == 65536


@pytest.mark.asyncio
async def test_get_current_context_returns_messages() -> None:
    agent = DeepAgent(AgentCard(name="deep", description="test")).configure(DeepAgentConfig(enable_task_loop=False))

    session = Session(session_id="ctx_messages")
    context = await agent.react_agent.context_engine.create_context(session=session)
    await context.add_messages(UserMessage(content="current"))

    messages = agent.get_current_context(session_id="ctx_messages")

    assert len(messages) == 1
    assert messages[0].content == "current"


@pytest.mark.asyncio
async def test_create_new_context_engine_returns_session_id_and_keeps_existing_context() -> None:
    agent = DeepAgent(AgentCard(name="deep", description="test")).configure(DeepAgentConfig(enable_task_loop=False))

    old_engine = agent.react_agent.context_engine
    session = Session(session_id="old_ctx")
    await old_engine.create_context(session=session)

    new_session_id = await agent.create_new_context_engine("new_ctx")

    assert new_session_id == "new_ctx"
    assert agent.react_agent.context_engine is old_engine
    assert old_engine.get_context(session_id="old_ctx") is not None
    assert agent.react_agent.context_engine.get_context(session_id="new_ctx") is not None


@pytest.mark.asyncio
async def test_create_new_context_engine_seeds_messages() -> None:
    agent = DeepAgent(AgentCard(name="deep", description="test")).configure(DeepAgentConfig(enable_task_loop=False))

    await agent.create_new_context_engine(
        "seeded_ctx",
        messages=["seed prompt"],
    )
    context = agent.react_agent.context_engine.get_context(session_id="seeded_ctx")

    messages = context.get_messages()
    assert len(messages) == 1
    assert messages[0].role == "system"
    assert messages[0].content == "seed prompt"


@pytest.mark.asyncio
async def test_new_context_engine_accepts_messages() -> None:
    agent = DeepAgent(AgentCard(name="deep", description="test")).configure(DeepAgentConfig(enable_task_loop=False))

    session_id = await agent.new_context_engine(
        session_id="alias_ctx",
        messages=["alias prompt"],
    )

    context = agent.react_agent.context_engine.get_context(session_id="alias_ctx")
    assert session_id == "alias_ctx"
    assert context.get_messages()[0].content == "alias prompt"


@pytest.mark.asyncio
async def test_abort_sets_coordinator_flag() -> None:
    agent = DeepAgent(AgentCard(name="deep", description="test")).configure(DeepAgentConfig(enable_task_loop=True))
    fake_react = FakeReactAgent()
    agent.set_react_agent(fake_react, initialized=True)

    # Manually set up loop state to simulate mid-loop
    coordinator = LoopCoordinator()
    coordinator.reset()
    handler = TaskLoopEventHandler(agent)

    class FakeController:
        """Minimal Controller stub."""

        def __init__(self) -> None:
            self.event_handler = handler
            self.event_queue = None

        async def stop(self) -> None:
            pass

    agent._loop_coordinator = coordinator
    agent._loop_controller = FakeController()
    agent._loop_session = None

    handler.prepare_round()

    await agent.abort()
    assert coordinator.is_aborted is True

    # Future should be resolved with abort error
    fut_result = await handler.wait_completion(timeout=1.0)
    assert fut_result == {"error": "aborted"}


@pytest.mark.asyncio
async def test_create_deep_agent_factory_public_api() -> None:
    rail = CountingRail()
    tool = _build_tool_card("factory_tool")
    subagent = AgentCard(name="subagent_a", description="sub")

    agent = create_deep_agent(
        model=_create_dummy_model(),
        system_prompt="factory prompt",
        tools=[tool],
        subagents=[subagent],
        rails=[rail],
        auto_create_workspace=False,
        enable_task_loop=False,
        max_iterations=4,
    )

    assert isinstance(agent, DeepAgent)
    assert agent.card.name == "deep_agent"
    assert agent.ability_manager.get("factory_tool") is tool

    fake_react = FakeReactAgent()
    agent.set_react_agent(fake_react, initialized=False)
    result = await agent.invoke("factory_call")

    assert result["output"] == "echo:factory_call"
    assert rail.before_invoke_count == 1
    assert rail.after_invoke_count == 1


def test_create_deep_agent_registers_tool_instances() -> None:
    tool = DummyTool("factory_tool_instance")

    try:
        agent = create_deep_agent(
            model=_create_dummy_model(),
            tools=[tool],
            auto_create_workspace=False,
        )

        assert isinstance(agent, DeepAgent)
        assert agent.ability_manager.get(tool.card.name) is tool.card
        assert Runner.resource_mgr.get_tool(tool.card.id) is not None
    finally:
        Runner.resource_mgr.remove_tool(tool.card.id)


@pytest.mark.asyncio
async def test_create_deep_agent_keeps_native_auto_with_complete_vision_tools(
    _mock_image_modality_probe,
) -> None:
    agent = create_deep_agent(
        model=_create_dummy_model(),
        vision_model_config=VisionModelConfig(
            api_key="vision-key",
            base_url="https://vision.example/v1",
            model="vision-model",
        ),
        auto_create_workspace=False,
    )

    try:
        assert agent.ability_manager.get("image_ocr") is not None
        assert agent.ability_manager.get("visual_question_answering") is not None
        assert agent.deep_config.enable_read_image_multimodal is None
        await agent.ensure_initialized()
        _mock_image_modality_probe.assert_called_once_with(agent.deep_config.model)
    finally:
        agent.ability_manager.teardown_tools()


@pytest.mark.asyncio
async def test_create_deep_agent_skips_incomplete_vision_tools(
    _mock_image_modality_probe,
) -> None:
    agent = create_deep_agent(
        model=_create_dummy_model(),
        vision_model_config=VisionModelConfig(),
        auto_create_workspace=False,
    )

    assert agent.ability_manager.get("image_ocr") is None
    assert agent.ability_manager.get("visual_question_answering") is None
    assert agent.deep_config.enable_read_image_multimodal is None

    await agent.ensure_initialized()

    # Still auto: the probe was only scheduled, never waited for.
    assert agent.deep_config.enable_read_image_multimodal is None
    _mock_image_modality_probe.assert_called_once_with(agent.deep_config.model)


def test_create_deep_agent_skips_free_search_when_all_free_engines_disabled(monkeypatch) -> None:
    monkeypatch.setenv("FREE_SEARCH_DDG_ENABLED", "false")
    monkeypatch.setenv("FREE_SEARCH_BING_ENABLED", "false")
    tool = WebFreeSearchTool(language="cn", agent_id="disabled")

    agent = create_deep_agent(
        model=_create_dummy_model(),
        tools=[tool],
        auto_create_workspace=False,
    )

    assert agent.ability_manager.get("free_search") is None
    assert Runner.resource_mgr.get_tool(tool.card.id) is None


def test_deep_agent_hot_reload_removes_and_restores_free_search(monkeypatch) -> None:
    monkeypatch.setenv("FREE_SEARCH_DDG_ENABLED", "true")
    monkeypatch.setenv("FREE_SEARCH_BING_ENABLED", "false")
    tool = WebFreeSearchTool(language="cn", agent_id="hot_reload")

    agent = create_deep_agent(
        model=_create_dummy_model(),
        tools=[tool],
        auto_create_workspace=False,
    )

    try:
        assert agent.ability_manager.get("free_search") is tool.card
        assert Runner.resource_mgr.get_tool(tool.card.id) is not None

        monkeypatch.setenv("FREE_SEARCH_DDG_ENABLED", "false")
        monkeypatch.setenv("FREE_SEARCH_BING_ENABLED", "false")
        agent.configure(DeepAgentConfig(tools=[tool.card]))

        assert agent.ability_manager.get("free_search") is None
        assert Runner.resource_mgr.get_tool(tool.card.id) is None

        monkeypatch.setenv("FREE_SEARCH_DDG_ENABLED", "true")
        agent.configure(DeepAgentConfig(tools=[tool.card], language="cn"))

        assert agent.ability_manager.get("free_search") is tool.card
        assert Runner.resource_mgr.get_tool(tool.card.id) is not None
    finally:
        if Runner.resource_mgr.get_tool(tool.card.id) is not None:
            Runner.resource_mgr.remove_tool(tool.card.id)


def test_create_deep_agent_reuses_same_tool_instance_across_agents() -> None:
    tool = DummyTool("shared_tool_instance", tool_id="shared_tool_instance_id")

    try:
        first_agent = create_deep_agent(
            model=_create_dummy_model(),
            tools=[tool],
            auto_create_workspace=False,
        )
        second_agent = create_deep_agent(
            model=_create_dummy_model(),
            tools=[tool],
            auto_create_workspace=False,
        )

        assert isinstance(first_agent, DeepAgent)
        assert isinstance(second_agent, DeepAgent)
        assert second_agent.ability_manager.get(tool.card.name) is tool.card
    finally:
        Runner.resource_mgr.remove_tool(tool.card.id)


def test_create_deep_agent_qualifies_conflicting_tool_ids_per_agent() -> None:
    # Two distinct (stateful) instances share a bare id; per-agent id
    # qualification at registration keeps them distinct instead of raising.
    first_tool = DummyTool("tool_a", tool_id="shared_tool_id")
    second_tool = DummyTool("tool_b", tool_id="shared_tool_id")

    first_agent = create_deep_agent(
        model=_create_dummy_model(),
        tools=[first_tool],
        auto_create_workspace=False,
    )
    second_agent = create_deep_agent(
        model=_create_dummy_model(),
        tools=[second_tool],
        auto_create_workspace=False,
    )

    try:
        assert first_agent.ability_manager.get("tool_a") is first_tool.card
        assert second_agent.ability_manager.get("tool_b") is second_tool.card
        assert first_tool.card.id != second_tool.card.id
        assert first_tool.card.id.endswith(first_agent.card.id)
        assert second_tool.card.id.endswith(second_agent.card.id)
    finally:
        Runner.resource_mgr.remove_tool(first_tool.card.id)
        Runner.resource_mgr.remove_tool(second_tool.card.id)


@pytest.mark.asyncio
async def test_create_deep_agent_registers_mcps_on_first_invoke() -> None:
    mcp_config = McpServerConfig(
        server_name="test_mcp_server",
        server_id="mcp_server_001",
        server_path="http://127.0.0.1:8930/mcp",
        client_type="streamable-http",
    )
    mcp_tool = ToolInfo(
        name="mcp_lookup",
        description="lookup through mcp",
        parameters={
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        },
    )
    mcp_tool_raw_name = mcp_tool.name

    with (
        patch.object(
            Runner.resource_mgr,
            "add_mcp_server",
            new=AsyncMock(return_value=Ok(mcp_config.server_id)),
        ) as mock_add_mcp_server,
        patch.object(
            Runner.resource_mgr,
            "get_mcp_tool_infos",
            new=AsyncMock(return_value=[mcp_tool]),
        ) as mock_get_mcp_tool_infos,
    ):
        agent = create_deep_agent(
            model=_create_dummy_model(),
            mcps=[mcp_config],
            auto_create_workspace=False,
            enable_task_loop=False,
        )
        fake_react = FakeReactAgent()
        agent.set_react_agent(fake_react, initialized=False)

        assert mock_add_mcp_server.await_count == 0

        result = await agent.invoke("factory_call")

        assert result["output"] == "echo:factory_call"
        mock_add_mcp_server.assert_awaited_once_with(
            mcp_config,
            tag=agent.card.id,
        )
        assert agent.ability_manager.get(mcp_config.server_name) is mcp_config

        tool_infos = await agent.ability_manager.list_tool_info()
        expected_mcp_tool_name = f"mcp_{mcp_config.server_name}_{mcp_tool_raw_name}"
        assert any(tool_info.name == expected_mcp_tool_name for tool_info in tool_infos)
        mcp_tool_card = agent.ability_manager.get(expected_mcp_tool_name)
        assert isinstance(mcp_tool_card, ToolCard)
        assert mcp_tool_card.input_params == mcp_tool.parameters
        mock_get_mcp_tool_infos.assert_awaited()


@pytest.mark.asyncio
async def test_create_deep_agent_reuses_registered_mcps_with_same_config() -> None:
    mcp_config = McpServerConfig(
        server_name="test_mcp_server",
        server_id="mcp_server_001",
        server_path="http://127.0.0.1:8930/mcp",
        client_type="streamable-http",
    )
    mcp_tool = ToolInfo(
        name="mcp_lookup",
        description="lookup through mcp",
        parameters={
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        },
    )
    mcp_tool_id = f"{mcp_config.server_id}.{mcp_config.server_name}.{mcp_tool.name}"

    with (
        patch.object(
            Runner.resource_mgr,
            "get_mcp_server_config",
            return_value=mcp_config,
        ),
        patch.object(
            Runner.resource_mgr,
            "add_mcp_server",
            new=AsyncMock(),
        ) as mock_add_mcp_server,
        patch.object(
            Runner.resource_mgr,
            "get_mcp_tool_ids",
            return_value=[mcp_tool_id],
        ),
        patch.object(
            Runner.resource_mgr,
            "add_resource_tag",
            return_value=Ok(["deep_agent_id"]),
        ) as mock_add_resource_tag,
        patch.object(
            Runner.resource_mgr,
            "get_mcp_tool_infos",
            new=AsyncMock(return_value=[mcp_tool]),
        ),
    ):
        agent = create_deep_agent(
            model=_create_dummy_model(),
            mcps=[mcp_config],
            auto_create_workspace=False,
            enable_task_loop=False,
        )
        fake_react = FakeReactAgent()
        agent.set_react_agent(fake_react, initialized=False)

        result = await agent.invoke("factory_call")

        assert result["output"] == "echo:factory_call"
        mock_add_mcp_server.assert_not_awaited()
        mock_add_resource_tag.assert_has_calls(
            [
                call(mcp_config.server_id, agent.card.id),
                call(mcp_tool_id, agent.card.id),
            ]
        )
        assert agent.ability_manager.get(mcp_config.server_name) is mcp_config


@pytest.mark.asyncio
async def test_create_deep_agent_rejects_conflicting_registered_mcp_config() -> None:
    mcp_config = McpServerConfig(
        server_name="test_mcp_server",
        server_id="mcp_server_001",
        server_path="http://127.0.0.1:8930/mcp",
        client_type="streamable-http",
    )
    conflicting_config = mcp_config.model_copy(update={"server_path": "http://127.0.0.1:8940/mcp"})

    with patch.object(
        Runner.resource_mgr,
        "get_mcp_server_config",
        return_value=conflicting_config,
    ):
        agent = create_deep_agent(
            model=_create_dummy_model(),
            mcps=[mcp_config],
            auto_create_workspace=False,
            enable_task_loop=False,
        )
        agent.set_react_agent(FakeReactAgent(), initialized=False)

        with pytest.raises(Exception, match="different config"):
            await agent.invoke("factory_call")


@pytest.mark.asyncio
async def test_create_deep_agent_allows_registered_mcp_differing_only_in_allowed_tools() -> None:
    """``allowed_tools`` is agent policy, not connection identity.

    The registry stores a stripped config (ToolMgr strips the field), so an
    agent mounting the same server_id with its own allowlist must reuse the
    registered server instead of tripping the config-consistency check, and
    the allowlist must land on this agent's ability manager.
    """
    mcp_config = McpServerConfig(
        server_name="test_mcp_server",
        server_id="mcp_server_001",
        server_path="http://127.0.0.1:8930/mcp",
        client_type="streamable-http",
        allowed_tools=["mcp_lookup"],
    )
    # What ToolMgr hands back via get_mcp_server_config: connection identity only.
    stored_config = mcp_config.model_copy(update={"allowed_tools": None})
    mcp_tool = ToolInfo(
        name="mcp_lookup",
        description="lookup through mcp",
        parameters={
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        },
    )
    mcp_tool_id = f"{mcp_config.server_id}.{mcp_config.server_name}.{mcp_tool.name}"

    with (
        patch.object(
            Runner.resource_mgr,
            "get_mcp_server_config",
            return_value=stored_config,
        ),
        patch.object(
            Runner.resource_mgr,
            "add_mcp_server",
            new=AsyncMock(),
        ) as mock_add_mcp_server,
        patch.object(
            Runner.resource_mgr,
            "get_mcp_tool_ids",
            return_value=[mcp_tool_id],
        ),
        patch.object(
            Runner.resource_mgr,
            "add_resource_tag",
            return_value=Ok(["deep_agent_id"]),
        ),
        patch.object(
            Runner.resource_mgr,
            "get_mcp_tool_infos",
            new=AsyncMock(return_value=[mcp_tool]),
        ),
    ):
        agent = create_deep_agent(
            model=_create_dummy_model(),
            mcps=[mcp_config],
            auto_create_workspace=False,
            enable_task_loop=False,
        )
        agent.set_react_agent(FakeReactAgent(), initialized=False)

        result = await agent.invoke("factory_call")

        assert result["output"] == "echo:factory_call"
        mock_add_mcp_server.assert_not_awaited()
        assert agent.ability_manager.get(mcp_config.server_name) is mcp_config
        assert (
            agent.ability_manager._mcp_tool_allowlists.get(mcp_config.server_id)
            == frozenset({"mcp_lookup"})
        )


def test_create_deep_agent_with_custom_card() -> None:
    custom_card = AgentCard(name="custom_deep", description="custom")
    agent = create_deep_agent(
        model=_create_dummy_model(),
        card=custom_card,
        auto_create_workspace=False,
    )

    assert isinstance(agent, DeepAgent)
    assert agent.card is custom_card


def test_create_deep_agent_auto_add_task_planning_rail() -> None:
    """Test that TaskPlanningRail is auto-added when enable_task_loop=True."""
    agent = create_deep_agent(
        model=_create_dummy_model(),
        auto_create_workspace=False,
        enable_task_planning=True,
    )

    pending_rails = agent._pending_rails
    assert len(pending_rails) > 0

    rail_types = [type(rail).__name__ for rail in pending_rails if rail is not None]
    assert "TaskPlanningRail" in rail_types


def test_resolve_deep_agent_parts_adds_rl_online_rail_from_env(monkeypatch) -> None:
    from openjiuwen.harness.factory import resolve_deep_agent_parts

    monkeypatch.setenv("USE_RL_ONLINE_RAIL", "1")
    monkeypatch.setenv("TRAJECTORY_GATEWAY_URL", "http://127.0.0.1:18080")
    monkeypatch.setenv("RL_ONLINE_TENANT_ID", "test-user")

    parts = resolve_deep_agent_parts(
        model=_create_dummy_model(),
        enable_sys_operation=False,
        trajectory_span_processor=TrajectorySpanProcessor(),
    )

    rail_types = [type(rail).__name__ for rail in parts.rails if rail is not None]
    assert "RLOnlineRail" in rail_types


@pytest.mark.asyncio
@pytest.mark.parametrize("env_value", [None, "", "0", "false", "off", "no"])
async def test_deep_agent_skips_online_rail_import_and_warning_when_disabled(
    monkeypatch,
    env_value: Optional[str],
) -> None:
    """When USE_RL_ONLINE_RAIL is disabled, DeepAgent must not import agent_rl or warn."""
    from openjiuwen.harness import deep_agent as deep_agent_mod

    if env_value is None:
        monkeypatch.delenv("USE_RL_ONLINE_RAIL", raising=False)
    else:
        monkeypatch.setenv("USE_RL_ONLINE_RAIL", env_value)

    for mod_name in list(sys.modules):
        if mod_name == "openjiuwen.agent_evolving.agent_rl.online" or mod_name.startswith(
            "openjiuwen.agent_evolving.agent_rl.online."
        ):
            monkeypatch.delitem(sys.modules, mod_name, raising=False)

    real_import = builtins.__import__
    blocked_attempts: List[str] = []

    def _blocking_import(name, globals_=None, locals_=None, fromlist=(), level=0):
        if name == "openjiuwen.agent_evolving.agent_rl.online" or name.startswith(
            "openjiuwen.agent_evolving.agent_rl.online."
        ):
            blocked_attempts.append(name)
            raise ModuleNotFoundError("No module named 'redis'", name="redis")
        return real_import(name, globals_, locals_, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", _blocking_import)
    deep_warning = MagicMock()
    monkeypatch.setattr(deep_agent_mod.logger, "warning", deep_warning)

    agent = create_deep_agent(
        model=_create_dummy_model(),
        enable_sys_operation=False,
        enable_security_rail=False,
        enable_model_anomaly_detection_rail=False,
        enable_tool_resilience_rail=False,
        enable_read_image_multimodal=False,
        enable_task_loop=False,
        auto_create_workspace=False,
    )
    await agent.ensure_initialized()
    await agent.ensure_initialized()

    assert blocked_attempts == []
    deep_warning.assert_not_called()


def test_deep_agent_warns_when_online_training_enabled_but_factory_unavailable(
    monkeypatch,
) -> None:
    """When USE_RL_ONLINE_RAIL is enabled and optional deps are missing, DeepAgent warns."""
    from openjiuwen.harness import deep_agent as deep_agent_mod

    monkeypatch.setenv("USE_RL_ONLINE_RAIL", "1")
    for mod_name in list(sys.modules):
        if mod_name == "openjiuwen.agent_evolving.agent_rl.online" or mod_name.startswith(
            "openjiuwen.agent_evolving.agent_rl.online."
        ):
            monkeypatch.delitem(sys.modules, mod_name, raising=False)

    real_import = builtins.__import__

    def _blocking_import(name, globals_=None, locals_=None, fromlist=(), level=0):
        if name == "openjiuwen.agent_evolving.agent_rl.online" or name.startswith(
            "openjiuwen.agent_evolving.agent_rl.online."
        ):
            raise ModuleNotFoundError("No module named 'redis'", name="redis")
        return real_import(name, globals_, locals_, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", _blocking_import)
    deep_warning = MagicMock()
    monkeypatch.setattr(deep_agent_mod.logger, "warning", deep_warning)

    agent = DeepAgent(AgentCard(name="deep", description="test"))
    agent.configure(
        DeepAgentConfig(
            enable_task_loop=False,
            enable_read_image_multimodal=False,
            auto_create_workspace=False,
        )
    )

    deep_warning.assert_called_once()
    assert "online training rail factory unavailable" in deep_warning.call_args[0][0]


@pytest.mark.asyncio
async def test_hot_reconfigure_preserves_task_tool_from_subagent_rail() -> None:
    tool = _build_tool_card("factory_tool")
    subagent = SubAgentConfig(
        agent_card=AgentCard(name="browser_agent", description="browser subagent"),
        system_prompt="browser prompt",
        model=_create_dummy_model(),
    )

    agent = create_deep_agent(
        model=_create_dummy_model(),
        tools=[tool],
        subagents=[subagent],
        auto_create_workspace=False,
        enable_task_loop=False,
    )
    fake_react = FakeReactAgent()
    agent.set_react_agent(fake_react, initialized=False)

    await agent.invoke("initialize subagent rail")
    assert agent.ability_manager.get("task_tool") is not None

    agent.configure(
        DeepAgentConfig(
            model=_create_dummy_model(),
            tools=[tool],
            subagents=[subagent],
            rails=[],
            enable_task_loop=False,
            system_prompt="updated prompt",
        )
    )

    assert agent.ability_manager.get("task_tool") is not None


def test_refresh_subagent_tool_descriptions_updates_retained_rails() -> None:
    """Hot reload refreshes dynamic tool names without rebuilding task_tool."""
    agent = DeepAgent(AgentCard(name="refresh_test"))
    rail = MagicMock()
    agent._registered_rails = [rail]

    agent._refresh_subagent_tool_descriptions()

    rail.refresh_available_agents.assert_called_once_with(agent)


def test_create_deep_agent_auto_add_skill_rail(tmp_path) -> None:
    """Test that SkillUseRail is auto-added when skills parameter is provided."""
    skills = ["name", "test_skill", "description", "test"]
    workspace_root = tmp_path / "team_member_workspace"
    agent = create_deep_agent(
        model=_create_dummy_model(),
        skills=skills,
        workspace=Workspace(root_path=str(workspace_root)),
    )

    pending_rails = agent._pending_rails
    assert len(pending_rails) > 0

    non_null_rails = [rail for rail in pending_rails if rail is not None]
    rail_types = [type(rail).__name__ for rail in non_null_rails]
    assert "SkillUseRail" in rail_types

    skill_rail = next(rail for rail in non_null_rails if type(rail).__name__ == "SkillUseRail")
    assert isinstance(skill_rail.skills_dir, list)
    assert Path(skill_rail.skills_dir[0]) == workspace_root / "skills"
    # ``skills`` enables the default SkillUseRail but should not be copied into
    # SkillUseRail.enabled_skills, which would incorrectly filter available skills.
    assert skill_rail.enabled_skills == set()


def test_create_deep_agent_does_not_add_skill_rail_when_skills_empty(tmp_path) -> None:
    workspace_root = tmp_path / "team_member_workspace"
    agent = create_deep_agent(
        model=_create_dummy_model(),
        skills=[],
        workspace=Workspace(root_path=str(workspace_root)),
    )

    non_null_rails = [rail for rail in agent._pending_rails if rail is not None]
    rail_types = [type(rail).__name__ for rail in non_null_rails]
    assert "SkillUseRail" not in rail_types


def test_create_deep_agent_auto_add_skill_rail_when_skill_discovery_enabled(tmp_path) -> None:
    workspace_root = tmp_path / "team_member_workspace"
    agent = create_deep_agent(
        model=_create_dummy_model(),
        skills=[],
        workspace=Workspace(root_path=str(workspace_root)),
        enable_skill_discovery=True,
    )

    non_null_rails = [rail for rail in agent._pending_rails if rail is not None]
    rail_types = [type(rail).__name__ for rail in non_null_rails]
    assert "SkillUseRail" in rail_types

    skill_rail = next(rail for rail in non_null_rails if type(rail).__name__ == "SkillUseRail")
    assert isinstance(skill_rail.skills_dir, list)
    assert Path(skill_rail.skills_dir[0]) == workspace_root / "skills"
    assert skill_rail.enabled_skills == set()


def test_create_deep_agent_no_duplicate_task_planning_rail() -> None:
    """Test that TaskPlanningRail is not duplicated when manually provided."""
    from openjiuwen.harness.rails import TaskPlanningRail

    manual_rail = TaskPlanningRail()
    agent = create_deep_agent(
        model=_create_dummy_model(),
        auto_create_workspace=False,
        enable_task_loop=True,
        rails=[manual_rail],
    )

    pending_rails = agent._pending_rails
    task_planning_count = sum(1 for rail in pending_rails if isinstance(rail, TaskPlanningRail))
    assert task_planning_count == 1, f"Expected 1 TaskPlanningRail, but found {task_planning_count}"


def test_create_deep_agent_no_duplicate_skill_rail() -> None:
    """Test that SkillUseRail is not duplicated when manually provided."""
    from openjiuwen.harness.rails import SkillUseRail

    manual_rail = SkillUseRail(skills_dir="./", skill_mode="all")
    skills = [{"name": "test_skill", "description": "test"}]
    agent = create_deep_agent(
        model=_create_dummy_model(),
        skills=skills,
        rails=[manual_rail],
        auto_create_workspace=False,
    )

    pending_rails = agent._pending_rails
    skill_rail_count = sum(1 for rail in pending_rails if isinstance(rail, SkillUseRail))
    assert skill_rail_count == 1, f"Expected 1 SkillUseRail, but found {skill_rail_count}"


def test_create_deep_agent_subclass_skill_rail_not_duplicated() -> None:
    """Subclass of SkillUseRail should suppress the default SkillUseRail fallback."""
    from openjiuwen.harness.rails import SkillUseRail

    class _CustomSkillRail(SkillUseRail):
        pass

    custom_rail = _CustomSkillRail(skills_dir="./", skill_mode="all")
    skills = ["some_skill"]
    agent = create_deep_agent(
        model=_create_dummy_model(),
        skills=skills,
        rails=[custom_rail],
        auto_create_workspace=False,
    )

    skill_rail_count = sum(1 for r in agent._pending_rails if isinstance(r, SkillUseRail))
    assert skill_rail_count == 1, f"Subclass should suppress default SkillUseRail, but found {skill_rail_count}"


def test_create_deep_agent_subclass_task_planning_rail_not_duplicated() -> None:
    """Subclass of TaskPlanningRail should suppress the default TaskPlanningRail fallback."""
    from openjiuwen.harness.rails import TaskPlanningRail

    class _CustomTaskPlanningRail(TaskPlanningRail):
        pass

    custom_rail = _CustomTaskPlanningRail()
    agent = create_deep_agent(
        model=_create_dummy_model(),
        auto_create_workspace=False,
        enable_task_planning=True,
        rails=[custom_rail],
    )

    task_plan_count = sum(1 for r in agent._pending_rails if isinstance(r, TaskPlanningRail))
    assert task_plan_count == 1, f"Subclass should suppress default TaskPlanningRail, but found {task_plan_count}"


def test_create_code_agent_injects_default_code_tool_and_fs_rail() -> None:
    agent = create_code_agent(model=_create_dummy_model())

    assert isinstance(agent, DeepAgent)
    assert agent.card.name == "code_agent"
    assert any(isinstance(rail, SysOperationRail) for rail in agent._pending_rails)


def test_create_code_agent_accepts_explicit_mcps() -> None:
    mcp_config = McpServerConfig(
        server_name="wrapper_mcp",
        server_id="wrapper_mcp_001",
        server_path="http://127.0.0.1:8930/mcp",
    )

    agent = create_code_agent(
        model=_create_dummy_model(),
        mcps=[mcp_config],
    )

    assert agent.deep_config is not None
    assert agent.deep_config.mcps == [mcp_config]


def test_build_code_agent_config_uses_code_factory() -> None:
    spec = build_code_agent_config(_create_dummy_model(), language="en")

    assert isinstance(spec, SubAgentConfig)
    assert spec.agent_card.name == "code_agent"
    assert spec.system_prompt == DEFAULT_CODE_AGENT_SYSTEM_PROMPT["en"]
    assert spec.factory_name == CODE_AGENT_FACTORY_NAME
    assert spec.tools is None
    assert spec.rails is None


def test_build_research_agent_config_uses_research_factory() -> None:
    spec = build_research_agent_config(_create_dummy_model(), language="en")

    assert isinstance(spec, SubAgentConfig)
    assert spec.agent_card.name == "research_agent"
    assert spec.system_prompt == DEFAULT_RESEARCH_AGENT_SYSTEM_PROMPT["en"]
    assert spec.factory_name == RESEARCH_AGENT_FACTORY_NAME
    assert spec.tools is None
    assert spec.rails is None


def test_create_subagent_inherits_environment_only_for_new_unconfigured_children(tmp_path) -> None:
    shared = DeepAgent(AgentCard(name="shared"))
    parent = create_deep_agent(
        model=_create_dummy_model(), card=AgentCard(name="parent"), workspace=str(tmp_path),
        subagents=[shared, build_code_agent_config(_create_dummy_model(), language="en")],
    )
    resolver = AsyncMock()
    parent.ability_manager.execution_environment_resolver = resolver
    children = [DeepAgent(AgentCard(name="code_agent")) for _ in range(3)]
    own = AsyncMock()
    children[2].ability_manager.execution_environment_resolver = own
    with patch("openjiuwen.harness.subagents.code_agent.create_code_agent", side_effect=children):
        default = parent.create_subagent("code_agent", "default")
        parent.inherit_subagent_execution_environment = True
        inherited = parent.create_subagent("code_agent", "enabled")
        independent = parent.create_subagent("code_agent", "independent")
    assert default.ability_manager.execution_environment_resolver is None
    assert inherited.ability_manager.execution_environment_resolver is resolver
    assert independent.ability_manager.execution_environment_resolver is own
    assert parent.create_subagent("shared", "reuse") is shared
    assert shared.ability_manager.execution_environment_resolver is None


def test_create_subagent_uses_code_agent_factory(tmp_path) -> None:
    workspace_root = tmp_path / "parent_workspace"
    parent = create_deep_agent(
        model=_create_dummy_model(),
        card=AgentCard(name="parent", description="parent"),
        system_prompt="parent prompt",
        workspace=Workspace(root_path=str(workspace_root)),
        subagents=[build_code_agent_config(_create_dummy_model(), language="en")],
    )
    factory_result = object()

    with patch(
        "openjiuwen.harness.subagents.code_agent.create_code_agent",
        return_value=factory_result,
    ) as mock_create_code_agent:
        sub = parent.create_subagent("code_agent", "sub_session_id")

    assert sub is factory_result
    mock_create_code_agent.assert_called_once()
    call_kwargs = mock_create_code_agent.call_args.kwargs
    assert call_kwargs["card"].name == "code_agent"
    assert call_kwargs["tools"] is None
    assert call_kwargs["rails"] is None
    assert Path(call_kwargs["workspace"].root_path).name == "sub_session_id"


def test_create_subagent_forwards_browser_capabilities_to_factory(tmp_path) -> None:
    browser_spec = SubAgentConfig(
        agent_card=AgentCard(name="browser_agent", description="browser"),
        system_prompt="browser prompt",
        factory_name="browser_agent",
    )
    parent = create_deep_agent(
        model=_create_dummy_model(),
        card=AgentCard(name="parent", description="parent"),
        system_prompt="parent prompt",
        workspace=Workspace(root_path=str(tmp_path / "parent_workspace")),
        subagents=[browser_spec],
    )
    parent.deep_config.enable_read_image_multimodal = False
    factory_result = object()

    with patch(
        "openjiuwen.harness.subagents.browser_agent.create_browser_agent",
        return_value=factory_result,
    ) as mock_create_browser_agent:
        subagent = parent.create_subagent(
            "browser_agent",
            "browser_session",
            browser_capabilities=["pdf", "vision"],
        )

    assert subagent is factory_result
    assert mock_create_browser_agent.call_args.kwargs["browser_capabilities"] == ["pdf", "vision"]
    assert mock_create_browser_agent.call_args.kwargs["enable_read_image_multimodal"] is False


def test_create_subagent_forwards_multimodal_support_to_browser_factory(tmp_path) -> None:
    browser_spec = SubAgentConfig(
        agent_card=AgentCard(name="browser_agent", description="browser"),
        system_prompt="browser prompt",
        factory_name="browser_agent",
    )
    parent = create_deep_agent(
        model=_create_dummy_model(),
        card=AgentCard(name="parent", description="parent"),
        system_prompt="parent prompt",
        workspace=Workspace(root_path=str(tmp_path / "parent_workspace")),
        subagents=[browser_spec],
    )
    parent.deep_config.enable_read_image_multimodal = True

    with patch(
        "openjiuwen.harness.subagents.browser_agent.create_browser_agent",
        return_value=object(),
    ) as mock_create_browser_agent:
        parent.create_subagent("browser_agent", "browser_session")

    assert mock_create_browser_agent.call_args.kwargs["enable_read_image_multimodal"] is True


def test_create_subagent_forwards_multimodal_support_to_derived_browser_model(tmp_path) -> None:
    parent_model = _create_dummy_model()
    browser_spec = build_browser_agent_config(
        parent_model,
        language="en",
    )
    parent = create_deep_agent(
        model=parent_model,
        card=AgentCard(name="parent", description="parent"),
        system_prompt="parent prompt",
        workspace=Workspace(root_path=str(tmp_path / "parent_workspace")),
        subagents=[browser_spec],
    )
    parent.deep_config.enable_read_image_multimodal = False

    with patch(
        "openjiuwen.harness.subagents.browser_agent.create_browser_agent",
        return_value=object(),
    ) as mock_create_browser_agent:
        parent.create_subagent("browser_agent", "browser_session")

    assert mock_create_browser_agent.call_args.kwargs["enable_read_image_multimodal"] is False


def test_create_subagent_keeps_auto_probe_for_distinct_browser_model(tmp_path) -> None:
    browser_spec = SubAgentConfig(
        agent_card=AgentCard(name="browser_agent", description="browser"),
        system_prompt="browser prompt",
        factory_name="browser_agent",
        model=_create_dummy_model(),
    )
    parent = create_deep_agent(
        model=_create_dummy_model(),
        card=AgentCard(name="parent", description="parent"),
        system_prompt="parent prompt",
        workspace=Workspace(root_path=str(tmp_path / "parent_workspace")),
        subagents=[browser_spec],
    )
    parent.deep_config.enable_read_image_multimodal = False

    with patch(
        "openjiuwen.harness.subagents.browser_agent.create_browser_agent",
        return_value=object(),
    ) as mock_create_browser_agent:
        parent.create_subagent("browser_agent", "browser_session")

    assert "enable_read_image_multimodal" not in mock_create_browser_agent.call_args.kwargs


def test_create_subagent_passes_configured_runtime_fields(tmp_path) -> None:
    workspace_root = tmp_path / "parent_workspace"
    kv_cache_affinity_config = KVCacheAffinityConfig(
        enable_kv_cache_affinity=True
    )
    subagent_config = SubAgentConfig(
        agent_card=AgentCard(name="reviewer", description="reviewer"),
        system_prompt="Review strictly.",
        factory_name=CODE_AGENT_FACTORY_NAME,
        factory_kwargs={"sandbox": True},
        enable_task_loop=True,
        max_iterations=5,
        enable_plan_mode=True,
        parallel_tool_calls=False,
        restrict_to_work_dir=True,
        prompt_mode="concise",
        language="en",
    )
    parent = create_deep_agent(
        model=_create_dummy_model(),
        card=AgentCard(name="parent", description="parent"),
        system_prompt="parent prompt",
        workspace=Workspace(root_path=str(workspace_root)),
        enable_read_image_multimodal=False,
        kv_cache_affinity_config=kv_cache_affinity_config,
        restrict_to_work_dir=False,
        subagents=[subagent_config],
    )
    factory_result = object()

    with patch(
        "openjiuwen.harness.subagents.code_agent.create_code_agent",
        return_value=factory_result,
    ) as mock_create_code_agent:
        sub = parent.create_subagent("reviewer", "sub_session_id")

    assert sub is factory_result
    call_kwargs = mock_create_code_agent.call_args.kwargs
    assert call_kwargs["enable_task_loop"] is True
    assert call_kwargs["max_iterations"] == 5
    assert call_kwargs["enable_plan_mode"] is True
    assert call_kwargs["parallel_tool_calls"] is False
    assert call_kwargs["restrict_to_work_dir"] is True
    assert call_kwargs["prompt_mode"] == "concise"
    assert call_kwargs["language"] == "en"
    assert call_kwargs["enable_read_image_multimodal"] is False
    assert (
        call_kwargs["kv_cache_affinity_config"]
        is kv_cache_affinity_config
    )
    assert call_kwargs["sandbox"] is True


def test_create_subagent_forks_stateful_observability_rail_per_instance(tmp_path) -> None:
    template_rail = AgentObservabilityRail()
    subagent_config = SubAgentConfig(
        agent_card=AgentCard(name="reviewer", description="reviewer"),
        system_prompt="Review strictly.",
        rails=[template_rail],
    )
    parent = create_deep_agent(
        model=_create_dummy_model(),
        card=AgentCard(name="parent", description="parent"),
        workspace=Workspace(root_path=str(tmp_path / "parent_workspace")),
        subagents=[subagent_config],
    )

    first = parent.create_subagent("reviewer", "sub_session_1")
    second = parent.create_subagent("reviewer", "sub_session_2")
    first_rail = next(
        rail for rail in first.configured_rails()
        if isinstance(rail, AgentObservabilityRail)
    )
    second_rail = next(
        rail for rail in second.configured_rails()
        if isinstance(rail, AgentObservabilityRail)
    )

    assert first_rail is not template_rail
    assert second_rail is not template_rail
    assert first_rail is not second_rail


def test_create_subagent_forks_inherited_skill_use_rail(tmp_path) -> None:
    """GP sub-agents must not share the parent SkillUseRail scan and prompt state."""
    from openjiuwen.harness.rails.skills.skill_use_rail import SkillUseRail

    skills_dir = tmp_path / "skills"
    skills_dir.mkdir()
    template_rail = SkillUseRail(skills_dir=str(skills_dir), include_tools=False)
    parent = create_deep_agent(
        model=_create_dummy_model(),
        card=AgentCard(name="parent", description="parent"),
        workspace=Workspace(root_path=str(tmp_path / "parent_workspace")),
        rails=[template_rail],
        add_general_purpose_agent=True,
    )

    first = parent.create_subagent("general-purpose", "sub_session_1")
    second = parent.create_subagent("general-purpose", "sub_session_2")
    first_rail = next(
        rail for rail in first.configured_rails()
        if isinstance(rail, SkillUseRail)
    )
    second_rail = next(
        rail for rail in second.configured_rails()
        if isinstance(rail, SkillUseRail)
    )
    parent_rail = next(
        rail for rail in parent.configured_rails()
        if isinstance(rail, SkillUseRail)
    )

    assert parent_rail is template_rail
    assert first_rail is not template_rail
    assert second_rail is not template_rail
    assert first_rail is not second_rail
    assert type(first_rail) is SkillUseRail
    assert first_rail.skills_dir == template_rail.skills_dir
    assert first_rail.include_tools is False


def test_create_subagent_can_override_parent_image_multimodal_setting(tmp_path) -> None:
    subagent_config = SubAgentConfig(
        agent_card=AgentCard(name="vision-reviewer", description="reviewer"),
        system_prompt="Inspect images.",
        factory_name=CODE_AGENT_FACTORY_NAME,
        enable_read_image_multimodal=True,
    )
    parent = create_deep_agent(
        model=_create_dummy_model(),
        card=AgentCard(name="parent", description="parent"),
        workspace=Workspace(root_path=str(tmp_path / "parent_workspace")),
        enable_read_image_multimodal=False,
        subagents=[subagent_config],
    )

    with patch(
        "openjiuwen.harness.subagents.code_agent.create_code_agent",
        return_value=object(),
    ) as mock_create_code_agent:
        parent.create_subagent("vision-reviewer", "sub_session_id")

    assert (
        mock_create_code_agent.call_args.kwargs["enable_read_image_multimodal"]
        is True
    )


def test_create_subagent_keeps_parent_work_dir_restriction_when_stricter(tmp_path) -> None:
    workspace_root = tmp_path / "parent_workspace"
    subagent_config = SubAgentConfig(
        agent_card=AgentCard(name="reviewer", description="reviewer"),
        system_prompt="Review strictly.",
        factory_name=CODE_AGENT_FACTORY_NAME,
        restrict_to_work_dir=False,
    )
    parent = create_deep_agent(
        model=_create_dummy_model(),
        card=AgentCard(name="parent", description="parent"),
        system_prompt="parent prompt",
        workspace=Workspace(root_path=str(workspace_root)),
        restrict_to_work_dir=True,
        subagents=[subagent_config],
    )
    factory_result = object()

    with patch(
        "openjiuwen.harness.subagents.code_agent.create_code_agent",
        return_value=factory_result,
    ) as mock_create_code_agent:
        sub = parent.create_subagent("reviewer", "sub_session_id")

    assert sub is factory_result
    assert mock_create_code_agent.call_args.kwargs["restrict_to_work_dir"] is True


def test_create_subagent_uses_research_agent_factory(tmp_path) -> None:
    workspace_root = tmp_path / "parent_workspace"
    parent = create_deep_agent(
        model=_create_dummy_model(),
        card=AgentCard(name="parent", description="parent"),
        system_prompt="parent prompt",
        workspace=Workspace(root_path=str(workspace_root)),
        subagents=[build_research_agent_config(_create_dummy_model(), language="en")],
    )
    factory_result = object()

    with patch(
        "openjiuwen.harness.subagents.research_agent.create_research_agent",
        return_value=factory_result,
    ) as mock_create_research_agent:
        sub = parent.create_subagent("research_agent", "sub_session_id")

    assert sub is factory_result
    mock_create_research_agent.assert_called_once()
    call_kwargs = mock_create_research_agent.call_args.kwargs
    assert call_kwargs["card"].name == "research_agent"
    assert call_kwargs["tools"] is None
    assert call_kwargs["rails"] is None
    assert Path(call_kwargs["workspace"].root_path).name == "sub_session_id"


@pytest.mark.asyncio
async def test_create_deep_agent_with_restrict_to_work_dir_enabled(tmp_path) -> None:
    """Test that restrict_to_work_dir=False results in no sandbox."""
    agent = create_deep_agent(
        model=_create_dummy_model(),
        workspace=Workspace(root_path=str(tmp_path)),
        restrict_to_work_dir=False,
    )

    assert agent.deep_config is not None
    assert agent.deep_config.sys_operation is not None

    sys_op = Runner.resource_mgr.get_sys_operation(f"{agent.card.name}_{agent.card.id}")
    assert sys_op is not None
    assert sys_op._run_config.sandbox_root is None
    assert sys_op._run_config.shell_allowlist is None
    assert sys_op._run_config.restrict_to_sandbox is False


@pytest.mark.asyncio
async def test_stream_cancel_waits_for_cleanup() -> None:
    """Cancelled stream should wait for cleanup before returning."""
    await Runner.start()
    try:
        agent = DeepAgent(AgentCard(name="deep", description="test")).configure(DeepAgentConfig(enable_task_loop=True))
        fake_react = FakeReactAgent()
        agent.set_react_agent(fake_react, initialized=True)

        # Start streaming task
        async def _collect():
            chunks = []
            async for chunk in Runner.run_agent_streaming(agent, {"query": "test"}):
                chunks.append(chunk)
            return chunks

        stream_task = asyncio.create_task(_collect())
        await asyncio.sleep(0.2)  # Let stream start

        # Cancel and wait
        stream_task.cancel()
        try:
            await stream_task
        except asyncio.CancelledError:
            pass

        # Cleanup should be complete
        assert agent._bound_session_id is None
        assert agent._loop_controller is None
    finally:
        await Runner.stop()


@pytest.mark.asyncio
async def test_stream_cancel_cancels_deep_task_when_controller_is_kept_alive() -> None:
    """Client disconnect should stop the current ReAct task without killing session-spawn tasks."""
    await Runner.start()
    try:
        agent = DeepAgent(AgentCard(name="deep", description="test")).configure(DeepAgentConfig(enable_task_loop=True))
        slow_react = SlowReactAgent()
        agent.set_react_agent(slow_react, initialized=True)

        toolkit = SessionToolkit()
        toolkit.upsert_running(
            "spawn-running",
            "sub-session",
            "keep controller alive",
        )
        agent.set_session_toolkit(toolkit)

        async def _collect() -> None:
            async for _chunk in Runner.run_agent_streaming(
                agent,
                {"query": "slow"},
                session="issue959",
            ):
                pass

        stream_task = asyncio.create_task(_collect())
        await asyncio.wait_for(slow_react.started.wait(), timeout=5.0)

        controller = agent.loop_controller
        assert controller is not None
        scheduler = controller.task_scheduler
        assert scheduler is not None

        stream_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(stream_task, timeout=5.0)

        await asyncio.wait_for(slow_react.cancelled.wait(), timeout=5.0)

        running_tasks = getattr(scheduler, "_running_tasks")
        assert running_tasks == {}
        tasks = await scheduler.task_manager.get_task()
        deep_tasks = [task for task in tasks if task.task_type == DEEP_TASK_TYPE]
        assert deep_tasks
        assert all(task.status.value == "canceled" for task in deep_tasks)
        assert toolkit.get("spawn-running").status == "running"
    finally:
        controller = agent.loop_controller if "agent" in locals() else None
        if controller is not None:
            await controller.stop()
        await Runner.stop()


def test_create_subagent_inherits_parent_restrict_to_work_dir(tmp_path) -> None:
    """子代理的 restrict_to_work_dir 不能低于父代理的约束级别。

    当父代理设置了 restrict_to_work_dir=True（默认），即使子代理 SubAgentConfig
    中指定 restrict_to_work_dir=False（如 explore_agent），创建出的子代理也必须
    继承父代理的 restrict_to_sandbox=True，防止通过子代理绕过沙箱限制。
    """
    from openjiuwen.harness.subagents.explore_agent import build_explore_agent_config

    workspace_root = tmp_path / "parent_workspace"
    parent = create_deep_agent(
        model=_create_dummy_model(),
        card=AgentCard(name="parent", description="parent"),
        workspace=Workspace(root_path=str(workspace_root)),
        subagents=[build_explore_agent_config(model=_create_dummy_model())],
        restrict_to_work_dir=True,
    )
    assert parent.deep_config.restrict_to_work_dir is True

    # build_explore_agent_config 没有 factory_name，走 create_deep_agent 分支
    with patch("openjiuwen.harness.factory.create_deep_agent", return_value=object()) as mock_create:
        parent.create_subagent("explore_agent", "sub_session_id")

    mock_create.assert_called_once()
    call_kwargs = mock_create.call_args.kwargs
    # 子代理 spec 的 restrict_to_work_dir=False，但父代理为 True，结果应为 True
    assert call_kwargs["restrict_to_work_dir"] is True


def test_create_subagent_respects_subagent_restrict_when_parent_unrestricted(tmp_path) -> None:
    """父代理不限制时，子代理自身的 restrict_to_work_dir=True 仍然生效。"""
    from openjiuwen.harness.subagents.explore_agent import build_explore_agent_config

    workspace_root = tmp_path / "parent_workspace"
    explore_spec = build_explore_agent_config(model=_create_dummy_model())
    explore_spec.restrict_to_work_dir = True

    parent = create_deep_agent(
        model=_create_dummy_model(),
        card=AgentCard(name="parent", description="parent"),
        workspace=Workspace(root_path=str(workspace_root)),
        subagents=[explore_spec],
        restrict_to_work_dir=False,
    )
    assert parent.deep_config.restrict_to_work_dir is False

    with patch("openjiuwen.harness.factory.create_deep_agent", return_value=object()) as mock_create:
        parent.create_subagent("explore_agent", "sub_session_id")

    call_kwargs = mock_create.call_args.kwargs
    # 子代理自己要求限制，即使父代理不限制，结果也应为 True
    assert call_kwargs["restrict_to_work_dir"] is True


def test_create_subagent_unrestricted_when_both_unrestricted(tmp_path) -> None:
    """父子代理均不限制时，子代理可以无沙箱运行（CLI 宽松场景）。"""
    from openjiuwen.harness.subagents.explore_agent import build_explore_agent_config

    workspace_root = tmp_path / "parent_workspace"
    parent = create_deep_agent(
        model=_create_dummy_model(),
        card=AgentCard(name="parent", description="parent"),
        workspace=Workspace(root_path=str(workspace_root)),
        subagents=[build_explore_agent_config(model=_create_dummy_model())],
        restrict_to_work_dir=False,
    )

    with patch("openjiuwen.harness.factory.create_deep_agent", return_value=object()) as mock_create:
        parent.create_subagent("explore_agent", "sub_session_id")

    call_kwargs = mock_create.call_args.kwargs
    # 父子均不限制，保持 False
    assert call_kwargs["restrict_to_work_dir"] is False


@pytest.mark.asyncio
async def test_create_subagent_writes_relative_files_to_inherited_artifact_root(
    tmp_path: Path,
) -> None:
    """Subagent keeps an isolated workspace but cwd is the parent's artifact_root."""
    from openjiuwen.core.sys_operation.cwd import get_cwd, get_workspace, init_cwd
    from openjiuwen.harness.schema.config import SubAgentConfig

    parent_ws = tmp_path / "parent_ws"
    artifact_root = tmp_path / "projects" / "sess-1"
    parent_ws.mkdir()
    artifact_root.mkdir(parents=True)
    init_cwd(str(artifact_root), workspace=str(artifact_root))

    parent = DeepAgent(AgentCard(name="parent", description="test")).configure(
        DeepAgentConfig(
            model=_create_dummy_model(),
            workspace=Workspace(root_path=str(parent_ws)),
            auto_create_workspace=False,
            enable_task_loop=False,
            add_general_purpose_agent=False,
            subagents=[
                SubAgentConfig(
                    agent_card=AgentCard(name="worker", description="worker"),
                    system_prompt="do work",
                )
            ],
        )
    )
    parent.set_react_agent(FakeReactAgent(), initialized=True)

    sub = parent.create_subagent("worker", "sub_sess")
    assert sub._inherited_artifact_root == str(artifact_root.resolve())

    await sub.ensure_initialized()
    assert Path(get_cwd()).resolve() == artifact_root.resolve()
    assert "sub_agents" in str(Path(get_workspace()).resolve())
    assert Path(get_workspace()).resolve() != artifact_root.resolve()

    # After a sibling has polluted ambient workspace, the next create still
    # inherits cwd (shared artifact root), not the sibling sub_agents path.
    sub2 = parent.create_subagent("worker", "sub_sess_2")
    assert sub2._inherited_artifact_root == str(artifact_root.resolve())
    assert "sub_agents" not in sub2._inherited_artifact_root


def test_cached_subagent_inherits_log_dir_without_clearing_rails(tmp_path: Path) -> None:
    """Reused DeepAgent instances keep registered rails when inheriting a log dir."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    child = DeepAgent(AgentCard(name="worker", description="worker")).configure(
        DeepAgentConfig(
            model=_create_dummy_model(),
            workspace=Workspace(root_path=str(workspace)),
            auto_create_workspace=False,
            enable_task_loop=False,
            add_general_purpose_agent=False,
        )
    )
    rail = MagicMock()
    child._registered_rails = [rail]
    child._initialized = True
    parent = DeepAgent(AgentCard(name="parent", description="parent")).configure(
        DeepAgentConfig(
            model=_create_dummy_model(),
            workspace=Workspace(root_path=str(workspace)),
            auto_create_workspace=False,
            enable_task_loop=False,
            add_general_purpose_agent=False,
            invocation_log_dir=str(tmp_path / "logs"),
            subagents=[child],
        )
    )

    returned = parent.create_subagent("worker", "sub_sess")

    assert returned is child
    assert child._deep_config.invocation_log_dir == str(tmp_path / "logs")
    assert child._registered_rails == [rail]
    assert child._initialized is True


# ---------------------------------------------------------------------------
# Hot-reload model propagation to context processors (compressors)
# ---------------------------------------------------------------------------

def test_hot_reload_model_updates_context_processor_config() -> None:
    """``configure()`` with a new model should propagate to processor configs."""
    from openjiuwen.core.context_engine.processor.compressor.dialogue_compressor import (
        DialogueCompressorConfig,
    )
    from openjiuwen.core.context_engine.processor.compressor.round_level_compressor import (
        RoundLevelCompressorConfig,
    )

    old_model = _create_dummy_model()
    old_model.model_config.model_name = "old-model"
    old_model.model_client_config.api_base = "http://old-endpoint"

    dialogue_cfg = DialogueCompressorConfig(
        trigger_context_ratio=0.8,
        min_target_context_ratio=0.1,
        model=old_model.model_config,
        model_client=old_model.model_client_config,
    )
    round_cfg = RoundLevelCompressorConfig(
        trigger_context_ratio=0.8,
        min_target_context_ratio=0.1,
        keep_recent_messages=4,
        model=old_model.model_config,
        model_client=old_model.model_client_config,
    )

    agent = create_deep_agent(
        model=old_model,
        auto_create_workspace=False,
        enable_task_loop=False,
    )
    fake_react = FakeReactAgent()
    fake_react.config.context_processors = [
        ("DialogueCompressor", dialogue_cfg),
        ("RoundLevelCompressor", round_cfg),
    ]
    agent.set_react_agent(fake_react, initialized=True)

    # Hot-reload to a new model
    new_model = _create_dummy_model()
    new_model.model_config.model_name = "new-model"
    new_model.model_client_config.api_base = "http://new-endpoint"

    agent.configure(DeepAgentConfig(
        model=new_model,
        enable_task_loop=False,
    ))

    # After hot-reload, the processor configs should carry the new model
    processors = agent.react_agent.config.context_processors
    for _key, cfg in processors:
        assert cfg.model is not None
        assert cfg.model.model_name == "new-model"
        assert cfg.model_client is not None
        assert cfg.model_client.api_base == "http://new-endpoint"


@pytest.mark.asyncio
async def test_hot_reload_model_rebinds_cached_builtin_processors() -> None:
    """Built-in compressors cached in the real context pool must drop the old ``Model``."""
    from openjiuwen.core.context_engine.processor.compressor.dialogue_compressor import (
        DialogueCompressor,
        DialogueCompressorConfig,
    )
    from openjiuwen.core.context_engine.processor.compressor.round_level_compressor import (
        RoundLevelCompressor,
        RoundLevelCompressorConfig,
    )

    old_model = _create_dummy_model()
    old_model.model_config.model_name = "old-model"
    old_model.model_client_config.api_base = "http://old-endpoint"

    agent = create_deep_agent(
        model=old_model,
        auto_create_workspace=False,
        enable_task_loop=False,
    )
    react_agent = agent.react_agent
    react_agent.config.context_processors = [
        (
            "DialogueCompressor",
            DialogueCompressorConfig(
                trigger_context_ratio=0.8,
                min_target_context_ratio=0.1,
                model=old_model.model_config,
                model_client=old_model.model_client_config,
            ),
        ),
        (
            "RoundLevelCompressor",
            RoundLevelCompressorConfig(
                trigger_context_ratio=0.8,
                min_target_context_ratio=0.1,
                keep_recent_messages=4,
                model=old_model.model_config,
                model_client=old_model.model_client_config,
            ),
        ),
    ]
    context = await react_agent.context_engine.create_context(
        "ctx",
        processors=react_agent.config.context_processors,
    )
    dialogue, round_level = context._processors
    assert isinstance(dialogue, DialogueCompressor)
    assert isinstance(round_level, RoundLevelCompressor)
    old_dialogue_model = dialogue._model
    assert old_dialogue_model.model_client_config.api_base == "http://old-endpoint"

    new_model = _create_dummy_model()
    new_model.model_config.model_name = "new-model"
    new_model.model_client_config.api_base = "http://new-endpoint"
    agent.configure(DeepAgentConfig(model=new_model, enable_task_loop=False))

    cached = react_agent.context_engine.get_context("ctx", "default_session_id")
    assert cached is context, "configure() must keep the cached context, not rebuild the engine"
    for processor in (dialogue, round_level):
        assert processor._model is new_model
        assert processor._config.model.model_name == "new-model"
        assert processor._config.model_client.api_base == "http://new-endpoint"
    assert old_dialogue_model is not new_model


def test_hot_reload_model_propagates_processor_rebind_errors() -> None:
    """A failed cached-processor rebind must surface instead of leaving the old model silently."""
    agent = create_deep_agent(
        model=_create_dummy_model(),
        auto_create_workspace=False,
        enable_task_loop=False,
    )
    with patch.object(
        agent.react_agent,
        "update_model_context",
        side_effect=RuntimeError("rebind failed"),
    ):
        with pytest.raises(RuntimeError, match="rebind failed"):
            agent.configure(DeepAgentConfig(model=_create_dummy_model(), enable_task_loop=False))


def test_hot_reload_context_processor_models_noop_without_model() -> None:
    """``_hot_reload_context_processor_models`` should be a no-op when model is None."""
    agent = DeepAgent(AgentCard(name="test"))
    agent.set_react_agent(FakeReactAgent(), initialized=True)

    # Should not raise
    agent._hot_reload_context_processor_models(
        DeepAgentConfig(enable_task_loop=False)
    )


def test_hot_reload_context_processor_models_noop_without_react_agent() -> None:
    """``_hot_reload_context_processor_models`` should be a no-op when react_agent is None."""
    agent = DeepAgent(AgentCard(name="test"))
    model = _create_dummy_model()

    # Should not raise
    agent._hot_reload_context_processor_models(
        DeepAgentConfig(model=model, enable_task_loop=False)
    )


def test_hot_reload_model_skips_processors_without_model_fields() -> None:
    """Processors whose configs have ``model=None`` should be skipped (not force-updated)."""
    from openjiuwen.core.context_engine.processor.compressor.dialogue_compressor import (
        DialogueCompressorConfig,
    )

    old_model = _create_dummy_model()
    # Config with model=None — simulates pre-injection state
    dialogue_cfg = DialogueCompressorConfig(
        trigger_context_ratio=0.8,
        min_target_context_ratio=0.1,
        model=None,
        model_client=None,
    )

    agent = create_deep_agent(
        model=old_model,
        auto_create_workspace=False,
        enable_task_loop=False,
    )
    fake_react = FakeReactAgent()
    fake_react.config.context_processors = [
        ("DialogueCompressor", dialogue_cfg),
    ]
    agent.set_react_agent(fake_react, initialized=True)

    new_model = _create_dummy_model()
    new_model.model_config.model_name = "new-model"

    agent.configure(DeepAgentConfig(
        model=new_model,
        enable_task_loop=False,
    ))

    # Processors with model=None should not have been force-updated
    processors = agent.react_agent.config.context_processors
    for _key, cfg in processors:
        # model was None, should still be None after hot-reload
        # (the fix only updates configs that already have a model)
        assert cfg.model is None
        assert cfg.model_client is None


@pytest.mark.asyncio
async def test_first_turn_initializes_configured_workspace_despite_partial_host_seed(tmp_path: Path) -> None:
    root = tmp_path.resolve() / "configured"
    agent, probe = _agent_with_workspace(root)

    async def first_turn() -> None:
        cwd.set_workspace(str(root / "first-turn-only"))
        await agent.invoke("first turn")

    await asyncio.create_task(first_turn(), context=Context())
    await asyncio.create_task(agent.invoke("independent follow-up"), context=Context())

    configured = (str(root), str(root / "project"), str(root / "work"))
    assert probe.observed == [configured, configured]


@pytest.mark.asyncio
async def test_follow_up_with_cwd_only_host_binding_leaves_optional_workspaces_unset(tmp_path: Path) -> None:
    root = tmp_path.resolve() / "configured"
    agent, probe = _agent_with_workspace(root)
    await agent.ensure_initialized()
    host_cwd = str(root / "host-runtime")

    async def follow_up() -> None:
        cwd.init_cwd(host_cwd)
        await agent.invoke("host runtime")

    await asyncio.create_task(follow_up(), context=Context())

    assert probe.observed == [(None, host_cwd, host_cwd)]
    assert probe.team_workspaces == [None]
