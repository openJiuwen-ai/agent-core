"""Freeze a deterministic, safe candidate snapshot from an output root.

The freezer treats the output root as untrusted:

* symlinks are dereferenced only when they resolve to a regular file that is
  still inside the output root — escaping links, dangling links, loops and
  symlinked directories are rejected;
* FIFOs / sockets / devices are rejected;
* every valid regular file is snapshotted (the required-path whitelist is
  never used to filter the snapshot, so extra legal entry points and
  dependency files survive);
* ``required_paths`` are checked independently for missing / empty files;
* optional input baselines detect tampering or removal of original inputs.

Payload files live under ``<staging>/payload/`` and the manifest at
``<staging>/manifest.json``. The candidate digest is a SHA-256 over the sorted
canonical ``(path, size, sha256)`` list, independent of walk order.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import stat
from typing import Any, Iterable

from openjiuwen.agent_teams.delivery.models import (
    CandidateManifest,
    FileDigestEntry,
)

PAYLOAD_DIR_NAME = "payload"
MANIFEST_FILE_NAME = "manifest.json"


class DeliveryFreezeError(Exception):
    """Internal freeze failure (caught by the manager, never escapes it)."""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _within(base: Path, candidate: Path) -> bool:
    try:
        candidate.relative_to(base)
        return True
    except ValueError:
        return False


def _normalize_relative(value: Any) -> str | None:
    raw = str(value or "").strip().replace("\\", "/")
    if not raw:
        return None
    path = PurePosixPath(raw)
    if path.is_absolute() or ".." in path.parts:
        return None
    return path.as_posix()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _copy_and_hash(source: Path, destination: Path) -> tuple[int, str]:
    digest = hashlib.sha256()
    size = 0
    destination.parent.mkdir(parents=True, exist_ok=True)
    with source.open("rb") as reader, destination.open("wb") as writer:
        for chunk in iter(lambda: reader.read(1024 * 1024), b""):
            size += len(chunk)
            digest.update(chunk)
            writer.write(chunk)
        writer.flush()
        os.fsync(writer.fileno())
    return size, digest.hexdigest()


def compute_candidate_digest(entries: Iterable[FileDigestEntry]) -> str:
    """Hash the sorted canonical file list into one deterministic digest."""
    ordered = sorted(entries, key=lambda entry: entry.relative_path)
    canonical = json.dumps(
        [
            {
                "path": entry.relative_path,
                "size": entry.size,
                "sha256": entry.sha256,
            }
            for entry in ordered
        ],
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _resolve_source(
    path: Path,
    root_resolved: Path,
    relative: str,
    unsafe_reasons: list[str],
) -> Path | None:
    """Resolve one directory entry to a readable regular file or reject it."""
    if path.is_symlink():
        try:
            resolved = path.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            unsafe_reasons.append(f"symlink loop or dangling link: {relative} ({exc})")
            return None
        if not _within(root_resolved, resolved):
            unsafe_reasons.append(f"symlink escapes output root: {relative}")
            return None
        if not resolved.is_file():
            unsafe_reasons.append(f"symlink target is not a regular file: {relative}")
            return None
        return resolved

    try:
        mode = path.lstat().st_mode
    except OSError as exc:
        unsafe_reasons.append(f"unreadable entry: {relative} ({exc})")
        return None
    if stat.S_ISREG(mode):
        return path
    unsafe_reasons.append(f"non-regular file: {relative}")
    return None


def _check_required_paths(
    root: Path,
    required_paths: Iterable[str],
    entries_by_path: dict[str, FileDigestEntry],
) -> tuple[list[str], list[str], list[str]]:
    normalized: list[str] = []
    missing: list[str] = []
    empty: list[str] = []
    for raw in required_paths:
        relative = _normalize_relative(raw)
        if relative is None:
            missing.append(str(raw))
            continue
        normalized.append(relative)
        entry = entries_by_path.get(relative)
        if entry is None:
            missing.append(relative)
            continue
        if entry.size == 0:
            empty.append(relative)
    return normalized, missing, empty


def _check_input_digests(
    root: Path,
    root_resolved: Path,
    input_digests: dict[str, Any] | None,
) -> list[str]:
    anomalies: list[str] = []
    for raw_key, expected in (input_digests or {}).items():
        raw = str(raw_key).strip()
        if not raw:
            continue
        candidate = Path(raw)
        if candidate.is_absolute():
            path = candidate
            label = raw
        else:
            relative = _normalize_relative(raw)
            if relative is None:
                anomalies.append(f"invalid input path: {raw}")
                continue
            path = root.joinpath(*PurePosixPath(relative).parts)
            label = relative

        if path.is_symlink():
            try:
                path = path.resolve(strict=True)
            except (OSError, RuntimeError):
                anomalies.append(f"input missing or unresolvable: {label}")
                continue
        if not candidate.is_absolute() and not _within(root_resolved, path.resolve()):
            anomalies.append(f"input path escapes output root: {label}")
            continue
        if not path.is_file():
            anomalies.append(f"input missing: {label}")
            continue
        try:
            actual = _sha256_file(path)
        except OSError as exc:
            anomalies.append(f"input unreadable: {label} ({exc})")
            continue
        if str(expected or "") and actual != str(expected):
            anomalies.append(f"input digest mismatch: {label}")
    return anomalies


def freeze_candidate(
    *,
    output_root: str | Path,
    required_paths: Iterable[str],
    task_id: str,
    review_round: int,
    staging_dir: str | Path,
    input_digests: dict[str, Any] | None = None,
    publish_scope: str = "all",
    extra_publish_paths: Iterable[str] = (),
) -> CandidateManifest:
    """Snapshot ``output_root`` into ``staging_dir`` and return its manifest.

    Raises:
        DeliveryFreezeError: the output root is missing / not a directory.
    """
    if publish_scope not in {"all", "declared_only"}:
        raise DeliveryFreezeError(f"unsupported publish_scope: {publish_scope}")

    root = Path(output_root)
    if not root.exists() or not root.is_dir():
        raise DeliveryFreezeError(f"output root is not a directory: {output_root}")
    try:
        root_resolved = root.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise DeliveryFreezeError(f"output root cannot be resolved: {output_root} ({exc})") from exc

    declared_set: set[str] | None = None
    if publish_scope == "declared_only":
        declared_set = set()
        for raw in (*required_paths, *extra_publish_paths):
            norm = _normalize_relative(raw)
            if norm:
                declared_set.add(norm)

    staging = Path(staging_dir)
    payload = staging / PAYLOAD_DIR_NAME
    payload.mkdir(parents=True, exist_ok=True)

    entries: list[FileDigestEntry] = []
    ignored_staging_files: list[str] = []
    unsafe_reasons: list[str] = []

    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(dirpath)
        for name in list(dirnames):
            directory = current / name
            if directory.is_symlink():
                relative = directory.relative_to(root).as_posix()
                if declared_set is None or any(item.startswith(f"{relative}/") for item in declared_set):
                    unsafe_reasons.append(f"symlinked directory not allowed: {relative}")
                dirnames.remove(name)

        for name in filenames:
            path = current / name
            try:
                relative = path.relative_to(root).as_posix()
            except ValueError:
                unsafe_reasons.append(f"entry escapes output root: {path}")
                continue
            if declared_set is not None and relative not in declared_set:
                ignored_staging_files.append(relative)
                continue
            source = _resolve_source(path, root_resolved, relative, unsafe_reasons)
            if source is None:
                continue
            destination = payload.joinpath(*PurePosixPath(relative).parts)
            try:
                size, digest = _copy_and_hash(source, destination)
            except OSError as exc:
                unsafe_reasons.append(f"unreadable file: {relative} ({exc})")
                try:
                    destination.unlink(missing_ok=True)
                except OSError:
                    pass
                continue
            entries.append(
                FileDigestEntry(relative_path=relative, size=size, sha256=digest)
            )

    entries_by_path = {entry.relative_path: entry for entry in entries}
    normalized_required, missing_required, empty_required = _check_required_paths(
        root, required_paths, entries_by_path
    )
    input_anomalies = _check_input_digests(root, root_resolved, input_digests)

    manifest = CandidateManifest(
        task_id=str(task_id),
        review_round=int(review_round),
        candidate_digest=compute_candidate_digest(entries),
        created_at=_now_iso(),
        files=sorted(entries, key=lambda entry: entry.relative_path),
        required_paths=normalized_required,
        missing_required=missing_required,
        empty_required=empty_required,
        ignored_staging_files=sorted(ignored_staging_files),
        input_anomalies=input_anomalies,
        unsafe_reasons=unsafe_reasons,
        safe=not unsafe_reasons and not input_anomalies,
        staging_token=staging.name,
    )
    return manifest


def compute_tree_digest(directory: str | Path) -> str:
    """Recompute the candidate digest from files actually present on disk.

    The tree must contain only regular files (no symlinks / special files).
    Raises ``DeliveryFreezeError`` when that is violated.
    """
    root = Path(directory)
    if not root.is_dir():
        raise DeliveryFreezeError(f"candidate payload is missing: {directory}")
    entries: list[FileDigestEntry] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(dirpath)
        for name in dirnames:
            if (current / name).is_symlink():
                raise DeliveryFreezeError(
                    f"candidate contains a symlinked directory: {current / name}"
                )
        for name in filenames:
            path = current / name
            if path.is_symlink() or not path.is_file():
                raise DeliveryFreezeError(f"candidate contains a non-regular file: {path}")
            relative = path.relative_to(root).as_posix()
            entries.append(
                FileDigestEntry(
                    relative_path=relative,
                    size=path.stat().st_size,
                    sha256=_sha256_file(path),
                )
            )
    return compute_candidate_digest(entries)
