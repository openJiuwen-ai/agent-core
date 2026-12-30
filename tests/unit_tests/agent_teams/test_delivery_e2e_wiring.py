"""End-to-end wiring for ``deliberative-delivery`` delivery hardening.

The tests drive the real task manager / delivery store / rail combination
through the full protected flow:

    explicit scope + Skill load -> light decision -> create_task + update_task
    -> automatic registration -> freeze -> rework -> reviewer evidence ->
    publish (or preserve-and-cancel)

They also pin the two red lines: an ordinary request performs no hardening
work at all, and the read-only verification factory is never invoked unless a
protected task is actually in review with an independent reviewer.
"""

from __future__ import annotations

import contextlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from openjiuwen.agent_teams.context import reset_session_id, set_session_id
from openjiuwen.agent_teams.delivery.models import DeliveryStatus
from openjiuwen.agent_teams.delivery.rail import DeliveryHardeningRail
from openjiuwen.agent_teams.messager import Messager
from openjiuwen.agent_teams.schema.events import (
    DeliveryResultEvent,
    EventMessage,
    TeamEvent,
)
from openjiuwen.agent_teams.schema.status import MemberMode, TaskStatus
from openjiuwen.agent_teams.skill.request_scope import (
    DELIBERATIVE_DELIVERY_SKILL,
    clear_scope,
    record_loaded_skill,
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
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext, ToolCallInputs
from openjiuwen.harness.tools.base_tool import ToolOutput

TEAM = "delivery-e2e-team"
SESSION = "delivery-e2e-session"
SKILL = DELIBERATIVE_DELIVERY_SKILL
TASK_ID = "final-deliverable"


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _scope():
    return selected_skills(TEAM, SESSION, frozenset({SKILL}))


def _load_skill(directory: Path) -> None:
    record_loaded_skill(
        SKILL,
        content="# fake SKILL.md\n",
        skill_directory=str(directory),
        session_id=SESSION,
    )


def _decision(workspace: Path, *, output: str = "output", publish: str = "published") -> Path:
    return _write(
        workspace / "_deliberation" / "decision.md",
        "# 轻决议\n\n"
        "## 必交相对路径\n\n"
        "- report.md\n"
        "- brief.md\n\n"
        f"output_root: {output}\n"
        f"publish_target_dir: {publish}\n",
    )


def _callback(tool_name: str, args: dict[str, Any] | None = None, result: Any = None):
    return AgentCallbackContext(
        agent=None,
        inputs=ToolCallInputs(
            tool_name=tool_name,
            tool_args=args or {},
            tool_result=result if result is not None else ToolOutput(success=True),
        ),
    )


def _delivery_events(bus: AsyncMock) -> list[Any]:
    return [
        call.kwargs["message"]
        for call in bus.publish.call_args_list
        if call.kwargs["message"].event_type == TeamEvent.DELIVERY_RESULT
    ]


@pytest_asyncio.fixture
async def env(tmp_path, monkeypatch):
    """Real in-memory team DB with leader / author / reviewer managers + rails."""
    token = set_session_id(SESSION)
    db = TeamDatabase(
        DatabaseConfig(db_type=DatabaseType.SQLITE, connection_string=":memory:")
    )
    await db.initialize()
    await db.team.create_team(
        team_name=TEAM,
        display_name="Delivery E2E Team",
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

    def manager(member: str) -> TeamTaskManager:
        return TeamTaskManager(
            team_name=TEAM,
            member_name=member,
            db=db,
            messager=bus,
            plans_dir=tmp_path / "plans",
            leader_member_name="leader",
            dispatch_mode="autonomous",
        )

    leader = manager("leader")
    author = manager("author")
    reviewer = manager("reviewer")
    outsider = manager("outsider")

    def rail(manager_obj: TeamTaskManager, role: str, factory=None) -> DeliveryHardeningRail:
        backend = SimpleNamespace(
            task_manager=manager_obj,
            db=db,
            team_name=TEAM,
            member_name=manager_obj.member_name,
            is_leader=role == "leader",
        )
        return DeliveryHardeningRail(
            team_backend=backend,
            team_name=TEAM,
            member_name=manager_obj.member_name,
            role=role,
            workspace_root=tmp_path,
            verification_sysop_factory=factory,
        )

    from openjiuwen.core.sys_operation import OperationMode, SysOperation

    execute = AsyncMock()
    monkeypatch.setattr(SysOperation, "shell", lambda self: SimpleNamespace(execute_cmd=execute))
    monkeypatch.setattr(SysOperation, "__init__", lambda self, card: None)
    sandbox_card = SimpleNamespace(mode=OperationMode.SANDBOX)

    state = SimpleNamespace(
        tmp_path=tmp_path,
        db=db,
        bus=bus,
        leader=leader,
        author=author,
        reviewer=reviewer,
        outsider=outsider,
        leader_rail=rail(leader, "leader"),
        author_rail=rail(author, "teammate"),
        reviewer_rail=rail(reviewer, "teammate", lambda **kwargs: sandbox_card),
        execute=execute,
        make_rail=rail,
    )
    try:
        yield state
    finally:
        clear_delivery_registry(db)
        clear_scope(TEAM, SESSION)
        await db.close()
        reset_session_id(token)


async def _create_claimed_task(env, *, task_id: str = TASK_ID) -> None:
    await env.leader.add(
        title="[FINAL] Final deliverable",
        content=(
            "Deliver the report. Decision: _deliberation/decision.md"
        ),
        task_id=task_id,
    )
    assert (await env.author.claim(task_id)).ok


async def _attach_reviewer_through_rail(env, *, task_id: str = TASK_ID) -> None:
    assert (await env.leader.set_reviewer(task_id, ["reviewer"])).ok
    await env.leader_rail.after_tool_call(
        _callback(
            "team.update_task",
            {"task_id": task_id, "reviewer": ["reviewer"]},
            ToolOutput(success=True),
        )
    )


def _write_candidate(env, *, version: str = "v1") -> Path:
    output = env.tmp_path / "output"
    _write(output / "report.md", f"report {version}\n")
    _write(output / "brief.md", f"brief {version}\n")
    return output


async def _reviewer_runs_quick_audit(env, *, exit_code: int = 0) -> None:
    from openjiuwen.core.common.exception.codes import StatusCode

    env.execute.return_value = SimpleNamespace(
        code=StatusCode.SUCCESS.code,
        data=SimpleNamespace(exit_code=exit_code, stdout="ok", stderr=""),
    )
    callback = _callback("bash", {"command": "delivery_quick_audit"})
    await env.reviewer_rail.before_tool_call(callback)
    assert callback.inputs.tool_result.success is (exit_code == 0)
    command = env.execute.call_args.args[0]
    assert "/payload" in command
    assert "--require report.md --require brief.md" in command


@pytest.mark.asyncio
async def test_full_pass_publishes_and_emits_result_event(env):
    _write_candidate(env, version="v1")
    decision = _decision(env.tmp_path)
    assert decision.is_file()

    with _scope_guard(env):
        await _create_claimed_task(env)
        await _attach_reviewer_through_rail(env)
        registration = env.leader.get_delivery_registration(TASK_ID)
        assert registration is not None
        assert registration.decision_ref == str(decision)
        assert registration.required_paths == ["report.md", "brief.md"]

        # Round 1: freeze, then a pass without evidence is refused.
        submitted = await env.author.complete(TASK_ID)
        assert submitted.ok, submitted.reason
        task = await env.leader.get(TASK_ID)
        assert task.status == TaskStatus.IN_REVIEW.value
        assert task.review_round == 1

        refused = await env.reviewer.verify_task(TASK_ID, "pass")
        assert refused.ok is False
        assert "missing verification evidence" in refused.reason

        # The reviewer's command is captured as evidence for round 1.
        await _reviewer_runs_quick_audit(env)
        service = env.leader.get_delivery_service(TASK_ID)
        manifest = await service.current_manifest(TASK_ID, 1)
        checks = await service.load_checks(TASK_ID, 1, manifest.candidate_digest)
        assert [(check.requirement, check.exit_code) for check in checks] == [
            ("quick_audit", 0)
        ]

        # First fail sends it back to the author; the round does not advance.
        failed = await env.reviewer.verify_task(TASK_ID, "fail", feedback="fix the numbers")
        assert failed.ok, failed.reason
        assert (await env.leader.get(TASK_ID)).status == TaskStatus.IN_PROGRESS.value

        _write_candidate(env, version="v2")
        resubmitted = await env.author.complete(TASK_ID)
        assert resubmitted.ok, resubmitted.reason
        task = await env.leader.get(TASK_ID)
        assert task.status == TaskStatus.IN_REVIEW.value
        assert task.review_round == 2

        # Round-1 evidence cannot verify the new candidate; round 2 re-runs first.
        stale = await env.reviewer.verify_task(TASK_ID, "pass")
        assert stale.ok is False
        assert "missing verification evidence" in stale.reason
        await _reviewer_runs_quick_audit(env)

        passed = await env.reviewer.verify_task(TASK_ID, "pass")
        assert passed.ok, passed.reason
        assert (await env.leader.get(TASK_ID)).status == TaskStatus.COMPLETED.value
        assert (env.tmp_path / "published" / "report.md").read_text() == "report v2\n"
        assert (env.tmp_path / "published" / "brief.md").read_text() == "brief v2\n"
        outcome = await service.read_outcome(TASK_ID)
        assert outcome.status == DeliveryStatus.PUBLISHED.value
        assert outcome.review_round == 2
        from openjiuwen.agent_teams.delivery.panorama import delivery_snapshot
        snapshot = delivery_snapshot(service.store, TEAM, SESSION, TASK_ID)
        assert snapshot["outcome"]["status"] == "published"
        assert snapshot["currentRound"] == 2
        assert [item["round"] for item in snapshot["rounds"]] == [1, 2]
        assert delivery_snapshot(service.store, TEAM, "other-session", TASK_ID) is None

        events = _delivery_events(env.bus)
        assert len(events) == 1
        payload = events[0].payload
        assert payload["task_id"] == TASK_ID
        assert payload["outcome"] == DeliveryStatus.PUBLISHED.value
        assert payload["review_round"] == 2
        assert payload["candidate_digest"] == outcome.candidate_digest
        assert payload["published_paths"] == ["brief.md", "report.md"]
        assert payload["missing_required"] == []
        assert payload["safe_candidate_path"].endswith(
            f"r2_{outcome.candidate_digest[:12]}"
        )


@pytest.mark.asyncio
async def test_second_failure_preserves_latest_safe_candidate_and_emits_result(env):
    _write_candidate(env, version="v1")
    _decision(env.tmp_path)

    with _scope_guard(env):
        await _create_claimed_task(env)
        await _attach_reviewer_through_rail(env)
        assert (await env.author.complete(TASK_ID)).ok
        await _reviewer_runs_quick_audit(env)
        assert (await env.reviewer.verify_task(TASK_ID, "fail", feedback="first")).ok

        _write_candidate(env, version="v2")
        assert (await env.author.complete(TASK_ID)).ok
        await _reviewer_runs_quick_audit(env)

        # Round 2 is the ceiling: a failure preserves the newest safe candidate
        # and cancels natively instead of opening round 3.
        failed = await env.reviewer.verify_task(TASK_ID, "fail", feedback="still wrong")
        assert failed.ok, failed.reason
        task = await env.leader.get(TASK_ID)
        assert task.status == TaskStatus.CANCELLED.value

        service = env.leader.get_delivery_service(TASK_ID)
        outcome = await service.read_outcome(TASK_ID)
        assert outcome.status == DeliveryStatus.PARTIAL_PRESERVED.value
        assert outcome.preserved_path
        preserved = Path(outcome.preserved_path)
        assert (preserved / "payload" / "report.md").read_text() == "report v2\n"

        events = _delivery_events(env.bus)
        assert len(events) == 1
        payload = events[0].payload
        assert payload["task_id"] == TASK_ID
        assert payload["outcome"] == DeliveryStatus.PARTIAL_PRESERVED.value
        assert payload["safe_candidate_path"] == outcome.preserved_path
        assert payload["published_paths"] == []

        # A third round can never be opened after the terminal outcome.
        reopened = await env.author.complete(TASK_ID)
        assert reopened.ok is False


@pytest.mark.asyncio
async def test_verification_context_factory_only_runs_for_protected_review(env):
    calls: list[dict[str, str]] = []

    def factory(**kwargs):
        calls.append(dict(kwargs))
        return {"card": "read-only"}

    reviewer_rail = env.make_rail(env.reviewer, "teammate", factory)
    _write_candidate(env, version="v1")
    _decision(env.tmp_path)

    with _scope_guard(env):
        # An ordinary (unregistered) task never reaches the factory.
        await env.leader.add(title="plain", content="ordinary", task_id="plain")
        assert (await env.author.claim("plain")).ok
        assert (await env.author.complete("plain")).ok
        assert reviewer_rail._role.value == "teammate"
        assert await reviewer_rail.build_verification_context("plain") is None
        assert calls == []

        # A protected task that has not entered review also stays untouched.
        await _create_claimed_task(env)
        await _attach_reviewer_through_rail(env)
        assert await reviewer_rail.build_verification_context(TASK_ID) is None
        assert calls == []

        assert (await env.author.complete(TASK_ID)).ok
        context = await reviewer_rail.build_verification_context(TASK_ID)
        assert context is not None
        assert len(calls) == 1
        assert calls[0]["candidate_dir"] == str(context.candidate_dir)
        assert calls[0]["scratch_dir"] == str(context.scratch_dir)
        assert context.candidate_dir.is_dir()
        assert context.scratch_dir.is_dir()
        assert context.candidate_dir != context.scratch_dir
        assert context.sysop_card == {"card": "read-only"}
        assert context.candidate_dir.name.startswith("r1_")


@contextlib.contextmanager
def _scope_guard(env):
    """Keep one explicit request scope active for the whole flow."""
    with _scope():
        _load_skill(env.tmp_path)
        yield


@pytest.mark.asyncio
async def test_monitor_forwards_delivery_result_event_verbatim(env):
    from openjiuwen.agent_teams.monitor.team_monitor import TeamMonitor

    monitor = TeamMonitor(TEAM, SESSION, env.db, SimpleNamespace())
    event = EventMessage.from_event(
        DeliveryResultEvent(
            team_name=TEAM,
            task_id=TASK_ID,
            outcome="published",
            review_round=2,
            candidate_digest="a" * 64,
            safe_candidate_path="/tmp/candidate",
            published_paths=["report.md"],
            blocking_reasons=[],
            detail="published",
        )
    )

    await monitor._on_event(event)

    forwarded = monitor._delivery_event_queue.get_nowait()
    assert forwarded.event_type == TeamEvent.DELIVERY_RESULT
    assert forwarded.payload["outcome"] == "published"
    assert forwarded.payload["candidate_digest"] == "a" * 64


@pytest.mark.asyncio
async def test_ordinary_and_selected_but_unloaded_requests_have_zero_side_effects(env):
    await _create_claimed_task(env)
    assert (await env.leader.set_reviewer(TASK_ID, ["reviewer"])).ok
    env.bus.reset_mock()

    update_ctx = _callback(
        "team.update_task",
        {"task_id": TASK_ID, "reviewer": ["reviewer"]},
        ToolOutput(success=True),
    )
    command_ctx = _callback(
        "execute_cmd",
        {"command": "python scripts/quick_audit.py"},
        ToolOutput(success=True, data={"exit_code": 0, "stdout": "ok"}),
    )
    model_ctx = AgentCallbackContext(agent=None, inputs={})

    # 1) Ordinary request: no scope at all.
    assert await env.leader_rail.before_model_call(model_ctx) is None
    await env.leader_rail.after_tool_call(update_ctx)
    await env.reviewer_rail.after_tool_call(command_ctx)

    # 2) This round selected the Skill but never loaded it.
    with selected_skills(TEAM, SESSION, frozenset({SKILL})):
        await env.leader_rail.after_tool_call(update_ctx)
        await env.reviewer_rail.after_tool_call(command_ctx)

    # 3) A previous round loaded it; this round selected nothing.
    with _scope():
        _load_skill(env.tmp_path)
    await env.leader_rail.after_tool_call(update_ctx)
    await env.reviewer_rail.after_tool_call(command_ctx)

    assert env.leader.get_delivery_registration(TASK_ID) is None
    assert env.leader.get_delivery_service(TASK_ID) is None
    assert env.leader._delivery_service is None
    assert not (env.tmp_path / "delivery").exists()
    assert not (env.tmp_path / "_delivery").exists()
    assert not (env.tmp_path / "_deliberation").exists()
    assert env.bus.publish.call_args_list == []


@pytest.mark.asyncio
async def test_missing_in_memory_registration_does_not_bypass_review(env):
    _write_candidate(env)
    _decision(env.tmp_path)
    with _scope_guard(env):
        await _create_claimed_task(env)
        await _attach_reviewer_through_rail(env)
        assert (await env.author.complete(TASK_ID)).ok
    clear_delivery_registry(env.db)
    verdict = await env.reviewer.verify_task(TASK_ID, "pass")
    assert not verdict.ok
    assert "missing verification evidence" in verdict.reason


@pytest.mark.asyncio
async def test_ordinary_tool_output_is_not_review_evidence(env):
    _write_candidate(env)
    _decision(env.tmp_path)
    with _scope_guard(env):
        await _create_claimed_task(env)
        await _attach_reviewer_through_rail(env)
        assert (await env.author.complete(TASK_ID)).ok
        await env.reviewer_rail.after_tool_call(
            _callback("execute_cmd", {"command": "pwd"}, ToolOutput(
                success=True, data={"exit_code": 0, "stdout": "/workspace"},
            )),
        )
        verdict = await env.reviewer.verify_task(TASK_ID, "pass")
        assert not verdict.ok
        assert "missing verification evidence" in verdict.reason
        env.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_real_project_decision_headings_stage_and_audit_native_verdict(env):
    from openjiuwen.core.common.exception.codes import StatusCode
    from openjiuwen.core.foundation.llm import ToolMessage

    project = env.tmp_path / "project"
    publish = project / "commercialization-pilot"
    decision = _write(
        env.tmp_path / "_deliberation" / "decision.md",
        f"# Decision\n\n## output_root\n\n`{publish}`\n\n"
        f"## publish_target_dir\n\n`{publish}`\n\n"
        "## 必交相对路径\n- `commercialization-pilot/report.md`\n"
        "- `commercialization-pilot/brief.md`\n",
    )
    env.leader_rail._project_root = project
    env.leader_rail._search_roots = lambda: [env.tmp_path]
    from unittest.mock import patch

    with patch("openjiuwen.agent_teams.delivery.rail.team_workspace_dir", return_value=env.tmp_path):
        with _scope_guard(env):
            await _create_claimed_task(env)
            assert (await env.leader.set_reviewer(TASK_ID, ["reviewer"])).ok
            updated = _callback("team.update_task", {"task_id": TASK_ID, "reviewer": ["reviewer"]})
            updated.inputs.tool_msg = ToolMessage(content="Task updated", tool_call_id="update")
            await env.leader_rail.after_tool_call(updated)
            registration = env.leader.get_delivery_registration(TASK_ID)
            assert registration.decision_ref == str(decision)
            assert registration.publish_target_dir == str(publish)
            assert registration.output_root != registration.publish_target_dir
            assert registration.required_paths == ["report.md", "brief.md"]
            assert registration.output_root in updated.inputs.tool_msg.content
            for path in registration.required_paths:
                _write(Path(registration.output_root) / path, path)
            assert (await env.author.complete(TASK_ID)).ok
            env.execute.return_value = SimpleNamespace(
                code=StatusCode.SUCCESS.code,
                data=SimpleNamespace(exit_code=0, stdout="ok", stderr=""),
            )
            callback = _callback("team.verify_task", {"task_id": TASK_ID, "decision": "pass"})
            await env.reviewer_rail.before_tool_call(callback)
            assert env.execute.await_count == 1
            assert (await env.reviewer.verify_task(TASK_ID, "pass")).ok
            assert (publish / "report.md").read_text() == "report.md"


@pytest.mark.asyncio
async def test_chinese_label_same_as_above_and_project_root_fallback(env):
    """Real decision prose like '产出根 `output_root`：...' + '同上' or omitted publish_target_dir
    must resolve publish_target_dir inside project_root while isolating output_root."""
    from unittest.mock import patch

    project = env.tmp_path / "project_session"
    project.mkdir(parents=True, exist_ok=True)
    env.leader_rail._project_root = project
    env.leader_rail._search_roots = lambda: [env.tmp_path]

    # Case 1: Chinese label + backticked key + '同上' for publish_target_dir
    _write(
        env.tmp_path / "_deliberation" / "decision.md",
        "# 轻决议\n\n"
        f"- 产出根 `output_root`：`{project}`\n"
        "- `publish_target_dir`：同上（用户指定\"输出目录\"即项目目录，两者同一处）\n\n"
        "## 8 必交相对路径（相对 output_root 与 publish_target_dir 相同）\n"
        "- `commercialization_plan.md`（用户明确指定）\n"
        "- `financial_model.json`（用户明确指定）\n",
    )
    with patch("openjiuwen.agent_teams.delivery.rail.team_workspace_dir", return_value=env.tmp_path):
        with _scope_guard(env):
            await _create_claimed_task(env)
            assert (await env.leader.set_reviewer(TASK_ID, ["reviewer"])).ok
            updated = _callback("team.update_task", {"task_id": TASK_ID, "reviewer": ["reviewer"]})
            await env.leader_rail.after_tool_call(updated)
            registration = env.leader.get_delivery_registration(TASK_ID)
            assert registration is not None
            assert Path(registration.publish_target_dir) == project.resolve()
            assert Path(registration.output_root) != project.resolve()
            assert Path(registration.output_root).is_relative_to(env.tmp_path.resolve())
            assert registration.required_paths == ["commercialization_plan.md", "financial_model.json"]

    # Case 2: Omitted publish_target_dir with project_root present defaults to project_root
    from openjiuwen.agent_teams.delivery.rail import _Decision

    with patch("openjiuwen.agent_teams.delivery.rail.team_workspace_dir", return_value=env.tmp_path):
        output_root, publish_target, required = env.leader_rail._resolve_delivery_dirs(
            "task-fallback",
            _Decision(ref="decision.md", required_paths=["report.md"], output_root="", publish_target_dir=""),
        )
        assert Path(publish_target) == project.resolve()
        assert Path(output_root) != project.resolve()
        assert Path(output_root).is_relative_to(env.tmp_path.resolve())
        assert required == ["report.md"]

    # Case 3: Heading alias + natural-language project directory alias
    parsed_req, parsed_out, parsed_pub = env.leader_rail._parse_decision_text(
        Path("decision.md"),
        "## 正式交付目录 (`publish_target_dir`)\n\n项目目录\n\n## 必交相对路径\n- `index.html`\n",
    )
    assert parsed_req == ["index.html"]
    assert parsed_out == ""
    assert parsed_pub == "."
    with patch("openjiuwen.agent_teams.delivery.rail.team_workspace_dir", return_value=env.tmp_path):
        out3, pub3, _ = env.leader_rail._resolve_delivery_dirs(
            "task-alias",
            _Decision(ref="decision.md", required_paths=parsed_req, output_root=parsed_out, publish_target_dir=parsed_pub),
        )
        assert Path(pub3) == project.resolve()
        assert Path(out3) != project.resolve()


@pytest.mark.asyncio
async def test_preflight_and_limited_patch(env):
    output = _write_candidate(env)
    _decision(env.tmp_path)
    with _scope_guard(env):
        await _create_claimed_task(env)
        await _attach_reviewer_through_rail(env)
        _write(output / "schedule.csv", "day,cost\n1,2,500\n")
        result = await env.author.complete(TASK_ID)
        assert not result.ok and "schedule.csv" in result.reason
        assert not (await env.leader.get(TASK_ID)).review_round
        for n, reason in enumerate(["fix", "[PATCH] schedule.csv row 2", "[PATCH] again"], 1):
            _write(output / "schedule.csv", f"day,cost\n1,{n}\n")
            assert (await env.author.complete(TASK_ID)).ok
            assert (await env.leader.get(TASK_ID)).review_round == n
            assert (await env.reviewer.verify_task(TASK_ID, "fail", feedback=reason)).ok
        assert not (await env.author.complete(TASK_ID)).ok


@pytest.mark.asyncio
async def test_parallel_final_tasks_only_one_registration(env):
    import asyncio
    _decision(env.tmp_path)
    with _scope_guard(env):
        ids = ["final1", "final2", "final3"]
        for key in ids:
            await _create_claimed_task(env, task_id=key)
        await asyncio.gather(*(_attach_reviewer_through_rail(env, task_id=k) for k in ids))
        assert sum(bool(env.leader.get_delivery_registration(k)) for k in ids) == 1
        assert len(list(env.tmp_path.rglob("registration.json"))) == 1


@pytest.mark.asyncio
async def test_pending_final_registration_retries_on_leader_view(env):
    with _scope_guard(env):
        await _create_claimed_task(env)
        await _attach_reviewer_through_rail(env)
        assert env.leader.get_delivery_registration(TASK_ID) is None
        _decision(env.tmp_path)
        await env.leader_rail.after_tool_call(_callback("team.view_task", {"action": "list"}))
        assert env.leader.get_delivery_registration(TASK_ID) is not None


@pytest.mark.asyncio
async def test_verified_caveat_survives_receipt_and_internal_module_stays_internal(env):
    _decision(env.tmp_path)
    output = _write_candidate(env)
    with _scope_guard(env):
        await env.leader.add(title="Write module", content="internal", task_id="module")
        assert (await env.author.claim("module")).ok
        await _attach_reviewer_through_rail(env, task_id="module")
        assert env.leader.get_delivery_registration("module") is None
        await _create_claimed_task(env)
        await _attach_reviewer_through_rail(env)
        _write(output / "extra.json", '{"valid":true}')
        assert (await env.author.complete(TASK_ID)).ok
        note = "[P1] optional charts require colour printing"
        assert not (await env.reviewer.verify_task(TASK_ID, "pass", feedback=note)).ok
        await _reviewer_runs_quick_audit(env)
        assert (await env.reviewer.verify_task(TASK_ID, "pass", feedback=note)).ok
        receipt = await env.leader.get_delivery_service(TASK_ID).read_outcome(TASK_ID)
        assert receipt.detail == note
        assert "extra.json" in receipt.published_paths


@pytest.mark.asyncio
async def test_final_registration_isolated_and_reviewer_cannot_be_cleared(env):
    from openjiuwen.agent_teams.delivery.store import DeliveryStoreError
    _decision(env.tmp_path)
    _write_candidate(env)
    with _scope_guard(env):
        await _create_claimed_task(env)
        await _attach_reviewer_through_rail(env)
        bound = env.leader.get_delivery_registration(TASK_ID)
        assert bound
        other = TeamTaskManager("different-team", "leader", env.leader.db, env.bus,
                                plans_dir=env.tmp_path / "other" / "plans")
        assert other.get_delivery_registration(TASK_ID) is None
        assert await other.restore_delivery_registration(TASK_ID) is None
        token = set_session_id("other-session")
        try:
            assert env.leader.get_delivery_registration(TASK_ID) is None
            with pytest.raises(DeliveryStoreError):
                await env.leader.restore_delivery_registration(TASK_ID)
        finally:
            reset_session_id(token)
        assert (await env.author.complete(TASK_ID)).ok
        assert not (await env.leader.set_reviewer(TASK_ID, [])).ok
        await _reviewer_runs_quick_audit(env)
        assert (await env.reviewer.verify_task(TASK_ID, "pass")).ok
        for tool in ("bash", "edit_file", "write_file"):
            ctx = _callback(tool)
            await env.leader_rail.before_tool_call(ctx)
            assert not ctx.inputs.tool_result.success
        read = _callback("read_file")
        await env.author_rail.before_tool_call(read)
        assert read.inputs.tool_result.success
    with _scope_guard(env):
        assert env.leader.get_delivery_registration(TASK_ID) is None
        with pytest.raises(DeliveryStoreError):
            await env.leader.restore_delivery_registration(TASK_ID)
    ordinary = _callback("bash")
    await env.leader_rail.before_tool_call(ordinary)
    assert ordinary.inputs.tool_result.success


@pytest.mark.asyncio
async def test_missing_private_doc_reference_fails_before_review(env):
    _decision(env.tmp_path)
    output = _write_candidate(env)
    with _scope_guard(env):
        await _create_claimed_task(env)
        await _attach_reviewer_through_rail(env)
        for ref in ("`_deliberation/decision.md`", "[source](inputs/repo/docs/guide.md)"):
            _write(output / "report.md", ref)
            result = await env.author.complete(TASK_ID)
            assert not result.ok and "unpublished" in result.reason
        _write(output / "report.md", "[brief](brief.md)")
        assert (await env.author.complete(TASK_ID)).ok
        assert (await env.leader.get(TASK_ID)).review_round == 1


@pytest.mark.asyncio
async def test_independent_plan_regression_and_rollback(env):
    import json
    from openjiuwen.agent_teams.skill.request_scope import get_active_scope

    _decision(env.tmp_path)
    output = _write_candidate(env)
    plan = {"core": "verify totals", "body": ["report exists", "present", "values.json", "total"]}
    _write(output / "values.json", '{"total":10}')
    message = _callback("team.send_message", {"to": "leader", "content": "[ACCEPTANCE] " + json.dumps(plan)})
    with _scope():
        await env.reviewer_rail.after_tool_call(message)
        assert not get_active_scope(TEAM, SESSION).plans
        record_loaded_skill(SKILL, content="<!-- independent-review:v1 -->",
                            skill_directory=str(env.tmp_path), session_id=SESSION)
        await _create_claimed_task(env)
        await env.author_rail.after_tool_call(message)
        await _attach_reviewer_through_rail(env)
        assert not env.leader.get_delivery_registration(TASK_ID)
        assert not (await env.author.complete(TASK_ID)).ok
        await env.reviewer_rail.after_tool_call(message)
        await env.reviewer_rail.after_tool_call(_callback("send_message", {
            "to": "leader", "content": '[ACCEPTANCE] {"other":"changed"}'}))
        await env.leader_rail.after_tool_call(_callback("view_task", {"action": "get", "task_id": TASK_ID}))
        reg = env.leader.get_delivery_registration(TASK_ID)
        assert reg and reg.acceptance_plan == plan
        service = env.leader.get_delivery_service(TASK_ID)

        async def submit(n):
            result = await env.author.complete(TASK_ID)
            assert result.ok, result.reason
            m = await service.current_manifest(TASK_ID, n)
            token = f"r{n}:{m.candidate_digest[:12]}"
            view = _callback("view_task", {"action": "get", "task_id": TASK_ID})
            view.inputs.tool_msg = SimpleNamespace(content="task")
            await env.reviewer_rail.after_tool_call(view)
            assert token in view.inputs.tool_msg.content
            return m, token

        async def verdict(token, values, decision="pass", prefix=""):
            return await env.reviewer.verify_task(TASK_ID, decision, feedback=prefix + token + " " + json.dumps(values))

        m1, v1 = await submit(1)
        ok = {"core": "PASS sum=10", "body": "PASS total exists"}
        assert not (await verdict(v1, ok)).ok
        await _reviewer_runs_quick_audit(env)
        assert "--checks" in env.execute.call_args.args[0]
        assert not (await verdict(v1, {"core": "PASS sum=10"})).ok
        assert (await verdict(v1, dict(ok, core="FAIL check source"), "fail")).ok
        _write_candidate(env, version="v2")
        m2, v2 = await submit(2)
        assert not (await verdict(v1, ok)).ok
        assert (await verdict(v2, dict(ok, body="FAIL missing total"), "fail", "[PATCH] ")).ok
        assert service.store.read_findings(m2, "reviewer")["regressions"] == ["body"]
        marker = _write(output / ".restore-candidate", "r1:bad")
        assert not (await env.author.complete(TASK_ID)).ok
        marker.write_text(v1)
        m3, v3 = await submit(3)
        assert m3.candidate_digest == m1.candidate_digest != m2.candidate_digest
        assert not (await verdict(v3, ok)).ok
        await _reviewer_runs_quick_audit(env)
        assert (await verdict(v3, ok)).ok
        assert (env.tmp_path / "published/report.md").read_text() == "report v1\n"
        assert not (env.tmp_path / "published/.restore-candidate").exists()


@pytest.mark.parametrize("text", [
    '{}', '{"id": "a", "id":"b"}', '{"id": ["test","shell","file",""]}',
    '{"id":["test","number","../x",""]}', '{"id":["test","present","/etc/x",""]}',
    '{"id":["test","number","x","field"]}', '{"id":null}',
])
def test_review_plan_rejects_ambiguous_or_unsafe_input(text):
    from openjiuwen.agent_teams.delivery.acceptance import parse_plan
    with pytest.raises(ValueError):
        parse_plan(text)


@pytest.mark.asyncio
async def test_actual_audit_rejects_declared_rule_violation(env):
    import json
    import shlex
    import subprocess
    from openjiuwen.core.common.exception.codes import StatusCode

    skill = Path(__file__).resolve().parents[4] / "relay-claw/office-claw-skills/deliberative-delivery"
    if not (skill / "scripts/independent_checks.py").is_file():
        pytest.skip("companion OfficeAce skill unavailable")
    _decision(env.tmp_path)
    output = _write_candidate(env)
    _write(output / "values.json", '[{"values":[2,1]}]')
    with _scope():
        # The executable tuple contract belongs to the legacy skill.
        record_loaded_skill(SKILL, content="<!-- independent-review:v1 -->",
                            skill_directory=str(skill), session_id=SESSION)
        plan = {"order": ["ascending", "sorted", "values.json", "*/values"]}
        await env.reviewer_rail.after_tool_call(_callback("send_message", {
            "to": "leader", "content": "[ACCEPTANCE] " + json.dumps(plan)}))
        await _create_claimed_task(env)
        await _attach_reviewer_through_rail(env)
        assert (await env.author.complete(TASK_ID)).ok

        async def execute(cmd, *, cwd, timeout):
            result = subprocess.run(shlex.split(cmd), cwd=cwd, timeout=timeout,
                                    text=True, capture_output=True, check=False)
            return SimpleNamespace(code=StatusCode.SUCCESS.code, data=SimpleNamespace(
                exit_code=result.returncode, stdout=result.stdout, stderr=result.stderr))

        env.execute.side_effect = execute
        service = env.leader.get_delivery_service(TASK_ID)
        m = await service.current_manifest(TASK_ID, 1)
        verdict = _callback("team.verify_task", {"task_id": TASK_ID, "decision": "pass"})
        await env.reviewer_rail.before_tool_call(verdict)
        assert not verdict.inputs.tool_result.success
        assert "not ascending" in verdict.inputs.tool_result.error
        feedback = f'r1:{m.candidate_digest[:12]} ' + '{"order":"PASS claimed"}'
        assert not (await env.reviewer.verify_task(TASK_ID, "pass", feedback)).ok
        assert (await env.reviewer.verify_task(TASK_ID, "fail", feedback.replace("PASS claimed","FAIL unsorted"))).ok
        _write(output / "values.json", '[{"values":[1,2]}]')
        assert (await env.author.complete(TASK_ID)).ok
        m = await service.current_manifest(TASK_ID, 2)
        await env.reviewer_rail.before_tool_call(_callback("team.verify_task", {"task_id": TASK_ID, "decision": "pass"}))
        feedback = f'r2:{m.candidate_digest[:12]} ' + '{"order":"PASS verified"}'
        assert (await env.reviewer.verify_task(TASK_ID, "pass", feedback)).ok


@pytest.mark.asyncio
async def test_creative_draft_is_frozen_and_tampered_restore_rejected(env):
    from openjiuwen.agent_teams.delivery.acceptance import version

    decision = _decision(env.tmp_path)
    decision.write_text("preserve_draft: true\n" + decision.read_text())
    output = _write_candidate(env, version="revised")
    draft = env.tmp_path / "_draft/v1"
    _write(draft / "report.md", "original")
    with _scope():
        record_loaded_skill(SKILL, content="<!-- independent-review:v1 -->",
                            skill_directory=str(env.tmp_path), session_id=SESSION)
        await env.reviewer_rail.after_tool_call(_callback("send_message", {
            "to": "leader", "content": '[ACCEPTANCE] {"flow":"complete journey"}'}))
        await _create_claimed_task(env)
        await _attach_reviewer_through_rail(env)
        assert env.leader.get_delivery_registration(TASK_ID) is None
        _write(draft / "brief.md", "brief")
        await env.leader_rail.after_tool_call(_callback("view_task", {"action": "get", "task_id": TASK_ID}))
        service = env.leader.get_delivery_service(TASK_ID)
        original = await service.current_manifest(TASK_ID, 0)
        assert original is not None
        _write(draft / "report.md", "rewritten")
        payload = service.store.candidate_dir(TASK_ID, 0, original.candidate_digest) / "payload"
        assert (payload / "report.md").read_text() == "original"
        _write(output / ".restore-candidate", version(original))
        _write(payload / "report.md", "tampered")
        assert not (await env.author.complete(TASK_ID)).ok
        _write(payload / "report.md", "original")
        assert (await env.author.complete(TASK_ID)).ok
        current = await service.current_manifest(TASK_ID, 1)
        assert current.candidate_digest == original.candidate_digest
        assert not (await env.reviewer.verify_task(TASK_ID, "pass")).ok


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False])
async def test_first_candidate_uses_native_preflight_and_review(env, enabled):
    _decision(env.tmp_path)
    with _scope():
        body = "<!-- independent-review:v1 -->" + ("<!-- first-candidate:v1 -->" if enabled else "")
        record_loaded_skill(SKILL, content=body, skill_directory=str(env.tmp_path), session_id=SESSION)
        await env.reviewer_rail.after_tool_call(_callback("send_message", {
            "to": "leader", "content": '[ACCEPTANCE] {"core":"check report"}'}))
        await _create_claimed_task(env)
        await _attach_reviewer_through_rail(env)
        service = env.author.get_delivery_service(TASK_ID)
        _write(env.tmp_path / "output/report.md", "report")
        await env.author_rail.after_tool_call(_callback("write_file"))
        assert not await service.current_manifest(TASK_ID, 1)
        _write(env.tmp_path / "output/brief.md", "see `_modules/missing.md`")
        await env.author_rail.after_tool_call(_callback("bash"))
        assert not await service.current_manifest(TASK_ID, 1)
        _write_candidate(env)
        await env.reviewer_rail.after_tool_call(_callback("bash"))
        assert not await service.current_manifest(TASK_ID, 1)
        await env.author_rail.after_tool_call(_callback("bash"))
        await env.author_rail.after_tool_call(_callback("bash"))
        assert bool(await service.current_manifest(TASK_ID, 1)) == enabled
        assert not await service.current_manifest(TASK_ID, 2)
        assert not await service.read_outcome(TASK_ID)


@pytest.mark.asyncio
async def test_delivery_json_single_root_declared_only_end_to_end(env):
    """delivery.json enforces single project_root coordinates, staging isolation, and declared_only publish."""
    import json
    from unittest.mock import patch
    from openjiuwen.core.foundation.llm import ToolMessage

    project = env.tmp_path / "project_single_root"
    project.mkdir(parents=True, exist_ok=True)
    delivery_manifest = _write(
        env.tmp_path / "_deliberation" / "delivery.json",
        json.dumps(
            {
                "deliverables": ["output/solution.json", "dialogue.json"],
                "optional_deliverables": ["output/notes.md"],
            }
        ),
    )
    # Also place a conflicting decision.md; delivery.json must take precedence.
    _write(
        env.tmp_path / "_deliberation" / "decision.md",
        "## 必交相对路径\n- `wrong.txt`\n",
    )
    env.leader_rail._project_root = project
    env.leader_rail._search_roots = lambda: [env.tmp_path]

    with patch("openjiuwen.agent_teams.delivery.rail.team_workspace_dir", return_value=env.tmp_path):
        with _scope_guard(env):
            await _create_claimed_task(env)
            assert (await env.leader.set_reviewer(TASK_ID, ["reviewer"])).ok
            updated = _callback("team.update_task", {"task_id": TASK_ID, "reviewer": ["reviewer"]})
            updated.inputs.tool_msg = ToolMessage(content="Task updated", tool_call_id="update")
            await env.leader_rail.after_tool_call(updated)

            reg = env.leader.get_delivery_registration(TASK_ID)
            assert reg is not None
            assert reg.decision_ref == str(delivery_manifest.resolve())
            assert reg.publish_scope == "declared_only"
            assert Path(reg.publish_target_dir) == project.resolve()
            assert Path(reg.output_root).is_relative_to(env.tmp_path.resolve())
            assert reg.required_paths == ["output/solution.json", "dialogue.json"]
            assert reg.extra_publish_paths == ["output/notes.md"]

            out_root = Path(reg.output_root)
            _write(out_root / "output" / "solution.json", '{"ok":true}')
            _write(out_root / "dialogue.json", '{"nodes":[]}')
            # Write extra staging artifacts that must NOT leak to published target
            _write(out_root / "normalize.py", "# scratch")
            _write(out_root / "output" / "selfcheck.py", "# scratch2")
            _write(out_root / "qa" / "debug.json", "{}")

            from openjiuwen.core.common.exception.codes import StatusCode
            assert (await env.author.complete(TASK_ID)).ok
            env.execute.return_value = SimpleNamespace(
                code=StatusCode.SUCCESS.code,
                data=SimpleNamespace(exit_code=0, stdout="ok", stderr=""),
            )
            audit_cb = _callback("bash", {"command": "delivery_quick_audit"})
            await env.reviewer_rail.before_tool_call(audit_cb)
            assert audit_cb.inputs.tool_result.success
            cmd = env.execute.call_args.args[0]
            assert "--require output/solution.json --require dialogue.json" in cmd
            assert (await env.reviewer.verify_task(TASK_ID, "pass")).ok

            assert (project / "output" / "solution.json").read_text() == '{"ok":true}'
            assert (project / "dialogue.json").read_text() == '{"nodes":[]}'
            assert not (project / "normalize.py").exists()
            assert not (project / "output" / "selfcheck.py").exists()
            assert not (project / "qa").exists()


@pytest.mark.asyncio
async def test_decision_md_parenthetical_after_key_and_fail_closed_diagnostics(env):
    """Post-key Chinese parentheticals parse cleanly; malformed/missing files give specific diagnostics."""
    from openjiuwen.core.foundation.llm import ToolMessage

    project = env.tmp_path / "proj_fjsp"
    project.mkdir(parents=True, exist_ok=True)
    env.leader_rail._project_root = project
    env.leader_rail._search_roots = lambda: [env.tmp_path]

    # Case 1: Missing manifest gives specific delivery.json hint
    with _scope_guard(env):
        await _create_claimed_task(env)
        assert (await env.leader.set_reviewer(TASK_ID, ["reviewer"])).ok
        cb = _callback("team.update_task", {"task_id": TASK_ID, "reviewer": ["reviewer"]})
        cb.inputs.tool_msg = ToolMessage(content="Task updated", tool_call_id="u1")
        await env.leader_rail.after_tool_call(cb)
        assert env.leader.get_delivery_registration(TASK_ID) is None
        assert "delivery.json" in cb.inputs.tool_msg.content

        # Case 2: Malformed delivery.json fails immediately with exact error (no silent fallback)
        djson = _write(env.tmp_path / "_deliberation" / "delivery.json", '{"deliverables": []}')
        cb2 = _callback("team.view_task", {"action": "get", "task_id": TASK_ID})
        cb2.inputs.tool_msg = ToolMessage(content="Task", tool_call_id="v1")
        await env.leader_rail.after_tool_call(cb2)
        assert env.leader.get_delivery_registration(TASK_ID) is None
        assert "at least one relative file path" in cb2.inputs.tool_msg.content

    # Case 3: Post-key Chinese parentheticals in decision.md (fjsp H3 style)
    djson.unlink()
    _write(
        env.tmp_path / "_deliberation" / "decision.md",
        "# Decision\n\n"
        f"- output_root（主笔独占工作区输出目录）：{env.tmp_path / 'draft_fjsp'}\n"
        f"- publish_target_dir（正式交付目录）：{project / 'output'}\n\n"
        "## 必交相对路径\n"
        "- `solution.json`\n"
        "- `schedule.csv`\n",
    )
    parsed_req, parsed_out, parsed_pub = env.leader_rail._parse_decision_text(
        env.tmp_path / "_deliberation" / "decision.md",
        (env.tmp_path / "_deliberation" / "decision.md").read_text(encoding="utf-8"),
    )
    assert parsed_req == ["solution.json", "schedule.csv"]
    assert Path(parsed_out) == env.tmp_path / "draft_fjsp"
    assert Path(parsed_pub) == project / "output"

    # Case 4: Unparseable publish_target_dir raises ValueError instead of silent '.' fallback
    with pytest.raises(ValueError):
        env.leader_rail._parse_decision_text(
            Path("decision.md"),
            "- publish_target_dir（正式交付目录）：   \n## 必交相对路径\n- `solution.json`\n",
        )


@pytest.mark.asyncio
async def test_gate1_blocks_direct_write_to_publish_target_before_publish(env):
    """Gate 1 prevents bypassing staging/review by writing declared outputs directly to project_root."""
    import json
    from unittest.mock import patch
    from openjiuwen.core.single_agent.rail.base import tool_call_skipped

    project = env.tmp_path / "project_gate1"
    project.mkdir(parents=True, exist_ok=True)
    _write(
        env.tmp_path / "_deliberation" / "delivery.json",
        json.dumps({"deliverables": ["output/solution.json"]}),
    )
    env.leader_rail._project_root = project
    env.leader_rail._search_roots = lambda: [env.tmp_path]
    env.author_rail._project_root = project
    env.author_rail._search_roots = lambda: [env.tmp_path]

    with patch("openjiuwen.agent_teams.delivery.rail.team_workspace_dir", return_value=env.tmp_path):
        with _scope_guard(env):
            await _create_claimed_task(env)
            await _attach_reviewer_through_rail(env)
            reg = env.leader.get_delivery_registration(TASK_ID)
            assert reg is not None

            # Direct write to project_root/output/solution.json (relative or absolute) must be blocked.
            direct_abs = _callback("write_file", {"file_path": str(project / "output" / "solution.json"), "content": "x"})
            await env.author_rail.before_tool_call(direct_abs)
            assert tool_call_skipped(direct_abs)
            assert not direct_abs.inputs.tool_result.success
            assert "Direct write to delivery target" in direct_abs.inputs.tool_result.error

            direct_rel = _callback("edit_file", {"file_path": "output/solution.json", "old_string": "a", "new_string": "b"})
            await env.author_rail.before_tool_call(direct_rel)
            assert tool_call_skipped(direct_rel)
            assert not direct_rel.inputs.tool_result.success

            # Writing into staging output_root IS permitted.
            staged_write = _callback("write_file", {"file_path": str(Path(reg.output_root) / "output" / "solution.json"), "content": "x"})
            await env.author_rail.before_tool_call(staged_write)
            assert not tool_call_skipped(staged_write)


@pytest.mark.asyncio
async def test_gate2_blind_reviewer_isolation_before_acceptance_freeze(env):
    """Gate 2 physically blocks blind reviewer reads of drafts/decision.md until [ACCEPTANCE] is frozen."""
    from unittest.mock import patch
    from openjiuwen.core.single_agent.rail.base import tool_call_skipped

    skill = Path(__file__).resolve().parents[4] / "relay-claw/office-claw-skills/deliberative-delivery"
    project = env.tmp_path / "project_blind"
    _write(project / "input.csv", "a,b\n1,2\n")
    _write(env.tmp_path / "_deliberation" / "delivery.json", '{"deliverables": ["output/report.md"]}')
    _write(env.tmp_path / "_deliberation" / "decision.md", "secret solver hint")
    _write(env.tmp_path / "_staging" / "draft.py", "x = 1")
    _write(env.tmp_path / "_delivery" / "draft.json", "{}")

    env.reviewer_rail._project_root = project
    env.reviewer_rail._search_roots = lambda: [env.tmp_path]
    env.author_rail._project_root = project
    env.author_rail._search_roots = lambda: [env.tmp_path]

    with patch("openjiuwen.agent_teams.delivery.rail.team_workspace_dir", return_value=env.tmp_path):
        with _scope():
            record_loaded_skill(
                SKILL,
                content="<!-- independent-review:v1 -->",
                skill_directory=str(skill),
                session_id=SESSION,
            )
            await env.leader.add(
                title="Acceptance baseline [ACCEPTANCE]",
                content="Prepare blind [ACCEPTANCE] plan and validator",
                task_id="acc-prep",
            )
            assert (await env.reviewer.claim("acc-prep")).ok
            await env.leader.add(
                title="[FINAL] Final deliverable",
                content="Write deliverables",
                task_id=TASK_ID,
            )
            assert (await env.author.claim(TASK_ID)).ok

            # Reviewer is blocked from reading decision.md, _staging, _delivery
            for restricted in (
                str(env.tmp_path / "_deliberation" / "decision.md"),
                str(env.tmp_path / "_staging" / "draft.py"),
                str(env.tmp_path / "_delivery" / "draft.json"),
            ):
                cb = _callback("read_file", {"file_path": restricted})
                await env.reviewer_rail.before_tool_call(cb)
                assert tool_call_skipped(cb), f"expected block for {restricted}"
                assert "Blind review isolation" in cb.inputs.tool_result.error

            commands = [
                ("bash", {"command": "cat _draft/a"}),
                ("execute_cmd", {"cmd": "ls"}),
                ("execute_code", {"code": "open('_draft/a')"}),
            ]
            for name, args in commands:
                cb = _callback(name, args)
                await env.reviewer_rail.before_tool_call(cb)
                assert tool_call_skipped(cb)
                assert "Blind review isolation" in cb.inputs.tool_result.error

            # Reviewer CAN read project inputs and delivery.json
            for allowed in (
                str(project / "input.csv"),
                str(env.tmp_path / "_deliberation" / "delivery.json"),
            ):
                cb = _callback("read_file", {"file_path": allowed})
                await env.reviewer_rail.before_tool_call(cb)
                assert not tool_call_skipped(cb), f"should allow {allowed}"

            # Author is NEVER blocked from reading decision.md or _staging
            cb_author = _callback("read_file", {"file_path": str(env.tmp_path / "_deliberation" / "decision.md")})
            await env.author_rail.before_tool_call(cb_author)
            assert not tool_call_skipped(cb_author)

            # Once Reviewer sends valid [ACCEPTANCE], blind isolation lifts
            await env.reviewer_rail.after_tool_call(
                _callback("send_message", {"to": "leader", "content": '[ACCEPTANCE] {"core":"check"}'})
            )
            cb_after = _callback("read_file", {"file_path": str(env.tmp_path / "_deliberation" / "decision.md")})
            await env.reviewer_rail.before_tool_call(cb_after)
            assert not tool_call_skipped(cb_after)
            for name, args in commands:
                cb = _callback(name, args)
                await env.reviewer_rail.before_tool_call(cb)
                assert not tool_call_skipped(cb)


@pytest.mark.asyncio
@pytest.mark.parametrize("with_resource", [False, True])
async def test_gate3_validator_selftest_snapshot_tamper_proof_and_enforcement(env, with_resource):
    """Gate 3 rejects bad validators at freeze time, snapshots v1 immutably, and blocks bad candidates."""
    import json
    import shlex
    import subprocess
    from unittest.mock import patch
    from openjiuwen.core.common.exception.codes import StatusCode
    from openjiuwen.core.foundation.llm import ToolMessage

    skill = Path(__file__).resolve().parents[4] / "relay-claw/office-claw-skills/deliberative-delivery"
    if not (skill / "scripts/quick_audit.py").is_file():
        pytest.skip("companion OfficeAce skill unavailable")

    project = env.tmp_path / "project_val"
    _write(project / "expected.txt", "42\n")
    _write(env.tmp_path / "_deliberation" / "delivery.json", json.dumps({"deliverables": ["output/answer.json"]}))

    # Fixtures in reviewer workspace
    _write(env.tmp_path / "_acceptance" / "good" / "output" / "answer.json", '{"value": 42}')
    _write(env.tmp_path / "_acceptance" / "bad" / "output" / "answer.json", '{"value": 99}')

    # 1. Broken validator that always exits 0 (fails negative_fixture selftest)
    val_script = _write(
        env.tmp_path / "_acceptance" / "validate.py",
        "import sys\nsys.exit(0)\n",
    )
    for rail in (env.leader_rail, env.author_rail, env.reviewer_rail):
        rail._project_root = project
        rail._search_roots = lambda: [env.tmp_path]

    async def execute(cmd, *, cwd, timeout):
        result = subprocess.run(shlex.split(cmd), cwd=cwd, timeout=timeout, text=True, capture_output=True, check=False)
        return SimpleNamespace(code=StatusCode.SUCCESS.code, data=SimpleNamespace(
            exit_code=result.returncode, stdout=result.stdout, stderr=result.stderr))

    env.execute.side_effect = execute

    with patch("openjiuwen.agent_teams.delivery.rail.team_workspace_dir", return_value=env.tmp_path):
        with _scope():
            record_loaded_skill(
                SKILL,
                content="<!-- independent-review:v1 -->",
                skill_directory=str(skill),
                session_id=SESSION,
            )
            acceptance_payload = {
                "validator": {
                    "script": "_acceptance/validate.py",
                    "positive_fixture": "_acceptance/good",
                    "negative_fixtures": ["_acceptance/bad"],
                },
                "checks": {"val": "independent validator checks value==expected"},
            }
            bad_msg = _callback("send_message", {"to": "leader", "content": "[ACCEPTANCE] " + json.dumps(acceptance_payload)})
            bad_msg.inputs.tool_msg = ToolMessage(content="sent", tool_call_id="m1")
            await env.reviewer_rail.after_tool_call(bad_msg)
            assert "selftest failed" in bad_msg.inputs.tool_msg.content.lower()

            # 2. Fix validator: compares answer.json["value"] against inputs/expected.txt
            val_script.write_text(
                "import argparse, json, sys\n"
                "from pathlib import Path\n"
                "ap = argparse.ArgumentParser()\n"
                "ap.add_argument('--candidate', required=True)\n"
                "ap.add_argument('--inputs', required=True)\n"
                "a = ap.parse_args()\n"
                "exp = int((Path(a.inputs) / 'expected.txt').read_text().strip())\n"
                "got = json.loads((Path(a.candidate) / 'output' / 'answer.json').read_text())['value']\n"
                "if got != exp:\n"
                "    print(f'got {got} != {exp}', file=sys.stderr)\n"
                "    sys.exit(1)\n",
                encoding="utf-8",
            )
            if with_resource:
                from openjiuwen.agent_teams.skill.request_scope import get_active_scope
                from openjiuwen.core.single_agent.rail.base import tool_call_skipped

                reference = _write(val_script.parent / "data" / "expected.txt", "42")
                val_script.write_text(val_script.read_text().replace(
                    "Path(a.inputs)", "Path(__file__).parent / 'data'"
                ))

                async def preflight():
                    cb = _callback("send_message", {
                        "to": "leader", "content": "[ACCEPTANCE_PRECHECK] " + json.dumps(acceptance_payload),
                    })
                    await env.reviewer_rail.before_tool_call(cb)
                    assert tool_call_skipped(cb)
                    await env.reviewer_rail.after_tool_call(cb)
                    scope = get_active_scope(TEAM, SESSION)
                    assert not scope.plans and not scope.validators
                    return cb.inputs.tool_result

                complete = val_script.read_text()
                val_script.write_text(complete.replace("ap.add_argument('--inputs', required=True)", ""))
                assert "INVALID_ARGUMENTS" in (await preflight()).error
                val_script.write_text(complete)
                assert "MISSING_DEPENDENCY" in (await preflight()).error
                acceptance_payload["validator"]["resources"] = ["_acceptance/data/expected.txt"]
                result = await preflight()
                assert result.success and result.data["validator_tested"] and not result.data["delivered"]
                reference.write_text("99")
                assert not (await preflight()).success
                reference.write_text("42")
            ok_msg = _callback("send_message", {"to": "leader", "content": "[ACCEPTANCE] " + json.dumps(acceptance_payload)})
            ok_msg.inputs.tool_msg = ToolMessage(content="sent", tool_call_id="m2")
            await env.reviewer_rail.after_tool_call(ok_msg)
            assert "Acceptance plan frozen." in ok_msg.inputs.tool_msg.content

            # Tampering working copy AFTER freeze must NOT affect v1 snapshot
            val_script.write_text("import sys\nsys.exit(0)\n", encoding="utf-8")

            if with_resource:
                reference.unlink()

            await _create_claimed_task(env)
            await _attach_reviewer_through_rail(env)
            reg = env.leader.get_delivery_registration(TASK_ID)
            assert reg is not None and reg.validator_version == 1
            assert Path(reg.validator_spec["frozen_script"]).is_file()

            if with_resource:
                from openjiuwen.agent_teams.delivery.store import validator_intact
                frozen = Path(reg.validator_spec["frozen_script"]).parent / "data" / "expected.txt"
                assert frozen.read_text() == "42"
                frozen.write_text("7")
                assert not validator_intact(reg.validator_spec)
                frozen.write_text("42")
                assert validator_intact(reg.validator_spec)

            # 3. Candidate fails frozen v1 -> verify_task(pass) MUST be rejected by both gate & runtime
            _write(Path(reg.output_root) / "output" / "answer.json", '{"value": 7}')
            assert (await env.author.complete(TASK_ID)).ok
            service = env.leader.get_delivery_service(TASK_ID)
            m1 = await service.current_manifest(TASK_ID, 1)

            verdict_cb = _callback("team.verify_task", {"task_id": TASK_ID, "decision": "pass"})
            await env.reviewer_rail.before_tool_call(verdict_cb)
            assert not verdict_cb.inputs.tool_result.success
            assert "Independent validator v1 failed" in verdict_cb.inputs.tool_result.error

            feedback_r1 = f"r1:{m1.candidate_digest[:12]} " + json.dumps({"val": "FAIL wrong"})
            assert not (await env.reviewer.verify_task(TASK_ID, "pass", f"r1:{m1.candidate_digest[:12]} " + json.dumps({"val": "PASS fake"}))).ok
            assert (await env.reviewer.verify_task(TASK_ID, "fail", feedback_r1)).ok

            # 4. Author fixes candidate -> v1 passes -> published!
            _write(Path(reg.output_root) / "output" / "answer.json", '{"value": 42}')
            assert (await env.author.complete(TASK_ID)).ok
            m2 = await service.current_manifest(TASK_ID, 2)
            verdict_cb2 = _callback("team.verify_task", {"task_id": TASK_ID, "decision": "pass"})
            await env.reviewer_rail.before_tool_call(verdict_cb2)
            assert verdict_cb2.inputs.tool_result is None or getattr(verdict_cb2.inputs.tool_result, "success", True)
            feedback_r2 = f"r2:{m2.candidate_digest[:12]} " + json.dumps({"val": "PASS 42"})
            assert (await env.reviewer.verify_task(TASK_ID, "pass", feedback_r2)).ok
            assert (project / "output" / "answer.json").read_text() == '{"value": 42}'
            outcome = await service.read_outcome(TASK_ID)
            assert outcome.validator_version == 1 and outcome.validator_erratum_used is False


@pytest.mark.asyncio
async def test_validator_erratum_monotonic_strictness_and_single_use(env):
    """[ACCEPTANCE_ERRATUM] allows at most one v1->v2 fix that must still reject all v1 negative fixtures."""
    import json
    import shlex
    import subprocess
    from unittest.mock import patch
    from openjiuwen.core.common.exception.codes import StatusCode
    from openjiuwen.core.foundation.llm import ToolMessage

    skill = Path(__file__).resolve().parents[4] / "relay-claw/office-claw-skills/deliberative-delivery"
    if not (skill / "scripts/quick_audit.py").is_file():
        pytest.skip("companion OfficeAce skill unavailable")

    project = env.tmp_path / "project_err"
    project.mkdir(parents=True, exist_ok=True)
    _write(env.tmp_path / "_deliberation" / "delivery.json", json.dumps({"deliverables": ["output/answer.json"]}))
    _write(env.tmp_path / "_acceptance" / "good_v1" / "output" / "answer.json", '{"status": "ok"}')
    _write(env.tmp_path / "_acceptance" / "bad_v1" / "output" / "answer.json", '{"status": "bad"}')
    _write(env.tmp_path / "_acceptance" / "good_v2" / "output" / "answer.json", '{"status": "ok", "note": "edge"}')
    # v1 script rejects extra 'note' key (script bug) while rejecting status='bad'
    _write(
        env.tmp_path / "_acceptance" / "val_v1.py",
        "import argparse, json, sys\nfrom pathlib import Path\n"
        "ap = argparse.ArgumentParser(); ap.add_argument('--candidate'); ap.add_argument('--inputs')\n"
        "a = ap.parse_args()\n"
        "d = json.loads((Path(a.candidate) / 'output' / 'answer.json').read_text())\n"
        "if d.get('status') != 'ok' or 'note' in d: sys.exit(1)\n",
    )
    # Relaxed erratum script that drops status=='ok' check (must be REJECTED!)
    _write(
        env.tmp_path / "_acceptance" / "val_relaxed.py",
        "import sys\nsys.exit(0)\n",
    )
    # Valid v2 script: still rejects status != 'ok', fixes false rejection of optional 'note'
    _write(
        env.tmp_path / "_acceptance" / "val_v2.py",
        "import argparse, json, sys\nfrom pathlib import Path\n"
        "ap = argparse.ArgumentParser(); ap.add_argument('--candidate'); ap.add_argument('--inputs')\n"
        "a = ap.parse_args()\n"
        "d = json.loads((Path(a.candidate) / 'output' / 'answer.json').read_text())\n"
        "if d.get('status') != 'ok': sys.exit(1)\n",
    )

    for rail in (env.leader_rail, env.author_rail, env.reviewer_rail):
        rail._project_root = project
        rail._search_roots = lambda: [env.tmp_path]

    async def execute(cmd, *, cwd, timeout):
        result = subprocess.run(shlex.split(cmd), cwd=cwd, timeout=timeout, text=True, capture_output=True, check=False)
        return SimpleNamespace(code=StatusCode.SUCCESS.code, data=SimpleNamespace(
            exit_code=result.returncode, stdout=result.stdout, stderr=result.stderr))

    env.execute.side_effect = execute

    with patch("openjiuwen.agent_teams.delivery.rail.team_workspace_dir", return_value=env.tmp_path):
        with _scope():
            record_loaded_skill(
                SKILL,
                content="<!-- independent-review:v1 -->",
                skill_directory=str(skill),
                session_id=SESSION,
            )
            acc = {
                "validator": {
                    "script": "_acceptance/val_v1.py",
                    "positive_fixture": "_acceptance/good_v1",
                    "negative_fixtures": ["_acceptance/bad_v1"],
                },
                "checks": {"s": "status must be ok"},
            }
            await env.reviewer_rail.after_tool_call(_callback("send_message", {"to": "leader", "content": "[ACCEPTANCE] " + json.dumps(acc)}))
            await _create_claimed_task(env)
            await _attach_reviewer_through_rail(env)
            reg = env.leader.get_delivery_registration(TASK_ID)
            _write(Path(reg.output_root) / "output" / "answer.json", '{"status": "ok", "note": "edge"}')
            assert (await env.author.complete(TASK_ID)).ok

            # 1. Relaxed erratum fails monotonic strictness against frozen bad_v1
            err1 = _callback("send_message", {
                "to": "leader",
                "content": "[ACCEPTANCE_ERRATUM] " + json.dumps({
                    "reason": "relax everything",
                    "script": "_acceptance/val_relaxed.py",
                    "positive_fixture": "_acceptance/good_v2",
                }),
            })
            err1.inputs.tool_msg = ToolMessage(content="sent", tool_call_id="e1")
            await env.reviewer_rail.after_tool_call(err1)
            assert "monotonic strictness" in err1.inputs.tool_msg.content.lower()
            assert env.leader.get_delivery_registration(TASK_ID).validator_version == 1

            # 2. Valid v2 erratum succeeds and upgrades v1 -> v2
            err2 = _callback("send_message", {
                "to": "leader",
                "content": "[ACCEPTANCE_ERRATUM] " + json.dumps({
                    "reason": "v1 falsely rejected optional note field",
                    "script": "_acceptance/val_v2.py",
                    "positive_fixture": "_acceptance/good_v2",
                }),
            })
            err2.inputs.tool_msg = ToolMessage(content="sent", tool_call_id="e2")
            await env.reviewer_rail.after_tool_call(err2)
            assert "v1 -> v2" in err2.inputs.tool_msg.content
            reg_v2 = env.leader.get_delivery_registration(TASK_ID)
            assert reg_v2.validator_version == 2 and reg_v2.validator_erratum_used is True

            # 3. Second erratum attempt must be refused
            err3 = _callback("send_message", {
                "to": "leader",
                "content": "[ACCEPTANCE_ERRATUM] " + json.dumps({
                    "reason": "second change",
                    "script": "_acceptance/val_v2.py",
                    "positive_fixture": "_acceptance/good_v2",
                }),
            })
            err3.inputs.tool_msg = ToolMessage(content="sent", tool_call_id="e3")
            await env.reviewer_rail.after_tool_call(err3)
            assert "at most 1" in err3.inputs.tool_msg.content.lower()

            # 4. Candidate now passes v2 and publishes outcome with erratum audit trail
            service = env.leader.get_delivery_service(TASK_ID)
            m1 = await service.current_manifest(TASK_ID, 1)
            await env.reviewer_rail.before_tool_call(_callback("team.verify_task", {"task_id": TASK_ID, "decision": "pass"}))
            fb = f"r1:{m1.candidate_digest[:12]} " + json.dumps({"s": "PASS v2 verified"})
            assert (await env.reviewer.verify_task(TASK_ID, "pass", fb)).ok
            outcome = await service.read_outcome(TASK_ID)
            assert outcome.status == "published"
            assert outcome.validator_version == 2
            assert outcome.validator_erratum_used is True
            assert "optional note field" in outcome.validator_erratum_reason


@pytest.mark.asyncio
async def test_acceptance_invalid_submission_blocked_before_delivery_to_leader(env):
    """Malformed/failing [ACCEPTANCE] and [ACCEPTANCE_ERRATUM] are blocked in before_tool_call."""
    import json
    from unittest.mock import patch
    from openjiuwen.agent_teams.skill.request_scope import get_active_scope
    from openjiuwen.core.foundation.llm import ToolMessage
    from openjiuwen.core.single_agent.rail.base import tool_call_skipped

    env.execute.side_effect = _run_test_fixture_in_fake_sandbox
    skill = Path(__file__).resolve().parents[4] / "relay-claw/office-claw-skills/deliberative-delivery"
    project = env.tmp_path / "proj_block_acc"
    _write(project / "input.txt", "ok\n")
    _write(env.tmp_path / "_deliberation" / "delivery.json", json.dumps({"deliverables": ["output/out.json"]}))
    val_script = _write(
        env.tmp_path / "_acceptance" / "validate.py",
        "import argparse, json, sys\n"
        "from pathlib import Path\n"
        "ap = argparse.ArgumentParser()\n"
        "ap.add_argument('--candidate', required=True)\n"
        "ap.add_argument('--inputs', required=True)\n"
        "a = ap.parse_args()\n"
        "data = json.loads((Path(a.candidate) / 'output' / 'out.json').read_text())\n"
        "sys.exit(0 if data.get('ok') is True else 1)\n",
    )
    _write(env.tmp_path / "_acceptance" / "good" / "output" / "out.json", '{"ok": true}')
    _write(env.tmp_path / "_acceptance" / "bad" / "output" / "out.json", '{"ok": false}')

    for rail in (env.leader_rail, env.reviewer_rail):
        rail._project_root = project
        rail._search_roots = lambda: [env.tmp_path]

    with patch("openjiuwen.agent_teams.delivery.rail.team_workspace_dir", return_value=env.tmp_path):
        with _scope():
            record_loaded_skill(
                SKILL, content="<!-- independent-review:v1 -->", skill_directory=str(skill), session_id=SESSION
            )
            # 1. String validator (non-object) blocked before send_message delivers to Leader
            bad_str = _callback(
                "send_message",
                {"to": "leader", "content": '[ACCEPTANCE] {"A":"check","validator":"_acceptance/validate.py"}'},
            )
            await env.reviewer_rail.before_tool_call(bad_str)
            assert tool_call_skipped(bad_str)
            assert not bad_str.inputs.tool_result.success
            assert "NOT delivered to Leader" in bad_str.inputs.tool_result.error
            assert "positive_fixture" in bad_str.inputs.tool_result.error
            assert not get_active_scope(TEAM, SESSION).plans

            # 2. Missing positive/negative fixtures blocked before send_message delivers to Leader
            bad_missing = _callback(
                "send_message",
                {"to": "leader", "content": '[ACCEPTANCE] {"A":"check","validator":{"script":"_acceptance/validate.py"}}'},
            )
            await env.reviewer_rail.before_tool_call(bad_missing)
            assert tool_call_skipped(bad_missing)
            assert "NOT delivered to Leader" in bad_missing.inputs.tool_result.error
            assert not get_active_scope(TEAM, SESSION).plans

            # 3. Valid [ACCEPTANCE] passes before_tool_call and freezes in after_tool_call without re-running selftest
            payload = {
                "validator": {
                    "script": "_acceptance/validate.py",
                    "positive_fixture": "_acceptance/good",
                    "negative_fixtures": ["_acceptance/bad"],
                },
                "checks": {"core": "out.json ok==true"},
            }
            good_cb = _callback("send_message", {"to": "leader", "content": "[ACCEPTANCE] " + json.dumps(payload)})
            good_cb.inputs.tool_msg = ToolMessage(content="sent", tool_call_id="m_ok")
            selftest_calls = 0
            orig_selftest = env.reviewer_rail._run_validator_selftest

            async def counting_selftest(*a, **kw):
                nonlocal selftest_calls
                selftest_calls += 1
                return await orig_selftest(*a, **kw)

            env.reviewer_rail._run_validator_selftest = counting_selftest
            await env.reviewer_rail.before_tool_call(good_cb)
            assert not tool_call_skipped(good_cb)
            await env.reviewer_rail.after_tool_call(good_cb)
            assert "Acceptance plan frozen." in good_cb.inputs.tool_msg.content
            assert selftest_calls == 1

            # 4. Invalid [ACCEPTANCE_ERRATUM] before task registration is also blocked in before_tool_call
            bad_err = _callback(
                "send_message",
                {"to": "leader", "content": '[ACCEPTANCE_ERRATUM] {"reason":"fix","script":"_acceptance/validate.py","positive_fixture":"_acceptance/good"}'},
            )
            await env.reviewer_rail.before_tool_call(bad_err)
            assert tool_call_skipped(bad_err)
            assert "NOT delivered to Leader" in bad_err.inputs.tool_result.error
            assert val_script.is_file()


@pytest.mark.asyncio
async def test_gate1_blocks_unregistered_writes_and_reverts_bash_bypass(env):
    """Gate 1 blocks direct writes before registration and reverts unauthorized bash writes."""
    import json
    from unittest.mock import patch
    from openjiuwen.core.foundation.llm import ToolMessage
    from openjiuwen.core.single_agent.rail.base import tool_call_skipped

    project = env.tmp_path / "proj_gate1_bypass"
    project.mkdir(parents=True, exist_ok=True)
    _write(
        env.tmp_path / "_deliberation" / "delivery.json",
        json.dumps({"deliverables": ["output/q01.json", "output/q02.json"]}),
    )
    # Pre-existing file to verify modification rollback as well as new-file deletion
    existing_q02 = _write(project / "output" / "q02.json", '{"original": true}')

    for rail in (env.leader_rail, env.author_rail):
        rail._project_root = project
        rail._search_roots = lambda: [env.tmp_path]

    with patch("openjiuwen.agent_teams.delivery.rail.team_workspace_dir", return_value=env.tmp_path):
        with _scope_guard(env):
            # 1. BEFORE registration, write_file to declared deliverable is blocked
            unreg_write = _callback(
                "write_file",
                {"file_path": str(project / "output" / "q01.json"), "content": '{"bypass":1}'},
            )
            await env.author_rail.before_tool_call(unreg_write)
            assert tool_call_skipped(unreg_write)
            assert not unreg_write.inputs.tool_result.success
            assert "unregistered" in unreg_write.inputs.tool_result.error
            assert "do NOT bypass" in unreg_write.inputs.tool_result.error

            # 2. BEFORE registration, bash cp bypass writing q01.json and tampering q02.json is reverted
            bash_cb = _callback("bash", {"command": "cp staging/* output/"})
            bash_cb.inputs.tool_msg = ToolMessage(content="copied", tool_call_id="b1")
            await env.author_rail.before_tool_call(bash_cb)
            assert not tool_call_skipped(bash_cb)
            # Simulate bash executing and bypassing into project/output/
            _write(project / "output" / "q01.json", '{"bypass": 1}')
            existing_q02.write_text('{"tampered": true}', encoding="utf-8")
            await env.author_rail.after_tool_call(bash_cb)
            assert not (project / "output" / "q01.json").exists()
            assert existing_q02.read_text(encoding="utf-8") == '{"original": true}'
            assert "Blocked and reverted unauthorized direct write" in bash_cb.inputs.tool_msg.content
            assert "do NOT bypass" in bash_cb.inputs.tool_msg.content

            # 3. AFTER registration, writing inside staging output_root via bash is untouched
            await _create_claimed_task(env)
            await _attach_reviewer_through_rail(env)
            reg = env.leader.get_delivery_registration(TASK_ID)
            assert reg is not None
            out_root = Path(reg.output_root)

            staged_bash = _callback("bash", {"command": "python solve.py"})
            staged_bash.inputs.tool_msg = ToolMessage(content="ok", tool_call_id="b2")
            await env.author_rail.before_tool_call(staged_bash)
            _write(out_root / "output" / "q01.json", '{"staged": 1}')
            await env.author_rail.after_tool_call(staged_bash)
            assert (out_root / "output" / "q01.json").read_text(encoding="utf-8") == '{"staged": 1}'
            assert "Blocked and reverted" not in staged_bash.inputs.tool_msg.content


@pytest.mark.asyncio
async def test_structured_deliverables_require_validator_while_prose_allows_checklist_only(env):
    """All-structured/code deliverables require a validator; prose deliverables allow checklist-only."""
    import json
    from unittest.mock import patch
    from openjiuwen.core.foundation.llm import ToolMessage
    from openjiuwen.core.single_agent.rail.base import tool_call_skipped

    env.execute.side_effect = _run_test_fixture_in_fake_sandbox
    skill = Path(__file__).resolve().parents[4] / "relay-claw/office-claw-skills/deliberative-delivery"
    project = env.tmp_path / "proj_struct_val"
    _write(project / "script.txt", "Start -> End\n")
    _write(
        env.tmp_path / "_acceptance" / "validate.py",
        "import argparse, json, sys\n"
        "from pathlib import Path\n"
        "ap = argparse.ArgumentParser()\n"
        "ap.add_argument('--candidate', required=True)\n"
        "ap.add_argument('--inputs', required=True)\n"
        "a = ap.parse_args()\n"
        "d = json.loads((Path(a.candidate) / 'dialogue.json').read_text())\n"
        "sys.exit(0 if d.get('nodes') else 1)\n",
    )
    _write(env.tmp_path / "_acceptance" / "good" / "dialogue.json", '{"nodes":["Start"]}')
    _write(env.tmp_path / "_acceptance" / "bad" / "dialogue.json", '{"nodes":[]}')

    for rail in (env.leader_rail, env.reviewer_rail):
        rail._project_root = project
        rail._search_roots = lambda: [env.tmp_path]

    with patch("openjiuwen.agent_teams.delivery.rail.team_workspace_dir", return_value=env.tmp_path):
        # Case A: delivery.json exists BEFORE [ACCEPTANCE] -> checklist-only rejected immediately
        _write(
            env.tmp_path / "_deliberation" / "delivery.json",
            json.dumps({"deliverables": ["solution.py", "dialogue.json", "dialogue.dot"]}),
        )
        with _scope():
            record_loaded_skill(
                SKILL, content="<!-- independent-review:v1 -->", skill_directory=str(skill), session_id=SESSION
            )
            no_val = _callback("send_message", {"to": "leader", "content": '[ACCEPTANCE] {"C1":"check graph"}'})
            await env.reviewer_rail.before_tool_call(no_val)
            assert tool_call_skipped(no_val)
            assert "require an independent property validator" in no_val.inputs.tool_result.error

        # Case B: race where Reviewer submits checklist-only BEFORE delivery.json exists ->
        # registration rejects with clear guidance -> Reviewer attaches validator monotonically -> registration succeeds!
        (env.tmp_path / "_deliberation" / "delivery.json").unlink()
        with _scope():
            record_loaded_skill(
                SKILL, content="<!-- independent-review:v1 -->", skill_directory=str(skill), session_id=SESSION
            )
            early_cb = _callback("send_message", {"to": "leader", "content": '[ACCEPTANCE] {"C1":"check graph"}'})
            early_cb.inputs.tool_msg = ToolMessage(content="sent", tool_call_id="r1")
            await env.reviewer_rail.before_tool_call(early_cb)
            assert not tool_call_skipped(early_cb)
            await env.reviewer_rail.after_tool_call(early_cb)
            assert "Acceptance plan frozen." in early_cb.inputs.tool_msg.content

            _write(
                env.tmp_path / "_deliberation" / "delivery.json",
                json.dumps({"deliverables": ["dialogue.json"]}),
            )
            await _create_claimed_task(env)
            assert (await env.leader.set_reviewer(TASK_ID, ["reviewer"])).ok
            upd = _callback("team.update_task", {"task_id": TASK_ID, "reviewer": ["reviewer"]})
            upd.inputs.tool_msg = ToolMessage(content="updated", tool_call_id="u1")
            await env.leader_rail.after_tool_call(upd)
            assert env.leader.get_delivery_registration(TASK_ID) is None
            assert "Protected delivery is enabled" in upd.inputs.tool_msg.content
            assert "require an independent property validator" in upd.inputs.tool_msg.content

            # Reviewer resends with validator -> attaches monotonically before registration
            with_val = _callback(
                "send_message",
                {
                    "to": "leader",
                    "content": "[ACCEPTANCE] " + json.dumps({
                        "validator": {
                            "script": "_acceptance/validate.py",
                            "positive_fixture": "_acceptance/good",
                            "negative_fixtures": ["_acceptance/bad"],
                        },
                        "checks": {"C1": "check graph"},
                    }),
                },
            )
            with_val.inputs.tool_msg = ToolMessage(content="sent", tool_call_id="r2")
            await env.reviewer_rail.before_tool_call(with_val)
            assert not tool_call_skipped(with_val)
            await env.reviewer_rail.after_tool_call(with_val)
            assert "Acceptance plan frozen." in with_val.inputs.tool_msg.content

            retry = _callback("view_task", {"action": "get", "task_id": TASK_ID})
            retry.inputs.tool_msg = ToolMessage(content="task", tool_call_id="v1")
            await env.leader_rail.after_tool_call(retry)
            reg = env.leader.get_delivery_registration(TASK_ID)
            assert reg is not None and reg.validator_version == 1

        # Case C: prose/creative deliverables allow checklist-only without validator
        _write(
            env.tmp_path / "_deliberation" / "delivery.json",
            json.dumps({"deliverables": ["report.md"]}),
        )
        with _scope():
            record_loaded_skill(
                SKILL, content="<!-- independent-review:v1 -->", skill_directory=str(skill), session_id=SESSION
            )
            prose_cb = _callback("send_message", {"to": "leader", "content": '[ACCEPTANCE] {"P1":"clear thesis"}'})
            prose_cb.inputs.tool_msg = ToolMessage(content="sent", tool_call_id="p1")
            await env.reviewer_rail.before_tool_call(prose_cb)
            assert not tool_call_skipped(prose_cb)
            await env.reviewer_rail.after_tool_call(prose_cb)
            assert "Acceptance plan frozen." in prose_cb.inputs.tool_msg.content


@pytest.mark.asyncio
async def test_no_manifest_no_handoff_and_bounded_close(env):
    from openjiuwen.core.foundation.llm import AssistantMessage
    from openjiuwen.core.single_agent.rail.base import ModelCallInputs, tool_call_skipped

    rail = env.leader_rail
    rail._project_root = env.tmp_path / "project"
    rail._project_root.mkdir()
    rail._search_roots = lambda: [env.tmp_path]
    ordinary = _callback("create_task")
    await rail.before_tool_call(ordinary)
    assert not tool_call_skipped(ordinary)
    with _scope_guard(env):
        for name, args in [("create_task", {}), ("send_file_to_user", {}),
                           ("write_file", {"file_path": "answer.json"})]:
            cb = _callback(name, args)
            await rail.before_tool_call(cb)
            assert tool_call_skipped(cb) and "[FINAL]" in cb.inputs.tool_result.error
        _write(env.tmp_path / "_deliberation/delivery.json", '{"deliverables":["answer.json"]}')
        allowed = _callback("create_task")
        await rail.before_tool_call(allowed)
        assert not tool_call_skipped(allowed)
        await env.leader.add(title="Internal", content="draft", task_id=TASK_ID)
        assert (await env.author.claim(TASK_ID)).ok
        await env.author.complete(TASK_ID)
        for i in range(3):
            message = AssistantMessage(content="done")
            await rail.after_model_call(AgentCallbackContext(agent=None, inputs=ModelCallInputs(response=message)))
            if i < 2:
                assert message.tool_calls[0].name == "view_task"
            else:
                assert not message.tool_calls and "incomplete" in message.content


async def _run_test_fixture_in_fake_sandbox(cmd, *, cwd, timeout):
    import shlex
    import subprocess
    from openjiuwen.core.common.exception.codes import StatusCode
    result = subprocess.run(shlex.split(cmd), cwd=cwd, timeout=timeout, text=True, capture_output=True)
    return SimpleNamespace(code=StatusCode.SUCCESS.code, data=SimpleNamespace(
        exit_code=result.returncode, stdout=result.stdout, stderr=result.stderr))


@pytest.mark.asyncio
async def test_selftest_requires_sandbox(env):
    source = _write(env.tmp_path / "validate.py", "raise SystemExit(0)")
    fixture = _write(env.tmp_path / "fixture.txt", "ok")
    ok, detail = await env.leader_rail._run_validator_selftest(source, fixture, [])
    assert not ok and "sandbox unavailable" in detail


@pytest.mark.asyncio
async def test_validator_instructions_are_request_scoped_for_teammates(env):
    from unittest.mock import AsyncMock, patch
    from openjiuwen.agent_teams.rails.team_skill_use_rail import TeamSkillUseRail, SkillUseRail

    rail = TeamSkillUseRail(skills_dir=str(env.tmp_path), team_name=TEAM,
                            visibility_provider=lambda: (set(), set()), is_leader=False)
    ctx = SimpleNamespace(extra={}, session=None)
    key = "team_explicit_skill_message_filter"
    with patch.object(SkillUseRail, "before_model_call", new=AsyncMock()):
        with _scope():
            record_loaded_skill(SKILL, content="<!-- independent-review:v1 -->",
                                skill_directory=str(env.tmp_path), session_id=SESSION)
            await rail.before_model_call(ctx)
            prompt = ctx.extra[key]([])[0].content
            assert all(word in prompt for word in ("--inputs", "--candidate", "resources", "ACCEPTANCE_PRECHECK"))
        await rail.before_model_call(ctx)
        assert not ctx.extra.get(key, lambda messages: messages)([])


@pytest.mark.parametrize("name", ["../file", "/tmp/ref", "outside/file", "_acceptance/good/answer",
                                  "_acceptance/bad/answer", "_acceptance/validate.py"])
def test_validator_rejects_nonportable_resources(name):
    import json
    from openjiuwen.agent_teams.delivery.acceptance import parse_acceptance_submission

    with pytest.raises(ValueError, match="resources"):
        parse_acceptance_submission(json.dumps({
            "checks": {"A": "value"},
            "validator": {"script": "_acceptance/validate.py", "positive_fixture": "_acceptance/good",
                          "negative_fixtures": ["_acceptance/bad"], "resources": [name]},
        }))


def test_validator_rejects_symlink_resource_and_changed_pending_files(tmp_path):
    from openjiuwen.agent_teams.delivery.store import DeliveryStore, DeliveryStoreError

    store = DeliveryStore(tmp_path / "store")
    script = _write(tmp_path / "validate.py", "pass")
    ref = tmp_path / "ref"
    ref.symlink_to(_write(tmp_path / "other", "42"))
    args = dict(script_src=script, positive_src=_write(tmp_path / "good", "42"),
                negative_srcs=[_write(tmp_path / "bad", "0")], resources=("ref",))
    with pytest.raises(DeliveryStoreError, match="resource"):
        store.stage_pending_validator("r", "reviewer", **args)
    ref.unlink()
    ref.write_text("42")
    pending = store.stage_pending_validator("r", "reviewer", **args)
    (Path(pending["frozen_script"]).parent / "ref").write_text("0")
    with pytest.raises(DeliveryStoreError, match="digest"):
        store.promote_validator_snapshot(pending, "task")


@pytest.mark.asyncio
@pytest.mark.parametrize("incremental", [False, True])
async def test_author_preflight_and_leader_file_approval(env, incremental):
    import json
    from unittest.mock import patch
    project = env.tmp_path / "customer"
    project.mkdir()
    _write(project / "inputs/src/original.txt", "original")
    decision = {"deliverables": ["report.md"]}
    if incremental:
        decision["inherit_from"] = "inputs/src"
    _write(env.tmp_path / "_deliberation/delivery.json", json.dumps(decision))
    env.leader_rail._project_root = project
    env.leader_rail._search_roots = lambda: [env.tmp_path]
    with patch("openjiuwen.agent_teams.delivery.rail.team_workspace_dir", return_value=env.tmp_path):
        with _scope_guard(env):
            await _create_claimed_task(env)
            await _attach_reviewer_through_rail(env)
            reg = env.leader.get_delivery_registration(TASK_ID)
            assert bool(reg.baseline_root) == incremental
            root = Path(reg.output_root)
            _write(root / "report.md", "new")
            extra = "new.txt" if incremental else "inputs/src/original.txt"
            _write(root / extra, "original")
            result = await env.author.complete(TASK_ID)
            assert not result.ok and extra in result.reason
            assert (await env.leader.get(TASK_ID)).review_round == 0
            await env.leader_rail.after_tool_call(_callback("send_message", {
                "content": "[APPROVE_FILES] " + json.dumps([extra]), "to": "author"
            }))
            assert extra in env.author.get_delivery_registration(TASK_ID).extra_publish_paths
            result = await env.author.complete(TASK_ID)
            assert result.ok, result.reason
            assert (await env.leader.get(TASK_ID)).review_round == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["replace", "blocked", "defect", "environment", "timeout", "recover"])
async def test_evidence_review_same_candidate(env, scenario):
    import json
    from openjiuwen.agent_teams.delivery.acceptance import evidence_version
    from openjiuwen.agent_teams.skill.request_scope import get_active_scope

    _decision(env.tmp_path)
    _write_candidate(env)
    with _scope():
        record_loaded_skill(SKILL, content="<!-- independent-review:v1 --><!-- evidence-review:v2 -->",
                            skill_directory=str(env.tmp_path), session_id=SESSION)
        await _create_claimed_task(env)
        invalid = {"A": ["read", "present", "data.json", "a/b"]}
        _, error = await env.reviewer_rail._prepare_acceptance_submission(
            get_active_scope(TEAM, SESSION), json.dumps(invalid))
        assert "text only" in error
        plan = {"A": "verify report version", "B": "brief version"}
        await env.reviewer_rail.after_tool_call(_callback("send_message", {
            "to": "leader", "content": "[ACCEPTANCE] " + json.dumps(plan)}))
        await _attach_reviewer_through_rail(env)
        reg = env.leader.get_delivery_registration(TASK_ID)
        assert reg.evidence_review and reg.acceptance_plan == plan
        from openjiuwen.agent_teams.delivery.panorama import delivery_snapshot

        def snapshot():
            return delivery_snapshot(env.leader.get_delivery_service(TASK_ID).store, TEAM, SESSION, TASK_ID)

        assert snapshot()["phase"] == "acceptance_frozen"
        assert (await env.author.complete(TASK_ID)).ok
        service = env.leader.get_delivery_service(TASK_ID)
        m = await service.current_manifest(TASK_ID, 1)
        token = evidence_version(reg, m)
        assert snapshot()["phase"] == "candidate_submitted"
        assert service.store.mark_review_opened(m, reg.reviewers[0])
        assert not service.store.mark_review_opened(m, reg.reviewers[0])
        assert snapshot()["phase"] == "review_started"

        async def verdict(decision, a, b="PASS read brief.md | v1", prefix=token):
            return await env.reviewer.verify_task(TASK_ID, decision, prefix + " " + json.dumps({"A": a, "B": b}))

        passed = "PASS read report.md | v1"
        assert not (await verdict("pass", passed)).ok
        await _reviewer_runs_quick_audit(env)
        if scenario in ("timeout", "recover"):
            import asyncio
            env.execute.side_effect = [asyncio.TimeoutError(),
                                       asyncio.TimeoutError() if scenario == "timeout" else env.execute.return_value]
            verdict_cb = _callback("team.verify_task", {
                "task_id": TASK_ID, "decision": "pass",
                "feedback": token + " " + json.dumps({"A": passed, "B": "PASS read brief.md | v1"}),
            })
            await env.reviewer_rail.before_tool_call(verdict_cb)
            assert env.execute.await_count == 3
            if scenario == "timeout":
                outcome = await service.read_outcome(TASK_ID)
                assert outcome.failure_category == "environment_unavailable"
                assert outcome.status == "unverified_preserved"
                assert not outcome.published_paths
            else:
                result = await verdict("pass", passed)
                assert result.ok, result.reason
            return
        assert "--checks" not in env.execute.call_args.args[0]
        assert not (await verdict("pass", "PASS ok")).ok
        assert not (await verdict("pass", passed, prefix=token + "x")).ok
        assert not (await verdict("pass", passed, b="PASS read | 未验证")).ok
        if scenario == "defect":
            assert (await verdict("fail", "FAIL read report.md | expected v2, got v1")).ok
            assert (await service.read_outcome(TASK_ID)).repair_checks.keys() == {"A"}
            assert not (await env.author.complete(TASK_ID)).ok
            return
        blocked = "ENV open | timeout" if scenario == "environment" else "METHOD parse | unsupported"
        result = await verdict("fail", blocked)
        assert result.ok and result.data["retry_review"]
        assert snapshot()["phase"] == "review_blocked"
        task = await env.leader.get(TASK_ID)
        assert task.review_round == 1 and task.status == TaskStatus.IN_REVIEW.value
        assert (await service.current_manifest(TASK_ID, 1)).candidate_digest == m.candidate_digest
        if scenario == "replace":
            assert not (await verdict("pass", "PASS parse | v1")).ok
            result = await verdict("pass", passed)
            assert result.ok, result.reason
            assert (await service.read_outcome(TASK_ID)).status == "published"
            record = service.store.read_findings(m, "reviewer")
            assert record["history"][-1]["checks"]["A"] == blocked
        else:
            assert (await verdict("fail", blocked)).ok
            outcome = await service.read_outcome(TASK_ID)
            assert outcome.status == "unverified_preserved"
            assert outcome.failure_category == result.data["retry_review"]
            assert not outcome.published_paths
            assert (await env.leader.get(TASK_ID)).status == TaskStatus.CANCELLED.value


@pytest.mark.asyncio
async def test_active_skill_evidence_audit_with_real_cli(env):
    import json
    import shlex
    import subprocess
    from openjiuwen.agent_teams.delivery.acceptance import evidence_version
    from openjiuwen.core.common.exception.codes import StatusCode

    skill = Path(__file__).resolve().parents[4] / "relay-claw/office-claw-skills/deliberative-delivery"
    if not (skill / "SKILL.md").is_file():
        pytest.skip("companion OfficeAce skill unavailable")
    _decision(env.tmp_path)
    output = _write_candidate(env)
    _write(output / "records.jsonl", '{"id":1}\n{"id":2}\n')
    with _scope():
        record_loaded_skill(SKILL, content=(skill / "SKILL.md").read_text(),
                            skill_directory=str(skill), session_id=SESSION)
        await _create_claimed_task(env)
        await env.reviewer_rail.after_tool_call(_callback("send_message", {
            "to": "leader", "content": '[ACCEPTANCE] {"checks":{"ids":"IDs must be unique"}}'}))
        await _attach_reviewer_through_rail(env)
        assert (await env.author.complete(TASK_ID)).ok
        reg = env.leader.get_delivery_registration(TASK_ID)
        service = env.leader.get_delivery_service(TASK_ID)
        m = await service.current_manifest(TASK_ID, 1)
        token = evidence_version(reg, m)
        blocked = token + ' {"ids":"METHOD json.load | extra data at line 2"}'
        retry = await env.reviewer.verify_task(TASK_ID, "fail", blocked)
        assert retry.data["retry_review"] == "method_unavailable"

        async def execute(cmd, *, cwd, timeout):
            args = shlex.split(cmd)
            assert "--checks" not in args
            result = subprocess.run(args, cwd=cwd, timeout=timeout, text=True, capture_output=True, check=True)
            return SimpleNamespace(code=StatusCode.SUCCESS.code, data=SimpleNamespace(
                exit_code=result.returncode, stdout=result.stdout, stderr=result.stderr))

        env.execute.side_effect = execute
        candidate = await service.candidate_dir(TASK_ID, 1, m.candidate_digest)
        ids = [json.loads(line)["id"] for line in (candidate / "payload/records.jsonl").read_text().splitlines()]
        assert len(set(ids)) == len(ids) == 2
        feedback = token + ' {"ids":"PASS parse records.jsonl line by line | 2 distinct IDs in 2 rows"}'
        await env.reviewer_rail.before_tool_call(_callback("team.verify_task", {
            "task_id": TASK_ID, "decision": "pass", "feedback": feedback}))
        result = await env.reviewer.verify_task(TASK_ID, "pass", feedback)
        assert result.ok, result.reason
        outcome = await service.read_outcome(TASK_ID)
        assert outcome.status == "published" and outcome.review_round == 1
        assert outcome.candidate_digest == m.candidate_digest


@pytest.mark.asyncio
async def test_quick_audit_runs_locally_without_sandbox_and_custom_validator_still_blocked(env):
    import json
    from openjiuwen.agent_teams.delivery.acceptance import evidence_version

    skill_dir = env.tmp_path / "local-skill"
    _write(
        skill_dir / "scripts" / "quick_audit.py",
        "import json, sys\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "ws = Path(args[args.index('--workspace') + 1])\n"
        "reqs = [args[i + 1] for i, a in enumerate(args) if a == '--require']\n"
        "missing = [r for r in reqs if not (ws / r).is_file()]\n"
        "print(json.dumps({'ok': not missing, 'missing': missing}))\n"
        "sys.exit(0 if not missing else 1)\n",
    )
    _decision(env.tmp_path)
    _write_candidate(env, version="local-v1")
    no_sandbox_reviewer_rail = env.make_rail(env.reviewer, "teammate", lambda **kwargs: None)

    with _scope():
        record_loaded_skill(
            SKILL,
            content="<!-- independent-review:v1 --><!-- evidence-review:v2 -->",
            skill_directory=str(skill_dir),
            session_id=SESSION,
        )
        await _create_claimed_task(env)
        await no_sandbox_reviewer_rail.after_tool_call(_callback("send_message", {
            "to": "leader", "content": '[ACCEPTANCE] {"checks":{"doc":"report exists"}}',
        }))
        await _attach_reviewer_through_rail(env)
        assert (await env.author.complete(TASK_ID)).ok

        reg = env.leader.get_delivery_registration(TASK_ID)
        service = env.leader.get_delivery_service(TASK_ID)
        m = await service.current_manifest(TASK_ID, 1)
        token = evidence_version(reg, m)
        feedback = token + ' {"doc":"PASS read report.md | report local-v1"}'

        # No sandbox configured, yet platform-owned quick_audit.py runs locally and allows publish.
        cb = _callback("team.verify_task", {"task_id": TASK_ID, "decision": "pass", "feedback": feedback})
        await no_sandbox_reviewer_rail.before_tool_call(cb)
        assert cb.inputs.tool_result.success is True
        result = await env.reviewer.verify_task(TASK_ID, "pass", feedback)
        assert result.ok, result.reason
        outcome = await service.read_outcome(TASK_ID)
        assert outcome.status == "published"
        assert (env.tmp_path / "published" / "report.md").read_text() == "report local-v1\n"

        # Untrusted custom validator MUST still require a real sandbox.
        v_ctx = await no_sandbox_reviewer_rail.build_verification_context(TASK_ID)
        assert v_ctx is None  # task is now completed
        fake_reg = reg.model_copy(update={"validator_spec": {"frozen_script": str(env.tmp_path / "val.py")}})
        fake_ctx = SimpleNamespace(
            task_id=TASK_ID,
            candidate_dir=await service.candidate_dir(TASK_ID, 1, m.candidate_digest),
            scratch_dir=env.tmp_path / "scratch-val",
            manifest=m,
            registration=fake_reg,
            sysop_card=None,
        )
        fake_ctx.scratch_dir.mkdir(exist_ok=True)
        audit_res = await no_sandbox_reviewer_rail._run_audit(env.reviewer, fake_ctx)
        assert audit_res.success is False
        assert "sandbox is unavailable" in (audit_res.error or "")


@pytest.mark.asyncio
async def test_single_critic_and_bounded_review_resume(env):
    from openjiuwen.agent_teams.agent.coordination.handlers.stale_task import StaleTaskHandler
    _decision(env.tmp_path)
    with _scope():
        body = "<!-- independent-review:v1 --><!-- first-candidate:v1 --><!-- single-critic:v1 -->"
        record_loaded_skill(SKILL, content=body, skill_directory=str(env.tmp_path), session_id=SESSION)
        await _create_claimed_task(env)
        critic = env.make_rail(env.outsider, "teammate")
        args = {"to": "author", "content": "[CRITIC] demand risk"}
        failed = _callback("send_message", args, ToolOutput(success=False, error="send failed"))
        await critic.before_tool_call(failed)
        await critic.after_tool_call(failed)
        first = _callback("send_message", args)
        await critic.before_tool_call(first)
        assert first.inputs.tool_result.success
        await critic.after_tool_call(first)
        for rail, to in [(critic, "author"), (env.author_rail, "outsider"),
                         (env.author_rail, ["leader", "outsider"]), (env.author_rail, "*")]:
            followup = _callback("send_message", {"to": to, "content": "another point"})
            await rail.before_tool_call(followup)
            assert not followup.inputs.tool_result.success
        progress = _callback("send_message", {"to": "leader", "content": "progress"})
        await env.author_rail.before_tool_call(progress)
        assert progress.inputs.tool_result.success
        await env.reviewer_rail.after_tool_call(_callback("send_message", {
            "to": "leader", "content": '[ACCEPTANCE] {"core":"check report"}'}))
        await _attach_reviewer_through_rail(env)
        _write_candidate(env)
        await env.author_rail.after_tool_call(_callback("bash"))
        assert env.reviewer.get_delivery_registration(TASK_ID).max_review_rounds == 2
        reviewer = SimpleNamespace(idle_seconds=lambda: 130, is_agent_running=lambda: False,
                                   deliver_input=AsyncMock())
        handler = SimpleNamespace(_infra=SimpleNamespace(task_manager=env.reviewer),
                                  _round=reviewer, _resumed_review=None)
        await StaleTaskHandler._resume_idle_review(handler, "reviewer")
        reviewer.deliver_input.assert_not_awaited()
        task = (await env.reviewer.get_review_tasks("reviewer"))[0]
        task.updated_at -= 121000
        env.reviewer.get_review_tasks = AsyncMock(return_value=[task])
        for _ in range(2):
            await StaleTaskHandler._resume_idle_review(handler, "reviewer")
        reviewer.deliver_input.assert_awaited_once()
        assert not await env.reviewer.get_delivery_service(TASK_ID).read_outcome(TASK_ID)
