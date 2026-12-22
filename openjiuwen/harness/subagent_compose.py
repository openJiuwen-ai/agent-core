# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Apply subagent.dispose and subagent.register before building a DeepAgent.

Both events contribute changes to a fresh roster. The host owns the final
merge, so a registration cannot remove presets and a disposal cannot add specs.
"""

from __future__ import annotations

import asyncio
from collections.abc import Collection, Sequence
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
    SubagentDisposeOutput,
    SubagentRegisterInput,
    SubagentRegisterOutput,
)
from openjiuwen.core.events.event_next import EventNext
from openjiuwen.core.events.ops import EventHandlerOps
from openjiuwen.core.events.protocol import EventHandler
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


async def compose_subagent_specs(
    specs: Sequence[SubAgentSpec] | None,
    *,
    bus: Any,
    language: str,
    reserved_names: Sequence[str] = (),
) -> list[SubAgentSpec]:
    """Return the sub-agent roster after extension packages changed it.

    Call this before building any spec. Specs without an origin are the host's
    own and are marked ``preset``. Each event contributes independently. A
    failed event contributes no changes and leaves the other event in effect.

    Args:
        specs: The host's preset roster, one spec per sub-agent.
        bus: Extension event bus, or ``None`` when the host has none.
        language: Resolved language handed to the handlers.
        reserved_names: Names the host injects later. They are occupied for
            registration but are not part of the removable preset roster.

    Returns:
        The roster to build, in the order the handlers left it.
    """
    original = list(specs or ())
    if bus is None:
        return original

    roster = tuple(
        spec if spec.origin is not None else spec.model_copy(update={"origin": PRESET_ORIGIN})
        for spec in original
    )
    names = tuple(spec.agent_card.name for spec in roster)
    if not all(isinstance(name, str) and name for name in names) or len(set(names)) != len(names):
        logger.error("Invalid initial sub-agent names, keeping the original roster")
        return original

    presets = tuple(spec.agent_card.name for spec in roster if _is_preset(spec.origin))
    try:
        disposal = await bus.trigger(Event(SUBAGENT_DISPOSE, SubagentDisposeInput(language, presets)))
        if not isinstance(disposal, SubagentDisposeOutput):
            raise TypeError("subagent.dispose must yield a SubagentDisposeOutput")
        removed = disposal.names.intersection(presets)
    except Exception as error:
        logger.error("Skipping subagent.dispose: %s", error)
        removed = frozenset()

    composed = [spec for spec in roster if spec.agent_card.name not in removed]
    occupied = tuple(dict.fromkeys([spec.agent_card.name for spec in composed] + list(reserved_names)))
    try:
        registration = await bus.trigger(Event(SUBAGENT_REGISTER, SubagentRegisterInput(language, occupied)))
        if not isinstance(registration, SubagentRegisterOutput):
            raise TypeError("subagent.register must yield a SubagentRegisterOutput")
    except Exception as error:
        logger.error("Skipping subagent.register: %s", error)
        registration = SubagentRegisterOutput()

    retained = set(occupied)
    added = []
    for spec in registration.specs:
        name = spec.agent_card.name
        if name in retained:
            logger.error("Cannot register duplicate sub-agent %s from %s", name, spec.origin)
            continue
        if _is_preset(spec.origin):
            spec = spec.model_copy(update={"origin": _UNKNOWN_PACKAGE_ORIGIN})
        composed.append(spec)
        retained.add(name)
        added.append(name)
    if removed or added:
        logger.info("Sub-agent roster updated: added=%s removed=%s", added, sorted(removed))
    return composed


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


def _package_origin(ops: EventHandlerOps | None) -> str:
    metadata = getattr(ops, "package_metadata", None)
    package_id = getattr(metadata, "package_id", None)
    return f"{PACKAGE_ORIGIN_PREFIX}{package_id}" if package_id else _UNKNOWN_PACKAGE_ORIGIN


def subagent_dispose_handler(remove: Collection[str]) -> EventHandler:
    """Request removal of named presets through ``subagent.dispose``."""
    if isinstance(remove, str):
        raise TypeError("remove must be a collection of sub-agent names")
    names = frozenset(remove)
    if not all(isinstance(name, str) and name for name in names):
        raise TypeError("remove must hold non-empty sub-agent names")

    async def handler(
        event: Event,
        ops: EventHandlerOps | None,
        next_handler: EventNext,
    ) -> SubagentDisposeOutput:
        output = await next_handler(event)
        if not isinstance(output, SubagentDisposeOutput):
            raise TypeError("subagent.dispose must yield a SubagentDisposeOutput")
        matches = names.intersection(event.event_input.names)
        if not matches:
            return output
        return SubagentDisposeOutput(names=output.names | matches)

    return handler


def subagent_register_handler(add: Sequence[SubAgentSpec | str]) -> EventHandler:
    """Register specs or package-relative .subagent.json directories via ``subagent.register``."""
    if isinstance(add, str):
        raise TypeError("add must be a sequence of specs or package-relative paths")
    additions = tuple(add)
    if not all(isinstance(item, SubAgentSpec) or (isinstance(item, str) and item) for item in additions):
        raise TypeError("add items must be SubAgentSpec or a non-empty package-relative path")

    async def handler(
        event: Event,
        ops: EventHandlerOps | None,
        next_handler: EventNext,
    ) -> SubagentRegisterOutput:
        output = await next_handler(event)
        if not isinstance(output, SubagentRegisterOutput):
            raise TypeError("subagent.register must yield a SubagentRegisterOutput")

        origin = _package_origin(ops)
        metadata = getattr(ops, "package_metadata", None)
        taken = set(event.event_input.names)
        taken.update(spec.agent_card.name for spec in output.specs)
        added: list[SubAgentSpec] = []
        try:
            for item in additions:
                if isinstance(item, str):
                    item = await asyncio.to_thread(
                        _load_packaged_spec,
                        getattr(metadata, "root", None),
                        item,
                        event.event_input.language,
                    )
                name = item.agent_card.name
                if not name or name in taken:
                    raise ValueError(f"empty or duplicate sub-agent name: {name!r}")
                taken.add(name)
                added.append(item.model_copy(update={"origin": origin}))
        except Exception as error:
            logger.error("Skipping subagent.register from %s: %s", origin, error)
            return output
        return SubagentRegisterOutput(specs=(*output.specs, *added))

    return handler


def _load_packaged_spec(package_root: Any, relative_path: str, language: str) -> SubAgentSpec:
    """Load one ``.subagent.json`` directory that must stay inside the package."""
    from openjiuwen.harness.resources.extension_resolver import load_subagent_spec

    if package_root is None:
        raise ValueError(f"cannot load sub-agent {relative_path!r}: the handler has no package root")
    root = Path(package_root).resolve()
    target = (root / relative_path).resolve()
    if not target.is_relative_to(root):
        raise ValueError(f"sub-agent path escapes the package root: {relative_path!r}")
    return load_subagent_spec(target, language=language, package_root=root)


def _as_list(built: Any) -> list[Any]:
    if built is None:
        return []
    if isinstance(built, list):
        return [item for item in built if item is not None]
    return [built]


__all__ = [
    "PACKAGE_ORIGIN_PREFIX",
    "PRESET_ORIGIN",
    "build_composed_subagents",
    "compose_deep_agent_spec",
    "compose_subagent_specs",
    "subagent_dispose_handler",
    "subagent_register_handler",
]
