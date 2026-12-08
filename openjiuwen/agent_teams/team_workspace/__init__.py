# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Team shared workspace — per-team lifecycle artifact management."""

from openjiuwen.agent_teams.team_workspace.access import team_workspace_access_path
from openjiuwen.agent_teams.team_workspace.models import (
    ConflictStrategy,
    TeamWorkspaceConfig,
    WorkspaceFileLock,
    WorkspaceMode,
)
from openjiuwen.agent_teams.team_workspace.manager import TeamWorkspaceManager
from openjiuwen.agent_teams.team_workspace.tools import WorkspaceMetaTool
from openjiuwen.agent_teams.team_workspace.rails import TeamWorkspaceRail

__all__ = [
    # Models
    "ConflictStrategy",
    "TeamWorkspaceConfig",
    "WorkspaceFileLock",
    "WorkspaceMode",
    # Manager
    "TeamWorkspaceManager",
    "team_workspace_access_path",
    # Tools
    "WorkspaceMetaTool",
    # Rails
    "TeamWorkspaceRail",
]
