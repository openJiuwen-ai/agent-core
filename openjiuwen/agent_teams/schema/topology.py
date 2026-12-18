# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Team delivery topology (solo | reviewed | multi).

Leader-chosen composition for ``team_mode=default`` delivery teams.
Debate / brainstorming paths omit topology entirely.
"""

from __future__ import annotations

from typing import Final

TeamTopology = str  # "solo" | "reviewed" | "multi"

SOLO: Final = "solo"
REVIEWED: Final = "reviewed"
MULTI: Final = "multi"

VALID_TOPOLOGIES: Final[frozenset[str]] = frozenset({SOLO, REVIEWED, MULTI})
DEFAULT_TOPOLOGY: Final = REVIEWED

# Max non-leader LLM teammates (role=teammate). ``None`` = no hard cap.
_TOPOLOGY_LLM_CAPS: Final[dict[str, int | None]] = {
    SOLO: 1,
    REVIEWED: 2,
    MULTI: None,
}


def normalize_topology(value: str | None) -> str:
    """Return a valid topology; omit / empty → default ``reviewed``.

    Raises:
        ValueError: illegal non-empty string.
    """
    if value is None:
        return DEFAULT_TOPOLOGY
    text = str(value).strip().lower()
    if not text:
        return DEFAULT_TOPOLOGY
    if text not in VALID_TOPOLOGIES:
        allowed = ", ".join(sorted(VALID_TOPOLOGIES))
        raise ValueError(f"Invalid topology={value!r}; expected one of: {allowed}")
    return text


def topology_llm_cap(topology: str | None) -> int | None:
    """Max LLM teammates allowed under ``topology``, or ``None`` if uncapped."""
    key = normalize_topology(topology) if topology else DEFAULT_TOPOLOGY
    return _TOPOLOGY_LLM_CAPS.get(key)


def topology_needs_verifier(topology: str | None) -> bool:
    """Whether ``reviewed`` / ``multi`` expect a standing contract verifier."""
    return normalize_topology(topology) in {REVIEWED, MULTI}


__all__ = [
    "DEFAULT_TOPOLOGY",
    "MULTI",
    "REVIEWED",
    "SOLO",
    "TeamTopology",
    "VALID_TOPOLOGIES",
    "normalize_topology",
    "topology_llm_cap",
    "topology_needs_verifier",
]
