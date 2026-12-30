# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Serializable DeepAgentSpec and leaf specs for cold construction."""

from __future__ import annotations

from dataclasses import replace
from typing import (
    TYPE_CHECKING,
    Any,
    Awaitable,
    Callable,
    Literal,
    Optional,
)

from pydantic import BaseModel, Field
from openjiuwen.core.foundation.tool.timeout import ToolCallTimeouts, SubagentTimeouts

from openjiuwen.core.common.logging import logger
from openjiuwen.core.foundation.llm import (
    Model,
    ModelClientConfig,
    ModelRequestConfig,
)
from openjiuwen.core.foundation.tool import (
    McpServerConfig,
    Tool,
    ToolCard,
)
from openjiuwen.core.kv_cache.kv_cache_config import KVCacheAffinityConfig
from openjiuwen.core.single_agent.schema.agent_card import AgentCard
from openjiuwen.core.sys_operation.base import OperationMode
from openjiuwen.core.sys_operation.config import (
    LocalWorkConfig,
    SandboxGatewayConfig,
)
from openjiuwen.core.sys_operation.sys_operation import SysOperation, SysOperationCard
from openjiuwen.harness.schema.build_context import (
    PARENT_SYS_OPERATION_EXTRAS_KEY,
    SYSTEM_PROMPT_SECTIONS_EXTRAS_KEY,
    BuildContext,
    extension_bus as get_extension_bus,
)
from openjiuwen.harness.schema.config import (
    DEFAULT_ACR_BASE_URL,
    DEFAULT_AUDIO_HTTP_TIMEOUT,
    DEFAULT_MAX_AUDIO_BYTES,
    DEFAULT_OPENAI_AUDIO_QA_MODEL,
    DEFAULT_OPENAI_AUDIO_TRANSCRIPTION_MODEL,
    DEFAULT_OPENAI_BASE_URL,
    DEFAULT_OPENAI_VISION_MODEL,
    AudioModelConfig,
    SubAgentConfig,
    VisionModelConfig,
)
from openjiuwen.harness.workspace.workspace import Workspace

if TYPE_CHECKING:
    from openjiuwen.harness.deep_agent import DeepAgent

# ---------------------------------------------------------------------------
# Capability provider registries
# ---------------------------------------------------------------------------

# A provider is a factory that resolves ``(params, context)`` into a live
# instance (or a list of instances). A provider receives the runtime
# ``BuildContext`` and can therefore build capabilities that depend on live,
# non-serializable handles. Every rail / tool / sub-agent — built-in and
# platform — registers here through the manifest catalog; there is no longer a
# separate class registry.
_RAIL_PROVIDER_REGISTRY: dict[str, Callable[..., Any]] = {}
_TOOL_PROVIDER_REGISTRY: dict[str, Callable[..., Any]] = {}
_SUBAGENT_PROVIDER_REGISTRY: dict[str, Callable[..., Any]] = {}


def _register_provider(
    registry: dict[str, Callable[..., Any]],
    kind: str,
    name: str,
    factory: Callable[..., Any],
    override: bool,
) -> None:
    """Store one provider, refusing to replace a different factory silently.

    Registries live for the whole process, so an accidental duplicate name
    would change behaviour without leaving a trace. Re-registering the same
    factory object stays a no-op.
    """
    existing = registry.get(name)
    if existing is not None and existing is not factory:
        if not override:
            raise ValueError(
                f"{kind} provider {name!r} is already registered by {existing!r}; "
                f"pass override=True to replace it"
            )
        logger.warning(f"{kind} provider {name!r} overridden: {existing!r} -> {factory!r}")
    registry[name] = factory


def register_rail_provider(name: str, factory: Callable[..., Any], *, override: bool = False) -> None:
    """Register a rail provider factory referenced by name in ``RailSpec``.

    The factory is invoked as ``factory(params, context)`` and may return a
    single rail or a list of rails. Built-in rails register here too via the
    manifest catalog. A second registration under the same name is a conflict
    and raises ``ValueError``; pass ``override=True`` to replace it on purpose.
    """
    _register_provider(_RAIL_PROVIDER_REGISTRY, "rail", name, factory, override)


def register_tool_provider(name: str, factory: Callable[..., Any], *, override: bool = False) -> None:
    """Register a tool provider factory referenced by name in ``BuiltinToolSpec``.

    The factory is invoked as ``factory(params, context)`` and may return a
    single tool or a list of tools. Built-in tools register here too via the
    manifest catalog. A second registration under the same name is a conflict
    and raises ``ValueError``; pass ``override=True`` to replace it on purpose.
    """
    _register_provider(_TOOL_PROVIDER_REGISTRY, "tool", name, factory, override)


def register_subagent_provider(name: str, factory: Callable[..., Any], *, override: bool = False) -> None:
    """Register a sub-agent provider factory keyed by ``SubAgentSpec.factory_name``.

    The factory is invoked as ``factory(factory_kwargs, context)`` and returns a
    ``SubAgentConfig`` (or a list). Resolution is opt-in: a ``SubAgentSpec`` only
    uses it when its ``factory_name`` matches a registered provider, so existing
    factory names are unaffected. A second registration under the same name is a
    conflict and raises ``ValueError``; pass ``override=True`` to replace it on
    purpose.
    """
    _register_provider(_SUBAGENT_PROVIDER_REGISTRY, "sub-agent", name, factory, override)


def supports_member_preparation(context: Any) -> bool:
    """Only opt in via a declared host hook, never through dynamically resolved attributes."""
    return callable(getattr(type(context), "prepare_member_providers", None))


def _as_built_list(built: Any) -> list:
    """Normalize a build result into a flat list, dropping ``None`` entries.

    Providers may return a single instance or a list; class-based builds return
    a single instance. Callers use this to uniformly flatten and to treat an
    empty list as "skip this capability".
    """
    if built is None:
        return []
    if isinstance(built, list):
        return [item for item in built if item is not None]
    return [built]


# ---------------------------------------------------------------------------
# TeamModelConfig (must precede specs that reference it)
# ---------------------------------------------------------------------------


class TeamModelConfig(BaseModel):
    """Serializable model configuration for a team role."""

    model_client_config: ModelClientConfig
    model_request_config: Optional[ModelRequestConfig] = None

    def build(self) -> "Model":
        """Create a Model instance from this config."""
        return Model(
            model_client_config=self.model_client_config,
            model_config=self.model_request_config,
        )


# Alias matching the harness naming convention; ``ModelSpec`` is the canonical
# import for callers that want a model-layer name. Both names refer to the
# same class object so identity checks (``is``) across import paths hold.
ModelSpec = TeamModelConfig


# ---------------------------------------------------------------------------
# Leaf spec types
# ---------------------------------------------------------------------------


class VisionModelSpec(BaseModel):
    """Serializable mirror of VisionModelConfig dataclass."""

    api_key: str = ""
    base_url: str = DEFAULT_OPENAI_BASE_URL
    model: str = DEFAULT_OPENAI_VISION_MODEL
    max_retries: int = 3

    def build(self) -> VisionModelConfig:
        return VisionModelConfig(**self.model_dump())


class AudioModelSpec(BaseModel):
    """Serializable mirror of AudioModelConfig dataclass."""

    api_key: str = ""
    base_url: str = DEFAULT_OPENAI_BASE_URL
    transcription_model: str = DEFAULT_OPENAI_AUDIO_TRANSCRIPTION_MODEL
    question_answering_model: str = DEFAULT_OPENAI_AUDIO_QA_MODEL
    max_retries: int = 3
    http_timeout: int = DEFAULT_AUDIO_HTTP_TIMEOUT
    max_audio_bytes: int = DEFAULT_MAX_AUDIO_BYTES
    acr_access_key: str = ""
    acr_access_secret: str = ""
    acr_base_url: str = DEFAULT_ACR_BASE_URL

    def build(self) -> AudioModelConfig:
        return AudioModelConfig(**self.model_dump())


class WorkspaceSpec(BaseModel):
    """Serializable workspace specification.

    Directories are auto-populated at build time based on language.

    When ``stable_base`` is True (default for team members), the workspace
    root is resolved to ``{repo_root}/.agent_teams/workspaces/`` so that it
    survives ephemeral worktree cleanup.  The caller (factory or team_agent)
    is responsible for resolving ``repo_root`` and rewriting ``root_path``
    before calling ``build()``.
    """

    root_path: str = "./"
    language: str = "cn"
    stable_base: bool = False
    """When True, workspace path is anchored under .agent_teams/workspaces/."""

    def build(self) -> Workspace:
        root_path = self.root_path or "./"
        return Workspace(root_path=root_path, language=self.language)


class ProgressiveToolSpec(BaseModel):
    """Progressive tool exposure configuration.

    When present on DeepAgentSpec, progressive tool loading is enabled.
    """

    enabled: bool = True
    search_limit: int = 5


class SysOperationSpec(BaseModel):
    """Serializable system operation specification."""

    id: str
    mode: OperationMode = OperationMode.LOCAL
    work_config: Optional[LocalWorkConfig] = None
    gateway_config: Optional[SandboxGatewayConfig] = None

    def build_card(self) -> SysOperationCard:
        return SysOperationCard(
            id=self.id,
            mode=self.mode,
            work_config=self.work_config,
            gateway_config=self.gateway_config,
        )

    def resolve(self) -> "SysOperation":
        """Get-or-create the live SysOperation for this spec.

        Idempotent across harness restarts. A member's sys_operation id is
        stable for the lifetime of the session, so when a team pauses and a new
        message rebuilds every member harness, the fresh build re-resolves the
        same resource id. ``add_sys_operation`` is a strict add that errors on a
        duplicate id, so resolve the existing instance first and only add when
        absent — otherwise each resume logs a spurious "resource already exist"
        error per member.

        Returns:
            The live SysOperation registered under this spec's id.
        """
        from openjiuwen.core.runner.runner import Runner

        card = self.build_card()
        sys_operation = Runner.resource_mgr.get_sys_operation(card.id)
        if sys_operation is None:
            Runner.resource_mgr.add_sys_operation(card)
            sys_operation = Runner.resource_mgr.get_sys_operation(card.id)
        return sys_operation


class RailSpec(BaseModel):
    """Declarative rail reference resolved via the rail provider registry."""

    type: str
    params: dict[str, Any] = {}

    def build(
        self,
        *,
        language: str,
        workspace: Optional[Workspace] = None,
        context: "BuildContext | None" = None,
    ) -> Any:
        """Build a rail instance (or a list of rails) via its registered provider.

        Args:
            language: Forwarded on the build context so the provider / class
                adapter injects it when the constructor accepts it.
            workspace: Forwarded on the build context (used by ``skill_use`` to
                resolve a default skills_dir from the workspace ``skills/`` node).
            context: Runtime carrier forwarded to the rail provider. When None,
                a minimal context carrying ``language`` + ``workspace`` is
                synthesized so providers still observe them.

        Returns:
            A rail, a list of rails, or ``None``; callers flatten the result.
            An unknown rail type (e.g. one persisted by an older release whose
            provider no longer exists) logs a warning and returns ``None`` so
            the remaining rails still build.
        """
        from openjiuwen.harness.manifest import ensure_builtin_elements_registered

        ensure_builtin_elements_registered()
        factory = _RAIL_PROVIDER_REGISTRY.get(self.type)
        if factory is None:
            logger.warning(
                "Unknown rail type '{}' in RailSpec; skipping it. This usually "
                "means the rail was removed or renamed in a newer release while "
                "the spec still references the old name (e.g. a session "
                "checkpoint persisted by an older version).",
                self.type,
            )
            return None
        if context is None:
            context = BuildContext(language=language, workspace=workspace)
        return factory(dict(self.params), context)


class BuiltinToolSpec(BaseModel):
    """Declarative tool reference resolved via the tool provider registry.

    Mirrors RailSpec: ``type`` selects a registered tool provider,
    ``params`` are forwarded to it. A class-based tool gets ``language``
    auto-injected by the class adapter when its constructor accepts it.
    """

    type: str
    params: dict[str, Any] = {}

    def build(
        self,
        *,
        language: str,
        tool_id: str | None = None,
        context: "BuildContext | None" = None,
    ) -> Any:
        """Construct a live Tool instance (or list) via its registered provider.

        Args:
            language: Forwarded on the build context so the provider / class
                adapter injects it when the constructor accepts it.
            tool_id: Reserved for per-member tool-id namespacing; not forwarded
                to the provider. Per-agent id qualification now happens at
                registration time in ``AbilityManager.add_ability`` (stateful
                tools get an agent-qualified id; stateless tools keep a shared
                bare id), so providers need not consume it.
            context: Runtime carrier forwarded to the tool provider. When None,
                a minimal context carrying ``language`` is synthesized.
        """
        from openjiuwen.harness.manifest import ensure_builtin_elements_registered

        ensure_builtin_elements_registered()
        factory = _TOOL_PROVIDER_REGISTRY.get(self.type)
        if factory is None:
            raise ValueError(f"Unknown tool type '{self.type}'. Registered types: {list(_TOOL_PROVIDER_REGISTRY)}")
        if context is None:
            context = BuildContext(language=language)
        return factory(dict(self.params), context)


# ---------------------------------------------------------------------------
# SubAgentSpec
# ---------------------------------------------------------------------------


class SubAgentSpec(BaseModel):
    """Serializable sub-agent specification."""

    agent_card: AgentCard
    system_prompt: str
    tools: list[ToolCard | BuiltinToolSpec] = []
    mcps: list[McpServerConfig] = []
    model: Optional[TeamModelConfig] = None
    rails: Optional[list[RailSpec]] = None
    skills: Optional[list[str]] = None
    workspace: Optional[WorkspaceSpec] = None
    sys_operation: Optional[SysOperationSpec] = None
    language: Optional[str] = None
    prompt_mode: Optional[str] = None
    enable_task_loop: bool = False
    max_iterations: Optional[int] = None
    factory_name: Optional[str] = None
    factory_kwargs: dict[str, Any] = {}
    origin: Optional[str] = None
    """Where this declaration comes from: ``preset`` or ``package:<package id>``."""

    def build(
        self,
        *,
        parent_model: Model,
        language: str,
        context: "BuildContext | None" = None,
    ) -> Any:
        """Materialize into a runtime SubAgentConfig.

        Args:
            parent_model: Fallback model when self.model is None.
            language: Resolved language for rail construction.
            context: Runtime carrier; if ``factory_name`` matches a registered
                sub-agent provider it builds the config directly.
        """
        from openjiuwen.harness.manifest import ensure_builtin_elements_registered

        ensure_builtin_elements_registered()
        if self.factory_name and self.factory_name in _SUBAGENT_PROVIDER_REGISTRY:
            built = _SUBAGENT_PROVIDER_REGISTRY[self.factory_name](dict(self.factory_kwargs), context)
            if self.origin is None:
                return built

            def with_origin(item):
                # Providers may cache configs. Only the declaration owns this label.
                if isinstance(item, SubAgentConfig) and item.origin is None:
                    return replace(item, origin=self.origin)
                return item

            return [with_origin(item) for item in built] if isinstance(built, list) else with_origin(built)

        from openjiuwen.harness.manifest.meta_elements import RAIL_FILE, SUBAGENT_SOURCE_HASHES_KEY, TOOL_FILE

        source_hashes: list[bytes] = []

        def file_context(workspace: Workspace | None = None) -> BuildContext:
            # Keep the snapshot local to this build, even when siblings share a context.
            base = context if context is not None else BuildContext(language=language, workspace=workspace)
            return base.derive(extras={**base.extras, SUBAGENT_SOURCE_HASHES_KEY: source_hashes})

        resolved_model = self.model.build() if self.model else None
        resolved_workspace = self.workspace.build() if self.workspace else None
        resolved_rails = None
        if self.rails:
            resolved_rails = []
            for rail_spec in self.rails:
                rail_context = file_context(resolved_workspace) if rail_spec.type == RAIL_FILE else context
                resolved_rails.extend(
                    _as_built_list(
                        rail_spec.build(language=language, workspace=resolved_workspace, context=rail_context),
                    ),
                )

        resolved_sys_op = self.sys_operation.resolve() if self.sys_operation else None

        # Resolve tools: BuiltinToolSpec → Tool instance, ToolCard passes through.
        sa_prefix = self.agent_card.id or self.agent_card.name
        resolved_tools: list = []
        for item in self.tools:
            if isinstance(item, BuiltinToolSpec):
                tid = f"{sa_prefix}.{item.type}"
                tool_context = file_context() if item.type == TOOL_FILE else context
                resolved_tools.extend(_as_built_list(item.build(language=language, tool_id=tid, context=tool_context)))
            else:
                resolved_tools.append(item)

        config = SubAgentConfig(
            agent_card=self.agent_card,
            system_prompt=self.system_prompt,
            tools=resolved_tools,
            mcps=list(self.mcps),
            model=resolved_model,
            rails=resolved_rails,
            skills=self.skills,
            workspace=resolved_workspace,
            sys_operation=resolved_sys_op,
            language=self.language,
            prompt_mode=self.prompt_mode,
            enable_task_loop=self.enable_task_loop,
            max_iterations=self.max_iterations,
            factory_name=self.factory_name,
            factory_kwargs=dict(self.factory_kwargs),
            origin=self.origin,
        )
        # Snapshot declaration containers: a caller can edit and reuse this spec.
        inputs = self.model_dump(include={"tools", "rails", "model"})
        for tool, entry in zip(self.tools, inputs["tools"]):
            if isinstance(tool, ToolCard) and "id" not in tool.model_fields_set:
                entry.pop("id", None)
        if self.model and "client_id" not in self.model.model_client_config.model_fields_set:
            inputs["model"]["model_client_config"].pop("client_id", None)
        config.declared_capabilities = (inputs, language, tuple(source_hashes))
        return config


# ---------------------------------------------------------------------------
# DeepAgentSpec
# ---------------------------------------------------------------------------


class DeepAgentSpec(BaseModel):
    """Fully JSON-serializable specification for constructing a DeepAgent.

    Serialize with ``model_dump_json()`` for network distribution.
    Deserialize with ``model_validate_json()`` and call ``build()``
    to obtain a live DeepAgent instance.
    """

    model: Optional[TeamModelConfig] = None
    card: Optional[AgentCard] = None
    tool_registration_mode: Literal["legacy", "event"] = "legacy"
    event_tool_types: Optional[list[str]] = None
    """Provider types whose concrete tools use the event path in event mode.

    ``None`` keeps the direct factory behavior of routing every concrete tool.
    Hosts that mix event-supported core providers with legacy platform
    providers can list the supported provider types explicitly.
    """
    tool_call_timeouts: ToolCallTimeouts = Field(default_factory=ToolCallTimeouts)
    subagent_timeouts: dict[str, SubagentTimeouts] = Field(default_factory=dict)
    subagent_registration_mode: Literal["legacy", "event"] = "legacy"
    event_subagent_types: Optional[list[str]] = None
    """Sub-agent card names whose configs use ``agent.register`` in event mode.

    ``None`` selects every resolved ``SubAgentConfig``; an empty list keeps
    all resolved sub-agents on the legacy static path.
    """
    rail_registration_mode: Literal["legacy", "event"] = "legacy"
    rail_registration_meta: Optional[dict[str, str]] = None
    """Optional metadata (profile/mode/role) passed to ``rail.register`` events."""
    system_prompt: Optional[str] = None
    tools: Optional[list[ToolCard | BuiltinToolSpec]] = None
    mcps: Optional[list[McpServerConfig]] = None
    subagents: Optional[list[SubAgentSpec]] = None
    rails: Optional[list[RailSpec]] = None
    enable_task_loop: bool = True
    enable_async_subagent: bool = False
    enable_subagent_runtime: bool = False
    add_general_purpose_agent: bool = False
    enable_security_rail: bool = True
    enable_model_anomaly_detection_rail: bool = True
    enable_tool_resilience_rail: bool = True
    max_iterations: Optional[int] = None
    workspace: Optional[WorkspaceSpec] = None
    cwd: Optional[str] = None
    """Shell working directory / relative-path base. Defaults to the workspace root."""
    project_root: Optional[str] = None
    """Project identity anchor. Defaults to ``cwd``."""
    skills: Optional[list[str]] = None
    agent_template_spec: dict[str, Any] | None = None
    """Serialized ``AgentTemplateSpec`` applied by async harness hosts.

    The value is deliberately plain data so a containing ``TeamAgentSpec``
    remains JSON-serializable across member spawn and recovery boundaries.
    ``NativeHarness`` re-validates it as an ``AgentTemplateSpec`` before the
    member starts running.
    """
    enable_skill_discovery: bool = False
    sys_operation: Optional[SysOperationSpec] = None
    language: Optional[str] = None
    prompt_mode: Optional[str] = None
    vision_model: Optional[VisionModelSpec] = None
    audio_model: Optional[AudioModelSpec] = None
    enable_read_image_multimodal: Optional[bool] = None
    """Whether read_file may attach images natively.

    ``None`` leaves it to the runtime probe; set it explicitly to skip that
    probe entirely (an agent that never reads images should say ``False``).
    """
    enable_sys_operation: bool = True
    """Whether this agent gets a sys_operation (filesystem / shell / code).

    ``False`` skips resolving one, so none of its tool resources are registered.
    Only meaningful for an agent that declares no such tools to begin with.
    """
    enable_task_planning: bool = False
    restrict_to_sandbox: bool = False
    auto_create_workspace: bool = True
    completion_timeout: float | None = 600.0
    progressive_tool: Optional[ProgressiveToolSpec] = None
    approval_required_tools: Optional[list[str]] = None
    context_engine_config: Optional[Any] = None
    kv_cache_affinity_config: Optional[KVCacheAffinityConfig] = None
    """Context engine configuration forwarded to ``DeepAgentConfig``.

    When set, this is passed to ``resolve_deep_agent_parts()`` and ultimately to
    ``DeepAgentConfig.context_engine_config``, which the inner ReAct agent
    reads to configure context compression (``context_window_tokens``,
    compressor thresholds, etc.).

    JSON-serializable — typically a dict matching ``ContextEngineConfig``
    or the model itself when used in-process.
    """

    def _resolve_tools(
        self,
        language: str,
        tool_id_prefix: str | None = None,
        context: "BuildContext | None" = None,
        registration_mode: Literal["legacy", "event"] = "legacy",
    ) -> tuple[list | None, list[Tool] | None]:
        """Resolve tools list: BuiltinToolSpec → Tool instance, ToolCard passes through."""
        if not self.tools:
            return None, None
        resolved: list = []
        event_tools: list[Tool] = []
        selected_event_types = set(self.event_tool_types or ())
        for item in self.tools:
            if isinstance(item, BuiltinToolSpec):
                tid = f"{tool_id_prefix}.{item.type}" if tool_id_prefix else None
                built = _as_built_list(item.build(language=language, tool_id=tid, context=context))
                resolved.extend(built)
                if registration_mode == "event" and (
                    self.event_tool_types is None or item.type in selected_event_types
                ):
                    event_tools.extend(tool for tool in built if isinstance(tool, Tool))
            else:
                resolved.append(item)
        return (
            resolved or None,
            event_tools
            if registration_mode == "event" and self.event_tool_types is not None
            else None,
        )

    def resolve_parts(self, context: "BuildContext | None" = None) -> Any:
        """Assemble this spec's DeepAgent parts without creating an instance.

        The provider-resolution half of :meth:`build`: resolves the model,
        rails (via provider + per-member ``BuildContext``), sub-agents, tools,
        and sys_operation, then delegates to ``resolve_deep_agent_parts``.
        Returns a ``DeepAgentParts``. A ``NativeHarness`` uses this to configure
        itself directly (forward construction, no throwaway template);
        :meth:`build` uses it to materialize a fresh ``DeepAgent``.

        Args:
            context: Optional runtime carrier forwarded to capability providers.
                A per-build view is derived with the resolved workspace and card
                id before rails / tools / sub-agents are built.
        """
        return self._resolve_with_context(context, self._provider_context(context))

    async def resolve_parts_async(
        self, context: BuildContext, *,
        prepare_rails: Callable[[DeepAgentSpec, BuildContext], Awaitable[dict[int, Any]]] | None = None,
    ) -> Any:
        """Prepare host resources on the exact member view used by the providers."""
        if not supports_member_preparation(context):
            return self.resolve_parts(context)
        build_ctx = self._provider_context(context)
        try:
            prepared = await prepare_rails(self, build_ctx) if prepare_rails else {}
            await build_ctx.prepare_member_providers(self)
            return self._resolve_with_context(context, build_ctx, prepared)
        except BaseException:
            cleanup = getattr(build_ctx, "discard_member_providers", None)
            if cleanup is not None:
                await cleanup()
            raise

    def _provider_context(self, context: BuildContext | None) -> BuildContext:
        from openjiuwen.harness.prompts import resolve_language

        llm_model = self.model.build() if self.model else None
        workspace = self.workspace.build() if self.workspace else None
        member_card_id = self.card.id if self.card else None

        if context is not None:
            # Team / caller-supplied context: derive so we do not mutate the
            # caller's fields; rebind extras because derive() is a shallow copy.
            build_ctx = context.derive(
                workspace=workspace,
                member_card_id=member_card_id,
                moa=None,
            )
            build_ctx.extras = dict(build_ctx.extras)
        else:
            # Harness cold start with no context: bootstrap a minimal carrier.
            build_ctx = BuildContext(
                language=resolve_language(self.language),
                workspace=workspace,
                member_card_id=member_card_id,
            )

        build_ctx.extras["_parent_model"] = llm_model
        return build_ctx

    def _resolve_with_context(
        self, context: BuildContext | None, build_ctx: BuildContext, prepared: dict[int, Any] | None = None,
    ) -> Any:
        from openjiuwen.harness.factory import resolve_deep_agent_parts
        from openjiuwen.harness.prompts import resolve_language

        language = resolve_language(self.language)
        workspace = build_ctx.workspace
        llm_model = build_ctx.extras["_parent_model"]
        vision_config = self.vision_model.build() if self.vision_model else None
        audio_config = self.audio_model.build() if self.audio_model else None
        system_prompt_sections = build_ctx.extras.pop(SYSTEM_PROMPT_SECTIONS_EXTRAS_KEY, None)

        extension_bus = get_extension_bus(build_ctx)
        tool_registration_mode = self.tool_registration_mode
        subagent_registration_mode = self.subagent_registration_mode
        rail_registration_mode = self.rail_registration_mode
        rail_registration_meta = dict(self.rail_registration_meta) if self.rail_registration_meta is not None else None
        if rail_registration_meta is not None and not rail_registration_meta.get("role") and build_ctx.role:
            rail_registration_meta["role"] = str(build_ctx.role)
        if extension_bus is None:
            tool_registration_mode = "legacy"
            subagent_registration_mode = "legacy"
            rail_registration_mode = "legacy"

        # Resolved before rails / sub-agents so the sub-agent factories can hand
        # it to their specs: a sub-agent that carries no sys_operation gets a
        # fresh LOCAL one from ``create_deep_agent``, which both ignores this
        # agent's sandbox (escaping onto the host) and turns on
        # ``restrict_to_sandbox`` against its own narrower workspace. Resolving
        # early is safe -- ``SysOperationSpec.resolve`` is get-or-create on a
        # stable id, so the later consumers see the same instance.
        sys_operation = self.sys_operation.resolve() if self.sys_operation else None
        build_ctx.extras[PARENT_SYS_OPERATION_EXTRAS_KEY] = sys_operation

        rails = None
        if self.rails:
            rails = []
            for index, rail_spec in enumerate(self.rails):
                if prepared and index in prepared:
                    built = prepared[index]
                else:
                    built = rail_spec.build(language=language, workspace=workspace, context=build_ctx)
                rails.extend(_as_built_list(built))
        subagents = None
        event_subagent_configs = None
        if self.subagents:
            from openjiuwen.harness.subagent_compose import build_composed_subagents

            resolved_subagents = build_composed_subagents(
                self.subagents,
                parent_model=llm_model,
                language=language,
                context=build_ctx,
            )
            build_ctx.finalize_subagent_configs(resolved_subagents)
            if subagent_registration_mode == "event":
                selected_event_types = set(self.event_subagent_types or ())
                event_subagent_configs = []
                for item in resolved_subagents:
                    if not isinstance(item, SubAgentConfig):
                        continue
                    if (
                        self.event_subagent_types is not None
                        and item.agent_card.name not in selected_event_types
                    ):
                        continue
                    event_subagent_configs.append(item)
                event_subagent_ids = {id(item) for item in event_subagent_configs}
                subagents = [
                    item for item in resolved_subagents
                    if id(item) not in event_subagent_ids
                ]
            else:
                subagents = resolved_subagents

        resolved_tools, event_tool_instances = self._resolve_tools(
            language,
            self.card.id if self.card else None,
            context=build_ctx,
            registration_mode=tool_registration_mode,
        )

        return resolve_deep_agent_parts(
            llm_model,
            card=self.card,
            tool_owner_id=build_ctx.tool_owner_id,
            tool_registration_mode=tool_registration_mode,
            tool_call_timeouts=self.tool_call_timeouts,
            subagent_timeouts=self.subagent_timeouts,
            subagent_registration_mode=subagent_registration_mode,
            rail_registration_mode=rail_registration_mode,
            rail_registration_meta=rail_registration_meta,
            event_tool_instances=event_tool_instances,
            event_subagent_configs=event_subagent_configs,
            extension_bus=extension_bus,
            system_prompt=self.system_prompt,
            system_prompt_sections=system_prompt_sections,
            tools=resolved_tools,
            mcps=self.mcps,
            subagents=subagents,
            rails=rails,
            enable_task_loop=self.enable_task_loop,
            enable_async_subagent=self.enable_async_subagent,
            enable_subagent_runtime=self.enable_subagent_runtime,
            add_general_purpose_agent=self.add_general_purpose_agent,
            enable_security_rail=self.enable_security_rail,
            enable_model_anomaly_detection_rail=self.enable_model_anomaly_detection_rail,
            enable_tool_resilience_rail=self.enable_tool_resilience_rail,
            max_iterations=self.max_iterations,
            workspace=workspace,
            cwd=self.cwd,
            project_root=self.project_root,
            skills=self.skills,
            enable_skill_discovery=self.enable_skill_discovery,
            sys_operation=sys_operation,
            language=self.language,
            prompt_mode=self.prompt_mode,
            vision_model_config=vision_config,
            audio_model_config=audio_config,
            enable_read_image_multimodal=self.enable_read_image_multimodal,
            enable_sys_operation=self.enable_sys_operation,
            enable_task_planning=self.enable_task_planning,
            restrict_to_work_dir=self.restrict_to_sandbox,
            auto_create_workspace=self.auto_create_workspace,
            completion_timeout=self.completion_timeout,
            context_engine_config=self.context_engine_config,
            kv_cache_affinity_config=self.kv_cache_affinity_config,
            trajectory_span_processor=getattr(build_ctx, "trajectory_span_processor", None),
            moa=getattr(context, "moa", None),
            **self._progressive_tool_kwargs(),
        )

    def build(self, context: "BuildContext | None" = None) -> "DeepAgent":
        """Materialize a live DeepAgent from this spec.

        Resolves the construction parts via :meth:`resolve_parts` and applies
        them onto a fresh ``DeepAgent`` instance.

        Args:
            context: Optional runtime carrier forwarded to capability providers.
                A per-build view is derived with the resolved workspace and card
                id before rails / tools / sub-agents are built.
        """
        from openjiuwen.harness.deep_agent import DeepAgent
        from openjiuwen.harness.factory import apply_deep_agent_parts

        parts = self.resolve_parts(context)
        agent = DeepAgent(parts.config.card)
        apply_deep_agent_parts(agent, parts)
        if context is not None:
            agent.ability_manager.execution_environment_resolver = context.resolve_execution_environment
        return agent

    def _progressive_tool_kwargs(self) -> dict[str, Any]:
        if self.progressive_tool is None:
            return {}
        pt = self.progressive_tool
        return {
            "progressive_tool_enabled": pt.enabled,
            "tool_search_limit": pt.search_limit,
        }


__all__ = [
    "AudioModelSpec",
    "BuiltinToolSpec",
    "DeepAgentSpec",
    "ModelSpec",
    "ProgressiveToolSpec",
    "RailSpec",
    "SubAgentSpec",
    "SysOperationSpec",
    "TeamModelConfig",
    "VisionModelSpec",
    "WorkspaceSpec",
    "register_rail_provider",
    "register_subagent_provider",
    "register_tool_provider",
]
