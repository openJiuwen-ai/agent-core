# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Offline regression coverage for Swarmflow external-runtime experts."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from openjiuwen.agent_teams.schema.deep_agent_spec import DeepAgentSpec
from openjiuwen.agent_teams.schema.team import ExternalCliAgentSpec
from openjiuwen.agent_teams.workflow.backends.expert_specs import SwarmflowExpertEntry
from openjiuwen.agent_teams.workflow.backends.external_fork import ForkCredentials
from openjiuwen.agent_teams.workflow.backends.external_turns import ExternalTurnOutcome
from openjiuwen.agent_teams.workflow.backends.team_worker_backend import TeamWorkerBackend
from openjiuwen.agent_teams.workflow.engine import run_workflow
from openjiuwen.agent_teams.workflow.engine.errors import BackendError, EngineError
from openjiuwen.agent_teams.workflow.engine.journal import call_signature
from openjiuwen.agent_teams.workflow.engine.primitives import _session_model_identity


def make_backend(monkeypatch, *, kind="codex", declared=True, loader=None):
    monkeypatch.setattr(
        "openjiuwen.agent_teams.external.cli_agent.backends.missing_sdk_requirement",
        lambda name: None,
    )
    expert = SwarmflowExpertEntry(
        member_name="writer", display_name="Writer expert", persona="EXPERT PERSONA",
        spec=None, external_cli=ExternalCliAgentSpec(
            cli_agent=kind, skill_conflict="append", skills=["expert-skill"],
        ),
    )
    backend = TeamWorkerBackend(
        model=None, team_name="probe", run_id="probe-run",
        worker_base_spec=DeepAgentSpec(),
        expert_specs={} if loader else {"writer": expert}, expert_loader=loader,
        external_cli_agents=(ExternalCliAgentSpec(
            cli_agent=kind, env={"EXPERT_TEST": "declared"}, skills=["declared-skill"],
            builtin_models=[{"name": "builtin-a", "efforts": ["low", "high"]}],
        ),) if declared else (),
    )
    monkeypatch.setattr(backend._worktrees, "ensure", AsyncMock())
    monkeypatch.setattr(backend._worktrees, "finalize", AsyncMock())
    return backend, expert


class FakeTurns:
    def __init__(self, *args, **kwargs):
        self.member_session = None
        self.started = 0
        self.stopped = 0
        self.aborted = 0
        self.calls = []
        self.reported_model = "reported-model"
        self.session_id = "provider-thread"

    async def start(self, session):
        self.started += 1

    async def run_turn(self, prompt, *, schema_json=None):
        self.calls.append((prompt, schema_json))
        return ExternalTurnOutcome(
            text="done:" + prompt, structured={"answer": "ok"} if schema_json else None,
            tokens=7, marker="marker-" + str(len(self.calls)),
        )

    def bind_activity_sink(self, *args, **kwargs):
        pass

    async def stop(self):
        self.stopped += 1

    async def abort(self):
        self.aborted += 1


@pytest.mark.parametrize("kind", ["codex", "claude"])
def test_external_execution_merges_persona_config_schema_and_bills(monkeypatch, kind):
    backend, expert = make_backend(monkeypatch, kind=kind)
    builds = []
    turns = []
    async def build(**kwargs):
        builds.append(kwargs)
        return object()
    def turn_factory(*args, **kwargs):
        turn = FakeTurns()
        turns.append(turn)
        return turn
    monkeypatch.setattr("openjiuwen.agent_teams.external.cli_agent.spawn.build_cli_workflow_runtime", build)
    monkeypatch.setattr("openjiuwen.agent_teams.external.member_runtime._bind_harness_trajectory_recorder", lambda *a, **kw: None)
    monkeypatch.setattr("openjiuwen.agent_teams.workflow.backends.team_worker_backend.ExternalMemberTurns", turn_factory)
    opts = {"agent_template": "writer", "builtin_model": "builtin-a", "effort": "high"}
    original = dict(opts)
    result = asyncio.run(backend.run("write", opts, {"type": "object"}, call_key="call"))
    assert result.structured == {"answer": "ok"}
    assert result.model == "reported-model"
    assert result.tokens == backend.budget.spent == 7
    assert builds[0]["cli_agent"] == kind
    assert builds[0]["entry"].env == {"EXPERT_TEST": "declared"}
    assert builds[0]["entry"].skill_conflict == "append"
    assert builds[0]["entry"].skills == ["declared-skill", "expert-skill"]
    assert builds[0]["system_prompt"].startswith(expert.persona + "\n\n")
    assert builds[0]["model_config"].effort == "high"
    assert turns[0].started == turns[0].stopped == 1
    assert opts == original


@pytest.mark.parametrize("failure", ["undeclared", "missing-sdk", "bad-model", "conflict"])
def test_external_expert_fails_before_resources(monkeypatch, failure):
    backend, _ = make_backend(monkeypatch, declared=failure != "undeclared")
    opts = {"agent_template": "writer"}
    if failure == "missing-sdk":
        monkeypatch.setattr(
            "openjiuwen.agent_teams.external.cli_agent.backends.missing_sdk_requirement",
            lambda name: SimpleNamespace(distribution="openai-codex", extra="codex"),
        )
    elif failure == "bad-model":
        opts["model"] = "absent"
    elif failure == "conflict":
        opts["agent_type"] = "codex"
    with pytest.raises(BackendError) as caught:
        asyncio.run(backend.run("write", opts, None))
    assert caught.value.retryable is False
    if failure == "missing-sdk":
        assert "openjiuwen[codex]" in str(caught.value)
    backend._worktrees.ensure.assert_not_awaited()


def test_script_routes_lazy_expert_and_emits_identity_without_rekeying(monkeypatch, tmp_path):
    backend, expert = make_backend(monkeypatch)
    loader = SimpleNamespace(load=AsyncMock(return_value=expert), group="test-group")
    backend._expert_specs.clear()
    backend._expert_loader = loader
    calls = []
    async def execute(prompt, **kwargs):
        calls.append(kwargs)
        return ExternalTurnOutcome(text="external-result", tokens=0)
    monkeypatch.setattr(backend, "_execute_external_worker", execute)
    path = tmp_path / "flow.py"
    path.write_text('from swarmflow import agent\nMETA = {"name": "probe", "description": "probe"}\n'
                    'async def run(args):\n    return await agent("write", options={"agent_template": "writer"})\n', encoding="utf-8")
    events = []
    result = asyncio.run(run_workflow(str(path), backend=backend, progress_sink=events.append))
    assert result == "external-result"
    start = next(event for event in events if event.kind == "agent_started")
    assert (start.agent_type, start.agent_template, start.display_name) == ("codex", "writer", "Writer expert")
    assert "agent_type" not in calls[0]["opts"]
    loader.load.assert_awaited_once_with("writer")
    assert calls[0]["system_prompt"].startswith(expert.persona)


def test_external_expert_sessions_reuse_runtime_and_recover_fork_identity(monkeypatch):
    backend, _ = make_backend(monkeypatch)
    manager = backend._sessions()
    turns = []
    async def build(state, **kwargs):
        assert state.agent_type == "codex"
        assert state.entry.env == {"EXPERT_TEST": "declared"}
        assert manager._session_system_prompt(state).startswith("EXPERT PERSONA")
        turn = FakeTurns()
        turns.append(turn)
        return turn
    monkeypatch.setattr(manager, "_build_external_turns", build)
    opts = {"agent_template": "writer"}
    async def exercise():
        member = await manager.ensure_member_name(kind="agent", opts=opts)
        manager._persisted_external[member] = {"pointer": "old-thread", "markers": ["old-marker"]}
        credentials = ForkCredentials.from_fork_data(
            await manager.capture_fork(member, keep_rounds=1, fork_mode="before")
        )
        assert credentials.provider == "codex"
        assert credentials.parent_pointer == "old-thread"
        sid = await manager.open_session(kind="agent", instructions=None, opts=opts, member_name=member)
        for prompt in ("one", "two", "three"):
            result = await manager.send_turn(sid, prompt, opts, None)
            assert result.tokens == 7
        with pytest.raises(BackendError):
            await manager.capture_fork(sid, keep_rounds=1, fork_mode="after")
        await manager.close_session(sid)
    asyncio.run(exercise())
    assert len(turns) == 1
    assert turns[0].started == turns[0].stopped == 1
    assert backend.budget.spent == 21


@pytest.mark.asyncio
async def test_external_expert_replay_ignores_native_model_change(monkeypatch):
    """An expert using the CLI default must not be locked to the native model."""
    backend, _ = make_backend(monkeypatch)
    request = SimpleNamespace(model_name="native-a")
    backend._worker_base_spec = SimpleNamespace(model=SimpleNamespace(model_request_config=request))
    opts = {"agent_template": "writer"}
    first = await backend.prepare_call(opts)

    request.model_name = "native-b"
    replay = await backend.replay_call(opts, {"worker_identity": first.identity})
    assert replay.identity["supply"] == "default"
    assert replay.identity["model"] is None


def test_external_expert_model_lock_sees_builtin_and_effort(monkeypatch, tmp_path):
    backend, _ = make_backend(monkeypatch)
    opts = {"agent_template": "writer", "builtin_model": "builtin-a", "effort": "low"}
    signature = call_signature("write", opts, None)
    async def prepare():
        await backend.prepare_call(opts)
    asyncio.run(prepare())
    first = _session_model_identity(opts, backend)
    changed = _session_model_identity({**opts, "effort": "high"}, backend)
    assert first != changed
    assert first.agent_type == "codex"
    assert call_signature("write", opts, None) == signature
    manager = backend._sessions()
    async def build(state, **kwargs):
        return FakeTurns()
    monkeypatch.setattr(manager, "_build_external_turns", build)
    path = tmp_path / "session.py"
    path.write_text('from swarmflow import agent_session\nMETA = {"name": "probe", "description": "probe"}\n'
                    'async def run(args):\n'
                    '    s = agent_session(options={"agent_template": "writer", "builtin_model": "builtin-a", "effort": "low"})\n'
                    '    await s.send("one")\n'
                    '    return await s.send("two", options={"effort": "high"})\n', encoding="utf-8")
    with pytest.raises(EngineError, match="locked to model"):
        asyncio.run(run_workflow(str(path), backend=backend))


def test_external_expert_session_real_builder_gets_persona_and_model(monkeypatch):
    backend, _ = make_backend(monkeypatch)
    manager = backend._sessions()
    builds = []
    async def build(**kwargs):
        builds.append(kwargs)
        return object()
    monkeypatch.setattr("openjiuwen.agent_teams.external.cli_agent.spawn.build_cli_workflow_runtime", build)
    monkeypatch.setattr("openjiuwen.agent_teams.external.member_runtime._bind_harness_trajectory_recorder", lambda *a, **kw: None)
    monkeypatch.setattr("openjiuwen.agent_teams.workflow.backends.avatar_session_backend.ExternalMemberTurns", FakeTurns)
    opts = {"agent_template": "writer", "builtin_model": "builtin-a", "effort": "low"}
    async def exercise():
        sid = await manager.open_session(kind="agent", instructions="Be brief", opts=opts)
        await manager.send_turn(sid, "write", opts, None)
        await manager.close_session(sid)
    asyncio.run(exercise())
    assert len(builds) == 1
    assert builds[0]["cli_agent"] == "codex"
    assert builds[0]["system_prompt"].startswith("EXPERT PERSONA\n\n")
    assert builds[0]["system_prompt"].endswith("Be brief")
    assert builds[0]["model_config"].model == "builtin-a"
    assert builds[0]["entry"].skills == ["declared-skill", "expert-skill"]


def test_external_expert_failure_bills_and_stops(monkeypatch):
    backend, _ = make_backend(monkeypatch)
    turns = FakeTurns()
    async def fail(prompt, *, schema_json=None):
        raise BackendError("provider failed", tokens=9)
    turns.run_turn = fail
    async def build(**kwargs):
        return object()
    monkeypatch.setattr("openjiuwen.agent_teams.external.cli_agent.spawn.build_cli_workflow_runtime", build)
    monkeypatch.setattr("openjiuwen.agent_teams.external.member_runtime._bind_harness_trajectory_recorder", lambda *a, **kw: None)
    monkeypatch.setattr("openjiuwen.agent_teams.workflow.backends.team_worker_backend.ExternalMemberTurns", lambda *a, **kw: turns)
    with pytest.raises(BackendError, match="provider failed") as caught:
        asyncio.run(backend.run("write", {"agent_template": "writer"}, None))
    assert caught.value.tokens == backend.budget.spent == 9
    assert caught.value.model == "reported-model"
    assert turns.stopped == 1


def test_external_expert_actual_fork_and_resume(monkeypatch):
    backend, _ = make_backend(monkeypatch)
    manager = backend._sessions()
    builds = []
    async def build(state, **kwargs):
        builds.append(kwargs)
        return FakeTurns()
    materialize = AsyncMock(return_value="child-thread")
    monkeypatch.setattr(manager, "_build_external_turns", build)
    monkeypatch.setattr("openjiuwen.agent_teams.workflow.backends.avatar_session_backend.materialise_external_fork", materialize)
    opts = {"agent_template": "writer"}
    async def exercise():
        parent = await manager.open_session(kind="agent", instructions=None, opts=opts)
        await manager.send_turn(parent, "one", opts, None)
        fork = await manager.capture_fork(parent, keep_rounds=1, fork_mode="before")
        child = await manager.open_session(kind="agent", instructions=None, opts=opts, fork_data=fork)
        await manager.send_turn(child, "two", opts, None)
        resumed = await manager.open_session(kind="agent", instructions=None, opts=opts)
        await manager.send_turn(resumed, "three", opts, None, history=[{"role": "user", "content": "prior"}])
        await manager.aclose()
    asyncio.run(exercise())
    assert builds[1]["resume"] is True and builds[1]["require"] is True
    assert builds[1]["seed_checkpoint"] == {"thread_id": "child-thread"}
    assert builds[2]["resume"] is True and builds[2]["require"] is True
    materialize.assert_awaited_once()


def test_agent_template_is_not_a_top_level_keyword():
    """Reject misplaced expert selection before workflow execution starts."""
    from openjiuwen.agent_teams.workflow.engine.primitives import agent

    with pytest.raises(TypeError, match="unexpected keyword argument 'agent_template'"):
        agent("write", agent_template="writer")


def test_backend_delegates_unused_expert_session_cleanup(monkeypatch):
    backend, _ = make_backend(monkeypatch)

    async def scenario():
        assert await backend.discard_unsubmitted_session("unknown") is False
        session_id = await backend.open_session(
            kind="agent", instructions=None, opts={"agent_template": "writer"},
        )
        assert await backend.discard_unsubmitted_session(session_id) is True
        assert await backend.discard_unsubmitted_session(session_id) is False
        with pytest.raises(BackendError, match="unknown session"):
            await backend.send_turn(session_id, "unused", {}, None)
        await backend.aclose()

    asyncio.run(scenario())
