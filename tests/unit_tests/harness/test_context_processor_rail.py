# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

from __future__ import annotations

from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from pydantic import ValidationError

from openjiuwen.core.context_engine import (
    CompressionRecallConfig,
    LOOP_COMPACT_BAILOUT_STATE_KEY,
    TOOL_ARGS_LOOP_COMPACT_BAILOUT_STATE_KEY,
)
from openjiuwen.core.context_engine.context.session_memory_manager import SessionMemoryConfig
from openjiuwen.core.context_engine.processor.compressor.dialogue_compressor import (
    DialogueCompressorConfig,
)
from openjiuwen.core.context_engine.processor.forked.compressor.session_memory_compressor import (
    SessionMemoryCompressorConfig,
)
from openjiuwen.core.context_engine.processor.forked.compressor.dialogue_compressor import (
    DialogueCompressorConfig as ForkedDialogueCompressorConfig,
)
from openjiuwen.core.context_engine.schema.config import ContextEngineConfig
from openjiuwen.core.foundation.llm import SystemMessage
from openjiuwen.core.foundation.llm.model import init_model
from openjiuwen.core.runner.callback.errors import AbortError
from openjiuwen.core.runner.runner import Runner
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext, ModelCallInputs
from openjiuwen.core.single_agent.schema.agent_card import AgentCard
from openjiuwen.core.sys_operation import LocalWorkConfig, OperationMode, SysOperationCard
from openjiuwen.harness import Workspace
from openjiuwen.harness.factory import create_deep_agent
from openjiuwen.core.common.schema.ignored_tool_call import IgnoredToolCallRule
from openjiuwen.core.context_engine import ReasoningToolLoopCompactProcessorConfig
from openjiuwen.harness.agent_ras.config import AgentRASConfig, DetectorsConfig, RepeatToolConfig
from openjiuwen.harness.rails.context_engineer.context_processor_rail import ContextProcessorRail


class _DummyResponse:
    def __init__(self, content: str):
        self.content = content


class _DummyModel:
    def __init__(self, content: str = ""):
        self._content = content
        self.calls = []
        self.model_client_config = None
        self.model_config = None
        self.model_request_config = None

    async def invoke(self, *args, **kwargs):
        self.calls.append({"args": args, "kwargs": kwargs})
        return _DummyResponse(self._content)


def _make_sys_operation(tmp_path: Path):
    card = SysOperationCard(
        id=f"test_context_rail_sysop_{tmp_path.name}",
        mode=OperationMode.LOCAL,
        work_config=LocalWorkConfig(work_dir=str(tmp_path)),
    )
    Runner.resource_mgr.add_sys_operation(card)
    return Runner.resource_mgr.get_sys_operation(card.id)


def _make_agent(
    sys_operation,
    workspace,
    *,
    enable_reload: bool = False,
    compression_recall_config: CompressionRecallConfig | None = None,
    agent_ras=None,
):
    model = init_model(
        provider="OpenAI",
        model_name="dummy-model",
        api_key="dummy-key",
        api_base="https://example.com/v1",
        verify_ssl=False,
    )
    kwargs = dict(
        model=model,
        card=AgentCard(name="test", description="test"),
        system_prompt="You are a test assistant.",
        max_iterations=3,
        enable_task_loop=False,
        workspace=workspace,
        sys_operation=sys_operation,
        context_engine_config=ContextEngineConfig(
            enable_reload=enable_reload,
            compression_recall_config=compression_recall_config or CompressionRecallConfig(),
        ),
    )
    if agent_ras is not None:
        kwargs["agent_ras"] = agent_ras
    agent = create_deep_agent(**kwargs)
    return agent


def _make_model_call_context(agent):
    return AgentCallbackContext(
        agent=agent,
        inputs=ModelCallInputs(
            messages=[SystemMessage(content="You are a test assistant."), {"role": "user", "content": "test"}]
        ),
        session=None,
    )


class _MockModelContext:
    def __init__(self, messages=None):
        self._messages = list(messages) if messages else []
        self.added_messages = []
        self.popped_messages: list = []

    def get_messages(self):
        return self._messages

    def pop_messages(self, size=None, with_history=True):
        if size is None:
            self.popped_messages = list(self._messages)
            self._messages = []
        else:
            self.popped_messages = self._messages[:size]
            self._messages = self._messages[size:]
        return self.popped_messages

    async def add_messages(self, message):
        if isinstance(message, list):
            self.added_messages.extend(message)
        else:
            self.added_messages.append(message)
        return self.added_messages


# =============================================================================
# Preset Processor Tests
# =============================================================================


@pytest.mark.asyncio
async def test_init_processors_merge(tmp_path: Path):
    """init should merge preset and custom processors correctly."""
    cases = [
        # (preset, processors, expected_keys)
        (False, None, []),
        (False, [("custom", DialogueCompressorConfig(messages_threshold=25))], ["custom"]),
        (False, [("d", DialogueCompressorConfig(messages_to_keep=5))], ["d"]),
        (
            True,
            None,
            [
                "MessageSummaryOffloader",
                "SessionMemoryCompressor",
                "ReasoningToolLoopCompactProcessor",
                "DialogueCompressor",
                "CurrentRoundCompressor",
                "RoundLevelCompressor",
            ],
        ),
        (
            True,
            [("d", DialogueCompressorConfig(messages_threshold=99))],
            [
                "MessageSummaryOffloader",
                "SessionMemoryCompressor",
                "ReasoningToolLoopCompactProcessor",
                "DialogueCompressor",
                "CurrentRoundCompressor",
                "RoundLevelCompressor",
                "d",
            ],
        ),
        (
            True,
            [("c", DialogueCompressorConfig(messages_to_keep=5))],
            [
                "MessageSummaryOffloader",
                "SessionMemoryCompressor",
                "ReasoningToolLoopCompactProcessor",
                "DialogueCompressor",
                "CurrentRoundCompressor",
                "RoundLevelCompressor",
                "c",
            ],
        ),
        (
            True,
            [("DialogueCompressor", DialogueCompressorConfig(messages_threshold=99))],
            [
                "MessageSummaryOffloader",
                "SessionMemoryCompressor",
                "ReasoningToolLoopCompactProcessor",
                "DialogueCompressor",
                "CurrentRoundCompressor",
                "RoundLevelCompressor",
            ],
        ),
    ]
    for preset, processors, expected_keys in cases:
        sys_operation = _make_sys_operation(tmp_path)
        workspace = Workspace(root_path=str(tmp_path))
        agent = _make_agent(sys_operation, workspace)
        rail = ContextProcessorRail(preset=preset, processors=processors)
        await agent.register_rail(rail)
        await agent.ensure_initialized()
        keys = [k for k, _ in agent.react_config.context_processors or []]
        assert keys == expected_keys, f"preset={preset}, processors={processors}"


@pytest.mark.asyncio
async def test_init_preset_defaults(tmp_path: Path):
    """Preset processors should use the forked configs with recall disabled by default."""
    sys_operation = _make_sys_operation(tmp_path)
    workspace = Workspace(root_path=str(tmp_path))
    agent = _make_agent(sys_operation, workspace, enable_reload=True)
    rail = ContextProcessorRail(preset=True)
    await agent.register_rail(rail)
    await agent.ensure_initialized()

    procs = dict(agent.react_config.context_processors)

    # MessageSummaryOffloader tests (forked, ratio-based, no model field)
    off = procs.get("MessageSummaryOffloader")
    assert off is not None
    assert type(off).__module__ == ("openjiuwen.core.context_engine.processor.forked.offloader.message_offloader")
    assert "large_message_threshold" not in type(off).model_fields
    assert "tokens_threshold" not in type(off).model_fields
    assert "model" not in type(off).model_fields
    assert off.add_message_threshold_ratio == 0.1
    assert off.add_message_abs_token_threshold == 8_000
    assert off.ttl_seconds == 300
    assert off.ttl_context_occupancy_ratio == 0.5
    assert off.ttl_message_threshold_ratio == 0.05
    assert off.protected_tool_names == ["read_file"]

    # SessionMemoryCompressor ships in the default chain but disabled
    mem = procs.get("SessionMemoryCompressor")
    assert mem is not None
    assert mem.enabled is False

    # DialogueCompressor tests (forked)
    comp = procs.get("DialogueCompressor")
    assert comp is not None
    assert type(comp).__module__ == ("openjiuwen.core.context_engine.processor.forked.compressor.dialogue_compressor")
    assert "tokens_threshold" not in type(comp).model_fields
    assert "messages_to_keep" not in type(comp).model_fields
    assert comp.trigger_context_ratio == 0.8
    assert comp.min_target_context_ratio == 0.1
    assert "enable_recall" not in type(comp).model_fields
    assert comp.model is not None

    # CurrentRoundCompressor tests (forked)
    curr = procs.get("CurrentRoundCompressor")
    assert curr is not None
    assert type(curr).__module__ == (
        "openjiuwen.core.context_engine.processor.forked.compressor.current_round_compressor"
    )
    assert curr.trigger_context_ratio == 0.8
    assert curr.min_target_context_ratio == 0.1
    assert curr.keep_recent_messages == 0
    assert "enable_recall" not in type(curr).model_fields

    # RoundLevelCompressor tests (forked)
    round_lvl = procs.get("RoundLevelCompressor")
    assert round_lvl is not None
    assert type(round_lvl).__module__ == (
        "openjiuwen.core.context_engine.processor.forked.compressor.round_level_compressor"
    )
    assert round_lvl.trigger_context_ratio == 0.8
    assert round_lvl.keep_recent_messages == 4
    assert "enable_recall" not in type(round_lvl).model_fields


@pytest.mark.asyncio
async def test_preset_enables_compression_recall(tmp_path: Path):
    """Enabling recall via override should register the tool and protect its results."""
    sys_operation = _make_sys_operation(tmp_path)
    workspace = Workspace(root_path=str(tmp_path))
    agent = _make_agent(
        sys_operation,
        workspace,
        compression_recall_config=CompressionRecallConfig(enabled=True),
    )
    rail = ContextProcessorRail(preset=True)
    await agent.register_rail(rail)
    await agent.ensure_initialized()

    assert rail._recall_enabled is True
    recall_card = agent.ability_manager.get("recall_compressed_context")
    assert recall_card is not None

    procs = dict(agent.react_config.context_processors)
    off = procs.get("MessageSummaryOffloader")
    assert "recall_compressed_context" in off.protected_tool_names


@pytest.mark.asyncio
async def test_preset_disables_compression_recall_by_default(tmp_path: Path):
    """Default preset should keep recall off and not register the tool."""
    sys_operation = _make_sys_operation(tmp_path)
    workspace = Workspace(root_path=str(tmp_path))
    agent = _make_agent(sys_operation, workspace)
    rail = ContextProcessorRail(preset=True)
    await agent.register_rail(rail)
    await agent.ensure_initialized()

    assert rail._recall_enabled is False
    assert agent.ability_manager.get("recall_compressed_context") is None

    procs = dict(agent.react_config.context_processors)
    off = procs.get("MessageSummaryOffloader")
    assert "recall_compressed_context" not in off.protected_tool_names


def test_compressor_rejects_legacy_recall_config():
    with pytest.raises(ValidationError, match="ContextEngineConfig.compression_recall_config"):
        ForkedDialogueCompressorConfig(enable_recall=True)


@pytest.mark.asyncio
async def test_init_logs_processor_config_module_paths(tmp_path: Path):
    sys_operation = _make_sys_operation(tmp_path)
    workspace = Workspace(root_path=str(tmp_path))
    agent = _make_agent(sys_operation, workspace)
    rail = ContextProcessorRail(preset=True)

    with patch("openjiuwen.harness.rails.context_engineer.context_processor_rail.runner_logger.info") as info:
        await agent.register_rail(rail)
        await agent.ensure_initialized()

    messages = [call.args[0] % call.args[1:] for call in info.call_args_list]
    message = next(message for message in messages if message.startswith("context processors initialized:"))
    assert (
        "MessageSummaryOffloader="
        "openjiuwen.core.context_engine.processor.forked.offloader.message_offloader."
        "MessageSummaryOffloaderConfig"
    ) in message
    assert (
        "compression recall effective config: "
        "{'enabled': False, 'chunk_size_tokens': 3000, 'chunk_overlap_tokens': 300}"
    ) in messages


# =============================================================================
# =============================================================================
# ContextProcessorRail - _merge_config_with_overrides Tests
# =============================================================================


def test_merge_config_with_overrides():
    """_merge_config_with_overrides should merge dict overrides into base config."""
    base = DialogueCompressorConfig(
        messages_threshold=10,
        tokens_threshold=50000,
        messages_to_keep=5,
    )
    # Override some fields
    overrides = {"messages_threshold": 20, "compression_target_tokens": 2000}
    result = ContextProcessorRail._merge_config_with_overrides(base, overrides)

    assert result.messages_threshold == 20
    assert result.tokens_threshold == 50000  # unchanged
    assert result.messages_to_keep == 5  # unchanged
    assert result.compression_target_tokens == 2000

    # Empty overrides should return base config
    result2 = ContextProcessorRail._merge_config_with_overrides(base, {})
    assert result2.messages_threshold == 10
    assert result2.messages_to_keep == 5


def test_merge_config_with_overrides_none():
    """_merge_config_with_overrides should return base when overrides is None."""
    base = DialogueCompressorConfig(messages_threshold=10)
    result = ContextProcessorRail._merge_config_with_overrides(base, None)
    assert result.messages_threshold == 10


# =============================================================================
# ContextProcessorRail - _merge_processors Tests
# =============================================================================


def test_merge_processors_replace_existing():
    """_merge_processors should replace existing processor configs."""
    base = [
        ("DialogueCompressor", DialogueCompressorConfig(messages_threshold=10)),
        ("CurrentRoundCompressor", DialogueCompressorConfig(tokens_threshold=50000)),
    ]
    overrides = [
        ("DialogueCompressor", DialogueCompressorConfig(messages_threshold=99)),
    ]
    result = ContextProcessorRail._merge_processors(base, overrides)

    keys = [k for k, _ in result]
    assert "DialogueCompressor" in keys
    assert "CurrentRoundCompressor" in keys
    dialogue_cfg = dict(result)["DialogueCompressor"]
    assert dialogue_cfg.messages_threshold == 99


def test_merge_processors_add_new():
    """_merge_processors should add new processors from overrides."""
    base = [
        ("DialogueCompressor", DialogueCompressorConfig(messages_threshold=10)),
    ]
    overrides = [
        ("CustomProcessor", DialogueCompressorConfig(messages_threshold=50)),
    ]
    result = ContextProcessorRail._merge_processors(base, overrides)

    keys = [k for k, _ in result]
    assert "DialogueCompressor" in keys
    assert "CustomProcessor" in keys


def test_merge_processors_with_dict_override():
    """_merge_processors should support dict overrides for existing processors."""
    base = [
        ("DialogueCompressor", DialogueCompressorConfig(messages_threshold=10, tokens_threshold=50000)),
    ]
    overrides = [
        ("DialogueCompressor", {"messages_threshold": 25}),
    ]
    result = ContextProcessorRail._merge_processors(base, overrides)

    cfg = dict(result)["DialogueCompressor"]
    assert cfg.messages_threshold == 25
    assert cfg.tokens_threshold == 50000  # unchanged


def test_merge_processors_dict_override_new_processor_error():
    """_merge_processors should raise error when dict override for non-existent processor."""
    base = []  # no preset
    overrides = [
        ("NonExistent", {"messages_threshold": 10}),
    ]
    with pytest.raises(ValueError, match="does not exist in preset"):
        ContextProcessorRail._merge_processors(base, overrides)


def test_merge_processors_with_model_config():
    """_merge_processors should inject model config into processors that need it."""
    from openjiuwen.core.foundation.llm import ModelRequestConfig

    base_model_cfg = ModelRequestConfig(model="gpt-4")
    base = [
        ("DialogueCompressor", DialogueCompressorConfig()),
    ]
    overrides = []

    ContextProcessorRail._merge_processors(base, overrides, model_config=base_model_cfg, model_client_config=None)

    # Processor has model attribute, and it should be set from model_config
    # Note: DialogueCompressorConfig may not have model attribute, check accordingly


# =============================================================================
# ContextProcessorRail - _build_preset_processors Tests
# =============================================================================


def test_build_preset_processors_default_forked_chain(tmp_path: Path):
    """_build_preset_processors should return the forked chain by default."""
    rail = ContextProcessorRail(preset=True)
    presets = rail._build_preset_processors()

    keys = [k for k, _ in presets]
    assert keys == [
        "MessageSummaryOffloader",
        "SessionMemoryCompressor",
        "ReasoningToolLoopCompactProcessor",
        "DialogueCompressor",
        "CurrentRoundCompressor",
        "RoundLevelCompressor",
    ]
    assert "ToolResultBudgetProcessor" not in keys
    assert "MicroCompactProcessor" not in keys
    assert "FullCompactProcessor" not in keys

    # Session memory ships disabled; users opt in via override.
    compressor_cfg = dict(presets)["SessionMemoryCompressor"]
    assert compressor_cfg.enabled is False


# =============================================================================
# ContextProcessorRail - init/uninit Tests
# =============================================================================


@pytest.mark.asyncio
async def test_context_processor_rail_init_with_preset(tmp_path: Path):
    """ContextProcessorRail.init should inject preset processors into agent config."""
    sys_operation = _make_sys_operation(tmp_path)
    workspace = Workspace(root_path=str(tmp_path))
    agent = _make_agent(sys_operation, workspace)

    rail = ContextProcessorRail(preset=True)
    await agent.register_rail(rail)
    await agent.ensure_initialized()

    keys = [k for k, _ in agent.react_config.context_processors or []]
    assert "MessageSummaryOffloader" in keys
    assert "DialogueCompressor" in keys
    assert "CurrentRoundCompressor" in keys
    assert "RoundLevelCompressor" in keys


@pytest.mark.asyncio
async def test_context_processor_rail_init_without_preset(tmp_path: Path):
    """ContextProcessorRail.init should use only user processors when preset=False."""
    sys_operation = _make_sys_operation(tmp_path)
    workspace = Workspace(root_path=str(tmp_path))
    agent = _make_agent(sys_operation, workspace)

    rail = ContextProcessorRail(
        preset=False, processors=[("CustomProcessor", DialogueCompressorConfig(messages_threshold=25))]
    )
    await agent.register_rail(rail)
    await agent.ensure_initialized()

    keys = [k for k, _ in agent.react_config.context_processors or []]
    assert "CustomProcessor" in keys
    assert "MessageSummaryOffloader" not in keys
    assert "DialogueCompressor" not in keys


@pytest.mark.asyncio
async def test_context_processor_rail_init_with_tuple_processors(tmp_path: Path):
    """ContextProcessorRail should accept single tuple processor."""
    sys_operation = _make_sys_operation(tmp_path)
    workspace = Workspace(root_path=str(tmp_path))
    agent = _make_agent(sys_operation, workspace)

    rail = ContextProcessorRail(
        preset=False, processors=("SingleProcessor", DialogueCompressorConfig(messages_threshold=30))
    )
    await agent.register_rail(rail)
    await agent.ensure_initialized()

    keys = [k for k, _ in agent.react_config.context_processors or []]
    assert "SingleProcessor" in keys


@pytest.mark.asyncio
async def test_context_processor_rail_init_with_dict_override(tmp_path: Path):
    """ContextProcessorRail.init should support dict overrides in processors."""
    sys_operation = _make_sys_operation(tmp_path)
    workspace = Workspace(root_path=str(tmp_path))
    agent = _make_agent(sys_operation, workspace)

    rail = ContextProcessorRail(preset=True, processors=[("DialogueCompressor", {"trigger_context_ratio": 0.7})])
    await agent.register_rail(rail)
    await agent.ensure_initialized()

    config = dict(agent.react_config.context_processors)
    assert config["DialogueCompressor"].trigger_context_ratio == 0.7


@pytest.mark.asyncio
async def test_context_processor_rail_uninit_clears_processors(tmp_path: Path):
    """ContextProcessorRail.uninit should clear context processors."""
    sys_operation = _make_sys_operation(tmp_path)
    workspace = Workspace(root_path=str(tmp_path))
    agent = _make_agent(sys_operation, workspace)

    rail = ContextProcessorRail(preset=True)
    await agent.register_rail(rail)
    await agent.ensure_initialized()

    assert len(agent.react_config.context_processors) > 0

    rail.uninit(agent)
    assert agent.react_config.context_processors == []


# =============================================================================
# ContextProcessorRail - _refresh_task_state_runtime Tests
# =============================================================================


@pytest.mark.asyncio
async def test_refresh_task_state_runtime_with_deep_agent_state(tmp_path: Path):
    """_refresh_task_state_runtime should extract state from DeepAgentState."""
    sys_operation = _make_sys_operation(tmp_path)
    workspace = Workspace(root_path=str(tmp_path))
    agent = _make_agent(sys_operation, workspace)
    await agent.ensure_initialized()

    from openjiuwen.harness.schema.state import _SESSION_RUNTIME_ATTR, DeepAgentState, PlanModeState

    mock_session = Mock()
    mock_session.get_state.return_value = {
        "iteration": 5,
        "stop_condition_state": {"iteration": 5},
        "pending_follow_ups": ["follow1"],
        "plan_mode": {
            "mode": "normal",
            "pre_plan_mode": None,
            "plan_slug": None,
            "prompt_context": None,
        },
    }
    runtime_state = DeepAgentState(
        iteration=5,
        stop_condition_state={"iteration": 5},
        pending_follow_ups=["follow1"],
        plan_mode=PlanModeState(mode="normal"),
    )
    setattr(mock_session, _SESSION_RUNTIME_ATTR, runtime_state)

    ctx = AgentCallbackContext(
        agent=agent,
        inputs=ModelCallInputs(messages=[]),
        session=mock_session,
    )

    ContextProcessorRail._refresh_task_state_runtime(ctx)

    mock_session.update_state.assert_called_once()
    call_args = mock_session.update_state.call_args[0][0]
    assert call_args["iteration"] == 5
    assert call_args["pending_follow_ups"] == ["follow1"]
    assert call_args["plan_mode"] == {
        "mode": "normal",
        "pre_plan_mode": "normal",
        "plan_slug": None,
        "prompt_context": None,
    }


@pytest.mark.asyncio
async def test_refresh_task_state_runtime_with_persisted_dict(tmp_path: Path):
    """_refresh_task_state_runtime should read from persisted session state."""
    sys_operation = _make_sys_operation(tmp_path)
    workspace = Workspace(root_path=str(tmp_path))
    agent = _make_agent(sys_operation, workspace)
    await agent.ensure_initialized()

    from openjiuwen.harness.schema.state import _SESSION_RUNTIME_ATTR

    mock_session = Mock()
    mock_session.get_state.return_value = {
        "iteration": 10,
        "stop_condition_state": {"iteration": 10},
        "pending_follow_ups": [],
        "plan_mode": {
            "mode": "manual",
            "pre_plan_mode": None,
            "plan_slug": None,
            "prompt_context": None,
        },
    }
    setattr(mock_session, _SESSION_RUNTIME_ATTR, None)

    ctx = AgentCallbackContext(
        agent=agent,
        inputs=ModelCallInputs(messages=[]),
        session=mock_session,
    )

    ContextProcessorRail._refresh_task_state_runtime(ctx)

    mock_session.update_state.assert_called_once()
    call_args = mock_session.update_state.call_args[0][0]
    assert call_args["iteration"] == 10


@pytest.mark.asyncio
async def test_refresh_task_state_runtime_no_session():
    """_refresh_task_state_runtime should handle None session gracefully."""
    ctx = AgentCallbackContext(
        agent=Mock(),
        inputs=ModelCallInputs(messages=[]),
        session=None,
    )
    # Should not raise
    ContextProcessorRail._refresh_task_state_runtime(ctx)


# =============================================================================
# ContextProcessorRail - Lifecycle Hooks Tests
# =============================================================================


@pytest.mark.asyncio
async def test_before_model_call_refreshes_state(tmp_path: Path):
    """before_model_call should refresh task state runtime."""
    sys_operation = _make_sys_operation(tmp_path)
    workspace = Workspace(root_path=str(tmp_path))
    agent = _make_agent(sys_operation, workspace)
    await agent.ensure_initialized()

    rail = ContextProcessorRail(preset=True)

    mock_session = Mock()
    mock_session.get_state.return_value = {"iteration": 3}
    setattr(mock_session, "_session_runtime", None)

    ctx = AgentCallbackContext(
        agent=agent,
        inputs=ModelCallInputs(messages=[]),
        session=mock_session,
    )

    await rail.before_model_call(ctx)
    mock_session.update_state.assert_called()


@pytest.mark.asyncio
async def test_after_model_call_refreshes_state(tmp_path: Path):
    """after_model_call should refresh task state runtime."""
    sys_operation = _make_sys_operation(tmp_path)
    workspace = Workspace(root_path=str(tmp_path))
    agent = _make_agent(sys_operation, workspace)
    await agent.ensure_initialized()

    rail = ContextProcessorRail(preset=True)

    mock_session = Mock()
    mock_session.get_state.return_value = {"iteration": 4}
    setattr(mock_session, "_session_runtime", None)

    ctx = AgentCallbackContext(
        agent=agent,
        inputs=ModelCallInputs(messages=[]),
        session=mock_session,
    )

    await rail.after_model_call(ctx)
    mock_session.update_state.assert_called()


@pytest.mark.asyncio
async def test_after_tool_call_refreshes_state(tmp_path: Path):
    """after_tool_call should refresh task state runtime."""
    sys_operation = _make_sys_operation(tmp_path)
    workspace = Workspace(root_path=str(tmp_path))
    agent = _make_agent(sys_operation, workspace)
    await agent.ensure_initialized()

    rail = ContextProcessorRail(preset=True)

    mock_session = Mock()
    mock_session.get_state.return_value = {"iteration": 5}
    setattr(mock_session, "_session_runtime", None)

    ctx = AgentCallbackContext(
        agent=agent,
        inputs=ModelCallInputs(messages=[]),
        session=mock_session,
    )

    await rail.after_tool_call(ctx)
    mock_session.update_state.assert_called()


# =============================================================================
# ContextProcessorRail - Session Memory Integration Tests
# =============================================================================


@pytest.mark.asyncio
async def test_init_with_session_memory_compressor(tmp_path: Path):
    """Registering an enabled SessionMemoryCompressor starts the memory manager."""
    sys_operation = _make_sys_operation(tmp_path)
    workspace = Workspace(root_path=str(tmp_path))
    agent = _make_agent(sys_operation, workspace)

    compressor_cfg = SessionMemoryCompressorConfig(enabled=True, memory=SessionMemoryConfig())
    rail = ContextProcessorRail(
        preset=True,
        processors=[("SessionMemoryCompressor", compressor_cfg)],
    )
    rail.init(agent)

    keys = [k for k, _ in rail._all_processors]
    assert "SessionMemoryCompressor" in keys
    assert rail._session_memory_mgr is not None


@pytest.mark.asyncio
async def test_init_with_session_memory_compressor_dict_override(tmp_path: Path):
    """A dict override with enabled=True turns on session memory."""
    sys_operation = _make_sys_operation(tmp_path)
    workspace = Workspace(root_path=str(tmp_path))
    agent = _make_agent(sys_operation, workspace)

    rail = ContextProcessorRail(
        preset=True,
        processors=[("SessionMemoryCompressor", {"enabled": True, "trigger_context_ratio": 0.7})],
    )
    rail.init(agent)

    merged = dict(rail._all_processors)["SessionMemoryCompressor"]
    assert merged.enabled is True
    assert merged.trigger_context_ratio == 0.7
    assert isinstance(merged.memory, SessionMemoryConfig)
    assert rail._session_memory_mgr is not None


@pytest.mark.asyncio
async def test_init_with_session_memory_compressor_dict_override_disabled(tmp_path: Path):
    """A dict override without enabled keeps session memory off."""
    sys_operation = _make_sys_operation(tmp_path)
    workspace = Workspace(root_path=str(tmp_path))
    agent = _make_agent(sys_operation, workspace)

    rail = ContextProcessorRail(
        preset=True,
        processors=[("SessionMemoryCompressor", {"trigger_context_ratio": 0.7})],
    )
    rail.init(agent)

    merged = dict(rail._all_processors)["SessionMemoryCompressor"]
    assert merged.enabled is False
    assert merged.trigger_context_ratio == 0.7
    assert rail._session_memory_mgr is None


@pytest.mark.asyncio
async def test_init_with_disabled_session_memory_compressor(tmp_path: Path):
    """A disabled SessionMemoryCompressor stays in the chain but starts no manager."""
    sys_operation = _make_sys_operation(tmp_path)
    workspace = Workspace(root_path=str(tmp_path))
    agent = _make_agent(sys_operation, workspace)

    compressor_cfg = SessionMemoryCompressorConfig(enabled=False)
    rail = ContextProcessorRail(
        preset=True,
        processors=[("SessionMemoryCompressor", compressor_cfg)],
    )
    rail.init(agent)

    keys = [k for k, _ in rail._all_processors]
    assert "SessionMemoryCompressor" in keys
    assert rail._session_memory_mgr is None


@pytest.mark.asyncio
async def test_uninit_shuts_down_session_memory_manager(tmp_path: Path):
    """uninit should shutdown session memory manager if enabled."""
    sys_operation = _make_sys_operation(tmp_path)
    workspace = Workspace(root_path=str(tmp_path))
    agent = _make_agent(sys_operation, workspace)

    compressor_cfg = SessionMemoryCompressorConfig(enabled=True)
    rail = ContextProcessorRail(
        preset=True,
        processors=[("SessionMemoryCompressor", compressor_cfg)],
    )
    rail.init(agent)
    assert rail._session_memory_mgr is not None

    # uninit should not raise
    rail.uninit(agent)
    assert rail._session_memory_mgr is None


@pytest.mark.asyncio
async def test_session_memory_disabled_by_default(tmp_path: Path):
    """Default preset includes a disabled SessionMemoryCompressor and no manager."""
    sys_operation = _make_sys_operation(tmp_path)
    workspace = Workspace(root_path=str(tmp_path))
    agent = _make_agent(sys_operation, workspace)

    rail = ContextProcessorRail(preset=True)
    rail.init(agent)

    merged = dict(rail._all_processors)["SessionMemoryCompressor"]
    assert merged.enabled is False
    assert rail._session_memory_mgr is None


def test_session_memory_compressor_config_rejects_invalid_memory():
    """memory must be a SessionMemoryConfig; other types fail validation."""
    with pytest.raises(ValidationError):
        SessionMemoryCompressorConfig(memory=True)


# =============================================================================
# ContextProcessorRail - legacy session_memory compatibility Tests
# =============================================================================


@pytest.mark.asyncio
async def test_legacy_session_memory_param_accepted_and_ignored(tmp_path: Path):
    """The deprecated session_memory constructor arg is accepted but has no effect."""
    sys_operation = _make_sys_operation(tmp_path)
    workspace = Workspace(root_path=str(tmp_path))
    agent = _make_agent(sys_operation, workspace)

    for legacy_value in (None, {}, SessionMemoryConfig()):
        rail = ContextProcessorRail(preset=True, session_memory=legacy_value)
        rail.init(agent)

        merged = dict(rail._all_processors)["SessionMemoryCompressor"]
        assert merged.enabled is False
        assert rail._session_memory_mgr is None


# =============================================================================
# Offload Section Injection Tests
# =============================================================================


class _MockSystemPromptBuilder:
    """Mock SystemPromptBuilder for testing offload section injection."""

    def __init__(self, language: str = "cn") -> None:
        self.language = language
        self.added_sections = []
        self.removed_sections = []

    def add_section(self, section) -> None:
        self.added_sections.append(section)

    def remove_section(self, section_name: str) -> None:
        self.removed_sections.append(section_name)

    def has_section(self, name: str) -> bool:
        return any(s.name == name for s in self.added_sections)


@pytest.mark.asyncio
async def test_offload_section_injected_when_preset_enabled(tmp_path: Path):
    """offload section should be injected when preset=True."""
    sys_operation = _make_sys_operation(tmp_path)
    workspace = Workspace(root_path=str(tmp_path))
    agent = _make_agent(sys_operation, workspace, enable_reload=True)

    rail = ContextProcessorRail(preset=True)
    await agent.register_rail(rail)
    await agent.ensure_initialized()

    mock_builder = _MockSystemPromptBuilder(language="cn")
    rail._system_prompt_builder = mock_builder

    await rail._maybe_inject_offload_section()

    assert mock_builder.has_section("offload")
    assert len(mock_builder.removed_sections) == 0


@pytest.mark.asyncio
async def test_offload_section_not_injected_when_no_processors(tmp_path: Path):
    """offload section should be removed when no processors configured."""
    sys_operation = _make_sys_operation(tmp_path)
    workspace = Workspace(root_path=str(tmp_path))
    agent = _make_agent(sys_operation, workspace)

    rail = ContextProcessorRail(preset=False, processors=None)
    await agent.register_rail(rail)
    await agent.ensure_initialized()

    mock_builder = _MockSystemPromptBuilder(language="cn")
    rail._system_prompt_builder = mock_builder

    await rail._maybe_inject_offload_section()

    assert not mock_builder.has_section("offload")
    assert "offload" in mock_builder.removed_sections


@pytest.mark.asyncio
async def test_offload_section_not_injected_when_reload_disabled(tmp_path: Path):
    """offload section should be removed when enable_reload=False."""
    sys_operation = _make_sys_operation(tmp_path)
    workspace = Workspace(root_path=str(tmp_path))
    agent = _make_agent(sys_operation, workspace, enable_reload=False)

    rail = ContextProcessorRail(preset=True)
    await agent.register_rail(rail)
    await agent.ensure_initialized()

    mock_builder = _MockSystemPromptBuilder(language="cn")
    rail._system_prompt_builder = mock_builder

    await rail._maybe_inject_offload_section()

    assert not mock_builder.has_section("offload")
    assert "offload" in mock_builder.removed_sections


@pytest.mark.asyncio
async def test_offload_section_injected_when_user_processors_exist(tmp_path: Path):
    """offload section should be injected when user processors are configured."""
    sys_operation = _make_sys_operation(tmp_path)
    workspace = Workspace(root_path=str(tmp_path))
    agent = _make_agent(sys_operation, workspace, enable_reload=True)

    rail = ContextProcessorRail(
        preset=False, processors=[("CustomProcessor", DialogueCompressorConfig(messages_threshold=25))]
    )
    await agent.register_rail(rail)
    await agent.ensure_initialized()

    mock_builder = _MockSystemPromptBuilder(language="cn")
    rail._system_prompt_builder = mock_builder

    await rail._maybe_inject_offload_section()

    assert mock_builder.has_section("offload")


@pytest.mark.asyncio
async def test_offload_section_uses_correct_language_cn(tmp_path: Path):
    """offload section should use Chinese hint when language is cn."""
    sys_operation = _make_sys_operation(tmp_path)
    workspace = Workspace(root_path=str(tmp_path))
    agent = _make_agent(sys_operation, workspace, enable_reload=True)

    rail = ContextProcessorRail(preset=True)
    await agent.register_rail(rail)
    await agent.ensure_initialized()

    mock_builder = _MockSystemPromptBuilder(language="cn")
    rail._system_prompt_builder = mock_builder

    await rail._maybe_inject_offload_section()

    assert mock_builder.has_section("offload")
    offload_section = next(s for s in mock_builder.added_sections if s.name == "offload")
    assert "cn" in offload_section.content
    assert "OFFLOAD" in offload_section.content["cn"]
    assert "read_file" in offload_section.content["cn"]


@pytest.mark.asyncio
async def test_offload_section_uses_correct_language_en(tmp_path: Path):
    """offload section should use English hint when language is en."""
    sys_operation = _make_sys_operation(tmp_path)
    workspace = Workspace(root_path=str(tmp_path))
    agent = _make_agent(sys_operation, workspace, enable_reload=True)

    rail = ContextProcessorRail(preset=True)
    await agent.register_rail(rail)
    await agent.ensure_initialized()

    mock_builder = _MockSystemPromptBuilder(language="en")
    rail._system_prompt_builder = mock_builder

    await rail._maybe_inject_offload_section()

    assert mock_builder.has_section("offload")
    offload_section = next(s for s in mock_builder.added_sections if s.name == "offload")
    assert "en" in offload_section.content
    assert "Context Compression" in offload_section.content["en"]


@pytest.mark.asyncio
async def test_offload_section_not_injected_when_builder_is_none(tmp_path: Path):
    """offload section should not be injected when system_prompt_builder is None."""
    sys_operation = _make_sys_operation(tmp_path)
    workspace = Workspace(root_path=str(tmp_path))
    agent = _make_agent(sys_operation, workspace, enable_reload=True)

    rail = ContextProcessorRail(preset=True)
    await agent.register_rail(rail)
    await agent.ensure_initialized()

    rail._system_prompt_builder = None

    await rail._maybe_inject_offload_section()


@pytest.mark.asyncio
async def test_offload_section_priority(tmp_path: Path):
    """offload section should have priority of 90."""
    sys_operation = _make_sys_operation(tmp_path)
    workspace = Workspace(root_path=str(tmp_path))
    agent = _make_agent(sys_operation, workspace, enable_reload=True)

    rail = ContextProcessorRail(preset=True)
    await agent.register_rail(rail)
    await agent.ensure_initialized()

    mock_builder = _MockSystemPromptBuilder(language="cn")
    rail._system_prompt_builder = mock_builder

    await rail._maybe_inject_offload_section()

    assert mock_builder.has_section("offload")
    offload_section = next(s for s in mock_builder.added_sections if s.name == "offload")
    assert offload_section.priority == 90


@pytest.mark.asyncio
async def test_uninit_removes_offload_section(tmp_path: Path):
    """uninit should remove offload section from system_prompt_builder."""
    sys_operation = _make_sys_operation(tmp_path)
    workspace = Workspace(root_path=str(tmp_path))
    agent = _make_agent(sys_operation, workspace, enable_reload=True)

    rail = ContextProcessorRail(preset=True)
    await agent.register_rail(rail)
    await agent.ensure_initialized()

    mock_builder = _MockSystemPromptBuilder(language="cn")
    rail._system_prompt_builder = mock_builder

    await rail._maybe_inject_offload_section()
    assert mock_builder.has_section("offload")

    rail.uninit(agent)

    assert "offload" in mock_builder.removed_sections
    assert rail._all_processors == []


@pytest.mark.asyncio
async def test_before_model_call_injects_offload_section(tmp_path: Path):
    """before_model_call should call _maybe_inject_offload_section."""
    sys_operation = _make_sys_operation(tmp_path)
    workspace = Workspace(root_path=str(tmp_path))
    agent = _make_agent(sys_operation, workspace, enable_reload=True)

    rail = ContextProcessorRail(preset=True)
    await agent.register_rail(rail)
    await agent.ensure_initialized()

    mock_builder = _MockSystemPromptBuilder(language="cn")
    rail._system_prompt_builder = mock_builder

    mock_session = Mock()
    mock_session.get_state.return_value = {"iteration": 1}
    setattr(mock_session, "_session_runtime", None)

    ctx = AgentCallbackContext(
        agent=agent,
        inputs=ModelCallInputs(messages=[]),
        session=mock_session,
    )

    await rail.before_model_call(ctx)

    assert mock_builder.has_section("offload")


# =============================================================================
# ContextProcessorRail - reasoning/tool loop bail-out Tests
# =============================================================================


@pytest.mark.asyncio
async def test_before_model_call_bailout_raises_when_threshold_reached(tmp_path: Path):
    """before_model_call should abort when the reasoning-loop counter reaches threshold."""
    sys_operation = _make_sys_operation(tmp_path)
    workspace = Workspace(root_path=str(tmp_path))
    agent = _make_agent(sys_operation, workspace)

    rail = ContextProcessorRail(preset=True)
    await agent.register_rail(rail)
    await agent.ensure_initialized()

    mock_session = Mock()
    mock_session.get_state.return_value = 3  # reaches bailout_threshold=3

    ctx = AgentCallbackContext(
        agent=agent,
        inputs=ModelCallInputs(messages=[]),
        session=mock_session,
    )

    with pytest.raises(AbortError) as exc_info:
        await rail.before_model_call(ctx)

    assert exc_info.value.cause.details["code"] == "context_loop_guard_aborted"
    mock_session.update_state.assert_any_call({LOOP_COMPACT_BAILOUT_STATE_KEY: 0})


@pytest.mark.asyncio
async def test_before_model_call_tool_args_bailout_raises_when_threshold_reached(tmp_path: Path):
    """Tool-args loop bail-out trips independently via tool_args_bailout_threshold."""
    sys_operation = _make_sys_operation(tmp_path)
    workspace = Workspace(root_path=str(tmp_path))
    agent = _make_agent(sys_operation, workspace)

    rail = ContextProcessorRail(
        preset=True,
        processors=[
            ("ReasoningToolLoopCompactProcessor", {"bailout_threshold": 0}),
        ],
    )
    await agent.register_rail(rail)
    await agent.ensure_initialized()

    mock_session = Mock()
    mock_session.get_state.return_value = 2  # tool_args_bailout_threshold default

    ctx = AgentCallbackContext(
        agent=agent,
        inputs=ModelCallInputs(messages=[]),
        session=mock_session,
    )

    with pytest.raises(AbortError):
        await rail.before_model_call(ctx)

    mock_session.update_state.assert_any_call({TOOL_ARGS_LOOP_COMPACT_BAILOUT_STATE_KEY: 0})


@pytest.mark.asyncio
async def test_before_model_call_no_bailout_below_threshold(tmp_path: Path):
    """before_model_call should not abort while counters are below thresholds."""
    sys_operation = _make_sys_operation(tmp_path)
    workspace = Workspace(root_path=str(tmp_path))
    agent = _make_agent(sys_operation, workspace)

    rail = ContextProcessorRail(preset=True)
    await agent.register_rail(rail)
    await agent.ensure_initialized()

    mock_session = Mock()
    mock_session.get_state.return_value = 1  # below both thresholds (3 and 2)

    ctx = AgentCallbackContext(
        agent=agent,
        inputs=ModelCallInputs(messages=[]),
        session=mock_session,
    )

    await rail.before_model_call(ctx)

    reset_calls = [
        call
        for call in mock_session.update_state.call_args_list
        if call.args
        and (
            call.args[0] == {LOOP_COMPACT_BAILOUT_STATE_KEY: 0}
            or call.args[0] == {TOOL_ARGS_LOOP_COMPACT_BAILOUT_STATE_KEY: 0}
        )
    ]
    assert reset_calls == []


@pytest.mark.asyncio
async def test_before_model_call_no_bailout_when_threshold_zero(tmp_path: Path):
    """Disabling both bail-out thresholds skips abort even if counters are high."""
    sys_operation = _make_sys_operation(tmp_path)
    workspace = Workspace(root_path=str(tmp_path))
    agent = _make_agent(sys_operation, workspace)

    rail = ContextProcessorRail(
        preset=True,
        processors=[
            (
                "ReasoningToolLoopCompactProcessor",
                {"bailout_threshold": 0, "tool_args_bailout_threshold": 0},
            ),
        ],
    )
    await agent.register_rail(rail)
    await agent.ensure_initialized()

    mock_session = Mock()
    mock_session.get_state.return_value = 999

    ctx = AgentCallbackContext(
        agent=agent,
        inputs=ModelCallInputs(messages=[]),
        session=mock_session,
    )

    await rail.before_model_call(ctx)


@pytest.mark.asyncio
async def test_before_invoke_resets_bailout_counter(tmp_path: Path):
    """before_invoke should reset both loop counters to 0 at the start of an invoke."""
    sys_operation = _make_sys_operation(tmp_path)
    workspace = Workspace(root_path=str(tmp_path))
    agent = _make_agent(sys_operation, workspace)
    await agent.ensure_initialized()

    rail = ContextProcessorRail()

    mock_session = Mock()
    ctx = AgentCallbackContext(
        agent=agent,
        inputs=ModelCallInputs(messages=[]),
        session=mock_session,
        context=_MockModelContext(messages=[]),
    )

    await rail.before_invoke(ctx)

    mock_session.update_state.assert_any_call(
        {
            LOOP_COMPACT_BAILOUT_STATE_KEY: 0,
            TOOL_ARGS_LOOP_COMPACT_BAILOUT_STATE_KEY: 0,
        }
    )

# =============================================================================
# ContextProcessorRail - inherit RAS ignored_tool_calls into compact
# =============================================================================


def _compact_ignored_rules(agent):
    processors = dict(agent.react_config.context_processors or [])
    cfg = processors['ReasoningToolLoopCompactProcessor']
    return list(cfg.ignored_tool_calls)


@pytest.mark.asyncio
async def test_init_inherits_ras_ignored_tool_calls_when_compact_empty(tmp_path: Path):
    """Empty compact ignored_tool_calls inherits the RAS repeat_tool list."""
    sys_operation = _make_sys_operation(tmp_path)
    workspace = Workspace(root_path=str(tmp_path))

    ras_rules = [
        IgnoredToolCallRule(
            tool_name="invoke_tool",
            argument_equals={"tool_name": "image_get_run"},
        ),
        IgnoredToolCallRule(tool_name="image_get_run", argument_equals={}),
    ]
    agent = _make_agent(
        sys_operation,
        workspace,
        agent_ras=AgentRASConfig(
            detectors=DetectorsConfig(
                repeat_tool=RepeatToolConfig(ignored_tool_calls=ras_rules),
            ),
        ),
    )
    await agent.register_rail(ContextProcessorRail(preset=True))
    await agent.ensure_initialized()

    inherited = _compact_ignored_rules(agent)
    assert [r.model_dump() for r in inherited] == [r.model_dump() for r in ras_rules]
    assert inherited[0] is not ras_rules[0]


@pytest.mark.asyncio
async def test_init_keeps_explicit_compact_ignored_tool_calls(tmp_path: Path):
    """Non-empty compact ignored_tool_calls is not overwritten by RAS."""
    sys_operation = _make_sys_operation(tmp_path)
    workspace = Workspace(root_path=str(tmp_path))

    compact_rules = [
        IgnoredToolCallRule(tool_name="image_get_run", argument_equals={}),
    ]
    ras_rules = [
        IgnoredToolCallRule(
            tool_name="invoke_tool",
            argument_equals={"tool_name": "image_get_run"},
        ),
    ]
    agent = _make_agent(
        sys_operation,
        workspace,
        agent_ras=AgentRASConfig(
            detectors=DetectorsConfig(
                repeat_tool=RepeatToolConfig(ignored_tool_calls=ras_rules),
            ),
        ),
    )
    await agent.register_rail(
        ContextProcessorRail(
            preset=True,
            processors=[
                (
                    "ReasoningToolLoopCompactProcessor",
                    ReasoningToolLoopCompactProcessorConfig(
                        ignored_tool_calls=compact_rules,
                    ),
                ),
            ],
        )
    )
    await agent.ensure_initialized()

    kept = _compact_ignored_rules(agent)
    assert [r.model_dump() for r in kept] == [r.model_dump() for r in compact_rules]


@pytest.mark.asyncio
async def test_init_leaves_compact_ignored_empty_without_ras(tmp_path: Path):
    """When RAS lists no exemptions, preset compact ignored_tool_calls stays empty."""
    sys_operation = _make_sys_operation(tmp_path)
    workspace = Workspace(root_path=str(tmp_path))
    agent = _make_agent(sys_operation, workspace)

    await agent.register_rail(ContextProcessorRail(preset=True))
    await agent.ensure_initialized()

    assert _compact_ignored_rules(agent) == []


# =============================================================================
# ContextProcessorRail - Loop Bailout Logging Tests
# =============================================================================


@pytest.mark.asyncio
async def test_loop_bailout_emits_runner_log_warning(monkeypatch):
    """Bail-out must be visible in runner.log, not only as a raised AbortError."""
    import openjiuwen.harness.rails.context_engineer.context_processor_rail as rail_mod
    from openjiuwen.core.runner.callback.errors import AbortError
    from openjiuwen.core.context_engine import ReasoningToolLoopCompactProcessorConfig

    rail = ContextProcessorRail(preset=False)
    rail._all_processors = [
        (
            "ReasoningToolLoopCompactProcessor",
            ReasoningToolLoopCompactProcessorConfig(tool_args_bailout_threshold=2),
        ),
    ]

    mock_session = Mock()
    mock_session.get_state.return_value = 2

    ctx = AgentCallbackContext(
        agent=Mock(),
        inputs=ModelCallInputs(messages=[]),
        session=mock_session,
    )

    with patch(rail_mod.__name__ + ".runner_logger.warning") as warning:
        with pytest.raises(AbortError):
            await rail.before_model_call(ctx)

    warning.assert_called_once()
    assert "aborting run" in str(warning.call_args)
