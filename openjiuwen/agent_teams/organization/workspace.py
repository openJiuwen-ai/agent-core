# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Shared workspace for teams in one organization."""

from __future__ import annotations

import asyncio
import hashlib
import os
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import BinaryIO

import portalocker
from pydantic import BaseModel

from openjiuwen.agent_teams.paths import (
    organization_shared_workspace_root,
    organization_workspace_dir,
    safe_path_segment,
)
from openjiuwen.agent_teams.team_workspace.manager import TeamWorkspaceManager
from openjiuwen.agent_teams.team_workspace.models import ConflictStrategy, TeamWorkspaceConfig
from openjiuwen.harness.tools.worktree.git import _run_git


class OrganizationWorkspaceConfig(BaseModel):
    """Phase-one, local-filesystem organization workspace configuration."""

    enabled: bool = True
    root_path: str | None = None
    version_control: bool = True
    conflict_strategy: ConflictStrategy = ConflictStrategy.LOCK
    preserve_on_dissolve: bool = True


@dataclass
class _SharedLock:
    holder: str
    task: asyncio.Task | None
    handle: BinaryIO
    depth: int = 1


class OrganizationWorkspaceManager(TeamWorkspaceManager):
    """Organization-scoped workspace reusing the proven local Team mechanics."""

    def __init__(
        self,
        *,
        organization_id: str,
        session_id: str,
        config: OrganizationWorkspaceConfig | None = None,
    ) -> None:
        validate_organization_id(organization_id)
        self.organization_id = organization_id
        self.mount_name = safe_path_segment(organization_id)
        self.session_id = session_id
        self.organization_config = config or OrganizationWorkspaceConfig()
        self.shared = organization_shared_workspace_root(session_id) is not None
        self._shared_locks: dict[str, _SharedLock] = {}
        self._git_mutex = asyncio.Lock()
        root = str(organization_workspace_dir(organization_id, session_id)) if self.shared else (
            self.organization_config.root_path or str(organization_workspace_dir(organization_id, session_id))
        )
        super().__init__(
            config=TeamWorkspaceConfig(
                enabled=self.organization_config.enabled,
                root_path=root,
                artifact_dirs=["teams", "shared", "summary"],
                version_control=self.organization_config.version_control and not self.shared,
                conflict_strategy=self.organization_config.conflict_strategy,
            ),
            workspace_path=root,
            team_name=organization_id,
        )
        # Member assembly is synchronous and may mount before the Organization
        # runtime gets its first async initialization turn.
        os.makedirs(self.workspace_path, exist_ok=True)
        for directory in self.config.artifact_dirs:
            self._artifact_path(directory).mkdir(exist_ok=True)

    async def initialize(self, *, remote_url: str | None = None) -> None:
        """Create the local workspace and its Git repository, without Team metadata."""
        if remote_url:
            raise ValueError("organization workspace distributed mode is not supported")
        os.makedirs(self.workspace_path, exist_ok=True)
        for directory in self.config.artifact_dirs:
            self._artifact_path(directory).mkdir(exist_ok=True)
        if not self.config.version_control:
            return
        # Every member binds the same workspace. Serialize Git setup with
        # artifact commits so concurrent binds cannot contend for config.lock.
        async with self._git_mutex:
            git_dir = os.path.join(self.workspace_path, ".git")
            if not await asyncio.to_thread(os.path.isdir, git_dir):
                await _run_git(["init"], cwd=self.workspace_path, check=True)

            # This runtime-owned repository must not depend on a host or CI
            # worker having global Git identity configured.
            await _run_git(["config", "--local", "user.name", "OpenJiuwen"], cwd=self.workspace_path, check=True)
            await _run_git(
                ["config", "--local", "user.email", "openjiuwen@example.invalid"],
                cwd=self.workspace_path,
                check=True,
            )
            head = await _run_git(["rev-parse", "--verify", "HEAD"], cwd=self.workspace_path)
            if not head.ok:
                await _run_git(
                    ["commit", "--allow-empty", "-m", "Initialize organization workspace"],
                    cwd=self.workspace_path,
                    check=True,
                )

    def ensure_team_directory(self, team_id: str) -> Path:
        """Create and return the publishing directory owned by ``team_id``."""
        path = self._artifact_path(f"teams/{self._safe_segment(team_id)}")
        path.mkdir(parents=True, exist_ok=True)
        return path

    def mount_into_workspace(self, workspace_root: str) -> None:
        """Mount this workspace at ``.organization/{organization_id}``."""
        hub = os.path.join(workspace_root, ".organization")
        os.makedirs(hub, exist_ok=True)
        link_path = os.path.join(hub, self.mount_name)
        if self._prepare_mount_path(link_path):
            self._mount_directory(self.workspace_path, link_path)

    def unmount_from_workspace(self, workspace_root: str) -> None:
        """Remove this organization's managed mount from a member workspace."""
        link_path = os.path.join(workspace_root, ".organization", self.mount_name)
        if self._is_mounted_to_workspace(link_path):
            self._remove_directory_mount(link_path)

    def relative_path(self, mounted_path: str) -> str:
        """Resolve a mounted Organization path to a safe workspace-relative path."""
        path = Path(mounted_path).expanduser()
        if path.is_absolute():
            try:
                root = Path(self.workspace_path)
                if self.shared and path.is_relative_to(root):
                    relative = path.relative_to(root)
                else:
                    relative = path.resolve(strict=False).relative_to(root.resolve(strict=False))
                if self.shared:
                    self._artifact_path(relative.as_posix())
            except ValueError as exc:
                raise ValueError("path is outside the current organization workspace") from exc
            pure = PurePosixPath(relative.as_posix())
            if not pure.parts:
                raise ValueError("invalid organization workspace path")
            return pure.as_posix()

        normalized = str(mounted_path).replace("\\", "/")
        prefix = f".organization/{self.mount_name}/"
        if not normalized.startswith(prefix):
            raise ValueError("path is outside the current organization workspace")
        prefix_length = len(prefix)
        relative_text = normalized[prefix_length:]
        pure = PurePosixPath(relative_text)
        if not relative_text or pure.is_absolute() or ".." in pure.parts:
            raise ValueError("invalid organization workspace path")
        if self.shared:
            self._artifact_path(pure.as_posix())
        return pure.as_posix()

    def _artifact_path(self, relative_path: str) -> Path:
        root = Path(self.workspace_path)
        candidate = root / relative_path
        if self.shared and candidate.resolve() != candidate:
            raise ValueError("shared organization artifacts cannot be reached through a symlink")
        return candidate

    def resolve_artifact(self, mounted_path: str) -> Path:
        """Resolve a published reference for consumers outside the team sandbox."""
        relative = self.relative_path(mounted_path)
        parts = PurePosixPath(relative).parts
        if not parts or parts[0] not in self.config.artifact_dirs:
            raise ValueError("organization reference must address a published artifact directory")
        root = Path(self.workspace_path).resolve()
        candidate = self._artifact_path(relative).resolve()
        if not candidate.is_relative_to(root):
            raise ValueError("path is outside the current organization workspace")
        return candidate

    def references_workspace(self, mounted_path: str) -> bool:
        """Return whether a tool path addresses this Organization workspace."""
        path = Path(mounted_path).expanduser()
        if path.is_absolute():
            if self.shared and path.is_relative_to(self.workspace_path):
                return True
            try:
                path.resolve(strict=False).relative_to(Path(self.workspace_path).resolve(strict=False))
                return True
            except ValueError:
                return False
        normalized = str(mounted_path).replace("\\", "/")
        return normalized.startswith(f".organization/{self.mount_name}/")

    async def acquire_lock(
        self, file_path: str, member_name: str, display_name: str, *, timeout_seconds: int = 300,
    ) -> bool:
        if not self.shared:
            return await super().acquire_lock(file_path, member_name, display_name, timeout_seconds=timeout_seconds)
        # Shared locks live until release or task/process exit. Never expire a live writer's OS lock.
        task = asyncio.current_task()
        held = self._shared_locks.get(file_path)
        if held is not None:
            if held.holder != member_name or held.task is not task or task is None:
                return False
            held.depth += 1
            return True
        target = self._artifact_path(file_path)
        lock_directory = self._artifact_path(".locks")
        lock_directory.mkdir(exist_ok=True)
        key = hashlib.sha256(target.relative_to(self.workspace_path).as_posix().encode()).hexdigest()
        lock_path = self._artifact_path(f".locks/{key}")
        lock_file = lock_path.open("ab")
        try:
            portalocker.lock(lock_file, portalocker.LOCK_EX | portalocker.LOCK_NB)
        except portalocker.exceptions.AlreadyLocked:
            lock_file.close()
            return False
        except BaseException:
            lock_file.close()
            raise
        self._shared_locks[file_path] = _SharedLock(member_name, task, lock_file)
        if task is not None:
            task.add_done_callback(lambda _: self._close_shared_lock(file_path, lock_file))
        return True

    async def release_lock(self, file_path: str, member_name: str) -> bool:
        if not self.shared:
            return await super().release_lock(file_path, member_name)
        held = self._shared_locks.get(file_path)
        if held is None or held.holder != member_name or held.task is not asyncio.current_task():
            return False
        held.depth -= 1
        if not held.depth:
            self._close_shared_lock(file_path, held.handle)
        return True

    def _close_shared_lock(self, file_path: str, lock_file: BinaryIO) -> None:
        held = self._shared_locks.get(file_path)
        if held is not None and held.handle is lock_file:
            del self._shared_locks[file_path]
            lock_file.close()

    def can_write(self, relative_path: str, *, team_id: str, summary_team: bool) -> bool:
        """Apply the phase-one top-level ownership policy."""
        pure = PurePosixPath(relative_path)
        parts = pure.parts
        if not parts:
            return False
        if parts[0] == "shared":
            return True
        if summary_team:
            return parts[0] == "summary"
        return len(parts) >= 2 and parts[0] == "teams" and parts[1] == self._safe_segment(team_id)

    async def auto_commit_for_actor(self, relative_path: str, *, team_id: str, member_name: str) -> str | None:
        """Commit one change with an organization-wide actor identity."""
        # File locks permit concurrent writes to different files, but Git has
        # one shared index. Serialize add/commit so one actor never commits
        # another actor's staged change.
        async with self._git_mutex:
            return await super().auto_commit(relative_path, f"{team_id}/{member_name}")

    @staticmethod
    def _safe_segment(value: str) -> str:
        """Use the canonical path sanitizer without exposing it as public API."""
        return safe_path_segment(value)


def validate_organization_id(organization_id: str) -> None:
    """Require an Organization ID that is already one safe path segment."""
    if not organization_id:
        raise ValueError("organization_id is required")
    if organization_id != safe_path_segment(organization_id):
        raise ValueError("organization_id must use 1-96 characters from [A-Za-z0-9_.-]")


_WORKSPACES: dict[tuple[str, str, str | None], OrganizationWorkspaceManager] = {}


def get_organization_workspace_manager(
    organization_id: str,
    session_id: str,
    *,
    config: OrganizationWorkspaceConfig | None = None,
) -> OrganizationWorkspaceManager:
    """Return the process-local manager for one Organization session."""
    root = organization_shared_workspace_root(session_id)
    key = (organization_id, session_id, str(root) if root is not None else None)
    manager = _WORKSPACES.get(key)
    if manager is None:
        manager = OrganizationWorkspaceManager(
            organization_id=organization_id,
            session_id=session_id,
            config=config,
        )
        _WORKSPACES[key] = manager
    return manager


def remove_organization_workspace_manager(organization_id: str, session_id: str) -> None:
    """Forget a dissolved Organization workspace manager without deleting artifacts."""
    for key in tuple(_WORKSPACES):
        if key[:2] == (organization_id, session_id):
            _WORKSPACES.pop(key)


__all__ = [
    "OrganizationWorkspaceConfig",
    "OrganizationWorkspaceManager",
    "get_organization_workspace_manager",
    "remove_organization_workspace_manager",
    "validate_organization_id",
]
