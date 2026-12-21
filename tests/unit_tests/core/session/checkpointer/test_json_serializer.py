# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

from collections import defaultdict
import json
import sqlite3
from unittest.mock import Mock

import pytest
from pydantic import BaseModel

from openjiuwen.core.common.constants.constant import INTERACTIVE_INPUT
from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.foundation.llm.schema.message import (
    AssistantMessage,
    ToolMessage,
    UserMessage,
)
from openjiuwen.core.graph.pregel.base import BarrierMessage, Message, TriggerMessage
from openjiuwen.core.graph.store import (
    GraphState,
    JsonSerializer,
    PendingNode,
    PickleSerializer,
    Serializer,
    create_serializer,
)
from openjiuwen.core.session import InteractiveInput
from openjiuwen.core.session.checkpointer.persistence import (
    AgentStorage,
    AgentTeamStorage,
    GraphStore,
    PersistenceCheckpointer,
    PersistenceCheckpointerProvider,
    WorkflowStorage,
)
from openjiuwen.core.session.checkpointer.step_storage import AgentStepStorage
from openjiuwen.core.session.config.base import Config
from openjiuwen.core.session.internal.agent import AgentSession
from openjiuwen.core.session.internal.agent_team import AgentTeamSession
from openjiuwen.core.session.internal.workflow import WorkflowSession
from openjiuwen.core.session.state.agent_state import StateCollection
from tests.unit_tests.core.session.checkpointer.test_persistence_storage import MockKVStore


def test_create_serializer_json_roundtrip_and_type_isolation():
    serde = create_serializer("json")
    assert isinstance(serde, JsonSerializer)

    payload = {
        "stage": "clarify",
        "topic": "来路状态机",
        "counts": [1, 2, 3],
        "nested": {"ok": True, "score": 0.95, "note": None},
    }
    dump_type, raw_bytes = serde.dumps_typed(payload)
    assert dump_type == "json"
    assert isinstance(raw_bytes, bytes)
    assert json.loads(raw_bytes.decode("utf-8")) == payload

    assert serde.loads_typed((dump_type, raw_bytes)) == payload
    assert serde.loads_typed((dump_type, raw_bytes.decode("utf-8"))) == payload
    # Mismatched dump_type must be rejected safely without unpickling
    assert serde.loads_typed(("pickle", b"not-a-pickle")) is None
    assert serde.loads_typed(None) is None


@pytest.mark.asyncio
async def test_agent_and_team_storage_json_roundtrip():
    kv_store = MockKVStore()
    storage = AgentStorage(kv_store, serializer="json")
    session = AgentSession(session_id="s-json-agent", config=Config())
    session.agent_id = Mock(return_value="agent-json")
    session.state().update({"user": "小王", "turn": 3, "flags": ["a", "b"]})
    session.state().update_global({"shared_key": "shared_val"})

    assert await storage.save(session) is True
    assert await storage.exists(session) is True

    dump_types = [v for k, v in kv_store._store.items() if k.endswith("dump_type")]
    blobs = [v for k, v in kv_store._store.items() if k.endswith("agent_state_blobs")]
    assert dump_types == ["json"]
    assert len(blobs) == 1 and isinstance(blobs[0], str)
    assert json.loads(blobs[0])["agent_state"]["user"] == "小王"

    recovered = AgentSession(session_id="s-json-agent", config=Config())
    recovered.agent_id = Mock(return_value="agent-json")
    await storage.recover(recovered)
    assert recovered.state().get("user") == "小王"
    assert recovered.state().get("turn") == 3
    assert recovered.state().get("flags") == ["a", "b"]
    assert recovered.state().get_global("shared_key") == "shared_val"

    # AgentTeamStorage with JSON serializer
    team_storage = AgentTeamStorage(kv_store, serializer="json")
    team_session = AgentTeamSession(session_id="s-json-team", team_id="team-json", config=Config())
    team_session.state().update_global({"mission": "路由审计", "step": 2})
    assert await team_storage.save(team_session) is True

    recovered_team = AgentTeamSession(session_id="s-json-team", team_id="team-json", config=Config())
    recovered_team.state = Mock(return_value=StateCollection())
    await team_storage.recover(recovered_team)
    assert recovered_team.state().get_global("mission") == "路由审计"
    assert recovered_team.state().get_global("step") == 2


@pytest.mark.asyncio
async def test_workflow_and_graph_store_json_roundtrip_with_real_messages_and_defaultdict():
    kv_store = MockKVStore()
    wf_storage = WorkflowStorage(kv_store, serializer="json")
    parent = AgentSession(session_id="s-json-wf", config=Config())
    wf_session = WorkflowSession(workflow_id="wf-json", parent=parent, session_id="s-json-wf")
    wf_session.state().update({"step": "review", "items": [10, 20]})
    wf_session.state().commit()

    await wf_storage.save(wf_session)
    assert await wf_storage.exists(wf_session) is True

    recovered_parent = AgentSession(session_id="s-json-wf", config=Config())
    recovered_wf = WorkflowSession(workflow_id="wf-json", parent=recovered_parent, session_id="s-json-wf")
    await wf_storage.recover(recovered_wf, inputs=InteractiveInput(raw_inputs={"approved": True}))
    assert recovered_wf.state().get("step") == "review"
    assert recovered_wf.state().get("items") == [10, 20]

    # GraphStore with real Pregel Message subclasses, PendingNode.exception, and defaultdict(int)
    graph_store = GraphStore(kv_store, serializer="json")
    gstate = GraphState(
        ns="wf-json",
        step=4,
        channel_values={"answer": "已完成", "score": 99},
        pending_buffer=[
            TriggerMessage(sender="n1", target="n2", payload={"k": "v"}),
            BarrierMessage(sender="n2", target="n3", payload=42),
            Message(sender="n3", target="n4", payload="plain"),
        ],
        pending_node={
            "n2": PendingNode(
                node_name="n2",
                status="interrupted",
                exception=[ValueError("awaiting confirmation")],
            )
        },
        node_version=defaultdict(int, {"n1": 1, "n2": 2}),
    )
    await graph_store.save("s-json-wf", "wf-json", gstate)

    loaded = await graph_store.get("s-json-wf", "wf-json")
    assert loaded is not None
    assert loaded.ns == "wf-json"
    assert loaded.step == 4
    assert loaded.channel_values == {"answer": "已完成", "score": 99}

    # Verify real Message subclasses survive JSON round-trip with .sender/.target/.payload
    assert len(loaded.pending_buffer) == 3
    assert isinstance(loaded.pending_buffer[0], TriggerMessage)
    assert loaded.pending_buffer[0].sender == "n1"
    assert loaded.pending_buffer[0].target == "n2"
    assert loaded.pending_buffer[0].payload == {"k": "v"}
    assert isinstance(loaded.pending_buffer[1], BarrierMessage)
    assert loaded.pending_buffer[1].target == "n3"
    assert loaded.pending_buffer[1].payload == 42
    assert type(loaded.pending_buffer[2]) is Message
    assert loaded.pending_buffer[2].target == "n4"

    # Verify PendingNode preserves exception metadata
    assert isinstance(loaded.pending_node["n2"], PendingNode)
    assert loaded.pending_node["n2"].node_name == "n2"
    assert loaded.pending_node["n2"].status == "interrupted"
    assert loaded.pending_node["n2"].exception is not None
    assert len(loaded.pending_node["n2"].exception) == 1
    assert isinstance(loaded.pending_node["n2"].exception[0], Exception)
    assert "awaiting confirmation" in str(loaded.pending_node["n2"].exception[0])

    # Verify node_version restores defaultdict(int) so PregelLoop increment on unseen nodes works
    assert isinstance(loaded.node_version, defaultdict)
    assert loaded.node_version["n1"] == 1
    assert loaded.node_version["n2"] == 2
    loaded.node_version["unseen_node_n3"] += 1
    assert loaded.node_version["unseen_node_n3"] == 1

    await graph_store.delete("s-json-wf", "wf-json")
    assert await graph_store.get("s-json-wf", "wf-json") is None


@pytest.mark.asyncio
async def test_agent_step_storage_json_replay_across_restart():
    kv_store = MockKVStore()
    writer = AgentStepStorage(kv_store, serializer="json")
    session = AgentSession(session_id="s-step-json", config=Config())
    session.agent_id = Mock(return_value="agent-step")

    session.state().update({"stage": "gather", "notes": ["第一条"]})
    session.state().update_global(
        {
            "context": {
                "ctx-1": {
                    "messages": [UserMessage(content="你好")],
                    "offload_messages": {},
                }
            }
        }
    )
    await writer.append(session, kind="step", iteration=1, query="开始分析")

    session.state().update({"stage": "confirm", "notes": ["第一条", "第二条"]})
    session.state().update_global(
        {
            "context": {
                "ctx-1": {
                    "messages": [
                        UserMessage(content="你好"),
                        AssistantMessage(content="收到"),
                        UserMessage(content="继续"),
                    ],
                    "offload_messages": {},
                }
            }
        }
    )
    await writer.append(session, kind="step", iteration=2, query="开始分析")

    # Replace middle message to exercise RangeDelta JSON round-trip as well
    session.state().update_global(
        {
            "context": {
                "ctx-1": {
                    "messages": [
                        UserMessage(content="你好"),
                        AssistantMessage(content="已压缩摘要"),
                        UserMessage(content="继续"),
                    ],
                    "offload_messages": {},
                }
            }
        }
    )
    await writer.append(session, kind="step", iteration=3, query="开始分析")

    # Every persisted step record must be plain valid JSON text
    assert len(kv_store._store) == 3
    for raw in kv_store._store.values():
        assert isinstance(raw, str)
        parsed = json.loads(raw)
        assert parsed["query"] == "开始分析"

    # Simulate process restart with a fresh AgentStepStorage instance
    reader = AgentStepStorage(kv_store, serializer="json")
    replayed = AgentSession(session_id="s-step-json", config=Config())
    replayed.agent_id = Mock(return_value="agent-step")
    await reader.recover(replayed)

    assert replayed.state().get("stage") == "confirm"
    assert replayed.state().get("notes") == ["第一条", "第二条"]
    ctx = replayed.state().get_global("context") or {}
    msgs = (ctx.get("ctx-1") or {}).get("messages", [])
    assert [m.content for m in msgs] == ["你好", "已压缩摘要", "继续"]
    resume = reader.peek_resume(replayed)
    assert resume is not None
    assert resume.iteration == 3
    assert resume.query == "开始分析"


@pytest.mark.asyncio
async def test_smooth_migration_between_pickle_and_json_without_data_loss():
    kv_store = MockKVStore()

    # 1. Write legacy pickle checkpoints across Agent, Graph, and Step storage
    cp_pickle = PersistenceCheckpointer(kv_store, serializer="pickle")
    s1 = AgentSession(session_id="sess-mig", config=Config())
    s1.agent_id = Mock(return_value="agent-mig")
    s1.state().update({"legacy_key": "from_pickle", "count": 7})
    await cp_pickle.post_agent_execute(s1)
    await cp_pickle.save_agent_step(s1, iteration=1, query="old-query")

    gs = GraphState(
        ns="wf-mig",
        step=2,
        channel_values={"x": 1},
        pending_buffer=[TriggerMessage(sender="a", target="b", payload="go")],
        pending_node={"b": PendingNode(node_name="b", status="running")},
        node_version=defaultdict(int, {"a": 1}),
    )
    await cp_pickle.graph_store().save("sess-mig", "wf-mig", gs)
    keys_before = set(kv_store._store.keys())

    # 2. Switch runtime to serializer="json" and recover legacy pickle data cleanly
    cp_json = PersistenceCheckpointer(kv_store, serializer="json")
    s1_recovered = AgentSession(session_id="sess-mig", config=Config())
    s1_recovered.agent_id = Mock(return_value="agent-mig")
    await cp_json.pre_agent_execute(s1_recovered, inputs=None)
    assert s1_recovered.state().get("legacy_key") == "from_pickle"
    assert s1_recovered.state().get("count") == 7
    # Legacy step records must NOT be deleted on migration
    assert keys_before.issubset(set(kv_store._store.keys()))
    resume = cp_json.peek_agent_step_resume(s1_recovered)
    assert resume is not None and resume.query == "old-query"

    gs_recovered = await cp_json.graph_store().get("sess-mig", "wf-mig")
    assert gs_recovered is not None
    assert isinstance(gs_recovered.pending_buffer[0], TriggerMessage)
    assert gs_recovered.pending_buffer[0].target == "b"

    # 3. Write new JSON state, then roll back to serializer="pickle" and confirm readability
    s1_recovered.state().update({"migrated_key": "now_json"})
    await cp_json.save_agent_step(s1_recovered, iteration=2, query="json-query")
    await cp_json._agent_storage.save(s1_recovered)

    cp_rollback = PersistenceCheckpointer(kv_store, serializer="pickle")
    s1_rollback = AgentSession(session_id="sess-mig", config=Config())
    s1_rollback.agent_id = Mock(return_value="agent-mig")
    await cp_rollback.pre_agent_execute(s1_rollback, inputs=None)
    assert s1_rollback.state().get("migrated_key") == "now_json"
    rollback_resume = cp_rollback.peek_agent_step_resume(s1_rollback)
    assert rollback_resume is not None and rollback_resume.query == "json-query"


@pytest.mark.asyncio
async def test_sqlite_provider_json_is_plain_readable_and_default_stays_pickle(tmp_path):
    provider = PersistenceCheckpointerProvider()

    # 1. Default remains pickle for full backward compatibility
    default_db = tmp_path / "default_pickle.db"
    cp_default = await provider.create({"db_type": "sqlite", "db_path": str(default_db)})
    try:
        assert isinstance(cp_default._serde, PickleSerializer)
    finally:
        await cp_default._kv_store.engine.dispose()

    # 2. Invalid serializer raises CHECKPOINTER_CONFIG_ERROR
    with pytest.raises(BaseError):
        await provider.create(
            {"db_type": "sqlite", "db_path": str(tmp_path / "bad.db"), "serializer": "xml"}
        )

    # 3. JSON serializer persists plain inspectable JSON in SQLite (no __BYTES__ base64 wrapper)
    json_db = tmp_path / "readable_json.db"
    cp_writer = await provider.create(
        {"db_type": "sqlite", "db_path": str(json_db), "serializer": "json"}
    )
    try:
        assert isinstance(cp_writer._serde, JsonSerializer)
        session = AgentSession(session_id="sess-sql-1", config=Config())
        session.agent_id = Mock(return_value="agent-sql")
        session.state().update({"intent": "确认结论", "confidence": 0.92})
        await cp_writer.post_agent_execute(session)
    finally:
        await cp_writer._kv_store.engine.dispose()

    # Inspect raw SQLite rows directly
    conn = sqlite3.connect(str(json_db))
    try:
        rows = dict(conn.execute("SELECT key, value FROM kv_store").fetchall())
    finally:
        conn.close()

    blob_keys = [k for k in rows if k.endswith("agent_state_blobs")]
    type_keys = [k for k in rows if k.endswith("agent_state_blobs_dump_type")]
    assert len(blob_keys) == 1
    assert len(type_keys) == 1
    assert rows[type_keys[0]] == "json"
    raw_value = rows[blob_keys[0]]
    assert not raw_value.startswith("__BYTES__:")
    decoded = json.loads(raw_value)
    assert decoded["agent_state"]["intent"] == "确认结论"
    assert decoded["agent_state"]["confidence"] == 0.92

    # Recover with a fresh PersistenceCheckpointer instance
    cp_reader = await provider.create(
        {"db_type": "sqlite", "db_path": str(json_db), "serializer": "json"}
    )
    try:
        restored = AgentSession(session_id="sess-sql-1", config=Config())
        restored.agent_id = Mock(return_value="agent-sql")
        await cp_reader.pre_agent_execute(restored, inputs=None)
        assert restored.state().get("intent") == "确认结论"
        assert restored.state().get("confidence") == 0.92
    finally:
        await cp_reader._kv_store.engine.dispose()


class _TaggingJsonSerializer(Serializer):
    """Minimal custom Serializer subclass verifying custom serializer injection."""

    def dumps_typed(self, obj):
        return "custom-json", json.dumps(obj, ensure_ascii=False).encode("utf-8")

    def loads_typed(self, data):
        if data is None or data[0] != "custom-json":
            return None
        raw = data[1]
        text = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else raw
        return json.loads(text)


class _RaisingMismatchSerializer(Serializer):
    """Custom Serializer that raises on incompatible dump_type instead of returning None."""

    def dumps_typed(self, obj):
        return "strict-custom", json.dumps(obj, ensure_ascii=False).encode("utf-8")

    def loads_typed(self, data):
        if data is None or data[0] != "strict-custom":
            raise RuntimeError(f"unsupported dump_type: {None if data is None else data[0]}")
        raw = data[1]
        text = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else raw
        return json.loads(text)


@pytest.mark.asyncio
async def test_custom_serializer_instance_injection_across_agent_graph_and_step_stores():
    kv_store = MockKVStore()
    cp = PersistenceCheckpointer(kv_store, serializer=_TaggingJsonSerializer())

    # 1. Agent state + step checkpoint with custom serializer
    session = AgentSession(session_id="sess-custom", config=Config())
    session.agent_id = Mock(return_value="agent-custom")
    session.state().update({"tag": "custom-ok"})
    await cp.post_agent_execute(session)
    assert "custom-json" in kv_store._store.values()

    await cp.save_agent_step(session, iteration=1, query="custom-q")

    cp_reader = PersistenceCheckpointer(kv_store, serializer=_TaggingJsonSerializer())
    restored = AgentSession(session_id="sess-custom", config=Config())
    restored.agent_id = Mock(return_value="agent-custom")
    await cp_reader.pre_agent_execute(restored, inputs=None)
    assert restored.state().get("tag") == "custom-ok"
    resume = cp_reader.peek_agent_step_resume(restored)
    assert resume is not None and resume.query == "custom-q"

    # 2. GraphStore with custom serializer + real TriggerMessage
    gstate = GraphState(
        ns="wf-custom",
        step=1,
        channel_values={"ok": True},
        pending_buffer=[TriggerMessage(sender="s", target="t", payload=123)],
        pending_node={"t": PendingNode(node_name="t", status="waiting")},
        node_version=defaultdict(int, {"s": 1}),
    )
    await cp.graph_store().save("sess-custom", "wf-custom", gstate)
    loaded_g = await cp_reader.graph_store().get("sess-custom", "wf-custom")
    assert loaded_g is not None
    assert isinstance(loaded_g.pending_buffer[0], TriggerMessage)
    assert loaded_g.pending_buffer[0].target == "t"
    loaded_g.node_version["new_node"] += 1
    assert loaded_g.node_version["new_node"] == 1

    # 3. Incompatible serializer must raise instead of deleting custom step records
    # (both when loads_typed returns None AND when loads_typed raises an exception)
    step_keys_before = {k for k in kv_store._store if ":agent-step:" in k}
    incompatible_step_reader = AgentStepStorage(kv_store, serializer="json")
    s_bad = AgentSession(session_id="sess-custom", config=Config())
    s_bad.agent_id = Mock(return_value="agent-custom")
    with pytest.raises(ValueError, match="dump_type='custom-json'"):
        await incompatible_step_reader.recover(s_bad)
    assert step_keys_before.issubset(set(kv_store._store.keys()))

    raising_step_reader = AgentStepStorage(kv_store, serializer=_RaisingMismatchSerializer())
    s_bad2 = AgentSession(session_id="sess-custom", config=Config())
    s_bad2.agent_id = Mock(return_value="agent-custom")
    with pytest.raises(ValueError, match="dump_type='custom-json'"):
        await raising_step_reader.recover(s_bad2)
    assert step_keys_before.issubset(set(kv_store._store.keys()))

    # 4. Invalid non-str / non-Serializer argument raises ValueError consistently
    with pytest.raises(ValueError, match="Unsupported serializer configuration"):
        AgentStepStorage(kv_store, serializer=123)


@pytest.mark.asyncio
async def test_agent_storage_json_roundtrip_with_real_base_messages_and_sqlite(tmp_path):
    """Real agent sessions carrying BaseMessage history in global_state.context must serialize cleanly in JSON mode."""
    provider = PersistenceCheckpointerProvider()
    db_file = tmp_path / "agent_messages_json.db"

    cp_writer = await provider.create(
        {"db_type": "sqlite", "db_path": str(db_file), "serializer": "json"}
    )
    try:
        session = AgentSession(session_id="sess-msg-1", config=Config())
        session.agent_id = Mock(return_value="agent-msg")
        session.state().update({"stage": "confirm"})
        session.state().update_global(
            {
                "context": {
                    "ctx-main": {
                        "messages": [
                            UserMessage(content="请查询订单 ORD-9001"),
                            AssistantMessage(content="正在查询订单状态"),
                            ToolMessage(content='{"status":"paid"}', tool_call_id="call-1"),
                        ],
                        "offload_messages": {
                            "h1": [UserMessage(content="归档上下文片段")],
                        },
                        "last_context_window_access_at": 123456.78,
                    }
                }
            }
        )
        await cp_writer.post_agent_execute(session)
        # Live session must remain untouched with real BaseMessage instances
        live_msgs = session.state().get_global("context")["ctx-main"]["messages"]
        assert isinstance(live_msgs[0], UserMessage)
    finally:
        await cp_writer._kv_store.engine.dispose()

    # Verify plain readable JSON persisted in SQLite
    conn = sqlite3.connect(str(db_file))
    try:
        rows = dict(conn.execute("SELECT key, value FROM kv_store").fetchall())
    finally:
        conn.close()
    blob_key = next(k for k in rows if k.endswith("agent_state_blobs"))
    assert not rows[blob_key].startswith("__BYTES__:")
    parsed_blob = json.loads(rows[blob_key])
    assert parsed_blob["agent_state"]["stage"] == "confirm"
    assert parsed_blob["global_state"]["context"]["ctx-main"]["messages"][0]["content"] == "请查询订单 ORD-9001"

    # Recover in a fresh checkpointer and verify concrete BaseMessage subclasses & metadata restored
    cp_reader = await provider.create(
        {"db_type": "sqlite", "db_path": str(db_file), "serializer": "json"}
    )
    try:
        restored = AgentSession(session_id="sess-msg-1", config=Config())
        restored.agent_id = Mock(return_value="agent-msg")
        await cp_reader.pre_agent_execute(restored, inputs=None)
        assert restored.state().get("stage") == "confirm"
        ctx = restored.state().get_global("context")["ctx-main"]
        assert ctx["last_context_window_access_at"] == 123456.78
        assert isinstance(ctx["messages"][0], UserMessage)
        assert ctx["messages"][0].content == "请查询订单 ORD-9001"
        assert isinstance(ctx["messages"][1], AssistantMessage)
        assert isinstance(ctx["messages"][2], ToolMessage)
        assert ctx["messages"][2].tool_call_id == "call-1"
        assert isinstance(ctx["offload_messages"]["h1"][0], UserMessage)
        assert ctx["offload_messages"]["h1"][0].content == "归档上下文片段"
    finally:
        await cp_reader._kv_store.engine.dispose()


class _DemoPydanticPayload(BaseModel):
    title: str
    score: int


@pytest.mark.asyncio
async def test_interactive_input_and_pydantic_models_roundtrip_in_json_mode():
    """InteractiveInput and generic Pydantic models injected into state must persist cleanly in JSON mode."""
    kv_store = MockKVStore()
    cp = PersistenceCheckpointer(kv_store, serializer="json")

    addressed = InteractiveInput()
    addressed.update("approval_node", {"decision": "approve"})
    addressed.answer("int-42", "confirmed")
    raw_input = InteractiveInput(raw_inputs={"text": "continue"})

    # 1. Agent interactive resume -> step save -> completion save -> fresh restore
    session = AgentSession(session_id="sess-inter-json", config=Config())
    session.agent_id = Mock(return_value="agent-inter")
    await cp.pre_agent_execute(session, inputs=addressed)
    session.state().update(
        {
            "custom_model": _DemoPydanticPayload(title="plan-A", score=95),
            "raw_resume": raw_input,
        }
    )
    await cp.save_agent_step(session, iteration=1, query="resume-query")

    # Verify step replay restores concrete InteractiveInput instances
    step_reader = AgentStepStorage(kv_store, serializer="json")
    step_replayed = AgentSession(session_id="sess-inter-json", config=Config())
    step_replayed.agent_id = Mock(return_value="agent-inter")
    await step_reader.recover(step_replayed)
    replayed_inputs = step_replayed.state().get(INTERACTIVE_INPUT)
    assert isinstance(replayed_inputs, list) and len(replayed_inputs) == 1
    assert isinstance(replayed_inputs[0], InteractiveInput)
    assert replayed_inputs[0].user_inputs == {"approval_node": {"decision": "approve"}}
    assert replayed_inputs[0].interrupt_answers == {"int-42": "confirmed"}
    assert isinstance(step_replayed.state().get("raw_resume"), InteractiveInput)
    assert step_replayed.state().get("raw_resume").raw_inputs == {"text": "continue"}
    assert step_replayed.state().get("custom_model") == {"title": "plan-A", "score": 95}

    # Complete agent execution so AgentStorage persists full state blob in JSON
    await cp.interrupt_agent_execute(session)
    await cp.post_agent_execute(session)

    cp_reader = PersistenceCheckpointer(kv_store, serializer="json")
    restored = AgentSession(session_id="sess-inter-json", config=Config())
    restored.agent_id = Mock(return_value="agent-inter")
    await cp_reader.pre_agent_execute(restored, inputs=None)
    restored_inputs = restored.state().get(INTERACTIVE_INPUT)
    assert isinstance(restored_inputs, list) and isinstance(restored_inputs[0], InteractiveInput)
    assert restored_inputs[0].user_inputs == {"approval_node": {"decision": "approve"}}
    assert restored_inputs[0].interrupt_answers == {"int-42": "confirmed"}
    assert restored.state().get("custom_model") == {"title": "plan-A", "score": 95}

    # 2. GraphStore JSON round-trip with InteractiveInput in channel_values & Message payload
    gstate = GraphState(
        ns="wf-inter",
        step=2,
        channel_values={"resume": addressed, "meta": _DemoPydanticPayload(title="g", score=1)},
        pending_buffer=[TriggerMessage(sender="n1", target="n2", payload=raw_input)],
        pending_node={"n2": PendingNode(node_name="n2", status="waiting")},
        node_version=defaultdict(int, {"n1": 1}),
    )
    await cp.graph_store().save("sess-inter-json", "wf-inter", gstate)
    loaded_g = await cp_reader.graph_store().get("sess-inter-json", "wf-inter")
    assert loaded_g is not None
    assert isinstance(loaded_g.channel_values["resume"], InteractiveInput)
    assert loaded_g.channel_values["resume"].interrupt_answers == {"int-42": "confirmed"}
    assert loaded_g.channel_values["meta"] == {"title": "g", "score": 1}
    assert isinstance(loaded_g.pending_buffer[0].payload, InteractiveInput)
    assert loaded_g.pending_buffer[0].payload.raw_inputs == {"text": "continue"}


class _PrefixedJsonSerializer(Serializer):
    """Custom Serializer that reuses dump_type='json' with a custom wire prefix."""

    _PREFIX = b"CUSTOMJSONv1:"

    def __init__(self) -> None:
        self.loads_calls = 0

    def dumps_typed(self, obj):
        return "json", self._PREFIX + json.dumps(obj, ensure_ascii=False).encode("utf-8")

    def loads_typed(self, data):
        self.loads_calls += 1
        if data is None or data[0] != "json":
            return None
        raw = data[1]
        raw_bytes = raw.encode("utf-8") if isinstance(raw, str) else bytes(raw)
        if not raw_bytes.startswith(self._PREFIX):
            return None
        return json.loads(raw_bytes[len(self._PREFIX):].decode("utf-8"))


@pytest.mark.asyncio
async def test_custom_serializer_reusing_builtin_json_dump_type_is_preferred_with_fallback():
    """Custom Serializer reusing dump_type='json' must be tried before built-in fallback."""
    kv_store = MockKVStore()
    writer_serde = _PrefixedJsonSerializer()
    cp_custom = PersistenceCheckpointer(kv_store, serializer=writer_serde)

    # 1. Write Agent, Graph, and Step records via custom serializer reusing dump_type='json'
    s_custom = AgentSession(session_id="sess-same-dt", config=Config())
    s_custom.agent_id = Mock(return_value="agent-same-dt")
    s_custom.state().update({"origin": "custom-prefixed"})
    await cp_custom.post_agent_execute(s_custom)
    await cp_custom.save_agent_step(s_custom, iteration=1, query="prefixed-step")

    gs = GraphState(
        ns="wf-same-dt",
        step=1,
        channel_values={"flag": True},
        pending_buffer=[TriggerMessage(sender="a", target="b", payload="ok")],
        pending_node={"b": PendingNode(node_name="b", status="waiting")},
        node_version=defaultdict(int, {"a": 1}),
    )
    await cp_custom.graph_store().save("sess-same-dt", "wf-same-dt", gs)

    # Read back with custom serializer -> custom loads_typed must be used (built-in JsonSerializer would fail)
    reader_serde = _PrefixedJsonSerializer()
    cp_reader = PersistenceCheckpointer(kv_store, serializer=reader_serde)
    s_restored = AgentSession(session_id="sess-same-dt", config=Config())
    s_restored.agent_id = Mock(return_value="agent-same-dt")
    await cp_reader.pre_agent_execute(s_restored, inputs=None)
    assert s_restored.state().get("origin") == "custom-prefixed"
    resume = cp_reader.peek_agent_step_resume(s_restored)
    assert resume is not None and resume.query == "prefixed-step"
    gs_restored = await cp_reader.graph_store().get("sess-same-dt", "wf-same-dt")
    assert gs_restored is not None and gs_restored.channel_values == {"flag": True}
    assert reader_serde.loads_calls >= 3

    # Built-in JSON step reader must raise mismatch error without deleting custom step records
    step_keys_before = {k for k in kv_store._store if ":agent-step:" in k}
    builtin_step_reader = AgentStepStorage(kv_store, serializer="json")
    s_mismatch = AgentSession(session_id="sess-same-dt", config=Config())
    s_mismatch.agent_id = Mock(return_value="agent-same-dt")
    with pytest.raises(ValueError, match="dump_type='json'"):
        await builtin_step_reader.recover(s_mismatch)
    assert step_keys_before.issubset(set(kv_store._store.keys()))

    # 2. Fallback: custom serializer reading legacy plain JSON records written by built-in JsonSerializer
    legacy_kv = MockKVStore()
    cp_builtin = PersistenceCheckpointer(legacy_kv, serializer="json")
    s_legacy = AgentSession(session_id="sess-legacy-json", config=Config())
    s_legacy.agent_id = Mock(return_value="agent-legacy-json")
    s_legacy.state().update({"legacy": "plain-json"})
    await cp_builtin.post_agent_execute(s_legacy)
    await cp_builtin.save_agent_step(s_legacy, iteration=2, query="legacy-step")

    fallback_serde = _PrefixedJsonSerializer()
    cp_fallback = PersistenceCheckpointer(legacy_kv, serializer=fallback_serde)
    s_fb = AgentSession(session_id="sess-legacy-json", config=Config())
    s_fb.agent_id = Mock(return_value="agent-legacy-json")
    await cp_fallback.pre_agent_execute(s_fb, inputs=None)
    assert fallback_serde.loads_calls >= 2
    assert s_fb.state().get("legacy") == "plain-json"
    fb_resume = cp_fallback.peek_agent_step_resume(s_fb)
    assert fb_resume is not None and fb_resume.query == "legacy-step"


class _PickleTaggedJsonSerializer(Serializer):
    """Custom Serializer emitting dump_type='pickle' over JSON to verify symmetric context decoding."""

    def dumps_typed(self, obj):
        return "pickle", b"PTAG:" + json.dumps(obj, ensure_ascii=False).encode("utf-8")

    def loads_typed(self, data):
        if data is None or data[0] != "pickle":
            return None
        raw = bytes(data[1])
        if not raw.startswith(b"PTAG:"):
            return None
        return json.loads(raw[5:].decode("utf-8"))


@pytest.mark.asyncio
async def test_custom_serializer_with_pickle_dump_type_decodes_context_symmetrically():
    """Structured context encoding and decoding must remain symmetric even when dump_type=='pickle'."""
    kv_store = MockKVStore()
    cp = PersistenceCheckpointer(kv_store, serializer=_PickleTaggedJsonSerializer())
    session = AgentSession(session_id="sess-sym", config=Config())
    session.agent_id = Mock(return_value="agent-sym")
    session.state().update_global(
        {
            "context": {
                "ctx-sym": {
                    "messages": [UserMessage(content="对称检查")],
                    "offload_messages": {},
                }
            }
        }
    )
    await cp.post_agent_execute(session)

    restored = AgentSession(session_id="sess-sym", config=Config())
    restored.agent_id = Mock(return_value="agent-sym")
    await cp.pre_agent_execute(restored, inputs=None)
    msgs = restored.state().get_global("context")["ctx-sym"]["messages"]
    assert isinstance(msgs[0], UserMessage)
    assert msgs[0].content == "对称检查"


