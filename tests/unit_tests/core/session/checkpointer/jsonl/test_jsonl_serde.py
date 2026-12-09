# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

import json
import math
from collections import OrderedDict
from dataclasses import dataclass
from enum import IntEnum

import pytest

from openjiuwen.core.graph.store import GraphState, PendingNode
from openjiuwen.core.session import InteractiveInput
from openjiuwen.core.session.checkpointer.jsonl.serde import (
    SERDE_MARKER,
    JsonlSerdeError,
    from_json_safe,
    to_json_safe,
)
from openjiuwen.core.session.checkpointer.step_delta import RangeDelta, StepRecord
from openjiuwen.core.session.vcs.models import MessageDelta, StateDelta


def roundtrip(obj):
    encoded = to_json_safe(obj)
    text = json.dumps(encoded, ensure_ascii=False, allow_nan=False)  # must be strictly JSON-encodable
    return from_json_safe(json.loads(text)), encoded


class Color(IntEnum):
    RED = 1


@dataclass
class Opaque:
    value: int


class TestPlainValuesStayReadable:
    @pytest.mark.parametrize("value", [None, True, False, 0, -3, 2**70, 1.5, '你好 "q" \n', "", [], {}])
    def test_scalars_and_empty_containers_are_verbatim(self, value):
        decoded, encoded = roundtrip(value)
        assert decoded == value and type(decoded) is type(value)
        assert encoded == value

    def test_nested_json_data_is_plain_json(self):
        data = {"a": [1, {"b": None, "c": [True, "x"]}], "msg": "hello"}
        decoded, encoded = roundtrip(data)
        assert decoded == data
        assert encoded == data  # no tags introduced
        assert SERDE_MARKER not in json.dumps(encoded)

    def test_result_is_a_new_object(self):
        data = {"a": [1]}
        assert to_json_safe(data) is not data
        assert to_json_safe(data)["a"] is not data["a"]


class TestLeafFallback:
    def test_only_the_bad_leaf_is_wrapped(self):
        data = {"text": "plain", "obj": Opaque(7), "list": [1, (2, 3)]}
        decoded, encoded = roundtrip(data)
        assert decoded == data
        assert encoded["text"] == "plain"
        assert encoded["obj"][SERDE_MARKER] == "pickle_b64"
        assert encoded["list"][0] == 1
        assert encoded["list"][1][SERDE_MARKER] == "pickle_b64"

    @pytest.mark.parametrize(
        "value",
        [
            (1, 2),
            {1, 2},
            frozenset({"a"}),
            b"bytes",
            bytearray(b"x"),
            float("nan"),
            float("inf"),
            float("-inf"),
            Color.RED,
            OrderedDict(a=1),
            {1: "int key"},
            {("t", 1): "tuple key"},
            {"a": 1, 2: "mixed keys"},
            ValueError("boom"),
        ],
    )
    def test_lossless_roundtrip_through_pickle_leaf(self, value):
        decoded, encoded = roundtrip(value)
        if isinstance(value, float) and math.isnan(value):
            assert math.isnan(decoded)
        elif isinstance(value, Exception):
            assert type(decoded) is type(value) and decoded.args == value.args
        else:
            assert decoded == value and type(decoded) is type(value)
        assert encoded[SERDE_MARKER] == "pickle_b64"

    def test_subclass_instances_keep_their_type(self):
        decoded, _ = roundtrip({"c": Color.RED, "o": OrderedDict(x=1)})
        assert type(decoded["c"]) is Color and type(decoded["o"]) is OrderedDict

    def test_business_dict_using_marker_key_is_escaped(self):
        data = {SERDE_MARKER: "pickle_b64", "data": "AAAA", "other": [1, {SERDE_MARKER: 1}]}
        decoded, encoded = roundtrip(data)
        assert decoded == data
        assert encoded[SERDE_MARKER] == "escaped_dict"

    def test_unpicklable_leaf_raises_serde_error(self):
        with pytest.raises(JsonlSerdeError):
            to_json_safe({"fn": lambda: 1})

    def test_serde_error_is_not_a_value_error(self):
        assert not issubclass(JsonlSerdeError, ValueError)


class TestRealWorldObjects:
    def test_interactive_input(self):
        user_input = InteractiveInput()
        user_input.update("node-a", {"aa": "any key"})
        decoded, _ = roundtrip({"__interactive_input__": [user_input]})
        restored = decoded["__interactive_input__"][0]
        assert isinstance(restored, InteractiveInput)
        assert restored.user_inputs == user_input.user_inputs

    def test_graph_state_with_pending_node_exception(self):
        state = GraphState(
            ns="wf",
            step=3,
            channel_values={"a": [1, 2], "b": {"k": "v"}},
            pending_buffer=[],
            pending_node={"n": PendingNode(node_name="n", status="failed", exception=[RuntimeError("bad")])},
            node_version={"n": 2},
        )
        decoded, _ = roundtrip(state)
        assert isinstance(decoded, GraphState)
        assert decoded.channel_values == state.channel_values and decoded.step == 3
        restored_exc = decoded.pending_node["n"].exception[0]
        assert isinstance(restored_exc, RuntimeError) and restored_exc.args == ("bad",)

    def test_tool_interruption_state(self):
        from openjiuwen.core.foundation.llm import AssistantMessage
        from openjiuwen.core.single_agent.interrupt.state import INTERRUPTION_KEY, ToolInterruptionState

        interruption = ToolInterruptionState(
            ai_message=AssistantMessage(content="need confirm"), iteration=2, original_query="q"
        )
        value = {INTERRUPTION_KEY: interruption, "plain": "text"}
        decoded, encoded = roundtrip(value)
        assert encoded["plain"] == "text"
        restored = decoded[INTERRUPTION_KEY]
        assert type(restored) is ToolInterruptionState
        assert restored.iteration == 2 and restored.original_query == "q"
        assert restored.ai_message.content == "need confirm"


class TestStepDataclasses:
    def test_deltas_are_readable_tagged_objects(self):
        delta = MessageDelta(context_id="c", kind="append", messages=[{"role": "user", "content": "hi"}])
        decoded, encoded = roundtrip(delta)
        assert decoded == delta
        assert encoded[SERDE_MARKER] == "step_dataclass" and encoded["type"] == "MessageDelta"
        assert encoded["fields"]["messages"] == [{"role": "user", "content": "hi"}]  # plain JSON inside

    def test_range_and_state_delta_and_record(self):
        range_delta = RangeDelta(context_id="c", start=1, end=2, messages=[{"role": "user", "content": "x"}])
        state_delta = StateDelta(set={"a.b": (1, 2), "c": "d"}, removed=["e"])
        record = StepRecord(
            seq=4,
            iteration=2,
            kind="step",
            query="q",
            context=[range_delta],
            state=state_delta,
            state_full={"k": {1: 2}},
        )
        decoded, encoded = roundtrip(record)
        assert decoded == record
        assert encoded["fields"]["context"][0]["type"] == "RangeDelta"
        assert encoded["fields"]["state"]["fields"]["set"]["c"] == "d"  # readable; the tuple is a pickle leaf


class TestMalformedInput:
    @pytest.mark.parametrize(
        "bad",
        [
            {SERDE_MARKER: "pickle_b64", "data": "!!not-base64!!"},
            {SERDE_MARKER: "pickle_b64", "data": "AAAA"},
            {SERDE_MARKER: "pickle_b64"},
            {SERDE_MARKER: "escaped_dict", "data": 3},
            {SERDE_MARKER: "step_dataclass", "type": "Nope", "fields": {}},
            {SERDE_MARKER: "step_dataclass", "type": "MessageDelta", "fields": {"bogus": 1}},
            {SERDE_MARKER: "unknown_kind"},
        ],
    )
    def test_bad_tagged_leaf_raises_serde_error(self, bad):
        with pytest.raises(JsonlSerdeError):
            from_json_safe({"x": [bad]})
