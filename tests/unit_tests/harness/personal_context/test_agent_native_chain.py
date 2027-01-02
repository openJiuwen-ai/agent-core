from __future__ import annotations

from types import SimpleNamespace

import pytest

from openjiuwen.core.context_engine import ContextEngine, ContextEngineConfig
from openjiuwen.core.context_engine.processor.forked.compressor.round_level_compressor import RoundLevelCompressor
from openjiuwen.core.foundation.llm import AssistantMessage, ModelClientConfig, ModelRequestConfig, ToolCall, ToolMessage, UserMessage
from openjiuwen.harness.personal_context import agent_support


def _tool_message_group() -> list[object]:
    return [
        AssistantMessage(
            content="",
            tool_calls=[ToolCall(id="call-1", type="function", name="read", arguments="{}")],
        ),
        ToolMessage(content="ok", tool_call_id="call-1"),
    ]


def test_validate_message_continuity_accepts_complete_tool_group() -> None:
    messages = [UserMessage(content="read this"), *_tool_message_group()]
    agent_support.validate_personal_context_messages(messages)


@pytest.mark.parametrize(
    "messages",
    [
        [AssistantMessage(content="", tool_calls=[ToolCall(id="", type="function", name="read", arguments="{}")])],
        [
            AssistantMessage(
                content="",
                tool_calls=[
                    ToolCall(id="call-1", type="function", name="read", arguments="{}"),
                    ToolCall(id="call-1", type="function", name="read", arguments="{}"),
                ],
            ),
            ToolMessage(content="ok", tool_call_id="call-1"),
        ],
        [ToolMessage(content="orphan", tool_call_id="call-1")],
        [
            AssistantMessage(
                content="",
                tool_calls=[ToolCall(id="call-1", type="function", name="read", arguments="{}")],
            ),
            UserMessage(content="inserted"),
            ToolMessage(content="ok", tool_call_id="call-1"),
        ],
        [
            AssistantMessage(
                content="",
                tool_calls=[ToolCall(id="call-1", type="function", name="read", arguments="{}")],
            ),
        ],
    ],
)
def test_validate_personal_context_messages_rejects_broken_tool_group(messages: list[object]) -> None:
    with pytest.raises(Exception):
        agent_support.validate_personal_context_messages(messages)


def test_trim_personal_context_messages_keeps_tool_group_together() -> None:
    group = _tool_message_group()
    messages = [UserMessage(content="old"), *group, UserMessage(content="new")]
    kept = agent_support.trim_personal_context_messages(messages, budget=2)
    assert kept in ([UserMessage(content="new")], group, [*group, UserMessage(content="new")])
    assert not (
        any(getattr(item, "tool_calls", None) for item in kept)
        and not any(getattr(item, "tool_call_id", None) for item in kept)
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model_name", "expected_budget"),
    [("personal-context-unknown-model", 200_000), ("gpt-3.5-turbo", 16_385)],
)
async def test_context_processor_uses_native_chain_and_model_context_window(
    model_name: str, expected_budget: int, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # PCS activates the same official keys as a native Swarm agent, without
    # adding a private alias or changing unrelated registered processors.
    monkeypatch.setattr(ContextEngine, "_PROCESSOR_MAP", ContextEngine._PROCESSOR_MAP.copy())
    before = ContextEngine._PROCESSOR_MAP.copy()
    model_client = ModelClientConfig(
        client_provider="OpenAI", api_key="mock-api-key", api_base="https://example.invalid/v1",
    )
    model_request = ModelRequestConfig(model=model_name, max_tokens=3)
    rail = agent_support._make_context_processor_rail(model_client, model_request)
    config = SimpleNamespace(
        model_config_obj=model_request, model_client_config=model_client,
        context_processors=[], context_engine_config=ContextEngineConfig(enable_reload=True),
    )
    agent = SimpleNamespace(react_agent=SimpleNamespace(_config=config))
    rail.init(agent)
    try:
        assert rail._preset is True
        assert [name for name, _ in config.context_processors] == [
            "MessageSummaryOffloader", "SessionMemoryCompressor", "DialogueCompressor",
            "CurrentRoundCompressor", "RoundLevelCompressor",
        ]
        configs = dict(config.context_processors)
        assert configs["SessionMemoryCompressor"].enabled is False
        assert rail._session_memory_mgr is None
        assert configs["MessageSummaryOffloader"].protected_tool_names == ["read_file", "read_pdf"]
        for name in ("DialogueCompressor", "CurrentRoundCompressor", "RoundLevelCompressor"):
            assert configs[name].trigger_context_ratio == 0.8
            assert configs[name].model.model_name == model_name
            assert configs[name].model.max_tokens == 3
        assert configs["CurrentRoundCompressor"].keep_recent_messages == 4
        assert configs["RoundLevelCompressor"].keep_recent_messages == 0
        context = await ContextEngine(ContextEngineConfig(model_name=model_name)).create_context(
            processors=config.context_processors,
        )
        assert context.context_window_tokens() == expected_budget
        assert type(context._processors[-1]) is RoundLevelCompressor
        assert all(ContextEngine._PROCESSOR_MAP[key] is value for key, value in before.items()
                   if key not in configs)
        assert set(ContextEngine._PROCESSOR_MAP) - set(before) <= set(configs)
    finally:
        rail.uninit(agent)
