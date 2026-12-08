# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.


import base64
import dataclasses
import datetime
import decimal
import enum
import hashlib
import hmac
import importlib
import inspect
import io
import json
import os
import pickle
import uuid
from abc import ABC, abstractmethod
from typing import Any

from pydantic import BaseModel

# checkpoint 序列化器配置（CWE-502 加固）：
# - ``OPENJIWEN_CHECKPOINT_SERIALIZER``：``json``（默认）/ ``pickle``，所有
#   checkpoint 存储后端经 :func:`create_checkpoint_serializer` 统一读取。
# - ``OPENJIWEN_CHECKPOINT_HMAC_KEY``：pickle blob 的 HMAC 密钥来源。配置后
#   写入的 blob 带签名前缀，读取时恒时校验失败即 fail closed；未配置时
#   pickle blob 读写一律抛错，不再静默反序列化。
# - ``OPENJIWEN_CHECKPOINT_ALLOW_PLAIN_PICKLE``：旧版写入的无 HMAC 前缀明文
#   pickle blob 的临时迁移开关（须同时配置 HMAC key）。
#
# 迁移说明：已存在的 pickle 存储（如旧 ``./checkpointer.db``）需设置
# ``OPENJIWEN_CHECKPOINT_SERIALIZER=pickle`` 并配置 HMAC key 才能读取；
# 其中的旧版明文 pickle blob 还需临时设置
# ``OPENJIWEN_CHECKPOINT_ALLOW_PLAIN_PICKLE=1``（读取经受限反序列化），
# 迁移完成后建议取消该开关并重写数据。
HMAC_KEY_ENV_VAR = "OPENJIWEN_CHECKPOINT_HMAC_KEY"
SERIALIZER_ENV_VAR = "OPENJIWEN_CHECKPOINT_SERIALIZER"
DEFAULT_SERIALIZER_NAME = "json"
LEGACY_PLAIN_PICKLE_ENV_VAR = "OPENJIWEN_CHECKPOINT_ALLOW_PLAIN_PICKLE"

# 旧 pickle 存储迁移指引（读路径异常信息中引用）。
_LEGACY_MIGRATION_NOTE = (
    "To read existing pickle checkpoints (e.g. a legacy ./checkpointer.db), set "
    f"{SERIALIZER_ENV_VAR}=pickle and configure {HMAC_KEY_ENV_VAR}; plain "
    "(pre-HMAC) pickle blobs additionally require temporarily setting "
    f"{LEGACY_PLAIN_PICKLE_ENV_VAR}=1"
)

# HMAC 保护的 blob 格式：b"<prefix><hex-digest>:<pickle-payload>"
_HMAC_BLOB_PREFIX = b"ojw-checkpoint-hmac-sha256:"

# 受限反序列化黑名单：拒绝 checkpoint blob 中的危险全局 reducer。
# 除 os.system / subprocess / eval 等典型 RCE gadget 外，还封堵已知的
# 黑名单绕过链（operator.methodcaller + find_class('sys','modules') 取得
# 真实 os 模块、types.FunctionType 动态构造函数等）。HMAC 校验是主防线，
# 本黑名单作为持钥读取与旧数据迁移路径上的纵深防御。
# 注意：builtins 不做整体拉黑——旧 pickle blob 中的纯数据结构（set/
# frozenset/bytearray/range 等）引用合法 builtins 全局，整体拉黑会误杀
# 迁移读取；改为在 :meth:`_RestrictedUnpickler.find_class` 中对 builtins
# 按名拦截危险内建（见 ``_BLOCKED_BUILTINS``，eval/exec/open/getattr 等）。
_BLOCKED_MODULES = frozenset({
    "os",
    "posix",
    "nt",
    "sys",
    "platform",
    "types",
    "operator",
    "signal",
    "tempfile",
    "glob",
    "subprocess",
    "socket",
    "ctypes",
    "multiprocessing",
    "shutil",
    "importlib",
    "runpy",
    "marshal",
    "pickle",
    "_pickle",
    "code",
    "codeop",
    "pty",
    "commands",
    "popen2",
    "webbrowser",
    "antigravity",
})
_BLOCKED_BUILTINS = frozenset({
    "eval",
    "exec",
    "compile",
    "__import__",
    "open",
    "breakpoint",
    "input",
    "globals",
    "locals",
    "vars",
    "getattr",
    "setattr",
    "delattr",
})


class Serializer(ABC):
    @property
    @abstractmethod
    def dump_type(self) -> str:
        """写入 blob 时使用的 dump_type 标识（如 ``json`` / ``pickle``）。"""

    @abstractmethod
    def dumps_typed(self, obj: Any) -> tuple[str, bytes]:
        pass

    @abstractmethod
    def loads_typed(self, data: tuple[str, bytes]) -> Any:
        pass


# ---------------------------------------------------------------------------
# JsonSerializer：带类型标签的 JSON 编解码
# ---------------------------------------------------------------------------

# 标签对象使用的保留键；与用户数据普通键冲突的概率可忽略，且用户数据若
# 恰好构造出该键组合，load 时会因标签格式非法而 fail closed。
_JSON_TAG_KEY = "__ojw_typed__"
_JSON_DATA_KEY = "__ojw_data__"

# JSON blob 无 HMAC 保护，不能信任其内容做任意 import/实例化：仅重建
# openjiuwen.* 模块下定义的类型（dataclass / pydantic 模型 / 普通对象 /
# 枚举），其余标签一律拒绝（fail closed）。
_RECONSTRUCT_MODULE_PREFIXES = ("openjiuwen.",)

_JSON_UNSUPPORTED_MSG = (
    "cannot be checkpointed with the JSON serializer: only JSON primitives, "
    "str-keyed dicts, and openjiuwen.* types (dataclass / pydantic / plain "
    "object / enum) round-trip safely; configure "
    f"{SERIALIZER_ENV_VAR}=pickle (requires {HMAC_KEY_ENV_VAR}) for "
    "arbitrary Python objects"
)

# 标签 kind -> 重建函数（payload 已由 object_hook 自底向上解码）
_JSON_SIMPLE_KINDS = {
    "bytes": base64.b64decode,
    "datetime": datetime.datetime.fromisoformat,
    "date": datetime.date.fromisoformat,
    "time": datetime.time.fromisoformat,
    "set": set,
    "frozenset": frozenset,
    "tuple": tuple,
    "dict": dict,
    "uuid": uuid.UUID,
    "decimal": decimal.Decimal,
}


def _is_reconstructable_module(module: Any) -> bool:
    return isinstance(module, str) and module.startswith(_RECONSTRUCT_MODULE_PREFIXES)


def _import_class(module: str, name: str) -> type:
    try:
        target: Any = importlib.import_module(module)
        for part in name.split("."):
            target = getattr(target, part)
    except (ImportError, AttributeError) as exc:
        raise ValueError(f"cannot reconstruct typed-json object {module}.{name}") from exc
    if not isinstance(target, type):
        raise ValueError(f"typed-json reconstruction target is not a class: {module}.{name}")
    return target


def _ensure_init_accepts(cls: type, data: dict) -> None:
    """保证 ``cls(**data)`` 在 load 时可用，避免写出无法读回的数据。"""
    try:
        params = inspect.signature(cls.__init__).parameters
    except (TypeError, ValueError) as exc:
        raise TypeError(f"type {cls.__module__}.{cls.__qualname__} {_JSON_UNSUPPORTED_MSG}") from exc
    accepted: set[str] | None = set()
    required: set[str] = set()
    for name, param in params.items():
        if name == "self":
            continue
        if param.kind == inspect.Parameter.VAR_KEYWORD:
            accepted = None
            break
        if param.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY):
            if accepted is not None:
                accepted.add(name)
            if param.default is inspect.Parameter.empty:
                required.add(name)
    if accepted is not None and ((set(data) - accepted) or (required - set(data))):
        raise TypeError(f"type {cls.__module__}.{cls.__qualname__} {_JSON_UNSUPPORTED_MSG}")


def _json_prepare(obj: Any) -> Any:
    """递归把 checkpoint 状态结构转换为带类型标签的 JSON 安全结构。"""
    if obj is None or isinstance(obj, (str, int, float, bool)):
        return obj
    cls = type(obj)
    if isinstance(obj, BaseModel):
        if not _is_reconstructable_module(cls.__module__):
            raise TypeError(f"{cls.__module__}.{cls.__qualname__} {_JSON_UNSUPPORTED_MSG}")
        # 不用 model_dump(mode="json")：它会把嵌套的 openjiuwen 对象拍平成
        # 普通 dict，恢复时按字段声明类型重建，嵌套子类实例与子类独有字段
        # 全部丢失（如 ClientToolRequest 退化为 InterruptRequest，ToolCall
        # 等 Any 字段下的对象退化为 dict）。逐字段递归打标签保真；load 端
        # model_validate 对模型实例默认不重校验（revalidate_instances 默认
        # "never"），嵌套子类实例原样通过校验。
        data = {k: _json_prepare(v) for k, v in obj.__dict__.items()}
        for k, v in (getattr(obj, "__pydantic_extra__", None) or {}).items():
            if k not in data:
                data[k] = _json_prepare(v)
        return {
            _JSON_TAG_KEY: {"kind": "pydantic", "module": cls.__module__, "name": cls.__qualname__},
            _JSON_DATA_KEY: data,
        }
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        if not _is_reconstructable_module(cls.__module__):
            raise TypeError(f"{cls.__module__}.{cls.__qualname__} {_JSON_UNSUPPORTED_MSG}")
        # 不用 dataclasses.asdict：它会把嵌套 dataclass 展平成普通 dict，
        # 丢失类型导致 load 回来后字段类型改变；逐字段递归打标签保真。
        fields = {f.name: getattr(obj, f.name) for f in dataclasses.fields(obj) if f.init}
        return {
            _JSON_TAG_KEY: {"kind": "dataclass", "module": cls.__module__, "name": cls.__qualname__},
            _JSON_DATA_KEY: _json_prepare(fields),
        }
    if isinstance(obj, enum.Enum):
        if not _is_reconstructable_module(cls.__module__):
            raise TypeError(f"{cls.__module__}.{cls.__qualname__} {_JSON_UNSUPPORTED_MSG}")
        return {
            _JSON_TAG_KEY: {"kind": "enum", "module": cls.__module__, "name": cls.__qualname__},
            _JSON_DATA_KEY: _json_prepare(obj.value),
        }
    if isinstance(obj, bytes):
        return {_JSON_TAG_KEY: {"kind": "bytes"}, _JSON_DATA_KEY: base64.b64encode(obj).decode("ascii")}
    if isinstance(obj, (datetime.datetime, datetime.date, datetime.time)):
        return {_JSON_TAG_KEY: {"kind": cls.__name__}, _JSON_DATA_KEY: obj.isoformat()}
    if isinstance(obj, uuid.UUID):
        return {_JSON_TAG_KEY: {"kind": "uuid"}, _JSON_DATA_KEY: str(obj)}
    if isinstance(obj, decimal.Decimal):
        return {_JSON_TAG_KEY: {"kind": "decimal"}, _JSON_DATA_KEY: str(obj)}
    if isinstance(obj, dict):
        if all(isinstance(k, str) for k in obj):
            return {k: _json_prepare(v) for k, v in obj.items()}
        # 非 str 键的 dict：JSON 会把键强转字符串，必须打标签保真往返。
        return {
            _JSON_TAG_KEY: {"kind": "dict"},
            _JSON_DATA_KEY: [[_json_prepare(k), _json_prepare(v)] for k, v in obj.items()],
        }
    if isinstance(obj, tuple):
        return {_JSON_TAG_KEY: {"kind": "tuple"}, _JSON_DATA_KEY: [_json_prepare(x) for x in obj]}
    if isinstance(obj, (set, frozenset)):
        return {_JSON_TAG_KEY: {"kind": cls.__name__}, _JSON_DATA_KEY: [_json_prepare(x) for x in obj]}
    if isinstance(obj, list):
        return [_json_prepare(x) for x in obj]
    if hasattr(obj, "__dict__") and _is_reconstructable_module(cls.__module__):
        data = dict(vars(obj))
        _ensure_init_accepts(cls, data)
        return {
            _JSON_TAG_KEY: {"kind": "object", "module": cls.__module__, "name": cls.__qualname__},
            _JSON_DATA_KEY: _json_prepare(data),
        }
    raise TypeError(f"{cls.__module__}.{cls.__qualname__} {_JSON_UNSUPPORTED_MSG}")


def _json_decode_tagged(spec: Any, payload: Any) -> Any:
    if not isinstance(spec, dict) or not isinstance(spec.get("kind"), str):
        raise ValueError("corrupted typed-json tag")
    kind = spec["kind"]
    simple = _JSON_SIMPLE_KINDS.get(kind)
    if simple is not None:
        return simple(payload)
    module = spec.get("module")
    name = spec.get("name")
    if not _is_reconstructable_module(module) or not isinstance(name, str):
        raise ValueError(f"blocked typed-json reconstruction: {module}.{name}")
    cls = _import_class(module, name)
    if kind == "pydantic":
        if issubclass(cls, BaseModel):
            return cls.model_validate(payload)
        raise ValueError(f"typed-json tag mismatch: {module}.{name} is not a pydantic model")
    if kind == "dataclass":
        if dataclasses.is_dataclass(cls):
            return cls(**payload)
        raise ValueError(f"typed-json tag mismatch: {module}.{name} is not a dataclass")
    if kind == "enum":
        if issubclass(cls, enum.Enum):
            return cls(payload)
        raise ValueError(f"typed-json tag mismatch: {module}.{name} is not an enum")
    if kind == "object":
        return cls(**payload)
    raise ValueError(f"unsupported typed-json kind: {kind}")


def _json_object_hook(d: dict) -> Any:
    if len(d) == 2 and _JSON_TAG_KEY in d and _JSON_DATA_KEY in d:
        return _json_decode_tagged(d[_JSON_TAG_KEY], d[_JSON_DATA_KEY])
    return d


class JsonSerializer(Serializer):
    """JSON 序列化器：带类型标签的 JSON 编解码（默认 checkpoint 序列化器）。

    JSON 基础类型之外的 checkpoint 状态结构（dataclass / pydantic 模型 /
    bytes / datetime / set / tuple / 非 str 键 dict / ``openjiuwen.*`` 普通
    对象 / 枚举）以标签对象编码，load 时按白名单重建：

    - 仅重建 ``openjiuwen.*`` 模块下的类型，阻止从存储数据 import 任意模块
      （JSON blob 无 HMAC 保护，必须防注入）；
    - 标签格式非法、模块不在白名单或类型不匹配时抛错（fail closed）；
    - dumps 遇到无法安全往返的对象（如 ``openjiuwen.*`` 以外的自定义类）
      时抛 TypeError 并提示改用 pickle 序列化器，不静默丢真。
    """

    @property
    def dump_type(self) -> str:
        return "json"

    def dumps_typed(self, obj: Any) -> tuple[str, bytes]:
        return "json", json.dumps(_json_prepare(obj), ensure_ascii=False).encode("utf-8")

    def loads_typed(self, data: tuple[str, bytes]) -> Any:
        if data is None:
            return None
        if data[0] != "json":
            raise ValueError(
                f"unsupported checkpoint dump_type {data[0]!r} for the JSON serializer; "
                "the blob was written by another serializer — to read legacy pickle "
                f"checkpoints set {SERIALIZER_ENV_VAR}=pickle and configure {HMAC_KEY_ENV_VAR}"
            )
        return json.loads(data[1].decode("utf-8"), object_hook=_json_object_hook)


class _RestrictedUnpickler(pickle.Unpickler):
    """拒绝危险模块/内建函数 reducer 的受限 Unpickler。"""

    def find_class(self, module: str, name: str):
        if module in _BLOCKED_MODULES:
            raise pickle.UnpicklingError(f"blocked pickle global: {module}.{name}")
        if module == "builtins" and name in _BLOCKED_BUILTINS:
            raise pickle.UnpicklingError(f"blocked pickle builtin: {name}")
        return super().find_class(module, name)


def _env_hmac_key() -> bytes:
    raw = os.environ.get(HMAC_KEY_ENV_VAR, "").strip()
    return raw.encode("utf-8") if raw else b""


def _env_flag_enabled(env_var: str) -> bool:
    return os.environ.get(env_var, "").strip().lower() in ("1", "true", "yes", "on")


class PickleSerializer(Serializer):
    """pickle 序列化器：HMAC 强制（fail closed）+ 受限反序列化。

    - 必须配置 HMAC 密钥（构造参数或环境变量 ``OPENJIWEN_CHECKPOINT_HMAC_KEY``）
      才能读写：写入 blob 带 HMAC 前缀，读取时恒时校验，失败即抛异常拒绝
      恢复；未配置密钥时读写均抛错，不再静默反序列化 pickle blob（CWE-502）。
    - 读取仍经 ``_RestrictedUnpickler`` 拒绝 os.system/subprocess/eval 等
      危险 reducer（纵深防御）。
    - 旧版写入的无 HMAC 前缀明文 pickle blob 默认拒绝；迁移期间可设置
      ``OPENJIWEN_CHECKPOINT_ALLOW_PLAIN_PICKLE=1`` 临时允许（仍经受限
      反序列化），迁移完成后建议取消该开关并重写数据。
    """

    def __init__(self, hmac_key: bytes | None = None) -> None:
        self._hmac_key = hmac_key

    @property
    def dump_type(self) -> str:
        return "pickle"

    def _resolve_key(self) -> bytes:
        if self._hmac_key is not None:
            return self._hmac_key
        return _env_hmac_key()

    def dumps_typed(self, obj: Any) -> tuple[str, bytes]:
        key = self._resolve_key()
        if not key:
            raise ValueError(
                "refusing to write plain pickle checkpoint blob without HMAC key "
                f"(fail closed): set {HMAC_KEY_ENV_VAR}, or use the json serializer "
                f"({SERIALIZER_ENV_VAR}={DEFAULT_SERIALIZER_NAME})"
            )
        payload = pickle.dumps(obj)
        digest = hmac.new(key, payload, hashlib.sha256).hexdigest().encode("utf-8")
        return "pickle", _HMAC_BLOB_PREFIX + digest + b":" + payload

    def loads_typed(self, data: tuple[str, bytes]) -> Any:
        if data is None:
            return None
        if data[0] != "pickle":
            raise ValueError(
                f"unsupported checkpoint dump_type {data[0]!r} for the pickle serializer; "
                f"configure {SERIALIZER_ENV_VAR}=json to read JSON checkpoints"
            )
        blob = data[1]
        key = self._resolve_key()
        if not key:
            raise ValueError(
                "refusing to unpickle checkpoint blob without HMAC key (CWE-502 fail "
                f"closed): set {HMAC_KEY_ENV_VAR} to a strong secret, or use the json "
                f"serializer ({SERIALIZER_ENV_VAR}={DEFAULT_SERIALIZER_NAME})"
            )
        if blob.startswith(_HMAC_BLOB_PREFIX):
            body = blob[len(_HMAC_BLOB_PREFIX):]
            digest, sep, payload = body.partition(b":")
            expected = hmac.new(key, payload, hashlib.sha256).hexdigest().encode("utf-8")
            if not sep or not hmac.compare_digest(digest, expected):
                raise ValueError("checkpoint blob HMAC verification failed")
            blob = payload
        elif not _env_flag_enabled(LEGACY_PLAIN_PICKLE_ENV_VAR):
            raise ValueError(
                "checkpoint blob is not HMAC-protected (legacy plain pickle); refusing "
                f"to unpickle. {_LEGACY_MIGRATION_NOTE}"
            )
        return _RestrictedUnpickler(io.BytesIO(blob)).load()


def create_serializer(type_name: str) -> Serializer:
    if type_name == "json":
        return JsonSerializer()
    elif type_name == "pickle":
        return PickleSerializer()
    else:
        raise ValueError(f"Unknown serializer type: {type_name}")


def create_checkpoint_serializer() -> Serializer:
    """所有 checkpoint 存储后端共用的统一序列化器入口。

    经环境变量 ``OPENJIWEN_CHECKPOINT_SERIALIZER`` 选择（取值 ``json`` /
    ``pickle``，默认 ``json``）：

    - 默认 json：checkpoint 状态结构经 :class:`JsonSerializer` 带类型标签
      JSON 编解码往返；无法安全往返的对象在保存时报错。
    - 显式选 pickle 时必须配置 ``OPENJIWEN_CHECKPOINT_HMAC_KEY``，否则抛错
      （fail closed，与 :class:`PickleSerializer` 的读写校验一致）。
    - 迁移说明：已存在的 pickle 存储（如旧 ``./checkpointer.db``）需设置
      ``OPENJIWEN_CHECKPOINT_SERIALIZER=pickle`` 并配置 HMAC key 才能读取；
      其中的旧版明文 pickle blob 还需临时设置
      ``OPENJIWEN_CHECKPOINT_ALLOW_PLAIN_PICKLE=1``（经受限反序列化），
      迁移完成后建议取消该开关并重写数据。
    """
    name = (os.environ.get(SERIALIZER_ENV_VAR, "") or "").strip().lower() or DEFAULT_SERIALIZER_NAME
    if name == "json":
        return JsonSerializer()
    if name == "pickle":
        key = _env_hmac_key()
        if not key:
            raise ValueError(
                f"{SERIALIZER_ENV_VAR}=pickle requires {HMAC_KEY_ENV_VAR} to be configured "
                "(pickle checkpoint blobs are fail-closed without HMAC verification); "
                f"use {SERIALIZER_ENV_VAR}=json instead"
            )
        return PickleSerializer(hmac_key=key)
    raise ValueError(f"Unknown {SERIALIZER_ENV_VAR} value {name!r}: expected 'json' or 'pickle'")
