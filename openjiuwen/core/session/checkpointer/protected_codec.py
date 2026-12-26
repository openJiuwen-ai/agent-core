# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""DPAPI protection and fail-closed typed JSON for SQLite checkpoints.

This module deliberately has no pickle fallback. Classes reconstructed from
JSON are fixed below and imported by code, never selected by input data.
"""

import base64
import asyncio
import json
import math
from collections import defaultdict
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any, Callable
from uuid import UUID

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import ExecutionError
from openjiuwen.core.common.security.windows_dpapi import protect_data, unprotect_data
from openjiuwen.core.foundation.llm.schema.message import (
    AssistantMessage,
    BaseMessage,
    SystemMessage,
    ToolMessage,
    UsageMetadata,
    UserMessage,
)
from openjiuwen.core.foundation.llm.schema.message_chunk import (
    AssistantMessageChunk,
    ToolMessageChunk,
)
from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall
from openjiuwen.core.graph.pregel.base import (
    BarrierMessage,
    GraphInterrupt,
    Interrupt,
    Message,
    TriggerMessage,
)
from openjiuwen.core.graph.store.base import GraphState, PendingNode
from openjiuwen.core.session.interaction.interaction import InteractionOutput
from openjiuwen.core.session.stream.base import OutputSchema


PROTECTED_DUMP_TYPE = "dpapi-json-v1"
_ENVELOPE_FORMAT = "openjiuwen.checkpoint.dpapi"
_ENVELOPE_VERSION = 1
_DPAPI_CONTEXT = "openjiuwen.checkpoint.v1"
_CONTEXT_KEYS = {"session_id", "namespace", "entity_id", "record"}
_DATA_TYPES = {"agent", "agent_team", "workflow_state", "workflow_updates", "graph"}


class CheckpointProtectionError(RuntimeError):
    """Raised when protected checkpoint encoding or validation fails."""


class _CheckpointFailure(RuntimeError):
    """Fixed, replayable representation of an otherwise unsupported exception."""

    def __init__(self, source_type: str):
        self.source_type = source_type
        super().__init__(f"Unrecoverable checkpoint failure: {source_type}")


_STATUS_CODES = dict(StatusCode.__members__)


def _json_bytes(value: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _json_loads(data: bytes) -> Any:
    return json.loads(
        data.decode("utf-8"),
        object_pairs_hook=_reject_duplicate_keys,
        parse_constant=lambda _: (_ for _ in ()).throw(ValueError("non-finite JSON number")),
    )


def _expect_object(value: Any, keys: set[str]) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != keys:
        raise CheckpointProtectionError("Invalid protected checkpoint JSON structure")
    return value


def _expect_typed(value: Any, expected_type: str) -> Any:
    tagged = _expect_object(value, {"t", "v"})
    if tagged["t"] != expected_type:
        raise CheckpointProtectionError("Unexpected protected checkpoint value type")
    return tagged["v"]


_MODEL_TYPES = {
    "base_message": BaseMessage,
    "assistant_message": AssistantMessage,
    "user_message": UserMessage,
    "system_message": SystemMessage,
    "tool_message": ToolMessage,
    "assistant_message_chunk": AssistantMessageChunk,
    "tool_message_chunk": ToolMessageChunk,
    "usage_metadata": UsageMetadata,
    "tool_call": ToolCall,
    "output_schema": OutputSchema,
    "interaction_output": InteractionOutput,
}
_MODEL_TAGS = {model_type: tag for tag, model_type in _MODEL_TYPES.items()}
_MESSAGE_TYPES = {
    "message": Message,
    "trigger_message": TriggerMessage,
    "barrier_message": BarrierMessage,
}
_MESSAGE_TAGS = {message_type: tag for tag, message_type in _MESSAGE_TYPES.items()}
_EXCEPTION_TYPES = {
    "exception": Exception,
    "runtime_error": RuntimeError,
    "value_error": ValueError,
    "type_error": TypeError,
    "key_error": KeyError,
    "timeout_error": TimeoutError,
    "connection_error": ConnectionError,
    "os_error": OSError,
    "cancelled_error": asyncio.CancelledError,
    "recursion_error": RecursionError,
}
_EXCEPTION_TAGS = {exception_type: tag for tag, exception_type in _EXCEPTION_TYPES.items()}


def _encode_value(value: Any, active: set[int]) -> dict[str, Any]:
    value_type = type(value)
    if value is None:
        return {"t": "none", "v": None}
    if value_type is bool:
        return {"t": "bool", "v": value}
    if value_type is int:
        return {"t": "int", "v": value}
    if value_type is float:
        if not math.isfinite(value):
            raise CheckpointProtectionError("Non-finite checkpoint numbers are not supported")
        return {"t": "float", "v": value}
    if value_type is str:
        return {"t": "str", "v": value}
    if value_type is bytes:
        return {"t": "bytes", "v": base64.b64encode(value).decode("ascii")}
    if value_type is bytearray:
        return {"t": "bytearray", "v": base64.b64encode(value).decode("ascii")}
    if value_type is datetime:
        return {"t": "datetime", "v": value.isoformat()}
    if value_type is date:
        return {"t": "date", "v": value.isoformat()}
    if value_type is time:
        return {"t": "time", "v": value.isoformat()}
    if value_type is UUID:
        return {"t": "uuid", "v": str(value)}
    if value_type is Decimal:
        return {"t": "decimal", "v": str(value)}

    object_id = id(value)
    if object_id in active:
        raise CheckpointProtectionError("Cyclic checkpoint values are not supported")

    if value_type is GraphState:
        active.add(object_id)
        try:
            return {
                "t": "graph_state",
                "v": {
                    "ns": _encode_value(value.ns, active),
                    "step": _encode_value(value.step, active),
                    "channel_values": _encode_value(value.channel_values, active),
                    "pending_buffer": _encode_value(value.pending_buffer, active),
                    "pending_node": _encode_value(value.pending_node, active),
                    "node_version": _encode_value(value.node_version, active),
                },
            }
        finally:
            active.remove(object_id)

    if value_type is PendingNode:
        active.add(object_id)
        try:
            return {
                "t": "pending_node",
                "v": {
                    "node_name": _encode_value(value.node_name, active),
                    "status": _encode_value(value.status, active),
                    "exception": _encode_value(value.exception, active),
                },
            }
        finally:
            active.remove(object_id)

    if value_type in _MESSAGE_TAGS:
        active.add(object_id)
        try:
            return {
                "t": _MESSAGE_TAGS[value_type],
                "v": {
                    "sender": _encode_value(value.sender, active),
                    "target": _encode_value(value.target, active),
                    "payload": _encode_value(value.payload, active),
                },
            }
        finally:
            active.remove(object_id)

    if value_type is Interrupt:
        active.add(object_id)
        try:
            return {"t": "interrupt", "v": _encode_value(value.value, active)}
        finally:
            active.remove(object_id)

    if value_type is GraphInterrupt:
        active.add(object_id)
        try:
            return {"t": "graph_interrupt", "v": _encode_value(value.value, active)}
        finally:
            active.remove(object_id)

    if isinstance(value, ExecutionError):
        active.add(object_id)
        try:
            return {
                "t": "execution_error",
                "v": {
                    "status_name": _encode_value(value.status.name, active),
                    "status_code": _encode_value(value.status.code, active),
                    "params": _encode_value(value.params, active),
                },
            }
        finally:
            active.remove(object_id)

    if value_type in _MODEL_TAGS:
        active.add(object_id)
        try:
            fields = {
                field_name: _encode_value(getattr(value, field_name), active)
                for field_name in value_type.model_fields
            }
            return {"t": _MODEL_TAGS[value_type], "v": fields}
        finally:
            active.remove(object_id)

    if value_type in _EXCEPTION_TAGS:
        active.add(object_id)
        try:
            return {
                "t": _EXCEPTION_TAGS[value_type],
                "v": _encode_value(list(value.args), active),
            }
        finally:
            active.remove(object_id)

    if isinstance(value, BaseException):
        source_type = value.source_type if value_type is _CheckpointFailure else value_type.__name__
        return {"t": "unrecoverable_failure", "v": {"source_type": source_type}}

    if value_type in (list, tuple, set, frozenset):
        active.add(object_id)
        try:
            encoded_items = [_encode_value(item, active) for item in value]
            if value_type in (set, frozenset):
                encoded_items.sort(key=_json_bytes)
            tag = {
                list: "list",
                tuple: "tuple",
                set: "set",
                frozenset: "frozenset",
            }[value_type]
            return {"t": tag, "v": encoded_items}
        finally:
            active.remove(object_id)

    if value_type is defaultdict:
        if value.default_factory is not int:
            raise CheckpointProtectionError("Unsupported checkpoint defaultdict factory")
        active.add(object_id)
        try:
            return {
                "t": "defaultdict_int",
                "v": [[_encode_value(key, active), _encode_value(item, active)] for key, item in value.items()],
            }
        finally:
            active.remove(object_id)

    if value_type is dict:
        active.add(object_id)
        try:
            return {
                "t": "dict",
                "v": [[_encode_value(key, active), _encode_value(item, active)] for key, item in value.items()],
            }
        finally:
            active.remove(object_id)

    raise CheckpointProtectionError("Unsupported checkpoint value type")


def _decode_value(value: Any) -> Any:
    tagged = _expect_object(value, {"t", "v"})
    tag = tagged["t"]
    raw = tagged["v"]

    if tag == "none" and raw is None:
        return None
    if tag == "bool" and isinstance(raw, bool):
        return raw
    if tag == "int" and isinstance(raw, int):
        if not isinstance(raw, bool):
            return raw
    if tag == "float" and isinstance(raw, (int, float)):
        if not isinstance(raw, bool) and math.isfinite(raw):
            return float(raw)
    if tag == "str" and isinstance(raw, str):
        return raw
    if tag in ("bytes", "bytearray") and isinstance(raw, str):
        decoded = base64.b64decode(raw, validate=True)
        return decoded if tag == "bytes" else bytearray(decoded)
    if tag in ("datetime", "date", "time", "uuid", "decimal") and isinstance(raw, str):
        constructors = {
            "datetime": datetime.fromisoformat,
            "date": date.fromisoformat,
            "time": time.fromisoformat,
            "uuid": UUID,
            "decimal": Decimal,
        }
        constructor = constructors.get(tag)
        if constructor is None:
            raise CheckpointProtectionError("Unknown protected checkpoint value type")
        return constructor(raw)

    if tag == "graph_state":
        fields = _expect_object(
            raw,
            {"ns", "step", "channel_values", "pending_buffer", "pending_node", "node_version"},
        )
        return GraphState(
            ns=_decode_value(fields["ns"]),
            step=_decode_value(fields["step"]),
            channel_values=_decode_value(fields["channel_values"]),
            pending_buffer=_decode_value(fields["pending_buffer"]),
            pending_node=_decode_value(fields["pending_node"]),
            node_version=_decode_value(fields["node_version"]),
        )
    if tag == "pending_node":
        fields = _expect_object(raw, {"node_name", "status", "exception"})
        return PendingNode(
            node_name=_decode_value(fields["node_name"]),
            status=_decode_value(fields["status"]),
            exception=_decode_value(fields["exception"]),
        )
    if tag in _MESSAGE_TYPES:
        fields = _expect_object(raw, {"sender", "target", "payload"})
        return _MESSAGE_TYPES[tag](
            sender=_decode_value(fields["sender"]),
            target=_decode_value(fields["target"]),
            payload=_decode_value(fields["payload"]),
        )
    if tag == "interrupt":
        return Interrupt(_decode_value(raw))
    if tag == "graph_interrupt":
        return GraphInterrupt(_decode_value(raw))
    if tag == "execution_error":
        fields = _expect_object(raw, {"status_name", "status_code", "params"})
        status_name = _decode_value(fields["status_name"])
        status_code = _decode_value(fields["status_code"])
        params = _decode_value(fields["params"])
        status = _STATUS_CODES.get(status_name)
        if status is None or status.code != status_code or not isinstance(params, dict):
            raise CheckpointProtectionError("Invalid protected execution error")
        if any(not isinstance(key, str) for key in params):
            raise CheckpointProtectionError("Invalid protected execution error parameters")
        return ExecutionError(status, **params)
    if tag in _MODEL_TYPES:
        model_type = _MODEL_TYPES[tag]
        fields = _expect_object(raw, set(model_type.model_fields))
        return model_type(**{key: _decode_value(item) for key, item in fields.items()})
    if tag in _EXCEPTION_TYPES:
        args = _expect_typed(raw, "list")
        return _EXCEPTION_TYPES[tag](*[_decode_value(item) for item in args])
    if tag == "unrecoverable_failure":
        fields = _expect_object(raw, {"source_type"})
        source_type = fields["source_type"]
        if not isinstance(source_type, str) or not source_type:
            raise CheckpointProtectionError("Invalid protected generic failure")
        return _CheckpointFailure(source_type)
    if tag in ("list", "tuple", "set", "frozenset"):
        if not isinstance(raw, list):
            raise CheckpointProtectionError("Invalid protected checkpoint container")
        items = [_decode_value(item) for item in raw]
        constructors = {"list": list, "tuple": tuple, "set": set, "frozenset": frozenset}
        constructor = constructors.get(tag)
        if constructor is None:
            raise CheckpointProtectionError("Unknown protected checkpoint value type")
        return constructor(items)
    if tag in ("dict", "defaultdict_int"):
        if not isinstance(raw, list):
            raise CheckpointProtectionError("Invalid protected checkpoint dictionary")
        result = {}
        for pair in raw:
            if not isinstance(pair, list) or len(pair) != 2:
                raise CheckpointProtectionError("Invalid protected checkpoint dictionary entry")
            result[_decode_value(pair[0])] = _decode_value(pair[1])
        return defaultdict(int, result) if tag == "defaultdict_int" else result
    raise CheckpointProtectionError("Unknown protected checkpoint value type")


def _dumps_typed_json(value: Any) -> bytes:
    return _json_bytes(_encode_value(value, set()))


def _loads_typed_json(data: bytes) -> Any:
    return _decode_value(_json_loads(data))


def _validate_context(context: dict[str, str]) -> None:
    if not isinstance(context, dict) or set(context) != _CONTEXT_KEYS:
        raise CheckpointProtectionError("Incomplete protected checkpoint context")
    if any(not isinstance(value, str) for value in context.values()):
        raise CheckpointProtectionError("Invalid protected checkpoint context")


def _header(data_type: str, context: dict[str, str]) -> dict[str, Any]:
    return {
        "format": _ENVELOPE_FORMAT,
        "version": _ENVELOPE_VERSION,
        "data_type": data_type,
        "context": context,
    }


def _validate_root(value: Any, data_type: str) -> None:
    if data_type == "graph":
        if not isinstance(value, GraphState):
            raise CheckpointProtectionError("Protected graph checkpoint has the wrong root type")
    elif not isinstance(value, dict):
        raise CheckpointProtectionError("Protected session checkpoint has the wrong root type")


class ProtectedCheckpointCodec:
    """Encode all protected checkpoint paths with one strict record codec."""

    def __init__(
            self,
            protect: Callable[..., bytes] = protect_data,
            unprotect: Callable[..., bytes] = unprotect_data,
    ) -> None:
        self._protect = protect
        self._unprotect = unprotect

    def dumps(
            self,
            value: Any,
            *,
            data_type: str,
            context: dict[str, str],
    ) -> tuple[str, bytes]:
        """Protect and verify one complete record before it can be stored."""
        _validate_context(context)
        if data_type not in _DATA_TYPES:
            raise CheckpointProtectionError("Unknown protected checkpoint data type")
        _validate_root(value, data_type)
        plaintext = _dumps_typed_json(value)
        header = _header(data_type, context)
        entropy = _json_bytes(header)
        try:
            ciphertext = self._protect(
                plaintext,
                context=_DPAPI_CONTEXT,
                optional_entropy=entropy,
            )
            envelope = dict(header)
            envelope["ciphertext"] = base64.b64encode(ciphertext).decode("ascii")
            encoded_envelope = _json_bytes(envelope)
            verified_plaintext = self._open(encoded_envelope, data_type=data_type, context=context)
            verified_value = _loads_typed_json(verified_plaintext)
            _validate_root(verified_value, data_type)
            if _dumps_typed_json(verified_value) != plaintext:
                raise CheckpointProtectionError("Protected checkpoint verification failed")
            return PROTECTED_DUMP_TYPE, encoded_envelope
        except CheckpointProtectionError:
            raise
        except Exception:
            raise CheckpointProtectionError("Unable to protect checkpoint record") from None

    def loads(
            self,
            dump_type: Any,
            blob: Any,
            *,
            data_type: str,
            context: dict[str, str],
    ) -> Any:
        """Open a protected record, rejecting legacy, copied or damaged data."""
        _validate_context(context)
        if data_type not in _DATA_TYPES:
            raise CheckpointProtectionError("Unknown protected checkpoint data type")
        if isinstance(dump_type, bytes):
            try:
                dump_type = dump_type.decode("ascii")
            except UnicodeDecodeError:
                raise CheckpointProtectionError("Invalid protected checkpoint dump type") from None
        if dump_type != PROTECTED_DUMP_TYPE or not isinstance(blob, bytes):
            raise CheckpointProtectionError("Legacy or unknown checkpoint format is not allowed")
        try:
            plaintext = self._open(blob, data_type=data_type, context=context)
            value = _loads_typed_json(plaintext)
            _validate_root(value, data_type)
            if _dumps_typed_json(value) != plaintext:
                raise CheckpointProtectionError("Protected checkpoint canonical form does not match")
            return value
        except CheckpointProtectionError:
            raise
        except Exception:
            raise CheckpointProtectionError("Unable to read protected checkpoint record") from None

    def _open(
            self,
            encoded_envelope: bytes,
            *,
            data_type: str,
            context: dict[str, str],
    ) -> bytes:
        envelope = _json_loads(encoded_envelope)
        expected_keys = {"format", "version", "data_type", "context", "ciphertext"}
        if not isinstance(envelope, dict) or set(envelope) != expected_keys:
            raise CheckpointProtectionError("Invalid protected checkpoint envelope")
        expected_header = _header(data_type, context)
        actual_header = {key: envelope[key] for key in expected_header}
        if actual_header != expected_header or _json_bytes(actual_header) != _json_bytes(expected_header):
            raise CheckpointProtectionError("Protected checkpoint context does not match")
        if not isinstance(envelope["ciphertext"], str):
            raise CheckpointProtectionError("Invalid protected checkpoint ciphertext")
        ciphertext = base64.b64decode(envelope["ciphertext"], validate=True)
        plaintext = self._unprotect(
            ciphertext,
            context=_DPAPI_CONTEXT,
            optional_entropy=_json_bytes(expected_header),
        )
        return plaintext


__all__ = [
    "CheckpointProtectionError",
    "PROTECTED_DUMP_TYPE",
    "ProtectedCheckpointCodec",
]
