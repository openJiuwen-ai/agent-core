# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""SwarmFlow workflow orchestration for agent teams.

A swarmflow script (an ordinary Python module with ``META = {...}`` and
``async def run(args)``) declaratively orchestrates a multi-agent workflow on
top of the agent_teams infrastructure.

Layering:

* ``engine/`` — a faithful, business-agnostic port of the dw/wf deterministic
  engine (facade → seam → provider → primitives → ``AgentBackend``). Unit-tested
  in isolation with ``MockBackend``.
* ``backends/`` — the team integration backend (``TeamWorkerBackend``) that maps
  each engine ``agent()`` call onto a single-shot ``WORKER`` member, plus the
  structured-output tool (``StructuredOutputTool``) the worker must call.
* ``observer`` / ``schema`` / ``runner`` — the progress observer, the 4-layer
  ``WorkflowRun`` model, and the ``run_swarmflow`` / ``preprocess_swarmflow``
  entrypoints.

The leader-facing ``swarmflow()`` tool and the spectator-broadcast wiring live
alongside and are added in later build phases.

Re-exports below are resolved lazily (PEP 562) so importing
``openjiuwen.agent_teams.workflow.engine`` no longer runs the team-integration
backend imports eagerly; existing attribute / ``from ... import X`` usage is
unchanged.
"""
from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from openjiuwen.agent_teams.workflow.backends import (
        AgentBackend,
        AgentResult,
        MockBackend,
        StructuredOutputTool,
        TeamWorkerBackend,
    )
    from openjiuwen.agent_teams.workflow.engine import (
        PhasePlan,
        WorkflowProgressEvent,
        run_workflow,
    )
    from openjiuwen.agent_teams.workflow.observer import WorkflowObserver
    from openjiuwen.agent_teams.workflow.runner import preprocess_swarmflow, run_swarmflow
    from openjiuwen.agent_teams.workflow.schema import (
        AgentActivity,
        PhaseRecord,
        WorkflowRun,
        build_workflow_run_from_events,
    )

# Map every public symbol to its defining (module, attribute) pair. Keep in
# sync with __all__ (checked by tests/unit_tests/agent_teams/test_exports.py).
_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    # types
    "PhasePlan": ("openjiuwen.agent_teams.workflow.engine", "PhasePlan"),
    # backends
    "AgentBackend": ("openjiuwen.agent_teams.workflow.backends", "AgentBackend"),
    "AgentResult": ("openjiuwen.agent_teams.workflow.backends", "AgentResult"),
    "MockBackend": ("openjiuwen.agent_teams.workflow.backends", "MockBackend"),
    "TeamWorkerBackend": ("openjiuwen.agent_teams.workflow.backends", "TeamWorkerBackend"),
    "StructuredOutputTool": ("openjiuwen.agent_teams.workflow.backends", "StructuredOutputTool"),
    # observability + 4-layer model
    "WorkflowObserver": ("openjiuwen.agent_teams.workflow.observer", "WorkflowObserver"),
    "WorkflowProgressEvent": ("openjiuwen.agent_teams.workflow.engine", "WorkflowProgressEvent"),
    "WorkflowRun": ("openjiuwen.agent_teams.workflow.schema", "WorkflowRun"),
    "PhaseRecord": ("openjiuwen.agent_teams.workflow.schema", "PhaseRecord"),
    "AgentActivity": ("openjiuwen.agent_teams.workflow.schema", "AgentActivity"),
    "build_workflow_run_from_events": (
        "openjiuwen.agent_teams.workflow.schema",
        "build_workflow_run_from_events",
    ),
    # entrypoints
    "run_workflow": ("openjiuwen.agent_teams.workflow.engine", "run_workflow"),
    "preprocess_swarmflow": ("openjiuwen.agent_teams.workflow.runner", "preprocess_swarmflow"),
    "run_swarmflow": ("openjiuwen.agent_teams.workflow.runner", "run_swarmflow"),
}

__all__ = [
    # entrypoints
    "run_swarmflow",
    "preprocess_swarmflow",
    "run_workflow",
    # types
    "PhasePlan",
    # backends
    "AgentBackend",
    "AgentResult",
    "MockBackend",
    "TeamWorkerBackend",
    "StructuredOutputTool",
    # observability + 4-layer model
    "WorkflowObserver",
    "WorkflowProgressEvent",
    "WorkflowRun",
    "PhaseRecord",
    "AgentActivity",
    "build_workflow_run_from_events",
]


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
