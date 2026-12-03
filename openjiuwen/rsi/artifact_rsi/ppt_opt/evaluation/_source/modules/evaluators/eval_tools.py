"""Evaluation tools for agent-based judges.

Provides search_source and lookup_table tools that allow D/E judges
to verify claims against source materials before reporting issues.

Uses the SDK BM25 ranker for relevance scoring.
"""

from __future__ import annotations

import logging

from openjiuwen.core.context_engine.processor.forked.compressor.recall.bm25 import rank_bm25, tokenize

from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation._source.schemas.evidence import (
    EvidenceChunk,
    EvidenceState,
    TableRef,
)

logger = logging.getLogger(__name__)


class EvidenceIndex:
    """Prepare searchable text for source chunks and tables."""

    def __init__(self, evidence: EvidenceState) -> None:
        self._chunks = list(evidence.chunks)
        self._tables = list(evidence.tables)
        self._chunk_texts = self._searchable_texts(
            [f"{chunk.metadata.get('section', '')} {chunk.content}" for chunk in self._chunks], "chunks",
        )
        self._table_texts = self._searchable_texts(
            [f"{table.caption} {' '.join(table.headers)} {table.content}" for table in self._tables], "tables",
        )

    @staticmethod
    def _searchable_texts(texts: list[str], kind: str) -> list[str]:
        if any(tokenize(text) for text in texts):
            return texts
        if texts:
            logger.warning("Evidence %s contain no searchable tokens", kind)
        return []

    @staticmethod
    def _rank(query: str, texts: list[str], top_k: int) -> list[tuple[float, int]]:
        if not tokenize(query):
            logger.warning("Evidence query contains no searchable tokens")
            return []
        scores = rank_bm25(query, texts)
        ranked = sorted(range(len(scores)), key=scores.__getitem__, reverse=True)[:top_k]
        return [(scores[index], index) for index in ranked if scores[index] > 0]

    def search_chunks(self, query: str, top_k: int = 5) -> list[tuple[float, EvidenceChunk]]:
        return [(score, self._chunks[index]) for score, index in self._rank(query, self._chunk_texts, top_k)]

    def search_tables(self, query: str, top_k: int = 3) -> list[tuple[float, TableRef]]:
        return [(score, self._tables[index]) for score, index in self._rank(query, self._table_texts, top_k)]


# ---------------------------------------------------------------------------
# Public search functions (backward-compatible signatures)
# ---------------------------------------------------------------------------


def search_source(
    query: str,
    evidence: EvidenceState | None,
    top_k: int = 5,
) -> str:
    """Search source evidence chunks by BM25 relevance.

    Args:
        query: Search query (keywords or phrases)
        evidence: EvidenceState containing source chunks
        top_k: Maximum number of results to return

    Returns:
        Formatted search results as a string
    """
    if not evidence or not evidence.chunks:
        return "No source materials available."

    if not query or not query.strip():
        return "Query too short or contains no meaningful keywords."

    index = evidence.get_index()
    results = index.search_chunks(query, top_k=top_k)

    if not results:
        return f"No results found for query: '{query}'"

    parts = [f"Search results for: '{query}' ({len(results)} results)\n"]
    for i, (score, chunk) in enumerate(results, 1):
        section = chunk.metadata.get("section", "unknown")
        page_ref = chunk.page_ref or "?"
        content_preview = chunk.content[:2000].strip()
        parts.append(
            f"--- Result {i} [{chunk.chunk_id}] "
            f"(section: {section}, page: {page_ref}, score: {score:.1f}) ---\n"
            f"{content_preview}\n"
        )

    return "\n".join(parts)


def lookup_table(
    query: str,
    evidence: EvidenceState | None,
    max_tables: int = 3,
) -> str:
    """Look up tables in source materials by BM25 relevance.

    Args:
        query: Search query
        evidence: EvidenceState containing tables
        max_tables: Maximum number of tables to return

    Returns:
        Formatted table results as a string
    """
    if not evidence or not evidence.tables:
        return "No tables available in source materials."

    if not query or not query.strip():
        return "Query too short."

    index = evidence.get_index()
    results = index.search_tables(query, top_k=max_tables)

    if not results:
        return f"No tables found matching: '{query}'"

    parts = [f"Table lookup for: '{query}' ({len(results)} results)\n"]
    for i, (score, tbl) in enumerate(results, 1):
        caption = tbl.caption or "(no caption)"
        parts.append(
            f"--- Table {i} [{tbl.table_id}] (score: {score:.1f}) ---\n"
            f"Caption: {caption}\n"
            f"Headers: {' | '.join(tbl.headers)}\n"
            f"Content:\n{tbl.content[:3000]}\n"
        )

    return "\n".join(parts)


def format_tool_results(
    tool_name: str,
    args: dict,
    evidence: EvidenceState | None,
) -> str:
    """Dispatch and format tool call results.

    Args:
        tool_name: Name of the tool to call
        args: Tool arguments
        evidence: EvidenceState for evidence-based tools

    Returns:
        Formatted tool output string
    """
    if tool_name == "search_source":
        query = args.get("query", "")
        top_k = args.get("top_k", 5)
        return search_source(query, evidence, top_k=top_k)
    elif tool_name == "lookup_table":
        query = args.get("query", "")
        return lookup_table(query, evidence)
    else:
        return f"Unknown tool: {tool_name}"
