# coding: utf-8

"""Per-agent CWD state management via contextvars.

Each asyncio Task (agent / team member / subagent) gets isolated
CWD state through Python's native ContextVar + Task inheritance.
All tools and operations read CWD exclusively through get_cwd().

Three-layer CWD model inspired by Claude Code:

  Layer 1 -- project_root: project identity anchor (set once)
  Layer 2 -- original_cwd: session start point (worktree lifecycle)
  Layer 3 -- cwd: current working directory (updated after shell cmds)

Reading priority: cwd -> original_cwd -> os.getcwd()

Auxiliary workspace locations (not part of the cwd fallback chain):

  - workspace: agent workspace root (DeepAgent per-agent artifact dir)
  - team_workspace: shared team workspace root (optionally symlinked into
    agent workspaces as .team/{team_id}/ for navigation)

Both are optional and return ``None`` when unset -- they record
related paths used by tools, not where shell commands run.

Implementation note -- mutable container pattern:

  The ContextVar holds a reference to a mutable ``CwdState`` object,
  NOT three separate ContextVar[str] values.  This is critical because
  ``asyncio.gather`` creates child Tasks that copy ContextVar bindings
  (copying the *reference*, not the object).  Tool calls executed via
  gather share the same CwdState instance, so mutations in one tool
  (e.g. enter_worktree calling set_cwd) are visible to subsequent
  tools in the same agent.

  Hosts can seed the current context with ``init_cwd()``. DeepAgent uses
  ``AgentCwdBinding`` to start independent turns with a fresh copy of its
  initial directories. Child tasks inherit the active turn's state.
"""

import os
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Self


@dataclass
class CwdState:
    """Mutable CWD state container.

    Child tasks inherit this object by reference so tool calls within a
    turn can observe changes to its working directory.
    """
    cwd: str | None = None
    original_cwd: str | None = None
    project_root: str | None = None
    workspace: str | None = None
    team_workspace: str | None = None

    @classmethod
    def from_paths(
        cls,
        cwd: str | Path,
        project_root: str | Path | None,
        workspace: str | Path | None,
        team_workspace: str | Path | None = None,
    ) -> Self:
        """Build initial state from resolved directory paths."""
        resolved = _resolve(cwd)
        return cls(
            cwd=resolved,
            original_cwd=resolved,
            project_root=_resolve(project_root) if project_root else resolved,
            workspace=_resolve(workspace) if workspace else None,
            team_workspace=_resolve(team_workspace) if team_workspace else None,
        )


@dataclass(eq=False)
class _CwdOwner:
    """Identity of a configuration, including whether it has been replaced."""

    active: bool = True


@dataclass
class _BoundCwdState(CwdState):
    """A complete binding. A host override has no agent configuration owner."""

    owner: _CwdOwner | None = field(default=None, repr=False, compare=False)


_cwd_state: ContextVar[CwdState | None] = ContextVar("cwd_state", default=None)


def _resolve(path: str | Path) -> str:
    return str(Path(path).resolve())


def _state() -> CwdState:
    """Get or create the CwdState for the current context."""
    s = _cwd_state.get()
    if s is None:
        s = CwdState()
        _cwd_state.set(s)
    return s


class AgentCwdBinding:
    """Resolved initial directories for one agent configuration."""

    def __init__(self, cwd: str | Path, project_root: str | Path, workspace: str | Path) -> None:
        self._initial = _BoundCwdState.from_paths(cwd, project_root, workspace)
        self._owner = _CwdOwner()
        self._initial.owner = self._owner
        self._initialization_complete = False

    def invalidate(self) -> None:
        """Discard the configuration's claim on any previously entered worktree."""
        self._owner.active = False

    def owns(self, state: _BoundCwdState) -> bool:
        """Return whether this configuration created the bound state."""
        return state.owner is self._owner

    def adopt_host_state(self, state: _BoundCwdState) -> _BoundCwdState:
        """Use the host's full override for this turn, including absent optional roots."""
        return replace(state, owner=self._owner)

    def bind(
        self, *, reused: bool, inherited_root: str | None, active_worktree: Callable[[], str | None],
    ) -> None:
        """Give independent tasks their own mutable state; children inherit it."""
        if reused:
            self._initialization_complete = True
        initial = self._initial
        current = _cwd_state.get()
        if inherited_root:
            artifact_root = _resolve(inherited_root)
            state = replace(initial, cwd=artifact_root, original_cwd=artifact_root, project_root=artifact_root)
        elif not self._initialization_complete or current is None:
            state = replace(initial)
        elif isinstance(current, _BoundCwdState):
            if current.owner is None or self.owns(current):
                return
            state = self._from_other_agent(current, active_worktree)
        else:
            # Individual set_* calls can seed just one layer of an otherwise fresh context.
            state = replace(
                initial,
                cwd=current.cwd or initial.cwd,
                original_cwd=current.original_cwd or initial.original_cwd,
                project_root=current.project_root or initial.project_root,
                workspace=current.workspace or initial.workspace,
                team_workspace=current.team_workspace or initial.team_workspace,
            )
        _cwd_state.set(state)

    def _from_other_agent(
        self, current: _BoundCwdState, active_worktree: Callable[[], str | None],
    ) -> _BoundCwdState:
        initial = self._initial
        state = replace(initial)
        if current.owner is None or not current.owner.active or current.project_root != initial.project_root:
            return state
        worktree = active_worktree()
        if not worktree:
            return state
        if not initial.cwd or not current.cwd or not current.original_cwd:
            return state
        root = Path(worktree).resolve()
        # Keep the destination's private directories and its configured execution scope.
        if (
            Path(current.original_cwd) == root
            and root.is_relative_to(initial.cwd)
            and Path(current.cwd).is_relative_to(root)
        ):
            state.cwd = current.cwd
            state.original_cwd = str(root)
        return state

    def capture_initialized_state(self) -> None:
        """Retain the directories from the first startup, including the team workspace."""
        if self._initialization_complete:
            return
        current = _cwd_state.get()
        if isinstance(current, _BoundCwdState) and self.owns(current):
            self._initial = replace(current)
        self._initialization_complete = True


class _NestedAgentCwdScope(AbstractContextManager[None]):
    """Swap the callee's binding in only while its coroutine is executing."""

    def __init__(self, caller: CwdState, *, has_agent_caller: bool = False) -> None:
        self._state: CwdState | None = caller
        self.has_agent_caller = has_agent_caller

    def __enter__(self) -> None:
        self._token = _cwd_state.set(self._state)

    def __exit__(self, *exc_info: object) -> None:
        self._state = _cwd_state.get()
        _cwd_state.reset(self._token)


def nested_agent_cwd_scope(binding: AgentCwdBinding | None) -> _NestedAgentCwdScope | None:
    """Preserve the caller's directory binding across a call or a stream segment."""
    current = _cwd_state.get()
    if current is None:
        return None
    if isinstance(current, _BoundCwdState) and current.owner is not None:
        if binding is not None and binding.owns(current):
            return None
        return _NestedAgentCwdScope(replace(current), has_agent_caller=True)
    if isinstance(current, _BoundCwdState) and binding is not None:
        return _NestedAgentCwdScope(binding.adopt_host_state(current))
    # Accessors can create an empty holder before the first turn.
    if current == CwdState():
        return None
    return _NestedAgentCwdScope(replace(current))


# ---- Layer 3: CWD (high-frequency updates) ---------------------------------

def get_cwd() -> str:
    """Single read entry point for current working directory.

    All tools and operations MUST use this instead of os.getcwd()
    or reading work_dir from config.
    """
    s = _state()
    return s.cwd or s.original_cwd or os.getcwd()


def get_initialized_cwd() -> str | None:
    """Return the agent's cwd without falling back to the process cwd."""
    state = _cwd_state.get()
    if state is None or state.original_cwd is None:
        return None
    return state.cwd or state.original_cwd


def set_cwd(cwd: str) -> None:
    """Update CWD in current agent context.

    Typically called after shell command execution when the shell's
    working directory changed (e.g. ``cd`` command), or on worktree
    enter.  Visible to all subsequent tool calls in the same agent.
    """
    _state().cwd = _resolve(cwd)


# ---- Layer 2: Original CWD (worktree lifecycle) ----------------------------

def get_original_cwd() -> str:
    """Session start point.  Used as restore target on worktree exit."""
    s = _state()
    return s.original_cwd or os.getcwd()


def set_original_cwd(cwd: str) -> None:
    """Update session start point.  Called on worktree enter/exit."""
    _state().original_cwd = _resolve(cwd)


# ---- Layer 1: Project Root (set once) --------------------------------------

def get_project_root() -> str:
    """Project identity anchor.  Used for skill discovery, session
    history paths, etc.  Never changes mid-session (except --worktree
    startup).
    """
    s = _state()
    return s.project_root or get_original_cwd()


def set_project_root(root: str) -> None:
    """Set project root.  Should be called once at agent startup."""
    _state().project_root = _resolve(root)


# ---- Workspace: per-agent artifact root ------------------------------------

def get_workspace() -> str | None:
    """Get the agent workspace root for the current agent context.

    Returns the DeepAgent per-agent workspace directory (where
    ``.workspace``, memory files, and artifacts live).  Unlike
    ``get_cwd()``, this has no fallback -- returns ``None`` when
    the agent has no workspace configured.
    """
    return _state().workspace


def set_workspace(path: str) -> None:
    """Set the agent workspace root.  Typically called once at agent startup."""
    _state().workspace = _resolve(path)


# ---- Team workspace: shared across team members ---------------------------

def get_team_workspace() -> str | None:
    """Get the team shared workspace root for the current agent context.

    Returns the path owned by ``TeamWorkspaceManager`` and optionally
    symlinked into agent workspaces as ``.team/{team_id}/`` for
    navigation.  Returns ``None`` when the agent is not part of a
    team or the team has no shared workspace.
    """
    state = _cwd_state.get()
    return state.team_workspace if state is not None else None


def set_team_workspace(path: str) -> None:
    """Set the team shared workspace root.  Called when joining a team."""
    _state().team_workspace = _resolve(path)


# ---- Agent history root: cross-project, per-host artifact root ------------

def get_agent_history_root() -> str:
    """Root directory for cross-session agent artifacts (e.g. ``.agent_history/``).

    Unlike ``get_workspace()``/``get_cwd()``, this is anchored to the
    jiuwenswarm host's system working directory rather than the current
    project, so history is not scattered across every project checkout.
    Honors ``JIUWENSWARM_DATA_DIR`` / ``JIUWENSWARM_HOME`` -- the same
    env vars the jiuwenswarm host sets for multi-instance isolation
    (see jiuwenswarm.common.utils.get_user_workspace_dir) -- so agent-core
    stays decoupled from that package while still landing in the same root.
    """
    data_dir = os.getenv("JIUWENSWARM_DATA_DIR")
    if data_dir:
        return str(Path(data_dir).expanduser().resolve())
    home = os.getenv("JIUWENSWARM_HOME") or str(Path.home())
    return str((Path(home) / ".jiuwenswarm").expanduser().resolve())


# ---- Bulk initialization ---------------------------------------------------

def init_cwd(
    cwd: str,
    project_root: str | None = None,
    *,
    workspace: str | None = None,
    team_workspace: str | None = None,
) -> None:
    """Initialize all CWD layers with a NEW CwdState instance.

    Host code can call this in the current task to provide explicit
    runtime directories. The new binding is local to this context and
    is inherited by child tasks created afterward.

    Args:
        cwd: Initial working directory (becomes cwd + original_cwd).
        project_root: Project identity root.  Defaults to cwd.
        workspace: Agent workspace root.  Optional -- leave unset for
            agents without a workspace directory.
        team_workspace: Team shared workspace root.  Optional -- only
            set when the agent belongs to a team with a shared workspace.
    """
    _cwd_state.set(_BoundCwdState.from_paths(cwd, project_root, workspace, team_workspace))


@contextmanager
def scoped_cwd(
    cwd: str | Path,
    project_root: str | Path | None = None,
    *,
    workspace: str | Path | None = None,
    team_workspace: str | Path | None = None,
) -> Iterator[None]:
    """Temporarily bind directories and reinstate the caller's exact state on exit."""
    token = _cwd_state.set(_BoundCwdState.from_paths(cwd, project_root, workspace, team_workspace))
    try:
        yield
    finally:
        _cwd_state.reset(token)
