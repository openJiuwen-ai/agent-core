# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""PA-10 session state record: encoding, keys, window tidying and record validation.

Entry-level behaviour with a real DeepAgent lives in test_entries.py; these tests pin the record
format and the error categories without running a model.
"""

import json
from importlib import import_module
from types import SimpleNamespace

import pytest

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import BaseError, ExecutionError
from openjiuwen.core.common.exception.errors import ValidationError as FrameworkValidationError
from openjiuwen.core.foundation.llm import AssistantMessage, SystemMessage, ToolMessage, UserMessage
from openjiuwen.core.foundation.llm.schema.message import UsageMetadata
from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall
from openjiuwen.core.foundation.store import InMemoryKVStore
from openjiuwen.core.single_agent import AgentCard, create_agent_session
from openjiuwen.core.single_agent.interrupt.response import InterruptRequest
from openjiuwen.core.single_agent.interrupt.state import (
    INTERRUPT_AUTO_CONFIRM_KEY,
    INTERRUPTION_KEY,
    ToolInterruptEntry,
    ToolInterruptionState,
)
from openjiuwen.harness.rails.interrupt.ask_user_rail import AskUserRequest

pytestmark = pytest.mark.level0

PKG = "openjiuwen.harness.persistent_agent"
STATE = import_module(f"{PKG}.execution.session_state")
RECORD = import_module(f"{PKG}.schema.session_record")
INTEGRATION = import_module(f"{PKG}.schema.integration")
PART = INTEGRATION.WINDOW_PART_KEY
SECRET = "SECRET-BODY-TEXT"


def call(call_id, name="remember"):
    return ToolCall(id=call_id, type="function", name=name, arguments='{"value": "x"}')


def tool_result(call_id, content="done"):
    return ToolMessage(content=content, tool_call_id=call_id)


def ending(outcome="completed", **overrides):
    fields = dict(
        outcome=outcome,
        request_id="request-1",
        reply_target="chat-1",
        output_refs=(),
        last_group_message_id="m-9",
    )
    fields.update(overrides)
    return INTEGRATION.ExecutionEnding(**fields)


def interruption(*requests, call_id="call-1"):
    requests = requests or (InterruptRequest(message="approve?", auto_confirm_key="remember"),)
    return ToolInterruptionState(
        ai_message=AssistantMessage(content="checking", tool_calls=[call(call_id)]),
        iteration=1,
        original_query="please summarize",
        interrupted_tools={
            call_id: ToolInterruptEntry(
                tool_call=call(call_id),
                interrupt_requests={f"{call_id}-{index}": request for index, request in enumerate(requests)},
            )
        },
    )


def tampered(entry_call=None, ai_call=None):
    """A waiting scene whose interrupt entry or ai_message disagrees with the window's call-1."""
    state = interruption(call_id="call-1")
    if entry_call is not None:
        state.interrupted_tools["call-1"].tool_call = entry_call
    if ai_call is not None:
        state.ai_message.tool_calls = [ai_call]
    return state


def context(agent_id="agent:1", session_id="session%a", execution_id="execution-1"):
    session = create_agent_session(session_id=session_id, card=AgentCard(id=agent_id, name="test"))
    execution = SimpleNamespace(
        agent_id=agent_id,
        session_id=session_id,
        execution_id=execution_id,
        request_id="request-1",
        recovery_ref=None,
        config_fingerprint="a" * 64,
    )
    return SimpleNamespace(execution=execution, session=session, binding=SimpleNamespace(agent_ref=None))


def window(session):
    return session.get_state("context")["default_context_id"]["messages"]


def store(backend=None):
    backend = backend or InMemoryKVStore()
    return STATE.ExecutionStateStore(STATE.WindowStore(backend)), backend


async def skip_sync(_context):
    return None


def record(**overrides):
    data = {
        "schema_version": 1,
        "agent_id": "agent:1",
        "session_id": "session%a",
        "messages": [UserMessage(content=SECRET).model_dump(mode="json")],
        "interruption": None,
        "auto_confirm": {},
        "deepagent_state": None,
        "checkpoint": None,
        "last_group_message_id": "m-9",
        "current_window_id": None,
        "window_seq": None,
        "last_rollover": None,
        "ending": {"outcome": "completed", "request_id": "request-0", "execution_id": "execution-0"},
    }
    data.update(overrides)
    ending_value = data.get("ending")
    if isinstance(ending_value, dict) and ending_value.get("outcome") == "awaiting_confirmation":
        ending_value = dict(ending_value)
        ending_value.setdefault("spec_fingerprint", "a" * 64)
        data["ending"] = ending_value
        ending_value = data["ending"]
    if isinstance(ending_value, dict) and "last_group_message_id" in ending_value:
        ending_value = dict(ending_value)
        if "last_group_message_id" not in overrides:
            data["last_group_message_id"] = ending_value["last_group_message_id"]
        ending_value.pop("last_group_message_id")
        data["ending"] = ending_value
    return data


def assert_invalid(exc_info):
    error = exc_info.value
    assert isinstance(error, FrameworkValidationError)
    assert error.status == StatusCode.DEEPAGENT_CONTEXT_PARAM_ERROR
    assert SECRET not in str(error), "diagnostics never carry record text"


def assert_runtime(exc_info):
    error = exc_info.value
    assert isinstance(error, ExecutionError)
    assert error.status == StatusCode.DEEPAGENT_RUNTIME_ERROR


def test_key_prefix_encodes_each_identity_on_its_own():
    """PA-10-V-19."""
    assert STATE.session_key_prefix("agent", "session") == "pa:agent:session:"
    assert STATE.session_key_prefix("a:b", "c") != STATE.session_key_prefix("a", "b:c")
    assert STATE.session_key_prefix("a%3Ab", "c") != STATE.session_key_prefix("a:b", "c")
    assert STATE.session_key_prefix("代理", "会话 1") == "pa:%E4%BB%A3%E7%90%86:%E4%BC%9A%E8%AF%9D%201:"
    assert STATE.WindowStore.state_key("a:b", "c") == "pa:a%3Ab:c:state"
    assert import_module(PKG).session_key_prefix is STATE.session_key_prefix, "the host imports it from the package"


def test_waiting_record_requires_the_original_spec_fingerprint():
    data = record(
        interruption=RECORD.encode_interruption(interruption()),
        ending={"outcome": "awaiting_confirmation", "request_id": "r", "execution_id": "e"},
    )
    data["ending"].pop("spec_fingerprint")

    with pytest.raises(FrameworkValidationError):
        STATE.parse_record(json.dumps(data))


class FailingBackend(InMemoryKVStore):
    def __init__(self, error):
        super().__init__()
        self.error = error

    async def get(self, key):
        raise self.error

    async def set(self, key, value):
        raise self.error


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [ValueError("backend down"), RECORD.invalid_record("a backend may raise a validation error too")],
)
async def test_backend_faults_are_runtime_errors_whatever_they_raise(error):
    """PA-10-V-09: a backend fault is never taken for an invalid record."""
    window_store = STATE.WindowStore(FailingBackend(error))
    with pytest.raises(BaseError) as exc_info:
        await window_store.load_state("agent", "session")
    assert_runtime(exc_info)
    assert exc_info.value.__cause__ is error
    with pytest.raises(BaseError) as exc_info:
        await window_store.save_state("agent", "session", "{}")
    assert_runtime(exc_info)


def test_messages_round_trip_exactly():
    """PA-10-V-11."""
    messages = [
        SystemMessage(content="system"),
        UserMessage(content="task", metadata={PART: "execution_header"}),
        AssistantMessage(
            content="checking",
            tool_calls=[call("call-1")],
            reasoning_content="why",
            usage_metadata=UsageMetadata(input_tokens=3, output_tokens=4),
        ),
        tool_result("call-1", "remembered"),
        UserMessage(content=[{"type": "text", "text": "image result"}]),
    ]
    restored = RECORD.decode_messages(json.loads(json.dumps(RECORD.encode_messages(messages))))
    assert restored == messages
    assert [type(message) for message in restored] == [type(message) for message in messages]


def test_a_reply_with_saved_responses_items_round_trips_exactly():
    reply = AssistantMessage(
        content="checking",
        tool_calls=[ToolCall(id="call-1", type="function", name="remember", arguments="{}", response_item_id="fc-1")],
        metadata={"responses_items": {
            "version": 1,
            "origin": {"provider": "openai", "host": "api.openai.com", "model": "gpt-5.4"},
            "reasoning_tokens": 12,
            "items": [
                {"type": "reasoning", "id": "rs-1", "summary": [], "encrypted_content": "gAAAA-sealed"},
                {"type": "function_call", "call_id": "call-1", "name": "remember", "status": "completed"},
            ],
        }},
        response_id="resp-1",
        response_model="gpt-5.4",
        provider_metadata={"status": "completed"},
    )

    assert RECORD.decode_messages(json.loads(json.dumps(RECORD.encode_messages([reply])))) == [reply]


def test_a_tool_call_round_trip_keeps_what_runs_but_not_the_stream_index():
    """PA-10-V-11: the message format keeps id, type, name, arguments and response_item_id, not index."""
    sent = ToolCall(id="call-1", type="function", name="remember", arguments="{}", index=0, response_item_id="item-1")
    message = AssistantMessage(content="checking", tool_calls=[sent], metadata={PART: "x"})
    restored = RECORD.decode_messages(json.loads(json.dumps(RECORD.encode_messages([message]))))[0]
    kept = restored.tool_calls[0]
    assert (kept.id, kept.type, kept.name, kept.arguments, kept.response_item_id) == (
        "call-1",
        "function",
        "remember",
        "{}",
        "item-1",
    )
    assert kept.index is None and restored.metadata == {PART: "x"}


def test_message_subclasses_are_not_saved():
    class NotedUserMessage(UserMessage):
        note: str = "dropped by UserMessage"

    with pytest.raises(BaseError) as exc_info:
        RECORD.encode_messages([NotedUserMessage(content="x")])
    assert_runtime(exc_info)


def test_interruption_round_trip_keeps_request_types_and_fields():
    """PA-10-V-17: an answer request keeps its questions, so a reply can be told from a permission."""
    ask = AskUserRequest(message="choose", questions=[{"question": "which file?", "options": ["a", "b"]}])
    permission = InterruptRequest(message="approve?", auto_confirm_key="remember", metadata={"risk": "write"})
    state = interruption(permission, ask)
    restored = RECORD.decode_interruption(json.loads(json.dumps(RECORD.encode_interruption(state))))
    requests = list(restored.interrupted_tools["call-1"].interrupt_requests.values())
    assert [type(request) for request in requests] == [InterruptRequest, AskUserRequest]
    assert requests == [permission, ask]
    assert requests[1].questions == ask.questions
    assert restored.ai_message == state.ai_message
    assert (restored.iteration, restored.original_query) == (1, "please summarize")


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["matching", "other_request", "other_spec", "bad_identity", "missing"])
async def test_discard_confirmation_preserves_results_and_metadata(target):
    api = import_module(PKG)
    backend = InMemoryKVStore()
    scene = interruption(call_id="call-pending")
    messages = [
        UserMessage(content="task"),
        AssistantMessage(tool_calls=[call("call-done"), call("call-pending")]),
        tool_result("call-done", "REAL-RESULT"),
    ]
    scene.ai_message = messages[1]
    data = record(
        messages=RECORD.encode_messages(messages), interruption=RECORD.encode_interruption(scene),
        auto_confirm={"remember": True}, current_window_id="window-1", window_seq=1,
        ending={"outcome": "awaiting_confirmation", "request_id": "request-1", "execution_id": "execution-1"},
    )
    if target == "bad_identity":
        data["agent_id"] = "another-agent"
    raw = json.dumps(data)
    if target != "missing":
        await backend.set(KEY, raw)
    await backend.set(STATE.session_key_prefix("agent:1", "session%a") + "archive:1", "untouched-archive")
    args = dict(agent_id="agent:1", session_id="session%a", request_id="request-1", spec_fingerprint="a" * 64)
    if target == "other_request":
        args["request_id"] = "another-request"
    if target == "other_spec":
        args["spec_fingerprint"] = "b" * 64
    if target in {"bad_identity", "other_spec"}:
        with pytest.raises(BaseError):
            await api.discard_persistent_confirmation(backend, **args)
    else:
        assert await api.discard_persistent_confirmation(backend, **args) is (target == "matching")
    if target != "matching":
        assert await backend.get(KEY) == (None if target == "missing" else raw)
        return
    updated = await saved(backend)
    for field in ("auto_confirm", "current_window_id", "window_seq", "last_rollover", "last_group_message_id"):
        assert updated[field] == data[field]
    results = [message for message in RECORD.decode_messages(updated["messages"]) if isinstance(message, ToolMessage)]
    assert [(message.tool_call_id, message.content) for message in results] == [
        ("call-done", "REAL-RESULT"), ("call-pending", STATE.PLACEHOLDER_TEXT),
    ]
    assert updated["interruption"] is None and updated["ending"]["outcome"] == "error"
    assert await backend.get(STATE.session_key_prefix("agent:1", "session%a") + "archive:1") == "untouched-archive"
    assert await api.discard_persistent_confirmation(backend, **args) is False


def test_carried_answers_round_trip_preserves_native_payloads_and_request_subclasses():
    from openjiuwen.core.single_agent.interrupt.state import InterruptAnswer
    from openjiuwen.harness.rails.interrupt.confirm_rail import ConfirmPayload

    scene = interruption()
    request = AskUserRequest(
        message="choose", questions=[{"question": "which?"}], interrupt_id="intr-earlier",
        interrupt_owner="tool-policy", interrupt_kind="confirm",
    )
    scene.interrupted_tools["call-1"].carried_answers = {"call-1": {"tool-policy": InterruptAnswer(
        owner="tool-policy", kind="confirm", value=ConfirmPayload(approved=True), request=request, carried=True,
    )}}
    restored = RECORD.decode_interruption(json.loads(json.dumps(RECORD.encode_interruption(scene))))
    answer = restored.interrupted_tools["call-1"].carried_answers["call-1"]["tool-policy"]
    assert answer.owner == "tool-policy" and answer.carried is True
    assert answer.value == {"approved": True, "feedback": "", "auto_confirm": False, "persist_allow": None}
    assert type(answer.request) is AskUserRequest and answer.request.questions == [{"question": "which?"}]


def test_legacy_interruption_json_gets_stable_ids_and_empty_carried_answers():
    encoded = RECORD.encode_interruption(interruption())
    entry = encoded["interrupted_tools"]["call-1"]
    entry.pop("carried_answers", None)
    encoded["auto_confirm_mapping"] = {"call-1": "remember"}
    for request in entry["interrupt_requests"].values():
        for field in ("interrupt_id", "interrupt_owner", "interrupt_kind"):
            request["data"].pop(field, None)
    first = RECORD.decode_interruption(encoded).interrupted_tools["call-1"]
    second = RECORD.decode_interruption(encoded).interrupted_tools["call-1"]
    assert first.carried_answers == {}
    assert first.interrupt_requests["call-1-0"].interrupt_id == "intr_call-1-0"
    assert second.interrupt_requests["call-1-0"].interrupt_id == "intr_call-1-0"


def test_carried_answers_keep_legacy_metadata_kind():
    from openjiuwen.core.single_agent.interrupt.state import InterruptAnswer

    scene = interruption()
    request = InterruptRequest(interrupt_id="intr-old", interrupt_owner="owner",
                               metadata={"interrupt_kind": "skill_evolution_approval"})
    scene.interrupted_tools["call-1"].carried_answers = {"call-1": {"owner": InterruptAnswer(
        owner="owner", kind="skill_evolution_approval", value={"action": "allow_once"}, request=request, carried=True,
    )}}
    restored = RECORD.decode_interruption(RECORD.encode_interruption(scene))
    assert restored.interrupted_tools["call-1"].carried_answers["call-1"]["owner"].value == {"action": "allow_once"}


def test_carried_answers_keep_typed_ask_user_payload_and_reject_unknown_requests():
    from openjiuwen.core.single_agent.interrupt.state import InterruptAnswer
    from openjiuwen.harness.rails.interrupt.ask_user_rail import AskUserPayload

    scene = interruption()
    request = AskUserRequest(
        interrupt_id="intr-ask", interrupt_owner="ask-owner", interrupt_kind="ask_user",
        questions=[{"question": "which?", "options": ["a", "b"]}],
    )
    scene.interrupted_tools["call-1"].carried_answers = {"call-1": {"ask-owner": InterruptAnswer(
        owner="ask-owner", kind="ask_user", value=AskUserPayload(answers={"which?": "b"}),
        request=request, carried=True,
    )}}
    encoded = json.loads(json.dumps(RECORD.encode_interruption(scene)))
    restored = RECORD.decode_interruption(encoded).interrupted_tools["call-1"].carried_answers["call-1"]["ask-owner"]
    assert restored.value == {"answers": {"which?": "b"}}
    assert restored.request.questions == [{"question": "which?", "options": ["a", "b"]}]
    encoded["interrupted_tools"]["call-1"]["carried_answers"]["call-1"]["ask-owner"]["request"]["type"] = "unknown"
    with pytest.raises(BaseError) as caught:
        RECORD.decode_interruption(encoded)
    assert_invalid(caught)


@pytest.mark.parametrize("field", ["owner", "kind", "request_owner"])
def test_carried_answers_reject_misattributed_saved_approval(field):
    from openjiuwen.core.single_agent.interrupt.state import InterruptAnswer

    scene = interruption()
    request = InterruptRequest(interrupt_id="intr-old", interrupt_owner="owner", interrupt_kind="confirm")
    scene.interrupted_tools["call-1"].carried_answers = {"call-1": {"owner": InterruptAnswer(
        owner="owner", kind="confirm", value={"approved": True}, request=request, carried=True,
    )}}
    encoded = RECORD.encode_interruption(scene)
    answer = encoded["interrupted_tools"]["call-1"]["carried_answers"]["call-1"]["owner"]
    if field == "request_owner":
        answer["request"]["data"]["interrupt_owner"] = "foreign"
    else:
        answer[field] = "foreign"
    with pytest.raises(BaseError) as caught:
        RECORD.decode_interruption(encoded)
    assert_invalid(caught)


def test_unlisted_interrupt_request_types_are_not_saved():
    class CustomRequest(InterruptRequest):
        extra: str = "would be lost"

    with pytest.raises(BaseError) as exc_info:
        RECORD.encode_interruption(interruption(CustomRequest(message="x")))
    assert_runtime(exc_info)


def test_unknown_request_tag_is_an_invalid_record():
    encoded = RECORD.encode_interruption(interruption())
    next(iter(encoded["interrupted_tools"]["call-1"]["interrupt_requests"].values()))["type"] = "module.Custom"
    with pytest.raises(BaseError) as exc_info:
        RECORD.decode_interruption(encoded)
    assert_invalid(exc_info)


@pytest.mark.parametrize(
    "raw",
    [
        b"\xff not json",
        "[1, 2]",
        json.dumps(record(schema_version=2)),
        json.dumps(record(unexpected="field")),
        json.dumps(record(auto_confirm={"remember": "yes"})),
        json.dumps({key: value for key, value in record().items() if key != "ending"}),
    ],
    ids=["not-json", "not-object", "unsupported-version", "extra-field", "loose-type", "missing-field"],
)
def test_malformed_records_are_invalid(raw):
    """PA-10-V-10."""
    with pytest.raises(BaseError) as exc_info:
        RECORD.parse_record(raw)
    assert_invalid(exc_info)


def test_component_only_v1_record_is_not_mistaken_for_the_final_v1_shape():
    """PA-11-V-15: the pre-checkpoint component record is not a compatible input."""
    legacy = {
        key: value
        for key, value in record().items()
        if key not in {"checkpoint", "last_group_message_id", "current_window_id", "window_seq", "last_rollover"}
    }
    with pytest.raises(BaseError) as exc_info:
        RECORD.parse_record(json.dumps(legacy))
    assert_invalid(exc_info)


def test_stopped_call_placeholders_follow_their_group_and_are_idempotent():
    """PA-10-V-08: real and native interruption results stay; only missing ones get the placeholder."""
    native_interrupted = tool_result("call-b", "[Interrupted] Tool 'remember' execution was cancelled by user.")
    messages = [
        UserMessage(content="task"),
        AssistantMessage(content="", tool_calls=[call("call-a"), call("call-b"), call("call-c")]),
        tool_result("call-a"),
        native_interrupted,
        UserMessage(content="[Request cancelled by user]"),
    ]
    patched = STATE.patch_stopped_calls(messages)
    assert [getattr(message, "tool_call_id", None) for message in patched] == [
        None,
        None,
        "call-a",
        "call-b",
        "call-c",
        None,
    ]
    placeholder = patched[4]
    assert placeholder.content == "结果未取得，实际效果需核实"
    assert placeholder.metadata == {PART: "stopped_tool_placeholder"}
    assert STATE.patch_stopped_calls(patched) == patched, "patching again changes nothing"
    assert STATE.unpaired_tool_calls(patched) == []


def test_results_pair_only_with_their_own_group():
    """A call id reused by a later group is not answered by the earlier result."""
    reused = [
        UserMessage(content="first task"),
        AssistantMessage(content="", tool_calls=[call("call-1")]),
        tool_result("call-1"),
        UserMessage(content="second task"),
        AssistantMessage(content="", tool_calls=[call("call-1")]),
    ]
    assert STATE.unpaired_tool_calls(reused) == ["call-1"]
    patched = STATE.patch_stopped_calls(reused)
    assert patched[-1].tool_call_id == "call-1" and patched[-1].metadata == {PART: "stopped_tool_placeholder"}
    assert STATE.unpaired_tool_calls(patched) == []


def test_tidy_window_drops_background_and_marks_the_end():
    """PA-10-V-03 at the window level: history and the one-line header stay as they are."""
    header = UserMessage(content="【本次执行】类型：新任务", metadata={PART: "execution_header"})
    messages = [
        UserMessage(content="old"),
        header,
        UserMessage(content="background", metadata={PART: "temporary_background"}),
        UserMessage(content="task"),
        AssistantMessage(content="answer"),
    ]
    done = ending(output_refs=("out_1",), answer_text="answer", answer_segments=1)
    tidied = STATE.tidy_window(messages, done, "execution-1")
    assert tidied[:-1] == [messages[0], header, messages[3], messages[4]], "an unchanged answer is not repeated"
    marker = tidied[-1]
    assert marker.metadata == {PART: "execution_end"}
    assert marker.content == (
        "【执行结束】request_id：request-1；execution_id：execution-1；结局：已完成；"
        "交出候选：最终回答 1 段（以结束记录为准）；群消息已扫描到：m-9"
    )
    paused = STATE.tidy_window(messages, ending("budget_denied", last_group_message_id=None), "execution-1")
    assert paused[-1].content.endswith("结局：暂停（budget_denied）；交出候选：无；群消息已扫描到：无")
    waiting = STATE.tidy_window(messages, ending("awaiting_confirmation"), "execution-1")
    assert waiting == [messages[0], header, messages[3], messages[4]], "a waiting scene gets no marker"


@pytest.mark.asyncio
async def test_load_restores_state_and_the_waiting_scene():
    state = interruption()
    window_messages = [UserMessage(content="task"), AssistantMessage(content="checking", tool_calls=[call("call-1")])]
    data = record(
        messages=RECORD.encode_messages(window_messages),
        interruption=RECORD.encode_interruption(state),
        auto_confirm={"remember": True},
        deepagent_state={"iteration": 2, "plan_mode": {"mode": "plan"}},
        ending={
            "outcome": "awaiting_confirmation",
            "request_id": "request-0",
            "execution_id": "execution-0",
            "reply_target": "chat-0",
            "spec_fingerprint": "a" * 64,
            "last_group_message_id": "m-3",
        },
    )
    state_store, backend = store()
    await backend.set(STATE.WindowStore.state_key("agent:1", "session%a"), json.dumps(data))
    ctx = context()
    loaded = await state_store.load(ctx)
    assert loaded.waiting == INTEGRATION.WaitingScene("request-0", "chat-0", "a" * 64)
    assert loaded.last_group_message_id == "m-3"
    assert window(ctx.session) == window_messages, "a waiting scene's unpaired call is legitimate"
    assert ctx.session.get_state(INTERRUPTION_KEY) == state
    assert ctx.session.get_state(INTERRUPT_AUTO_CONFIRM_KEY) == {"remember": True}
    assert ctx.session.get_state("deepagent") == {"iteration": 2, "plan_mode": {"mode": "plan"}}


@pytest.mark.asyncio
async def test_load_rejects_archive_when_old_window_snapshot_does_not_match():
    """PA-11 recovery must not accept matching IDs when the archived content differs."""
    state_store, backend = store()
    data = record(
        checkpoint={
            "request_id": "request-0",
            "execution_id": "execution-0",
            "iteration_seq": 2,
            "kind": "react_iteration",
        },
        ending=None,
        current_window_id="window-1",
        window_seq=1,
    )
    await backend.set(STATE.WindowStore.state_key("agent:1", "session%a"), json.dumps(data))
    await state_store._store.archive_window(
        "agent:1",
        "session%a",
        {
            "old_window_id": "window-1",
            "old_window_seq": 1,
            "new_window_id": "window-2",
            "new_window_seq": 2,
            "trigger_kind": "agent",
            "request_id": "request-0",
            "execution_id": "execution-0",
            "spec_fingerprint": "a" * 64,
            "seed": {"objective": "continue"},
            "retained_item_refs": [],
            "token_usage": {"input_tokens": 100},
            "messages": RECORD.encode_messages([UserMessage(content="archived old window")]),
            "candidate_fingerprint": "c" * 64,
            "iteration_seq": 2,
            "last_group_message_id": "m-9",
        },
    )
    recovering = context()
    recovering.execution.request_id = "request-0"
    recovering.execution.recovery_ref = "execution-0"
    recovering.execution.config_fingerprint = "a" * 64

    with pytest.raises(BaseError) as exc_info:
        await state_store.load(recovering)

    assert_invalid(exc_info)
    assert recovering.session.get_state("context") is None


@pytest.mark.asyncio
async def test_a_waiting_call_is_compared_without_its_stream_index():
    """The message format drops ToolCall.index, so an entry that kept it still matches the window."""
    state_store, backend = store()
    indexed = ToolCall(id="call-1", type="function", name="remember", arguments='{"value": "x"}', index=0)
    data = record(
        messages=RECORD.encode_messages([AssistantMessage(content="checking", tool_calls=[call("call-1")])]),
        interruption=RECORD.encode_interruption(tampered(entry_call=indexed)),
        ending={"outcome": "awaiting_confirmation", "request_id": "r", "execution_id": "e"},
    )
    await backend.set(STATE.WindowStore.state_key("agent:1", "session%a"), json.dumps(data))
    loaded = await state_store.load(context())
    assert loaded.waiting is not None


@pytest.mark.asyncio
async def test_missing_record_starts_an_empty_window():
    state_store, _ = store()
    ctx = context()
    assert await state_store.load(ctx) == INTEGRATION.LoadedRecord()
    assert ctx.session.get_state("context") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["stopped", "cancelled", "error"])
async def test_loading_an_interrupted_record_patches_in_memory_only(outcome):
    """PA-10-V-08: records of stopped, cancelled or failed Executions are repaired on load, never written."""
    messages = [UserMessage(content="task"), AssistantMessage(content="", tool_calls=[call("call-1")])]
    data = record(
        messages=RECORD.encode_messages(messages),
        ending={"outcome": outcome, "request_id": "request-0", "execution_id": "execution-0"},
    )
    state_store, backend = store()
    key = STATE.WindowStore.state_key("agent:1", "session%a")
    raw = json.dumps(data)
    await backend.set(key, raw)
    ctx = context()
    await state_store.load(ctx)
    loaded = window(ctx.session)
    assert STATE.unpaired_tool_calls(loaded) == []
    assert loaded[-1].metadata == {PART: "stopped_tool_placeholder"}
    assert await backend.get(key) == raw


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        {"agent_id": "agent:2"},
        {"session_id": "SESSION%a"},
        {"messages": [{"role": "robot", "content": SECRET}]},
        {"messages": [{"role": "assistant", "content": SECRET, "tool_calls": "not a list"}]},
        {
            "messages": RECORD.encode_messages([AssistantMessage(content=SECRET, tool_calls=[call("call-x")])]),
            "ending": {"outcome": "completed", "request_id": "r", "execution_id": "e"},
        },
        {
            "messages": RECORD.encode_messages([AssistantMessage(content=SECRET, tool_calls=[call("call-x")])]),
            "interruption": RECORD.encode_interruption(interruption(call_id="call-1")),
            "ending": {"outcome": "awaiting_confirmation", "request_id": "r", "execution_id": "e"},
        },
        {"interruption": RECORD.encode_interruption(interruption())},
        {"deepagent_state": {"task_plan": {"tasks": "not a list"}}},
        {"messages": [{"role": ["user"], "content": SECRET}]},
        {"messages": [{"role": {"name": "user"}, "content": SECRET}]},
        {
            "messages": RECORD.encode_messages(
                [
                    AssistantMessage(content=SECRET, tool_calls=[call("call-x")]),
                    UserMessage(content="next"),
                    tool_result("call-x"),
                ]
            ),
            "ending": {"outcome": "stopped", "request_id": "r", "execution_id": "e"},
        },
        {
            "messages": RECORD.encode_messages(
                [AssistantMessage(content=SECRET, tool_calls=[call("call-1")]), tool_result("call-1")]
            ),
            "interruption": RECORD.encode_interruption(interruption(call_id="call-1")),
            "ending": {"outcome": "awaiting_confirmation", "request_id": "r", "execution_id": "e"},
        },
        {
            "messages": RECORD.encode_messages(
                [
                    AssistantMessage(content=SECRET, tool_calls=[call("call-0")]),
                    UserMessage(content="next"),
                    AssistantMessage(content="checking", tool_calls=[call("call-1")]),
                ]
            ),
            "interruption": RECORD.encode_interruption(interruption(call_id="call-1")),
            "ending": {"outcome": "awaiting_confirmation", "request_id": "r", "execution_id": "e"},
        },
        {
            "messages": RECORD.encode_messages(
                [
                    AssistantMessage(content=SECRET, tool_calls=[call("call-1"), call("call-2")]),
                    tool_result("call-2"),
                ]
            ),
            "interruption": RECORD.encode_interruption(interruption(call_id="call-1")),
            "ending": {"outcome": "awaiting_confirmation", "request_id": "r", "execution_id": "e"},
        },
        {
            "messages": RECORD.encode_messages([AssistantMessage(content=SECRET, tool_calls=[call("call-1")])]),
            "ending": {"outcome": "awaiting_confirmation", "request_id": "r", "execution_id": "e"},
            "interruption": RECORD.encode_interruption(tampered(entry_call=call("call-1", name="delete_file"))),
        },
        {
            "messages": RECORD.encode_messages([AssistantMessage(content=SECRET, tool_calls=[call("call-1")])]),
            "ending": {"outcome": "awaiting_confirmation", "request_id": "r", "execution_id": "e"},
            "interruption": RECORD.encode_interruption(
                tampered(entry_call=ToolCall(id="call-1", type="function", name="remember", arguments='{"value": "y"}'))
            ),
        },
        {
            "messages": RECORD.encode_messages([AssistantMessage(content=SECRET, tool_calls=[call("call-1")])]),
            "ending": {"outcome": "awaiting_confirmation", "request_id": "r", "execution_id": "e"},
            "interruption": RECORD.encode_interruption(tampered(ai_call=call("call-1", name="delete_file"))),
        },
    ],
    ids=[
        "agent-mismatch",
        "session-case-differs",
        "unknown-role",
        "broken-message",
        "unpaired-after-completion",
        "waiting-call-not-interrupted",
        "interruption-without-waiting",
        "broken-deepagent-state",
        "list-role",
        "object-role",
        "result-after-a-later-message",
        "waiting-call-already-answered",
        "waiting-with-an-earlier-unpaired-group",
        "waiting-batch-differs-from-interruption",
        "waiting-entry-runs-another-tool",
        "waiting-entry-has-other-arguments",
        "waiting-ai-message-differs-from-window",
    ],
)
async def test_invalid_records_are_rejected_without_touching_session_or_backend(change, monkeypatch):
    """PA-10-V-10: identity is compared exactly; nothing is written into the Session or the backend."""
    errors = []
    monkeypatch.setattr(STATE.logger, "error", lambda message, *args: errors.append(message % args))
    state_store, backend = store()
    key = STATE.WindowStore.state_key("agent:1", "session%a")
    raw = json.dumps(record(**change))
    await backend.set(key, raw)
    ctx = context()
    with pytest.raises(BaseError) as exc_info:
        await state_store.load(ctx)
    assert_invalid(exc_info)
    assert ctx.session.get_state("context") is None
    assert await backend.get(key) == raw
    assert len(errors) == 1 and "session%a" in errors[0] and SECRET not in errors[0]


KEY = STATE.WindowStore.state_key("agent:1", "session%a")


async def saved(backend):
    raw = await backend.get(KEY)
    return None if raw is None else json.loads(raw)


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["stopped", "cancelled", "error"])
async def test_save_patches_interrupted_endings_and_writes_one_record(outcome, monkeypatch):
    monkeypatch.setattr(STATE.ExecutionStateStore, "_sync_native", staticmethod(skip_sync))
    state_store, backend = store()
    ctx = context()
    ctx.session.update_state(
        {
            "context": {
                "default_context_id": {
                    "messages": [
                        UserMessage(content="task"),
                        AssistantMessage(content="", tool_calls=[call("call-a"), call("call-b")]),
                        tool_result("call-a", "uploaded"),
                    ]
                }
            }
        }
    )
    await state_store.save(ctx, ending(outcome))
    data = await saved(backend)
    assert set(data) == {
        "schema_version",
        "agent_id",
        "session_id",
        "messages",
        "interruption",
        "auto_confirm",
        "deepagent_state",
        "checkpoint",
        "last_group_message_id",
        "current_window_id",
        "window_seq",
        "last_rollover",
        "ending",
    }
    messages = RECORD.decode_messages(data["messages"])
    assert [getattr(message, "content", None) for message in messages[2:4]] == [
        "uploaded",
        "结果未取得，实际效果需核实",
    ]
    assert messages[-1].metadata == {PART: "execution_end"}
    assert data["ending"]["outcome"] == outcome and data["ending"]["execution_id"] == "execution-1"


@pytest.mark.asyncio
async def test_terminal_save_uses_final_v1_shape_and_keeps_group_cursor_top_level(monkeypatch):
    monkeypatch.setattr(STATE.ExecutionStateStore, "_sync_native", staticmethod(skip_sync))
    state_store, backend = store()

    await state_store.save(context(), ending(last_group_message_id="m-final"))

    data = await saved(backend)
    assert data["schema_version"] == 1
    assert data["checkpoint"] is None and data["ending"]["outcome"] == "completed"
    assert data["last_group_message_id"] == "m-final"
    assert "last_group_message_id" not in data["ending"]
    assert data["current_window_id"] is None and data["window_seq"] is None
    assert data["last_rollover"] is None


@pytest.mark.asyncio
async def test_active_checkpoint_round_trips_without_tidying_the_complete_window(monkeypatch):
    """PA-11-V-12: save a complete active window without applying terminal cleanup."""
    monkeypatch.setattr(STATE.ExecutionStateStore, "_sync_native", staticmethod(skip_sync))
    state_store, backend = store()
    active = context()
    active.session.update_state(
        {
            "context": {
                "default_context_id": {
                    "messages": [
                        UserMessage(content="task"),
                        AssistantMessage(content="checking", tool_calls=[call("call-active")]),
                        tool_result("call-active"),
                        UserMessage(content="temporary", metadata={PART: "temporary_background"}),
                    ]
                }
            }
        }
    )
    checkpoint = INTEGRATION.SessionCheckpoint(
        request_id="request-1",
        execution_id="execution-1",
        iteration_seq=1,
        kind="react_iteration",
        last_group_message_id="m-10",
    )

    await state_store.checkpoint(active, checkpoint)

    data = await saved(backend)
    assert data["checkpoint"] == {
        "request_id": "request-1",
        "execution_id": "execution-1",
        "iteration_seq": 1,
        "kind": "react_iteration",
    }
    assert data["ending"] is None and data["last_group_message_id"] == "m-10"
    assert data["window_seq"] == 1 and data["current_window_id"]
    restored = RECORD.decode_messages(data["messages"])
    assert restored[-1].metadata == {PART: "temporary_background"}
    assert all(message.metadata.get(PART) != "execution_end" for message in restored)

    loaded_context = context()
    loaded = await state_store.load(loaded_context)
    assert loaded.checkpoint == checkpoint
    assert loaded.current_window_id == data["current_window_id"] and loaded.window_seq == 1
    assert loaded.last_group_message_id == "m-10"
    assert window(loaded_context.session)[-1].metadata == {PART: "temporary_background"}


@pytest.mark.asyncio
async def test_checkpoint_write_failure_is_reported_as_failure(monkeypatch):
    """PA-11-V-14: a failed checkpoint must not return as if the next model call were safe."""
    monkeypatch.setattr(STATE.ExecutionStateStore, "_sync_native", staticmethod(skip_sync))
    state_store = STATE.ExecutionStateStore(STATE.WindowStore(FailingBackend(ValueError("backend down"))))
    checkpoint = INTEGRATION.SessionCheckpoint(
        request_id="request-1",
        execution_id="execution-1",
        iteration_seq=1,
        kind="react_iteration",
        last_group_message_id=None,
    )

    with pytest.raises(BaseError) as exc_info:
        await state_store.checkpoint(context(), checkpoint)

    assert_runtime(exc_info)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state, outcome",
    [
        ({"context": {"default_context_id": {"messages": [], "offload_messages": {"h": ["x"]}}}}, "completed"),
        ({"context": {"default_context_id": {"messages": []}, "other": {"messages": []}}}, "completed"),
        ({"context": {"default_context_id": {"messages": []}}}, "awaiting_confirmation"),
        (
            {
                "context": {
                    "default_context_id": {"messages": [AssistantMessage(content="", tool_calls=[call("call-x")])]}
                }
            },
            "completed",
        ),
        ({"__interrupt_auto_confirm__": {"remember": "yes"}}, "completed"),
        (
            {
                "context": {
                    "default_context_id": {
                        "messages": [
                            AssistantMessage(content="", tool_calls=[call("call-x")]),
                            UserMessage(content="next"),
                            tool_result("call-x"),
                        ]
                    }
                }
            },
            "stopped",
        ),
        (
            {
                "context": {
                    "default_context_id": {"messages": [AssistantMessage(content="", tool_calls=[call("call-1")])]}
                },
                "__react_agent_interruption__": tampered(entry_call=call("call-1", name="delete_file")),
            },
            "awaiting_confirmation",
        ),
    ],
    ids=[
        "offloaded-messages",
        "second-window",
        "waiting-without-interruption",
        "unpaired-on-completion",
        "bad-choice",
        "stray-result-on-stop",
        "waiting-entry-runs-another-tool",
    ],
)
async def test_save_checks_fail_as_runtime_errors_and_write_nothing(state, outcome, monkeypatch):
    """PA-10-V-12 and the other save-time checks: nothing is dropped or overwritten silently."""
    monkeypatch.setattr(STATE.ExecutionStateStore, "_sync_native", staticmethod(skip_sync))
    state_store, backend = store()
    ctx = context()
    ctx.session.update_state(state)
    with pytest.raises(BaseError) as exc_info:
        await state_store.save(ctx, ending(outcome))
    assert_runtime(exc_info)
    assert await saved(backend) is None


class FailingEngine:
    def __init__(self, has_context):
        self.has_context = has_context
        self.saved = 0

    def get_context(self, context_id, session_id):
        return object() if self.has_context else None

    async def save_contexts(self, session):
        self.saved += 1
        raise RuntimeError("native context save failed")


class NativeAgent:
    def __init__(self, engine):
        self.react_agent = SimpleNamespace(context_engine=engine)
        self.saved_states = 0

    def save_state(self, session):
        self.saved_states += 1


@pytest.mark.asyncio
async def test_sync_is_skipped_without_a_native_context_and_fails_the_save_when_it_breaks():
    """PA-10-V-16: no empty snapshot overwrites the loaded window; a failed sync writes nothing."""
    keep = context()
    agent = NativeAgent(FailingEngine(has_context=False))
    keep.binding.agent_ref = lambda: agent
    keep.session.update_state({"context": {"default_context_id": {"messages": [UserMessage(content="kept")]}}})
    state_store, backend = store()
    await state_store.save(keep, ending())
    assert agent.react_agent.context_engine.saved == 0 and agent.saved_states == 1
    assert RECORD.decode_messages((await saved(backend))["messages"])[0].content == "kept"

    broken = context()
    broken.binding.agent_ref = lambda: NativeAgent(FailingEngine(has_context=True))
    state_store, backend = store()
    with pytest.raises(BaseError) as exc_info:
        await state_store.save(broken, ending())
    assert_runtime(exc_info)
    assert await saved(backend) is None


def test_offloading_processors_are_found_by_their_registered_type():
    config = SimpleNamespace(
        context_processors=[
            ("MessageOffloader", None),
            ("DialogueCompressor", None),
            ("ToolResultBudgetProcessor", None),
        ]
    )
    agent = SimpleNamespace(react_agent=SimpleNamespace(config=config))
    assert STATE.offloading_processors(agent) == ["MessageOffloader", "ToolResultBudgetProcessor"]
    assert STATE.offloading_processors(SimpleNamespace(react_agent=None)) == []


def test_offloader_subclasses_registered_under_new_names_are_found(monkeypatch):
    from openjiuwen.core.context_engine.context_engine import ContextEngine
    from openjiuwen.core.context_engine.processor.compressor.dialogue_compressor import DialogueCompressor
    from openjiuwen.core.context_engine.processor.offloader.message_summary_offloader import (
        MessageSummaryOffloader as ForkedSummaryOffloader,
    )
    from openjiuwen.core.context_engine.processor.offloader.message_offloader import MessageOffloader

    class HostOffloader(MessageOffloader):
        pass

    class HostForkedOffloader(ForkedSummaryOffloader):
        pass

    class HostCompressor(DialogueCompressor):
        pass

    for processor in (HostOffloader, HostForkedOffloader, HostCompressor):
        monkeypatch.setitem(ContextEngine._PROCESSOR_MAP, processor.processor_type(), processor)
    config = SimpleNamespace(
        context_processors=[("HostOffloader", None), ("HostForkedOffloader", None), ("HostCompressor", None)]
    )
    agent = SimpleNamespace(react_agent=SimpleNamespace(config=config))
    assert STATE.offloading_processors(agent) == ["HostForkedOffloader", "HostOffloader"]


def test_tidy_window_keeps_a_rewritten_answer_and_says_what_was_handed_off():
    """PA-08-V-10: the answer as handed off stays in the window when after_invoke changed it."""
    messages = [UserMessage(content="task"), AssistantMessage(content="native answer")]
    handed = ending(
        output_refs=("out_a", "out_b", "out_f"),
        answer_text="rewritten answer",
        answer_segments=2,
        shared_files=(("reports/q3.md", "upload", "out_f"),),
    )
    tidied = STATE.tidy_window(messages, handed, "execution-1")
    kept = tidied[-2]
    assert kept.metadata == {PART: "handoff_text"}
    assert kept.content == "【实际交出的最终回答】\nrewritten answer"
    assert "交出候选：最终回答 2 段、文件 reports/q3.md（upload，out_f）（以结束记录为准）" in tidied[-1].content

    failed = ending("error", answer_text="rewritten answer", handoff_failure="reports/q3.md: not_found")
    tidied = STATE.tidy_window(messages, failed, "execution-1")
    assert tidied[-2].metadata == {PART: "handoff_text"}, "the answer is kept for a later handoff"
    assert "交出候选：无；未交接原因：reports/q3.md: not_found；群消息已扫描到：m-9" in tidied[-1].content


@pytest.mark.asyncio
async def test_new_records_carry_no_pending_answer(monkeypatch):
    """PA-08-V-14: a saved record keeps version 1 and has no pending_answer key."""
    monkeypatch.setattr(STATE.ExecutionStateStore, "_sync_native", staticmethod(skip_sync))
    state_store, backend = store()
    ctx = context()
    await state_store.load(ctx)
    await state_store.save(ctx, ending(answer_text="answer", answer_segments=1, output_refs=("out_1",)))
    written = await saved(backend)
    assert written["schema_version"] == 1 and set(written["ending"]) == {
        "outcome",
        "request_id",
        "execution_id",
        "spec_fingerprint",
        "reply_target",
        "output_refs",
    }
    assert written["checkpoint"] is None and written["last_group_message_id"] == "m-9"


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [SECRET, None], ids=["text", "null"])
async def test_a_record_with_the_retired_pending_answer_key_is_invalid(value):
    """PA-08-V-14: the strict record model rejects the retired key, even when it is null; nothing is changed."""
    state_store, backend = store()
    data = record(
        ending={"outcome": "error", "request_id": "request-0", "execution_id": "execution-0", "pending_answer": value}
    )
    raw = json.dumps(data)
    await backend.set(KEY, raw)
    with pytest.raises(BaseError) as exc_info:
        await state_store.load(context())
    assert_invalid(exc_info)
    assert await backend.get(KEY) == raw, "the stored record is left as it is"


class WritesThenFails(InMemoryKVStore):
    """A backend whose set raises after the value was stored, e.g. a timeout after the write landed."""

    async def set(self, key, value):
        await super().set(key, value)
        raise RuntimeError("backend write failed")


async def load_previous(backend, monkeypatch):
    monkeypatch.setattr(STATE.ExecutionStateStore, "_sync_native", staticmethod(skip_sync))
    data = record(ending={"outcome": "error", "request_id": "request-0", "execution_id": "execution-0"})
    await InMemoryKVStore.set(backend, KEY, json.dumps(data))
    state_store, _ = store(backend)
    ctx = context()
    await state_store.load(ctx)
    return state_store, ctx


@pytest.mark.asyncio
async def test_a_failed_write_cannot_promise_the_record_is_unchanged(monkeypatch):
    """PA-10-V-09: the entry sees a runtime error, yet the backend may hold the new record."""
    backend = WritesThenFails()
    state_store, ctx = await load_previous(backend, monkeypatch)
    with pytest.raises(BaseError) as exc_info:
        await state_store.save(ctx, ending())
    assert_runtime(exc_info)
    assert (await saved(backend))["ending"]["request_id"] == "request-1", "the write landed before the error"


@pytest.mark.asyncio
async def test_a_save_failing_before_the_write_leaves_the_record(monkeypatch):
    backend = InMemoryKVStore()
    state_store, ctx = await load_previous(backend, monkeypatch)
    loaded = window(ctx.session)
    ctx.session.update_state(
        {"context": {"default_context_id": {"messages": loaded, "offload_messages": {"handle": ["x"]}}}}
    )
    with pytest.raises(BaseError) as exc_info:
        await state_store.save(ctx, ending())
    assert_runtime(exc_info)
    assert (await saved(backend))["ending"]["request_id"] == "request-0", "nothing was written"
