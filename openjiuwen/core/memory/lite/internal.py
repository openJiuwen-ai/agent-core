# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

"""Internal utilities for memory system."""

import os
import re
import hashlib
import math
from typing import List, Dict, Any, Optional, TYPE_CHECKING

from .types import MemoryChunk

if TYPE_CHECKING:
    from openjiuwen.harness.workspace.workspace import Workspace


def estimate_tokens(text: str) -> int:
    """Estimate token count for text.
    
    Uses simple character-based estimation: ~4 characters per token.
    """
    if not text:
        return 0
    return len(text) // 4


def ensure_dir(path: str) -> None:
    """Ensure directory exists."""
    if path:
        os.makedirs(path, exist_ok=True)


def list_memory_files(
    workspace: "Workspace",
    extra_paths: Optional[List[str]] = None,
    node_name: str = "memory"
) -> List[str]:
    """List all memory files in workspace.
    
    Args:
        workspace: Workspace instance.
        extra_paths: Extra paths to include.
        node_name: Workspace node name (e.g. "memory" or "coding_memory").
    
    Returns:
        List of absolute paths to memory files.
    """
    files = []
    extra_paths = extra_paths or []
    
    memory_dir = workspace.get_node_path(node_name)
    if memory_dir and os.path.isdir(memory_dir):
        for f in os.listdir(memory_dir):
            if f.endswith(".md"):
                filepath = os.path.join(memory_dir, f)
                if os.path.isfile(filepath):
                    files.append(filepath)
        
        daily_rel = workspace.get_directory("daily_memory")
        if daily_rel:
            daily_memory_dir = os.path.join(memory_dir, daily_rel)
            if os.path.isdir(daily_memory_dir):
                for f in os.listdir(daily_memory_dir):
                    if f.endswith(".md"):
                        filepath = os.path.join(daily_memory_dir, f)
                        if os.path.isfile(filepath):
                            files.append(filepath)
    
    user_md_path = workspace.get_node_path("USER.md")
    if user_md_path and os.path.isfile(user_md_path):
        files.append(str(user_md_path))
    
    for extra in extra_paths:
        if memory_dir:
            full_path = os.path.join(memory_dir, extra)
        else:
            full_path = extra
        if os.path.isfile(full_path) and full_path.endswith(".md"):
            files.append(full_path)
        elif os.path.isdir(full_path):
            for f in os.listdir(full_path):
                if f.endswith(".md"):
                    filepath = os.path.join(full_path, f)
                    if os.path.isfile(filepath):
                        files.append(filepath)
    
    return sorted(set(files))


def build_file_entry(abs_path: str, workspace_dir: str) -> Dict[str, Any]:
    """Build file entry for indexing (blocking; call from a worker thread)."""
    stat = os.stat(abs_path)
    
    with open(abs_path, "r", encoding="utf-8", errors="replace") as f:
        content = f.read()
    
    content_hash = hash_text(content)
    
    return {
        "path": os.path.relpath(abs_path, workspace_dir),
        "absPath": abs_path,
        "hash": content_hash,
        "mtimeMs": int(stat.st_mtime * 1000),
        "size": stat.st_size
    }


def chunk_markdown(
    content: str,
    settings: Optional[Dict[str, Any]] = None
) -> List[MemoryChunk]:
    """Chunk markdown content by tokens."""
    settings = settings or {}
    target_tokens = settings.get("tokens", 256)
    overlap = settings.get("overlap", 32)
    
    lines = content.split("\n")
    chunks = []
    current_chunk = []
    current_tokens = 0
    start_line = 1
    
    for i, line in enumerate(lines, 1):
        line_tokens = estimate_tokens(line)
        
        if current_tokens + line_tokens > target_tokens and current_chunk:
            chunk_text = "\n".join(current_chunk)
            chunks.append(MemoryChunk(
                text=chunk_text,
                start_line=start_line,
                end_line=i - 1
            ))
            
            overlap_lines = []
            overlap_tokens = 0
            for j in range(len(current_chunk) - 1, -1, -1):
                lt = estimate_tokens(current_chunk[j])
                if overlap_tokens + lt > overlap:
                    break
                overlap_lines.insert(0, current_chunk[j])
                overlap_tokens += lt
            
            current_chunk = overlap_lines
            current_tokens = overlap_tokens
            start_line = i - len(overlap_lines)
        
        current_chunk.append(line)
        current_tokens += line_tokens
    
    if current_chunk:
        chunk_text = "\n".join(current_chunk)
        chunks.append(MemoryChunk(
            text=chunk_text,
            start_line=start_line,
            end_line=len(lines)
        ))
    
    return chunks


def hash_text(text: str) -> str:
    """Generate hash for text content."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def parse_embedding(data: Any) -> Optional[List[float]]:
    """Parse embedding from API response."""
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        if "embedding" in data:
            return parse_embedding(data["embedding"])
        if "data" in data and isinstance(data["data"], list):
            if data["data"] and "embedding" in data["data"][0]:
                return data["data"][0]["embedding"]
    return None


def split_query_tokens(query: str) -> tuple[list[str], list[str]]:
    """Split a query into (long_tokens, short_tokens) by the 3-char trigram threshold.

    Short tokens (<3 chars, e.g. 2-char Chinese words) can't match the trigram
    FTS index and are served by the caller's LIKE fallback instead.
    """
    cleaned = query.strip()
    if not cleaned:
        return [], []

    tokens = re.findall(r'\w+', cleaned)
    long_tokens: list[str] = []
    short_tokens: list[str] = []
    for t in tokens[:10]:
        if len(t) < 3:
            short_tokens.append(t)
        else:
            long_tokens.append(t)
    return long_tokens, short_tokens


def build_fts_query(query: str) -> str:
    """Build FTS5 MATCH expression from long tokens only.

    Short tokens are excluded (see ``split_query_tokens``) and handled by the
    caller's LIKE fallback. Returns "" when no long token is present.
    """
    long_tokens, _ = split_query_tokens(query)
    if not long_tokens:
        return ""

    return " OR ".join(f'"{t}"' for t in long_tokens)


def bm25_rank_to_score(rank: float) -> float:
    """Convert BM25 rank to similarity score (0-1)."""
    if rank >= 0:
        return 1.0 / (1.0 + rank)
    return 1.0 / (1.0 - rank)


def is_memory_path(rel_path: str) -> bool:
    """Check if path is a memory file.
    
    workspace_dir is the memory directory itself, so all .md files are memory files.
    """
    normalized = rel_path.replace("\\", "/")
    if normalized.endswith(".md"):
        return True
    
    return False


def normalize_extra_memory_paths(
    paths: Optional[List[str]],
    workspace_dir: str
) -> List[str]:
    """Normalize extra memory paths."""
    if not paths:
        return []
    
    normalized = []
    for p in paths:
        if os.path.isabs(p):
            normalized.append(p)
        else:
            normalized.append(os.path.join(workspace_dir, p))
    
    return normalized


def cosine_similarity(vec1: List[float], vec2: List[float]) -> float:
    """Calculate cosine similarity between two vectors."""
    if len(vec1) != len(vec2):
        return 0.0
    
    dot = sum(a * b for a, b in zip(vec1, vec2))
    norm1 = math.sqrt(sum(a * a for a in vec1))
    norm2 = math.sqrt(sum(b * b for b in vec2))
    
    if norm1 < 1e-10 or norm2 < 1e-10:
        return 0.0
    
    return dot / (norm1 * norm2)
