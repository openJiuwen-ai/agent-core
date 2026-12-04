# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared conversations on an existing KV provider, outside checkpoint namespaces.

A record is a small header at ``conversation/<session>/<conversation>`` plus
chunks at ``<header key>/<record>.<generation>/<index>``. A save that only adds
messages writes one chunk and then the header; a save that changes earlier
messages rewrites the record as the next generation. The header is written
last, so a reader never follows a chunk that the header does not count, and a
write interrupted before it leaves a chunk the next write of that index replaces.
"""
import base64
import uuid
from typing import Any
from urllib.parse import quote

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import BaseError, build_error
from openjiuwen.core.common.logging import session_logger
from openjiuwen.core.context_engine.schema.conversation import (
    ConversationKey, ConversationSnapshot, ConversationUpdate, ConversationVersion,
)
from openjiuwen.core.foundation.llm import BaseMessage
from openjiuwen.core.foundation.store.base_kv_store import BaseKVStore
from openjiuwen.core.graph.store import create_serializer

FORMAT_VERSION = 2
# A generation holding this many chunks is rewritten at the next save, so a full
# read never decodes more chunks than this.
MAX_CHUNKS = 64
_HEADER_FIELDS = frozenset({"schema_version", "record", "generation", "chunks", "messages"})
_SNAPSHOT_FIELDS = frozenset({"schema_version", "messages", "offload_messages"})
_CHUNK_FIELDS = frozenset({"messages", "offload_messages"})


def _invalid(message: str = "invalid conversation record") -> BaseError:
    return build_error(StatusCode.CONTEXT_MESSAGE_INVALID, error_msg=message)


def _check_batches(messages: Any, offload_messages: Any) -> None:
    """Check message types only; handle references are checked by whoever holds the whole record."""
    if not isinstance(messages, list) or not isinstance(offload_messages, dict):
        raise _invalid("conversation messages must be BaseMessage lists")
    for handle, batch in offload_messages.items():
        if not isinstance(handle, str) or not handle:
            raise _invalid("invalid offload handle")
        if not isinstance(batch, list) or any(not isinstance(message, BaseMessage) for message in batch):
            raise _invalid("conversation messages must be BaseMessage lists")
    if any(not isinstance(message, BaseMessage) for message in messages):
        raise _invalid("conversation messages must be BaseMessage lists")


class KVSessionConversationStore:
    def __init__(self, kv_store: BaseKVStore) -> None:
        self._kv_store = kv_store
        self._serde = create_serializer("pickle")

    @staticmethod
    def _storage_key(key: ConversationKey) -> str:
        # No literal ':' means executor release('<session_id>:') cannot match,
        # even when a Session itself is named 'conversation' or contains ':'.
        return f"conversation/{quote(key.session_id, safe='')}/{quote(key.conversation_id, safe='')}"

    @classmethod
    def _chunk_prefix(cls, key: ConversationKey, record: str, generation: int) -> str:
        return f"{cls._storage_key(key)}/{record}.{generation}/"

    def _dumps(self, value: Any) -> str:
        try:
            # Serialising is the copy; callers serialise before their first await.
            dump_type, blob = self._serde.dumps_typed(value)
            # A text envelope works for both ordinary and exclusive KV writes.
            return dump_type + ":" + base64.b64encode(blob).decode("ascii")
        except Exception as exc:
            raise build_error(
                StatusCode.CONTEXT_EXECUTION_ERROR, error_msg="conversation encoding failed", cause=exc,
            ) from exc

    def _loads(self, blob: str | bytes) -> Any:
        if isinstance(blob, bytes):
            blob = blob.decode("ascii")
        dump_type, payload = blob.split(":", 1)
        return self._serde.loads_typed((dump_type, base64.b64decode(payload, validate=True)))

    def _encode(self, snapshot: ConversationSnapshot) -> str:
        """Encode a whole snapshot in the earlier single-entry format, which is still read."""
        return self._dumps(snapshot.to_state(copy=False))

    @staticmethod
    def _header(state: Any) -> dict | None:
        if not isinstance(state, dict) or set(state) != _HEADER_FIELDS or state["schema_version"] != FORMAT_VERSION:
            return None
        record, generation, chunks, messages = (state[name] for name in ("record", "generation", "chunks", "messages"))
        if not isinstance(record, str) or not record or any(
                type(value) is not int or value < 0 for value in (generation, chunks, messages)):
            raise _invalid()
        return state

    @staticmethod
    def _version(header: dict) -> ConversationVersion:
        return ConversationVersion(record=header["record"], generation=header["generation"],
                                   chunks=header["chunks"], messages=header["messages"],
                                   appendable=header["chunks"] < MAX_CHUNKS)

    async def _read_entry(self, key: ConversationKey) -> tuple[ConversationSnapshot | None, dict | None]:
        """Return ``(snapshot, None)`` for an earlier single-entry record or ``(None, header)``."""
        try:
            blob = await self._kv_store.get(self._storage_key(key))
        except Exception as exc:
            raise build_error(
                StatusCode.CONTEXT_EXECUTION_ERROR, error_msg="conversation read failed", cause=exc,
            ) from exc
        if blob is None:
            raise build_error(
                StatusCode.CONTEXT_CONVERSATION_NOT_FOUND, error_msg="conversation record does not exist",
            )
        try:
            state = self._loads(blob)
            header = self._header(state)
            if header is not None:
                return None, header
            if not isinstance(state, dict) or set(state) != _SNAPSHOT_FIELDS:
                raise _invalid()
            snapshot = ConversationSnapshot(**state)
            snapshot.to_state(copy=False)  # validation only
            return snapshot, None
        except BaseError:
            raise
        except Exception as exc:
            raise build_error(
                StatusCode.CONTEXT_MESSAGE_INVALID, error_msg="invalid conversation encoding", cause=exc,
            ) from exc

    async def _read_chunks(
        self, key: ConversationKey, header: dict, start: int,
    ) -> tuple[list[BaseMessage], dict[str, list[BaseMessage]]]:
        if start >= header["chunks"]:
            return [], {}
        prefix = self._chunk_prefix(key, header["record"], header["generation"])
        try:
            blobs = await self._kv_store.mget([prefix + str(index) for index in range(start, header["chunks"])])
        except Exception as exc:
            raise build_error(
                StatusCode.CONTEXT_EXECUTION_ERROR, error_msg="conversation read failed", cause=exc,
            ) from exc
        messages, offload_messages = [], {}
        try:
            for blob in blobs:
                if blob is None:
                    raise _invalid("conversation record is incomplete")
                chunk = self._loads(blob)
                if not isinstance(chunk, dict) or set(chunk) != _CHUNK_FIELDS:
                    raise _invalid()
                _check_batches(chunk["messages"], chunk["offload_messages"])
                messages.extend(chunk["messages"])
                offload_messages.update(chunk["offload_messages"])
        except BaseError:
            raise
        except Exception as exc:
            raise build_error(
                StatusCode.CONTEXT_MESSAGE_INVALID, error_msg="invalid conversation encoding", cause=exc,
            ) from exc
        return messages, offload_messages

    async def create(self, key: ConversationKey) -> ConversationSnapshot:
        """Create once, preserving an existing record, including corrupt records."""
        try:
            storage_key = self._storage_key(key)
            if await self._kv_store.get(storage_key) is None:
                header = {"schema_version": FORMAT_VERSION, "record": uuid.uuid4().hex,
                          "generation": 0, "chunks": 0, "messages": 0}
                await self._kv_store.exclusive_set(storage_key, self._dumps(header))
        except Exception as exc:
            raise build_error(
                StatusCode.CONTEXT_EXECUTION_ERROR, error_msg="conversation creation failed", cause=exc,
            ) from exc
        return await self.read(key)

    async def read(self, key: ConversationKey) -> ConversationSnapshot:
        update = await self.read_since(key, None)
        return ConversationSnapshot(messages=update.messages, offload_messages=update.offload_messages)

    async def read_since(self, key: ConversationKey, version: ConversationVersion | None) -> ConversationUpdate:
        """Return the messages appended after ``version``, or the whole record.

        The whole record comes back when ``version`` is None, belongs to another
        creation or generation of the record, or the record is in the earlier
        single-entry format.
        """
        snapshot, header = await self._read_entry(key)
        if snapshot is not None:
            return ConversationUpdate(version=None, messages=snapshot.messages,
                                      offload_messages=snapshot.offload_messages, complete=True)
        current = self._version(header)
        continues = (version is not None and version.record == current.record
                     and version.generation == current.generation
                     and version.chunks <= current.chunks and version.messages <= current.messages)
        messages, offload_messages = await self._read_chunks(key, header, version.chunks if continues else 0)
        if len(messages) != current.messages - (version.messages if continues else 0):
            raise _invalid("conversation record is incomplete")
        if not continues:
            ConversationSnapshot(messages=messages, offload_messages=offload_messages).to_state(copy=False)
        return ConversationUpdate(version=current, messages=messages, offload_messages=offload_messages,
                                  complete=not continues)

    async def commit(self, key: ConversationKey, snapshot: ConversationSnapshot) -> ConversationVersion:
        """Replace the whole record as its next generation; caller excludes other operations.

        Only a missing record is refused: a commit must not create one. The stored
        messages are not decoded, only the small header that says where to write.
        """
        state = snapshot.to_state(copy=False)
        has_content = bool(state["messages"] or state["offload_messages"])
        chunk = self._dumps({"messages": state["messages"], "offload_messages": state["offload_messages"]})
        storage_key = self._storage_key(key)
        try:
            blob = await self._kv_store.get(storage_key)
        except Exception as exc:
            raise build_error(
                StatusCode.CONTEXT_EXECUTION_ERROR, error_msg="conversation commit failed", cause=exc,
            ) from exc
        if blob is None:
            raise build_error(
                StatusCode.CONTEXT_CONVERSATION_NOT_FOUND, error_msg="conversation record does not exist",
            )
        try:
            previous = self._header(self._loads(blob))
        except Exception:  # an earlier format or an unreadable entry is replaced, as before
            previous = None
        record = previous["record"] if previous else uuid.uuid4().hex
        generation = previous["generation"] + 1 if previous else 1
        header = {"schema_version": FORMAT_VERSION, "record": record, "generation": generation,
                  "chunks": 1 if has_content else 0, "messages": len(state["messages"])}
        try:
            if has_content:
                await self._kv_store.set(self._chunk_prefix(key, record, generation) + "0", chunk)
            await self._kv_store.set(storage_key, self._dumps(header))
        except Exception as exc:
            raise build_error(
                StatusCode.CONTEXT_EXECUTION_ERROR, error_msg="conversation commit failed", cause=exc,
            ) from exc
        if previous is not None and previous["chunks"]:
            try:
                await self._kv_store.delete_by_prefix(self._chunk_prefix(key, record, previous["generation"]))
            except Exception as exc:  # leaves unused keys only; the header no longer counts them
                session_logger.warning("conversation chunks of generation %s were not removed: %s",
                                       previous["generation"], exc)
        return self._version(header)

    async def append(
        self, key: ConversationKey, base: ConversationVersion, messages: list[BaseMessage],
        offload_messages: dict[str, list[BaseMessage]],
    ) -> ConversationVersion:
        """Add one chunk after ``base``, refusing a record that moved on since the caller read it."""
        _check_batches(messages, offload_messages)
        chunk = self._dumps({"messages": messages, "offload_messages": offload_messages})
        snapshot, header = await self._read_entry(key)
        current = None if snapshot is not None else self._version(header)
        if current is None or not current.same_state(base):
            raise build_error(
                StatusCode.CONTEXT_EXECUTION_ERROR, error_msg="conversation record changed since it was loaded",
            )
        if not current.appendable:
            raise build_error(
                StatusCode.CONTEXT_EXECUTION_ERROR, error_msg="conversation record must be rewritten before appending",
            )
        updated = {**header, "chunks": header["chunks"] + 1, "messages": header["messages"] + len(messages)}
        try:
            await self._kv_store.set(
                self._chunk_prefix(key, header["record"], header["generation"]) + str(header["chunks"]), chunk,
            )
            await self._kv_store.set(self._storage_key(key), self._dumps(updated))
        except Exception as exc:
            raise build_error(
                StatusCode.CONTEXT_EXECUTION_ERROR, error_msg="conversation commit failed", cause=exc,
            ) from exc
        return self._version(updated)
