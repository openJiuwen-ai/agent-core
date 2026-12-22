# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

import base64
import asyncio
import hashlib
import json
import os
import pickle
import sqlite3
from collections import defaultdict
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock

import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import BaseError, ExecutionError
from openjiuwen.core.common.security.windows_dpapi import (
    DPAPIContextMismatchError,
    DPAPIProtectionError,
    DPAPIUnavailableError,
)
from openjiuwen.core.foundation.llm.schema.message import AssistantMessage, UserMessage
from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall
from openjiuwen.core.foundation.store import DbBasedKVStore
from openjiuwen.core.graph.pregel import PregelBuilder, PregelConfig
from openjiuwen.core.graph.pregel.base import (
    BarrierMessage,
    GraphInterrupt,
    Interrupt,
    Message,
    TriggerMessage,
)
from openjiuwen.core.graph.pregel.constants import START
from openjiuwen.core.graph.store import create_state, PendingNode
from openjiuwen.core.session.checkpointer import build_key_with_namespace
from openjiuwen.core.session.checkpointer.checkpointer import (
    CheckpointerConfig,
    CheckpointerFactory,
    default_inmemory_checkpointer,
)
from openjiuwen.core.session.checkpointer.persistence import PersistenceCheckpointer
from openjiuwen.core.session.checkpointer.protected_codec import (
    CheckpointProtectionError,
    PROTECTED_DUMP_TYPE,
    ProtectedCheckpointCodec,
)
from openjiuwen.core.session.config.base import Config
from openjiuwen.core.session.interaction.interactive_input import InteractiveInput
from openjiuwen.core.session.internal.agent import AgentSession
from openjiuwen.core.session.internal.agent_team import AgentTeamSession
from openjiuwen.core.session.internal.workflow import WorkflowSession
from openjiuwen.core.session.stream.base import OutputSchema
from openjiuwen.core.session.workflow import create_workflow_session
from openjiuwen.core.workflow import Workflow, WorkflowCard, WorkflowExecutionState
from tests.unit_tests.core.workflow.mock_nodes import (
    InteractiveNode4Cp,
    MockEndNode,
    MockStartNode4Cp,
    Node4Cp,
)


class UnexpectedGraphFailure(Exception):
    """Deliberately outside the checkpoint's fixed exception tags."""


class PoisonPickle:
    def __init__(self, marker):
        self.marker = marker

    def __reduce__(self):
        return _write_marker, (self.marker,)


def _write_marker(marker):
    Path(marker).write_text("executed", encoding="utf-8")


class ReversibleTestProtection:
    """In-memory test double; production code still calls the DPAPI-shaped API."""

    def __init__(self):
        self.records = {}
        self.counter = 0
        self.fail_protect = False
        self.fail_unprotect = False

    def protect(self, data, *, context=None, optional_entropy=None):
        if self.fail_protect:
            raise DPAPIUnavailableError("test DPAPI outage")
        self.counter += 1
        token = hashlib.sha256(f"test-record-{self.counter}".encode()).digest()
        self.records[token] = (data, context, optional_entropy)
        return token

    def unprotect(self, data, *, context=None, optional_entropy=None):
        if self.fail_unprotect:
            raise DPAPIProtectionError("test DPAPI verification outage")
        try:
            plaintext, expected_context, expected_entropy = self.records[data]
        except KeyError as error:
            raise DPAPIProtectionError("invalid test ciphertext") from error
        if context != expected_context or optional_entropy != expected_entropy:
            raise DPAPIContextMismatchError("invalid test context")
        return plaintext


@pytest.fixture
def protection():
    return ReversibleTestProtection()


@pytest.fixture
def codec(protection):
    return ProtectedCheckpointCodec(protect=protection.protect, unprotect=protection.unprotect)


def _agent(session_id="session-agent", agent_id="agent-1"):
    session = AgentSession(session_id=session_id, config=Config())
    session.agent_id = Mock(return_value=agent_id)
    return session


def _workflow(session_id="session-workflow", workflow_id="workflow-1"):
    return WorkflowSession(session_id=session_id, workflow_id=workflow_id)


def _workflow_values(secret="workflow-secret", update="update-secret"):
    state = {
        "io_state": {"default": {"private": secret}},
        "global_state": {"default": {"attempt": 2}},
        "comp_state": {"node": {"paused": True}},
        "workflow_state": {"workflow": {"status": "waiting"}},
    }
    updates = {
        "io_state_updates": {"default": [{"private_update": update}]},
        "global_state_updates": {},
        "comp_state_updates": {"node": [{"paused": True}]},
        "workflow_state_updates": {},
    }
    return state, updates


def _graph(namespace="workflow-1"):
    interaction = OutputSchema(type="__interaction__", index=1, payload={"question": "continue?"})
    return create_state(
        ns=namespace,
        step=3,
        channel_snapshot={
            "secret": "graph-secret",
            "message": AssistantMessage(
                content="model private data",
                tool_calls=[ToolCall(id="call-1", type="function", name="tool", arguments="{}", index=4)],
            ),
        },
        pending_buffer=[
            Message("node-a", "node-b", {"binary": b"\x00\xff"}),
            TriggerMessage("node-a", "node-b", (1, 2)),
            BarrierMessage("node-b", "node-c", {"pending"}),
        ],
        pending_node={
            "node-a": PendingNode(
                node_name="node-a",
                status="failed",
                exception=[GraphInterrupt((Interrupt(interaction),)), RuntimeError("retry")],
            ),
        },
        node_version=defaultdict(int, {"node-a": 7}),
    )


async def _sqlite_checkpointer(tmp_path, codec, name="checkpoint.db"):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / name}")
    return PersistenceCheckpointer(DbBasedKVStore(engine), codec=codec), engine


def _agent_keys(session_id, agent_id):
    prefix = [session_id, "agent", agent_id]
    return (
        build_key_with_namespace(*prefix, "agent_state_blobs_dump_type"),
        build_key_with_namespace(*prefix, "agent_state_blobs"),
    )


def _workflow_keys(session_id, workflow_id, updates=False):
    suffix = "update" if updates else "state"
    prefix = [session_id, "workflow", workflow_id]
    return (
        build_key_with_namespace(*prefix, f"workflow_{suffix}_blobs_dump_type"),
        build_key_with_namespace(*prefix, f"workflow_{suffix}_blobs"),
    )


def _tamper_envelope(blob):
    envelope = json.loads(blob)
    ciphertext = bytearray(base64.b64decode(envelope["ciphertext"], validate=True))
    ciphertext[-1] ^= 1
    envelope["ciphertext"] = base64.b64encode(ciphertext).decode("ascii")
    return json.dumps(envelope, separators=(",", ":")).encode()


def test_typed_json_round_trip_covers_real_graph_and_model_types(codec):
    context = {"session_id": "s", "namespace": "workflow-graph", "entity_id": "w", "record": "graph"}
    dump_type, blob = codec.dumps(_graph("w"), data_type="graph", context=context)

    recovered = codec.loads(dump_type, blob, data_type="graph", context=context)

    assert dump_type == PROTECTED_DUMP_TYPE
    assert recovered.step == 3
    assert recovered.channel_values["message"].tool_calls[0].index == 4
    assert recovered.pending_buffer[0].payload == {"binary": b"\x00\xff"}
    assert type(recovered.pending_buffer[1]) is TriggerMessage
    assert type(recovered.pending_buffer[2]) is BarrierMessage
    assert type(recovered.pending_node["node-a"].exception[0]) is GraphInterrupt
    interrupted_output = recovered.pending_node["node-a"].exception[0].value[0].value
    assert interrupted_output.type == "__interaction__"
    assert interrupted_output.payload == {"question": "continue?"}
    assert recovered.pending_node["node-a"].exception[1].args == ("retry",)
    assert recovered.node_version.default_factory is int
    assert recovered.node_version["new-node"] == 0


def test_typed_json_rejects_unknown_types_without_pickle(codec):
    class UnknownValue:
        pass

    context = {"session_id": "s", "namespace": "agent", "entity_id": "a", "record": "state"}
    with pytest.raises(CheckpointProtectionError):
        codec.dumps({"unknown": UnknownValue()}, data_type="agent", context=context)


@pytest.mark.parametrize("numeric_tag", ["int", "float"])
def test_typed_json_rejects_boolean_for_numeric_tags(codec, protection, numeric_tag):
    context = {"session_id": "s", "namespace": "agent", "entity_id": "a", "record": "state"}
    dump_type, blob = codec.dumps({"value": 0}, data_type="agent", context=context)
    envelope = json.loads(blob)
    token = base64.b64decode(envelope["ciphertext"], validate=True)
    _, record_context, entropy = protection.records[token]
    typed_value = {
        "t": "dict",
        "v": [[{"t": "str", "v": "value"}, {"t": numeric_tag, "v": True}]],
    }
    protection.records[token] = (
        json.dumps(typed_value, separators=(",", ":"), sort_keys=True).encode("utf-8"),
        record_context,
        entropy,
    )

    with pytest.raises(CheckpointProtectionError):
        codec.loads(dump_type, blob, data_type="agent", context=context)


@pytest.mark.asyncio
async def test_real_sqlite_all_five_paths_round_trip_and_raw_db_has_no_plaintext(tmp_path, codec):
    checkpointer, engine = await _sqlite_checkpointer(tmp_path, codec)
    try:
        agent = _agent()
        agent.state().update({
            "private": "agent-secret",
            "history": [UserMessage(content="user-private"), AssistantMessage(content="assistant-private")],
        })
        agent.state().update_global({"bytes": b"agent-binary"})
        await checkpointer._agent_storage.save(agent)

        team = AgentTeamSession(session_id="session-team", team_id="team-1", config=Config())
        team.state().update_global({"private": "team-secret"})
        await checkpointer._agent_team_storage.save(team)

        workflow = _workflow()
        state, updates = _workflow_values()
        workflow.state().set_state(state)
        workflow.state().set_updates(updates)
        await checkpointer._workflow_storage.save(workflow)
        await checkpointer.graph_store().save("session-graph", "workflow-1", _graph())

        recovered_agent = _agent()
        await checkpointer._agent_storage.recover(recovered_agent)
        assert recovered_agent.state().get("private") == "agent-secret"
        assert recovered_agent.state().get("history")[0] == UserMessage(content="user-private")
        assert recovered_agent.state().get_global("bytes") == b"agent-binary"

        recovered_team = AgentTeamSession(session_id="session-team", team_id="team-1", config=Config())
        await checkpointer._agent_team_storage.recover(recovered_team)
        assert recovered_team.state().get_global("private") == "team-secret"

        recovered_workflow = _workflow()
        await checkpointer._workflow_storage.recover(recovered_workflow)
        assert recovered_workflow.state().get_state() == state
        assert recovered_workflow.state().get_updates() == updates

        recovered_graph = await checkpointer.graph_store().get("session-graph", "workflow-1")
        assert recovered_graph.channel_values["secret"] == "graph-secret"
        assert recovered_graph.pending_buffer[0].payload == {"binary": b"\x00\xff"}
    finally:
        await engine.dispose()

    database = tmp_path / "checkpoint.db"
    with sqlite3.connect(database) as connection:
        rows = connection.execute("SELECT key, value FROM kv_store").fetchall()
    assert len(rows) == 10
    for key, value in rows:
        if key.endswith("dump_type") or key.endswith("data_type"):
            assert value == PROTECTED_DUMP_TYPE

    raw = database.read_bytes()
    wal = database.with_name(database.name + "-wal")
    if wal.exists():
        raw += wal.read_bytes()
    for plaintext in (
            "agent-secret", "user-private", "assistant-private", "team-secret",
            "workflow-secret", "update-secret", "graph-secret", "model private data",
    ):
        assert plaintext.encode() not in raw


@pytest.mark.asyncio
async def test_malicious_legacy_pickle_is_never_loaded(tmp_path, codec):
    marker = tmp_path / "pickle-executed"

    checkpointer, engine = await _sqlite_checkpointer(tmp_path, codec)
    try:
        dump_key, blob_key = _agent_keys("session-agent", "agent-1")
        pipeline = checkpointer._kv_store.pipeline()
        await pipeline.set(dump_key, "pickle")
        await pipeline.set(blob_key, pickle.dumps(PoisonPickle(str(marker))))
        await pipeline.execute()

        with pytest.raises(CheckpointProtectionError):
            await checkpointer._agent_storage.recover(_agent())
        assert not marker.exists()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_copied_record_fails_closed_and_does_not_replace_session(tmp_path, codec):
    checkpointer, engine = await _sqlite_checkpointer(tmp_path, codec)
    try:
        first = _agent(agent_id="agent-1")
        first.state().update({"private": "first"})
        await checkpointer._agent_storage.save(first)
        second = _agent(agent_id="agent-2")
        second.state().update({"private": "second"})
        await checkpointer._agent_storage.save(second)

        source_keys = _agent_keys("session-agent", "agent-1")
        target_keys = _agent_keys("session-agent", "agent-2")
        pipeline = checkpointer._kv_store.pipeline()
        for source, target in zip(source_keys, target_keys):
            await pipeline.set(target, await checkpointer._kv_store.get(source))
        await pipeline.execute()

        recovered = _agent(agent_id="agent-2")
        recovered.state().update({"private": "unchanged"})
        with pytest.raises(CheckpointProtectionError):
            await checkpointer._agent_storage.recover(recovered)
        assert recovered.state().get("private") == "unchanged"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("attack", ["tamper", "downgrade", "partial", "unknown_version"])
async def test_tampered_downgraded_and_partial_records_fail_closed(tmp_path, codec, attack):
    checkpointer, engine = await _sqlite_checkpointer(tmp_path, codec)
    try:
        agent = _agent()
        agent.state().update({"private": "protected"})
        await checkpointer._agent_storage.save(agent)
        dump_key, blob_key = _agent_keys("session-agent", "agent-1")
        if attack == "tamper":
            await checkpointer._kv_store.set(blob_key, _tamper_envelope(await checkpointer._kv_store.get(blob_key)))
        elif attack == "downgrade":
            await checkpointer._kv_store.set(dump_key, "pickle")
        elif attack == "unknown_version":
            envelope = json.loads(await checkpointer._kv_store.get(blob_key))
            envelope["version"] = 999
            await checkpointer._kv_store.set(blob_key, json.dumps(envelope).encode())
        else:
            await checkpointer._kv_store.delete(dump_key)

        recovered = _agent()
        recovered.state().update({"private": "unchanged"})
        if attack == "partial":
            with pytest.raises(CheckpointProtectionError):
                await checkpointer._agent_storage.exists(recovered)
        with pytest.raises(CheckpointProtectionError):
            await checkpointer._agent_storage.recover(recovered)
        assert recovered.state().get("private") == "unchanged"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["tamper", "missing_updates", "missing_state"])
async def test_workflow_validates_state_and_updates_before_modifying_session(
        tmp_path, codec, damage,
):
    checkpointer, engine = await _sqlite_checkpointer(tmp_path, codec)
    try:
        workflow = _workflow()
        state, updates = _workflow_values()
        workflow.state().set_state(state)
        workflow.state().set_updates(updates)
        await checkpointer._workflow_storage.save(workflow)

        _, updates_blob_key = _workflow_keys("session-workflow", "workflow-1", updates=True)
        original_blob = await checkpointer._kv_store.get(updates_blob_key)
        if damage == "missing_updates":
            updates_dump_key, _ = _workflow_keys("session-workflow", "workflow-1", updates=True)
            await checkpointer._kv_store.batch_delete([updates_dump_key, updates_blob_key])
        elif damage == "missing_state":
            state_keys = _workflow_keys("session-workflow", "workflow-1")
            await checkpointer._kv_store.batch_delete(list(state_keys))
        else:
            await checkpointer._kv_store.set(updates_blob_key, _tamper_envelope(original_blob))

        recovered = _workflow()
        original_state, original_updates = _workflow_values("keep-state", "keep-update")
        recovered.state().set_state(original_state)
        recovered.state().set_updates(original_updates)
        before_state = recovered.state().get_state()
        before_updates = recovered.state().get_updates()
        if damage != "tamper":
            with pytest.raises(CheckpointProtectionError):
                await checkpointer._workflow_storage.exists(recovered)
        with pytest.raises(CheckpointProtectionError):
            await checkpointer._workflow_storage.recover(recovered, InteractiveInput({"new": "input"}))
        assert recovered.state().get_state() == before_state
        assert recovered.state().get_updates() == before_updates
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_stage", ["interactive_input", "set_updates"])
@pytest.mark.parametrize("empty_initial", [False, True])
async def test_workflow_application_failure_rolls_back_state_and_updates(
        tmp_path, codec, monkeypatch, failure_stage, empty_initial,
):
    checkpointer, engine = await _sqlite_checkpointer(tmp_path, codec)
    try:
        workflow = _workflow()
        state, updates = _workflow_values()
        workflow.state().set_state(state)
        workflow.state().set_updates(updates)
        await checkpointer._workflow_storage.save(workflow)

        recovered = _workflow()
        if not empty_initial:
            original_state, original_updates = _workflow_values("keep-state", "keep-update")
            recovered.state().set_state(original_state)
            recovered.state().set_updates(original_updates)
        before_state = recovered.state().get_state()
        before_updates = deepcopy(recovered.state().get_updates())

        original_set_state = recovered.state().set_state
        state_calls = []

        def tracked_set_state(value):
            state_calls.append(deepcopy(value))
            return original_set_state(value)

        monkeypatch.setattr(recovered.state(), "set_state", tracked_set_state)
        if failure_stage == "interactive_input":
            monkeypatch.setattr(
                checkpointer._workflow_storage,
                "_process_interactive_inputs",
                Mock(side_effect=RuntimeError("interactive input failed")),
            )
        else:
            original_set_updates = recovered.state().set_updates
            update_calls = 0

            def fail_first_set_updates(value):
                nonlocal update_calls
                update_calls += 1
                if update_calls == 1:
                    raise RuntimeError("set updates failed")
                return original_set_updates(value)

            monkeypatch.setattr(recovered.state(), "set_updates", fail_first_set_updates)

        with pytest.raises(RuntimeError, match="failed"):
            await checkpointer._workflow_storage.recover(recovered, InteractiveInput({"new": "input"}))

        assert state_calls and state_calls[0] != before_state
        assert recovered.state().get_state() == before_state
        assert recovered.state().get_updates() == before_updates
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_stage", ["protect", "verify"])
async def test_dpapi_outage_does_not_overwrite_previous_ciphertext(
        tmp_path, codec, protection, failure_stage,
):
    checkpointer, engine = await _sqlite_checkpointer(tmp_path, codec)
    try:
        agent = _agent()
        agent.state().update({"private": "original"})
        await checkpointer._agent_storage.save(agent)
        keys = _agent_keys("session-agent", "agent-1")
        before = [await checkpointer._kv_store.get(key) for key in keys]

        protection.fail_protect = failure_stage == "protect"
        protection.fail_unprotect = failure_stage == "verify"
        agent.state().update({"private": "must-not-be-written"})
        with pytest.raises(CheckpointProtectionError):
            await checkpointer._agent_storage.save(agent)
        assert [await checkpointer._kv_store.get(key) for key in keys] == before

        protection.fail_protect = False
        protection.fail_unprotect = False
        recovered = _agent()
        await checkpointer._agent_storage.recover(recovered)
        assert recovered.state().get("private") == "original"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_explicit_default_mode_keeps_original_path_and_format(tmp_path):
    db_path = tmp_path / "checkpoint.db"
    checkpointer = await CheckpointerFactory.create(CheckpointerConfig(
        type="persistence",
        conf={"db_type": "sqlite", "db_path": str(db_path), "enable_protection": False},
    ))
    try:
        agent = _agent()
        agent.state().update({"private": "legacy"})
        await checkpointer._agent_storage.save(agent)
        dump_key, _ = _agent_keys("session-agent", "agent-1")
        assert await checkpointer._kv_store.get(dump_key) == "pickle"
        assert db_path.exists()
        assert not (tmp_path / "checkpoint.protected.db").exists()
    finally:
        await checkpointer._kv_store.engine.dispose()


@pytest.mark.asyncio
async def test_protected_provider_rejects_non_sqlite_and_invalid_opt_in(tmp_path):
    with pytest.raises(Exception):
        await CheckpointerFactory.create(CheckpointerConfig(
            type="persistence", conf={"db_type": "shelve", "enable_protection": True},
        ))
    with pytest.raises(Exception):
        await CheckpointerFactory.create(CheckpointerConfig(
            type="persistence", conf={"db_path": str(tmp_path / "db"), "enable_protection": "true"},
        ))


@pytest.mark.asyncio
async def test_protected_provider_reports_dpapi_unavailable_without_creating_db(tmp_path, monkeypatch):
    import openjiuwen.core.common.security.windows_dpapi as dpapi

    def unavailable(*args, **kwargs):
        raise DPAPIUnavailableError("DPAPI unavailable")

    monkeypatch.setattr(dpapi, "protect_data", unavailable)
    db_path = tmp_path / "checkpoint.db"
    db_path.write_bytes(b"legacy bytes")
    with pytest.raises(DPAPIUnavailableError):
        await CheckpointerFactory.create(CheckpointerConfig(
            type="persistence",
            conf={"db_type": "sqlite", "db_path": str(db_path), "enable_protection": True},
        ))
    assert db_path.read_bytes() == b"legacy bytes"
    assert not (tmp_path / "checkpoint.protected.db").exists()


@pytest.mark.skipif(os.name != "nt", reason="real Windows DPAPI integration test")
@pytest.mark.asyncio
async def test_real_dpapi_sqlite_preserves_legacy_db_and_initializes_idempotently(tmp_path):
    db_path = tmp_path / "checkpoint.db"
    protected_path = tmp_path / "checkpoint.protected.db"
    legacy = await CheckpointerFactory.create(CheckpointerConfig(
        type="persistence", conf={"db_type": "sqlite", "db_path": str(db_path)},
    ))
    legacy_agent = _agent()
    legacy_agent.state().update({"private": "pre-upgrade-secret"})
    await legacy._agent_storage.save(legacy_agent)
    await legacy._kv_store.engine.dispose()
    legacy_bytes = db_path.read_bytes()

    protected = await CheckpointerFactory.create(CheckpointerConfig(
        type="persistence",
        conf={"db_type": "sqlite", "db_path": str(db_path), "enable_protection": True},
    ))
    empty_agent = _agent()
    await protected._agent_storage.recover(empty_agent)
    assert empty_agent.state().get("private") is None
    protected_agent = _agent()
    protected_agent.state().update({"private": "protected-secret"})
    await protected._agent_storage.save(protected_agent)

    second = await CheckpointerFactory.create(CheckpointerConfig(
        type="persistence",
        conf={"db_type": "sqlite", "db_path": str(db_path), "enable_protection": True},
    ))
    recovered = _agent()
    await second._agent_storage.recover(recovered)
    assert recovered.state().get("private") == "protected-secret"
    await protected._kv_store.engine.dispose()
    await second._kv_store.engine.dispose()

    assert db_path.read_bytes() == legacy_bytes
    assert protected_path.exists()
    raw = protected_path.read_bytes()
    assert b"pre-upgrade-secret" not in raw
    assert b"protected-secret" not in raw

    legacy_again = await CheckpointerFactory.create(CheckpointerConfig(
        type="persistence", conf={"db_type": "sqlite", "db_path": str(db_path)},
    ))
    legacy_recovered = _agent()
    await legacy_again._agent_storage.recover(legacy_recovered)
    assert legacy_recovered.state().get("private") == "pre-upgrade-secret"
    await legacy_again._kv_store.engine.dispose()


@pytest.mark.asyncio
async def test_real_interactive_workflow_round_trip_through_protected_sqlite(tmp_path, codec):
    checkpointer, engine = await _sqlite_checkpointer(tmp_path, codec)
    CheckpointerFactory.set_default_checkpointer(checkpointer)
    try:
        start = MockStartNode4Cp("start")
        flow = Workflow(card=WorkflowCard(id="protected-interactive-workflow"))
        flow.set_start_comp(
            "start",
            start,
            inputs_schema={"a": "${inputs.a}", "b": "${inputs.b}", "c": 1, "d": [1, 2, 3]},
        )
        flow.add_workflow_comp(
            "interactive",
            InteractiveNode4Cp("interactive"),
            inputs_schema={"aa": "${start.a}", "ac": "${start.c}"},
        )
        flow.set_end_comp("end", MockEndNode("end"), inputs_schema={"result": "${interactive.aa}"})
        flow.add_connection("start", "interactive")
        flow.add_connection("interactive", "end")

        session_id = "protected-workflow-e2e"
        first = await flow.invoke(
            {"inputs": {"a": 1, "b": "private"}},
            create_workflow_session(session_id=session_id),
        )
        assert first.state == WorkflowExecutionState.INPUT_REQUIRED
        assert start.runtime == 1

        user_input = InteractiveInput()
        user_input.update(first.result[0].payload.id, {"aa": "resumed-secret"})
        second = await flow.invoke(user_input, create_workflow_session(session_id=session_id))
        assert second.state == WorkflowExecutionState.INPUT_REQUIRED
        assert start.runtime == 1

        completed = await flow.invoke(user_input, create_workflow_session(session_id=session_id))
        assert completed.state == WorkflowExecutionState.COMPLETED
        assert completed.result == {"result": "resumed-secret"}
        assert start.runtime == 1
    finally:
        CheckpointerFactory.set_default_checkpointer(default_inmemory_checkpointer)
        await engine.dispose()


@pytest.mark.asyncio
async def test_real_component_failure_round_trip_preserves_execution_error(tmp_path, codec):
    checkpointer, engine = await _sqlite_checkpointer(tmp_path, codec)
    CheckpointerFactory.set_default_checkpointer(checkpointer)
    try:
        start = MockStartNode4Cp("start")
        failing_node = Node4Cp("component")
        flow = Workflow(card=WorkflowCard(id="protected-component-failure"))
        flow.set_start_comp(
            "start",
            start,
            inputs_schema={"a": "${inputs.a}", "b": "${inputs.b}", "c": 1},
        )
        flow.add_workflow_comp(
            "component",
            failing_node,
            inputs_schema={"aa": "${start.a}", "ac": "${start.c}"},
        )
        flow.set_end_comp("end", MockEndNode("end"), inputs_schema={"result": "${component.aa}"})
        flow.add_connection("start", "component")
        flow.add_connection("component", "end")

        session_id = "protected-component-failure-session"
        for expected_runtime in (1, 2):
            inputs = {"inputs": {"a": 1, "b": "private"}} if expected_runtime == 1 else InteractiveInput()
            with pytest.raises(BaseError) as error:
                await flow.invoke(inputs, create_workflow_session(session_id=session_id))
            assert error.value.code == StatusCode.WORKFLOW_COMPONENT_EXECUTION_ERROR.code

            checkpoint = await checkpointer.graph_store().get(session_id, "protected-component-failure")
            restored_error = checkpoint.pending_node["component"].exception[0]
            assert isinstance(restored_error, ExecutionError)
            assert restored_error.status is StatusCode.WORKFLOW_COMPONENT_EXECUTION_ERROR
            assert restored_error.code == StatusCode.WORKFLOW_COMPONENT_EXECUTION_ERROR.code
            assert restored_error.params["comp"] == "component"
            assert restored_error.params["ability"] == "invoke"
            assert restored_error.params["reason"].args == ("value < 20",)
            assert start.runtime == 1
            assert failing_node.runtime == expected_runtime
    finally:
        CheckpointerFactory.set_default_checkpointer(default_inmemory_checkpointer)
        await engine.dispose()


@pytest.mark.asyncio
async def test_real_parallel_failure_and_cancellation_round_trip(tmp_path, codec):
    checkpointer, engine = await _sqlite_checkpointer(tmp_path, codec)
    try:
        async def fail_node():
            await asyncio.sleep(0.01)
            raise UnexpectedGraphFailure(object())

        async def slow_node():
            await asyncio.sleep(30)

        builder = PregelBuilder()
        builder.add_node("fail", fail_node)
        builder.add_node("slow", slow_node)
        builder.add_edge(START, ["fail", "slow"])
        graph = builder.build(store=checkpointer.graph_store())
        config = PregelConfig(session_id="protected-parallel", ns="parallel", recursion_limit=10)

        for _ in range(2):
            with pytest.raises(UnexpectedGraphFailure):
                await graph.run(config)
            checkpoint = await graph.store.get(config["session_id"], config["ns"])
            generic_failure = checkpoint.pending_node["fail"].exception[0]
            assert isinstance(generic_failure, RuntimeError)
            assert generic_failure.source_type == "UnexpectedGraphFailure"
            assert type(checkpoint.pending_node["slow"].exception[0]) is asyncio.CancelledError
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_real_nested_recursion_limit_round_trip(tmp_path, codec):
    checkpointer, engine = await _sqlite_checkpointer(tmp_path, codec)
    try:
        inner_builder = PregelBuilder()
        inner_builder.add_node("loop", lambda: None)
        inner_builder.add_edge(START, "loop")
        inner_builder.add_edge("loop", "loop")

        async def subgraph(config):
            inner_graph = inner_builder.build(store=checkpointer.graph_store())
            await inner_graph.run(config)

        outer_builder = PregelBuilder()
        outer_builder.add_node("subgraph", subgraph)
        outer_builder.add_edge(START, "subgraph")
        outer_graph = outer_builder.build(store=checkpointer.graph_store())
        config = PregelConfig(session_id="protected-recursion", ns="outer", recursion_limit=1)

        for _ in range(2):
            with pytest.raises(RecursionError, match="Recursion limit"):
                await outer_graph.run(config)
            checkpoint = await outer_graph.store.get(config["session_id"], config["ns"])
            restored_error = checkpoint.pending_node["subgraph"].exception[0]
            assert type(restored_error) is RecursionError
            assert "Recursion limit" in restored_error.args[0]
    finally:
        await engine.dispose()
