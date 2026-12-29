# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""End-to-end event ownership without manually binding a runtime or invoking a provider."""

from types import SimpleNamespace

import pytest

from openjiuwen.core.events import Event, ExtensionEventBus, SessionContext
from openjiuwen.core.events.types import OPS_BUILD_EVENT_TYPE
from openjiuwen.core.events.builtins.event_types.agent_register import AgentRegisterInput
from openjiuwen.core.events.builtins.event_types.prompt_section import PromptSectionOutput
from openjiuwen.core.events.builtins.event_types.prompt_attachment import PromptAttachmentOutput
from openjiuwen.core.events.builtins.event_types.turn import TurnCompleteOutput, TurnStepOutput
from openjiuwen.core.runner import Runner
from openjiuwen.core.session.agent import create_agent_session
from openjiuwen.core.single_agent.agent_runtime import get_agent_runtime
from openjiuwen.core.single_agent.schema.agent_card import AgentCard
from openjiuwen.harness.deep_agent import DeepAgent
from openjiuwen.harness.schema.config import DeepAgentConfig
from openjiuwen.harness.prompts.prompt_attachment_manager import PromptAttachmentManager


@pytest.fixture
def bus():
    previous = Runner.get_extension_bus()
    bus = ExtensionEventBus()
    Runner.set_extension_bus(bus)
    try:
        yield bus
    finally:
        Runner.set_extension_bus(previous)


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_agent_runtime_is_live_only_inside_execution(bus, stream):
    agent = DeepAgent(AgentCard(id="member", name="member", description="test")).configure(
        DeepAgentConfig(enable_task_loop=False)
    )
    session = create_agent_session(session_id="runtime-test", card=agent.card)
    runtime = get_agent_runtime()
    seen = []
    builder = await bus.trigger(Event(OPS_BUILD_EVENT_TYPE, None))

    async def record(event, ops, next_handler):
        seen.append(event.event_type)
        if event.event_type == "prompt.section":
            return PromptSectionOutput(text="replacement")
        if event.event_type == "turn.step":
            value = event.event_input
            return TurnStepOutput(value.turn_id, value.index, "step answer", (), None)
        if event.event_type == "turn.complete":
            return TurnCompleteOutput(text="processed")
        return await next_handler(event)

    for event_type in ("turn.start", "prompt.compose", "prompt.section", "turn.step", "turn.complete"):
        bus.register_event_handler(event_type, record, {})

    async def probe(inputs, session):
        assert runtime.get("runtime-test", agent_id="member") is agent
        assert runtime.get("runtime-test", agent_id="other") is None
        ops = builder.build(session_context=SessionContext("runtime-test", agent_id="member"))
        await ops.tool.check("read_file", {})
        await ops.agent.register(AgentRegisterInput(
            agent_card=AgentCard(id="child", name="child", description="registered"), prompt="test",
        ))
        assert agent._find_subagent_spec("child") is not None
        composition = await agent.react_agent._compose_prompt_sections(
            SimpleNamespace(session=session, inputs=SimpleNamespace(tools=[]))
        )
        assert composition.sections and all(item.text == "replacement" for item in composition.sections)
        ctx = SimpleNamespace(agent=agent.react_agent, session=session, inputs=SimpleNamespace())
        message = await agent.react_agent._call_model(ctx, None, [])
        assert message.content == "step answer"
        return {"output": message.content, "result_type": "answer"}

    async def chunks(inputs, session, modes):
        yield {"type": "answer", "payload": await probe(inputs, session)}

    agent.react_agent.invoke = probe
    agent.react_agent.stream = chunks
    inputs = {"query": "q", "conversation_id": "runtime-test"}
    if stream:
        result = [item async for item in agent.stream(inputs, session)]
        assert [item["payload"]["output"] for item in result] == ["processed"]
    else:
        assert (await agent.invoke(inputs, session))["output"] == "processed"
    assert seen[0] == "turn.start" and seen[-1] == "turn.complete"
    assert runtime.get("runtime-test", agent_id="member") is None


@pytest.mark.asyncio
async def test_attachment_projection_invalidates_on_handler_changes(bus):
    await bus.trigger(Event(OPS_BUILD_EVENT_TYPE, None))
    manager = PromptAttachmentManager()
    item = await manager.add_section(session_id="s", section="example", content="raw", kind="generic", source="test")
    calls = []

    async def change(event, ops, next_handler):
        calls.append(event)
        return PromptAttachmentOutput(text="updated")

    async def render():
        values = await manager._run_attachment_events([item], "s", "member")
        return values[0].content

    handler_id = bus.register_event_handler("prompt.attachment", change, {})
    assert await render() == await render() == "updated"
    assert len(calls) == 1
    bus.unregister_event_handler(handler_id)
    assert await render() == "raw"
    bus.register_event_handler("prompt.attachment", change, {})
    assert await render() == "updated"
    await manager.clear_session("s")
    assert await render() == "updated"
    assert len(calls) == 3


@pytest.mark.asyncio
async def test_spec_tool_and_default_agent_registration_execute_once(bus):
    from openjiuwen.harness.schema.config import SubAgentConfig
    from openjiuwen.harness.schema.deep_agent_spec import BuiltinToolSpec, DeepAgentSpec
    from openjiuwen.harness.factory import apply_deep_agent_parts

    events = []

    async def record(event, ops, next_handler):
        events.append(event.event_type)
        return await next_handler(event)

    await bus.trigger(Event(OPS_BUILD_EVENT_TYPE, None))
    bus.register_event_handler("agent.register", record, {})
    bus.register_event_handler("tool.register", record, {})
    card = AgentCard(id="startup", name="startup", description="startup test")
    spec = DeepAgentSpec(card=card, tools=[BuiltinToolSpec(type="core.web_fetch")], auto_create_workspace=False)
    parts = spec.resolve_parts()
    parts.config.subagents = [SubAgentConfig(
        agent_card=AgentCard(id="browser_agent", name="browser_agent", description="test"),
        system_prompt="test",
    )]
    agent = DeepAgent(card)
    apply_deep_agent_parts(agent, parts)
    await agent.ensure_initialized()
    await agent.ensure_initialized()
    assert events == ["tool.register", "agent.register"]
    assert agent.ability_manager.get(parts.tool_instances[0].card.name) is not None
    assert agent._find_subagent_spec("browser_agent") is not None
