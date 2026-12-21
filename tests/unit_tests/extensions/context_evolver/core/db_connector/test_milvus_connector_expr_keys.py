# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Read-side expressions must use the same truncated keys the writer stored."""

from openjiuwen.extensions.context_evolver.core.db_connector.milvus_connector import (
    MilvusConnector,
    _FIELD_ID,
    _FIELD_NS,
)


class _RecordingCollection:
    """In-memory collection that only records the expressions it receives."""

    def __init__(self) -> None:
        self.inserted_ns: list = []
        self.inserted_ids: list = []
        self.query_exprs: list = []
        self.delete_exprs: list = []

    def delete(self, expr):
        self.delete_exprs.append(expr)

    def insert(self, rows):
        for row in rows:
            self.inserted_ns.append(row[_FIELD_NS])
            self.inserted_ids.append(row[_FIELD_ID])

    def flush(self):
        pass

    def query(self, expr, **kwargs):
        self.query_exprs.append(expr)
        return []

    def search(self, **kwargs):
        self.query_exprs.append(kwargs.get("expr", ""))
        return []


def _connector(collection: _RecordingCollection) -> MilvusConnector:
    conn = MilvusConnector.__new__(MilvusConnector)
    conn.collection_name = "vector_nodes"
    conn.dim = 4
    conn.metric_type = "COSINE"
    conn._collection = collection  # pylint: disable=protected-access
    return conn


LONG_NS = "n" * 300
NS_KEY = MilvusConnector._ns_key(LONG_NS)  # pylint: disable=protected-access
LONG_ID = "i" * 300
ID_KEY = MilvusConnector._id_key(LONG_ID)  # pylint: disable=protected-access


def test_save_then_load_uses_matching_namespace_bytes() -> None:
    collection = _RecordingCollection()
    conn = _connector(collection)

    conn.save_to_db(LONG_NS, {LONG_ID: {"content": "c", "embedding": [0.1, 0.2, 0.3, 0.4]}})
    conn.load_from_db(LONG_NS)

    # The stored namespace is the canonical compacted one; the read expression
    # must match it byte for byte, and it must fit the VARCHAR column.
    assert collection.inserted_ns == [NS_KEY]
    assert len(NS_KEY.encode("utf-8")) <= 256, len(NS_KEY)
    assert collection.query_exprs == [f'{_FIELD_NS} == "{NS_KEY}"']


def test_exists_and_count_and_delete_and_search_use_truncated_namespace() -> None:
    collection = _RecordingCollection()
    conn = _connector(collection)
    expected = f'{_FIELD_NS} == "{NS_KEY}"'

    conn.exists(LONG_NS)
    conn.count(LONG_NS)
    conn.delete(LONG_NS)
    conn.search(LONG_NS, [0.1, 0.2, 0.3, 0.4], top_k=1)

    # exists, count, delete and search all query with the canonical key.
    assert len(collection.query_exprs) == 4
    assert collection.query_exprs.count(expected) == 4
    assert collection.query_exprs[-1] == expected


def test_delete_nodes_truncates_node_ids() -> None:
    collection = _RecordingCollection()
    conn = _connector(collection)

    conn.delete_nodes("plain-ns", [LONG_ID])

    assert collection.inserted_ids == []
    assert collection.query_exprs == []
    assert len(ID_KEY.encode("utf-8")) <= 256, len(ID_KEY)
    assert collection.delete_exprs == ['id in ["%s"]' % ID_KEY], (
        len(ID_KEY),
        [len(e) for e in collection.delete_exprs],
        [e[:30] for e in collection.delete_exprs],
        [e[-30:] for e in collection.delete_exprs],
    )


def test_long_namespaces_sharing_a_prefix_do_not_collide() -> None:
    """A bare prefix cut would serve (and delete) one namespace's rows as another's."""
    first = "n" * 250 + "A"
    second = "n" * 250 + "B"
    key_first = MilvusConnector._ns_key(first)  # pylint: disable=protected-access
    key_second = MilvusConnector._ns_key(second)  # pylint: disable=protected-access

    assert key_first != key_second
    assert len(key_first.encode("utf-8")) <= 256
    assert len(key_second.encode("utf-8")) <= 256


def test_namespace_with_quotes_and_backslashes_is_escaped() -> None:
    collection = _RecordingCollection()
    conn = _connector(collection)
    hostile_ns = 'ns"quote\\slash'

    conn.load_from_db(hostile_ns)

    assert collection.query_exprs == [f'{_FIELD_NS} == "ns\\"quote\\\\slash"']
