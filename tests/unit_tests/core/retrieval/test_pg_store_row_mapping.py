# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

from types import SimpleNamespace

import pytest

pytest.importorskip("pgvector", reason="PGVector not installed")

from openjiuwen.core.retrieval.vector_store.pg_store import PGVectorStore  # noqa: E402


def make_store(text_field, metadata_field, doc_id_field, distance_metric="cosine"):
    """Build a PGVectorStore without touching the database.

    The row-mapping helper only reads the configured field-name attributes,
    so bypassing __init__ (which would open a DB connection) is safe.
    """
    store = object.__new__(PGVectorStore)
    store.text_field = text_field
    store.metadata_field = metadata_field
    store.doc_id_field = doc_id_field
    store._distance_metric = distance_metric
    return store


class TestRowsToSearchResultsCustomFields:
    """The table columns come from configurable text_field/metadata_field,
    but _rows_to_search_results used to hardcode row.metadata/row.content.
    When text_field="text" / metadata_field="meta" the mapping raised
    AttributeError and every search failed."""

    def test_maps_row_attributes_by_configured_field_names(self):
        store = make_store(text_field="text", metadata_field="meta", doc_id_field="doc_id")
        rows = [
            SimpleNamespace(
                id="chunk-1",
                text="hello from text column",
                meta={"doc_id": "doc-1", "custom": 1},
                distance=0.2,
            )
        ]

        results = store._rows_to_search_results(rows, "vector")

        assert len(results) == 1
        assert results[0].id == "chunk-1"
        assert results[0].text == "hello from text column"
        assert results[0].metadata == {"doc_id": "doc-1", "custom": 1, "raw_score": 0.2}
        # cosine distance 0.2 -> score 0.8
        assert results[0].score == pytest.approx(0.8)

    def test_handles_none_metadata(self):
        store = make_store(text_field="text", metadata_field="meta", doc_id_field="doc_id")
        rows = [
            SimpleNamespace(id="chunk-2", text="no metadata row", meta=None, distance=0.0)
        ]

        results = store._rows_to_search_results(rows, "vector")

        assert len(results) == 1
        assert results[0].text == "no metadata row"
        assert results[0].metadata == {"raw_score": 0.0}


class TestRowsToSearchResultsDefaultFields:
    """Regression guard for the default schema (content/metadata columns)."""

    def test_maps_default_column_names(self):
        store = make_store(text_field="content", metadata_field="metadata", doc_id_field="document_id")
        rows = [
            SimpleNamespace(
                id="chunk-3",
                content="default column text",
                metadata={"document_id": "doc-3"},
                distance=0.5,
            )
        ]

        results = store._rows_to_search_results(rows, "vector")

        assert len(results) == 1
        assert results[0].text == "default column text"
        assert results[0].metadata == {"document_id": "doc-3", "raw_score": 0.5}
