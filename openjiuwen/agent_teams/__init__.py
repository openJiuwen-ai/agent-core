# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""AgentTeam public interfaces.

Public symbols are re-exported lazily (PEP 562) so that importing a light
submodule (e.g. ``openjiuwen.agent_teams.workflow.engine``) does not eagerly
pull in the whole TeamAgent / messager / runtime stack through this package
``__init__``. Attribute access and ``from openjiuwen.agent_teams import X``
behave exactly as before; the first access resolves and caches the object.
"""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from openjiuwen.agent_teams.agent.team_agent import TeamAgent
    from openjiuwen.agent_teams.constants import (
        DEFAULT_LEADER_MEMBER_NAME,
        HUMAN_AGENT_MEMBER_NAME,
        RESERVED_MEMBER_NAMES,
        USER_PSEUDO_MEMBER_NAME,
    )
    from openjiuwen.agent_teams.experts import ExpertCatalog, ExpertRef, PackageLocation
    from openjiuwen.agent_teams.external import (
        TEAM_JOIN_ENV,
        ExternalTeamClient,
        TeamJoinDescriptor,
    )
    from openjiuwen.agent_teams.fork import ForkContext
    from openjiuwen.agent_teams.interaction import (
        HumanAgentInbox,
        HumanAgentNotEnabledError,
        UnknownHumanAgentError,
        UserInbox,
        is_reserved_name,
        parse_mention,
    )
    from openjiuwen.agent_teams.meeting import (
        MeetingCoordinator,
        MeetingMemberClient,
        MeetingRoute,
        MeetingScope,
        MeetingState,
        MeetingStatus,
        SpeechInterruption,
        SpeechRequest,
        SpeechRequestStatus,
        SpeechSource,
        create_meeting_tools,
        register_meeting_tools,
    )
    from openjiuwen.agent_teams.messager import (
        InProcessMessager,
        Messager,
        MessagerPeerConfig,
        MessagerTransportConfig,
        PyZmqMessager,
        create_messager,
    )
    from openjiuwen.agent_teams.models import ModelPoolEntry
    from openjiuwen.agent_teams.reliability import ReliabilityConfig
    from openjiuwen.agent_teams.runtime import (
        RunAction,
        RunActionKind,
        TeamRuntimeActivation,
        TeamRuntimeManager,
    )
    from openjiuwen.agent_teams.schema.blueprint import (
        DeepAgentSpec,
        LeaderSpec,
        StorageSpec,
        TeamAgentSpec,
        TinyAgentSpec,
        TransportSpec,
    )
    from openjiuwen.agent_teams.schema.events import TeamEvent
    from openjiuwen.agent_teams.schema.stream import TeamOutputSchema
    from openjiuwen.agent_teams.schema.team import (
        ExternalCliMemberSpec,
        TeamGoalSpec,
        TeamLifecycle,
        TeamMemberSpec,
        TeamRole,
        TeamRuntimeContext,
        TeamSpec,
    )
    from openjiuwen.agent_teams.spawn import InProcessSpawnHandle
    from openjiuwen.agent_teams.tiny_agent import (
        TinyAgent,
        create_summary_agent,
        create_tiny_agent,
        create_title_agent,
        generate_summary,
        generate_title,
    )

# Map every public symbol to its defining (module, attribute) pair. Keep in
# sync with __all__ (asserted by tests/test_agent_teams_exports.py).
_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "MeetingCoordinator": ("openjiuwen.agent_teams.meeting", "MeetingCoordinator"),
    "MeetingMemberClient": ("openjiuwen.agent_teams.meeting", "MeetingMemberClient"),
    "MeetingRoute": ("openjiuwen.agent_teams.meeting", "MeetingRoute"),
    "MeetingScope": ("openjiuwen.agent_teams.meeting", "MeetingScope"),
    "MeetingState": ("openjiuwen.agent_teams.meeting", "MeetingState"),
    "MeetingStatus": ("openjiuwen.agent_teams.meeting", "MeetingStatus"),
    "create_meeting_tools": ("openjiuwen.agent_teams.meeting", "create_meeting_tools"),
    "register_meeting_tools": ("openjiuwen.agent_teams.meeting", "register_meeting_tools"),
    "SpeechInterruption": ("openjiuwen.agent_teams.meeting", "SpeechInterruption"),
    "SpeechRequest": ("openjiuwen.agent_teams.meeting", "SpeechRequest"),
    "SpeechRequestStatus": ("openjiuwen.agent_teams.meeting", "SpeechRequestStatus"),
    "SpeechSource": ("openjiuwen.agent_teams.meeting", "SpeechSource"),
    "DEFAULT_LEADER_MEMBER_NAME": ("openjiuwen.agent_teams.constants", "DEFAULT_LEADER_MEMBER_NAME"),
    "DeepAgentSpec": ("openjiuwen.agent_teams.schema.blueprint", "DeepAgentSpec"),
    "ExpertCatalog": ("openjiuwen.agent_teams.experts", "ExpertCatalog"),
    "ExpertRef": ("openjiuwen.agent_teams.experts", "ExpertRef"),
    "ExternalTeamClient": ("openjiuwen.agent_teams.external", "ExternalTeamClient"),
    "ForkContext": ("openjiuwen.agent_teams.fork", "ForkContext"),
    "HUMAN_AGENT_MEMBER_NAME": ("openjiuwen.agent_teams.constants", "HUMAN_AGENT_MEMBER_NAME"),
    "TEAM_JOIN_ENV": ("openjiuwen.agent_teams.external", "TEAM_JOIN_ENV"),
    "TeamJoinDescriptor": ("openjiuwen.agent_teams.external", "TeamJoinDescriptor"),
    "HumanAgentInbox": ("openjiuwen.agent_teams.interaction", "HumanAgentInbox"),
    "HumanAgentNotEnabledError": ("openjiuwen.agent_teams.interaction", "HumanAgentNotEnabledError"),
    "UnknownHumanAgentError": ("openjiuwen.agent_teams.interaction", "UnknownHumanAgentError"),
    "LeaderSpec": ("openjiuwen.agent_teams.schema.blueprint", "LeaderSpec"),
    "ModelPoolEntry": ("openjiuwen.agent_teams.models", "ModelPoolEntry"),
    "PackageLocation": ("openjiuwen.agent_teams.experts", "PackageLocation"),
    "RESERVED_MEMBER_NAMES": ("openjiuwen.agent_teams.constants", "RESERVED_MEMBER_NAMES"),
    "StorageSpec": ("openjiuwen.agent_teams.schema.blueprint", "StorageSpec"),
    "TeamAgentSpec": ("openjiuwen.agent_teams.schema.blueprint", "TeamAgentSpec"),
    "TransportSpec": ("openjiuwen.agent_teams.schema.blueprint", "TransportSpec"),
    "USER_PSEUDO_MEMBER_NAME": ("openjiuwen.agent_teams.constants", "USER_PSEUDO_MEMBER_NAME"),
    "UserInbox": ("openjiuwen.agent_teams.interaction", "UserInbox"),
    "is_reserved_name": ("openjiuwen.agent_teams.interaction", "is_reserved_name"),
    "parse_mention": ("openjiuwen.agent_teams.interaction", "parse_mention"),
    "Messager": ("openjiuwen.agent_teams.messager", "Messager"),
    "MessagerPeerConfig": ("openjiuwen.agent_teams.messager", "MessagerPeerConfig"),
    "MessagerTransportConfig": ("openjiuwen.agent_teams.messager", "MessagerTransportConfig"),
    "RunAction": ("openjiuwen.agent_teams.runtime", "RunAction"),
    "RunActionKind": ("openjiuwen.agent_teams.runtime", "RunActionKind"),
    "TeamAgent": ("openjiuwen.agent_teams.agent.team_agent", "TeamAgent"),
    "TeamEvent": ("openjiuwen.agent_teams.schema.events", "TeamEvent"),
    "TeamLifecycle": ("openjiuwen.agent_teams.schema.team", "TeamLifecycle"),
    "ExternalCliMemberSpec": ("openjiuwen.agent_teams.schema.team", "ExternalCliMemberSpec"),
    "TeamGoalSpec": ("openjiuwen.agent_teams.schema.team", "TeamGoalSpec"),
    "TeamMemberSpec": ("openjiuwen.agent_teams.schema.team", "TeamMemberSpec"),
    "TeamOutputSchema": ("openjiuwen.agent_teams.schema.stream", "TeamOutputSchema"),
    "TeamRole": ("openjiuwen.agent_teams.schema.team", "TeamRole"),
    "TeamRuntimeActivation": ("openjiuwen.agent_teams.runtime", "TeamRuntimeActivation"),
    "TeamRuntimeContext": ("openjiuwen.agent_teams.schema.team", "TeamRuntimeContext"),
    "TeamRuntimeManager": ("openjiuwen.agent_teams.runtime", "TeamRuntimeManager"),
    "TeamSpec": ("openjiuwen.agent_teams.schema.team", "TeamSpec"),
    "InProcessMessager": ("openjiuwen.agent_teams.messager", "InProcessMessager"),
    "PyZmqMessager": ("openjiuwen.agent_teams.messager", "PyZmqMessager"),
    "create_messager": ("openjiuwen.agent_teams.messager", "create_messager"),
    "InProcessSpawnHandle": ("openjiuwen.agent_teams.spawn", "InProcessSpawnHandle"),
    "ReliabilityConfig": ("openjiuwen.agent_teams.reliability", "ReliabilityConfig"),
    "TinyAgent": ("openjiuwen.agent_teams.tiny_agent", "TinyAgent"),
    "TinyAgentSpec": ("openjiuwen.agent_teams.schema.blueprint", "TinyAgentSpec"),
    "create_tiny_agent": ("openjiuwen.agent_teams.tiny_agent", "create_tiny_agent"),
    "create_title_agent": ("openjiuwen.agent_teams.tiny_agent", "create_title_agent"),
    "create_summary_agent": ("openjiuwen.agent_teams.tiny_agent", "create_summary_agent"),
    "generate_title": ("openjiuwen.agent_teams.tiny_agent", "generate_title"),
    "generate_summary": ("openjiuwen.agent_teams.tiny_agent", "generate_summary"),
}

__all__ = [
    "MeetingCoordinator",
    "MeetingMemberClient",
    "MeetingRoute",
    "MeetingScope",
    "MeetingState",
    "MeetingStatus",
    "create_meeting_tools",
    "register_meeting_tools",
    "SpeechInterruption",
    "SpeechRequest",
    "SpeechRequestStatus",
    "SpeechSource",
    "DEFAULT_LEADER_MEMBER_NAME",
    "DeepAgentSpec",
    "ExpertCatalog",
    "ExpertRef",
    "ExternalTeamClient",
    "ForkContext",
    "HUMAN_AGENT_MEMBER_NAME",
    "TEAM_JOIN_ENV",
    "TeamJoinDescriptor",
    "HumanAgentInbox",
    "HumanAgentNotEnabledError",
    "UnknownHumanAgentError",
    "LeaderSpec",
    "ModelPoolEntry",
    "PackageLocation",
    "RESERVED_MEMBER_NAMES",
    "StorageSpec",
    "TeamAgentSpec",
    "TransportSpec",
    "USER_PSEUDO_MEMBER_NAME",
    "UserInbox",
    "is_reserved_name",
    "parse_mention",
    "Messager",
    "MessagerPeerConfig",
    "MessagerTransportConfig",
    "RunAction",
    "RunActionKind",
    "TeamAgent",
    "TeamEvent",
    "TeamLifecycle",
    "ExternalCliMemberSpec",
    "TeamGoalSpec",
    "TeamMemberSpec",
    "TeamOutputSchema",
    "TeamRole",
    "TeamRuntimeActivation",
    "TeamRuntimeContext",
    "TeamRuntimeManager",
    "TeamSpec",
    "InProcessMessager",
    "PyZmqMessager",
    "create_messager",
    "InProcessSpawnHandle",
    "ReliabilityConfig",
    "TinyAgent",
    "TinyAgentSpec",
    "create_tiny_agent",
    "create_title_agent",
    "create_summary_agent",
    "generate_title",
    "generate_summary",
]

assert set(_LAZY_EXPORTS) == set(__all__), "lazy export table and __all__ diverged"


def __getattr__(name: str) -> Any:
    """Resolve public symbols on first access (PEP 562) and cache them."""
    try:
        module_name, attr_name = _LAZY_EXPORTS[name]
    except KeyError:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from None
    value = getattr(import_module(module_name), attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
