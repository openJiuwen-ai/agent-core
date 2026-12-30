# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Operation records, rounds, plans and pending notes over a ``BaseKVStore``.

New records share one KV database. Each owner's digest forms a deletion boundary.
Round and operation numbers are local to the DeepAgent session within that owner.
The opaque plan id carries its owner's digest so resolving a confirmation needs
no global plan index.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from typing import TypeVar

from pydantic import BaseModel

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import build_error
from openjiuwen.core.foundation.store.base_kv_store import BaseKVStore
from openjiuwen.core.foundation.store.kv.db_based_kv_store import DbBasedKVStore
from openjiuwen.harness.revert.manifest import ManifestRecord
from openjiuwen.harness.revert.models import SCHEMA_VERSION, OperationRecord, RoundRecord, RevertPlan

_PREFIX = "revert"
_RecordT = TypeVar("_RecordT", bound=BaseModel)


def owner_key(session_id: str) -> str:
    """Filesystem- and SQL-prefix-safe identity, including for ids containing SQL wildcards."""
    return hashlib.sha256(session_id.encode("utf-8")).hexdigest()


def _note_id(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _text(raw: str | bytes | None) -> str | None:
    return raw.decode() if isinstance(raw, bytes) else raw


def _load(model: type[_RecordT], raw: str | bytes | None) -> _RecordT | None:
    if raw is None:
        return None
    record = model.model_validate_json(raw)
    version = getattr(record, "schema_version", SCHEMA_VERSION)
    if version != SCHEMA_VERSION:
        raise build_error(
            StatusCode.DEEPAGENT_RUNTIME_ERROR, error_msg=f"unknown {model.__name__} schema_version {version}",
        )
    return record


class RevertStore:
    def __init__(self, kv_store: BaseKVStore, storage_owner: str | None = None):
        self._kv = kv_store
        self._owner = storage_owner or None

    def _session(self, session_id: str) -> str:
        return f"{_PREFIX}:{owner_key(self._owner or session_id)}:session:{owner_key(session_id)}"

    async def bind_records(self, session_id: str) -> None:
        await self._kv.set(f"{_PREFIX}:{owner_key(self._owner or session_id)}:records_id", session_id)

    async def records_id(self, owner: str) -> str | None:
        return _text(await self._kv.get(f"{_PREFIX}:{owner_key(owner)}:records_id"))

    def new_plan_id(self, session_id: str) -> str:
        return f"{owner_key(self._owner or session_id)}.{uuid.uuid4().hex}"

    async def _next(self, key: str) -> int:
        if isinstance(self._kv, DbBasedKVStore):
            return await self._kv.increment(key)
        # BaseKVStore guarantees exclusive_set, even for a third-party backend.
        # Keep claims until owner deletion so a crash cannot recycle an issued ID.
        number = int(_text(await self._kv.get(key)) or 0) + 1
        while not await self._kv.exclusive_set(f"{key}:{number}", "1"):
            number += 1
        await self._kv.set(key, str(number))
        return number

    # ---------------------------------------------------------------- operations

    async def next_op_id(self, session_id: str) -> int:
        return await self._next(f"{self._session(session_id)}:op_seq")

    async def put_op(self, record: OperationRecord) -> None:
        await self._kv.set(f"{self._session(record.session_id)}:op:{record.op_id:012d}", record.model_dump_json())

    async def get_op(self, session_id: str, op_id: int) -> OperationRecord | None:
        return _load(OperationRecord, await self._kv.get(f"{self._session(session_id)}:op:{op_id:012d}"))

    async def ops(self, session_id: str) -> list[OperationRecord]:
        """Every operation of the session, oldest first."""
        raw = await self._kv.get_by_prefix(f"{self._session(session_id)}:op:")
        return [_load(OperationRecord, value) for _key, value in sorted(raw.items())]

    # -------------------------------------------------------------------- rounds

    async def next_round(self, session_id: str) -> int:
        return await self._next(f"{self._session(session_id)}:round_seq")

    async def current_round(self, session_id: str) -> int:
        key = f"{self._session(session_id)}:round_seq"
        number = int(_text(await self._kv.get(key)) or 0)
        if not isinstance(self._kv, DbBasedKVStore):
            # Concurrent hint writes may finish out of order, or one may be cancelled.
            while await self._kv.exists(f"{key}:{number + 1}"):
                number += 1
        return number

    async def put_round(self, record: RoundRecord) -> None:
        await self._kv.set(f"{self._session(record.session_id)}:round:{record.round:06d}", record.model_dump_json())

    async def get_round(self, session_id: str, number: int) -> RoundRecord | None:
        return _load(RoundRecord, await self._kv.get(f"{self._session(session_id)}:round:{number:06d}"))

    async def rounds(self, session_id: str) -> list[RoundRecord]:
        raw = await self._kv.get_by_prefix(f"{self._session(session_id)}:round:")
        return [_load(RoundRecord, value) for _key, value in sorted(raw.items())]

    # --------------------------------------------------------------------- notes

    async def add_note(self, session_id: str, note: str, note_id: str | None = None) -> None:
        """Queue a note for the model; ``note_id`` marks it in the context, by default a digest of the text.

        Each note lands on its own key (sequence-allocated like ops and rounds), so
        concurrent writers never overwrite each other through a whole-list rewrite.
        """
        seq = await self._next(f"{self._session(session_id)}:note_seq")
        entry = {"id": note_id or _note_id(note), "text": note}
        await self._kv.set(f"{self._session(session_id)}:note:{seq:012d}", json.dumps(entry, ensure_ascii=False))

    async def pending_notes(self, session_id: str) -> list[tuple[str, str]]:
        """Notes not yet saved in the session's context, oldest first, as ``(id, text)``. Reading keeps them."""
        # Layout before per-note keys: one list value per session, where concurrent
        # writers overwrote each other. Those notes are strictly older than any
        # per-note key, so they come first to keep the oldest-first contract.
        entries: list[tuple[str, str]] = []
        legacy = json.loads(_text(await self._kv.get(f"{self._session(session_id)}:notes")) or "[]")
        entries.extend((entry["id"], entry["text"]) if isinstance(entry, dict) else (_note_id(entry), entry)
                       for entry in legacy)
        raw_map = await self._kv.get_by_prefix(f"{self._session(session_id)}:note:")
        for _key, value in sorted(raw_map.items()):
            entry = json.loads(_text(value))
            entries.append((entry["id"], entry["text"]))
        return entries

    async def ack_notes(self, session_id: str, note_ids: set[str]) -> None:
        """Drop the notes now saved in the session's context; notes queued since stay."""
        raw_map = await self._kv.get_by_prefix(f"{self._session(session_id)}:note:")
        for key, value in raw_map.items():
            entry = json.loads(_text(value))
            if entry["id"] in note_ids:
                await self._kv.delete(key)
        legacy_key = f"{self._session(session_id)}:notes"
        legacy = json.loads(_text(await self._kv.get(legacy_key)) or "[]")
        if legacy:
            left = [entry for entry in legacy
                    if (entry["id"] if isinstance(entry, dict) else _note_id(entry)) not in note_ids]
            if left:
                await self._kv.set(legacy_key, json.dumps(left, ensure_ascii=False))
            else:
                await self._kv.delete(legacy_key)

    # --------------------------------------------------------------------- plans

    async def put_plan(self, plan: RevertPlan) -> None:
        owner = owner_key(self._owner or plan.session_id)
        await self._kv.set(f"{_PREFIX}:{owner}:plan:{plan.plan_id}", plan.model_dump_json())

    async def plans(self, session_id: str) -> list[RevertPlan]:
        """Every plan kept for the session's owner."""
        raw = await self._kv.get_by_prefix(f"{_PREFIX}:{owner_key(self._owner or session_id)}:plan:")
        plans = (_load(RevertPlan, value) for value in raw.values())
        return [plan for plan in plans if plan is not None]

    async def get_plan(self, plan_id: str) -> RevertPlan | None:
        owner, _, token = plan_id.partition(".")
        if len(owner) != 64 or len(token) != 32:
            return None
        if self._owner and owner != owner_key(self._owner):
            return None
        return _load(RevertPlan, await self._kv.get(f"{_PREFIX}:{owner}:plan:{plan_id}"))

    # ----------------------------------------------------------------- workspace

    async def get_baseline(self, session_id: str, workspace_key: str) -> ManifestRecord | None:
        raw = await self._kv.get(f"{self._session(session_id)}:workspace:{workspace_key}:baseline")
        return ManifestRecord.from_json(raw) if raw is not None else None

    async def put_baseline(self, session_id: str, workspace_key: str, record: ManifestRecord) -> None:
        await self._kv.set(f"{self._session(session_id)}:workspace:{workspace_key}:baseline", record.to_json())

    async def delete_session(self, session_id: str) -> None:
        """Purge the host owner's namespace, including every Core session under it."""
        if self._owner is not None and session_id != self._owner:
            raise build_error(
                StatusCode.DEEPAGENT_INPUT_PARAM_ERROR,
                error_msg=f"expected the storage owner {self._owner}, got {session_id}",
            )
        await self._kv.delete_by_prefix(f"{_PREFIX}:{owner_key(session_id)}:")
