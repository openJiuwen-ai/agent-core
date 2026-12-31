# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline extraction from a real Session tracer, without span test doubles."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from openjiuwen.agent_evolving.dataset import Case, CaseLoader
from openjiuwen.agent_evolving.trainer.trainer import Trainer
from openjiuwen.agent_evolving.trajectory.offline import TrajectoryExtractor
from openjiuwen.agent_evolving.trajectory.spans import iter_spans, read_tool_call
from openjiuwen.core.foundation.tool import tool
from openjiuwen.core.session.agent import create_agent_session
from openjiuwen.core.session.tracer.decorator import decorate_tool_with_trace


@tool
def add_numbers(a: int, b: int) -> int:
    """Add two numbers."""
    return a + b


def _manager(session):
    return session.tracer().tracer_agent_span_manager


@pytest.mark.asyncio
async def test_extractor_reads_tool_call_from_real_session() -> None:
    session = create_agent_session()
    _manager(session).retain_payloads()

    await decorate_tool_with_trace(add_numbers, session).invoke({"a": 1, "b": 2})
    spans = list(iter_spans(TrajectoryExtractor().extract(session, case_id="case-1")))

    # The Session's own root span never records an event and is left out.
    assert len(spans) == 1
    call = read_tool_call(spans[0])
    assert call["name"] == "add_numbers"
    assert call["input"] == {"a": 1, "b": 2}
    assert call["output"] == 3


@pytest.mark.asyncio
async def test_session_still_releases_payloads_by_default() -> None:
    session = create_agent_session()

    await decorate_tool_with_trace(add_numbers, session).invoke({"a": 1, "b": 2})

    finished = _manager(session).get_all_spans()[-1]
    assert finished.inputs is None
    assert finished.outputs is None


def test_trainer_forward_returns_trajectory_with_tool_call() -> None:
    class ToolAgent:
        async def invoke(self, inputs, session=None):
            result = await decorate_tool_with_trace(add_numbers, session).invoke({"a": 2, "b": 3})
            return {"output": result}

    evaluator = MagicMock()
    evaluator.batch_evaluate.return_value = []
    trainer = Trainer(updater=MagicMock(), evaluator=evaluator)
    cases = CaseLoader([Case(inputs={"query": "add"}, label={"answer": "5"})])

    _, _, trajectories, _ = trainer.forward(ToolAgent(), cases)

    [span] = list(iter_spans(trajectories[0]))
    call = read_tool_call(span)
    assert call["input"] == {"a": 2, "b": 3}
    assert call["output"] == 5
