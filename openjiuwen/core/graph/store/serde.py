# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.


import hashlib
import hmac
import io
import json
import os
import pickle
from abc import ABC, abstractmethod
from typing import Any

# pickle blob HMAC 密钥来源：环境变量（CWE-502 加固）。
# 配置后写入的 blob 带签名前缀，读取时校验失败即 fail closed；
# 未配置时读取走受限反序列化（拒绝危险 reducer），写入保持原始 pickle 兼容存量数据。
HMAC_KEY_ENV_VAR = "OPENJIUWEN_CHECKPOINT_HMAC_KEY"

# HMAC 保护的 blob 格式：b"<prefix><hex-digest>:<pickle-payload>"
_HMAC_BLOB_PREFIX = b"ojw-checkpoint-hmac-sha256:"

# 受限反序列化黑名单：拒绝 checkpoint blob 中的危险全局 reducer
# （os.system / subprocess / eval 等典型 RCE gadget）。HMAC 校验是主防线，
# 此白名单校验作为未配置密钥时的受限兜底。
_BLOCKED_MODULES = frozenset({
    "os",
    "posix",
    "nt",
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
    @abstractmethod
    def dumps_typed(self, obj: Any) -> tuple[str, bytes]:
        pass

    @abstractmethod
    def loads_typed(self, data: tuple[str, bytes]) -> Any:
        pass


class JsonSerializer(Serializer):
    def dumps_typed(self, obj: Any) -> tuple[str, bytes]:
        return "json", json.dumps(obj, ensure_ascii=False).encode()

    def loads_typed(self, data: tuple[str, bytes]) -> Any:
        if data is None:
            return None
        if data[0] != "json":
            return None
        return json.loads(data[1].decode())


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


class PickleSerializer(Serializer):
    """pickle 序列化器：HMAC 完整性校验（可选）+ 受限反序列化。

    - 配置 HMAC 密钥（构造参数或环境变量 ``OPENJIUWEN_CHECKPOINT_HMAC_KEY``）后，
      写入 blob 带 HMAC 前缀，读取时校验失败即抛异常拒绝恢复（fail closed）；
      未带 HMAC 前缀的存量 blob 也被拒绝。
    - 未配置密钥时，写入保持原始 pickle 格式（兼容存量数据），读取经
      ``_RestrictedUnpickler`` 拒绝 os.system/subprocess/eval 等危险 reducer；
      带 HMAC 前缀但无密钥可验的 blob 同样 fail closed。
    """

    def __init__(self, hmac_key: bytes | None = None) -> None:
        self._hmac_key = hmac_key

    def _resolve_key(self) -> bytes:
        if self._hmac_key is not None:
            return self._hmac_key
        return _env_hmac_key()

    def dumps_typed(self, obj: Any) -> tuple[str, bytes]:
        payload = pickle.dumps(obj)
        key = self._resolve_key()
        if key:
            digest = hmac.new(key, payload, hashlib.sha256).hexdigest().encode("utf-8")
            return "pickle", _HMAC_BLOB_PREFIX + digest + b":" + payload
        return "pickle", payload

    def loads_typed(self, data: tuple[str, bytes]) -> Any:
        if data is None:
            return None
        if data[0] != "pickle":
            return None
        blob = data[1]
        key = self._resolve_key()
        if key:
            if not blob.startswith(_HMAC_BLOB_PREFIX):
                raise ValueError(
                    "checkpoint blob is not HMAC-protected; refusing to unpickle "
                    f"(unset {HMAC_KEY_ENV_VAR} to allow legacy plain-pickle blobs)"
                )
            body = blob[len(_HMAC_BLOB_PREFIX):]
            digest, sep, payload = body.partition(b":")
            expected = hmac.new(key, payload, hashlib.sha256).hexdigest().encode("utf-8")
            if not sep or not hmac.compare_digest(digest, expected):
                raise ValueError("checkpoint blob HMAC verification failed")
            blob = payload
        elif blob.startswith(_HMAC_BLOB_PREFIX):
            raise ValueError(
                "checkpoint blob is HMAC-protected but no key is configured; "
                f"set {HMAC_KEY_ENV_VAR} to verify it"
            )
        return _RestrictedUnpickler(io.BytesIO(blob)).load()


def create_serializer(type_name: str) -> Serializer:
    if type_name == "json":
        return JsonSerializer()
    elif type_name == "pickle":
        return PickleSerializer()
    else:
        raise ValueError(f"Unknown serializer type: {type_name}")
