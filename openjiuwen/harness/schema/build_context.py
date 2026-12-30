# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Runtime carrier threaded into ``spec.build()`` for provider-based assembly.

``BuildContext`` holds the live, non-serializable handles a capability
provider needs to materialize a rail / tool / sub-agent (resolved workspace,
member identity, and platform-specific handles attached by subclasses).  It is
deliberately NOT a Pydantic model: like ``TeamRuntimeContext`` it is a
Spec -> Runtime boundary object and never participates in JSON serialization.

Platforms subclass it to add typed handles (preferred); the generic
``extras`` mapping is an escape hatch for stacking multiple platforms.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Optional

if TYPE_CHECKING:
    from openjiuwen.core.sys_operation.execution_environment import ExecutionEnvironment
    from openjiuwen.harness.moa.config import MoAConfig
    from openjiuwen.harness.workspace.workspace import Workspace

# Key under ``BuildContext.extras`` where ``DeepAgentSpec.resolve_parts``
# publishes the parent agent's resolved SysOperation, so sub-agent factories can
# hand it to their specs instead of letting ``create_deep_agent`` mint a fresh
# LOCAL one. Mirrors the ``_parent_model`` convention. The value is a live
# runtime handle: a member rebuilt from a serializable seed (spawned teammate,
# distributed remote, cold recovery) sees None here and falls back to the
# previous behaviour.
PARENT_SYS_OPERATION_EXTRAS_KEY = "_parent_sys_operation"
EXTENSION_BUS_EXTRAS_KEY = "openjiuwen.extension_bus"
SYSTEM_PROMPT_SECTIONS_EXTRAS_KEY = "_system_prompt_sections"


def parent_sys_operation(context: Any) -> Any:
    """Return the parent SysOperation published on ``context`` (or None).

    Args:
        context: The build context handed to a capability provider. Tolerates
            None and contexts without ``extras`` so providers can call it
            unconditionally.

    Returns:
        The parent agent's SysOperation, or None when it was never published.
    """
    extras = getattr(context, "extras", None) or {}
    return extras.get(PARENT_SYS_OPERATION_EXTRAS_KEY)


def extension_bus(context: Any) -> Any:
    """Return an explicitly injected extension bus from a build context."""
    if context is None:
        return None
    direct = getattr(context, "extension_bus", None)
    if direct is not None:
        return direct
    extras = getattr(context, "extras", None) or {}
    for key in (EXTENSION_BUS_EXTRAS_KEY, "extension_bus", "_extension_bus", "team.extension_bus"):
        bus = extras.get(key)
        if bus is not None:
            return bus
    return None


@dataclass
class BuildContext:
    """Opaque runtime carrier handed to capability providers at build time.

    Attributes:
        extension_bus: Optional host-provided extension event bus. It is a live
            runtime handle and is not serialized; ``None`` keeps prompt
            attachment processing on its original no-extension path.
        language: Resolved language code (e.g. "cn" / "en").
        member_name: Team member name, when building a team member.
        role: Team role value (e.g. "leader" / "teammate"), when applicable.
        workspace: Live workspace, filled by ``DeepAgentSpec.build`` before
            rails / tools / sub-agents are materialized.
        member_card_id: Resolved agent card id, used to namespace tool ids.
        project_dir: Resolved project root directory, when members are built
            against a code project (e.g. the ``lsp`` rail roots here).
        team_outputs_dir: Shared final-deliverables directory for a projectless
            team (e.g. ``team-workspace/artifacts/<date>/chat-<n>/outputs/``).
            Platform-filled (``None`` for members bound to a project); surfaced
            to the team policy rail so the team info body names it only when the
            member has no project of its own.
        extras: Escape-hatch mapping for platform handles when subclassing is
            not convenient.
        tool_owner_id: Optional invocation owner for stateful tools; ``None``
            preserves Card ownership.
        moa: Invocation policy for this root agent only; not inherited by
            capability providers or serialized as part of a spec.
    """

    language: str = "cn"
    member_name: Optional[str] = None
    role: Optional[str] = None
    workspace: Optional["Workspace"] = None
    member_card_id: Optional[str] = None
    project_dir: Optional[str] = None
    team_outputs_dir: Optional[str] = None
    extras: dict[str, Any] = field(default_factory=dict)
    tool_owner_id: str | None = None
    """Optional invocation owner for stateful tools; None preserves Card ownership."""
    moa: MoAConfig | None = None
    extension_bus: Any = None

    @staticmethod
    def finalize_subagent_configs(configs: list[Any]) -> None:
        """Allow a host to attach channel resources before runtime registration."""

    async def resolve_execution_environment(self) -> "ExecutionEnvironment":
        """Resolve a fresh tool environment; platforms may supply session policy."""
        from openjiuwen.core.sys_operation.execution_environment import ExecutionEnvironment

        return ExecutionEnvironment()

    def derive(self, **overrides: Any) -> "BuildContext":
        """Return a shallow per-member copy with ``overrides`` applied.

        Uses ``copy.copy`` so the concrete subclass and all platform fields are
        preserved; only the named fields are overridden.  The original context
        is left unmutated, so a per-team base can fan out to many members.
        """
        clone = copy.copy(self)
        for key, value in overrides.items():
            setattr(clone, key, value)
        return clone

    def resolve_member_work_dir(self) -> Optional[str]:
        """Return this member's isolated temporary working directory, if any.

        Base implementation returns ``None`` (no platform work-directory
        convention). Platforms that allocate a per-member work directory for
        projectless team members override this; the agent configurator reads
        it as the shell cwd for members without a project or worktree.

        Returns:
            The absolute per-member work directory path, or ``None`` when the
            platform does not allocate one (members bound to a project, or a
            base ``BuildContext`` with no platform convention).
        """
        # A base BuildContext has no platform work-directory convention; only
        # the platform subclass allocates one. Reference self so static analysis
        # treats this as an instance method, matching the overridden signature.
        if self.team_outputs_dir is None:
            return None
        return None


# Process-wide factory that rebuilds a ``BuildContext`` from a serializable
# seed. ``build_context`` is non-serializable and excluded from JSON, so a
# member rebuilt across a serialization boundary (spawned teammate process,
# distributed remote, cold recovery) loses it. The platform registers a factory
# here; the spec carries a serializable seed; the receiving side rebuilds a
# live context from the seed using local handles (config, registries).
_BUILD_CONTEXT_FACTORY: Optional[Callable[[dict[str, Any]], Optional["BuildContext"]]] = None


def register_build_context_factory(
    factory: Callable[[dict[str, Any]], Optional["BuildContext"]],
) -> None:
    """Register the platform factory that rebuilds a context from a seed.

    The factory maps the serializable seed carried on
    ``TeamAgentSpec.build_context_seed`` back into a live ``BuildContext`` on
    the receiving side of a serialization boundary. Only one factory is active
    per process; the last registration wins. Registration is expected to be
    idempotent.

    Args:
        factory: Callable mapping a seed mapping to a ``BuildContext`` (or None
            when it cannot rebuild from the given seed).
    """
    global _BUILD_CONTEXT_FACTORY
    _BUILD_CONTEXT_FACTORY = factory


def build_context_from_seed(seed: Optional[dict[str, Any]]) -> Optional["BuildContext"]:
    """Rebuild a context from a serializable seed via the registered factory.

    Returns None when no factory is registered or the seed is empty, so callers
    fall back to the live / legacy path unchanged.

    Args:
        seed: The serializable seed mapping (from ``build_context_seed``).

    Returns:
        A live ``BuildContext`` subclass instance, or None.
    """
    if _BUILD_CONTEXT_FACTORY is None or not seed:
        return None
    return _BUILD_CONTEXT_FACTORY(seed)


__all__ = [
    "BuildContext",
    "PARENT_SYS_OPERATION_EXTRAS_KEY",
    "EXTENSION_BUS_EXTRAS_KEY",
    "parent_sys_operation",
    "extension_bus",
    "register_build_context_factory",
    "build_context_from_seed",
]
