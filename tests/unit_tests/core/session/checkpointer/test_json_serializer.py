# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

import json
import sqlite3
from unittest.mock import Mock

import pytest

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.foundation.llm.schema.message import AssistantMessage, UserMessage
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
async def test_workflow_and_graph_store_json_roundtrip():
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

    # GraphStore with GraphState + PendingNode
    graph_store = GraphStore(kv_store, serializer="json")
    gstate = GraphState(
        ns="wf-json",
        step=4,
        channel_values={"answer": "已完成", "score": 99},
        pending_buffer=[{"node": "n2", "payload": "ok"}],
        pending_node={"n2": PendingNode(node_name="n2", status="interrupted")},
        node_version={"n1": 1, "n2": 2},
    )
    await graph_store.save("s-json-wf", "wf-json", gstate)

    loaded = await graph_store.get("s-json-wf", "wf-json")
    assert loaded is not None
    assert loaded.ns == "wf-json"
    assert loaded.step == 4
    assert loaded.channel_values == {"answer": "已完成", "score": 99}
    assert loaded.pending_buffer == [{"node": "n2", "payload": "ok"}]
    assert isinstance(loaded.pending_node["n2"], PendingNode)
    assert loaded.pending_node["n2"].node_name == "n2"
    assert loaded.pending_node["n2"].status == "interrupted"
    assert loaded.node_version == {"n1": 1, "n2": 2}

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


@pytest.mark.asyncio
async def test_custom_serializer_instance_injection():
    kv_store = MockKVStore()
    cp = PersistenceCheckpointer(kv_store, serializer=_TaggingJsonSerializer())
    session = AgentSession(session_id="sess-custom", config=Config())
    session.agent_id = Mock(return_value="agent-custom")
    session.state().update({"tag": "custom-ok"})

    await cp.post_agent_execute(session)
    assert "custom-json" in kv_store._store.values()

    restored = AgentSession(session_id="sess-custom", config=Config())
    restored.agent_id = Mock(return_value="agent-custom")
    await cp.pre_agent_execute(restored, inputs=None)
    assert restored.state().get("tag") == "custom-ok"
