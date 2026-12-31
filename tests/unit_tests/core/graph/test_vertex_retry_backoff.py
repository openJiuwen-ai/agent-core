# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for configurable retry_delay and retry_backoff on workflow nodes."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import ValidationError

from openjiuwen.core.graph.pregel import GraphInterrupt
from openjiuwen.core.graph.vertex import Vertex
from openjiuwen.core.session.config.base import Config
from openjiuwen.core.session.internal.workflow import WorkflowSession
from openjiuwen.core.session.state.workflow_state import InMemoryState
from openjiuwen.core.session.tracer.workflow_tracer import TracerWorkflowUtils
from openjiuwen.core.workflow import Workflow
from openjiuwen.core.workflow.base import WorkflowCard
from openjiuwen.core.workflow.components.base import ComponentAbility
from openjiuwen.core.workflow.workflow_config import CompIOConfig, NodeSpec, WorkflowConfig, WorkflowSpec

_BASE_DELAY = 0.5
_FIXED_BACKOFF = 1.0
_EXP_BACKOFF = 2.0
_TIMEOUT_SECONDS = 0.05


class _StubExecutable:
    """Minimal executable stub for driving Vertex retry behavior."""

    def __init__(self):
        self.invoke_fn = AsyncMock(return_value=None)

    async def on_invoke(self, inputs, session=None, **kwargs):
        """Delegate invocation to the configured mock."""
        return await self.invoke_fn(inputs, session=session, **kwargs)

    @staticmethod
    def skip_trace():
        """Indicate tracing is enabled."""
        return False

    @staticmethod
    def graph_invoker():
        """Indicate this stub is not a subgraph."""
        return False

    @staticmethod
    def post_commit():
        """Indicate post-commit is enabled."""
        return True

    @staticmethod
    def component_type():
        """Return empty component type."""
        return ""


def _make_vertex(
    *,
    max_retries: int = 0,
    retry_delay: float = 0.0,
    retry_backoff: float = 1.0,
    timeout: float = -1.0,
):
    """Build an initialized Vertex with a NodeSpec carrying retry delay settings."""
    node_id = "retry_node"
    executable = _StubExecutable()
    vertex = Vertex(node_id, executable=executable)
    session = WorkflowSession(workflow_id="wf_retry")
    config = Config()
    spec = WorkflowSpec(
        comp_configs={
            node_id: NodeSpec(
                io_configs=CompIOConfig(),
                abilities=[ComponentAbility.INVOKE],
                max_retries=max_retries,
                retry_delay=retry_delay,
                retry_backoff=retry_backoff,
                timeout=timeout,
            )
        }
    )
    config.add_workflow_config("wf_retry", WorkflowConfig(card=WorkflowCard(name="wf_retry"), spec=spec))
    session._config = config  # pylint: disable=protected-access
    session._state = InMemoryState()  # pylint: disable=protected-access
    vertex.init(session)
    return vertex, executable


def _patch_tracer():
    """Patch async Workflow tracer hooks to no-ops."""
    methods = (
        "trace_component_begin",
        "trace_component_inputs",
        "trace_component_stream_input",
        "trace_component_outputs",
        "trace_component_stream_output",
        "trace_component_done",
        "trace_workflow_start",
        "trace_workflow_done",
        "trace_component_interactive_inputs",
        "trace",
        "trace_error",
    )
    return [patch.object(TracerWorkflowUtils, name, new_callable=AsyncMock) for name in methods]


class TestNodeRetryBackoff:
    """Tests for NodeSpec validation, Vertex retry sleeping, and Workflow propagation."""

    @staticmethod
    def test_node_spec_retry_delay_and_backoff_validation():
        """NodeSpec defaults preserve immediate retry and reject out-of-range values."""
        default_spec = NodeSpec()
        assert default_spec.retry_delay == 0.0
        assert default_spec.retry_backoff == _FIXED_BACKOFF

        custom_spec = NodeSpec(max_retries=3, retry_delay=_BASE_DELAY, retry_backoff=_EXP_BACKOFF)
        dumped = custom_spec.model_dump()
        restored = NodeSpec.model_validate(dumped)
        assert restored.retry_delay == _BASE_DELAY
        assert restored.retry_backoff == _EXP_BACKOFF

        with pytest.raises(ValidationError):
            NodeSpec(retry_delay=-0.1)
        with pytest.raises(ValidationError):
            NodeSpec(retry_backoff=0.5)

    @pytest.mark.asyncio
    async def test_vertex_retry_immediate_when_delay_is_zero(self):
        """With default retry_delay=0.0, retries do not call asyncio.sleep."""
        vertex, executable = _make_vertex(max_retries=2, retry_delay=0.0, retry_backoff=_EXP_BACKOFF)
        executable.invoke_fn = AsyncMock(side_effect=[RuntimeError("e1"), RuntimeError("e2"), {"ok": True}])

        with patch("openjiuwen.core.graph.vertex.asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
            patches = _patch_tracer()
            for p in patches:
                p.start()
            try:
                await vertex.call()
            finally:
                for p in patches:
                    p.stop()

        assert executable.invoke_fn.call_count == 3
        mock_sleep.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_vertex_retry_fixed_and_exponential_delays(self):
        """Retries sleep with fixed or exponentially backed-off intervals and never after final failure."""
        vertex, executable = _make_vertex(max_retries=3, retry_delay=_BASE_DELAY, retry_backoff=_EXP_BACKOFF)
        executable.invoke_fn = AsyncMock(
            side_effect=[RuntimeError("e1"), RuntimeError("e2"), RuntimeError("e3"), {"ok": True}]
        )

        with patch("openjiuwen.core.graph.vertex.asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
            patches = _patch_tracer()
            for p in patches:
                p.start()
            try:
                await vertex.call()
            finally:
                for p in patches:
                    p.stop()

        assert [call.args[0] for call in mock_sleep.await_args_list] == [0.5, 1.0, 2.0]

        # Fixed delay + exhaustion: 2 retries -> exactly 2 sleeps (never after final attempt).
        fixed_vertex, fixed_exec = _make_vertex(max_retries=2, retry_delay=_BASE_DELAY, retry_backoff=_FIXED_BACKOFF)
        fixed_exec.invoke_fn = AsyncMock(side_effect=RuntimeError("always fails"))

        with patch("openjiuwen.core.graph.vertex.asyncio.sleep", new_callable=AsyncMock) as mock_sleep_fixed:
            patches = _patch_tracer()
            for p in patches:
                p.start()
            try:
                with pytest.raises(Exception):
                    await fixed_vertex.call()
            finally:
                for p in patches:
                    p.stop()

        assert fixed_exec.invoke_fn.call_count == 3
        assert [call.args[0] for call in mock_sleep_fixed.await_args_list] == [0.5, 0.5]

    @pytest.mark.asyncio
    async def test_vertex_timeout_retry_sleeps_and_interrupt_does_not(self):
        """Timeout retries respect retry_delay/retry_backoff, while GraphInterrupt propagates immediately."""
        vertex, executable = _make_vertex(
            max_retries=2,
            retry_delay=_BASE_DELAY,
            retry_backoff=_EXP_BACKOFF,
            timeout=_TIMEOUT_SECONDS,
        )
        executable.invoke_fn = AsyncMock(side_effect=[asyncio.TimeoutError(), asyncio.TimeoutError(), {"ok": True}])

        with patch("openjiuwen.core.graph.vertex.asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
            patches = _patch_tracer()
            for p in patches:
                p.start()
            try:
                await vertex.call()
            finally:
                for p in patches:
                    p.stop()

        assert [call.args[0] for call in mock_sleep.await_args_list] == [0.5, 1.0]

        # GraphInterrupt must never retry or sleep.
        int_vertex, int_exec = _make_vertex(max_retries=2, retry_delay=_BASE_DELAY, retry_backoff=_EXP_BACKOFF)
        int_exec.invoke_fn = AsyncMock(side_effect=GraphInterrupt("pause"))

        with patch("openjiuwen.core.graph.vertex.asyncio.sleep", new_callable=AsyncMock) as mock_sleep_int:
            patches = _patch_tracer()
            for p in patches:
                p.start()
            try:
                with pytest.raises(GraphInterrupt):
                    await int_vertex.call()
            finally:
                for p in patches:
                    p.stop()

        assert int_exec.invoke_fn.call_count == 1
        mock_sleep_int.assert_not_awaited()

    @staticmethod
    def test_workflow_add_workflow_comp_propagates_retry_delay_and_backoff():
        """Workflow.add_workflow_comp stores retry_delay and retry_backoff on the component NodeSpec."""
        workflow = Workflow()
        comp = MagicMock()
        comp.add_component = MagicMock()

        workflow.add_workflow_comp(
            "worker",
            comp,
            max_retries=2,
            retry_delay=_BASE_DELAY,
            retry_backoff=_EXP_BACKOFF,
        )

        node_spec = workflow._internal.config().spec.comp_configs["worker"]  # pylint: disable=protected-access
        assert node_spec.max_retries == 2
        assert node_spec.retry_delay == _BASE_DELAY
        assert node_spec.retry_backoff == _EXP_BACKOFF
