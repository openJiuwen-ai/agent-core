# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""End-to-end tests for ``AgentArtsCheckpointer`` (mock remote + real checkpoint flows).

All inputs come from real checkpointer lifecycles (real ``AgentSession``, real
``UserMessage`` / ``AssistantMessage`` / ``ToolMessage`` contexts, real diff /
replay), covering: rebuild from ``session_id`` + config alone after sandbox
destruction, cross-step / snapshot recovery, workflow / graph domains, release
semantics, remote failures without silent degradation, and behavioral parity
with the local ``JsonlCheckpointer``.
"""

import pytest

from openjiuwen.core.foundation.llm.schema.message import (
    AssistantMessage,
    ToolMessage,
    UserMessage,
)
from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall
from openjiuwen.core.graph.pregel import TASK_STATUS_INTERRUPT
from openjiuwen.core.graph.store import GraphState
from openjiuwen.core.session.checkpointer.jsonl import JsonlCheckpointer, JsonlCheckpointerOptions
from openjiuwen.core.session.checkpointer.step_storage import StepResume
from openjiuwen.extensions.checkpointer.agentarts.engine import AgentArtsEngineError
from openjiuwen.extensions.checkpointer.agentarts.message_codec import decode_frame, remote_session_id

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]  # real localhost socket (testing.md layering)


def _wf_session(sid="s2", wf_id="wf-1"):
    from openjiuwen.core.session.config.base import Config
    from openjiuwen.core.session.internal.agent import AgentSession
    from openjiuwen.core.session.internal.workflow import WorkflowSession

    parent = AgentSession(session_id=sid, config=Config())
    return WorkflowSession(workflow_id=wf_id, parent=parent, session_id=sid)


class TestDestroyAndRebuild:
    async def test_rebuild_from_remote_with_session_id_only(self, make_arts_cp, kit):
        """Sandbox destruction scenario: the process vanishes; rebuild from the remote with session_id + config only."""
        writer_cp = make_arts_cp()
        writer = kit.agent_session()
        await writer_cp.pre_agent_execute(writer, None)
        assert writer_cp.begin_agent_steps(writer) is None
        kit.set_messages(writer, [UserMessage(content="q"), AssistantMessage(content="a1")])
        await writer_cp.save_agent_step(writer, 0, query="q")
        kit.set_messages(
            writer, [UserMessage(content="q"), AssistantMessage(content="a1"), AssistantMessage(content="a2")]
        )
        await writer_cp.save_agent_step(writer, 1, query="q")
        await writer_cp.end_agent_steps(writer, interrupted=False)  # real harness teardown: writes final
        await writer_cp.close()

        # "New sandbox": a brand-new checkpointer instance and HTTP client
        reader_cp = make_arts_cp()
        reader = kit.agent_session()
        await reader_cp.pre_agent_execute(reader, None)
        messages = kit.contents(reader)
        assert [m.content for m in messages] == ["q", "a1", "a2"]
        assert reader_cp.peek_agent_step_resume(reader) is None  # final already written: no resume
        await reader_cp.close()

    async def test_resume_point_survives_rebuild(self, make_arts_cp, kit):
        cp = make_arts_cp()
        writer = kit.agent_session()
        await cp.pre_agent_execute(writer, None)
        cp.begin_agent_steps(writer)
        kit.set_messages(writer, [UserMessage(content="q"), AssistantMessage(content="a1")])
        await cp.save_agent_step(writer, 0, query="q")
        await cp.close()  # destroyed mid-way (no final)

        rebuilt = make_arts_cp()
        reader = kit.agent_session()
        await rebuilt.pre_agent_execute(reader, None)
        assert rebuilt.peek_agent_step_resume(reader) == StepResume(iteration=0, query="q")
        assert rebuilt.begin_agent_steps(reader) == StepResume(iteration=0, query="q")
        await rebuilt.close()

    async def test_tool_dialog_roundtrips_with_projection(self, make_arts_cp, kit, mock_server):
        call = ToolCall(id="call-1", type="function", name="search", arguments='{"query": "agentarts"}')
        writer = kit.agent_session()
        cp = make_arts_cp()
        await cp.pre_agent_execute(writer, None)
        cp.begin_agent_steps(writer)
        kit.set_messages(
            writer,
            [
                UserMessage(content="帮我搜索"),
                AssistantMessage(content="正在调用工具", tool_calls=[call]),
                ToolMessage(content="搜索结果", tool_call_id="call-1"),
            ],
        )
        await cp.save_agent_step(writer, 0, query="帮我搜索")
        # Single-message delta (appending the final summary): this frame is projected by role into native parts
        kit.set_messages(
            writer,
            [
                UserMessage(content="帮我搜索"),
                AssistantMessage(content="正在调用工具", tool_calls=[call]),
                ToolMessage(content="搜索结果", tool_call_id="call-1"),
                AssistantMessage(content="总结完成"),
            ],
        )
        await cp.save_agent_step(writer, 1, query="帮我搜索")
        await cp.end_agent_steps(writer, interrupted=False)

        # At least one delta row contains the conversation projection.
        rows = mock_server.server_rows(remote_session_id("s1"))
        projected = [
            r for r in rows
            if r["parts"] and r["parts"][0].get("type") in ("text", "tool_call", "tool_result")
        ]
        assert projected, [r["parts"][0] for r in rows]

        await cp.close()
        rebuilt = make_arts_cp()
        reader = kit.agent_session()
        await rebuilt.pre_agent_execute(reader, None)
        restored = kit.contents(reader)
        assert [m.content for m in restored] == ["帮我搜索", "正在调用工具", "搜索结果", "总结完成"]
        tool_calls = restored[1].tool_calls
        assert tool_calls[0].id == "call-1" and tool_calls[0].name == "search"
        assert tool_calls[0].arguments == '{"query": "agentarts"}'
        assert restored[2].tool_call_id == "call-1"
        await rebuilt.close()


class TestRotationAcrossSnapshot:
    async def test_steps_across_snapshot_frames(self, make_arts_cp, kit, mock_server):
        cp = make_arts_cp(max_segment_events=2)  # force a snapshot baseline every two frames
        writer = kit.agent_session()
        await cp.pre_agent_execute(writer, None)
        cp.begin_agent_steps(writer)
        for i in range(6):
            kit.set_messages(
                writer,
                [UserMessage(content="q")] + [AssistantMessage(content=f"a{j}") for j in range(i + 1)],
            )
            await cp.save_agent_step(writer, i, query="q")
        await cp.end_agent_steps(writer, interrupted=False)
        await cp.close()

        rows = mock_server.server_rows(remote_session_id("s1"))
        ops = [decode_frame(r).op for r in rows]
        assert "snapshot" in ops  # rotation actually happened
        assert ops[-1] == "final"

        rebuilt = make_arts_cp(max_segment_events=2)
        reader = kit.agent_session()
        await rebuilt.pre_agent_execute(reader, None)
        assert [m.content for m in kit.contents(reader)] == ["q"] + [f"a{j}" for j in range(6)]
        await rebuilt.close()

    async def test_workflow_and_graph_domains_roundtrip(self, make_arts_cp):
        cp = make_arts_cp()
        from openjiuwen.core.graph.pregel.base import TriggerMessage
        from openjiuwen.core.graph.store.base import PendingNode

        # Graph snapshots go through the workflow-graph domain (graph_store is the public entry point)
        state = GraphState(
            ns="wf-1", step=3, channel_values={"x": 42}, pending_buffer=[], pending_node={}, node_version={"n": 3}
        )
        state.pending_buffer.append(TriggerMessage("a", "b", {"count": 1}))
        state.pending_node["b"] = PendingNode("b", "waiting")
        # Failed node: the exception list holds real exception objects (not JSON
        # serializable; remote payload validation rejects pickle leaves — they
        # must be sanitized into serializable entries)
        state.pending_node["failed"] = PendingNode(
            "failed", "error", [ValueError("boom: bad input"), KeyError("missing-key")]
        )
        await cp.graph_store().save("s2", "wf-1", state)
        # Workflow's own state: saved by post_workflow_execute when the interrupt completes
        session = _wf_session(sid="s2", wf_id="wf-1")
        session.state().update({"node_a": "running"})
        await cp.post_workflow_execute(session, {TASK_STATUS_INTERRUPT: True}, None)
        await cp.close()

        rebuilt = make_arts_cp()
        restored = await rebuilt.graph_store().get("s2", "wf-1")
        assert restored is not None
        assert isinstance(restored.pending_buffer[0], TriggerMessage)
        assert restored.pending_buffer[0].payload == {"count": 1}
        # The waiting node is restored as-is (no exceptions)
        assert restored.pending_node["b"] == state.pending_node["b"]
        # Failed node: exceptions are restored as RuntimeError carrying type + text
        failed = restored.pending_node["failed"]
        assert failed.node_name == "failed" and failed.status == "error"
        assert len(failed.exception) == 2
        assert isinstance(failed.exception[0], RuntimeError)
        assert "ValueError" in str(failed.exception[0]) and "boom: bad input" in str(failed.exception[0])
        assert "KeyError" in str(failed.exception[1]) and "missing-key" in str(failed.exception[1])
        assert restored.channel_values == {"x": 42} and restored.step == 3
        async with rebuilt._session("s2") as handle:
            from openjiuwen.core.session.checkpointer.jsonl.serde import from_json_safe

            snapshot = handle.entities.get(("workflow", "wf-1")).snapshot
            state = from_json_safe(snapshot)["state"]
            assert isinstance(state, dict) and state  # workflow state has been persisted
        await rebuilt.close()


class TestReleaseAndExists:
    async def test_session_exists_reflects_remote_state(self, make_arts_cp, kit):
        cp = make_arts_cp()
        assert await cp.session_exists("s1") is False  # no remote Session yet: probing does not create one
        writer = kit.agent_session()
        await cp.pre_agent_execute(writer, None)
        cp.begin_agent_steps(writer)
        kit.set_messages(writer, [UserMessage(content="q")])
        await cp.save_agent_step(writer, 0, query="q")
        await cp.close()

        probe = make_arts_cp()
        assert await probe.session_exists("s1") is True
        await probe.close()

    async def test_release_session_deletes_remote(self, make_arts_cp, kit, mock_server):
        cp = make_arts_cp()
        writer = kit.agent_session()
        await cp.pre_agent_execute(writer, None)
        cp.begin_agent_steps(writer)
        kit.set_messages(writer, [UserMessage(content="q")])
        await cp.save_agent_step(writer, 0, query="q")
        await cp.release("s1")
        await cp.close()
        rid = remote_session_id("s1")
        assert rid not in mock_server.sessions or mock_server.sessions[rid].deleted
        probe = make_arts_cp()
        assert await probe.session_exists("s1") is False
        await probe.close()

    async def test_release_agent_tombstones_single_entity(self, make_arts_cp, kit, mock_server):
        cp = make_arts_cp()
        writer = kit.agent_session()
        await cp.pre_agent_execute(writer, None)
        cp.begin_agent_steps(writer)
        kit.set_messages(writer, [UserMessage(content="q")])
        await cp.save_agent_step(writer, 0, query="q")
        await cp.release("s1", "agent-1")
        await cp.close()

        probe = make_arts_cp()
        assert await probe.session_exists("s1") is False  # the only entity was cleared
        rows = mock_server.server_rows(remote_session_id("s1"))
        assert decode_frame(rows[-1]).op == "clear"
        await probe.close()

    async def test_release_agent_on_never_written_session_creates_no_remote(self, make_arts_cp, mock_server):
        """Release a never-written session: must not leave an empty Session on the remote (PR4844 review)."""
        cp = make_arts_cp()
        await cp.release("never-written", "agent-1")
        await cp.close()
        rid = remote_session_id("never-written")
        assert rid not in mock_server.sessions  # no remote Session created
        probe = make_arts_cp()
        assert await probe.session_exists("never-written") is False
        await probe.close()


class TestRemoteFailuresAreLoud:
    async def test_save_agent_step_raises_when_remote_down(self, make_arts_cp, kit, mock_server):
        cp = make_arts_cp()
        writer = kit.agent_session()
        await cp.pre_agent_execute(writer, None)
        cp.begin_agent_steps(writer)
        kit.set_messages(writer, [UserMessage(content="q")])
        mock_server.fail_next_appends = 99
        with pytest.raises(AgentArtsEngineError):
            await cp.save_agent_step(writer, 0, query="q")
        await cp.close()

    async def test_post_agent_execute_reraises_engine_errors(self, make_arts_cp, kit, mock_server):
        """Remote failures must not be swallowed by post_agent_execute's ordinary I/O tolerance path."""
        cp = make_arts_cp()
        writer = kit.agent_session()
        await cp.pre_agent_execute(writer, None)
        cp.begin_agent_steps(writer)
        kit.set_messages(writer, [UserMessage(content="q")])
        await cp.save_agent_step(writer, 0, query="q")
        await cp.end_agent_steps(writer, interrupted=False)  # idle + final baseline
        kit.set_messages(writer, [UserMessage(content="q"), AssistantMessage(content="a")])
        mock_server.fail_next_appends = 99
        with pytest.raises(AgentArtsEngineError):
            await cp.post_agent_execute(writer)  # idle + diff → must write to the remote and fail
        await cp.close()

    async def test_restore_failure_propagates(self, make_arts_cp, kit, mock_server):
        cp = make_arts_cp()
        writer = kit.agent_session()
        await cp.pre_agent_execute(writer, None)
        cp.begin_agent_steps(writer)
        kit.set_messages(writer, [UserMessage(content="q")])
        await cp.save_agent_step(writer, 0, query="q")
        await cp.close()

        mock_server.corrupt_row_offsets = {0}
        broken = make_arts_cp()
        reader = kit.agent_session()
        with pytest.raises(Exception):
            await broken.pre_agent_execute(reader, None)
        await broken.close()


class TestParityWithLocalJsonl:
    async def test_same_lifecycle_yields_same_replayed_state(self, make_arts_cp, kit, tmp_path):
        """Same operation sequence: remote agentarts and local jsonl recover the same message history."""
        messages = [
            UserMessage(content="问题"),
            AssistantMessage(
                content="回答",
                tool_calls=[ToolCall(id="call-1", type="function", name="t", arguments="{}")],
            ),
            ToolMessage(content="ok", tool_call_id="call-1"),
        ]

        async def run_lifecycle(cp, rebuild_factory):
            session = kit.agent_session()
            await cp.pre_agent_execute(session, None)
            cp.begin_agent_steps(session)
            kit.set_messages(session, messages[:2])
            await cp.save_agent_step(session, 0, query="问题")
            kit.set_messages(session, messages)
            await cp.save_agent_step(session, 1, query="问题")
            kit.set_messages(session, messages + [AssistantMessage(content="done")])
            await cp.post_agent_execute(session)
            await cp.close()

            reader_session = kit.agent_session()
            rebuilt = rebuild_factory()
            await rebuilt.pre_agent_execute(reader_session, None)
            await rebuilt.close()
            return reader_session

        arts_reader = await run_lifecycle(
            make_arts_cp(),
            lambda: make_arts_cp(),
        )
        local_reader = await run_lifecycle(
            JsonlCheckpointer(JsonlCheckpointerOptions.from_conf({"root": str(tmp_path / "l"), "fsync": False})),
            lambda: JsonlCheckpointer(
                JsonlCheckpointerOptions.from_conf({"root": str(tmp_path / "l"), "fsync": False})
            ),
        )

        a_messages = kit.contents(arts_reader)
        l_messages = kit.contents(local_reader)
        assert [type(m).__name__ for m in a_messages] == [type(m).__name__ for m in l_messages]
        assert [m.content for m in a_messages] == [m.content for m in l_messages]
        assert a_messages[1].tool_calls[0].id == l_messages[1].tool_calls[0].id == "call-1"
        assert a_messages[2].tool_call_id == l_messages[2].tool_call_id == "call-1"


class TestExtractEnabledOption:
    def test_extract_enabled_defaults_false_and_validates_type(self):
        from openjiuwen.extensions.checkpointer.agentarts.checkpointer import AgentArtsCheckpointerOptions

        opts = AgentArtsCheckpointerOptions.from_conf(
            {"base_url": "https://x", "space_id": "sp", "api_key": "k"}
        )
        assert opts.extract_enabled is False
        opts = AgentArtsCheckpointerOptions.from_conf(
            {"base_url": "https://x", "space_id": "sp", "api_key": "k", "extract_enabled": True}
        )
        assert opts.extract_enabled is True
        with pytest.raises(ValueError, match="extract_enabled"):
            AgentArtsCheckpointerOptions.from_conf(
                {"base_url": "https://x", "space_id": "sp", "api_key": "k", "extract_enabled": "on"}
            )
