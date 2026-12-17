# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.


import builtins
import importlib
import io
import json
import pickle
from abc import ABC, abstractmethod
from typing import Any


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
    """只反序列化状态数据用到的基础类型，拒绝任意类/函数构造。"""

    _ALLOWED = {
        "dict",
        "list",
        "tuple",
        "set",
        "frozenset",
        "str",
        "bytes",
        "bytearray",
        "int",
        "float",
        "bool",
        "complex",
        "slice",
    }

    def find_class(self, module: str, name: str):
        if module == "builtins" and name in self._ALLOWED:
            return getattr(builtins, name)
        # 状态数据只包含本仓库定义的数据模型；拒绝其它任意类/函数（含 builtins 危险项）。
        if module.startswith("openjiuwen."):
            return getattr(importlib.import_module(module), name)
        raise pickle.UnpicklingError(f"Forbidden pickle class: {module}.{name}")


class PickleSerializer(Serializer):
    def dumps_typed(self, obj: Any) -> tuple[str, bytes]:
        return "pickle", pickle.dumps(obj)

    def loads_typed(self, data: tuple[str, bytes]) -> Any:
        if data is None:
            return None
        if data[0] != "pickle":
            return None
        return _RestrictedUnpickler(io.BytesIO(data[1])).load()


def create_serializer(type_name: str) -> Serializer:
    if type_name == "json":
        raise ValueError("json is not yet supported")
    elif type_name == "pickle":
        return PickleSerializer()
    else:
        raise ValueError(f"Unknown serializer type: {type_name}")
