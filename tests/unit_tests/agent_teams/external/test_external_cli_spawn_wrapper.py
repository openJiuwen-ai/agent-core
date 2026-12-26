# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Tests for external CLI spawn wrapper lifecycle."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from openjiuwen.agent_teams.schema.blueprint import DeepAgentSpec, TeamAgentSpec
from openjiuwen.agent_teams.schema.build_context import BuildContext
from openjiuwen.agent_teams.schema.status import MemberMode
from openjiuwen.agent_teams.schema.team import TeamLifecycle, TeamRole, TeamRuntimeContext, TeamSpec
from openjiuwen.agent_teams.spawn import external_cli_spawn as spawn_mod
from openjiuwen.agent_teams.team_workspace import access
from openjiuwen.core.runner.runner import Runner


class _FakeRuntime:
    def __init__(self) -> None:
        self.stopped = False
        self.team_context_tracker: Any = None

    async def start(self, *, team_session: Any | None = None) -> None:
        """Start fake runtime."""

    async def stop(self) -> None:
        """Record stop calls."""
        self.stopped = True

    def outputs(self) -> Any:
        """Return an empty async iterator."""
        return _empty_outputs()

    async def send(self, content: Any, *, immediate: bool = False) -> Any:
        """Accept runtime input."""
        _ = content, immediate
        return None

    async def abort(self, *, immediate: bool = False) -> None:
        """Accept abort calls."""
        _ = immediate

    async def pause(self) -> None:
        """Accept pause calls."""

    async def subscribe(self, **kwargs: Any) -> None:
        """Accept subscriptions."""
        _ = kwargs

    def set_background_task_controller(self, controller: Any) -> None:
        """Accept background controller wiring."""
        _ = controller

    def find_rails(self, rail_type: Any) -> list[Any]:
        """Return no mounted rails."""
        _ = rail_type
        return []

    def bind_team_context_tracker(self, tracker: Any) -> None:
        """Accept deferred team context binding."""
        self.team_context_tracker = tracker


class _FakeTeamAgent:
    def __init__(self, spec: TeamAgentSpec, team_session: Any | None = None) -> None:
        self.spec = spec
        self.team_backend = None
        self.session_manager = SimpleNamespace(team_session=team_session)


async def _empty_outputs() -> Any:
    """Yield no runtime output."""
    if False:
        yield None


@pytest.mark.level0
def test_external_cli_team_context_uses_only_absolute_workspace_path(tmp_path, monkeypatch):
    """External members get the same usable absolute root as local members."""
    physical = tmp_path / "long storage directory" / "team-workspace"
    physical.mkdir(parents=True)
    monkeypatch.setattr(access, "_alias_root", lambda: tmp_path / "links")
    team_name = "oc_team_preset-research-insight_officeclaw_1a03cd0f2a9_26b2ec1a2e78"
    spec = TeamAgentSpec(
        agents={"leader": DeepAgentSpec()},
        team_name=team_name,
        workspace={"enabled": True, "root_path": str(physical)},
    )
    ctx = TeamRuntimeContext(
        role=TeamRole.TEAMMATE,
        member_name="researcher",
        team_spec=TeamSpec(team_name=team_name, display_name="Team"),
    )

    tracker = spawn_mod._build_team_context_tracker(
        _FakeTeamAgent(spec),
        spec,
        ctx,
        "researcher",
        team_name,
    )

    assert tracker._team_workspace_mount is None
    alias = Path(tracker._team_workspace_path)
    assert alias.is_absolute() and alias.resolve() == physical.resolve()
    assert alias != physical
    _, extra_dirs = spawn_mod._resolve_external_paths(spec, ctx, configured_cwd=str(tmp_path), team_name=team_name)
    assert str(alias) in extra_dirs


@pytest.mark.asyncio
@pytest.mark.level0
async def test_external_cli_spawn_stops_runtime_on_cancel(monkeypatch):
    """Cancelling the spawned task should stop the external runtime."""
    runtime = _FakeRuntime()
    started = asyncio.Event()
    release = asyncio.Event()

    async def _fake_build_cli_runtime(*args: Any, **kwargs: Any) -> _FakeRuntime:
        _ = args, kwargs
        return runtime

    async def _fake_run_agent_team(*args: Any, **kwargs: Any) -> None:
        _ = args, kwargs
        started.set()
        await release.wait()

    monkeypatch.setattr(spawn_mod, "build_cli_runtime", _fake_build_cli_runtime)
    monkeypatch.setattr(Runner, "run_agent_team", _fake_run_agent_team)

    spec = TeamAgentSpec(
        agents={"leader": DeepAgentSpec()},
        team_name="ext_team",
        display_name="Ext",
        lifecycle=TeamLifecycle.PERSISTENT,
        teammate_mode=MemberMode.BUILD_MODE,
    )
    team_spec = TeamSpec(team_name="ext_team", display_name="Ext")
    ctx = TeamRuntimeContext(
        role=TeamRole.TEAMMATE,
        member_name="claude-1",
        cli_agent="claude",
        team_spec=team_spec,
    )
    handle = await spawn_mod.external_cli_spawn(
        spec=spec,
        ctx=ctx,
        hitt_enabled=False,
        session_id="sess-1",
    )
    await started.wait()

    await handle.force_kill()
    release.set()

    assert runtime.stopped


@pytest.mark.asyncio
@pytest.mark.level0
async def test_external_cli_spawn_without_initial_message_uses_empty_query(monkeypatch):
    """External CLI members should wait for mailbox input when no prompt is provided."""
    runtime = _FakeRuntime()
    started = asyncio.Event()
    build_kwargs: dict[str, Any] = {}
    run_inputs: dict[str, Any] = {}

    async def _fake_build_cli_runtime(*args: Any, **kwargs: Any) -> _FakeRuntime:
        _ = args
        build_kwargs.update(kwargs)
        return runtime

    async def _fake_run_agent_team(*args: Any, **kwargs: Any) -> None:
        _ = kwargs
        run_inputs.update(args[1])
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(spawn_mod, "build_cli_runtime", _fake_build_cli_runtime)
    monkeypatch.setattr(Runner, "run_agent_team", _fake_run_agent_team)

    spec = TeamAgentSpec(
        agents={"leader": DeepAgentSpec()},
        team_name="ext_team",
        display_name="Ext",
        lifecycle=TeamLifecycle.PERSISTENT,
        teammate_mode=MemberMode.BUILD_MODE,
    )
    team_spec = TeamSpec(team_name="ext_team", display_name="Ext")
    ctx = TeamRuntimeContext(
        role=TeamRole.TEAMMATE,
        member_name="claude-1",
        cli_agent="claude",
        team_spec=team_spec,
    )

    handle = await spawn_mod.external_cli_spawn(
        spec=spec,
        ctx=ctx,
        hitt_enabled=False,
        session_id="sess-1",
    )
    await started.wait()
    await handle.force_kill()

    assert build_kwargs["resume_external_backend"] is False
    assert run_inputs == {"query": ""}


@pytest.mark.asyncio
@pytest.mark.level0
async def test_external_cli_spawn_binds_tracker_to_external_member_backend(monkeypatch):
    """External CLI team context must use the spawned member's own backend view."""
    runtime = _FakeRuntime()
    started = asyncio.Event()

    async def _fake_build_cli_runtime(*args: Any, **kwargs: Any) -> _FakeRuntime:
        _ = args, kwargs
        return runtime

    async def _fake_run_agent_team(*args: Any, **kwargs: Any) -> None:
        _ = args, kwargs
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(spawn_mod, "build_cli_runtime", _fake_build_cli_runtime)
    monkeypatch.setattr(Runner, "run_agent_team", _fake_run_agent_team)

    spec = TeamAgentSpec(
        agents={"leader": DeepAgentSpec()},
        team_name="ext_team",
        display_name="Ext",
        lifecycle=TeamLifecycle.PERSISTENT,
        teammate_mode=MemberMode.BUILD_MODE,
    )
    ctx = TeamRuntimeContext(
        role=TeamRole.TEAMMATE,
        member_name="claude-1",
        cli_agent="claude",
        team_spec=TeamSpec(team_name="ext_team", display_name="Ext"),
    )

    handle = await spawn_mod.external_cli_spawn(
        spec=spec,
        ctx=ctx,
        hitt_enabled=False,
        session_id="sess-1",
    )
    await started.wait()
    await handle.force_kill()

    tracker = runtime.team_context_tracker
    assert tracker is not None
    assert tracker._team_backend.member_name == "claude-1"


@pytest.mark.asyncio
@pytest.mark.level0
async def test_external_cli_spawn_resume_passes_backend_flag(monkeypatch):
    """Resumed external CLI members pass the resume flag with no startup prompt."""
    runtime = _FakeRuntime()
    started = asyncio.Event()
    build_kwargs: dict[str, Any] = {}
    run_inputs: dict[str, Any] = {}

    async def _fake_build_cli_runtime(*args: Any, **kwargs: Any) -> _FakeRuntime:
        _ = args
        build_kwargs.update(kwargs)
        return runtime

    async def _fake_run_agent_team(*args: Any, **kwargs: Any) -> None:
        _ = kwargs
        run_inputs.update(args[1])
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(spawn_mod, "build_cli_runtime", _fake_build_cli_runtime)
    monkeypatch.setattr(Runner, "run_agent_team", _fake_run_agent_team)

    spec = TeamAgentSpec(
        agents={"leader": DeepAgentSpec()},
        team_name="ext_team",
        display_name="Ext",
        lifecycle=TeamLifecycle.PERSISTENT,
        teammate_mode=MemberMode.BUILD_MODE,
    )
    team_spec = TeamSpec(team_name="ext_team", display_name="Ext")
    ctx = TeamRuntimeContext(
        role=TeamRole.TEAMMATE,
        member_name="claude-1",
        cli_agent="claude",
        team_spec=team_spec,
    )

    handle = await spawn_mod.external_cli_spawn(
        spec=spec,
        ctx=ctx,
        hitt_enabled=False,
        session_id="sess-1",
        resume_external_backend=True,
    )
    await started.wait()
    await handle.force_kill()

    assert build_kwargs["resume_external_backend"] is True
    assert run_inputs == {"query": ""}


@pytest.mark.asyncio
@pytest.mark.level0
async def test_codex_spawn_passes_stable_member_agent_id(monkeypatch):
    """Codex runtime addresses its own checkpoint with the TeamAgent card id."""
    runtime = _FakeRuntime()
    started = asyncio.Event()
    build_kwargs: dict[str, Any] = {}

    async def _fake_build_cli_runtime(*args: Any, **kwargs: Any) -> _FakeRuntime:
        _ = args
        build_kwargs.update(kwargs)
        return runtime

    async def _fake_run_agent_team(*args: Any, **kwargs: Any) -> None:
        _ = args, kwargs
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(spawn_mod, "build_cli_runtime", _fake_build_cli_runtime)
    monkeypatch.setattr(Runner, "run_agent_team", _fake_run_agent_team)

    spec = TeamAgentSpec(
        agents={"leader": DeepAgentSpec()},
        team_name="ext_team",
        display_name="Ext",
        lifecycle=TeamLifecycle.PERSISTENT,
        teammate_mode=MemberMode.BUILD_MODE,
        external_cli_agents=[
            {
                "cli_agent": "codex",
                "cli_path": "/opt/codex-cli",
                "codex_bin": "/opt/codex",
                "codex_turn_idle_timeout_s": 45.0,
                "codex_turn_idle_retries": 2,
            }
        ],
    )
    ctx = TeamRuntimeContext(
        role=TeamRole.TEAMMATE,
        member_name="codex-1",
        cli_agent="codex",
        team_spec=TeamSpec(team_name="ext_team", display_name="Ext"),
    )

    handle = await spawn_mod.external_cli_spawn(
        spec=spec,
        ctx=ctx,
        hitt_enabled=False,
        session_id="sess-1",
        resume_external_backend=True,
    )
    await started.wait()

    assert build_kwargs["member_agent_id"] == "ext_team_codex-1"
    assert build_kwargs["resume_external_backend"] is True
    assert build_kwargs["cli_path"] == "/opt/codex-cli"
    assert build_kwargs["codex_bin"] == "/opt/codex"
    assert build_kwargs["codex_turn_idle_timeout_s"] == 45.0
    assert build_kwargs["codex_turn_idle_retries"] == 2

    await handle.force_kill()


@pytest.mark.asyncio
@pytest.mark.level0
async def test_external_cli_spawn_resolves_worktree_cwd_and_add_dirs(monkeypatch, tmp_path):
    """External members use worktree cwd and expose project/team roots as extra dirs."""
    runtime = _FakeRuntime()
    started = asyncio.Event()
    build_kwargs: dict[str, Any] = {}

    async def _fake_build_cli_runtime(*args: Any, **kwargs: Any) -> _FakeRuntime:
        _ = args
        build_kwargs.update(kwargs)
        return runtime

    async def _fake_run_agent_team(*args: Any, **kwargs: Any) -> None:
        _ = args, kwargs
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(spawn_mod, "build_cli_runtime", _fake_build_cli_runtime)
    monkeypatch.setattr(Runner, "run_agent_team", _fake_run_agent_team)

    team_workspace = str(tmp_path / "team-workspace")
    project_dir = str(tmp_path / "project")
    worktree_path = str(tmp_path / "worktree")

    spec = TeamAgentSpec(
        agents={"leader": DeepAgentSpec()},
        team_name="ext_team",
        display_name="Ext",
        lifecycle=TeamLifecycle.PERSISTENT,
        teammate_mode=MemberMode.BUILD_MODE,
        workspace={"enabled": True, "root_path": team_workspace},
        build_context=BuildContext(project_dir=project_dir),
        external_cli_agents=[{"cli_agent": "claude", "cli_path": "/opt/claude"}],
    )
    team_spec = TeamSpec(team_name="ext_team", display_name="Ext")
    ctx = TeamRuntimeContext(
        role=TeamRole.TEAMMATE,
        member_name="claude-1",
        cli_agent="claude",
        team_spec=team_spec,
        worktree_path=worktree_path,
    )

    handle = await spawn_mod.external_cli_spawn(
        spec=spec,
        ctx=ctx,
        hitt_enabled=False,
        session_id="sess-1",
    )
    await started.wait()
    await handle.force_kill()

    assert build_kwargs["cwd"] == worktree_path
    assert build_kwargs["cli_path"] == "/opt/claude"
    assert build_kwargs["add_dirs"] == (project_dir, team_workspace)


@pytest.mark.asyncio
@pytest.mark.level0
async def test_external_cli_spawn_explicit_cwd_wins_and_others_become_add_dirs(monkeypatch, tmp_path):
    """Explicit external cwd has priority; other candidate roots remain accessible."""
    runtime = _FakeRuntime()
    started = asyncio.Event()
    build_kwargs: dict[str, Any] = {}

    async def _fake_build_cli_runtime(*args: Any, **kwargs: Any) -> _FakeRuntime:
        _ = args
        build_kwargs.update(kwargs)
        return runtime

    async def _fake_run_agent_team(*args: Any, **kwargs: Any) -> None:
        _ = args, kwargs
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(spawn_mod, "build_cli_runtime", _fake_build_cli_runtime)
    monkeypatch.setattr(Runner, "run_agent_team", _fake_run_agent_team)

    team_workspace = str(tmp_path / "team-workspace")
    project_dir = str(tmp_path / "project")
    worktree_path = str(tmp_path / "worktree")
    custom_cwd = str(tmp_path / "custom")

    spec = TeamAgentSpec(
        agents={"leader": DeepAgentSpec()},
        team_name="ext_team",
        display_name="Ext",
        lifecycle=TeamLifecycle.PERSISTENT,
        teammate_mode=MemberMode.BUILD_MODE,
        workspace={"enabled": True, "root_path": team_workspace},
        build_context=BuildContext(project_dir=project_dir),
        external_cli_agents=[{"cli_agent": "claude", "cwd": custom_cwd}],
    )
    team_spec = TeamSpec(team_name="ext_team", display_name="Ext")
    ctx = TeamRuntimeContext(
        role=TeamRole.TEAMMATE,
        member_name="claude-1",
        cli_agent="claude",
        team_spec=team_spec,
        worktree_path=worktree_path,
    )

    handle = await spawn_mod.external_cli_spawn(
        spec=spec,
        ctx=ctx,
        hitt_enabled=False,
        session_id="sess-1",
    )
    await started.wait()
    await handle.force_kill()

    assert build_kwargs["cwd"] == custom_cwd
    assert build_kwargs["add_dirs"] == (worktree_path, project_dir, team_workspace)


@pytest.mark.asyncio
@pytest.mark.level0
async def test_external_cli_spawn_keeps_explicit_initial_message(monkeypatch):
    """Explicit initial prompts are still delivered to the external runtime."""
    runtime = _FakeRuntime()
    started = asyncio.Event()
    run_inputs: dict[str, Any] = {}

    async def _fake_build_cli_runtime(*args: Any, **kwargs: Any) -> _FakeRuntime:
        _ = args, kwargs
        return runtime

    async def _fake_run_agent_team(*args: Any, **kwargs: Any) -> None:
        _ = kwargs
        run_inputs.update(args[1])
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(spawn_mod, "build_cli_runtime", _fake_build_cli_runtime)
    monkeypatch.setattr(Runner, "run_agent_team", _fake_run_agent_team)

    spec = TeamAgentSpec(
        agents={"leader": DeepAgentSpec()},
        team_name="ext_team",
        display_name="Ext",
        lifecycle=TeamLifecycle.PERSISTENT,
        teammate_mode=MemberMode.BUILD_MODE,
    )
    team_spec = TeamSpec(team_name="ext_team", display_name="Ext")
    ctx = TeamRuntimeContext(
        role=TeamRole.TEAMMATE,
        member_name="claude-1",
        cli_agent="claude",
        team_spec=team_spec,
    )

    handle = await spawn_mod.external_cli_spawn(
        spec=spec,
        ctx=ctx,
        hitt_enabled=False,
        initial_message="hello",
        session_id="sess-1",
    )
    await started.wait()
    await handle.force_kill()

    assert run_inputs == {"query": "hello"}


@pytest.mark.asyncio
async def test_plugin_harness_is_created_adopted_and_stopped(monkeypatch):
    from unittest.mock import MagicMock
    from openjiuwen.agent_teams.agent.member_runtime import MemberRuntime
    from openjiuwen.agent_teams.extensions.events import TEAM_BUILD_POLICY, TEAM_CREATE_HARNESS, register_team_event_types
    from openjiuwen.agent_teams.extensions.models import TeamHarnessCreateOutput, TeamPolicyBuildOutput
    from openjiuwen.core.events import ExtensionEventBus, Event
    from openjiuwen.core.events.types import OPS_BUILD_EVENT_TYPE
    from openjiuwen.core.single_agent.prompts.builder import PromptSection

    runtime = MagicMock(spec=MemberRuntime)
    runtime.card = SimpleNamespace(id="acme")
    bus = ExtensionEventBus()
    register_team_event_types(bus)
    await bus.trigger(Event(OPS_BUILD_EVENT_TYPE, None))
    seen = []
    started = asyncio.Event()

    async def supply(event, ops, next_handler):
        seen.append((event.event_input, ops.session_context.session_id))
        return TeamHarnessCreateOutput(harness=runtime)

    async def policy(event, ops, next_handler):
        assert event.event_input.workspace_prompt_variant == "external"
        return TeamPolicyBuildOutput(sections=(PromptSection(name="plugin", content={"cn": "policy text"}),))

    async def run_member(agent, inputs, **kwargs):
        seen.append(inputs["query"])
        started.set()
        await asyncio.Event().wait()

    bus.register_event_handler(TEAM_BUILD_POLICY, policy, {})
    bus.register_event_handler(TEAM_CREATE_HARNESS, supply, {"provider": "acme.agent"})
    monkeypatch.setattr(Runner, "get_team_extension_bus", lambda: bus)
    monkeypatch.setattr(Runner, "run_agent_team", run_member)
    spec = TeamAgentSpec(
        agents={"leader": DeepAgentSpec()}, team_name="ext_team", display_name="Ext",
        external_cli_agents=[{"cli_agent": "acme.agent", "env": {"ONLY": "declared"}}],
    )
    ctx = TeamRuntimeContext(
        role=TeamRole.TEAMMATE, member_name="reviewer", cli_agent="acme.agent", prompt="private agreement",
        team_spec=TeamSpec(team_name="ext_team", display_name="Ext"),
    )
    handle = await spawn_mod.external_cli_spawn(
        spec=spec, ctx=ctx, hitt_enabled=False, session_id="sess-1", initial_message="please review",
    )
    try:
        await asyncio.wait_for(started.wait(), 3)
        value, session_id = seen[0]
        assert session_id == "sess-1" and value.member_name == "reviewer"
        assert value.config["env"] == {"ONLY": "declared"}
        assert "policy text" in seen[1] and "private agreement" in seen[1] and "please review" in seen[1]
    finally:
        await handle.force_kill()
    runtime.stop.assert_awaited_once()
