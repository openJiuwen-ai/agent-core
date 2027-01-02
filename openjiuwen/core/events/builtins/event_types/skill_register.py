# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""The ``skill.register`` event for read-only extension skill directory contributions."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from openjiuwen.core.events.event_next import EventNext
from openjiuwen.core.events.ops import EventHandlerOps
from openjiuwen.core.events.types import Event, MatchPattern

if TYPE_CHECKING:
    from openjiuwen.core.events.bus import ExtensionEventBus

SKILL_REGISTER = "skill.register"
_MATCHABLE_FIELDS = frozenset({"language", "mode", "role"})


@dataclass(frozen=True, slots=True)
class SkillDirEntry:
    """Single skill directory contributed by an extension package."""

    path: str
    package_root: str
    origin: str = "extension"


@dataclass(frozen=True, slots=True)
class SkillRegisterInput:
    """Read-only snapshot of host skill directories and invocation context."""

    existing_dirs: tuple[str, ...]
    language: str
    mode: str | None = None
    role: str | None = None
    session_id: str | None = None


@dataclass(frozen=True, slots=True)
class SkillRegisterOutput:
    """Extension-contributed skill directories to prepend before host roots."""

    dirs: tuple[SkillDirEntry, ...] = ()


def _non_empty_str(value: object) -> bool:
    return isinstance(value, str) and bool(value)


def _optional_str(value: object) -> bool:
    return value is None or isinstance(value, str)


def _valid_input(value: object) -> bool:
    return (
        isinstance(value, SkillRegisterInput)
        and isinstance(value.existing_dirs, tuple)
        and all(_non_empty_str(item) for item in value.existing_dirs)
        and isinstance(value.language, str)
        and _optional_str(value.mode)
        and _optional_str(value.role)
        and _optional_str(value.session_id)
    )


def _valid_entry(value: object) -> bool:
    return (
        isinstance(value, SkillDirEntry)
        and _non_empty_str(value.path)
        and _non_empty_str(value.package_root)
        and _non_empty_str(value.origin)
    )


def _valid_output(value: object) -> bool:
    return (
        isinstance(value, SkillRegisterOutput)
        and isinstance(value.dirs, tuple)
        and all(_valid_entry(entry) for entry in value.dirs)
    )


def _match_pattern(event_input: object, match_pattern: MatchPattern) -> bool:
    """Match an empty pattern or a subset of ``language``, ``mode``, and ``role``."""
    if not match_pattern:
        return True
    if not isinstance(event_input, SkillRegisterInput) or not isinstance(match_pattern, Mapping):
        return False
    for key, expected in match_pattern.items():
        if key not in _MATCHABLE_FIELDS:
            return False
        if getattr(event_input, key) != expected:
            return False
    return True


async def _register(event: Event, ops: EventHandlerOps | None, event_next: EventNext) -> SkillRegisterOutput:
    del event, ops, event_next
    return SkillRegisterOutput()


def register(bus: ExtensionEventBus) -> None:
    """Register the ``skill.register`` event type with a no-op CORE handler."""
    bus.register_event_type(
        SKILL_REGISTER,
        _match_pattern,
        _register,
        input_validator=_valid_input,
        output_validator=_valid_output,
    )
