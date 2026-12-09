# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Spawn an external CLI agent as an in-process team member.

Mirrors :func:`inprocess_spawn`, but the member's brain is a third-party CLI
subprocess driven by an ``ExternalCliRuntime`` instead of a local DeepAgent.
The TeamAgent shell (coordination, mailbox, member handle) runs in the
current process; the CLI binary is the only separate process. The runtime is
built before ``configure`` (the subprocess launch is async) and injected so
the configurator skips DeepAgent / rail / memory setup.
"""

from __future__ import annotations

import asyncio
import contextvars
import os
from typing import TYPE_CHECKING, Any, Optional

from openjiuwen.agent_teams.external.cli_agent import TEAM_MCP_SERVER_NAME
from openjiuwen.agent_teams.external.cli_agent.backends import backend_for
from openjiuwen.agent_teams.external.cli_agent.model_compat import (
    _external_cli_provider_name,  # noqa: F401  re-exported for test_external_cli_model_provider
)
from openjiuwen.agent_teams.external.cli_agent.model_compat import (
    provider_filter_for_cli,
)
from openjiuwen.agent_teams.external.cli_agent.model_compat import (
    team_model_config_to_external as _team_model_config_to_external,
)
from openjiuwen.agent_teams.external.cli_agent.spawn import build_cli_runtime
from openjiuwen.agent_teams.paths import team_workspace_dir
from openjiuwen.agent_teams.prompts import build_team_member_system_prompt
from openjiuwen.agent_teams.schema.status import MemberStatus
from openjiuwen.agent_teams.spawn.inprocess_handle import InProcessSpawnHandle
from openjiuwen.core.common.logging import team_logger
from openjiuwen.harness_providers.skills import install_skills, normalize_skills

if TYPE_CHECKING:
    from openjiuwen.agent_teams.agent.team_agent import TeamAgent
    from openjiuwen.agent_teams.schema.team import (
        ExternalCliAgentSpec,
        ExternalCliModelConfig,
        TeamAgentSpec,
        TeamRuntimeContext,
    )
    from openjiuwen.agent_teams.team_context import TeamContextTracker
    from openjiuwen.agent_teams.tools.team import TeamBackend


def _negotiate_provider_endpoint(
    ctx: "TeamRuntimeContext",
    config: ExternalCliModelConfig | None,
) -> ExternalCliModelConfig | None:
    """Drop an endpoint model a third-party provider cannot run on.

    A built-in model passes through (the provider's ``model_config`` decides
    whether it can run it); an endpoint model reaches the provider only when
    its card declares ``ENDPOINT_MODELS``, otherwise the member keeps the
    endpoints its CLI is configured with.
    """
    if config is None or (config.api_base is None and config.provider is None):
        return config
    from openjiuwen.agent_teams.external.cli_agent.backends import provider_takes_endpoint_models

    if provider_takes_endpoint_models(ctx.cli_agent or ""):
        return config
    team_logger.info(
        "[external-cli] provider {} takes no endpoint models; member {} keeps its CLI's own model",
        ctx.cli_agent,
        ctx.member_name,
    )
    return None


def _negotiate_provider_fallback(
    ctx: "TeamRuntimeContext",
    config: ExternalCliModelConfig | None,
) -> ExternalCliModelConfig | None:
    """Drop a fallback model a third-party provider cannot switch to.

    The fallback reaches the provider only when ``takes_auth_fallback`` holds:
    its card declares ``AUTH_FALLBACK`` and, since the fallback is a pool
    entry, ``ENDPOINT_MODELS``.
    """
    if config is None:
        return None
    from openjiuwen.agent_teams.external.cli_agent.backends import takes_auth_fallback

    if takes_auth_fallback(ctx.cli_agent or ""):
        return config
    team_logger.info(
        "[external-cli] provider {} has no authentication fallback; member {} runs without one",
        ctx.cli_agent,
        ctx.member_name,
    )
    return None


def _pool_model_runs_on(member_model: Any, cli_agent: str | None) -> bool:
    """Return whether a pool-allocated model speaks a protocol the CLI can run.

    Only the built-in Claude / Codex kinds are filtered here; a third-party
    provider's endpoint is negotiated against its card afterwards.
    """
    if not cli_agent:
        return True
    backend = backend_for(cli_agent)
    if backend is not None and backend.kind == "provider":
        return True
    provider_filter = provider_filter_for_cli(cli_agent)
    if provider_filter is None:
        return True
    client_config = getattr(member_model, "model_client_config", None)
    return provider_filter(str(getattr(client_config, "client_provider", "") or ""))


def _resolve_member_models(
    ctx: "TeamRuntimeContext",
    cli_cfg: "ExternalCliAgentSpec | None",
) -> "tuple[ExternalCliModelConfig | None, ExternalCliModelConfig | None]":
    """Pick the model an external CLI member runs on, and its authentication fallback.

    In order: the built-in model chosen for the member, the pool allocation
    (when it converts to the CLI's provider), the kind's static config.

    Returns:
        The primary model config and the fallback config, either may be None.
    """
    # When the pool allocator assigned a model to this member, convert it to
    # an ExternalCliModelConfig, filtering by provider compatibility: Claude
    # needs Anthropic, Codex needs OpenAI-compatible. Falls back to the static
    # spec config when no pool allocation or no provider match exists.
    external_model_config = cli_cfg.external_model_config if cli_cfg is not None else None
    fallback_external_model_config = None
    if ctx.builtin_model is not None:
        # A built-in model runs on the CLI's own login: it replaces both the
        # pool endpoint and the static endpoint config.
        team_logger.info(
            "[external-cli] member {} using built-in model: model={} effort={}",
            ctx.member_name,
            ctx.builtin_model.model,
            ctx.builtin_model.effort,
        )
        external_model_config = ctx.builtin_model
    elif ctx.member_model is not None and not _pool_model_runs_on(ctx.member_model, ctx.cli_agent):
        # A teammate's pool model is drawn with the CLI's provider filter, a
        # leader's is drawn before its harness is known, so it can name an
        # endpoint the CLI cannot speak (an OpenAI-protocol model for Claude).
        team_logger.info(
            "[external-cli] member {} pool model is incompatible with cli_agent {}; using static config",
            ctx.member_name,
            ctx.cli_agent,
        )
    elif ctx.member_model is not None:
        pool_model_config = _team_model_config_to_external(ctx.member_model, cli_agent=ctx.cli_agent)
        if pool_model_config is not None:
            team_logger.info(
                "[external-cli] member {} using pool-allocated model: provider={} model={} api_base={}",
                ctx.member_name,
                pool_model_config.provider,
                pool_model_config.model,
                pool_model_config.api_base,
            )
            external_model_config = pool_model_config
        else:
            team_logger.info(
                "[external-cli] member {} pool model conversion returned None; falling back to static config",
                ctx.member_name,
            )
    else:
        team_logger.info(
            "[external-cli] member {} no pool model assigned; using static config",
            ctx.member_name,
        )
    if ctx.fallback_member_model is not None:
        fallback_external_model_config = _team_model_config_to_external(
            ctx.fallback_member_model,
            cli_agent=ctx.cli_agent,
        )
    backend = backend_for(ctx.cli_agent) if ctx.cli_agent else None
    if backend is not None and backend.kind == "provider":
        external_model_config = _negotiate_provider_endpoint(ctx, external_model_config)
        fallback_external_model_config = _negotiate_provider_fallback(ctx, fallback_external_model_config)
    return external_model_config, fallback_external_model_config


def _external_cli_config_for_member(
    spec: "TeamAgentSpec",
    member_name: str | None,
    cli_agent: str | None,
    template_config: "ExternalCliAgentSpec | None" = None,
) -> "ExternalCliAgentSpec | None":
    """Pick the launch config of one external CLI member.

    In order: a predefined member's own config; the config persisted on the
    member row by ``spawn_expert`` (``template_config``, read back into
    ``TeamRuntimeContext.template_external_cli``); the team's declared config
    for the CLI kind.
    """
    from openjiuwen.agent_teams.schema.team import ExternalCliMemberSpec

    for member in spec.predefined_members:
        if isinstance(member, ExternalCliMemberSpec) and member.member_name == member_name:
            return member.external_cli
    if template_config is not None:
        return template_config
    return next(
        (entry for entry in spec.external_cli_agents if entry.cli_agent == cli_agent),
        None,
    )


async def _build_member_system_prompt(
    spec: "TeamAgentSpec",
    ctx: "TeamRuntimeContext",
    member_name: str | None,
    *,
    hitt_enabled: bool,
    ws_cache: Any = None,
    session_id: Optional[str] = None,
) -> str | None:
    """Build the external CLI member's system prompt from team-rail sections.

    Gives the member the same team sections an in-process DeepAgent member gets
    (role / workflow / lifecycle / ...), built the same way, but excluding the
    other DeepAgent rails (safety, workspace, memory, ...) that do not apply to
    a CLI whose brain is not a local DeepAgent.

    With extension wiring (the leader's spec carries the host bus in its
    build-context extras) the sections go through the ``team.build_policy``
    chain first, so handler rewrites reach the CLI member's prompt; without
    it the default set is assembled right here, as before.

    The prompt carries the team's standing policy only. Who the member is and
    what it privately agreed to is team state, delivered as ``<team-context>``
    through the tracker bound right after spawn — the same channel in-process
    members use.

    The policy names the team's tools by their bare names, which is not what a
    CLI member sees: its tools arrive through MCP, under a namespace. The
    prompt therefore declares which server they come from, so the bare names
    resolve to the team's tools and not to a built-in of the CLI that happens
    to be named alike. Codex is the exception: its team tools are registered
    as top-level dynamic tools under their bare names, so there is no server
    to declare and the policy is left unwrapped.

    Args:
        spec: The team spec carrying lifecycle / teammate_mode / team_mode /
            dispatch_mode.
        ctx: The external CLI member's runtime context (role / desc / language).
        member_name: The member's semantic identifier.
        hitt_enabled: Effective HITT flag for the team instance.
        ws_cache: Optional team workspace cache. When the teammate shares the
            leader's cache (``share_workspace_cache_with``), pass it here so
            ``build_team_member_system_prompt`` reads evolved A-class templates
            (teammate_policy, etc.) through the cache-bound loader instead of
            the framework default. ``None`` keeps the framework read-only path.
        session_id: Session id for the extension build chain, when wired.

    Returns:
        The rendered system prompt, or ``None`` when no section had content.
    """
    from openjiuwen.agent_teams.agent.agent_configurator import _resolve_team_mode
    from openjiuwen.agent_teams.prompts.loader import make_template_loader

    language = (ctx.team_spec.language if ctx.team_spec else None) or "cn"
    loader = make_template_loader(
        ws_cache, message_delivery_modes=getattr(spec, "enable_message_delivery_modes", False),
    )
    sections = None
    extension_bus = None
    if spec.build_context is not None:
        from openjiuwen.agent_teams.extensions.events import build_team_policy_sections
        from openjiuwen.agent_teams.extensions.models import (
            TeamPolicyBuildInput,
            TeamPolicyContext,
        )
        from openjiuwen.agent_teams.rails.team_context import get_extension_bus

        extension_bus = get_extension_bus(spec.build_context)
        if extension_bus is not None:
            team_name = (ctx.team_spec.team_name if ctx.team_spec else None) or spec.team_name
            build_output = await build_team_policy_sections(
                TeamPolicyBuildInput(
                    team_name=team_name,
                    role=ctx.role,
                    member_name=member_name,
                    workspace_prompt_variant="external",
                ),
                TeamPolicyContext(
                    language=language,
                    lifecycle=spec.lifecycle,
                    team_mode=_resolve_team_mode(spec),
                    dispatch_mode=spec.dispatch_mode,
                    teammate_mode=spec.teammate_mode,
                    hitt_enabled=hitt_enabled,
                    expose_human_agents_to_teammates=spec.expose_human_agents_to_teammates,
                    member_messaging=getattr(spec, "enable_member_messaging", False) is True,
                    member_subtasks=getattr(spec, "max_subtask_depth", 0) > 0,
                    task_verification=ctx.task_verification(getattr(spec, "enable_task_verification", False) is True),
                ),
                loader=loader,
                bus=extension_bus,
                session_id=session_id,
            )
            sections = build_output.sections
    prompt = build_team_member_system_prompt(
        role=ctx.role,
        member_name=member_name,
        lifecycle=spec.lifecycle,
        teammate_mode=spec.teammate_mode,
        team_mode=_resolve_team_mode(spec),
        dispatch_mode=spec.dispatch_mode,
        member_messaging=spec.enable_member_messaging,
        member_subtasks=spec.max_subtask_depth > 0,
        language=language,
        hitt_enabled=hitt_enabled,
        expose_human_agents_to_teammates=spec.expose_human_agents_to_teammates,
        workspace_prompt_variant="external",
        mcp_server_name=None if ctx.cli_agent == "codex" else TEAM_MCP_SERVER_NAME,
        loader=loader,
        sections=sections,
        task_verification=ctx.task_verification(getattr(spec, "enable_task_verification", False) is True),
    )
    if ctx.team_spec and ctx.team_spec.conversation_mode == "group_chat":
        from openjiuwen.agent_teams.group_chat.tools import group_chat_prompt

        prompt = (prompt or "") + group_chat_prompt(spec)
    return prompt or None


def _build_team_context_tracker(
    team_backend: "TeamBackend | None",
    spec: "TeamAgentSpec",
    ctx: "TeamRuntimeContext",
    member_name: str | None,
    team_name: str,
    policy_text: str | None = None,
) -> "TeamContextTracker":
    """Build the tracker feeding team state into this CLI member's messages.

    An external CLI has no rail, so the runtime folds the tracker's output into
    the next message it sends. Unlike an in-process member, an external CLI
    never has the team workspace mounted into its cwd (``setup_agent``
    short-circuits before ``mount_into_workspace`` is ever called), so any
    agent-relative mount string would be a path the member cannot reach. We
    therefore expose only the shared workspace's absolute path — the member
    writes there directly.

    Args:
        team_backend: The external member's own TeamBackend.
        spec: The team spec carrying workspace + HITT exposure config.
        ctx: The member's runtime context (role / private prompt / language).
        member_name: The member's semantic identifier.
        team_name: The team this member belongs to.
        policy_text: The leader's collaboration policy as a ``<team-policy>``
            block, for a framework-built team; ``None`` for every other member.

    Returns:
        A tracker scoped to this member.
    """
    from openjiuwen.agent_teams.team_context import TeamContextTracker

    language = (ctx.team_spec.language if ctx.team_spec else None) or "cn"
    workspace = spec.workspace
    workspace_enabled = workspace is not None and workspace.enabled
    return TeamContextTracker(
        team_backend=team_backend,
        member_name=member_name,
        role=ctx.role,
        display_name=ctx.display_name or "",
        member_prompt=ctx.prompt or "",
        team_workspace_path=_team_workspace_path(spec, team_name) if workspace_enabled else None,
        team_outputs_dir=_build_context_team_outputs_dir(spec),
        expose_human_agents_to_teammates=spec.expose_human_agents_to_teammates,
        language=language,
        policy_text=policy_text,
    )


def _path_value(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None


def _same_path(left: str, right: str) -> bool:
    return os.path.normcase(os.path.normpath(left)) == os.path.normcase(os.path.normpath(right))


def _append_extra_dir(result: list[str], path: str | None, *, cwd: str | None) -> None:
    if path is None:
        return
    if cwd is not None and _same_path(path, cwd):
        return
    if any(_same_path(path, existing) for existing in result):
        return
    result.append(path)


def _team_workspace_path(spec: "TeamAgentSpec", team_name: str) -> str:
    workspace = spec.workspace
    if workspace is not None and workspace.root_path:
        return workspace.root_path
    return str(team_workspace_dir(team_name))


def _build_context_project_dir(spec: "TeamAgentSpec") -> str | None:
    build_context = spec.build_context
    if build_context is None:
        return None
    return _path_value(getattr(build_context, "project_dir", None))


def _build_context_team_outputs_dir(spec: "TeamAgentSpec") -> str | None:
    build_context = spec.build_context
    if build_context is None:
        return None
    return _path_value(getattr(build_context, "team_outputs_dir", None))


def _resolve_external_paths(
    spec: "TeamAgentSpec",
    ctx: "TeamRuntimeContext",
    *,
    configured_cwd: str | None,
    team_name: str,
) -> tuple[str, tuple[str, ...]]:
    """Resolve cwd and extra Claude-accessible directories for an external member."""
    explicit_cwd = _path_value(configured_cwd)
    worktree_path = _path_value(ctx.worktree_path)
    project_dir = _build_context_project_dir(spec)
    team_workspace = _team_workspace_path(spec, team_name)
    cwd = explicit_cwd or worktree_path or project_dir or team_workspace

    extra_dirs: list[str] = []
    for path in (explicit_cwd, worktree_path, project_dir, team_workspace):
        _append_extra_dir(extra_dirs, path, cwd=cwd)
    return cwd, tuple(extra_dirs)


def _external_swarmflow_host(
    team_agent: "TeamAgent",
    spec: "TeamAgentSpec",
    ctx: "TeamRuntimeContext",
    team_name: str,
    member_name: str | None,
    session_id: str,
    runtime: Any,
) -> Any:
    """Build the async-tool host for this CLI member's ``swarmflow`` tool.

    ``SwarmflowTool`` probes its ``parent_agent`` for five surfaces
    (launch/inject via ``launch_async_tool``, attribution via
    ``build_context.member_name``, ``model``, controller registration). An
    external CLI member has no NativeHarness, so the leader's shared
    infrastructure (governor / budget / resolver / base specs / expert table)
    is re-hosted on an :class:`ExternalSwarmflowHost`: a per-member
    async-tool runtime whose completion injection forwards into the member's
    own runtime (``send(immediate=False)`` — follow-up mid-turn, fresh turn
    when idle), with a derived per-member build context (platform subclass
    preserved, so worker harness builds see the real platform shape) and the
    session-level controller every in-process member shares.

    Returns ``None`` when the team has no shared infrastructure (the host
    never enabled swarmflow): the factory's resolver gate then drops the
    tool, unchanged behavior for non-swarmflow teams.
    """
    infra = team_agent.infra.swarmflow
    if infra is None:
        return None
    from openjiuwen.agent_teams.workflow.external_swarmflow_host import ExternalSwarmflowHost

    from openjiuwen.agent_teams.rails.team_context import TeamHandleKey
    from openjiuwen.agent_teams.schema.build_context import BuildContext

    base_context = spec.build_context
    member_card_id = f"{team_name}_{member_name}" if member_name else None
    language = (ctx.team_spec.language if ctx.team_spec else None) or "cn"
    if base_context is not None:
        member_context = base_context.derive(
            member_name=member_name,
            role=ctx.role.value,
            member_card_id=member_card_id,
            language=language,
        )
        member_context.extras = dict(member_context.extras)
    else:
        # A team assembled without a platform context still needs one here,
        # the way an in-process member gets a plain one from its configurator:
        # the handles below have nowhere else to ride.
        member_context = BuildContext(
            language=language,
            member_name=member_name,
            role=ctx.role.value,
            member_card_id=member_card_id,
        )
    # SwarmflowTool reads the external-CLI allowlist and expert table from its
    # parent_agent.build_context.extras (the same keys the leader's
    # inject_team_handles writes). Re-host both from the shared infra here, or
    # the member's inner agent(agent_type=...) / agent_template nodes resolve
    # against an empty allowlist and are rejected as "not declared".
    member_context.extras[TeamHandleKey.SWARMFLOW_EXTERNAL_CLI_AGENTS] = infra.external_cli_agents
    member_context.extras[TeamHandleKey.SWARMFLOW_EXPERT_SPECS] = infra.expert_specs
    host = ExternalSwarmflowHost(
        build_context=member_context,
        background_task_controller=team_agent.background_task_controller,
    )
    host.bind_member_runtime(runtime)
    return host


def _bind_protocol_member_team_tools(
    runtime: Any,
    *,
    leader: "TeamAgent",
    teammate: "TeamAgent",
    teammate_backend: "TeamBackend",
    spec: "TeamAgentSpec",
    ctx: "TeamRuntimeContext",
    team_name: str,
    session_id: str,
    role_tool_options: dict[str, Any] | None = None,
    swarmflow_host: Any = None,
) -> None:
    """Bind local team tools through the protocol provider's native channel.

    ``role_tool_options`` carries what only a leader's tool set needs (model
    allocator, team / bootstrap mode, expert catalog, extra exclusions); a
    teammate passes nothing and gets the builders' defaults. ``swarmflow_host``
    is the host to reuse instead of building one: a leader's runtime serves
    every run cycle, and its background runs must outlive the cycle that
    launched them.

    A team with shared swarmflow infrastructure additionally hosts the native
    ``swarmflow`` tool for this CLI member (see ``_external_swarmflow_host``):
    the tool keeps its one launch-and-inject contract, only the host under it
    differs from an in-process member's NativeHarness. The shared infra and
    session controller live on the leader (a teammate's runtime is handed no
    controller), so the host reads them off ``leader``, not ``teammate``.
    """
    if not runtime.inject_mcp:
        return

    language = (ctx.team_spec.language if ctx.team_spec else None) or "cn"
    if swarmflow_host is None:
        swarmflow_host = _external_swarmflow_host(leader, spec, ctx, team_name, ctx.member_name, session_id, runtime)
    swarmflow_handles: dict[str, Any] = {}
    if swarmflow_host is not None:
        infra = leader.infra.swarmflow
        swarmflow_handles = {
            "swarmflow_model_resolver": infra.model_resolver,
            "swarmflow_worker_base_spec": infra.worker_base_spec,
            "swarmflow_human_base_spec": infra.human_base_spec,
            "concurrency_governor": infra.concurrency_governor,
            "swarmflow_budget": infra.budget,
        }
    if runtime.provider_name == "claude-code":
        from openjiuwen.agent_teams.external.cli_agent.claude import build_claude_sdk_mcp_tool_set
        from openjiuwen.harness_protocol import McpServerConfig, McpTransport

        tool_set = build_claude_sdk_mcp_tool_set(
            server_name=runtime.mcp_server_name,
            team_backend=teammate_backend,
            role=ctx.role.value,
            teammate_mode=spec.teammate_mode,
            dispatch_mode=spec.dispatch_mode,
            lifecycle=spec.lifecycle,
            language=language,
            workspace_manager=teammate.infra.workspace_manager,
            parent_agent=swarmflow_host,
            messager=teammate.infra.messager,
            team_name=team_name,
            team_permissions_enabled=spec.enable_permissions,
            **swarmflow_handles,
            **(role_tool_options or {}),
        )
        runtime.bind_mcp_servers(
            [
                McpServerConfig(
                    name=runtime.mcp_server_name,
                    transport=McpTransport.IN_PROCESS,
                    instance=tool_set.server,
                )
            ]
        )
        return

    if runtime.provider_name != "codex":
        return

    from openjiuwen.agent_teams.external.tool_gateway import build_external_team_tool_gateway

    runtime.bind_tools(
        build_external_team_tool_gateway(
            session_id=session_id,
            team_backend=teammate_backend,
            role=ctx.role.value,
            teammate_mode=spec.teammate_mode,
            dispatch_mode=spec.dispatch_mode,
            lifecycle=spec.lifecycle,
            language=language,
            workspace_manager=teammate.infra.workspace_manager,
            parent_agent=swarmflow_host,
            messager=teammate.infra.messager,
            team_name=team_name,
            team_permissions_enabled=spec.enable_permissions,
            **swarmflow_handles,
            **(role_tool_options or {}),
        )
    )


def _bind_trajectory_recorder(
    runtime: Any,
    *,
    teammate: "TeamAgent",
    session_id: str,
    team_name: str,
) -> None:
    """Record the member's protocol event stream under its trajectory lane.

    The recorder files every record under the same execution subject an
    in-process member uses, so the member gets its own lane. Nothing is bound
    when observability is not initialized or the member has no session.
    """
    if not session_id:
        return
    subject = teammate.observability_execution_subject(session_id)
    from openjiuwen.agent_teams.external.member_runtime import _bind_harness_trajectory_recorder

    _bind_harness_trajectory_recorder(
        runtime,
        subject=subject,
        team_name=team_name,
        member_name=teammate.member_name or subject.display_name,
    )


async def external_cli_spawn(
    *,
    team_agent: "TeamAgent",
    spec: "TeamAgentSpec",
    ctx: "TeamRuntimeContext",
    hitt_enabled: bool,
    initial_message: Optional[str] = None,
    session_id: Optional[str] = None,
    resume_external_backend: bool = False,
) -> InProcessSpawnHandle:
    """Launch the CLI for ``ctx.cli_agent`` and run it as a team member.

    Args:
        team_agent: The leader TeamAgent that owns the team spec.
        spec: Team spec used to configure this external member shell.
        ctx: Runtime context for the external CLI member.
        hitt_enabled: Effective HITT flag from the caller's team instance.
        initial_message: First prompt delivered to the CLI.
        session_id: Session id propagated via contextvars.
        resume_external_backend: Whether the backend should resume its derived
            native session instead of starting a fresh one.

    Returns:
        An :class:`InProcessSpawnHandle` wrapping the member task.
    """
    from openjiuwen.agent_teams.agent.team_agent import TeamAgent as _TeamAgent
    from openjiuwen.agent_teams.context import get_session_id, set_session_id
    from openjiuwen.core.runner.runner import Runner
    from openjiuwen.core.single_agent.schema.agent_card import AgentCard

    team_name = (ctx.team_spec.team_name if ctx.team_spec else None) or spec.team_name
    member_name = ctx.member_name
    card_id = f"{team_name}_{member_name}" if member_name else "unknown"
    card = AgentCard(
        id=card_id,
        name=member_name or "unknown",
        description=f"External CLI member: {ctx.desc}" if ctx.desc else "External CLI member",
    )

    backend = backend_for(ctx.cli_agent) if ctx.cli_agent else None
    # Build the member's system prompt from the team-rail sections (the same
    # sections an in-process member gets), excluding the other DeepAgent rails.
    # The leader's workspace cache is already built at this point (leader has
    # configured), so we can bind it into the loader — evolved A-class
    # templates (teammate_policy, ...) reach the CLI member's system prompt.
    leader_workspace_cache = team_agent.team_backend.workspace_cache if team_agent.team_backend is not None else None
    system_prompt = await _build_member_system_prompt(
        spec,
        ctx,
        member_name,
        hitt_enabled=hitt_enabled,
        ws_cache=leader_workspace_cache,
        session_id=session_id,
    )

    # Resolve the static launch config declared on the spec for this CLI kind.
    cli_cfg = _external_cli_config_for_member(spec, member_name, ctx.cli_agent, ctx.template_external_cli)

    # Host extension wiring: hand the bus to the harness creation chain.
    creation_bus = None
    if spec.build_context is not None:
        from openjiuwen.agent_teams.rails.team_context import get_extension_bus

        creation_bus = get_extension_bus(spec.build_context)

    external_model_config, fallback_external_model_config = _resolve_member_models(ctx, cli_cfg)

    async def promote_fallback_model() -> bool:
        """Persist the fallback model as this member's active model."""
        if teammate_backend is None:
            return False
        return await teammate_backend.db.member.promote_member_fallback_model(
            ctx.member_name or "",
            team_name,
        )

    if cli_cfg is not None:
        cwd, add_dirs = _resolve_external_paths(
            spec,
            ctx,
            configured_cwd=cli_cfg.cwd,
            team_name=team_name,
        )
        skills = normalize_skills(cli_cfg.skills, cli_cfg.skill_conflict)
        project_dir = _build_context_project_dir(spec)
        if skills and project_dir:
            local_cli = cli_cfg.ssh_transport is None and ctx.cli_agent in {"claude", "codex"}
            if local_cli and not _same_path(project_dir, cwd):
                await asyncio.to_thread(
                    install_skills,
                    skills,
                    provider="claudecode" if ctx.cli_agent == "claude" else "codex",
                    cwd=project_dir,
                    conflict=cli_cfg.skill_conflict,
                )
        runtime = await build_cli_runtime(
            ctx,
            cwd=cwd,
            add_dirs=add_dirs,
            command_override=tuple(cli_cfg.command) if cli_cfg.command else None,
            cli_path=cli_cfg.cli_path,
            system_prompt_mode=cli_cfg.system_prompt_mode,
            skills=skills,
            skill_conflict=cli_cfg.skill_conflict,
            codex_bin=cli_cfg.codex_bin,
            inject_mcp=cli_cfg.inject_mcp,
            mcp_default_tools_approval_mode=cli_cfg.mcp_default_tools_approval_mode,
            codex_bypass_approvals_and_sandbox=cli_cfg.codex_bypass_approvals_and_sandbox,
            codex_turn_idle_timeout_s=cli_cfg.codex_turn_idle_timeout_s,
            codex_turn_idle_retries=cli_cfg.codex_turn_idle_retries,
            claude_turn_idle_timeout_s=cli_cfg.claude_turn_idle_timeout_s,
            claude_max_buffer_size=cli_cfg.claude_max_buffer_size,
            external_model_config=external_model_config,
            fallback_external_model_config=fallback_external_model_config,
            promote_fallback_model=promote_fallback_model,
            mcp_server_command=tuple(cli_cfg.mcp_server_command),
            system_prompt=system_prompt,
            extra_env=cli_cfg.env or None,
            ssh_transport=cli_cfg.ssh_transport,
            resume_external_backend=resume_external_backend,
            member_agent_id=card.id,
            extension_bus=creation_bus,
        )
    else:
        cwd, add_dirs = _resolve_external_paths(
            spec,
            ctx,
            configured_cwd=None,
            team_name=team_name,
        )
        runtime = await build_cli_runtime(
            ctx,
            cwd=cwd,
            add_dirs=add_dirs,
            external_model_config=external_model_config,
            fallback_external_model_config=fallback_external_model_config,
            promote_fallback_model=promote_fallback_model,
            system_prompt=system_prompt,
            resume_external_backend=resume_external_backend,
            member_agent_id=card.id,
            extension_bus=creation_bus,
        )

    teammate = _TeamAgent(card)
    # Same team-level cache sharing as inprocess_spawn: the CLI
    # member's TeamAgent runs in-process, so it must reuse the leader's built
    # workspace cache instead of re-scanning the team-workspace md files.
    # Injection must precede configure (see inprocess_spawn for the ordering
    # rationale).
    team_agent.share_workspace_cache_with(teammate)
    team_logger.info(
        "[external-cli] about to configure teammate {} member_runtime={} type={}",
        member_name,
        runtime is not None,
        type(runtime).__name__ if runtime is not None else "None",
    )
    teammate.configure(spec, ctx, member_runtime=runtime)
    teammate_backend = teammate.team_backend
    team_logger.info(
        "[external-cli] after configure teammate {} teammate_backend={}",
        member_name,
        teammate_backend is not None,
    )
    runtime.bind_team_context_tracker(
        _build_team_context_tracker(
            teammate_backend,
            spec,
            ctx,
            member_name,
            team_name,
        ),
    )
    from openjiuwen.agent_teams.team_context import build_task_event_tracker

    runtime.bind_task_outcome_tracker(
        build_task_event_tracker(spec.dispatch_mode, team_backend=teammate_backend, member_name=member_name),
    )
    from openjiuwen.agent_teams.external.member_runtime import ExternalHarnessMemberRuntime

    if isinstance(runtime, ExternalHarnessMemberRuntime):
        _bind_trajectory_recorder(
            runtime,
            teammate=teammate,
            session_id=session_id or "",
            team_name=team_name,
        )
    if isinstance(runtime, ExternalHarnessMemberRuntime) and teammate_backend is not None:
        _bind_protocol_member_team_tools(
            runtime,
            leader=team_agent,
            teammate=teammate,
            teammate_backend=teammate_backend,
            spec=spec,
            ctx=ctx,
            team_name=team_name,
            session_id=session_id or get_session_id(),
        )
        # Inject the reliability delivery surface (failed message to the
        # leader mailbox + member ERROR status) for SDK-backed members only.
        leader_name = await teammate_backend.resolve_leader_member_name()
        runtime.bind_reliability_context(
            session_id=session_id or "",
            team_backend=teammate_backend,
            leader_name=leader_name,
            update_status_cb=teammate.update_status,
            messager=teammate.infra.messager,
        )

    base_query = initial_message or ""
    # Backends that accept the system prompt as a launch arg already carry it;
    # others get it prepended to their first user message.
    has_launch_prompt = bool(base_query and system_prompt)
    needs_prompt_prepend = backend is not None and not backend.injects_system_prompt_via_arg
    if has_launch_prompt and needs_prompt_prepend:
        query = f"{system_prompt}\n\n---\n\n{base_query}"
    else:
        query = base_query
    inputs: dict[str, Any] = {"query": query}
    run_ctx = contextvars.copy_context()

    async def _run() -> Any:
        if session_id:
            set_session_id(session_id)
        team_logger.info("[external-cli] member {} started", member_name)
        crashed = False
        try:
            return await Runner.run_agent_team(teammate, inputs, member=True, session=session_id)
        except asyncio.CancelledError:
            team_logger.info("[external-cli] member {} cancelled", member_name)
            raise
        except Exception:
            crashed = True
            team_logger.exception("[external-cli] member {} crashed", member_name)
            raise
        finally:
            await runtime.stop()
            if crashed:
                # Written after the runtime stopped so no late harness state
                # event can map the member back to BUSY/READY afterwards.
                await _mark_crashed_member_error(teammate, member_name)

    task = run_ctx.run(asyncio.get_running_loop().create_task, _run())
    handle = InProcessSpawnHandle(
        process_id=f"extcli-{member_name}",
        _task=task,
        agent_ref=teammate,
    )
    team_logger.info("[external-cli] spawned member {} as {}", member_name, handle.process_id)
    return handle


async def _mark_crashed_member_error(teammate: "TeamAgent", member_name: str) -> None:
    """Persist ERROR for an external-CLI member whose run task crashed.

    The crashed task leaves whatever status the aborted run cycle last wrote
    (typically BUSY), so the member looks alive while nothing consumes its
    mailbox. ERROR is what the leader's auto-start funnel restarts on the next
    message, and what the roster should show for a dead member.

    Args:
        teammate: The crashed member's ``TeamAgent``.
        member_name: Member name used for logging.
    """
    try:
        await teammate.update_status(MemberStatus.ERROR)
    except Exception:
        team_logger.exception("[external-cli] failed to mark crashed member {} as error", member_name)


__all__ = ["external_cli_spawn"]
