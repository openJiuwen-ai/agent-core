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
  - team_workspace: shared team workspace root (mounted via .team/)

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

  Inter-agent isolation is achieved by ``init_cwd()``, which creates
  a *new* CwdState object and sets it via ``_cwd_state.set()``.
  This only affects the current context -- the parent agent keeps its
  old CwdState reference.
"""

import os
from contextvars import ContextVar
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any


@dataclass
class CwdState:
    """Mutable CWD state container.

    Shared by reference within one agent's tool calls (asyncio.gather
    copies the reference, not the object).  A new instance is created
    per agent via init_cwd() to provide inter-agent isolation.
    """
    cwd: str | None = None
    original_cwd: str | None = None
    project_root: str | None = None
    workspace: str | None = None
    team_workspace: str | None = None
    # 远端工作区（模型 B）：cwd/workspace 指向沙箱机器上的路径（如 /workspace），
    # 宿主机上不存在。本地执行类工具（宿主 Popen）据此拒绝"拿沙箱路径在宿主机
    # 执行"——Linux 宿主上若恰有同名目录会静默写穿宿主文件系统。该标记随
    # CwdState 的既有隔离机制（init_cwd 每次创建新实例）走，不引入新全局态。
    remote: bool = False


_cwd_state: ContextVar[CwdState | None] = ContextVar("cwd_state", default=None)


def _resolve(path: str) -> str:
    # 远端工作区（E2B/WSL 载体）：沙箱机器是 Linux，POSIX 绝对路径（如 /workspace）
    # 不能被 Windows 的 Path.resolve() 加盘符（/workspace -> D:\workspace）。
    # 这类路径原样保留，交由载体（Linux）侧解析；UNC（//）仍走本地 resolve。
    # 注意短路条件限定 Windows 宿主：Linux/macOS 宿主上本地路径同样以 / 开头，
    # 必须继续走 Path.resolve() 做规范化（折叠 .././ 与尾斜杠），否则 cwd 状态
    # 会持有非规范路径，破坏 _same_path / is_relative_to 等比较语义。
    s = str(path or "")
    if os.name == "nt" and s.startswith("/") and not s.startswith("//"):
        return s
    return str(Path(path).resolve())


def _state() -> CwdState:
    """Get or create the CwdState for the current context."""
    s = _cwd_state.get()
    if s is None:
        s = CwdState()
        _cwd_state.set(s)
    return s


def snapshot_execution_cwd() -> None:
    """Give a managed tool task its own copy before a later turn can change cwd."""
    _cwd_state.set(replace(_state()))


# ---- Layer 3: CWD (high-frequency updates) ---------------------------------

def get_cwd() -> str:
    """Single read entry point for current working directory.

    All tools and operations MUST use this instead of os.getcwd()
    or reading work_dir from config.
    """
    s = _state()
    return s.cwd or s.original_cwd or os.getcwd()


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


def get_cwd_remote() -> bool:
    """当前 agent 上下文的 cwd 是否指向远端沙箱工作区（模型 B）。

    只读入口：不惰性创建 CwdState（无绑定时返回 False = 宿主语义）。
    本地执行类工具用它拒绝在宿主机上执行"沙箱路径的命令"。
    """
    s = _cwd_state.get()
    return bool(s is not None and s.remote)


# ---- Team workspace: shared across team members ---------------------------

def get_team_workspace() -> str | None:
    """Get the team shared workspace root for the current agent context.

    Returns the path owned by ``TeamWorkspaceManager`` and mounted into agent
    workspaces as ``.team``. Returns ``None`` when the agent is not part of a
    team or the team has no shared workspace.
    """
    return _state().team_workspace


def set_team_workspace(path: str) -> None:
    """Set the team shared workspace root.  Called when joining a team."""
    _state().team_workspace = _resolve(path)


# ---- Agent history root: cross-project, per-host artifact root ------------

def get_agent_history_root(operation: Any = None) -> str:
    """Root directory for cross-session agent artifacts (e.g. ``.agent_history/``).

    A host can select a cross-project root through ``JIUWENSWARM_DATA_DIR``,
    ``JIUWENCLAW_DATA_DIR``, or ``JIUWENSWARM_HOME``. Without those host
    settings, preserve the SDK's workspace (or CWD) based history location.
    A workspace outside the host root also stays isolated in that workspace.
    Restricted operations always use a root within their sandbox boundary.
    """
    data_dir = (os.getenv("JIUWENSWARM_DATA_DIR") or os.getenv("JIUWENCLAW_DATA_DIR") or "").strip()
    home = os.getenv("JIUWENSWARM_HOME")
    workspace = get_workspace()
    if data_dir or home:
        try:
            root = (Path(data_dir) if data_dir else Path(home) / ".jiuwenswarm").expanduser().resolve()
        except RuntimeError:
            root = Path(workspace or get_cwd()).resolve()
        if workspace:
            workspace_path = Path(workspace).resolve()
            if not workspace_path.is_relative_to(root):
                root = workspace_path
    else:
        root = Path(workspace or get_cwd()).resolve()

    config = getattr(operation, "_run_config", None)
    mode = getattr(operation, "mode", None)
    sandboxed = getattr(mode, "value", mode) == "sandbox"
    if getattr(config, "restrict_to_sandbox", False) is not True and not sandboxed:
        return str(root)

    configured = getattr(config, "sandbox_root", None)
    roots = configured or [get_workspace(), get_project_root(), get_cwd()]
    allowed = [Path(path).expanduser().resolve() for path in roots if isinstance(path, str) and path]
    if any(root == path or root.is_relative_to(path) for path in allowed):
        return str(root)

    # Keep a restricted agent's history inside the same boundary as its fs tool.
    for candidate in (get_workspace(), get_project_root(), get_cwd()):
        if candidate:
            path = Path(candidate).resolve()
            if any(path == allowed_root or path.is_relative_to(allowed_root) for allowed_root in allowed):
                return str(path)
    return str(allowed[0]) if allowed else str(root)


# ---- Bulk initialization ---------------------------------------------------

def init_cwd(
    cwd: str,
    project_root: str | None = None,
    *,
    workspace: str | None = None,
    team_workspace: str | None = None,
    remote: bool = False,
) -> None:
    """Initialize all CWD layers with a NEW CwdState instance.

    Called once per agent startup, inside the asyncio Task context
    (typically in DeepAgent._ensure_initialized).  Creates a fresh
    CwdState object -- this provides inter-agent isolation because
    ``_cwd_state.set()`` only affects the current context, while
    the parent agent keeps its old reference.

    Args:
        cwd: Initial working directory (becomes cwd + original_cwd).
        project_root: Project identity root.  Defaults to cwd.
        workspace: Agent workspace root.  Optional -- leave unset for
            agents without a workspace directory.
        team_workspace: Team shared workspace root.  Optional -- only
            set when the agent belongs to a team with a shared workspace.
        remote: cwd 指向远端沙箱机器上的路径（模型 B）。置 True 后本地执行
            类工具（宿主 Popen）会拒绝以该 cwd 运行（见 get_cwd_remote）。
    """
    resolved = _resolve(cwd)
    state = CwdState(
        cwd=resolved,
        original_cwd=resolved,
        project_root=_resolve(project_root) if project_root else resolved,
        workspace=_resolve(workspace) if workspace else None,
        team_workspace=_resolve(team_workspace) if team_workspace else None,
        remote=remote,
    )
    _cwd_state.set(state)
