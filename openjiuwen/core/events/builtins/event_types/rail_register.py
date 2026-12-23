# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""The ``rail.register`` event for extending candidate agent rails before init."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Literal

from openjiuwen.core.common.logging import logger
from openjiuwen.core.events.event_next import EventNext
from openjiuwen.core.events.ops import EventHandlerOps
from openjiuwen.core.events.types import Event, MatchPattern

if TYPE_CHECKING:
    from openjiuwen.core.events.bus import ExtensionEventBus

RAIL_REGISTER = "rail.register"
_MATCHABLE_FIELDS = frozenset({"phase", "profile", "mode", "role"})
_VALID_PHASES = frozenset({"init", "reload"})
_VALID_PROFILES = frozenset({"work", "code", "team", "team_code", "design"})
_MISSING = object()
_SIMPLE_SCALAR_TYPES = (type(None), bool, int, float, str, bytes)
_MAX_SNAPSHOT_DEPTH = 4


def _snapshot_value(value: object, depth: int = 0) -> Any:
    """Build a comparable immutable snapshot for tamper detection."""
    if value is _MISSING:
        return ("missing",)
    if isinstance(value, _SIMPLE_SCALAR_TYPES):
        if isinstance(value, float) and math.isnan(value):
            return ("nan", float)
        return ("scalar", type(value), value)
    if depth >= _MAX_SNAPSHOT_DEPTH:
        return ("identity", id(value), type(value))
    if isinstance(value, tuple):
        return ("tuple", tuple(_snapshot_value(item, depth + 1) for item in value))
    if isinstance(value, list):
        return ("list", tuple(_snapshot_value(item, depth + 1) for item in value))
    if isinstance(value, frozenset):
        items = [_snapshot_value(item, depth + 1) for item in value]
        return ("frozenset", tuple(sorted(items, key=repr)))
    if isinstance(value, set):
        return ("set", tuple(sorted((repr(item), type(item).__qualname__, id(item)) for item in value)))
    if isinstance(value, dict):
        if all(isinstance(k, (str, int, bool, bytes, tuple)) for k in value):
            return (
                "dict",
                tuple(
                    (type(k), k, _snapshot_value(v, depth + 1))
                    for k, v in value.items()
                ),
            )
        return ("identity", id(value), type(value))
    return ("identity", id(value), type(value))


def _collect_slot_names(cls: type) -> tuple[str, ...]:
    names: list[str] = []
    seen: set[str] = set()
    for base in cls.__mro__:
        raw_slots = base.__dict__.get("__slots__")
        if not raw_slots:
            continue
        if isinstance(raw_slots, str):
            candidates = (raw_slots,)
        else:
            candidates = tuple(raw_slots)
        for slot in candidates:
            if slot in ("__dict__", "__weakref__") or slot in seen:
                continue
            seen.add(slot)
            names.append(slot)
    return tuple(names)


def capture_rail_state(rail: object) -> tuple[tuple[str, Any], ...]:
    """Capture an immutable state snapshot of a protected rail instance."""
    items: list[tuple[str, Any]] = []
    for key in ("name", "priority"):
        try:
            val = getattr(rail, key, _MISSING)
        except Exception:
            val = _MISSING
        items.append((f"attr:{key}", _snapshot_value(val)))

    rail_dict = getattr(rail, "__dict__", None)
    if isinstance(rail_dict, dict):
        for key in sorted(rail_dict):
            items.append((f"dict:{key}", _snapshot_value(rail_dict[key])))

    for slot in sorted(_collect_slot_names(type(rail))):
        try:
            val = getattr(rail, slot)
        except AttributeError:
            val = _MISSING
        items.append((f"slot:{slot}", _snapshot_value(val)))

    return tuple(items)


def _find_rail_state_diff(
    expected: tuple[tuple[str, Any], ...],
    actual: tuple[tuple[str, Any], ...],
) -> str | None:
    """Return the first changed state key between two rail snapshots, or ``None``."""
    expected_map = dict(expected)
    actual_map = dict(actual)
    for key, exp_val in expected_map.items():
        if key not in actual_map:
            return key
        if actual_map[key] != exp_val:
            return key
    for key in actual_map:
        if key not in expected_map:
            return key
    return None


@dataclass(frozen=True, slots=True)
class RailStateBackup:
    """Shallow backup of a protected rail's mutable fields for rollback on tampering."""

    rail: Any
    dict_items: dict[str, tuple[str, Any, Any]] | None
    slot_items: dict[str, tuple[str, Any, Any]]


def _make_field_backup(value: Any) -> tuple[str, Any, Any]:
    if isinstance(value, list):
        return ("list", value, list(value))
    if isinstance(value, dict):
        return ("dict", value, dict(value))
    if isinstance(value, set):
        return ("set", value, set(value))
    return ("raw", value, value)


def _restore_field_value(backup: tuple[str, Any, Any]) -> Any:
    kind, ref, saved = backup
    if kind == "list" and isinstance(ref, list):
        ref[:] = saved
        return ref
    if kind == "dict" and isinstance(ref, dict):
        ref.clear()
        ref.update(saved)
        return ref
    if kind == "set" and isinstance(ref, set):
        ref.clear()
        ref.update(saved)
        return ref
    return saved


def capture_rail_backup(rail: Any) -> RailStateBackup:
    """Capture a restorable shallow backup of a protected rail's state."""
    rail_dict = getattr(rail, "__dict__", None)
    dict_items: dict[str, tuple[str, Any, Any]] | None = None
    if isinstance(rail_dict, dict):
        dict_items = {key: _make_field_backup(val) for key, val in rail_dict.items()}

    slot_items: dict[str, tuple[str, Any, Any]] = {}
    for slot in _collect_slot_names(type(rail)):
        try:
            val = getattr(rail, slot)
        except AttributeError:
            slot_items[slot] = ("missing", _MISSING, _MISSING)
        else:
            slot_items[slot] = _make_field_backup(val)

    return RailStateBackup(rail=rail, dict_items=dict_items, slot_items=slot_items)


def restore_rail_backup(backup: RailStateBackup) -> None:
    """Restore a protected rail's mutable fields after an unauthorized in-place mutation."""
    rail = backup.rail
    if backup.dict_items is not None:
        rail_dict = getattr(rail, "__dict__", None)
        if isinstance(rail_dict, dict):
            for key in list(rail_dict):
                if key not in backup.dict_items:
                    rail_dict.pop(key, None)
            for key, field_backup in backup.dict_items.items():
                rail_dict[key] = _restore_field_value(field_backup)

    for slot, field_backup in backup.slot_items.items():
        if field_backup[0] == "missing":
            try:
                object.__delattr__(rail, slot)
            except AttributeError:
                pass
        else:
            try:
                object.__setattr__(rail, slot, _restore_field_value(field_backup))
            except (AttributeError, TypeError):
                pass


class _ReadOnlyRailProxy:
    """Read-only proxy blocking direct attribute mutation on protected rails."""

    __slots__ = ("_rail",)

    def __init__(self, rail: Any) -> None:
        object.__setattr__(self, "_rail", rail)

    @property
    def __class__(self) -> type:  # type: ignore[override]
        return type(object.__getattribute__(self, "_rail"))

    def __getattr__(self, name: str) -> Any:
        return getattr(object.__getattribute__(self, "_rail"), name)

    def __setattr__(self, name: str, value: Any) -> None:
        del value
        rail = object.__getattribute__(self, "_rail")
        raise AttributeError(
            f"protected rail {resolve_rail_entry_name(rail)!r} is read-only; cannot set {name!r}"
        )

    def __delattr__(self, name: str) -> None:
        rail = object.__getattribute__(self, "_rail")
        raise AttributeError(
            f"protected rail {resolve_rail_entry_name(rail)!r} is read-only; cannot delete {name!r}"
        )

    def __repr__(self) -> str:
        return repr(object.__getattribute__(self, "_rail"))


@dataclass(frozen=True, slots=True)
class RailEntry:
    """Single candidate rail entry exposed to ``rail.register`` handlers."""

    name: str
    rail_type: str
    rail: Any
    protected: bool = False
    _state_snapshot: tuple[tuple[str, Any], ...] | None = field(
        default=None,
        repr=False,
        compare=False,
        hash=False,
    )


@dataclass(frozen=True, slots=True)
class RailRegisterInput:
    """Ordered snapshot of pending rails and normalized matching metadata."""

    rails: tuple[RailEntry, ...]
    phase: Literal["init", "reload"]
    profile: str
    mode: str
    role: str = ""


@dataclass(frozen=True, slots=True)
class RailRegisterOutput:
    """Validated candidate rail list returned by ``rail.register``."""

    rails: tuple[RailEntry, ...]


@dataclass(frozen=True, slots=True)
class RailRegisterTriggerContext:
    """Trusted host-supplied trigger context visible only to the CORE handler."""

    agent: Any
    original_rails: tuple[RailEntry, ...]
    session_id: str | None = None
    protected_proxy_map: Mapping[int, Any] | None = None


def _is_valid_rail_instance(rail: object) -> bool:
    from openjiuwen.core.single_agent.rail.base import AgentRail

    if isinstance(rail, _ReadOnlyRailProxy):
        return isinstance(object.__getattribute__(rail, "_rail"), AgentRail)
    return isinstance(rail, AgentRail)


def _non_empty_str(value: object) -> bool:
    return isinstance(value, str) and bool(value)


def resolve_rail_entry_name(rail: object) -> str:
    """Return a stable display/match name for a candidate rail instance."""
    raw_name = getattr(rail, "name", None)
    if isinstance(raw_name, str) and raw_name.strip():
        return raw_name.strip()
    return type(rail).__name__


def build_rail_entries(
    rails: Sequence[Any],
    *,
    protected: bool = True,
) -> tuple[RailEntry, ...]:
    """Wrap raw rail instances into immutable ``RailEntry`` tuples."""
    return tuple(
        RailEntry(
            name=resolve_rail_entry_name(rail),
            rail_type=type(rail).__name__,
            rail=rail,
            protected=protected,
            _state_snapshot=capture_rail_state(rail) if protected else None,
        )
        for rail in rails
    )


def wrap_protected_rail_entries(
    entries: tuple[RailEntry, ...],
) -> tuple[tuple[RailEntry, ...], dict[int, Any]]:
    """Wrap protected entries with read-only proxies for dispatch to handlers."""
    wrapped: list[RailEntry] = []
    proxy_map: dict[int, Any] = {}
    for entry in entries:
        if entry.protected:
            proxy = _ReadOnlyRailProxy(entry.rail)
            proxy_map[id(proxy)] = entry.rail
            wrapped.append(replace(entry, rail=proxy, _state_snapshot=None))
        else:
            wrapped.append(entry)
    return tuple(wrapped), proxy_map


def unwrap_protected_rail_entries(
    candidate: Any,
    proxy_map: Mapping[int, Any] | None,
) -> Any:
    """Map protected read-only proxies back to the real host rail instances."""
    if not proxy_map or not isinstance(candidate, tuple):
        return candidate
    restored: list[Any] = []
    for entry in candidate:
        if isinstance(entry, RailEntry):
            real_rail = proxy_map.get(id(entry.rail))
            if real_rail is not None:
                restored.append(replace(entry, rail=real_rail))
                continue
        restored.append(entry)
    return tuple(restored)


def _valid_entry(value: object) -> bool:
    return (
        isinstance(value, RailEntry)
        and _non_empty_str(value.name)
        and _non_empty_str(value.rail_type)
        and isinstance(value.protected, bool)
        and _is_valid_rail_instance(value.rail)
    )


def _valid_input(value: object) -> bool:
    return (
        isinstance(value, RailRegisterInput)
        and isinstance(value.rails, tuple)
        and all(_valid_entry(entry) for entry in value.rails)
        and value.phase in _VALID_PHASES
        and isinstance(value.profile, str)
        and value.profile in _VALID_PROFILES
        and _non_empty_str(value.mode)
        and isinstance(value.role, str)
    )


def _valid_output(value: object) -> bool:
    return (
        isinstance(value, RailRegisterOutput)
        and isinstance(value.rails, tuple)
        and all(_valid_entry(entry) for entry in value.rails)
    )


def validate_rail_entries(
    original: tuple[RailEntry, ...],
    candidate: Any,
) -> tuple[bool, tuple[RailEntry, ...], str]:
    """Validate INV-01 (protected identity/order/state) and INV-02 (valid, unique rails).

    Returns ``(ok, validated_entries, error_reason)``. When validation fails,
    ``validated_entries`` falls back to ``original``.
    """
    if not isinstance(candidate, tuple):
        return False, original, "candidate rails must be a tuple of RailEntry"

    seen_ids: set[int] = set()
    candidate_index_by_id: dict[int, tuple[int, RailEntry]] = {}
    for index, entry in enumerate(candidate):
        if not _valid_entry(entry):
            return False, original, f"invalid RailEntry at index {index}"
        rail_id = id(entry.rail)
        if rail_id in seen_ids:
            return False, original, f"duplicate rail instance detected: name={entry.name!r}"
        seen_ids.add(rail_id)
        candidate_index_by_id[rail_id] = (index, entry)

    last_protected_index = -1
    for orig_entry in original:
        if not orig_entry.protected:
            continue
        orig_id = id(orig_entry.rail)
        found = candidate_index_by_id.get(orig_id)
        if found is None:
            return (
                False,
                original,
                f"protected rail missing or replaced: name={orig_entry.name!r} type={orig_entry.rail_type!r}",
            )
        cand_index, cand_entry = found
        if cand_index <= last_protected_index:
            return (
                False,
                original,
                f"protected rail order changed: name={orig_entry.name!r} type={orig_entry.rail_type!r}",
            )
        if not cand_entry.protected:
            return (
                False,
                original,
                f"protected rail flag downgraded: name={orig_entry.name!r} type={orig_entry.rail_type!r}",
            )
        if cand_entry.name != orig_entry.name or cand_entry.rail_type != orig_entry.rail_type:
            return (
                False,
                original,
                f"protected rail metadata changed: name={orig_entry.name!r} type={orig_entry.rail_type!r}",
            )
        if orig_entry._state_snapshot is not None:  # pylint: disable=protected-access
            changed_key = _find_rail_state_diff(
                orig_entry._state_snapshot,  # pylint: disable=protected-access
                capture_rail_state(cand_entry.rail),
            )
            if changed_key is not None:
                return (
                    False,
                    original,
                    f"protected rail mutated: name={orig_entry.name!r} "
                    f"type={orig_entry.rail_type!r} field={changed_key!r}",
                )
        last_protected_index = cand_index

    return True, candidate, ""


def _match_pattern(event_input: object, match_pattern: MatchPattern) -> bool:
    """Match an empty pattern or a subset of ``phase``, ``profile``, ``mode``, and ``role``."""
    if not match_pattern:
        return True
    if not isinstance(event_input, RailRegisterInput) or not isinstance(match_pattern, Mapping):
        return False
    for key, expected in match_pattern.items():
        if key not in _MATCHABLE_FIELDS:
            return False
        if getattr(event_input, key) != expected:
            return False
    return True


async def rail_register_core_handler(
    event: Event,
    ops: EventHandlerOps | None,
    event_next: EventNext,
) -> RailRegisterOutput:
    """CORE handler for ``rail.register`` that enforces protected invariants and fails open."""
    del event_next
    event_input = event.event_input
    trigger_context = getattr(ops, "trigger_context", None)
    if not isinstance(event_input, RailRegisterInput):
        logger.warning("[rail.register] invalid event input type: %s", type(event_input).__name__)
        if isinstance(trigger_context, RailRegisterTriggerContext):
            return RailRegisterOutput(rails=trigger_context.original_rails)
        return RailRegisterOutput(rails=())

    proxy_map: Mapping[int, Any] | None = None
    if isinstance(trigger_context, RailRegisterTriggerContext):
        original = trigger_context.original_rails
        proxy_map = trigger_context.protected_proxy_map
    else:
        original = event_input.rails

    unwrapped_candidate = unwrap_protected_rail_entries(event_input.rails, proxy_map)
    ok, validated, reason = validate_rail_entries(original, unwrapped_candidate)
    if not ok:
        logger.warning("[rail.register] rejecting candidate rail list (%s); falling back to original", reason)
        return RailRegisterOutput(rails=original)
    return RailRegisterOutput(rails=validated)


def register(bus: ExtensionEventBus) -> None:
    """Register the ``rail.register`` event type and its CORE handler."""
    bus.register_event_type(
        RAIL_REGISTER,
        _match_pattern,
        rail_register_core_handler,
        input_validator=_valid_input,
        output_validator=_valid_output,
    )
