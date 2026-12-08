# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

import datetime
import decimal
import hashlib
import hmac as hmac_mod
import io
import json
import pickle
import uuid
from dataclasses import dataclass

import pytest
from pydantic import BaseModel

from openjiuwen.core.graph.store import PendingNode
from openjiuwen.core.graph.store.serde import (
    HMAC_KEY_ENV_VAR,
    LEGACY_PLAIN_PICKLE_ENV_VAR,
    SERIALIZER_ENV_VAR,
    JsonSerializer,
    PickleSerializer,
    _RestrictedUnpickler,
    create_checkpoint_serializer,
)
from openjiuwen.core.single_agent.interrupt.response import (
    CLIENT_TOOL_INTERRUPT_OWNER,
    ClientToolRequest,
    InterruptKind,
    ToolCallInterruptRequest,
)
from openjiuwen.core.single_agent.rail.base import AgentTerminationReason, RunKind

_KEY = b"unit-test-hmac-secret"

# 仅 GLOBAL（不 REDUCE）的手工 payload：只触发 find_class，绝不执行任何代码。
_PAYLOAD_OS_GLOBAL = b"cos\nsystem\n."
_PAYLOAD_BUILTIN_EVAL = b"cbuiltins\neval\n."
_PAYLOAD_BUILTIN_OPEN = b"cbuiltins\nopen\n."
_PAYLOAD_BUILTIN_GETATTR = b"cbuiltins\ngetattr\n."


class LocalPydantic(BaseModel):
    x: int


@dataclass
class LocalDataclass:
    x: int


class LocalPlain:
    def __init__(self, x):
        self.x = x


@pytest.fixture(autouse=True)
def _isolate_serde_env(monkeypatch):
    """隔离 serde 环境变量，避免污染其他测试。"""
    for var in (HMAC_KEY_ENV_VAR, SERIALIZER_ENV_VAR, LEGACY_PLAIN_PICKLE_ENV_VAR):
        monkeypatch.delenv(var, raising=False)


# ---------------------------------------------------------------------------
# JsonSerializer 往返
# ---------------------------------------------------------------------------


def test_json_roundtrip_builtin_types_and_non_str_keys():
    ser = JsonSerializer()
    obj = {
        "bytes": b"\x00\xffpayload",
        "datetime": datetime.datetime(2025, 1, 2, 3, 4, 5, 123456),
        "date": datetime.date(2025, 1, 2),
        "time": datetime.time(12, 34, 56),
        "tuple": (1, "a", 2.5, None),
        "set": {1, 2, 3},
        "frozenset": frozenset({4, 5}),
        "uuid": uuid.UUID("12345678-1234-5678-1234-567812345678"),
        "decimal": decimal.Decimal("3.14"),
        "non_str_keys": {1: "int", (2, 3): "tuple", 4.5: "float", None: "none"},
    }
    restored = ser.loads_typed(ser.dumps_typed(obj))
    assert restored == obj


def test_json_roundtrip_openjiuwen_dataclass():
    ser = JsonSerializer()
    obj = PendingNode(node_name="n1", status="running")
    restored = ser.loads_typed(ser.dumps_typed(obj))
    assert restored == obj
    assert type(restored) is PendingNode


def test_json_roundtrip_enum():
    ser = JsonSerializer()
    obj = RunKind.NORMAL
    restored = ser.loads_typed(ser.dumps_typed(obj))
    assert restored is obj


def test_json_str_enum_roundtrips_as_value():
    """StrEnum 成员是 str 子类，按 str 语义编码，往返后为等值字符串（既有行为）。"""
    ser = JsonSerializer()
    restored = ser.loads_typed(ser.dumps_typed(AgentTerminationReason.TOOL_INTERRUPT))
    assert restored == AgentTerminationReason.TOOL_INTERRUPT.value


def test_json_roundtrip_pydantic_nested_subclass_fidelity():
    ser = JsonSerializer()
    inner = ClientToolRequest(message="m", tool_name="t", arguments={"k": "v"})
    outer = ToolCallInterruptRequest(
        tool_name="outer",
        tool_call_id="c1",
        tool_args=inner,
        index=0,
        extra_field="E",
    )
    restored = ser.loads_typed(ser.dumps_typed(outer))
    # 嵌套 openjiuwen 子类实例类型与子类独有字段必须保真，不得退化为父类/dict。
    assert type(restored.tool_args) is ClientToolRequest
    assert restored.tool_args.tool_name == "t"
    assert restored.tool_args.arguments == {"k": "v"}
    assert restored.tool_args.interrupt_kind == InterruptKind.CLIENT_TOOL
    assert restored.tool_args.interrupt_owner == CLIENT_TOOL_INTERRUPT_OWNER
    assert type(restored) is ToolCallInterruptRequest
    assert restored.tool_call_id == "c1"
    assert restored.extra_field == "E"


@pytest.mark.parametrize(
    "obj",
    [
        LocalPydantic(x=1),
        LocalDataclass(x=1),
        LocalPlain(1),
        object(),
    ],
    ids=["pydantic", "dataclass", "plain-object", "object"],
)
def test_json_dumps_rejects_unsupported_types(obj):
    ser = JsonSerializer()
    with pytest.raises(TypeError):
        ser.dumps_typed(obj)


def test_json_loads_rejects_foreign_reconstruction_tag():
    ser = JsonSerializer()
    blob = json.dumps({
        "__ojw_typed__": {"kind": "pydantic", "module": "os", "name": "system"},
        "__ojw_data__": {},
    }).encode("utf-8")
    with pytest.raises(ValueError):
        ser.loads_typed(("json", blob))


def test_json_loads_rejects_wrong_dump_type():
    ser = JsonSerializer()
    with pytest.raises(ValueError):
        ser.loads_typed(("pickle", b"\x80\x04."))


# ---------------------------------------------------------------------------
# PickleSerializer：HMAC fail closed + 受限反序列化
# ---------------------------------------------------------------------------


def test_pickle_roundtrip_with_hmac_prefix():
    ser = PickleSerializer(hmac_key=_KEY)
    obj = {"messages": [ClientToolRequest(message="m", tool_name="t")], "step": 1}
    dump_type, blob = ser.dumps_typed(obj)
    assert dump_type == "pickle"
    assert blob.startswith(b"ojw-checkpoint-hmac-sha256:")
    restored = ser.loads_typed(("pickle", blob))
    assert restored == obj


def test_pickle_fails_closed_without_hmac_key():
    ser = PickleSerializer()
    with pytest.raises(ValueError, match="without HMAC key"):
        ser.dumps_typed({"a": 1})
    with pytest.raises(ValueError, match="without HMAC key"):
        ser.loads_typed(("pickle", b"ojw-checkpoint-hmac-sha256:00:00:x"))


def test_pickle_rejects_tampered_blob():
    ser = PickleSerializer(hmac_key=_KEY)
    _, blob = ser.dumps_typed({"a": 1})
    tampered = blob[:-1] + bytes([blob[-1] ^ 0x01])
    with pytest.raises(ValueError, match="HMAC verification failed"):
        ser.loads_typed(("pickle", tampered))


@pytest.mark.parametrize(
    "payload",
    [_PAYLOAD_OS_GLOBAL, _PAYLOAD_BUILTIN_EVAL, _PAYLOAD_BUILTIN_OPEN, _PAYLOAD_BUILTIN_GETATTR],
    ids=["os.system", "builtins.eval", "builtins.open", "builtins.getattr"],
)
def test_restricted_unpickler_rejects_dangerous_globals(payload):
    with pytest.raises(pickle.UnpicklingError):
        _RestrictedUnpickler(io.BytesIO(payload)).load()


def test_pickle_read_path_rejects_blocked_module():
    """HMAC 签名合法的 blob 内含 os.system GLOBAL，仍被受限反序列化层拒绝（纵深防御）。"""
    prefix = b"ojw-checkpoint-hmac-sha256:"
    digest = hmac_mod.new(_KEY, _PAYLOAD_OS_GLOBAL, hashlib.sha256).hexdigest().encode("ascii")
    evil_blob = prefix + digest + b":" + _PAYLOAD_OS_GLOBAL
    ser = PickleSerializer(hmac_key=_KEY)
    with pytest.raises(pickle.UnpicklingError):
        ser.loads_typed(("pickle", evil_blob))


def test_pickle_allows_safe_builtins_globals():
    """任务1回归：builtins 不再整体拉黑，合法 builtins 全局可经受限反序列化往返。"""
    ser = PickleSerializer(hmac_key=_KEY)
    obj = {
        "bytearray": bytearray(b"abc"),
        "range": range(3),
        "set": {1, 2},
        "frozenset": frozenset({5}),
    }
    restored = ser.loads_typed(ser.dumps_typed(obj))
    assert restored["bytearray"] == bytearray(b"abc")
    assert restored["range"] == range(3)
    assert restored["set"] == {1, 2}
    assert restored["frozenset"] == frozenset({5})
    # find_class 直接放行合法 builtins 全局。
    out = _RestrictedUnpickler(io.BytesIO(b"cbuiltins\nbytearray\n.")).load()
    assert out is bytearray


def test_plain_pickle_requires_hmac_key_and_migration_flag():
    plain_blob = pickle.dumps({"legacy": True})
    data = ("pickle", plain_blob)
    plain_key_ser = PickleSerializer(hmac_key=_KEY)

    # 无 HMAC key：一律 fail closed，明文开关也不放行。
    with pytest.raises(ValueError, match="without HMAC key"):
        PickleSerializer().loads_typed(data)

    # 有 key 但未开迁移开关：拒绝旧明文 blob。
    with pytest.raises(ValueError, match="legacy plain pickle"):
        plain_key_ser.loads_typed(data)


def test_plain_pickle_migration_flag_allows_legacy_read(monkeypatch):
    monkeypatch.setenv(LEGACY_PLAIN_PICKLE_ENV_VAR, "1")
    ser = PickleSerializer(hmac_key=_KEY)
    obj = {"legacy": [1, 2], "inner": PendingNode(node_name="n", status="done")}
    restored = ser.loads_typed(("pickle", pickle.dumps(obj)))
    assert restored == obj


def test_create_checkpoint_serializer_env_choices(monkeypatch):
    monkeypatch.setenv(HMAC_KEY_ENV_VAR, "env-secret")
    monkeypatch.setenv(SERIALIZER_ENV_VAR, "pickle")
    assert isinstance(create_checkpoint_serializer(), PickleSerializer)

    monkeypatch.setenv(SERIALIZER_ENV_VAR, "json")
    assert isinstance(create_checkpoint_serializer(), JsonSerializer)

    monkeypatch.delenv(SERIALIZER_ENV_VAR, raising=False)
    assert isinstance(create_checkpoint_serializer(), JsonSerializer)


def test_create_checkpoint_serializer_pickle_without_key_fails_closed(monkeypatch):
    monkeypatch.setenv(SERIALIZER_ENV_VAR, "pickle")
    with pytest.raises(ValueError, match=HMAC_KEY_ENV_VAR):
        create_checkpoint_serializer()
