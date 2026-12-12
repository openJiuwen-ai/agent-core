# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

import pytest

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.session import WorkflowSession
from openjiuwen.core.workflow import Input, Output, WorkflowComponent, create_workflow_session
from openjiuwen.core.workflow._workflow import execute_single_component
from openjiuwen.core.workflow.components import Session

pytestmark = pytest.mark.asyncio


class ExplodingComponent(WorkflowComponent):
    async def invoke(self, inputs: Input, session: Session, context) -> Output:
        raise RuntimeError("component exploded")


class SpyCheckpointer:
    """Records pre/post workflow execute calls for assertions."""

    def __init__(self):
        self.post_calls = []

    async def pre_workflow_execute(self, session, inputs):
        return None

    async def post_workflow_execute(self, session, result, exception):
        self.post_calls.append({"session": session, "result": result, "exception": exception})
        return None


async def test_single_component_failure_records_exception_in_checkpoint(monkeypatch):
    """A component failure must reach post_workflow_execute as a non-None
    exception instead of being checkpointed as a normal completion.

    Bug: in execute_single_component, only GraphInterrupt set ``exception``;
    a plain component error propagated through the finally block with
    ``exception=None``, so the checkpointer ran its "workflow completed"
    branch (delete persistent state / clear storage) — the failure was
    recorded as a success.
    """
    spy = SpyCheckpointer()
    monkeypatch.setattr(WorkflowSession, "checkpointer", lambda self: spy)

    # Vertex.call wraps a plain component exception into a framework
    # ExecutionError (BaseError subclass) with the original error as cause,
    # so the caller sees BaseError with "component exploded" in its message.
    with pytest.raises(BaseError, match="component exploded"):
        await execute_single_component(
            component_id="failing_checkpoint_component",
            session=create_workflow_session(session_id="failing-checkpoint"),
            executor=ExplodingComponent(),
            inputs={"a": "input"},
            inputs_schema={"a": "${a}"},
        )

    assert spy.post_calls, "post_workflow_execute should have been called"
    recorded_exception = spy.post_calls[0]["exception"]
    assert recorded_exception is not None, (
        "component failure must not be checkpointed as a normal completion "
        "(exception=None)"
    )
    assert isinstance(recorded_exception, BaseError)
