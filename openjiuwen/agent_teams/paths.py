# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Shared filesystem path helpers for agent teams.

Single source of truth for the on-disk layout used by team workspaces,
member workspaces, swarmflow run journals, and the default sqlite db.
Centralizing it here keeps creation (``team_agent.py``, ``blueprint.py``)
and cleanup (``TeamBackend.clean_team``) in sync: a future move of the
root only needs to update this module.
"""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Callable
from contextvars import ContextVar, Token
from pathlib import Path

_configured_openjiuwen_home: Path | None = None
_configured_global_skills_dir: Path | None = None
_organization_workspace_root: Callable[[str], Path | None] | None = None
_task_openjiuwen_home: ContextVar[Path | None] = ContextVar("task_openjiuwen_home", default=None)


def set_task_openjiuwen_home(path: str | Path) -> Token[Path | None]:
    """Bind a runtime home to this async task without changing the host default."""
    return _task_openjiuwen_home.set(Path(path))


def reset_task_openjiuwen_home(token: Token[Path | None]) -> None:
    """Restore the enclosing task's runtime home, including on cancellation."""
    _task_openjiuwen_home.reset(token)


# Per-workspace Skill visibility declaration file name. Skills live in exactly
# one physical library (``global_skills_dir()``); which team member may see
# which Skill is recorded in this file at the workspace root, not as a
# materialized per-member ``skills/`` view.
SKILL_VISIBILITY_FILENAME = "skills-visibility.json"


def configure_openjiuwen_home(path: str | Path) -> None:
    """Override the runtime home directory used by agent teams."""
    global _configured_openjiuwen_home
    _configured_openjiuwen_home = Path(path)


def reset_openjiuwen_home() -> None:
    """Clear the runtime home override and restore the default layout."""
    global _configured_openjiuwen_home
    _configured_openjiuwen_home = None


def get_openjiuwen_home() -> Path:
    """Return the root directory for openJiuWen local state.

    Resolution order: a task-local :func:`set_task_openjiuwen_home` binding,
    an explicit :func:`configure_openjiuwen_home` override
    (process-global, set by the host platform at startup), then the
    ``OPENJIUWEN_HOME`` environment variable (the only channel a spawned
    subprocess — e.g. a Codex MCP server — can inherit, since the in-memory
    override does not cross process boundaries), then the default
    ``~/.openjiuwen``.
    """
    task_home = _task_openjiuwen_home.get()
    if task_home is not None:
        return task_home
    if _configured_openjiuwen_home is not None:
        return _configured_openjiuwen_home
    env_home = os.environ.get("OPENJIUWEN_HOME")
    if env_home:
        return Path(env_home)
    return Path.home() / ".openjiuwen"


def get_agent_teams_home() -> Path:
    """Return the root directory for agent-team-owned state."""
    return get_openjiuwen_home() / ".agent_teams"


def configure_global_skills_dir(path: str | Path) -> None:
    """Point the single Skill library at a host-owned directory.

    Embedders that already own a Skill library (the jiuwenswarm platform keeps
    it under its own agent workspace) call this once at startup so every team
    and member resolves the same physical directory. The override lives in the
    process, exactly like :func:`configure_openjiuwen_home`.

    Args:
        path: Absolute path of the Skill library directory.
    """
    global _configured_global_skills_dir
    _configured_global_skills_dir = Path(path)


def reset_global_skills_dir() -> None:
    """Clear the Skill library override and restore the default layout."""
    global _configured_global_skills_dir
    _configured_global_skills_dir = None


def global_skills_dir() -> Path:
    """Return the one physical Skill library shared by every team member.

    There is no per-team or per-member Skill directory: visibility is a
    declaration file (see :func:`member_skill_visibility_path`), not a second
    copy on disk.

    Layout (standalone openJiuWen): ``{get_openjiuwen_home()}/workspace/skills``.

    Returns:
        Absolute path of the Skill library directory.
    """
    if _configured_global_skills_dir is not None:
        return _configured_global_skills_dir
    return get_openjiuwen_home() / "workspace" / "skills"


def __getattr__(name: str) -> Path:
    """Preserve backward-compatible module attributes for path constants."""
    if name == "OPENJIUWEN_HOME":
        return get_openjiuwen_home()
    if name == "AGENT_TEAMS_HOME":
        return get_agent_teams_home()
    if name == "GLOBAL_SKILLS_DIR":
        return global_skills_dir()
    raise AttributeError(name)


def team_home(team_name: str) -> Path:
    """Return the per-team root directory.

    Layout:
        ``{get_agent_teams_home()}/{team_name}/``
            team-workspace/         # default team shared workspace
            workspaces/             # stable_base member workspaces
              {member}_workspace/
            sessions/               # per-session state (swarmflow journals)
              {session_id}/workflows/{workflow_name}/journal.jsonl
            team.db                 # default sqlite db

    Args:
        team_name: Team identifier.

    Returns:
        Absolute path to the team-named parent directory.
    """
    return get_agent_teams_home() / team_name


def independent_member_workspace(member_name: str) -> Path:
    """Return the path of a standalone DeepAgent workspace.

    Predefined independent DeepAgents keep their workspace at
    ``{get_openjiuwen_home()}/{member_name}_workspace/`` so it survives
    joining and leaving teams.

    Args:
        member_name: Member identifier.

    Returns:
        Absolute path to the independent workspace directory.
    """
    return get_openjiuwen_home() / f"{member_name}_workspace"


def team_workspace_dir(team_name: str) -> Path:
    """Return the shared team workspace root.

    Layout: ``{team_home}/team-workspace/``

    Args:
        team_name: Team identifier.

    Returns:
        Absolute path to the shared team workspace directory.
    """
    return team_home(team_name) / "team-workspace"


def team_member_workspace_dir(team_name: str, member_name: str) -> Path:
    """Return the stable workspace root of one team member.

    Layout: ``{team_home}/workspaces/{member_name}_workspace/``

    Args:
        team_name: Team identifier.
        member_name: Member identifier.

    Returns:
        Absolute path to the member workspace directory.
    """
    return team_home(team_name) / "workspaces" / f"{member_name}_workspace"


def organization_home(organization_id: str) -> Path:
    """Return the persistent root for one organization."""
    return get_openjiuwen_home() / ".organizations" / safe_path_segment(organization_id)


def set_process_org_workspace_root_resolver(resolver: Callable[[str], Path | None] | None) -> None:
    """Select the shared filesystem root for a distributed organization session."""
    global _organization_workspace_root
    _organization_workspace_root = resolver


def organization_shared_workspace_root(session_id: str) -> Path | None:
    if _organization_workspace_root is None:
        return None
    return _organization_workspace_root(session_id)


def organization_workspace_dir(organization_id: str, session_id: str) -> Path:
    """Return the session-scoped shared workspace for an organization."""
    root = organization_shared_workspace_root(session_id)
    if root is not None:
        if str(root).startswith(("\\\\", "//")):
            raise ValueError("UNC paths are not supported for shared organization workspaces")
        if not session_id or not root.is_absolute() or not root.is_dir():
            raise ValueError("distributed organization requires an existing absolute workspace root and session ID")
        if not organization_id or safe_path_segment(organization_id) != organization_id:
            raise ValueError("invalid organization workspace ID")
        root = root.resolve()
        if str(root).startswith(("\\\\", "//")):
            raise ValueError("UNC paths are not supported for shared organization workspaces")
        session_key = hashlib.sha256(session_id.encode("utf-8")).hexdigest()
        directory = root / session_key / organization_id
        if directory.resolve() != directory:
            raise ValueError("shared organization workspace cannot be reached through a symlink")
        return directory
    return organization_home(organization_id) / "sessions" / _safe_segment(session_id) / "organization-workspace"


def member_skill_visibility_path(team_name: str, member_name: str) -> Path:
    """Return the Skill visibility declaration path of one team member.

    Layout:
        ``{team_home}/workspaces/{member_name}_workspace/skills-visibility.json``

    The file sits at the workspace root rather than inside a ``skills/``
    subdirectory: members own no Skill directory of their own, only a view onto
    :func:`global_skills_dir`.

    Args:
        team_name: Team identifier.
        member_name: Member identifier.

    Returns:
        Absolute path to the member's visibility declaration file.
    """
    return team_member_workspace_dir(team_name, member_name) / SKILL_VISIBILITY_FILENAME


def team_skill_visibility_path(team_name: str) -> Path:
    """Return the team-wide Skill visibility declaration path.

    Layout: ``{team_home}/team-workspace/skills-visibility.json``

    The team document is composed with each member's own document; see
    ``openjiuwen.agent_teams.skill.visibility.compose_skill_visibility``.

    Args:
        team_name: Team identifier.

    Returns:
        Absolute path to the team's visibility declaration file.
    """
    return team_workspace_dir(team_name) / SKILL_VISIBILITY_FILENAME


def team_memory_dir(team_name: str) -> Path:
    """Return the per-team shared memory directory.

    Layout: ``{AGENT_TEAMS_HOME}/{team_name}/team-memory/``
    """
    return team_workspace_dir(team_name) / "team-memory"


def _safe_segment(value: str, fallback: str = "_") -> str:
    """Sanitize an untrusted string into a single safe path segment.

    Replaces every character outside ``[A-Za-z0-9_.-]`` with ``_`` and
    strips leading/trailing separators so the result can never escape its
    parent directory (no ``/``, no ``..``). Used for path components that
    come from untrusted input (a script's ``META`` name, a session id).

    Args:
        value: Raw segment value.
        fallback: Returned when sanitizing yields an empty string.

    Returns:
        A filesystem-safe path segment.
    """
    normalized = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(value or "").strip())
    normalized = normalized.strip("._-")
    return normalized[:96] or fallback


def safe_path_segment(value: str, fallback: str = "_") -> str:
    """Return the canonical filesystem-safe form of an untrusted path segment."""
    return _safe_segment(value, fallback)


def team_sessions_dir(team_name: str) -> Path:
    """Return the directory holding all per-session state for a team.

    Layout: ``{team_home}/sessions/``
    """
    return team_home(team_name) / "sessions"


def team_session_dir(team_name: str, session_id: str) -> Path:
    """Return the per-session directory under a team.

    Layout: ``{team_home}/sessions/{session_id}/``

    Args:
        team_name: Team identifier.
        session_id: Session identifier (sanitized into one path segment).
    """
    return team_sessions_dir(team_name) / _safe_segment(session_id)


GROUP_PATH_HASH_LENGTH = 12
"""Hash characters kept in group conversation path names.

Full 64-character digests push the archive past the Windows MAX_PATH limit.
"""


def group_path_hash(value: str, length: int | None = GROUP_PATH_HASH_LENGTH) -> str:
    """Return the SHA-256 hex digest of ``value``, truncated to ``length`` when given."""
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
    return digest if length is None else digest[:length]


def _scope_segment(value: str, length: int | None) -> str:
    return _safe_segment(value) + "-" + group_path_hash(value, length)


def group_conversation_registry_dir(team_name: str) -> Path:
    """Return the default-home registry locating custom conversation workspaces."""
    if not team_name or team_name in (".", ".."):
        raise ValueError("Conversation team_name must be a single path component of at most 255 UTF-8 bytes")
    if "/" in team_name or "\\" in team_name or len(team_name.encode("utf-8")) > 255:
        raise ValueError("Conversation team_name must be a single path component of at most 255 UTF-8 bytes")
    root = get_agent_teams_home().resolve() / team_name / "conversation-workspaces"
    if root.resolve() != root:
        raise ValueError("Conversation registry must not follow directory symlinks")
    return root


def group_conversation_dirs(
    team_name: str,
    session_id: str,
    *,
    workspace_path: str | Path | None = None,
) -> tuple[Path, Path]:
    """Return the short-hash archive and the legacy full-hash archive, in that order.

    Archives written before hashes were shortened keep their location, so a
    session may own either layout. Cleanup must cover both.
    """
    group_conversation_registry_dir(team_name)
    root = Path(workspace_path).expanduser() if workspace_path is not None else team_workspace_dir(team_name)
    conversations = root.resolve() / "conversations"
    paths = tuple(
        conversations / _scope_segment(team_name, length) / _scope_segment(session_id, length)
        for length in (GROUP_PATH_HASH_LENGTH, None)
    )
    for path in paths:
        if path.resolve() != path:
            raise ValueError("Conversation history must remain inside its own workspace directory without symlinks")
    return paths


def group_conversation_dir(
    team_name: str,
    session_id: str,
    *,
    workspace_path: str | Path | None = None,
) -> Path:
    """Return a team/session-isolated public archive inside the shared workspace."""
    short, legacy = group_conversation_dirs(team_name, session_id, workspace_path=workspace_path)
    return legacy if legacy.is_dir() else short


def project_worktree_hash(project_dir: str) -> str:
    """Return the stable project hash segment for session-scoped worktrees.

    The path must already exist. Team-managed worktree isolation is anchored to
    an explicit project directory; callers should not silently substitute cwd or
    workspace when this value is missing.
    """
    resolved = os.path.realpath(project_dir)
    if not os.path.isdir(resolved):
        raise ValueError(f"project_dir does not exist: {project_dir}")
    return hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:12]


def team_session_worktrees_dir(
    team_name: str,
    session_id: str,
) -> Path:
    """Return the session-owned worktree root for a team.

    Layout:
        ``{team_home}/sessions/{session_id}/worktrees/``
    """
    return team_session_dir(team_name, session_id) / "worktrees"


def workflow_run_dir(team_name: str, session_id: str, workflow_name: str) -> Path:
    """Return the per-workflow directory under a team session.

    Layout: ``{team_home}/sessions/{session_id}/workflows/{workflow_name}/``

    Args:
        team_name: Team identifier.
        session_id: Session identifier (sanitized into one path segment).
        workflow_name: Workflow name from the script ``META`` (sanitized).
    """
    return team_session_dir(team_name, session_id) / "workflows" / _safe_segment(workflow_name)


def workflow_journal_path(team_name: str, session_id: str, workflow_name: str) -> Path:
    """Return the resume-journal file path for a swarmflow run.

    Layout:
        ``{team_home}/sessions/{session_id}/workflows/{workflow_name}/journal.jsonl``

    Args:
        team_name: Team identifier.
        session_id: Session identifier.
        workflow_name: Workflow name from the script ``META``.
    """
    return workflow_run_dir(team_name, session_id, workflow_name) / "journal.jsonl"


def workflow_run_journal_path(team_name: str, session_id: str, workflow_name: str, run_id: str | None) -> Path:
    """Return the per-run journal snapshot path for a swarmflow run.

    Layout:
        ``{team_home}/sessions/{session_id}/workflows/{workflow_name}/journal-{run_id}.jsonl``

    Each run owns its own journal file, so two concurrent runs of the same
    workflow never overwrite each other's snapshot (per-run_id isolation).
    ``run_id`` is sanitized like every other path segment; ``None`` falls back
    to the legacy shared ``journal.jsonl`` (offline / no-run callers).

    Args:
        team_name: Team identifier.
        session_id: Session identifier.
        workflow_name: Workflow name from the script ``META``.
        run_id: The workflow run id (``wf_{12hex}``), or ``None`` for the
            shared fallback.
    """
    if not run_id:
        return workflow_journal_path(team_name, session_id, workflow_name)
    return workflow_run_dir(team_name, session_id, workflow_name) / f"journal-{_safe_segment(run_id)}.jsonl"


def workflow_run_wal_path(team_name: str, session_id: str, workflow_name: str, run_id: str | None) -> Path:
    """Return the per-run WAL path for a swarmflow run.

    Layout:
        ``{team_home}/sessions/{session_id}/workflows/{workflow_name}/wal/{run_id}.wal``

    The WAL is append-only and never actively deleted; splitting it by run_id
    means two concurrent runs never append to / truncate each other's log
    (the concurrency races on a shared WAL file). ``run_id=None`` falls back
    to the legacy sidecar ``journal.jsonl.wal``.

    Args:
        team_name: Team identifier.
        session_id: Session identifier.
        workflow_name: Workflow name from the script ``META``.
        run_id: The workflow run id, or ``None`` for the legacy sidecar path.
    """
    if not run_id:
        return workflow_journal_path(team_name, session_id, workflow_name).with_suffix(".jsonl.wal")
    return workflow_run_dir(team_name, session_id, workflow_name) / "wal" / f"{_safe_segment(run_id)}.wal"


def async_tool_output_dir(team_name: str, session_id: str) -> Path:
    """Return the directory holding async-tool spilled outputs for a session.

    Layout: ``{team_home}/sessions/{session_id}/async_tools/``

    Oversized async-tool results spill here as ``{task_id}.output`` files so a
    large report does not blow the leader's context. The directory is removed
    on team cleanup via ``TeamBackend.register_cleanup_path``.

    Args:
        team_name: Team identifier.
        session_id: Session identifier (sanitized into one path segment).
    """
    return team_session_dir(team_name, session_id) / "async_tools"
