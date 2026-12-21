# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

"""TTL config parsing tests for Redis checkpointer storage.

Kept outside tests/unit_tests/extensions/checkpointer/ because that
directory's conftest skips the whole module (needs a local Redis); these
tests only exercise dict parsing with mocks.
"""

from unittest.mock import Mock

from openjiuwen.extensions.checkpointer.redis.storage import BaseRedisStorage, GraphStore


class _StorageForTtlTest(BaseRedisStorage):
    """Minimal concrete BaseRedisStorage for TTL config parsing tests."""

    def _namespace(self):
        return "test_ns"

    def _entity_name(self):
        return "test_entity"

    def _state_blobs_key(self):
        return "test_blobs"

    def _state_dump_type_key(self):
        return "test_dump_type"

    def _get_entity_id(self, session):
        return "test_entity_id"

    def _get_state_to_save(self, session):
        return None

    def _restore_state(self, session, state):
        return None

    async def save(self, session):
        return None

    async def recover(self, session, inputs=None):
        return None

    async def clear(self, entity_id, session_id):
        return None

    async def exists(self, session):
        return False


class TestBaseRedisStorageTtlConfig:
    """TTL dict parsing must be value-aware and None-safe.

    The provider feeds `config.ttl.model_dump()`, which always contains the
    `refresh_on_read` key (default False): parsing must look at the value,
    not at key presence, and a None default_ttl must not crash.
    """

    def test_default_ttl_only_does_not_enable_refresh_on_read(self):
        storage = _StorageForTtlTest(Mock(), ttl={"default_ttl": 5})
        assert storage._ttl_seconds == 300
        assert storage._refresh_on_read is False

    def test_refresh_on_read_false_stays_disabled(self):
        storage = _StorageForTtlTest(Mock(), ttl={"default_ttl": 5, "refresh_on_read": False})
        assert storage._ttl_seconds == 300
        assert storage._refresh_on_read is False

    def test_refresh_on_read_true_enables_refresh(self):
        storage = _StorageForTtlTest(Mock(), ttl={"default_ttl": 5, "refresh_on_read": True})
        assert storage._ttl_seconds == 300
        assert storage._refresh_on_read is True

    def test_refresh_on_read_true_without_default_ttl(self):
        storage = _StorageForTtlTest(Mock(), ttl={"refresh_on_read": True})
        assert storage._ttl_seconds is None
        assert storage._refresh_on_read is True

    def test_none_default_ttl_does_not_crash(self):
        storage = _StorageForTtlTest(Mock(), ttl={"default_ttl": None, "refresh_on_read": False})
        assert storage._ttl_seconds is None
        assert storage._refresh_on_read is False


class TestGraphStoreTtlConfig:
    def test_refresh_on_read_false_stays_disabled(self):
        store = GraphStore(Mock(), ttl={"default_ttl": 5, "refresh_on_read": False})
        assert store._ttl_seconds == 300
        assert store._refresh_on_read is False

    def test_refresh_on_read_true_enables_refresh(self):
        store = GraphStore(Mock(), ttl={"default_ttl": 5, "refresh_on_read": True})
        assert store._ttl_seconds == 300
        assert store._refresh_on_read is True

    def test_none_default_ttl_does_not_crash(self):
        store = GraphStore(Mock(), ttl={"default_ttl": None, "refresh_on_read": False})
        assert store._ttl_seconds is None
        assert store._refresh_on_read is False
