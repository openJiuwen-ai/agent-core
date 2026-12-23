"""Chaos and adversarial tests for protected delivery hardening."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from openjiuwen.agent_teams.delivery.acceptance import parse_erratum, parse_ruling
from openjiuwen.agent_teams.delivery.models import (
    DeliveryRegistration,
    DeliveryRuling,
)
from openjiuwen.agent_teams.delivery.runtime import DeliveryHardeningService
from openjiuwen.agent_teams.delivery.store import DeliveryStore, DeliveryStoreError


def _make_reg(tmp_path: Path, **overrides) -> DeliveryRegistration:
    staging = tmp_path / "_delivery" / "t1" / "staging"
    publish = tmp_path / "project"
    delivery = tmp_path / "delivery"
    staging.mkdir(parents=True, exist_ok=True)
    publish.mkdir(parents=True, exist_ok=True)
    base = dict(
        task_id="t1",
        team_name="team-chaos",
        session_id="sess-chaos",
        request_token="req-chaos",
        skill_name="deliberative-delivery",
        skill_digest="abc123",
        skill_directory=str(tmp_path),
        decision_ref="_deliberation/delivery.json",
        output_root=str(staging),
        publish_target_dir=str(publish),
        delivery_root=str(delivery),
        required_paths=["output/result.json"],
        assignee="author",
        reviewers=["reviewer"],
        acceptance_plan={"A": "rule A", "B": "rule B"},
        max_review_rounds=3,
    )
    base.update(overrides)
    return DeliveryRegistration(**base)


@pytest.mark.asyncio
async def test_chaos_stale_round_late_submission_rejected(tmp_path: Path):
    """Late round-1 submission after round-2 started must be rejected without touching round 2."""
    reg = _make_reg(tmp_path, active_staging_round=2)
    store = DeliveryStore(reg.delivery_root)
    service = DeliveryHardeningService(store)
    await service.register(reg)

    out_file = Path(reg.output_root) / "output" / "result.json"
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text('{"round": 2}', encoding="utf-8")

    # Late round-1 freeze must be fenced out
    with pytest.raises(DeliveryStoreError, match="Stale round submission rejected"):
        await service.freeze_to_staging(reg, review_round=1)

    # Current round-2 freeze succeeds cleanly
    manifest, staged = await service.freeze_to_staging(reg, review_round=2)
    assert manifest.review_round == 2
    assert manifest.safe is True
    await service.persist_candidate(manifest, staged)
    assert (await service.current_manifest("t1", 2)) is not None
    assert (await service.current_manifest("t1", 1)) is None


@pytest.mark.asyncio
async def test_chaos_version_tuple_invalidation_on_validator_and_contract_bump(tmp_path: Path):
    """Checks recorded under v1 validator or contract v1 must be rejected after v2 / ruling bump."""
    reg = _make_reg(
        tmp_path,
        validator_spec={"frozen_script": "v1.py"},
        validator_version=1,
        contract_version=1,
    )
    store = DeliveryStore(reg.delivery_root)
    service = DeliveryHardeningService(store)
    await service.register(reg)

    out_file = Path(reg.output_root) / "output" / "result.json"
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text('{"ok": true}', encoding="utf-8")

    manifest, staged = await service.freeze_to_staging(reg, review_round=1)
    await service.persist_candidate(manifest, staged)

    await service.record_verification_check(
        task_id="t1",
        review_round=1,
        candidate_digest=manifest.candidate_digest,
        reviewer="reviewer",
        requirement="independent_audit",
        command_or_method="quick_audit",
        exit_code=0,
        validator_version=1,
        contract_version=1,
    )
    await service.record_verification_check(
        task_id="t1",
        review_round=1,
        candidate_digest=manifest.candidate_digest,
        reviewer="reviewer",
        requirement="independent_validator",
        command_or_method="validate_v1",
        exit_code=0,
        validator_version=1,
        contract_version=1,
    )
    assert await service.pass_blockers(reg, manifest, reviewer="reviewer") == []

    # Validator erratum bumps validator_version -> 2: v1 check must no longer pass
    reg_v2 = reg.model_copy(update={"validator_version": 2, "validator_erratum_used": True})
    blockers_v2 = await service.pass_blockers(reg_v2, manifest, reviewer="reviewer")
    assert any("validator v2" in b for b in blockers_v2)

    # Leader ruling bumps contract_version -> 2: contract v1 checks must be invalidated
    reg_c2 = reg.model_copy(update={"contract_version": 2})
    blockers_c2 = await service.pass_blockers(reg_c2, manifest, reviewer="reviewer")
    assert blockers_c2  # missing checks for contract_version=2


@pytest.mark.asyncio
async def test_chaos_ab_alternating_vs_repeated_check_escalation(tmp_path: Path):
    """Consecutive failures on the same check ID trigger escalation; alternating A/B does not false-trigger."""
    reg = _make_reg(tmp_path)
    store = DeliveryStore(reg.delivery_root)
    service = DeliveryHardeningService(store)
    await service.register(reg)

    out_file = Path(reg.output_root) / "output" / "result.json"
    out_file.parent.mkdir(parents=True, exist_ok=True)

    # Round 1: A fails, B passes
    out_file.write_text('{"v": 1}', encoding="utf-8")
    m1, s1 = await service.freeze_to_staging(reg, review_round=1)
    await service.persist_candidate(m1, s1)
    store.save_findings(m1, "reviewer", {"A": "FAIL rule A", "B": "PASS ok"})

    # Round 2: A passes, B fails (A/B alternating livelock) -> no repeated single-check failure
    out_file.write_text('{"v": 2}', encoding="utf-8")
    m2, s2 = await service.freeze_to_staging(reg, review_round=2)
    await service.persist_candidate(m2, s2)
    store.save_findings(m2, "reviewer", {"A": "PASS fixed", "B": "FAIL rule B"})
    assert store.repeated_failed_checks("t1", 2, "reviewer") == []

    # Round 3: B fails AGAIN -> repeated failure escalation must fire for ["B"]
    out_file.write_text('{"v": 3}', encoding="utf-8")
    m3, s3 = await service.freeze_to_staging(reg, review_round=3)
    await service.persist_candidate(m3, s3)
    store.save_findings(m3, "reviewer", {"A": "PASS fixed", "B": "FAIL still broken"})
    assert store.repeated_failed_checks("t1", 3, "reviewer") == ["B"]


def test_chaos_superseded_negatives_disabled_and_dual_signature_binding(tmp_path: Path):
    """GPT mandatory test #1: Silent deletion via superseded_negatives is disabled; reclassification requires exact v2 hash dual-sig."""
    # Even if both parties try superseded_negatives, parser hard-rejects it
    with pytest.raises(ValueError, match="superseded_negatives is disabled"):
        parse_erratum(json.dumps({
            "reason": "try dropping hard rule",
            "script": "_acceptance/v2.py",
            "positive_fixture": "_acceptance/good",
            "negative_fixtures": ["_acceptance/bad_empty"],
            "ruling_id": "ruling-01",
            "superseded_negatives": ["bad_sort"],
        }))

    # Ruling with reclassified_to_positive WITHOUT exact v2_script_sha256 must fail (no blank checks)
    with pytest.raises(ValueError, match="v2_script_sha256"):
        parse_ruling(json.dumps({
            "ruling_id": "ruling-01",
            "reason": "v1 negative was factually valid",
            "decision": "reclassify bad_old as positive",
            "reclassified_to_positive": ["bad_old"],
        }))

    # Valid dual-signed ruling bound to exact 64-hex v2_script_sha256 persists cleanly
    fake_sha = "a" * 64
    parsed_ruling = parse_ruling(json.dumps({
        "ruling_id": "ruling-01",
        "reason": "v1 negative fixture was factually valid under frozen contract",
        "decision": "reclassify bad_old as positive regression fixture",
        "reclassified_to_positive": ["bad_old"],
        "v2_script_sha256": fake_sha,
    }))
    store = DeliveryStore(tmp_path / "delivery")
    ruling = DeliveryRuling(
        task_id="t1",
        issuer="leader",
        contract_version=2,
        **parsed_ruling,
    )
    store.save_ruling(ruling)
    loaded = store.get_ruling("t1", "ruling-01")
    assert loaded is not None
    assert loaded.reclassified_to_positive == ["bad_old"]
    assert loaded.v2_script_sha256 == fake_sha

    # Erratum reclassifying bad_old requires ruling_id AND at least 1 replacement negative fixture
    with pytest.raises(ValueError, match="at least 1 new same-rule negative_fixture"):
        parse_erratum(json.dumps({
            "reason": "align with ruling-01",
            "script": "_acceptance/v2.py",
            "positive_fixture": "_acceptance/good",
            "negative_fixtures": [],
            "ruling_id": "ruling-01",
            "reclassified_to_positive": ["bad_old"],
        }))

    parsed_err = parse_erratum(json.dumps({
        "reason": "align with ruling-01",
        "script": "_acceptance/v2.py",
        "positive_fixture": "_acceptance/good",
        "negative_fixtures": ["_acceptance/bad_new_boundary"],
        "ruling_id": "ruling-01",
        "reclassified_to_positive": ["bad_old"],
    }))
    assert parsed_err["ruling_id"] == "ruling-01"
    assert parsed_err["reclassified_to_positive"] == ["bad_old"]


@pytest.mark.asyncio
async def test_chaos_v2_must_pass_v1_positive_and_reject_new_illegal_negative(tmp_path: Path):
    """GPT mandatory test #2: v2 catching old negatives but failing v1 positive OR passing new illegal negative is rejected."""
    from unittest.mock import AsyncMock
    from openjiuwen.agent_teams.delivery.rail import DeliveryHardeningRail
    from openjiuwen.core.sys_operation import OperationMode, SysOperationCard

    rail = DeliveryHardeningRail(
        team_backend=object(),
        team_name="team-chaos",
        member_name="reviewer",
        role="teammate",
        workspace_root=tmp_path,
    )
    # Minimal mock sandbox card & exec that inspects fixture dir name
    fake_card = SysOperationCard(id="sb", mode=OperationMode.SANDBOX)
    rail._verification_sysop_factory = lambda **kw: fake_card

    script = tmp_path / "v2.py"
    script.write_text("# v2", encoding="utf-8")
    v1_pos = tmp_path / "v1_good"
    v2_pos = tmp_path / "v2_good"
    old_neg = tmp_path / "bad_old"
    new_neg = tmp_path / "bad_new_adjacent"
    for d in (v1_pos, v2_pos, old_neg, new_neg):
        d.mkdir()
        (d / "tag.txt").write_text(d.name, encoding="utf-8")

    def _tag_from_cmd(cmd: str) -> str:
        import shlex
        parts = shlex.split(cmd)
        cand = Path(parts[parts.index("--candidate") + 1])
        return (cand / "tag.txt").read_text(encoding="utf-8")

    # Case A: v2 rejects old_neg, passes v2_pos & v1_pos, BUT lets new_neg slip through (rc=0) -> MUST REJECT
    async def exec_slip(card, cmd, scratch):
        if _tag_from_cmd(cmd) == "bad_old":
            return (1, False, "rejected old")
        return (0, False, "passed")

    rail._exec_sandbox_cmd = AsyncMock(side_effect=exec_slip)
    ok, detail = await rail._run_validator_selftest(
        script, v2_pos, [old_neg, new_neg], extra_positives=[v1_pos]
    )
    assert ok is False
    assert "bad_new_adjacent" in detail and "exited 0" in detail

    # Case B: v2 rejects all negatives, passes v2_pos, BUT breaks v1_pos (rc=1) -> MUST REJECT
    async def exec_break_v1_pos(card, cmd, scratch):
        tag = _tag_from_cmd(cmd)
        if tag == "v1_good" or tag.startswith("bad_"):
            return (1, False, "rejected")
        return (0, False, "passed")

    rail._exec_sandbox_cmd = AsyncMock(side_effect=exec_break_v1_pos)
    ok2, detail2 = await rail._run_validator_selftest(
        script, v2_pos, [old_neg, new_neg], extra_positives=[v1_pos]
    )
    assert ok2 is False
    assert "regression positive_fixture" in detail2 and "v1_good" in detail2


@pytest.mark.asyncio
async def test_chaos_terminal_failure_rejects_late_submissions_and_keeps_v1_on_unsigned(tmp_path: Path):
    """GPT mandatory test #3: Terminal failure state blocks late submissions; unsigned ruling leaves v1 intact."""
    from openjiuwen.agent_teams.delivery.models import DeliveryOutcome, DeliveryStatus

    reg = _make_reg(tmp_path, validator_version=1, validator_erratum_used=False)
    store = DeliveryStore(reg.delivery_root)
    service = DeliveryHardeningService(store)
    await service.register(reg)

    # Record terminal failure with explicit failure_category
    await service.write_outcome(
        DeliveryOutcome(
            task_id="t1",
            status=DeliveryStatus.PARTIAL_PRESERVED.value,
            review_round=3,
            candidate_digest="deadbeef" * 8,
            detail="budget exhausted under v1",
            failure_category="budget_exhausted",
            validator_version=1,
        )
    )
    out = await service.read_outcome("t1")
    assert out is not None and out.failure_category == "budget_exhausted"

    # Late submission after terminal state must be rejected
    out_file = Path(reg.output_root) / "output" / "result.json"
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text('{"late": true}', encoding="utf-8")
    with pytest.raises(DeliveryStoreError, match="Terminal delivery state"):
        await service.freeze_to_staging(reg, review_round=4)

    # Registration remains untouched at v1
    persisted = await service.read_registration("t1")
    assert persisted is not None and persisted.validator_version == 1 and not persisted.validator_erratum_used


@pytest.mark.asyncio
async def test_chaos_tampered_staging_after_freeze_still_publishes_snapshot_a(tmp_path: Path):
    """Mutating staging to B after snapshot A is frozen must still publish immutable A and matching Manifest."""
    reg = _make_reg(tmp_path)
    store = DeliveryStore(reg.delivery_root)
    service = DeliveryHardeningService(store)
    await service.register(reg)

    staging_file = Path(reg.output_root) / "output" / "result.json"
    staging_file.parent.mkdir(parents=True, exist_ok=True)
    payload_a = '{"candidate": "A_verified"}'
    staging_file.write_text(payload_a, encoding="utf-8")

    manifest_a, staged_a = await service.freeze_to_staging(reg, review_round=1)
    await service.persist_candidate(manifest_a, staged_a)

    # Adversarially overwrite staging with unreviewed B before publish
    staging_file.write_text('{"candidate": "B_tampered"}', encoding="utf-8")

    pub = await service.publish(reg, manifest_a)
    assert pub.ok is True
    published_file = Path(reg.publish_target_dir) / "output" / "result.json"
    assert published_file.read_text(encoding="utf-8") == payload_a

    manifest_str = store.format_publish_manifest(manifest_a, pub.published_paths, validator_version=1)
    assert f"r1:{manifest_a.candidate_digest[:12]}" in manifest_str
    assert "output/result.json" in manifest_str
    assert f"{len(payload_a)}B" in manifest_str
