# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""SkillUseRail implementation for DeepAgent."""

from __future__ import annotations

import asyncio
import inspect
import itertools
import json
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
from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall
from openjiuwen.core.foundation.tool.base import Tool, ToolCard
from openjiuwen.core.foundation.tool.mcp.base import (
    McpServerConfig,
    mcp_model_tool_name,
    mcp_model_tool_prefix,
)
from openjiuwen.core.runner.callback import AbortError
from openjiuwen.core.single_agent.interrupt.exception import ToolInterruptException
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
    ROOT_SKILL_FILE,
    _tool_call_succeeded,
    is_skill_complete_call,
    normalize_relative_file_path,
)
from openjiuwen.harness.rails.sys_operation_rail import SysOperationRail
from openjiuwen.harness.skills.mount import SkillRootMount, split_skill_front_matter, starts_skill_front_matter
from openjiuwen.harness.tools import BashTool, ReadFileTool, ListSkillTool, SkillTool
from openjiuwen.harness.tools.base_tool import ToolOutput
from openjiuwen.harness.tools.tool_discovery.tool_call import RelayedToolOutput, ToolCallTool
from openjiuwen.agent_evolving.checkpointing import EvolutionStore

# Interop constants with ProgressiveToolRail, read-only: when progressive tool
# is also active, its ``tool_call`` relay and session authorization state are
# shared surfaces. Importing the constants couples us to their names only —
# progressive is NOT required to be enabled for skill-gated disclosure.
try:
    from openjiuwen.harness.rails.progressive_tool_rail import (
        _DISCOVERED_TOOLS_KEY as _PROGRESSIVE_DISCOVERED_KEY,
        _NESTED_TOOL_CALL_KEY as _PROGRESSIVE_NESTED_KEY,
    )
except Exception:  # pragma: no cover - defensive: progressive module restructure
    _PROGRESSIVE_DISCOVERED_KEY = None
    _PROGRESSIVE_NESTED_KEY = None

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
_SKILL_RELAY_NESTED_KEY = "__skill_relay_nested_tool_call__"

# Tool names the direct-call interception never applies to: the skill
# lifecycle tools themselves and the relay wrapper.
_INTERCEPT_EXEMPT_TOOL_NAMES = frozenset({"skill_tool", "skill_complete", "tool_call"})

# Attribute a co-mounted SysOperationRail(allow_shell=False) sets on the agent
# so this rail's fallback bash registration defers to that policy (the string
# mirrors SysOperationRail.SHELL_DISABLED_ATTR without a module-level import,
# which would make skills depend on sys_operation).
_SHELL_DISABLED_ATTR = "_sys_operation_shell_disabled"

# Module-level MCP server lease registry (cross-rail reference counting).
#
# A server_id created by one rail is routinely *reused* by another rail that
# configures the same server (identity match → reuse). Without counting the
# reusers, the creator's uninit would remove the shared registration out
# from under them. The registry tracks, per server_id, the weak set of rails
# currently holding a lease — a rail joins at ensure (create OR reuse), and
# drops at uninit/release; weak references mean a rail that dies without
# uninit still leaves the count. Removal happens only when the last lease
# drops. A per-server asyncio lock serializes ensure/release so concurrent
# rails cannot both observe "not registered" and double-claim the creation.
_MCP_SERVER_LEASES: "weakref.WeakKeyDictionary[SkillUseRail, Set[str]]" = None  # type: ignore[assignment]
_MCP_SERVER_LOCKS: Dict[str, asyncio.Lock] = {}

# server_ids whose resource-layer registration was created BY A RAIL (via
# ``_ensure_skill_mcp_servers``), as opposed to pre-existing registrations
# owned by ``config.mcps`` or other agents. Only rail-created registrations
# are ever removed by the lease-aware release path: a reuser of an external
# registration drops its lease but never removes what it did not create.
# Discarded on removal; entries for servers dropped by the process-wide
# release() linger boundedly.
_MCP_RAIL_CREATED: Set[str] = set()


def _mcp_server_lock(server_id: str) -> asyncio.Lock:
    """The serialization lock for one server_id's lease operations."""
    lock = _MCP_SERVER_LOCKS.get(server_id)
    if lock is None:
        lock = asyncio.Lock()
        _MCP_SERVER_LOCKS[server_id] = lock
    return lock


def _acquire_mcp_server_lease(rail: "SkillUseRail", server_id: str) -> bool:
    """Add *rail* to the server's lease holders; True when it is the first.

    The WeakKeyDictionary is keyed by rail with the set of leased server_ids
    as the value, so one rail holds leases on all its servers in one entry.
    """
    import weakref

    global _MCP_SERVER_LEASES
    if _MCP_SERVER_LEASES is None:
        _MCP_SERVER_LEASES = weakref.WeakKeyDictionary()
    leased = _MCP_SERVER_LEASES.get(rail)
    if leased is None:
        leased = set()
        _MCP_SERVER_LEASES[rail] = leased
    is_new = server_id not in leased
    leased.add(server_id)
    return is_new


def _release_mcp_server_lease(rail: "SkillUseRail", server_id: str) -> bool:
    """Drop *rail*'s lease on the server; True when no holder remains."""
    if _MCP_SERVER_LEASES is None:
        # Registry never used (legacy path): conservatively report the last
        # holder so the caller's release still removes the registration.
        return True
    leased = _MCP_SERVER_LEASES.get(rail)
    if leased is not None:
        leased.discard(server_id)
        if not leased:
            try:
                del _MCP_SERVER_LEASES[rail]
            except KeyError:
                pass
    # True when no OTHER rail still holds a lease on this server_id.
    for other_ids in _MCP_SERVER_LEASES.values():
        if server_id in other_ids:
            return False
    return True

# Session state key holding disclosed skill tools, as a JSON-encoded mapping
# ``{skill_name: [model-facing tool name, ...]}``. JSON keeps tool names that
# contain dots from being split into nested paths by session state.
_DISCLOSED_SKILL_TOOLS_KEY = "skill_disclosed_tools"

# Shared with SkillManager (the other Skill production path) so both fill
# ``Skill.include_tools`` with the same contract; the private alias keeps
# this module's historical import surface.
_parse_include_tools = parse_include_tools


def _extract_ability_names(tools: Any) -> List[str]:
    """Model-facing names from resolver output (Tool / ToolCard / str items)."""
    if tools is None:
        return []
    items = tools if isinstance(tools, (list, tuple)) else [tools]
    names: List[str] = []
    for item in items:
        if isinstance(item, str):
            name = item.strip()
        else:
            name = str(getattr(getattr(item, "card", None), "name", "") or getattr(item, "name", "") or "").strip()
        if name:
            names.append(name)
    return names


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
        # ability layer, visibility only after skill activation.
        self._mcp_servers: List[McpServerConfig] = [
            item for item in (mcp_servers or []) if item is not None
        ]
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
        # server_id -> underlying (unprefixed) MCP tool names, filled after
        # the resource-layer registration refreshes the schemas.
        self._mcp_underlying_names: Dict[str, Set[str]] = {}
        self._mcp_registration_done: bool = False
        # server_name values whose ability entry this rail added itself; only
        # those are removed again on uninit so a server shared with
        # ``config.mcps`` is never torn down from under its other owner.
        self._mcp_ability_added: Set[str] = set()
        # server_id values whose *resource-layer* registration (connection +
        # schema cache) this rail itself brought up; used for ownership
        # bookkeeping (the creator of the registration).
        self._mcp_resource_added: Set[str] = set()
        # server_id values this rail holds a *lease* on — created OR reused.
        # The resource-layer release path runs over these: the lease check
        # inside ``_release_mcp_server_ids`` keeps a shared registration
        # alive while any other rail still leases it, and the LAST holder
        # to leave (creator or reuser) performs the removal.
        self._mcp_leased_ids: Set[str] = set()
        # Last allowlist applied per owned server_id — drives the
        # "widened since last sync" signal for MCP card materialization.
        self._last_applied_allowlists: Dict[str, frozenset] = {}
        # A release scheduled by ``uninit`` that has not run yet: the task
        # handle and the ids it will release (snapshotted at schedule time,
        # so a re-init before the task runs cancels it and re-claims the ids
        # instead of letting a late task tear down freshly re-registered
        # resources).
        self._mcp_release_task: Optional["asyncio.Task[None]"] = None
        self._scheduled_release_ids: Set[str] = set()
        # Ability manager captured at init; the allowlist cap is applied
        # through it once skills (and their include_tools) are known.
        self._governance_ability_manager: Any = None
        # Sessionless fallback store for the disclosed-tools map, used when
        # the run has no session state to persist into.
        self._disclosed_without_session: Dict[str, List[str]] = {}
        # Per-invocation sessionless disclosure slots, keyed by the invoke's
        # ModelContext id with a strong reference kept alongside the slot
        # (a live entry can never be hit by id reuse). Popped at the invoke
        # boundaries; an invoke that skips both boundaries leaves a bounded
        # leak until the rail is dropped.
        self._disclosed_by_context: Dict[int, Tuple[Any, Dict[str, List[str]]]] = {}
        # server_id -> underlying tool name -> {"description", "parameters"}.
        # Filled when the resource-layer registration refreshes the schemas;
        # feeds the schema appendix the skill activation returns to the model.
        self._mcp_tool_schemas: Dict[str, Dict[str, Dict[str, Any]]] = {}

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
                # The walk (resolve/iterdir/stat) is off-loaded so a slow or
                # large skill library cannot block the event loop; the
                # override bracket stays sound because the await completes
                # before the finally clears it.
                full_sig = await asyncio.to_thread(self._build_skills_snapshot_signature)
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
        roots = self._normalize_skill_dirs(self.skills_dir)
        if not roots:
            raise ValueError("skills_dir is empty")

        # Off-load the recursive directory walk (iterdir/is_file/stat) so a
        # slow or large skill library cannot block the event loop.
        discovered = await asyncio.to_thread(self._discover_skill_dirs, roots)
        # The exact snapshot the loads below are based on. The disk can move
        # while a read is awaited, and a signature walked later would then
        # describe files this scan never loaded.
        discovered_snapshot = self._snapshot_signature(discovered)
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
        reclaimed = self._cancel_pending_mcp_release()
        if reclaimed:
            self._mcp_resource_added |= reclaimed
            self._mcp_leased_ids |= reclaimed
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
        # or enablement is required. When progressive tool is also active and
        # registered its own relay first, that relay serves both channels
        # (ours authorizes through the shared session keys it reads).
        if self._skill_tool_governance_enabled() and ability_manager.get("tool_call") is None:
            relay = ToolCallTool(
                call_tool=self._relay_skill_tool,
                language=lang,
                agent_id=agent_id,
            )
            # Meta tool is always directly callable; mark explicitly so a
            # progressive registration policy cannot hide the relay itself.
            from openjiuwen.core.foundation.tool import ToolExposure

            relay.card.exposure = ToolExposure.DIRECT
            relay.card.set_exposure_declared(True)
            try:
                result = ability_manager.add_ability(relay.card, relay)
                if getattr(result, "added", False):
                    self._owned_skill_tool_cards["tool_call"] = relay.card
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
        # (created OR reused). ``remove_mcp_server`` is async while this hook
        # is synchronous, so the release runs as a background task; without a
        # running loop the host's explicit ``release_skill_mcp_servers()``
        # (or the process-wide ``Runner.resource_mgr.release()``) is the
        # fallback. The lease check inside ``_release_mcp_server_ids`` keeps
        # shared registrations alive while other rails still lease them —
        # the LAST holder to leave performs the removal. Registrations this
        # rail neither created nor leased (config.mcps / other agents) are
        # never touched. The ids are snapshotted *here*, at schedule time: if
        # the rail is re-initialized before the task runs, ``init`` cancels it
        # and re-claims the ids, so a late task can never tear down freshly
        # re-registered resources.
        if self._mcp_leased_ids:
            def _log_release_failure(task: "asyncio.Task[None]") -> None:
                if task.cancelled():
                    return
                exc = task.exception()
                if exc is not None:
                    logger.warning(
                        "[SkillUseRail] background release of rail-owned MCP servers failed: %s",
                        exc,
                    )
            try:
                loop = asyncio.get_running_loop()
                self._scheduled_release_ids = set(self._mcp_leased_ids)
                self._mcp_leased_ids.clear()
                self._mcp_resource_added.clear()
                release_task = loop.create_task(
                    self._release_mcp_server_ids(sorted(self._scheduled_release_ids))
                )
                self._mcp_release_task = release_task
                release_task.add_done_callback(_log_release_failure)
            except RuntimeError:
                # No running loop: keep the ids in ``_mcp_leased_ids`` —
                # a later explicit ``release_skill_mcp_servers()`` picks them
                # up.
                logger.debug(
                    "[SkillUseRail] no running loop at uninit; resource-layer MCP "
                    "release deferred to release_skill_mcp_servers()/release()"
                )
        # A later re-init re-registers the resource layer and re-reads the
        # tool schemas for the (possibly changed) server set.
        self._mcp_registration_done = False
        self._mcp_underlying_names.clear()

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
        # Materialization is deliberately NOT triggered on this widening:
        # BEFORE_INVOKE fires before the invoke-preparation tool listing
        # (react_agent lists ``tools`` after the lifecycle enter), and that
        # listing materializes whatever the widened allowlist admits — so the
        # cards exist before the first model call. Only a widening that
        # happens *after* that listing (the in-call scan on task-loop paths,
        # see ``before_model_call``) needs the explicit
        # ``_materialize_governance_mcp_cards`` bump to make the ReAct loop
        # re-list.
        self._sync_governance_allowlist()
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

        Governed tools stay out of the static tools array, but the model may
        still emit a direct call by name (hallucinated or remembered). The
        call is rejected with a message pointing at ``tool_call``, unless it
        was dispatched by this rail's relay (nested flag) or by
        ProgressiveToolRail's relay (its own nested flag).
        """
        if not self._skill_tool_governance_enabled():
            return
        if self._is_relay_dispatched(getattr(ctx, "extra", None)):
            return
        inputs = getattr(ctx, "inputs", None)
        tool_name = str(getattr(inputs, "tool_name", "") or "")
        if not tool_name or tool_name in _INTERCEPT_EXEMPT_TOOL_NAMES:
            return
        if self._is_governed_tool_name(tool_name, self._governed_tool_names()):
            self._reject_tool_call(
                ctx,
                f"Skill-gated tool '{tool_name}' is not directly callable. "
                "Activate the listing skill with skill_tool, then invoke it "
                "through tool_call with {\"name\": ..., \"args\": {...}}.",
            )

    @staticmethod
    def _is_relay_dispatched(extra: Any) -> bool:
        """Whether this call was dispatched by a relay that may bypass the
        direct-call interception: this rail's own ``tool_call`` relay or
        ProgressiveToolRail's relay (its own nested flag)."""
        if not isinstance(extra, dict):
            return False
        if _SKILL_RELAY_NESTED_KEY in extra:
            return True
        return _PROGRESSIVE_NESTED_KEY is not None and _PROGRESSIVE_NESTED_KEY in extra

    @staticmethod
    def _reject_tool_call(ctx: AgentCallbackContext, message: str) -> None:
        """Prevent execution and provide a normal tool result to the model."""
        inputs = getattr(ctx, "inputs", None)
        tool_call = getattr(inputs, "tool_call", None)
        tool_call_id = str(getattr(tool_call, "id", "") or "")
        if not tool_call_id:
            tool_call_id = "unknown-tool-call"
        from openjiuwen.core.foundation.llm.schema.message import ToolMessage

        if hasattr(ctx, "extra"):
            ctx.extra["_skip_tool"] = True
        if inputs is not None:
            inputs.tool_result = {"error": message, "success": False}
            inputs.tool_msg = ToolMessage(content=message, tool_call_id=tool_call_id)

    async def _relay_skill_tool(
        self,
        name: str,
        args: Dict[str, Any],
        session: Any,
        callback_context: AgentCallbackContext,
    ) -> ToolOutput:
        """Execute one skill-gated tool through AbilityManager (relay mode).

        ``tool_call`` is a stable model-visible wrapper; the target name is
        resolved only after checking this session's skill disclosure (plus
        ProgressiveToolRail's discovered state for interop), then dispatched
        through the normal AbilityManager execution path so target tool
        rails, permissions, timeouts and error handling remain active.
        """
        target_name = str(name or "").strip()
        if not target_name:
            return ToolOutput(success=False, error="tool_call requires a non-empty tool name.")

        context = getattr(callback_context, "context", None)
        authorized = self._get_disclosed_tool_names(session, context)
        if _PROGRESSIVE_DISCOVERED_KEY is not None and session is not None:
            raw = None
            get_state = getattr(session, "get_state", None)
            if callable(get_state):
                try:
                    raw = get_state(_PROGRESSIVE_DISCOVERED_KEY)
                except Exception:
                    raw = None
            if isinstance(raw, list):
                authorized |= {str(item).strip() for item in raw if str(item).strip()}
        if target_name not in authorized:
            return ToolOutput(
                success=False,
                error=(
                    f"Skill-gated tool '{target_name}' is not authorized in this "
                    "session. Activate the skill that lists it (skill_tool) first."
                ),
            )

        ability_manager = getattr(getattr(callback_context, "agent", None), "ability_manager", None)
        card = ability_manager.get(target_name) if ability_manager is not None else None
        if card is None:
            return ToolOutput(
                success=False,
                error=f"Skill-gated tool '{target_name}' is no longer registered.",
            )

        outer_call = getattr(getattr(callback_context, "inputs", None), "tool_call", None)
        outer_call_id = str(getattr(outer_call, "id", "tool_call") or "tool_call")
        target_call = ToolCall(
            id=f"{outer_call_id}:target",
            type="function",
            name=target_name,
            arguments=json.dumps(args or {}, ensure_ascii=False),
        )

        extra = getattr(callback_context, "extra", None)
        if not isinstance(extra, dict):
            extra = {}
            callback_context.extra = extra
        extra[_SKILL_RELAY_NESTED_KEY] = True
        try:
            results = await ability_manager.execute(
                ctx=callback_context,
                tool_call=target_call,
                session=session,
                parallel_tool_calls=False,
            )
        except ToolInterruptException:
            raise
        except Exception as exc:
            return ToolOutput(success=False, error=str(exc))
        finally:
            extra.pop(_SKILL_RELAY_NESTED_KEY, None)

        if not results:
            return ToolOutput(
                success=False,
                error=f"Skill-gated tool '{target_name}' returned no execution result.",
            )
        target_result, target_message = results[0]
        if isinstance(target_result, ToolInterruptException):
            raise target_result

        # The target's message already holds its model-facing rendering (plus
        # any AFTER_TOOL_CALL rewrite). The wrapper relays that text to the
        # model out of band; the structured fields stay exactly what upper
        # layers stream as the tool result.
        target_message_content = str(getattr(target_message, "content", "") or "")
        # Failure detection mirrors ProgressiveToolRail._call_discovered_tool:
        # a ToolOutput marks failure on ``success is False``; a rail's
        # ``before_tool_call`` rejection arrives as a plain dict whose
        # ``success`` is read via ``get``; a ``None`` result with an
        # execution-error message prefix is the no-resilience-rail error path
        # of a tool that raised.
        target_success = getattr(target_result, "success", None)
        if isinstance(target_result, dict):
            target_success = target_result.get("success", None)
        if target_success is False:
            return RelayedToolOutput(
                success=False,
                error=str(
                    (target_result.get("error") if isinstance(target_result, dict) else None)
                    or getattr(target_result, "error", None)
                    or target_message_content
                ),
                rendered_text=target_message_content,
            )
        if target_result is None and target_message_content.startswith(
            ("Ability execution error:", "Tool execution error:", "[Interrupted]")
        ):
            return ToolOutput(success=False, error=target_message_content)
        return RelayedToolOutput(
            success=True,
            data=self._relayed_result(target_name, target_result),
            rendered_text=target_message_content,
        )

    @staticmethod
    def _relayed_result(target_name: str, target_result: Any) -> Dict[str, Any]:
        """The wrapper's ``result`` and, when the target returned images, its
        ``multimodal`` payload hoisted to the top level.

        The agent hands a tool's images to the model from the tool's own
        ``data["multimodal"]``, so the images move up out of the nested
        result instead of being carried twice.
        """
        target_data = getattr(target_result, "data", None)
        has_multimodal = (
            isinstance(target_result, ToolOutput)
            and isinstance(target_data, dict)
            and bool(target_data.get("multimodal"))
        )
        if not has_multimodal:
            return {"name": target_name, "result": target_result}
        rest = {key: value for key, value in target_data.items() if key != "multimodal"}
        return {
            "name": target_name,
            "result": target_result.model_copy(update={"data": rest}),
            "multimodal": target_data["multimodal"],
        }

    # ------------------------------------------------------------------
    # Skill-gated tool disclosure (metadata.include_tools)
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_tool_args(inputs: Any) -> Optional[dict]:
        """Parse a tool call's arguments into a dict.

        ``ToolCall.arguments`` arrives as a raw JSON string; unparseable or
        non-dict arguments yield ``None``.
        """
        tool_args = getattr(inputs, "tool_args", None)
        if isinstance(tool_args, str):
            try:
                tool_args = json.loads(tool_args)
            except (TypeError, ValueError):
                return None
        return tool_args if isinstance(tool_args, dict) else None

    @staticmethod
    def _skill_name_from_tool_args(inputs: Any) -> str:
        """Read ``skill_name`` from a tool call's arguments ("" when absent)."""
        tool_args = SkillUseRail._parse_tool_args(inputs)
        if tool_args is None:
            return ""
        return str(tool_args.get("skill_name", "") or "").strip()

    @staticmethod
    def _completed_skill_name(inputs: Any) -> str:
        """Read the completed skill's name from a ``skill_complete`` call.

        Checks the call arguments first, then the tool message metadata —
        the two sources the framework's skill-lifecycle convention reads.
        """
        name = SkillUseRail._skill_name_from_tool_args(inputs)
        if name:
            return name
        tool_msg = getattr(inputs, "tool_msg", None)
        metadata = getattr(tool_msg, "metadata", None)
        meta_name = metadata.get("skill_name") if isinstance(metadata, dict) else None
        if isinstance(meta_name, str) and meta_name.strip():
            return meta_name.strip()
        return ""

    def _is_governable_skill_tool_name(self, name: str) -> bool:
        """Whether a resolver-returned name is a candidate this rail can gate.

        Mirrors the governed-name computation of
        ``_filter_undisclosed_skill_tools`` exactly: instance names, the
        owned servers' *actually listed* model-facing names, and the
        conservative prefix fallback only while an owned server's names were
        never loaded. A name that merely shares the prefix — e.g. an
        agent-level ``mcp_srv_extra_*`` tool next to an owned ``srv`` — is
        not governable (the filter's exact set never hides it), so it is
        rejected here instead of entering the disclosure map as a no-op that
        only pretends the skill gated it.
        """
        if name in self._skill_tool_instance_names:
            return True
        for mcp_config in self._mcp_servers:
            known = self._mcp_underlying_names.get(mcp_config.server_id)
            prefix = mcp_model_tool_prefix(mcp_config.server_name)
            if known is None:
                # Names never loaded: the same conservative prefix fallback
                # the filter uses (fail-closed window).
                if name.startswith(prefix):
                    return True
            elif name in {f"{prefix}{tool}" for tool in known}:
                return True
        return False

    def _skill_tool_governance_enabled(self) -> bool:
        """Whether this rail owns tools that only a skill activation may reveal."""
        return (
            bool(self._mcp_servers)
            or self._skill_tool_resolver is not None
            or bool(self._skill_tool_instances)
        )

    async def _ensure_skill_mcp_servers(self, ctx: AgentCallbackContext) -> bool:
        """Register owned MCP servers once, on first invoke.

        The resource layer (connection + schemas) and the ability layer
        (execution) are registered without ``config.mcps``, so the server's
        tools are callable but never enter the model context up front:
        visibility is granted per session by ``_filter_undisclosed_skill_tools``
        only after the listing skill is activated.

        Returns:
            Whether the closing allowlist sync changed any server's
            allowlist — the caller uses this to know the model-facing tool
            set widened and the MCP cards must be materialized even when
            nothing else in this model call will trigger a re-list.
        """
        if self._mcp_registration_done or not self._mcp_servers:
            return False
        from openjiuwen.core.runner import Runner

        agent_card_id = getattr(getattr(ctx, "agent", None), "card", None)
        agent_card_id = getattr(agent_card_id, "id", None)

        registration_failed = False
        listing_failed = False
        for mcp_config in self._mcp_servers:
            # Serialize per-server lease operations so two rails concurrently
            # running ensure cannot both observe "not registered" and both
            # claim the creation (the loser would then double-release).
            async with _mcp_server_lock(mcp_config.server_id):
                existing = Runner.resource_mgr.get_mcp_server_config(mcp_config.server_id)
                if existing is not None:
                    # Connection identity only, mirroring ``_register_pending_mcps``:
                    # a rebuilt agent reusing a ``server_id`` with a changed config
                    # must fail loud instead of silently operating the stale
                    # registration (``allowed_tools`` is an agent-level policy and
                    # never part of the connection identity).
                    if existing.model_dump(exclude={"allowed_tools"}) != mcp_config.model_dump(
                        exclude={"allowed_tools"}
                    ):
                        raise RuntimeError(
                            f"[SkillUseRail] MCP server '{mcp_config.server_id}' is already "
                            "registered with a different config; the stale registration "
                            "would be silently reused. Use a different server_id, or "
                            "release the existing registration first "
                            "(release_skill_mcp_servers() / Runner.resource_mgr.release())."
                        )
                    # Identity match on an existing registration: this rail is a
                    # REUSER. Take a lease so the creator's uninit cannot remove
                    # the shared registration out from under this rail.
                    _acquire_mcp_server_lease(self, mcp_config.server_id)
                    self._mcp_leased_ids.add(mcp_config.server_id)
                if existing is None:
                    try:
                        if agent_card_id:
                            result = await Runner.resource_mgr.add_mcp_server(mcp_config, tag=agent_card_id)
                        else:
                            result = await Runner.resource_mgr.add_mcp_server(mcp_config)
                        if result.is_err():
                            # Warn and skip, like the tool-listing failures below:
                            # one unreachable server must not abort the whole
                            # invoke. ``_mcp_registration_done`` stays unset so the
                            # next invoke retries the registration once.
                            logger.warning(
                                "[SkillUseRail] failed to register MCP server '%s': %s",
                                mcp_config.server_id,
                                result.msg(),
                            )
                            registration_failed = True
                            self._mcp_underlying_names[mcp_config.server_id] = set()
                            continue
                        # Record the server_ids this rail itself brought up, so
                        # uninit / release_skill_mcp_servers can unregister
                        # exactly those — and take the lease (creator = first
                        # holder).
                        self._mcp_resource_added.add(mcp_config.server_id)
                        _acquire_mcp_server_lease(self, mcp_config.server_id)
                        self._mcp_leased_ids.add(mcp_config.server_id)
                        _MCP_RAIL_CREATED.add(mcp_config.server_id)
                    except Exception as exc:
                        logger.warning(
                            "[SkillUseRail] failed to register MCP server '%s': %s",
                            mcp_config.server_id,
                            exc,
                        )
                        registration_failed = True
                        self._mcp_underlying_names[mcp_config.server_id] = set()
                        continue
            try:
                tool_infos = (
                    await Runner.resource_mgr.get_mcp_tool_infos(server_id=mcp_config.server_id) or []
                )
                self._mcp_underlying_names[mcp_config.server_id] = {
                    str(getattr(info, "name", "") or "")
                    for info in tool_infos
                } - {""}
                # Cache the schemas for the activation appendix: the model
                # reads them with the SKILL.md body instead of the static
                # tools array.
                self._mcp_tool_schemas[mcp_config.server_id] = {
                    str(getattr(info, "name", "") or ""): {
                        "description": str(getattr(info, "description", "") or ""),
                        "parameters": getattr(info, "parameters", None) or {},
                    }
                    for info in tool_infos
                    if str(getattr(info, "name", "") or "")
                }
            except Exception as exc:
                logger.warning(
                    "[SkillUseRail] failed to list tools of MCP server '%s': %s",
                    mcp_config.server_id,
                    exc,
                )
                # Fail closed for this invoke (empty underlying names keep the
                # allowlist and the disclosure matching empty), but leave
                # ``_mcp_registration_done`` unset so the next invoke retries
                # the listing — the server is registered and connected by now,
                # so a transient schema fetch must not disable its tools for
                # the rail's whole lifetime.
                self._mcp_underlying_names[mcp_config.server_id] = set()
                listing_failed = True

        if not registration_failed and not listing_failed:
            self._mcp_registration_done = True
        return self._sync_governance_allowlist()

    async def release_skill_mcp_servers(self) -> None:
        """Release the resource-layer MCP registrations this rail created.

        Only ``server_id`` values this rail itself brought up (tracked in
        ``_mcp_resource_added``) are removed; pre-existing registrations are
        shared and stay. A release scheduled by ``uninit`` that has not run
        yet is folded in (and cancelled), so the ids are released exactly
        once.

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

        Removal is lease-aware: the server is removed only when no other rail
        still holds a lease on it, so a creator releasing while reusers run
        leaves the registration in place (the last holder's release performs
        the removal).
        """
        pending_ids = self._cancel_pending_mcp_release()
        server_ids = sorted(set(self._mcp_leased_ids) | set(self._mcp_resource_added) | pending_ids)
        self._mcp_leased_ids.clear()
        self._mcp_resource_added.clear()
        if not server_ids:
            return
        await self._release_mcp_server_ids(server_ids)

    def _cancel_pending_mcp_release(self) -> Set[str]:
        """Cancel a not-yet-run uninit-scheduled release; return its ids.

        The rail re-initializing before the scheduled release runs means its
        servers stay alive, so the pending task is cancelled and the ids
        remain this rail's own.
        """
        task = self._mcp_release_task
        self._mcp_release_task = None
        pending_ids = set(self._scheduled_release_ids)
        self._scheduled_release_ids = set()
        if task is not None and not task.done():
            task.cancel()
            return pending_ids
        # The task already ran (or was never scheduled): the ids were
        # released; nothing to fold back.
        return set()

    async def _release_mcp_server_ids(self, server_ids: Sequence[str]) -> None:
        """Remove the given resource-layer MCP registrations by exact id.

        Lease-aware: a server is only removed once no other rail still holds
        a lease on it (the reuser rails took leases at ensure). Serialized
        under the per-server lock so a concurrent ensure cannot claim the
        freed registration in the window between the lease drop and the
        removal.
        """
        if not server_ids:
            return
        from openjiuwen.core.runner import Runner

        for server_id in server_ids:
            async with _mcp_server_lock(server_id):
                if not _release_mcp_server_lease(self, server_id):
                    logger.debug(
                        "[SkillUseRail] MCP server '%s' still leased by another rail; "
                        "deferring the resource-layer removal to the last holder",
                        server_id,
                    )
                    continue
                if server_id not in _MCP_RAIL_CREATED:
                    # External (config.mcps / another agent) registration the
                    # rail merely reused: the lease is dropped, but what this
                    # rail did not create, it must not remove.
                    logger.debug(
                        "[SkillUseRail] MCP server '%s' was not created by a rail "
                        "(external registration); lease dropped, removal skipped",
                        server_id,
                    )
                    continue
                _MCP_RAIL_CREATED.discard(server_id)
                try:
                    result = await Runner.resource_mgr.remove_mcp_server(
                        server_id, skip_if_tag_not_exists=True, ignore_exception=True
                    )
                    results = result if isinstance(result, list) else [result]
                    for item in results:
                        if callable(getattr(item, "is_err", None)) and item.is_err():
                            logger.warning(
                                "[SkillUseRail] failed to release MCP server '%s': %s",
                                server_id,
                                item.msg(),
                            )
                except Exception as exc:
                    logger.warning(
                        "[SkillUseRail] failed to release MCP server '%s': %s",
                        server_id,
                        exc,
                    )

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

    def _find_skill_for_disclosure(self, skill_name: str, session: Any) -> Optional[Skill]:
        """Locate the activated skill's metadata, live view first.

        The live view (``self.skills``, then the scan cache) is the same
        source ``_sync_governance_allowlist`` reads, so include_tools-driven
        disclosure and the allowlist cannot diverge when a SKILL.md is edited
        mid-session. The session baseline is a start-of-session snapshot and
        serves only as a last resort (a skill that is no longer on disk —
        whose tools the live allowlist has stopped admitting anyway).
        """
        for skill in self.skills:
            if skill.name == skill_name:
                return skill
        for skill in self._skill_cache.values():
            if skill.name == skill_name:
                return skill
        try:
            for skill in self.get_skills_for_session(session):
                if skill.name == skill_name:
                    return skill
        except Exception:
            logger.debug("[SkillUseRail] session skill lookup failed", exc_info=True)
        return None

    async def _disclose_skill_tools_on_activation(
        self, ctx: AgentCallbackContext, inputs: Any
    ) -> None:
        """Disclose the activated skill's ``include_tools`` for this session."""
        if not self._skill_tool_governance_enabled():
            return
        # Success follows the framework's own convention (``_tool_call_succeeded``):
        # ``tool_result.success`` is authoritative when present, with a
        # fallback to the tool message content when the result object is
        # missing — strictly requiring ``success is True`` would leave a
        # successful read undisclosed on paths that fill only ``tool_msg``.
        if not _tool_call_succeeded(
            getattr(inputs, "tool_msg", None), getattr(inputs, "tool_result", None)
        ):
            return
        tool_args = self._parse_tool_args(inputs)
        if tool_args is None:
            return
        # Only the root SKILL.md read itself discloses; reading a helper file
        # inside the skill directory does not. The path is normalized with
        # the framework's own root-file determination so that e.g.
        # ``./SKILL.md`` or a backslash path is judged exactly like
        # ``is_root_skill_load`` judges it.
        if normalize_relative_file_path(tool_args.get("relative_file_path")) != ROOT_SKILL_FILE:
            return
        skill_name = str(tool_args.get("skill_name", "") or "").strip()
        if not skill_name:
            return

        session = getattr(ctx, "session", None)
        context = getattr(ctx, "context", None)
        skill = self._find_skill_for_disclosure(skill_name, session)
        include_names = list(getattr(skill, "include_tools", None) or []) if skill is not None else []
        if not include_names:
            return

        names = await self._resolve_disclosure_names(include_names, session)
        if not names:
            return
        disclosed = self._load_disclosed_map(session, context)
        merged = sorted(set(disclosed.get(skill_name, [])) | set(names))
        disclosed[skill_name] = merged
        self._save_disclosed_map(session, disclosed, context)
        logger.info(
            "[SkillUseRail] skill '%s' disclosed tools for this session: %s",
            skill_name,
            merged,
        )
        # Relay mode: the gated tools never enter the static tools array, so
        # their schemas travel with the skill activation result instead —
        # the model reads them together with the SKILL.md body and invokes
        # the tools through ``tool_call``.
        self._append_relayed_schemas(inputs, merged)

    def _append_relayed_schemas(self, inputs: Any, disclosed_names: Sequence[str]) -> None:
        """Append the disclosed tools' schemas to the skill_tool result.

        AFTER_TOOL_CALL rewrites of ``tool_msg`` / ``tool_result`` are a
        supported channel, so the appendix reaches the model as part of the
        skill activation's normal tool message.
        """
        try:
            appendix = self._build_relayed_schema_appendix(disclosed_names)
            if not appendix:
                return
            tool_msg = getattr(inputs, "tool_msg", None)
            content = getattr(tool_msg, "content", None)
            if isinstance(content, str) and content:
                tool_msg.content = f"{content}\n\n{appendix}"
            tool_result = getattr(inputs, "tool_result", None)
            data = getattr(tool_result, "data", None)
            if isinstance(data, dict) and isinstance(data.get("content"), str):
                data["content"] = f"{data['content']}\n\n{appendix}"
        except Exception:
            # Appendix is an enrichment, never a failure of the activation.
            logger.debug("[SkillUseRail] appending relayed schemas failed", exc_info=True)

    def _build_relayed_schema_appendix(self, disclosed_names: Sequence[str]) -> str:
        """Render the authorized tools' schemas for the model."""
        if not disclosed_names:
            return ""
        blocks: List[str] = []
        for model_name in disclosed_names:
            schema = self._governed_tool_schema(model_name)
            if schema is None:
                continue
            parameters = schema.get("parameters") or {}
            try:
                parameters_json = json.dumps(parameters, ensure_ascii=False)
            except (TypeError, ValueError):
                parameters_json = str(parameters)
            blocks.append(
                f"### {model_name}\n{schema.get('description', '')}\n"
                f"parameters: {parameters_json}"
            )
        if not blocks:
            return ""
        return (
            "## Authorized tools (call via tool_call with {\"name\": ..., \"args\": {...}})\n"
            + "\n\n".join(blocks)
        )

    def _governed_tool_schema(self, model_name: str) -> Optional[Dict[str, Any]]:
        """Schema of a governed model-facing name, or None if unavailable."""
        if model_name in self._skill_tool_instance_names:
            for instance in self._skill_tool_instances:
                card = getattr(instance, "card", None)
                if str(getattr(card, "name", "") or "") == model_name:
                    return {
                        "description": str(getattr(card, "description", "") or ""),
                        "parameters": getattr(card, "input_params", None) or {},
                    }
            return None
        for mcp_config in self._mcp_servers:
            prefix = mcp_model_tool_prefix(mcp_config.server_name)
            if model_name.startswith(prefix):
                underlying = model_name[len(prefix):]
                schema = self._mcp_tool_schemas.get(mcp_config.server_id, {}).get(underlying)
                if schema is not None:
                    return schema
        return None

    async def _resolve_disclosure_names(
        self, include_names: Sequence[str], session: Any
    ) -> List[str]:
        """Map ``include_tools`` entries to model-facing tool names.

        With a ``skill_tools`` resolver each name is resolved through it (sync
        or async); the resolver is the candidate-pool cap — a name it answers
        with nothing stays undisclosed. With list-form ``skill_tools``:
        include entries matching an instance tool's registered name are
        disclosed under that name (the deepagents ``tools=[BaseTool, ...]``
        counterpart), and remaining names are matched against the owned MCP
        servers' underlying tool names, disclosed under their
        ``mcp_<server_name>_<tool>`` model-facing names.
        """
        if self._skill_tool_resolver is not None:
            resolved_names: List[str] = []
            for tool_name in include_names:
                try:
                    resolved = self._skill_tool_resolver(tool_name, session)
                    if inspect.isawaitable(resolved):
                        resolved = await resolved
                except Exception as exc:
                    # A failed resolution stays undisclosed (fail-closed).
                    logger.warning(
                        "[SkillUseRail] skill tool resolver failed for '%s': %s",
                        tool_name,
                        exc,
                    )
                    continue
                for name in self._normalize_resolver_tool_names(
                    _extract_ability_names(resolved)
                ):
                    # Contract check: the resolver may only return candidates
                    # this rail governs (owned MCP tools / instance-form skill
                    # tools). Anything else — an agent-level tool, another
                    # rail's server — is unconditionally visible by design and
                    # is dropped with a warning, so the disclosure map never
                    # records a name the per-call filter cannot gate (which
                    # would silently bypass the skill-gated disclosure).
                    if self._is_governable_skill_tool_name(name):
                        resolved_names.append(name)
                    else:
                        logger.warning(
                            "[SkillUseRail] skill tool resolver returned '%s' for '%s', "
                            "which is not an owned MCP tool or an instance-form skill "
                            "tool; dropping it (pass such tools as skill_tools "
                            "instances to gate them)",
                            name,
                            tool_name,
                        )
            return resolved_names

        names: List[str] = [
            tool_name
            for tool_name in include_names
            if tool_name in self._skill_tool_instance_names
        ]
        for tool_name in include_names:
            for mcp_config in self._mcp_servers:
                if tool_name in self._mcp_underlying_names.get(mcp_config.server_id, set()):
                    names.append(mcp_model_tool_name(mcp_config.server_name, tool_name))
        return names

    def _normalize_resolver_tool_names(self, names: List[str]) -> List[str]:
        """Map resolver-returned names onto the model-facing tool names.

        A resolver may answer with the MCP tool *instances* it picked from a
        pool (the deepagents resolver contract); those carry the underlying,
        unprefixed ``card.name``. Disclosure is compared against the
        model-facing ``mcp_<server_name>_<tool>`` names in the per-call
        filter, so an owned server's underlying name is prefixed here.
        Already-prefixed names and non-MCP (instance) names pass through.
        """
        prefixes = tuple(
            mcp_model_tool_prefix(mcp_config.server_name) for mcp_config in self._mcp_servers
        )
        normalized: List[str] = []
        for name in names:
            if prefixes and name.startswith(prefixes):
                normalized.append(name)
                continue
            for mcp_config in self._mcp_servers:
                if name in self._mcp_underlying_names.get(mcp_config.server_id, set()):
                    normalized.append(mcp_model_tool_name(mcp_config.server_name, name))
                    break
            else:
                normalized.append(name)
        return normalized

    async def get_skill_mcp_tools(self, session: Any = None) -> List[Any]:
        """Return the tool instances of this rail's owned MCP servers.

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
        if not self._mcp_servers:
            return []
        from openjiuwen.core.runner import Runner

        tools: List[Any] = []
        for mcp_config in self._mcp_servers:
            try:
                found = await Runner.resource_mgr.get_mcp_tool(
                    None, mcp_config.server_id, session=session
                )
            except Exception as exc:
                logger.warning(
                    "[SkillUseRail] failed to fetch tools of MCP server '%s': %s",
                    mcp_config.server_id,
                    exc,
                )
                continue
            if isinstance(found, list):
                tools.extend(t for t in found if t is not None)
            elif found is not None:
                tools.append(found)
        return tools

    def _revoke_disclosed_skill_tools(
        self, session: Any, skill_name: Optional[str] = None, context: Any = None
    ) -> None:
        """Drop the completed skill's disclosed tools (skill_complete).

        Args:
            session: Session whose disclosure map to update.
            skill_name: The completed skill, taken from the skill_complete
                call's ``skill_name`` argument when available; falls back to
                the current attribution (``current_skill_name``).
            context: The invoke's ModelContext — keys the sessionless slot.
        """
        if not skill_name:
            skill_name = get_current_skill_name(session)
        if not skill_name:
            return
        disclosed = self._load_disclosed_map(session, context)
        if skill_name in disclosed:
            removed = disclosed.pop(skill_name)
            self._save_disclosed_map(session, disclosed, context)
            logger.info(
                "[SkillUseRail] skill '%s' complete; revoked disclosed tools: %s",
                skill_name,
                removed,
            )

    def _sessionless_disclosed_slot(self, context: Any) -> Optional[Dict[str, List[str]]]:
        """The sessionless disclosed-tools store for one invocation.

        ``context`` is the callback context's ModelContext — the one object
        shared by every model call and tool call of a single invoke. When it
        is available the disclosure map is keyed by ``id(context)`` **with a
        strong reference to the context kept alongside**, so a live entry
        can never be hit by id reuse (the referenced object owns its id
        while the entry exists). Slots whose invoke skipped both boundary
        hooks (aborted invoke) linger until the rail is dropped — a bounded
        leak. ``None`` (no context reachable) falls back to the legacy
        instance-level table, which is serial-invokes-only.
        """
        if context is None:
            return None
        key = id(context)
        entry = self._disclosed_by_context.get(key)
        if entry is None or entry[0] is not context:
            # No entry, or a stale one left behind after a (theoretical)
            # id-reuse race: (re)bind to the live context.
            slot: Dict[str, List[str]] = {}
            self._disclosed_by_context[key] = (context, slot)
            return slot
        return entry[1]

    def _drop_sessionless_disclosed_slot(self, context: Any) -> None:
        """Drop this invocation's sessionless disclosure slot (boundary)."""
        if context is not None:
            self._disclosed_by_context.pop(id(context), None)

    def _load_disclosed_map(self, session: Any, context: Any = None) -> Dict[str, List[str]]:
        """Read ``{skill_name: [model-facing tool names]}`` for this session.

        A session that provides ``get_state`` is authoritative: an absent or
        unparsable value means nothing has been disclosed *for that session*,
        and the in-process fallback is deliberately not consulted —
        otherwise a fresh session on the same rail would inherit the tools an
        earlier session disclosed (a cross-session visibility leak). The
        fallback serves only sessionless runs (``session is None`` or no
        ``get_state``): keyed by the invoke's ModelContext when available
        (isolating concurrent invokes), else the legacy instance-level table
        — and either way invoke-scoped, so one invoke's model calls share a
        disclosure while the next sessionless invoke starts clean.
        """
        if session is not None and callable(getattr(session, "get_state", None)):
            try:
                raw = session.get_state(_DISCLOSED_SKILL_TOOLS_KEY)
            except Exception:
                logger.debug("[SkillUseRail] read disclosed tools failed", exc_info=True)
                return {}
            if isinstance(raw, str):
                try:
                    raw = json.loads(raw)
                except (TypeError, ValueError):
                    raw = None
            if isinstance(raw, dict):
                return {
                    str(key): [str(v) for v in value if str(v).strip()]
                    for key, value in raw.items()
                    if isinstance(value, list)
                }
            return {}
        slot = self._sessionless_disclosed_slot(context)
        if slot is None:
            return {k: list(v) for k, v in self._disclosed_without_session.items()}
        return {k: list(v) for k, v in slot.items()}

    def _save_disclosed_map(self, session: Any, disclosed: Dict[str, List[str]], context: Any = None) -> None:
        """Persist the disclosed-tools map for this session.

        Mirrors the authority rule of :meth:`_load_disclosed_map`: a session
        that provides ``get_state`` owns its disclosure state, so the map is
        persisted through ``update_state`` and is **never** mirrored into the
        in-process fallback — otherwise a later sessionless run on the same
        rail would read the session's disclosures back (a cross-run
        visibility leak). The sessionless fallback is keyed by the invoke's
        ModelContext when available — concurrent sessionless invokes each
        get their own slot — and otherwise uses the instance-level table,
        which ``before_invoke`` / ``after_invoke`` clear so the next
        sessionless invoke starts clean.
        """
        if session is not None and callable(getattr(session, "get_state", None)):
            if callable(getattr(session, "update_state", None)):
                try:
                    session.update_state(
                        {_DISCLOSED_SKILL_TOOLS_KEY: json.dumps(disclosed, ensure_ascii=False, sort_keys=True)}
                    )
                except Exception:
                    logger.debug("[SkillUseRail] persist disclosed tools failed", exc_info=True)
            return
        slot = self._sessionless_disclosed_slot(context)
        if slot is None:
            self._disclosed_without_session = {k: list(v) for k, v in disclosed.items()}
        else:
            slot.clear()
            slot.update({k: list(v) for k, v in disclosed.items()})

    def _get_disclosed_tool_names(self, session: Any, context: Any = None) -> Set[str]:
        """Union of every skill's disclosed names, pruned to the current view.

        A disclosure records what an activation revealed *at that moment*.
        When a later refresh shrinks ``metadata.include_tools`` or removes
        the granting skill, the stale names must stop counting — otherwise a
        deleted skill's tools stay visible (most concretely for instance
        tools, which no allowlist covers) and a re-added name would become
        visible again without a fresh activation. Pruning at read time keeps
        the session map untouched while making the filter follow the
        "edit the include_tools line, next invoke takes effect" semantics.

        With a ``skill_tools`` resolver the pruning is skipped: the resolver
        owns the name mapping, and its disclosed names cannot be re-derived
        from the include_tools union — pruning would misjudge them stale.
        (A resolver configuration excludes instance tools, so the
        allowlist-less instance leak does not apply there, and MCP listing
        is still capped by the allowlist.)
        """
        disclosed: Set[str] = set()
        for names in self._load_disclosed_map(session, context).values():
            disclosed.update(names)
        if not disclosed:
            return set()
        if self._skill_tool_resolver is not None:
            return disclosed
        return disclosed & self._current_disclosable_names()

    def _current_disclosable_names(self) -> Set[str]:
        """Model-facing names the current include_tools union still admits.

        Instance-governed names and owned-server MCP names derived from the
        live skill view — the same source the allowlist sync reads, so the
        filter and the ability cap cannot diverge on what a disclosure may
        still reveal.
        """
        union: Set[str] = set()
        for skill in self.skills:
            union.update(skill.include_tools or [])
        names: Set[str] = set()
        for tool_name in union:
            if tool_name in self._skill_tool_instance_names:
                names.add(tool_name)
            for mcp_config in self._mcp_servers:
                if tool_name in self._mcp_underlying_names.get(mcp_config.server_id, set()):
                    names.add(mcp_model_tool_name(mcp_config.server_name, tool_name))
        return names

    def _filter_undisclosed_skill_tools(self, ctx: AgentCallbackContext) -> None:
        """Keep governed skill tools out of the static model-facing tools array.

        Relay mode: governed tools NEVER appear in the array — before or after
        disclosure — so the array content is constant across the conversation
        (prompt-cache friendly). The model receives their schemas with the
        skill activation result and invokes them through the ``tool_call``
        relay; per-session authorization is enforced by the relay and the
        direct-call interception, not by the array.

        Governed names are the model-facing tools of the owned MCP servers
        and the registered instance-form skill tools. MCP membership is
        decided exactly (``mcp_<server_name>_<tool>`` for a tool the owned
        server actually lists) so that a server whose name merely *extends*
        an owned server's name — e.g. an agent-level ``srv_extra`` next to an
        owned ``srv`` — is never caught by the prefix. A server whose tool
        names are *known to be empty* (listed, zero tools; or a failed
        listing) governs nothing. Only a server whose names were **never
        loaded** (no entry — task-loop paths that reach the model before
        ``before_invoke``) falls back to a conservative prefix match, which
        keeps gating fail-closed.
        """
        governed = self._governed_tool_names()
        if not governed.exact_names and not governed.unknown_prefixes and not governed.instance_names:
            return
        inputs = getattr(ctx, "inputs", None)
        tools = getattr(inputs, "tools", None)
        if not isinstance(tools, list) or not tools:
            return
        filtered = []
        for tool in tools:
            if self._is_governed_tool_name(str(getattr(tool, "name", "") or ""), governed):
                continue
            filtered.append(tool)
        if len(filtered) != len(tools):
            logger.debug(
                "[SkillUseRail] keeping %d governed skill tool(s) out of the model call",
                len(tools) - len(filtered),
            )
        inputs.tools = filtered

    @dataclass(frozen=True)
    class _GovernedNames:
        """The governed-name sets shared by the filter, interception and relay."""
        exact_names: frozenset
        unknown_prefixes: Tuple[str, ...]
        instance_names: frozenset

    def _governed_tool_names(self) -> "SkillUseRail._GovernedNames":
        """Compute the governed-name sets (exact MCP + instances + fallback)."""
        exact_mcp_names: Set[str] = set()
        unknown_prefixes: List[str] = []
        for mcp_config in self._mcp_servers:
            known = self._mcp_underlying_names.get(mcp_config.server_id)
            prefix = mcp_model_tool_prefix(mcp_config.server_name)
            if known is None:
                unknown_prefixes.append(prefix)
            else:
                exact_mcp_names.update(f"{prefix}{tool}" for tool in known)
        return SkillUseRail._GovernedNames(
            exact_names=frozenset(exact_mcp_names),
            unknown_prefixes=tuple(unknown_prefixes),
            instance_names=frozenset(self._skill_tool_instance_names),
        )

    def _is_governed_tool_name(self, name: str, governed: "SkillUseRail._GovernedNames") -> bool:
        """Whether a tool name is governed by this rail (relay-only access)."""
        return (
            name in governed.exact_names
            or (bool(governed.unknown_prefixes) and name.startswith(governed.unknown_prefixes))
            or (bool(governed.instance_names) and name in governed.instance_names)
        )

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
        # ensure widened the allowlist (e.g. a retry that recovered from a
        # transient listing failure) — the cards must then be materialized
        # regardless of the prompt-sync path below.
        ensure_widened = await self._ensure_skill_mcp_servers(ctx)

        # Per-call visibility filter next: it must run even when the prompt
        # builder is unavailable.
        self._filter_undisclosed_skill_tools(ctx)

        if ensure_widened:
            await self._materialize_governance_mcp_cards()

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
        # Off-load the signature walk: with the default TTL of 0 this runs
        # before every model call, and a slow or mounted skill library would
        # otherwise block the event loop (and every concurrent session on
        # it) for each call.
        current_signature = await asyncio.to_thread(self._build_skills_snapshot_signature)
        if self._has_current_skill_view() and current_signature == self._skills_snapshot_signature:
            return True

        if not await self._run_refresh_prompt(ctx):
            return False
        if not self._visibility_conflict:
            self._last_full_refresh_ts = time.monotonic()
        return True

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

        lines = [] if compact else ["Skill 环境状态更新。请根据当前任务需要，按需调用相关 Skill。"]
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

        Only used while the rail has no ``sys_operation`` (a standalone
        ``load_skills_from_dir`` or an unmounted ``reload_skills``). Mirrors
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
        directly. Once a ``sys_operation`` is bound, every read goes through
        it, so a sandboxed or virtual filesystem stays authoritative.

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
        roots = cls._normalize_skill_dirs(skills_dir)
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
