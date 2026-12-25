# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Shared path helpers for the local sys_operation backends.

``Path.resolve()`` on Windows goes through ``ntpath.realpath`` ->
``GetFinalPathNameByHandleW``.  That call can raise ``WinError 998``
(ERROR_NOACCESS) or block when a filter driver (AV / sync client) sits in the
stack, and it is reached from the hot path of most filesystem and shell
operations.  The helpers here keep that call out of the common path and make
its failure degrade instead of propagating.

Note on blocking: a native call that never returns cannot be interrupted from
Python, so ``safe_resolve`` only guards against exceptions.  Callers should
avoid invoking it per-operation on the hot path.
"""

from __future__ import annotations

import os
import pathlib

from openjiuwen.core.common.logging import sys_operation_logger

__all__ = [
    'safe_resolve',
    'lexical_path',
    'path_identity_key',
    'is_within',
    'is_within_resolved',
]


def lexical_path(path: str | os.PathLike) -> pathlib.Path:
    """Absolute, normalised path without touching the filesystem.

    Equivalent to ``Path.resolve()`` for paths that contain no symlink, but
    never issues the native handle query.
    """
    return pathlib.Path(os.path.abspath(os.path.normpath(pathlib.Path(path).expanduser())))


def _resolve_or_degrade(path: str | os.PathLike) -> tuple[pathlib.Path, bool]:
    """Resolve ``path``, returning ``(resolved_or_lexical, degraded)``.

    ``degraded`` is True when native resolution failed and the lexical
    fallback was used.  A warning is logged in that case: sandbox containment
    then runs at reduced precision (a link inside the root that points outside
    can no longer be detected), and operators must be able to see that.
    """
    candidate = pathlib.Path(path).expanduser()
    try:
        return candidate.resolve(), False
    except (OSError, RuntimeError, ValueError) as exc:
        sys_operation_logger.warning(
            "[path_safety] path resolution degraded; using lexical path. "
            "candidate=%s error=%s",
            candidate,
            exc,
        )
        return lexical_path(candidate), True


def safe_resolve(path: str | os.PathLike) -> pathlib.Path:
    """Resolve symlinks, degrading to the lexical absolute path on failure.

    Any error from the native resolution is swallowed (after a warning): the
    sandbox must not surface a filesystem quirk as a hard failure, and a
    lexical fallback still supports the containment comparison.
    """
    resolved, _degraded = _resolve_or_degrade(path)
    return resolved


def path_identity_key(path: str | os.PathLike) -> str:
    """Return a stable cross-process key that folds directory aliases.

    Used for file-lock identity.  The enclosing directory is identified by
    ``os.stat`` (``st_dev``/``st_ino``) rather than by ``realpath``: a junction
    or symlink pointing at a directory reports the same device and inode as its
    target, so ``real/a.txt`` and ``link/a.txt`` share a key.  The leaf name is
    kept lexical and appended, which keeps the key stable whether or not the
    file itself already exists (it must not switch identities the moment the
    file appears).  A path whose directory cannot be stat'ed falls back to its
    lexical form.

    Limitation: a link on the *leaf* itself (one file name pointing at another)
    is not folded -- that would need to resolve the leaf, which is the native
    handle query this module exists to keep out of the lock hot path.  All
    processes of one deployment share the same key derivation, so they agree
    with each other for every directory alias.
    """
    lexical = lexical_path(path)
    directory = lexical.parent
    try:
        st = os.stat(directory)
    except (OSError, ValueError):
        return str(lexical)
    inode = getattr(st, 'st_ino', 0)
    if not inode:
        return str(lexical)
    return ':'.join(
        [
            f'{getattr(st, "st_dev", 0)}:{inode}',
            os.path.normcase(lexical.name),
        ]
    )


def is_within(path: pathlib.Path, root: pathlib.Path) -> bool:
    """Whether ``path`` equals or is nested under ``root``."""
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def is_within_resolved(
    candidate: pathlib.Path,
    roots: list[pathlib.Path],
    *,
    lexical_roots: list[pathlib.Path] | tuple[pathlib.Path, ...] = (),
) -> bool:
    """Whether ``candidate`` is contained in any of ``roots``.

    ``roots`` must be the **resolved** sandbox roots (callers derive them with
    ``safe_resolve``).  Candidate resolution is attempted once and, when it
    succeeds, its result is the only thing compared: that is what makes a
    symlink pointing outside a root a rejection rather than a pass.

    When candidate resolution fails the comparison degrades to the lexical
    candidate.  In that branch ``lexical_roots`` -- the sandbox roots as
    configured, before resolution -- are also consulted.  A root that is itself
    a symlink (macOS ``/var`` -> ``/private/var``, a workspace junction) would
    otherwise reject a legitimate child merely because the candidate could not
    be resolved.  Only the lexical candidate is ever compared in that branch;
    candidate views are never OR-ed together.
    """
    resolved_candidate, degraded = _resolve_or_degrade(candidate)
    if not degraded:
        return any(is_within(resolved_candidate, root) for root in roots)
    lexical_candidate = lexical_path(candidate)
    views = [*roots, *lexical_roots]
    return any(is_within(lexical_candidate, root) for root in views)
