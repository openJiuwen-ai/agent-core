# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

import pytest

from openjiuwen.core.common.constants.constant import INTERACTIVE_INPUT
from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.graph.pregel import TASK_STATUS_INTERRUPT
from openjiuwen.core.graph.store import GraphState, PendingNode
from openjiuwen.core.session import InteractiveInput, NodeSession
from openjiuwen.core.session.checkpointer.jsonl import decode_line
from openjiuwen.core.session.config.base import Config
from openjiuwen.core.session.constants import FORCE_DEL_WORKFLOW_STATE_KEY
from openjiuwen.core.session.internal.agent import AgentSession
from openjiuwen.core.session.internal.workflow import WorkflowSession

pytestmark = pytest.mark.asyncio


def graph_state(ns="wf", step=1, **channels):
    return GraphState(
        ns=ns,
        step=step,
        channel_values=channels or {"x": 1},
        pending_buffer=[],
        pending_node={},
        node_version={"n": step},
    )


def frames(cp, sid="s1"):
    path = cp.options.root / f"{sid}.jsonl"
    out = []
    with open(path, "rb") as handle:
        for raw in handle:
            env = decode_line(raw)
            assert env is not None
            out.append(env)
    return out


def wf_session(sid="s1", wf_id="wf-1", force_delete=False):
    config = Config()
    if force_delete:
        config.set_envs({FORCE_DEL_WORKFLOW_STATE_KEY: True})
    parent = AgentSession(session_id=sid, config=config)
    return WorkflowSession(workflow_id=wf_id, parent=parent, session_id=sid)


def pre_error(exc_info):
    err = exc_info.value
    assert isinstance(err, BaseError)
    assert err.status == StatusCode.CHECKPOINTER_PRE_WORKFLOW_EXECUTION_ERROR


class TestTeam:
    async def test_team_state_roundtrip_across_restart(self, make_cp, kit):
        cp = make_cp()
        session = kit.agent_session(team_id="team-1")
        session.state().update_global({"plan": ["a", "b"], "meta": {"n": 1}})
        await cp.post_agent_team_execute(session)
        await cp.close()

        restarted = make_cp()
        reader = kit.agent_session(team_id="team-1")
        await restarted.pre_agent_team_execute(reader, "user says hi")
        assert reader.state().get_global("plan") == ["a", "b"]
        assert reader.state().get_global("meta") == {"n": 1}
        assert reader.state().get_global(INTERACTIVE_INPUT) == ["user says hi"]

    async def test_team_and_agent_entities_coexist_in_one_session(self, make_cp, kit):
        cp = make_cp()
        team = kit.agent_session(team_id="team-1")
        team.state().update_global({"k": "team"})
        await cp.post_agent_team_execute(team)
        agent = kit.agent_session()
        kit.set_msgs(agent, ["a"])
        await cp.post_agent_execute(agent)
        assert {(f.ns, f.entity_id) for f in frames(cp)} == {("agent-team", "team-1"), ("agent", "agent-1")}

    async def test_pre_team_without_checkpoint_only_injects_inputs(self, make_cp, kit):
        cp = make_cp()
        session = kit.agent_session(team_id="team-1")
        await cp.pre_agent_team_execute(session, "x")
        assert session.state().get_global(INTERACTIVE_INPUT) == ["x"]


class TestGraphStore:
    async def test_save_get_roundtrip_with_restart_and_exception_leaf(self, make_cp):
        cp = make_cp()
        state = graph_state(ns="wf", step=3, a=[1, 2], b={"k": "v"})
        state.pending_node = {"n": PendingNode(node_name="n", status="failed", exception=[RuntimeError("bad")])}
        await cp.graph_store().save("s1", "wf", state)
        await cp.close()

        restarted = make_cp()
        loaded = await restarted.graph_store().get("s1", "wf")
        assert isinstance(loaded, GraphState)
        assert loaded.step == 3 and loaded.channel_values == {"a": [1, 2], "b": {"k": "v"}}
        assert loaded.pending_node["n"].exception[0].args == ("bad",)
        assert await restarted.graph_store().get("s1", "other") is None

    async def test_loaded_state_is_independent_of_the_stored_copy(self, make_cp):
        cp = make_cp()
        await cp.graph_store().save("s1", "wf", graph_state(a=[1]))
        first = await cp.graph_store().get("s1", "wf")
        first.channel_values["a"].append(99)
        assert (await cp.graph_store().get("s1", "wf")).channel_values == {"a": [1]}

    async def test_delete_one_namespace_and_all(self, make_cp):
        cp = make_cp()
        store = cp.graph_store()
        await store.save("s1", "wf1", graph_state(ns="wf1"))
        await store.save("s1", "wf2", graph_state(ns="wf2"))
        await store.delete("s1", "wf1")
        assert await store.get("s1", "wf1") is None and await store.get("s1", "wf2") is not None
        await store.save("s1", "wf3", graph_state(ns="wf3"))
        await store.delete("s1")  # ns=None clears every graph entity of the session
        assert [await store.get("s1", n) for n in ("wf1", "wf2", "wf3")] == [None, None, None]
        tombstones = [(f.ns, f.entity_id) for f in frames(cp) if f.op == "clear"]
        assert tombstones == [("workflow-graph", "wf1"), ("workflow-graph", "wf2"), ("workflow-graph", "wf3")]

    async def test_delete_of_missing_graph_writes_nothing(self, make_cp):
        cp = make_cp()
        await cp.graph_store().save("s1", "wf", graph_state())
        n = len(frames(cp))
        await cp.graph_store().delete("s1", "nope")
        await cp.graph_store().delete("s2", None)
        assert len(frames(cp)) == n

    async def test_unserializable_graph_state_is_skipped_not_raised(self, make_cp):
        cp = make_cp()
        await cp.graph_store().save("s1", "wf", graph_state(fn=lambda: 1))
        assert await cp.graph_store().get("s1", "wf") is None

    @pytest.mark.parametrize("session_id", ["../evil", "a b", ""])
    async def test_invalid_session_id_raises_value_error(self, make_cp, session_id):
        cp = make_cp()
        with pytest.raises(ValueError):
            await cp.graph_store().get(session_id, "wf")
        with pytest.raises(ValueError):
            await cp.graph_store().save(session_id, "wf", graph_state())
        with pytest.raises(ValueError):
            await cp.graph_store().delete(session_id, "wf")


class TestWorkflow:
    async def _interrupted_workflow(self, cp, sid="s1", wf_value="v1"):
        session = wf_session(sid)
        await cp.pre_workflow_execute(session, None)
        session.state().update_and_commit_workflow_state({"wf_key": wf_value})
        await cp.graph_store().save(sid, session.workflow_id(), graph_state(ns=session.workflow_id()))
        await cp.post_workflow_execute(session, {TASK_STATUS_INTERRUPT: {"id": "n"}}, None)
        return session

    async def test_interrupt_saves_and_restart_resumes_with_inputs(self, make_cp):
        cp = make_cp()
        session = await self._interrupted_workflow(cp)
        wf_id = session.workflow_id()
        await cp.close()

        restarted = make_cp()
        user_input = InteractiveInput()
        user_input.update("n", {"answer": 42})
        resumed = wf_session()
        await restarted.pre_workflow_execute(resumed, user_input)
        assert resumed.state().get_workflow_state("wf_key") == "v1"
        assert NodeSession(resumed, "n").state().get(INTERACTIVE_INPUT) == [{"answer": 42}]
        assert (await restarted.graph_store().get("s1", wf_id)) is not None

    async def test_second_non_interactive_run_is_rejected_with_status_code(self, make_cp):
        cp = make_cp()
        await self._interrupted_workflow(cp)
        with pytest.raises(BaseError) as exc_info:
            await cp.pre_workflow_execute(wf_session(), None)
        pre_error(exc_info)

    async def test_force_delete_clears_workflow_and_graph(self, make_cp):
        cp = make_cp()
        session = await self._interrupted_workflow(cp)
        wf_id = session.workflow_id()
        await cp.pre_workflow_execute(wf_session(force_delete=True), None)
        assert await cp.graph_store().get("s1", wf_id) is None
        await cp.pre_workflow_execute(wf_session(), None)  # nothing left, no error
        cleared = {(f.ns, f.entity_id) for f in frames(cp) if f.op == "clear"}
        assert cleared == {("workflow-graph", wf_id), ("workflow", wf_id)}

    async def test_interactive_resume_without_checkpoint_raises_status_code(self, make_cp):
        cp = make_cp()
        user_input = InteractiveInput()
        user_input.update("n", {"a": 1})
        with pytest.raises(BaseError) as exc_info:
            await cp.pre_workflow_execute(wf_session(), user_input)
        pre_error(exc_info)

    async def test_interactive_resume_with_workflow_state_but_no_graph_raises(self, make_cp):
        cp = make_cp()
        session = wf_session()
        session.state().update_and_commit_workflow_state({"k": "v"})
        await cp.post_workflow_execute(session, {TASK_STATUS_INTERRUPT: {"id": "n"}}, None)
        user_input = InteractiveInput()
        user_input.update("n", {"a": 1})
        with pytest.raises(BaseError) as exc_info:
            await cp.pre_workflow_execute(wf_session(), user_input)
        pre_error(exc_info)

    async def test_completion_clears_both_entities(self, make_cp):
        cp = make_cp()
        session = await self._interrupted_workflow(cp)
        wf_id = session.workflow_id()
        await cp.post_workflow_execute(session, {}, None)
        assert await cp.graph_store().get("s1", wf_id) is None
        await cp.pre_workflow_execute(wf_session(), None)  # no checkpoint left
        assert await cp.session_exists("s1") is False

    async def test_exception_saves_state_then_reraises_the_original(self, make_cp):
        cp = make_cp()
        session = wf_session()
        session.state().update_and_commit_workflow_state({"k": "v"})
        boom = RuntimeError("workflow exploded")
        with pytest.raises(RuntimeError, match="workflow exploded"):
            await cp.post_workflow_execute(session, None, boom)
        with pytest.raises(BaseError) as exc_info:  # the saved state now blocks a fresh non-interactive run
            await cp.pre_workflow_execute(wf_session(), None)
        pre_error(exc_info)

    async def test_workflow_updates_are_persisted_and_restored(self, make_cp):
        cp = make_cp()
        session = wf_session()
        session.state().update_and_commit_workflow_state({"k": "v"})
        await cp.graph_store().save("s1", session.workflow_id(), graph_state(ns=session.workflow_id()))
        saved_updates = session.state().get_updates()
        await cp.post_workflow_execute(session, {TASK_STATUS_INTERRUPT: {"id": "n"}}, None)
        await cp.close()

        restarted = make_cp()
        user_input = InteractiveInput()
        user_input.update("n", {"a": 1})
        resumed = wf_session()
        await restarted.pre_workflow_execute(resumed, user_input)
        assert resumed.state().get_updates() == saved_updates
