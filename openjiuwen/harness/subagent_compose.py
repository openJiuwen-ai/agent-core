# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Apply subagent.dispose and subagent.register before building a DeepAgent.

Both events contribute changes to a fresh roster. The host owns the final
merge, so a registration cannot remove presets and a disposal cannot add specs.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import fields
from pathlib import Path
from typing import TYPE_CHECKING, Any

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import build_error
from openjiuwen.core.common.logging import logger
from openjiuwen.core.events.builtins.event_types.subagent_events import (
    SUBAGENT_DISPOSE,
    SUBAGENT_REGISTER,
    SubagentDisposeInput,
    SubagentOutput,
    SubagentRegisterInput,
    SubagentRequest,
    valid_names,
)
from openjiuwen.core.events.ops import EventHandlerOps
from openjiuwen.core.events.types import Event
from openjiuwen.harness.schema.build_context import extension_bus as get_extension_bus
from openjiuwen.harness.schema.config import SubAgentConfig
from openjiuwen.harness.schema.deep_agent_spec import SubAgentSpec

if TYPE_CHECKING:
    from openjiuwen.core.foundation.llm import Model
    from openjiuwen.core.sys_operation import SysOperation
    from openjiuwen.harness.schema.build_context import BuildContext
    from openjiuwen.harness.schema.deep_agent_spec import DeepAgentSpec

PRESET_ORIGIN = "preset"
"""Origin of a sub-agent the host declares itself."""

PACKAGE_ORIGIN_PREFIX = "package:"
"""Origin prefix of a sub-agent added by an extension package."""

_UNKNOWN_PACKAGE_ORIGIN = "extension"


def _is_preset(origin: str | None) -> bool:
    return origin is None or origin == PRESET_ORIGIN


def _registration_key(config: SubAgentConfig) -> tuple:
    """Compare effective declarations, before agent.register transforms them."""
    from openjiuwen.harness.rails.sys_operation_rail import SysOperationRail

    card = config.agent_card
    # A new card without an explicit ID gets a UUID on every build.
    if "id" not in card.model_fields_set:
        card = card.model_copy(update={"id": ""})
    capabilities = config.declared_capabilities
    if capabilities is None:
        # A provider can read settings from its host context. Its factory
        # name/kwargs alone cannot tell us whether the result changed.
        rails = None if config.rails is None else [
            rail.subagent_registration_key() if isinstance(rail, SysOperationRail) else rail
            for rail in config.rails
        ]
        capabilities = (config.tools, rails, config.model)
    values = tuple(
        getattr(config, field.name) for field in fields(config)
        if field.compare and field.name not in {"agent_card", "tools", "rails", "model"}
    )
    return card, capabilities, values


def same_subagent_declaration(left: SubAgentConfig, right: SubAgentConfig | None) -> bool:
    return left is right or (right is not None and _registration_key(left) == _registration_key(right))


def resolve_extension_operation(config: SubAgentConfig, parent: SysOperation | None) -> SysOperation | None:
    """Scope an explicit local workspace without widening the parent policy."""
    if config.sys_operation is not None:
        return config.sys_operation
    if config.workspace is None or parent is None:
        return parent

    from openjiuwen.core.sys_operation import SysOperation, SysOperationCard
    from openjiuwen.core.sys_operation.local.fs_operation import FsOperation

    policy = parent.work_config
    if policy is None:
        # Never turn a remote sandbox into local host access.
        raise build_error(
            StatusCode.DEEPAGENT_CONFIG_PARAM_ERROR,
            error_msg="An explicit sandbox workspace requires a matching sys_operation",
        )
    root = Path(config.workspace.root_path).expanduser().resolve()
    if policy.restrict_to_sandbox and not any(
        root.is_relative_to(Path(path).expanduser().resolve()) for path in FsOperation.sandbox_roots(policy)
    ):
        raise build_error(
            StatusCode.DEEPAGENT_CONFIG_PARAM_ERROR,
            error_msg="Subagent workspace is outside the parent sandbox",
        )
    local = policy.model_copy(deep=True, update={"restrict_to_sandbox": True, "sandbox_root": [str(root)]})
    return SysOperation(SysOperationCard(work_config=local))


async def _dispatch(bus: Any, event_type: str, request: SubagentRequest) -> tuple[SubAgentSpec, ...]:
    try:
        output = await bus.trigger(Event(event_type, request.input), trigger_context=request)
        if output is None or output is not request.output:
            raise ValueError("Invalid subagent output")
        return tuple(output.subagents)
    except Exception as error:
        if request.initial is None and request.load_initial is None:
            raise  # A failed host builder must neither be replayed nor hidden.
        logger.error("Skipping %s: %s", event_type, error)
        return await request.initial_specs()


async def compose_subagent_specs(
    specs: Sequence[SubAgentSpec] | None = None,
    *,
    bus: Any,
    language: str,
    reserved_names: Sequence[str] = (),
    load_initial: Callable[[], Awaitable[Sequence[SubAgentSpec]]] | None = None,
) -> list[SubAgentSpec]:
    """Declare presets in dispose CORE and pass its result to register CORE.

    A caller supplying an explicit list (even an empty one) overrides the
    loader. The host may reserve late-bound names while declaring the roster.
    """
    async def initial() -> Sequence[SubAgentSpec]:
        items = await load_initial() if specs is None and load_initial is not None else specs
        return items or ()

    if bus is None:
        return list(await initial())

    async def presets() -> tuple[SubAgentSpec, ...]:
        return tuple(
            spec if spec.origin is not None else spec.model_copy(update={"origin": PRESET_ORIGIN})
            for spec in await initial()
        )

    dispose = SubagentRequest(SubagentDisposeInput(language), load_initial=presets)
    remaining = await _dispatch(bus, SUBAGENT_DISPOSE, dispose)
    names = tuple(s.agent_card.name for s in remaining)
    if not valid_names(names):
        return list(specs) if specs is not None else list(remaining)
    occupied = tuple(dict.fromkeys((*names, *reserved_names)))
    register = SubagentRequest(SubagentRegisterInput(language, occupied), initial=remaining)
    final = await _dispatch(bus, SUBAGENT_REGISTER, register)
    if len(dispose.initial) != len(remaining) or len(final) != len(remaining):
        added = [s.agent_card.name for s in final[len(remaining):]]
        removed = {s.agent_card.name for s in dispose.initial}.difference(names)
        logger.info("Sub-agent roster updated: added=%s removed=%s", added, sorted(removed))
    return list(final)


async def validate_subagent_edit(
    event: Event, ops: EventHandlerOps | None, before: list[SubAgentSpec], after: list[SubAgentSpec],
) -> list[SubAgentSpec]:
    """Accept one handler's entire edit or leave its downstream roster intact."""
    if not all(isinstance(item, SubAgentSpec) for item in after):
        raise TypeError("Expected SubAgentSpec declarations")
    if event.event_type == SUBAGENT_DISPOSE:
        kept = {item.agent_card.name for item in after}
        expected = [s for s in before if not _is_preset(s.origin) or s.agent_card.name in kept]
        if after != expected:
            raise ValueError("subagent.dispose can only remove presets")
        return expected

    if after[:len(before)] != before:
        raise ValueError("subagent.register can only append declarations")
    taken = set(event.event_input.names)
    taken.update(s.agent_card.name for s in before)
    metadata = ops.package_metadata if ops is not None else None
    package_id = metadata.package_id if metadata is not None else None
    origin = f"{PACKAGE_ORIGIN_PREFIX}{package_id}" if package_id else _UNKNOWN_PACKAGE_ORIGIN
    added = []
    for item in after[len(before):]:
        name = item.agent_card.name
        if not isinstance(name, str) or not name.strip() or name in taken:
            raise ValueError(f"Empty or duplicate sub-agent name: {name!r}")
        taken.add(name)
        checked = SubAgentSpec.model_validate(item.model_dump(round_trip=True, warnings="error"), strict=True)
        if checked.max_iterations is not None and checked.max_iterations <= 0:
            raise ValueError(f"Invalid max_iterations for {name}")
        if "id" not in item.agent_card.model_fields_set:
            # Keep generated IDs out of the reload comparison key.
            checked.agent_card.model_fields_set.discard("id")
        checked.origin = origin
        added.append(checked)
    if any(item.rails or item.tools or item.skills for item in added):
        from openjiuwen.harness.resources.extension_resolver import bind_subagent_resources

        await asyncio.to_thread(bind_subagent_resources, added, metadata.root if metadata else None)
    return [*before, *added]


async def compose_deep_agent_spec(
    spec: "DeepAgentSpec",
    context: "BuildContext | None" = None,
) -> "DeepAgentSpec":
    """Return ``spec`` with its sub-agents composed through the context's bus.

    Await this right before ``spec.build(context)`` / ``spec.resolve_parts(context)``.
    The given spec is not modified; without a bus in ``context`` it is returned as is.
    """
    bus = get_extension_bus(context)
    if bus is None:
        return spec

    from openjiuwen.harness.prompts import resolve_language

    composed = await compose_subagent_specs(
        spec.subagents,
        bus=bus,
        language=resolve_language(spec.language),
    )
    return spec.model_copy(update={"subagents": composed or None})


def build_composed_subagents(
    specs: Sequence[SubAgentSpec],
    *,
    parent_model: "Model | None",
    language: str,
    context: "BuildContext | None" = None,
) -> list[Any]:
    """Build a composed roster into sub-agent configs.

    Preset specs build exactly as before: a failure propagates and a provider
    may return several configs. A spec added by a package must build into one
    config carrying the spec's own name; otherwise only that spec is dropped
    and logged.
    """
    built: list[Any] = []
    for spec in specs:
        if _is_preset(spec.origin):
            built.extend(_as_list(spec.build(parent_model=parent_model, language=language, context=context)))
            continue

        name = spec.agent_card.name
        try:
            items = _as_list(spec.build(parent_model=parent_model, language=language, context=context))
        except Exception as error:
            logger.error("Dropping sub-agent %s from %s: build failed: %s", name, spec.origin, error)
            continue
        if len(items) != 1 or not isinstance(items[0], SubAgentConfig):
            logger.error(
                "Dropping sub-agent %s from %s: expected one SubAgentConfig, got %s item(s)",
                name,
                spec.origin,
                len(items),
            )
            continue
        built_name = items[0].agent_card.name
        if built_name != name:
            logger.error(
                "Dropping sub-agent %s from %s: it was built as %s",
                name,
                spec.origin,
                built_name,
            )
            continue
        built.append(items[0])
    return built


def _as_list(built: Any) -> list[Any]:
    if built is None:
        return []
    if isinstance(built, list):
        return [item for item in built if item is not None]
    return [built]


__all__ = [
    "PACKAGE_ORIGIN_PREFIX",
    "PRESET_ORIGIN",
    "SubagentOutput",
    "build_composed_subagents",
    "compose_deep_agent_spec",
    "compose_subagent_specs",
]
