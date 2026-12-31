# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import create_async_engine

from openjiuwen.core.foundation.store import DbBasedKVStore


@pytest_asyncio.fixture
async def kv_store(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'kv.db'}")
    store = DbBasedKVStore(engine)
    yield store
    await engine.dispose()


class TestExclusiveEnvelopeBulkReads:
    """Bulk reads must unwrap the exclusive_set envelope exactly like get()
    does; session_state archive rollover consumes get_by_prefix and breaks
    on the leaked envelope JSON."""

    @pytest.mark.asyncio
    async def test_get_mget_and_prefix_all_unwrap(self, kv_store):
        await kv_store.exclusive_set("arch:win", "payload-1", expiry=60)
        assert await kv_store.get("arch:win") == "payload-1"
        assert (await kv_store.mget(["arch:win", "missing"]))[0] == "payload-1"
        assert (await kv_store.mget(["arch:win", "missing"]))[1] is None
        assert (await kv_store.get_by_prefix("arch:"))["arch:win"] == "payload-1"

    @pytest.mark.asyncio
    async def test_pipeline_get_unwraps_envelope(self, kv_store):
        await kv_store.exclusive_set("arch:win", "payload-1", expiry=60)
        pipeline = kv_store.pipeline()
        await pipeline.get("arch:win")
        results = await pipeline.execute()
        assert results == ["payload-1"]

    @pytest.mark.asyncio
    async def test_envelope_inner_bytes_value_decoded(self, kv_store):
        """exclusive_set(key, b"...") stores an encoded envelope whose inner
        value must come back as bytes through every read path."""
        await kv_store.exclusive_set("arch:bytes", b"raw-bytes", expiry=60)
        assert await kv_store.get("arch:bytes") == b"raw-bytes"
        assert (await kv_store.mget(["arch:bytes"]))[0] == b"raw-bytes"
        assert (await kv_store.get_by_prefix("arch:"))["arch:bytes"] == b"raw-bytes"

    @pytest.mark.asyncio
    async def test_bulk_reads_match_single_get_for_plain_values(self, kv_store):
        await kv_store.set("plain:str", "hello")
        await kv_store.set("plain:bytes", b"bin")
        assert (await kv_store.mget(["plain:str", "plain:bytes"])) == ["hello", b"bin"]
        prefix = await kv_store.get_by_prefix("plain:")
        assert prefix["plain:str"] == "hello"
        assert prefix["plain:bytes"] == b"bin"

    @pytest.mark.asyncio
    async def test_bulk_reads_match_single_get_for_marker_dict_json(self, kv_store):
        """A set()-stored dict JSON carrying the marker key is unwrapped by
        get() on develop already (pre-existing behavior); bulk reads now
        return exactly the same value instead of the raw JSON string."""
        await kv_store.set("plain:marker", '{"exclusive_expiry": 1, "exclusive_value": "v"}')
        expected = await kv_store.get("plain:marker")
        assert expected == "v"
        assert (await kv_store.mget(["plain:marker"]))[0] == expected
        assert (await kv_store.get_by_prefix("plain:"))["plain:marker"] == expected


class TestExclusiveSet:
    @pytest.mark.asyncio
    async def test_fresh_key_succeeds(self, kv_store):
        assert await kv_store.exclusive_set("lock:fresh", "owner-1", expiry=60) is True

    @pytest.mark.asyncio
    async def test_active_lock_refused(self, kv_store):
        assert await kv_store.exclusive_set("lock:live", "owner-1", expiry=60) is True
        assert await kv_store.exclusive_set("lock:live", "owner-2", expiry=60) is False

    @pytest.mark.asyncio
    async def test_expired_lock_allows_takeover(self, kv_store):
        assert await kv_store.exclusive_set("lock:expired", "owner-1", expiry=-1) is True
        assert await kv_store.exclusive_set("lock:expired", "owner-2", expiry=60) is True

    @pytest.mark.asyncio
    async def test_plain_json_scalar_key_does_not_crash(self, kv_store):
        """A key last written via set() with a plain JSON scalar holds no
        exclusive-expiry envelope: exclusive_set must refuse it, not crash."""
        await kv_store.set("lock:scalar", "42")
        assert await kv_store.exclusive_set("lock:scalar", "owner-1", expiry=60) is False

    @pytest.mark.asyncio
    async def test_plain_json_array_key_does_not_crash(self, kv_store):
        await kv_store.set("lock:array", "[1, 2]")
        assert await kv_store.exclusive_set("lock:array", "owner-1", expiry=60) is False

    @pytest.mark.asyncio
    async def test_plain_dict_key_without_envelope_refused(self, kv_store):
        await kv_store.set("lock:dict", '{"custom": 1}')
        assert await kv_store.exclusive_set("lock:dict", "owner-1", expiry=60) is False

    @pytest.mark.asyncio
    async def test_dict_payload_with_non_numeric_expiry_refused(self, kv_store):
        """A dict payload whose exclusive_expiry is not a number holds no
        valid envelope: exclusive_set must refuse it, not raise TypeError
        from the expiry comparison."""
        await kv_store.set("lock:bad-expiry", '{"exclusive_expiry": "not-a-number"}')
        assert await kv_store.exclusive_set("lock:bad-expiry", "owner-1", expiry=60) is False

    @pytest.mark.asyncio
    async def test_dict_payload_with_null_expiry_refused(self, kv_store):
        await kv_store.set("lock:null-expiry", '{"exclusive_expiry": null}')
        assert await kv_store.exclusive_set("lock:null-expiry", "owner-1", expiry=60) is False

    @pytest.mark.asyncio
    async def test_dict_payload_with_array_expiry_refused(self, kv_store):
        await kv_store.set("lock:array-expiry", '{"exclusive_expiry": []}')
        assert await kv_store.exclusive_set("lock:array-expiry", "owner-1", expiry=60) is False

    @pytest.mark.asyncio
    async def test_dict_payload_with_boolean_expiry_refused(self, kv_store):
        """bool is an int subclass, but a JSON true/false expiry is not a valid
        numeric expiry: exclusive_set must refuse and leave the plain value
        untouched instead of silently converting the key into an envelope."""
        await kv_store.set("lock:bool-expiry", '{"exclusive_expiry": true}')
        assert await kv_store.exclusive_set("lock:bool-expiry", "owner-1", expiry=60) is False
        await kv_store.set("lock:bool-expiry", '{"exclusive_expiry": false}')
        assert await kv_store.exclusive_set("lock:bool-expiry", "owner-1", expiry=60) is False
        # Refusal must not overwrite: no envelope value was written.
        assert await kv_store.get("lock:bool-expiry") == ""

    @pytest.mark.asyncio
    async def test_dict_payload_with_non_finite_expiry_refused(self, kv_store):
        """json.loads parses the non-standard NaN/Infinity constants into
        floats: they are not valid finite expiry values, so exclusive_set must
        refuse them instead of overwriting the plain value with an envelope."""
        await kv_store.set("lock:nan-expiry", '{"exclusive_expiry": NaN}')
        assert await kv_store.exclusive_set("lock:nan-expiry", "owner-1", expiry=60) is False
        await kv_store.set("lock:neginf-expiry", '{"exclusive_expiry": -Infinity}')
        assert await kv_store.exclusive_set("lock:neginf-expiry", "owner-1", expiry=60) is False
        await kv_store.set("lock:inf-expiry", '{"exclusive_expiry": Infinity}')
        assert await kv_store.exclusive_set("lock:inf-expiry", "owner-1", expiry=60) is False
        # Refusal must not overwrite: no envelope value was written.
        assert await kv_store.get("lock:nan-expiry") == ""

    @pytest.mark.asyncio
    async def test_plain_set_overwrites_envelope_then_refused(self, kv_store):
        assert await kv_store.exclusive_set("lock:live", "owner-1", expiry=60) is True
        # A plain set() replaces the envelope with a non-JSON value; reading it
        # back must degrade to "refuse", not crash the caller.
        await kv_store.set("lock:live", "plain")
        assert await kv_store.exclusive_set("lock:live", "owner-2", expiry=60) is False

    @pytest.mark.asyncio
    async def test_exclusive_set_bytes_roundtrip_via_get(self, kv_store):
        payload = b"\x00\x01exclusive-bytes\xff"
        assert await kv_store.exclusive_set("lock:bytes", payload, expiry=60) is True
        result = await kv_store.get("lock:bytes")
        assert isinstance(result, bytes)
        assert result == payload

    @pytest.mark.asyncio
    async def test_exclusive_set_str_roundtrip_via_get(self, kv_store):
        assert await kv_store.exclusive_set("lock:str", "owner-1", expiry=60) is True
        assert await kv_store.get("lock:str") == "owner-1"

    @pytest.mark.asyncio
    async def test_exclusive_set_str_with_bytes_marker_stays_str(self, kv_store):
        valid_b64_like = "__BYTES__:YWJj"
        malformed_marker = "__BYTES__:!!!not-valid-base64!!!"
        assert await kv_store.exclusive_set("lock:marker-valid", valid_b64_like, expiry=60) is True
        assert await kv_store.exclusive_set("lock:marker-bad", malformed_marker, expiry=60) is True

        res_valid = await kv_store.get("lock:marker-valid")
        res_bad = await kv_store.get("lock:marker-bad")
        assert isinstance(res_valid, str) and res_valid == valid_b64_like
        assert isinstance(res_bad, str) and res_bad == malformed_marker

    @pytest.mark.asyncio
    async def test_legacy_untagged_envelope_with_bytes_marker_stays_verbatim_str(self, kv_store):
        # Legacy envelopes written before explicit value-type tagging carry no
        # exclusive_value_type key and must remain verbatim strings on read.
        await kv_store.set(
            "lock:legacy-valid",
            '{"exclusive_value": "__BYTES__:YWJj", "exclusive_expiry": 9999999999}',
        )
        await kv_store.set(
            "lock:legacy-malformed",
            '{"exclusive_value": "__BYTES__:!!!not-valid-base64!!!", "exclusive_expiry": 9999999999}',
        )

        res_valid = await kv_store.get("lock:legacy-valid")
        res_bad = await kv_store.get("lock:legacy-malformed")
        assert isinstance(res_valid, str) and res_valid == "__BYTES__:YWJj"
        assert isinstance(res_bad, str) and res_bad == "__BYTES__:!!!not-valid-base64!!!"


@pytest.mark.asyncio
async def test_legacy_sqlite_envelopes_survive_reopen_and_failed_takeover(tmp_path) -> None:
    """Read old untyped rows verbatim and preserve them on refused takeover."""
    import json
    from sqlalchemy import text

    path = tmp_path / "legacy.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    store = DbBasedKVStore(engine)
    await store.set("seed", "seed")
    # Frozen legacy exclusive_set envelopes: no type information exists here.
    fixtures = {str(i): json.dumps({
        "exclusive_value": value, "exclusive_expiry": 9999999999,
    }) for i, value in enumerate(["__BYTES__:aGVsbG8=", "__BYTES__:a", "__BYTES__:"])}
    async with engine.begin() as connection:
        for key, raw in fixtures.items():
            await connection.execute(text("INSERT INTO kv_store (key, value) VALUES (:key, :value)"), {
                "key": key, "value": raw,
            })
    await engine.dispose()

    reopened_engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    reopened = DbBasedKVStore(reopened_engine)
    try:
        for key, raw in fixtures.items():
            assert await reopened.get(key) == json.loads(raw)["exclusive_value"]
            assert not await reopened.exclusive_set(key, b"replacement", expiry=60)
        assert await reopened.exclusive_set("new-bytes", b"hello", expiry=60)
        assert await reopened.get("new-bytes") == b"hello"
        async with reopened_engine.connect() as connection:
            for key, raw in fixtures.items():
                actual = await connection.scalar(text("SELECT value FROM kv_store WHERE key = :key"), {"key": key})
                assert actual == raw
    finally:
        await reopened_engine.dispose()
