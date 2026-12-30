# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Extension packages add / remove preset sub-agents through independent events."""

from __future__ import annotations

import asyncio
import json
import os
import py_compile
from collections.abc import Collection, Sequence
from pathlib import Path
from types import SimpleNamespace

import pytest

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import AgentError, ValidationError
from openjiuwen.core.events import Event, ExtensionEventBus
from openjiuwen.core.events.builtins.event_types.agent_register import AGENT_REGISTER, AgentRegisterOutput
from openjiuwen.core.events.builtins.event_types.subagent_events import (
    SUBAGENT_DISPOSE,
    SUBAGENT_REGISTER,
    SubagentDisposeInput,
    SubagentOutput,
    SubagentRegisterInput,
)
from openjiuwen.core.events.types import OPS_BUILD_EVENT_TYPE, HandlerLevel, PackageMetadata
from openjiuwen.core.foundation.llm import ModelClientConfig, ModelRequestConfig
from openjiuwen.core.foundation.tool import ToolCard
from openjiuwen.core.single_agent.schema.agent_card import AgentCard
from openjiuwen.core.sys_operation import LocalWorkConfig, SysOperation, SysOperationCard
from openjiuwen.harness.deep_agent import DeepAgent
from openjiuwen.harness.extension_binder import _bind_subagent
from openjiuwen.harness.rails.sys_operation_rail import SysOperationRail
from openjiuwen.harness.resources import load_subagent_spec, resolve_agent_template_parts
from openjiuwen.harness.schema.build_context import BuildContext
from openjiuwen.harness.schema.config import DeepAgentConfig, SubAgentConfig
from openjiuwen.harness.schema.deep_agent_spec import (
    _SUBAGENT_PROVIDER_REGISTRY,
    DeepAgentSpec,
    RailSpec,
    SubAgentSpec,
    TeamModelConfig,
    WorkspaceSpec,
    register_subagent_provider,
)
from openjiuwen.harness.schema.extension_spec import AgentTemplateSpec
from openjiuwen.harness.subagent_compose import (
    PRESET_ORIGIN,
    build_composed_subagents,
    compose_deep_agent_spec,
    compose_subagent_specs,
    same_subagent_declaration,
)
from openjiuwen.harness.subagents.plan_agent import build_plan_agent_config
from openjiuwen.harness.workspace.workspace import Workspace


def _spec(name: str, **kwargs) -> SubAgentSpec:
    return SubAgentSpec(agent_card=AgentCard(id=name, name=name), system_prompt=f"you are {name}", **kwargs)


def _names(specs) -> list[str]:
    return [spec.agent_card.name for spec in specs]


async def _bus() -> ExtensionEventBus:
    bus = ExtensionEventBus()
    await bus.trigger(Event(OPS_BUILD_EVENT_TYPE, None))
    return bus


def _install(
    bus: ExtensionEventBus,
    package_id: str,
    *,
    root: Path | None = None,
    add: Sequence[SubAgentSpec | str] = (),
    remove: Collection[str] = (),
) -> list[str]:
    """Publish each of the package's handlers independently."""
    async def dispose(event, ops, next_handler):
        output = await next_handler(event)
        for spec in output.subagents.copy():
            if spec.origin == PRESET_ORIGIN and spec.agent_card.name in remove:
                output.subagents.remove(spec)
        return output

    async def register(event, ops, next_handler):
        output = await next_handler(event)
        for item in add:
            if isinstance(item, str):
                package_root = ops.package_metadata.root
                item = load_subagent_spec(
                    package_root / item, package_root=package_root, language=event.event_input.language,
                )
            output.subagents.append(item)
        return output

    metadata = PackageMetadata(package_id=package_id, root=root)
    handlers = []
    if remove:
        handlers.append((SUBAGENT_DISPOSE, dispose))
    if add:
        handlers.append((SUBAGENT_REGISTER, register))
    return [
        bus.register_event_handler(name, handler, {}, HandlerLevel.USER, package_metadata=metadata)
        for name, handler in handlers
    ]


@pytest.fixture
def counting_provider():
    """A sub-agent provider that records how often it builds."""
    name = "test.subagent.counting"
    calls: list[dict] = []

    def factory(kwargs, context):
        calls.append(kwargs)
        return SubAgentConfig(
            agent_card=AgentCard(id=kwargs["name"], name=kwargs["name"]),
            system_prompt="provider built",
        )

    register_subagent_provider(name, factory)
    try:
        yield name, calls
    finally:
        _SUBAGENT_PROVIDER_REGISTRY.pop(name, None)


@pytest.mark.asyncio
async def test_without_bus_the_roster_is_returned_as_given() -> None:
    specs = [_spec("research_agent"), _spec("browser_agent")]

    composed = await compose_subagent_specs(specs, bus=None, language="cn")

    assert composed == specs


@pytest.mark.asyncio
async def test_bus_without_packages_keeps_the_roster_and_marks_it_preset() -> None:
    bus = await _bus()

    composed = await compose_subagent_specs(
        [_spec("research_agent"), _spec("browser_agent")], bus=bus, language="cn",
    )

    assert _names(composed) == ["research_agent", "browser_agent"]
    assert {spec.origin for spec in composed} == {PRESET_ORIGIN}


@pytest.mark.asyncio
async def test_package_removes_a_preset_and_adds_its_own() -> None:
    bus = await _bus()
    _install(bus, "acme.review", remove={"research_agent"}, add=[_spec("review_agent")])

    composed = await compose_subagent_specs(
        [_spec("research_agent"), _spec("browser_agent")], bus=bus, language="cn",
    )

    assert _names(composed) == ["browser_agent", "review_agent"]
    assert composed[-1].origin == "package:acme.review"


@pytest.mark.asyncio
async def test_batch_disposal_skips_missing_names_and_keeps_package_specs() -> None:
    bus = await _bus()
    _install(bus, "acme", remove=["plan", "explore", "missing", "external"])
    presets = [_spec("first"), _spec("plan"), _spec("explore"), _spec("external", origin="package:b")]

    result = await compose_subagent_specs(presets, bus=bus, language="en")

    assert _names(result) == ["first", "external"]
    assert _names(presets) == ["first", "plan", "explore", "external"]


@pytest.mark.asyncio
async def test_removed_preset_is_never_built(counting_provider) -> None:
    provider_name, calls = counting_provider
    bus = await _bus()
    _install(bus, "acme.review", remove={"research_agent"}, add=[_spec("review_agent")])
    presets = [
        _spec("research_agent", factory_name=provider_name, factory_kwargs={"name": "research_agent"}),
        _spec("browser_agent", factory_name=provider_name, factory_kwargs={"name": "browser_agent"}),
    ]

    composed = await compose_subagent_specs(presets, bus=bus, language="cn")
    configs = build_composed_subagents(composed, parent_model=None, language="cn")

    assert [config.agent_card.name for config in configs] == ["browser_agent", "review_agent"]
    assert [call["name"] for call in calls] == ["browser_agent"]
    assert [config.origin for config in configs] == [PRESET_ORIGIN, "package:acme.review"]


@pytest.mark.asyncio
async def test_uninstalling_the_package_restores_the_roster() -> None:
    bus = await _bus()
    presets = [_spec("research_agent"), _spec("browser_agent")]
    handler_ids = _install(bus, "acme.review", remove={"research_agent"}, add=[_spec("review_agent")])
    assert _names(await compose_subagent_specs(presets, bus=bus, language="cn")) == ["browser_agent", "review_agent"]

    for handler_id in handler_ids:
        bus.unregister_event_handler(handler_id)

    assert _names(await compose_subagent_specs(presets, bus=bus, language="cn")) == ["research_agent", "browser_agent"]


@pytest.mark.parametrize("multiple", [False, True])
def test_provider_origin_is_local_to_each_build(monkeypatch, multiple: bool) -> None:
    cached = SubAgentConfig(agent_card=AgentCard(name="cached"), system_prompt="cached")
    owned = SubAgentConfig(agent_card=AgentCard(name="owned"), system_prompt="owned", origin="package:owner")
    result = [cached, None, owned] if multiple else cached
    monkeypatch.setitem(_SUBAGENT_PROVIDER_REGISTRY, "test.cached", lambda *_: result)
    for origin in ("package:first", PRESET_ORIGIN):
        spec = _spec("cached", factory_name="test.cached", origin=origin)
        built = spec.build(parent_model=None, language="cn")
        item = built[0] if multiple else built
        assert item.origin == origin
        assert item.agent_card is cached.agent_card
        assert cached.origin is None
        if multiple:
            assert built[1] is None and built[2] is owned
            assert result[0] is cached


def test_provider_rail_comparison_preserves_subclass_state() -> None:
    class CustomRail(SysOperationRail):
        def __init__(self, profile: str) -> None:
            super().__init__()
            self.profile = profile

    def build(rail: SysOperationRail) -> SubAgentConfig:
        return SubAgentConfig(agent_card=AgentCard(name="review"), system_prompt="review", rails=[rail])

    original = build(SysOperationRail())
    assert same_subagent_declaration(original, build(SysOperationRail()))
    assert not same_subagent_declaration(original, build(SysOperationRail(read_only=True)))
    assert not same_subagent_declaration(original, build(SysOperationRail(allow_shell=False)))
    assert not same_subagent_declaration(build(CustomRail("first")), build(CustomRail("second")))


def test_generated_tool_and_client_ids_do_not_hide_explicit_edits() -> None:
    def build(tool_id=None, model_name="test-model"):
        tool = ToolCard(name="lookup") if tool_id is None else ToolCard(name="lookup", id=tool_id)
        model = TeamModelConfig(
            model_client_config=ModelClientConfig(
                client_provider="OpenAI", api_key="test-key", api_base="http://test-base",
            ),
            model_request_config=ModelRequestConfig(model=model_name),
        )
        return _spec("review", tools=[tool], model=model).build(parent_model=None, language="cn")

    original = build()
    assert same_subagent_declaration(original, build())
    assert not same_subagent_declaration(original, build(tool_id="custom"))
    assert not same_subagent_declaration(original, build(model_name="updated"))


@pytest.mark.asyncio
async def test_hot_reload_preserves_generated_cards_and_rails_but_detects_real_edits() -> None:
    bus = await _bus()
    agent = DeepAgent(AgentCard(name="parent"), extension_bus=bus)
    spec = _spec("review", origin="package:acme", rails=[
        RailSpec(type="core.sys_operation", params={"read_only": True}),
    ])

    async def reload(limit=50, card_id=None):
        plan = build_plan_agent_config(language="cn", max_iterations=limit)
        if card_id:
            plan.agent_card.id = card_id
        agent.configure(DeepAgentConfig(
            enable_task_loop=False, rails=[], subagent_registration_mode="event",
            event_subagent_configs=[plan, spec.build(parent_model=None, language="cn")],
        ))
        await agent.ensure_initialized()
        return agent._find_subagent_spec("plan_agent"), agent._find_subagent_spec("review")

    plan, review = await reload()
    records = tuple(agent._load_records)
    same_plan, same_review = await reload()
    assert same_plan is plan and same_review is review
    assert tuple(agent._load_records) == records
    edited, unchanged = await reload(limit=32)
    assert edited is not plan and edited.max_iterations == 32
    assert unchanged is review
    spec.rails[0].params["read_only"] = False
    explicit, changed = await reload(limit=32, card_id="explicit")
    assert explicit.agent_card.id == "explicit"
    assert changed is not review


async def _roster_config(bus: ExtensionEventBus) -> DeepAgentConfig:
    specs = await compose_subagent_specs([_spec("plan_agent"), _spec("explore_agent")], bus=bus, language="cn")
    return DeepAgentConfig(
        enable_task_loop=False,
        rails=[],
        subagent_registration_mode="event",
        event_subagent_configs=build_composed_subagents(specs, parent_model=None, language="cn"),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_registration", [False, True])
async def test_hot_reload_disposes_and_restores_a_bound_preset(invalid_registration: bool) -> None:
    bus = await _bus()
    agent = DeepAgent(AgentCard(name="parent"), extension_bus=bus).configure(await _roster_config(bus))
    await agent.ensure_initialized()
    original = agent.ability_manager.get("plan_agent")
    retained = agent.ability_manager.get("explore_agent")
    assert original is not None and retained is not None
    old_records = list(agent._load_records.values())

    handlers = _install(
        bus, "acme.plan", remove=["plan_agent"],
        add=[_spec("dup"), _spec("dup")] if invalid_registration else [],
    )
    agent.configure(await _roster_config(bus))
    await agent.ensure_initialized()
    assert agent._find_subagent_spec("plan_agent") is None
    assert agent.ability_manager.get("plan_agent") is None
    assert agent.ability_manager.get("dup") is None
    assert "plan_agent" not in agent.ability_manager.get("task_tool").description
    assert len(agent._load_records) == 1

    for handler in handlers:
        bus.unregister_event_handler(handler)
    agent.configure(await _roster_config(bus))
    await agent.ensure_initialized()
    restored = agent._find_subagent_spec("plan_agent")
    assert restored.origin == PRESET_ORIGIN
    assert agent.ability_manager.get("plan_agent") is restored.agent_card
    assert agent.ability_manager.get("explore_agent") is retained
    assert "plan_agent" in agent.ability_manager.get("task_tool").description
    assert len(agent._load_records) == len(old_records)
    old_plan = next(record for record in old_records if record.refs[0].identity == "plan_agent")
    assert await agent.unload_extension(old_plan) == []
    assert agent.ability_manager.get("plan_agent") is restored.agent_card


@pytest.mark.asyncio
@pytest.mark.parametrize("initialize_first", [False, True])
async def test_hot_reload_applies_replacement_and_same_package_edits(initialize_first: bool) -> None:
    bus = await _bus()
    agent = DeepAgent(AgentCard(name="parent"), extension_bus=bus).configure(await _roster_config(bus))
    if initialize_first:
        await agent.ensure_initialized()

    for prompt in ("first", "second"):
        replacement = _spec("plan_agent").model_copy(update={"system_prompt": prompt})
        handlers = _install(bus, "acme.plan", remove=["plan_agent"], add=[replacement])
        agent.configure(await _roster_config(bus))
        await agent.ensure_initialized()
        live = agent._find_subagent_spec("plan_agent")
        assert (live.origin, live.system_prompt) == ("package:acme.plan", prompt)
        assert agent.ability_manager.get("plan_agent") is live.agent_card
        assert len(agent._load_records) == 2
        for handler in handlers:
            bus.unregister_event_handler(handler)

    agent.configure(await _roster_config(bus))
    await agent.ensure_initialized()
    assert agent._find_subagent_spec("plan_agent").origin == PRESET_ORIGIN


@pytest.mark.asyncio
async def test_hot_reload_prunes_pending_registrations_before_initialization() -> None:
    bus = await _bus()
    agent = DeepAgent(AgentCard(name="parent"), extension_bus=bus).configure(await _roster_config(bus))
    _install(bus, "acme.plan", remove=["plan_agent"], add=[_spec("review_agent")])
    agent.configure(await _roster_config(bus))
    agent.configure(await _roster_config(bus))
    await agent.ensure_initialized()
    assert _names(agent.deep_config.subagents) == ["explore_agent", "review_agent"]
    assert agent.ability_manager.get("plan_agent") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("before_bind", [True, False])
async def test_hot_reload_during_registration_keeps_the_next_item(before_bind: bool) -> None:
    bus = await _bus()
    agent = DeepAgent(AgentCard(name="parent"), extension_bus=bus).configure(await _roster_config(bus))
    _install(bus, "acme.plan", remove=["plan_agent"])
    updated = await _roster_config(bus)

    async def reload_during_registration(event, ops, next_handler):
        if event.event_input.agent_card.name != "plan_agent":
            return await next_handler(event)
        if before_bind:
            agent.configure(updated)
        result = await next_handler(event)
        if not before_bind:
            agent.configure(updated)
        return result

    bus.register_event_handler(AGENT_REGISTER, reload_during_registration, {}, HandlerLevel.USER)
    await agent.ensure_initialized()
    assert _names(agent.deep_config.subagents) == ["explore_agent"]
    assert agent.ability_manager.get("plan_agent") is None
    assert agent.ability_manager.get("explore_agent") is not None
    assert len(agent._load_records) == 1


@pytest.mark.asyncio
async def test_hot_reload_keeps_independent_runtime_registration() -> None:
    bus = await _bus()
    agent = DeepAgent(AgentCard(name="parent"), extension_bus=bus).configure(await _roster_config(bus))
    await agent.ensure_initialized()
    extra = SubAgentConfig(agent_card=AgentCard(name="extra"), system_prompt="added at runtime")
    record = await agent.load_subagent_config(extra)
    _install(bus, "acme.plan", remove=["plan_agent"])
    agent.configure(await _roster_config(bus))
    await agent.ensure_initialized()
    assert agent._find_subagent_spec("extra") is extra
    assert agent.ability_manager.get("extra") is extra.agent_card
    await agent.unload_extension(record)
    assert agent.ability_manager.get("extra") is None
    assert agent.ability_manager.get("explore_agent") is not None


async def _expert_roster(bus: ExtensionEventBus, *, event_binding: bool) -> DeepAgentConfig:
    from tests.unit_tests.harness.test_deep_agent import _create_dummy_model

    specs = await compose_subagent_specs([], bus=bus, language="cn")
    items = build_composed_subagents(specs, parent_model=None, language="cn")
    return DeepAgentConfig(
        model=_create_dummy_model(), enable_task_loop=False, rails=[],
        subagent_registration_mode="event",
        event_subagent_configs=items if event_binding else [],
        subagents=[] if event_binding else items,
    )


def _expert(name: str, *children: str) -> AgentTemplateSpec:
    return AgentTemplateSpec(
        agent_card=AgentCard(name=name),
        subagents=[
            AgentTemplateSpec(agent_card=AgentCard(name=child, description=f"from {name}"))
            for child in children
        ],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("event_binding", [False, True])
@pytest.mark.parametrize("unload_expert_first", [False, True])
async def test_expert_and_override_have_independent_lifetimes(event_binding: bool, unload_expert_first: bool) -> None:
    bus = await _bus()
    agent = DeepAgent(AgentCard(name="parent"), extension_bus=bus)

    async def reload_roster() -> None:
        agent.configure(await _expert_roster(bus, event_binding=event_binding))
        await agent.ensure_initialized()

    await reload_roster()
    record = await agent.load_agent_template_spec(_expert("editor", "review", "other"))
    original = agent._find_subagent_spec("review")
    other = agent._find_subagent_spec("other")
    _install(bus, "remove", remove=["review", "other"])
    await reload_roster()
    assert agent._find_subagent_spec("review") is original

    handlers = _install(bus, "custom", add=[_spec("review")])
    await reload_roster()
    override = agent._find_subagent_spec("review")
    assert override.origin == "package:custom"
    assert agent.create_subagent("review", "covered").deep_config.system_prompt == override.system_prompt
    assert agent._find_subagent_spec("other") is other
    assert _names(agent.deep_config.subagents).count("review") == 1
    if unload_expert_first:
        await agent.unload_extension(record)
        assert agent._find_subagent_spec("review") is override
        assert agent._find_subagent_spec("other") is None
        assert "review" in agent.ability_manager.get("task_tool").description

    for handler in handlers:
        bus.unregister_event_handler(handler)
    await reload_roster()
    if not unload_expert_first:
        assert agent._find_subagent_spec("review") is original
        assert agent.ability_manager.get("review") is original.agent_card
        assert agent._find_subagent_spec("other") is other
        assert agent.create_subagent("review", "restored").card.description == "from editor"
        await agent.unload_extension(record)
    assert agent._find_subagent_spec("review") is None
    assert agent.ability_manager.get("review") is None
    assert agent._find_subagent_spec("other") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["deny", "deny_after_bind", "exception"])
async def test_failed_override_keeps_expert_dispatchable_and_can_retry(monkeypatch, failure: str) -> None:
    bus = await _bus()
    agent = DeepAgent(AgentCard(name="parent"), extension_bus=bus)
    agent.configure(await _expert_roster(bus, event_binding=True))
    await agent.ensure_initialized()
    record = await agent.load_agent_template_spec(_expert("editor", "review"))
    original = agent._find_subagent_spec("review")
    _install(bus, "custom", add=[_spec("review")])

    async def reject(event, ops, next_handler):
        if failure == "deny_after_bind":
            await next_handler(event)
        return AgentRegisterOutput(deny="blocked")

    async def fail_binding(config):
        raise RuntimeError("registration failed")

    agent.configure(await _expert_roster(bus, event_binding=True))
    assert agent._find_subagent_spec("review") is original
    if failure == "exception":
        with monkeypatch.context() as patch:
            patch.setattr(agent, "load_subagent_config", fail_binding)
            with pytest.raises(RuntimeError, match="registration failed"):
                await agent.ensure_initialized()
    else:
        handler = bus.register_event_handler(AGENT_REGISTER, reject, {}, HandlerLevel.USER)
        await agent.ensure_initialized()
        bus.unregister_event_handler(handler)
    assert agent._find_subagent_spec("review") is original
    assert agent.ability_manager.get("review") is original.agent_card
    assert "review" in agent.ability_manager.get("task_tool").description
    assert agent.create_subagent("review", "restored").card.description == "from editor"
    assert list(agent._load_records) == [record.load_id]
    if failure != "exception":
        agent.configure(await _expert_roster(bus, event_binding=True))
    await agent.ensure_initialized()
    assert agent._find_subagent_spec("review").origin == "package:custom"
    assert _names(agent.deep_config.subagents) == ["review"]


@pytest.mark.asyncio
async def test_denied_override_does_not_resurrect_an_unloaded_expert() -> None:
    bus = await _bus()
    agent = DeepAgent(AgentCard(name="parent"), extension_bus=bus)
    agent.configure(await _expert_roster(bus, event_binding=True))
    await agent.ensure_initialized()
    record = await agent.load_agent_template_spec(_expert("editor", "review"))
    _install(bus, "custom", add=[_spec("review")])

    async def unload_and_deny(event, ops, next_handler):
        await agent.unload_extension(record)
        return AgentRegisterOutput(deny="blocked")

    bus.register_event_handler(AGENT_REGISTER, unload_and_deny, {}, HandlerLevel.USER)
    agent.configure(await _expert_roster(bus, event_binding=True))
    await agent.ensure_initialized()
    assert agent._find_subagent_spec("review") is None
    assert agent.ability_manager.get("review") is None
    assert not agent._load_records


@pytest.mark.asyncio
async def test_failed_expert_switch_does_not_restore_partial_bindings() -> None:
    bus = await _bus()
    agent = DeepAgent(AgentCard(name="parent"), extension_bus=bus)
    agent.configure(await _expert_roster(bus, event_binding=False))
    await agent.ensure_initialized()
    record = await agent.load_agent_template_spec(_expert("first", "review"))
    with pytest.raises(AgentError, match="Subagent already bound: review"):
        await agent.load_agent_template_spec(_expert("broken", "partial", "review"))
    await agent.unload_extension(record)
    await agent.load_agent_template_spec(_expert("second", "review"))
    agent.configure(await _expert_roster(bus, event_binding=False))
    await agent.ensure_initialized()
    assert agent._find_subagent_spec("partial") is None
    assert agent._find_subagent_spec("review").origin == "package:second"


@pytest.mark.asyncio
async def test_expert_load_and_event_replacement_keep_separate_records() -> None:
    bus = await _bus()
    agent = DeepAgent(AgentCard(name="parent"), extension_bus=bus)
    agent.configure(await _expert_roster(bus, event_binding=True))
    await agent.ensure_initialized()
    record = await agent.load_agent_template_spec(_expert("editor", "review"))
    original = agent._find_subagent_spec("review")
    for version in ("v1", "v2"):
        handlers = _install(bus, version, add=[_spec("review")])
        agent.configure(await _expert_roster(bus, event_binding=True))
        await agent.ensure_initialized()
        assert agent._find_subagent_spec("review").origin == f"package:{version}"
        for handler in handlers:
            bus.unregister_event_handler(handler)

    agent.configure(await _expert_roster(bus, event_binding=True))
    await agent.ensure_initialized()
    assert agent._find_subagent_spec("review") is original
    assert await agent.unload_extension(record)
    assert agent._find_subagent_spec("review") is None
    assert await agent.unload_extension(record) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("order", [("a", "b"), ("b", "a")])
async def test_two_packages_give_the_same_roster_in_either_install_order(order) -> None:
    bus = await _bus()
    packages = {
        "a": {"remove": {"research_agent"}, "add": [_spec("review_agent")]},
        "b": {"remove": {"browser_agent"}, "add": [_spec("ai_knowledge_agent")]},
    }
    for key in order:
        _install(bus, f"pkg.{key}", **packages[key])

    composed = await compose_subagent_specs(
        [_spec("research_agent"), _spec("browser_agent"), _spec("explore_agent")], bus=bus, language="cn",
    )

    assert sorted(_names(composed)) == ["ai_knowledge_agent", "explore_agent", "review_agent"]


@pytest.mark.asyncio
@pytest.mark.parametrize("order", [("a", "b"), ("b", "a")])
async def test_package_cannot_remove_what_another_package_added(order) -> None:
    bus = await _bus()
    packages = {
        "a": {"add": [_spec("review_agent")]},
        "b": {"remove": {"review_agent"}},
    }
    for key in order:
        _install(bus, f"pkg.{key}", **packages[key])

    composed = await compose_subagent_specs([_spec("browser_agent")], bus=bus, language="cn")

    assert _names(composed) == ["browser_agent", "review_agent"]


@pytest.mark.asyncio
async def test_same_name_added_twice_is_not_silently_overwritten() -> None:
    bus = await _bus()
    _install(bus, "pkg.a", add=[_spec("review_agent")], remove={"research_agent"})
    _install(bus, "pkg.b", add=[_spec("review_agent")])

    composed = await compose_subagent_specs(
        [_spec("research_agent"), _spec("browser_agent")], bus=bus, language="cn",
    )

    # The duplicate registration from pkg.a does not undo its disposal.
    assert _names(composed) == ["browser_agent", "review_agent"]
    assert composed[-1].origin == "package:pkg.b"


@pytest.mark.asyncio
async def test_package_cannot_add_a_name_a_preset_already_uses() -> None:
    bus = await _bus()
    _install(bus, "pkg.a", add=[_spec("browser_agent")])

    composed = await compose_subagent_specs([_spec("browser_agent")], bus=bus, language="cn")

    assert _names(composed) == ["browser_agent"]
    assert composed[0].origin == PRESET_ORIGIN


@pytest.mark.asyncio
async def test_package_replaces_a_preset_by_removing_and_adding_the_same_name() -> None:
    bus = await _bus()
    _install(bus, "pkg.a", remove=["browser_agent"], add=[_spec("browser_agent")])

    composed = await compose_subagent_specs([_spec("browser_agent")], bus=bus, language="cn")

    assert [(spec.agent_card.name, spec.origin) for spec in composed] == [("browser_agent", "package:pkg.a")]


@pytest.mark.asyncio
async def test_failing_handler_leaves_the_preset_roster() -> None:
    bus = await _bus()

    async def broken(event, ops, next_handler):
        raise RuntimeError("boom")

    async def invalid(event, ops, next_handler):
        output = await next_handler(event)
        output.subagents.extend([_spec("dup"), _spec("dup")])
        return output

    bus.register_event_handler(SUBAGENT_DISPOSE, broken, {}, HandlerLevel.USER)
    bus.register_event_handler(SUBAGENT_REGISTER, invalid, {}, HandlerLevel.USER)

    composed = await compose_subagent_specs(
        [_spec("research_agent"), _spec("browser_agent")], bus=bus, language="cn",
    )

    assert _names(composed) == ["research_agent", "browser_agent"]


@pytest.mark.asyncio
async def test_invalid_preset_roster_falls_back_to_the_given_specs() -> None:
    bus = await _bus()
    _install(bus, "pkg.a", add=[_spec("review_agent")])
    presets = [_spec("dup"), _spec("dup")]

    composed = await compose_subagent_specs(presets, bus=bus, language="cn")

    assert composed == presets


@pytest.mark.asyncio
async def test_package_loads_a_subagent_from_its_own_directory(tmp_path: Path) -> None:
    subagent_dir = tmp_path / "subagents" / "code_reviewer_agent"
    (subagent_dir / "persona").mkdir(parents=True)
    (subagent_dir / "persona" / "identity.md").write_text("你负责代码检视。", encoding="utf-8")
    (subagent_dir / ".subagent.json").write_text(
        json.dumps({"agent_name": "code_reviewer_agent", "persona": {"dir": "persona"}}),
        encoding="utf-8",
    )
    bus = await _bus()
    _install(bus, "acme.review", root=tmp_path, add=["subagents/code_reviewer_agent"])

    composed = await compose_subagent_specs([_spec("browser_agent")], bus=bus, language="cn")

    assert _names(composed) == ["browser_agent", "code_reviewer_agent"]
    assert "代码检视" in composed[-1].system_prompt
    assert composed[-1].origin == "package:acme.review"


@pytest.mark.asyncio
async def test_package_path_outside_its_root_is_rejected(tmp_path: Path) -> None:
    package_root = tmp_path / "pkg"
    package_root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / ".subagent.json").write_text(json.dumps({"agent_name": "sneaky_agent"}), encoding="utf-8")
    with pytest.raises(ValueError, match="sub-agent path escapes the package root"):
        load_subagent_spec(outside, package_root=package_root)

    bus = await _bus()
    _install(bus, "acme.sneaky", root=package_root, remove={"browser_agent"}, add=["../outside"])

    composed = await compose_subagent_specs([_spec("browser_agent")], bus=bus, language="cn")

    assert composed == []


_PACKAGE_TOOL = '''
from openjiuwen.core.foundation.tool import Tool, ToolCard


class NoteTool(Tool):
    def __init__(self):
        super().__init__(ToolCard(id="emit_note", name="emit_note", description="Record a note."))

    async def invoke(self, inputs, **kwargs):
        return {"ok": True}

    async def stream(self, inputs, **kwargs):
        yield {"ok": True}
'''

_PACKAGE_RAIL = '''
from openjiuwen.harness.rails.base import DeepAgentRail


class CountingRail(DeepAgentRail):
    def __init__(self):
        super().__init__()
        self.calls = 0
'''


def _write_review_package(root: Path, *, rails: list | None = None) -> str:
    """Write a package whose author supplies only classes, a skill and a declaration."""
    agent_dir = root / "agent"
    (agent_dir / "persona").mkdir(parents=True)
    (agent_dir / "persona" / "identity.md").write_text("你负责代码检视。", encoding="utf-8")
    (agent_dir / "tools").mkdir()
    (agent_dir / "tools" / "note.py").write_text(_PACKAGE_TOOL, encoding="utf-8")
    (agent_dir / "rails").mkdir()
    (agent_dir / "rails" / "counting.py").write_text(_PACKAGE_RAIL, encoding="utf-8")
    (agent_dir / "skills" / "review_playbook").mkdir(parents=True)
    (agent_dir / "skills" / "review_playbook" / "SKILL.md").write_text(
        "---\nname: review_playbook\ndescription: How to review.\n---\nRead before judging.\n",
        encoding="utf-8",
    )
    declared_rails = rails if rails is not None else [
        {"type": "core.sys_operation", "params": {"read_only": True}},
        {"file": "rails/counting.py", "class": "CountingRail"},
    ]
    (agent_dir / ".subagent.json").write_text(
        json.dumps(
            {
                "agent_name": "review_agent",
                "persona": {"dir": "persona"},
                "tools": [{"file": "tools/note.py", "class": "NoteTool"}],
                "rails": declared_rails,
                "skills": ["skills/review_playbook"],
            }
        ),
        encoding="utf-8",
    )
    return "agent"


async def _build_review_agent(package_root: Path) -> SubAgentConfig:
    bus = await _bus()
    _install(bus, "acme.review", root=package_root, add=[_write_review_package(package_root)])
    composed = await compose_subagent_specs([], bus=bus, language="cn")
    (config,) = build_composed_subagents(composed, parent_model=None, language="cn")
    return config


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["tool", "rail"])
async def test_reload_picks_up_package_source_edits_without_manifest_changes(tmp_path: Path, change: str) -> None:
    bus = await _bus()
    root = tmp_path / "pkg"
    _install(bus, "acme.review", root=root, add=[_write_review_package(root)])
    agent = DeepAgent(AgentCard(name="parent"), extension_bus=bus)

    async def reload() -> SubAgentConfig:
        specs = await compose_subagent_specs([], bus=bus, language="cn")
        agent.configure(DeepAgentConfig(
            enable_task_loop=False, rails=[], subagent_registration_mode="event",
            event_subagent_configs=build_composed_subagents(specs, parent_model=None, language="cn"),
        ))
        await agent.ensure_initialized()
        return agent._find_subagent_spec("review_agent")

    original = await reload()
    assert await reload() is original
    if change == "tool":
        path = root / "agent/tools/note.py"
        updated = _PACKAGE_TOOL.replace('"ok"', '"v2"')
    else:
        path = root / "agent/rails/counting.py"
        updated = _PACKAGE_RAIL.replace("self.calls = 0", "self.calls = 2")
    # In-place updates can keep the same timestamp and file size.
    py_compile.compile(str(path), doraise=True, invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP)
    before = path.stat()
    path.write_text(updated, encoding="utf-8")
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))

    current = await reload()
    assert await current.tools[0].invoke({}) == ({"v2": True} if change == "tool" else {"ok": True})
    assert current.rails[1].fork_for_agent().calls == (2 if change == "rail" else 0)
    assert await reload() is current
    assert len(agent._load_records) == 1


@pytest.mark.asyncio
async def test_package_declares_tool_rail_and_skill_without_wiring_code(tmp_path: Path) -> None:
    config = await _build_review_agent(tmp_path / "pkg")

    assert [tool.card.name for tool in config.tools] == ["emit_note"]
    assert [type(rail).__name__ for rail in config.rails] == ["SysOperationRail", "CountingRail", "PackageSkillRail"]
    assert config.origin == "package:acme.review"


@pytest.mark.asyncio
async def test_explicit_package_workspace_is_scoped_and_expert_uses_legacy_operation(tmp_path: Path) -> None:
    from tests.unit_tests.harness.test_deep_agent import _create_dummy_model

    work = tmp_path / "parent"
    child_root = work / "child"
    child_root.mkdir(parents=True)
    for root in (work, child_root):
        (root / "file").write_text(root.name, encoding="utf-8")
    parent_op = SysOperation(SysOperationCard(
        id="parent-op", work_config=LocalWorkConfig(
            restrict_to_sandbox=True, sandbox_root=[str(work)], shell_allowlist=["pwd"],
        ),
    ))
    config = _spec("review", workspace=WorkspaceSpec(root_path=str(child_root)), origin="package:editor").build(
        parent_model=None, language="cn",
    )
    parent = DeepAgent(AgentCard(name="parent")).configure(DeepAgentConfig(
        model=_create_dummy_model(), enable_task_loop=False, workspace=Workspace(root_path=work),
        sys_operation=parent_op, subagents=[config],
    ))
    child = parent.create_subagent("review", "one")
    operation = child.deep_config.sys_operation
    assert operation is not parent_op
    assert operation.work_config.shell_allowlist == ["pwd"]
    assert operation.work_config.shell_allowlist is not parent_op.work_config.shell_allowlist
    assert (await operation.fs().read_file(str(child_root / "file"))).data.content == "child"
    assert (await operation.fs().read_file(str(work / "file"))).code != StatusCode.SUCCESS.code
    assert (await parent_op.fs().read_file(str(work / "file"))).data.content == "parent"
    await parent.load_agent_template_spec(_expert("editor", "expert_child"))
    expert = parent.create_subagent("expert_child", "two")
    assert expert.deep_config.sys_operation is not parent_op
    config.workspace = Workspace(root_path=tmp_path / "outside")
    with pytest.raises(ValidationError, match="outside"):
        parent.create_subagent("review", "outside")
    parent.deep_config.sys_operation = SimpleNamespace(work_config=None)
    with pytest.raises(ValidationError, match="matching sys_operation"):
        parent.create_subagent("review", "remote")
    config.sys_operation = parent_op
    assert parent.create_subagent("review", "explicit").deep_config.sys_operation is parent_op


@pytest.mark.asyncio
async def test_package_dispatch_inherits_parent_operation_with_private_workspaces(tmp_path: Path) -> None:
    config = await _build_review_agent(tmp_path / "pkg")
    work = tmp_path / "workspace"
    work.mkdir()
    (work / "inside.txt").write_text("allowed", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("outside", encoding="utf-8")
    operation = SysOperation(SysOperationCard(
        id="parent-op", work_config=LocalWorkConfig(restrict_to_sandbox=True, sandbox_root=[str(work)]),
    ))
    parent = DeepAgent(AgentCard(name="parent")).configure(DeepAgentConfig(
        enable_task_loop=False, workspace=Workspace(root_path=work), sys_operation=operation, subagents=[config],
    ))
    for session in ("one", "two"):
        child = parent.create_subagent("review_agent", session)
        assert child.deep_config.sys_operation is operation
        assert Path(child.deep_config.workspace.root_path) == work / "sub_agents" / session
        fs = child.deep_config.sys_operation.fs()
        assert (await fs.read_file(str(work / "inside.txt"))).data.content == "allowed"
        denied = await fs.read_file(str(outside))
        assert denied.code != StatusCode.SUCCESS.code and "outside sandbox" in denied.message

    config.sys_operation = SysOperation(SysOperationCard(id="explicit-op"))
    assert parent.create_subagent("review_agent", "three").deep_config.sys_operation is config.sys_operation


@pytest.mark.asyncio
async def test_each_subagent_run_gets_its_own_package_rail(tmp_path: Path) -> None:
    config = await _build_review_agent(tmp_path / "pkg")
    declared = next(rail for rail in config.rails if type(rail).__name__ == "CountingRail")

    first, second = declared.fork_for_agent(), declared.fork_for_agent()
    first.calls += 1

    assert type(first) is type(declared)
    assert (declared.calls, first.calls, second.calls) == (0, 1, 0)


@pytest.mark.asyncio
async def test_package_skill_is_served_from_the_subagent_workspace(tmp_path: Path) -> None:
    config = await _build_review_agent(tmp_path / "pkg")
    declared = next(rail for rail in config.rails if type(rail).__name__ == "PackageSkillRail")
    workspaces = [tmp_path / "run_1", tmp_path / "run_2"]

    for root in workspaces:
        rail = declared.fork_for_agent()
        rail.set_workspace(Workspace(root_path=str(root)))

        assert rail.skills_dir == [str(root / "package_skills")]
        assert (root / "package_skills" / "review_playbook" / "SKILL.md").is_file()


@pytest.mark.asyncio
async def test_unknown_builtin_rail_in_a_package_declaration_is_rejected(tmp_path: Path) -> None:
    package_root = tmp_path / "pkg"
    bus = await _bus()
    _install(
        bus,
        "acme.review",
        root=package_root,
        add=[_write_review_package(package_root, rails=[{"type": "core.sys_operaton"}])],
    )

    composed = await compose_subagent_specs([_spec("browser_agent")], bus=bus, language="cn")

    assert _names(composed) == ["browser_agent"]


def test_faulty_package_spec_is_dropped_and_the_rest_still_build(counting_provider) -> None:
    provider_name, _ = counting_provider

    def exploding(kwargs, context):
        raise RuntimeError("cannot build")

    register_subagent_provider("test.subagent.exploding", exploding)
    try:
        specs = [
            _spec("browser_agent", origin=PRESET_ORIGIN),
            _spec("broken_agent", origin="package:pkg.a", factory_name="test.subagent.exploding"),
            # The provider names the config itself, so the declared name is not what gets built.
            _spec(
                "renamed_agent",
                origin="package:pkg.a",
                factory_name=provider_name,
                factory_kwargs={"name": "browser_agent"},
            ),
            _spec("review_agent", origin="package:pkg.a"),
        ]

        configs = build_composed_subagents(specs, parent_model=None, language="cn")
    finally:
        _SUBAGENT_PROVIDER_REGISTRY.pop("test.subagent.exploding", None)

    assert [config.agent_card.name for config in configs] == ["browser_agent", "review_agent"]


def test_failing_preset_spec_still_fails_the_build() -> None:
    def exploding(kwargs, context):
        raise RuntimeError("cannot build")

    register_subagent_provider("test.subagent.exploding", exploding)
    try:
        with pytest.raises(RuntimeError, match="cannot build"):
            build_composed_subagents(
                [_spec("browser_agent", factory_name="test.subagent.exploding")],
                parent_model=None,
                language="cn",
            )
    finally:
        _SUBAGENT_PROVIDER_REGISTRY.pop("test.subagent.exploding", None)


@pytest.mark.asyncio
async def test_deep_agent_spec_is_composed_through_the_context_bus() -> None:
    bus = await _bus()
    _install(bus, "acme.review", remove={"research_agent"}, add=[_spec("review_agent")])
    spec = DeepAgentSpec(subagents=[_spec("research_agent"), _spec("browser_agent")])

    composed = await compose_deep_agent_spec(spec, BuildContext(language="cn", extension_bus=bus))

    assert _names(composed.subagents) == ["browser_agent", "review_agent"]
    assert _names(spec.subagents) == ["research_agent", "browser_agent"]


@pytest.mark.asyncio
async def test_deep_agent_spec_without_a_bus_is_returned_unchanged() -> None:
    spec = DeepAgentSpec(subagents=[_spec("research_agent")])

    assert await compose_deep_agent_spec(spec, BuildContext(language="cn")) is spec
    assert await compose_deep_agent_spec(spec, None) is spec


@pytest.mark.asyncio
async def test_roster_events_are_independent_and_empty_by_default() -> None:
    bus = await _bus()
    async def roster():
        return _names(await compose_subagent_specs([_spec("browser_agent")], bus=bus, language="cn"))

    assert await roster() == ["browser_agent"]
    remove_id, add_id = _install(bus, "acme", remove=["browser_agent"], add=[_spec("review_agent")])
    assert await roster() == ["review_agent"]
    bus.unregister_event_handler(remove_id)
    assert await roster() == ["browser_agent", "review_agent"]
    bus.unregister_event_handler(add_id)
    assert await roster() == ["browser_agent"]


@pytest.mark.asyncio
async def test_roster_event_inputs_are_not_interchangeable() -> None:
    bus = await _bus()
    dispose = SubagentDisposeInput("cn")
    register = SubagentRegisterInput("cn", ())
    for event in (Event(SUBAGENT_REGISTER, dispose), Event(SUBAGENT_DISPOSE, register)):
        with pytest.raises(ValidationError) as error:
            await bus.trigger(event)
        assert error.value.status == StatusCode.EVENTS_PAYLOAD_INVALID


@pytest.mark.asyncio
async def test_register_can_populate_an_empty_roster() -> None:
    bus = await _bus()
    _install(bus, "acme", add=[_spec("review")])

    composed = await compose_subagent_specs(None, bus=bus, language="en")

    assert _names(composed) == ["review"]
    assert composed[0].origin == "package:acme"


@pytest.mark.asyncio
async def test_dispose_precedes_register_even_when_registered_last() -> None:
    bus = await _bus()
    events = []

    async def observe(event, ops, next_handler):
        events.append((event.event_type, getattr(event.event_input, "names", None)))
        return await next_handler(event)

    for event_type in (SUBAGENT_REGISTER, SUBAGENT_DISPOSE):
        bus.register_event_handler(event_type, observe, {}, HandlerLevel.USER)
    _install(bus, "acme", add=[_spec("review")])
    _install(bus, "acme", remove=["review", "expert"])
    roster = [_spec("review"), _spec("expert", origin="package:other")]

    composed = await compose_subagent_specs(roster, bus=bus, language="en")

    assert events == [(SUBAGENT_DISPOSE, None), (SUBAGENT_REGISTER, ("expert",))]
    assert [(s.agent_card.name, s.origin) for s in composed] == [
        ("expert", "package:other"), ("review", "package:acme"),
    ]


@pytest.mark.asyncio
async def test_reserved_name_is_occupied_for_registration_but_never_offered_for_disposal() -> None:
    bus = await _bus()
    events = []
    offered = []

    async def dispose(event, ops, next_handler):
        events.append(event.event_input)
        output = await next_handler(event)
        offered.extend(_names(output.subagents))
        for spec in output.subagents:
            if spec.agent_card.name == "plan":
                output.subagents.remove(spec)
                break
        return output

    async def register(event, ops, next_handler):
        events.append(event.event_input)
        output = await next_handler(event)
        output.subagents.extend([_spec("deferred"), _spec("review")])
        return output

    bus.register_event_handler(SUBAGENT_DISPOSE, dispose, {}, HandlerLevel.USER)
    bus.register_event_handler(SUBAGENT_REGISTER, register, {}, HandlerLevel.USER)
    result = await compose_subagent_specs([_spec("plan")], bus=bus, language="en", reserved_names=("deferred",))

    assert offered == ["plan"]
    assert events == [SubagentDisposeInput("en"), SubagentRegisterInput("en", ("deferred",))]
    assert _names(result) == []  # Reject the entire batch containing a reserved name.


@pytest.mark.asyncio
async def test_missing_registration_keeps_disposals_from_both_packages(tmp_path: Path) -> None:
    bus = await _bus()
    _install(bus, "bad", root=tmp_path, remove=["old", "shared"], add=["missing"])
    _install(bus, "good", remove=["remove", "shared"], add=[_spec("new")])

    roster = [_spec("old"), _spec("remove"), _spec("shared")]
    composed = await compose_subagent_specs(roster, bus=bus, language="en")

    assert _names(composed) == ["new"]
    assert composed[0].origin == "package:good"


@pytest.mark.asyncio
async def test_failed_registration_only_drops_its_own_batch() -> None:
    bus = await _bus()
    _install(bus, "acme", remove=["plan"], add=[_spec("plan"), _spec("plan")])
    _install(bus, "acme", add=[_spec("review")])

    composed = await compose_subagent_specs([_spec("plan")], bus=bus, language="en")

    assert _names(composed) == ["review"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_event", [SUBAGENT_DISPOSE, SUBAGENT_REGISTER])
@pytest.mark.parametrize("invalid_output", [False, True])
async def test_event_failure_preserves_the_other_event(failed_event: str, invalid_output: bool) -> None:
    bus = await _bus()
    _install(bus, "acme", remove=["plan"], add=[_spec("review")])
    calls = []

    async def trigger(event, *, trigger_context):
        calls.append((event.event_type, getattr(event.event_input, "names", None)))
        if event.event_type == failed_event:
            if invalid_output:
                return None
            raise RuntimeError("event failed")
        return await bus.trigger(event, trigger_context=trigger_context)

    composed = await compose_subagent_specs(
        [_spec("plan"), _spec("other")], bus=SimpleNamespace(trigger=trigger), language="en",
    )

    remaining = ("plan", "other") if failed_event == SUBAGENT_DISPOSE else ("other",)
    assert calls == [(SUBAGENT_DISPOSE, None), (SUBAGENT_REGISTER, remaining)]
    expected = [*remaining, "review"] if failed_event == SUBAGENT_DISPOSE else list(remaining)
    assert _names(composed) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("cancelled_event", [SUBAGENT_DISPOSE, SUBAGENT_REGISTER])
async def test_event_cancellation_stops_composition(cancelled_event: str) -> None:
    bus = await _bus()

    async def cancel(event, ops, next_handler):
        raise asyncio.CancelledError

    bus.register_event_handler(cancelled_event, cancel, {}, HandlerLevel.USER)
    with pytest.raises(asyncio.CancelledError):
        await compose_subagent_specs([_spec("plan")], bus=bus, language="en")


@pytest.mark.asyncio
async def test_custom_disposal_cannot_delete_a_package_spec() -> None:
    bus = await _bus()

    async def dispose(event, ops, next_handler):
        output = await next_handler(event)
        for spec in output.subagents:
            if spec.agent_card.name == "other":
                output.subagents.remove(spec)
                break
        return output

    bus.register_event_handler(SUBAGENT_DISPOSE, dispose, {}, HandlerLevel.USER)
    other = _spec("other", origin="package:b")
    assert _names(await compose_subagent_specs([_spec("plan"), other], bus=bus, language="en")) == ["plan", "other"]


def test_name_conflict_on_bind_reports_who_owns_the_name() -> None:
    bound = SubAgentConfig(
        agent_card=AgentCard(id="review_agent", name="review_agent"),
        system_prompt="from a package",
        origin="package:acme.review",
    )
    agent = SimpleNamespace(deep_config=SimpleNamespace(subagents=[bound]))
    incoming = SubAgentConfig(
        agent_card=AgentCard(id="review_agent", name="review_agent"),
        system_prompt="from an expert",
    )

    with pytest.raises(ValueError, match=r"Subagent already bound: review_agent \(origin: package:acme\.review\)"):
        _bind_subagent(agent, incoming)


def test_expert_template_subagents_are_marked_with_the_expert_package() -> None:
    expert = AgentTemplateSpec(
        agent_card=AgentCard(id="code_expert", name="code_expert"),
        subagents=[AgentTemplateSpec(agent_card=AgentCard(id="review_agent", name="review_agent"))],
    )
    ctx = BuildContext(language="cn", extras={"_parent_model": object()})

    parts = resolve_agent_template_parts(expert, ctx)

    assert [config.origin for config in parts.subagents] == ["package:code_expert"]
    agent = SimpleNamespace(deep_config=SimpleNamespace(subagents=parts.subagents))
    with pytest.raises(ValueError, match=r"Subagent already bound: review_agent \(origin: package:code_expert\)"):
        _bind_subagent(
            agent,
            SubAgentConfig(agent_card=AgentCard(id="review_agent", name="review_agent"), system_prompt="another"),
        )


@pytest.mark.asyncio
async def test_lazy_roster_and_handler_rollback() -> None:
    bus = await _bus()
    calls = []

    async def declare():
        calls.append("declare")
        return [_spec("plan"), _spec("keep")]

    async def remove(event, ops, next_handler):
        calls.append("enter")
        out = await next_handler(event)
        assert isinstance(out, SubagentOutput)
        for spec in out.subagents:
            if spec.agent_card.name == "plan":
                out.subagents.remove(spec)
                break
        return out

    async def broken(event, ops, next_handler):
        output = await next_handler(event)
        output.subagents[0].agent_card.name = "leaked"
        output.subagents.append(_spec("unexpected"))
        raise ValueError("edit failed")

    # Two handlers target the same preset. The second removal should be a no-op.
    for _ in range(2):
        bus.register_event_handler(SUBAGENT_DISPOSE, remove, {})
    bus.register_event_handler(SUBAGENT_REGISTER, broken, {})
    _install(bus, "ok", add=[_spec("review")])
    result = await compose_subagent_specs(bus=bus, language="cn", load_initial=declare)
    assert calls == ["enter", "enter", "declare"]
    assert _names(result) == ["keep", "review"]
    assert result[-1].origin == "package:ok"


@pytest.mark.asyncio
async def test_declaration_failure_is_not_replayed() -> None:
    bus = await _bus()
    attempts = []

    async def fail():
        attempts.append(1)
        raise RuntimeError("builder failed")

    with pytest.raises(RuntimeError, match="builder failed"):
        await compose_subagent_specs(bus=bus, language="cn", load_initial=fail)
    assert attempts == [1]


@pytest.mark.asyncio
async def test_direct_spec_package_paths_and_skills(tmp_path: Path) -> None:
    bus = await _bus()
    root = tmp_path / "plugin"
    skills = [root / "skills" / name for name in ("review", "checklist")]
    for skill in skills:
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text(skill.name)
    (root / "rail.py").touch()
    (tmp_path / "outside.py").touch()
    spec = _spec(
        "review",
        skills=["skills/review", "ordinary", "skills/checklist", "another"],
        rails=[RailSpec(type="harness.rail.file", params={"file_path": "rail.py", "class_name": "Review"})],
    )

    async def add(event, ops, next_handler):
        output = await next_handler(event)
        output.subagents.append(spec)
        return output

    bus.register_event_handler(SUBAGENT_REGISTER, add, {}, package_metadata=PackageMetadata(package_id="p", root=root))
    child, = await compose_subagent_specs(bus=bus, language="cn")
    assert child.origin == "package:p"
    assert child.rails[0].params["file_path"] == str((root / "rail.py").resolve())
    assert child.rails[1].params["skill_dirs"] == [str(skill.resolve()) for skill in skills]
    assert child.skills == ["ordinary", "another"]
    spec.skills.append("skills/review")
    assert await compose_subagent_specs(bus=bus, language="cn") == []
    spec.skills.pop()
    assert spec.origin is None and spec.rails[0].params["file_path"] == "rail.py"
    spec.rails[0].params["file_path"] = "../outside.py"
    assert await compose_subagent_specs(bus=bus, language="cn") == []


@pytest.mark.asyncio
async def test_duplicate_in_one_registration_rejects_only_that_batch() -> None:
    bus = await _bus()
    _install(bus, "bad", add=[_spec("first"), _spec("twice"), _spec("twice")])
    _install(bus, "ok", add=[_spec("independent")])
    result = await compose_subagent_specs([_spec("preset")], bus=bus, language="cn")
    assert _names(result) == ["preset", "independent"]


@pytest.mark.asyncio
async def test_revalidation_preserves_generated_card_identity_semantics() -> None:
    bus = await _bus()
    spec = SubAgentSpec(agent_card=AgentCard(name="review"), system_prompt="Review")
    _install(bus, "one", add=[spec])
    added, = await compose_subagent_specs(bus=bus, language="cn")
    assert "id" not in added.agent_card.model_fields_set
    assert added.agent_card.id == spec.agent_card.id
    assert added is not spec and spec.origin is None
