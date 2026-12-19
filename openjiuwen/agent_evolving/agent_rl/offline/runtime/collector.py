# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

"""Run one offline agent invocation and return its canonical trajectory."""

from typing import Any, Dict, Optional

from openjiuwen.agent_evolving.trajectory.model import Trajectory
from openjiuwen.agent_evolving.trajectory.processor import TrajectorySpanProcessor
from openjiuwen.harness.rails.evolution.evolution_rail import EvolutionTriggerPoint
from openjiuwen.harness.execution_subject import ExecutionSubject
from openjiuwen.harness.observability.run_span import close_agent_run_span, open_agent_run_span


ROLLOUT_RUN_MODE = "agent_evolving.agent_rl.offline"


def _rollout_execution_subject(agent: Any, session_id: str) -> ExecutionSubject:
    """Describe the rollout as an execution subject for a uniquely named run root."""
    card = getattr(agent, "card", None)
    subject_id = str(getattr(card, "id", "") or "") or "offline_rollout"
    display_name = str(getattr(card, "name", "") or "") or subject_id
    return ExecutionSubject(
        subject_id=subject_id,
        display_name=display_name,
        kind="main_agent",
        session_id=session_id,
    )


async def run_agent_and_collect_trajectory(
    agent: Any,
    inputs: Dict[str, Any],
    *,
    trajectory_span_processor: TrajectorySpanProcessor,
    session_id: str = "",
    source: str = "offline",
    case_id: Optional[str] = None,
) -> Optional[Trajectory]:
    """Run the agent and read its trajectory before unregistering the rail."""

    if not isinstance(trajectory_span_processor, TrajectorySpanProcessor):
        raise TypeError("trajectory_span_processor must be a TrajectorySpanProcessor")
    if not hasattr(agent, "register_rail"):
        raise ValueError(
            "Agent does not support rail-based trajectory collection. Use a DeepAgent with register_rail()."
        )

    effective_session_id = str(session_id or inputs.get("conversation_id") or "default")
    effective_case_id = case_id or inputs.get("conversation_id")

    from openjiuwen.agent_evolving.agent_rl.rl_rail import RLRail

    rail = RLRail(
        session_id=effective_session_id,
        source=source,
        case_id=effective_case_id,
        evolution_trigger=EvolutionTriggerPoint.NONE,
        trajectory_span_processor=trajectory_span_processor,
    )
    await agent.register_rail(rail)

    from openjiuwen.core.common.logging import logger
    from openjiuwen.core.session.agent import create_agent_session

    session = None
    session_ready = False
    trajectory: Trajectory | None = None
    run_span = None
    run_error: BaseException | None = None
    try:
        session = create_agent_session(
            session_id=effective_session_id,
            card=agent.card if hasattr(agent, "card") else None,
        )
        await session.pre_run(inputs=inputs)
        session_ready = True
        run_span = open_agent_run_span(
            session_id=effective_session_id,
            mode=ROLLOUT_RUN_MODE,
            execution_subject=_rollout_execution_subject(agent, effective_session_id),
        )
        try:
            if hasattr(agent, "invoke"):
                await agent.invoke(inputs, session=session)
            else:
                from openjiuwen.core.runner.runner import Runner

                await Runner.run_agent(agent=agent, inputs=inputs, session=session)
        except Exception as exc:
            # Partial trajectory by design, but the root span must record the
            # failure: a healthy-looking trace is otherwise indistinguishable
            # from a rollout that produced nothing.
            run_error = exc
            logger.warning(
                "Agent invoke raised exception during trajectory collection, returning partial trajectory. error=%s",
                exc,
            )
    except BaseException as exc:
        run_error = exc
        raise
    finally:
        close_agent_run_span(
            run_span,
            session_id=effective_session_id,
            exception=run_error,
        )
        # Read the clean window while its processor subscription is still
        # active, including the invoke-failure path.
        if session_ready:
            member_id = None
            get_agent_id = getattr(session, "get_agent_id", None)
            if callable(get_agent_id):
                try:
                    candidate = get_agent_id()
                except Exception:
                    candidate = None
                if isinstance(candidate, str) and candidate:
                    member_id = candidate
            try:
                trajectory = rail.get_trajectory(session_id=effective_session_id, member_id=member_id)
            except Exception as exc:
                logger.warning("Failed to read collected trajectory: %s", exc)

        if hasattr(agent, "unregister_rail"):
            try:
                await agent.unregister_rail(rail)
            except Exception as exc:
                logger.warning("Failed to unregister trajectory collection rail: %s", exc)
        if session is not None:
            try:
                await session.close_stream()
            except Exception as exc:
                logger.warning("Failed to close trajectory collection session: %s", exc)
            if session_ready:
                try:
                    await session.commit()
                except Exception as exc:
                    logger.warning("Failed to commit trajectory collection session: %s", exc)

    return trajectory


__all__ = ["ROLLOUT_RUN_MODE", "run_agent_and_collect_trajectory"]
