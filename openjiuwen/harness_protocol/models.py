# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Value objects shared by the third-party agent harness protocol."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import TYPE_CHECKING, Mapping, Protocol, TypeAlias, runtime_checkable

from openjiuwen.harness_protocol.errors import HarnessProtocolError

if TYPE_CHECKING:
    from openjiuwen.harness_protocol.checkpoints import HarnessCheckpoint, HarnessCheckpointSink
    from openjiuwen.harness_protocol.hooks import HarnessHookDispatcher
    from openjiuwen.harness_protocol.interactions import HarnessInteractionHandler
    from openjiuwen.harness_protocol.tools import McpServerConfig, ToolGateway

PROTOCOL_VERSION = "1.0"

JsonValue: TypeAlias = (
    str | int | float | bool | None | list["JsonValue"] | tuple["JsonValue", ...] | Mapping[str, "JsonValue"]
)
JsonObject: TypeAlias = Mapping[str, JsonValue]


def freeze_json_value(value: object) -> JsonValue:
    """Validate and recursively freeze a JSON-compatible value."""

    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("JSON numbers must be finite")
        return value
    if isinstance(value, (list, tuple)):
        return tuple(freeze_json_value(item) for item in value)
    if isinstance(value, Mapping):
        frozen: dict[str, JsonValue] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError("JSON object keys must be strings")
            frozen[key] = freeze_json_value(item)
        return MappingProxyType(frozen)
    raise TypeError(f"value of type {type(value).__name__} is not JSON-compatible")


def freeze_json_object(value: Mapping[str, object]) -> JsonObject:
    """Validate, copy, and recursively freeze a JSON object."""

    frozen = freeze_json_value(value)
    if not isinstance(frozen, Mapping):
        raise TypeError("JSON object must be a mapping")
    return frozen


def json_value_to_builtin(value: JsonValue) -> str | int | float | bool | None | list[object] | dict[str, object]:
    """Convert an immutable protocol JSON value to standard JSON containers."""

    if isinstance(value, (list, tuple)):
        return [json_value_to_builtin(item) for item in value]
    if isinstance(value, Mapping):
        return {key: json_value_to_builtin(item) for key, item in value.items()}
    return value


@runtime_checkable
class HarnessTelemetry(Protocol):
    """Minimal provider-neutral telemetry service supplied by the host."""

    def record(self, name: str, attributes: JsonObject) -> None:
        """Record one already-redacted telemetry observation."""
        ...


class HarnessCapability(str, Enum):
    """Optional behavior an external harness may advertise."""

    STEER = "steer"
    GRACEFUL_ABORT = "graceful_abort"
    FORCE_ABORT = "force_abort"
    PAUSE_RESUME = "pause_resume"
    PERSISTENT_SESSION = "persistent_session"
    CHECKPOINT = "checkpoint"
    NATIVE_TOOLS = "native_tools"
    MCP_TOOLS = "mcp_tools"
    HOOKS = "hooks"
    # ``HarnessMcpControl.sync_mcp_servers`` refreshes MCP servers mid-session.
    DYNAMIC_MCP = "dynamic_mcp"
    # ``HarnessModelControl.set_model`` switches model / effort mid-session.
    MODEL_SELECTION = "model_selection"
    # ``HarnessModelControl.list_models`` probes the provider's model catalog.
    MODEL_DISCOVERY = "model_discovery"
    # ``ModelConfigProvider.model_config`` accepts a ``ModelChoice`` with an
    # ``endpoint`` (host-supplied API base / key), not only built-in models.
    ENDPOINT_MODELS = "endpoint_models"
    # A built-in model failing authentication switches the session once to the
    # ``fallback`` given to ``model_config``, after the host ratifies it.
    AUTH_FALLBACK = "auth_fallback"


class HostCapability(str, Enum):
    """Fine-grained host service available to a harness implementation."""

    CHECKPOINT_SINK = "checkpoint_sink"
    NATIVE_TOOL_GATEWAY = "native_tool_gateway"
    MCP_SERVERS = "mcp_servers"
    HOOKS = "hooks"
    TOOL_APPROVAL = "tool_approval"
    USER_INPUT = "user_input"
    MCP_ELICITATION = "mcp_elicitation"
    DYNAMIC_TOOL_CALL = "dynamic_tool_call"
    PROVIDER_INTERACTION = "provider_interaction"
    TELEMETRY = "telemetry"
    # The host consumes ``ModelRequestEvent`` observations; providers open
    # their vendor-side observation channels only when it is declared.
    MODEL_REQUEST_OBSERVATION = "model_request_observation"


class DeliveryMode(str, Enum):
    """How an input is delivered relative to the active turn."""

    AUTO = "auto"
    STEER = "steer"
    FOLLOW_UP = "follow_up"


class AbortMode(str, Enum):
    """How the active turn should be aborted."""

    GRACEFUL = "graceful"
    FORCE = "force"


class ResumePolicy(str, Enum):
    """How a harness should use the checkpoint supplied at start."""

    NEW = "new"
    RESUME_IF_AVAILABLE = "resume_if_available"
    REQUIRE_RESUME = "require_resume"


@dataclass(frozen=True, slots=True)
class HarnessCard:
    """Static identity and capability metadata for one harness implementation."""

    name: str
    implementation_version: str
    protocol_version: str = PROTOCOL_VERSION
    compatible_protocol_versions: frozenset[str] = field(default_factory=lambda: frozenset({PROTOCOL_VERSION}))
    capabilities: frozenset[HarnessCapability] = field(default_factory=frozenset)
    required_host_capabilities: frozenset[HostCapability] = field(default_factory=frozenset)
    optional_host_capabilities: frozenset[HostCapability] = field(default_factory=frozenset)
    fork_modes: frozenset[str] = field(default_factory=frozenset)
    """Session-fork modes the provider materialises natively (``full`` / ``before``).

    Empty means the provider has no native fork; a host must not emulate one
    from a conversation mirror — a fork that silently lost tool context is
    worse than a refused fork.
    """

    def __post_init__(self) -> None:
        object.__setattr__(self, "compatible_protocol_versions", frozenset(self.compatible_protocol_versions))
        object.__setattr__(self, "capabilities", frozenset(self.capabilities))
        object.__setattr__(self, "required_host_capabilities", frozenset(self.required_host_capabilities))
        object.__setattr__(self, "optional_host_capabilities", frozenset(self.optional_host_capabilities))
        object.__setattr__(self, "fork_modes", frozenset(self.fork_modes))
        if not self.name or not self.implementation_version or not self.protocol_version:
            raise ValueError("harness card identity and versions must not be empty")
        if self.protocol_version not in self.compatible_protocol_versions:
            raise ValueError("card protocol_version must be included in compatible_protocol_versions")
        overlap = self.required_host_capabilities & self.optional_host_capabilities
        if overlap:
            names = ", ".join(sorted(capability.value for capability in overlap))
            raise ValueError(f"host capabilities cannot be both required and optional: {names}")

    def supports(self, capability: HarnessCapability) -> bool:
        """Return whether the implementation declares ``capability``."""
        return capability in self.capabilities

    def validate_host(
        self,
        *,
        protocol_version: str,
        capabilities: frozenset[HostCapability],
    ) -> None:
        """Fail fast when a host cannot satisfy this provider's requirements."""

        if protocol_version not in self.compatible_protocol_versions:
            raise HarnessProtocolError(f"host protocol {protocol_version!r} is not supported by {self.name!r}")
        missing = self.required_host_capabilities - capabilities
        if missing:
            names = ", ".join(sorted(capability.value for capability in missing))
            raise HarnessProtocolError(f"host is missing required capabilities: {names}")


@dataclass(frozen=True, slots=True)
class HarnessInput:
    """One input accepted by an external harness."""

    content: JsonValue
    metadata: JsonObject = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "content", freeze_json_value(self.content))
        object.__setattr__(self, "metadata", freeze_json_object(self.metadata))


@dataclass(frozen=True, slots=True)
class SendReceipt:
    """Acknowledgement that a harness accepted an input command."""

    message_id: str
    turn_id: str
    accepted_mode: DeliveryMode

    def __post_init__(self) -> None:
        if not self.message_id:
            raise ValueError("send receipt message_id must not be empty")
        if not self.turn_id:
            raise ValueError("send receipt turn_id must not be empty")


@dataclass(frozen=True, slots=True)
class ModelSelection:
    """Model, reasoning effort, and optional endpoint a harness should run its next turns on.

    ``None`` keeps the current value of that field, so a selection may switch
    only the model, only the effort, only the endpoint, or a combination.
    Effort values are provider vocabulary (for example ``"low"`` / ``"high"``);
    the provider validates them, the protocol does not enumerate them.
    """

    model: str | None = None
    effort: str | None = None
    endpoint: "ModelEndpoint | None" = None

    def __post_init__(self) -> None:
        if self.model is None and self.effort is None and self.endpoint is None:
            raise ValueError(
                "model selection must set a model, an effort, an endpoint, or a combination"
            )
        for name in ("model", "effort"):
            value = getattr(self, name)
            if value is not None and (not isinstance(value, str) or not value.strip()):
                raise ValueError(f"model selection {name} must be a non-empty string when provided")
        if self.endpoint is not None and not isinstance(self.endpoint, ModelEndpoint):
            raise ValueError("model selection endpoint must be a ModelEndpoint when provided")


# Provider interaction a harness sends before switching to its fallback model;
# a host that completes it has persisted the switch.
AUTH_FALLBACK_REQUEST_TYPE = "auth_fallback"
# Provider event announcing that the fallback model now serves the session.
AUTH_FALLBACK_EVENT_TYPE = "auth_fallback_activated"


@dataclass(frozen=True, slots=True)
class ModelEndpoint:
    """A host-supplied model endpoint, as opposed to the CLI's own login.

    ``provider`` is the wire-protocol label of the endpoint (for example
    ``"openai"`` / ``"anthropic"``); providers map it, the protocol does not
    enumerate it. ``api_key`` is a credential and is never logged.
    """

    api_base: str | None = None
    api_key: str | None = field(default=None, repr=False)
    provider: str | None = None

    def __post_init__(self) -> None:
        if self.api_base is None and self.provider is None:
            raise ValueError("model endpoint must set an api_base, a provider, or both")
        for name in ("api_base", "api_key", "provider"):
            value = getattr(self, name)
            if value is not None and (not isinstance(value, str) or not value.strip()):
                raise ValueError(f"model endpoint {name} must be a non-empty string when provided")


@dataclass(frozen=True, slots=True)
class ModelChoice:
    """The model a host wants a harness created on, and where it comes from.

    ``endpoint`` is ``None`` for a model the vendor runtime offers on its own
    login (a built-in model, the source ``list_models`` reports); otherwise the
    model is served by that host-supplied endpoint. ``model`` / ``effort`` of
    ``None`` keep the runtime's default.
    """

    model: str | None = None
    effort: str | None = None
    endpoint: ModelEndpoint | None = None

    def __post_init__(self) -> None:
        for name in ("model", "effort"):
            value = getattr(self, name)
            if value is not None and (not isinstance(value, str) or not value.strip()):
                raise ValueError(f"model choice {name} must be a non-empty string when provided")

    @property
    def is_builtin(self) -> bool:
        """Return whether the model runs on the vendor runtime's own login."""
        return self.endpoint is None


@dataclass(frozen=True, slots=True)
class ModelOption:
    """One model a provider offers, as reported by its own catalog.

    ``efforts`` is empty when the model has no adjustable reasoning effort.
    ``extensions`` keeps vendor-specific catalog data (resolved model id,
    feature flags) without widening the shared fields.
    """

    model_id: str
    display_name: str = ""
    description: str = ""
    efforts: tuple[str, ...] = ()
    default_effort: str | None = None
    is_default: bool = False
    extensions: JsonObject = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.model_id:
            raise ValueError("model option model_id must not be empty")
        object.__setattr__(self, "efforts", tuple(self.efforts))
        if any(not isinstance(item, str) or not item for item in self.efforts):
            raise ValueError("model option efforts must be non-empty strings")
        if self.default_effort is not None and self.efforts and self.default_effort not in self.efforts:
            raise ValueError("model option default_effort must be one of its efforts")
        object.__setattr__(self, "extensions", freeze_json_object(self.extensions))


@dataclass(frozen=True, slots=True)
class HarnessContext:
    """Per-agent runtime context supplied when a third-party harness starts.

    ``env`` may contain secrets and must not be logged or copied into events.
    ``checkpoint`` is opaque to OpenJiuwen; only the owning implementation may
    interpret its contents. ``interactions`` is an awaited control plane and
    must not be replaced by observation events.
    """

    agent_name: str
    agent_id: str
    host_session_id: str
    system_prompt: str
    protocol_version: str = PROTOCOL_VERSION
    host_capabilities: frozenset[HostCapability] = field(default_factory=frozenset)
    resume_policy: ResumePolicy = ResumePolicy.NEW
    cwd: str | None = None
    env: Mapping[str, str] = field(default_factory=dict)
    checkpoint: "HarnessCheckpoint | None" = None
    checkpoint_sink: "HarnessCheckpointSink | None" = None
    tools: "ToolGateway | None" = None
    mcp_servers: tuple["McpServerConfig", ...] = ()
    hooks: "HarnessHookDispatcher | None" = None
    interactions: "HarnessInteractionHandler | None" = None
    telemetry: HarnessTelemetry | None = None
    metadata: JsonObject = field(default_factory=dict)

    def __post_init__(self) -> None:
        required = {
            "agent_name": self.agent_name,
            "agent_id": self.agent_id,
            "host_session_id": self.host_session_id,
            "protocol_version": self.protocol_version,
        }
        for field_name, value in required.items():
            if not value:
                raise ValueError(f"harness context {field_name} must not be empty")
        if any(not isinstance(key, str) or not isinstance(value, str) for key, value in self.env.items()):
            raise TypeError("harness context env must map strings to strings")
        object.__setattr__(self, "host_capabilities", frozenset(self.host_capabilities))
        object.__setattr__(self, "env", MappingProxyType(dict(self.env)))
        object.__setattr__(self, "mcp_servers", tuple(self.mcp_servers))
        object.__setattr__(self, "metadata", freeze_json_object(self.metadata))


__all__ = [
    "PROTOCOL_VERSION",
    "AbortMode",
    "DeliveryMode",
    "HarnessCard",
    "HarnessContext",
    "HarnessInput",
    "HarnessCapability",
    "HarnessTelemetry",
    "HostCapability",
    "JsonObject",
    "JsonValue",
    "AUTH_FALLBACK_EVENT_TYPE",
    "AUTH_FALLBACK_REQUEST_TYPE",
    "ModelChoice",
    "ModelEndpoint",
    "ModelOption",
    "ModelSelection",
    "ResumePolicy",
    "SendReceipt",
    "freeze_json_object",
    "freeze_json_value",
    "json_value_to_builtin",
]
