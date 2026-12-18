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
from openjiuwen.core.graph.store import create_state, create_serializer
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
    with pytest.raises(pickle.UnpicklingError):
        _SERDE.loads_typed(("pickle", payload))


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


_CHECKPOINT_STATE_TYPES = [
    ("openjiuwen.core.single_agent.interrupt.state", "ToolInterruptionState"),
    ("openjiuwen.core.workflow.components.llm.questioner_comp", "ExecutionStatus"),
    ("openjiuwen.core.controller.schema.task", "TaskStatus"),
    ("openjiuwen.core.single_agent.agents.react_agent", "InterruptionState"),
    ("openjiuwen.core.common.constants.enums", "TaskType"),
    ("openjiuwen.core.context_engine.schema.messages", "OffloadUserMessage"),
    ("openjiuwen.core.session.interaction.interactive_input", "InteractiveInput"),
]


@pytest.mark.parametrize("module,name", _CHECKPOINT_STATE_TYPES,
                         ids=[name for _, name in _CHECKPOINT_STATE_TYPES])
def test_restricted_unpickler_loads_checkpoint_state_globals(module, name):
    """中断恢复状态里真实出现的类必须能被 find_class 解析，否则 checkpoint 会被静默丢弃。

    直接构造枚举成员或一个最小实例会因各模型必填字段不同而脆弱；
    这里用 GLOBAL opcode 精确验证白名单解析路径，实例往返由全量 UT 的
    中断恢复用例覆盖。
    """
    payload = f"c{module}\n{name}\n.".encode()
    assert _RestrictedUnpickler(io.BytesIO(payload)).load() is getattr(
        importlib.import_module(module), name
    )
