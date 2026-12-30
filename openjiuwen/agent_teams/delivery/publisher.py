"""Publish a frozen candidate to a validated target directory.

Publication is intentionally conservative:

* the frozen payload is re-hashed and must match ``candidate_digest`` exactly;
* every destination must stay inside ``publish_target_dir``;
* ``protected_paths`` (original attachments / user-owned files) are never
  overwritten, and an existing file with different content is a conflict;
* a target file that already matches byte-for-byte is an idempotent replay.

All conflict checks run before the first write. Individual files are written
through a same-directory temp file + ``os.replace`` so an interrupted publish
never leaves a truncated destination.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path, PurePosixPath
import tempfile

from openjiuwen.agent_teams.delivery.freezer import (
    DeliveryFreezeError,
    PAYLOAD_DIR_NAME,
    compute_tree_digest,
    _normalize_relative,
    _sha256_file,
    _within,
)
from openjiuwen.agent_teams.delivery.models import CandidateManifest, DeliveryRegistration


@dataclass(frozen=True)
class PublishResult:
    """Outcome of one publish attempt."""

    ok: bool
    reason: str = ""
    published_paths: list[str] = field(default_factory=list)

    @classmethod
    def success(cls, published_paths: list[str]) -> "PublishResult":
        return cls(ok=True, published_paths=published_paths)

    @classmethod
    def fail(cls, reason: str) -> "PublishResult":
        return cls(ok=False, reason=reason)


def _protected_conflict(target: Path, protected: list[Path]) -> bool:
    for guarded in protected:
        if target == guarded or _within(guarded, target):
            return True
    return False


def _copy_atomic(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{destination.name}.", dir=str(destination.parent))
    temp_path = Path(temp_name)
    try:
        with source.open("rb") as reader, os.fdopen(fd, "wb") as writer:
            for chunk in iter(lambda: reader.read(1024 * 1024), b""):
                writer.write(chunk)
            writer.flush()
            os.fsync(writer.fileno())
        os.replace(temp_path, destination)
    except BaseException:
        try:
            temp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def publish_candidate(
    *,
    registration: DeliveryRegistration,
    manifest: CandidateManifest,
    candidate_dir: str | Path,
) -> PublishResult:
    """Publish one frozen candidate; never partially overwrite on conflict."""
    if not manifest.safe:
        reasons = ", ".join(manifest.unsafe_reasons + manifest.input_anomalies)
        return PublishResult.fail(f"candidate is unsafe: {reasons or 'security check failed'}")

    directory = Path(candidate_dir)
    payload = directory / PAYLOAD_DIR_NAME

    try:
        actual_digest = compute_tree_digest(payload)
    except DeliveryFreezeError as exc:
        return PublishResult.fail(str(exc))
    if actual_digest != manifest.candidate_digest:
        return PublishResult.fail(
            "candidate digest mismatch: frozen payload no longer matches the manifest"
        )

    target_root = Path(registration.publish_target_dir)
    try:
        target_root_resolved = target_root.resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        return PublishResult.fail(f"publish target cannot be resolved: {exc}")

    protected: list[Path] = []
    for raw in registration.protected_paths:
        protected_path = Path(raw)
        if not protected_path.is_absolute():
            protected_path = target_root / protected_path
        try:
            protected.append(protected_path.resolve(strict=False))
        except (OSError, RuntimeError):
            protected.append(protected_path.absolute())

    declared_allowed: set[str] | None = None
    if registration.publish_scope == "declared_only":
        declared_allowed = {
            norm
            for raw in (*registration.required_paths, *registration.extra_publish_paths)
            if (norm := _normalize_relative(raw)) is not None
        }

    if registration.baseline_root:
        if declared_allowed is None or target_root.is_symlink() or target_root.absolute() != target_root_resolved:
            return PublishResult.fail("Invalid incremental publish root")
        inherited = set(registration.baseline_hashes) - set(registration.deleted_paths)
        entries = {entry.relative_path: entry.sha256 for entry in manifest.files}
        if not inherited.issubset(entries) or set(entries).intersection(registration.deleted_paths):
            return PublishResult.fail("Incomplete repository or deleted paths restored")
        for name in inherited - declared_allowed:
            if entries[name] != registration.baseline_hashes[name]:
                return PublishResult.fail(f"Undeclared baseline modification: {name}")
        declared_allowed.update(inherited)
        if target_root.exists():
            try:
                if compute_tree_digest(target_root) != manifest.candidate_digest:
                    return PublishResult.fail("Incremental publication target already occupied")
            except (OSError, DeliveryFreezeError) as exc:
                return PublishResult.fail(str(exc))

    writes: list[tuple[Path, Path]] = []
    for entry in manifest.files:
        relative = PurePosixPath(entry.relative_path)
        if relative.is_absolute() or ".." in relative.parts:
            return PublishResult.fail(f"invalid candidate path: {entry.relative_path}")
        if declared_allowed is not None:
            normalized_entry = _normalize_relative(entry.relative_path)
            if normalized_entry is None or normalized_entry not in declared_allowed:
                return PublishResult.fail(
                    f"undeclared candidate path in declared_only mode: {entry.relative_path}"
                )
        source = payload.joinpath(*relative.parts)
        if not source.is_file() or source.is_symlink():
            return PublishResult.fail(f"frozen file is missing or not regular: {entry.relative_path}")

        destination = target_root.joinpath(*relative.parts)
        try:
            destination_resolved = destination.resolve(strict=False)
        except (OSError, RuntimeError) as exc:
            return PublishResult.fail(f"target path cannot be resolved: {entry.relative_path} ({exc})")
        if not _within(target_root_resolved, destination_resolved):
            return PublishResult.fail(
                f"target path escapes publish_target_dir: {entry.relative_path}"
            )
        if _protected_conflict(destination_resolved, protected):
            return PublishResult.fail(
                f"target path conflicts with a protected original: {entry.relative_path}"
            )

        if destination.exists() or destination.is_symlink():
            if destination.is_symlink() or not destination.is_file():
                return PublishResult.fail(
                    f"target path is not a regular file: {entry.relative_path}"
                )
            if _sha256_file(destination) != entry.sha256:
                return PublishResult.fail(
                    f"refusing to overwrite an existing user file: {entry.relative_path}"
                )
            continue

        writes.append((source, destination))

    try:
        if registration.baseline_root and writes:
            with tempfile.TemporaryDirectory(dir=target_root.parent, prefix=".publishing-") as tmp:
                ready = Path(tmp) / "repository"
                for source, destination in writes:
                    _copy_atomic(source, ready / destination.relative_to(target_root))
                if compute_tree_digest(ready) != manifest.candidate_digest or target_root.exists():
                    return PublishResult.fail("Incremental publication changed during preparation")
                ready.rename(target_root)
        else:
            for source, destination in writes:
                _copy_atomic(source, destination)
    except (OSError, DeliveryFreezeError) as exc:
        return PublishResult.fail(f"failed to write published file: {exc}")

    return PublishResult.success([entry.relative_path for entry in manifest.files])
