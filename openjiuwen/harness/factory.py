# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Factory function for creating DeepAgent instances."""

from __future__ import annotations

from dataclasses import dataclass
from os import PathLike, getenv
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Literal, Optional

from openjiuwen.core.common.logging import logger
from openjiuwen.core.foundation.llm.model import Model
from openjiuwen.core.foundation.tool import McpServerConfig, Tool, ToolCard
from openjiuwen.core.runner.runner import Runner
from openjiuwen.core.single_agent.rail.base import AgentRail
from openjiuwen.core.single_agent.schema.agent_card import AgentCard
from openjiuwen.core.sys_operation import (
    LocalWorkConfig,
    OperationMode,
    SysOperation,
    SysOperationCard,
)
from openjiuwen.harness.deep_agent import DeepAgent
from openjiuwen.harness.prompts import resolve_language
from openjiuwen.harness.prompts.tools.task_tool import GENERAL_PURPOSE_AGENT_DESC
from openjiuwen.harness.rails import (
    ModelAnomalyDetectionRail,
    SecurityRail,
    SkillUseRail,
    SubagentRail,
    SysOperationRail,
    TaskPlanningRail,
)
from openjiuwen.harness.rails.tool_call_resilience_rail import (
    ToolCallResilienceRail,
)
from openjiuwen.harness.schema.agent_mode import AgentMode
from openjiuwen.harness.schema.config import (
    AudioModelConfig,
    DeepAgentConfig,
    SubAgentConfig,
    VisionModelConfig,
    is_vision_model_config_complete,
)
from openjiuwen.harness.skills import collect_disabled_skills
from openjiuwen.harness.tools import create_vision_tools, is_free_search_enabled
from openjiuwen.harness.workspace.workspace import Workspace

if TYPE_CHECKING:
    from openjiuwen.agent_evolving.trajectory.processor import TrajectorySpanProcessor


def _is_disabled_free_search_tool(tool: Tool | ToolCard) -> bool:
    card = tool.card if isinstance(tool, Tool) else tool
    return card.name == "free_search" and not is_free_search_enabled()


def _append_env_online_training_rail(
    rails: list[AgentRail],
    trajectory_span_processor: TrajectorySpanProcessor | None,
) -> list[AgentRail]:
    """Append env-configured online training rail without exposing it to hosts.

    JiuwenSwarm and other harness hosts only need to set environment variables.
    The online-RL package owns the concrete rail selection and gateway wiring.
    """
    if getenv("USE_RL_ONLINE_RAIL", "").strip().lower() not in {"1", "true", "yes", "on"}:
        return rails

    try:
        from openjiuwen.agent_evolving.agent_rl.online.rail import (
            RLOnlineRail,
            build_rl_online_rail_from_env,
        )
    except ImportError as exc:
        logger.warning("Failed to import online training rail factory: %s", exc)
        return rails

    if any(isinstance(rail, RLOnlineRail) for rail in rails):
        return rails
    if trajectory_span_processor is None:
        logger.warning("Online training rail is enabled but no trajectory span processor is available")
        return rails
    rail = build_rl_online_rail_from_env(trajectory_span_processor=trajectory_span_processor)
    if rail is None:
        return rails
    return [*rails, rail]


def _normalize_tools(
    tools: Optional[List[Tool | ToolCard]],
) -> tuple[List[ToolCard], List[Tool]]:
    """Split mixed tool inputs into cards and concrete tool instances."""
    normalized_cards: List[ToolCard] = []
    tool_instances: List[Tool] = []

    for tool in tools or []:
        if _is_disabled_free_search_tool(tool):
            continue
        if isinstance(tool, Tool):
            tool_instances.append(tool)
            normalized_cards.append(tool.card)
            continue
        if isinstance(tool, ToolCard):
            normalized_cards.append(tool)
            continue
        raise TypeError(
            "tools must contain Tool or ToolCard instances, "
            f"got {type(tool).__name__}"
        )

    return normalized_cards, tool_instances


def _inject_general_purpose_subagent(
    subagents: Optional[List[SubAgentConfig | DeepAgent]],
    *,
    add_general_purpose_agent: bool,
    resolved_language: str,
    rails: Optional[List[AgentRail]],
    system_prompt: Optional[str],
    tools: Optional[List[Tool | ToolCard]],
    mcps: Optional[List[McpServerConfig]],
    model: Model,
    skills: Optional[List[str]],
    workspace: Optional[Workspace] = None,
    sys_operation: Optional[SysOperation] = None,
) -> list[SubAgentConfig | DeepAgent]:
    """Inject general-purpose subagent if requested and not already present.

    ``workspace`` and ``sys_operation`` are the parent agent's resolved values;
    the injected spec carries both so ``create_subagent`` keeps it inside the
    parent's filesystem boundary instead of minting a fresh LOCAL
    sys_operation for it (``create_subagent`` only adopts a spec's
    sys_operation when its workspace is set as well).
    """
    effective_subagents = list(subagents or [])
    if not add_general_purpose_agent:
        return effective_subagents

    has_gp = any(
        (isinstance(s, SubAgentConfig) and s.agent_card.name == "general-purpose")
        or (isinstance(s, DeepAgent) and getattr(getattr(s, "card", None), "name", None) == "general-purpose")
        for s in effective_subagents
    )
    if has_gp:
        return effective_subagents

    effective_subagents.insert(0, build_general_purpose_agent_config(
        resolved_language=resolved_language,
        rails=rails,
        system_prompt=system_prompt,
        tools=tools,
        mcps=mcps,
        model=model,
        skills=skills,
        workspace=workspace,
        sys_operation=sys_operation,
    ))
    return effective_subagents


def build_general_purpose_agent_config(
    *,
    resolved_language: str,
    rails: Optional[List[AgentRail]],
    system_prompt: Optional[str],
    tools: Optional[List[Tool | ToolCard]],
    mcps: Optional[List[McpServerConfig]],
    model: Model,
    skills: Optional[List[str]],
    workspace: Optional[Workspace] = None,
    sys_operation: Optional[SysOperation] = None,
) -> SubAgentConfig:
    """Build the standard general-purpose sub-agent configuration.

    Hosts may use this public builder when they need to route the resulting
    config through an event registration path instead of static injection.
    """
    desc = GENERAL_PURPOSE_AGENT_DESC.get(resolved_language, GENERAL_PURPOSE_AGENT_DESC["cn"])
    # Hosts such as Swarm mount independent authorization rails on child agents.
    gp_rails = [
        r for r in (rails or [])
        if not isinstance(r, SubagentRail) and getattr(r, "inherit_to_subagents", True)
    ]
    if not any(isinstance(r, SysOperationRail) for r in gp_rails):
        gp_rails = [SysOperationRail(), *gp_rails]
    gp_rails = gp_rails or None
    # SubagentRail renders ``spec.tools`` verbatim into the task_tool description, while
    # ``create_subagent`` re-enters ``create_deep_agent``, where a disabled free_search is
    # dropped again. Advertise only what the child will actually receive, and keep ``Tool``
    # instances as they are: downgrading them to cards would stop the child from binding its
    # own instances, and reusing the caller's ``normalized_tools`` would also leak the
    # vision tool cards (parent-scoped ids, and no ``vision_model_config`` is forwarded).
    inherited_tools = [tool for tool in (tools or []) if not _is_disabled_free_search_tool(tool)]
    return SubAgentConfig(
        agent_card=AgentCard(name="general-purpose", description=desc),
        system_prompt=system_prompt or "",
        tools=inherited_tools,
        mcps=list(mcps or []),
        model=model,
        skills=skills,
        rails=gp_rails,
        workspace=workspace,
        sys_operation=sys_operation,
        restrict_to_work_dir=False,
    )


@dataclass
class DeepAgentParts:
    """Assembled DeepAgent construction inputs, decoupled from any instance.

    ``resolve_deep_agent_parts`` produces these from raw inputs (pure assembly,
    no DeepAgent created); ``apply_deep_agent_parts`` materializes them onto a
    target DeepAgent. This lets a ``NativeHarness`` configure itself directly
    from a spec instead of building a throwaway template DeepAgent and copying
    its config + rails across.

    Attributes:
        config: The assembled ``DeepAgentConfig`` (rails not embedded here;
            they travel in ``rails`` and are applied via ``add_rail``).
        rails: User-supplied rails followed by the auto-added default rails,
            in mount order.
        tool_cards: Tool cards to register on the agent's ability manager.
        tool_instances: Concrete tool instances to register on the shared
            resource manager so their cards become executable. In event mode
            the selected instances are queued and flushed through
            ``tool.register``; unselected instances retain the legacy path.
        event_tool_instances: Optional subset of ``tool_instances`` that must
            use the event path. ``None`` means all concrete instances use the
            event path, preserving the direct factory API's event-mode
            behavior.
        extension_bus: Optional live EventBus used by prompt attachment events;
            it is intentionally not part of ``DeepAgentConfig``.
    """

    config: DeepAgentConfig
    rails: List[AgentRail]
    tool_cards: List[ToolCard]
    tool_instances: List[Tool]
    event_tool_instances: Optional[List[Tool]] = None
    extension_bus: Any = None


def _validate_reused_local_sys_operation(
    sys_operation_obj: SysOperation,
    *,
    sysop_id: str,
    expected_work_config: LocalWorkConfig,
) -> None:
    """Reject a registered ``SysOperation`` whose policy differs from the one this build asked for.

    ``sysop_id`` (``"{card.name}_{card.id}"``) is stable across rebuilds, so an
    entry already registered under it is normally this agent's own earlier
    instance and is reused as-is. It may instead belong to a sibling sharing the
    card identity, to a host that registered its own card under that id, or to
    the winner of a concurrent ``add_sys_operation`` race. Validating the
    registered operation's mode and ``LocalWorkConfig`` at build time prevents
    silently running this agent under a conflicting policy instead of
    ``expected_work_config``.

    Args:
        sys_operation_obj: The instance found under ``sysop_id``.
        sysop_id: Registry id the instance was looked up under.
        expected_work_config: The ``LocalWorkConfig`` this build would register.

    Raises:
        ValueError: If the instance is not ``OperationMode.LOCAL`` or its
            ``work_config`` differs from ``expected_work_config``.
    """
    remediation = (
        "Use a distinct AgentCard.id or pass an independently owned "
        "`sys_operation` configured with the requested policy. To reuse this "
        "id, have its owner finish tearing down all users of the existing "
        "registration before removing it and rebuilding."
    )
    mode = getattr(sys_operation_obj, "mode", None)
    if mode != OperationMode.LOCAL:
        raise ValueError(
            f"SysOperation '{sysop_id}' is registered with operation mode "
            f"'{getattr(mode, 'value', mode)}' but this agent requires "
            f"'{OperationMode.LOCAL.value}'. {remediation}"
        )
    existing_work_config = getattr(sys_operation_obj, "work_config", None)
    if existing_work_config != expected_work_config:
        raise ValueError(
            f"SysOperation '{sysop_id}' is registered with a conflicting LocalWorkConfig: "
            f"found {existing_work_config!r}, expected {expected_work_config!r}. {remediation}"
        )


def resolve_deep_agent_parts(
    model: Model,
    *,
    card: Optional[AgentCard] = None,
    tool_owner_id: Optional[str] = None,
    tool_registration_mode: Literal["legacy", "event"] = "legacy",
    subagent_registration_mode: Literal["legacy", "event"] = "legacy",
    rail_registration_mode: Literal["legacy", "event"] = "legacy",
    rail_registration_meta: Optional[dict[str, str]] = None,
    system_prompt: Optional[str] = None,
    tools: Optional[List[Tool | ToolCard]] = None,
    event_tool_instances: Optional[List[Tool]] = None,
    mcps: Optional[List[McpServerConfig]] = None,
    subagents: Optional[List[SubAgentConfig | DeepAgent]] = None,
    event_subagent_configs: Optional[List[SubAgentConfig]] = None,
    rails: Optional[List[AgentRail]] = None,
    enable_task_loop: bool = False,
    enable_async_subagent: bool = False,
    enable_subagent_runtime: bool = False,
    add_general_purpose_agent: bool = False,
    max_iterations: Optional[int] = None,
    workspace: Optional[str | Workspace] = None,
    skills: Optional[List[str]] = None,
    backend: Optional[Any] = None,
    sys_operation: Optional[SysOperation] = None,
    language: Optional[str] = None,
    prompt_mode: Optional[str] = None,
    vision_model_config: Optional[VisionModelConfig] = None,
    audio_model_config: Optional[AudioModelConfig] = None,
    enable_read_image_multimodal: Optional[bool] = None,
    enable_task_planning: bool = False,
    restrict_to_work_dir: bool = True,
    default_mode: AgentMode = AgentMode.NORMAL,
    model_selection: Optional[Dict[Model, str]] = None,
    parallel_tool_calls: bool = True,
    enable_security_rail: bool = True,
    enable_model_anomaly_detection_rail: bool = True,
    enable_sys_operation: bool = True,
    trajectory_span_processor: TrajectorySpanProcessor | None = None,
    extension_bus: Any = None,
    **config_kwargs: Any,
) -> DeepAgentParts:
    """Assemble DeepAgent config + rails + tools without creating an instance.

    The pure-assembly half of :func:`create_deep_agent`: normalizes tools,
    injects the optional general-purpose sub-agent, resolves workspace /
    sys_operation, builds the ``DeepAgentConfig``, and computes the auto-added
    default rails (Security / TaskPlanning / SkillUse / Subagent) that the
    caller did not already provide. Returns a :class:`DeepAgentParts` that
    :func:`apply_deep_agent_parts` materializes onto a target agent.

    Args:
        enable_sys_operation: Whether to resolve a sys_operation for the agent.
            Set False for an agent that owns no filesystem / shell / code tools;
            its ``config.sys_operation`` is then None and no tool resources are
            registered for it. Other arguments are documented on
            :func:`create_deep_agent`.
        extension_bus: Optional live EventBus for prompt attachment events.
        event_tool_instances: Optional subset of concrete ``tools`` that uses
            the event registration path when ``tool_registration_mode`` is
            ``event``. ``None`` selects all concrete tools.
    """
    if card is None:
        card = AgentCard(
            name="deep_agent",
            description="DeepAgent instance",
        )

    normalized_tools, tool_instances = _normalize_tools(tools)

    resolved_language = resolve_language(language)
    vision_tools_enabled = is_vision_model_config_complete(vision_model_config)
    if vision_tools_enabled:
        existing_tool_names = {card.name for card in normalized_tools}
        for tool in create_vision_tools(
            language=resolved_language,
            vision_model_config=vision_model_config,
            agent_id=card.id,
        ):
            if tool.card.name in existing_tool_names:
                continue
            tool_instances.append(tool)
            normalized_tools.append(tool.card)
            existing_tool_names.add(tool.card.name)

    if not workspace:
        workspace_obj = Workspace(root_path="./", language=resolved_language)
    elif isinstance(workspace, (str, PathLike)):
        workspace_obj = Workspace(root_path=str(workspace), language=resolved_language)
    else:
        workspace_obj = workspace

    if not enable_sys_operation:
        # An agent with no filesystem / shell / code surface: skip the
        # sys_operation entirely rather than registering its ~16 tool resources
        # only to tear them down again at the end of a one-shot run.
        sys_operation_obj = None
    elif not isinstance(sys_operation, SysOperation):
        sysop_id = f"{card.name}_{card.id}"
        expected_work_config = LocalWorkConfig(
            shell_allowlist=None,
            restrict_to_sandbox=restrict_to_work_dir,
        )
        # Get-or-create: the id is stable across rebuilds (a member harness is
        # reconstructed on every team resume), and add_sys_operation is a strict
        # add that errors on a duplicate id. Resolve the existing instance first
        # so a rebuild does not log a spurious "resource already exist" error.
        sys_operation_obj = Runner.resource_mgr.get_sys_operation(sysop_id)
        if sys_operation_obj is None:
            sysop_card = SysOperationCard(
                id=sysop_id,
                mode=OperationMode.LOCAL,
                work_config=expected_work_config,
            )
            add_result = Runner.resource_mgr.add_sys_operation(sysop_card)
            if add_result.is_err():
                logger.error(f"add_sys_operation failed: {add_result.msg()}")
            sys_operation_obj = Runner.resource_mgr.get_sys_operation(sysop_id)
        if sys_operation_obj is not None:
            # Covers both the cache hit above and the post-add lookup: a
            # concurrent caller may have registered an incompatible instance
            # under the same id in between (add_sys_operation is a strict add,
            # so ours is the one that gets rejected).
            _validate_reused_local_sys_operation(
                sys_operation_obj,
                sysop_id=sysop_id,
                expected_work_config=expected_work_config,
            )
    else:
        sys_operation_obj = sys_operation

    # Injected after the workspace / sys_operation are resolved so the
    # general-purpose sub-agent can carry them: a spec without both makes
    # create_subagent fall back to a fresh LOCAL sys_operation, which leaves
    # this agent's sandbox behind.
    if subagent_registration_mode == "event":
        raw_subagents = list(subagents or [])
        if add_general_purpose_agent:
            raw_subagents = _inject_general_purpose_subagent(
                raw_subagents,
                add_general_purpose_agent=True,
                resolved_language=resolved_language,
                rails=rails,
                system_prompt=system_prompt,
                tools=tools,
                mcps=mcps,
                model=model,
                skills=skills,
                workspace=workspace_obj,
                sys_operation=sys_operation_obj,
            )
        if event_subagent_configs is None:
            event_subagent_configs = [
                item for item in raw_subagents if isinstance(item, SubAgentConfig)
            ]
            effective_subagents = [
                item for item in raw_subagents if not isinstance(item, SubAgentConfig)
            ]
        else:
            event_ids = {id(item) for item in event_subagent_configs}
            effective_subagents = [
                item for item in raw_subagents if id(item) not in event_ids
            ]
    else:
        effective_subagents = _inject_general_purpose_subagent(
            subagents,
            add_general_purpose_agent=add_general_purpose_agent,
            resolved_language=resolved_language,
            rails=rails,
            system_prompt=system_prompt,
            tools=tools,
            mcps=mcps,
            model=model,
            skills=skills,
            workspace=workspace_obj,
            sys_operation=sys_operation_obj,
        )

    config = DeepAgentConfig(
        model=model,
        card=card,
        tool_owner_id=tool_owner_id,
        tool_registration_mode=tool_registration_mode,
        subagent_registration_mode=subagent_registration_mode,
        rail_registration_mode=rail_registration_mode,
        rail_registration_meta=dict(rail_registration_meta) if rail_registration_meta is not None else None,
        event_subagent_configs=event_subagent_configs,
        system_prompt=system_prompt,
        enable_task_loop=enable_task_loop,
        max_iterations=max_iterations,
        subagents=effective_subagents or None,
        tools=normalized_tools or None,
        mcps=mcps,
        workspace=workspace_obj,
        skills=skills,
        backend=backend,
        sys_operation=sys_operation_obj,
        language=resolved_language,
        prompt_mode=prompt_mode,
        vision_model_config=vision_model_config,
        audio_model_config=audio_model_config,
        enable_read_image_multimodal=enable_read_image_multimodal,
        enable_async_subagent=enable_async_subagent,
        enable_subagent_runtime=enable_subagent_runtime,
        add_general_purpose_agent=add_general_purpose_agent,
        default_mode=default_mode,
        parallel_tool_calls=parallel_tool_calls,
        restrict_to_work_dir=restrict_to_work_dir,
    )

    # Forward extra kwargs to config fields
    for key, value in config_kwargs.items():
        if hasattr(config, key):
            setattr(config, key, value)
        else:
            logger.warning(f"Unknown DeepAgentConfig field '{key}', ignored")

    all_rails: List[AgentRail] = list(rails or [])

    # Auto-add default rails that the caller did not explicitly provide.
    # Each entry: (RailClass, should_add, make_rail)
    user_provided_rail_types = {type(r) for r in rails} if rails else set()

    def _already_provided(rail_cls: type) -> bool:
        return any(issubclass(t, rail_cls) for t in user_provided_rail_types)

    def _make_skill_rail() -> SkillUseRail:
        skills_dirs: list[str] = []
        skills_base = workspace_obj.get_node_path("skills")
        if skills_base:
            skills_dirs.append(str(skills_base))
        # Aggregate skills from each team workspace mounted under
        # ``.team/{team_id}``; the team mount is a symlink to the shared
        # workspace root, so the team-shared skills live at
        # ``{target}/skills``. Paths are added even when they do not yet
        # exist — SkillUseRail skips missing directories at refresh time.
        for _team_id, target_path in workspace_obj.list_team_links():
            skills_dirs.append(str(Path(target_path) / "skills"))
        disabled_skills = collect_disabled_skills(skills_dirs)
        # ``include_tools`` registers read_file / code / bash so skills can do
        # file/shell ops. When a SysOperationRail is already mounted it owns
        # those tools (and refresh-binds them to the live sys_operation), so
        # re-registering here only double-registers over its ids — every build
        # then logs a refresh + duplicate-ability warning per overlapping tool.
        # Defer to SysOperationRail when present; only include the fallback set
        # when no fs rail provides them.
        include_tools = not _already_provided(SysOperationRail)
        return SkillUseRail(
            skills_dir=skills_dirs,
            skill_mode="all",
            disabled_skills=disabled_skills or None,
            include_tools=include_tools,
            max_skills=config.skill_budget_max_skills,
            max_total_chars=config.skill_budget_max_total_chars,
        )

    def _make_task_planning_rail() -> TaskPlanningRail:
        return TaskPlanningRail(model_selection=model_selection)

    default_rails = [
        (SecurityRail, enable_security_rail, lambda: SecurityRail()),
        (
            ModelAnomalyDetectionRail,
            enable_model_anomaly_detection_rail,
            lambda: ModelAnomalyDetectionRail(),
        ),
        (TaskPlanningRail, enable_task_planning, _make_task_planning_rail),
        (SkillUseRail, bool(skills) or config.enable_skill_discovery, _make_skill_rail),
        (SubagentRail, bool(effective_subagents or event_subagent_configs),
         lambda: SubagentRail(
             enable_async_subagent=enable_async_subagent,
             enable_subagent_runtime=enable_subagent_runtime,
         )),
        (ToolCallResilienceRail, config.enable_tool_resilience_rail, lambda: ToolCallResilienceRail()),
    ]
    for rail_cls, should_add, make_rail in default_rails:
        if should_add and not _already_provided(rail_cls):
            all_rails.append(make_rail())
    all_rails = _append_env_online_training_rail(all_rails, trajectory_span_processor)

    return DeepAgentParts(
        config=config,
        rails=all_rails,
        tool_cards=normalized_tools,
        tool_instances=tool_instances,
        event_tool_instances=event_tool_instances,
        extension_bus=extension_bus,
    )


def apply_deep_agent_parts(agent: DeepAgent, parts: DeepAgentParts) -> None:
    """Apply resolved :class:`DeepAgentParts` onto a target DeepAgent.

    Configures the agent from ``parts.config`` (rebuilding its inner
    ReActAgent), registers concrete tool instances on the shared resource
    manager, adds tool cards to the ability manager, and queues all rails for
    lazy async init. The target may be a fresh ``DeepAgent`` (the
    :func:`create_deep_agent` path) or a ``NativeHarness`` configuring itself
    (forward construction, no throwaway template).
    """
    agent.set_extension_bus(parts.extension_bus)
    event_tool_instances = (
        parts.tool_instances
        if parts.event_tool_instances is None
        else parts.event_tool_instances
    )
    event_tool_card_ids = {
        tool.card.id
        for tool in event_tool_instances
        if isinstance(tool, Tool) and tool.card is not None
    }
    agent.configure(
        parts.config,
        defer_event_tool_registration=(
            parts.config.tool_registration_mode == "event"
            and getattr(agent, "deep_config", None) is not None
        ),
        deferred_event_tool_card_ids=event_tool_card_ids,
    )

    # Register concrete tool instances through the selected startup path. The
    # instance cards are the same objects carried in ``parts.tool_cards`` (see
    # ``_normalize_tools``), so track them to avoid double-adding below.
    instance_card_ids: set[int] = set()
    event_tool_ids = {id(tool) for tool in event_tool_instances}
    if parts.tool_instances:
        for tool in parts.tool_instances:
            if (
                parts.config.tool_registration_mode == "event"
                and id(tool) in event_tool_ids
            ):
                agent.queue_tool_registration(tool)
            else:
                agent.ability_manager.add_ability(tool.card, tool)
            if tool.card is not None:
                instance_card_ids.add(id(tool.card))

    # Register the remaining pure ToolCards (references to globally-registered
    # tools) on the shared ability manager; instance cards are already added.
    if parts.tool_cards:
        for tool_card in parts.tool_cards:
            if id(tool_card) in instance_card_ids:
                continue
            agent.ability_manager.add(tool_card)

    # Queue rails for lazy async registration (user rails + default rails)
    for rail_inst in parts.rails:
        agent.add_rail(rail_inst)


def create_deep_agent(
    model: Model,
    *,
    card: Optional[AgentCard] = None,
    tool_owner_id: Optional[str] = None,
    tool_registration_mode: Literal["legacy", "event"] = "legacy",
    subagent_registration_mode: Literal["legacy", "event"] = "legacy",
    rail_registration_mode: Literal["legacy", "event"] = "legacy",
    rail_registration_meta: Optional[dict[str, str]] = None,
    system_prompt: Optional[str] = None,
    tools: Optional[List[Tool | ToolCard]] = None,
    event_tool_instances: Optional[List[Tool]] = None,
    mcps: Optional[List[McpServerConfig]] = None,
    subagents: Optional[List[SubAgentConfig | DeepAgent]] = None,
    event_subagent_configs: Optional[List[SubAgentConfig]] = None,
    rails: Optional[List[AgentRail]] = None,
    enable_task_loop: bool = False,
    enable_async_subagent: bool = False,
    enable_subagent_runtime: bool = False,
    add_general_purpose_agent: bool = False,
    max_iterations: Optional[int] = None,
    workspace: Optional[str | Workspace] = None,
    skills: Optional[List[str]] = None,
    backend: Optional[Any] = None,
    sys_operation: Optional[SysOperation] = None,
    language: Optional[str] = None,
    prompt_mode: Optional[str] = None,
    vision_model_config: Optional[VisionModelConfig] = None,
    audio_model_config: Optional[AudioModelConfig] = None,
    enable_read_image_multimodal: Optional[bool] = None,
    enable_task_planning: bool = False,
    restrict_to_work_dir: bool = True,
    default_mode: AgentMode = AgentMode.NORMAL,
    model_selection: Optional[Dict[Model, str]] = None,
    parallel_tool_calls: bool = True,
    enable_security_rail: bool = True,
    enable_model_anomaly_detection_rail: bool = True,
    extension_bus: Any = None,
    **config_kwargs: Any,
) -> DeepAgent:
    """Create and configure a DeepAgent instance.

    This is the primary entry point for constructing a
    DeepAgent. The function is synchronous; rails are
    queued and async-registered on the first invoke().

    Args:
        model: Pre-constructed Model instance.
        card: Agent identity card. If None, a default
            card is created. Its id is the persistence identity used in
            checkpointer keys, so it must stay stable across restarts.
        tool_owner_id: Owner id qualifying this agent's stateful tool
            registrations. Defaults to ``card.id``; pass it when several live
            agents share one card identity (e.g. one adapter per session) so
            their tool instances do not overwrite each other.
        system_prompt: System prompt for the inner
            ReActAgent.
        tools: Tool instances or tool cards to register on the agent.
        event_tool_instances: Optional subset of ``tools`` to register through
            ``tool.register`` in event mode. ``None`` selects all concrete
            instances.
        mcps: MCP server configs to register on the agent.
        subagents: Sub-agent specification or sub-agent instance,
            supports subagent using different model, tools and prompt.
        rails: AgentRail instances to register.
        enable_task_loop: Enable outer task loop (P1).
        enable_async_subagent: Enable async subagent mode (default False).
            When True and subagents are configured, SubagentRail registers session tools for async subagent spawning;
            When False, it registers synchronous task tools.
        add_general_purpose_agent: Add general-purpose agent.
             When True, a general-purpose agent is added as sub-agents.
        max_iterations: Max inner ReAct iterations per
            invoke. ``None`` means unbounded.
        workspace: Workspace path for file operations.
        skills: Skill definitions (P1).
        backend: Backend protocol instance (P2).
        sys_operation: System operation.
        extension_bus: Optional live EventBus for prompt attachment events;
            it is not serialized into the agent config.
        vision_model_config: Shared vision-model
            configuration injected into all vision
            tools registered by DeepAgent rails.
        audio_model_config: Shared audio-model
            configuration injected into all audio
            tools registered by DeepAgent rails.
        enable_read_image_multimodal: Controls read_file native image attachment.
            None (default): probe the agent model once during lazy init.
            True: always attach image bytes as multimodal input.
            False: return image metadata only and suggest vision tools.
        enable_task_planning: Enable task_planning_rail.
        restrict_to_work_dir: If True, restrict file access to workspace directory.
            If False, allow access to any path including system root.
        default_mode: Initial agent mode (``AgentMode.NORMAL`` or ``AgentMode.PLAN``).
        enable_security_rail: Enable the default SecurityRail that injects the
            safety prompt section. Explicitly supplied security rails are kept.
        enable_model_anomaly_detection_rail: Enable default ModelAnomalyDetectionRail
            for stream frame timeout, repeated-output retries, and tool-loop compaction.
        model_selection: Optional model selection config for TaskPlanningRail.
            Dict mapping Model instance to description string. When provided along with
            enable_task_planning, TaskPlanningRail will be configured with model selection,
            allowing different models to be used for different subtasks.
        **config_kwargs: Extra fields forwarded to
            DeepAgentConfig.

    Returns:
        Configured DeepAgent instance ready for
        invoke()/stream().
    """
    parts = resolve_deep_agent_parts(
        model,
        card=card,
        tool_owner_id=tool_owner_id,
        tool_registration_mode=tool_registration_mode,
        subagent_registration_mode=subagent_registration_mode,
        rail_registration_mode=rail_registration_mode,
        rail_registration_meta=rail_registration_meta,
        system_prompt=system_prompt,
        tools=tools,
        event_tool_instances=event_tool_instances,
        mcps=mcps,
        subagents=subagents,
        event_subagent_configs=event_subagent_configs,
        rails=rails,
        enable_task_loop=enable_task_loop,
        enable_async_subagent=enable_async_subagent,
        enable_subagent_runtime=enable_subagent_runtime,
        add_general_purpose_agent=add_general_purpose_agent,
        max_iterations=max_iterations,
        workspace=workspace,
        skills=skills,
        backend=backend,
        sys_operation=sys_operation,
        language=language,
        prompt_mode=prompt_mode,
        vision_model_config=vision_model_config,
        audio_model_config=audio_model_config,
        enable_read_image_multimodal=enable_read_image_multimodal,
        enable_task_planning=enable_task_planning,
        restrict_to_work_dir=restrict_to_work_dir,
        default_mode=default_mode,
        model_selection=model_selection,
        parallel_tool_calls=parallel_tool_calls,
        enable_security_rail=enable_security_rail,
        enable_model_anomaly_detection_rail=enable_model_anomaly_detection_rail,
        extension_bus=extension_bus,
        **config_kwargs,
    )
    agent = DeepAgent(parts.config.card, extension_bus=parts.extension_bus)
    apply_deep_agent_parts(agent, parts)
    return agent
