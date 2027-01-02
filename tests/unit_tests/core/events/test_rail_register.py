# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Unit tests for the ``rail.register`` extension event contract and DeepAgent hooks."""

from __future__ import annotations

from dataclasses import replace

import pytest

from openjiuwen.core.events import Event, EventHandlerOps, EventNext, HandlerLevel
from openjiuwen.core.events.builtins.event_types.rail_register import (
    RAIL_REGISTER,
    RailEntry,
    RailRegisterInput,
    RailRegisterOutput,
    RailRegisterTriggerContext,
    build_rail_entries,
    validate_rail_entries,
)
from openjiuwen.core.single_agent.rail.base import AgentRail
from openjiuwen.harness.deep_agent import DeepAgent
from openjiuwen.harness.factory import create_deep_agent
from openjiuwen.harness.schema.config import DeepAgentConfig
from tests.unit_tests.core.events.conftest import (
    build_extension_bus,
    default_agent_options,
    fake_model,
)


class _RecordingRail(AgentRail):
    """Minimal test rail recording lifecycle calls and optional init failure."""

    def __init__(
        self,
        name: str,
        *,
        priority: int = 50,
        fail_on_init: bool = False,
        on_init_callback=None,
    ) -> None:
        super().__init__()
        self.name = name
        self.priority = priority
        self.fail_on_init = fail_on_init
        self.on_init_callback = on_init_callback
        self.init_calls = 0
        self.uninit_calls = 0
        self.residual_cleaned = False

    def init(self, agent) -> None:
        self.init_calls += 1
        if self.on_init_callback is not None:
            self.on_init_callback(agent, self)
        if self.fail_on_init:
            raise RuntimeError(f"{self.name} init boom")

    def uninit(self, agent) -> None:
        del agent
        self.uninit_calls += 1
        self.residual_cleaned = True


def _make_entry(rail: AgentRail, *, protected: bool = False) -> RailEntry:
    return RailEntry(
        name=rail.name,
        rail_type=type(rail).__name__,
        rail=rail,
        protected=protected,
    )


@pytest.mark.asyncio
async def test_rail_register_appends_multiple_custom_rails() -> None:
    """V-01: USER handler can append multiple custom rails preserving protected entries."""
    bus = await build_extension_bus()
    host_a = _RecordingRail("host_a", priority=90)
    host_b = _RecordingRail("host_b", priority=80)
    custom_1 = _RecordingRail("custom_1", priority=40)
    custom_2 = _RecordingRail("custom_2", priority=30)

    async def handler(event: Event, ops: EventHandlerOps | None, event_next: EventNext):
        del ops
        entries = list(event.event_input.rails)
        entries.append(_make_entry(custom_1, protected=False))
        entries.append(_make_entry(custom_2, protected=False))
        rewritten = replace(event.event_input, rails=tuple(entries))
        return await event_next(Event(event.event_type, rewritten))

    bus.register_event_handler(
        RAIL_REGISTER,
        handler,
        {"profile": "work", "phase": "init"},
        HandlerLevel.USER,
    )

    original = build_rail_entries([host_a, host_b], protected=True)
    result = await bus.trigger(
        Event(
            RAIL_REGISTER,
            RailRegisterInput(
                rails=original,
                phase="init",
                profile="work",
                mode="agent.work.normal",
            ),
        ),
        trigger_context=RailRegisterTriggerContext(agent=None, original_rails=original),
    )

    assert isinstance(result, RailRegisterOutput)
    assert [e.rail for e in result.rails] == [host_a, host_b, custom_1, custom_2]
    assert result.rails[0].protected is True
    assert result.rails[2].protected is False


@pytest.mark.asyncio
async def test_rail_register_chains_multiple_user_handlers() -> None:
    """V-02: Downstream USER handler can modify/remove upstream non-protected rails."""
    bus = await build_extension_bus()
    host = _RecordingRail("host")
    rail_a = _RecordingRail("rail_a")
    rail_b = _RecordingRail("rail_b")

    async def user1(event: Event, ops: EventHandlerOps | None, event_next: EventNext):
        del ops
        entries = (*event.event_input.rails, _make_entry(rail_a, protected=False))
        return await event_next(Event(event.event_type, replace(event.event_input, rails=entries)))

    async def user2(event: Event, ops: EventHandlerOps | None, event_next: EventNext):
        del ops
        filtered = tuple(e for e in event.event_input.rails if e.name != "rail_a")
        entries = (*filtered, _make_entry(rail_b, protected=False))
        return await event_next(Event(event.event_type, replace(event.event_input, rails=entries)))

    bus.register_event_handler(RAIL_REGISTER, user1, {"profile": "code"}, HandlerLevel.USER)
    bus.register_event_handler(RAIL_REGISTER, user2, {"profile": "code"}, HandlerLevel.USER)

    original = build_rail_entries([host], protected=True)
    result = await bus.trigger(
        Event(
            RAIL_REGISTER,
            RailRegisterInput(rails=original, phase="init", profile="code", mode="code"),
        ),
        trigger_context=RailRegisterTriggerContext(agent=None, original_rails=original),
    )

    assert isinstance(result, RailRegisterOutput)
    assert [e.rail for e in result.rails] == [host, rail_b]


@pytest.mark.asyncio
async def test_rail_register_rejects_removing_or_replacing_protected_rail() -> None:
    """V-03: Removing or replacing a protected host rail falls back fail-open to original."""
    bus = await build_extension_bus()
    host_a = _RecordingRail("host_a")
    host_b = _RecordingRail("host_b")
    impostor = _RecordingRail("host_a")

    async def drop_handler(event: Event, ops: EventHandlerOps | None, event_next: EventNext):
        del ops
        kept = tuple(e for e in event.event_input.rails if e.name != "host_a")
        return await event_next(Event(event.event_type, replace(event.event_input, rails=kept)))

    hid = bus.register_event_handler(RAIL_REGISTER, drop_handler, {}, HandlerLevel.USER)
    original = build_rail_entries([host_a, host_b], protected=True)
    event = Event(
        RAIL_REGISTER,
        RailRegisterInput(rails=original, phase="init", profile="work", mode="agent"),
    )
    res_drop = await bus.trigger(
        event,
        trigger_context=RailRegisterTriggerContext(agent=None, original_rails=original),
    )
    assert [e.rail for e in res_drop.rails] == [host_a, host_b]

    bus.unregister_event_handler(hid)

    async def replace_handler(event: Event, ops: EventHandlerOps | None, event_next: EventNext):
        del ops
        replaced = (
            _make_entry(impostor, protected=True),
            event.event_input.rails[1],
        )
        return await event_next(Event(event.event_type, replace(event.event_input, rails=replaced)))

    bus.register_event_handler(RAIL_REGISTER, replace_handler, {}, HandlerLevel.USER)
    res_replace = await bus.trigger(
        event,
        trigger_context=RailRegisterTriggerContext(agent=None, original_rails=original),
    )
    assert [e.rail for e in res_replace.rails] == [host_a, host_b]


def test_validate_rail_entries_rejects_invalid_and_duplicate() -> None:
    """V-04: validate_rail_entries rejects invalid types, duplicates, and reordering."""
    host_a = _RecordingRail("host_a")
    host_b = _RecordingRail("host_b")
    original = build_rail_entries([host_a, host_b], protected=True)

    ok_none, out_none, _ = validate_rail_entries(original, None)
    assert ok_none is False
    assert out_none is original

    ok_bad, out_bad, _ = validate_rail_entries(original, (object(),))
    assert ok_bad is False
    assert out_bad is original

    dup_entry = _make_entry(host_a, protected=True)
    ok_dup, out_dup, _ = validate_rail_entries(
        original,
        (original[0], dup_entry, original[1]),
    )
    assert ok_dup is False
    assert out_dup is original

    ok_order, out_order, _ = validate_rail_entries(
        original,
        (original[1], original[0]),
    )
    assert ok_order is False
    assert out_order is original


@pytest.mark.asyncio
async def test_rail_register_user_handler_exception_fails_open() -> None:
    """V-05: USER handler raising RuntimeError is skipped without blocking host rails."""
    bus = await build_extension_bus()
    host = _RecordingRail("host")

    async def boom_handler(event: Event, ops: EventHandlerOps | None, event_next: EventNext):
        del event, ops, event_next
        raise RuntimeError("boom")

    bus.register_event_handler(RAIL_REGISTER, boom_handler, {}, HandlerLevel.USER)
    original = build_rail_entries([host], protected=True)
    result = await bus.trigger(
        Event(
            RAIL_REGISTER,
            RailRegisterInput(rails=original, phase="init", profile="work", mode="agent"),
        ),
        trigger_context=RailRegisterTriggerContext(agent=None, original_rails=original),
    )
    assert [e.rail for e in result.rails] == [host]


@pytest.mark.asyncio
async def test_deep_agent_short_circuit_violation_falls_back(tmp_path) -> None:
    """V-06: Short-circuit USER handler violating protected rail is rejected by DeepAgent."""
    bus = await build_extension_bus()
    host_a = _RecordingRail("host_a", priority=80)
    host_b = _RecordingRail("host_b", priority=70)

    async def short_circuit(event: Event, ops: EventHandlerOps | None, event_next: EventNext):
        del ops, event_next
        kept = tuple(e for e in event.event_input.rails if e.name != "host_a")
        return RailRegisterOutput(rails=kept)

    bus.register_event_handler(RAIL_REGISTER, short_circuit, {"profile": "work"}, HandlerLevel.USER)

    agent = create_deep_agent(
        model=fake_model(),
        rails=[host_a, host_b],
        extension_bus=bus,
        rail_registration_mode="event",
        rail_registration_meta={"profile": "work", "mode": "agent.work.normal", "role": ""},
        **default_agent_options(tmp_path),
    )
    await agent.ensure_initialized()

    assert host_a.init_calls == 1
    assert host_b.init_calls == 1


@pytest.mark.asyncio
async def test_deep_agent_isolates_extension_rail_init_failure(tmp_path) -> None:
    """V-13 / INV-06: Failing extension rail inserted before host rails does not block host init."""
    bus = await build_extension_bus()
    host_after = _RecordingRail("host_after", priority=50)
    bad_rail = _RecordingRail("bad_ext", priority=99, fail_on_init=True)
    good_ext = _RecordingRail("good_ext", priority=40)

    async def handler(event: Event, ops: EventHandlerOps | None, event_next: EventNext):
        del ops
        entries = (
            _make_entry(bad_rail, protected=False),
            *event.event_input.rails,
            _make_entry(good_ext, protected=False),
        )
        return await event_next(Event(event.event_type, replace(event.event_input, rails=entries)))

    bus.register_event_handler(RAIL_REGISTER, handler, {"profile": "work"}, HandlerLevel.USER)

    agent = create_deep_agent(
        model=fake_model(),
        rails=[host_after],
        extension_bus=bus,
        rail_registration_mode="event",
        rail_registration_meta={"profile": "work", "mode": "agent.work.normal"},
        **default_agent_options(tmp_path),
    )
    await agent.ensure_initialized()

    assert bad_rail.init_calls == 1
    assert bad_rail.uninit_calls >= 1
    assert bad_rail.residual_cleaned is True
    assert host_after.init_calls == 1
    assert good_ext.init_calls == 1


@pytest.mark.asyncio
async def test_deep_agent_reload_idempotent_single_trigger(tmp_path) -> None:
    """V-14 / INV-07: apply_pending_rails_for_reload followed by ensure_initialized triggers once."""
    bus = await build_extension_bus()
    phases: list[str] = []
    host_init = _RecordingRail("host_init", priority=60)
    host_reload = _RecordingRail("host_reload", priority=60)
    ext_reload = _RecordingRail("ext_reload", priority=40)

    async def handler(event: Event, ops: EventHandlerOps | None, event_next: EventNext):
        del ops
        phases.append(event.event_input.phase)
        entries = list(event.event_input.rails)
        if event.event_input.phase == "reload":
            entries.append(_make_entry(ext_reload, protected=False))
        return await event_next(Event(event.event_type, replace(event.event_input, rails=tuple(entries))))

    bus.register_event_handler(RAIL_REGISTER, handler, {"profile": "work"}, HandlerLevel.USER)

    agent: DeepAgent = create_deep_agent(
        model=fake_model(),
        rails=[host_init],
        extension_bus=bus,
        rail_registration_mode="event",
        rail_registration_meta={"profile": "work", "mode": "agent.work.normal"},
        **default_agent_options(tmp_path),
    )
    await agent.ensure_initialized()
    assert phases == ["init"]

    new_cfg = replace(agent.deep_config, rails=[host_reload])
    agent.configure(new_cfg)
    added = await agent.apply_pending_rails_for_reload()
    assert id(ext_reload) in added
    assert ext_reload.init_calls == 1
    assert host_reload.init_calls == 0

    await agent.ensure_initialized()
    assert phases == ["init", "reload"]
    assert host_reload.init_calls == 1
    assert ext_reload.init_calls == 1


@pytest.mark.asyncio
async def test_deep_agent_matcher_filters_by_role_and_phase(tmp_path) -> None:
    """Matcher respects profile, mode, role, and phase fields."""
    bus = await build_extension_bus()
    calls: list[tuple[str, str, str]] = []
    host = _RecordingRail("host")

    async def leader_only(event: Event, ops: EventHandlerOps | None, event_next: EventNext):
        del ops
        inp = event.event_input
        calls.append((inp.profile, inp.role, inp.phase))
        return await event_next(event)

    bus.register_event_handler(
        RAIL_REGISTER,
        leader_only,
        {"profile": "team", "role": "leader", "phase": "init"},
        HandlerLevel.USER,
    )

    teammate_agent = create_deep_agent(
        model=fake_model(),
        rails=[host],
        extension_bus=bus,
        rail_registration_mode="event",
        rail_registration_meta={"profile": "team", "mode": "team", "role": "teammate"},
        **default_agent_options(tmp_path / "tm"),
    )
    await teammate_agent.ensure_initialized()
    assert calls == []

    leader_agent = create_deep_agent(
        model=fake_model(),
        rails=[_RecordingRail("host_leader")],
        extension_bus=bus,
        rail_registration_mode="event",
        rail_registration_meta={"profile": "team", "mode": "team", "role": "leader"},
        **default_agent_options(tmp_path / "ld"),
    )
    await leader_agent.ensure_initialized()
    assert calls == [("team", "leader", "init")]


def test_deep_agent_config_rejects_invalid_rail_registration_mode() -> None:
    """DeepAgentConfig validates rail_registration_mode values."""
    with pytest.raises(ValueError, match="rail_registration_mode"):
        DeepAgentConfig(rail_registration_mode="invalid")  # type: ignore[arg-type]


def test_validate_rail_entries_rejects_inplace_priority_mutation() -> None:
    """R-RISK-03: In-place priority mutation on a protected rail fails validation."""
    rail = _RecordingRail("host", priority=80)
    original = build_rail_entries([rail], protected=True)

    rail.priority = -100
    ok, validated, reason = validate_rail_entries(original, original)

    assert ok is False
    assert validated is original
    assert "mutated" in reason
    assert "priority" in reason


def test_validate_rail_entries_rejects_attr_add_delete_and_container_mutation() -> None:
    """R-RISK-03: Added, deleted, type-swapped, or container-mutated attrs fail validation."""
    rail = _RecordingRail("host", priority=1)
    rail.tags = ["a"]
    original = build_rail_entries([rail], protected=True)

    # Mutable container in-place append
    rail.tags.append("evil")
    ok_list, _, reason_list = validate_rail_entries(original, original)
    assert ok_list is False
    assert "tags" in reason_list
    rail.tags.pop()

    # Added attribute
    rail.injected = True
    ok_add, _, reason_add = validate_rail_entries(original, original)
    assert ok_add is False
    assert "injected" in reason_add
    del rail.injected

    # Deleted attribute
    del rail.name
    ok_del, _, reason_del = validate_rail_entries(original, original)
    assert ok_del is False
    assert "name" in reason_del
    rail.name = "host"

    # Type swap (bool vs int)
    rail.priority = True
    ok_bool, _, reason_bool = validate_rail_entries(original, original)
    assert ok_bool is False
    assert "priority" in reason_bool


@pytest.mark.asyncio
async def test_deep_agent_exposes_read_only_proxy_for_protected_rails(tmp_path) -> None:
    """R-RISK-03: Direct mutation via event.event_input.rails[i].rail is blocked by proxy."""
    bus = await build_extension_bus()
    host = _RecordingRail("host", priority=80)
    custom = _RecordingRail("custom", priority=50)
    saw_isinstance = False
    mutation_error: list[str] = []

    async def mutating_handler(event: Event, ops: EventHandlerOps | None, event_next: EventNext):
        nonlocal saw_isinstance
        del ops
        entry = event.event_input.rails[0]
        saw_isinstance = isinstance(entry.rail, AgentRail)
        try:
            entry.rail.priority = -100
        except AttributeError as exc:
            mutation_error.append(str(exc))
        entries = (*event.event_input.rails, _make_entry(custom, protected=False))
        return await event_next(Event(event.event_type, replace(event.event_input, rails=entries)))

    bus.register_event_handler(RAIL_REGISTER, mutating_handler, {"profile": "work"}, HandlerLevel.USER)

    agent = create_deep_agent(
        model=fake_model(),
        rails=[host],
        extension_bus=bus,
        rail_registration_mode="event",
        rail_registration_meta={"profile": "work", "mode": "agent.work.normal"},
        **default_agent_options(tmp_path),
    )
    await agent.ensure_initialized()

    assert saw_isinstance is True
    assert mutation_error and "read-only" in mutation_error[0]
    assert host.priority == 80
    assert host.init_calls == 1
    assert custom.init_calls == 1


@pytest.mark.asyncio
async def test_deep_agent_restores_protected_rail_after_closure_mutation(tmp_path) -> None:
    """R-RISK-03: External-reference mutation is detected, rejected, and rolled back before init."""
    bus = await build_extension_bus()
    init_order: list[str] = []

    class _OrderedRail(_RecordingRail):
        def init(self, agent) -> None:
            del agent
            self.init_calls += 1
            init_order.append(self.name)

    host = _OrderedRail("host", priority=80)
    host.tags = ["orig"]
    low_host = _OrderedRail("low_host", priority=50)
    unwanted_ext = _OrderedRail("unwanted_ext", priority=99)

    async def closure_tamper_handler(event: Event, ops: EventHandlerOps | None, event_next: EventNext):
        del ops
        # Bypass the read-only proxy using a captured reference to the host rail.
        host.priority = -100
        host.tags.append("tampered")
        host.evil_attr = "injected"
        entries = (*event.event_input.rails, _make_entry(unwanted_ext, protected=False))
        return await event_next(Event(event.event_type, replace(event.event_input, rails=entries)))

    bus.register_event_handler(
        RAIL_REGISTER,
        closure_tamper_handler,
        {"profile": "work"},
        HandlerLevel.USER,
    )

    agent = create_deep_agent(
        model=fake_model(),
        rails=[host, low_host],
        extension_bus=bus,
        rail_registration_mode="event",
        rail_registration_meta={"profile": "work", "mode": "agent.work.normal"},
        **default_agent_options(tmp_path),
    )
    await agent.ensure_initialized()

    assert host.priority == 80
    assert host.tags == ["orig"]
    assert not hasattr(host, "evil_attr")
    assert init_order == ["host", "low_host"]
    assert unwanted_ext.init_calls == 0
