# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Map dest-stable YAML keys onto SDK AgentCard names.

``jiuwenswarm`` config uses ``general_agent``; factory injects
``AgentCard(name="general-purpose")``. Allowlists and spec lookup must treat
those as the same type or ``task_tool`` / ``subagent_spawn`` raise 182505.
"""

from __future__ import annotations

from collections.abc import Collection

_CANONICAL_SUBAGENT_TYPES = {
    "general_agent": "general-purpose",
}

# Subagent types that consume a root-session identity (``parent_session_id``)
# when created. Shared by every dispatch entry so the decision stays aligned.
BROWSER_SUBAGENT_TYPES = frozenset({"browser_agent", "browser_runtime"})


def canonicalize_subagent_type(subagent_type: str) -> str:
    """Return the SDK card name for a configured or advertised type."""
    name = str(subagent_type or "").strip()
    return _CANONICAL_SUBAGENT_TYPES.get(name, name)


def is_browser_subagent_type(subagent_type: object) -> bool:
    """Return True when the canonical type is a browser subagent."""
    if not isinstance(subagent_type, str):
        return False
    return canonicalize_subagent_type(subagent_type).strip().lower() in BROWSER_SUBAGENT_TYPES


def browser_parent_session_id(subagent_type: object, parent_session_id: object) -> str | None:
    """Return the stripped root session id to forward, or None.

    Only browser subagents receive it, and only when it is a non-empty ``str``;
    any other value (None, mocks, blanks) yields None so the call stays unchanged.
    """
    if not is_browser_subagent_type(subagent_type):
        return None
    if not isinstance(parent_session_id, str):
        return None
    stripped = parent_session_id.strip()
    return stripped or None


def subagent_type_allowed(
    subagent_type: str,
    allowed_subagent_types: Collection[str] | None,
) -> bool:
    """Return True when the requested type matches an allowlist entry."""
    if allowed_subagent_types is None:
        return True
    wanted = canonicalize_subagent_type(subagent_type)
    return any(
        canonicalize_subagent_type(item) == wanted
        for item in allowed_subagent_types
    )
