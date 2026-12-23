"""Two-stage session-isolated BM25 retrieval for compressed context archives."""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any

from openjiuwen.core.context_engine.processor.forked.compressor.recall.archive import (
    RECALL_DIR_NAME,
    directory_matches_memory_id,
)
from openjiuwen.core.context_engine.processor.forked.compressor.recall.bm25 import (
    normalize_markdown,
    rank_bm25,
    rank_bm25_weighted,
)

TURN_TOP_K = 2
CHUNK_TOP_K = 2
TURN_SCORE_MIN_RATIO = 0.3
MAX_GLOBAL_MATCHED_TURNS = 8
MAX_CONTENT_TOKENS_ENV = "OPENJIUWEN_RECALL_MAX_CONTENT_TOKENS"
DEFAULT_MAX_CONTENT_TOKENS = 8_000
_MEMORY_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]+$")


class CompressionRecallError(ValueError):
    """Raised when a recall archive cannot be safely read."""


def recall_compressed_context(
    *,
    workspace_dir: str,
    session_id: str,
    memory_id: str | None = None,
    query: str,
) -> dict[str, Any]:
    """Recall budget-capped chunks from compression archives of the current session.

    With ``memory_id`` the search is confined to that one archive (existing
    behavior). Without it, every archive of the session is searched as one
    corpus: turns and chunks are ranked by a single weighted BM25 pass each
    (shared IDF / average length) and normalized once against the global top
    score, so scores stay comparable across archives.
    """
    if not workspace_dir:
        raise CompressionRecallError("compression recall requires a workspace directory")
    if not session_id:
        raise CompressionRecallError("compression recall requires a session")
    memory_id = (memory_id or "").strip()
    if memory_id and not _memory_id_is_safe(memory_id):
        raise CompressionRecallError("memory_id is invalid")
    if not query or not query.strip():
        raise CompressionRecallError("query is required")

    session_digest = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:12]
    session_dir = f"{_safe_filename_part(session_id)}-{session_digest}_context"
    session_root = Path(workspace_dir) / "context" / session_dir / RECALL_DIR_NAME
    _validate_session_root(Path(workspace_dir), session_root)
    resolved_session_root = session_root.resolve()
    if not resolved_session_root.is_dir():
        raise CompressionRecallError("compression recall archive was not found in the current session")

    archives = _list_session_archives(resolved_session_root, session_id)
    if memory_id:
        result = _recall_single_archive(
            resolved_session_root, archives, memory_id=memory_id, session_id=session_id, query=query
        )
    else:
        if not archives:
            raise CompressionRecallError("compression recall archive was not found in the current session")
        result = _recall_all_archives(archives, query=query)
    result["recall_root"] = str(resolved_session_root)
    result["archives_in_session"] = [
        {
            "memory_id": item["memory_id"],
            "created_at": item["created_at"],
            "turn_count": item["turn_count"],
        }
        for item in archives
    ]
    return result


def _list_session_archives(session_root: Path, session_id: str) -> list[dict[str, Any]]:
    """List valid archives of the session, oldest first (names start with a timestamp)."""
    archives: list[dict[str, Any]] = []
    for path in sorted(session_root.iterdir()):
        if not path.is_dir() or path.is_symlink() or path.name.startswith("."):
            continue
        manifest_path = path / "manifest.json"
        if not manifest_path.is_file():
            continue
        try:
            manifest = _read_json_object(manifest_path)
        except CompressionRecallError:
            continue
        memory_id = str(manifest.get("memory_id") or "")
        if not memory_id or not directory_matches_memory_id(path.name, memory_id):
            continue
        if str(manifest.get("session_id") or "") != session_id:
            continue
        archives.append(
            {
                "memory_id": memory_id,
                "path": path,
                "created_at": str(manifest.get("created_at") or ""),
                "turn_count": int(manifest.get("turn_count") or 0),
            }
        )
    return archives


def _recall_single_archive(
    session_root: Path,
    archives: list[dict[str, Any]],
    *,
    memory_id: str,
    session_id: str,
    query: str,
) -> dict[str, Any]:
    matches = [item for item in archives if item["memory_id"] == memory_id]
    if len(matches) != 1:
        _raise_for_rejected_candidate(session_root, memory_id, session_id=session_id)
        raise CompressionRecallError("compression recall archive was not found in the current session")
    archive_path = _resolve_inside(matches[0]["path"], session_root, kind="archive")
    result = _search_archive(archive_path, memory_id=memory_id, query=query)
    chunks, truncated, returned_tokens = _apply_budget(result["chunks"])
    result["chunks"] = chunks
    result["truncated"] = truncated
    result["returned_tokens"] = returned_tokens
    return result


def _memory_id_is_safe(memory_id: str) -> bool:
    if not _MEMORY_ID_RE.fullmatch(memory_id):
        return False
    return all(part not in {".", ".."} for part in Path(memory_id).parts)


def _directories_for_memory_id(session_root: Path, memory_id: str) -> list[Path]:
    if not _memory_id_is_safe(memory_id):
        return []
    matches: list[Path] = []
    exact = session_root / memory_id
    if _is_real_directory(exact):
        matches.append(exact)
    matches.extend(
        path for path in session_root.glob(f"{memory_id}_*") if _is_real_directory(path)
    )
    return matches


def _is_real_directory(path: Path) -> bool:
    return path.is_dir() and not path.is_symlink()


def _raise_for_rejected_candidate(session_root: Path, memory_id: str, *, session_id: str) -> None:
    """Report why an explicitly requested archive was rejected, when it exists.

    ``_list_session_archives`` silently excludes foreign or malformed archives;
    an explicit ``memory_id`` lookup keeps the specific errors so callers can
    tell "no such archive" apart from "not your session's archive".
    """
    candidates = _directories_for_memory_id(session_root, memory_id)
    if len(candidates) != 1:
        return
    try:
        manifest = _read_json_object(candidates[0] / "manifest.json")
    except CompressionRecallError:
        return
    if str(manifest.get("session_id") or "") != session_id:
        raise CompressionRecallError("compression recall archive does not belong to the current session")
    if str(manifest.get("memory_id") or "") != memory_id:
        raise CompressionRecallError("compression recall archive id does not match")


def _recall_all_archives(archives: list[dict[str, Any]], *, query: str) -> dict[str, Any]:
    """Search every archive as one corpus (shared IDF / avgdl, one global normalization)."""
    matched = _select_global_turns(archives, query)
    candidates = _collect_global_chunk_candidates(matched, query)
    chunks, truncated, returned_tokens = _apply_budget(candidates, diversify_archives=True)

    top_turn_score = max((entry["score"] for entry in matched), default=0.0)
    merged_turns = [
        {
            "memory_id": entry["archive"]["memory_id"],
            "turn_id": entry["turn"].get("turn_id"),
            "query": entry["turn"].get("query", ""),
            "answer": entry["turn"].get("answer", ""),
            "score": entry["score"] / top_turn_score if top_turn_score > 0 else entry["score"],
        }
        for entry in matched
    ]
    merged_turns.sort(key=lambda turn: (-turn["score"], turn["memory_id"], str(turn["turn_id"])))

    matched_turn = merged_turns[0] if merged_turns else None
    archive_path = ""
    if chunks:
        archive_path = chunks[0]["archive_path"]
    elif matched_turn:
        archive_path = str(
            next((item["path"] for item in archives if item["memory_id"] == matched_turn["memory_id"]), "")
        )
    return {
        "memory_id": "",
        "archive_path": archive_path,
        "matched_turn": matched_turn,
        "matched_turns": merged_turns,
        "chunks": chunks,
        "truncated": truncated,
        "returned_tokens": returned_tokens,
    }


def _select_global_turns(archives: list[dict[str, Any]], query: str) -> list[dict[str, Any]]:
    """Stage 1: one weighted BM25 pass over the turns of all archives.

    Keeps positively scored turns within ``TURN_SCORE_MIN_RATIO`` of the global
    best, at most ``TURN_TOP_K`` per archive and ``MAX_GLOBAL_MATCHED_TURNS`` overall.
    """
    entries: list[tuple[dict[str, Any], dict[str, Any]]] = []
    documents: list[str] = []
    for item in archives:
        archive_path = item["path"]
        turns_path = _resolve_inside(archive_path / "turns.jsonl", archive_path, kind="turn index")
        for turn in _read_json_lines(turns_path):
            entries.append((item, turn))
            documents.append(f"{turn.get('query', '')}\n{turn.get('answer', '')}")

    scores = rank_bm25_weighted(query, documents)
    ranked = sorted(
        ((score, index) for index, score in enumerate(scores) if score > 0),
        key=lambda pair: (-pair[0], pair[1]),
    )
    if not ranked:
        return []

    min_score = TURN_SCORE_MIN_RATIO * ranked[0][0]
    per_archive: dict[str, int] = {}
    selected: list[dict[str, Any]] = []
    for score, index in ranked:
        if score < min_score or len(selected) >= MAX_GLOBAL_MATCHED_TURNS:
            break
        archive, turn = entries[index]
        if per_archive.get(archive["memory_id"], 0) >= TURN_TOP_K:
            continue
        per_archive[archive["memory_id"]] = per_archive.get(archive["memory_id"], 0) + 1
        selected.append({"archive": archive, "turn": turn, "score": score})
    return selected


def _collect_global_chunk_candidates(matched: list[dict[str, Any]], query: str) -> list[dict[str, Any]]:
    """Stage 2: one weighted BM25 pass over the chunks of every matched turn.

    Keeps up to ``CHUNK_TOP_K`` positively scored chunks per matched turn and
    normalizes ``score`` once against the global best (``raw_score`` is kept).
    """
    documents: list[str] = []
    records: list[tuple[int, dict[str, Any]]] = []
    for turn_index, entry in enumerate(matched):
        archive_path = entry["archive"]["path"]
        for relative_path in entry["turn"].get("chunk_paths") or []:
            chunk_path = _resolve_relative_file(archive_path, relative_path)
            try:
                markdown = chunk_path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                raise CompressionRecallError("compression recall chunk could not be read") from exc
            documents.append(normalize_markdown(markdown))
            records.append((turn_index, {"path": str(chunk_path), "content": markdown}))

    scores = rank_bm25_weighted(query, documents)
    per_turn: dict[int, list[tuple[float, int]]] = {}
    for index, score in enumerate(scores):
        if score > 0:
            per_turn.setdefault(records[index][0], []).append((score, index))

    candidates: list[dict[str, Any]] = []
    for turn_index, scored in per_turn.items():
        scored.sort(key=lambda pair: (-pair[0], pair[1]))
        entry = matched[turn_index]
        for score, index in scored[:CHUNK_TOP_K]:
            record = records[index][1]
            candidates.append(
                {
                    "chunk_id": Path(record["path"]).stem,
                    "turn_id": entry["turn"].get("turn_id"),
                    "score": score,
                    "raw_score": score,
                    "path": record["path"],
                    "content": record["content"],
                    "memory_id": entry["archive"]["memory_id"],
                    "archive_path": str(entry["archive"]["path"]),
                }
            )

    top_score = max((candidate["score"] for candidate in candidates), default=0.0)
    if top_score > 0:
        for candidate in candidates:
            candidate["score"] = candidate["raw_score"] / top_score
    candidates.sort(
        key=lambda chunk: (-chunk["score"], -chunk["raw_score"], chunk["memory_id"], chunk["chunk_id"])
    )
    return candidates


def _search_archive(archive_path: Path, *, memory_id: str, query: str) -> dict[str, Any]:
    """Two-stage BM25 search inside one archive; chunks are not budget-capped."""
    turns_path = _resolve_inside(archive_path / "turns.jsonl", archive_path, kind="turn index")
    turns = _read_json_lines(turns_path)
    turn_documents = [f"{turn.get('query', '')}\n{turn.get('answer', '')}" for turn in turns]
    turn_scores = rank_bm25(query, turn_documents)
    ranked_turns = sorted(
        ((score, index, turns[index]) for index, score in enumerate(turn_scores) if score > 0),
        key=lambda item: (-item[0], item[1]),
    )
    if not ranked_turns:
        return {
            "memory_id": memory_id,
            "archive_path": str(archive_path),
            "matched_turn": None,
            "matched_turns": [],
            "chunks": [],
        }

    top_turn_score = ranked_turns[0][0]
    matched_turns = [
        (score, turn) for score, _, turn in ranked_turns[:TURN_TOP_K] if score >= TURN_SCORE_MIN_RATIO * top_turn_score
    ]

    candidates = _collect_chunk_candidates(archive_path, matched_turns, query)
    for candidate in candidates:
        candidate["memory_id"] = memory_id
        candidate["archive_path"] = str(archive_path)
    candidates.sort(key=lambda chunk: (-chunk["score"], chunk["chunk_id"]))

    return {
        "memory_id": memory_id,
        "archive_path": str(archive_path),
        "matched_turn": {
            "memory_id": memory_id,
            "turn_id": matched_turns[0][1].get("turn_id"),
            "query": matched_turns[0][1].get("query", ""),
            "answer": matched_turns[0][1].get("answer", ""),
            "score": matched_turns[0][0],
        },
        "matched_turns": [
            {
                "memory_id": memory_id,
                "turn_id": turn.get("turn_id"),
                "query": turn.get("query", ""),
                "answer": turn.get("answer", ""),
                "score": score,
            }
            for score, turn in matched_turns
        ],
        "chunks": candidates,
    }


def _apply_budget(
    candidates: list[dict[str, Any]], *, diversify_archives: bool = False
) -> tuple[list[dict[str, Any]], bool, int]:
    """Cap candidates (already ranked) to the token budget.

    With ``diversify_archives`` (cross-archive recall only) a first pass reserves
    budget for the best chunk of every archive scoring at least
    ``TURN_SCORE_MIN_RATIO``; a second pass fills what is left in rank order.
    Returned chunks always keep their ranked order.
    """
    budget = _max_content_tokens()
    if not diversify_archives:
        chunks: list[dict[str, Any]] = []
        returned_tokens = 0
        truncated = False
        for candidate in candidates:
            chunk_tokens = _estimate_tokens(candidate["content"])
            if returned_tokens + chunk_tokens > budget:
                truncated = True
                continue
            returned_tokens += chunk_tokens
            chunks.append(candidate)
        return chunks, truncated, returned_tokens

    token_counts = [_estimate_tokens(candidate["content"]) for candidate in candidates]
    selected: set[int] = set()
    returned_tokens = 0
    seen_archives: set[str] = set()
    for index, candidate in enumerate(candidates):
        if candidate["score"] < TURN_SCORE_MIN_RATIO or candidate["memory_id"] in seen_archives:
            continue
        if returned_tokens + token_counts[index] > budget:
            continue
        selected.add(index)
        seen_archives.add(candidate["memory_id"])
        returned_tokens += token_counts[index]

    truncated = False
    for index, tokens in enumerate(token_counts):
        if index in selected:
            continue
        if returned_tokens + tokens > budget:
            truncated = True
            continue
        selected.add(index)
        returned_tokens += tokens
    return [candidate for index, candidate in enumerate(candidates) if index in selected], truncated, returned_tokens


def _collect_chunk_candidates(
    archive_path: Path,
    matched_turns: list[tuple[float, dict[str, Any]]],
    query: str,
) -> list[dict[str, Any]]:
    """Collect up to CHUNK_TOP_K positively scored chunks from each matched turn."""
    candidates: list[dict[str, Any]] = []
    for _, turn in matched_turns:
        chunk_documents: list[str] = []
        chunk_records: list[dict[str, Any]] = []
        for relative_path in turn.get("chunk_paths") or []:
            chunk_path = _resolve_relative_file(archive_path, relative_path)
            try:
                markdown = chunk_path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                raise CompressionRecallError("compression recall chunk could not be read") from exc
            chunk_documents.append(normalize_markdown(markdown))
            chunk_records.append({"path": str(chunk_path), "content": markdown})

        chunk_scores = rank_bm25(query, chunk_documents)
        ranked_chunks = sorted(
            ((score, index, chunk_records[index]) for index, score in enumerate(chunk_scores) if score > 0),
            key=lambda item: (-item[0], item[1]),
        )[:CHUNK_TOP_K]
        for score, _, record in ranked_chunks:
            candidates.append(
                {
                    "chunk_id": Path(record["path"]).stem,
                    "turn_id": turn.get("turn_id"),
                    "score": score,
                    "path": record["path"],
                    "content": record["content"],
                }
            )
    return candidates


def _max_content_tokens() -> int:
    raw = os.getenv(MAX_CONTENT_TOKENS_ENV, "").strip()
    if not raw:
        return DEFAULT_MAX_CONTENT_TOKENS
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_MAX_CONTENT_TOKENS
    return value if value > 0 else DEFAULT_MAX_CONTENT_TOKENS


def _estimate_tokens(text: str) -> int:
    try:
        import tiktoken

        encoding = tiktoken.get_encoding("cl100k_base")
        return len(encoding.encode(text, disallowed_special=()))
    except Exception:
        return len(text) // 3


def _resolve_relative_file(archive_path: Path, relative_path: Any) -> Path:
    if not isinstance(relative_path, str) or not relative_path or Path(relative_path).is_absolute():
        raise CompressionRecallError("compression recall chunk path is invalid")
    path = _resolve_inside(archive_path / relative_path, archive_path, kind="chunk")
    if not path.is_file():
        raise CompressionRecallError("compression recall chunk is invalid")
    return path


def _validate_session_root(workspace_dir: Path, session_root: Path) -> None:
    resolved_workspace = workspace_dir.resolve()
    try:
        relative_parts = session_root.relative_to(workspace_dir).parts
    except ValueError as exc:
        raise CompressionRecallError("compression recall session path is invalid") from exc
    current = workspace_dir
    for part in relative_parts:
        current = current / part
        if current.exists() and current.is_symlink():
            raise CompressionRecallError("compression recall session path is invalid")
    if session_root.exists():
        try:
            session_root.resolve().relative_to(resolved_workspace)
        except ValueError as exc:
            raise CompressionRecallError("compression recall session path is invalid") from exc


def _resolve_inside(path: Path, root: Path, *, kind: str) -> Path:
    if path.is_symlink():
        raise CompressionRecallError(f"compression recall {kind} symlink is not allowed")
    resolved_root = root.resolve()
    resolved_path = path.resolve()
    try:
        resolved_path.relative_to(resolved_root)
    except ValueError as exc:
        raise CompressionRecallError(f"compression recall {kind} path escapes the current session") from exc
    if not resolved_path.exists():
        raise CompressionRecallError(f"compression recall {kind} was not found")
    return resolved_path


def _read_json_object(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise CompressionRecallError("compression recall manifest is invalid") from exc
    if not isinstance(value, dict):
        raise CompressionRecallError("compression recall manifest is invalid")
    return value


def _read_json_lines(path: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    try:
        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                value = json.loads(line)
                if not isinstance(value, dict):
                    raise CompressionRecallError("compression recall turn index is invalid")
                records.append(value)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise CompressionRecallError("compression recall turn index is invalid") from exc
    return records


def _safe_filename_part(value: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "-", value).strip("-.")
    return safe[:120] or "unknown"
