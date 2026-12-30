# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""frontmatter read/write primitives for evolvable assets.

Every evolvable workspace file is ``YAML frontmatter + body``. The frontmatter
carries ``kind`` / ``name`` / ``language`` and the evolution control
``baseline_sha256`` (maintained by the assembler). Evolved-ness is judged at
read time by body-hash divergence from the baseline — the ``evolved`` field
in the frontmatter is the write-time initial state only (always False).

Reading degrades gracefully: a file not starting with ``---`` is treated as a
hand-written body (empty meta, always treated as evolved). A malformed YAML
block (parse failure or non-mapping root) raises ``ValueError`` — callers
treat such files as *invalid*: the read side falls back to the framework
default / DB value, the write side rebuilds the baseline.
"""

from __future__ import annotations

import hashlib
import os
import stat
import sys
import time
import uuid
from pathlib import Path

import yaml

from openjiuwen.core.common.logging import team_logger

# Bounded retry for transient Windows sharing violations during replace/unlink.
_WIN_REPLACE_RETRY_SECONDS = 0.5
_WIN_RETRY_INTERVAL_SECONDS = 0.005


def _cleanup_tmp(tmp: Path) -> None:
    """Remove a staged temp file, retrying brief Windows sharing violations.

    Never masks the caller's original exception with a cleanup OSError.
    """
    deadline = time.monotonic() + _WIN_REPLACE_RETRY_SECONDS if sys.platform == "win32" else 0.0
    while True:
        try:
            tmp.unlink(missing_ok=True)
            return
        except PermissionError:
            if sys.platform != "win32" or time.monotonic() >= deadline:
                return
            time.sleep(_WIN_RETRY_INTERVAL_SECONDS)
        except OSError:
            return

_FRONTMATTER_DELIM = "---"


def body_sha256(body: str) -> str:
    """Return the sha256 of a body (the baseline comparison value)."""
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def is_evolved(meta: dict, body: str) -> bool:
    """Return whether ``body`` has diverged from its recorded baseline.

    The single evolution judgement: a file is *evolved* when its
    body hash no longer equals the ``baseline_sha256`` stamped at write time.
    A file without a baseline (hand-written, no frontmatter) is always evolved
    — its body always wins, backward-compatible with hand-edited md. The
    ``evolved`` field in the frontmatter is the write-time initial state only
    (always ``False``); the read side never trusts it.

    Callers (``WorkspaceStore`` write/read protection, ``WorkspaceCache`` lazy
    get, ``WorkspaceAssembler`` baseline seeding) all route through here so
    the three sites cannot drift apart.
    """
    baseline = meta.get("baseline_sha256")
    if baseline is None:
        return True
    return body_sha256(body) != baseline


def read_frontmatter(text: str) -> tuple[dict, str]:
    """Split a file's YAML frontmatter from its body.

    Returns ``(meta, body)`` — the body is byte-faithful (trailing newlines /
    line endings preserved) so ``body_sha256`` round-trips: a body written
    via ``write_frontmatter`` reads back hash-identical. A file not starting
    with ``---`` yields ``({}, text)`` (hand-written body — treated as
    evolved by callers).

    Raises:
        ValueError: when the frontmatter block is malformed (YAML parse
            failure or a non-mapping root) — the file is invalid and callers
            must not treat its body as a workspace value.
    """
    if not text.startswith(_FRONTMATTER_DELIM):
        return {}, text
    lines = text.splitlines()
    if len(lines) < 2:
        return {}, text
    end = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == _FRONTMATTER_DELIM:
            end = idx
            break
    if end is None:
        return {}, text
    meta_text = "\n".join(lines[1:end])
    # ``splitlines(keepends=True)`` preserves every byte after the closing
    # delimiter (trailing newline included) — ``splitlines()`` alone would
    # drop a body-final ``\n`` and break the sha256 round-trip. (``start`` is
    # pre-computed: ruff/black force spaces around ``:`` in expression slices,
    # which the codecheck G.FMT.04 rule rejects.)
    start = end + 1
    body = "".join(text.splitlines(keepends=True)[start:])
    try:
        meta = yaml.safe_load(meta_text) or {}
    except yaml.YAMLError as exc:
        team_logger.warning("malformed frontmatter YAML: %s", exc)
        raise ValueError(f"malformed frontmatter YAML: {exc}") from exc
    if not isinstance(meta, dict):
        raise ValueError(f"frontmatter root is not a mapping: {type(meta).__name__}")
    return meta, body


def write_frontmatter(meta: dict, body: str) -> str:
    """Serialize ``meta`` + ``body`` into a frontmatter-prefixed document."""
    meta_text = yaml.safe_dump(meta, sort_keys=False, allow_unicode=True).strip()
    return f"{_FRONTMATTER_DELIM}\n{meta_text}\n{_FRONTMATTER_DELIM}\n{body}"


def atomic_write(path: Path, text: str) -> None:
    """Atomically write ``text`` to ``path`` with a unique per-writer temp file.

    A fixed ``<name>.tmp`` name is shared by concurrent writers to the same
    target: one writer's ``replace()`` can consume another's temp file
    (``FileNotFoundError``) or publish another writer's content, and readers
    can observe a truncated/empty target.  A unique temp name in the same
    directory keeps each writer's publish atomic across threads and processes,
    while ``os.replace`` stays on the same filesystem.

    ``os.open(..., 0o666)`` lets the process umask apply naturally (exactly as
    ``Path.write_text`` does), avoiding ``mkstemp``'s fixed 0600 mode and any
    process-global umask read/write at import time.  Existing target mode is
    preserved explicitly.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    # Keep the temp name short: embedding path.name can exceed NAME_MAX/MAX_PATH
    # for long member names, while the pid + uuid4 suffix already makes it unique.
    tmp = path.parent / f".{os.getpid()}.{uuid.uuid4().hex}.tmp"
    fd = None
    try:
        fd = os.open(
            tmp,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0),
            0o666,
        )
        with os.fdopen(fd, "w", encoding="utf-8") as staged:
            fd = None  # ownership transferred to staged
            staged.write(text)
            staged.flush()
            os.fsync(staged.fileno())
        try:
            mode = stat.S_IMODE(path.stat().st_mode)
        except FileNotFoundError:
            pass  # new file: os.open already applied the process umask
        else:
            os.chmod(tmp, mode)
        # On Windows a concurrent reader holding an open handle to path
        # raises a transient PermissionError (WinError 5) on replace; retry
        # briefly instead of failing the writer for a sharing violation.
        deadline = time.monotonic() + _WIN_REPLACE_RETRY_SECONDS if sys.platform == "win32" else 0.0
        while True:
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                if sys.platform != "win32" or time.monotonic() >= deadline:
                    raise
                time.sleep(_WIN_RETRY_INTERVAL_SECONDS)
    except BaseException:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        _cleanup_tmp(tmp)
        raise

__all__ = [
    "atomic_write",
    "body_sha256",
    "is_evolved",
    "read_frontmatter",
    "write_frontmatter",
]
