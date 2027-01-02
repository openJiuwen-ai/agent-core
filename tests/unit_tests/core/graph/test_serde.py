# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.

import builtins
import collections
import datetime
import decimal
import importlib
import io
import pathlib
import pickle
import uuid

import pytest

from openjiuwen.core.foundation.llm.schema.message import UserMessage
from openjiuwen.core.graph.store import RestrictedUnpicklingError, create_serializer, create_state
from openjiuwen.core.graph.store.serde import _RestrictedUnpickler
from openjiuwen.core.session.checkpointer.step_delta import RangeDelta, StepRecord
from openjiuwen.core.session.vcs.models import MessageDelta, StateDelta

_SERDE = create_serializer("pickle")


def _round_trip(obj):
    dump_type, blob = _SERDE.dumps_typed(obj)
    assert dump_type == "pickle"
    return _SERDE.loads_typed((dump_type, blob))


class _CallablePayload:
    """构造引用任意可调用对象的 pickle payload（模拟恶意状态数据）。"""

    def __init__(self, func, args):
        self.func = func
        self.args = args

    def __reduce__(self):
        return self.func, self.args


class _CustomClass:
    def __init__(self, value):
        self.value = value


def _payload(func, args=()):
    return pickle.dumps(_CallablePayload(func, args))


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param(_payload(__import__("os").system, ("echo pwned",)), id="os-system"),
        pytest.param(_payload(builtins.eval, ("1 + 1",)), id="builtins-eval"),
        pytest.param(
            _payload(
                __import__(
                    "openjiuwen.core.graph.store.serde",
                    fromlist=["create_serializer"],
                ).create_serializer,
                ("pickle",),
            ),
            id="openjiuwen-function",
        ),
    ],
)
def test_restricted_unpickler_rejects_malicious_payload(payload):
    with pytest.raises(pickle.UnpicklingError):
        _SERDE.loads_typed(("pickle", payload))


def test_restricted_unpickler_rejects_custom_class():
    payload = pickle.dumps(_CustomClass(1))
    with pytest.raises(RestrictedUnpicklingError):
        _SERDE.loads_typed(("pickle", payload))


def test_restricted_unpickling_error_is_dedicated_unpickling_error():
    assert issubclass(RestrictedUnpicklingError, pickle.UnpicklingError)
    with pytest.raises(RestrictedUnpicklingError, match="Forbidden pickle global"):
        _SERDE.loads_typed(("pickle", _payload(builtins.eval, ("1 + 1",))))


def test_restricted_unpickler_rejects_non_type_builtin_global(monkeypatch):
    """builtins 分支也必须校验是类型，不能因名字在白名单就放行函数/属性。"""
    import openjiuwen.core.graph.store.serde as serde_module

    monkeypatch.setattr(
        serde_module,
        "_ALLOWED_BUILTIN_NAMES",
        serde_module._ALLOWED_BUILTIN_NAMES | {"eval"},
    )
    with pytest.raises(RestrictedUnpicklingError, match="not a type: builtins.eval"):
        _RestrictedUnpickler(io.BytesIO(b"cbuiltins\neval\n.")).load()


def test_restricted_unpickler_getattr_only_supports_enum_members():
    """Python 3.11+ 枚举 pickle 使用 getattr，但只能解析枚举成员，不能变成通用 getattr。"""
    payload = _payload(builtins.getattr, ("abc", "upper"))
    with pytest.raises(RestrictedUnpicklingError, match="Forbidden pickle getattr target"):
        _SERDE.loads_typed(("pickle", payload))


@pytest.mark.parametrize(
    "module,name,error_type",
    [
        pytest.param("openjiuwen.missing.module", "Missing", ModuleNotFoundError, id="missing-module"),
        pytest.param("collections", "MissingClass", AttributeError, id="missing-attribute"),
    ],
)
def test_restricted_unpickler_wraps_import_and_getattr_errors(monkeypatch, module, name, error_type):
    """白名单条目无法导入/取属性时也必须抛专用受限异常并带 module.name 上下文。"""
    import openjiuwen.core.graph.store.serde as serde_module

    monkeypatch.setattr(
        serde_module,
        "_ALLOWED_GLOBALS",
        serde_module._ALLOWED_GLOBALS | {(module, name)},
    )
    payload = f"c{module}\n{name}\n.".encode()
    with pytest.raises(RestrictedUnpicklingError, match=rf"{module}\.{name}") as exc_info:
        _RestrictedUnpickler(io.BytesIO(payload)).load()
    assert isinstance(exc_info.value.__cause__, error_type)


@pytest.mark.parametrize(
    "raw_payload",
    [
        pytest.param(
            b"copenjiuwen.core.graph.store.serde\ncreate_serializer\n.",
            id="openjiuwen-function",
        ),
        pytest.param(
            b"copenjiuwen.core.graph.store.serde\n__builtins__\n.",
            id="openjiuwen-attribute",
        ),
        pytest.param(b"cbuiltins\ngetattr\n.", id="builtins-dunder-helper"),
    ],
)
def test_restricted_unpickler_rejects_non_whitelisted_globals(raw_payload):
    with pytest.raises(pickle.UnpicklingError):
        _RestrictedUnpickler(io.BytesIO(raw_payload)).load()


def test_restricted_unpickler_loads_builtin_containers():
    obj = {
        "list": [1, 2.5, "x", b"y", True, None],
        "tuple": (1, 2),
        "set": {1, 2},
        "frozenset": frozenset({3}),
        "slice": slice(1, 2),
        "range": range(3),
        "bytearray": bytearray(b"ab"),
        "complex": 1 + 2j,
    }
    assert _round_trip(obj) == obj


def test_restricted_unpickler_loads_safe_stdlib_values():
    obj = {
        "datetime": datetime.datetime(2026, 1, 2, 3, 4, 5, tzinfo=datetime.timezone.utc),
        "date": datetime.date(2026, 1, 2),
        "time": datetime.time(3, 4, 5),
        "timedelta": datetime.timedelta(seconds=5),
        "uuid": uuid.UUID("12345678-1234-5678-1234-567812345678"),
        "decimal": decimal.Decimal("1.25"),
        "posix_path": pathlib.PurePosixPath("/a/b"),
        "windows_path": pathlib.PureWindowsPath("C:/a/b"),
        "ordered": collections.OrderedDict([("a", 1)]),
        "defaultdict": collections.defaultdict(list, {"a": [1]}),
        "deque": collections.deque([1, 2]),
        "counter": collections.Counter({"a": 2}),
    }
    loaded = _round_trip(obj)
    assert loaded == obj
    assert isinstance(loaded["defaultdict"], collections.defaultdict)


def test_restricted_unpickler_loads_repo_data_models():
    step = StepRecord(
        seq=1,
        iteration=2,
        kind="step",
        query="q",
        context=[RangeDelta("ctx", 0, 1, [{"role": "user"}], None)],
        state=StateDelta(set={"a": 1}),
    )
    graph_state = create_state(
        ns="default",
        step=2,
        channel_snapshot={"message": UserMessage(content="hi"), "delta": MessageDelta(context_id="c", kind="reset")},
    )

    loaded_step = _round_trip(step)
    loaded_graph = _round_trip(graph_state)

    assert loaded_step == step
    assert loaded_graph.step == 2
    assert loaded_graph.channel_values["message"] == UserMessage(content="hi")
    assert loaded_graph.channel_values["delta"] == MessageDelta(context_id="c", kind="reset")


def test_loads_typed_ignores_none_and_other_type():
    assert _SERDE.loads_typed(None) is None
    assert _SERDE.loads_typed(("json", b"{}")) is None


def test_allowlist_entries_are_importable_types():
    """白名单里的每个 (module, name) 必须能真实导入且是类，否则就是死条目。"""
    from openjiuwen.core.graph.store.serde import _ALLOWED_GLOBALS

    for module, name in _ALLOWED_GLOBALS:
        obj = getattr(importlib.import_module(module), name)
        assert isinstance(obj, type), f"{module}.{name} 不是类"


def test_restricted_unpickler_round_trips_session_state_interactive_input():
    """中断后 session state 里的 InteractiveInput 必须能经 pickle 完整往返。"""
    from openjiuwen.core.common.constants.constant import INTERACTIVE_INPUT
    from openjiuwen.core.session.interaction.interactive_input import InteractiveInput

    state = {INTERACTIVE_INPUT: [InteractiveInput(raw_inputs="confirm"), InteractiveInput(raw_inputs={"a": 1})]}
    loaded = _round_trip(state)

    assert loaded == state
    assert isinstance(loaded[INTERACTIVE_INPUT][0], InteractiveInput)
    assert [item.raw_inputs for item in loaded[INTERACTIVE_INPUT]] == ["confirm", {"a": 1}]


def test_restricted_unpickler_round_trips_tool_interruption_state():
    """ToolInterruptionState 的嵌套条目（ToolInterruptEntry/InterruptAnswer/Request）必须能往返。"""
    from openjiuwen.core.foundation.llm.schema.message import AssistantMessage
    from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall
    from openjiuwen.core.single_agent.interrupt.response import ToolCallInterruptRequest
    from openjiuwen.core.single_agent.interrupt.state import (
        InterruptAnswer,
        ToolInterruptEntry,
        ToolInterruptionState,
    )

    call = ToolCall(id="c1", type="function", name="read", arguments="{}")
    # 非空 interrupt_id：__setstate__ 只给历史空 id 补值，避免往返后与原对象不等。
    request = ToolCallInterruptRequest(interrupt_id="intr_c1", tool_name="read", tool_call_id="c1")
    answer = InterruptAnswer(owner="confirm", kind="confirm", value=True, request=request)
    entry = ToolInterruptEntry(
        tool_call=call,
        interrupt_requests={"c1": request},
        carried_answers={"c1": {"confirm": answer}},
    )
    state = ToolInterruptionState(
        ai_message=AssistantMessage(content="", tool_calls=[call]),
        iteration=1,
        interrupted_tools={"c1": entry},
    )

    loaded = _round_trip(state)

    assert loaded == state
    assert isinstance(loaded.interrupted_tools["c1"], ToolInterruptEntry)
    assert isinstance(loaded.interrupted_tools["c1"].carried_answers["c1"]["confirm"], InterruptAnswer)


def test_restricted_unpickler_round_trips_workflow_interruption_state():
    """InterruptionState 的嵌套条目（WorkflowInterruptEntry/WorkflowOutput/OutputSchema）必须能往返。"""
    from openjiuwen.core.foundation.llm.schema.message import AssistantMessage
    from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall
    from openjiuwen.core.session.interaction.interaction import InteractionOutput
    from openjiuwen.core.session.stream.base import OutputSchema
    from openjiuwen.core.single_agent.agents.react_agent import InterruptionState, WorkflowInterruptEntry
    from openjiuwen.core.workflow.base import WorkflowExecutionState, WorkflowOutput

    call = ToolCall(id="c1", type="function", name="weather", arguments="{}")
    output = WorkflowOutput(
        result=[OutputSchema(type="__interaction__", index=0, payload=InteractionOutput(id="ask", value="weather?"))],
        state=WorkflowExecutionState.INPUT_REQUIRED,
    )
    entry = WorkflowInterruptEntry(tool_call=call, component_ids=["ask"], workflow_execution_state=output)
    state = InterruptionState(
        ai_message=AssistantMessage(content="", tool_calls=[call]),
        iteration=1,
        interrupted_workflows={"wf": entry},
        pending_workflow_id="wf",
        pending_component_id="ask",
    )

    loaded = _round_trip(state)

    assert loaded == state
    assert loaded.interrupted_workflows["wf"].workflow_execution_state.state == WorkflowExecutionState.INPUT_REQUIRED


def test_restricted_unpickler_round_trips_legacy_task_enums():
    """llm_controller 的 session state 里 remaining_tasks 以 model_dump 落盘，枚举对象仍会被 pickle。"""
    from openjiuwen.core.controller.legacy.task.task import DependencyType, TaskStatus

    assert _round_trip(TaskStatus.INTERRUPTED) is TaskStatus.INTERRUPTED
    assert _round_trip(DependencyType.SEQUENTIAL) is DependencyType.SEQUENTIAL


def test_restricted_unpickler_round_trips_controller_event_type():
    """多工作流中断恢复：controller schema 的 EventType 成员随 checkpoint 落盘必须能往返。"""
    from openjiuwen.core.controller.schema.event import EventType

    state = {
        "last_event_type": EventType.TASK_COMPLETION,
        "pending_event_types": [EventType.TASK_INTERACTION, EventType.INPUT, EventType.FOLLOW_UP],
    }

    loaded = _round_trip(state)

    assert loaded == state
    assert loaded["last_event_type"] is EventType.TASK_COMPLETION
    assert all(
        loaded["pending_event_types"][i] is member
        for i, member in enumerate([EventType.TASK_INTERACTION, EventType.INPUT, EventType.FOLLOW_UP])
    )


def test_restricted_unpickler_rejects_event_model_not_in_allowlist():
    """EventType 入白名单不等于其宿主 Event 模型放行，白名单外的类仍必须被拒绝。"""
    from openjiuwen.core.controller.schema.event import Event, EventType

    payload = pickle.dumps(Event(event_id="e1", event_type=EventType.TASK_COMPLETION))
    with pytest.raises(RestrictedUnpicklingError, match="Forbidden pickle global"):
        _SERDE.loads_typed(("pickle", payload))


_CHECKPOINT_STATE_TYPES = [
    ("openjiuwen.core.single_agent.interrupt.state", "ToolInterruptionState"),
    ("openjiuwen.core.workflow.components.llm.questioner_comp", "ExecutionStatus"),
    ("openjiuwen.core.controller.schema.task", "TaskStatus"),
    ("openjiuwen.core.controller.schema.event", "EventType"),
    ("openjiuwen.core.single_agent.agents.react_agent", "InterruptionState"),
    ("openjiuwen.core.common.constants.enums", "TaskType"),
    ("openjiuwen.core.context_engine.schema.messages", "OffloadUserMessage"),
    ("openjiuwen.core.context_engine.schema.messages", "OffloadAssistantMessage"),
    ("openjiuwen.core.context_engine.schema.messages", "OffloadSystemMessage"),
    ("openjiuwen.core.context_engine.schema.messages", "OffloadToolMessage"),
    ("openjiuwen.core.session.interaction.interactive_input", "InteractiveInput"),
    ("openjiuwen.core.single_agent.interrupt.state", "ToolInterruptEntry"),
    ("openjiuwen.core.single_agent.interrupt.state", "InterruptAnswer"),
    ("openjiuwen.core.single_agent.interrupt.response", "InterruptRequest"),
    ("openjiuwen.core.single_agent.interrupt.response", "ClientToolRequest"),
    ("openjiuwen.core.single_agent.interrupt.response", "ToolCallInterruptRequest"),
    ("openjiuwen.harness.rails.interrupt.ask_user_rail", "AskUserRequest"),
    ("openjiuwen.core.single_agent.agents.react_agent", "WorkflowInterruptEntry"),
    ("openjiuwen.core.workflow.base", "WorkflowOutput"),
    ("openjiuwen.core.workflow.base", "WorkflowExecutionState"),
    ("openjiuwen.core.session.stream.base", "OutputSchema"),
    ("openjiuwen.core.session.interaction.interaction", "InteractionOutput"),
    ("openjiuwen.core.controller.legacy.task.task", "TaskStatus"),
    ("openjiuwen.core.controller.legacy.task.task", "DependencyType"),
]


@pytest.mark.parametrize("module,name", _CHECKPOINT_STATE_TYPES, ids=[name for _, name in _CHECKPOINT_STATE_TYPES])
def test_restricted_unpickler_loads_checkpoint_state_globals(module, name):
    """中断恢复状态里真实出现的类必须能被 find_class 解析，否则 checkpoint 会被静默丢弃。

    直接构造枚举成员或一个最小实例会因各模型必填字段不同而脆弱；
    这里用 GLOBAL opcode 精确验证白名单解析路径，实例往返由全量 UT 的
    中断恢复用例覆盖。
    """
    payload = f"c{module}\n{name}\n.".encode()
    assert _RestrictedUnpickler(io.BytesIO(payload)).load() is getattr(importlib.import_module(module), name)
