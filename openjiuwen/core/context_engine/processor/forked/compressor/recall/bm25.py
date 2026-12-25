"""Small dependency-free BM25 implementation for compression recall."""

from __future__ import annotations

import math
import re
from collections import Counter

_ASCII_TOKEN_RE = re.compile(r"[a-z0-9_]+", flags=re.IGNORECASE)
_CJK_SEQUENCE_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]+")
_YAML_FRONTMATTER_RE = re.compile(r"\A---\s*\n.*?\n---\s*(?:\n|\Z)", flags=re.DOTALL)
_MARKDOWN_FENCE_RE = re.compile(r"^\s*```[^\n]*$", flags=re.MULTILINE)
_MARKDOWN_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s*", flags=re.MULTILINE)
_MARKDOWN_LIST_RE = re.compile(r"^\s*(?:[-+*]|\d+[.)])\s+", flags=re.MULTILINE)
_MARKDOWN_LINK_RE = re.compile(r"!?\[([^\]]*)\]\(([^)]+)\)")


def normalize_markdown(text: str) -> str:
    """Remove Markdown-only syntax while retaining visible and code content."""
    normalized = _YAML_FRONTMATTER_RE.sub("", text or "")
    normalized = _MARKDOWN_FENCE_RE.sub("", normalized)
    normalized = _MARKDOWN_LINK_RE.sub(r"\1 \2", normalized)
    normalized = _MARKDOWN_HEADING_RE.sub("", normalized)
    normalized = _MARKDOWN_LIST_RE.sub("", normalized)
    return " ".join(normalized.split())


def tokenize(text: str) -> list[str]:
    """Tokenize mixed Chinese, English, paths, and code identifiers."""
    lowered = (text or "").lower()
    tokens = _ASCII_TOKEN_RE.findall(lowered)
    expanded: list[str] = list(tokens)
    for token in tokens:
        if "_" in token:
            expanded.extend(part for part in token.split("_") if part)

    for sequence in _CJK_SEQUENCE_RE.findall(lowered):
        expanded.extend(sequence)
        expanded.extend("".join(pair) for pair in zip(sequence, sequence[1:]))
    return expanded


def rank_bm25(  # pylint: disable=too-many-locals
    query: str, documents: list[str], *, k1: float = 1.5, b: float = 0.75
) -> list[float]:
    """Return one positive-IDF BM25 score for each document."""
    if not documents:
        return []
    query_tokens = tokenize(query)
    if not query_tokens:
        return [0.0] * len(documents)

    tokenized_documents = [tokenize(document) for document in documents]
    average_length = sum(len(document) for document in tokenized_documents) / len(tokenized_documents)
    if average_length <= 0:
        return [0.0] * len(documents)

    document_frequencies: Counter[str] = Counter()
    for document in tokenized_documents:
        document_frequencies.update(set(document))

    document_count = len(tokenized_documents)
    scores: list[float] = []
    for document in tokenized_documents:
        frequencies = Counter(document)
        document_length = len(document)
        score = 0.0
        for token in set(query_tokens):
            frequency = frequencies.get(token, 0)
            if frequency <= 0:
                continue
            document_frequency = document_frequencies[token]
            inverse_document_frequency = math.log(
                1.0 + (document_count - document_frequency + 0.5) / (document_frequency + 0.5)
            )
            denominator = frequency + k1 * (1.0 - b + b * document_length / average_length)
            score += inverse_document_frequency * frequency * (k1 + 1.0) / denominator
        scores.append(score)
    return scores


def _tokenize_query_weights(query: str, *, unigram_fallback_weight: float = 0.2) -> dict[str, float]:
    """Return query tokens with recall-specific weights (``tokenize`` is untouched).

    ASCII words (and their ``_`` parts) and CJK 2-grams weigh ``1.0``. Single
    characters inside a CJK run of length >= 2 only weigh ``unigram_fallback_weight``
    so that scattered common characters in long documents cannot outrank an exact
    phrase match; a standalone one-character run weighs ``1.0``. When a token is
    produced by several rules the largest weight wins.
    """
    lowered = (query or "").lower()
    weights: dict[str, float] = {}

    def _put(token: str, weight: float) -> None:
        if weight > weights.get(token, 0.0):
            weights[token] = weight

    for token in _ASCII_TOKEN_RE.findall(lowered):
        _put(token, 1.0)
        if "_" in token:
            for part in token.split("_"):
                if part:
                    _put(part, 1.0)

    for sequence in _CJK_SEQUENCE_RE.findall(lowered):
        if len(sequence) == 1:
            _put(sequence, 1.0)
            continue
        for pair in zip(sequence, sequence[1:]):
            _put("".join(pair), 1.0)
        for char in sequence:
            _put(char, unigram_fallback_weight)
    return weights


def rank_bm25_weighted(  # pylint: disable=too-many-locals
    query: str,
    documents: list[str],
    *,
    k1: float = 1.5,
    b: float = 0.75,
    unigram_fallback_weight: float = 0.2,
) -> list[float]:
    """BM25 with weighted query tokens, used only by cross-archive recall.

    Documents are tokenized with the shared ``tokenize``; only the query side is
    weighted (see ``_tokenize_query_weights``). ``rank_bm25`` keeps its behavior.
    """
    if not documents:
        return []
    query_weights = _tokenize_query_weights(query, unigram_fallback_weight=unigram_fallback_weight)
    if not query_weights:
        return [0.0] * len(documents)

    tokenized_documents = [tokenize(document) for document in documents]
    average_length = sum(len(document) for document in tokenized_documents) / len(tokenized_documents)
    if average_length <= 0:
        return [0.0] * len(documents)

    document_frequencies: Counter[str] = Counter()
    for document in tokenized_documents:
        document_frequencies.update(set(document))

    document_count = len(tokenized_documents)
    scores: list[float] = []
    for document in tokenized_documents:
        frequencies = Counter(document)
        document_length = len(document)
        score = 0.0
        for token, weight in query_weights.items():
            frequency = frequencies.get(token, 0)
            if frequency <= 0:
                continue
            document_frequency = document_frequencies[token]
            inverse_document_frequency = math.log(
                1.0 + (document_count - document_frequency + 0.5) / (document_frequency + 0.5)
            )
            denominator = frequency + k1 * (1.0 - b + b * document_length / average_length)
            score += weight * inverse_document_frequency * frequency * (k1 + 1.0) / denominator
        scores.append(score)
    return scores
