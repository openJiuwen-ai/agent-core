"""Task-isolated persistent storage for delivery hardening.

Layout (root defaults to ``plans_dir.parent / "delivery"``)::

    <root>/<safe task id>/
        registration.json
        rework_baseline.json
        outcome.json
        candidates/r<round>_<digest[:12]>/{manifest.json,<files...>}
        checks/r<round>_<digest[:12]>/<reviewer>_<hash>.json
        reviews/r<round>_<identity>.json    # reviewer observations and regressions
    preserved/<label>_r<round>_<digest[:12]>/
        _staging_<token>/            # unreferenced half-products

Every JSON state write is a temporary file followed by ``os.replace``. A
candidate directory is assembled and manifested in a staging sibling and only
then atomically renamed into ``candidates/`` — an interrupted freeze leaves a
``_staging_*`` directory behind that no record references, and a retry simply
allocates a new one.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import uuid
from typing import Any

from openjiuwen.agent_teams.delivery.freezer import (
    PAYLOAD_DIR_NAME,
    DeliveryFreezeError,
    _sha256_file,
    compute_tree_digest,
)
from openjiuwen.agent_teams.delivery.models import (
    CandidateManifest,
    DeliveryOutcome,
    DeliveryRegistration,
    DeliveryRuling,
    VerificationCheckRecord,
)
from openjiuwen.core.common.logging import team_logger


class DeliveryStoreError(Exception):
    """Internal failure to persist delivery state (never escapes the manager)."""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _safe_token(value: str, fallback: str = "item") -> str:
    normalized = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(value or "").strip())
    normalized = normalized.strip("._-")
    return normalized[:96] or fallback


def _atomic_write_text(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` via a same-directory temp file + replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
    except BaseException:
        try:
            temp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _write_json(path: Path, data: dict[str, Any]) -> None:
    _atomic_write_text(
        path,
        json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True),
    )


def _read_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        team_logger.warning("Failed to read delivery json %s: %s", path, exc)
        return None
    return loaded if isinstance(loaded, dict) else None


def _validator_files(root: Path) -> dict[str, str]:
    files = {}
    for folder in (root / "script", root / "fixtures"):
        if folder.is_symlink() or not folder.is_dir():
            raise DeliveryStoreError("invalid validator snapshot directory")
        for path in folder.rglob("*"):
            if path.is_symlink() or not (path.is_file() or path.is_dir()):
                raise DeliveryStoreError("unexpected link or special file in validator")
            if path.is_file():
                files[path.relative_to(root).as_posix()] = _sha256_file(path)
    return files


def validator_intact(spec: dict[str, Any]) -> bool:
    script = Path(spec.get("frozen_script") or "")
    try:
        if script.is_symlink() or not script.is_file() or _sha256_file(script) != spec.get("script_sha256"):
            return False
        if "file_hashes" not in spec:  # Older single-file registrations.
            return not spec.get("resources")
        return _validator_files(Path(spec["snapshot_dir"])) == spec["file_hashes"]
    except (OSError, DeliveryStoreError):
        return False


class DeliveryStore:
    """Per-task persistent store.

    Construction is free: no directory is created until the first write, so a
    manager can resolve the root for every ordinary request without side
    effects.
    """

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)

    @classmethod
    def for_plans_dir(cls, plans_dir: str | Path) -> "DeliveryStore":
        """Build the default store root from the team plan directory."""
        return cls(Path(plans_dir).parent / "delivery")

    def task_dir(self, task_id: str) -> Path:
        """Return the isolated directory of one task."""
        return self.root / _safe_token(task_id, "task")

    def registration_path(self, task_id: str) -> Path:
        return self.task_dir(task_id) / "registration.json"

    def outcome_path(self, task_id: str) -> Path:
        return self.task_dir(task_id) / "outcome.json"

    def rework_baseline_path(self, task_id: str) -> Path:
        return self.task_dir(task_id) / "rework_baseline.json"

    def rulings_path(self, task_id: str) -> Path:
        return self.task_dir(task_id) / "rulings.json"

    def validators_dir(self, task_id: str, version_num: int) -> Path:
        return self.task_dir(task_id) / "validators" / f"v{int(version_num)}"

    def candidate_dir(self, task_id: str, review_round: int, digest: str) -> Path:
        return self.task_dir(task_id) / "candidates" / f"r{int(review_round)}_{digest[:12]}"

    def checks_dir(self, task_id: str, review_round: int, digest: str) -> Path:
        return self.task_dir(task_id) / "checks" / f"r{int(review_round)}_{digest[:12]}"

    def allocate_staging_dir(self, task_id: str) -> Path:
        """Create a unique staging directory under the task's internal area."""
        staging = self.task_dir(task_id) / f"_staging_{uuid.uuid4().hex}"
        staging.mkdir(parents=True, exist_ok=True)
        return staging

    # -- registration ------------------------------------------------------

    def write_registration(self, registration: DeliveryRegistration) -> Path:
        path = self.registration_path(registration.task_id)
        _write_json(path, registration.model_dump(mode="json"))
        return path

    def read_registration(self, task_id: str) -> DeliveryRegistration | None:
        data = _read_json(self.registration_path(task_id))
        if data is None:
            return None
        try:
            return DeliveryRegistration.model_validate(data)
        except ValueError as exc:
            team_logger.warning("Invalid delivery registration for %s: %s", task_id, exc)
            return None

    # -- candidates --------------------------------------------------------

    def write_manifest_to(self, candidate_dir: Path, manifest: CandidateManifest) -> None:
        """Write the manifest inside an assembled candidate directory."""
        _write_json(candidate_dir / "manifest.json", manifest.model_dump(mode="json"))

    def read_manifest_file(self, path: Path) -> CandidateManifest | None:
        data = _read_json(path)
        if data is None:
            return None
        try:
            return CandidateManifest.model_validate(data)
        except ValueError as exc:
            team_logger.warning("Invalid delivery manifest %s: %s", path, exc)
            return None

    def read_manifest(self, task_id: str, review_round: int, digest: str) -> CandidateManifest | None:
        path = self.candidate_dir(task_id, review_round, digest) / "manifest.json"
        return self.read_manifest_file(path)

    def persist_candidate(
        self,
        task_id: str,
        manifest: CandidateManifest,
        staging_dir: str | Path,
    ) -> tuple[Path, CandidateManifest]:
        """Atomically place an assembled staging directory into ``candidates``.

        The manifest is first written *inside* staging, then the whole
        directory is renamed. An existing target with the same digest is an
        idempotent replay (the new staging is discarded); a different digest
        for the same slot is rejected.
        """
        staging = Path(staging_dir)
        if not staging.is_dir():
            raise DeliveryStoreError(f"staging directory is missing: {staging}")

        manifest = manifest.model_copy(update={"staging_token": staging.name})
        self.write_manifest_to(staging, manifest)

        target = self.candidate_dir(task_id, manifest.review_round, manifest.candidate_digest)
        if target.exists():
            existing = self.read_manifest_file(target / "manifest.json")
            if existing is not None and existing.candidate_digest == manifest.candidate_digest:
                shutil.rmtree(staging, ignore_errors=True)
                return target, existing
            raise DeliveryStoreError(
                f"candidate slot conflict at {target} for digest {manifest.candidate_digest}"
            )

        target.parent.mkdir(parents=True, exist_ok=True)
        os.replace(staging, target)
        return target, manifest

    def list_candidates(self, task_id: str) -> list[tuple[CandidateManifest, Path]]:
        """Return every persisted candidate ordered by review round."""
        candidates_root = self.task_dir(task_id) / "candidates"
        if not candidates_root.is_dir():
            return []
        found: list[tuple[CandidateManifest, Path]] = []
        for path in sorted(candidates_root.iterdir()):
            if not path.is_dir() or not path.name.startswith("r"):
                continue
            manifest = self.read_manifest_file(path / "manifest.json")
            if manifest is not None:
                found.append((manifest, path))
        found.sort(key=lambda item: (item[0].review_round, item[0].candidate_digest))
        return found

    def adopt_staged_candidate(
        self,
        task_id: str,
        review_round: int,
    ) -> CandidateManifest | None:
        """Promote an interrupted staging snapshot into ``candidates/``.

        A freeze writes its manifest inside the staging directory, and the
        review round is opened *after* the freeze, so a process that dies
        between the CAS and the rename leaves a complete, self-describing
        snapshot behind. Recovery only adopts a staging whose manifest
        matches this task and the current round; anything else stays an
        unreferenced internal half-product.
        """
        task_dir = self.task_dir(task_id)
        if not task_dir.is_dir():
            return None
        staged: list[tuple[str, Path, CandidateManifest]] = []
        for staging in task_dir.glob("_staging_*"):
            manifest = self.read_manifest_file(staging / "manifest.json")
            if manifest is None:
                continue
            if manifest.task_id != str(task_id):
                continue
            if int(manifest.review_round) != int(review_round):
                continue
            staged.append((str(manifest.created_at or ""), staging, manifest))
        # Newest snapshot first: an interrupted run may leave several staging
        # directories behind, and only the most recent one can be the round the
        # task database is waiting for.
        staged.sort(key=lambda item: item[0], reverse=True)
        for _, staging, manifest in staged:
            try:
                actual = compute_tree_digest(staging / PAYLOAD_DIR_NAME)
            except DeliveryFreezeError as exc:
                team_logger.warning(
                    "Staged delivery candidate for task %s is incomplete: %s",
                    task_id,
                    exc,
                )
                continue
            if actual != manifest.candidate_digest:
                team_logger.warning(
                    "Staged delivery candidate for task %s does not match its manifest; "
                    "refusing to adopt it",
                    task_id,
                )
                continue
            try:
                _, persisted = self.persist_candidate(task_id, manifest, staging)
            except DeliveryStoreError as exc:
                team_logger.warning(
                    "Could not adopt staged delivery candidate for task %s: %s",
                    task_id,
                    exc,
                )
                continue
            team_logger.info(
                "Recovered staged delivery candidate for task %s round %s (%s)",
                task_id,
                review_round,
                persisted.candidate_digest[:12],
            )
            return persisted
        return None

    def latest_manifest(self, task_id: str, review_round: int) -> CandidateManifest | None:
        """Return the manifest persisted for one exact review round."""
        matches = [
            manifest
            for manifest, _ in self.list_candidates(task_id)
            if manifest.review_round == review_round
        ]
        return matches[-1] if matches else None

    def latest_safe_candidate(self, task_id: str) -> tuple[CandidateManifest, Path] | None:
        """Return the newest safe candidate snapshot, if any."""
        for manifest, path in reversed(self.list_candidates(task_id)):
            if manifest.safe:
                return manifest, path
        return None

    def preserve_candidate(
        self,
        task_id: str,
        manifest: CandidateManifest,
        candidate_dir: str | Path,
        *,
        label: str,
    ) -> Path:
        """Copy one candidate to an independent ``preserved/`` location."""
        source = Path(candidate_dir)
        if not source.is_dir():
            raise DeliveryStoreError(f"candidate directory is missing: {source}")
        try:
            actual = compute_tree_digest(source / PAYLOAD_DIR_NAME)
        except DeliveryFreezeError as exc:
            raise DeliveryStoreError(
                f"candidate payload cannot be preserved safely: {source} ({exc})"
            ) from exc
        if actual != manifest.candidate_digest:
            raise DeliveryStoreError(
                f"candidate payload does not match its manifest digest: {source}"
            )
        safe_label = _safe_token(label, "preserved")
        target = (
            self.task_dir(task_id)
            / "preserved"
            / f"{safe_label}_r{manifest.review_round}_{manifest.candidate_digest[:12]}_{uuid.uuid4().hex[:8]}"
        )
        target.parent.mkdir(parents=True, exist_ok=True)
        staging = target.parent / f"_staging_{uuid.uuid4().hex}"
        try:
            shutil.copytree(source, staging, symlinks=False)
            os.replace(staging, target)
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        return target

    # -- verification checks ----------------------------------------------

    def _findings_path(self, m: CandidateManifest, reviewer: str) -> Path:
        key = hashlib.sha256(f"{m.candidate_digest}:{reviewer}".encode()).hexdigest()
        return self.task_dir(m.task_id) / "reviews" / f"r{m.review_round}_{key}.json"

    def mark_review_opened(self, manifest: CandidateManifest, reviewer: str) -> bool:
        """First successful reviewer view, scoped to the immutable candidate and reviewer."""
        path = self._findings_path(manifest, reviewer).with_suffix(".opened")
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            path.touch(exist_ok=False)
        except FileExistsError:
            return False
        return True

    def review_opened_at(self, manifest: CandidateManifest, reviewer: str) -> str | None:
        path = self._findings_path(manifest, reviewer).with_suffix(".opened")
        if path.is_symlink() or not path.is_file():
            return None
        return datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat()

    def read_findings(self, m: CandidateManifest, reviewer: str) -> dict:
        return _read_json(self._findings_path(m, reviewer)) or {}

    def save_findings(self, m: CandidateManifest, reviewer: str, values: dict, *, evidence_version: str = "") -> None:
        previous = self.latest_manifest(m.task_id, m.review_round - 1) if m.review_round > 1 else None
        old = self.read_findings(previous, reviewer).get("checks", {}) if previous else {}
        regressions = [k for k, v in values.items()
                       if v.startswith("FAIL ") and str(old.get(k, "")).startswith("PASS ")]
        metadata = {}
        if evidence_version:
            prior = self.read_findings(m, reviewer)
            history = list(prior.get("history", []))
            if prior:
                history.append({k: v for k, v in prior.items() if k != "history"})
            metadata = {"version": evidence_version, "history": history}
        _write_json(self._findings_path(m, reviewer), {
            **metadata,
            "task_id": m.task_id, "review_round": m.review_round, "digest": m.candidate_digest,
            "reviewer": reviewer, "checks": values, "regressions": regressions, "at": _now_iso(),
        })

    def save_check(self, record: VerificationCheckRecord) -> Path:
        """Persist one check record; the same requirement re-run replaces it.

        The filename is keyed by ``(reviewer, requirement)`` only. A re-run
        with a different command, or a retry after a failure / timeout, must
        replace the earlier verdict instead of leaving a stale failing record
        behind that would block the same review round forever.
        """
        directory = self.checks_dir(record.task_id, record.review_round, record.candidate_digest)
        identity = "|".join((record.reviewer, record.requirement))
        suffix = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16]
        path = directory / f"{_safe_token(record.reviewer, 'reviewer')}_{suffix}.json"
        # Retain prior attempts separately. Only the latest participates in gating.
        if path.is_file():
            _write_json(directory / "history" / f"{suffix}_{uuid.uuid4().hex}.json", _read_json(path))
        _write_json(path, record.model_dump(mode="json"))
        return path

    def load_checks(
        self,
        task_id: str,
        review_round: int,
        digest: str,
        reviewer: str | None = None,
    ) -> list[VerificationCheckRecord]:
        """Load check records for one candidate (optionally one reviewer).

        Records are bound to the full candidate digest file name, whose last
        path segment is only a 12-character prefix. A record whose stored
        digest merely shares that prefix belongs to a different candidate and
        is ignored. Multiple records for the same ``(reviewer, requirement)``
        collapse to the newest one (by ``recorded_at``, then write order).
        """
        directory = self.checks_dir(task_id, review_round, digest)
        if not directory.is_dir():
            return []
        records: list[VerificationCheckRecord] = []
        for path in sorted(directory.glob("*.json")):
            data = _read_json(path)
            if data is None:
                continue
            try:
                record = VerificationCheckRecord.model_validate(data)
            except ValueError:
                continue
            if record.candidate_digest != str(digest):
                continue
            if reviewer is not None and record.reviewer != reviewer:
                continue
            records.append(record)
        records.sort(key=lambda record: str(record.recorded_at or ""))
        latest: dict[tuple[str, str], VerificationCheckRecord] = {}
        for record in records:
            latest[(record.reviewer, record.requirement)] = record
        return [latest[key] for key in sorted(latest)]

    # -- outcome / rework baseline ---------------------------------------

    def write_outcome(self, outcome: DeliveryOutcome) -> Path:
        path = self.outcome_path(outcome.task_id)
        _write_json(path, outcome.model_dump(mode="json"))
        return path

    def read_outcome(self, task_id: str) -> DeliveryOutcome | None:
        data = _read_json(self.outcome_path(task_id))
        if data is None:
            return None
        try:
            return DeliveryOutcome.model_validate(data)
        except ValueError:
            return None

    def write_rework_baseline(self, task_id: str, manifest: CandidateManifest) -> Path:
        path = self.rework_baseline_path(task_id)
        _write_json(
            path,
            {
                "task_id": task_id,
                "review_round": manifest.review_round,
                "candidate_digest": manifest.candidate_digest,
                "recorded_at": _now_iso(),
            },
        )
        return path

    # -- rulings, repeated-failure escalation & publish manifest ---------

    def load_rulings(self, task_id: str) -> list[DeliveryRuling]:
        data = _read_json(self.rulings_path(task_id))
        items = data.get("rulings") if isinstance(data, dict) else data
        if not isinstance(items, list):
            return []
        rulings: list[DeliveryRuling] = []
        for item in items:
            try:
                rulings.append(DeliveryRuling.model_validate(item))
            except ValueError:
                continue
        return rulings

    def save_ruling(self, ruling: DeliveryRuling) -> Path:
        rulings = [r for r in self.load_rulings(ruling.task_id) if r.ruling_id != ruling.ruling_id]
        rulings.append(ruling)
        path = self.rulings_path(ruling.task_id)
        _write_json(path, {"rulings": [r.model_dump(mode="json") for r in rulings]})
        return path

    def get_ruling(self, task_id: str, ruling_id: str) -> DeliveryRuling | None:
        target = str(ruling_id or "").strip()
        if not target:
            return None
        for ruling in self.load_rulings(task_id):
            if ruling.ruling_id == target:
                return ruling
        return None

    def repeated_failed_checks(
        self,
        task_id: str,
        review_round: int,
        reviewer: str,
    ) -> list[str]:
        """Return check IDs that failed consecutively in ``review_round - 1`` and ``review_round``."""
        if review_round < 2:
            return []
        curr = self.latest_manifest(task_id, review_round)
        prev = self.latest_manifest(task_id, review_round - 1)
        if curr is None or prev is None:
            return []
        curr_checks = self.read_findings(curr, reviewer).get("checks", {})
        prev_checks = self.read_findings(prev, reviewer).get("checks", {})
        return sorted(
            key
            for key, val in curr_checks.items()
            if str(val).startswith("FAIL ") and str(prev_checks.get(key, "")).startswith("FAIL ")
        )

    @staticmethod
    def format_publish_manifest(
        manifest: CandidateManifest,
        published_paths: list[str],
        *,
        validator_version: int = 0,
    ) -> str:
        """Build a concise, tamper-evident Publish Manifest for Leader user summaries."""
        by_path = {entry.relative_path: entry for entry in manifest.files}
        items = []
        for rel in published_paths:
            entry = by_path.get(rel)
            if entry is not None:
                items.append(f"{rel} ({entry.size}B, sha256:{entry.sha256[:12]})")
            else:
                items.append(rel)
        val_tag = f", validator=v{validator_version}" if validator_version else ""
        return (
            f"Publish Manifest [r{manifest.review_round}:{manifest.candidate_digest[:12]}{val_tag}]: "
            + (", ".join(items) if items else "(none)")
        )

    # -- validator snapshots -----------------------------------------------

    @staticmethod
    def _copy_fixture(src: Path, dest_dir: Path) -> str:
        if src.is_symlink():
            raise DeliveryStoreError("fixture must not be a symbolic link")
        if src.is_dir():
            if any(p.is_symlink() or not (p.is_dir() or p.is_file()) for p in src.rglob("*")):
                raise DeliveryStoreError("fixture contains link or special file")
            dest_dir.mkdir(parents=True, exist_ok=True)
            target = dest_dir / src.name
            shutil.copytree(src, target, symlinks=False)
            return str(target)
        if src.is_file():
            dest_dir.mkdir(parents=True, exist_ok=True)
            target = dest_dir / src.name
            shutil.copy2(src, target)
            return str(target)
        raise DeliveryStoreError(f"validator fixture missing or unreadable: {src}")

    def _assemble_validator_dir(
        self,
        target_dir: Path,
        version_num: int,
        *,
        script_src: Path,
        positive_src: Path,
        negative_srcs: list[Path],
        resources: tuple[str, ...] = (),
        reason: str = "",
        expected_files: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        if not script_src.is_file():
            raise DeliveryStoreError(f"validator script missing: {script_src}")
        target_dir.parent.mkdir(parents=True, exist_ok=True)
        staging = target_dir.parent / f"_staging_{uuid.uuid4().hex}"
        try:
            script_dir = staging / "script"
            script_dir.mkdir(parents=True, exist_ok=True)
            staged_script = script_dir / script_src.name
            shutil.copy2(script_src.resolve(strict=True), staged_script)
            script_sha = _sha256_file(staged_script)
            for name in resources:
                relative = Path(name)
                source = script_src.parent / relative
                invalid_resource = relative.is_absolute() or ".." in relative.parts or source == script_src
                if invalid_resource or not source.is_file() or source.resolve() != source.absolute():
                    raise DeliveryStoreError(f"unsafe or missing validator resource: {name}")
                dest = script_dir / relative
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, dest)

            self._copy_fixture(positive_src, staging / "fixtures" / "positive")
            for idx, neg in enumerate(negative_srcs):
                self._copy_fixture(neg, staging / "fixtures" / f"negative_{idx}")

            spec = {
                "version": int(version_num),
                "snapshot_dir": str(target_dir),
                "frozen_script": str(target_dir / "script" / script_src.name),
                "script_sha256": script_sha,
                "resources": list(resources),
                "file_hashes": _validator_files(staging),
                "frozen_positive": str(
                    target_dir / "fixtures" / "positive" / positive_src.name
                ),
                "frozen_negatives": [
                    str(target_dir / "fixtures" / f"negative_{idx}" / neg.name)
                    for idx, neg in enumerate(negative_srcs)
                ],
                "erratum_reason": str(reason or ""),
            }
            if expected_files is not None and expected_files != spec["file_hashes"]:
                raise DeliveryStoreError("validator changed during promotion")
            _write_json(staging / "validator.json", spec)

            if target_dir.exists():
                existing = _read_json(target_dir / "validator.json")
                if existing == spec and validator_intact(existing):
                    shutil.rmtree(staging, ignore_errors=True)
                    return existing
                raise DeliveryStoreError(f"validator snapshot conflict at {target_dir}")
            os.replace(staging, target_dir)
            return spec
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise

    def stage_pending_validator(
        self,
        request_token: str,
        reviewer: str,
        *,
        script_src: Path,
        positive_src: Path,
        negative_srcs: list[Path],
        resources: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        """Create an isolated snapshot for one submission, before running selftests."""
        target = (
            self.root
            / "_pending_validators"
            / f"{_safe_token(request_token, 'req')}_{_safe_token(reviewer, 'rev')}"
            / uuid.uuid4().hex
        )
        return self._assemble_validator_dir(
            target,
            1,
            script_src=script_src,
            positive_src=positive_src,
            negative_srcs=negative_srcs,
            resources=resources,
        )

    def promote_validator_snapshot(
        self,
        pending_spec: dict[str, Any],
        task_id: str,
        version_num: int = 1,
        *,
        reason: str = "",
    ) -> dict[str, Any]:
        """Promote a verified pending validator snapshot into ``validators/v<N>/``."""
        frozen_script = Path(str(pending_spec.get("frozen_script") or ""))
        if not frozen_script.is_file():
            raise DeliveryStoreError(f"pending validator script missing: {frozen_script}")
        if not validator_intact(pending_spec):
            raise DeliveryStoreError("pending validator bundle digest mismatch")
        positive = Path(str(pending_spec.get("frozen_positive") or ""))
        negatives = [Path(str(p)) for p in (pending_spec.get("frozen_negatives") or [])]
        return self._assemble_validator_dir(
            self.validators_dir(task_id, version_num),
            version_num,
            script_src=frozen_script,
            positive_src=positive,
            negative_srcs=negatives,
            resources=tuple(pending_spec.get("resources", [])),
            expected_files=pending_spec.get("file_hashes"),
            reason=reason,
        )

    def snapshot_validator(
        self,
        task_id: str,
        version_num: int,
        *,
        script_src: Path,
        positive_src: Path,
        negative_srcs: list[Path],
        resources: tuple[str, ...] = (),
        reason: str = "",
    ) -> dict[str, Any]:
        """Persist an immutable validator snapshot for ``task_id`` version ``version_num``."""
        return self._assemble_validator_dir(
            self.validators_dir(task_id, version_num),
            version_num,
            script_src=script_src,
            positive_src=positive_src,
            negative_srcs=negative_srcs,
            resources=resources,
            reason=reason,
        )
