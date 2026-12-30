# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Team-level schemas."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator

from openjiuwen.agent_teams.messager.base import MessagerTransportConfig
from openjiuwen.agent_teams.models.pool import ModelPoolEntry
from openjiuwen.agent_teams.schema.deep_agent_spec import TeamModelConfig
from openjiuwen.agent_teams.schema.ssh_transport import SshTransportConfig
from openjiuwen.agent_teams.tools.database import DatabaseConfig


@dataclass(frozen=True, slots=True)
class MemberOpResult:
    """Outcome of a team-member mutation with the failure reason preserved.

    TeamBackend mutation methods (spawn_member, shutdown_member, …) return
    this so tool wrappers can surface the real cause back to the LLM rather
    than dropping it into the log sink. ``__bool__`` falls through to
    ``ok`` so legacy truthy call sites keep working.
    """

    ok: bool
    reason: str = ""

    def __bool__(self) -> bool:
        return self.ok

    @classmethod
    def success(cls) -> "MemberOpResult":
        return cls(ok=True)

    @classmethod
    def fail(cls, reason: str) -> "MemberOpResult":
        return cls(ok=False, reason=reason)


@dataclass(frozen=True, slots=True)
class MemberModelSwitchResult:
    """Outcome of switching an external-CLI member's built-in model.

    ``applied_live`` tells whether the running member switched now; when
    False the persisted selection takes effect at the member's next start.
    """

    ok: bool
    reason: str = ""
    model: str | None = None
    effort: str | None = None
    applied_live: bool = False

    def __bool__(self) -> bool:
        return self.ok


@dataclass(frozen=True, slots=True)
class TeamCompletionSnapshot:
    """Counts captured the moment a team satisfies all completion conditions.

    Returned by ``TeamBackend.is_team_completed`` when every member is
    settled, every task is terminal, and no message is left unread. Purely
    informational — consumers re-query the backend if they need detail.
    """

    member_count: int
    task_count: int
    task_outcomes: tuple[tuple[int, str], ...] = field(default=(), compare=False, repr=False)


class MemberRosterEntry(BaseModel):
    """Lightweight roster projection returned by ``list_members``.

    Carries only the three fields the roster view renders (member_name /
    display_name / status). It deliberately omits the heavy ``TeamMember``
    columns (``agent_card`` / ``prompt`` / ``options``) so listing the
    roster is a narrow column projection instead of pulling every member's
    serialized card and private prompt out of the DB.
    """

    member_name: str
    display_name: str
    status: str


class TeamLifecycle(str, Enum):
    """Team lifecycle mode."""

    TEMPORARY = "temporary"
    PERSISTENT = "persistent"


class TeamRole(str, Enum):
    """Supported team roles.

    ``HUMAN_AGENT`` and ``BRIDGE_AGENT`` are avatar-style roles driven
    by external delegates. ``HUMAN_AGENT`` represents a human user
    interacting via the SDK inbox; its DeepAgent stays idle until the
    user explicitly drives it. ``BRIDGE_AGENT`` is a full local teammate
    paired with an external independent agent reachable through a
    pure-text protocol — the local LLM acts as a scheduler while
    concrete work output is produced by the remote agent and surfaced
    through framework-managed mailbox auto-forwarding.

    ``WORKER`` is the swarmflow execution role: a single-shot, stateless
    member the swarmflow engine's worker backend creates for one
    ``agent()`` call. It carries a roster identity (member_name + DB row)
    but does NOT enter the coordination loop — it runs one DeepAgent turn
    that ends by calling the structured-output tool, then is torn down.
    Context is fresh per call ("用完即弃"); workers never poll the
    mailbox, claim tasks, or run multi-turn.

    ``EXTERNAL_CLI`` is a teammate driven by a third-party CLI subprocess
    (e.g. Claude CLI / Codex CLI) rather than a local DeepAgent. It is a
    full coordination participant — it polls the mailbox, claims tasks,
    and self-nudges on stale claimed tasks exactly like ``TEAMMATE``;
    its ``role`` distinguishes the runtime provenance so observability and
    prompt/worktree policies can treat it as a coordinated member without
    aliasing it onto the plain ``TEAMMATE`` label. Role-driven dispatch
    (CLI-vs-DeepAgent) is gated on the ``cli_agent`` registry, not on this
    role value.

    ``PASSIVE_HUMAN`` is a human member with **no avatar at all** — no
    harness, no LLM, no coordination loop. It exists as a roster identity
    plus a message-bus address: team-side messages and task assignments
    are relayed straight to the controlling human through the SDK's HITT
    inbound callback, and the human acts back through the interact channel
    — natural-language messages via the ``$name`` grammar, and structured
    tool calls via the ``HumanAgentToolCall`` passthrough payload, which
    the runtime executes under this member's identity. It may hold and
    complete tasks; it is never a coordinated member (no startup /
    restart / recovery path may spawn a runtime for it).
    """

    LEADER = "leader"
    TEAMMATE = "teammate"
    HUMAN_AGENT = "human_agent"
    PASSIVE_HUMAN = "passive_human"
    HOST_MANAGED = "host_managed"
    BRIDGE_AGENT = "bridge_agent"
    WORKER = "worker"
    EXTERNAL_CLI = "external_cli"

    @property
    def is_coordinated_member(self) -> bool:
        """Whether this role participates in the coordination loop as an autonomous member.

        ``TEAMMATE`` and ``EXTERNAL_CLI`` both poll the mailbox, claim tasks,
        self-nudge on stale claimed tasks, and receive team tool-approval /
        worktree policies. They are the two coordinated-member roles; gates
        that previously branched on ``== TEAMRole.TEAMMATE`` as a proxy for
        "is a participating autonomous member" should use this instead so the
        next coordinated role does not silently fall out of those paths.
        """
        return self in (TeamRole.TEAMMATE, TeamRole.EXTERNAL_CLI)


class BridgeMailboxInjectMode(str, Enum):
    """How a team-side mailbox message is wrapped before forwarding to
    the remote agent via ``BridgeProtocolAdapter.relay``.

    Note this controls the OUTBOUND payload to the remote, not how the
    message appears in the bridge avatar's local context. The bridge
    avatar always sees the original body plus the remote's reply,
    regardless of this mode.

    PASSTHROUGH — body forwarded verbatim with a minimal sender header.
        Suitable when the remote was briefed once via ``connect`` and
        does not need per-message context refresh.
    REPHRASE — full sender context (role + desc + optional task
        hint) wrapped around the body. Suitable for stateless wrapping
        CLIs where every relayed turn needs full context.
    """

    PASSTHROUGH = "passthrough"
    REPHRASE = "rephrase"


class TeamGoalSpec(BaseModel):
    """Goal-mode settings for a leader or for the team's members.

    With goal mode on, a member keeps working on the task it started until the
    task is submitted, and its submission is assessed before the task leaves
    ``in_progress``; a leader keeps the team going until the user's request is
    assessed as met. The limits bound how long that persistence may last.
    """

    strategy: Literal["agent_report", "transcript", "hybrid"] = "hybrid"
    """How completion is judged.

    ``"hybrid"`` (default) trusts a "still working" report but has an isolated
    model call check a "done" or "blocked" claim against the conversation;
    ``"transcript"`` always runs that check; ``"agent_report"`` trusts the
    agent's own report, which also turns the submission check off.
    """
    max_attempts: Optional[int] = Field(default=10, ge=1)
    """Self-driven continuation rounds allowed before the goal blocks.

    ``None`` removes the limit; an unbounded goal can spend tokens without end.
    """
    token_budget: Optional[int] = Field(default=None, ge=1)
    """Total tokens goal rounds may spend before the goal blocks. ``None`` = no budget."""


class MemberSpecBase(BaseModel):
    """Shared identity surface for every team member (leader / teammate / bridge).

    Two orthogonal description fields, each with a single destination:

    - ``desc`` (public): the member's outward blurb. The ONLY field shown in
      other members' roster (the ``team_members`` prompt section) and returned
      by ``list_members``. Never injected into the member's own prompt.
    - ``prompt`` (private): the member's private working agreement. Injected
      ONLY into this member's own system prompt (as a static section), never
      visible to any peer.

    Leader / teammate / bridge specs all share this base so the public/private
    split is defined once. Role-specific fields belong on a subclass.
    """

    model_config = ConfigDict(protected_namespaces=())

    member_name: str
    display_name: str
    desc: str = ""
    prompt: str = ""
    model_name: Optional[str] = None
    """Optional pool model_name to allocate from when ``TeamSpec.model_pool``
    is configured with the ``by_model_name``, ``router``, or
    ``intelli_router`` strategy.

    Forwarded to ``ModelAllocator.allocate`` at ``build_team`` time so
    this member draws an endpoint from the named group (``by_model_name``)
    or the named router entry (``router`` / ``intelli_router``). Ignored
    by the ``round_robin`` strategy. ``None`` (default) means the member
    uses its per-agent model — or, under ``router`` /``intelli_router``,
    the first declared model_name (for ``intelli_router`` that is the
    ``"*"`` unified-routing entry unless ``model_names`` reorders it).
    """


class TeamMemberSpec(MemberSpecBase):
    """Declarative input for pre-defining a team member.

    Used only for ``predefined_members`` at team creation time.
    Not a runtime data carrier — spawn/restart paths read from DB directly.

    The ``role_type`` field is restricted to non-bridge roles here so a
    discriminated union (see ``BridgeMemberSpec``) can distinguish
    bridge entries cleanly. New role-specific fields belong on a
    subclass, not on this base.
    """

    role_type: Literal[
        TeamRole.LEADER,
        TeamRole.TEAMMATE,
        TeamRole.HUMAN_AGENT,
        TeamRole.PASSIVE_HUMAN,
        TeamRole.HOST_MANAGED,
    ] = TeamRole.TEAMMATE
    goal: Optional[bool] = None
    """Per-member goal-mode switch, meaningful only when the team sets
    ``TeamAgentSpec.member_goal``. ``None`` (default) follows the team: on
    whenever ``member_goal`` is configured. ``False`` opts this member out.
    """


class BridgeMemberSpec(TeamMemberSpec):
    """Predefined-member spec for a bridge agent.

    A bridge agent is a full local teammate (its DeepAgent runs locally
    and owns the full teammate tool set) paired with a remote
    independent agent reachable via a pure-text protocol
    (``BridgeProtocolAdapter``). The remote produces concrete work
    output; the local LLM acts as a scheduler — choosing when to
    claim/complete tasks, when to reply, and to whom, while passing
    the remote's output through verbatim.

    The framework consults ``BridgeProtocolAdapter`` only on the mailbox
    path: when a team-side message arrives for this member it is
    auto-forwarded to the remote, and the remote's reply is composed
    with the original body before being delivered into the avatar's
    context. The bridge avatar itself never invokes the adapter; it
    is unaware of the protocol layer.
    """

    model_config = ConfigDict(protected_namespaces=())

    role_type: Literal[TeamRole.BRIDGE_AGENT] = TeamRole.BRIDGE_AGENT

    mailbox_inject_mode: BridgeMailboxInjectMode = BridgeMailboxInjectMode.PASSTHROUGH
    """How team-side mailbox messages are wrapped before being relayed
    to the remote. See ``BridgeMailboxInjectMode``."""

    protocol: str = ""
    """Protocol identifier (e.g. ``"a2a"`` / ``"acp"`` / ``"claudecode"``).

    Reserved for future adapter lookup. An empty string means
    "no adapter wired yet" — the bridge member is registered and acts
    as a normal teammate, with auto-forwarding falling back to the
    ``remote agent unavailable`` sentinel.
    """

    adapter_config: dict[str, Any] = Field(default_factory=dict)
    """Free-form adapter parameters (endpoint URL, auth handle,
    relay timeout, ...). Verbatim passthrough to
    ``BridgeProtocolAdapter.connect``; the runtime never inspects it.
    """


class ExternalCliModelConfig(BaseModel):
    """Model endpoint configuration for SDK-backed external CLI agents."""

    provider: str | None = Field(default=None, min_length=1)
    """Logical provider name used by the target CLI runtime."""

    model: str | None = Field(default=None, min_length=1)
    """Model name passed to the target CLI runtime."""

    api_base: str | None = Field(default=None, min_length=1)
    """Base URL for the target model API."""

    api_key: str | None = Field(default=None, min_length=1)
    """API key injected into the target CLI subprocess environment."""

    effort: str | None = Field(default=None, min_length=1)
    """Reasoning effort passed to the target CLI runtime (e.g. ``"low"`` / ``"high"``)."""


class ExternalCliBuiltinModel(BaseModel):
    """One model the CLI offers on its own login (e.g. a subscription).

    Declared on ``ExternalCliAgentSpec.builtin_models``; the leader may only
    pick models and efforts listed here. ``HarnessModelControl.list_models``
    of the matching provider reports what a login actually offers and can be
    used to author this catalog.
    """

    name: str = Field(min_length=1)
    """Model id or alias the CLI accepts (``"sonnet"``, ``"gpt-5.5"``)."""

    description: str = ""
    """When the leader should pick this model; shown in the tool catalog."""

    efforts: list[str] = Field(default_factory=list)
    """Selectable reasoning efforts; empty when the model has none."""

    default_effort: str | None = None
    """Effort used when the leader picks the model without one; ``None`` keeps the CLI default."""

    @model_validator(mode="after")
    def _validate_default_effort(self) -> "ExternalCliBuiltinModel":
        if self.default_effort is not None and self.default_effort not in self.efforts:
            raise ValueError(f"builtin model '{self.name}' default_effort must be one of its efforts")
        return self


class ExternalCliAgentSpec(BaseModel):
    """Static launch config for one kind of external CLI agent.

    Pre-declared on ``TeamAgentSpec.external_cli_agents`` so the runtime
    ``spawn_member(role_type='external_cli', cli_agent=...)`` call only needs
    to name the CLI kind — all launch knowledge lives here, not in the spawn
    call. One entry configures every member spawned under its ``cli_agent``
    name (each member still gets its own subprocess and team-join identity).
    """

    model_config = ConfigDict(populate_by_name=True, protected_namespaces=())

    cli_agent: str
    """External agent kind identifier (``"claude"`` / ``"codex"`` /
    ``"openclaw"`` / ``"hermes"`` / a third-party harness provider name).
    ``"claude"`` selects the SDK backend, ``"codex"`` the Codex Python SDK
    backend, built-in adapter names their subprocess adapters, and any other
    value a third-party harness provider installed through the
    ``openjiuwen.harness_providers`` entry point group. This is passed to
    ``spawn_member(cli_agent=...)``. See ``agent_teams/external/cli_agent``."""

    skills: list[str | dict[str, Any]] = Field(default_factory=list)
    """Portable skill directories or manifest SkillSpec mappings for local CLI members."""
    skill_conflict: Literal["skip", "replace", "append"] = "skip"
    """Keep, replace, or add a uniquely named copy of an existing project skill."""

    system_prompt_mode: Literal["append", "replace"] | None = None
    """Prompt policy for Claude/Codex; None keeps each provider's default."""

    command: Optional[list[str]] = None
    """Full launch argv overriding an adapter backend's built-in command.

    SDK backends do not accept a complete argv: Claude uses its SDK defaults
    and Codex uses :attr:`codex_bin` when a custom executable is required.
    """

    cli_path: str | None = Field(default=None, min_length=1)
    """Optional executable path for SDK- and provider-backed CLI agents.

    For Claude this is passed to ``ClaudeAgentOptions.cli_path``. For Codex it
    maps to ``CodexConfig.codex_bin``. A third-party harness provider receives
    it as its ``cli_path`` configuration key. Adapter-backed CLIs should
    continue to use :attr:`command` when overriding the full launch argv.
    """

    codex_bin: str | None = Field(default=None, min_length=1)
    """Optional Codex executable path passed to ``CodexConfig.codex_bin``.

    This legacy field is valid only for ``cli_agent="codex"``. Prefer
    :attr:`cli_path` for new configuration. The Codex SDK remains responsible
    for constructing its ``app-server`` arguments.
    """

    cwd: Optional[str] = None
    """Working directory for the CLI subprocess. ``None`` inherits the team
    process cwd. Set to the team workspace so the CLI's native file writes
    land in the shared workspace."""

    inject_mcp: bool = True
    """Whether the spawn path auto-registers the team MCP server with the CLI
    so it gets team collaboration tools such as view_task / claim_task / send_message.
    Injection is backend-specific (Claude SDK MCP options, codex
    ``-c mcp_servers...``); adapters without an injection strategy ignore it."""

    mcp_default_tools_approval_mode: Literal["auto", "prompt", "writes", "approve"] | None = None
    """Optional Codex approval policy for tools exposed by the injected MCP server.

    ``None`` uses ``"approve"`` for the injected team MCP server so its tools
    remain available when Codex auto-review is unsupported by the active model
    provider. Explicit values override that default without changing approval
    behavior for shell commands, other MCP servers, or non-Codex backends.
    """

    codex_bypass_approvals_and_sandbox: bool = False
    """Run a Codex member with no approval prompts and no SDK sandbox.

    Codex members enable this by default, matching the Claude member's
    ``bypassPermissions`` behavior. Set it explicitly to ``False`` to restore
    Codex approval prompts and its SDK sandbox. This option is valid only for
    ``cli_agent="codex"``.
    """

    codex_turn_idle_timeout_s: float | None = Field(default=None, gt=0)
    """Optional Codex turn inactivity ceiling in seconds.

    The runtime default is used when unset. Any SDK notification, including a
    retryable transport error, refreshes the timer.
    """

    codex_turn_idle_retries: int | None = Field(default=None, ge=0)
    """Optional retries for a Codex turn that produced no SDK notifications.

    Retries reuse the same thread and are attempted only after the stalled turn
    was interrupted successfully. Turns that emitted any notification are not
    replayed because they may already have produced external side effects.
    """

    claude_turn_idle_timeout_s: float | None = Field(default=None, gt=0)
    """Optional Claude turn inactivity ceiling in seconds.

    The runtime default is used when unset. Any SDK message (assistant /
    user tool results / system) refreshes the timer; a turn whose message
    stream stalls past the ceiling is interrupted and finalized as a
    ``network_timeout`` failure so the member settles back to READY instead
    of hanging forever.
    """

    claude_max_buffer_size: int | None = Field(default=None, ge=1)
    """Optional per-line stdout buffer ceiling (bytes) for the Claude SDK
    transport; ``None`` keeps the harness default (32 MiB).

    The SDK reads NDJSON (one message per line) and rejects any single line
    beyond this bound with a decode error, killing the turn. Tool results
    that embed large payloads (a base64 image read via the CLI Read tool is
    roughly 4/3 of the file size) blow past the SDK's 1 MiB default, which is
    why the effective default is raised far above it. The buffer is a
    transient per-line string, so the memory cost only appears while a large
    message is in flight.
    """

    mcp_server_command: list[str] = Field(default_factory=lambda: ["openjiuwen-team-mcp"])
    """Launch argv for the team MCP stdio server registered with the CLI.
    Defaults to the ``openjiuwen-team-mcp`` console-script entry."""

    env: dict[str, str] = Field(default_factory=dict)
    """Extra environment variables for the CLI subprocess, merged over the
    inherited process env (the team-join descriptor is injected separately)."""

    external_model_config: ExternalCliModelConfig | None = Field(default=None, alias="model_config")
    """Optional model endpoint configuration for SDK-backed external CLI agents.

    The public YAML key is ``model_config``. The Python attribute is named
    ``external_model_config`` to avoid colliding with Pydantic's class-level
    ``model_config`` setting.
    """

    builtin_models: list[ExternalCliBuiltinModel] = Field(default_factory=list)
    """Models the CLI offers on its own login that the leader may pick.

    Non-empty enables ``spawn_teammate``'s ``external_cli.builtin_model`` / ``effort`` and
    the ``set_member_model`` tool for members of this kind; empty keeps the
    member on ``model_config`` / the pool / the CLI default. Valid for Claude,
    Codex and third-party harness providers (whose card must declare
    ``MODEL_SELECTION`` for a member to run one); not for adapter-backed CLIs.
    """

    ssh_transport: SshTransportConfig | None = None
    """Optional ssh endpoint used to launch this CLI on a remote host.

    When set, ``command``, ``cwd``, ``env``, and ``mcp_server_command`` are
    interpreted on the remote host. The team join descriptor is still injected
    through ``OPENJIUWEN_TEAM_JOIN`` so a stdio MCP child process can inherit
    this member identity when remote DB and messager endpoints are reachable.
    """

    @model_validator(mode="after")
    def _validate_backend_launch_override(self) -> "ExternalCliAgentSpec":
        """Keep SDK binary selection separate from adapter argv overrides."""
        if (
            self.cli_agent == "codex"
            and "codex_bypass_approvals_and_sandbox" not in self.model_fields_set
        ):
            self.codex_bypass_approvals_and_sandbox = True
        if self.cli_agent == "codex" and self.command is not None:
            raise ValueError(
                "Codex SDK config does not support command; use cli_path to select a custom executable",
            )
        # Imported here: the adapter registry lives in the external package,
        # which imports this schema module.
        from openjiuwen.agent_teams.external.cli_agent.adapters import available_adapters

        if self.cli_path is not None and self.cli_agent in available_adapters():
            raise ValueError("cli_path is not valid for adapter-backed CLI agents; use command instead")
        if self.cli_agent != "codex" and self.codex_bin is not None:
            raise ValueError("codex_bin is only valid when cli_agent='codex'")
        if self.cli_agent != "codex" and self.mcp_default_tools_approval_mode is not None:
            raise ValueError(
                "mcp_default_tools_approval_mode is only valid when cli_agent='codex'",
            )
        if self.cli_agent != "codex" and self.codex_bypass_approvals_and_sandbox:
            raise ValueError(
                "codex_bypass_approvals_and_sandbox is only valid when cli_agent='codex'",
            )
        if self.cli_agent != "codex" and self.codex_turn_idle_timeout_s is not None:
            raise ValueError("codex_turn_idle_timeout_s is only valid when cli_agent='codex'")
        if self.cli_agent != "codex" and self.codex_turn_idle_retries is not None:
            raise ValueError("codex_turn_idle_retries is only valid when cli_agent='codex'")
        if self.cli_agent != "claude" and self.claude_turn_idle_timeout_s is not None:
            raise ValueError("claude_turn_idle_timeout_s is only valid when cli_agent='claude'")
        # Check the value rather than ``model_fields_set``: a ``model_dump()``
        # round-trip (spawn payload / checkpoint) sets every field explicitly,
        # including ``None``, and must still validate for non-Claude members.
        if self.cli_agent != "claude" and self.claude_max_buffer_size is not None:
            raise ValueError("claude_max_buffer_size is only valid when cli_agent='claude'")
        adapter_backed = self.cli_agent in available_adapters()
        if adapter_backed and self.external_model_config is not None:
            raise ValueError("model_config is not valid for adapter-backed CLI agents")
        if adapter_backed and self.builtin_models:
            raise ValueError("builtin_models is not valid for adapter-backed CLI agents")
        names = [model.name for model in self.builtin_models]
        if len(names) != len(set(names)):
            raise ValueError("builtin_models names must be unique")
        return self

    def find_builtin_model(self, name: str) -> ExternalCliBuiltinModel | None:
        """Return the declared built-in model called ``name``, if any."""
        return next((model for model in self.builtin_models if model.name == name), None)


class ExternalCliMemberSpec(TeamMemberSpec):
    """Predefined teammate backed by one existing external CLI config."""

    model_config = ConfigDict(protected_namespaces=())

    role_type: Literal[TeamRole.EXTERNAL_CLI] = TeamRole.EXTERNAL_CLI
    external_cli: ExternalCliAgentSpec


class TeamSpec(BaseModel):
    """Definition of a team and its goal."""

    model_config = ConfigDict(protected_namespaces=())

    team_name: str
    display_name: str
    conversation_mode: Literal["team", "group_chat"] = "team"
    """Fixed runtime mode, inherited by members and persisted with their context."""
    leader_member_name: Optional[str] = None
    language: Optional[str] = None
    dispatch_mode: str = "autonomous"
    """How tasks reach members — mirrors ``TeamAgentSpec.dispatch_mode``.

    Carried on the runtime spec so paths that only see a
    ``TeamRuntimeContext`` (external CLI member spawn) resolve the same
    tool set and prompt as in-process members.
    """
    enable_message_delivery_modes: bool = False
    enable_member_messaging: bool = False
    """Scheduled peer messaging — mirrors ``TeamAgentSpec.enable_member_messaging``.

    Carried for the same reason as ``dispatch_mode``: an external CLI member's
    ``send_message`` variant has to match the prompt it was spawned with.
    """
    enable_task_verification: bool = False
    """Task verification — mirrors ``TeamAgentSpec.enable_task_verification`` (F_62).

    Carried for the same reason as ``enable_member_messaging``: an external CLI
    member keeps ``verify_task`` only when the prompt it was spawned with
    describes the verify gate.
    """
    max_subtask_depth: int = 0
    """Member subtask ceiling — mirrors ``TeamAgentSpec.max_subtask_depth`` (F_128).

    Carried for the same reason as ``enable_member_messaging``: an external CLI
    member's tool set has to match the prompt it was spawned with.
    """
    teammate_mode: str = "build_mode"
    """How teammates execute tasks — mirrors ``TeamAgentSpec.teammate_mode``.

    Carried on the runtime spec so external CLI member MCP tools expose the
    same plan/build-mode tool set described by the spawned system prompt.
    """
    metadata: dict = Field(default_factory=dict)
    model_pool: list[ModelPoolEntry] = Field(default_factory=list)
    """Optional pool of LLM endpoints shared by every team member.

    When non-empty, ``ModelAllocator`` distributes pool entries across
    leader and teammates (round-robin by default) so concurrent calls
    spread across endpoints instead of saturating a single one. When
    empty (default), members fall back to their per-agent model config
    declared in ``TeamAgentSpec.agents`` and behavior is unchanged.
    """
    model_pool_strategy: Literal["round_robin", "by_model_name", "router", "intelli_router"] = "round_robin"
    """Allocation strategy applied to ``model_pool`` entries.

    * ``round_robin`` (default): linear rotation across every entry in
      pool order, ignoring ``model_name``.
    * ``by_model_name``: rotation that first picks the next distinct
      ``model_name`` group and then advances the within-group rotation,
      so each declared model name receives an equal share of allocations
      regardless of how many endpoints back it. Use when the pool mixes
      models with different cost / capability tiers and you want fair
      distribution across tiers rather than across raw endpoints.
    * ``router``: single-endpoint router (``RouterAllocator``) where one
      ``(api_key, api_base_url, api_provider)`` serves many model names
      and each name maps to exactly one entry. Set automatically when
      ``TeamAgentSpec.model_router`` is configured; the pool is then the
      flat expansion of that router. Lookup-by-name semantics; no hint
      yields the first declared name as the default.
    * ``intelli_router``: client-side reliable router
      (``IntelliRouterAllocator``) where each entry carries a whole
      deployment list and ``IntelliRouterModelClient`` owns retry,
      failover, and load balancing across those deployments. Set
      automatically when ``TeamAgentSpec.model_intelli_router`` is
      configured. Same lookup-by-name semantics as ``router``, but
      members are not spread across endpoints — they share the
      deployment list and the client picks per request.
    """
    external_messager_config: Optional[MessagerTransportConfig] = None
    """Transport used by an external CLI member's MCP client."""
    workspace: Optional[dict[str, Any]] = None
    """Shared workspace config mirrored from ``TeamAgentSpec`` for runtime-only paths."""
    evolution_enabled: bool = True
    """Self-evolution coverage switch — mirrors ``TeamAgentSpec.evolution_enabled``
    so spawn-time assembly reads the same switch from the runtime spec."""
    member_workspace_prefix: bool = True
    """Dynamic-only switch for member workspace isolation (block C).

    Mirrors ``TeamAgentSpec.member_workspace_prefix`` so paths that only see a
    ``TeamRuntimeContext`` / ``TeamSpec`` resolve the same real-directory
    shape as in-process members.
    """


class TeamRuntimeContext(BaseModel):
    """Lightweight runtime context for a single team member.

    Carries role identity, runtime team info, and resolved infra configs.
    All identity fields are stored directly — no nested spec object.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    role: TeamRole = TeamRole.LEADER
    member_name: Optional[str] = None
    display_name: str = ""
    """Human-readable member label (DB ``team_member.display_name``).

    Peers see it in their roster; the member itself is told its own label as
    part of its identity, so it can recognise which roster row is itself and
    refer to itself the way the rest of the team does."""
    desc: str = ""
    """Public member description (DB ``team_member.desc``). Shared into other
    members' roster and ``list_members`` only; it is NOT injected into this
    member's own identity."""
    prompt: str = ""
    """Private, member-only working agreement (DB ``team_member.prompt``).

    Delivered ONLY to this member, as part of its identity, and never surfaces
    in ``list_members`` or peers' rosters."""
    team_spec: Optional[TeamSpec] = None
    team_desc: Optional[str] = None
    """Team-level description (DB ``team_info.desc``), resolved at spawn time.

    ``build_team`` inserts the ``team_info`` row (with ``desc``) only after
    the leader calls the tool, so this is empty on the leader's first spawn
    and populated once the team row exists (later member spawns / session
    recovery). Fed into ``WorkspaceAssembler.assemble`` so ``team_card.md``
    can be seeded; an evolved file is never overwritten (write-side guard).
    """
    team_prompt: Optional[str] = None
    """Team-level prompt (DB ``team_info.prompt``), same lifecycle as ``team_desc``."""
    team_task_verification: Optional[bool] = None
    """Team-level task verification (DB ``team_info.enable_task_verification``).

    The effective value ``build_team`` settled -- the leader may narrow the
    spec's ceiling -- resolved at spawn time like ``team_desc``. A member's
    backend, prompt and tool set follow it; ``None`` (no team row yet) falls
    back to ``TeamAgentSpec.enable_task_verification``.
    """

    def task_verification(self, spec_value: bool) -> bool:
        """The team's task-verification flag: the ``team_info`` value, else the spec's."""
        return self.team_task_verification if self.team_task_verification is not None else spec_value
    messager_config: Optional[MessagerTransportConfig] = None
    db_config: DatabaseConfig = Field(default_factory=DatabaseConfig)
    member_model: Optional[TeamModelConfig] = None
    """TeamModelConfig assigned to this member by the allocator."""
    fallback_member_model: Optional[TeamModelConfig] = None
    """TeamModelConfig reserved for native external-CLI authentication fallback."""
    builtin_model: Optional[ExternalCliModelConfig] = None
    """Built-in model (and effort) an external-CLI member runs on its own login.

    Set from ``TeamMember.options.builtin_model``; carries no endpoint, and
    takes precedence over the pool allocation and the static ``model_config``.
    """
    worktree_path: Optional[str] = None
    """Absolute cwd override for a teammate running in an isolated worktree."""
    fork_source: Optional[str] = None
    """The fork source member this member inherited its context from.

    ``None`` for a normal spawn. Set by the leader's ``_on_teammate_created``
    (defaulting to the leader's own name when ``fork_source`` was omitted) and
    serialized with the spawn payload, so the target's ``TeamPolicyRail`` /
    ``TeamContextTracker`` can render a conversion notice in its identity block.
    """
    goal_enabled: Optional[bool] = None
    """The member's own goal-mode switch, read from ``TeamMember.options.goal``.

    ``None`` follows the team's ``member_goal``; ``False`` opts the member out.
    Has no effect on a leader, whose switch is ``LeaderSpec.goal``.
    """
    cli_agent: Optional[str] = None
    """When set, this member is driven by an external agent backend (e.g.
    ``"claude"`` SDK, ``"codex"`` SDK, or a named CLI adapter) instead
    of a local DeepAgent. A leader takes it from ``LeaderSpec.cli_agent``
    (SDK backends only).

    The spawn path launches the CLI as a subprocess and the configurator
    builds a ``CliRuntimeBase`` implementation in place of ``TeamHarness``. ``None``
    (default) keeps the standard DeepAgent-backed member. See
    ``agent_teams/external/cli_agent``.
    """
    permissions_override: Optional[dict[str, str]] = Field(
        default=None,
        description=(
            "Per-member permission narrowing from spawn_teammate.permissions. "
            "Flat {tool_name: level_string} dict fed to narrow_permissions "
            "to tighten the base config. None when no override was specified."
        ),
    )
    agent_template_ref: dict[str, str | None] | None = None
    agent_template_spec: Optional[dict[str, Any]] = None
    """Capability snapshot of a member spawned from an expert template.

    Read back from ``TeamMember.options.agent_template.snapshot`` by
    ``build_context_from_db``. When the member has no ``agents[<member>]``
    spec of its own, ``AgentConfigurator.resolve_agent_spec`` applies it to
    the ``teammate`` base spec (``apply_template_snapshot``).
    """
    template_external_cli: Optional[ExternalCliAgentSpec] = None
    """Launch config of an external-CLI member spawned from an expert template.

    Read back from ``TeamMember.options.agent_template.external_cli``; the
    external CLI spawn path prefers it over the team's declared config for
    the same CLI kind.
    """


__all__ = [
    "BridgeMailboxInjectMode",
    "BridgeMemberSpec",
    "ExternalCliAgentSpec",
    "ExternalCliMemberSpec",
    "ExternalCliModelConfig",
    "MemberOpResult",
    "TeamGoalSpec",
    "MemberSpecBase",
    "TeamCompletionSnapshot",
    "TeamLifecycle",
    "TeamMemberSpec",
    "TeamRole",
    "TeamRuntimeContext",
    "TeamSpec",
]
