# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.

import asyncio
import base64
import json
import math
import time
from typing import (
    Dict,
    List,
    Optional,
)

from sqlalchemy import (
    BigInteger,
    Column,
    String,
    Text,
    cast,
    delete,
    select,
)
from sqlalchemy.dialects.mysql import LONGTEXT
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
)
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.schema import CreateTable

from openjiuwen.core.foundation.store.base_kv_store import (
    BasedKVStorePipeline,
    BaseKVStore,
)

EXCLUSIVE_EXPIRY_KEY = "exclusive_expiry"
EXCLUSIVE_VALUE_KEY = "exclusive_value"
EXCLUSIVE_VALUE_TYPE_KEY = "exclusive_value_type"
_EXCLUSIVE_TYPE_BYTES = "bytes"
_EXCLUSIVE_TYPE_STR = "str"


def _blocks_exclusive_takeover(stored_expiry: object, now: float) -> bool:
    """Whether a stored value blocks an exclusive_set takeover of the key.

    A key last written via plain set() carries no valid envelope, and
    json.loads also parses the non-standard NaN/Infinity constants into
    floats: those values mean "refuse takeover" rather than "expired and
    free". A finite, non-bool expiry still in the future means the
    exclusive lock is held and the takeover is refused. Huge ints stay on
    the plain comparison (always in the future, refused) so the conversion
    cannot overflow.
    """
    if isinstance(stored_expiry, bool) or not isinstance(stored_expiry, (int, float)):
        return True
    if isinstance(stored_expiry, float) and not math.isfinite(stored_expiry):
        return True
    return stored_expiry > now


class Base(DeclarativeBase):
    pass


class KVStoreTable(Base):
    __tablename__ = "kv_store"
    key = Column(String(255), primary_key=True)
    # Values are often far larger than 4096 characters (an agent checkpoint is
    # tens to hundreds of KB). SQLite ignores VARCHAR lengths; PostgreSQL and
    # MySQL enforce them, and MySQL TEXT stops at 64 KB.
    value = Column(Text().with_variant(LONGTEXT(), "mysql"), nullable=False)


class DbBasedKVStore(BaseKVStore):
    _BYTES_PREFIX = "__BYTES__:"

    def __init__(self, engine: AsyncEngine):
        self.engine = engine
        self.async_session = async_sessionmaker(
            self.engine, expire_on_commit=False,
            class_=AsyncSession
        )
        self._table_created = False
        self._lock = asyncio.Lock()

    def _get_upsert_stmt(self, key: str, value: str, *, update_value=None):
        dialect_name = self.engine.dialect.name
        if update_value is None:
            update_value = value

        if dialect_name == "mysql":
            stmt = (
                mysql_insert(KVStoreTable)
                .values(key=key, value=value)
                .on_duplicate_key_update(value=update_value)
            )
        else:
            insert = postgresql_insert if dialect_name == "postgresql" else sqlite_insert
            stmt = (
                insert(KVStoreTable)
                .values(key=key, value=value)
                .on_conflict_do_update(
                    index_elements=["key"],
                    set_={"value": update_value}
                )
            )
        return stmt

    def _encode_value(self, value: str | bytes) -> str:
        """Encode value to string for database storage."""
        if isinstance(value, bytes):
            return self._BYTES_PREFIX + base64.b64encode(value).decode('utf-8')
        return value

    def _decode_value(self, value: str) -> str | bytes:
        """Decode value from database storage."""
        if value.startswith(self._BYTES_PREFIX):
            encoded = value[len(self._BYTES_PREFIX):]
            return base64.b64decode(encoded)
        return value

    def _unwrap_stored_value(self, raw: str | bytes) -> str | bytes:
        """Return the caller-facing value for a stored payload.

        Mirrors get()'s exclusive-envelope handling so bulk reads (mget,
        get_by_prefix, pipeline) match single-key reads: exclusive_set
        stores a JSON envelope {EXCLUSIVE_VALUE_KEY, EXCLUSIVE_EXPIRY_KEY,
        EXCLUSIVE_VALUE_TYPE_KEY} whose inner value is decoded per the
        stored type marker, so bytes round-trip like the single-key path."""
        try:
            result_dict = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return self._decode_value(raw)
        if isinstance(result_dict, dict) and EXCLUSIVE_EXPIRY_KEY in result_dict:
            return self._decode_exclusive_value(result_dict)
        return self._decode_value(raw)

    async def set(self, key: str, value: str | bytes):
        await self._create_table_if_not_exist()
        encoded_value = self._encode_value(value)
        async with self.async_session() as session:
            async with session.begin():
                stmt = self._get_upsert_stmt(key, encoded_value)
                await session.execute(stmt)

    async def increment(self, key: str) -> int:
        """Increment a decimal counter atomically, starting at one when absent."""
        await self._create_table_if_not_exist()
        new_value = cast(cast(KVStoreTable.value, BigInteger) + 1, String(32))
        stmt = self._get_upsert_stmt(key, "1", update_value=new_value)
        async with self.async_session.begin() as session:
            if self.engine.dialect.insert_returning:
                value = await session.scalar(stmt.returning(KVStoreTable.value))
            else:
                # The upsert holds the row lock until this transaction commits.
                await session.execute(stmt)
                value = await session.scalar(select(KVStoreTable.value).where(KVStoreTable.key == key))
            return int(value)

    async def exclusive_set(
            self, key: str, value: str | bytes, expiry: Optional[int] = None
    ) -> bool:
        await self._create_table_if_not_exist()
        now = time.time()
        async with self.async_session() as session:
            async with session.begin():
                stmt = select(KVStoreTable).where(
                    KVStoreTable.key == key
                )
                row = (await session.execute(stmt)).scalar_one_or_none()
                if row is not None:
                    try:
                        data = json.loads(row.value)
                    except json.JSONDecodeError:
                        return False
                    if not isinstance(data, dict):
                        # The key was last written via set() with a plain JSON
                        # scalar/array: it holds no exclusive-expiry envelope.
                        return False
                    old_expire = data.get(EXCLUSIVE_EXPIRY_KEY)
                    if _blocks_exclusive_takeover(old_expire, now):
                        # The stored expiry is missing, not a number, or not
                        # finite (no valid envelope), or the exclusive lock is
                        # still held: refuse the takeover instead of raising
                        # on the comparison.
                        return False
                expire_at = now + expiry if expiry else None
                encoded_value = self._encode_value(value)
                value_type = _EXCLUSIVE_TYPE_BYTES if isinstance(value, bytes) else _EXCLUSIVE_TYPE_STR
                val = json.dumps(
                    {
                        EXCLUSIVE_VALUE_KEY: encoded_value,
                        EXCLUSIVE_EXPIRY_KEY: expire_at,
                        EXCLUSIVE_VALUE_TYPE_KEY: value_type,
                    }
                )
                stmt = self._get_upsert_stmt(key, val)
                await session.execute(stmt)
                return True

    def _decode_exclusive_value(self, result_dict: dict) -> str | bytes:
        raw_value = result_dict.get(EXCLUSIVE_VALUE_KEY, "")
        if not isinstance(raw_value, str):
            return raw_value
        if result_dict.get(EXCLUSIVE_VALUE_TYPE_KEY) == _EXCLUSIVE_TYPE_BYTES:
            return self._decode_value(raw_value)
        # Preserve literal strings for explicit str entries and legacy untagged envelopes.
        return raw_value

    async def get(self, key: str) -> str | bytes | None:
        await self._create_table_if_not_exist()
        async with self.async_session() as session:
            stmt = select(KVStoreTable).where(KVStoreTable.key == key)
            rec = (await session.execute(stmt)).scalar_one_or_none()
            if rec is None:
                return None
            return self._unwrap_stored_value(rec.value)

    async def exists(self, key: str) -> bool:
        await self._create_table_if_not_exist()
        async with self.async_session() as session:
            stmt = select(KVStoreTable).where(KVStoreTable.key == key)
            rec = (await session.execute(stmt)).scalar_one_or_none()
            return rec is not None

    async def delete(self, key: str):
        await self._create_table_if_not_exist()
        async with self.async_session() as session:
            async with session.begin():
                await session.execute(
                    delete(KVStoreTable).where(KVStoreTable.key == key)
                )

    async def get_by_prefix(self, prefix: str) -> dict[str, str | bytes]:
        await self._create_table_if_not_exist()
        async with self.async_session() as session:
            stmt = select(KVStoreTable).where(
                KVStoreTable.key.startswith(prefix)
            )
            rows = (await session.execute(stmt)).scalars().all()
            result: Dict[str, str | bytes] = {}
            for rec in rows:
                result[rec.key] = self._unwrap_stored_value(rec.value)
            return result

    async def delete_by_prefix(
            self, prefix: str, batch_size: Optional[int] = None
    ):
        """
        Remove all key-value pairs whose keys start with the given prefix.

        Args:
            prefix (str): The string prefix to match against existing keys.
            batch_size (Optional[int]): Optional batch size for deletion. If None or <= 0,
                all matching keys are deleted in a single operation. Default is None.
        """
        await self._create_table_if_not_exist()
        async with self.async_session() as session:
            async with session.begin():
                if batch_size is None or batch_size <= 0:
                    # Delete all at once
                    await session.execute(
                        delete(KVStoreTable).where(
                            KVStoreTable.key.startswith(prefix)
                        )
                    )
                else:
                    # Delete in batches
                    # First, query all keys matching the prefix
                    stmt = select(KVStoreTable.key).where(
                        KVStoreTable.key.startswith(prefix)
                    )
                    rows = (await session.execute(stmt)).scalars().all()
                    keys_to_delete = list(rows)

                    # Delete in batches
                    if keys_to_delete:
                        for i in range(0, len(keys_to_delete), batch_size):
                            batch = keys_to_delete[i:i + batch_size]
                            stmt = delete(KVStoreTable).where(
                                KVStoreTable.key.in_(batch)
                            )
                            await session.execute(stmt)

    async def mget(self, keys: List[str]) -> List[str | bytes | None]:
        await self._create_table_if_not_exist()
        if not keys:
            return []
        async with self.async_session() as session:
            stmt = select(KVStoreTable).where(KVStoreTable.key.in_(keys))
            rows = (await session.execute(stmt)).scalars().all()
            lookup: Dict[str, str | bytes] = {}
            for rec in rows:
                lookup[rec.key] = self._unwrap_stored_value(rec.value)
            return [lookup.get(k) for k in keys]

    async def batch_delete(self, keys: List[str], batch_size: Optional[int] = None) -> int:
        """
        Delete a batch of keys.

        Args:
            keys (List[str]): List of keys to delete.
            batch_size (Optional[int]): Optional batch size for deletion. If None or <= 0,
                all keys are deleted in a single operation. Default is None.

        Returns:
            int: Number of keys actually deleted.
        """
        await self._create_table_if_not_exist()
        if not keys:
            return 0

        async with self.async_session() as session:
            async with session.begin():
                if batch_size is None or batch_size <= 0:
                    # Delete all at once
                    stmt = delete(KVStoreTable).where(
                        KVStoreTable.key.in_(keys)
                    )
                    result = await session.execute(stmt)
                    return result.rowcount or 0
                else:
                    # Delete in batches
                    total_deleted = 0
                    for i in range(0, len(keys), batch_size):
                        batch = keys[i:i + batch_size]
                        stmt = delete(KVStoreTable).where(
                            KVStoreTable.key.in_(batch)
                        )
                        result = await session.execute(stmt)
                        total_deleted += result.rowcount or 0
                    return total_deleted

    async def _create_table_if_not_exist(self) -> None:
        if self._table_created:
            return
        async with self._lock:
            if self._table_created:
                return
            async with self.engine.begin() as conn:
                if self.engine.dialect.name == "sqlite":
                    # Two engines can open the same new file before either has created the table.
                    await conn.execute(CreateTable(KVStoreTable.__table__, if_not_exists=True))
                else:
                    await conn.run_sync(Base.metadata.create_all)
            self._table_created = True

    def pipeline(self):
        """
        Create a pipeline-like interface for batch operations.

        Returns:
            openjiuwen.core.foundation.store.base_kv_store.BasedKVStorePipeline: A pipeline object for batch operations.
        """

        async def execute(operations):
            await self._create_table_if_not_exist()
            results = []
            async with self.async_session() as session:
                async with session.begin():
                    # Group operations by type for efficient batch processing
                    set_ops = []
                    get_keys = []
                    exists_keys = []
                    for op in operations:
                        op_type = op[0]
                        if op_type == 'set':
                            set_ops.append((op[1], op[2]))
                        elif op_type == 'get':
                            get_keys.append(op[1])
                        elif op_type == 'exists':
                            exists_keys.append(op[1])

                    # Batch set operations
                    if set_ops:
                        for key, value in set_ops:
                            encoded_value = self._encode_value(value)
                            stmt = self._get_upsert_stmt(key, encoded_value)
                            await session.execute(stmt)

                    # Batch get operations
                    get_results = {}
                    if get_keys:
                        stmt = select(KVStoreTable).where(
                            KVStoreTable.key.in_(get_keys)
                        )
                        rows = (await session.execute(stmt)).scalars().all()
                        for rec in rows:
                            get_results[rec.key] = (
                                self._unwrap_stored_value(rec.value)
                            )

                    # Batch exists operations
                    exists_results = {}
                    if exists_keys:
                        stmt = select(KVStoreTable).where(
                            KVStoreTable.key.in_(exists_keys)
                        )
                        rows = (await session.execute(stmt)).scalars().all()
                        for rec in rows:
                            exists_results[rec.key] = True
                        # Mark non-existent keys as False
                        for key in exists_keys:
                            if key not in exists_results:
                                exists_results[key] = False

                    # Build results in the order operations were added
                    for op in operations:
                        op_type = op[0]
                        key = op[1]
                        if op_type == 'set':
                            results.append(None)
                        elif op_type == 'get':
                            results.append(get_results.get(key))
                        elif op_type == 'exists':
                            results.append(exists_results.get(key, False))

            return results

        return BasedKVStorePipeline(execute)
