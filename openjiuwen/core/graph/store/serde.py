# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.


import builtins
import importlib
import io
import json
import pickle
from abc import ABC, abstractmethod
from enum import Enum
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
        return "json", json.dumps(obj, ensure_ascii=False).encode("utf-8")

    def loads_typed(self, data: tuple[str, bytes]) -> Any:
        if data is None:
            return None
        if data[0] != "json":
            return None
        raw = data[1]
        text = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else raw
        return json.loads(text)


# 状态数据允许反序列化的 builtins 基础类型与常见异常类型。
_ALLOWED_BUILTIN_NAMES = frozenset(
    {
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
        "range",
        "Exception",
        "BaseException",
        "RuntimeError",
        "ValueError",
        "TypeError",
        "KeyError",
        "IndexError",
        "AttributeError",
        "OSError",
        "TimeoutError",
        "StopIteration",
    }
)


class RestrictedUnpicklingError(pickle.UnpicklingError):
    """受限反序列化拒绝未授权全局名，或白名单条目无法解析时抛出。"""


# 显式白名单：只允许精确的 (module, name) 数据模型/安全值类型，禁止按模块前缀放行。
# 不能只判断 openjiuwen.* 前缀：pickle 的 GLOBAL/REDUCE 可以调用任意模块级函数。
_ALLOWED_GLOBALS = frozenset(
    {
        # 标准库安全值类型（只构造数据，不执行任意代码）
        ("collections", "OrderedDict"),
        ("collections", "defaultdict"),
        ("collections", "deque"),
        ("collections", "Counter"),
        ("datetime", "datetime"),
        ("datetime", "date"),
        ("datetime", "time"),
        ("datetime", "timedelta"),
        ("datetime", "timezone"),
        ("decimal", "Decimal"),
        ("uuid", "UUID"),
        ("pathlib", "PurePosixPath"),
        ("pathlib", "PureWindowsPath"),
        ("pathlib", "PosixPath"),
        ("pathlib", "WindowsPath"),
        ("asyncio", "TimeoutError"),
        ("asyncio", "CancelledError"),
        # 本仓库持久化的数据模型
        ("openjiuwen.core.graph.store.base", "GraphState"),
        ("openjiuwen.core.graph.store.base", "PendingNode"),
        ("openjiuwen.core.graph.pregel.base", "Interrupt"),
        ("openjiuwen.core.graph.pregel.base", "GraphInterrupt"),
        ("openjiuwen.core.graph.pregel.base", "Message"),
        ("openjiuwen.core.graph.pregel.base", "TriggerMessage"),
        ("openjiuwen.core.graph.pregel.base", "BarrierMessage"),
        ("openjiuwen.core.session.checkpointer.step_delta", "StepRecord"),
        ("openjiuwen.core.session.checkpointer.step_delta", "RangeDelta"),
        ("openjiuwen.core.session.vcs.models", "MessageDelta"),
        ("openjiuwen.core.session.vcs.models", "StateDelta"),
        ("openjiuwen.core.session.vcs.models", "LogEntry"),
        ("openjiuwen.core.session.vcs.models", "Commit"),
        ("openjiuwen.core.session.vcs.models", "Snapshot"),
        ("openjiuwen.core.session.vcs.models", "Head"),
        ("openjiuwen.core.session.vcs.models", "ForkResult"),
        # 会话/图状态中可能保存的 LLM 数据模型
        ("openjiuwen.core.foundation.llm.schema.message", "UsageMetadata"),
        ("openjiuwen.core.foundation.llm.schema.message", "BaseMessage"),
        ("openjiuwen.core.foundation.llm.schema.message", "AssistantMessage"),
        ("openjiuwen.core.foundation.llm.schema.message", "UserMessage"),
        ("openjiuwen.core.foundation.llm.schema.message", "SystemMessage"),
        ("openjiuwen.core.foundation.llm.schema.message", "ToolMessage"),
        ("openjiuwen.core.foundation.llm.schema.tool_call", "ToolCall"),
        ("openjiuwen.core.foundation.llm.schema.generation_response", "GenerationResponse"),
        ("openjiuwen.core.foundation.llm.schema.generation_response", "ImageGenerationResponse"),
        ("openjiuwen.core.foundation.llm.schema.generation_response", "AudioGenerationResponse"),
        ("openjiuwen.core.foundation.llm.schema.generation_response", "VideoGenerationResponse"),
        ("openjiuwen.core.foundation.llm.schema.message_chunk", "BaseMessageChunk"),
        ("openjiuwen.core.foundation.llm.schema.message_chunk", "AssistantMessageChunk"),
        ("openjiuwen.core.foundation.llm.schema.message_chunk", "ToolMessageChunk"),
        # 中断恢复状态：这些类会随 checkpoint 落入 pickle blob，缺一个就会让
        # 恢复流程抛 Forbidden pickle global，被上层静默吞掉并丢状态。
        # 必须是精确 (module, name)，不能退回 openjiuwen.* 前缀放行。
        ("openjiuwen.core.single_agent.interrupt.state", "ToolInterruptionState"),
        ("openjiuwen.core.workflow.components.llm.questioner_comp", "ExecutionStatus"),
        ("openjiuwen.core.controller.schema.task", "TaskStatus"),
        ("openjiuwen.core.single_agent.agents.react_agent", "InterruptionState"),
        ("openjiuwen.core.common.constants.enums", "TaskType"),
        ("openjiuwen.core.controller.schema.event", "EventType"),
        ("openjiuwen.core.context_engine.schema.messages", "OffloadUserMessage"),
        ("openjiuwen.core.context_engine.schema.messages", "OffloadAssistantMessage"),
        ("openjiuwen.core.context_engine.schema.messages", "OffloadSystemMessage"),
        ("openjiuwen.core.context_engine.schema.messages", "OffloadToolMessage"),
        # pre_agent_execute 把 callers 传入的 InteractiveInput 写进 session state，
        # HITL 中断时随 checkpoint 落盘，恢复时同样需要反序列化。
        ("openjiuwen.core.session.interaction.interactive_input", "InteractiveInput"),
        # 中断状态内嵌的模型/枚举：ToolInterruptionState 持有 ToolInterruptEntry，
        # 后者再持有 InterruptAnswer 与 InterruptRequest（含子类）；
        # InterruptionState 持有 WorkflowInterruptEntry 与 WorkflowOutput；
        # llm_controller 的 session state 里 remaining_tasks 以 model_dump 落盘，
        # 仍保留 legacy 枚举对象。缺任意一项都会让恢复在下一层抛 Forbidden。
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
    }
)


def _restricted_enum_getattr(obj: Any, name: str) -> Any:
    """Python 3.11+ 用 getattr(EnumCls, 'MEMBER') 序列化枚举成员，这里只放行枚举成员解析。"""
    if not (isinstance(obj, type) and issubclass(obj, Enum)):
        raise RestrictedUnpicklingError(f"Forbidden pickle getattr target: {type(obj).__name__}.{name}")
    if not isinstance(name, str) or name.startswith("_"):
        raise RestrictedUnpicklingError(f"Forbidden pickle enum member: {name!r}")
    try:
        member = getattr(obj, name)
    except AttributeError as exc:
        raise RestrictedUnpicklingError(
            f"Failed to resolve allowed pickle enum member: {obj.__module__}.{obj.__qualname__}.{name}"
        ) from exc
    if not isinstance(member, obj):
        raise RestrictedUnpicklingError(f"Forbidden pickle enum member: {obj.__module__}.{obj.__qualname__}.{name}")
    return member


class _RestrictedUnpickler(pickle.Unpickler):
    """只反序列化显式白名单内的基础类型、标准库值类型和仓库数据模型。"""

    @staticmethod
    def _resolve_type(module: str, name: str):
        try:
            if module == "builtins":
                obj = getattr(builtins, name)
            else:
                obj = getattr(importlib.import_module(module), name)
        except Exception as exc:
            raise RestrictedUnpicklingError(f"Failed to resolve allowed pickle global {module}.{name}: {exc}") from exc
        if not isinstance(obj, type):
            raise RestrictedUnpicklingError(f"Allowed pickle global is not a type: {module}.{name}")
        return obj

    def find_class(self, module: str, name: str):
        if module == "builtins":
            if name == "getattr":
                # 不返回内建 getattr，只返回仅支持枚举成员解析的安全实现。
                return _restricted_enum_getattr
            if name not in _ALLOWED_BUILTIN_NAMES:
                raise RestrictedUnpicklingError(f"Forbidden pickle global: {module}.{name}")
            return self._resolve_type(module, name)
        if (module, name) in _ALLOWED_GLOBALS:
            return self._resolve_type(module, name)
        raise RestrictedUnpicklingError(f"Forbidden pickle global: {module}.{name}")

    def load(self):
        result = super().load()
        if result is _restricted_enum_getattr:
            raise RestrictedUnpicklingError("Forbidden pickle global: builtins.getattr")
        return result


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
        return JsonSerializer()
    elif type_name == "pickle":
        return PickleSerializer()
    else:
        raise ValueError(f"Unknown serializer type: {type_name}")
