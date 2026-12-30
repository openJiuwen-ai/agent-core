"""Structured records for delivery hardening.

All records are Pydantic models so the store can write them as canonical JSON
and a recovery pass can reconstruct them without ad-hoc parsing.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field


class DeliveryStatus(str, Enum):
    """Terminal (or rework) states recorded in ``outcome.json``."""

    PUBLISHED = "published"
    NEEDS_REWORK = "needs_rework"
    UNVERIFIED_PRESERVED = "unverified_preserved"
    PARTIAL_PRESERVED = "partial_preserved"
    REJECTED_UNSAFE = "rejected_unsafe"


class FileDigestEntry(BaseModel):
    """One frozen file: relative path, size in bytes and SHA-256."""

    relative_path: str
    size: int
    sha256: str


class DeliveryRegistration(BaseModel):
    """The leader's binding of one final delivery task to this request.

    ``delivery_root`` pins the persistent store root so every member process
    that shares the team database resolves the same candidates, even when its
    own ``plans_dir`` defaults differ. ``request_token`` and ``skill_digest``
    are the server-side evidence that this registration belongs to the current
    explicit request and the loaded Skill version.
    """

    task_id: str
    team_name: str
    session_id: str
    request_token: str
    skill_name: str
    skill_digest: str
    skill_directory: str
    decision_ref: str
    output_root: str
    publish_target_dir: str
    delivery_root: str
    required_paths: list[str] = Field(default_factory=list)
    protected_paths: list[str] = Field(default_factory=list)
    input_digests: dict[str, str] = Field(default_factory=dict)
    max_review_rounds: int = 2
    assignee: str = ""
    reviewers: list[str] = Field(default_factory=list)
    registered_at: str = ""
    evidence_review: bool = False
    acceptance_plan: dict[str, str | list[str]] = Field(default_factory=dict)
    publish_scope: str = "all"
    extra_publish_paths: list[str] = Field(default_factory=list)
    baseline_root: str = ""
    baseline_hashes: dict[str, str] = Field(default_factory=dict)
    deleted_paths: list[str] = Field(default_factory=list)
    validator_spec: dict[str, Any] = Field(default_factory=dict)
    validator_version: int = 0
    validator_erratum_used: bool = False
    contract_version: int = 1
    active_staging_round: int = 1


class DeliveryRuling(BaseModel):
    """Structured Leader arbitration ruling persisted for controlled erratum and audit."""

    ruling_id: str
    task_id: str
    issuer: str
    reason: str
    decision: str
    reclassified_to_positive: list[str] = Field(default_factory=list)
    v2_script_sha256: str = ""
    contract_version: int = 1
    created_at: str = ""


class CandidateManifest(BaseModel):
    """Frozen candidate snapshot metadata.

    ``safe`` covers path / file-type / input-integrity problems only.
    Missing or empty required paths are tracked separately: they block a pass
    but do not turn the snapshot into a security rejection.
    """

    task_id: str
    review_round: int
    candidate_digest: str
    created_at: str = ""
    files: list[FileDigestEntry] = Field(default_factory=list)
    required_paths: list[str] = Field(default_factory=list)
    missing_required: list[str] = Field(default_factory=list)
    empty_required: list[str] = Field(default_factory=list)
    ignored_staging_files: list[str] = Field(default_factory=list)
    input_anomalies: list[str] = Field(default_factory=list)
    unsafe_reasons: list[str] = Field(default_factory=list)
    safe: bool = True
    staging_token: str = ""

    def blocking_reasons(self) -> list[str]:
        """Return every reason this candidate cannot be published as-is."""
        reasons = list(self.unsafe_reasons) + list(self.input_anomalies)
        if self.missing_required:
            reasons.append("missing required paths: " + ", ".join(self.missing_required))
        if self.empty_required:
            reasons.append("empty required paths: " + ", ".join(self.empty_required))
        return reasons


class VerificationCheckRecord(BaseModel):
    """One runtime-observed tool acceptance check.

    The identity tuple ``(task_id, review_round, candidate_digest, reviewer)``
    binds the record to exactly one frozen candidate; checks recorded against
    a superseded round or digest can never pass a later candidate.
    """

    task_id: str
    review_round: int
    candidate_digest: str
    reviewer: str
    requirement: str
    command_or_method: str
    exit_code: int | None = None
    timed_out: bool = False
    output_summary: str = ""
    validator_version: int = 0
    contract_version: int = 1
    recorded_at: str = ""

    @property
    def successful(self) -> bool:
        """Whether the check proves the requirement (not timed out, exit 0)."""
        return not self.timed_out and self.exit_code == 0


class DeliveryOutcome(BaseModel):
    """Final delivery record written per task."""

    task_id: str
    status: str
    review_round: int
    candidate_digest: str
    detail: str = ""
    published_paths: list[str] = Field(default_factory=list)
    preserved_path: str | None = None
    blocking_reasons: list[str] = Field(default_factory=list)
    validator_version: int = 0
    validator_erratum_used: bool = False
    validator_erratum_reason: str = ""
    publish_manifest: str = ""
    failure_category: str = ""
    repair_checks: dict[str, str] = Field(default_factory=dict)
    repair_contract_version: int = 0
    created_at: str = ""


@dataclass
class CandidateSnapshot:
    """A freshly frozen candidate and the staging directory holding it."""

    manifest: CandidateManifest
    staging_dir: Path
