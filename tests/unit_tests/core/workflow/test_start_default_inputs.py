# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Regression tests for Start() input forwarding when inputs_schema is omitted (#3454)."""

import pytest

from openjiuwen.core.context_engine import ModelContext
from openjiuwen.core.graph.executable import Input, Output
from openjiuwen.core.session.state.workflow_state import InMemoryState
from openjiuwen.core.session.stream import BaseStreamMode
from openjiuwen.core.workflow import (
    BranchComponent,
    BranchRouter,
    End,
    Start,
    Workflow,
    WorkflowCard,
    WorkflowComponent,
    WorkflowExecutionState,
    create_workflow_session,
)
from openjiuwen.core.workflow.components import Session
from openjiuwen.core.workflow.components.flow.workflow_comp import SubWorkflowComponent

pytestmark = pytest.mark.asyncio


class EchoComponent(WorkflowComponent):
    """Echo its batch inputs back as outputs."""

    async def invoke(self, inputs: Input, session: Session, context: ModelContext) -> Output:
        return inputs


async def test_start_without_inputs_schema_forwards_referenced_fields():
    """Exact reproduction from issue #3454: `${start.msg}` resolves without Start inputs_schema."""
    wf = Workflow(card=WorkflowCard(id="repro", name="repro", description="repro", version="0.1.0"))
    wf.set_start_comp("start", Start())
    wf.set_end_comp("end", End(), inputs_schema={"msg": "${start.msg}"})
    wf.add_connection("start", "end")

    res = await wf.invoke(inputs={"msg": "hello"}, session=create_workflow_session(session_id="repro-1"))
    assert res.state == WorkflowExecutionState.COMPLETED
    assert res.result == {"output": {"msg": "hello"}}


async def test_start_without_inputs_schema_supports_nested_and_indexed_paths():
    """Nested dict and list index references like `${start.user.name}` and `${start.items[1]}` resolve."""
    wf = Workflow(card=WorkflowCard(id="nested_repro", name="nested", version="0.1.0"))
    wf.set_start_comp("start", Start())
    wf.set_end_comp(
        "end",
        End(),
        inputs_schema={
            "user_name": "${start.user.name}",
            "second_item": "${start.items[1]}",
        },
    )
    wf.add_connection("start", "end")

    res = await wf.invoke(
        inputs={"user": {"name": "Alice"}, "items": ["first", "second"]},
        session=create_workflow_session(session_id="nested-1"),
    )
    assert res.result == {"output": {"user_name": "Alice", "second_item": "second"}}


async def test_start_without_inputs_schema_supports_whole_node_reference():
    """Whole-node `${start}` reference receives all top-level workflow inputs."""
    wf = Workflow(card=WorkflowCard(id="whole_repro", name="whole", version="0.1.0"))
    wf.set_start_comp("start", Start())
    wf.set_end_comp("end", End(), inputs_schema={"payload": "${start}"})
    wf.add_connection("start", "end")

    res = await wf.invoke(
        inputs={"msg": "hello", "count": 3},
        session=create_workflow_session(session_id="whole-1"),
    )
    assert res.result == {"output": {"payload": {"msg": "hello", "count": 3}}}


async def test_start_without_inputs_schema_works_with_branch_router_and_branch_component():
    """BranchRouter and BranchComponent expressions referencing `${start.route}` resolve properly."""
    wf = Workflow(card=WorkflowCard(id="branch_router_wf", name="branch_router", version="0.1.0"))
    wf.set_start_comp("start", Start())
    router = BranchRouter()
    router.add_branch("${start.route} == 'A'", "node_a", "branch_a")
    router.add_branch("${start.route} == 'B'", "node_b", "branch_b")
    wf.add_conditional_connection("start", router)
    wf.add_workflow_comp("node_a", EchoComponent(), inputs_schema={"picked": "A", "msg": "${start.msg}"})
    wf.add_workflow_comp("node_b", EchoComponent(), inputs_schema={"picked": "B", "msg": "${start.msg}"})
    wf.set_end_comp(
        "end",
        End(),
        inputs_schema={"a": "${node_a.picked}", "b": "${node_b.picked}", "msg_a": "${node_a.msg}"},
    )
    wf.add_connection("node_a", "end")
    wf.add_connection("node_b", "end")

    res = await wf.invoke(
        inputs={"route": "A", "msg": "hi"},
        session=create_workflow_session(session_id="branch-router-1"),
    )
    assert res.result == {"output": {"a": "A", "msg_a": "hi"}}

    wf2 = Workflow(card=WorkflowCard(id="branch_comp_wf", name="branch_comp", version="0.1.0"))
    wf2.set_start_comp("start", Start())
    branch = BranchComponent()
    branch.add_branch("${start.flag} == 1", "left", "left_branch")
    branch.add_branch("${start.flag} == 2", "right", "right_branch")
    wf2.add_workflow_comp("branch", branch)
    wf2.add_workflow_comp("left", EchoComponent(), inputs_schema={"side": "left"})
    wf2.add_workflow_comp("right", EchoComponent(), inputs_schema={"side": "right"})
    wf2.set_end_comp("end", End(), inputs_schema={"left": "${left.side}", "right": "${right.side}"})
    wf2.add_connection("start", "branch")
    wf2.add_connection("left", "end")
    wf2.add_connection("right", "end")

    res2 = await wf2.invoke(inputs={"flag": 2}, session=create_workflow_session(session_id="branch-comp-1"))
    assert res2.result == {"output": {"right": "right"}}


async def test_start_without_inputs_schema_works_in_sub_workflow_and_isolates_scope():
    """Sub-workflow Start() without inputs_schema forwards only sub-workflow inputs."""
    sub_wf = Workflow(card=WorkflowCard(id="sub_wf", name="sub", version="0.1.0"))
    sub_wf.set_start_comp("start", Start())
    sub_wf.add_workflow_comp("echo", EchoComponent(), inputs_schema={"val": "${start.inner}", "all": "${start}"})
    sub_wf.set_end_comp("end", End(), inputs_schema={"val": "${echo.val}", "all": "${echo.all}"})
    sub_wf.add_connection("start", "echo")
    sub_wf.add_connection("echo", "end")

    main_wf = Workflow(card=WorkflowCard(id="main_wf", name="main", version="0.1.0"))
    main_wf.set_start_comp("start", Start())
    main_wf.add_workflow_comp("sub", SubWorkflowComponent(sub_wf), inputs_schema={"inner": "${start.outer}"})
    main_wf.set_end_comp(
        "end",
        End(),
        inputs_schema={"val": "${sub.output.val}", "sub_all": "${sub.output.all}"},
    )
    main_wf.add_connection("start", "sub")
    main_wf.add_connection("sub", "end")

    res = await main_wf.invoke(
        inputs={"outer": "scoped-value", "parent_only": "must-not-leak"},
        session=create_workflow_session(session_id="sub-1"),
    )
    assert res.result == {
        "output": {
            "val": "scoped-value",
            "sub_all": {"inner": "scoped-value"},
        }
    }


async def test_start_explicit_inputs_schema_and_empty_schema_remain_respected():
    """Explicit inputs_schema (including empty `{}`) is never overridden by auto-inference."""
    wf_empty = Workflow(card=WorkflowCard(id="explicit_empty", name="explicit_empty", version="0.1.0"))
    wf_empty.set_start_comp("start", Start(), inputs_schema={})
    wf_empty.set_end_comp("end", End(), inputs_schema={"msg": "${start.msg}"})
    wf_empty.add_connection("start", "end")

    res_empty = await wf_empty.invoke(inputs={"msg": "hello"}, session=create_workflow_session(session_id="exp-1"))
    assert res_empty.result == {"output": {}}

    wf_renamed = Workflow(card=WorkflowCard(id="explicit_renamed", name="explicit_renamed", version="0.1.0"))
    wf_renamed.set_start_comp("start", Start(), inputs_schema={"alias": "${raw_msg}"})
    wf_renamed.set_end_comp("end", End(), inputs_schema={"msg": "${start.alias}"})
    wf_renamed.add_connection("start", "end")

    res_renamed = await wf_renamed.invoke(
        inputs={"raw_msg": "mapped"},
        session=create_workflow_session(session_id="exp-2"),
    )
    assert res_renamed.result == {"output": {"msg": "mapped"}}


async def test_start_without_inputs_schema_respects_outputs_schema_and_streaming():
    """Start() with outputs_schema or workflow.stream() forwards referenced fields cleanly."""
    wf = Workflow(card=WorkflowCard(id="out_schema_wf", name="out_schema", version="0.1.0"))
    wf.set_start_comp("start", Start(), outputs_schema={"greeting": "${msg}"})
    wf.set_end_comp("end", End({"responseTemplate": "{{g}}"}), inputs_schema={"g": "${start.greeting}"})
    wf.add_connection("start", "end")

    chunks = []
    async for chunk in wf.stream(
        inputs={"msg": "hello stream"},
        session=create_workflow_session(session_id="stream-1"),
        stream_modes=[BaseStreamMode.OUTPUT],
    ):
        chunks.append(chunk)

    assert any(getattr(c, "payload", None) == {"response": "hello stream"} for c in chunks)


async def test_user_inputs_scope_does_not_fallback_to_io_state_and_persists_in_snapshot():
    """Missing scope returns None instead of leaking io_state; checkpoint state restores user_inputs."""
    wf_state = InMemoryState()
    node_state = wf_state.create_node_state("start", "")
    # Node output committed without commit_user_inputs must NOT leak through get_user_inputs()
    other_node = wf_state.create_node_state("worker", "")
    other_node.set_outputs({"worker_output": "should-not-leak"})
    other_node.commit()
    assert node_state.get_user_inputs() is None

    # After commit_user_inputs, get_state / set_state round-trip preserves scoped inputs
    wf_state.commit_user_inputs({"msg": "checkpointed"})
    snapshot = wf_state.get_state()

    restored = InMemoryState()
    restored_start = restored.create_node_state("start", "")
    restored.set_state(snapshot)
    assert restored_start.get_user_inputs() == {"msg": "checkpointed"}

    # Missing nested scope still returns None instead of leaking parent outputs
    nested_start = restored.create_node_state("sub.start", "sub")
    assert nested_start.get_user_inputs() is None


async def test_explicit_inputs_schema_resets_passthrough_flag():
    """Explicit inputs_schema resets any stale vertex.passthrough_user_inputs flag."""
    wf = Workflow(card=WorkflowCard(id="reset_flag_wf", name="reset_flag", version="0.1.0"))
    wf.set_start_comp("start", Start(), inputs_schema={"a": "${a}"})
    wf.set_end_comp("end", End(), inputs_schema={"a": "${start.a}"})
    wf.add_connection("start", "end")

    vertex = wf._internal._graph.get_nodes()["start"]
    vertex.passthrough_user_inputs = True
    wf._internal.auto_complete_abilities()
    assert vertex.passthrough_user_inputs is False
