# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Restricted unpickling failures must fail closed and preserve stored blobs."""

import pickle
from unittest.mock import Mock

import pytest

from openjiuwen.core.common.constants.constant import INTERACTIVE_INPUT
from openjiuwen.core.common.constants.enums import TaskType
from openjiuwen.core.context_engine.schema.messages import (
    OffloadAssistantMessage,
    OffloadSystemMessage,
    OffloadToolMessage,
    OffloadUserMessage,
)
from openjiuwen.core.controller.legacy.task.task import DependencyType
from openjiuwen.core.controller.legacy.task.task import TaskStatus as LegacyTaskStatus
from openjiuwen.core.controller.schema.event import EventType as SchemaEventType
from openjiuwen.core.controller.schema.task import TaskStatus
from openjiuwen.core.foundation.llm.schema.message import (
    AssistantMessage,
    ToolMessage,
    UserMessage,
)
from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall
from openjiuwen.core.graph.store import RestrictedUnpicklingError, create_serializer
from openjiuwen.core.session import InteractiveInput
from openjiuwen.core.session.checkpointer import (
    SESSION_NAMESPACE_WORKFLOW,
    build_key_with_namespace,
)
from openjiuwen.core.session.checkpointer.inmemory import AgentStorage as InMemoryAgentStorage
from openjiuwen.core.session.checkpointer.inmemory import InMemoryCheckpointer
from openjiuwen.core.session.checkpointer.inmemory import WorkflowStorage as InMemoryWorkflowStorage
from openjiuwen.core.session.checkpointer.persistence import AgentStorage as PersistenceAgentStorage
from openjiuwen.core.session.checkpointer.persistence import PersistenceCheckpointer
from openjiuwen.core.session.checkpointer.persistence import WorkflowStorage as PersistenceWorkflowStorage
from openjiuwen.core.session.checkpointer.step_storage import (
    SESSION_NAMESPACE_AGENT_STEP,
    AgentStepStorage,
)
from openjiuwen.core.session.config.base import Config
from openjiuwen.core.session.interaction.interaction import InteractionOutput
from openjiuwen.core.session.internal.agent import AgentSession
from openjiuwen.core.session.internal.workflow import WorkflowSession
from openjiuwen.core.session.stream.base import OutputSchema
from openjiuwen.core.single_agent.agents.react_agent import (
    InterruptionState,
    WorkflowInterruptEntry,
)
from openjiuwen.core.single_agent.interrupt.response import ToolCallInterruptRequest
from openjiuwen.core.single_agent.interrupt.state import (
    INTERRUPTION_KEY,
    InterruptAnswer,
    ToolInterruptEntry,
    ToolInterruptionState,
)
from openjiuwen.core.workflow.base import WorkflowExecutionState, WorkflowOutput
from openjiuwen.core.workflow.components.llm.questioner_comp import ExecutionStatus
from openjiuwen.extensions.checkpointer.redis.storage import AgentStorage as RedisAgentStorage
from openjiuwen.extensions.checkpointer.redis.storage import GraphStore as RedisGraphStore
from openjiuwen.extensions.checkpointer.redis.storage import WorkflowStorage as RedisWorkflowStorage
from openjiuwen.harness.rails.interrupt.ask_user_rail import AskUserRequest
from tests.unit_tests.core.session.checkpointer.test_persistence_storage import MockKVStore


class _ForbiddenState:
    """Not in the pickle allowlist; used to trigger RestrictedUnpicklingError."""

    def __init__(self, value: str = "forbidden"):
        self.value = value


def _forbidden_payload() -> bytes:
    return pickle.dumps(_ForbiddenState())


def _make_agent_session(session_id: str = "s1", agent_id: str = "agent-1") -> AgentSession:
    session = AgentSession(session_id=session_id, config=Config())
    session.agent_id = Mock(return_value=agent_id)
    return session


def _make_workflow_session(session_id: str = "s1", workflow_id: str = "wf-1") -> WorkflowSession:
    parent = AgentSession(session_id=session_id, config=Config())
    return WorkflowSession(workflow_id=workflow_id, parent=parent, session_id=session_id)


def _rich_state() -> dict:
    """Representative session state: every nested type must be in the allowlist."""
    call = ToolCall(id="call-1", type="function", name="ask_user", arguments="{}")
    ask = AskUserRequest(
        message="choose",
        interrupt_id="intr_ask",
        questions=[{"question": "which?", "options": ["a", "b"]}],
    )
    tool_request = ToolCallInterruptRequest(
        message="confirm",
        interrupt_id="intr_call",
        tool_name="read",
        tool_call_id="call-1",
    )
    tool_state = ToolInterruptionState(
        ai_message=AssistantMessage(content="", tool_calls=[call]),
        iteration=1,
        original_query="q",
        interrupted_tools={
            "call-1": ToolInterruptEntry(
                tool_call=call,
                interrupt_requests={"call-1": tool_request},
                carried_answers={
                    "call-1": {
                        "confirm": InterruptAnswer(
                            owner="confirm",
                            kind="confirm",
                            value=True,
                            request=tool_request,
                        )
                    }
                },
            ),
            "call-ask": ToolInterruptEntry(
                tool_call=call,
                interrupt_requests={"call-ask": ask},
            ),
        },
    )
    workflow_output = WorkflowOutput(
        result=[
            OutputSchema(
                type="__interaction__",
                index=0,
                payload=InteractionOutput(id="ask", value="weather?"),
            )
        ],
        state=WorkflowExecutionState.INPUT_REQUIRED,
    )
    workflow_state = InterruptionState(
        ai_message=AssistantMessage(content="", tool_calls=[call]),
        iteration=2,
        original_query="q",
        interrupted_workflows={
            "wf-1": WorkflowInterruptEntry(
                tool_call=call,
                component_ids=["ask"],
                workflow_execution_state=workflow_output,
            )
        },
        pending_workflow_id="wf-1",
        pending_component_id="ask",
    )
    return {
        "context": {
            "cid": {
                "messages": [
                    UserMessage(content="hi"),
                    AssistantMessage(content="hello"),
                    ToolMessage(content="done", tool_call_id="call-1"),
                    OffloadUserMessage(content="u", offload_type="memory", offload_handle="h1"),
                    OffloadAssistantMessage(content="a", offload_type="memory", offload_handle="h2"),
                    OffloadSystemMessage(content="s", offload_type="memory", offload_handle="h3"),
                    OffloadToolMessage(
                        content="t",
                        offload_type="memory",
                        offload_handle="h4",
                        tool_call_id="call-1",
                    ),
                ],
                "offload_messages": {},
            }
        },
        INTERRUPTION_KEY: tool_state,
        "workflow_interruption": workflow_state,
        INTERACTIVE_INPUT: [InteractiveInput(raw_inputs={"confirm": True})],
        "legacy": {
            "task_status": LegacyTaskStatus.INTERRUPTED,
            "dependency": DependencyType.SEQUENTIAL,
            "schema_task_status": TaskStatus.INPUT_REQUIRED,
            "task_type": TaskType.PLUGIN,
            "execution_status": ExecutionStatus.USER_INTERACT,
            "event_type": SchemaEventType.TASK_INTERACTION,
        },
    }


@pytest.mark.asyncio
async def test_step_storage_restricted_record_fails_closed_and_preserves_history():
    kv = MockKVStore()
    writer = AgentStepStorage(kv)
    session = _make_agent_session()
    session.state().update_global(
        {"context": {"cid": {"messages": [UserMessage(content="q")], "offload_messages": {}}}}
    )
    await writer.append(session, kind="step", iteration=0, query="q")
    session.state().update_global(
        {
            "context": {
                "cid": {
                    "messages": [UserMessage(content="q"), UserMessage(content="a")],
                    "offload_messages": {},
                }
            }
        }
    )
    await writer.append(session, kind="step", iteration=1, query="q")

    prefix = f"s1:{SESSION_NAMESPACE_AGENT_STEP}:agent-1:"
    record_keys = sorted(k for k in kv._store if k.startswith(prefix))
    assert len(record_keys) == 2
    kv._store[record_keys[0]] = _forbidden_payload()
    before = dict(kv._store)

    reader = _make_agent_session()
    restarted = AgentStepStorage(kv)
    with pytest.raises(RestrictedUnpicklingError):
        await restarted.recover(reader)

    assert kv._store == before
    assert reader.state().get_global("context") is None


@pytest.mark.asyncio
async def test_persistence_agent_recovery_fails_closed_and_preserves_blob():
    kv = MockKVStore()
    storage = PersistenceAgentStorage(kv)
    session = _make_agent_session()
    session.state().update({"name": "alice"})
    await storage.save(session)

    _, blob_key = storage._build_state_keys(session.session_id(), "agent-1")
    kv._store[blob_key] = _forbidden_payload()
    before = dict(kv._store)

    reader = _make_agent_session()
    with pytest.raises(RestrictedUnpicklingError):
        await storage.recover(reader)

    assert kv._store == before
    assert reader.state().get("name") is None


@pytest.mark.asyncio
async def test_inmemory_agent_recovery_fails_closed_and_preserves_blob():
    storage = InMemoryAgentStorage()
    session = _make_agent_session()
    session.state().update({"name": "alice"})
    await storage.save(session)

    payload = _forbidden_payload()
    storage.state_blobs["agent-1"] = ("pickle", payload)

    reader = _make_agent_session()
    with pytest.raises(RestrictedUnpicklingError):
        await storage.recover(reader)

    assert storage.state_blobs["agent-1"] == ("pickle", payload)
    assert reader.state().get("name") is None


@pytest.mark.asyncio
async def test_persistence_workflow_restricted_updates_do_not_partially_restore():
    kv = MockKVStore()
    storage = PersistenceWorkflowStorage(kv)
    session = _make_workflow_session()
    session.state().update({"k": "v"})
    session.state().commit()
    session.state().update({"pending": "u"})
    await storage.save(session)

    updates_blob_key = build_key_with_namespace("s1", SESSION_NAMESPACE_WORKFLOW, "wf-1", storage._UPDATE_BLOBS)
    assert updates_blob_key in kv._store
    kv._store[updates_blob_key] = _forbidden_payload()
    before = dict(kv._store)

    reader = _make_workflow_session()
    with pytest.raises(RestrictedUnpicklingError):
        await storage.recover(reader, InteractiveInput())

    assert kv._store == before
    assert reader.state().get("k") is None


@pytest.mark.asyncio
async def test_inmemory_workflow_restricted_updates_do_not_partially_restore():
    storage = InMemoryWorkflowStorage()
    session = _make_workflow_session()
    session.state().update({"k": "v"})
    session.state().commit()
    session.state().update({"pending": "u"})
    await storage.save(session)

    assert "wf-1" in storage.state_blobs
    assert "wf-1" in storage.state_updates_blobs
    storage.state_updates_blobs["wf-1"] = ("pickle", _forbidden_payload())
    before = (dict(storage.state_blobs), dict(storage.state_updates_blobs))

    reader = _make_workflow_session()
    with pytest.raises(RestrictedUnpicklingError):
        await storage.recover(reader, InteractiveInput())

    assert (storage.state_blobs, storage.state_updates_blobs) == before
    assert reader.state().get("k") is None


def test_redis_state_and_graph_deserializers_fail_closed():
    payload = _forbidden_payload()

    agent_storage = object.__new__(RedisAgentStorage)
    agent_storage._serde = create_serializer("pickle")
    with pytest.raises(RestrictedUnpicklingError):
        agent_storage._deserialize_state("pickle", payload)
    # Non-restricted corruption keeps the legacy "unreadable" behavior.
    assert agent_storage._deserialize_state("pickle", b"garbage") is None

    graph_store = object.__new__(RedisGraphStore)
    graph_store._serde = create_serializer("pickle")
    with pytest.raises(RestrictedUnpicklingError):
        graph_store._deserialize_graph_state("pickle", payload)
    assert graph_store._deserialize_graph_state("pickle", b"garbage") is None


class _FakePipeline:
    def __init__(self, results):
        self._results = results

    def get(self, _key):
        return self

    async def execute(self):
        return self._results


class _FakeRedisStore:
    def __init__(self, results):
        self._results = results

    def pipeline(self):
        return _FakePipeline(self._results)


@pytest.mark.asyncio
async def test_redis_workflow_recovery_fails_closed_on_restricted_blob():
    storage = object.__new__(RedisWorkflowStorage)
    storage._serde = create_serializer("pickle")
    storage._ttl_seconds = None
    storage._refresh_on_read = False
    storage._redis_store = _FakeRedisStore(
        [
            b"pickle",
            pickle.dumps({"k": "v"}),
            b"pickle",
            _forbidden_payload(),
        ]
    )

    reader = _make_workflow_session()
    with pytest.raises(RestrictedUnpicklingError):
        await storage.recover(reader, InteractiveInput())

    assert reader.state().get("k") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["inmemory", "persistence"])
async def test_real_agent_session_checkpoint_roundtrip_covers_allowlisted_state(backend):
    expected = _rich_state()
    writer = _make_agent_session()
    writer.state().update_global(expected)

    if backend == "inmemory":
        checkpointer = InMemoryCheckpointer()
        await checkpointer.pre_agent_execute(writer, None)
        await checkpointer.post_agent_execute(writer)
        reader_checkpointer = checkpointer
    else:
        kv = MockKVStore()
        checkpointer = PersistenceCheckpointer(kv)
        await checkpointer.post_agent_execute(writer)
        reader_checkpointer = PersistenceCheckpointer(kv)

    reader = _make_agent_session()
    await reader_checkpointer.pre_agent_execute(reader, None)
    actual = reader.state().get_state()["global_state"]

    assert actual == expected
    assert isinstance(actual[INTERRUPTION_KEY], ToolInterruptionState)
    assert isinstance(actual["workflow_interruption"], InterruptionState)
    assert actual["context"]["cid"]["messages"][3].offload_handle == "h1"
