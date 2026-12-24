# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Read-only team extension resources used by the team Ops namespace."""

from openjiuwen.agent_teams.extensions.ops import (
    MessagePage,
    TaskDependencyInfo,
    TeamReadView,
    TeamResourceResolver,
    TeamSummary,
    bind_team_scope,
    current_team_name,
)
from openjiuwen.agent_teams.extensions.resolver import BackendTeamReadView, DatabaseResolver

__all__ = [
    "BackendTeamReadView",
    "DatabaseResolver",
    "MessagePage",
    "TaskDependencyInfo",
    "TeamReadView",
    "TeamResourceResolver",
    "TeamSummary",
    "bind_team_scope",
    "current_team_name",
]
