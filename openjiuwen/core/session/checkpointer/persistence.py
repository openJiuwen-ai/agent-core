# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

"""
Persistence checkpointer implementation using BaseKVStore interface.

This module provides a checkpointer implementation that uses BaseKVStore
for persistent storage, supporting any KV store implementation (shelve, database, etc.).
"""

import base64
from abc import ABC, abstractmethod
from collections import defaultdict
from pathlib import Path
from typing import (
    Any,
    Optional,
    Tuple,
)

from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    create_async_engine,
)

from openjiuwen.core.common.constants.constant import INTERACTIVE_INPUT
from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import build_error
from openjiuwen.core.common.logging import session_logger, LogEventType
from openjiuwen.core.foundation.llm.schema.message import BaseMessage
from openjiuwen.core.foundation.store import (
    BaseKVStore,
    DbBasedKVStore,
)
from openjiuwen.core.foundation.store.kv import ShelveStore
from openjiuwen.core.graph.pregel import TASK_STATUS_INTERRUPT
from openjiuwen.core.graph.pregel.base import (
    BarrierMessage,
    Message,
    TriggerMessage,
)
from openjiuwen.core.graph.store import (
    create_serializer,
    GraphState,
    PickleSerializer,
    RestrictedUnpicklingError,
    Serializer,
    Store,
)
from openjiuwen.core.graph.store.base import PendingNode
from openjiuwen.core.session.checkpointer import (
    build_key,
    build_key_with_namespace,
    CheckpointerFactory,
    CheckpointerProvider,
    SESSION_NAMESPACE_AGENT,
    SESSION_NAMESPACE_AGENT_TEAM,
    SESSION_NAMESPACE_WORKFLOW,
    Storage,
    WORKFLOW_NAMESPACE_GRAPH,
)
from openjiuwen.core.session.checkpointer.base import safe_agent_id
from openjiuwen.core.session.checkpointer.step_storage import (
    AgentStepStorage,
    StepResume,
    decode_structured_value,
    encode_structured_value,
    loads_typed_with_fallback,
)
from openjiuwen.core.session.constants import (
    FORCE_DEL_WORKFLOW_STATE_KEY,
    WORKFLOW_STATE_CLEANUP_DISABLED_REASON,
)
from openjiuwen.core.session.checkpointer.base import Checkpointer
from openjiuwen.core.session.interaction.interactive_input import InteractiveInput
from openjiuwen.core.session.internal.workflow import NodeSession
from openjiuwen.core.session.session import BaseSession
from openjiuwen.core.session.state.base import GLOBAL_STATE_KEY
from openjiuwen.core.session.vcs.codec import decode_context_state, encode_context_state
from openjiuwen.core.session.vcs.constants import CONTEXT_KEY


def _resolve_serializer(serializer: str | Serializer = "pickle") -> Serializer:
    """Resolve a serializer name or instance to a concrete Serializer."""
    if isinstance(serializer, Serializer):
        return serializer
    if isinstance(serializer, str):
        return create_serializer(serializer)
    raise ValueError(f"Unsupported serializer configuration: {type(serializer).__name__}")


def _encode_blob_for_store(dump_type_str: str, blob: Any) -> str | bytes:
    """Encode a serialized blob for KV storage; keep UTF-8 JSON payloads as plain text."""
    if dump_type_str == "json" and isinstance(blob, (bytes, bytearray)):
        try:
            return bytes(blob).decode("utf-8")
        except UnicodeDecodeError:
            return bytes(blob)
    return blob


def _decode_blob_bytes(dump_type_str: str, blob: Any) -> bytes:
    """Convert a persisted KV blob to bytes for typed deserialization."""
    if isinstance(blob, (bytes, bytearray)):
        return bytes(blob)
    if isinstance(blob, str):
        if dump_type_str == "pickle":
            return base64.b64decode(blob)
        return blob.encode("utf-8")
    return blob


_MESSAGE_TYPE_MAP: dict[str, type[Message]] = {
    "Message": Message,
    "TriggerMessage": TriggerMessage,
    "BarrierMessage": BarrierMessage,
}


def _encode_pregel_message(msg: Any) -> Any:
    """Encode a Pregel Message instance into a JSON-compatible dictionary."""
    if isinstance(msg, Message):
        return {
            "__msg_type__": type(msg).__name__,
            "sender": msg.sender,
            "target": msg.target,
            "payload": encode_structured_value(msg.payload),
        }
    return encode_structured_value(msg)


def _decode_pregel_message(item: Any) -> Any:
    """Restore a Pregel Message subclass from its encoded dictionary."""
    if isinstance(item, dict) and "__msg_type__" in item:
        cls = _MESSAGE_TYPE_MAP.get(item["__msg_type__"], Message)
        return cls(
            sender=item["sender"],
            target=item["target"],
            payload=decode_structured_value(item.get("payload")),
        )
    return decode_structured_value(item)


def _encode_pending_node(node: PendingNode) -> dict[str, Any]:
    """Encode a PendingNode dataclass (including exception metadata) for JSON storage."""
    if node.exception is None:
        encoded_exceptions = None
    else:
        encoded_exceptions = [
            {"type": type(exc).__name__, "message": str(exc)}
            if isinstance(exc, BaseException)
            else exc
            for exc in node.exception
        ]
    return {
        "node_name": node.node_name,
        "status": node.status,
        "exception": encoded_exceptions,
    }


def _decode_pending_node(raw: dict[str, Any]) -> PendingNode:
    """Restore a PendingNode dataclass (including exception metadata) from a dictionary."""
    raw_exc = raw.get("exception")
    if raw_exc is None:
        decoded_exceptions = None
    else:
        decoded_exceptions = [
            RuntimeError(f"{item['type']}: {item['message']}")
            if isinstance(item, dict) and "type" in item and "message" in item
            else item
            for item in raw_exc
        ]
    return PendingNode(
        node_name=raw["node_name"],
        status=raw["status"],
        exception=decoded_exceptions,
    )


def _encode_graph_state_dict(graph_state: GraphState) -> dict[str, Any]:
    """Convert GraphState into a structured JSON-compatible dictionary."""
    return {
        "ns": graph_state.ns,
        "step": graph_state.step,
        "channel_values": encode_structured_value(graph_state.channel_values),
        "pending_buffer": [_encode_pregel_message(m) for m in (graph_state.pending_buffer or [])],
        "pending_node": {
            k: _encode_pending_node(v)
            for k, v in (graph_state.pending_node or {}).items()
        },
        "node_version": dict(graph_state.node_version or {}),
    }


def _decode_graph_state_dict(loaded: dict[str, Any]) -> GraphState:
    """Reconstruct GraphState (with defaultdict(int) node_version and Message objects)."""
    pending_node = {
        k: _decode_pending_node(v) if isinstance(v, dict) else v
        for k, v in (loaded.get("pending_node") or {}).items()
    }
    pending_buffer = [
        _decode_pregel_message(m) for m in (loaded.get("pending_buffer") or [])
    ]
    node_version: dict[str, int] = defaultdict(int, loaded.get("node_version") or {})
    return GraphState(
        ns=loaded["ns"],
        step=loaded["step"],
        channel_values=decode_structured_value(loaded.get("channel_values") or {}),
        pending_buffer=pending_buffer,
        pending_node=pending_node,
        node_version=node_version,
    )


_ENCODED_CONTEXT_FLAG = "__encoded_context__"


def _encode_context_entry(entry: Any) -> Any:
    """Encode BaseMessage entries inside a session context dict while preserving extra keys."""
    if not isinstance(entry, dict):
        return entry
    messages = entry.get("messages")
    has_messages = isinstance(messages, list) and any(isinstance(m, BaseMessage) for m in messages)
    offload_raw = entry.get("offload_messages")
    has_offload = False
    if isinstance(offload_raw, dict):
        for msgs in offload_raw.values():
            if isinstance(msgs, list) and any(isinstance(m, BaseMessage) for m in msgs):
                has_offload = True
                break
    if not has_messages and not has_offload:
        return entry
    encoded = dict(entry)
    encoded_core = encode_context_state(entry)
    encoded["messages"] = encoded_core["messages"]
    if "offload_messages" in entry:
        encoded["offload_messages"] = encoded_core["offload_messages"]
    encoded[_ENCODED_CONTEXT_FLAG] = True
    return encoded


def _decode_context_entry(entry: Any) -> Any:
    """Decode an encoded session context dict back to concrete BaseMessage subclasses."""
    if not isinstance(entry, dict) or not entry.get(_ENCODED_CONTEXT_FLAG):
        return entry
    decoded = {k: v for k, v in entry.items() if k != _ENCODED_CONTEXT_FLAG}
    decoded_core = decode_context_state(decoded)
    decoded["messages"] = decoded_core["messages"]
    if "offload_messages" in decoded:
        decoded["offload_messages"] = decoded_core["offload_messages"]
    return decoded


def _transform_context_map(contexts: Any, transform) -> Any:
    if not isinstance(contexts, dict):
        return contexts
    changed = False
    result: dict[Any, Any] = {}
    for cid, cstate in contexts.items():
        transformed = transform(cstate)
        if transformed is not cstate:
            changed = True
        result[cid] = transformed
    return result if changed else contexts


def _encode_state_for_structured(state: Any) -> Any:
    """Non-destructively encode context BaseMessages, InteractiveInput, and Pydantic models for JSON."""
    if not isinstance(state, dict):
        return encode_structured_value(state)
    result = state
    if CONTEXT_KEY in result and isinstance(result.get(CONTEXT_KEY), dict):
        encoded_ctx = _transform_context_map(result[CONTEXT_KEY], _encode_context_entry)
        if encoded_ctx is not result[CONTEXT_KEY]:
            result = dict(result)
            result[CONTEXT_KEY] = encoded_ctx
    global_state = result.get(GLOBAL_STATE_KEY)
    if isinstance(global_state, dict) and isinstance(global_state.get(CONTEXT_KEY), dict):
        encoded_global_ctx = _transform_context_map(
            global_state[CONTEXT_KEY], _encode_context_entry
        )
        if encoded_global_ctx is not global_state[CONTEXT_KEY]:
            if result is state:
                result = dict(result)
            copied_global = dict(global_state)
            copied_global[CONTEXT_KEY] = encoded_global_ctx
            result[GLOBAL_STATE_KEY] = copied_global
    return encode_structured_value(result)


def _decode_state_from_structured(state: Any) -> Any:
    """Restore encoded context BaseMessages and InteractiveInput instances after deserialization."""
    decoded = decode_structured_value(state)
    if not isinstance(decoded, dict):
        return decoded
    result = decoded
    if CONTEXT_KEY in result and isinstance(result.get(CONTEXT_KEY), dict):
        decoded_ctx = _transform_context_map(result[CONTEXT_KEY], _decode_context_entry)
        if decoded_ctx is not result[CONTEXT_KEY]:
            result = dict(result)
            result[CONTEXT_KEY] = decoded_ctx
    global_state = result.get(GLOBAL_STATE_KEY)
    if isinstance(global_state, dict) and isinstance(global_state.get(CONTEXT_KEY), dict):
        decoded_global_ctx = _transform_context_map(
            global_state[CONTEXT_KEY], _decode_context_entry
        )
        if decoded_global_ctx is not global_state[CONTEXT_KEY]:
            if result is decoded:
                result = dict(result)
            copied_global = dict(global_state)
            copied_global[CONTEXT_KEY] = decoded_global_ctx
            result[GLOBAL_STATE_KEY] = copied_global
    return result


class BaseStorage(Storage, ABC):
    """
    Base class for persistence-based storage implementations with common functionality.
    
    This class uses BaseKVStore interface and does not depend on specific implementations.
    """

    def __init__(self, kv_store: BaseKVStore, serializer: str | Serializer = "pickle"):
        """
        Initialize BaseStorage with a BaseKVStore instance.

        Args:
            kv_store (BaseKVStore): The BaseKVStore instance for all storage operations.
            serializer (str | Serializer): Serializer name ("pickle" or "json") or
                custom Serializer instance (default: "pickle").
        """
        self._kv_store = kv_store
        self._serde: Serializer = _resolve_serializer(serializer)

    def _serialize_state(self, state: Any) -> Optional[Tuple[str, bytes]]:
        """Serialize state and return (dump_type, blob) tuple."""
        payload = state if self._serde.__class__ is PickleSerializer else _encode_state_for_structured(state)
        try:
            return self._serde.dumps_typed(payload)
        except TypeError as e:
            session_logger.error(
                "Failed to serialize state with %s; ensure all values are compatible with configured serializer",
                type(self._serde).__name__,
                event_type=LogEventType.CHECKPOINT_ERROR,
                error_message=str(e),
                metadata={"operation": "serialize", "serializer": type(self._serde).__name__},
            )
            raise

    def _decode_dump_type(self, dump_type: Any) -> str:
        """Decode dump_type from bytes to string if needed."""
        if isinstance(dump_type, bytes):
            return dump_type.decode("utf-8")
        return dump_type if dump_type is not None else ""

    def _deserialize_state(self, dump_type: Any, blob: Any) -> Any:
        """Deserialize state from (dump_type, blob) tuple."""
        if dump_type is None or blob is None:
            return None
        # Decode dump_type if needed
        dump_type_str = self._decode_dump_type(dump_type)
        try:
            blob_bytes = _decode_blob_bytes(dump_type_str, blob)
            loaded = loads_typed_with_fallback(self._serde, dump_type_str, blob_bytes)
            if loaded is None:
                return None
            return _decode_state_from_structured(loaded)
        except RestrictedUnpicklingError as e:
            session_logger.error(
                "Restricted unpickler rejected state; keeping stored blob",
                event_type=LogEventType.CHECKPOINT_ERROR,
                error_message=str(e),
                metadata={"operation": "deserialize", "fail_closed": True}
            )
            raise
        except Exception as e:
            session_logger.error(
                "Failed to deserialize state",
                event_type=LogEventType.CHECKPOINT_ERROR,
                error_message=str(e),
                metadata={"operation": "deserialize"}
            )
            return None


class BaseSingleStateStorage(BaseStorage, ABC):
    _KEY_NUMS = 2

    @property
    @abstractmethod
    def _namespace(self) -> str:
        ...

    @property
    @abstractmethod
    def _entity_label(self) -> str:
        ...

    @property
    @abstractmethod
    def _state_blobs_key(self) -> str:
        ...

    @property
    @abstractmethod
    def _state_dump_type_key(self) -> str:
        ...

    @abstractmethod
    def _get_entity_id(self, session: BaseSession) -> str:
        ...

    @abstractmethod
    def _get_state_to_save(self, session: BaseSession) -> Any:
        ...

    @abstractmethod
    def _restore_state(self, session: BaseSession, state: Any) -> None:
        ...

    def _build_state_keys(self, session_id: str, entity_id: str) -> tuple[str, str]:
        dump_type_key = build_key_with_namespace(
            session_id, self._namespace, entity_id, self._state_dump_type_key
        )
        blob_key = build_key_with_namespace(
            session_id, self._namespace, entity_id, self._state_blobs_key
        )
        return dump_type_key, blob_key

    def _entity_log_extra(self, entity_id: str) -> dict[str, str]:
        if self._entity_label == "agent":
            return {"agent_id": entity_id}
        return {"workflow_id": entity_id}

    def _log_kwargs(self, session_id: str, entity_id: str, operation: str) -> dict[str, Any]:
        log_kwargs = {
            "event_type": LogEventType.CHECKPOINT_ERROR,
            "session_id": session_id,
            "metadata": {"operation": operation, "storage_type": "persistence"},
        }
        log_kwargs.update(self._entity_log_extra(entity_id))
        return log_kwargs

    async def save(self, session: BaseSession) -> bool:
        """Save state to KV store.

        Returns:
            True when the blob was written, False when it could not be
            serialized. KV failures still raise.
        """
        state = self._get_state_to_save(session)
        session_id = session.session_id()
        entity_id = self._get_entity_id(session)

        state_blob = self._serialize_state(state)
        if not state_blob:
            session_logger.warning(
                f"Failed to serialize {self._entity_label} state",
                **self._log_kwargs(session_id, entity_id, "serialize"),
            )
            return False

        try:
            dump_type, blob = state_blob
            dump_type_str = self._decode_dump_type(dump_type)
            pipeline = self._kv_store.pipeline()
            dump_type_key, blob_key = self._build_state_keys(session_id, entity_id)
            await pipeline.set(dump_type_key, dump_type_str)
            await pipeline.set(blob_key, _encode_blob_for_store(dump_type_str, blob))
            await pipeline.execute()
            session_logger.debug(
                f"{self._entity_label.capitalize()} state saved successfully",
                event_type=LogEventType.CHECKPOINT_SAVE,
                session_id=session_id,
                metadata={"storage_type": "persistence"},
                **self._entity_log_extra(entity_id),
            )
        except Exception as e:
            session_logger.error(
                f"Failed to save {self._entity_label} state",
                error_message=str(e),
                **self._log_kwargs(session_id, entity_id, "save"),
            )
            raise
        return True

    async def recover(self, session: BaseSession, inputs: InteractiveInput = None):
        """Recover state from KV store."""
        session_id = session.session_id()
        entity_id = self._get_entity_id(session)

        pipeline = self._kv_store.pipeline()
        dump_type_key, blob_key = self._build_state_keys(session_id, entity_id)
        await pipeline.get(dump_type_key)
        await pipeline.get(blob_key)
        results = await pipeline.execute()

        if len(results) != self._KEY_NUMS:
            session_logger.debug(
                f"Unexpected key count during {self._entity_label} state recovery",
                event_type=LogEventType.CHECKPOINT_RESTORE,
                session_id=session_id,
                metadata={"expected_keys": self._KEY_NUMS, "actual_keys": len(results)},
                **self._entity_log_extra(entity_id),
            )
            return

        dump_type, blob = results[0], results[1]
        state = self._deserialize_state(dump_type, blob)
        if state is None:
            session_logger.debug(
                f"No {self._entity_label} state found",
                event_type=LogEventType.CHECKPOINT_RESTORE,
                session_id=session_id,
                metadata={"storage_type": "persistence"},
                **self._entity_log_extra(entity_id),
            )
            return

        try:
            self._restore_state(session, state)
            session_logger.debug(
                f"{self._entity_label.capitalize()} state recovered successfully",
                event_type=LogEventType.CHECKPOINT_RESTORE,
                session_id=session_id,
                metadata={"storage_type": "persistence"},
                **self._entity_log_extra(entity_id),
            )
        except Exception as e:
            session_logger.error(
                f"Failed to set {self._entity_label} state",
                error_message=str(e),
                **self._log_kwargs(session_id, entity_id, "set_state"),
            )
            raise

    async def clear(self, entity_id: str, session_id: str):
        """Clear state from KV store."""
        dump_type_key, blob_key = self._build_state_keys(session_id, entity_id)
        deleted = await self._kv_store.batch_delete([dump_type_key, blob_key])
        session_logger.debug(
            f"{self._entity_label.capitalize()} checkpoint cleared",
            event_type=LogEventType.CHECKPOINT_CLEAR,
            session_id=session_id,
            **self._entity_log_extra(entity_id),
            metadata={"deleted_keys": deleted, "storage_type": "persistence"}
        )

    async def exists(self, session: BaseSession) -> bool:
        """Check if state exists in KV store."""
        session_id = session.session_id()
        entity_id = self._get_entity_id(session)

        pipeline = self._kv_store.pipeline()
        dump_type_key, blob_key = self._build_state_keys(session_id, entity_id)
        await pipeline.exists(dump_type_key)
        await pipeline.exists(blob_key)
        results = await pipeline.execute()

        if len(results) != self._KEY_NUMS:
            return False

        # Both keys must exist for the state to be considered existing
        return results[0] is True and results[1] is True


class AgentStorage(BaseSingleStateStorage):
    """Agent state storage using BaseKVStore."""

    _namespace = SESSION_NAMESPACE_AGENT
    _entity_label = "agent"
    _state_blobs_key = "agent_state_blobs"
    _state_dump_type_key = "agent_state_blobs_dump_type"

    def _get_entity_id(self, session: BaseSession) -> str:
        return session.agent_id()

    def _get_state_to_save(self, session: BaseSession) -> Any:
        return session.state().get_state(copied=False)

    def _restore_state(self, session: BaseSession, state: Any) -> None:
        session.state().set_state(state)


class AgentTeamStorage(BaseSingleStateStorage):
    """Agent team global state storage using BaseKVStore."""

    _namespace = SESSION_NAMESPACE_AGENT_TEAM
    _entity_label = "agent_team"
    _state_blobs_key = "agent_team_state_blobs"
    _state_dump_type_key = "agent_team_state_blobs_dump_type"

    def _get_entity_id(self, session: BaseSession) -> str:
        return session.team_id()

    def _get_state_to_save(self, session: BaseSession) -> Any:
        return session.state().get_global(None)

    def _restore_state(self, session: BaseSession, state: Any) -> None:
        session.state().global_state.set_state(state)


class WorkflowStorage(BaseStorage):
    """Workflow state storage using BaseKVStore."""

    _STATE_BLOBS = "workflow_state_blobs"
    _STATE_BLOBS_DUMP_TYPE = "workflow_state_blobs_dump_type"
    _UPDATE_BLOBS = "workflow_update_blobs"
    _UPDATE_BLOBS_DUMP_TYPE = "workflow_update_blobs_dump_type"
    _KEY_NUMS = 4

    def _process_interactive_inputs(self, session: BaseSession, inputs: InteractiveInput) -> None:
        """Process interactive inputs and update workflow state."""
        if inputs.raw_inputs is not None:
            session.state().update_and_commit_workflow_state({INTERACTIVE_INPUT: inputs.raw_inputs})
            return

        if not (hasattr(inputs, 'user_inputs') and inputs.user_inputs):
            return

        for node_id, value in inputs.user_inputs.items():
            node_session = NodeSession(session, node_id)
            interactive_input = node_session.state().get(INTERACTIVE_INPUT)
            if isinstance(interactive_input, list):
                interactive_input.append(value)
                node_session.state().update({INTERACTIVE_INPUT: interactive_input})
            else:
                node_session.state().update({INTERACTIVE_INPUT: [value]})
        session.state().commit()

    async def save(self, session: BaseSession):
        """Save workflow state to KV store."""
        state = session.state().get_state(copied=False)
        workflow_id = session.workflow_id()
        session_id = session.session_id()

        pipeline = self._kv_store.pipeline()
        has_operations = False

        state_blob = self._serialize_state(state)
        if state_blob:
            dump_type, blob = state_blob
            dump_type_str = self._decode_dump_type(dump_type)
            dump_type_key = build_key_with_namespace(
                session_id, SESSION_NAMESPACE_WORKFLOW, workflow_id, self._STATE_BLOBS_DUMP_TYPE
            )
            blob_key = build_key_with_namespace(
                session_id, SESSION_NAMESPACE_WORKFLOW, workflow_id, self._STATE_BLOBS
            )
            await pipeline.set(dump_type_key, dump_type_str)
            await pipeline.set(blob_key, _encode_blob_for_store(dump_type_str, blob))
            has_operations = True
        else:
            session_logger.warning(
                "Failed to serialize workflow state",
                event_type=LogEventType.CHECKPOINT_ERROR,
                session_id=session_id,
                workflow_id=workflow_id,
                metadata={"operation": "serialize"}
            )

        updates = session.state().get_updates()
        updates_blob = self._serialize_state(updates)
        if updates_blob:
            dump_type, blob = updates_blob
            dump_type_str = self._decode_dump_type(dump_type)
            dump_type_key = build_key_with_namespace(
                session_id, SESSION_NAMESPACE_WORKFLOW, workflow_id, self._UPDATE_BLOBS_DUMP_TYPE
            )
            blob_key = build_key_with_namespace(
                session_id, SESSION_NAMESPACE_WORKFLOW, workflow_id, self._UPDATE_BLOBS
            )
            await pipeline.set(dump_type_key, dump_type_str)
            await pipeline.set(blob_key, _encode_blob_for_store(dump_type_str, blob))
            has_operations = True

        if has_operations:
            try:
                await pipeline.execute()
                session_logger.debug(
                    "Workflow state saved successfully",
                    event_type=LogEventType.CHECKPOINT_SAVE,
                    session_id=session_id,
                    workflow_id=workflow_id,
                    metadata={"storage_type": "persistence"}
                )
            except Exception as e:
                session_logger.error(
                    "Failed to save workflow state",
                    event_type=LogEventType.CHECKPOINT_ERROR,
                    session_id=session_id,
                    workflow_id=workflow_id,
                    error_message=str(e),
                    metadata={"operation": "save", "storage_type": "persistence"}
                )
                raise

    async def recover(self, session: BaseSession, inputs: InteractiveInput = None):
        """Recover workflow state from KV store."""
        workflow_id = session.workflow_id()
        session_id = session.session_id()

        pipeline = self._kv_store.pipeline()
        state_dump_type_key = build_key_with_namespace(
            session_id, SESSION_NAMESPACE_WORKFLOW, workflow_id, self._STATE_BLOBS_DUMP_TYPE
        )
        state_blob_key = build_key_with_namespace(
            session_id, SESSION_NAMESPACE_WORKFLOW, workflow_id, self._STATE_BLOBS
        )
        await pipeline.get(state_dump_type_key)
        await pipeline.get(state_blob_key)
        updates_dump_type_key = build_key_with_namespace(
            session_id, SESSION_NAMESPACE_WORKFLOW, workflow_id, self._UPDATE_BLOBS_DUMP_TYPE
        )
        updates_blob_key = build_key_with_namespace(
            session_id, SESSION_NAMESPACE_WORKFLOW, workflow_id, self._UPDATE_BLOBS
        )
        await pipeline.get(updates_dump_type_key)
        await pipeline.get(updates_blob_key)
        results = await pipeline.execute()

        if len(results) != self._KEY_NUMS:
            session_logger.warning(
                "Unexpected key count during workflow state recovery",
                event_type=LogEventType.CHECKPOINT_RESTORE,
                session_id=session_id,
                workflow_id=workflow_id,
                metadata={"expected_keys": self._KEY_NUMS, "actual_keys": len(results)}
            )
            return

        # Recover state and updates before mutating the session: a restricted
        # unpickler rejection must fail closed without a half-restored session
        # or deleting the stored blobs.
        state = None
        state_dump_type, state_blob = results[0], results[1]
        state_dump_type_str = self._decode_dump_type(state_dump_type)

        if state_blob and state_dump_type_str and state_dump_type_str != "empty":
            try:
                state = self._deserialize_state(state_dump_type_str, state_blob)
            except RestrictedUnpicklingError:
                raise
            except Exception as e:
                session_logger.error(
                    "Failed to deserialize workflow state",
                    event_type=LogEventType.CHECKPOINT_ERROR,
                    session_id=session_id,
                    workflow_id=workflow_id,
                    error_message=str(e),
                    metadata={"operation": "deserialize_state"}
                )

        updates = None
        updates_dump_type, updates_blob = results[2], results[3]
        updates_dump_type_str = self._decode_dump_type(updates_dump_type)

        if updates_blob and updates_dump_type_str and updates_dump_type_str != "empty":
            try:
                updates = self._deserialize_state(updates_dump_type_str, updates_blob)
            except RestrictedUnpicklingError:
                raise
            except Exception as e:
                session_logger.error(
                    "Failed to deserialize workflow updates",
                    event_type=LogEventType.CHECKPOINT_ERROR,
                    session_id=session_id,
                    workflow_id=workflow_id,
                    error_message=str(e),
                    metadata={"operation": "deserialize_updates"}
                )

        if state is not None:
            session.state().set_state(state)

        # Process interactive inputs
        if inputs is not None:
            self._process_interactive_inputs(session, inputs)

        if updates is not None:
            session.state().set_updates(updates)

    async def clear(self, workflow_id: str, session_id: str):
        """Clear workflow state from KV store."""
        state_dump_type_key = build_key_with_namespace(
            session_id, SESSION_NAMESPACE_WORKFLOW, workflow_id, self._STATE_BLOBS_DUMP_TYPE
        )
        state_blob_key = build_key_with_namespace(
            session_id, SESSION_NAMESPACE_WORKFLOW, workflow_id, self._STATE_BLOBS
        )
        state_updates_dump_type_key = build_key_with_namespace(
            session_id, SESSION_NAMESPACE_WORKFLOW, workflow_id, self._UPDATE_BLOBS_DUMP_TYPE
        )
        state_updates_blob_key = build_key_with_namespace(
            session_id, SESSION_NAMESPACE_WORKFLOW, workflow_id, self._UPDATE_BLOBS
        )
        # Use batch_delete for multiple keys
        deleted = await self._kv_store.batch_delete([
            state_dump_type_key, state_blob_key,
            state_updates_dump_type_key, state_updates_blob_key
        ])
        session_logger.debug(
            "Workflow checkpoint cleared",
            event_type=LogEventType.CHECKPOINT_CLEAR,
            session_id=session_id,
            workflow_id=workflow_id,
            metadata={"deleted_keys": deleted, "storage_type": "persistence"}
        )

    async def exists(self, session: BaseSession) -> bool:
        """Check if workflow state exists in KV store."""
        workflow_id = session.workflow_id()
        session_id = session.session_id()

        pipeline = self._kv_store.pipeline()
        # Check state keys
        state_dump_type_key = build_key_with_namespace(
            session_id, SESSION_NAMESPACE_WORKFLOW, workflow_id, self._STATE_BLOBS_DUMP_TYPE
        )
        state_blob_key = build_key_with_namespace(
            session_id, SESSION_NAMESPACE_WORKFLOW, workflow_id, self._STATE_BLOBS
        )
        await pipeline.exists(state_dump_type_key)
        await pipeline.exists(state_blob_key)
        # Check updates keys (optional)
        state_updates_dump_type_key = build_key_with_namespace(
            session_id, SESSION_NAMESPACE_WORKFLOW, workflow_id, self._UPDATE_BLOBS_DUMP_TYPE
        )
        state_updates_blob_key = build_key_with_namespace(
            session_id, SESSION_NAMESPACE_WORKFLOW, workflow_id, self._UPDATE_BLOBS
        )
        await pipeline.exists(state_updates_dump_type_key)
        await pipeline.exists(state_updates_blob_key)
        results = await pipeline.execute()

        if len(results) != self._KEY_NUMS:
            return False

        # At least state keys must exist for the workflow state to be considered existing
        # Updates are optional, so we only require state keys to exist
        return results[0] is True and results[1] is True


class GraphStore(Store):
    """
    Graph state store implementation using BaseKVStore.
    
    Graph state keys are structured as: session:workflow-graph:workflow_id:suffix
    This separates graph state from workflow's own state.
    """

    _DATA_TYPE = "checkpoint_data_type"
    _DATA_VALUE = "checkpoint_data_value"
    _KEY_NUMS = 2

    def __init__(self, kv_store: BaseKVStore, serializer: str | Serializer = "pickle") -> None:
        """
        Initialize GraphStore with a BaseKVStore instance.

        Args:
            kv_store (BaseKVStore): The BaseKVStore instance for all storage operations.
            serializer (str | Serializer): Serializer name ("pickle" or "json") or
                custom Serializer instance (default: "pickle").
        """
        self._kv_store = kv_store
        self._serde: Serializer = _resolve_serializer(serializer)

    def _serialize_graph_state(self, graph_state: GraphState) -> Optional[Tuple[str, bytes]]:
        """Serialize graph state and return (dump_type, blob) tuple."""
        try:
            if self._serde.__class__ is PickleSerializer:
                return self._serde.dumps_typed(graph_state)
            return self._serde.dumps_typed(_encode_graph_state_dict(graph_state))
        except TypeError as e:
            session_logger.error(
                "Failed to serialize graph state with %s; channel_values/payload must be JSON-serializable",
                type(self._serde).__name__,
                event_type=LogEventType.CHECKPOINT_ERROR,
                error_message=str(e),
                metadata={"operation": "serialize", "serializer": type(self._serde).__name__},
            )
            raise

    def _decode_dump_type(self, dump_type: Any) -> str:
        """Decode dump_type from bytes to string if needed."""
        if isinstance(dump_type, bytes):
            return dump_type.decode("utf-8")
        return dump_type if dump_type is not None else ""

    def _deserialize_graph_state(self, dump_type: Any, blob: Any) -> Optional[GraphState]:
        """Deserialize graph state from (dump_type, blob) tuple."""
        if not dump_type or blob is None:
            return None
        dump_type_str = self._decode_dump_type(dump_type)
        try:
            blob_bytes = _decode_blob_bytes(dump_type_str, blob)
            loaded = loads_typed_with_fallback(self._serde, dump_type_str, blob_bytes)
            if isinstance(loaded, dict):
                return _decode_graph_state_dict(loaded)
            return loaded
        except RestrictedUnpicklingError as e:
            session_logger.error(
                "Restricted unpickler rejected graph state; keeping stored blob",
                event_type=LogEventType.CHECKPOINT_ERROR,
                error_message=str(e),
                metadata={"operation": "deserialize", "fail_closed": True}
            )
            raise
        except Exception as e:
            session_logger.error(
                "Failed to deserialize graph state",
                event_type=LogEventType.CHECKPOINT_ERROR,
                error_message=str(e),
                metadata={"operation": "deserialize"}
            )
            return None

    async def get(self, session_id: str, ns: str) -> Optional[GraphState]:
        """Get graph state from KV store."""
        pipeline = self._kv_store.pipeline()
        key_type = build_key_with_namespace(
            session_id, WORKFLOW_NAMESPACE_GRAPH, ns, self._DATA_TYPE
        )
        await pipeline.get(key_type)
        key_value = build_key_with_namespace(
            session_id, WORKFLOW_NAMESPACE_GRAPH, ns, self._DATA_VALUE
        )
        await pipeline.get(key_value)
        results = await pipeline.execute()

        if len(results) != self._KEY_NUMS:
            session_logger.error(
                "Unexpected key count during graph state retrieval",
                event_type=LogEventType.CHECKPOINT_ERROR,
                session_id=session_id,
                metadata={"expected_keys": self._KEY_NUMS, "actual_keys": len(results), "namespace": ns}
            )
            return None

        _type, _value = results[0], results[1]
        if not _type or not _value:
            session_logger.debug(
                "Graph state not found in KV store",
                event_type=LogEventType.CHECKPOINT_RESTORE,
                session_id=session_id,
                metadata={"namespace": ns, "has_type": bool(_type), "has_value": bool(_value)}
            )
            return None

        graph_state = self._deserialize_graph_state(_type, _value)
        if graph_state is None:
            session_logger.debug(
                "Failed to deserialize graph state",
                event_type=LogEventType.CHECKPOINT_ERROR,
                session_id=session_id,
                metadata={"namespace": ns}
            )
            return None
        return graph_state

    async def save(self, session_id: str, ns: str, state: GraphState) -> None:
        """Save graph state to KV store."""
        serialized = self._serialize_graph_state(state)
        if not serialized:
            session_logger.warning(
                "Failed to serialize graph state",
                event_type=LogEventType.CHECKPOINT_ERROR,
                session_id=session_id,
                metadata={"namespace": ns, "operation": "serialize"}
            )
            return

        dump_type, blob = serialized
        dump_type_str = dump_type if isinstance(dump_type, str) else dump_type.decode("utf-8")

        try:
            key_type = build_key_with_namespace(
                session_id, WORKFLOW_NAMESPACE_GRAPH, ns, self._DATA_TYPE
            )
            pipeline = self._kv_store.pipeline()
            await pipeline.set(key_type, dump_type_str)
            key_value = build_key_with_namespace(
                session_id, WORKFLOW_NAMESPACE_GRAPH, ns, self._DATA_VALUE
            )
            await pipeline.set(key_value, _encode_blob_for_store(dump_type_str, blob))
            await pipeline.execute()
            session_logger.debug(
                "Graph state saved successfully",
                event_type=LogEventType.CHECKPOINT_SAVE,
                session_id=session_id,
                metadata={"namespace": ns, "storage_type": "graph"}
            )
        except Exception as e:
            session_logger.error(
                "Failed to save graph state",
                event_type=LogEventType.CHECKPOINT_ERROR,
                session_id=session_id,
                error_message=str(e),
                metadata={"namespace": ns, "operation": "save", "storage_type": "graph"}
            )
            raise

    async def delete(self, session_id: str, ns: Optional[str] = None) -> None:
        """
        Delete graph state keys for the given session_id and namespace.
        
        Args:
            session_id: Session identifier.
            ns: Namespace identifier. If None or empty, deletes all graph state data
                for the session_id (all namespaces under this session).
        """
        if not ns:
            # Delete all graph state data for this session_id
            prefix = build_key(session_id, WORKFLOW_NAMESPACE_GRAPH)
            await self._kv_store.delete_by_prefix(prefix)
            session_logger.debug(
                "Graph checkpoint cleared for all namespaces",
                event_type=LogEventType.CHECKPOINT_CLEAR,
                session_id=session_id,
                metadata={"storage_type": "graph"}
            )
        else:
            # Delete specific namespace
            prefix = build_key_with_namespace(
                session_id, WORKFLOW_NAMESPACE_GRAPH, ns
            )
            await self._kv_store.delete_by_prefix(prefix)
            session_logger.debug(
                "Graph checkpoint cleared",
                event_type=LogEventType.CHECKPOINT_CLEAR,
                session_id=session_id,
                metadata={"namespace": ns, "storage_type": "graph"}
            )


class PersistenceCheckpointer(Checkpointer):
    """
    Persistence-based checkpointer implementation using BaseKVStore.
    
    This checkpointer uses BaseKVStore interface for persistent storage,
    supporting any KV store implementation (shelve, database, etc.).
    """

    def __init__(self, kv_store: BaseKVStore, serializer: str | Serializer = "pickle"):
        """
        Initialize PersistenceCheckpointer with a BaseKVStore instance.

        Args:
            kv_store (BaseKVStore): The BaseKVStore instance for all storage operations.
            serializer (str | Serializer): Serializer name ("pickle" or "json") or
                custom Serializer instance (default: "pickle").
        """
        resolved_serde = _resolve_serializer(serializer)
        self._kv_store = kv_store
        self._serde = resolved_serde
        self._agent_storage = AgentStorage(kv_store, serializer=resolved_serde)
        self._agent_team_storage = AgentTeamStorage(kv_store, serializer=resolved_serde)
        self._workflow_storage = WorkflowStorage(kv_store, serializer=resolved_serde)
        self._graph_state = GraphStore(kv_store, serializer=resolved_serde)
        self._step_storage = AgentStepStorage(kv_store, serializer=resolved_serde)

    async def pre_agent_execute(self, session: BaseSession, inputs):
        """Prepare agent execution by recovering agent state."""
        agent_id = safe_agent_id(session)
        session_logger.info(
            "Agent checkpoint restore initiated",
            event_type=LogEventType.CHECKPOINT_RESTORE,
            session_id=session.session_id(),
            agent_id=agent_id,
            metadata={"operation": "pre_execute", "storage_type": "persistence"}
        )
        if agent_id is None:
            # No agent id: nothing is keyed for this session, but interaction
            # inputs still belong to the caller.
            if inputs is not None:
                session.state().update({INTERACTIVE_INPUT: [inputs]})
            return
        await self._agent_storage.recover(session)
        # Step increments carry the whole state, so they must be applied after
        # the older blob and before the interaction inputs.
        await self._step_storage.recover(session)
        if inputs is not None:
            session.state().update({INTERACTIVE_INPUT: [inputs]})

    async def pre_agent_team_execute(self, session: BaseSession, inputs):
        session_logger.info(
            "Agent team checkpoint restore initiated",
            event_type=LogEventType.CHECKPOINT_RESTORE,
            session_id=session.session_id(),
            workflow_id=session.team_id(),
            metadata={"operation": "pre_execute", "storage_type": "persistence"}
        )
        await self._agent_team_storage.recover(session)
        if inputs is not None:
            session.state().update_global({INTERACTIVE_INPUT: [inputs]})

    async def interrupt_agent_execute(self, session: BaseSession):
        """Record the interrupt as a step increment instead of a full blob."""
        agent_id = safe_agent_id(session)
        session_logger.info(
            "Agent checkpoint save on interrupt",
            event_type=LogEventType.CHECKPOINT_SAVE,
            session_id=session.session_id(),
            agent_id=agent_id,
            metadata={"reason": "interaction_required", "storage_type": "persistence"}
        )
        if agent_id is None:
            return
        await self._step_storage.end(session, interrupted=True)

    async def post_agent_execute(self, session: BaseSession):
        """Save completed state, or append state-only changes during active steps."""
        agent_id = safe_agent_id(session)
        session_logger.info(
            "Agent checkpoint save on completion",
            event_type=LogEventType.CHECKPOINT_SAVE,
            session_id=session.session_id(),
            agent_id=agent_id,
            metadata={"reason": "agent_finished", "storage_type": "persistence"}
        )
        if agent_id is None:
            return
        log_base = dict(
            session_id=session.session_id(),
            agent_id=agent_id,
        )
        if self._step_storage.has_records(session):
            status = self._step_storage.status(session)
            if status in ("active", "resume_pending"):
                session_logger.debug(
                    "Persisting state while preserving the active agent step",
                    event_type=LogEventType.CHECKPOINT_SAVE,
                    **log_base,
                    metadata={"reason": "step_active", "storage_type": "persistence"},
                )
                await self._step_storage.flush_state(session)
                return
            if status in ("interrupted", "idle"):
                if status == "interrupted":
                    # Keep the post-interrupt memory state on disk for a crash
                    # that lands before the blob is written below.
                    await self._step_storage.append(session, kind="interrupt")
                saved = await self._agent_storage.save(session)
                if saved:
                    try:
                        await self._step_storage.clear(session.session_id(), agent_id)
                    except Exception as exc:
                        # The blob is already durable, so a cleanup failure
                        # must not turn a finished task into an error. The
                        # leftover keys are retried by the next completion.
                        session_logger.warning(
                            "Agent steps could not be cleared after completion: %s",
                            exc,
                            event_type=LogEventType.CHECKPOINT_ERROR,
                            **log_base,
                            metadata={"reason": "step_cleanup_failed", "storage_type": "persistence"},
                        )
                    else:
                        session_logger.info(
                            "Agent steps cleared after completion",
                            event_type=LogEventType.CHECKPOINT_CLEAR,
                            **log_base,
                            metadata={"reason": "step_cleanup", "storage_type": "persistence"},
                        )
                else:
                    session_logger.warning(
                        "Agent step records kept: completion state was not saved",
                        event_type=LogEventType.CHECKPOINT_ERROR,
                        **log_base,
                        metadata={"reason": "step_cleanup_skipped", "storage_type": "persistence"},
                    )
                return
        await self._agent_storage.save(session)

    async def post_agent_team_execute(self, session: BaseSession):
        session_logger.info(
            "Agent team checkpoint save on completion",
            event_type=LogEventType.CHECKPOINT_SAVE,
            session_id=session.session_id(),
            workflow_id=session.team_id(),
            metadata={"reason": "team_finished", "storage_type": "persistence"}
        )
        await self._agent_team_storage.save(session)

    async def pre_workflow_execute(self, session: BaseSession, inputs: InteractiveInput):
        """
        Prepare workflow execution by recovering or clearing workflow state.
        
        If inputs is an InteractiveInput, recover the workflow state.
        If inputs is not an InteractiveInput and workflow state exists:
            - If FORCE_DEL_WORKFLOW_STATE_KEY is True, delete graph state and workflow state
            - Otherwise, raise WORKFLOW_STATE_INVALID exception
        
        Args:
            session (BaseSession): The session for the workflow.
            inputs (InteractiveInput): The input for the workflow execution.
        """
        workflow_id = session.workflow_id()
        session_logger.info(
            "Workflow checkpoint restore initiated",
            event_type=LogEventType.CHECKPOINT_RESTORE,
            session_id=session.session_id(),
            workflow_id=workflow_id,
            metadata={"operation": "pre_execute", "storage_type": "persistence"}
        )
        if isinstance(inputs, InteractiveInput):
            # 修复6：交互恢复（InteractiveInput）必须有可恢复的 checkpoint，
            # 否则图从 start 全新起跑并难定位崩溃。校验逻辑下沉为基类共享方法
            # （validate_interactive_resume），InMemory/Redis 后端统一接入。
            await self.validate_interactive_resume(
                session, self._workflow_storage, self._graph_state, "persistence"
            )
            await self._workflow_storage.recover(session, inputs)
        else:
            # Check if workflow state exists
            if not await self._workflow_storage.exists(session):
                return

            # If FORCE_DEL_WORKFLOW_STATE_KEY is enabled, delete the state
            if session.config().get_env(FORCE_DEL_WORKFLOW_STATE_KEY, False):
                workflow_id = session.workflow_id()
                if workflow_id is None:
                    session_logger.warning(
                        "Workflow ID is None during state cleanup",
                        event_type=LogEventType.CHECKPOINT_ERROR,
                        session_id=session.session_id(),
                        metadata={"operation": "force_delete"}
                    )
                    return
                session_id = session.session_id()
                await self._graph_state.delete(session_id, workflow_id)
                await self._workflow_storage.clear(workflow_id, session_id)
                session_logger.info(
                    "Workflow state force deleted",
                    event_type=LogEventType.CHECKPOINT_CLEAR,
                    session_id=session_id,
                    workflow_id=workflow_id,
                    metadata={"reason": "force_delete", "storage_type": "persistence"}
                )
            else:
                # Raise exception if state exists but cleanup is disabled
                raise build_error(
                    StatusCode.CHECKPOINTER_PRE_WORKFLOW_EXECUTION_ERROR,
                    workflow=workflow_id,
                    reason=WORKFLOW_STATE_CLEANUP_DISABLED_REASON
                )

    async def post_workflow_execute(self, session: BaseSession, result, exception):
        """Handle workflow execution completion."""
        workflow_id = session.workflow_id()
        session_id = session.session_id()

        if exception is not None:
            session_logger.info(
                "Workflow checkpoint save on exception",
                event_type=LogEventType.CHECKPOINT_SAVE,
                session_id=session_id,
                workflow_id=workflow_id,
                metadata={"reason": "exception", "storage_type": "persistence"}
            )
            await self._workflow_storage.save(session)
            raise exception

        if result.get(TASK_STATUS_INTERRUPT) is None:
            session_logger.info(
                "Workflow checkpoint cleared on completion",
                event_type=LogEventType.CHECKPOINT_CLEAR,
                session_id=session_id,
                workflow_id=workflow_id,
                metadata={"reason": "workflow_completed", "storage_type": "persistence"}
            )
            await self._graph_state.delete(session_id, workflow_id)
            await self._workflow_storage.clear(workflow_id, session_id)
        else:
            session_logger.info(
                "Workflow checkpoint save on interrupt",
                event_type=LogEventType.CHECKPOINT_SAVE,
                session_id=session_id,
                workflow_id=workflow_id,
                metadata={"reason": "interaction_required", "storage_type": "persistence"}
            )
            await self._workflow_storage.save(session)

    async def session_exists(self, session_id: str) -> bool:
        """
        Check if a session exists in KV store.
        
        Args:
            session_id (str): The session ID to check.
        
        Returns:
            bool: True if the session exists (has associated keys), False otherwise.
        """
        if self._kv_store is None:
            return False

        # Check if any keys exist with the session_id prefix. The prefix is
        # compiled into a LIKE pattern by the KV store, so filter exactly:
        # ``_`` / ``%`` in a session id would otherwise match other sessions.
        prefix = f"{session_id}:"
        keys = await self._kv_store.get_by_prefix(prefix)
        return any(key.startswith(prefix) for key in keys)

    async def release(self, session_id: str, agent_id: Optional[str] = None):
        """
        Release resources for a session, optionally for a specific agent.
        
        Args:
            session_id (str): The session ID to release resources for.
            agent_id (str, optional): If provided, only release resources for this specific agent.
        """
        if self._kv_store is None:
            session_logger.warning(
                "Cannot release resources: KV store is None",
                event_type=LogEventType.CHECKPOINT_ERROR,
                session_id=session_id,
                metadata={"operation": "release"}
            )
            return

        if agent_id is not None:
            session_logger.info(
                "Agent checkpoint cleared",
                event_type=LogEventType.CHECKPOINT_CLEAR,
                session_id=session_id,
                agent_id=agent_id,
                metadata={"operation": "release", "storage_type": "persistence"}
            )
            await self._agent_storage.clear(agent_id, session_id)
            await self._step_storage.clear(session_id, agent_id)
        else:
            session_logger.info(
                "Session cleared",
                event_type=LogEventType.CHECKPOINT_CLEAR,
                session_id=session_id,
                metadata={"operation": "release_all", "storage_type": "persistence"}
            )
            # Delete all keys matching the session prefix. Filtered in Python:
            # ``delete_by_prefix`` compiles the prefix into a LIKE pattern, so a
            # session id containing ``_`` or ``%`` would also wipe other sessions.
            prefix = f"{session_id}:"
            keys = await self._kv_store.get_by_prefix(prefix)
            exact = [key for key in sorted(keys) if key.startswith(prefix)]
            if exact:
                await self._kv_store.batch_delete(exact)
            self._step_storage.forget_session(session_id)
            session_logger.debug(
                "All session resources released",
                event_type=LogEventType.CHECKPOINT_CLEAR,
                session_id=session_id,
                metadata={"storage_type": "persistence"}
            )

    def graph_store(self) -> Store:
        """Return the graph store instance."""
        return self._graph_state

    async def save_agent_step(
        self,
        session: BaseSession,
        iteration: int,
        query: str = "",
        final: bool = False,
    ) -> None:
        await self._step_storage.append(
            session,
            kind="final" if final else "step",
            iteration=iteration,
            query=query,
        )

    def begin_agent_steps(self, session: BaseSession) -> StepResume | None:
        return self._step_storage.begin(session)

    def peek_agent_step_resume(self, session: BaseSession) -> StepResume | None:
        return self._step_storage.peek_resume(session)

    async def end_agent_steps(self, session: BaseSession, interrupted: bool) -> None:
        await self._step_storage.end(session, interrupted=interrupted)

    def settle_agent_steps(self, session: BaseSession) -> None:
        self._step_storage.settle(session)

    def forget_agent_steps(self, session_id: str) -> None:
        """Drop idle in-memory step baselines without deleting durable KV records.

        Refuses tracks that are still ``active`` / ``resume_pending`` /
        ``interrupted`` so ``post_agent_execute`` can still observe
        ``has_records`` and clear step keys after merging the blob.
        """
        self._step_storage.forget_session(session_id, force=False)


def _enable_sqlite_wal(engine: AsyncEngine) -> None:
    """
    Enable WAL mode on SQLite to reduce 'database is locked' under concurrency.

    WAL allows one writer and concurrent readers. Listens for sync_engine connect
    and runs PRAGMA journal_mode=WAL on each new connection.
    """
    @event.listens_for(engine.sync_engine, "connect")
    def _set_sqlite_pragma(dbapi_conn, connection_record):
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.close()


def _enable_sqlite_full_sync(engine: AsyncEngine) -> None:
    """Make SQLite commits durable before ``set`` returns.

    SQLite's default ``synchronous=FULL`` is not something the step checkpoint
    can rely on across builds, and WAL mode does not change the requirement:
    a step record must be on disk (fsynced), not merely in the OS cache, before
    the round counts as complete. Set explicitly on every new connection.
    """
    @event.listens_for(engine.sync_engine, "connect")
    def _set_sqlite_full_sync(dbapi_conn, connection_record):
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA synchronous=FULL")
        cursor.close()


async def _commit_durability_issue(engine: AsyncEngine) -> str | None:
    """Describe why a server-side database may lose committed rows, if it can.

    SQLite is configured by this provider (both its own engine and a
    host-supplied one), so it is not checked here. MySQL and PostgreSQL are
    owned by the host: their durability depends on a global setting a DBA
    controls, so this only reports a problem and never changes server
    configuration.

    Returns:
        A human-readable issue, or None when commits are durable or the
        dialect needs no check.
    """
    dialect = getattr(getattr(engine, "dialect", None), "name", "")
    try:
        if dialect == "mysql":
            async with engine.connect() as conn:
                value = (await conn.execute(text("SELECT @@innodb_flush_log_at_trx_commit"))).scalar()
            if str(value).strip() != "1":
                return (
                    f"innodb_flush_log_at_trx_commit={value}, committed step records "
                    "may be lost on power failure"
                )
            return None
        if dialect == "postgresql":
            async with engine.connect() as conn:
                value = (await conn.execute(text("SHOW synchronous_commit"))).scalar()
            if str(value).strip().lower() not in ("on", "local"):
                return (
                    f"synchronous_commit={value}, committed step records "
                    "may be lost on power failure"
                )
            return None
    except Exception as exc:
        return f"cannot read commit durability setting: {exc}"
    return None


@CheckpointerFactory.register("persistence")
class PersistenceCheckpointerProvider(CheckpointerProvider):
    """
    Provider for creating persistence-based checkpointers.
    
    Configuration format:
        {
            "db_type": "sqlite" | "shelve",  # Optional: Type of storage backend (default: "sqlite")
            "db_path": "checkpointer.db",     # Optional: Path to database file
            "db_client": AsyncEngine,         # Optional: Pre-configured database engine
            "db_timeout": 30,                 # Optional: SQLite lock wait seconds (default: 30)
            "db_enable_wal": True,            # Optional: Enable SQLite WAL mode (default: True)
            "serializer": "pickle" | "json",  # Optional: Serializer name or Serializer instance (default: "pickle")
        }
    """

    async def create(self, conf: dict) -> Checkpointer:
        """
        Create a PersistenceCheckpointer instance.
        
        Args:
            conf (dict): Configuration dictionary with optional keys:
                - 'db_type': Type of storage backend ("sqlite" or "shelve", default: "sqlite")
                - 'db_path': Path to database file (default: "checkpointer")
                - 'db_client': Pre-configured AsyncEngine instance (optional)
                - 'db_timeout': Seconds to wait when SQLite DB is locked (default: 30)
                - 'db_enable_wal': Enable SQLite WAL mode for better concurrency (default: True)
                - 'serializer': Serializer name ("pickle" or "json") or Serializer instance (default: "pickle")
        
        Returns:
            Checkpointer: A PersistenceCheckpointer instance.
        """
        db_type = conf.get("db_type", "sqlite")
        db_path = conf.get("db_path", "checkpointer")
        serializer = conf.get("serializer", "pickle")
        try:
            resolved_serde = _resolve_serializer(serializer)
        except ValueError as exc:
            raise build_error(
                StatusCode.CHECKPOINTER_CONFIG_ERROR,
                reason=f"serializer[{serializer}] is not supported: {exc}",
            ) from exc

        if db_type == "sqlite":
            db_client = conf.get("db_client")
            if db_client is not None and isinstance(db_client, AsyncEngine):
                if getattr(getattr(db_client, "dialect", None), "name", "") == "sqlite":
                    # A host-supplied SQLite engine must meet the same
                    # "set() returned means fsynced" premise as our own.
                    _enable_sqlite_full_sync(db_client)
                issue = await _commit_durability_issue(db_client)
                if issue:
                    session_logger.warning(
                        "Checkpoint database does not guarantee durable commits: %s",
                        issue,
                        event_type=LogEventType.CHECKPOINT_ERROR,
                        metadata={"operation": "durability_check", "storage_type": "persistence"},
                    )
                kv_store = DbBasedKVStore(db_client)
            else:
                if not db_path.endswith(".db"):
                    db_path = f"{db_path}.db"
                # Ensure parent directory exists; SQLite cannot create it.
                if db_path and not db_path.strip().startswith(":memory:"):
                    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
                # Timeout (seconds) to wait when DB is locked; reduces OperationalError.
                db_timeout = conf.get("db_timeout", 30)
                engine = create_async_engine(
                    f"sqlite+aiosqlite:///{db_path}",
                    connect_args={"timeout": db_timeout},
                )
                # Enable WAL mode if configured (default: True)
                if conf.get("db_enable_wal", True):
                    _enable_sqlite_wal(engine)
                # Step records must be fsynced before the round counts as done.
                _enable_sqlite_full_sync(engine)
                kv_store = DbBasedKVStore(engine)
        elif db_type == "shelve":
            if db_path.endswith(".db"):
                db_path = db_path.removesuffix(".db")
            kv_store = ShelveStore(db_path)
        else:
            raise build_error(StatusCode.CHECKPOINTER_CONFIG_ERROR, reason=f"db type[{db_type}] is not supported")
        return PersistenceCheckpointer(kv_store, serializer=resolved_serde)
