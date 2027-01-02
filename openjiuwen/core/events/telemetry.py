# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Telemetry record contract shared by the event bus and observability hosts.

``telemetry.log`` and ``telemetry.mark`` each submit one structured analytics
record. The bus owns validation, matching and the CORE chain; the concrete
sink (an OTel Logs pipeline) is bound per bus by the host before ``ops.build``
runs, so the CORE handlers depend only on the :class:`TelemetryRecordSink`
protocol and never on the observability package.
"""

from __future__ import annotations

import math
import threading
import weakref
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import TYPE_CHECKING, Final, Protocol, runtime_checkable

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import raise_error
from openjiuwen.core.common.logging import logger
from openjiuwen.core.events.types import Event, PackageMetadata, SessionContext

if TYPE_CHECKING:
    from openjiuwen.core.events.bus import ExtensionEventBus

TELEMETRY_LOG_EVENT_TYPE: Final[str] = "telemetry.log"
TELEMETRY_MARK_EVENT_TYPE: Final[str] = "telemetry.mark"

# Bounded payload contract: at most 20 props per record, 32 candidates per
# enum option, 64 characters for names and option strings.
TELEMETRY_MAX_PROPS: Final[int] = 20
TELEMETRY_MAX_CHOICES: Final[int] = 32
TELEMETRY_MAX_NAME_LENGTH: Final[int] = 64

TELEMETRY_MARK_KINDS: Final[frozenset[str]] = frozenset({"ok", "sad", "bad"})

SOURCE_KIND_PACKAGE: Final[str] = "package"
SOURCE_KIND_PLATFORM: Final[str] = "platform"
SOURCE_KIND_UNKNOWN: Final[str] = "unknown"


class TelemetryMarkKind(StrEnum):
    """Result classification for ``telemetry.mark`` records."""

    OK = "ok"
    SAD = "sad"
    BAD = "bad"


@dataclass(frozen=True, slots=True)
class TelemetryEnumOption:
    """One bounded string option carrying its finite candidate set."""

    value: str
    choices: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class TelemetryLogInput:
    """Input payload of one ``telemetry.log`` submission."""

    event_name: str
    props: Mapping[str, object] | None = None


@dataclass(frozen=True, slots=True)
class TelemetryMarkInput:
    """Input payload of one ``telemetry.mark`` submission."""

    feature: str
    kind: str
    reason: str | None = None
    props: Mapping[str, object] | None = None


@dataclass(frozen=True, slots=True)
class TelemetryCallSource:
    """Trusted origin bound to one telemetry invocation.

    ``package_id`` is written only for ``kind="package"`` and ``component``
    only for ``kind="platform"``; both stay ``None`` for unknown origins.
    """

    kind: str
    package_id: str | None = None
    component: str | None = None


@dataclass(frozen=True, slots=True)
class TelemetryRecord:
    """One normalized telemetry record handed to the sink by the CORE."""

    event_type: str
    event_name: str | None
    feature: str | None
    kind: str | None
    reason: str | None
    props: Mapping[str, object]
    source: TelemetryCallSource
    session_id: str | None


@runtime_checkable
class TelemetryRecordSink(Protocol):
    """Receive normalized telemetry records from the event CORE."""

    async def submit(self, record: TelemetryRecord) -> None:
        """Enqueue one record locally; remote delivery is the backend's job."""
        ...


@dataclass(frozen=True, slots=True)
class TelemetryBinding:
    """Backend and optional gate bound to one extension event bus."""

    backend: TelemetryRecordSink
    gate: Callable[[], bool] | None = None


_BINDING_LOCK = threading.Lock()
_BUS_BINDINGS: "weakref.WeakKeyDictionary[object, TelemetryBinding]" = weakref.WeakKeyDictionary()


def bind_telemetry_backend(
    bus: object,
    backend: TelemetryRecordSink,
    *,
    gate: Callable[[], bool] | None = None,
) -> None:
    """Bind the telemetry sink and gate for ``bus``.

    Hosts call this during extension bus initialization, before ``ops.build``
    runs. A bus without a binding keeps ``ops.telemetry.*`` callable but
    silently returns ``None`` (logs off).
    """
    with _BINDING_LOCK:
        _BUS_BINDINGS[bus] = TelemetryBinding(backend, gate)


def resolve_telemetry_binding(bus: object) -> TelemetryBinding | None:
    """Return the telemetry binding for ``bus``, or None when unattached."""
    with _BINDING_LOCK:
        return _BUS_BINDINGS.get(bus)


def check_telemetry_name(value: object, field_name: str) -> str | None:
    """Return why ``value`` is not a valid telemetry name, or None."""
    if not isinstance(value, str) or not value:
        return f"{field_name} must be a non-empty string"
    if len(value) > TELEMETRY_MAX_NAME_LENGTH:
        return f"{field_name} exceeds {TELEMETRY_MAX_NAME_LENGTH} characters"
    return None


def _enum_option_reason(option: object) -> str | None:
    if not isinstance(option, TelemetryEnumOption):
        return "prop value must be a bool, a finite number, or a TelemetryEnumOption"
    if not isinstance(option.value, str) or not option.value:
        return "enum option value must be a non-empty string"
    if len(option.value) > TELEMETRY_MAX_NAME_LENGTH:
        return f"enum value exceeds {TELEMETRY_MAX_NAME_LENGTH} characters"
    if not isinstance(option.choices, tuple) or not option.choices:
        return "enum option must declare a non-empty choices tuple"
    if len(option.choices) > TELEMETRY_MAX_CHOICES:
        return f"enum option exceeds {TELEMETRY_MAX_CHOICES} choices"
    for choice in option.choices:
        if not isinstance(choice, str) or not choice:
            return "enum choices must be non-empty strings"
        if len(choice) > TELEMETRY_MAX_NAME_LENGTH:
            return f"enum choice exceeds {TELEMETRY_MAX_NAME_LENGTH} characters"
    if option.value not in option.choices:
        return "enum value must be one of the declared choices"
    return None


def check_telemetry_props(props: object) -> str | None:
    """Return why ``props`` is not a valid bounded mapping, or None."""
    if props is None:
        return None
    if not isinstance(props, Mapping):
        return "props must be a mapping or None"
    if len(props) > TELEMETRY_MAX_PROPS:
        return f"props exceeds {TELEMETRY_MAX_PROPS} attributes"
    for key, value in props.items():
        if not isinstance(key, str) or not key:
            return "prop names must be non-empty strings"
        if len(key) > TELEMETRY_MAX_NAME_LENGTH:
            return f"prop name exceeds {TELEMETRY_MAX_NAME_LENGTH} characters"
        if isinstance(value, (bool, int)):
            continue
        if isinstance(value, float):
            if not math.isfinite(value):
                return "numeric prop values must be finite"
            continue
        reason = _enum_option_reason(value)
        if reason is not None:
            return reason
    return None


def check_telemetry_log_input(event_input: object) -> str | None:
    """Return why ``event_input`` is not a valid ``telemetry.log`` input."""
    if not isinstance(event_input, TelemetryLogInput):
        return "telemetry.log requires a TelemetryLogInput"
    reason = check_telemetry_name(event_input.event_name, "event_name")
    if reason is not None:
        return reason
    return check_telemetry_props(event_input.props)


def check_telemetry_mark_input(event_input: object) -> str | None:
    """Return why ``event_input`` is not a valid ``telemetry.mark`` input."""
    if not isinstance(event_input, TelemetryMarkInput):
        return "telemetry.mark requires a TelemetryMarkInput"
    reason = check_telemetry_name(event_input.feature, "feature")
    if reason is not None:
        return reason
    if not isinstance(event_input.kind, str) or event_input.kind not in TELEMETRY_MARK_KINDS:
        return "kind must be one of: ok, sad, bad"
    if event_input.kind == TelemetryMarkKind.OK:
        if event_input.reason is not None:
            return "kind ok must omit reason"
    else:
        reason = check_telemetry_name(event_input.reason, "reason")
        if reason is not None:
            return reason
    return check_telemetry_props(event_input.props)


def normalize_telemetry_props(props: Mapping[str, object] | None) -> Mapping[str, object]:
    """Fold enum options to their value; ``choices`` never reach the record."""
    if props is None:
        return MappingProxyType({})
    normalized: dict[str, object] = {}
    for key, value in props.items():
        normalized[key] = value.value if isinstance(value, TelemetryEnumOption) else value
    return MappingProxyType(normalized)


def _call_source(
    *,
    component: str | None,
    package_metadata: PackageMetadata | None,
) -> TelemetryCallSource:
    if component is not None and package_metadata is not None:
        raise_error(
            StatusCode.EVENTS_PAYLOAD_INVALID,
            reason="component and package_metadata are mutually exclusive",
        )
    if component is not None:
        reason = check_telemetry_name(component, "component")
        if reason is not None:
            raise_error(StatusCode.EVENTS_PAYLOAD_INVALID, reason=reason)
        return TelemetryCallSource(SOURCE_KIND_PLATFORM, component=component)
    if package_metadata is not None:
        if not isinstance(package_metadata, PackageMetadata):
            raise_error(StatusCode.EVENTS_PAYLOAD_INVALID, reason="package_metadata must be PackageMetadata or None")
        return TelemetryCallSource(SOURCE_KIND_PACKAGE, package_id=package_metadata.package_id)
    return TelemetryCallSource(SOURCE_KIND_UNKNOWN)


def _telemetry_gate_open(bus: object) -> bool:
    binding = resolve_telemetry_binding(bus)
    if binding is None:
        return False
    if binding.gate is None:
        return True
    try:
        return bool(binding.gate())
    except Exception as error:
        # A host gate that raises must not fail the business call through
        # ops.telemetry.log / mark: treat a failing gate as closed, the same
        # failure-isolation contract the CORE applies to sink errors.
        logger.warning("telemetry: gate evaluation failed - {}", error)
        return False


async def emit_telemetry_log(
    bus: ExtensionEventBus,
    event_name: str,
    *,
    props: Mapping[str, object] | None = None,
    component: str | None = None,
    package_metadata: PackageMetadata | None = None,
    session: SessionContext | None = None,
) -> None:
    """Submit one named analytics record through the bus.

    This is the single telemetry entry shared by the plugin Ops and platform
    business code: it checks the logs gate, validates the payload, binds the
    call source, and triggers ``telemetry.log``. Returns ``None`` when the
    gate is closed, before validating anything.
    """
    if not _telemetry_gate_open(bus):
        return None
    event_input = TelemetryLogInput(event_name, props)
    failure = check_telemetry_log_input(event_input)
    if failure is not None:
        raise_error(StatusCode.EVENTS_PAYLOAD_INVALID, reason=failure)
    source = _call_source(component=component, package_metadata=package_metadata)
    await bus.trigger(
        Event(TELEMETRY_LOG_EVENT_TYPE, event_input),
        session,
        trigger_context=source,
    )
    return None


async def emit_telemetry_mark(
    bus: ExtensionEventBus,
    feature: str,
    *,
    kind: str,
    reason: str | None = None,
    props: Mapping[str, object] | None = None,
    component: str | None = None,
    package_metadata: PackageMetadata | None = None,
    session: SessionContext | None = None,
) -> None:
    """Submit one feature-result record through the bus (``telemetry.mark``)."""
    if not _telemetry_gate_open(bus):
        return None
    event_input = TelemetryMarkInput(feature, kind, reason, props)
    failure = check_telemetry_mark_input(event_input)
    if failure is not None:
        raise_error(StatusCode.EVENTS_PAYLOAD_INVALID, reason=failure)
    source = _call_source(component=component, package_metadata=package_metadata)
    await bus.trigger(
        Event(TELEMETRY_MARK_EVENT_TYPE, event_input),
        session,
        trigger_context=source,
    )
    return None
