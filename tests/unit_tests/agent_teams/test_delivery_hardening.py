"""Delivery hardening for explicitly selected ``deliberative-delivery`` tasks.

Covers request-scoped Skill selection and load evidence, candidate freezing and
publication safety, verification evidence binding, bounded rework, and the
strict no-op behavior of every ordinary request.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from openjiuwen.agent_teams.context import reset_session_id, set_session_id
from openjiuwen.agent_teams.delivery.freezer import (
    compute_candidate_digest,
    freeze_candidate,
)
from openjiuwen.agent_teams.delivery.models import FileDigestEntry
from openjiuwen.agent_teams.delivery.store import DeliveryStoreError
from openjiuwen.agent_teams.messager import Messager
from openjiuwen.agent_teams.schema.events import TeamEvent
from openjiuwen.agent_teams.schema.status import MemberMode, TaskStatus
from openjiuwen.agent_teams.schema.task import TaskGraphSpec
from openjiuwen.agent_teams.skill.request_scope import (
    DELIBERATIVE_DELIVERY_SKILL,
    clear_scope,
    get_active_scope,
    record_loaded_skill,
    selected_from_inputs,
    selected_skills,
)
from openjiuwen.agent_teams.tools.database import (
    DatabaseConfig,
    DatabaseType,
    TeamDatabase,
)
from openjiuwen.agent_teams.tools.task_manager import (
    TeamTaskManager,
    clear_delivery_registry,
)
from openjiuwen.core.single_agent import AgentCard

TEAM = "delivery-team"
SESSION = "delivery-session"
SKILL = DELIBERATIVE_DELIVERY_SKILL


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _scope():
    return selected_skills(TEAM, SESSION, frozenset({SKILL}))


def _load_evidence(content: str = "skill body", directory: str = "") -> bool:
    return record_loaded_skill(
        SKILL,
        content=content,
        skill_directory=directory,
        session_id=SESSION,
    )


def _event_types(bus: AsyncMock) -> list[str]:
    return [call.kwargs["message"].event_type for call in bus.publish.call_args_list]


@pytest_asyncio.fixture
async def env(tmp_path):
    """Isolated in-memory team with leader / author / reviewer managers."""
    token = set_session_id(SESSION)
    db = TeamDatabase(
        DatabaseConfig(db_type=DatabaseType.SQLITE, connection_string=":memory:")
    )
    await db.initialize()
    await db.team.create_team(
        team_name=TEAM,
        display_name="Delivery Team",
        leader_member_name="leader",
    )
    for name in ("leader", "author", "reviewer", "outsider"):
        await db.member.create_member(
            member_name=name,
            team_name=TEAM,
            display_name=name,
            agent_card=AgentCard().model_dump_json(),
            status="READY",
            mode=MemberMode.BUILD_MODE.value,
        )
    bus = AsyncMock(spec=Messager)

    def manager(member: str, dispatch_mode: str = "autonomous") -> TeamTaskManager:
        return TeamTaskManager(
            team_name=TEAM,
            member_name=member,
            db=db,
            messager=bus,
            plans_dir=tmp_path / "plans",
            leader_member_name="leader",
            dispatch_mode=dispatch_mode,
        )

    state = SimpleNamespace(
        tmp_path=tmp_path,
        db=db,
        bus=bus,
        leader=manager("leader"),
        author=manager("author"),
        reviewer=manager("reviewer"),
        outsider=manager("outsider"),
    )
    try:
        yield state
    finally:
        clear_delivery_registry(db)
        clear_scope(TEAM, SESSION)
        await db.close()
        reset_session_id(token)


async def _register(
    env,
    task_id: str,
    output_root: Path,
    publish_target: Path,
    *,
    required_paths: list[str] | None = None,
    manager: TeamTaskManager | None = None,
    **kwargs,
):
    with _scope():
        _load_evidence(directory=str(env.tmp_path))
        return await (manager or env.leader).register_delivery_task(
            task_id,
            decision_ref="decision-1",
            output_root=output_root,
            publish_target_dir=publish_target,
            required_paths=required_paths or ["report.md"],
            **kwargs,
        )


async def _final_task(
    env,
    *,
    task_id: str = "final",
    files: dict[str, str] | None = None,
    reviewers: list[str] | None = None,
    register_kwargs: dict | None = None,
) -> tuple[Path, Path]:
    """Create, claim, review-gate and register one final delivery task."""
    await env.leader.add(title="Final deliverable", content="deliver", task_id=task_id)
    assert (await env.author.claim(task_id)).ok
    assert (await env.leader.set_reviewer(task_id, reviewers or ["reviewer"])).ok
    output_root = env.tmp_path / f"out-{task_id}"
    for relative, content in (files or {"report.md": "v1"}).items():
        _write(output_root / relative, content)
    publish_target = env.tmp_path / f"pub-{task_id}"
    publish_target.mkdir(parents=True, exist_ok=True)
    result = await _register(
        env,
        task_id,
        output_root,
        publish_target,
        **(register_kwargs or {}),
    )
    assert result.ok, result.reason
    return output_root, publish_target


def _service(env, task_id: str = "final"):
    service = env.leader.get_delivery_service(task_id)
    assert service is not None
    return service


async def _manifest(env, review_round: int, task_id: str = "final"):
    manifest = await _service(env, task_id).current_manifest(task_id, review_round)
    assert manifest is not None
    return manifest


async def _record_ok(env, manifest, *, reviewer: str = "reviewer", requirement: str = "report exists"):
    return await _service(env, manifest.task_id).record_verification_check(
        task_id=manifest.task_id,
        review_round=manifest.review_round,
        candidate_digest=manifest.candidate_digest,
        reviewer=reviewer,
        requirement=requirement,
        command_or_method="read report",
        exit_code=0,
    )


# ---------------------------------------------------------------------------
# Request scope and load evidence
# ---------------------------------------------------------------------------


def test_selected_from_inputs_accepts_trusted_signals_only():
    assert selected_from_inputs({"explicit_skills": [SKILL]}) == frozenset({SKILL})
    assert selected_from_inputs({"explicit_skills": (SKILL,)}) == frozenset({SKILL})
    assert selected_from_inputs({"explicit_skills": {SKILL}}) == frozenset({SKILL})
    assert selected_from_inputs({"explicit_skills": ["", "  ", SKILL]}) == frozenset({SKILL})
    assert selected_from_inputs({"query": "/deliberative-delivery make a plan"}) == frozenset({SKILL})
    assert selected_from_inputs({"query": "  /deliberative-delivery\nmake a plan"}) == frozenset({SKILL})
    assert selected_from_inputs({"query": "please use deliberative-delivery here"}) == frozenset()
    assert selected_from_inputs({"query": "/deliberative-delivery-extra"}) == frozenset()
    assert selected_from_inputs({"explicit_skills": SKILL}) == frozenset()
    assert selected_from_inputs(None) == frozenset()
    assert selected_from_inputs("query") == frozenset()


def test_scope_is_absent_for_ordinary_requests_and_cleaned_up():
    token = set_session_id(SESSION)
    try:
        assert get_active_scope(TEAM, SESSION) is None
        assert _load_evidence() is False
        with selected_skills(TEAM, SESSION, frozenset()):
            assert get_active_scope(TEAM, SESSION) is None
            assert _load_evidence() is False
        with _scope():
            active = get_active_scope(TEAM, SESSION)
            assert active is not None
            assert active.selected == frozenset({SKILL})
            assert _load_evidence("body", "/skills/deliberative-delivery") is True
            evidence = get_active_scope(TEAM, SESSION).loaded_skill(SKILL)
            assert evidence["digest"] == _sha("body")
            assert evidence["skill_directory"] == "/skills/deliberative-delivery"
            assert active.loaded_skill(SKILL) is None
        assert get_active_scope(TEAM, SESSION) is None
    finally:
        reset_session_id(token)


def test_load_evidence_is_first_wins_and_survives_other_skill_reads():
    token = set_session_id(SESSION)
    try:
        with selected_skills(TEAM, SESSION, frozenset({SKILL, "xlsx"})):
            assert record_loaded_skill(
                SKILL, content="first", skill_directory="/s", session_id=SESSION
            )
            assert record_loaded_skill(
                SKILL, content="second", skill_directory="/s2", session_id=SESSION
            )
            assert record_loaded_skill(
                "xlsx", content="sheet", skill_directory="/x", session_id=SESSION
            )
            scope = get_active_scope(TEAM, SESSION)
            evidence = scope.loaded_skill(SKILL)
            assert evidence["digest"] == _sha("first")
            assert evidence["skill_directory"] == "/s"
            assert scope.loaded_skill("xlsx")["digest"] == _sha("sheet")
            # Reading an unselected Skill never records it.
            assert record_loaded_skill(
                "other", content="nope", skill_directory="/o", session_id=SESSION
            ) is False
            assert scope.loaded_skill("other") is None
    finally:
        reset_session_id(token)


def test_skill_tool_hook_records_only_inside_a_selected_scope():
    from openjiuwen.harness.tools.skills.skill_tool import _record_team_skill_load_evidence

    token = set_session_id(SESSION)
    try:
        class _Session:
            def get_session_id(self) -> str:
                return SESSION

        # No scope: complete no-op even when the session is known.
        _record_team_skill_load_evidence(SKILL, "body", "/s", session=_Session())
        assert get_active_scope(TEAM, SESSION) is None

        with _scope():
            _record_team_skill_load_evidence(SKILL, "body", "/s", session=_Session())
            loaded = get_active_scope(TEAM, SESSION).loaded_skill(SKILL)
            assert loaded["digest"] == _sha("body")
            # A different Skill read cannot overwrite or revoke it.
            _record_team_skill_load_evidence("xlsx", "sheet", "/x", session=_Session())
            loaded = get_active_scope(TEAM, SESSION).loaded_skill(SKILL)
            assert loaded["digest"] == _sha("body")

        class _Broken:
            def get_session_id(self) -> str:
                raise RuntimeError("boom")

        _record_team_skill_load_evidence(SKILL, "body", "/s", session=_Broken())
    finally:
        reset_session_id(token)


# ---------------------------------------------------------------------------
# Freezer: candidate preservation and safety checks
# ---------------------------------------------------------------------------


def test_freezer_snapshots_extra_files_and_reports_required_gaps(tmp_path):
    root = tmp_path / "out"
    _write(root / "report.md", "report")
    _write(root / "assets" / "data.csv", "a,b\n1,2\n")
    staging = tmp_path / "staging"
    staging.mkdir()

    manifest = freeze_candidate(
        output_root=root,
        required_paths=["report.md", "missing.md"],
        task_id="t1",
        review_round=1,
        staging_dir=staging,
    )

    assert manifest.safe is True
    assert manifest.missing_required == ["missing.md"]
    assert manifest.empty_required == []
    assert sorted(entry.relative_path for entry in manifest.files) == [
        "assets/data.csv",
        "report.md",
    ]
    assert (staging / "payload" / "assets" / "data.csv").read_text(encoding="utf-8") == "a,b\n1,2\n"
    assert any("missing required paths" in reason for reason in manifest.blocking_reasons())


def test_freezer_detects_empty_required_separately_from_unsafe(tmp_path):
    root = tmp_path / "out"
    _write(root / "report.md", "")
    staging = tmp_path / "staging"
    staging.mkdir()

    manifest = freeze_candidate(
        output_root=root,
        required_paths=["report.md"],
        task_id="t1",
        review_round=1,
        staging_dir=staging,
    )

    assert manifest.safe is True
    assert manifest.empty_required == ["report.md"]
    assert manifest.blocking_reasons() == ["empty required paths: report.md"]


def test_freezer_rejects_symlink_escape_loop_and_special_files(tmp_path):
    root = tmp_path / "out"
    _write(root / "report.md", "report")
    _write(tmp_path / "outside.txt", "secret")
    (root / "target-dir").mkdir()
    (root / "escape").symlink_to(tmp_path / "outside.txt")
    (root / "loop").symlink_to(root / "loop")
    (root / "dir-link").symlink_to(root / "target-dir", target_is_directory=True)
    os.mkfifo(root / "pipe")
    staging = tmp_path / "staging"
    staging.mkdir()

    manifest = freeze_candidate(
        output_root=root,
        required_paths=["report.md"],
        task_id="t1",
        review_round=1,
        staging_dir=staging,
    )

    assert manifest.safe is False
    reasons = " | ".join(manifest.unsafe_reasons)
    assert "symlink escapes output root: escape" in reasons
    assert "symlink loop or dangling link: loop" in reasons
    assert "symlinked directory not allowed: dir-link" in reasons
    assert "non-regular file: pipe" in reasons
    assert not (staging / "payload" / "escape").exists()
    assert not (staging / "payload" / "pipe").exists()


def test_freezer_detects_input_tampering_and_removal(tmp_path):
    root = tmp_path / "out"
    _write(root / "report.md", "report")
    _write(root / "source.csv", "original")
    staging = tmp_path / "staging"
    staging.mkdir()

    manifest = freeze_candidate(
        output_root=root,
        required_paths=["report.md"],
        task_id="t1",
        review_round=1,
        staging_dir=staging,
        input_digests={
            "source.csv": _sha("a different original"),
            "gone.csv": _sha("gone"),
        },
    )

    assert manifest.safe is False
    assert any("input digest mismatch: source.csv" in item for item in manifest.input_anomalies)
    assert any("input missing: gone.csv" in item for item in manifest.input_anomalies)


def test_candidate_digest_is_order_independent():
    first = FileDigestEntry(relative_path="a.txt", size=1, sha256="a" * 64)
    second = FileDigestEntry(relative_path="b.txt", size=2, sha256="b" * 64)
    assert compute_candidate_digest([first, second]) == compute_candidate_digest([second, first])


# ---------------------------------------------------------------------------
# Registration guards
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_registration_requires_selection_and_load_evidence(env):
    await env.leader.add(title="final", content="deliver", task_id="final")
    assert (await env.author.claim("final")).ok
    assert (await env.leader.set_reviewer("final", ["reviewer"])).ok
    output_root = env.tmp_path / "out"
    _write(output_root / "report.md", "v1")
    publish_target = env.tmp_path / "pub"
    publish_target.mkdir()

    kwargs = {
        "decision_ref": "decision-1",
        "output_root": output_root,
        "publish_target_dir": publish_target,
        "required_paths": ["report.md"],
    }
    absent = await env.leader.register_delivery_task("final", **kwargs)
    assert not absent.ok
    assert "was not explicitly selected" in absent.reason

    with _scope():
        unloaded = await env.leader.register_delivery_task("final", **kwargs)
        assert not unloaded.ok
        assert "selected but not loaded" in unloaded.reason

        record_loaded_skill("xlsx", content="sheet", skill_directory="/x", session_id=SESSION)
        still_unloaded = await env.leader.register_delivery_task("final", **kwargs)
        assert not still_unloaded.ok
        assert "selected but not loaded" in still_unloaded.reason

        assert _load_evidence(directory=str(env.tmp_path))
        registered = await env.leader.register_delivery_task("final", **kwargs)
        assert registered.ok

        second = await env.leader.register_delivery_task("final", **kwargs)
        assert not second.ok
        assert "at most one final delivery task" in second.reason


@pytest.mark.asyncio
async def test_registration_requires_distinct_author_and_reviewer(env):
    await env.leader.add(title="final", content="deliver", task_id="final")
    assert (await env.author.claim("final")).ok
    assert (await env.leader.set_reviewer("final", ["author"])).ok
    output_root = env.tmp_path / "out"
    _write(output_root / "report.md", "v1")
    publish_target = env.tmp_path / "pub"
    publish_target.mkdir()

    with _scope():
        _load_evidence(directory=str(env.tmp_path))
        result = await env.leader.register_delivery_task(
            "final",
            decision_ref="decision-1",
            output_root=output_root,
            publish_target_dir=publish_target,
            required_paths=["report.md"],
        )
    assert not result.ok
    assert "reviewer must be different from the author" in result.reason


@pytest.mark.asyncio
async def test_registration_rejects_tasks_with_downstream_dependents(env):
    await env.leader.add(title="final", content="deliver", task_id="final")
    assert (await env.author.claim("final")).ok
    assert (await env.leader.set_reviewer("final", ["reviewer"])).ok
    dependent = await env.leader.add(
        title="downstream", content="consume", task_id="downstream", dependencies=["final"]
    )
    assert dependent.ok

    output_root = env.tmp_path / "out"
    _write(output_root / "report.md", "v1")
    publish_target = env.tmp_path / "pub"
    publish_target.mkdir()

    with _scope():
        _load_evidence(directory=str(env.tmp_path))
        result = await env.leader.register_delivery_task(
            "final",
            decision_ref="decision-1",
            output_root=output_root,
            publish_target_dir=publish_target,
            required_paths=["report.md"],
        )
    assert not result.ok
    assert "downstream tasks depend on it" in result.reason


@pytest.mark.asyncio
async def test_registration_refuses_scheduled_dispatch(env):
    await env.leader.add(title="final", content="deliver", task_id="final")
    assert (await env.author.claim("final")).ok
    assert (await env.leader.set_reviewer("final", ["reviewer"])).ok
    scheduled = TeamTaskManager(
        team_name=TEAM,
        member_name="leader",
        db=env.db,
        messager=env.bus,
        plans_dir=env.tmp_path / "plans",
        leader_member_name="leader",
        dispatch_mode="scheduled",
    )
    output_root = env.tmp_path / "out"
    _write(output_root / "report.md", "v1")
    publish_target = env.tmp_path / "pub"
    publish_target.mkdir()

    with _scope():
        _load_evidence(directory=str(env.tmp_path))
        result = await scheduled.register_delivery_task(
            "final",
            decision_ref="decision-1",
            output_root=output_root,
            publish_target_dir=publish_target,
            required_paths=["report.md"],
        )
    assert not result.ok
    assert "autonomous dispatch" in result.reason


@pytest.mark.asyncio
async def test_protected_delivery_task_cannot_release_downstream_work(env):
    await _final_task(env)
    assert (await env.author.complete("final")).ok

    graph = await env.leader.add_graph(
        [
            TaskGraphSpec(
                title="downstream",
                content="consume",
                task_id="downstream",
                depends_on=("final",),
            )
        ]
    )
    assert not graph.ok
    assert "protected delivery task" in graph.reason

    single = await env.leader.add(
        title="downstream2", content="consume", task_id="downstream2", dependencies=["final"]
    )
    assert not single.ok
    assert "protected delivery task" in single.reason

    direct = await env.leader.add_dependencies("downstream2", ["final"])
    assert not direct.ok
    assert "protected delivery task" in direct.reason

    # Unrelated dependencies still work.
    allowed = await env.leader.add(
        title="normal", content="work", task_id="normal", dependencies=[]
    )
    assert allowed.ok


# ---------------------------------------------------------------------------
# Submission: freeze, CAS, persistence, concurrency and interruption
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_submission_freezes_candidate_and_keeps_extra_files(env):
    await _final_task(env, files={"report.md": "v1", "assets/data.csv": "a,b\n1,2\n"})
    result = await env.author.complete("final")
    assert result.ok, result.reason

    task = await env.leader.get("final")
    assert task.status == TaskStatus.IN_REVIEW.value
    assert task.review_round == 1

    manifest = await _manifest(env, 1)
    assert manifest.safe is True
    assert manifest.review_round == 1
    assert sorted(entry.relative_path for entry in manifest.files) == [
        "assets/data.csv",
        "report.md",
    ]
    candidate = _service(env).store.candidate_dir("final", 1, manifest.candidate_digest)
    assert candidate.name == f"r1_{manifest.candidate_digest[:12]}"
    assert (candidate / "manifest.json").is_file()
    assert (candidate / "payload" / "assets" / "data.csv").is_file()
    assert TeamEvent.TASK_SUBMITTED_FOR_REVIEW in _event_types(env.bus)


@pytest.mark.asyncio
async def test_concurrent_submissions_open_exactly_one_round(env):
    await _final_task(env)
    results = await asyncio.gather(
        env.author.complete("final"),
        env.author.complete("final"),
        return_exceptions=True,
    )
    assert sum(1 for result in results if getattr(result, "ok", False)) == 1
    candidates = _service(env).store.list_candidates("final")
    assert len(candidates) == 1
    assert candidates[0][0].review_round == 1


@pytest.mark.asyncio
async def test_freeze_failure_leaves_task_in_progress_and_can_retry(env):
    await _final_task(env)
    author_service = env.author.get_delivery_service("final")
    original = author_service.freeze_to_staging

    async def boom(registration, review_round):
        raise RuntimeError("disk full")

    author_service.freeze_to_staging = boom
    failed = await env.author.complete("final")
    assert not failed.ok
    task = await env.leader.get("final")
    assert task.status == TaskStatus.IN_PROGRESS.value
    assert task.review_round == 0
    assert _service(env).store.list_candidates("final") == []

    author_service.freeze_to_staging = original
    retried = await env.author.complete("final")
    assert retried.ok, retried.reason
    assert (await env.leader.get("final")).status == TaskStatus.IN_REVIEW.value
    assert len(_service(env).store.list_candidates("final")) == 1


@pytest.mark.asyncio
async def test_interrupted_submission_recovers_staged_candidate_on_verdict(env):
    await _final_task(env)
    author_service = env.author.get_delivery_service("final")

    async def crash(manifest, staging):
        raise DeliveryStoreError("simulated crash after review-round CAS")

    author_service.persist_candidate = crash
    submitted = await env.author.complete("final")
    assert not submitted.ok
    task = await env.leader.get("final")
    assert task.status == TaskStatus.IN_REVIEW.value
    assert _service(env).store.list_candidates("final") == []

    staged = sorted(_service(env).store.task_dir("final").glob("_staging_*"))
    assert len(staged) == 1
    manifest = _service(env).store.read_manifest_file(staged[0] / "manifest.json")
    assert manifest is not None
    assert manifest.review_round == 1
    await _record_ok(env, manifest)

    verdict = await env.reviewer.verify_task("final", "pass")
    assert verdict.ok, verdict.reason
    assert (await env.leader.get("final")).status == TaskStatus.COMPLETED.value
    assert not staged[0].exists()


# ---------------------------------------------------------------------------
# Verification evidence and publication
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_verify_requires_reviewer_identity(env):
    await _final_task(env)
    assert (await env.author.complete("final")).ok

    outsider = await env.outsider.verify_task("final", "pass")
    assert not outsider.ok
    assert "is not a reviewer" in outsider.reason


@pytest.mark.asyncio
async def test_pass_refused_without_current_round_evidence(env):
    await _final_task(env)
    assert (await env.author.complete("final")).ok

    refused = await env.reviewer.verify_task("final", "pass")
    assert not refused.ok
    assert "missing verification evidence" in refused.reason
    assert (await env.leader.get("final")).status == TaskStatus.IN_REVIEW.value


@pytest.mark.asyncio
async def test_pass_refused_for_timeout_and_failed_checks(env):
    await _final_task(env)
    assert (await env.author.complete("final")).ok
    manifest = await _manifest(env, 1)
    service = _service(env)

    await service.record_verification_check(
        task_id="final",
        review_round=1,
        candidate_digest=manifest.candidate_digest,
        reviewer="reviewer",
        requirement="browser flow",
        command_or_method="interactive walkthrough",
        exit_code=None,
        timed_out=True,
    )
    timed_out = await env.reviewer.verify_task("final", "pass")
    assert not timed_out.ok
    assert "timed out" in timed_out.reason

    await service.record_verification_check(
        task_id="final",
        review_round=1,
        candidate_digest=manifest.candidate_digest,
        reviewer="reviewer",
        requirement="browser flow",
        command_or_method="interactive walkthrough",
        exit_code=1,
    )
    failed = await env.reviewer.verify_task("final", "pass")
    assert not failed.ok
    assert "exit code 1" in failed.reason


@pytest.mark.asyncio
async def test_stale_round_and_digest_verdicts_are_rejected(env):
    await _final_task(env)
    assert (await env.author.complete("final")).ok
    manifest = await _manifest(env, 1)
    await _record_ok(env, manifest)

    stale_round = await env.reviewer.verify_task("final", "pass", review_round=0)
    assert not stale_round.ok
    assert "Stale verdict" in stale_round.reason

    stale_digest = await env.reviewer.verify_task(
        "final", "pass", candidate_digest="0" * 64
    )
    assert not stale_digest.ok
    assert "Stale verdict" in stale_digest.reason
    assert (await env.leader.get("final")).status == TaskStatus.IN_REVIEW.value


@pytest.mark.asyncio
async def test_previous_round_checks_do_not_verify_a_new_candidate(env):
    await _final_task(env)
    assert (await env.author.complete("final")).ok
    first = await _manifest(env, 1)
    await _record_ok(env, first)
    assert (await env.reviewer.verify_task("final", "fail", "needs polish")).ok

    _write(env.tmp_path / "out-final" / "report.md", "v2")
    assert (await env.author.complete("final")).ok
    second = await _manifest(env, 2)
    assert second.candidate_digest != first.candidate_digest

    refused = await env.reviewer.verify_task("final", "pass")
    assert not refused.ok
    assert "missing verification evidence" in refused.reason

    await _record_ok(env, second)
    passed = await env.reviewer.verify_task("final", "pass")
    assert passed.ok, passed.reason


@pytest.mark.asyncio
async def test_successful_pass_publishes_once_and_records_outcome(env):
    _, publish_target = await _final_task(
        env, files={"report.md": "v1", "assets/data.csv": "a,b\n1,2\n"}
    )
    assert (await env.author.complete("final")).ok
    manifest = await _manifest(env, 1)
    await _record_ok(env, manifest)

    verdict = await env.reviewer.verify_task("final", "pass")
    assert verdict.ok, verdict.reason
    assert (await env.leader.get("final")).status == TaskStatus.COMPLETED.value
    assert (publish_target / "report.md").read_text(encoding="utf-8") == "v1"
    assert (publish_target / "assets" / "data.csv").is_file()

    outcome = await _service(env).read_outcome("final")
    assert outcome.status == "published"
    assert outcome.candidate_digest == manifest.candidate_digest
    assert sorted(outcome.published_paths) == ["assets/data.csv", "report.md"]

    # Re-publishing the same candidate is an idempotent no-op.
    before = (publish_target / "report.md").stat().st_mtime_ns
    again = await _service(env).publish(
        env.leader.get_delivery_registration("final"), manifest
    )
    assert again.ok
    assert (publish_target / "report.md").stat().st_mtime_ns == before

    late = await env.reviewer.verify_task("final", "pass")
    assert not late.ok
    assert "not under review" in late.reason


@pytest.mark.asyncio
async def test_publish_rechecks_frozen_digest_before_writing(env):
    _, publish_target = await _final_task(env)
    assert (await env.author.complete("final")).ok
    manifest = await _manifest(env, 1)
    await _record_ok(env, manifest)

    candidate = _service(env).store.candidate_dir("final", 1, manifest.candidate_digest)
    _write(candidate / "payload" / "report.md", "tampered after freeze")

    refused = await env.reviewer.verify_task("final", "pass")
    assert not refused.ok
    assert "digest mismatch" in refused.reason
    assert (await env.leader.get("final")).status == TaskStatus.IN_REVIEW.value
    assert not (publish_target / "report.md").exists()


@pytest.mark.asyncio
async def test_publish_protects_original_attachments(env):
    output_root = env.tmp_path / "out-final"
    _write(output_root / "report.md", "v1")
    _write(output_root / "original.txt", "model rewrite")
    publish_target = env.tmp_path / "pub-final"
    publish_target.mkdir()
    original = _write(publish_target / "original.txt", "user attachment")

    await env.leader.add(title="Final deliverable", content="deliver", task_id="final")
    assert (await env.author.claim("final")).ok
    assert (await env.leader.set_reviewer("final", ["reviewer"])).ok
    with _scope():
        _load_evidence(directory=str(env.tmp_path))
        registered = await env.leader.register_delivery_task(
            "final",
            decision_ref="decision-1",
            output_root=output_root,
            publish_target_dir=publish_target,
            required_paths=["report.md"],
            protected_paths=["original.txt"],
        )
    assert registered.ok
    assert (await env.author.complete("final")).ok
    manifest = await _manifest(env, 1)
    await _record_ok(env, manifest)

    refused = await env.reviewer.verify_task("final", "pass")
    assert not refused.ok
    assert "protected original" in refused.reason
    assert original.read_text(encoding="utf-8") == "user attachment"
    assert (await env.leader.get("final")).status == TaskStatus.IN_REVIEW.value


@pytest.mark.asyncio
async def test_missing_required_path_blocks_pass_but_is_not_unsafe(env):
    _, publish_target = await _final_task(env, files={"notes.txt": "extra"})
    assert (await env.author.complete("final")).ok
    manifest = await _manifest(env, 1)
    assert manifest.safe is True
    assert manifest.missing_required == ["report.md"]
    await _record_ok(env, manifest)

    refused = await env.reviewer.verify_task("final", "pass")
    assert not refused.ok
    assert "missing required paths" in refused.reason
    assert not (publish_target / "notes.txt").exists()


@pytest.mark.asyncio
async def test_tampered_input_marks_candidate_unsafe_and_blocks_pass(env):
    output_root = env.tmp_path / "out-final"
    _write(output_root / "report.md", "v1")
    source = _write(output_root / "source.csv", "original")
    publish_target = env.tmp_path / "pub-final"
    publish_target.mkdir()

    await env.leader.add(title="Final deliverable", content="deliver", task_id="final")
    assert (await env.author.claim("final")).ok
    assert (await env.leader.set_reviewer("final", ["reviewer"])).ok
    with _scope():
        _load_evidence(directory=str(env.tmp_path))
        registered = await env.leader.register_delivery_task(
            "final",
            decision_ref="decision-1",
            output_root=output_root,
            publish_target_dir=publish_target,
            required_paths=["report.md"],
            input_digests={"source.csv": _sha("original")},
        )
    assert registered.ok
    source.write_text("mutated", encoding="utf-8")

    assert (await env.author.complete("final")).ok
    manifest = await _manifest(env, 1)
    assert manifest.safe is False
    assert any("input digest mismatch" in item for item in manifest.input_anomalies)
    await _record_ok(env, manifest)

    refused = await env.reviewer.verify_task("final", "pass")
    assert not refused.ok
    assert "input digest mismatch" in refused.reason
    assert (await env.leader.get("final")).status == TaskStatus.IN_REVIEW.value


# ---------------------------------------------------------------------------
# Bounded rework and terminal cancellation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_first_failed_round_returns_to_author_and_records_baseline(env):
    await _final_task(env)
    assert (await env.author.complete("final")).ok
    manifest = await _manifest(env, 1)

    failed = await env.reviewer.verify_task("final", "fail", "fix the numbers")
    assert failed.ok, failed.reason
    task = await env.leader.get("final")
    assert task.status == TaskStatus.IN_PROGRESS.value
    assert task.review_round == 1

    service = _service(env)
    outcome = await service.read_outcome("final")
    assert outcome.status == "needs_rework"
    assert outcome.review_round == 1
    assert outcome.candidate_digest == manifest.candidate_digest
    baseline = service.store.rework_baseline_path("final").read_text(encoding="utf-8")
    assert manifest.candidate_digest in baseline
    assert TeamEvent.TASK_REVISION_REQUESTED in _event_types(env.bus)


@pytest.mark.asyncio
async def test_second_failed_round_preserves_safe_candidate_and_cancels(env):
    await _final_task(env)
    assert (await env.author.complete("final")).ok
    first = await _manifest(env, 1)
    await _record_ok(env, first)
    assert (await env.reviewer.verify_task("final", "fail", "rework")).ok

    _write(env.tmp_path / "out-final" / "report.md", "v2")
    assert (await env.author.complete("final")).ok
    second = await _manifest(env, 2)
    await _record_ok(env, second)

    failed = await env.reviewer.verify_task("final", "fail", "still broken")
    assert failed.ok, failed.reason
    task = await env.leader.get("final")
    assert task.status == TaskStatus.CANCELLED.value

    outcome = await _service(env).read_outcome("final")
    assert outcome.status == "partial_preserved"
    assert outcome.review_round == 2
    assert outcome.candidate_digest == second.candidate_digest
    assert outcome.preserved_path is not None
    preserved = Path(outcome.preserved_path)
    assert preserved.is_dir()
    assert (preserved / "payload" / "report.md").read_text(encoding="utf-8") == "v2"
    assert TeamEvent.TASK_CANCELLED in _event_types(env.bus)

    # A cancelled delivery task cannot be reopened.
    assert not (await env.author.complete("final")).ok


@pytest.mark.asyncio
async def test_second_round_without_evidence_is_preserved_as_unverified(env):
    await _final_task(env)
    assert (await env.author.complete("final")).ok
    assert (await env.reviewer.verify_task("final", "fail", "rework")).ok
    _write(env.tmp_path / "out-final" / "report.md", "v2")
    assert (await env.author.complete("final")).ok

    assert (await env.reviewer.verify_task("final", "fail", "no evidence")).ok
    outcome = await _service(env).read_outcome("final")
    assert outcome.status == "unverified_preserved"
    assert outcome.preserved_path is not None
    assert (await env.leader.get("final")).status == TaskStatus.CANCELLED.value


@pytest.mark.asyncio
async def test_unsafe_second_round_is_rejected_and_latest_safe_candidate_preserved(env):
    await _final_task(env)
    assert (await env.author.complete("final")).ok
    assert (await env.reviewer.verify_task("final", "fail", "rework")).ok

    output_root = env.tmp_path / "out-final"
    _write(output_root / "report.md", "v2")
    _write(env.tmp_path / "outside.txt", "secret")
    (output_root / "escape").symlink_to(env.tmp_path / "outside.txt")
    assert (await env.author.complete("final")).ok
    second = await _manifest(env, 2)
    assert second.safe is False

    assert (await env.reviewer.verify_task("final", "fail", "unsafe")).ok
    outcome = await _service(env).read_outcome("final")
    assert outcome.status == "rejected_unsafe"
    assert outcome.preserved_path is not None
    preserved = Path(outcome.preserved_path)
    # The newest safe snapshot is round 1, not the unsafe round-2 candidate.
    assert (preserved / "payload" / "report.md").read_text(encoding="utf-8") == "v1"
    assert not (preserved / "payload" / "escape").exists()
    assert (await env.leader.get("final")).status == TaskStatus.CANCELLED.value


# ---------------------------------------------------------------------------
# Ordinary requests stay on the native path with zero hardening effects
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ordinary_request_has_no_delivery_side_effects(env):
    await env.leader.add(title="plain", content="work", task_id="plain")
    assert (await env.author.claim("plain")).ok
    assert (await env.leader.set_reviewer("plain", ["reviewer"])).ok

    submitted = await env.author.complete("plain")
    assert submitted.ok, submitted.reason
    task = await env.leader.get("plain")
    assert task.status == TaskStatus.IN_REVIEW.value
    assert task.review_round == 1

    passed = await env.reviewer.verify_task("plain", "pass")
    assert passed.ok, passed.reason
    assert (await env.leader.get("plain")).status == TaskStatus.COMPLETED.value

    assert env.leader.get_delivery_registration("plain") is None
    assert env.leader.get_delivery_service("plain") is None
    assert env.leader._delivery_service is None
    delivery_root = env.tmp_path / "delivery"
    assert not delivery_root.exists()
    assert not (env.tmp_path / "plans").exists()
    assert get_active_scope(TEAM, SESSION) is None
    assert _load_evidence() is False


# ---------------------------------------------------------------------------
# Regression coverage for reviewed hardening edge cases
# ---------------------------------------------------------------------------


def test_freezer_blocks_relative_input_symlink_escape(tmp_path):
    """A relative input path that resolves outside the root is still an anomaly."""
    root = tmp_path / "out"
    _write(root / "report.md", "report")
    outside = _write(tmp_path / "outside.csv", "secret")
    (root / "source.csv").symlink_to(outside)
    staging = tmp_path / "staging"
    staging.mkdir()

    manifest = freeze_candidate(
        output_root=root,
        required_paths=["report.md"],
        task_id="t1",
        review_round=1,
        staging_dir=staging,
        input_digests={"source.csv": _sha("secret")},
    )

    assert manifest.safe is False
    assert any(
        "input path escapes output root: source.csv" in item
        for item in manifest.input_anomalies
    )


@pytest.mark.asyncio
async def test_same_requirement_rerun_replaces_failed_check(env):
    """A re-run with a different command replaces the earlier failing verdict."""
    await _final_task(env)
    assert (await env.author.complete("final")).ok
    manifest = await _manifest(env, 1)
    service = _service(env)

    await service.record_verification_check(
        task_id="final",
        review_round=1,
        candidate_digest=manifest.candidate_digest,
        reviewer="reviewer",
        requirement="test suite",
        command_or_method="pytest -q",
        exit_code=1,
    )
    refused = await env.reviewer.verify_task("final", "pass")
    assert not refused.ok
    assert "exit code 1" in refused.reason

    await service.record_verification_check(
        task_id="final",
        review_round=1,
        candidate_digest=manifest.candidate_digest,
        reviewer="reviewer",
        requirement="test suite",
        command_or_method="pytest -q -x",
        exit_code=0,
    )
    checks = await service.load_checks("final", 1, manifest.candidate_digest)
    assert [(check.requirement, check.exit_code) for check in checks] == [
        ("test suite", 0)
    ]

    passed = await env.reviewer.verify_task("final", "pass")
    assert passed.ok, passed.reason


@pytest.mark.asyncio
async def test_checks_with_prefix_collision_do_not_verify_candidate(env):
    """Only records carrying the full candidate digest count as evidence."""
    await _final_task(env)
    assert (await env.author.complete("final")).ok
    manifest = await _manifest(env, 1)
    service = _service(env)

    remainder = "0" * 52 if manifest.candidate_digest[12] != "0" else "1" * 52
    colliding = manifest.candidate_digest[:12] + remainder
    assert colliding != manifest.candidate_digest
    await service.record_verification_check(
        task_id="final",
        review_round=1,
        candidate_digest=colliding,
        reviewer="reviewer",
        requirement="report exists",
        command_or_method="read report",
        exit_code=0,
    )

    assert await service.load_checks("final", 1, manifest.candidate_digest) == []
    refused = await env.reviewer.verify_task("final", "pass")
    assert not refused.ok
    assert "missing verification evidence" in refused.reason


@pytest.mark.asyncio
async def test_pass_only_accepts_current_reviewers_evidence(env):
    """Author or co-reviewer records can never pass another reviewer's verdict."""
    await _final_task(env, reviewers=["reviewer", "outsider"])
    assert (await env.author.complete("final")).ok
    manifest = await _manifest(env, 1)

    await _record_ok(env, manifest, reviewer="outsider")
    await _record_ok(env, manifest, reviewer="author")

    refused = await env.reviewer.verify_task("final", "pass")
    assert not refused.ok
    assert "missing verification evidence" in refused.reason
    assert (await env.leader.get("final")).status == TaskStatus.IN_REVIEW.value

    await _record_ok(env, manifest, reviewer="reviewer")
    passed = await env.reviewer.verify_task("final", "pass")
    assert passed.ok, passed.reason


@pytest.mark.asyncio
async def test_pass_blockers_reject_author_as_reviewer(env):
    """An author cannot become the evidence owner by naming themselves."""
    await _final_task(env)
    assert (await env.author.complete("final")).ok
    manifest = await _manifest(env, 1)
    registration = env.leader.get_delivery_registration("final")

    blockers = await _service(env).pass_blockers(
        registration, manifest, reviewer="author"
    )

    assert any(
        "not an authorized independent reviewer" in item for item in blockers
    )


def test_load_evidence_without_scope_identity_never_broadcasts():
    """A call with no team + session must not write into every active scope."""
    token = set_session_id(SESSION)
    try:
        with _scope():
            assert record_loaded_skill(
                SKILL, content="body", skill_directory="/s"
            ) is False
            assert record_loaded_skill(
                SKILL,
                content="body",
                skill_directory="/s",
                team_name="",
                session_id="",
            ) is False
            assert get_active_scope(TEAM, SESSION).loaded_skill(SKILL) is None
    finally:
        reset_session_id(token)


@pytest.mark.asyncio
async def test_skill_tool_records_only_primary_skill_md(tmp_path):
    """Reading ``sub/SKILL.md`` is nested content, not a top-level Skill load."""
    from openjiuwen.core.single_agent.skills.skill_manager import Skill
    from openjiuwen.harness.tools.skills.skill_tool import SkillTool

    skill_dir = tmp_path / "deliberative-delivery"
    _write(skill_dir / "SKILL.md", "primary body")
    _write(skill_dir / "sub" / "SKILL.md", "nested body")
    skill = Skill(name=SKILL, description="delivery", directory=skill_dir)

    class _FS:
        async def read_file(self, path: str):
            return SimpleNamespace(
                code=0,
                data=SimpleNamespace(
                    content=Path(path).read_text(encoding="utf-8")
                ),
            )

    class _Operation:
        def fs(self):
            return _FS()

    tool = SkillTool(_Operation(), lambda session=None: [skill])
    token = set_session_id(SESSION)
    try:
        with _scope():
            nested = await tool.invoke(
                {"skill_name": SKILL, "relative_file_path": "sub/SKILL.md"}
            )
            assert nested.success is True
            assert get_active_scope(TEAM, SESSION).loaded_skill(SKILL) is None

            primary = await tool.invoke(
                {"skill_name": SKILL, "relative_file_path": "SKILL.md"}
            )
            assert primary.success is True
            evidence = get_active_scope(TEAM, SESSION).loaded_skill(SKILL)
            assert evidence["digest"] == _sha("primary body")
    finally:
        reset_session_id(token)


@pytest.mark.asyncio
async def test_losing_submit_cas_removes_its_staging(env):
    """A staging snapshot from a losing CAS must not linger for recovery."""
    await _final_task(env)
    original = env.db.task.submit_for_review
    env.db.task.submit_for_review = AsyncMock(return_value=False)
    try:
        result = await env.author.complete("final")
    finally:
        env.db.task.submit_for_review = original

    assert not result.ok
    task = await env.leader.get("final")
    assert task.status == TaskStatus.IN_PROGRESS.value
    assert task.review_round == 0
    assert list(_service(env).store.task_dir("final").glob("_staging_*")) == []
    assert _service(env).store.list_candidates("final") == []


@pytest.mark.asyncio
async def test_adopt_staged_candidate_prefers_newest_and_rejects_tampered(env):
    """Recovery adopts the newest complete staging, never a tampered one."""
    await _final_task(env)
    store = _service(env).store
    output_root = env.tmp_path / "out-final"

    _write(output_root / "report.md", "old")
    older_dir = store.allocate_staging_dir("final")
    older = freeze_candidate(
        output_root=output_root,
        required_paths=["report.md"],
        task_id="final",
        review_round=1,
        staging_dir=older_dir,
    )
    store.write_manifest_to(
        older_dir,
        older.model_copy(update={"created_at": "2020-01-01T00:00:00+00:00"}),
    )
    (older_dir / "payload" / "report.md").write_text(
        "tampered", encoding="utf-8"
    )

    assert store.adopt_staged_candidate("final", 1) is None
    assert older_dir.is_dir()

    _write(output_root / "report.md", "new")
    newer_dir = store.allocate_staging_dir("final")
    newer = freeze_candidate(
        output_root=output_root,
        required_paths=["report.md"],
        task_id="final",
        review_round=1,
        staging_dir=newer_dir,
    )
    store.write_manifest_to(
        newer_dir,
        newer.model_copy(update={"created_at": "2030-01-01T00:00:00+00:00"}),
    )

    adopted = store.adopt_staged_candidate("final", 1)
    assert adopted is not None
    assert adopted.candidate_digest == newer.candidate_digest
    assert not newer_dir.exists()
    candidate = store.candidate_dir("final", 1, newer.candidate_digest)
    assert (candidate / "payload" / "report.md").read_text(
        encoding="utf-8"
    ) == "new"
    assert older_dir.is_dir()


@pytest.mark.asyncio
async def test_preserve_candidate_refuses_tampered_payload(env):
    """Preservation is gated on the payload still matching the manifest."""
    await _final_task(env)
    assert (await env.author.complete("final")).ok
    manifest = await _manifest(env, 1)
    store = _service(env).store
    candidate = store.candidate_dir("final", 1, manifest.candidate_digest)
    (candidate / "payload" / "report.md").write_text(
        "tampered", encoding="utf-8"
    )

    with pytest.raises(DeliveryStoreError):
        store.preserve_candidate("final", manifest, candidate, label="delivery")


@pytest.mark.asyncio
async def test_one_delivery_task_per_request_across_manager_instances(env):
    """The one-task-per-request limit is per process/database, not per manager."""
    await env.leader.add(title="Final deliverable", content="deliver", task_id="final")
    assert (await env.author.claim("final")).ok
    assert (await env.leader.set_reviewer("final", ["reviewer"])).ok
    output_root = env.tmp_path / "out-final"
    _write(output_root / "report.md", "v1")
    publish_target = env.tmp_path / "pub-final"
    publish_target.mkdir()

    sibling = TeamTaskManager(
        team_name=TEAM,
        member_name="leader",
        db=env.db,
        messager=env.bus,
        plans_dir=env.tmp_path / "plans",
        leader_member_name="leader",
        dispatch_mode="autonomous",
    )
    kwargs = {
        "decision_ref": "decision-1",
        "output_root": output_root,
        "publish_target_dir": publish_target,
        "required_paths": ["report.md"],
    }

    with _scope():
        _load_evidence(directory=str(env.tmp_path))
        first = await env.leader.register_delivery_task("final", **kwargs)
        assert first.ok, first.reason

        second = await sibling.register_delivery_task("final", **kwargs)
        assert not second.ok
        assert "at most one final delivery task" in second.reason

        clear_delivery_registry(env.db)
        again = await sibling.register_delivery_task("final", **kwargs)
        assert again.ok, again.reason


def test_freezer_declared_only_ignores_staging_scripts_and_keeps_optional(tmp_path):
    """declared_only snapshots declared deliverables/optionals and ignores extra staging artifacts."""
    root = tmp_path / "staging_out"
    _write(root / "output" / "solution.json", '{"ok":true}')
    _write(root / "notes" / "summary.md", "summary")
    _write(root / "normalize.py", "print(1)")
    _write(root / "qa" / "selfcheck.py", "assert True")
    _write(root / "debug.log", "trace")
    staging = tmp_path / "frozen"
    staging.mkdir()

    manifest = freeze_candidate(
        output_root=root,
        required_paths=["output/solution.json"],
        extra_publish_paths=["notes/summary.md", "notes/absent_optional.md"],
        publish_scope="declared_only",
        task_id="t-scoped",
        review_round=1,
        staging_dir=staging,
    )

    assert manifest.safe is True
    assert manifest.missing_required == []
    assert [e.relative_path for e in manifest.files] == [
        "notes/summary.md",
        "output/solution.json",
    ]
    assert manifest.ignored_staging_files == [
        "debug.log",
        "normalize.py",
        "qa/selfcheck.py",
    ]
    assert not (staging / "payload" / "normalize.py").exists()


def test_publish_declared_only_rejects_undeclared_manifest_entry(tmp_path):
    """Defense-in-depth: publisher rejects any manifest entry outside declared deliverables."""
    from openjiuwen.agent_teams.delivery.models import DeliveryRegistration
    from openjiuwen.agent_teams.delivery.publisher import publish_candidate

    root = tmp_path / "out"
    _write(root / "solution.json", '{"ok":true}')
    _write(root / "leak.py", "secret")
    staging = tmp_path / "staging"
    staging.mkdir()
    manifest = freeze_candidate(
        output_root=root,
        required_paths=["solution.json"],
        publish_scope="all",
        task_id="t-pub-scope",
        review_round=1,
        staging_dir=staging,
    )
    target = tmp_path / "project"
    target.mkdir()
    reg = DeliveryRegistration(
        task_id="t-pub-scope",
        team_name=TEAM,
        session_id=SESSION,
        request_token="req-1",
        skill_name=SKILL,
        skill_digest="digest",
        skill_directory=str(tmp_path),
        decision_ref="delivery.json",
        output_root=str(root),
        publish_target_dir=str(target),
        delivery_root=str(tmp_path / "delivery"),
        required_paths=["solution.json"],
        publish_scope="declared_only",
    )
    res = publish_candidate(registration=reg, manifest=manifest, candidate_dir=staging)
    assert not res.ok
    assert "undeclared" in res.reason
    assert not (target / "leak.py").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("repair", [True, False])
async def test_c4_same_candidate_rework(env, repair):
    root, _ = await _final_task(env)
    service = _service(env)
    reg = await service.read_registration("final")
    from openjiuwen.agent_teams.tools.task_manager import _register_delivery_task
    reg = reg.model_copy(update={"acceptance_plan": {"entry": "read entry"}})
    await service.register(reg)
    _register_delivery_task(env.leader.db, reg)
    assert (await env.author.complete("final")).ok
    manifest = await _manifest(env, 1)
    reason = "FAIL [REPAIR] missing entry" if repair else "FAIL no environment"
    feedback = f'r1:{manifest.candidate_digest[:12]} {{"entry":"{reason}"}}'
    result = await env.reviewer.verify_task("final", "fail", feedback)
    assert result.ok, result.reason
    retry = await env.author.complete("final")
    if repair:
        assert not retry.ok and "Unchanged repair" in retry.reason
        assert (await env.leader.get("final")).review_round == 1
        _write(root / "report.md", "updated")
        retry = await env.author.complete("final")
    assert retry.ok, retry.reason


@pytest.mark.asyncio
async def test_incremental_merge_authorization_and_publication(env):
    project = env.tmp_path / "pub-final"
    repo = project / "inputs/src"
    _write(repo / "report.md", "previous")
    _write(repo / "src/helper.py", "keep")
    _write(repo / "old.txt", "remove")
    _write(repo / ".git/config", "private")
    _write(repo / ".env", "private")
    root, _ = await _final_task(env, register_kwargs=dict(
        inherit_from="inputs/src", deleted_paths=("old.txt",), publish_scope="declared_only"))
    reg = env.leader.get_delivery_registration("final")
    _write(root / "new.txt", "new")
    rejected = await env.author.complete("final")
    assert not rejected.ok and "new.txt" in rejected.reason
    assert (await env.leader.get("final")).review_round == 0
    assert not (await env.author.approve_delivery_files("final", ["new.txt"], reg.request_token)).ok
    assert not (await env.leader.approve_delivery_files("final", ["old.txt"], reg.request_token)).ok
    assert (await env.leader.approve_delivery_files("final", ["new.txt"], reg.request_token)).ok
    assert (await env.author.complete("final")).ok
    assert not (await env.leader.approve_delivery_files("final", ["later"], reg.request_token)).ok
    manifest = await _manifest(env, 1)
    assert sorted(f.relative_path for f in manifest.files) == ["new.txt", "report.md", "src/helper.py"]
    await _record_ok(env, manifest)
    result = await env.reviewer.verify_task("final", "pass")
    assert result.ok, result.reason
    published = Path(reg.publish_target_dir)
    assert (published / "report.md").read_text() == "v1"
    assert (published / "src/helper.py").read_text() == "keep"
    assert (published / "new.txt").read_text() == "new"
    assert not (published / "old.txt").exists()
    assert (repo / "old.txt").read_text() == "remove"
    assert (repo / "report.md").read_text() == "previous"


@pytest.mark.asyncio
async def test_incremental_drift_prevents_review(env):
    source = _write(env.tmp_path / "pub-final/source/x", "before")
    await _final_task(env, register_kwargs=dict(inherit_from="source", publish_scope="declared_only"))
    source.write_text("after")
    result = await env.author.complete("final")
    assert not result.ok and "Baseline changed" in result.reason


def test_incremental_scope_safety(tmp_path):
    from openjiuwen.agent_teams.delivery.incremental import baseline
    _write(tmp_path / "repo/a", "a")
    for source, removed in [(".", []), ("../x", []), ("repo", ["missing"]), ("repo", ["a"])]:
        with pytest.raises(ValueError):
            baseline(tmp_path, source, removed, ["a"])
    (tmp_path / "repo/link").symlink_to(tmp_path / "repo/a")
    with pytest.raises(ValueError):
        baseline(tmp_path, "repo", [], [])


@pytest.mark.asyncio
async def test_incremental_interrupted_publication_is_retryable(env, monkeypatch):
    from openjiuwen.agent_teams.delivery import publisher
    project = env.tmp_path / "pub-final"
    _write(project / "source/original", "original")
    await _final_task(env, register_kwargs=dict(inherit_from="source", publish_scope="declared_only"))
    assert (await env.author.complete("final")).ok
    reg = env.leader.get_delivery_registration("final")
    manifest = await _manifest(env, 1)
    service = _service(env)
    copy = publisher._copy_atomic

    def interrupted(src, dest):
        copy(src, dest)
        raise OSError("interrupted copy")

    with monkeypatch.context() as m:
        m.setattr(publisher, "_copy_atomic", interrupted)
        assert not (await service.publish(reg, manifest)).ok
    assert not Path(reg.publish_target_dir).exists()
    assert not list(project.glob(".publishing-*"))
    assert (await service.publish(reg, manifest)).ok
    assert (await service.publish(reg, manifest)).ok
