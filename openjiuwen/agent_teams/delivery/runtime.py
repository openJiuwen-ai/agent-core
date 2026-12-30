"""Delivery hardening service: the only facade the task manager talks to.

The service wraps the (synchronous, filesystem-bound) store / freezer /
publisher in ``asyncio.to_thread`` so the team event loop is never blocked.
Per-task locks serialize freeze/publish/outcome transitions inside one
process; cross-process duplicate submissions still resolve through the task
database's CAS.
"""

from __future__ import annotations

import asyncio
import shutil
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock

from openjiuwen.agent_teams.delivery.freezer import freeze_candidate
from openjiuwen.agent_teams.delivery.models import (
    CandidateManifest,
    DeliveryOutcome,
    DeliveryRegistration,
    VerificationCheckRecord,
)
from openjiuwen.agent_teams.delivery.publisher import PublishResult, publish_candidate
from openjiuwen.agent_teams.delivery.store import DeliveryStore, DeliveryStoreError


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class DeliveryHardeningService:
    """Register, freeze, publish and record evidence for protected tasks."""

    def __init__(self, store: DeliveryStore) -> None:
        self.store = store
        self._lock_guard = RLock()
        self._locks: dict[str, asyncio.Lock] = {}

    def task_lock(self, task_id: str) -> asyncio.Lock:
        """Return the per-task serialization lock (first use must be in a loop)."""
        with self._lock_guard:
            lock = self._locks.get(task_id)
            if lock is None:
                lock = asyncio.Lock()
                self._locks[task_id] = lock
            return lock

    # -- registration ------------------------------------------------------

    async def register(self, registration: DeliveryRegistration) -> DeliveryRegistration:
        """Persist the registration (creates the task directory on demand)."""
        await asyncio.to_thread(self.store.write_registration, registration)
        return registration

    async def read_registration(self, task_id: str) -> DeliveryRegistration | None:
        return await asyncio.to_thread(self.store.read_registration, task_id)

    # -- candidate lifecycle ----------------------------------------------

    async def freeze_initial_draft(self, registration: DeliveryRegistration) -> None:
        """Archive a requested creative draft as r0, never a review or a published result."""
        from openjiuwen.agent_teams.delivery.freezer import DeliveryFreezeError

        draft = self.store.root.parent / "_draft" / "v1"
        if draft.is_symlink() or draft.parent.is_symlink() or not draft.is_dir():
            raise DeliveryStoreError("Expected team workspace _draft/v1 for preserve_draft")
        if (draft / ".restore-candidate").exists():
            raise DeliveryStoreError("A draft must not select a rollback")
        source = registration.model_copy(update={"output_root": str(draft)})
        try:
            manifest, staging = await self.freeze_to_staging(source, 0)
        except DeliveryFreezeError as exc:
            raise DeliveryStoreError(str(exc)) from exc
        try:
            if not manifest.safe or manifest.blocking_reasons():
                raise DeliveryStoreError(f"Incomplete draft: {manifest.blocking_reasons()}")
            prior = await self.current_manifest(registration.task_id, 0)
            if prior and prior.candidate_digest != manifest.candidate_digest:
                raise DeliveryStoreError("Initial draft changed after freezing")
            await self.persist_candidate(manifest, staging)
        finally:
            await asyncio.to_thread(shutil.rmtree, staging, ignore_errors=True)

    async def freeze_to_staging(
        self,
        registration: DeliveryRegistration,
        review_round: int,
    ) -> tuple[CandidateManifest, Path]:
        """Freeze ``output_root`` into an unreferenced staging directory.

        The task database is not touched here: a freeze failure leaves the
        task exactly as it was and the staging directory stays internal.
        """
        existing_outcome = await asyncio.to_thread(self.store.read_outcome, registration.task_id)
        if existing_outcome is not None and existing_outcome.status in {
            "published",
            "rejected_unsafe",
            "partial_preserved",
            "unverified_preserved",
        }:
            raise DeliveryStoreError(
                f"Terminal delivery state '{existing_outcome.status}' does not accept late submissions"
            )
        if (
            review_round > 0
            and registration.active_staging_round > 1
            and review_round < registration.active_staging_round
        ):
            raise DeliveryStoreError(
                f"Stale round submission rejected: round {review_round} < active round "
                f"{registration.active_staging_round}"
            )
        rollback = None
        if registration.acceptance_plan and review_round > 0:
            from openjiuwen.agent_teams.delivery.acceptance import restore_source
            rollback = await asyncio.to_thread(restore_source, self.store, registration, review_round)
        staging = await asyncio.to_thread(
            self.store.allocate_staging_dir, registration.task_id
        )
        freezer = freeze_candidate
        extras = registration.extra_publish_paths
        if registration.baseline_root:
            if rollback:
                extras = sorted((set(extras) | set(registration.baseline_hashes)) - set(registration.deleted_paths))
            else:
                from functools import partial
                from openjiuwen.agent_teams.delivery.incremental import freeze_overlay
                freezer = partial(freeze_overlay, registration)
        try:
            manifest = await asyncio.to_thread(
                freezer,
                output_root=rollback[0] if rollback else registration.output_root,
                required_paths=registration.required_paths,
                task_id=registration.task_id,
                review_round=review_round,
                staging_dir=staging,
                input_digests=registration.input_digests,
                publish_scope=registration.publish_scope,
                extra_publish_paths=extras,
            )
        except Exception:
            await asyncio.to_thread(shutil.rmtree, staging, ignore_errors=True)
            raise
        if rollback and (not manifest.safe or manifest.candidate_digest != rollback[1]):
            await asyncio.to_thread(shutil.rmtree, staging, ignore_errors=True)
            raise ValueError("Rollback source changed during freeze")
        pending_repair = not rollback and existing_outcome and existing_outcome.status == "needs_rework"
        same_contract = (
            pending_repair and existing_outcome.repair_checks and existing_outcome.review_round + 1 == review_round
        )
        same_versions = same_contract and existing_outcome.repair_contract_version == registration.contract_version
        if (
            same_versions
            and existing_outcome.validator_version == registration.validator_version
            and existing_outcome.candidate_digest == manifest.candidate_digest
        ):
            await asyncio.to_thread(shutil.rmtree, staging, ignore_errors=True)
            raise DeliveryStoreError(
                f"Unchanged repair submission (round unchanged). Update {registration.output_root}. "
                f"Outstanding checks: {existing_outcome.repair_checks}"
            )
        # Make the staging snapshot self-describing before the task database
        # is touched, so an interrupted submit can be recovered from it.
        await asyncio.to_thread(self.store.write_manifest_to, staging, manifest)
        return manifest, staging

    async def recover_staged_candidate(
        self,
        task_id: str,
        review_round: int,
    ) -> CandidateManifest | None:
        """Adopt a fully frozen staging snapshot left by an interrupted submit."""
        return await asyncio.to_thread(
            self.store.adopt_staged_candidate, task_id, review_round
        )

    async def persist_candidate(
        self,
        manifest: CandidateManifest,
        staging: str | Path,
    ) -> CandidateManifest:
        """Atomically place an already-frozen staging directory into candidates."""
        _, persisted = await asyncio.to_thread(
            self.store.persist_candidate,
            manifest.task_id,
            manifest,
            staging,
        )
        return persisted

    async def current_manifest(
        self,
        task_id: str,
        review_round: int,
    ) -> CandidateManifest | None:
        """Return the frozen candidate for one exact review round."""
        return await asyncio.to_thread(
            self.store.latest_manifest, task_id, review_round
        )

    async def candidate_dir(
        self,
        task_id: str,
        review_round: int,
        digest: str,
    ) -> Path:
        return self.store.candidate_dir(task_id, review_round, digest)

    # -- evidence ----------------------------------------------------------

    async def record_verification_check(
        self,
        *,
        task_id: str,
        review_round: int,
        candidate_digest: str,
        reviewer: str,
        requirement: str,
        command_or_method: str,
        exit_code: int | None,
        timed_out: bool = False,
        output_summary: str = "",
        validator_version: int = 0,
        contract_version: int = 1,
    ) -> VerificationCheckRecord:
        """Persist one runtime-observed tool acceptance record."""
        record = VerificationCheckRecord(
            task_id=str(task_id),
            review_round=int(review_round),
            candidate_digest=str(candidate_digest),
            reviewer=str(reviewer),
            requirement=str(requirement),
            command_or_method=str(command_or_method),
            exit_code=exit_code,
            timed_out=bool(timed_out),
            output_summary=str(output_summary),
            validator_version=int(validator_version or 0),
            contract_version=int(contract_version or 1),
            recorded_at=_now_iso(),
        )
        await asyncio.to_thread(self.store.save_check, record)
        return record

    async def load_checks(
        self,
        task_id: str,
        review_round: int,
        candidate_digest: str,
        reviewer: str | None = None,
    ) -> list[VerificationCheckRecord]:
        return await asyncio.to_thread(
            self.store.load_checks,
            task_id,
            review_round,
            candidate_digest,
            reviewer,
        )

    def _pass_blockers(
        self,
        registration: DeliveryRegistration,
        manifest: CandidateManifest,
        reviewer: str | None = None,
    ) -> list[str]:
        reasons = list(manifest.blocking_reasons())
        eligible = {str(name) for name in registration.reviewers if str(name).strip()}
        eligible.discard(str(registration.assignee or ""))
        current = str(reviewer).strip() if reviewer is not None else ""
        if current and current not in eligible:
            reasons.append(
                f"reviewer '{current}' is not an authorized independent reviewer "
                "for this delivery task"
            )
            return _dedupe(reasons)
        if registration.evidence_review:
            from openjiuwen.agent_teams.delivery.acceptance import evidence_version
            token = evidence_version(registration, manifest)
            evidence = self.store.read_findings(manifest, current) if current else {}
            values = evidence.get("checks") or {}
            invalid_evidence = not values or evidence.get("version") != token
            if (
                invalid_evidence
                or set(values) != set(registration.acceptance_plan)
                or not all((value.startswith("PASS ") for value in values.values()))
            ):
                reasons.append("missing current independent observations for every frozen criterion")
        checks = self.store.load_checks(
            registration.task_id,
            manifest.review_round,
            manifest.candidate_digest,
            current or None,
        )
        # Only an independent, registered reviewer's tool evidence can pass a
        # delivery candidate. Author-written records and records from members
        # outside ``registration.reviewers`` never count.
        expected_contract = int(registration.contract_version or 1)
        checks = [
            check
            for check in checks
            if check.reviewer in eligible
            and check.reviewer != registration.assignee
            and (expected_contract <= 1 or int(check.contract_version or 1) == expected_contract)
        ]
        if registration.acceptance_plan and not any(
            c.requirement == "independent_audit" and c.successful for c in checks
        ):
            reasons.append("missing independent audit of the frozen plan")
        if registration.validator_spec:
            expected_val_ver = int(registration.validator_version or 0)
            matching_val = [
                c
                for c in checks
                if c.requirement == "independent_validator"
                and c.successful
                and (
                    expected_val_ver <= 1
                    and int(c.validator_version or 0) in (0, expected_val_ver)
                    or int(c.validator_version or 0) == expected_val_ver
                )
            ]
            if not matching_val:
                ver_note = f" (validator v{expected_val_ver})" if expected_val_ver else ""
                reasons.append(f"missing passing run of frozen independent validator{ver_note}")
        if not checks:
            reasons.append(
                "missing verification evidence for the current candidate and review round"
            )
            return _dedupe(reasons)

        timed_out = [check for check in checks if check.timed_out]
        failed = [
            check for check in checks if not check.timed_out and not check.successful
        ]
        valid = [check for check in checks if check.successful]
        for check in timed_out:
            reasons.append(
                "verification timed out: "
                + (check.requirement or check.command_or_method or check.reviewer)
            )
        for check in failed:
            reasons.append(
                f"verification failed with exit code {check.exit_code}: "
                + (check.requirement or check.command_or_method or check.reviewer)
            )
        if not valid:
            reasons.append("no successful verification check for the current candidate")
        elif any(not check.requirement.strip() for check in valid):
            reasons.append("verification evidence is missing a required check name")
        return _dedupe(reasons)

    async def pass_blockers(
        self,
        registration: DeliveryRegistration,
        manifest: CandidateManifest,
        reviewer: str | None = None,
    ) -> list[str]:
        """Return every reason a ``pass`` verdict must be refused."""
        return await asyncio.to_thread(
            self._pass_blockers, registration, manifest, reviewer
        )

    # -- publish / preserve / outcome -------------------------------------

    async def publish(
        self,
        registration: DeliveryRegistration,
        manifest: CandidateManifest,
    ) -> PublishResult:
        directory = self.store.candidate_dir(
            registration.task_id, manifest.review_round, manifest.candidate_digest
        )
        return await asyncio.to_thread(
            publish_candidate,
            registration=registration,
            manifest=manifest,
            candidate_dir=directory,
        )

    async def already_published(
        self,
        task_id: str,
        candidate_digest: str,
    ) -> DeliveryOutcome | None:
        """Return the published outcome for this digest, if it already exists."""
        outcome = await asyncio.to_thread(self.store.read_outcome, task_id)
        if (
            outcome is not None
            and outcome.status == "published"
            and outcome.candidate_digest == candidate_digest
        ):
            return outcome
        return None

    async def preserve_latest_safe_candidate(
        self,
        task_id: str,
        *,
        label: str,
    ) -> tuple[CandidateManifest, Path] | None:
        """Copy the newest safe candidate to an independent location."""
        found = await asyncio.to_thread(self.store.latest_safe_candidate, task_id)
        if found is None:
            return None
        manifest, candidate_dir = found
        preserved = await asyncio.to_thread(
            self.store.preserve_candidate,
            task_id,
            manifest,
            candidate_dir,
            label=label,
        )
        return manifest, preserved

    async def write_rework_baseline(self, manifest: CandidateManifest) -> None:
        await asyncio.to_thread(
            self.store.write_rework_baseline, manifest.task_id, manifest
        )

    async def write_outcome(self, outcome: DeliveryOutcome) -> None:
        await asyncio.to_thread(self.store.write_outcome, outcome)

    async def read_outcome(self, task_id: str) -> DeliveryOutcome | None:
        return await asyncio.to_thread(self.store.read_outcome, task_id)


def _dedupe(values: list[str]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for value in values:
        if value not in seen:
            seen.add(value)
            ordered.append(value)
    return ordered
