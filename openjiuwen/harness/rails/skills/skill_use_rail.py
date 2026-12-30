# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""SkillUseRail implementation for DeepAgent."""

from __future__ import annotations

import asyncio
import itertools
import os
import time
import uuid
from contextvars import ContextVar, Token
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple, Union

from openjiuwen.core.common.logging import logger
from openjiuwen.core.foundation.llm.model import Model
from openjiuwen.core.foundation.llm.schema.message import UserMessage
from openjiuwen.core.foundation.tool import ToolExposure
from openjiuwen.core.foundation.tool.base import Tool, ToolCard
from openjiuwen.core.foundation.tool.mcp.base import (
    McpServerConfig,
)
from openjiuwen.core.runner.callback import AbortError
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext, ModelCallInputs
from openjiuwen.core.single_agent.skills.skill_manager import Skill, parse_include_tools
from openjiuwen.core.sys_operation.cwd import get_cwd, get_project_root, get_workspace
from openjiuwen.harness.prompts.sections import SectionName
from openjiuwen.harness.prompts.sections.skills import (
    build_all_mode_skill_prompt,
    build_skill_line,
    build_skill_lines,
    build_skills_section,
)
from openjiuwen.harness.prompts.prompt_attachment_manager import (
    PROMPT_ATTACHMENT_COMMIT_CALLBACKS_KEY,
    PROMPT_ATTACHMENT_HISTORY_METADATA_KEY,
    PromptAttachmentKind,
    register_prompt_attachment_rebuild_callback,
)
from openjiuwen.harness.rails.base import DeepAgentRail
from openjiuwen.harness.rails._multimodal import (
    build_read_image_multimodal_resolver,
)
from openjiuwen.harness.rails.skills.skill_lifecycle_events import (
    is_skill_complete_call,
)
from openjiuwen.harness.rails.sys_operation_rail import SysOperationRail
from openjiuwen.harness.skills.mount import SkillRootMount, split_skill_front_matter, starts_skill_front_matter
from openjiuwen.harness.tools import BashTool, ReadFileTool, ListSkillTool, SkillTool
from openjiuwen.harness.workspace.host_visible_read import sandbox_host_file_is_readable
from openjiuwen.agent_evolving.checkpointing import EvolutionStore

# The skill-gated tool disclosure mechanics live in the collaborator module;
# re-export the module-level constant names so tests (and any external
# references) that import them keep working against this module's namespace.
from openjiuwen.harness.rails.skills.skill_disclosure import (  # noqa: E402,F401
    _DISCLOSED_SKILL_TOOLS_KEY,
    _INTERCEPT_EXEMPT_TOOL_NAMES,
    _PROGRESSIVE_DISCOVERED_KEY,
    _PROGRESSIVE_NESTED_KEY,
    _SKILL_RELAY_NESTED_KEY,
    GovernedNames,
    SkillToolDisclosure,
    _extract_ability_names,
    completed_skill_name as _completed_skill_name_fn,
    is_governed_tool_name as _is_governed_tool_name_fn,
    is_relay_dispatched as _is_relay_dispatched_fn,
    parse_tool_args as _parse_tool_args_fn,
    reject_tool_call as _reject_tool_call_fn,
    relayed_result as _relayed_result_fn,
    skill_name_from_tool_args as _skill_name_from_tool_args_fn,
)

# Per-task skill name for tool-call attribution.
# ContextVar is a same-task fast path; session state is the cross-tool source of
# truth (tool execution contexts often do not inherit the ContextVar binding).
# Set only after skill_tool succeeds; cleared on skill_complete and at end of invoke.
_current_skill_name: ContextVar[Optional[str]] = ContextVar(
    "current_skill_name",
    default=None,
)

# Top-level AgentSession global_state key (not nested under skill_use baseline).
_CURRENT_SKILL_SESSION_KEY = "current_skill_name"

# Model-facing name of the skill activation tool (SkillTool's card name).
_SKILL_TOOL_NAME = "skill_tool"

# Marks a tool call dispatched by this rail's own ``tool_call`` relay, so the
# direct-call interception lets the nested execution through.
# (_SKILL_RELAY_NESTED_KEY and the intercept-exempt names are re-exported from
# the skill_disclosure collaborator above.)

# Attribute a co-mounted SysOperationRail(allow_shell=False) sets on the agent
# so this rail's fallback bash registration defers to that policy. Reuses the
# upstream constant directly (SysOperationRail is imported above).
_SHELL_DISABLED_ATTR = SysOperationRail.SHELL_DISABLED_ATTR

# The MCP server lease lifecycle lives in the collaborator module; re-export
# the module-level registry names so tests (and any external references) that
# reset them keep working against this module's namespace. The registry
# objects themselves are shared by identity — mutable set/dict semantics.
from openjiuwen.harness.rails.skills.mcp_lease import (  # noqa: E402,F401
    _MCP_RAIL_CREATED,
    _MCP_SERVER_LOCKS,
    McpServerLeaseManager,
    _mcp_server_lock,
)

# Shared with SkillManager (the other Skill production path) so both fill
# ``Skill.include_tools`` with the same contract; the private alias keeps
# this module's historical import surface.
_parse_include_tools = parse_include_tools


def _read_session_current_skill_name(session: Any) -> Optional[str]:
    """Read active skill name from session state, or None when unset/unavailable."""
    if session is None or not callable(getattr(session, "get_state", None)):
        return None
    try:
        stored = session.get_state(_CURRENT_SKILL_SESSION_KEY)
    except Exception:
        logger.debug("read current_skill_name from session failed", exc_info=True)
        return None
    if stored is None:
        return None
    cleaned = str(stored).strip()
    return cleaned or None


def _write_session_current_skill_name(session: Any, name: Optional[str]) -> None:
    """Persist or clear active skill name on session state when supported."""
    if session is None or not callable(getattr(session, "update_state", None)):
        return
    cleaned = str(name or "").strip() or None
    try:
        session.update_state({_CURRENT_SKILL_SESSION_KEY: cleaned})
    except Exception:
        logger.debug("write current_skill_name to session failed", exc_info=True)


def get_current_skill_name(session: Any = None) -> Optional[str]:
    """Return the active skill name, or None when unset.

    When ``session`` is provided, session state is preferred (survives tool
    execution context switches). ContextVar is used as a same-task fast path
    when session has no binding or is omitted.
    """
    if session is not None:
        stored = _read_session_current_skill_name(session)
        if stored is not None:
            return stored
    name = _current_skill_name.get()
    if name is None:
        return None
    cleaned = str(name).strip()
    return cleaned or None


def set_current_skill_name(name: str, session: Any = None) -> Token[Optional[str]]:
    """Bind the active skill name for the current task.

    Always updates the ContextVar. When ``session`` is provided, also persists
    to session state so later tool rails can resolve ``source_skill``.
    Returns a ContextVar reset token.
    """
    cleaned = str(name or "").strip() or None
    token = _current_skill_name.set(cleaned)
    if session is not None:
        _write_session_current_skill_name(session, cleaned)
    return token


def clear_current_skill_name(session: Any = None) -> Token[Optional[str]]:
    """Clear the active skill name.

    Always clears the ContextVar. When ``session`` is provided, also clears
    session state. Returns a ContextVar reset token.
    """
    token = _current_skill_name.set(None)
    if session is not None:
        _write_session_current_skill_name(session, None)
    return token


# Lines read when probing a SKILL.md for its YAML front matter. Bodies run to
# tens of KB while the front matter is a handful of lines; a file whose front
# matter does not fit within this budget falls back to a full read.
_FRONT_MATTER_PROBE_LINES = 64

# Directory names the skill scan never descends into. This answers a different
# question from ``skill_tool._TREE_SKIP_DIR_NAMES`` ("do not *show* this in the
# directory tree") — here it is "do not go looking for skills in there" — so the
# two sets are deliberately independent even though they currently agree.
_SKILL_SCAN_SKIP_DIRS: frozenset[str] = frozenset(
    {
        "output",
        "temp",
        "assets",
        "node_modules",
    }
)


def _read_skill_refresh_ttl() -> float:
    """Seconds to reuse the last skill-directory scan. ``0`` disables the cache."""
    try:
        return max(0.0, float(os.environ.get("SKILL_REFRESH_TTL_SECONDS", "0") or 0))
    except ValueError:
        return 0.0


# Per-coroutine outcome slot set while ``before_invoke`` or
# ``_refresh_skill_prompt_if_changed`` awaits the public
# ``refresh_skill_prompt(ctx) -> None``. Keeps the public ``None`` return
# contract for delegating subclasses while carrying either the exact
# ``(generation, scan_seq)`` token that committed or ``False`` on abort so
# even post-``super()`` awaits inside an override are validated cleanly.
_REFRESH_OUTCOME: ContextVar[Optional[List[Any]]] = ContextVar(
    "_skill_use_rail_refresh_outcome", default=None
)
# Active scan language carried out-of-band so existing 2-argument
# ``_load_skill(skill_dir, update_at)`` subclass overrides keep working unchanged.
_SCAN_LANGUAGE: ContextVar[Optional[str]] = ContextVar(
    "_skill_use_rail_scan_language", default=None
)


_SkillReadScope = Tuple[str, str, Optional[str]]


@dataclass(frozen=True)
class _SkillScan:
    token: Tuple[int, int]
    language: str
    read_scope: _SkillReadScope
    done: asyncio.Future[None]


class SkillUseRail(DeepAgentRail):
    """Rail that manages skill prompt injection and tool registration."""

    # Below the filesystem toolset tier (SysOperationRail / WorktreeRail, 100)
    # on purpose: ``init`` checks whether read_file / code / bash already have
    # an owner before contributing its own fallback copies, and that check only
    # means anything once the rails that own them for real have initialized.
    # Level with McpRail / SubagentRail, which register their own tools and
    # neither read nor write anything this rail touches.
    priority = 95

    SKILL_MODE_ALL = "all"
    SKILL_MODE_AUTO_LIST = "auto_list"
    _VALID_SKILL_MODES = {SKILL_MODE_ALL, SKILL_MODE_AUTO_LIST}
    _SESSION_STATE_KEY = "skill_use"
    _SESSION_STATE_SCHEMA_VERSION = 1
    _CATALOG_BASELINE_KEY = "skill_catalog_baseline"
    _CATALOG_ATTACHMENT_SECTION = "skills.catalog"
    _RUNTIME_ATTACHMENT_SECTION = "skills.runtime_changes"

    def __init__(
        self,
        skills_dir: Union[str, List[str]],
        *,
        skill_mode: str = SKILL_MODE_AUTO_LIST,
        list_skill_model: Optional[Model] = None,
        enable_cache: bool = True,
        include_tools: bool = True,
        enabled_skills: Optional[Union[str, List[str]]] = None,
        disabled_skills: Optional[Union[str, List[str]]] = None,
        evolution_store: Optional[EvolutionStore] = None,
        multimodal_skill_mode: str = "hint",
        max_skills: Optional[int] = None,
        max_total_chars: Optional[int] = None,
        catalog_attachment: bool = False,
        mcp_servers: Optional[Sequence[McpServerConfig]] = None,
        skill_tools: Optional[Union[Sequence[Tool], Callable[..., Any]]] = None,
    ):
        """Initialize SkillUseRail.

        Args:
            skills_dir: Skill root directory or directories.
            skill_mode: Skill expose mode, supports:
                - "all": inject all enabled skills into system prompt
                - "auto_list": add list_skill tool and let model decide when to inspect skills
            list_skill_model: Optional model used by list_skill tool.
            enable_cache: Whether to cache loaded skills across invokes.
            include_tools: Whether to register read_file / bash tools.
            enabled_skills: Optional allow-list of skill names. Supports str or List[str].
            disabled_skills: Optional deny-list of skill names. Supports str or List[str].
            evolution_store: Optional EvolutionStore for progressive disclosure experience text.
            multimodal_skill_mode: ``hint`` (default), ``attach``, or ``branch``.
            max_skills: Optional hard cap on the number of skills injected in ``all`` mode.
            max_total_chars: Optional soft cap on total skill description chars in ``all`` mode.
                When exceeded, skills are ranked by keyword overlap with the query and low-ranked
                whole skills are dropped (gentle truncation — never mid-text). The cap is soft:
                the single highest-ranked skill is always retained, even when it alone exceeds
                the limit.
            catalog_attachment: Publish the skill catalog as an attachment.
            mcp_servers: Optional MCP servers owned by this rail for skill-gated
                tool disclosure. Servers are registered on the resource layer
                (connection + schemas) and on the ability manager (execution),
                but their tools stay hidden from the model until the skill that
                lists them under ``metadata.include_tools`` is activated via
                ``skill_tool``. This is the openjiuwen counterpart of passing
                tools to a skills middleware instead of the agent: nothing is
                put into the model context up front.
            skill_tools: Skill-gated tool sources, in the shape of the
                ``tools`` parameter the deepagents ``SkillsMiddleware`` takes:

                - a callable ``resolver(tool_name, session) ->
                  Sequence[Tool | ToolCard | str]`` (sync or async), called
                  once per include_tools entry (the counterpart of deepagents'
                  ``SkillToolResolver``); a name it answers with nothing stays
                  undisclosed — a static candidate cap belongs inside the
                  resolver. Use :meth:`get_skill_mcp_tools` inside the
                  resolver to filter from the rail's owned MCP servers.
                - a sequence of tool instances (the counterpart of deepagents'
                  ``tools=[BaseTool, ...]``): each is registered on the
                  agent's ability manager at init (so it stays executable)
                  but hidden from the model until the skill listing its name
                  is activated.

                Tool *names* are not accepted in the list form — strings are
                ignored with a warning. When omitted (``None``), every
                include_tools entry matched against the owned MCP servers is
                disclosed.

                Contract boundary: the **resolver form governs owned MCP
                tools only**. A resolver's returned local tool instances are
                rejected (warned and dropped) because they are not
                registered on the ability manager, so the relay could never
                execute them — pass local tools through the **instance
                form** instead (a resolver and a tool list are mutually
                exclusive forms of this parameter).
        """
        super().__init__()

        if skill_mode not in self._VALID_SKILL_MODES:
            raise ValueError(
                f"Unsupported skill_mode: {skill_mode}. "
                f"Expected one of {sorted(self._VALID_SKILL_MODES)}"
            )

        self.skills_dir = skills_dir
        self.skill_mode = skill_mode
        self._catalog_attachment = catalog_attachment
        self.list_skill_model = list_skill_model
        self.enable_cache = enable_cache
        self.include_tools = include_tools
        self.enabled_skills = self._normalize_name_set(enabled_skills)
        self.disabled_skills = self._normalize_name_set(disabled_skills)
        self.evolution_store: Optional[EvolutionStore] = evolution_store
        self.multimodal_skill_mode = multimodal_skill_mode
        self.max_skills = max_skills
        self.max_total_chars = max_total_chars

        self.skills: List[Skill] = []
        self.system_prompt_builder = None
        self.attachment_manager = None

        # Skill-gated MCP tool disclosure. Servers listed here are owned by
        # this rail: connection at the resource layer, execution at the
        # ability layer, visibility only after skill activation. The
        # resource-layer lifecycle lives in the ``McpServerLeaseManager``
        # collaborator; the properties below keep the rail's historical
        # attribute surface pointing at the manager's state.
        self._mcp_lease = McpServerLeaseManager(
            [item for item in (mcp_servers or []) if item is not None], owner=self
        )
        # Skill-gated disclosure sources, in the deepagents ``tools=`` shape:
        # a per-name resolver callable, or a list of tool instances
        # (registered at init, disclosed by name). Tool *names* are not
        # accepted — a static candidate cap belongs inside the resolver.
        if callable(skill_tools):
            self._skill_tool_resolver: Optional[Callable[..., Any]] = skill_tools
            self._skill_tool_instances: List[Any] = []
        else:
            self._skill_tool_resolver = None
            instances: List[Any] = []
            for item in (skill_tools or ()):
                if isinstance(item, str):
                    logger.warning(
                        "[SkillUseRail] skill_tools no longer accepts tool names "
                        "(got '%s'); pass Tool instances or a resolver callable "
                        "instead — the name is ignored",
                        item,
                    )
                    continue
                if item is None:
                    continue
                name = str(
                    getattr(getattr(item, "card", None), "name", "")
                    or getattr(item, "name", "")
                    or ""
                ).strip()
                if name:
                    instances.append(item)
                else:
                    logger.warning(
                        "[SkillUseRail] skill_tools item of type %s carries no "
                        "tool name; skipping it",
                        type(item).__name__,
                    )
            self._skill_tool_instances = instances
        # Model-facing names of the instance tools (ability-manager keys).
        self._skill_tool_instance_names: Set[str] = {
            str(getattr(getattr(t, "card", None), "name", "") or getattr(t, "name", "") or "").strip()
            for t in self._skill_tool_instances
        } - {""}
        # Tool cards this rail registered for instance-form skill_tools,
        # mapped from tool name to the exact stored card (uninit ownership).
        self._owned_skill_tool_cards: Dict[str, ToolCard] = {}
        # The tool_call relay instance this rail registered (governance mode),
        # kept so ``before_invoke`` can re-bind it after ProgressiveToolRail's
        # init refresh-overwrites the ability (see F3 unified-relay contract).
        self._tool_call_relay: Optional[ToolCallTool] = None
        # server_name values whose ability entry this rail added itself; only
        # those are removed again on uninit so a server shared with
        # ``config.mcps`` is never torn down from under its other owner.
        self._mcp_ability_added: Set[str] = set()
        # Last allowlist applied per owned server_id — drives the
        # "widened since last sync" signal for MCP card materialization.
        self._last_applied_allowlists: Dict[str, frozenset] = {}
        # Ability manager captured at init; the allowlist cap is applied
        # through it once skills (and their include_tools) are known.
        self._governance_ability_manager: Any = None
        # Skill-gated tool disclosure collaborator: owns the sessionless
        # disclosed-tools state and implements the relay / interception /
        # pruning mechanics (delegated from this rail's thin wrappers).
        self._disclosure = SkillToolDisclosure(
            self, current_skill_name_fn=get_current_skill_name
        )

        # Cache loaded skills across invokes.
        self._skill_cache: Dict[str, Skill] = {}
        self._skill_update_at: Dict[str, float] = {}
        self._skill_order: List[str] = []
        # The prompt language the cached descriptions were localized for, and
        # a counter that clear_skills() bumps. A refresh compares the counter
        # before publishing, so a read that finishes after the cache was
        # cleared (backend rebound, language switched, root unmounted) cannot
        # write its stale result back.
        self._cached_language: Optional[str] = None
        self._cache_generation: int = 0
        # Distinguish this rail's first bind (which may restore a session)
        # from a later bind, even when the rail was unbound in between.
        self._has_bound_sys_operation = False
        self._binding_token: Optional[str] = None
        # Scans are numbered as well: an older scan that resumes after a
        # newer one started must not commit over the newer result even when
        # neither the backend nor the language changed in between. The
        # discovery snapshot of the scan that last committed the cache is
        # kept with it, so the signature stamped for the cache is the walk
        # that produced it, not a later one.
        self._scan_seq: int = 0
        self._committed_snapshot_signature: Optional[Tuple[Tuple[str, float], ...]] = None
        self._override_discovery_signature: Optional[Tuple[Tuple[str, float], ...]] = None
        self._visibility_conflict: bool = False
        self._attachment_needs_sync: bool = False
        self._current_gen_attachment_sessions: Set[str] = set()
        # ``(generation, scan)`` of the refresh that last committed.
        self._last_committed_refresh_token: Optional[Tuple[int, int]] = None
        self._cached_read_scope: Optional[_SkillReadScope] = None
        self._pending_scan: Optional[_SkillScan] = None

        # Cache evolution experience texts per skill name.
        self._evolution_texts: Dict[str, str] = {}

        # Abilities this rail actually registered, mapped from tool name to the
        # exact card that was stored. The name is the ability-manager key
        # (``add_ability`` rewrites card ids, so an id is not a stable handle),
        # while the card identity tells uninit whether this rail is still the
        # owner or another rail has since taken the name over.
        self._owned_tool_cards: Dict[str, ToolCard] = {}

        # Snapshot of visible skill directories and SKILL.md mtimes.
        self._skills_snapshot_signature: Optional[Tuple[Tuple[str, float], ...]] = None
        # Directory-scan TTL. 0 keeps the existing per-invoke refresh. A
        # performance-sensitive deploy opts in with SKILL_REFRESH_TTL_SECONDS
        # (for example 30); within the window the last scan is reused, so a
        # newly installed skill shows up at latest TTL seconds later.
        # clear_skills() drops the stamp, so an explicit install/unmount still
        # refreshes on the next invoke. Read once at construction: the value
        # is a process deploy knob, not a per-request setting.
        self._last_full_refresh_ts: Optional[float] = None
        self._skill_refresh_ttl_s = _read_skill_refresh_ttl()

    # ------------------------------------------------------------------
    # MCP lease delegation properties (historical attribute surface)
    # ------------------------------------------------------------------

    @property
    def _mcp_servers(self) -> List[McpServerConfig]:
        """The owned server configs (delegates to the lease manager)."""
        return self._mcp_lease.mcp_servers

    @_mcp_servers.setter
    def _mcp_servers(self, value: List[McpServerConfig]) -> None:
        self._mcp_lease.mcp_servers = list(value or [])

    @property
    def _mcp_underlying_names(self) -> Dict[str, Set[str]]:
        """server_id -> underlying tool names (delegates to the manager)."""
        return self._mcp_lease.underlying_names

    @property
    def _mcp_tool_schemas(self) -> Dict[str, Dict[str, Dict[str, Any]]]:
        """server_id -> name -> schema (delegates to the manager)."""
        return self._mcp_lease.tool_schemas

    @property
    def _mcp_resource_added(self) -> Set[str]:
        """server_ids this rail created at the resource layer."""
        return self._mcp_lease.created

    @property
    def _mcp_leased_ids(self) -> Set[str]:
        """server_ids this rail holds a lease on (created OR reused)."""
        return self._mcp_lease.leased

    @property
    def _mcp_registration_done(self) -> bool:
        """Whether the resource-layer ensure fully succeeded once."""
        return self._mcp_lease.registration_done

    # ------------------------------------------------------------------
    # Skill-gated disclosure delegation properties (historical surface)
    # ------------------------------------------------------------------

    @property
    def _disclosed_without_session(self) -> Dict[str, List[str]]:
        """Sessionless disclosed-tools fallback (delegates to the collaborator)."""
        return self._disclosure.disclosed_without_session

    @_disclosed_without_session.setter
    def _disclosed_without_session(self, value: Dict[str, List[str]]) -> None:
        self._disclosure.disclosed_without_session = dict(value or {})

    @property
    def _disclosed_by_context(self) -> Dict[int, Tuple[Any, Dict[str, List[str]]]]:
        """Context-keyed sessionless disclosure slots (collaborator state)."""
        return self._disclosure.disclosed_by_context

    # ------------------------------------------------------------------
    # Public read-only view for the SkillToolDisclosure collaborator
    # (G.CLS.11: cross-class protected access goes through this surface)
    # ------------------------------------------------------------------

    @property
    def owned_mcp_servers(self) -> List[McpServerConfig]:
        """The MCP servers this rail owns for skill-gated disclosure."""
        return self._mcp_servers

    @property
    def owned_mcp_underlying_names(self) -> Dict[str, Set[str]]:
        """server_id -> underlying tool names of the owned MCP servers."""
        return self._mcp_underlying_names

    @property
    def owned_mcp_tool_schemas(self) -> Dict[str, Dict[str, Dict[str, Any]]]:
        """server_id -> underlying name -> schema of the owned MCP servers."""
        return self._mcp_tool_schemas

    @property
    def skill_tool_resolver(self) -> Optional[Callable[..., Any]]:
        """The ``skill_tools`` resolver callable, or None in list form."""
        return self._skill_tool_resolver

    @property
    def skill_tool_instances(self) -> List[Any]:
        """The instance-form skill tools governed by this rail.

        The live list (the init-time conflict prune removes entries in
        place), so a collaborator reading it always sees the current set.
        """
        return self._skill_tool_instances

    @property
    def skill_tool_instance_names(self) -> Set[str]:
        """Model-facing names of the instance-form skill tools."""
        return self._skill_tool_instance_names

    @property
    def skill_cache(self) -> Dict[str, Skill]:
        """The cross-invoke skill scan cache (name -> Skill)."""
        return self._skill_cache

    @property
    def skills_meta(self) -> List[Skill]:
        """Return all managed skills."""
        return list(self.skills)

    def fork_for_agent(self) -> "SkillUseRail":
        """Return a separate rail for one sub-agent run.

        Sub-agent specs are reusable templates. Reusing this rail object would
        also reuse its scan cache, pending refresh and prompt-builder binding,
        so concurrent parent and child model calls could overwrite each other's
        skill view. Copy only construction settings; runtime state starts empty.

        The skill-gated tool sources travel with the fork: the child gets the
        same ``mcp_servers`` (its own ensure takes a *lease* on the shared
        registration, so the parent's uninit cannot drop the connection while
        the child still runs) and the same ``skill_tools`` (resolver callables
        are shared; instance tools are re-registered by the child's own init).
        """
        skills_dir = list(self.skills_dir) if isinstance(self.skills_dir, list) else self.skills_dir
        return SkillUseRail(
            skills_dir=skills_dir,
            skill_mode=self.skill_mode,
            list_skill_model=self.list_skill_model,
            enable_cache=self.enable_cache,
            include_tools=self.include_tools,
            enabled_skills=sorted(self.enabled_skills) or None,
            disabled_skills=sorted(self.disabled_skills),
            evolution_store=self.evolution_store,
            multimodal_skill_mode=self.multimodal_skill_mode,
            max_skills=self.max_skills,
            max_total_chars=self.max_total_chars,
            catalog_attachment=self._catalog_attachment,
            mcp_servers=list(self._mcp_servers) or None,
            skill_tools=self._skill_tool_resolver or (list(self._skill_tool_instances) or None),
        )

    async def _refresh_view(self) -> Optional[Tuple[int, int]]:
        """Scan the skill roots, fetch the evolution texts and stamp the signature.

        Returns:
            The ``(generation, scan)`` of the scan that committed, or None
            when the backend or language changed, or a newer scan started,
            while a read was awaited: nothing is stamped and the caller
            publishes nothing.
        """
        self._invalidate_if_language_changed()
        self._scan_seq += 1
        scan = _SkillScan(
            token=(self._cache_generation, self._scan_seq),
            language=self._current_description_language(),
            read_scope=self._skill_read_scope(),
            done=asyncio.get_running_loop().create_future(),
        )
        self._set_pending_scan(scan)
        try:
            if await self._prepare_skills(scan) is None:
                return None
            await self._fetch_evolution_texts()
            if not self._scan_still_current(scan):
                return None
            self._stamp_committed_signature()
            self._last_committed_refresh_token = scan.token
            return scan.token
        finally:
            if self._pending_scan is scan:
                self._set_pending_scan(None)

    def _set_pending_scan(self, scan: Optional[_SkillScan]) -> None:
        """Wake waiters when a scan finishes, is replaced, or is invalidated."""
        previous = self._pending_scan
        self._pending_scan = scan
        if previous is not None:
            previous.done.set_result(None)

    async def reload_skills(self) -> None:
        """Refresh managed skills immediately after skills_dir changes."""
        await self._refresh_view()

    def clear_skills(self) -> None:
        """Clear loaded skills and the public rail-managed cache."""
        self._skill_cache.clear()
        self._skill_update_at.clear()
        self._skill_order.clear()
        self.skills = []
        self._skills_snapshot_signature = None
        self._last_full_refresh_ts = None
        self._cached_language = None
        self._cache_generation += 1
        self._committed_snapshot_signature = None
        self._override_discovery_signature = None
        self._visibility_conflict = False
        self._attachment_needs_sync = True
        self._current_gen_attachment_sessions.clear()
        self._last_committed_refresh_token = None
        self._cached_read_scope = None
        self._set_pending_scan(None)
        if self.system_prompt_builder is not None:
            self.system_prompt_builder.remove_section(SectionName.SKILLS)

    def _current_description_language(self) -> str:
        """Return the prompt language the cached descriptions must follow."""
        return str(getattr(self.system_prompt_builder, "language", "cn") or "cn").strip().lower()

    def _invalidate_if_language_changed(self) -> None:
        """Drop the cache when the prompt language no longer matches it.

        ``DeepAgent`` pushes ``system_prompt_builder`` onto a pending rail
        *before* ``init`` runs, and hot reconfiguration swaps the builder
        without calling ``init`` again, so a language switch is not visible
        inside ``init``. The language that produced the cache is tracked
        instead and re-checked before any cached state is reused.
        """
        language = self._current_description_language()
        cached_language_changed = self._cached_language is not None and self._cached_language != language
        pending_language_changed = self._pending_scan is not None and self._pending_scan.language != language
        if cached_language_changed or pending_language_changed:
            self.clear_skills()

    def _refresh_still_current(self, generation: int, target_lang: str) -> bool:
        """Whether a refresh that started as *generation* / *target_lang* is still live."""
        return self._cache_generation == generation and self._current_description_language() == target_lang

    @staticmethod
    def _skill_read_scope() -> _SkillReadScope:
        """Capture the context-dependent roots used by the filesystem."""
        return get_cwd(), get_project_root(), get_workspace()

    def _scan_still_current(self, scan: _SkillScan) -> bool:
        """Whether this scan can still publish in its original scope."""
        return (
            scan.token == (self._cache_generation, self._scan_seq)
            and scan.language == self._current_description_language()
            and scan.read_scope == self._skill_read_scope()
        )

    def _has_current_skill_view(self) -> bool:
        """A scan that only started or partially completed is not a usable view."""
        return (
            self._last_committed_refresh_token == (self._cache_generation, self._scan_seq)
            and self._cached_language == self._current_description_language()
            and self._cached_read_scope == self._skill_read_scope()
        )

    async def _run_refresh_prompt(self, ctx: AgentCallbackContext) -> bool:
        """Run ``refresh_skill_prompt(ctx)`` and return whether *this* call committed."""
        generation = self._cache_generation
        start_seq = self._scan_seq
        target_lang = self._current_description_language()
        read_scope = self._skill_read_scope()
        self._visibility_conflict = False
        outcome: List[Any] = [None]
        token = _REFRESH_OUTCOME.set(outcome)
        try:
            await self.refresh_skill_prompt(ctx)
        except Exception:
            self._last_full_refresh_ts = None
            raise
        finally:
            _REFRESH_OUTCOME.reset(token)
        result = outcome[0]
        if result is False:
            return False
        if isinstance(result, tuple):
            return result == self._last_committed_refresh_token and self._has_current_skill_view()
        # Custom override/test replaced refresh_skill_prompt without calling super().
        if not self._refresh_still_current(generation, target_lang) or self._skill_read_scope() != read_scope:
            return False
        if self._scan_seq != start_seq:
            return self._has_current_skill_view()
        self._cached_language = target_lang
        self._cached_read_scope = read_scope
        self._last_committed_refresh_token = (generation, start_seq)
        return True

    def set_sys_operation(self, sys_operation: Any) -> None:
        """Bind sys_operation and clear cached skills when the backend changes."""
        # A pre-mount reload may have read skills from the local disk (or via a
        # previous backend); a newly bound sandbox/virtual filesystem must get
        # the chance to re-read (and possibly reject) them instead of serving
        # that cached result.
        prev_operation = self.sys_operation
        changed = sys_operation is not prev_operation
        super().set_sys_operation(sys_operation)
        if changed:
            if sys_operation is not None:
                if self._has_bound_sys_operation:
                    self._binding_token = uuid.uuid4().hex
                self._has_bound_sys_operation = True
            self.clear_skills()

    def mount_skill_root(self, directory: str | Path) -> SkillRootMount:
        """Append a native discovery root and return its ownership handle."""
        root = Path(directory).expanduser().resolve()
        roots = self._normalize_skill_dirs(self.skills_dir)
        owned = root not in roots
        if owned:
            self.skills_dir = [*(str(item) for item in roots), str(root)]
            self.clear_skills()
        return SkillRootMount(self, root, owned)

    def unmount_skill_root(self, directory: str | Path) -> None:
        """Remove an explicitly owned root; callers retain the ownership handle."""
        root = Path(directory).expanduser().resolve()
        roots = self._normalize_skill_dirs(self.skills_dir)
        self.skills_dir = [str(item) for item in roots if item != root]
        self.clear_skills()

    def owns_tool(self, card: ToolCard | None) -> bool:
        """Whether the ability card is still the native tool this rail registered."""
        return card is not None and self._owned_tool_cards.get(card.name) is card

    def check_skill_source(self, name: str, directory: str | Path) -> None:
        """Reject filters and same-name sources that hide a required skill."""
        if (self.enabled_skills and name not in self.enabled_skills) or name in self.disabled_skills:
            raise ValueError(f"is filtered: {name}.")
        expected = Path(directory).resolve()
        roots = self._normalize_skill_dirs(self.skills_dir)
        for discovered, _ in self._discover_skill_dirs(roots):
            if discovered.name == name and discovered.resolve() != expected:
                raise ValueError(f"name conflict: {name}.")

    async def validate_skill_source(
        self,
        name: str,
        directory: str | Path,
        session: Any = None,
        *,
        refresh: bool = False,
    ) -> None:
        """Validate a required skill against discovery, visibility and session state."""
        # The check's recursive directory walk is off-loaded so a slow or
        # mounted skill library cannot block the event loop; the synchronous
        # ``check_skill_source`` stays available as the public one-shot API.
        await asyncio.to_thread(self.check_skill_source, name, directory)
        if refresh:
            await self.reload_skills()
        expected = Path(directory).resolve()
        # Check all sources before name deduplication: a hidden duplicate is
        # still a conflict for a capability that requires this exact resource.
        for skill in self._skill_cache.values():
            if skill.name == name and skill.directory.resolve() != expected:
                raise ValueError(f"name conflict: {name}.")
        visible = next((item for item in self.skills if item.name == name), None)
        if visible is None or visible.directory.resolve() != expected:
            raise ValueError(f"is missing or filtered: {name}.")
        baseline = next((item for item in self.get_skills_for_session(session) if item.name == name), None)
        if baseline is None or baseline.directory.resolve() != expected:
            raise ValueError(f"conflicts with the session baseline: {name}.")

    async def _prepare_skills(self, scan: Optional[_SkillScan] = None) -> Optional[Tuple[int, int]]:
        """Refresh skills incrementally from skills_dir and apply filters.

        Returns:
            The ``(generation, scan)`` the refreshed view was published under,
            for the caller to re-check after its own awaits. None when
            ``clear_skills()`` ran while a read was in flight (the backend was
            rebound), the prompt language switched under the refresh, or a
            newer scan started: nothing is published and the state is left
            for the next refresh.
        """
        if scan is None:
            return await self._refresh_view()
        self._visibility_conflict = False
        refreshed = await self._refresh_skills_incrementally(scan)
        if not refreshed:
            return None
        collected = self._collect_skills_in_order()
        self.skills = self._filter_skills(collected)
        self._cached_language = scan.language

        # Freeze the full committed signature synchronously right here — using
        # the exact discovery snapshot that produced the cache and the exact
        # visibility decision that produced ``self.skills`` — before any
        # post-filter await (such as ``_fetch_evolution_texts``) can interleave.
        discovery_sig = self._committed_snapshot_signature or ()
        if type(self)._build_skills_snapshot_signature is SkillUseRail._build_skills_snapshot_signature:
            self._committed_snapshot_signature = discovery_sig
        else:
            prev_enabled = set(self.enabled_skills)
            prev_disabled = set(self.disabled_skills)
            self._override_discovery_signature = discovery_sig
            try:
                # The disk walk already happened off-loop in
                # ``_refresh_skills_incrementally`` (via
                # ``_discover_with_signature``); the override feeds that
                # snapshot here so the subclass's visibility decisions run
                # on the event loop, not on a worker thread.
                full_sig = self._build_skills_snapshot_signature()
            finally:
                self._override_discovery_signature = None
            if self.enabled_skills != prev_enabled or self.disabled_skills != prev_disabled:
                # Visibility shifted during signature build: keep the
                # subclass-filtered ``self.skills`` from this scan, preserve
                # the most recent successful provider decision in
                # ``enabled_skills`` / ``disabled_skills`` for fallback,
                # invalidate any open TTL window, and leave the signature
                # unstamped so the next callback polls fresh visibility.
                self._committed_snapshot_signature = None
                self._last_full_refresh_ts = None
                self._visibility_conflict = True
            else:
                self._committed_snapshot_signature = full_sig
        return scan.token

    async def _refresh_skills_incrementally(self, scan: _SkillScan) -> bool:
        """Refresh skills by loading only new or updated SKILL.md files.

        Returns:
            False when the scan was superseded while a read was awaited:
            nothing is written so the caller publishes nothing. True
            otherwise, with the cache, its order and the discovery snapshot
            that produced it committed together.
        """
        # Off-load the recursive directory walk (normalize + iterdir/stat +
        # snapshot) as one trio so none of it blocks the event loop; the
        # snapshot is the exact disk view this scan is based on, and a later
        # signature walk must not describe files this scan never loaded.
        roots, discovered, discovered_snapshot = await asyncio.to_thread(self._discover_with_signature)
        # The walk awaited: if a newer scan started, or the backend was
        # rebound, nothing this walk produced may be published.
        if not self._scan_still_current(scan):
            return False
        if not roots:
            raise ValueError("skills_dir is empty")
        # One consistent view of the cache for the whole scan: what a newer
        # scan commits meanwhile is not this scan's to reuse.
        reuse_cache = self.enable_cache and self._cached_read_scope == scan.read_scope
        cache_snapshot = dict(self._skill_cache) if reuse_cache else {}
        update_at_snapshot = dict(self._skill_update_at) if reuse_cache else {}

        ordered_keys: List[str] = []
        # The next skill cache is staged and published only once
        # the whole scan is known to be the live one: a switch mid-scan
        # leaves no partially mixed cache behind.
        staged_skills: Dict[str, Skill] = {}
        staged_update_at: Dict[str, float] = {}

        for item, update_at in discovered:
            key = str(item.resolve())
            ordered_keys.append(key)

            skill = cache_snapshot.get(key)
            cached_update_at = update_at_snapshot.get(key)

            if skill is None or cached_update_at != update_at:
                lang_token = _SCAN_LANGUAGE.set(scan.language)
                try:
                    skill = await self._load_skill(item, update_at)
                finally:
                    _SCAN_LANGUAGE.reset(lang_token)
                if not self._scan_still_current(scan):
                    return False
            staged_skills[key] = skill
            staged_update_at[key] = update_at

        if not self._scan_still_current(scan):
            return False
        self._skill_cache.clear()
        self._skill_cache.update(staged_skills)
        self._skill_update_at.clear()
        self._skill_update_at.update(staged_update_at)
        self._skill_order = ordered_keys
        self._cached_read_scope = scan.read_scope
        self._committed_snapshot_signature = discovered_snapshot
        return True

    async def _load_skill(self, skill_dir: Path, update_at: float) -> Skill:
        """Load one skill from a skill directory."""
        skill_md_path = skill_dir / "SKILL.md"

        description = ""
        try:
            description = await self._load_description(skill_md_path)
        except Exception as exc:
            logger.warning(f"Failed to load description from {skill_md_path}: {exc}")

        include_tools: List[str] = []
        if self._skill_tool_governance_enabled():
            # The front matter is re-read only when skill-gated tool
            # disclosure is configured: every other deployment keeps the
            # single description read it has always paid for.
            try:
                include_tools = _parse_include_tools(await self._load_front_matter(skill_md_path))
            except Exception as exc:
                logger.warning(
                    "[SkillUseRail] failed to load metadata.include_tools from %s: %s",
                    skill_md_path,
                    exc,
                )

        skill = Skill(
            name=skill_dir.name,
            description=description or f"Skill located in {skill_dir}",
            directory=skill_dir,
            include_tools=include_tools,
        )
        try:
            setattr(skill, "update_at", update_at)
        except (AttributeError, TypeError, ValueError) as exc:
            logger.debug(
                "[SkillUseRail] skip setting update_at for skill '%s': %s",
                skill.name,
                exc,
            )
        return skill

    def _collect_skills_in_order(self) -> List[Skill]:
        """Collect cached skills in directory traversal order and deduplicate by name."""
        collected: List[Skill] = []
        seen_names: Set[str] = set()

        for key in self._skill_order:
            skill = self._skill_cache.get(key)
            if skill is None:
                continue

            if skill.name in seen_names:
                logger.warning(
                    f"[SkillUseRail] duplicate skill name detected: '{skill.name}'. "
                    f"keep first loaded skill, skip '{skill.directory}'."
                )
                continue

            seen_names.add(skill.name)
            collected.append(skill)

        return collected

    def _filter_skills(self, skills: List[Skill]) -> List[Skill]:
        """Filter skills by enabled_skills and disabled_skills."""
        filtered: List[Skill] = []

        for skill in skills:
            if self.enabled_skills and skill.name not in self.enabled_skills:
                continue
            if skill.name in self.disabled_skills:
                continue
            filtered.append(skill)

        return filtered

    def init(self, agent):
        """Register this rail's tools through the agent ability manager.

        Every tool is registered with ``AbilityManager.add_ability`` (card plus
        concrete instance) so the ability-manager card id and the
        resource-manager key stay consistent. Abilities already owned by another
        rail are left untouched; see the loop comment for why.
        """
        # A re-init before a scheduled resource release ran means this rail's
        # servers stay alive: cancel the pending task and re-claim the ids, so
        # a later uninit still releases them (and the late task cannot drop
        # the freshly re-registered resources).
        self._mcp_lease.reset_for_reinit()
        # Cached descriptions are localized (``description_<lang>``). The
        # builder is already assigned here (DeepAgent pushes it onto pending
        # rails before init), so a language switch is detected by tracking the
        # cached language in ``_invalidate_if_language_changed()`` instead.
        self.system_prompt_builder = getattr(agent, "system_prompt_builder", None)
        self.attachment_manager = getattr(agent, "prompt_attachment_manager", None)

        tools = []

        lang = agent.system_prompt_builder.language
        agent_id = getattr(getattr(agent, "card", None), "id", None)
        enable_read_image_multimodal = build_read_image_multimodal_resolver(agent)

        tools.append(
            SkillTool(
                operation=self.sys_operation,
                get_skills=lambda session=None: self.get_skills_for_session(session),
                language=lang,
                agent_id=agent_id,
                multimodal_skill_mode=self.multimodal_skill_mode,
                enable_read_image_multimodal=enable_read_image_multimodal,
            ),
        )

        if self.include_tools:
            tools.append(
                ReadFileTool(
                    self.sys_operation,
                    language=lang,
                    agent_id=agent_id,
                    enable_image_multimodal=enable_read_image_multimodal,
                )
            )
            # Co-mounted SysOperationRail(allow_shell=False) marks the agent;
            # the fallback must not re-register bash behind that policy.
            if getattr(agent, _SHELL_DISABLED_ATTR, False):
                logger.debug(
                    "[SkillUseRail] shell is explicitly disabled on this agent; "
                    "skip the fallback bash tool registration"
                )
            else:
                tools.append(BashTool(self.sys_operation, language=lang, agent_id=agent_id))

        if self.skill_mode == self.SKILL_MODE_AUTO_LIST:
            tools.append(
                ListSkillTool(
                    get_skills=lambda session=None: self.get_skills_for_session(session),
                    list_skill_model=self.list_skill_model,
                    language=lang,
                    agent_id=agent_id,
                )
            )

        ability_manager = getattr(agent, "ability_manager", None)
        if ability_manager is None:
            logger.warning(
                "[SkillUseRail] agent has no ability_manager; skill tools are not registered"
            )
            return

        # Skill-gated MCP disclosure: register the ability (execution) side of
        # the owned servers now. The resource (connection) side is registered
        # on first invoke by ``_ensure_skill_mcp_servers``; visibility stays
        # off until a skill activation discloses the tools. A server that is
        # already registered (``config.mcps`` or another rail) keeps its
        # existing unconditional visibility — this rail only gates servers it
        # owns exclusively, so a shared registration is never clamped.
        self._governance_ability_manager = ability_manager
        governed_mcp: List[McpServerConfig] = []
        for mcp_config in self._mcp_servers:
            if mcp_config.server_name in self._mcp_ability_added:
                # Ours from an earlier init of this same rail instance (init
                # re-run without an uninit in between): the ability entry is
                # already ours, keep governing it instead of mistaking it
                # for a foreign registration and dropping the server from
                # ``_mcp_servers`` for good.
                governed_mcp.append(mcp_config)
                continue
            if ability_manager.get(mcp_config.server_name) is not None:
                logger.warning(
                    "[SkillUseRail] MCP server '%s' is already registered (config.mcps or "
                    "another rail); its tools stay unconditionally visible and are not "
                    "skill-gated by this rail",
                    mcp_config.server_name,
                )
                continue
            try:
                add_result = ability_manager.add(mcp_config)
                if not getattr(add_result, "added", False):
                    # The get()-precheck above missed a concurrent
                    # registration (duplicate_mcp_server): the existing owner
                    # keeps the ability, so this rail must not record the
                    # server as its own — uninit would otherwise tear down
                    # the other owner's registration.
                    logger.warning(
                        "[SkillUseRail] MCP server '%s' was registered by another "
                        "owner while this rail initialized (reason=%s); its tools "
                        "stay unconditionally visible and are not skill-gated by "
                        "this rail",
                        mcp_config.server_name,
                        getattr(add_result, "reason", "not_added"),
                    )
                    continue
                self._mcp_ability_added.add(mcp_config.server_name)
                governed_mcp.append(mcp_config)
            except Exception as exc:
                logger.warning(
                    "[SkillUseRail] failed to register MCP server '%s' on ability_manager: %s",
                    mcp_config.server_name,
                    exc,
                )
        self._mcp_servers = governed_mcp
        if self._mcp_servers:
            # Empty until the first skill scan resolves include_tools, which
            # is exactly the intent: nothing of these servers is model-facing
            # before a skill lists it.
            self._sync_governance_allowlist()

        # Instance-form skill_tools (the deepagents ``tools=[BaseTool, ...]``
        # counterpart): register each instance on the ability manager so it
        # stays executable, and let ``_filter_undisclosed_skill_tools`` keep
        # it hidden from the model until the listing skill is activated.
        # Instances already registered by another rail are left to that owner.
        # Iterate over a copy: a name conflict with a *different* instance
        # drops the entry from governance below, which must not disturb the
        # loop.
        for skill_tool_instance in list(self._skill_tool_instances):
            tool_card = getattr(skill_tool_instance, "card", None)
            tool_name = str(getattr(tool_card, "name", "") or "")
            if not tool_name:
                continue
            # Governed tools stay out of ProgressiveToolRail's deferred catalog
            # (BM25 / tool_search) and past its direct-call interception: mark
            # the card DIRECT + declared so the ability manager's exposure
            # policy respects it instead of deferring it under
            # ``progressive_tool_enabled``, and progressive's ``before_tool_call``
            # lets the nested relay execution through (DIRECT passes). The
            # per-call ``_filter_undisclosed_skill_tools`` still keeps the name
            # out of the static tools array, and the direct-call interception
            # still blocks bare (non-relay) calls.
            tool_card.exposure = ToolExposure.DIRECT
            tool_card.set_exposure_declared(True)
            existing_card = ability_manager.get(tool_name)
            if existing_card is not None:
                if existing_card is tool_card or str(getattr(existing_card, "id", "")) == str(
                    getattr(tool_card, "id", "")
                ):
                    # The same instance (registered here or at agent level):
                    # gating it is an explicit request, and schema/execution
                    # agree because there is only one tool.
                    logger.debug(
                        "[SkillUseRail] skill tool '%s' is already registered with "
                        "this instance; keeping it governed",
                        tool_name,
                    )
                    continue
                # A *different* tool already owns the name. Governing it
                # would show the model this instance's schema (the appendix
                # and the governed-name checks derive from
                # ``_skill_tool_instances``) while the relay dispatches the
                # existing ability — the model would call one tool with
                # another's contract. Drop the name from governance; the
                # existing owner keeps its unconditional visibility.
                logger.warning(
                    "[SkillUseRail] skill_tools instance '%s' conflicts with a "
                    "different registered tool of the same name; leaving it "
                    "ungoverned (the schema this instance declares would not "
                    "match the tool that actually executes)",
                    tool_name,
                )
                self._skill_tool_instances.remove(skill_tool_instance)
                self._skill_tool_instance_names.discard(tool_name)
                continue
            try:
                result = ability_manager.add_ability(tool_card, skill_tool_instance)
                if getattr(result, "added", False):
                    self._owned_skill_tool_cards[tool_name] = tool_card
            except Exception as exc:
                logger.warning(
                    "[SkillUseRail] failed to register skill tool '%s' "
                    "on ability_manager: %s",
                    tool_name,
                    exc,
                )

        # Skill-gated tools stay OUT of the static model-facing tools array
        # (cache-stable); the model calls them through the ``tool_call``
        # relay once the listing skill is activated. Register the relay with
        # our own dispatch callback — ToolCallTool is a generic shell whose
        # execution callback is injected, so no ProgressiveToolRail instance
        # or enablement is required.
        #
        # Unified-relay contract (F3 plan A): ``AbilityManager.add_ability``
        # rewrites every stateful tool's ``card.id`` to
        # ``f"{card.name}_{owner_id}"`` and, on a same-id re-add, refreshes
        # the binding to the newest instance (the ``refreshed_tool`` branch)
        # — it does NOT dedup-skip. Both this rail (priority 95) and
        # ProgressiveToolRail (priority 90) register a ToolCallTool under
        # ``tool_call``; init runs in descending priority, so this rail
        # registers first but ProgressiveToolRail's later init
        # refresh-overwrites the binding to its ``_call_discovered_tool``.
        # ``before_invoke`` re-binds ``tool_call`` back to this rail's relay
        # (ProgressiveToolRail does not re-register in before_invoke), and
        # this rail's ``relay_tool`` authorizes skill-disclosed names AND
        # unions ProgressiveToolRail's discovered-tools session key, so it
        # serves both channels. ``relay_tool`` also sets ProgressiveToolRail's
        # nested flag so ordinary DEFERRED tools dispatched through it still
        # pass ProgressiveToolRail's ``before_tool_call``. The instance is
        # kept on ``self._tool_call_relay`` for the before_invoke re-bind.
        if self._skill_tool_governance_enabled() and ability_manager.get("tool_call") is None:
            relay = ToolCallTool(
                call_tool=self._relay_skill_tool,
                language=lang,
                agent_id=agent_id,
            )
            # Meta tool is always directly callable; mark explicitly so a
            # progressive registration policy cannot hide the relay itself.
            relay.card.exposure = ToolExposure.DIRECT
            relay.card.set_exposure_declared(True)
            try:
                result = ability_manager.add_ability(relay.card, relay)
                if getattr(result, "added", False):
                    self._owned_skill_tool_cards["tool_call"] = relay.card
                    self._tool_call_relay = relay
            except Exception as exc:
                logger.warning(
                    "[SkillUseRail] failed to register the tool_call relay: %s",
                    exc,
                )

        for tool in tools:
            # ``include_tools`` only provides a *fallback* read_file / code /
            # bash set for hosts that mount no filesystem rail. When another
            # rail (typically SysOperationRail) already owns the ability, that
            # owner's instance carries policy this rail cannot reproduce
            # (read-only mode, bash deny patterns, an explicit multimodal
            # override), so defer to it instead of rebinding the shared
            # resource-manager entry behind its back.
            if ability_manager.get(tool.card.name) is not None:
                logger.debug(
                    "[SkillUseRail] ability '%s' is already registered by another "
                    "owner; skip the fallback registration",
                    tool.card.name,
                )
                continue
            try:
                # Register card + instance through the single entry point so the
                # ability-manager card id and the resource-manager key stay
                # consistent (stateful tools get an agent-qualified id).
                result = ability_manager.add_ability(tool.card, tool)
                if result.added:
                    self._owned_tool_cards[tool.card.name] = tool.card
            except Exception as exc:
                logger.warning(
                    f"[SkillUseRail] failed to register tool '{tool.card.name}' "
                    f"on ability_manager: {exc}"
                )

    def uninit(self, agent):
        """Remove the abilities this rail still owns from the agent.

        Teardown covers the *ability* layer directly (fallback tools,
        instance-form skill tools, exclusively added MCP servers). The
        *resource* layer — the MCP server connections this rail itself
        registered (``_mcp_resource_added``) — is released through
        :meth:`release_skill_mcp_servers`, which ``uninit`` schedules as a
        background task (``remove_mcp_server`` is async while this hook is
        synchronous; without a running loop the cleanup is deferred to the
        host — call the method explicitly or rely on the process-wide
        ``Runner.resource_mgr.release()``).

        Registrations this rail did **not** create are never touched: the
        resource layer shares them globally by ``server_id`` with no
        per-holder reference counting, and ``config.mcps`` registrations of
        this agent use the same ``card.id`` tag, so only self-created
        ``server_id``s are safe to remove. Stale-config reuse is guarded in
        ``_ensure_skill_mcp_servers``: an identity mismatch on an existing
        registration raises instead of silently reusing it (release via
        :meth:`release_skill_mcp_servers` to re-register under a changed
        config).
        """
        ability_manager = getattr(agent, "ability_manager", None)
        if ability_manager is not None:
            for tool_name, tool_card in list(self._owned_tool_cards.items()):
                if ability_manager.get(tool_name) is not tool_card:
                    # Another rail re-registered the name after this rail did
                    # and now owns both the card and the live instance; tearing
                    # it down here would unregister that rail's tool.
                    continue
                try:
                    # remove_ability mirrors add_ability: it drops the card and,
                    # for stateful tools, the agent-qualified resource entry.
                    ability_manager.remove_ability(tool_name)
                except Exception as exc:
                    logger.warning(
                        f"[SkillUseRail] failed to remove tool '{tool_name}' "
                        f"from ability_manager: {exc}"
                    )

        self._owned_tool_cards.clear()

        # Tear down the instance-form skill tools this rail registered.
        # Instances owned by another rail are not in
        # ``_owned_skill_tool_cards`` and stay untouched.
        if self._owned_skill_tool_cards:
            if ability_manager is not None:
                for tool_name, tool_card in list(self._owned_skill_tool_cards.items()):
                    if ability_manager.get(tool_name) is not tool_card:
                        # Another rail re-registered the name after this rail
                        # did and now owns it; tearing it down here would
                        # unregister that rail's tool.
                        continue
                    try:
                        ability_manager.remove_ability(tool_name)
                    except Exception as exc:
                        logger.warning(
                            "[SkillUseRail] failed to remove skill tool '%s' "
                            "from ability_manager: %s",
                            tool_name,
                            exc,
                        )
            self._owned_skill_tool_cards.clear()

        # Tear down the MCP servers this rail owns exclusively. Servers that
        # were already registered when init ran (config.mcps / another rail)
        # are not in ``_mcp_ability_added`` and stay untouched.
        if self._mcp_ability_added:
            if ability_manager is not None:
                for server_name in list(self._mcp_ability_added):
                    try:
                        ability_manager.remove(server_name)
                    except Exception as exc:
                        logger.warning(
                            "[SkillUseRail] failed to remove MCP server '%s' "
                            "from ability_manager: %s",
                            server_name,
                            exc,
                        )
            self._mcp_ability_added.clear()

        # Release the resource-layer registrations this rail holds a lease on
        # (created OR reused) — delegated to the lease manager, which
        # snapshots the ids at schedule time, cancels and re-claims them on a
        # re-init, and never touches external (config.mcps) registrations.
        self._mcp_lease.schedule_background_release()
        # A later re-init re-registers the resource layer and re-reads the
        # tool schemas for the (possibly changed) server set.
        self._mcp_lease.mark_registration_stale()

    async def refresh_skill_prompt(self, ctx: AgentCallbackContext) -> None:
        """Regenerate the skills system prompt.

        Returns None by contract; whether *this* refresh committed — the
        backend, effective policy, language, and scan sequence were still live
        after its final await — is reported through the per-coroutine outcome
        slot so delegating overrides that await ``super()`` keep all callback
        work while superseded refreshes abort cleanly.
        """
        _ = ctx
        committed = await self._refresh_view()
        slot = _REFRESH_OUTCOME.get()
        if slot is not None:
            slot[0] = committed if committed is not None else False

    async def before_invoke(self, ctx: AgentCallbackContext) -> None:
        """Prepare skills before invoke.

        The directory walk plus signature is on the order of a hundred
        milliseconds per turn even when no skill changed. Skill installs are
        rare, so a deploy can set ``SKILL_REFRESH_TTL_SECONDS`` and reuse the
        last scan inside that window. The default ``0`` keeps a full refresh
        every turn. A failed refresh does not stamp the window, so the next
        turn retries immediately. The session baseline and prompt sync still
        run on a cache hit; only the filesystem scan is skipped.
        """
        self._invalidate_if_language_changed()
        # Belt-and-braces reset of the sessionless disclosed-tools fallback:
        # after_invoke clears it too, but a task-loop iteration that reaches
        # here without a previous after_invoke (or an aborted invoke) must
        # not inherit the previous invoke's disclosures. Disclosure happens
        # in tool calls after this point, so nothing of this invoke is lost.
        # Only this invoke's context-keyed slot and the legacy table drop —
        # a concurrent invoke's slot is not touched.
        self._disclosed_without_session = {}
        self._drop_sessionless_disclosed_slot(getattr(ctx, "context", None))
        await self._ensure_skill_mcp_servers(ctx)
        if not self._skill_refresh_within_ttl():
            # A refresh that lost its cache or was superseded by a newer scan
            # leaves the window open and skips session/prompt publication so
            # stale skills are never frozen into the session baseline.
            if not await self._run_refresh_prompt(ctx):
                return
            if not self._visibility_conflict:
                self._last_full_refresh_ts = time.monotonic()
        # Skills may have changed (and with them the include_tools union that
        # caps the governed MCP servers), so re-apply the allowlist here.
        self._sync_governance_allowlist()
        # F3 unified-relay: materialize the owned servers' MCP cards AND pin
        # them DIRECT here, before ProgressiveToolRail's before_invoke (lower
        # priority, runs after this one) calls ``list_tool_info`` and would
        # otherwise mark them DEFERRED + declared (pulling them into the
        # deferred BM25 catalog — a tool_search bypass). With declared
        # already set to DIRECT, ProgressiveToolRail's exposure policy
        # resolves them DIRECT on its refresh and they never enter the
        # catalog. The before_model_call materialize stays as a task-loop
        # safety net for paths that skip before_invoke.
        if self._skill_tool_governance_enabled():
            await self._materialize_governance_mcp_cards()
            self._rebind_tool_call_relay()
        self._ensure_session_baseline(ctx)
        if self.system_prompt_builder is not None:
            await self._sync_skill_prompt_and_attachment(ctx)

    async def _fetch_evolution_texts(self, skills: Optional[List[Skill]] = None) -> None:
        """Fetch and cache evolution experience texts from EvolutionStore."""
        if self.evolution_store is None:
            return
        revision = (self._cache_generation, self._scan_seq)
        language = self._current_description_language()
        read_scope = self._skill_read_scope()
        skills = self.skills if skills is None else skills
        seen_names: Set[str] = set()
        for skill in skills:
            if skill.name in seen_names:
                continue
            seen_names.add(skill.name)
            try:
                text = await self.evolution_store.format_desc_experience_text(skill.name)
            except Exception as exc:
                logger.warning(
                    "[SkillUseRail] failed to fetch evolution text for '%s': %s",
                    skill.name,
                    exc,
                )
                continue
            if (
                revision != (self._cache_generation, self._scan_seq)
                or language != self._current_description_language()
                or read_scope != self._skill_read_scope()
            ):
                # This fetch no longer belongs to the current skill view.
                return
            self._evolution_texts[skill.name] = text

    def _get_skill_description(self, skill: Skill) -> str:
        """Return description with evolution experience text appended if available."""
        desc = skill.description
        evo_text = self._evolution_texts.get(skill.name, "")
        if evo_text:
            desc = f"{desc}\n  演进经验:\n{evo_text}"
        return desc

    async def after_tool_call(self, ctx: AgentCallbackContext) -> None:
        """Drive skill-gated tool disclosure from the skill lifecycle.

        - ``skill_tool`` succeeded on a ``SKILL.md`` read: disclose the tools
          the activated skill lists under ``metadata.include_tools`` for this
          session (deepagents-equivalent: the middleware discloses a skill's
          tools once the model has read its SKILL.md).
        - ``skill_complete``: revoke that skill's disclosed tools, then clear
          the skill attribution exactly as before (skill_complete means the
          skill is over, so later tools in this invoke must not keep the old
          source_skill either).
        """
        inputs = getattr(ctx, "inputs", None)
        tool_name = str(getattr(inputs, "tool_name", "") or "")
        if is_skill_complete_call(tool_name):
            session = getattr(ctx, "session", None)
            context = getattr(ctx, "context", None)
            # Prefer the skill_name the model passed to skill_complete (in the
            # call arguments or the tool message metadata, the framework's
            # lifecycle-event conventions): the attribution key is cleared at
            # every after_invoke, so a cross-invoke skill_complete (activation
            # happened in an earlier invoke) would otherwise find no active
            # skill to revoke.
            completed_skill = self._completed_skill_name(inputs) or get_current_skill_name(session)
            if completed_skill:
                self._revoke_disclosed_skill_tools(session, skill_name=completed_skill, context=context)
            else:
                # An unresolvable skill_complete (empty arguments, metadata
                # without skill_name, attribution already cleared) with live
                # disclosures fails closed: skill_complete is an explicit
                # "the skill work is over" signal, so every live disclosure is
                # revoked rather than left visible. Revoking too much is
                # cheap to recover from (re-activating a skill re-discloses
                # its tools); leaving gated tools visible after completion is
                # a leak.
                disclosed_map = self._load_disclosed_map(session, context)
                if disclosed_map:
                    logger.warning(
                        "[SkillUseRail] skill_complete without a resolvable skill_name "
                        "revoked every disclosed skill (%s); re-activate a skill to "
                        "re-disclose its tools",
                        sorted(disclosed_map),
                    )
                    self._save_disclosed_map(session, {}, context)
            clear_current_skill_name(session=session)
            return
        if tool_name == _SKILL_TOOL_NAME:
            await self._disclose_skill_tools_on_activation(ctx, inputs)

    async def before_tool_call(self, ctx: AgentCallbackContext) -> None:
        """Reject direct calls to governed tools; the relay is the only path.

        Thin delegation to
        :meth:`SkillToolDisclosure.intercept_direct_call
        <openjiuwen.harness.rails.skills.skill_disclosure.SkillToolDisclosure.intercept_direct_call>`:
        governed tools stay out of the static tools array, but the model may
        still emit a direct call by name (hallucinated or remembered). The
        call is rejected with a message pointing at ``tool_call``, unless it
        was dispatched by a relay (nested flag).
        """
        self._disclosure.intercept_direct_call(ctx)

    @staticmethod
    def _is_relay_dispatched(extra: Any) -> bool:
        """Whether this call was dispatched by a relay that may bypass the
        direct-call interception: this rail's own ``tool_call`` relay or
        ProgressiveToolRail's relay (its own nested flag)."""
        return _is_relay_dispatched_fn(extra)

    @staticmethod
    def _reject_tool_call(ctx: AgentCallbackContext, message: str) -> None:
        """Prevent execution and provide a normal tool result to the model."""
        _reject_tool_call_fn(ctx, message)

    async def _relay_skill_tool(
        self,
        name: str,
        args: Dict[str, Any],
        session: Any,
        callback_context: AgentCallbackContext,
    ) -> ToolOutput:
        """Execute one skill-gated tool through AbilityManager (relay mode).

        Thin delegation to :meth:`SkillToolDisclosure.relay_tool
        <openjiuwen.harness.rails.skills.skill_disclosure.SkillToolDisclosure.relay_tool>`:
        ``tool_call`` is a stable model-visible wrapper; the target name is
        resolved only after checking this session's skill disclosure (plus
        ProgressiveToolRail's discovered state for interop), then dispatched
        through the normal AbilityManager execution path so target tool
        rails, permissions, timeouts and error handling remain active.
        """
        return await self._disclosure.relay_tool(name, args, session, callback_context)

    @staticmethod
    def _relayed_result(target_name: str, target_result: Any) -> Dict[str, Any]:
        """The wrapper's ``result`` and, when the target returned images, its
        ``multimodal`` payload hoisted to the top level."""
        return _relayed_result_fn(target_name, target_result)

    # ------------------------------------------------------------------
    # Skill-gated tool disclosure (metadata.include_tools)
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_tool_args(inputs: Any) -> Optional[dict]:
        """Parse a tool call's arguments into a dict (``None`` when unparseable)."""
        return _parse_tool_args_fn(inputs)

    @staticmethod
    def _skill_name_from_tool_args(inputs: Any) -> str:
        """Read ``skill_name`` from a tool call's arguments ("" when absent)."""
        return _skill_name_from_tool_args_fn(inputs)

    @staticmethod
    def _completed_skill_name(inputs: Any) -> str:
        """Read the completed skill's name from a ``skill_complete`` call
        (arguments first, then tool message metadata)."""
        return _completed_skill_name_fn(inputs)

    def _is_governable_skill_tool_name(self, name: str) -> bool:
        """Whether a resolver-returned name is a candidate this rail can gate.

        Thin delegation to
        :meth:`SkillToolDisclosure.is_governable_skill_tool_name
        <openjiuwen.harness.rails.skills.skill_disclosure.SkillToolDisclosure.is_governable_skill_tool_name>`:
        mirrors the governed-name computation of the visibility filter
        exactly, so a name that merely shares an owned server's prefix is
        rejected instead of entering the disclosure map as a no-op.
        """
        return self._disclosure.is_governable_skill_tool_name(name)

    def _skill_tool_governance_enabled(self) -> bool:
        """Whether this rail owns tools that only a skill activation may reveal."""
        return self._disclosure.governance_enabled()

    async def _ensure_skill_mcp_servers(self, ctx: AgentCallbackContext) -> bool:
        """Register owned MCP servers once, on first invoke.

        Thin delegation to :meth:`McpServerLeaseManager.ensure
        <openjiuwen.harness.rails.skills.mcp_lease.McpServerLeaseManager.ensure>`.

        Returns:
            Whether the schema inputs changed — the caller uses this to know
            the model-facing tool set may have widened and the MCP cards
            must be materialized (the closing allowlist sync runs in
            ``before_invoke`` / ``before_model_call``).
        """
        return await self._mcp_lease.ensure(ctx)

    async def release_skill_mcp_servers(self) -> None:
        """Release the resource-layer MCP registrations this rail leased.

        Lease-aware delegation to the
        :class:`McpServerLeaseManager
        <openjiuwen.harness.rails.skills.mcp_lease.McpServerLeaseManager>`:
        a server is removed only when no other rail still holds a lease on
        it; a creator releasing while reusers run leaves the registration in
        place (the last holder's release performs the removal). External
        (``config.mcps``) registrations are never removed.

        Callers:

        - hosts that create and tear down agents per request in a
          long-lived process (``uninit`` schedules the release as a
          background task, but note that plain ``aclose()`` does not run
          ``uninit`` — call this method explicitly there);
        - operators reconfiguring a server under the same ``server_id``:
          the next registration raises on an identity mismatch until the
          old registration is released — this method is the targeted escape
          hatch short of the process-wide
          ``Runner.resource_mgr.release()``.
        """
        await self._mcp_lease.release()

    def _cancel_pending_mcp_release(self) -> Set[str]:
        """Cancel a not-yet-run uninit-scheduled release; return its ids."""
        return self._mcp_lease.reclaim_pending_release()

    async def _release_mcp_server_ids(self, server_ids: Sequence[str]) -> None:
        """Remove the given resource-layer registrations (lease-aware)."""
        await self._mcp_lease.release_server_ids(server_ids)

    def _sync_governance_allowlist(self) -> bool:
        """Cap each owned server's exposure at the include_tools union.

        The allowlist is the hard candidate-pool cap (model-facing *and*
        execution); the per-session, per-skill subset on top of it is applied
        per model call by ``_filter_undisclosed_skill_tools``.

        Returns:
            Whether any owned server's allowlist changed since the last
            sync — the caller uses this to know the model-facing tool set
            widened and the MCP cards must be materialized (bumping the
            ability registry revision) so the ReAct loop re-lists tools.
        """
        ability_manager = self._governance_ability_manager
        if ability_manager is None or not self._mcp_servers:
            return False
        union: Set[str] = set()
        for skill in self.skills:
            union.update(skill.include_tools or [])
        changed = False
        for mcp_config in self._mcp_servers:
            known = self._mcp_underlying_names.get(mcp_config.server_id)
            allowed = union if known is None else (union & known)
            # A server-level ``allowed_tools`` on the config acts as its own
            # candidate-pool cap, so it intersects the union.
            config_allowlist = getattr(mcp_config, "allowed_tools", None)
            if config_allowlist is not None:
                allowed = allowed & set(config_allowlist)
            new_allowlist = frozenset(allowed)
            if self._last_applied_allowlists.get(mcp_config.server_id) != new_allowlist:
                self._last_applied_allowlists[mcp_config.server_id] = new_allowlist
                changed = True
            try:
                ability_manager.set_mcp_tool_allowlist(mcp_config, sorted(allowed))
            except Exception as exc:
                logger.warning(
                    "[SkillUseRail] failed to set tool allowlist for MCP server '%s': %s",
                    mcp_config.server_id,
                    exc,
                )
        return changed

    async def _materialize_governance_mcp_cards(self) -> None:
        """Materialize the owned servers' MCP tool cards after a widening.

        ``AbilityManager.list_tool_info`` is what turns an allowlisted MCP
        name into a registered ``McpToolCard`` (bumping the registry
        revision). Without this call a widened allowlist only takes effect
        the next time something else triggers a re-list — on task-loop paths
        that never happens, and the gated tools would stay unavailable for
        the whole invoke.

        After materialization the governed cards are pinned to
        ``ToolExposure.DIRECT`` + declared so ProgressiveToolRail's
        registration policy (which would mark non-allowlisted tools
        ``DEFERRED``) cannot pull them into the deferred BM25 catalog —
        that would let ``tool_search`` discover and ``tool_call`` execute a
        skill-gated tool without the skill being activated (F3 门控绕过).
        DIRECT also lets progressive's ``before_tool_call`` pass the nested
        relay execution through (F3 反向拦截). The per-call filter and the
        direct-call interception still enforce skill-gated visibility.
        """
        ability_manager = self._governance_ability_manager
        list_tool_info = getattr(ability_manager, "list_tool_info", None)
        if not callable(list_tool_info):
            return
        try:
            await list_tool_info()
        except Exception as exc:
            logger.warning(
                "[SkillUseRail] failed to materialize MCP tool cards after an "
                "allowlist change: %s",
                exc,
            )
            return
        # Pin every governed MCP card to DIRECT + declared so the exposure
        # policy and the deferred catalog never pick them up.
        governed = self._disclosure.governed_tool_names()
        governed_mcp_names = governed.exact_names
        if not governed_mcp_names:
            return
        get = getattr(ability_manager, "get", None)
        if not callable(get):
            return
        for name in governed_mcp_names:
            card = get(name)
            if not isinstance(card, ToolCard):
                continue
            card.exposure = ToolExposure.DIRECT
            card.set_exposure_declared(True)

    def _rebind_tool_call_relay(self) -> None:
        """Re-bind ``tool_call`` to this rail's relay (F3 unified-relay).

        ``AbilityManager.add_ability`` refresh-overwrites a same-id tool to
        the newest instance, so ProgressiveToolRail's init (lower priority,
        runs after this rail's init) displaces this rail's ToolCallTool with
        its own ``_call_discovered_tool``. ProgressiveToolRail does not
        re-register ``tool_call`` in before_invoke, so re-binding here (after
        ProgressiveToolRail's init has run) makes this rail's relay the live
        dispatch again — and it stays so for the invoke. The short-circuit
        avoids bumping the registry revision once the binding is already
        ours: a re-bind is only needed on the first before_invoke after init
        (or after any rail that re-claims ``tool_call``).
        """
        relay = self._tool_call_relay
        if relay is None:
            return
        ability_manager = self._governance_ability_manager
        if ability_manager is None:
            return
        get = getattr(ability_manager, "get", None)
        if not callable(get):
            return
        our_card = self._owned_skill_tool_cards.get("tool_call")
        if our_card is None:
            return
        current = get("tool_call")
        if current is our_card:
            # Already bound to this rail's relay — nothing to do.
            return
        add_ability = getattr(ability_manager, "add_ability", None)
        if not callable(add_ability):
            return
        try:
            add_ability(our_card, relay)
        except Exception as exc:
            logger.warning(
                "[SkillUseRail] failed to re-bind tool_call relay in before_invoke: %s",
                exc,
            )

    def _find_skill_for_disclosure(self, skill_name: str, session: Any) -> Optional[Skill]:
        """Locate the activated skill's metadata, live view first.

        Thin delegation to
        :meth:`SkillToolDisclosure.find_skill_for_disclosure
        <openjiuwen.harness.rails.skills.skill_disclosure.SkillToolDisclosure.find_skill_for_disclosure>`:
        the live view is the same source the allowlist sync reads, so
        include_tools-driven disclosure and the allowlist cannot diverge
        when a SKILL.md is edited mid-session.
        """
        return self._disclosure.find_skill_for_disclosure(skill_name, session)

    async def _disclose_skill_tools_on_activation(
        self, ctx: AgentCallbackContext, inputs: Any
    ) -> None:
        """Disclose the activated skill's ``include_tools`` for this session.

        Thin delegation to
        :meth:`SkillToolDisclosure.disclose_on_activation
        <openjiuwen.harness.rails.skills.skill_disclosure.SkillToolDisclosure.disclose_on_activation>`.
        """
        await self._disclosure.disclose_on_activation(ctx, inputs)

    def _append_relayed_schemas(self, inputs: Any, disclosed_names: Sequence[str]) -> None:
        """Append the disclosed tools' schemas to the skill_tool result.

        Thin delegation to
        :meth:`SkillToolDisclosure.append_relayed_schemas
        <openjiuwen.harness.rails.skills.skill_disclosure.SkillToolDisclosure.append_relayed_schemas>`.
        """
        self._disclosure.append_relayed_schemas(inputs, disclosed_names)

    def _build_relayed_schema_appendix(self, disclosed_names: Sequence[str]) -> str:
        """Render the authorized tools' schemas for the model.

        Thin delegation to
        :meth:`SkillToolDisclosure.build_relayed_schema_appendix
        <openjiuwen.harness.rails.skills.skill_disclosure.SkillToolDisclosure.build_relayed_schema_appendix>`.
        """
        return self._disclosure.build_relayed_schema_appendix(disclosed_names)

    def _governed_tool_schema(self, model_name: str) -> Optional[Dict[str, Any]]:
        """Schema of a governed model-facing name, or None if unavailable.

        Thin delegation to
        :meth:`SkillToolDisclosure.governed_tool_schema
        <openjiuwen.harness.rails.skills.skill_disclosure.SkillToolDisclosure.governed_tool_schema>`.
        """
        return self._disclosure.governed_tool_schema(model_name)

    async def _resolve_disclosure_names(
        self, include_names: Sequence[str], session: Any
    ) -> List[str]:
        """Map ``include_tools`` entries to model-facing tool names.

        Thin delegation to
        :meth:`SkillToolDisclosure.resolve_disclosure_names
        <openjiuwen.harness.rails.skills.skill_disclosure.SkillToolDisclosure.resolve_disclosure_names>`:
        resolver form (per-name candidate cap) or list form (instance names
        plus owned-server ``mcp_<server_name>_<tool>`` names).
        """
        return await self._disclosure.resolve_disclosure_names(include_names, session)

    def _normalize_resolver_tool_names(self, names: List[str]) -> List[str]:
        """Map resolver-returned names onto the model-facing tool names.

        Thin delegation to
        :meth:`SkillToolDisclosure.normalize_resolver_tool_names
        <openjiuwen.harness.rails.skills.skill_disclosure.SkillToolDisclosure.normalize_resolver_tool_names>`:
        an owned server's underlying name is prefixed; already-prefixed and
        instance names pass through.
        """
        return self._disclosure.normalize_resolver_tool_names(names)

    async def get_skill_mcp_tools(self, session: Any = None) -> List[Any]:
        """Return the tool instances of this rail's owned MCP servers.

        Thin delegation to :meth:`McpServerLeaseManager.get_tools
        <openjiuwen.harness.rails.skills.mcp_lease.McpServerLeaseManager.get_tools>`.

        The counterpart of the ``mcp_tools`` pool the deepagents demo fetches
        with an independent ``MultiServerMCPClient``: a ``skill_tools``
        resolver can filter this pool by name, e.g. ::

            SkillUseRail(
                ...,
                mcp_servers=[mcp_server],
                skill_tools=lambda tool_name, session: [
                    t for t in await rail.get_skill_mcp_tools(session)
                    if t.card.name == tool_name
                ],
            )

        Tools in the pool carry the **underlying** (unprefixed)
        ``card.name`` — compare it directly against the include_tools list
        entries; the ``mcp_<server_name>_<tool>`` prefix exists only in the
        model-facing names the ability manager lists.
        """
        return await self._mcp_lease.get_tools(session)

    def _revoke_disclosed_skill_tools(
        self, session: Any, skill_name: Optional[str] = None, context: Any = None
    ) -> None:
        """Drop the completed skill's disclosed tools (skill_complete).

        Thin delegation to
        :meth:`SkillToolDisclosure.revoke_disclosed_skill_tools
        <openjiuwen.harness.rails.skills.skill_disclosure.SkillToolDisclosure.revoke_disclosed_skill_tools>`.
        """
        self._disclosure.revoke_disclosed_skill_tools(session, skill_name=skill_name, context=context)

    def _sessionless_disclosed_slot(self, context: Any) -> Optional[Dict[str, List[str]]]:
        """The sessionless disclosed-tools store for one invocation.

        Thin delegation to
        :meth:`SkillToolDisclosure.sessionless_disclosed_slot
        <openjiuwen.harness.rails.skills.skill_disclosure.SkillToolDisclosure.sessionless_disclosed_slot>`:
        keyed by the invoke's ModelContext id with a strong reference kept
        alongside, so a live entry can never be hit by id reuse.
        """
        return self._disclosure.sessionless_disclosed_slot(context)

    def _drop_sessionless_disclosed_slot(self, context: Any) -> None:
        """Drop this invocation's sessionless disclosure slot (boundary)."""
        self._disclosure.drop_sessionless_disclosed_slot(context)

    def _load_disclosed_map(self, session: Any, context: Any = None) -> Dict[str, List[str]]:
        """Read ``{skill_name: [model-facing tool names]}`` for this session.

        Thin delegation to
        :meth:`SkillToolDisclosure.load_disclosed_map
        <openjiuwen.harness.rails.skills.skill_disclosure.SkillToolDisclosure.load_disclosed_map>`:
        a session that provides ``get_state`` is authoritative; sessionless
        runs get invoke-scoped slots.
        """
        return self._disclosure.load_disclosed_map(session, context)

    def _save_disclosed_map(self, session: Any, disclosed: Dict[str, List[str]], context: Any = None) -> None:
        """Persist the disclosed-tools map for this session.

        Thin delegation to
        :meth:`SkillToolDisclosure.save_disclosed_map
        <openjiuwen.harness.rails.skills.skill_disclosure.SkillToolDisclosure.save_disclosed_map>`.
        """
        self._disclosure.save_disclosed_map(session, disclosed, context)

    def _get_disclosed_tool_names(self, session: Any, context: Any = None) -> Set[str]:
        """Union of every skill's disclosed names, pruned to the current view.

        Thin delegation to
        :meth:`SkillToolDisclosure.get_disclosed_tool_names
        <openjiuwen.harness.rails.skills.skill_disclosure.SkillToolDisclosure.get_disclosed_tool_names>`:
        read-time pruning keeps the filter following the "edit the
        include_tools line, next invoke takes effect" semantics; a resolver
        configuration skips the pruning.
        """
        return self._disclosure.get_disclosed_tool_names(session, context)

    def _current_disclosable_names(self) -> Set[str]:
        """Model-facing names the current include_tools union still admits.

        Thin delegation to
        :meth:`SkillToolDisclosure.current_disclosable_names
        <openjiuwen.harness.rails.skills.skill_disclosure.SkillToolDisclosure.current_disclosable_names>`.
        """
        return self._disclosure.current_disclosable_names()

    def _filter_undisclosed_skill_tools(self, ctx: AgentCallbackContext) -> None:
        """Keep governed skill tools out of the static model-facing tools array.

        Thin delegation to
        :meth:`SkillToolDisclosure.filter_undisclosed_skill_tools
        <openjiuwen.harness.rails.skills.skill_disclosure.SkillToolDisclosure.filter_undisclosed_skill_tools>`:
        relay mode keeps the array constant across the conversation
        (prompt-cache friendly); the model receives the schemas with the
        skill activation result and invokes them through ``tool_call``.
        """
        self._disclosure.filter_undisclosed_skill_tools(ctx)

    # Historical nested alias of the collaborator's dataclass (the shared
    # governed-name sets of the filter, interception and relay).
    _GovernedNames = GovernedNames

    def _governed_tool_names(self) -> "SkillUseRail._GovernedNames":
        """Compute the governed-name sets (exact MCP + instances + fallback).

        Thin delegation to
        :meth:`SkillToolDisclosure.governed_tool_names
        <openjiuwen.harness.rails.skills.skill_disclosure.SkillToolDisclosure.governed_tool_names>`.
        """
        return self._disclosure.governed_tool_names()

    def _is_governed_tool_name(self, name: str, governed: "SkillUseRail._GovernedNames") -> bool:
        """Whether a tool name is governed by this rail (relay-only access)."""
        return _is_governed_tool_name_fn(name, governed)

    async def after_invoke(self, ctx: AgentCallbackContext) -> None:
        """Drop skill activation at the end of an invoke to avoid cross-turn bleed.

        Also clears the sessionless disclosed-tools fallback: it exists only
        so one invoke's model calls can share a disclosure (call 1 discloses,
        call 2 reveals). Without the clear, the same rail reused for the next
        sessionless invoke would treat the previous invoke's disclosures as
        still live — a cross-invocation visibility leak. Only this invoke's
        context-keyed slot and the legacy table drop; concurrent invokes'
        slots are untouched.
        """
        clear_current_skill_name(session=getattr(ctx, "session", None))
        self._disclosed_without_session = {}
        self._drop_sessionless_disclosed_slot(getattr(ctx, "context", None))

    async def before_model_call(self, ctx: AgentCallbackContext) -> None:
        """Update system_prompt_builder with current skills before model call.

        build() and get_context_window are deferred to _railed_model_call
        so that ContextProcessor has the accurate final token budget.
        Also hides governed MCP tools whose listing skill has not been
        activated (skill-gated tool disclosure).
        """
        # Task-loop paths can reach the model boundary without BEFORE_INVOKE;
        # ensure the owned MCP servers are registered, their tool names
        # loaded and the allowlist synced there too (idempotent: a completed
        # registration is a no-op). The returned flag tells whether THIS
        # ensure changed any owned server's underlying tool names — the
        # allowlist must then be re-synced (it was computed against the
        # pre-change set, e.g. the empty set left by a prior listing
        # failure) and the cards materialized, BEFORE the no-prompt-sync
        # early return below so the no-system_prompt_builder path also
        # recovers. ``_sync_governance_allowlist`` is the real change
        # detector (returns whether the allowlist moved), so it gates the
        # materialize and avoids the empty-allowlist no-op the unconditional
        # call used to make.
        ensure_widened = await self._ensure_skill_mcp_servers(ctx)

        # Per-call visibility filter next: it must run even when the prompt
        # builder is unavailable.
        self._filter_undisclosed_skill_tools(ctx)

        if ensure_widened and self._sync_governance_allowlist():
            await self._materialize_governance_mcp_cards()

        # Task-loop paths reach the model boundary without BEFORE_INVOKE, so
        # the before_invoke tool_call re-bind never ran there: re-bind here
        # too (idempotent — short-circuits when the binding is already ours,
        # so no registry_revision bump on steady-state model calls). Without
        # this, a task-loop iteration serves tool_call from
        # ProgressiveToolRail's ``_call_discovered_tool``, which rejects
        # skill-disclosed names and DIRECT governed cards.
        if self._skill_tool_governance_enabled():
            self._rebind_tool_call_relay()

        if self.system_prompt_builder is None:
            # No prompt sync means no skill scan here either — the rail stays
            # in whatever view before_invoke established.
            return

        try:
            await self._sync_skill_prompt_and_attachment(ctx, wait_for_view=True)
        except AbortError:
            raise
        except Exception as exc:
            # Ordinary callback errors are logged and the model call continues.
            # An unusable skill view must fail this model attempt instead.
            raise AbortError(reason=str(exc), cause=exc) from exc

        # The sync above may have scanned skills for the first time (the
        # task-loop path skips before_invoke), changing the include_tools
        # union behind an allowlist that ensure computed against an empty
        # skill view. Re-sync it, and when it widened, materialize the MCP
        # cards so the registry revision bump makes the ReAct loop re-list
        # the tools — otherwise the gated tools stay unavailable for the
        # whole invoke on that path.
        if self._sync_governance_allowlist():
            await self._materialize_governance_mcp_cards()

    async def _clear_stale_runtime_skill_attachment(self, ctx: AgentCallbackContext) -> None:
        """Remove a pending rail-owned runtime attachment left over from a previous source."""
        if not self._attachment_needs_sync:
            return
        manager = self.attachment_manager
        if manager is None:
            return
        writer = manager.bind_context(ctx)
        if not writer.session_id or writer.session_id in self._current_gen_attachment_sessions:
            return
        generation = self._cache_generation
        await writer.clear_section(self._RUNTIME_ATTACHMENT_SECTION)
        if self._catalog_attachment:
            await writer.clear_section(self._CATALOG_ATTACHMENT_SECTION)
        if generation == self._cache_generation:
            self._current_gen_attachment_sessions.add(writer.session_id)

    async def _wait_for_pending_skill_scan(self) -> None:
        """Wait for the latest compatible scan without cancelling its producer."""
        scan = self._pending_scan
        while scan is not None and self._scan_still_current(scan):
            await asyncio.shield(scan.done)
            scan = self._pending_scan

    async def _await_current_skill_view(self) -> None:
        """Adopt a committed successor, or retry once in the caller's scope."""
        await self._wait_for_pending_skill_scan()
        if self._has_current_skill_view() and not self._visibility_conflict:
            return
        if await self._refresh_view() is not None:
            return
        await self._wait_for_pending_skill_scan()
        if not self._has_current_skill_view() or self._visibility_conflict:
            raise RuntimeError("Skill refresh did not complete in the current model call context")

    async def _sync_skill_prompt_and_attachment(
        self, ctx: AgentCallbackContext, *, wait_for_view: bool = False
    ) -> None:
        """Refresh the stable skill section and the change-only attachment."""
        if not await self._refresh_skill_prompt_if_changed(ctx):
            await self._clear_stale_runtime_skill_attachment(ctx)
            if not wait_for_view:
                return
            await self._await_current_skill_view()
            if not self._visibility_conflict:
                self._last_full_refresh_ts = time.monotonic()

        if await self._render_skill_prompt_and_attachment(ctx) or not wait_for_view:
            return
        # A rebind or another scan may also land during evolution or attachment I/O.
        await self._await_current_skill_view()
        if not await self._render_skill_prompt_and_attachment(ctx):
            raise RuntimeError("Skill view changed while preparing the model call")

    async def _render_skill_prompt_and_attachment(self, ctx: AgentCallbackContext) -> bool:
        """Publish the calling session's view only while its revision is current."""
        # Task loops can reach the model boundary without BEFORE_INVOKE.
        self._ensure_session_baseline(ctx)
        session = getattr(ctx, "session", None)
        session_state = self._load_session_state(session)
        baseline_skills = self._get_session_baseline(ctx) if session_state is not None else list(self.skills)
        revision = self._last_committed_refresh_token
        # Evolution records can change independently of SKILL.md.
        await self._fetch_evolution_texts([*baseline_skills, *self.skills])
        if revision != self._last_committed_refresh_token or not self._has_current_skill_view():
            await self._clear_stale_runtime_skill_attachment(ctx)
            return False
        query = self._extract_query_from_messages(ctx)
        compact = (
            self._catalog_attachment and self.attachment_manager is not None
            and session is not None and self.skill_mode == self.SKILL_MODE_ALL
        )
        if compact:
            self.system_prompt_builder.remove_section(SectionName.SKILLS)
            if not await self._sync_attached_skill_catalog(ctx, query):
                return False
            if isinstance(ctx.inputs, ModelCallInputs):
                register_prompt_attachment_rebuild_callback(
                    ctx.extra, self._CATALOG_ATTACHMENT_SECTION,
                    partial(self._sync_attached_skill_catalog, ctx, query, force_snapshot=True),
                )
            return True
        skills_section = self._build_skills_section(baseline_skills, query=query)
        if self._catalog_attachment and ctx.session is not None and self.attachment_manager is not None:
            await self.attachment_manager.bind_context(ctx).clear_section(self._CATALOG_ATTACHMENT_SECTION)
        if skills_section is not None:
            self.system_prompt_builder.add_section(skills_section)
        else:
            self.system_prompt_builder.remove_section(SectionName.SKILLS)
        await self._update_runtime_skill_attachment(ctx, baseline_skills)
        return revision == self._last_committed_refresh_token and self._has_current_skill_view()

    async def _sync_attached_skill_catalog(
        self, ctx: AgentCallbackContext, query: str | None, *, force_snapshot: bool = False,
    ) -> bool:
        if force_snapshot:
            await self._await_current_skill_view()
        revision = self._last_committed_refresh_token
        manager = self.attachment_manager
        session = ctx.session
        writer = manager.bind_context(ctx)
        current = self._apply_skill_budget(self.skills, query)
        get_state = getattr(session, "get_state", None)
        stored = get_state(self._CATALOG_BASELINE_KEY) if callable(get_state) else None
        baseline = self._deserialize_baseline_skills(stored) if isinstance(stored, list) else []
        model_context = None
        if isinstance(ctx.inputs, ModelCallInputs):
            model_context = ctx.context or ctx.inputs.model_context
        visible_baseline = not force_snapshot and (
            model_context is None or manager.has_history_snapshot(
                model_context, writer.session_id, section=self._CATALOG_ATTACHMENT_SECTION,
            )
        )
        if not baseline or not current or not visible_baseline:
            baseline = current
        if baseline:
            language = self.system_prompt_builder.language
            await writer.add_section(
                self._CATALOG_ATTACHMENT_SECTION,
                build_all_mode_skill_prompt(self._render_skill_lines(baseline), language=language),
                PromptAttachmentKind.SKILL, "skill_use_rail", priority=40,
            )
        else:
            await writer.clear_section(self._CATALOG_ATTACHMENT_SECTION)
        await self._update_runtime_skill_attachment(ctx, baseline, visible_skills=current)
        if revision != self._last_committed_refresh_token or not self._has_current_skill_view():
            await self._clear_stale_runtime_skill_attachment(ctx)
            if force_snapshot:
                raise RuntimeError("Skill view changed while rebuilding the skill catalog attachment")
            return False

        update_state = getattr(session, "update_state", None)
        if model_context is not None and callable(update_state):
            entries = [
                skill.model_dump(mode="json", include={"name", "description", "directory"})
                for skill in baseline
            ]
            if entries != stored:
                callbacks = ctx.extra.setdefault(PROMPT_ATTACHMENT_COMMIT_CALLBACKS_KEY, [])
                if isinstance(callbacks, list):
                    callbacks.append(lambda: update_state({self._CATALOG_BASELINE_KEY: entries}))
        return True

    def _skill_refresh_within_ttl(self) -> bool:
        """Whether the last successful directory scan is still inside the TTL.

        ``SKILL_REFRESH_TTL_SECONDS <= 0`` (the default) is always a miss, so
        every invoke keeps today's full refresh. ``enable_cache=False`` also
        forces a miss: that flag means every invoke must re-read the disk, and
        a TTL hit would skip ``_prepare_skills`` entirely.
        """
        if not self.enable_cache or not self._has_current_skill_view():
            return False
        ttl = self._skill_refresh_ttl_s
        if ttl <= 0 or self._last_full_refresh_ts is None:
            return False
        return (time.monotonic() - self._last_full_refresh_ts) < ttl

    async def _refresh_skill_prompt_if_changed(self, ctx: AgentCallbackContext) -> bool:
        """Refresh skills when visible skill directories or SKILL.md mtimes changed.

        Inside an opted-in TTL window the signature walk is the same directory
        scan ``before_invoke`` just skipped, so it is skipped here too.
        ``before_model_call`` reaches this without a preceding ``before_invoke``
        on some task-loop paths; a live window still reuses the last scan.
        A successful refresh here stamps the TTL so those paths open the
        window instead of rescanning every call.
        """
        self._invalidate_if_language_changed()
        if self._skill_refresh_within_ttl():
            return True
        # Capture the freshness token and the language/read-scope BEFORE the
        # off-loop walk: the disk snapshot the walk returns is only valid to
        # apply if the cache generation, scan sequence, language and read
        # scope are all still the same after the await.
        token = (self._cache_generation, self._scan_seq)
        language = self._current_description_language()
        scope = self._skill_read_scope()
        _, _, signature = await asyncio.to_thread(self._discover_with_signature)
        if token != (self._cache_generation, self._scan_seq):
            return False
        if language != self._current_description_language() or scope != self._skill_read_scope():
            return False
        # Keep subclass visibility decisions on the loop: the off-loop walk
        # produced the snapshot, and the override bracket feeds it to the
        # signature builder so a subclass override runs on the event loop
        # using only that snapshot instead of re-walking on a worker thread.
        self._override_discovery_signature = signature
        try:
            current_signature = self._build_skills_snapshot_signature()
        finally:
            self._override_discovery_signature = None
        if self._has_current_skill_view() and current_signature == self._skills_snapshot_signature:
            return True

        if not await self._run_refresh_prompt(ctx):
            return False
        if not self._visibility_conflict:
            self._last_full_refresh_ts = time.monotonic()
        return True

    def _discover_with_signature(self):
        """Walk the skill roots and return ``(roots, discovered, snapshot)``.

        Bundles the directory normalization, the recursive discovery walk and
        the snapshot signature into one off-loop call so a refresh can run the
        whole disk-touching trio in a worker thread and then build the
        subclass-aware signature on the event loop using only the returned
        snapshot (via ``_override_discovery_signature``), keeping visibility
        decisions off the worker thread.
        """
        roots = self._normalize_skill_dirs(self.skills_dir)
        discovered = self._discover_skill_dirs(roots)
        return roots, discovered, self._snapshot_signature(discovered)

    def _build_skills_snapshot_signature(self) -> Tuple[Tuple[str, float], ...]:
        """Build the same incremental-refresh signature used by _prepare_skills."""
        if self._override_discovery_signature is not None:
            return self._override_discovery_signature
        roots = self._normalize_skill_dirs(self.skills_dir)
        return self._snapshot_signature(self._discover_skill_dirs(roots))

    @staticmethod
    def _snapshot_signature(discovered: List[Tuple[Path, float]]) -> Tuple[Tuple[str, float], ...]:
        """Turn one discovery walk into the signature that represents it."""
        return tuple((str(item.resolve()), update_at) for item, update_at in discovered)

    def _stamp_committed_signature(self) -> None:
        """Stamp the exact discovery and visibility signature committed by ``_prepare_skills``."""
        self._skills_snapshot_signature = self._committed_snapshot_signature

    def _build_skills_section(self, skills: Optional[List[Skill]] = None, query: Optional[str] = None):
        """Build the stable system prompt section from session baseline skills.

        Args:
            skills: Optional skill list override. Defaults to self.skills.
            query: Optional task query for budget-based ranking.
        """
        skills = self.skills if skills is None else skills
        if self.skill_mode == self.SKILL_MODE_ALL:
            skills = self._apply_skill_budget(skills, query)
            return build_skills_section(
                skill_lines=self._render_skill_lines(skills),
                language=self.system_prompt_builder.language,
                mode="all",
            )
        else:
            return build_skills_section(
                skill_lines="",
                language=self.system_prompt_builder.language,
                mode="auto_list",
            )

    def _render_skill_lines(self, skills: List[Skill]) -> str:
        return build_skill_lines(
            build_skill_line(
                index=index, skill_name=skill.name, description=skill.description,
                language=self.system_prompt_builder.language,
            )
            for index, skill in enumerate(skills)
        )

    def _apply_skill_budget(
        self,
        skills: List[Skill],
        query: Optional[str] = None,
    ) -> List[Skill]:
        """Rank skills by query relevance and drop low-ranked ones to stay under budget.

        This implements *gentle truncation*: whole skills are dropped,
        never mid-description. ``max_total_chars`` is a soft cap — the
        highest-ranked skill is always retained, even when it alone exceeds
        the limit, so callers never get an empty list back from a non-empty
        input.

        Args:
            skills: Full list of skills to consider.
            query: Optional task query for relevance scoring.

        Returns:
            Filtered skill list within budget constraints.
        """
        if not skills:
            return skills
        if self.max_skills is None and self.max_total_chars is None:
            return skills

        # Score skills by keyword overlap with query (or description length as fallback)
        if query:
            keywords = self._extract_keywords(query)
            scored = []
            for skill in skills:
                text = f"{skill.name} {skill.description}".lower()
                score = sum(1 for kw in keywords if kw in text)
                scored.append((score, skill))
            scored.sort(key=lambda x: (-x[0], x[1].name))
            ranked = [s for _, s in scored]
        else:
            # Without a query, preserve original order (assumed pre-sorted by importance)
            ranked = list(skills)

        # Apply hard skill count cap
        if self.max_skills is not None and len(ranked) > self.max_skills:
            dropped = ranked[self.max_skills:]
            ranked = ranked[:self.max_skills]
            logger.info(
                "[SkillUseRail] Dropped %d skills due to max_skills=%d: %s",
                len(dropped),
                self.max_skills,
                ", ".join(s.name for s in dropped),
            )

        # Apply soft char cap by dropping lowest-ranked whole skills.
        # The cap is soft: the highest-ranked skill is always retained, even if it
        # alone exceeds max_total_chars, so the model never sees an empty skill list.
        if self.max_total_chars is not None:
            total_chars = sum(len(s.description or "") for s in ranked)
            while len(ranked) > 1 and total_chars > self.max_total_chars:
                dropped_skill = ranked.pop()
                total_chars -= len(dropped_skill.description or "")
                logger.info(
                    "[SkillUseRail] Dropped skill '%s' to stay under max_total_chars=%d "
                    "(remaining chars=%d)",
                    dropped_skill.name,
                    self.max_total_chars,
                    total_chars,
                )
            if ranked and total_chars > self.max_total_chars:
                logger.warning(
                    "[SkillUseRail] Skill '%s' alone exceeds max_total_chars=%d "
                    "(%d chars); keeping it so the skills section is never empty",
                    ranked[0].name,
                    self.max_total_chars,
                    total_chars,
                )

        return ranked

    _STOP_WORDS: Set[str] = frozenset({
        "the", "a", "an", "is", "are", "was", "were", "be", "been", "being",
        "to", "of", "and", "or", "in", "on", "at", "by", "for", "with", "as",
        "this", "that", "these", "those", "it", "its", "from", "have", "has",
        "had", "do", "does", "did", "will", "would", "could", "should", "may",
        "might", "can", "shall", "you", "your", "we", "our", "i", "my", "he",
        "she", "they", "them", "their", "what", "which", "who", "when", "where",
        "why", "how", "all", "each", "every", "both", "few", "more", "most",
        "other", "some", "such", "no", "nor", "not", "only", "own", "same", "so",
    })

    @classmethod
    def _extract_keywords(cls, text: str) -> Set[str]:
        """Extract lowercase alphanumeric keywords from text, removing stop words."""
        words = set()
        for token in text.lower().split():
            token = "".join(c for c in token if c.isalnum())
            if token and token not in cls._STOP_WORDS and len(token) > 2:
                words.add(token)
        return words

    @staticmethod
    def _extract_query_from_messages(ctx: AgentCallbackContext) -> Optional[str]:
        """Extract the latest user query from context messages for skill ranking.

        Looks at the last few messages and returns the content of the most
        recent UserMessage, or None if no user messages are found.
        """
        messages = getattr(ctx.inputs, "messages", None)
        if not messages:
            return None
        for message in reversed(messages):
            if isinstance(message, UserMessage):
                if (message.metadata or {}).get(PROMPT_ATTACHMENT_HISTORY_METADATA_KEY):
                    continue
                content = getattr(message, "content", None)
                if isinstance(content, str) and content.strip():
                    return content.strip()
        return None

    def get_skills_for_session(self, session: Any = None) -> List[Skill]:
        """Return the current skill view for a tool invocation.

        The persisted baseline is included even if the directory was changed after
        the session started. Newly discovered skills remain available as runtime
        additions for the current session. The baseline is reconciled with the
        source the rail reads from now first, so a backend that was switched
        without a callback in between cannot keep answering through it.
        """
        self._invalidate_if_language_changed()
        if self._load_session_state(session) is None:
            if (
                self.sys_operation is not None
                and self._binding_token is not None
                and not self._has_current_skill_view()
            ):
                return []
            return list(self.skills)

        merged = self._reconcile_session_baseline(session)
        if merged is None:
            return []
        known_names = {skill.name for skill in merged}
        merged.extend(skill for skill in self.skills if skill.name not in known_names)
        return merged

    def _reconcile_session_baseline(self, session: Any) -> Optional[List[Skill]]:
        """Bring the persisted baseline in line with the current rail binding and locale.

        - An unbound prewarm persists a ``provisional=True`` baseline and never
          overwrites an already-bound or legacy persisted session.
        - Once a ``sys_operation`` is bound, a ``provisional=True`` baseline is
          replaced by the bound backend's committed view.
        - A later bind on this rail instance (including after an unbind)
          replaces each session's baseline once the current view commits.
          The session records the token so recreating its wrapper does not
          reconcile the same binding twice.
        - A prompt-language switch re-localizes descriptions in place while
          preserving baseline skill membership and order.

        Returns None if there is no baseline to reconcile or if it is waiting
        for the current binding to commit.
        """
        self._invalidate_if_language_changed()
        state = self._load_session_state(session)
        if state is None:
            return None

        if self.sys_operation is None:
            if state.get("provisional") is False:
                # Durable bound session: serve current unbound view without overwriting.
                return list(self.skills)
            if state.get("provisional") is None:
                # Legacy schema-v1 state without provenance: preserve untouched.
                return self._load_session_baseline(session)

        provisional_promoted = state.get("provisional") is True and self.sys_operation is not None
        live_rebound = (
            self.sys_operation is not None
            and self._binding_token is not None
            and state.get("rebind_token") != self._binding_token
        )

        if provisional_promoted or live_rebound:
            if not self._has_current_skill_view():
                return None
            self._save_session_baseline(session, self.skills, provisional=False)
            return list(self.skills)

        if (
            state.get("language") is not None
            and self._cached_language is not None
            and state.get("language") != self._cached_language
        ):
            # Session membership and order stay stable; only the localized
            # descriptions follow the language the rail has committed.
            current_by_name = {skill.name: skill for skill in self.skills}
            rebased = []
            for skill in self._load_session_baseline(session):
                current = current_by_name.get(skill.name)
                rebased.append(
                    Skill(
                        name=skill.name,
                        description=current.description if current is not None else skill.description,
                        directory=skill.directory,
                        include_tools=list(getattr(skill, "include_tools", None) or []),
                    )
                )
            self._save_session_baseline(
                session,
                rebased,
                provisional=state.get("provisional", False),
                language=self._cached_language,
            )
            return rebased

        # Same binding and language, or a legacy state: served as persisted.
        return self._load_session_baseline(session)

    def _get_session_baseline(self, ctx: AgentCallbackContext) -> List[Skill]:
        return self._reconcile_session_baseline(getattr(ctx, "session", None)) or []

    def _ensure_session_baseline(self, ctx: AgentCallbackContext) -> None:
        session = getattr(ctx, "session", None)
        if session is None:
            return
        self._invalidate_if_language_changed()
        if self._load_session_state(session) is None:
            # Only a rail that has committed a view may establish a baseline:
            # a cleared, not yet refreshed rail must not freeze [].
            if self._has_current_skill_view():
                self._save_session_baseline(session, self.skills)
            return
        self._reconcile_session_baseline(session)

    def _load_session_baseline(self, session: Any) -> List[Skill]:
        state = self._load_session_state(session)
        if state is None:
            return []
        baseline = state.get("baseline_skills", [])
        if not isinstance(baseline, list):
            logger.warning("[SkillUseRail] invalid persisted baseline_skills; ignoring it")
            return []
        return self._deserialize_baseline_skills(baseline)

    @staticmethod
    def _deserialize_baseline_skills(baseline: list) -> List[Skill]:
        skills: List[Skill] = []
        for item in baseline:
            if not isinstance(item, dict) or not item.get("name") or not item.get("directory"):
                continue
            skills.append(
                Skill(
                    name=str(item["name"]),
                    description=str(item.get("description") or ""),
                    directory=Path(str(item["directory"])),
                    include_tools=[
                        str(tool_name)
                        for tool_name in (item.get("include_tools") or [])
                        if str(tool_name).strip()
                    ],
                )
            )
        return skills

    def _load_session_state(self, session: Any) -> Optional[dict]:
        if session is None or not callable(getattr(session, "get_state", None)):
            return None
        state = session.get_state(self._SESSION_STATE_KEY)
        if not isinstance(state, dict):
            return None
        if state.get("schema_version") != self._SESSION_STATE_SCHEMA_VERSION:
            logger.warning("[SkillUseRail] unsupported persisted state schema; ignoring it")
            return None
        return state

    def _save_session_baseline(
        self,
        session: Any,
        skills: List[Skill],
        *,
        provisional: Optional[bool] = None,
        language: Optional[str] = None,
    ) -> None:
        """Persist the session baseline."""
        if not callable(getattr(session, "update_state", None)):
            return
        if provisional is None:
            provisional = self.sys_operation is None
        if language is None:
            language = (
                self._cached_language
                if self._cached_language is not None
                else self._current_description_language()
            )
        payload: Dict[str, Any] = {
            "schema_version": self._SESSION_STATE_SCHEMA_VERSION,
            "baseline_skills": [
                {
                    "name": skill.name,
                    "description": skill.description,
                    "directory": str(skill.directory),
                    "include_tools": list(getattr(skill, "include_tools", None) or []),
                }
                for skill in skills
            ],
            "provisional": bool(provisional),
            "language": language,
        }
        if not provisional and self._binding_token is not None:
            payload["rebind_token"] = self._binding_token
        session.update_state({self._SESSION_STATE_KEY: payload})

    async def _update_runtime_skill_attachment(
        self,
        ctx: AgentCallbackContext,
        baseline_skills: List[Skill],
        *,
        visible_skills: List[Skill] | None = None,
    ) -> None:
        manager = self.attachment_manager
        if manager is None:
            return
        current_skills = self.skills if visible_skills is None else visible_skills
        baseline_by_name = {skill.name: skill for skill in baseline_skills}
        current_by_name = {skill.name: skill for skill in current_skills}
        additions = [skill for skill in current_skills if skill.name not in baseline_by_name]
        removals = [skill for skill in baseline_skills if skill.name not in current_by_name]
        updates = [
            skill for skill in current_skills
            if skill.name in baseline_by_name and skill.description != baseline_by_name[skill.name].description
        ] if visible_skills is not None else []
        writer = manager.bind_context(ctx)
        if not writer.session_id:
            return
        generation = self._cache_generation
        content = self._build_runtime_skill_change_content(
            additions,
            removals,
            baseline_skills,
            updates=updates,
            compact=visible_skills is not None,
        )
        if not content:
            await writer.clear_section(self._RUNTIME_ATTACHMENT_SECTION)
            if self._attachment_needs_sync and generation == self._cache_generation:
                self._current_gen_attachment_sessions.add(writer.session_id)
            return

        await writer.add_section(
            section=self._RUNTIME_ATTACHMENT_SECTION,
            content=content,
            kind=PromptAttachmentKind.SKILL,
            source="skill_use_rail",
        )
        if self._attachment_needs_sync and generation == self._cache_generation:
            self._current_gen_attachment_sessions.add(writer.session_id)

    def _build_runtime_skill_change_content(
        self,
        additions: List[Skill],
        removals: List[Skill],
        baseline_skills: List[Skill],
        *,
        updates: List[Skill],
        compact: bool,
    ) -> str:
        """Render Skill changes and evolution experience in one attachment."""
        language = getattr(self.system_prompt_builder, "language", "cn")
        is_english = str(language).lower().startswith("en")
        evolution_skills: List[Skill] = []
        seen_names: Set[str] = set()
        for skill in [*baseline_skills, *additions]:
            if skill.name in seen_names:
                continue
            if self._evolution_texts.get(skill.name, "").strip():
                evolution_skills.append(skill)
                seen_names.add(skill.name)

        if not any((additions, removals, updates, evolution_skills)):
            return ""

        if is_english:
            lines = [] if compact else [
                "Skill environment status update. Invoke relevant skills only when needed for the current task.",
            ]
            if additions:
                lines.append("Newly available skills:")
                lines.append(self._render_skill_lines(additions))
            if updates:
                lines.extend(("Updated skill descriptions:", self._render_skill_lines(updates)))
            if removals:
                lines.append("Unavailable skills (removed from the environment):")
                lines.extend(f"- {skill.name}" for skill in removals)
            if evolution_skills:
                lines.append("Skill evolution experience reference:")
                for skill in evolution_skills:
                    lines.append(f"[Skill: {skill.name}]")
                    lines.append(self._evolution_texts[skill.name].strip())
            return "\n".join(lines)

        lines = (
            []
            if compact
            else ["Skill 环境状态更新。请根据当前任务需要，按需调用相关 Skill。"]
        )
        if additions:
            lines.append("新增可用 Skill：")
            lines.append(self._render_skill_lines(additions))
        if updates:
            lines.extend(("Skill 摘要更新：", self._render_skill_lines(updates)))
        if removals:
            lines.append("已移除、当前不可用的 Skill：")
            lines.extend(f"- {skill.name}" for skill in removals)
        if evolution_skills:
            lines.append("Skill 演进经验参考：")
            for skill in evolution_skills:
                lines.append(f"[Skill: {skill.name}]")
                lines.append(self._evolution_texts[skill.name].strip())
        return "\n".join(lines)

    def _build_all_mode_prompt(self) -> str:
        """Build skill prompt for all mode."""
        body_lines: List[str] = []

        for idx, skill in enumerate(self.skills):
            body_lines.append(
                build_skill_line(
                    index=idx,
                    skill_name=skill.name,
                    description=self._get_skill_description(skill),
                    language=self.system_prompt_builder.language,
                    # skill_md_path=str(self._skill_md_path(skill)), # No longer needed with SkillTool
                )
            )

        return build_all_mode_skill_prompt(build_skill_lines(body_lines), language=self.system_prompt_builder.language)

    @staticmethod
    def _normalize_name_list(raw: Optional[Union[str, List[str]]]) -> List[str]:
        """Normalize env-style or list-style skill name inputs."""
        if raw is None:
            return []

        if isinstance(raw, str):
            text = raw.strip()
            if not text:
                return []
            normalized = text.replace(";", ",")
            return [item.strip() for item in normalized.split(",") if item.strip()]

        names: List[str] = []
        for item in raw:
            if not isinstance(item, str):
                continue
            text = item.strip()
            if not text:
                continue
            normalized = text.replace(";", ",")
            names.extend([part.strip() for part in normalized.split(",") if part.strip()])
        return names

    @classmethod
    def _normalize_name_set(cls, raw: Optional[Union[str, List[str]]]) -> Set[str]:
        """Normalize skill names into a set."""
        return set(cls._normalize_name_list(raw))

    @staticmethod
    async def _read_local_skill_text(path: Path, *, head: Optional[int] = None) -> str:
        """Read UTF-8 text straight from the local file at *path*.

        Used while the rail has no ``sys_operation`` (a standalone
        ``load_skills_from_dir`` or an unmounted ``reload_skills``), and when
        a sandbox sysop can read a host-visible SKILL.md. Mirrors
        ``LocalFS.read_file``: ``head > 0`` keeps the first *head* lines and
        streams only those (a 64-line probe never reads the whole body),
        ``head == 0`` or ``None`` means no limit, and a negative *head*
        yields no lines once the path is validated — before any byte is
        decoded, so a file that is not valid UTF-8 still returns ``""``.

        Raises:
            FileNotFoundError: The file is missing, is a directory, or cannot
                be read as UTF-8.
        """

        def _read() -> str:
            if head is not None and head < 0:
                if not path.is_file():
                    raise FileNotFoundError(f"read_file failed: {path}")
                return ""
            with open(path, mode="r", encoding="utf-8") as handle:
                if head is not None and head > 0:
                    return "".join(itertools.islice(handle, head))
                return handle.read()

        try:
            return await asyncio.to_thread(_read)
        except (OSError, UnicodeDecodeError) as exc:
            raise FileNotFoundError(f"read_file failed: {path}") from exc

    async def _read_skill_text(self, path: Path, *, head: Optional[int] = None) -> str:
        """Read SKILL.md text, optionally only its first *head* lines.

        An unmounted rail (``sys_operation`` is ``None``) reads the local file
        directly. A LOCAL ``sys_operation`` stays authoritative so lock and
        ``restrict_to_sandbox`` semantics are preserved. A SANDBOX
        ``sys_operation`` reads the host file when that file already exists,
        because workspace skills are bind-mounted and the host copy is the
        same bytes. If the host copy is missing, the sandbox backend is used.

        Args:
            path: Path to the SKILL.md file.
            head: When set, read only that many leading lines. Skill metadata is
                read-only, so the cross-process file lock is waived.

        Returns:
            The file text that was read.

        Raises:
            FileNotFoundError: The read failed or returned no content.
        """
        if self.sys_operation is None:
            return await self._read_local_skill_text(path, head=head)
        if sandbox_host_file_is_readable(self.sys_operation, path):
            try:
                return await self._read_local_skill_text(path, head=head)
            except FileNotFoundError:
                logger.debug(
                    "host skill read failed, falling back to sys_operation: %s",
                    path,
                )

        result = await self.sys_operation.fs().read_file(
            str(path),
            mode="text",
            encoding="utf-8",
            head=head,
            only_read=True,
        )

        if getattr(result, "code", 0) != 0:
            raise FileNotFoundError(
                getattr(result, "message", f"read_file failed: {path}")
            )

        data = getattr(result, "data", None)
        content = getattr(data, "content", None) if data is not None else None
        if content is None:
            raise FileNotFoundError(f"read_file content is None: {path}")

        return content if isinstance(content, str) else str(content)

    @staticmethod
    def _split_front_matter(text: str) -> Optional[Tuple[dict, str]]:
        """Split YAML front matter from the markdown body.

        Args:
            text: File text starting at the top of the file.

        Returns:
            The parsed front matter and the remaining body, or None when the
            text does not open with a complete ``---`` delimited block.
        """
        return split_skill_front_matter(text)

    async def _load_front_matter(self, path: Path) -> Optional[dict]:
        """Load only the YAML front matter of a SKILL.md.

        A SKILL.md body can be tens of KB while the front matter is a handful of
        lines, so a bounded head read is tried first and only a file whose front
        matter does not fit falls back to reading the whole file.

        Args:
            path: Path to the SKILL.md file.

        Returns:
            The parsed front matter mapping, or None when the file has none.
        """
        head_text = await self._read_skill_text(path, head=_FRONT_MATTER_PROBE_LINES)
        parsed = self._split_front_matter(head_text)
        if parsed is not None:
            return parsed[0]
        if not starts_skill_front_matter(head_text):
            return None
        yaml_data, _ = await self._load_yaml(path)
        return yaml_data

    async def _load_yaml(self, path: Path) -> Tuple[Optional[dict], str]:
        """Load YAML front matter and markdown body from SKILL.md."""
        text = await self._read_skill_text(path)

        parsed = self._split_front_matter(text)
        return parsed if parsed is not None else (None, text)

    async def _load_description(self, path: Path, language: Optional[str] = None) -> str:
        """Load description from YAML front matter.

        Args:
            path: Path to the SKILL.md file.
            language: The prompt language to localize for. Defaults to the
                live builder language; a scan passes the language it started
                with so a mid-scan switch cannot leak into one skill.
        """
        yaml_data = await self._load_front_matter(path)
        if yaml_data is None or "description" not in yaml_data:
            raise KeyError("SKILL.md file does not contain a description field")

        if language is None:
            language = _SCAN_LANGUAGE.get() or self._current_description_language()
        localized_key = f"description_{language}"
        description = yaml_data.get(localized_key) or yaml_data.get("description")
        if not description:
            raise KeyError("SKILL.md file does not contain a description field")
        return str(description).strip()

    @staticmethod
    def _skill_md_path(skill: Skill) -> Path:
        """Return SKILL.md path for a skill."""
        return skill.directory / "SKILL.md"

    @staticmethod
    def _parse_skill_dirs(raw: str) -> List[str]:
        """Parse env-style multi-skill-dir string."""
        if not raw or not raw.strip():
            return []
        normalized = raw.replace(",", ";")
        return [item.strip() for item in normalized.split(";") if item.strip()]

    @classmethod
    def _normalize_skill_dirs(cls, skills_dir: Union[str, List[str]]) -> List[Path]:
        """Normalize one or more skill directories."""
        if isinstance(skills_dir, str):
            raw_dirs = cls._parse_skill_dirs(skills_dir)
            if not raw_dirs and skills_dir.strip():
                raw_dirs = [skills_dir.strip()]
        else:
            raw_dirs = []
            for item in skills_dir:
                if isinstance(item, str):
                    parsed = cls._parse_skill_dirs(item)
                    if parsed:
                        raw_dirs.extend(parsed)
                    elif item.strip():
                        raw_dirs.append(item.strip())

        normalized: List[Path] = []
        for raw in raw_dirs:
            if not raw or not str(raw).strip():
                continue
            normalized.append(Path(raw).expanduser().resolve())

        return normalized

    @classmethod
    def _discover_skill_dirs(cls, roots: List[Path]) -> List[Tuple[Path, float]]:
        """Find every skill directory under ``roots``, with its SKILL.md mtime.

        A skill library is not necessarily flat: skills are commonly filed
        under grouping directories (``skills/lark/lark-doc/SKILL.md``), and a
        scan that only looked one level down found the group instead of the
        skills and reported nothing.

        So the walk descends — but **stops at the first ``SKILL.md`` it finds
        on a branch**. A directory holding a ``SKILL.md`` is a skill, and what
        it keeps inside is its own business: sub-skills there are private
        detail its author discloses through the parent's own content (see
        ``skill_tool``'s nested-skill listing), not top-level entries the
        model sees before it has read the parent. The rule needs no special
        case for "is this a group or a skill" — finding a ``SKILL.md`` answers
        it.

        Args:
            roots: Normalized library roots, as returned by
                ``_normalize_skill_dirs``.

        Returns:
            ``(skill_dir, skill_md_mtime)`` pairs, ordered by root and then by
            directory name at each level, so callers get a stable sequence.
        """
        found: List[Tuple[Path, float]] = []
        # Resolved paths already walked. Symlinked libraries are a normal way
        # to share one skill across teams, so a cycle is reachable and would
        # otherwise recurse forever.
        visited: Set[str] = set()

        def _walk(directory: Path) -> None:
            try:
                dir_key = str(directory.resolve())
            except OSError:
                dir_key = str(directory)
            if dir_key in visited:
                return
            visited.add(dir_key)

            # An explicit root may itself be a skill rather than a library.
            # Keep the same first-SKILL.md boundary for both entry points.
            skill_md_path = directory / "SKILL.md"
            if skill_md_path.is_file():
                try:
                    found.append((directory, skill_md_path.stat().st_mtime))
                except OSError as exc:
                    logger.debug("[SkillUseRail] cannot stat %s: %s", skill_md_path, exc)
                return

            try:
                children = sorted(directory.iterdir(), key=lambda p: p.name)
            except OSError as exc:
                logger.debug("[SkillUseRail] cannot list %s: %s", directory, exc)
                return

            for child in children:
                if not child.is_dir():
                    continue
                if child.name.startswith(".") or child.name in _SKILL_SCAN_SKIP_DIRS:
                    continue

                _walk(child)

        for root in roots:
            if not root.exists():
                logger.debug(
                    "[SkillUseRail] skills_dir does not exist, "
                    "skipping: %s",
                    root,
                )
                continue
            if not root.is_dir():
                logger.debug(
                    "[SkillUseRail] skills_dir is not a directory, "
                    "skipping: %s",
                    root,
                )
                continue
            _walk(root)

        return found

    @classmethod
    async def load_skills_from_dir(
        cls,
        skills_dir: Union[str, List[str]],
    ) -> List[Skill]:
        """Load skills from one or more skills directories."""
        roots = await asyncio.to_thread(cls._normalize_skill_dirs, skills_dir)
        if not roots:
            raise ValueError("skills_dir is empty")

        skill_map: Dict[str, Skill] = {}

        loader = cls(
            skills_dir=skills_dir,
            skill_mode=cls.SKILL_MODE_ALL,
            include_tools=False,
        )

        for item, update_at in await asyncio.to_thread(cls._discover_skill_dirs, roots):
            skill = await loader._load_skill(item, update_at)

            if skill.name in skill_map:
                prev_dir = skill_map[skill.name].directory
                logger.warning(
                    f"[SkillUseRail] duplicate skill name detected: '{skill.name}'. "
                    f"keep='{prev_dir}', skip='{item}'."
                )
                continue

            skill_map[skill.name] = skill

        return list(skill_map.values())


__all__ = [
    "SkillUseRail",
]
